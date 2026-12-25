"""Run one shell command in a limited Linux user service."""

import asyncio
import json
import os
import pwd
import shlex
import signal
import stat
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_bash
from tree_sitter import Language, Parser, Query, QueryCursor

OUTPUT_LIMIT = 32_768
APP = Path(__file__).resolve().parents[2]
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
TOOLS = {"run_command"}
BASH = Language(tree_sitter_bash.language())
ACTIONS = Query(
    BASH,
    "(command) @command (file_redirect) @redirect "
    "[(variable_assignment) (function_definition) (process_substitution)] @dynamic",
)
# Only grant automatic creation in the real directory to commands whose writes
# are visible in the syntax tree. Other programs can still run read-only.
OUTPUT_ONLY = frozenset(
    [
        "cat",
        "cut",
        "date",
        "df",
        "echo",
        "exit",
        "false",
        "free",
        "grep",
        "head",
        "ls",
        "printf",
        "pwd",
        "sleep",
        "tail",
        "tr",
        "true",
        "test",
        "uname",
        "uptime",
        "wait",
        "wc",
        "whoami",
    ]
)


def sensitive(name):
    name = name.casefold()
    return (
        name.startswith((".", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
        or any(ord(c) < 32 for c in name)
        or any(
            word in name
            for word in (
                "password",
                "secret",
                "credential",
                "token",
                "private_key",
                "api_key",
                "keyring",
                "keychain",
                "firefox",
                "chromium",
                "google-chrome",
                "brave-browser",
            )
        )
        or name.endswith((".pem", ".key", ".p12", ".pfx", ".kdbx", ".gpg", ".sqlite", ".sqlite3"))
        or name in {"ssh", "gnupg", "cookies", "login data", "chrome", "mozilla", "profiles"}
    )


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def directory_id(fd):
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino]


def regular(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Only single-link regular files are supported.")
    return info


def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return line.split()[1]
    raise PermissionError("Cannot verify mount.")


@contextmanager
def opened(parent, name, flags):
    fd = os.open(name, flags | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if parent is not None and mount_id(fd) != mount_id(parent):
            raise PermissionError("Nested mounts are outside the workspace.")
        yield fd
    finally:
        os.close(fd)


class Workspace:
    def __init__(self, directory=None, data_dir=None):
        self.directory = (directory or Path.home()).resolve()
        self.protected = [APP]
        if data_dir is not None:
            self.protected.append(Path(data_dir).resolve())
        # Only the known checkout parent may be reached through the ~/src alias.
        alias = self.directory / "src"
        self.projects = None
        if alias.is_symlink() and APP.parent.name == "src" and alias.resolve() == APP.parent:
            self.projects = APP.parent

    def root(self, path):
        if self.projects and path.is_relative_to(self.projects):
            return self.projects
        if path.is_relative_to(self.directory):
            return self.directory
        raise PermissionError("Outside the workspace.")

    def path(self, value):
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise ValueError("Invalid path.")
        if value == "~" or value.startswith("~/"):
            value = value[2:]
        path = self.directory / value
        alias = self.directory / "src"
        if self.projects and path.is_relative_to(alias):
            path = self.projects / path.relative_to(alias)
        root = self.root(path)
        if any(sensitive(part) for part in path.relative_to(root).parts) or any(
            path.is_relative_to(blocked) for blocked in self.protected
        ):
            raise PermissionError("Protected path.")
        return path

    @contextmanager
    def folder(self, path):
        root = self.root(path)
        with ExitStack() as stack:
            current = stack.enter_context(opened(None, root, DIRECTORY))
            for name in path.relative_to(root).parts:
                current = stack.enter_context(opened(current, name, DIRECTORY))
            yield current

    def plan(self, command, working_directory=".", timeout=30):
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            raise ValueError("Use a nonempty command.")
        if type(timeout) is not int or not 1 <= timeout <= 120:
            raise ValueError("Use a timeout from 1 to 120 seconds.")
        folder = self.path(working_directory)
        with self.folder(folder) as parent:
            state = {"directory": directory_id(parent), "targets": {}}
        operation, outputs, simple_delete = write_targets(command)
        for value in outputs:
            path = self.path(value if value.startswith("~/") else str(folder / value))
            # Scope changes to the selected directory. The shell, not this
            # policy, resolves arguments and performs the actual operation.
            if path == folder or not path.is_relative_to(folder):
                raise PermissionError("Choose the target's parent as working_directory.")
            if path.parent != folder and (folder / path.relative_to(folder).parts[0]).exists():
                raise PermissionError("Choose the target's parent as working_directory.")
            try:
                with self.folder(path.parent) as parent, opened(parent, path.name, os.O_PATH) as fd:
                    info = regular(os.fstat(fd))
                    state["targets"][str(path)] = list(fingerprint(info))
            except FileNotFoundError:
                state["targets"][str(path)] = None
        return ShellCommand(command, folder, timeout, operation, state, simple_delete)


@dataclass(frozen=True)
class ShellCommand:
    command: str
    folder: Path
    timeout: int
    operation: str
    state: dict
    simple_delete: bool

    @property
    def destructive(self):
        return self.operation in {"delete", "move", "change"} or any(self.state["targets"].values())

    def approval(self):
        return {
            "command": self.command,
            "working_directory": str(self.folder),
            "timeout": self.timeout,
            "operation": self.operation,
            **self.state,
        }


def shell_word(node):
    """Unquote one word without evaluating shell code."""
    if node is None:
        raise ValueError("Missing shell word.")
    words = shlex.split(node.text.decode())
    if len(words) != 1:
        raise ValueError("Use a literal path for file changes.")
    return words[0]


def write_path(node):
    value = shell_word(node)
    if node.type == "raw_string":
        return "./" + value if value.startswith("~/") else value
    if node.type == "string" and value.startswith("~/"):
        return "./" + value
    if value.startswith(("$HOME/", "${HOME}/")):
        value = "~/" + value.split("/", 1)[1]
    if "$" in value or "`" in value or (node.type != "string" and any(c in value for c in "*?[{}")):
        raise ValueError("Use a literal path for file changes.")
    return value


def operands(arguments):
    options = True
    for arg in arguments:
        if options and arg.text == b"--":
            options = False
        elif not options or not arg.text.startswith(b"-"):
            yield arg


def write_targets(command):
    """Inspect commands and redirects for approval. Bash executes the original source."""
    root = Parser(BASH).parse(command.encode()).root_node
    if root.has_error:
        raise ValueError("Invalid Bash syntax.")
    captures = QueryCursor(ACTIONS).captures(root)
    targets = []
    operations = set()
    dynamic = bool(captures.get("dynamic"))
    simple_delete = False
    for redirect in captures.get("redirect", ()):
        if any(child.type in {">", ">>", ">|", "&>", "&>>"} for child in redirect.children):
            targets.append(redirect.child_by_field_name("destination"))
    commands = captures.get("command", ())
    for node in commands:
        executable = shell_word(node.child_by_field_name("name"))
        name = Path(executable).name
        if executable not in {name, f"/bin/{name}", f"/usr/bin/{name}"}:
            dynamic = True
        if name in {"sudo", "su", "pkexec", "doas"}:
            raise PermissionError("Privilege escalation is unavailable.")
        args = node.children_by_field_name("argument")
        if name in {"rm", "unlink", "mv"}:
            operations.add("move" if name == "mv" else "delete")
            targets.extend(operands(args))
            simple_delete = len(commands) == 1 and root.named_children == [node] and name != "mv"
        elif name in {"mkdir", "touch", "tee"}:
            targets.extend(operands(args))
        elif name in {"cp", "install", "truncate"} or (
            name == "sed" and any(a.text.startswith((b"-i", b"--in-place")) for a in args)
        ):
            targets.extend(list(operands(args))[-1:])
        elif name in {"chmod", "chown", "chgrp"}:
            operations.add("change")
            targets.extend(list(operands(args))[1:])
        elif name not in OUTPUT_ONLY:
            dynamic = True
    outputs = [write_path(t) for t in targets]
    outputs = [v for v in outputs if v not in {"/dev/null", "/dev/stdout", "/dev/stderr"}]
    if outputs and dynamic:
        raise PermissionError("Separate shell scripts from commands that change files.")
    operation = (
        "change" if len(operations) > 1 else next(iter(operations), "write" if targets else "run")
    )
    return operation, outputs, simple_delete


@contextmanager
def command_mounts(workspace, plan, tmp):
    """Bind the actual directory. Only approved existing targets can be changed."""
    blocked_file = tmp / "blocked"
    blocked_file.touch(mode=0)
    blocked_dir = tmp / "restricted"
    blocked_dir.mkdir(mode=0)
    targets = plan.state["targets"]
    with workspace.folder(plan.folder) as parent, ExitStack() as stack:
        if directory_id(parent) != plan.state["directory"]:
            raise ValueError("Working directory changed.")
        mounts = ["--bind-fd" if targets else "--ro-bind-fd", str(parent), str(plan.folder)]
        fds = [parent]
        with os.scandir(parent) as items:
            for entry in items:
                path = plan.folder / entry.name
                if entry.is_symlink():
                    # Never mount over a symlink. It can resolve only inside this namespace.
                    continue
                if entry.is_dir(follow_symlinks=False):
                    mounts.extend(["--ro-bind", str(blocked_dir), str(path)])
                    continue
                try:
                    workspace.path(str(path))
                    fd = stack.enter_context(opened(parent, entry.name, os.O_PATH))
                    info = regular(os.fstat(fd))
                except (OSError, ValueError):
                    mounts.extend(["--ro-bind", str(blocked_file), str(path)])
                    continue
                if str(path) in targets:
                    if targets[str(path)] != list(fingerprint(info)):
                        raise ValueError("File changed since approval.")
                elif targets:
                    mounts.extend(["--ro-bind-fd", str(fd), str(path)])
                    fds.append(fd)
        yield mounts, fds


async def run_command(workspace, args, approved_state=None):
    plan = workspace.plan(**args)
    if plan.destructive or approved_state is not None:
        if approved_state is None:
            raise PermissionError("Missing approval state.")
        if approved_state != plan.approval():
            raise ValueError("Command or target changed since approval.")
    with (
        tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/dev/shm")) as runtime,
        command_mounts(workspace, plan, Path(runtime)) as (mounts, fds),
    ):
        result = await sandbox(
            plan.command, plan.timeout, plan.folder, workspace.directory, Path(runtime), mounts, fds
        )
    if result["exit_code"] == 0 and not result["timed_out"]:
        for path, before in plan.state["targets"].items():
            try:
                after = list(fingerprint(os.lstat(path)))
            except FileNotFoundError:
                after = None
            if after != before:
                change = "created" if before is None else "removed" if after is None else "modified"
                result.setdefault(change, []).append(path)
    return result


async def sandbox(command, timeout, folder, home, tmp, mounts, fds):
    username = pwd.getpwuid(os.getuid()).pw_name
    passwd = tmp / "passwd"
    passwd.write_text(f"{username}:x:{os.getuid()}:{os.getgid()}::{home}:/bin/bash\n")
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/setpriv",
        "--no-new-privs",
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--tmpfs",
        "/usr/local",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(passwd),
        "/etc/passwd",
        "--ro-bind-try",
        "/etc/localtime",
        "/etc/localtime",
        *mounts,
        "--remount-ro",
        "/",
        "--chdir",
        str(folder),
        "--",
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
        command,
        env={"HOME": str(home), "USER": username, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        pass_fds=tuple(fds),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    async def capture(stream):
        data = bytearray()
        truncated = False
        while chunk := await stream.read(8192):
            remaining = OUTPUT_LIMIT - len(data)
            data.extend(chunk[:remaining])
            truncated |= len(chunk) > remaining
        return data.decode("utf-8", errors="replace"), truncated

    def kill_group():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    stdout = asyncio.create_task(capture(process.stdout))
    stderr = asyncio.create_task(capture(process.stderr))
    completion = asyncio.gather(process.wait(), stdout, stderr)
    timed_out = False
    try:
        # Shield readers so timeout cleanup can drain the pipes after killing children.
        await asyncio.wait_for(asyncio.shield(completion), timeout)
    except TimeoutError:
        timed_out = True
        kill_group()
        await completion
    except BaseException:
        kill_group()
        await completion
        raise
    finally:
        kill_group()
    out, out_truncated = stdout.result()
    err, err_truncated = stderr.result()
    return {
        "exit_code": process.returncode,
        "timed_out": timed_out,
        "stdout": out,
        "stderr": err,
        "stdout_truncated": out_truncated,
        "stderr_truncated": err_truncated,
        "working_directory": str(folder),
    }


def verify_limits():
    group = Path("/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().strip().split(":")[-1])
    if (
        int((group / "memory.max").read_text()) > 512 * 1024**2
        or int((group / "pids.max").read_text()) > 48
    ):
        raise PermissionError("Missing service limits.")
    quota, period = map(int, (group / "cpu.max").read_text().split())
    if quota > period or "NoNewPrivs:\t1" not in Path("/proc/self/status").read_text():
        raise PermissionError("Missing service restrictions.")


def main():
    verify_limits()
    request = json.load(sys.stdin)
    if request["name"] == "probe":
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/dev/shm")) as tmp:
            result = asyncio.run(sandbox("true", 3, Path("/tmp"), Path("/tmp"), Path(tmp), [], []))
            return {"available": result["exit_code"] == 0}
    if request["name"] != "run_command":
        raise ValueError("Unknown computer tool.")
    workspace = Workspace(Path(request["home"]), request["data"])
    return asyncio.run(run_command(workspace, request["arguments"], request["state"]))


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except (OSError, ValueError, TypeError, OverflowError) as error:
        print(json.dumps({"error": str(error)[:500]}))
