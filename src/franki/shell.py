"""Recognize common changes for spoken confirmation. Only the shell interprets the command."""

import os
import pwd
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_bash
from tree_sitter import Language, Parser, Query, QueryCursor

from franki.storage import fingerprint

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
        if value.startswith(("$HOME/", "${HOME}/")):
            value = str(Path.home() / value.split("/", 1)[1])
        if "$" in value or "`" in value:
            return None
        if node.type != "string":
            if any(c in value for c in "*?[{}"):
                return None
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
    while name in {"command", "exec", "env", "sudo", "doas", "pkexec"} and args:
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
    return name, args


def changes(command, folder, depth=0):
    """Best-effort hints for prompts and conversation history, never a write allowlist."""
    root = Parser(BASH).parse(command.encode()).root_node
    actions = QueryCursor(ACTIONS).captures(root).get("action", ())
    for node in sorted(actions, key=lambda n: n.start_byte):
        if node.type == "file_redirect":
            destination = node.child_by_field_name("destination")
            operators = {child.type for child in node.children}
            if operators & {">", ">>", ">|", "&>", "&>>"} or (
                ">&" in operators and destination and destination.type != "number"
            ):
                yield "write", [literal_path(destination, folder)], False
            continue
        name, args = command_parts(node)
        if name == "cd":
            folder = literal_path(args[-1], folder) if args else Path.home()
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
                and root.named_children == [node]
                and node.child_by_field_name("name").text in {b"rm", b"unlink"}
                and len(paths) == 1
                and (len(args) == 1 or (len(args) == 2 and args[0].text == b"--"))
            )
        elif name == "mv":
            operation = "move"
        elif name in {"mkdir", "touch"}:
            operation = "create"
        elif name == "tee":
            operation = "write"
        elif name in {"cp", "install", "truncate"}:
            operation, paths = "write", paths[-1:]
        elif (
            name in {"chmod", "chown", "chgrp"}
            or name == "sed"
            and any(a.text.startswith((b"-i", b"--in-place")) for a in args)
        ):
            operation, paths = "change", paths[1:]
        elif name == "find" and any(a.text == b"-delete" for a in args):
            operation, paths = "delete", []
        else:
            continue
        yield operation, [literal_path(p, folder) for p in paths], simple_delete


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

    def approval(self):
        return {
            "command": self.command,
            "shell": self.shell,
            "working_directory": str(self.folder),
            "timeout": self.timeout,
            "operation": self.operation,
            **self.state,
        }


def plan_command(command, working_directory=".", timeout=30, destructive=False):
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        raise ValueError("Use a nonempty command.")
    if not isinstance(working_directory, str) or not working_directory or "\0" in working_directory:
        raise ValueError("Invalid working directory.")
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise ValueError("Use a timeout from 1 to 120 seconds.")
    if type(destructive) is not bool:
        raise ValueError("Invalid destructive flag.")
    folder = (Path.home() / Path(working_directory).expanduser()).resolve()
    directory = snapshot(folder)
    targets = {}
    operations = set()
    simple_delete = False
    for operation, paths, simple in changes(command, folder):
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
        command, user_shell(), folder, timeout, operation, state, simple_delete, destructive
    )
