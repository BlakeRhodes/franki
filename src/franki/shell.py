"""Recognize common changes for spoken confirmation. Only the shell interprets the command."""

import ast
import itertools
import os
import pwd
import re
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_bash
from tree_sitter import Language, Parser, Query, QueryCursor

from franki.storage import fingerprint

MAX_TIMEOUT = 3600
SUBSTITUTION = re.compile(r"(\d*)s/([\w =-]+)/([\w =-]*)/(g?)")
BASH = Language(tree_sitter_bash.language())
ACTIONS = Query(BASH, "[(command) (file_redirect)] @action")


def user_shell():
    return os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"


def snapshot(path):
    """Observe a target if possible. The OS decides whether the command can access it."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    state = list(fingerprint(info))
    if stat.S_ISLNK(info.st_mode):
        # An overwrite can change a symlink's destination without changing the link.
        try:
            state.extend(fingerprint(os.stat(path)))
        except OSError:
            pass
    return state


def word(node):
    """Unquote a word without ever running an expansion or substitution."""
    if node is None:
        return ""
    try:
        words = shlex.split(node.text.decode())
    except ValueError:
        return ""
    return words[0] if len(words) == 1 else ""


def literal_path(node, folder):
    value = word(node)
    if not value:
        return None
    if node.type != "raw_string":
        if value in {"$HOME", "${HOME}"}:
            return Path.home()
        if value.startswith(("$HOME/", "${HOME}/")):
            value = str(Path.home() / value.split("/", 1)[1])
        if "$" in value or "`" in value:
            return None
        if node.type != "string":
            if any(c in value for c in "*?[{}"):
                return None
            if value == "~":
                return Path.home()
            if value.startswith("~/"):
                value = str(Path.home() / value[2:])
    if not folder and not os.path.isabs(value):
        return None
    return Path(value) if os.path.isabs(value) else folder / value


def operands(arguments):
    options = True
    for arg in arguments:
        if options and arg.text == b"--":
            options = False
        elif not options or not arg.text.startswith(b"-"):
            yield arg


def command_parts(node):
    name = Path(word(node.child_by_field_name("name"))).name
    args = node.children_by_field_name("argument")
    privileged = False
    while name in {"command", "exec", "env", "sudo", "doas", "pkexec"} and args:
        privileged |= name in {"sudo", "doas", "pkexec"}
        index = 0
        while index < len(args):
            arg = word(args[index])
            index += 1
            if name == "sudo" and arg in {"-u", "-g", "--user", "--group"}:
                index += 1
            elif not arg.startswith("-") and "=" not in arg:
                name = Path(arg).name
                break
        args = args[index:]
    return name, args, privileged or name in {"sudo", "doas", "pkexec", "su"}


def actions(command, folder):
    """Share literal paths and directory changes between approval and verification."""
    root = Parser(BASH).parse(command.encode()).root_node
    actions = QueryCursor(ACTIONS).captures(root).get("action", ())
    for node in sorted(actions, key=lambda n: n.start_byte):
        if node.type == "file_redirect":
            yield folder, node, "redirect", []
            continue
        name, args, privileged = command_parts(node)
        if privileged:
            yield folder, node, "privileged", []
        if name == "cd":
            folder = literal_path(args[-1], folder) if args else Path.home()
            continue
        yield folder, node, name, args


def archive_args(name, args):
    """Return archive target, source operands and exclusion globs for common creations."""
    if name not in {"tar", "zip"}:
        return None
    target, sources, exclude = None, [], []
    base = None
    creating = name == "zip"
    items = iter(args)
    excluding = False
    for i, arg in enumerate(items):
        value = word(arg)
        if value == "--exclude" or (name == "tar" and value == "-X"):
            exclude.append(word(next(items, None)))
        elif value.startswith("--exclude="):
            exclude.append(value.partition("=")[2])
        elif name == "zip" and value in {"-x", "--exclude-files"}:
            excluding = True
        elif name == "tar" and value in {"-C", "--directory"}:
            base = next(items, None)
        elif name == "tar" and value == "--file":
            target = next(items, None)
        elif value == "--create":
            creating = True
        elif value.startswith("-") or (name == "tar" and i == 0 and "f" in value):
            if name == "tar" and not value.startswith("--"):
                creating |= "c" in value
                if value.endswith("f"):
                    target = next(items, None)
        elif excluding:
            exclude.append(value)
        elif name == "zip" and target is None:
            target = arg
        else:
            sources.append((base, arg))
    if creating and target and word(target) != "-":
        return target, sources, exclude


def python_outputs(node, args, folder):
    """Recognize common inline Python writes without evaluating the script."""
    source = next((word(b) for a, b in itertools.pairwise(args) if word(a) == "-c"), "")
    statement = node
    while (
        statement.parent
        and statement.parent.type == "list"
        and statement.parent.named_children[-1] == statement
    ):
        statement = statement.parent
    if not source and statement.parent and statement.parent.type == "redirected_statement":
        source = next(
            (
                n.text.decode()
                for r in statement.parent.named_children
                if r.type == "heredoc_redirect"
                for n in r.named_children
                if n.type == "heredoc_body"
            ),
            "",
        )
    if not source:
        return
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return
    paths = {}

    def path(expr):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return Path(expr.value)
        if isinstance(expr, ast.Name):
            return paths.get(expr.id)
        if isinstance(expr, ast.Call):
            name = ast.unparse(expr.func)
            if name in {"Path", "pathlib.Path"} and len(expr.args) == 1:
                return path(expr.args[0])
            if name in {"Path.home", "pathlib.Path.home"}:
                return Path.home()
            if name.endswith(".expanduser") and isinstance(expr.func, ast.Attribute):
                value = path(expr.func.value)
                return value.expanduser() if value else None
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
            left, right = path(expr.left), path(expr.right)
            if left and right:
                return left / right
        return None

    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            paths[stmt.targets[0].id] = path(stmt.value)
        for call in ast.walk(stmt):
            if not isinstance(call, ast.Call):
                continue
            fn = call.func
            if isinstance(fn, ast.Attribute) and fn.attr in {"write_text", "write_bytes"}:
                target = path(fn.value)
            elif (isinstance(fn, ast.Name) and fn.id == "open") or (
                isinstance(fn, ast.Attribute) and fn.attr == "open"
            ):
                method = isinstance(fn, ast.Attribute) and ast.unparse(fn.value) != "io"
                position = 0 if method else 1
                mode = next(
                    (kw.value for kw in call.keywords if kw.arg == "mode"),
                    call.args[position] if len(call.args) > position else None,
                )
                if not isinstance(mode, ast.Constant) or not any(
                    c in str(mode.value) for c in "wax+"
                ):
                    continue
                target = path(fn.value if method else call.args[0] if call.args else None)
            else:
                continue
            expected = None
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr in {"write_text", "write_bytes"}
                and len(call.args) == 1
                and isinstance(call.args[0], ast.Constant)
                and not call.keywords
            ):
                value = call.args[0].value
                if isinstance(value, (bytes, str)):
                    expected = value.encode() if isinstance(value, str) else value
            yield (folder / target if target and folder else None), expected


def compiler_jar(name, args, folder):
    if name == "kotlinc":
        for index, flag in enumerate(args[:-1]):
            if word(flag) == "-d":
                path = literal_path(args[index + 1], folder)
                if path and path.suffix.lower() == ".jar":
                    return path


def changes(command, start, depth=0):
    """Best-effort hints for prompts and conversation history, never a write allowlist."""
    for folder, node, name, args in actions(command, start):
        if name == "privileged":
            yield "change", [], False
            continue
        if node.type == "file_redirect":
            destination = node.child_by_field_name("destination")
            operators = {child.type for child in node.children}
            if operators & {">", ">>", ">|", "&>", "&>>"} or (
                ">&" in operators and destination and destination.type != "number"
            ):
                yield "write", [literal_path(destination, folder)], False
            continue
        if name in {"python", "python3"}:
            for path, _ in python_outputs(node, args, folder):
                yield "write", [path], False
            continue
        if jar := compiler_jar(name, args, folder):
            yield "write", [jar], False
            continue
        if archive := archive_args(name, args):
            yield "write", [literal_path(archive[0], folder)], False
            continue
        if name in {"sh", "zsh", "bash", "dash", "ksh"} and depth < 4:
            for index, arg in enumerate(args[:-1]):
                if arg.text.startswith(b"-") and arg.text.endswith(b"c"):
                    yield from changes(word(args[index + 1]), folder, depth + 1)
                    break
            continue
        paths = list(operands(args))
        simple_delete = False
        if name in {"rm", "unlink", "rmdir"}:
            operation = "delete"
            simple_delete = (
                depth == 0
                and node.parent.type == "program"
                and node.parent.named_children == [node]
                and node.child_by_field_name("name").text in {b"rm", b"unlink"}
                and len(paths) == 1
                and (len(args) == 1 or (len(args) == 2 and args[0].text == b"--"))
            )
        elif name == "mv":
            operation = "move"
        elif name in {"mkdir", "touch"}:
            operation = "create"
        elif name in {"tee", "cp"}:
            operation = "write"
        elif name in {"install", "truncate"}:
            operation, paths = "write", paths[-1:]
        elif (
            name in {"chmod", "chown", "chgrp"}
            or name == "sed"
            and any(a.text.startswith((b"-i", b"--in-place")) for a in args)
            or name in {"perl", "ruby"}
            and any(a.text.startswith(b"-") and b"i" in a.text for a in args)
        ):
            operation, paths = "change", paths[1:]
        elif name == "find" and any(a.text == b"-delete" for a in args):
            operation, paths = "delete", []
        else:
            continue
        targets = [literal_path(p, folder) for p in paths]
        if name in {"cp", "mv"} and targets:
            sources, dest = targets[:-1], targets[-1]
            if name == "cp":
                targets = [dest]
            if dest and dest.is_dir():
                targets.extend(dest / src.name for src in sources if src)
        yield operation, targets, simple_delete


@dataclass(frozen=True)
class ShellCommand:
    command: str
    shell: str
    folder: Path
    timeout: int
    operation: str
    state: dict
    simple_delete: bool
    destructive: bool
    aliases: dict[Path, Path]
    argv: tuple[str, ...] = ()

    def approval(self):
        return {
            "command": self.command,
            "shell": self.shell,
            "working_directory": str(self.folder),
            "timeout": self.timeout,
            "operation": self.operation,
            **self.state,
        }


def plan_command(
    command,
    working_directory=".",
    timeout=30,
    destructive=False,
    write_paths=None,
    verification=None,
):
    if verification is not None:
        from franki.verification import validate

        validate(verification)
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        raise ValueError("Use a nonempty command.")
    if not isinstance(working_directory, str) or not working_directory or "\0" in working_directory:
        raise ValueError("Invalid working directory.")
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
        raise ValueError(f"Use a timeout from 1 to {MAX_TIMEOUT} seconds.")
    if type(destructive) is not bool:
        raise ValueError("Invalid destructive flag.")
    folder = (Path.home() / Path(working_directory).expanduser()).resolve()
    directory = snapshot(folder)
    targets = {}
    operations = set()
    simple_delete = False
    operations_found = list(changes(command, folder))
    aliases = {}
    if write_paths is not None:
        if (
            not isinstance(write_paths, list)
            or len(write_paths) > 32
            or not all(isinstance(p, str) and p and "\0" not in p for p in write_paths)
        ):
            raise ValueError("Use up to 32 literal paths for script outputs.")
        if write_paths:
            # Keep the original approval targets. A script after a literal cd can
            # also overwrite the same relative name in its effective directory.
            folders = {cwd for cwd, *_ in actions(command, folder)}
            base = next(iter(folders)) if len(folders) == 1 else None
            declared = [Path(p).expanduser() for p in write_paths]
            paths = [folder / path for path in declared]
            if base and base != folder:
                for path in declared:
                    if not path.is_absolute():
                        aliases[folder / path] = base / path
                paths.extend(aliases.values())
            operations_found.append(("write", paths, False))
    for operation, paths, simple in operations_found:
        operations.add(operation)
        destructive |= operation in {"delete", "move", "change"}
        for path in paths:
            if path is None:
                destructive |= operation == "write"
                continue
            if str(path) in {"/dev/null", "/dev/stdout", "/dev/stderr"}:
                continue
            before = snapshot(path)
            targets[str(path)] = before
            destructive |= operation == "write" and before is not None
            simple_delete |= simple
    operation = next(iter(operations), "run") if len(operations) <= 1 else "change"
    state = {"directory": directory[:2] if directory else None, "targets": targets}
    return ShellCommand(
        command,
        user_shell(),
        folder,
        timeout,
        operation,
        state,
        simple_delete,
        destructive,
        aliases,
    )
