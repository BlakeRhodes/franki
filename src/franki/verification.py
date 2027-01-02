"""Bounded, read-only evidence for the built-in shell. Never execute a proposed check."""

import ast
import csv
import gzip
import hashlib
import io
import os
import re
import stat
import tarfile
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from time import monotonic

import jsonschema

from franki.shell import (
    SUBSTITUTION,
    actions,
    archive_args,
    compiler_jar,
    literal_path,
    operands,
    python_outputs,
    word,
)
from franki.storage import fingerprint

TEXT = {"type": "string", "maxLength": 4096}
STRINGS = {"type": "array", "items": TEXT, "minItems": 1, "maxItems": 128}
SCHEMA = {
    "type": "array",
    "description": "Additional checks for literal outputs. Use paths relative to working_directory. For scripts also set write_paths. Include exact_text with final newlines, archive required_members and exclude globs, or csv_headers and csv_rows (data only) when known.",
    "minItems": 1,
    "maxItems": 32,
    "items": {
        "type": "object",
        "required": ["path"],
        "minProperties": 2,
        "additionalProperties": False,
        "properties": {
            "path": {**TEXT, "minLength": 1, "pattern": "^[^\\u0000]+$"},
            "exact_text": {"type": "string", "maxLength": 8 * 1024 * 1024},
            "required_members": STRINGS,
            "exclude": STRINGS,
            "csv_headers": STRINGS,
            "csv_rows": {"type": "array", "items": STRINGS, "maxItems": 512},
            "csv_row_count": {"type": "integer", "minimum": 0},
        },
    },
}
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)


def validate(specs):
    if not VALIDATOR.is_valid(specs):
        raise ValueError("Invalid output verification.")
    for spec in specs:
        Path(spec["path"]).expanduser()


class Limit(Exception):
    """Cannot establish the result within the local inspection budget."""


SMALL = 256 * 1024
MAX_ARCHIVE = 8 * 1024 * 1024
MAX_EXPANDED = 32 * 1024 * 1024
MAX_FILES = 1024
SECONDS = 2


@dataclass
class Budget:
    deadline: float = field(default_factory=lambda: monotonic() + SECONDS)
    remaining: int = 128 * 1024 * 1024
    entries: int = MAX_FILES

    def spend(self, size=0, entries=0):
        self.remaining -= size
        self.entries -= entries
        if self.remaining < 0 or self.entries < 0 or monotonic() > self.deadline:
            raise Limit


@contextmanager
def directory(path):
    # Anchor each component to its parent, including when names are replaced mid-check.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def info(path):
    try:
        with directory(path.parent) as parent:
            return os.stat(path.name or ".", dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def content(stream, size, budget, *, raw=False):
    budget.spend(size)
    if size < 0 or size > 64 * 1024 * 1024 or (raw and size > MAX_ARCHIVE):
        raise Limit
    if raw or size <= SMALL:
        data = stream.read(size + 1)
        if len(data) != size:
            raise Limit
        return data
    digest = hashlib.sha256()
    while size:
        budget.spend()
        block = stream.read(min(SMALL, size))
        if not block:
            raise Limit
        size -= len(block)
        digest.update(block)
    return digest.hexdigest()


def read(path, budget, *, raw=False, link=False, expected=None):
    before = info(path)
    if before is None:
        raise FileNotFoundError
    if expected is not None and fingerprint(before) != expected:
        raise Limit
    with directory(path.parent) as parent:
        if link and stat.S_ISLNK(before.st_mode):
            return ("link", os.readlink(path.name, dir_fd=parent))
        if not stat.S_ISREG(before.st_mode):
            raise Limit
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if fingerprint(os.fstat(fd)) != fingerprint(before):
                raise Limit
            data = content(stream, before.st_size, budget, raw=raw)
    after = info(path)
    if not after or fingerprint(after) != fingerprint(before):
        raise Limit
    return data


def matches_text(path, text, expected):
    """Compare exact bytes under the same identity and budget as shell verification."""
    if len(text) > MAX_ARCHIVE:
        return False
    try:
        data = text.encode()
        return (
            len(data) <= MAX_ARCHIVE and read(path, Budget(), raw=True, expected=expected) == data
        )
    except (OSError, Limit, ValueError):
        return False


def children(path, budget):
    with directory(path) as parent:
        fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent)
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    budget.spend(entries=1)
                    yield path / entry.name
        finally:
            os.close(fd)


def excluded(name, patterns):
    return any(fnmatchcase(name, p) or fnmatchcase(Path(name).name, p) for p in patterns)


def tree(path, name, patterns, budget):
    if excluded(name, patterns):
        return
    st = info(path)
    if not st:
        raise FileNotFoundError
    if stat.S_ISDIR(st.st_mode):
        if len(path.parts) > 100:
            raise Limit
        for child in children(path, budget):
            yield from tree(child, str(Path(name) / child.name), patterns, budget)
    else:
        yield name, read(path, budget)


def members(path, budget, selected=None, *, jar=False):
    """Read regular members only. Never unpack a path or follow an archive link."""
    data = read(path, budget, raw=True)
    result = {}
    expanded = 0

    def add(name, size, stream):
        nonlocal expanded
        expanded += size
        if expanded > MAX_EXPANDED:
            raise Limit
        if name in result or name.startswith("/") or ".." in Path(name).parts:
            raise ValueError
        with stream:
            result[name] = content(stream, size, budget, raw=jar)

    if jar or path.suffix.lower() == ".zip" or data.startswith(b"PK"):
        # A Kotlin runtime bundles thousands of small classes. Retain the
        # same compressed, expanded, total byte and time limits.
        limit = 4096 if jar else MAX_FILES
        if data.count(b"PK\x01\x02") > limit:
            raise Limit
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if len(archive.filelist) > limit:
                raise Limit
            for item in archive.infolist():
                budget.spend(entries=0 if jar else 1)
                if item.is_dir() or (selected and item.filename != selected):
                    continue
                if stat.S_ISLNK(item.external_attr >> 16):
                    raise ValueError
                if item.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    raise Limit
                add(item.filename, item.file_size, archive.open(item))
    else:
        if data.startswith(b"\x1f\x8b") or path.name.endswith((".tar.gz", ".tgz")):
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                data = stream.read(MAX_EXPANDED + 1)
                if len(data) > MAX_EXPANDED:
                    raise Limit
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for item in archive:
                budget.spend(entries=1)
                name = item.name.removeprefix("./")
                if item.isdir() or (selected and name != selected):
                    continue
                if not item.isfile() or item.sparse:
                    raise ValueError
                add(name, item.size, archive.extractfile(item))
    return result


def literal_output(node, name, args):
    """Only predict the small, unambiguous subset of shell formatting we understand."""
    if name == "cat" and not args and node.parent.type == "redirected_statement":
        for redirect in node.parent.named_children:
            if redirect.type == "heredoc_redirect" and redirect.text.startswith((b"<<'", b'<<"')):
                return next((n.text for n in redirect.children if n.type == "heredoc_body"), None)
    if name not in {"printf", "echo"} or any(
        a.type != "raw_string" and re.search(rb"[$\x60*?{}\[]", a.text) for a in args
    ):
        return None
    values = [word(a) for a in args]
    if name == "echo":
        if any("\\" in v for v in values) or (values and values[0].startswith("-")):
            return None
        return (" ".join(values) + "\n").encode()
    if not values or values[0].startswith("-"):
        return None
    fmt, *values = values
    if re.search(r"\\(?![nrt\\])|%(?!s)", fmt):
        return None
    if fmt.count("%s") == 1 and len(values) > 1 and len(fmt) * len(values) <= SMALL:
        fmt *= len(values)
    if fmt.count("%s") != len(values):
        return None
    fmt = re.sub(r"\\([nrt\\])", lambda m: {"n": "\n", "r": "\r", "t": "\t", "\\": "\\"}[m[1]], fmt)
    return (fmt % tuple(values)).encode()


@dataclass
class Output:
    operation: str
    path: Path
    source: Path | None = None
    expected: object = None
    patterns: list = field(default_factory=list)
    specs: list = field(default_factory=list)
    checks: list = field(default_factory=list)
    unavailable: bool = False
    hint: bool = False

    def check(self, name, passed, detail=""):
        item = {
            "check": name,
            "passed": passed,
            "target": str(self.path),
            "operation": self.operation,
        }
        if detail:
            item["detail"] = detail[:256]
        self.checks.append(item)

    def archive(self, budget):
        actual = members(self.path, budget)
        sources = self.expected if self.operation == "archive" else None
        required = set(sources or {})
        patterns = list(self.patterns)
        for spec in self.specs:
            required.update(spec.get("required_members", []))
            patterns.extend(spec.get("exclude", []))
        unwanted = next((n for n in actual if excluded(n, patterns)), None)
        missing = sorted(required - actual.keys())
        self.check(
            "archive_exclusions", unwanted is None, f"still contains {unwanted}" if unwanted else ""
        )
        self.check("required_members", not missing, f"is missing {missing[0]}" if missing else "")
        if sources is not None:
            self.check("archive_contents", actual == sources)
        elif not required:
            self.check("archive_contents", None)

    def csv(self, budget):
        data = read(self.path, budget, raw=True)
        rows = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        header = next(rows, [])
        expected_rows = [s["csv_rows"] for s in self.specs if "csv_rows" in s]
        valid = bool(header)
        matches = True
        count = 0
        for row in rows:
            budget.spend(entries=1)
            valid &= len(row) == len(header)
            matches &= all(
                count < len(expected) and row == expected[count] for expected in expected_rows
            )
            count += 1
        self.check("csv_format", valid)
        for spec in self.specs:
            if "csv_headers" in spec:
                self.check("csv_headers", header == spec["csv_headers"])
            if "csv_row_count" in spec:
                self.check("csv_row_count", count == spec["csv_row_count"])
        if expected_rows:
            self.check("csv_rows", matches and all(len(rows) == count for rows in expected_rows))
        elif self.expected is None and not any("exact_text" in s for s in self.specs):
            self.check("review_csv_rows", None)

    def inspect(self, budget):
        st = info(self.path)
        if self.operation == "delete":
            self.check("target_removed", st is None)
            return
        if self.operation == "move":
            self.check("source_removed", info(self.source) is None)
            self.checks[-1]["source"] = str(self.source)
        if self.operation == "mkdir":
            self.check("directory_exists", bool(st and stat.S_ISDIR(st.st_mode)))
            return
        if not st:
            self.check("destination_exists", False)
            return
        if self.unavailable:
            self.check("original_contents", None)
        moving_link = self.operation == "move" and isinstance(self.expected, tuple)
        if not moving_link and not stat.S_ISREG(st.st_mode):
            self.check("regular_file", None if stat.S_ISLNK(st.st_mode) else False)
            return
        self.check("destination_exists", True)
        if self.operation == "archive":
            self.archive(budget)
        elif self.operation == "compile":
            self.check("compiler_output_changed", identity(self.path) != self.expected)
            files = members(self.path, budget, jar=True)
            manifest = files.get("META-INF/MANIFEST.MF", b"")
            classes = {p for p in files if p.endswith(".class")}
            self.check(
                "jar_classes",
                bool(classes)
                and manifest.startswith(b"Manifest-Version:")
                and all(files[p].startswith(b"\xca\xfe\xba\xbe") for p in classes),
            )
            main = re.search(rb"(?im)^Main-Class: ([^\r\n]+)", manifest)
            if main:
                self.check(
                    "jar_entry_point", main[1].decode().replace(".", "/") + ".class" in classes
                )
        elif self.expected is not None:
            label = {
                "move": "destination_matches_source",
                "copy": "destination_matches_source",
                "extract": "matches_archive_member",
            }.get(self.operation, "content_matches")
            expected = self.expected
            if isinstance(expected, bytes) and len(expected) > SMALL:
                expected = hashlib.sha256(expected).hexdigest()
            self.check(label, read(self.path, budget, link=moving_link) == expected)
            if self.operation == "copy":
                self.check("source_preserved", read(self.source, budget) == self.expected)
        if self.operation != "archive" and any(
            "required_members" in s or "exclude" in s for s in self.specs
        ):
            self.archive(budget)
        if self.path.suffix.lower() in {".py", ".pyw"} and not moving_link:
            if st.st_size > SMALL:
                self.check("python_syntax", None)
            else:
                try:
                    ast.parse(read(self.path, budget, raw=True))
                except (SyntaxError, ValueError, RecursionError, OverflowError):
                    self.check("python_syntax", False)
                else:
                    self.check("python_syntax", True)
        texts = [s["exact_text"] for s in self.specs if "exact_text" in s]
        if texts:
            actual = read(self.path, budget, raw=True)
            self.check("exact_text", all(actual == text.encode() for text in texts))
        if self.operation == "csv" or any(k.startswith("csv_") for s in self.specs for k in s):
            self.csv(budget)
        elif (
            self.expected is None
            and not texts
            and not self.unavailable
            and self.operation not in {"touch", "archive", "compile"}
        ):
            self.check("review_contents", None)


def expand(arg, folder, budget):
    path = literal_path(arg, folder)
    if path:
        yield path
        return
    # One directory of literal globbing, never recursive or computed expressions.
    value = word(arg)
    if (
        not folder
        or arg.type != "word"
        or re.search(r"[$\x60?*{}\[]", os.path.dirname(value))
        or "$" in value
    ):
        raise Limit
    pattern = Path(value).expanduser()
    for child in children(folder / pattern.parent, budget):
        if child.name.startswith(".") and not pattern.name.startswith("."):
            continue
        if fnmatchcase(child.name, pattern.name):
            yield child


def redirect(folder, node, previous, budget):
    target = literal_path(node.child_by_field_name("destination"), folder)
    if target is None or not any(c.type in {">", ">|", ">>", "&>"} for c in node.children):
        return
    if target in (Path("/dev/null"), Path("/dev/stdout"), Path("/dev/stderr")):
        return
    output = Output("write", target)
    if previous is None:
        return output
    command, name, args = previous
    paths = list(operands(args))
    append = any(c.type == ">>" for c in node.children)
    if (
        name == "unzip"
        and len(paths) == 2
        and any(a.text.startswith(b"-") and b"p" in a.text for a in args)
        and not append
    ):
        output.operation = "extract"
        source = literal_path(paths[0], folder)
        member = word(paths[1])
        if source:
            output.expected = members(source, budget, member).get(member)
            if output.expected is None:
                output.check("archive_member_exists", False)
    elif (
        name == "cat"
        and len(paths) == 1
        and not append
        and (source := literal_path(paths[0], folder))
    ):
        output.operation, output.source = "copy", source
        output.expected = read(source, budget)
    else:
        output.expected = literal_output(command, name, args)
        if append and output.expected is not None and info(target):
            output.expected = read(target, budget, raw=True) + output.expected
            output.operation = "edit"
    return output


def infer(plan, budget):
    previous = None
    directories = set()
    redirected = {}
    for folder, node, name, args in actions(plan.command, plan.folder):
        budget.spend()
        if node.type == "file_redirect":
            if output := redirect(folder, node, previous, budget):
                redirected[output.path] = output
                yield output
            continue
        previous = node, name, args
        paths = list(operands(args))
        if name in {"python", "python3"}:
            for path, expected in python_outputs(node, args, folder):
                # A literal new file can be checked directly. An overwrite also
                # needs review of what was preserved, unless exact_text was supplied.
                if path and expected is not None and not info(path):
                    yield Output("write", path, expected=expected)
        elif jar := compiler_jar(name, args, folder):
            yield Output("compile", jar, expected=identity(jar))
        elif archive := archive_args(name, args):
            target, sources, patterns = archive
            dest = literal_path(target, folder)
            if not dest:
                raise Limit
            output = Output("archive", dest, patterns=patterns)
            yield output
            if not folder or not sources:
                raise Limit
            files = {}
            for directory_arg, arg in sources:
                base = literal_path(directory_arg, folder) if directory_arg else folder
                if not base:
                    raise Limit
                for path in expand(arg, base, budget):
                    name_in_archive = (
                        str(path.relative_to(base))
                        if not word(arg).startswith(("/", "~", "$")) and path.is_relative_to(base)
                        else str(path).lstrip("/")
                    )
                    files.update(tree(path, name_in_archive, patterns, budget))
            output.expected = files
        elif name in {"cp", "mv"} and len(paths) >= 2:
            dest = literal_path(paths[-1], folder)
            if not dest:
                raise Limit
            st = info(dest)
            into = (
                dest in directories
                or (st and stat.S_ISDIR(st.st_mode))
                or word(paths[-1]).endswith("/")
            )
            for arg in paths[:-1]:
                for source in expand(arg, folder, budget):
                    target = dest / source.name if into else dest
                    output = Output("move" if name == "mv" else "copy", target, source)
                    yield output
                    # For an atomic replacement the temporary source doesn't
                    # exist until the shell runs. Its content check follows it.
                    if name == "mv" and source in redirected:
                        output.expected = redirected.pop(source).expected
                    else:
                        output.expected = read(source, budget, link=name == "mv")
        elif name in {"mkdir", "touch", "rm", "unlink", "rmdir", "sed"}:
            if name == "sed":
                if not any(a.text.startswith((b"-i", b"--in-place")) for a in args):
                    continue
                paths = paths[1:]
            for arg in paths:
                path = literal_path(arg, folder)
                if not path:
                    raise Limit
                if name == "mkdir":
                    directories.add(path)
                operation = {"mkdir": "mkdir", "touch": "touch", "sed": "edit"}.get(name, "delete")
                output = Output(operation, path)
                yield output
                if name == "touch" and not info(path):
                    output.expected = b""
                if name == "sed" and (sub := SUBSTITUTION.fullmatch(word(next(operands(args))))):
                    data = read(path, budget, raw=True)
                    count = -1 if sub[4] else 1
                    selected = int(sub[1]) if sub[1] else None
                    output.expected = b"".join(
                        line.replace(sub[2].encode(), sub[3].encode(), count)
                        if selected is None or number == selected
                        else line
                        for number, line in enumerate(data.splitlines(True), 1)
                    )
                    if plan.argv and output.expected == data:
                        output.check("substitution_changed_text", False)


UNAVAILABLE = (Limit, OSError, RuntimeError, OverflowError, RecursionError)
INVALID = (
    ValueError,
    csv.Error,
    tarfile.TarError,
    zipfile.BadZipFile,
    gzip.BadGzipFile,
    zlib.error,
    EOFError,
)


def prepare(plan, specs, request):
    """Capture originals after authorization, before the shell can change them."""
    budget = Budget()
    outputs = {}
    covered = set()
    try:
        for output in infer(plan, budget):
            if len(outputs) >= 64:
                raise Limit
            if output.operation == "move" and output.source in outputs:
                outputs.pop(output.source)
            outputs[output.path] = output
            if output.source:
                covered.update((output.source, output.path.parent))
    except UNAVAILABLE + INVALID:
        if outputs:
            output.unavailable = True
        outputs[None] = Output("change", plan.folder, unavailable=True)
    if plan.operation in {"delete", "move", "change"} and not outputs and not plan.state["targets"]:
        outputs[None] = Output("change", plan.folder)
    # write_paths are hints for opaque programs. For completely understood
    # shell operations use the actual operands. Keep additional declared paths
    # in the approval state and inspect any that the command really changes.
    inferred_names = {p.name for p in outputs if p}
    simple = (
        bool(outputs)
        and None not in outputs
        and all(
            name
            in {"mkdir", "echo", "printf", "redirect", "cat", "cp", "mv", "unzip", "tar", "zip"}
            for _, _, name, _ in actions(plan.command, plan.folder)
        )
    )
    for path in plan.state["targets"]:
        target = Path(path)
        if target in plan.aliases and target not in outputs:
            target = plan.aliases[target]
        elif target in plan.aliases.values() and any(
            original in outputs and alias == target for original, alias in plan.aliases.items()
        ):
            continue
        if target not in covered and target not in outputs:
            outputs[target] = Output(
                "write",
                target,
                hint=simple and target.name in inferred_names and str(target) not in request,
            )
    if len(outputs) > 64:
        return [Output("change", plan.folder)]
    for spec in specs or ():
        path = plan.folder / Path(spec["path"]).expanduser()
        if path not in outputs:
            path = plan.aliases.get(path, path)
        if path in outputs:
            outputs[path].specs.append(spec)
        else:
            # Expectations alone must never cause reads of unrelated paths.
            missing = Output("write", path)
            missing.check("declare_write_paths", None)
            outputs[path] = missing
    csv_paths = [p for p in outputs if p and p.suffix.lower() == ".csv"]
    for output in outputs.values():
        if output.hint and not output.specs:
            continue
        if output.operation == "write":
            if output.path.suffix.lower() == ".csv":
                output.operation = "csv"
            elif output.path.name.endswith((".tar.gz", ".tar", ".tgz", ".zip")):
                output.operation = "archive"
        if output.operation == "write" and output.path.name in request and "\n" in request:
            intro, _, body = request.partition("\n")
            if re.search(r"(?i)\bexactly\b.*\blines?\b.*\bnewline at the end", intro):
                output.specs.append({"exact_text": body + "\n"})
        if output.operation == "archive":
            # User exclusions are additive even if omitted or misplaced in the command.
            output.patterns.extend(
                re.findall(r"""(?i)\bexclud(?:e|ing)\s+['"\x60]?(\*\.[\w-]+)""", request)
            )
        if (
            output.operation == "csv"
            and (len(csv_paths) == 1 or output.path.name in request)
            and (header := re.search(r"(?i)\bheaders?\s+[\x60'\"]?(\w+(?:,\w+)+)", request))
        ):
            output.specs.append({"csv_headers": header[1].split(",")})
    return list(outputs.values())


def finish(outputs, result):
    budget = Budget()
    checks = []
    states = {}
    success = not result["timed_out"] and result["exit_code"] == 0
    for output in outputs:
        if (
            output.hint
            and not output.specs
            and not any(
                str(output.path) in result.get(change, ())
                for change in ("created", "modified", "removed")
            )
        ):
            continue
        if not success:
            output.check("command_timed_out" if result["timed_out"] else "command_failed", None)
        elif output.operation == "change":
            output.check("identify_outputs", None)
        elif not output.checks:
            try:
                budget.spend()
                before = identity(output.path)
                output.inspect(budget)
                if identity(output.path) != before:
                    output.check("changed_during_verification", False)
                elif output.operation != "change":
                    states[str(output.path)] = (
                        before[:2] if output.operation == "mkdir" and before else before
                    )
                    if output.operation == "move":
                        states[str(output.source)] = None
            except INVALID:
                output.check("valid_format", False)
            except UNAVAILABLE:
                output.check("safe_inspection", None)
        checks.extend(output.checks)
    operations = {c["operation"] for c in checks}
    operation = (
        next(iter(operations)) if len(operations) == 1 else "multiple" if operations else "read"
    )
    if any(c["passed"] is False for c in checks):
        status = "failed"
    elif not success or any(c["passed"] is None for c in checks):
        status = "incomplete"
    else:
        status = "verified" if checks else "not_required"
    return {"status": status, "operation": operation, "checks": checks, "states": states}


def discrepancy(check):
    target = Path(check["target"]).name
    detail = check.get("detail") or {
        "source_removed": "was not moved because the source is still present",
        "target_removed": "is still present",
        "destination_exists": "is missing",
        "destination_matches_source": "does not match the original",
        "matches_archive_member": "does not match the selected archive entry",
        "archive_contents": "does not match the source files",
        "csv_headers": "has the wrong CSV headers",
        "csv_rows": "has unexpected CSV rows",
        "csv_row_count": "has the wrong number of rows",
        "python_syntax": "could not be parsed as Python",
        "valid_format": "has an invalid format",
        "content_matches": "does not contain the expected text",
        "exact_text": "does not contain the expected text",
    }.get(check["check"], "failed the " + check["check"].replace("_", " ") + " check")
    return f"The command ran, but {target} {detail}."


def limitation(report):
    checks = report.get("checks", [])
    for check in checks:
        if check["passed"] is False:
            return discrepancy(check)
    for check in checks:
        if check["passed"] is None:
            return incomplete(check)
    return ""


def incomplete(check):
    target = Path(check["target"]).name
    reason = check["check"].removeprefix("review_").replace("_", " ")
    if check["check"] == "identify_outputs":
        return "The command ran, but I couldn't verify which outputs changed."
    if check["check"] == "declare_write_paths":
        return f"The command ran, but I couldn't verify that it targeted {target}."
    return f"The command ran, but I couldn't verify {reason} for {target}."


def identity(path):
    st = info(path)
    return list(fingerprint(st)) if st else None


def changed_target(states):
    """Reject stale evidence, including a change by a subsequent unrecognized script."""
    budget = Budget()
    for name, state in states.items():
        try:
            budget.spend(entries=1)
            observed = identity(Path(name))
        except (OSError, Limit):
            return Path(name).name
        if observed and state and len(state) == 2:
            observed = observed[:2]
        if observed != state:
            return Path(name).name


def evidence(arguments):
    """Accept only a simple read of a literal operand, possibly after cd."""
    if (
        not isinstance(arguments, dict)
        or arguments.get("write_paths")
        or arguments.get("destructive")
        or arguments.get("verification")
    ):
        return
    command = arguments.get("command")
    if not isinstance(command, str):
        return
    folder = (Path.home() / Path(arguments.get("working_directory", ".")).expanduser()).resolve()
    items = list(actions(command, folder))
    if len(items) != 1:
        return
    folder, node, name, args = items[0]
    if (
        not folder
        or node.type != "command"
        or node.child_by_field_name("name").text != name.encode()
    ):
        return
    # Reject pipelines, substitutions, extra statements and redirects, even those
    # with the same text in an unused branch.
    parent = node.parent
    if parent.type == "list" and len(parent.named_children) == 2:
        first, last = parent.named_children
        if (
            last != node
            or first.type != "command"
            or not first.text.startswith(b"cd ")
            or parent.children[1].type != "&&"
        ):
            return
        parent = parent.parent
    if parent.type != "program" or len(parent.named_children) != 1:
        return
    if name == "cat":
        paths = list(operands(args))
        if paths and all(word(a) == "--" or a in paths for a in args):
            targets = [literal_path(arg, folder) for arg in paths]
            if all(targets):
                return "contents", targets
    if (
        name == "wc"
        and len(args) == 2
        and word(args[0]) in {"-c", "-m", "-l"}
        and (path := literal_path(args[1], folder))
    ):
        return word(args[0]), [path]
    if (
        name in {"python", "python3"}
        and len(args) == 2
        and word(args[0]) == "-c"
        and args[1].type == "raw_string"
    ):
        match = re.fullmatch(r"""print\(len\(open\("([^"\\]+)"\)\.read\(\)\)\)""", word(args[1]))
        if match:
            return "-m", [folder / match[1]]


def matches_readback(probe, result, states):
    if (
        not probe
        or result.get("stdout_truncated")
        or result.get("exit_code") != 0
        or result.get("timed_out")
    ):
        return set()
    kind, paths = probe
    try:
        budget = Budget()
        if any(str(p) not in states or states[str(p)] != identity(p) for p in paths):
            return set()
        data = b"".join(read(p, budget, raw=True) for p in paths)
        actual = result["stdout"]
        if kind == "contents":
            valid = data.decode() == actual
        else:
            count = {"-c": len(data), "-m": len(data.decode()), "-l": data.count(b"\n")}[kind]
            valid = actual.split()[:1] == [str(count)]
        return set(map(str, paths)) if valid else set()
    except UNAVAILABLE + INVALID:
        return set()
