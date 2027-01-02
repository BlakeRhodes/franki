"""Source-bound environment memory. Only live, local discovery supplies executable paths."""

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

from franki.storage import fingerprint
from franki.timing import current

# Required tools come first. Gradle is useful with Kotlin but isn't required by kotlinc.
TOOLS = {
    "kotlin": ("kotlinc",),
    "java": ("java", "javac"),
    "gradle": ("gradle",),
    "python": ("python3",),
    "node": ("node",),
    "rust": ("rustc", "cargo"),
    "go": ("go",),
}
LABELS = {"java": "JDK", "node": "Node.js"}
HOMES = {"java": "JAVA_HOME", "kotlin": "KOTLIN_HOME", "gradle": "GRADLE_HOME"}
VERSION = r"\d[\w.+-]{0,47}"
LANGUAGE = re.compile(r"\b(kotlin|java|jdk|gradle|python|node(?:\.js)?|rust|go)\b", re.IGNORECASE)
ENVIRONMENT = re.compile(
    r"\b(?:environments?|toolchains?|dev (?:env|setups?)|development setups?|sdks?|jdks?)\b"
)
SETUP = re.compile(
    r"\b(?:set ?up|configure|prepare|create|make|need|want|give me|get me|reuse|use|switch|select)\b"
)
INSPECT = re.compile(r"\b(?:what|which|check|inspect|show|list|have|installed|available|current)\b")
SWITCH = re.compile(
    r"^(?:(?:please|can you|could you|yes|no|actually|instead)[, ]+)*"
    r"(?:use|switch|swap|change|select|try|with|i (?:need|want))\b"
)
CHOICE = re.compile(
    r"(?:(?:yes|yeah|yep|sure|ok(?:ay)?)(?: please)? ?)?(?:reuse|use)(?: (?:it|that|that one|the existing one|the same one))?(?: please)?|(?:yes|yeah|yep|sure|okay|ok)(?: please)?"
)
NO = {"no", "no thanks", "no thank you", "cancel", "never mind", "don't reuse it"}
RESET = {
    "stop using this environment",
    "reset the environment selection",
    "use the default environment",
}


def label(key):
    return LABELS.get(key, key.capitalize())


def components(stack):
    if stack == "kotlin":
        return ("kotlin", "java", "gradle")
    if stack == "gradle":
        return ("gradle", "java")
    return (stack,)


def missing(stack, selected):
    return [
        k
        for k in components(stack)
        if k not in selected and not (stack == "kotlin" and k == "gradle")
    ]


@dataclass(frozen=True)
class Installation:
    home: Path
    version: str
    identity: str


def installation(key, home, version=""):
    try:
        home = home.resolve(strict=True)
        if os.pathsep in str(home) or not str(home).isprintable():
            return
        files = [home / "bin" / name for name in TOOLS[key]]
        if not all(p.is_file() and os.access(p, os.X_OK) for p in files):
            return
        state = [fingerprint(p.stat()) for p in files]
        if not version and key == "java":
            match = re.search(r"(?:jdk[-_]?)?(\d+(?:\.\d+)*)(?:-|$)", home.name)
            version = match[1] if match else ""
        if not version and key == "python":
            version = files[0].resolve().name.removeprefix("python")
        if not re.fullmatch(VERSION, version, re.ASCII):
            version = ""
        token = hashlib.sha256(repr((home, state)).encode()).hexdigest()[:24]
        return Installation(home, version, token)
    except (OSError, RuntimeError):
        return


def discover(key):
    """Inspect executables without running startup scripts or evaluating saved strings."""
    found = {}

    def add(home, version=""):
        if candidate := installation(key, home, version):
            found[candidate.identity] = candidate

    if key in HOMES:
        root = Path(os.environ.get("SDKMAN_DIR") or Path.home() / ".sdkman") / "candidates" / key
        try:
            current = (root / "current").resolve(strict=True)
            if current.parent == root.resolve():
                add(current, current.name)
        except (OSError, RuntimeError):
            pass
        if (home := os.environ.get(HOMES[key])) and Path(home).is_absolute():
            add(Path(home))
    exe = shutil.which(
        TOOLS[key][0], path=os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    )
    if exe and Path(exe).is_absolute():
        try:
            binary = Path(exe).resolve(strict=True)
            if binary.parent.name == "bin":
                add(binary.parent.parent)
        except (OSError, RuntimeError):
            pass
    if key in HOMES:
        for folder in (
            [root, Path("/usr/lib/jvm"), Path.home() / ".jdks"] if key == "java" else [root]
        ):
            try:
                for child in sorted(islice(folder.iterdir(), 128)):
                    if child.name == "current" or child.is_symlink():
                        continue
                    if folder == root and not re.fullmatch(VERSION, child.name, re.ASCII):
                        continue
                    add(child, child.name if folder == root else "")
            except OSError:
                continue
    return list(found.values())


def describe(versions):
    return ", ".join((label(k) + " " + v).strip() for k, v in versions.items())


@dataclass
class Selection:
    stack: str
    tools: dict[str, Installation]

    def record(self, state):
        return {
            "stack": self.stack,
            "state": state,
            "versions": {k: value.version for k, value in self.tools.items()},
            "identities": {k: value.identity for k, value in self.tools.items()},
        }

    def environment(self):
        env = os.environ.copy()
        paths = []
        for key, tool in self.tools.items():
            if installation(key, tool.home, tool.version) != tool:
                raise ValueError(
                    "The selected development tools changed. Check the environment again."
                )
            if key in HOMES:
                env[HOMES[key]] = str(tool.home)
            paths.append(str(tool.home / "bin"))
        env["PATH"] = os.pathsep.join([*paths, *os.get_exec_path()])
        return env


def requested_versions(text):
    values = {}
    for match in re.finditer(
        rf"\b(kotlin(?: sdk)?|java(?: sdk)?|jdk|sdk|gradle|python|node(?:\.js)?|go|rust)"
        rf"(?:\s+(?:to\s+)?(?:version\s*)?|(?<=jdk))v?({VERSION})",
        text,
    ):
        name = match[1].split()[0].split(".")[0]
        values["java" if name in {"sdk", "jdk"} else name] = match[2].rstrip(".")
    return values


def choose(stack, saved, specs):
    tools = {}
    for key in components(stack):
        options = discover(key)
        if version := specs.get(key):
            exact = [t for t in options if t.version.casefold() == version]
            matches = exact or [
                t
                for t in options
                if re.match(re.escape(version) + r"(?:[.+-]|$)", t.version.casefold())
            ]
            if len(matches) != 1:
                available = ", ".join(
                    list(dict.fromkeys(t.version for t in options if t.version))[:8]
                )
                problem = "found multiple matches for" if matches else "couldn't find"
                return (
                    None,
                    f"I {problem} {label(key)} {version}. "
                    + (
                        f"I found {available}. Which version should I use?"
                        if available
                        else "I couldn't identify an installed version."
                    )
                    + " I haven't changed anything.",
                )
            tools[key] = matches[0]
        elif options:
            previous = (saved or {}).get("identities", {}).get(key)
            tools[key] = next((t for t in options if t.identity == previous), options[0])
    return Selection(stack, tools), ""


def latest(store, cid=None, stack=None, selected=False):
    # Entries live and expire with their source exchange, including across restarts.
    where = "e.conversation_id=?" if cid else "1"
    row = store.one(
        f"""SELECT json_extract(j.value,'$.environment') profile, e.seq
        FROM exchanges e, json_each(e.activity) j
        WHERE e.activity IS NOT NULL AND (e.exposure & ~3)=0
        AND {where}
        AND json_extract(j.value,'$.environment.stack') IS NOT NULL
        AND (? IS NULL OR json_extract(j.value,'$.environment.stack')=?)
        AND (?=0 OR json_extract(j.value,'$.environment.state') IN ('selected','reset'))
        ORDER BY e.seq DESC LIMIT 1""",
        *((cid,) if cid else ()),
        stack,
        stack,
        int(selected),
    )
    if row:
        return dict(json.loads(row["profile"]), seq=row["seq"])


@dataclass
class Decision:
    answer: str = ""
    record: dict | None = None
    selection: Selection | None = None
    setup: str = ""
    versions: dict = field(default_factory=dict)


def handle(store, cid, recording, text, audit):
    try:
        decision = decide(store, cid, recording, text, audit)
    except ValueError as error:
        return Decision(str(error))
    if decision.record or decision.selection:
        state = decision.record["state"] if decision.record else "rechecked"
        audit.record("computer", "inspect_environment", decision="allow", status=state)
        if timing := current.get():
            timing.event("agent", f"Development environment · {state}")
    return decision


def decide(store, cid, recording, text, audit):
    """Offers and selections are conversation choices, never command approvals."""
    text = " ".join(text.casefold().split()).strip(" .!?")
    prior = latest(store, cid)
    offer = None
    if prior and prior["state"] in {"offer", "choose"}:
        previous = store.one(
            """SELECT seq FROM exchanges WHERE conversation_id=? AND recording!=?
            ORDER BY seq DESC LIMIT 1""",
            cid,
            recording,
        )
        if previous and previous["seq"] == prior["seq"]:
            offer = prior
    active = latest(store, cid, selected=True)
    if active and active["state"] == "reset":
        active = None
    if active and text in RESET:
        return Decision(
            "I'll use the host defaults in this conversation.",
            {"stack": active["stack"], "state": "reset"},
        )
    if offer and text in NO:
        return Decision("I left the setup unchanged. Which tools or SDK do you want instead?")
    accept = bool(offer and offer["state"] == "offer" and CHOICE.fullmatch(text.replace(",", "")))
    versions = requested_versions(text)
    if offer and offer["state"] == "choose" and re.fullmatch(VERSION, text, re.ASCII):
        versions[offer["component"]] = text
    match = LANGUAGE.search(text)
    stack = match[1].split(".")[0] if match else ""
    if stack == "jdk":
        stack = "java"
    base = offer or active or prior
    switching = bool(
        versions
        and (SWITCH.search(text) or (base and len(text.split()) <= 4 and not INSPECT.search(text)))
    )
    if accept:
        stack = offer["stack"]
    elif base and (
        (switching and set(versions).issubset(components(base["stack"])))
        or (not stack and ENVIRONMENT.search(text))
    ):
        stack = base["stack"]
    elif not stack and re.search(r"\b(?:jdks?|sdks?)\b", text):
        stack = "java"
    checking = bool(INSPECT.search(text) and not SETUP.search(text))
    targeted = bool(
        stack
        and (
            accept
            or switching
            or (checking and re.search(r"\b(?:installed|version|available)\b", text))
            or (ENVIRONMENT.search(text) and (SETUP.search(text) or checking))
            or re.search(
                r"\b(?:set ?up|configure|reuse) (?:my |the )?(?:kotlin|java|gradle)(?: for me)?$",
                text,
            )
        )
    )
    if re.search(
        r"\b(?:don.t|do not|never|without|how (?:do|can|should)|explain|tutorial|instructions|guide|"
        r"android|virtual environment|venv|docker|container|project|build|compile|execute|run|script|file)\b",
        text,
    ):
        targeted = False
    if (targeted or active) and not audit.record(
        "computer", "inspect_environment", decision="allow", status="started"
    ):
        return Decision(
            "The security log is unavailable. I couldn't check the development environment."
        )
    if not targeted:
        if active:
            return Decision(selection=restore(active))
        return Decision()

    saved = (
        offer
        if accept
        else (base if base and base["stack"] == stack else latest(store, stack=stack))
    )
    if saved and saved["state"] == "reset":
        saved = None
    if "android" in text or set(versions) - set(components(stack)):
        return Decision()  # Other kinds of SDK require the normal planner.
    if re.search(r"\b(?:different|specific|another) (?:sdk|jdk)\b", text) and not versions:
        return Decision(
            "Which SDK and version should I use? I'll keep the other tools unchanged.",
            {
                "stack": stack,
                "state": "choose",
                "component": "java" if "java" in components(stack) else stack,
                "identities": (saved or {}).get("identities", {}),
            },
        )
    selection, problem = choose(stack, saved, versions)
    if problem:
        return Decision(
            problem,
            {
                "stack": stack,
                "state": "choose",
                "component": next(iter(versions)),
                "identities": (saved or {}).get("identities", {}),
            },
        )
    record = selection.record("observed")
    summary = describe(record["versions"])
    absent = missing(stack, selection.tools)
    changed = bool(saved and saved.get("identities") != record["identities"])
    if checking:
        found = f"I found {summary}." if summary else "I didn't find a matching installation."
        if re.search(r"\b(?:sdks?|jdks?|versions|available)\b", text):
            for key in components(stack):
                others = [
                    t.version for t in discover(key) if t.version and t != selection.tools.get(key)
                ]
                if others:
                    found += f" Other {label(key)} versions include " + ", ".join(others[:8]) + "."
        if absent:
            found += " Missing tools include " + ", ".join(map(label, absent)) + "."
        if changed:
            found += " This differs from the saved setup."
        return Decision(found, record)
    if absent:
        if accept or switching or (saved and saved.get("identities") and changed):
            return Decision(
                "I couldn't reuse the setup. I couldn't find "
                + ", ".join(map(label, absent))
                + ". I left the other tools unchanged.",
                record,
            )
        # The ordinary planner can fill gaps under the existing command policy.
        return Decision(record=record, setup=stack, versions=versions)
    replaced = {
        k
        for k, identity in (saved or {}).get("identities", {}).items()
        if record["identities"].get(k) != identity and k not in versions
    }
    if not replaced and (
        (accept and not changed)
        or switching
        or versions
        or (not accept and re.search(r"\breuse\b", text))
    ):
        record["state"] = "selected"
        return Decision(
            f"I'll use {summary} for commands in this conversation. Your system defaults are unchanged.",
            record,
        )
    record["state"] = "offer"
    if changed:
        prefix = "The saved setup has changed. I now find"
    elif saved:
        prefix = "I checked the saved setup and found"
    elif store.one(
        """SELECT 1 FROM exchanges WHERE (exposure & ~3)=0 AND activity LIKE '%computer__run_command%'
        AND lower(user_text) LIKE ? AND (lower(user_text) LIKE '%set up%' OR lower(user_text) LIKE '%setup%')
        LIMIT 1""",
        f"%{stack}%",
    ):
        prefix = f"I found your earlier {label(stack)} setup request. I checked this host and found"
    else:
        prefix = "I found an existing setup with"
    return Decision(f"{prefix} {summary}. Should I reuse it for this conversation?", record)


def restore(record):
    selected = {}
    for key, identity in record["identities"].items():
        tool = next((item for item in discover(key) if item.identity == identity), None)
        if not tool:
            raise ValueError(
                f"The selected {label(key)} installation has changed or is missing. Please select an SDK again."
            )
        selected[key] = tool
    return Selection(record["stack"], selected)
