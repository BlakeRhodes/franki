"""Resolve PyCharm's project argument locally, without exposing raw server errors."""

import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from franki.timing import current

MODULES = "get_project_modules"
MARKER = "Currently open projects: "
DISCOVERY_FAILED = "I couldn't verify the open PyCharm projects. Check the IDE and try again."
CLOSED = "There are no open PyCharm projects. Open the project in PyCharm and try again."
CHANGED = "The selected PyCharm project changed. Please choose the project again."
NO_ACCESS = "I need permission to list project modules before I can identify the PyCharm project."


def diagnostic(message):
    if timing := current.get():
        timing.event("mcp", f"Project selection · {message}")


def project_error(text):
    """Recognize only the IDE's two project selection diagnostics."""
    return isinstance(text, str) and (
        text.startswith("Unable to determine the target project for the current MCP tool call.")
        or re.match(r"^`projectPath`=`[^\n`]+` doesn't correspond to any open project\.", text)
        is not None
    )


def open_projects(result):
    if not result.is_error or len(result.content) != 1:
        return None
    text = getattr(result.content[0], "text", "")
    if len(text) > 65536 or not project_error(text):
        return None
    try:
        items = json.loads(text.partition(MARKER)[2])["projects"]
        if not isinstance(items, list) or len(items) > 64:
            return None
        paths = []
        for item in items:
            path = item["path"]
            if not isinstance(path, str) or not path.isprintable() or len(path) > 4096:
                return None
            root = PurePosixPath(path)
            if root.anchor != "/" or not root.name or ".." in root.parts or str(root) != path:
                return None
            if path not in paths:
                paths.append(path)
        return paths
    except (KeyError, TypeError, ValueError, RecursionError):
        return None


def label(path):
    return PurePosixPath(path).name


def named_target(text):
    """Conservatively distinguish an unmatched name/path from 'the current project'."""
    if re.search(r"(?:^|[\s`'\"])(?:/|~/|home/|[a-z]:[\\/])\S+", text, re.IGNORECASE):
        return True
    before = r"a|the|my|this|that|your|current|active|open|loaded|pycharm|list|show|check|inspect|which|what|our"
    after = (
        r"is|in|at|on|for|of|from|with|and|to|that|has|modules?|dependencies|files|directory|"
        r"structure|root|currently|open|loaded|using|please|do|are|can"
    )
    for match in re.finditer(r"(?:([\w.-]+)\s+)?\bproject\b(?:\s+([\w-]+))?", text.casefold()):
        left, right = match.groups()
        if (left and not re.fullmatch(before, left)) or (right and not re.fullmatch(after, right)):
            return True
    return bool(re.search(r"""\bproject\s+["'`]""", text, re.IGNORECASE))


def choice(text, paths):
    answer = text.strip().casefold().rstrip(".!?")
    answer = re.sub(r"^(?:use |choose |select )?(?:project |number |option )?", "", answer)
    numbers = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
    if answer in numbers:
        answer = str(numbers.index(answer) + 1)
    if re.fullmatch(r"[0-9]{1,2}", answer):
        index = int(answer) - 1
        return paths[index] if 0 <= index < len(paths) else None
    matches = [p for p in paths if answer in (p.casefold(), label(p).casefold())]
    return matches[0] if len(matches) == 1 else None


@dataclass
class Projects:
    selected: dict[str, str] = field(default_factory=dict)
    pending: str = ""
    options: list[str] = field(default_factory=list)
    request: str = ""

    def question(self):
        names = [label(p) for p in self.options]
        options = ", ".join(f"{i}. {name[:60]}" for i, name in enumerate(names[:10], 1))
        if len(names) > 10:
            options += f", and {len(names) - 10} more"
        if len({n.casefold() for n in names}) < len(names):
            return "Several PyCharm projects have the same name. Please give the full project path."
        return f"Which PyCharm project should I use? {options}."

    def answer(self, text):
        path = choice(text, self.options)
        if not path:
            return False
        self.selected[self.pending] = path
        self.pending = ""
        self.options = []
        return True

    def resolve(self, server, paths, request, supplied, reading):
        """A model guess cannot disambiguate projects or redirect a user's target."""
        if not paths:
            diagnostic("no projects")
            return None, CLOSED
        previous = self.selected.get(server)
        # An assistant wake word is not a choice between multiple projects.
        request = re.sub(r"^(?:hey |okay[, ]+)?franki[,!]+\s*", "", request, flags=re.IGNORECASE)
        named = [
            p
            for p in paths
            if re.search(
                r"(?<![\w/.-])" + re.escape(label(p)) + r"(?![\w/-]|\.\w)", request, re.IGNORECASE
            )
        ]
        explicit = [
            p
            for p in paths
            if re.search(r"(?<![\w/.-])" + re.escape(p) + r"(?![\w/-]|\.\w)", request)
        ]
        matches = explicit or named
        # A request naming a different root must never fall back to the sole open one.
        specific = named_target(request)
        selected = None
        if len(matches) == 1:
            selected = matches[0]
        elif not matches and not specific:
            if previous:
                selected = previous if previous in paths else None
            elif len(paths) == 1:
                selected = paths[0]
        if supplied and supplied != selected:
            if (
                not reading
                or not selected
                or supplied in paths
                or str(supplied).casefold() in request.casefold()
            ):
                selected = None
            else:
                diagnostic("correcting inferred path for read")
        if not selected:
            self.pending, self.options, self.request = server, paths, request
            diagnostic("ambiguous project" if len(paths) > 1 and not specific else "invalid target")
            return None, self.question()
        self.selected[server] = selected
        diagnostic("resolved")
        return selected, ""


def reason(problem):
    return {
        DISCOVERY_FAILED: "project_discovery_failed",
        NO_ACCESS: "project_discovery_denied",
        CLOSED: "no_open_project",
        CHANGED: "project_changed",
    }.get(problem, "project_choice_required")


class Resolver:
    """One discovery per live connection. A confirmation opens a fresh connection."""

    def __init__(self):
        self.tools = set()
        self.paths = {}

    async def probe(self, box, server):
        route = next(
            (
                (alias, session)
                for alias, (name, tool, session) in box.routes.items()
                if name == server
                and tool == MODULES
                and alias in self.tools
                and alias in box.readers
            ),
            None,
        )
        if route is None or box.policy.authorize(server, MODULES, {}) != "allow":
            return NO_ACCESS
        if box.is_current and not box.is_current():
            return DISCOVERY_FAILED
        if server in self.paths:
            return ""
        alias, session = route
        diagnostic("discovering open projects")

        def audit(status):
            return not box.audit or (
                box.audit.tool(server, MODULES, {}, decision="allow", status=status)
                and box.skill_event(alias, "allow", status)
            )

        if not audit("started"):
            return DISCOVERY_FAILED
        paths = None
        try:
            paths = open_projects(await session.call_tool(MODULES, {}))
        except Exception:  # noqa: BLE001 - never surface arbitrary server replies
            diagnostic("discovery failed")
        finally:
            audit("completed" if paths is not None else "failed")
        if paths is None:
            diagnostic("could not validate project list")
            return DISCOVERY_FAILED
        self.paths[server] = paths
        return ""

    async def bind(self, box, server, arguments, action, reading):
        error = await self.probe(box, server)
        if error:
            return error
        if box.is_current and not box.is_current():
            return DISCOVERY_FAILED
        paths = self.paths[server]
        supplied = arguments.get("projectPath")
        if action:
            if (
                supplied not in paths
                or box.task.projects.selected.get(server, supplied) != supplied
            ):
                return CHANGED
            return ""
        state = box.task.projects
        path, error = state.resolve(server, paths, box.request, supplied, reading)
        if error:
            return error
        if reading and not supplied:
            diagnostic("using discovered path for read")
        arguments["projectPath"] = path
        return ""
