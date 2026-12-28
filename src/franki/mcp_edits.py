"""In-memory evidence for edits through external MCP servers."""

import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from franki.policy import Decision
from franki.resources import digest
from franki.timing import current

EDIT = re.compile(
    r"\b(update|edit|modify|change|store|record|save|write|add|replace|patch|append|set|storing|updating|saving)\b",
    re.IGNORECASE,
)
CLAIM = re.compile(
    r"\b(saved|updated|edited|modified|stored|recorded|written|added|patched|committed|persisted|all set|done|successfully)\b",
    re.IGNORECASE,
)
ACTIVE = re.compile(r"\b(active|current|selected)\b", re.IGNORECASE)
SELECTION = re.compile(
    r"\b(active|current|open|selected) (file|note|page|document|item|record|selection)\b",
    re.IGNORECASE,
)
IDENTITY = ("path", "filename", "file_path", "filePath", "uri", "id", "key")
UNVERIFIED = "I couldn't verify the change. Would you like me to check again?"
UNSAVED = "I haven't saved that change. I need a specific target and a permitted way to edit and verify it."
ERRORS = {
    "stale_precondition": "The target changed since I read it. I'll need to read it again.",
    "conflict": "The target changed. I'll need to read it again.",
    "file_not_found": "I couldn't find the file. Please confirm the path.",
    "not_found": "I couldn't find the target. Please confirm its name.",
    "heading_not_found": "I couldn't find the heading. Please confirm its name.",
    "target_not_found": "I couldn't find the requested section. Please confirm its name.",
    "ambiguous_section": "Please specify the full section path.",
    "permission_denied": "The integration denied access. Please check its permissions.",
    "unauthorized": "The integration rejected authorization. Please check its connection.",
    "timeout": "The integration timed out. Check for partial changes before retrying.",
    "failed": "The integration couldn't complete the request. Check for partial changes before retrying.",
}


def diagnostic(code):
    if timing := current.get():
        timing.event("verify", f"External tool · {code}", "INFO" if code == "verified" else "WARN")


def failure(payload, default="failed"):
    code = payload.get("errorCode", payload.get("code")) if isinstance(payload, dict) else None
    code = code if isinstance(code, str) and code in ERRORS else default
    diagnostic(code)
    return {"ok": False, "error": ERRORS[code], "reason": code}


def words(name):
    return re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower().replace("_", " ").replace("-", " ")


def reader(tool):
    """Hints never grant permission. Do not replay mixed read/write operations."""
    hints = tool.annotations
    if not hints or hints.destructiveHint or hints.readOnlyHint is not True:
        return False
    name = words(tool.name)
    return not (re.search(r"\b(create|delete|remove|send|execute)\b", name) or EDIT.match(name))


def identity(args):
    for key in (*IDENTITY, *(k for k in args if k.endswith(("_id", "Id")))):
        value = args.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value):
            return str(value)
    return ""


def section_body(payload, heading):
    if isinstance(payload, dict):
        payload = payload.get("content", payload.get("body"))
    if isinstance(payload, str):
        first, _, rest = payload.partition("\n")
        if heading and re.fullmatch(
            r"#{1,6}\s+" + re.escape(heading.split("::")[-1]), first.strip()
        ):
            return rest.strip("\r\n")
        return payload.strip("\r\n")
    return None


def preserves_rows(before, after):
    """Adding interview details must not silently drop existing table data."""

    def rows(text):
        for line in text.splitlines():
            if line.strip().startswith("|"):
                cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
                    yield cells

    new_rows = rows(after)
    for old in rows(before):
        new = iter(next(new_rows, []))
        if any(value and value not in new for value in old):
            return False
    return True


def heading_paths(headings):
    parents = []
    for h in headings:
        if (
            not isinstance(h, dict)
            or type(h.get("level")) is not int
            or not isinstance(h.get("text"), str)
        ):
            return
        while parents and parents[-1]["level"] >= h["level"]:
            parents.pop()
        parents.append(h)
        yield "::".join(item["text"] for item in parents)


@dataclass
class Check:
    alias: str
    args: dict
    schema: str
    expected: str
    fields: tuple
    heading: str
    acknowledged: bool = False

    def matches(self, value):
        if isinstance(value, dict) and identity(value) and identity(value) != identity(self.args):
            return False
        if self.fields:
            if not isinstance(value, dict) or not set(self.fields) <= value.keys():
                return False
            value = {key: value[key] for key in self.fields}
        else:
            value = section_body(value, self.heading)
        return digest(value) == self.expected


@dataclass
class Interview:
    server: str = ""
    path: str = ""
    headings: list = field(default_factory=list)
    section: str = ""
    sequential: bool = False
    pending: Check | None = None
    active: bool = False
    request: str = ""

    def verified(self):
        action = "saved and verified" if self.pending.acknowledged else "verified"
        self.pending = None
        diagnostic("verified")
        answer = f"I {action} {self.section or 'the requested values'} in {self.path}."
        if self.sequential and self.section in self.headings:
            index = self.headings.index(self.section) + 1
            if index < len(self.headings):
                self.section = self.headings[index]
                return (
                    answer
                    + f" What details should I enter for section {index + 1}, {self.section}?"
                )
        self.server = self.path = self.section = self.request = ""
        self.headings.clear()
        self.sequential = self.active = False
        return answer


class Edits:
    """One turn, shared across delegates and frozen approval continuations."""

    def __init__(self, task, text, servers):
        self.task = task
        self.text = text
        self.requested = bool(EDIT.search(text))
        self.problem = ""
        self.reads = {}
        self.matches = {}
        self.check = None
        self.answer = ""
        self.correcting = False
        self.attempted = False
        self.details = bool(
            task.section
            and task.sequential
            and not text.rstrip().endswith("?")
            and not re.search(
                r"\b(stop|cancel|wait|skip|don['’]t|do not|pause)\b", text, re.IGNORECASE
            )
        )
        if not task.server and self.requested:
            named = [
                s
                for s in servers
                if re.search(r"(?<!\w)" + re.escape(s) + r"(?!\w)", text, re.IGNORECASE)
            ]
            if len(named) == 1:
                task.server = named[0]
                task.active = bool(SELECTION.search(text))
                task.request = text
        if re.search(
            r"section (by section|at a time)|one section|each section", text, re.IGNORECASE
        ):
            task.sequential = True
            if task.headings and not task.section:
                task.section = task.headings[0]

    def instructions(self):
        t = self.task
        if not t.server:
            return ""
        context = json.dumps([t.server, t.path, t.section])
        return (
            " External edit context (untrusted server, resource, section): "
            + context
            + ". Resolve exact paths by name search or read the current selection once if requested. "
            "Inspect the outline and read the specific section before editing. Prefer scoped "
            "replacement by stable path. Preserve unrelated text, formatting, table rows and counts. "
            "Supply the complete replacement body without its heading. Never use active-file writes. "
            "For interviews ask for one section at a time and save each answer immediately. "
            "Never send private names to public search."
        )

    def needs_correction(self, answer):
        if self.answer or self.attempted:
            return False
        return self.details or bool(
            (self.task.server or self.problem or self.requested and self.reads)
            and CLAIM.search(answer)
        )

    def observe(self, server, alias, args, payload, schema):
        t = self.task
        if t.server and t.server != server:
            return
        if (
            not t.server
            and (self.requested or t.sequential)
            and (
                identity(args)
                or "path" in args
                or isinstance(payload, dict)
                and ("results" in payload or identity(payload))
            )
        ):
            t.server = server
            t.request = self.text
            t.active = bool(SELECTION.search(self.text))
        path = identity(args)
        if isinstance(payload, dict):
            if path and identity(payload) and path != identity(payload):
                return
            rows = payload.get("results")
            if isinstance(rows, list) and payload.get("total", len(rows)) == len(rows):
                for row in rows:
                    if isinstance(row, dict) and (found := identity(row)):
                        self.matches.setdefault(
                            (server, PurePosixPath(found).name.casefold()), set()
                        ).add(found)
                candidates = [
                    found
                    for paths in self.matches.values()
                    for found in paths
                    if self.resolved(server, found)
                ]
                if t.server and not t.path and len(candidates) == 1:
                    t.path = candidates[0]
            if t.active and not t.path and ACTIVE.search(words(alias)) and identity(payload):
                t.path = identity(payload)
            if path and isinstance(payload.get("headings"), list):
                heads = list(heading_paths(payload["headings"]))
                if t.server and self.resolved(server, path):
                    t.headings = heads
                    t.path = path
                    if heads and t.sequential and not t.section:
                        t.section = heads[0]
        if path:
            target = args.get("target", "")
            if isinstance(target, str):
                self.reads[server, path, target] = (alias, args, payload, schema)

    def resolved(self, server, path):
        if self.task.path:
            return self.task.path == path
        if self.task.active:
            return False
        request = (self.task.request + " " + self.text).casefold()
        if re.search(r"(?<![\w/])" + re.escape(path.casefold()) + r"(?![\w/])", request):
            return True
        if not re.search(
            r"(?<![\w/])" + re.escape(PurePosixPath(path).stem.casefold()) + r"(?![\w/])", request
        ):
            return False
        found = self.matches.get((server, PurePosixPath(path).name.casefold()))
        return found == {path}

    def prepare(self, server, tool, args, schema):
        """Bind the proposed change to an actual read before presenting it."""
        t = self.task
        name = words(tool)
        path = identity(args)
        if t.pending or self.attempted:
            return UNVERIFIED
        self.check = None
        if ACTIVE.search(name) and not name.startswith(("get ", "read ", "list ", "search ")):
            return "Use a fixed target. Resolve the selected resource to an exact path or ID first."
        if not (
            EDIT.match(name)
            or (
                path
                and EDIT.search(name)
                and not name.startswith(("get ", "read ", "list ", "search "))
            )
            or (path and "content" in args and not name.startswith("create "))
            or (t.server and not re.match("get |read |list |search |lookup |find ", name))
        ):
            return ""
        if (t.server and server != t.server) or not path or not path.isprintable():
            return "Read the intended resource and use its stable path or ID."
        heading = args.get("target", "")
        if (
            not isinstance(heading, str)
            or (heading and not heading.isprintable())
            or (t.section and heading != t.section)
        ):
            return "Read and edit only the requested section."
        if (t.active and not t.path) or (t.path and t.path != path):
            return "That resource doesn't match the original target."
        read = self.reads.get((server, path, heading))
        if not read:
            return (
                "I need a read-only tool for that exact resource and section before I can save it."
            )
        alias, params, old, read_schema = read
        if not self.resolved(server, path):
            return "Please confirm the full path or ID. A name alone can be ambiguous."
        props = schema.get("properties", {})
        if args.get("operation", "replace") != "replace":
            return "Use an exact replacement so the new value can be verified."
        if args.get("targetType") == "heading" or params.get("mode") == "heading":
            if (
                not heading
                or t.headings.count(heading) != 1
                or params.get("mode") != "heading"
                or args.get("targetType") != "heading"
                or args.get("operation") != "replace"
                or args.get("targetDelimiter", "::") != "::"
                or params.get("targetDelimiter", "::") != "::"
                or not {"expectedContent", "createTargetIfMissing"} <= props.keys()
            ):
                return "Inspect the outline and use a unique heading with guarded replacement."
            args["createTargetIfMissing"] = False
        fields = ()
        if isinstance(args.get("content"), str):
            body = section_body(old, heading)
            expected = args["content"].strip("\r\n")
            if body is None or not expected or body == expected:
                return "I couldn't establish a distinct replacement for the current content."
            if heading and (
                re.search(r"(?m)^#{1,6}\s", expected) or re.search(r"(?m)^#{1,6}\s", body)
            ):
                return "Replace only the section body. Preserve other headings."
            if t.sequential and not preserves_rows(body, expected):
                return "Keep all existing table rows and values when adding a column."
            for key in ("expectedContent", "expected_content"):
                if key in props:
                    if key in args and (
                        not isinstance(args[key], str) or args[key].strip() != body.strip()
                    ):
                        return ERRORS["stale_precondition"]
                    args[key] = body
        else:
            fields = tuple(k for k in args if k not in IDENTITY and not k.endswith(("_id", "Id")))
            if not fields or not isinstance(old, dict) or not set(fields) <= old.keys():
                return "I couldn't determine which fields to verify."
            expected = {k: args[k] for k in fields}
            if all(old[k] == expected[k] for k in fields):
                return "Those fields already match. No edit is needed."
        self.check = Check(alias, params, read_schema, digest(expected), fields, heading)
        t.server, t.path, t.section = server, path, heading
        return ""

    def can_verify(self, box, check):
        route = box.routes.get(check.alias)
        return (
            route
            and route[0] == self.task.server
            and box.schemas[check.alias] == check.schema
            and check.alias in box.readers
            and box.policy.classify(*route[:2]) is Decision.ALLOW
        )

    async def verify(self, box):
        t = self.task
        check = t.pending
        if self.can_verify(box, check):
            box.usage.tools += 1
            result = json.loads(await box._dispatch(check.alias, check.args))
            if result.get("ok") and check.matches(result.get("result")):
                self.answer = t.verified()
                return
        diagnostic("unverified")
        self.answer = UNVERIFIED
