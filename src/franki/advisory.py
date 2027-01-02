"""Host decisions made from the current user input and eligible, local activity."""

import json
import re
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from franki import diagnostics, verification
from franki.execution import requested
from franki.formation import SKILL_OUTPUT
from franki.storage import fingerprint
from franki.timing import current


class Intent(StrEnum):
    REVIEW = "review"
    EXPLAIN = "explanation"
    PLAN = "planning"
    EXECUTE = "execution"


PATH = re.compile(r"""(?:^|\s)(?:["`']((?:~/|/)[^"`'\n]+)["`']|((?:~/|/)[^\s,;`'"]+))""")
MATCH = re.compile(
    r"\b(?:did|does|was|is) (?:your |the |that )?(?:(?:last|previous) )?"
    r"(?:answer|reply|response)\b.*\b(?:answer|match|address|respond|question|asked|request|asking)\b|"
    r"\b(?:did|does) (?:you|that|it) (?:actually |really )?(?:answer|match|address) (?:my|the|what)\b|"
    r"\b(?:is|was) that (?:really )?what i asked\b",
    re.IGNORECASE,
)
FOLLOWUP = re.compile(
    r"\b(?:use|apply|using|with|try) (?:that|this|the same|the previous|your last) skill\b"
    r"|\b(?:use|apply|try) it (?:again|to|for|on)\b",
    re.IGNORECASE,
)
CANCEL = re.compile(
    r"^(?:(?:hey )?frankie?[, ]+)?(?:cancel|stop|never mind|no)\b[,.! ]+", re.IGNORECASE
)


def intent(text):
    if diagnostics.failure_question(text):
        return Intent.EXPLAIN
    # A directory called "review" or "plan" says nothing about the requested action.
    words = PATH.sub(" ", text)
    phrase = " ".join(re.findall(r"\w+", words.casefold()))
    if MATCH.search(text) or re.search(
        r"\b(?:review|critique|audit|assess|"
        r"(?:what|which) (?:changes?|fixes?|improvements?|edits?) (?:you|would|could|should)|"
        r"instead of (?:making|changing|editing|writing)|"
        r"what (?:would|could|should) (?:you|we|i) (?:do|change|improve|simplify|fix|recommend)|"
        r"how (?:would|could|should) (?:you|we|i) (?:change|improve|simplify|fix|refactor)|"
        r"suggest(?:ions)?|recommendations?|feedback|code review)\b",
        phrase,
    ):
        return Intent.REVIEW
    if re.search(
        r"\b(?:explain|walk me through|tell me how|how (?:would|could|should) (?:you|we|i)|how (?:did|do) we (?:build|make|implement))\b",
        phrase,
    ):
        return Intent.EXPLAIN
    if re.search(
        r"\b(?:plan(?:ning)?(?: out)? (?:a|an|the|how|to|for|our|this)|(?:a|your|the) plan|outline (?:the )?steps|plan only)\b|^plan\b",
        phrase,
    ) and not re.search(
        r"\b(?:implement|execute|apply|carry out) (?:the |your |that )?plan\b", phrase
    ):
        return Intent.PLAN
    if re.search(
        r"\b(?:(?:don t|dont|do not|never|without|avoid) (?:actually |ever )?"
        r"(?:mak(?:e|ing)|chang\w*|edit\w*|writ\w*|modif\w*|sav\w*|run\w*|execut\w*|apply\w*|touch\w*|delet\w*|fix\w*|implement\w*)|"
        r"no (?:changes|edits|writes)|read only|advice only|just tell me)\b",
        phrase,
    ):
        return Intent.REVIEW
    if requested(text) == {"inspect_process"}:
        return Intent.EXECUTE
    if re.search(r"\b(?:inspect|analyze|analyse|look over)\b", phrase) and not re.search(
        r"\b(?:and|then) (?:create|edit|write|fix|update|make|run|replace|delete)\b", phrase
    ):
        return Intent.REVIEW
    return Intent.EXECUTE


def correction(text):
    match = CANCEL.match(text)
    return bool(match and intent(text[match.end() :]) != Intent.EXECUTE)


def diagnostic(message):
    if timing := current.get():
        timing.event("inspection", message)


CONTINUE = re.compile(
    r"(?:(?:yes|ok|okay|please)[, ]+)?(?:yes|go ahead|continue|carry on|try again|retry|"
    r"what else|and then|tell me more|do it|use that skill)(?: please)?[.!? ]*",
    re.IGNORECASE,
)


def previous(store, cid, recording, config):
    """Trace a final decision back through the immediately preceding host prompts."""
    if not config.share_memory:
        return
    rows = store.rows(
        """SELECT user_text,assistant_text,exposure FROM exchanges
        WHERE conversation_id=? AND seq<(SELECT seq FROM exchanges WHERE recording=?)
        ORDER BY seq DESC LIMIT 12""",
        cid,
        recording,
    )
    if not rows or not rows[0]["assistant_text"]:
        return
    question = answer = rows[0]
    for row in rows:
        if row is not answer and row["assistant_text"] not in {
            "Confirmation requested in Chat.",
            "Spoken confirmation requested for one action.",
            "The server also requests approval.",
        }:
            break
        if row["exposure"] & ~(config.sharing_mask | SKILL_OUTPUT):
            return
        question = row
    mode = intent(question["user_text"])
    if CONTINUE.fullmatch(question["user_text"]):
        for row in rows:
            if row["exposure"] & ~(config.sharing_mask | SKILL_OUTPUT):
                break
            if not CONTINUE.fullmatch(row["user_text"]):
                mode = intent(row["user_text"])
                break
    return {"request": question["user_text"], "outcome": answer["assistant_text"], "intent": mode}


def classify(text, prior):
    mode = intent(text)
    if prior and mode == Intent.EXECUTE and (CONTINUE.fullmatch(text) or path_reply(text)):
        mode = prior["intent"]
    if timing := current.get():
        timing.event("agent", f"Request intent · {mode}")
    return mode


class InspectionError(ValueError):
    """Only host-owned explanations, never arbitrary tool output."""


MAX_BYTES = 64 * 1024


def version(path):
    if path.anchor != "/" or ".." in path.parts or not str(path).isprintable():
        raise InspectionError("I need an absolute file path without parent references.")
    info = verification.info(path)
    if info is None:
        raise InspectionError("I couldn't find the requested file. Please check its full path.")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise InspectionError("I can only inspect regular files without links.")
    if info.st_size > MAX_BYTES:
        raise InspectionError(
            "A file exceeds the 64 KiB inspection limit. Please share an excerpt."
        )
    return fingerprint(info)


@dataclass(frozen=True)
class FileAccess:
    """One approval authorizes one bounded snapshot. No caller-supplied operands or shell."""

    files: tuple[tuple[Path, tuple[int, ...]], ...]

    @classmethod
    def prepare(cls, paths):
        if not 1 <= len(paths) <= 4:
            raise InspectionError("Which files should I inspect? Please specify up to four paths.")
        files = tuple((p, version(p)) for p in paths)
        if sum(identity[2] for _, identity in files) > MAX_BYTES:
            raise InspectionError("The files exceed 64 KiB together. Please narrow the review.")
        return cls(files)

    def validate(self):
        if any(version(path) != identity for path, identity in self.files):
            raise InspectionError("A file changed since the approval prompt. Please ask again.")

    def read(self):
        self.validate()
        budget = verification.Budget(remaining=MAX_BYTES)
        result = {}
        for path, identity in self.files:
            data = verification.read(path, budget, raw=True, expected=identity)
            if b"\0" in data:
                raise InspectionError("I can only inspect UTF-8 text.")
            result[str(path)] = data.decode("utf-8")
        self.validate()
        return result


def command_read_failure(arguments, payload):
    """Classify only recognized literal reads. Never copy stderr into diagnostics."""
    if not isinstance(payload, dict) or payload.get("verification", {}).get("checks"):
        return
    try:
        if not verification.evidence(arguments):
            return
    except (OSError, ValueError, TypeError, RuntimeError):
        return
    if payload.get("timed_out"):
        return "timeout", "The local read timed out."
    message = payload.get("stderr", "").casefold()
    if "permission denied" in message:
        return "permission_denied", "The host denied read access."
    if "no such file" in message:
        return "file_not_found", "I couldn't find the file. Please check its path."
    if "is a directory" in message:
        return "directory", "That path points to a directory. Which file should I read?"
    return "read_failed", "I couldn't read the requested file."


def obstacle(error):
    if isinstance(error, InspectionError):
        return str(error)
    if isinstance(error, PermissionError):
        return "The host denied read access to the file."
    if isinstance(error, UnicodeError):
        return "I can only inspect UTF-8 text."
    return "I couldn't verify a regular, unchanged file. Check the path and any links."


READ_ERRORS = (InspectionError, UnicodeError, OSError, RuntimeError, verification.Limit)
WEB = re.compile(r"\b(?:web\s*page|website|html|page|layout|site)\b", re.IGNORECASE)
ARTIFACT = re.compile(
    r"\b(?:implementation|code|file[s]?|scripts?|python|project|program|built|generated|"
    r"refactor|source|css|app|function|change|simplify|fix|improve|this|that|it)\b",
    re.IGNORECASE,
)


def implementation_review(text):
    return bool(
        re.search(
            r"\b(?:implementation|source code|how we (?:actually )?(?:built|implemented)|"
            r"(?:our|my|this|the|that) (?:code|web ?page|script|program))\b",
            text,
            re.IGNORECASE,
        )
        and "\n" not in text
    )


def recorded(store, context, recording, config):
    if not (config.share_memory and config.share_files):
        return []
    rows = store.rows(
        """SELECT activity FROM exchanges WHERE conversation_id=? AND activity IS NOT NULL
        AND seq<(SELECT seq FROM exchanges WHERE recording=?) AND (exposure & ~?)=0
        ORDER BY seq DESC LIMIT 64""",
        context.topic["id"],
        recording,
        config.sharing_mask | SKILL_OUTPUT,
    )
    found, seen = [], set()
    for row in rows:
        for entry in reversed(json.loads(row["activity"])):
            if entry.get("outcome", "completed") != "completed":
                continue
            if (
                not found
                and entry.get("verification") == "verified"
                and entry.get("tool") != "computer__run_command"
            ):
                context.preferred_server = entry["tool"].partition("__")[0]
                return []
            if not config.share_commands or entry.get("tool") != "computer__run_command":
                continue
            seen.update(entry.get("removed", []))
            for name in entry.get("modified", []) + entry.get("created", []):
                if name not in seen:
                    seen.add(name)
                    found.append(Path(name))
    return found


def path_reply(text):
    return bool(PATH.search(text) and not PATH.sub("", text).strip(" ,."))


def supplied_paths(text):
    explicit = [
        Path((quoted or raw).rstrip(".?!")).expanduser()
        for quoted, raw in PATH.findall(text)
        if (quoted or raw) not in ("/skill", "/background")
    ]
    return list(dict.fromkeys(explicit))


def targets(text, paths):
    named = [
        p
        for p in paths
        if p.name and re.search(r"(?<![\w.-])" + re.escape(p.name) + r"(?![\w-]|\.\w)", text)
    ]
    if named:
        if len({p.name for p in named}) != len(named):
            raise InspectionError("Several files have that name. Which full path should I inspect?")
        return named
    web = WEB.search(text)
    if web:
        paths = [p for p in paths if p.suffix.lower() in {".html", ".htm", ".py", ".js", ".css"}]
    else:
        paths = [p for p in paths if p.suffix and p.suffix.lower() != ".log"]
    groups = {}
    for p in paths:
        groups.setdefault(p.with_suffix(""), []).append(p)
    if len(groups) > 1:
        normalized = " ".join(re.findall("[a-z0-9]+", text.lower()))
        matches = [
            key
            for key in groups
            if " ".join(re.findall("[a-z0-9]+", key.name.lower())) in normalized
        ]
        if len(matches) != 1:
            raise InspectionError("Which files should I inspect? Please give the exact paths.")
        paths = groups[matches[0]]
    if paths and (
        web
        or (
            len(paths) == 1
            and paths[0].suffix == ".py"
            and re.search(r"\b(?:built|changes?|change|simplify|improve)\b", text, re.IGNORECASE)
        )
    ):
        # A generator may have written a sibling without declaring its output.
        for suffix in (".py", ".html"):
            sibling = paths[0].with_suffix(suffix)
            if sibling not in paths and verification.info(sibling):
                paths.append(sibling)
    return paths


def scope(settings, store, context, recording, text, mode):
    config = settings.response
    if context.evidence or MATCH.search(text):
        return
    if mode == Intent.EXECUTE and not (
        context.skill
        and re.search(r"\b(?:read|inspect|analy[sz]e|look at|summari[sz]e)\b", text, re.IGNORECASE)
    ):
        return
    explicit = supplied_paths(text)
    if not (
        explicit
        or WEB.search(text)
        or ARTIFACT.search(text)
        or re.search(r"\b(?:review|inspect)\b", text, re.IGNORECASE)
    ):
        return
    if not explicit:
        for server in settings.mcp_servers:
            if re.search(r"(?<!\w)" + re.escape(server["name"]) + r"(?!\w)", text, re.IGNORECASE):
                context.preferred_server = server["name"]
                return
    if not config.share_files or not settings.computer_enabled:
        if explicit or implementation_review(text):
            raise InspectionError("Local inspection requires computer tools and file sharing.")
        return
    paths = explicit or targets(text, recorded(store, context, recording, config))
    if context.preferred_server:
        diagnostic("Preferred source · verified integration")
        return
    if paths:
        diagnostic(f"Selected local files · {len(paths)} · one-time read")
        return FileAccess.prepare(paths)
    if (
        context.skill
        and (
            WEB.search(text)
            or re.search(r"\b(?:code|files?|scripts?|built|implementation)\b", text, re.IGNORECASE)
        )
        and not any(g.startswith("mcp:") for g in context.skill["grants"])
    ):
        raise InspectionError(
            "I couldn't identify the files for this review. What are their full paths?"
        )
