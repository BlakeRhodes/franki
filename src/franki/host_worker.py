"""One-request Linux computer service. Runs with the system Python and stdlib only."""

import asyncio
import ctypes
import itertools
import json
import os
import platform
import pwd
import shlex
import shutil
import signal
import stat
import sys
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

OUTPUT_LIMIT = 32_768
FILE_LIMIT = 1_048_576
APP = Path(__file__).resolve().parents[2]
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
TOOLS = {
    "get_system_info",
    "get_system_status",
    "list_directory",
    "search_files",
    "read_file",
    "write_file",
    "move_file",
    "trash_file",
    "run_command",
}
REMOVES_PATH = {"move_file", "trash_file"}


def needs_approval(name, arguments):
    """Only these operations can replace or remove an existing host entry."""
    return name in REMOVES_PATH or (name == "write_file" and "expected_content" in arguments)


def validate_command(command, timeout=30):
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        raise ValueError("Use a nonempty command.")
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise ValueError("Use a timeout from 1 to 120 seconds.")
    # Keep the privilege request guard. Filesystem isolation is enforced by
    # the sandbox and exclusive publication, independent of shell syntax.
    if any(Path(word).name in {"sudo", "su", "pkexec", "doas"} for word in shlex.split(command)):
        raise ValueError("Privilege escalation is unavailable.")


def host_clock():
    now = datetime.now().astimezone()
    return {
        "local_datetime": now.isoformat(timespec="seconds"),
        "day_of_week": now.strftime("%A"),
        "timezone": now.tzname(),
    }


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


def rename_new(src, name, dst, destination):
    # Linux RENAME_NOREPLACE also rejects a destination created after confirmation.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(src, os.fsencode(name), dst, os.fsencode(destination), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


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

    def metadata(self, path):
        with self.folder(path.parent) as parent:
            try:
                with opened(parent, path.name, os.O_PATH) as fd:
                    return regular(os.fstat(fd))
            except FileNotFoundError:
                return None

    def file_state(self, target, destination=None):
        info = self.metadata(target)
        state = {"file": list(fingerprint(info)) if info else None}
        if destination is not None:
            with self.folder(destination.parent) as parent:
                state["parent"] = directory_id(parent)
        return state

    @contextmanager
    def command_inputs(self, folder):
        # Pin every eligible input, including files a glob might select.
        with self.folder(folder) as parent, ExitStack() as stack, os.scandir(parent) as items:
            inputs = {}
            state = {}
            for item in items:
                if not item.is_file(follow_symlinks=False):
                    continue
                try:
                    self.path(str(folder / item.name))
                    fd = stack.enter_context(opened(parent, item.name, os.O_PATH))
                    info = regular(os.fstat(fd))
                except (OSError, ValueError):
                    continue
                if len(inputs) >= 256:
                    raise ValueError(
                        "Select a smaller working folder with at most 256 input files."
                    )
                inputs[item.name] = fd
                state[item.name] = list(fingerprint(info))
            info = os.fstat(parent)
            yield parent, inputs, [str(folder), info.st_dev, info.st_ino, state]


class HostComputer(Workspace):
    approved_state = None

    def check_state(self, info):
        if (
            self.approved_state is not None
            and list(fingerprint(info)) != self.approved_state["file"]
        ):
            raise ValueError("File changed since approval.")

    def check_destination(self, parent):
        if self.approved_state is not None and self.approved_state["parent"] != directory_id(
            parent
        ):
            raise ValueError("Destination changed since approval.")

    def get_system_info(self) -> dict:
        return {
            **host_clock(),
            "hostname": platform.node(),
            "system": platform.system(),
            "release": platform.release(),
            "user": pwd.getpwuid(os.getuid()).pw_name,
            "home": str(self.directory),
            "working_directory": str(self.directory),
            "shell": "/bin/bash",
        }

    def get_system_status(self) -> dict:
        disk = shutil.disk_usage(self.directory)
        memory = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in {"MemTotal", "MemAvailable"}:
                memory[key] = int(value.split()[0]) * 1024
        return {
            **host_clock(),
            "home_disk_free_bytes": disk.free,
            "home_disk_total_bytes": disk.total,
            "memory_available_bytes": memory["MemAvailable"],
            "memory_total_bytes": memory["MemTotal"],
            "uptime_seconds": int(float(Path("/proc/uptime").read_text().split()[0])),
            "cpu_count": os.cpu_count(),
            "load_average_1_5_15_minutes": os.getloadavg(),
        }

    def list_directory(
        self,
        path: str = ".",
        offset: int = 0,
        limit: int = 100,
        *,
        hidden_only: bool = False,
        directories_only: bool = False,
    ) -> dict:
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Use a nonnegative offset and a limit from 1 to 500.")
        directory = self.path(path)
        with self.folder(directory) as fd, os.scandir(fd) as iterator:
            matches = (
                entry
                for entry in iterator
                if (
                    not hidden_only
                    or entry.name.startswith((".", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
                )
                and (not directories_only or entry.is_dir(follow_symlinks=False))
            )
            entries = [
                {
                    "name": item.name,
                    "is_directory": item.is_dir(follow_symlinks=False),
                    "is_symlink": item.is_symlink(),
                }
                for item in itertools.islice(matches, offset, offset + limit + 1)
            ]
        more = len(entries) > limit
        return {
            "path": str(directory),
            "entries": entries[:limit],
            "next_offset": offset + limit if more else None,
        }

    def search_files(self, query, path=".", limit=50):
        if not query.strip() or not 1 <= limit <= 100:
            raise ValueError("Supply a name and a limit from 1 to 100.")
        pending = [self.path(path)]
        results = []
        scanned = 0
        incomplete = False
        while pending:
            folder = pending.pop()
            try:
                with self.folder(folder) as fd, os.scandir(fd) as items:
                    for entry in items:
                        scanned += 1
                        if scanned > 10000 or len(results) == limit:
                            return {"paths": results, "truncated": True}
                        try:
                            child = self.path(str(folder / entry.name))
                            if entry.is_dir(follow_symlinks=False):
                                pending.append(child)
                            elif query.casefold() in entry.name.casefold() and self.metadata(child):
                                results.append(str(child))
                        except (OSError, ValueError):
                            continue
            except OSError:
                incomplete = True
        return {"paths": results, "truncated": incomplete}

    @contextmanager
    def source(self, parent, name):
        # Check a pinned O_PATH descriptor before opening any device or FIFO for I/O.
        with opened(parent, name, os.O_PATH) as fd:
            info = regular(os.fstat(fd))
            self.check_state(info)
            with open(f"/proc/self/fd/{fd}", "rb") as stream:
                yield stream, info
                if fingerprint(os.fstat(fd)) != fingerprint(info):
                    raise ValueError("File changed while reading.")

    def read_file(self, path: str, offset: int = 0, max_bytes: int = OUTPUT_LIMIT) -> dict:
        if offset < 0 or not 1 <= max_bytes <= FILE_LIMIT:
            raise ValueError("Use a nonnegative byte offset and at most 1048576 bytes.")
        target = self.path(path)
        with self.folder(target.parent) as parent, self.source(parent, target.name) as (stream, _):
            stream.seek(offset)
            data = stream.read(max_bytes + 1)
        more = len(data) > max_bytes
        data = data[:max_bytes]
        try:
            content = data.decode("utf-8")
            valid_utf8 = True
        except UnicodeDecodeError:
            content, valid_utf8 = data.decode("utf-8", errors="replace"), False
        return {
            "path": str(target),
            "content": content,
            "valid_utf8": valid_utf8,
            "offset": offset,
            "next_offset": offset + len(data) if more else None,
        }

    def write_file(self, path: str, content: str, expected_content: str | None = None) -> dict:
        target = self.path(path)
        data = content.encode("utf-8")
        if len(data) > FILE_LIMIT:
            raise ValueError("Write at most 1048576 UTF-8 bytes at a time.")
        with self.folder(target.parent) as parent:
            self.check_destination(parent)
            if expected_content is not None:
                with self.source(parent, target.name) as (stream, info):
                    previous = stream.read(FILE_LIMIT + 1)
                    if len(previous) > FILE_LIMIT:
                        raise ValueError("Cannot replace files over 1048576 bytes.")
                    try:
                        text = previous.decode("utf-8")
                    except UnicodeDecodeError:
                        raise ValueError(
                            "Cannot replace a file that is not valid UTF-8 text."
                        ) from None
                    if text != expected_content:
                        raise ValueError("File changed. Read it again before replacing it.")
            temporary = ".franki-" + uuid.uuid4().hex
            fd = os.open(temporary, CREATE, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    if expected_content is not None:
                        os.fchmod(fd, info.st_mode & 0o777)
                if expected_content is None:
                    rename_new(parent, temporary, parent, target.name)
                else:
                    current = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
                    if fingerprint(current) != fingerprint(info):
                        raise ValueError("File changed while saving.")
                    os.replace(temporary, target.name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass
        return {"written": True, "path": str(target), "bytes_written": len(data)}

    def relocate(self, target, dst, name):
        with self.folder(target.parent) as parent, opened(parent, target.name, os.O_PATH) as fd:
            info = regular(os.fstat(fd))
            self.check_state(info)
            rename_new(parent, target.name, dst, name)
            moved = os.stat(name, dir_fd=dst, follow_symlinks=False)
            if not os.path.samestat(info, moved):
                rename_new(dst, name, parent, target.name)
                raise ValueError("File changed while moving.")

    def move_file(self, path, destination):
        target, new = self.path(path), self.path(destination)
        with self.folder(new.parent) as dst:
            self.check_destination(dst)
            self.relocate(target, dst, new.name)
        return {"moved": True, "path": str(new)}

    def trash_file(self, path):
        target = self.path(path)
        root = self.root(target)
        key = uuid.uuid4().hex
        with self.folder(root) as parent:
            try:
                os.mkdir(".franki-trash", 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            with opened(parent, ".franki-trash", DIRECTORY) as trash:
                info = os.fstat(trash)
                if info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise PermissionError("Trash must be private.")
                os.mkdir(key, 0o700, dir_fd=trash)
                with opened(trash, key, DIRECTORY) as dst:
                    with os.fdopen(os.open("original", CREATE, 0o600, dir_fd=dst), "wb") as stream:
                        stream.write(os.fsencode(target))
                    self.relocate(target, dst, "file")
        return {"trashed": True, "recovery_directory": str(root / ".franki-trash" / key)}

    async def run_command(
        self, command: str, working_directory: str = ".", timeout: int = 30
    ) -> dict:
        validate_command(command, timeout)
        folder = self.path(working_directory)
        with (
            self.command_inputs(folder) as (parent, inputs, state),
            tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/dev/shm")) as tmp,
        ):
            if self.approved_state is not None and self.approved_state != state:
                raise ValueError("Working directory or inputs changed since approval.")
            stage = Path(tmp) / "work"
            stage.mkdir(mode=0o700)
            mounts = ["--bind", str(stage), str(folder)]
            for name, fd in inputs.items():
                mounts.extend(["--ro-bind-fd", str(fd), str(folder / name)])
            result = await sandbox(
                command, timeout, folder, self.directory, Path(tmp), mounts, inputs
            )
            result["created"] = []
            if not result["timed_out"] and result["exit_code"] == 0:
                result["created"] = self.publish(stage, inputs, folder, parent)
            return result

    def publish(self, stage, inputs, folder, parent):
        # No sandbox processes survive the PID namespace. Validate the entire output
        # tree before copying, and never follow links or overwrite a host entry.
        outputs = []
        total = 0
        for path in stage.rglob("*"):
            relative = path.relative_to(stage)
            if str(relative) in inputs:
                continue
            self.path(str(folder / relative))
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode):
                total += regular(info).st_size
            if len(outputs) >= 256 or total > 64 * 1024**2 or len(relative.parts) > 32:
                raise ValueError("Too many or too large command outputs.")
            outputs.append(relative)
        if outputs:
            with self.folder(folder) as current:
                if not os.path.samestat(os.fstat(current), os.fstat(parent)):
                    raise ValueError("Working folder changed.")
        for relative in sorted(outputs):
            with ExitStack() as stack:
                dst = parent
                for part in relative.parts[:-1]:
                    dst = stack.enter_context(opened(dst, part, DIRECTORY))
                path = stage / relative
                if path.is_dir():
                    os.mkdir(relative.name, 0o700, dir_fd=dst)
                else:
                    with (
                        path.open("rb") as src,
                        os.fdopen(
                            os.open(relative.name, CREATE, 0o600, dir_fd=dst), "wb"
                        ) as stream,
                    ):
                        shutil.copyfileobj(src, stream)
        return [str(item) for item in outputs]


async def sandbox(command, timeout, folder, home, tmp, mounts, inputs):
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
        pass_fds=tuple(inputs.values()),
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
    name = request["name"]
    computer = HostComputer(Path(request["home"]), request["data"])
    computer.approved_state = request["state"]
    if name == "probe":
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/dev/shm")) as tmp:
            result = asyncio.run(sandbox("true", 3, Path("/tmp"), Path("/tmp"), Path(tmp), [], {}))
            return {"available": result["exit_code"] == 0}
    if name not in TOOLS:
        raise ValueError("Unknown computer tool.")
    arguments = request["arguments"]
    if needs_approval(name, arguments) and computer.approved_state is None:
        raise PermissionError("Missing approval state.")
    result = getattr(computer, name)(**arguments)
    return asyncio.run(result) if name == "run_command" else result


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except (OSError, ValueError, TypeError, OverflowError) as error:
        print(json.dumps({"error": str(error)[:500]}))
