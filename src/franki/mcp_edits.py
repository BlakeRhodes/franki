"""In-memory evidence for edits through external MCP servers."""

import json
import re
from dataclasses import dataclass, field
from itertools import pairwise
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
MUTATION = re.compile(r"\b(create|delete|remove|send|execute)\b", re.IGNORECASE)
SELECTION = re.compile(
    r"\b(active|current|open|selected) (file|note|page|document|item|record|selection)\b",
    re.IGNORECASE,
)
IDENTITY = ("path", "filename", "file_path", "filePath", "uri", "id", "key")
UNVERIFIED = "I couldn't verify the change. Would you like me to check again?"
UNSAVED = (
    "I haven't saved that change. What should I change, where, and what should I leave as it is?"
)
RETRY_QUESTIONS = {
    "file_not_found": "I couldn't find the file. What's its full path?",
    "not_found": "I couldn't find the item. What's its exact name or ID?",
    "ambiguous_target": "Which item did you mean? Please give its full path or ID.",
    "heading_not_found": "I couldn't find that heading. How is it written in the document?",
    "target_not_found": "I couldn't find that section. What's its exact heading?",
    "ambiguous_section": "Which section did you mean? Please include its parent headings.",
}
ERRORS = {
    "stale_precondition": "The integration reports that the target changed since the last read.",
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
    if not hints or hints.destructive_hint or hints.read_only_hint is not True:
        return False
    name = words(tool.name)
    return not (MUTATION.search(name) or EDIT.match(name))


def advisory_reader(tool):
    """A read hint must not make general command runners or mixed tools advisory."""
    name = words(tool.name)
    fields = tool.input_schema.get("properties", {})
    return not (
        re.search(
            r"\b(?:run|shell|command|terminal|exec|eval|install|deploy|rename|move|"
            r"copy|build|refactor|commit|submit|propose|reset|upload|publish|apply)\b",
            name,
        )
        or EDIT.search(name)
        or set(fields) & {"command", "shell", "script", "write_paths", "expectedContent"}
    )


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
        self.pending = None
        diagnostic("verified")
        answer = f"I saved and verified {self.section or 'the requested values'} in {self.path}."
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
    """One turn, including any frozen approval continuation."""

    def __init__(self, task, text, servers):
        self.task = task
        self.text = text
        self.requested = bool(EDIT.search(text))
        self.problem = ""
        self.question = ""
        self.reads = {}
        self.matches = {}
        self.answer = ""
        self.correcting = False
        self.completed_change = False
        self.verified = False
        self.inspect_only = False
        self.input_details = ""
        self.reason = ""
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

    def introduction(self):
        t = self.task
        if not (
            t.sequential
            and t.headings
            and t.section
            and not self.details
            and not self.completed_change
        ):
            return ""
        if t.headings.count(t.section) != 1:
            return self.stop("Please specify a unique section path.", "ambiguous_section")
        sections = "\n".join(f"{i}. {name}" for i, name in enumerate(t.headings, 1))
        if (timing := current.get()) and not timing.chat and len(sections) > 350:
            sections = f"I found {len(t.headings)} sections."
        self.answer = f"{sections[:3000]}\nWhat details should I enter for {t.section}?"
        return self.answer

    def clarification(self, reason):
        if self.completed_change or self.task.pending or self.inspect_only:
            return ""
        return RETRY_QUESTIONS.get(reason, "")

    def stop(self, problem, reason):
        """End both model loops after an error."""
        self.problem = problem
        self.reason = reason
        self.question = self.clarification(reason)
        if self.question:
            self.answer = (
                f"I paused the edit. I can try again with a little more detail. {self.question}"
            )
        else:
            self.answer = "I stopped before making a change. " + problem
        diagnostic(reason)
        return self.answer

    def inspection(self):
        """Report current observations without attributing them to previous actions."""
        t = self.task
        findings = []
        for (server, path, heading), (_, _, payload, _) in self.reads.items():
            if t.server != server or not self.resolved(server, path):
                continue
            body = section_body(payload, heading)
            if not body and not (isinstance(payload, dict) and identity(payload) == path):
                continue
            t.path = path
            detail = heading or path
            if body:
                lines = body.splitlines()
                headers = [
                    ", ".join(cell.strip() for cell in line.strip().strip("|").split("|"))
                    for line, sep in pairwise(lines)
                    if "|" in line and "|" in sep and re.fullmatch(r"[ |:\t-]+", sep)
                ]
                if headers:
                    detail += " has columns " + " / ".join(dict.fromkeys(headers))[:200]
                # Quote only a short observed excerpt from a scoped section, never frontmatter.
                if heading:
                    excerpt = next(
                        (line.strip() for line in lines if line.strip() and "|" not in line), ""
                    )
                    if excerpt:
                        detail += f" — “{excerpt[:150]}”"
            elif isinstance(payload, dict):
                detail += " has fields " + ", ".join(payload)[:200]
            findings.append(detail[:450])
        if not findings:
            return self.stop(
                "I need a current read of the exact resource to resume.", "missing_read"
            )
        limit = 3 if (timing := current.get()) and not timing.chat else 12
        summary = ". ".join(findings[:limit])
        if len(findings) > limit:
            summary += f". I also checked {len(findings) - limit} more"
        self.answer = (
            f"I read {t.path}. {summary}. "
            "I can't verify any earlier edits from chat history. Which details should I check or update?"
        )
        return self.answer

    def context(self):
        t = self.task
        return json.dumps(
            {
                "server": t.server,
                "resource": t.path,
                "section": t.section,
                "objective": t.request[:1500],
                "details": self.input_details[:2000],
            }
        )

    def instructions(self):
        if not self.task.server:
            return ""
        if self.inspect_only:
            return (
                " Resume in read-only mode. Find the exact target and read its current contents. "
                "History is not evidence. Do not propose changes."
            )
        return (
            " Use the server's tool schema. Report the status it returns, including any "
            "pending review. For section interviews ask for one section at a time and "
            "preserve unrelated content. Never send private names to public search."
        )

    def needs_correction(self, answer):
        if self.answer or self.completed_change:
            return False
        if self.inspect_only:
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
        if path and not (isinstance(payload, dict) and "headings" in payload):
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

    def completed(self, server, tool, args, spec):
        """Optionally compare a completed replacement with a previously observed read."""
        t = self.task
        if t.server and t.server != server:
            return
        self.completed_change = True
        path = identity(args)
        heading = args.get("target", "")
        read = self.reads.get((server, path, heading)) if isinstance(heading, str) else None
        if not read or not EDIT.match(words(tool)) or args.get("operation", "replace") != "replace":
            return
        alias, params, old, read_schema = read
        fields = ()
        if isinstance(args.get("content"), str):
            expected = args["content"].strip("\r\n")
        else:
            keys = tuple(k for k in args if k not in IDENTITY and not k.endswith(("_id", "Id")))
            names = spec.get("readback_fields", {}).get(tool, {})
            fields = tuple(names.get(k, k) for k in keys)
            if (
                not fields
                or len(set(fields)) != len(fields)
                or not isinstance(old, dict)
                or not set(fields) <= old.keys()
            ):
                return
            expected = {field: args[k] for field, k in zip(fields, keys, strict=True)}
        t.pending = Check(alias, params, read_schema, digest(expected), fields, heading)
        t.server, t.path, t.section = server, path, heading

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
                self.verified = True
                self.problem = ""
                box.task.record(t.server, box.routes[check.alias][1], "verification", "verified")
                self.answer = t.verified()
                return
        self.reason = "unverified"
        box.task.record(t.server, "readback", "verification", "unverified")
        diagnostic("unverified")
        self.answer = UNVERIFIED
