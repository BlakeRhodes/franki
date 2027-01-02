"""Volatile, local evidence. Never infer a file from a model answer or a tool's prose."""

import hashlib
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from franki import verification
from franki.storage import fingerprint


def local_identity(path):
    try:
        if path.is_absolute() and ".." not in path.parts and (st := verification.info(path)):
            if stat.S_ISDIR(st.st_mode):
                return fingerprint(st)[:2]
            if stat.S_ISREG(st.st_mode):
                return fingerprint(st)
    except (ValueError, OSError):
        pass


@dataclass
class Artifact:
    path: Path
    identity: tuple
    server: str
    recording: str
    verified: bool
    digest: bytes | None = None

    @property
    def directory(self):
        return len(self.identity) == 2

    @property
    def folder(self):
        return self.path if self.directory else self.path.parent

    def current(self):
        observed = local_identity(self.path)
        if observed == self.identity:
            return True
        # IDEs can finalize timestamps after returning success. Only refresh
        # metadata on the same inode after comparing every expected byte.
        if self.digest and observed and observed[:3] == self.identity[:3]:
            try:
                actual = verification.read(
                    self.path, verification.Budget(), raw=True, expected=observed
                )
                if hashlib.sha256(actual).digest() == self.digest:
                    self.identity = observed
                    return True
            except (OSError, verification.Limit):
                pass
        return False

    def context(self):
        return {
            "path": str(self.path),
            "source": self.server,
            "contents_verified": self.verified,
            "directory": self.directory,
        }


@dataclass
class Artifacts:
    recent: list[Artifact] = field(default_factory=list)
    folder: str = ""

    def observe(self, path, server, recording, verified=False, expected=None):
        identity = local_identity(path)
        if not identity or (expected and list(identity) != expected):
            return
        item = Artifact(path, identity, server, recording, verified)
        self.recent = [item, *(a for a in self.recent if a.path != path)][:16]
        self.folder = str(item.folder)
        return item

    def computer(self, result, recording):
        report = result.get("verification", {})
        states = report.get("states", {})
        for key in ("created", "modified"):
            for name in result.get(key, ()):
                checks = [c for c in report.get("checks", ()) if c["target"] == name]
                verified = any(
                    c["check"]
                    in {
                        "content_matches",
                        "exact_text",
                        "destination_matches_source",
                        "matches_archive_member",
                        "archive_contents",
                        "csv_rows",
                    }
                    for c in checks
                ) and all(c["passed"] for c in checks)
                self.observe(Path(name), "computer", recording, verified, states.get(name))
        # Keep an invalid identity as a tombstone. A follow-up must not silently
        # fall back to an older output when the latest one has disappeared.
        moved = {c["source"] for c in report.get("checks", ()) if c.get("source") and c["passed"]}
        self.recent = [a for a in self.recent if str(a.path) not in moved]
        for name in result.get("removed", ()):
            for item in self.recent:
                if item.path == Path(name):
                    item.identity = ()

    def integration(self, server, name, args, recording, project):
        if not project or name not in {"apply_patch", "reformat_file"}:
            item = self.ide(server, name, args, recording, project)
            return [item] if item else []
        if name == "apply_patch":
            patch = args.get("input", args.get("patch"))
            paths = (
                re.findall(
                    r"^(?:\*\*\* (?:Add File|Update File|Move to): |\+\+\+ (?:b/)?)([^\n]+)$",
                    patch,
                    re.MULTILINE,
                )
                if isinstance(patch, str)
                else []
            )
        else:
            paths = args.get("files", [])
        if not isinstance(paths, list):
            return []
        return [
            item
            for path in paths[:16]
            if (item := self.ide(server, "edit_file", {"path": path}, recording, project))
        ]

    def ide(self, server, name, args, recording, project):
        if name not in {
            "create_new_file",
            "create_file",
            "write_file",
            "edit_file",
            "replace_text_in_file",
            "replace_file_text_by_path",
            "update_file",
        }:
            return
        value = next(
            (
                args[k]
                for k in ("pathInProject", "filePath", "path", "file_path")
                if isinstance(args.get(k), str) and args[k]
            ),
            None,
        )
        if not value:
            return
        path = Path(value)
        if project:
            root = Path(project)
            path = root / path
            if not path.is_relative_to(root):
                return
        item = self.observe(path, server, recording)
        if not item or item.directory:
            return
        if name in {"create_new_file", "create_file", "write_file"}:
            text = args.get("text", args.get("content", args.get("fileText")))
            if isinstance(text, str):
                item.verified = verification.matches_text(path, text, item.identity)
                if item.verified:
                    item.digest = hashlib.sha256(text.encode()).digest()
        return item

    def candidates(self, request):
        text = request.casefold()
        items = self.recent
        explicit = [
            a
            for a in items
            if re.search(
                r"""(?:^|[\s"'`])""" + re.escape(str(a.path)) + r"""(?=[\s"'`]|[.!?,]?$)""", request
            )
        ]
        if explicit:
            return explicit
        named = [a for a in items if a.path.name.casefold() in text.rstrip(".!?").split()]
        if named:
            return named
        if re.search(r"https?://|(?:^|\s)[~/]", request):
            return []
        if re.search(r"\b(?:directory|folder)\b", text):
            items = [a for a in items if a.directory]
        elif re.search(r"\b(?:server|browser|website|site|webpage|html)\b", text):
            pages = [a for a in items if a.path.suffix.lower() in {".html", ".htm"}]
            items = pages or [a for a in items if a.directory]
        elif re.search(r"\bpdf\b", text):
            items = [a for a in items if a.path.suffix.lower() == ".pdf"]
        elif re.search(r"\b(?:run|launch) (?:it|that|this|the script)\b", text):
            items = [
                a for a in items if a.path.suffix.lower() in {".py", ".sh", ".js", ".html", ".htm"}
            ] or items
        elif not re.search(r"\b(?:it|that|this|made|created|built|file|result|output)\b", text):
            return []
        if not items:
            return []
        batch = [a for a in items if a.recording == items[0].recording]
        files = [a for a in batch if not a.directory]
        pages = [a for a in files if a.path.suffix.lower() in {".html", ".htm"}]
        return pages or files or batch
