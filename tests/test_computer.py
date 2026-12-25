import asyncio
import json
import os
import shlex
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from franki.host_worker import OUTPUT_LIMIT, HostComputer
from franki.mcp_tools import MCPRegistry


async def test_command_output_exit_status_and_working_directory(tmp_path):
    computer = HostComputer(tmp_path)
    result = await computer.run_command("pwd; printf problem >&2; exit 7")
    assert result["exit_code"] == 7
    assert not result["timed_out"]
    assert result["stdout"].strip() == str(tmp_path)
    assert result["stderr"] == "problem"
    assert not result["stdout_truncated"]
    assert (await computer.run_command("read answer"))["exit_code"] != 0
    assert computer.get_system_info()["working_directory"] == str(tmp_path)


async def test_command_output_is_bounded_and_drained(tmp_path):
    result = await HostComputer(tmp_path).run_command(
        "head -c 100000 /dev/zero; head -c 100000 /dev/zero >&2"
    )
    assert result["exit_code"] == 0
    assert len(result["stdout"]) == len(result["stderr"]) == OUTPUT_LIMIT
    assert result["stdout_truncated"] and result["stderr_truncated"]


async def test_command_timeout_kills_child_processes(tmp_path):
    marker = shlex.quote(str(tmp_path / "unexpected"))
    result = await HostComputer(tmp_path).run_command(
        f"printf started; (sleep 1.3; touch {marker}) & wait", timeout=1
    )
    assert result["timed_out"] and result["exit_code"] != 0
    assert result["stdout"] == "started"
    await asyncio.sleep(0.5)
    assert not (tmp_path / "unexpected").exists()


async def test_command_cancellation_kills_children(tmp_path):
    marker = shlex.quote(str(tmp_path / "unexpected"))
    ready = tmp_path / "ready"
    task = asyncio.create_task(
        HostComputer(tmp_path).run_command(
            f"touch {shlex.quote(str(ready))}; (sleep 0.5; touch {marker}) & wait"
        )
    )
    # Output remains private until successful exit.
    await asyncio.sleep(0.2)
    assert not task.done() and not ready.exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.7)
    assert not (tmp_path / "unexpected").exists()


def test_file_create_read_guarded_replace_and_directory_pagination(tmp_path):
    computer = HostComputer(tmp_path)
    assert computer.write_file("note.txt", "first\r\nline")["written"]
    path = tmp_path / "note.txt"
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        computer.write_file("note.txt", "accidental replacement")
    with pytest.raises(ValueError, match="changed"):
        computer.write_file("note.txt", "replacement", expected_content="outdated")
    assert path.read_bytes() == b"first\r\nline"
    path.chmod(0o640)
    assert computer.write_file("note.txt", "replacement", expected_content="first\r\nline")[
        "written"
    ]
    assert path.stat().st_mode & 0o777 == 0o640
    first = computer.read_file("note.txt", max_bytes=4)
    assert first["content"] == "repl" and first["next_offset"] == 4
    assert computer.read_file("note.txt", offset=4)["content"] == "acement"
    (tmp_path / ".hidden").write_text("hidden")
    (tmp_path / "folder").mkdir()
    listing = computer.list_directory(limit=2)
    second = computer.list_directory(offset=listing["next_offset"], limit=2)
    assert {e["name"] for e in listing["entries"] + second["entries"]} == {
        "note.txt",
        ".hidden",
        "folder",
    }
    assert second["next_offset"] is None


def test_read_rejects_streams_without_blocking(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    computer = HostComputer(tmp_path)
    with pytest.raises(ValueError, match="regular files"):
        computer.read_file("pipe")
    with pytest.raises(ValueError, match="regular files"):
        computer.write_file("pipe", "text", expected_content="")


def test_write_rejects_binary_and_oversized_content(tmp_path):
    computer = HostComputer(tmp_path)
    (tmp_path / "binary").write_bytes(b"\xff")
    with pytest.raises(ValueError, match="UTF-8"):
        computer.write_file("binary", "new", expected_content="\ufffd")
    assert (tmp_path / "binary").read_bytes() == b"\xff"
    with pytest.raises(ValueError, match="1048576"):
        computer.write_file("large", "a" * 1_048_577)
    assert not (tmp_path / "large").exists()


async def test_unavailable_computer_does_not_disable_memory(tmp_path, monkeypatch):
    from franki import mcp_tools

    def unavailable(data_dir):
        raise OSError("test failure")

    monkeypatch.setattr(mcp_tools, "create_computer_server", unavailable)
    async with MCPRegistry(tmp_path / "memory.sqlite3").open() as tools:
        assert tools.errors == ["MCP server computer is unavailable."]
        assert len(tools.tools) == 4
        assert json.loads(await tools.call("docs__lookup", {"guide": "index.md"}))["ok"]
        assert json.loads(await tools.call("memory__search_memory", {"query": ""}))["ok"]


async def test_real_computer_tools_discovery_validation_dispatch_and_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    async with MCPRegistry(tmp_path / ".data" / "memory.sqlite3").open() as tools:
        assert {t["name"] for t in tools.tools if t["name"].startswith("computer__")} == {
            "computer__get_system_info",
            "computer__get_system_status",
            "computer__run_command",
            "computer__list_directory",
            "computer__search_files",
            "computer__read_file",
            "computer__write_file",
        }

        async def call(name, **arguments):
            return json.loads(await tools.call("computer__" + name, arguments))

        assert (await call("get_system_info"))["result"]["system"] == "Linux"
        path = str(tmp_path / "note.txt")
        assert (await call("write_file", path=path, content="hello"))["ok"]
        assert (await call("read_file", path=path))["result"]["content"] == "hello"
        assert (await call("list_directory", path=str(tmp_path)))["ok"]
        assert not (await call("write_file", path=path, content="oops"))["ok"]
        failed = await call("run_command", command="printf failure >&2; exit 9")
        assert not failed["ok"] and failed["result"]["exit_code"] == 9
        for arguments in (
            {"command": "touch should-not-exist", "timeout": 0},
            {"command": "true", "unexpected": True},
            {"command": 42},
        ):
            invalid = json.loads(await tools.call("computer__run_command", arguments))
            assert not invalid["ok"]
        assert not (await call("read_file", path=str(tmp_path / "missing")))["ok"]
        status = (await call("get_system_status"))["result"]
        assert 0 < status["memory_available_bytes"] <= status["memory_total_bytes"]
        assert status["uptime_seconds"] > 0
        assert all(set(item) <= {"server", "tool", "ok", "decision"} for item in tools.trace)


async def test_service_isolates_files_environment_processes_and_network(tmp_path, monkeypatch):
    from franki.executor import execute

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "never-inherit")
    data = tmp_path / "Franki"
    data.mkdir()
    (data / "settings").write_text("private")
    (tmp_path / "alias").symlink_to(data / "settings")
    (tmp_path / "hard").hardlink_to(data / "settings")
    for name in (".env", "id_ed25519", "api_key", "key.pem", "passwords"):
        (tmp_path / name).write_text("private")
    (tmp_path / "note").write_text("hello")
    os.mkfifo(tmp_path / "pipe")
    script = """
        set -eu
        test -z "${OPENAI_API_KEY-}${DBUS_SESSION_BUS_ADDRESS-}${SSH_AUTH_SOCK-}"
        for path in alias hard Franki pipe .env id_ed25519 api_key key.pem passwords /run/user /etc/shadow /sys /dev/log; do
            test ! -e "$path"
        done
        test "$(cat note)" = hello
        if (printf bad > note) 2>/dev/null; then exit 1; fi
        grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
        grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
        if python3 -I -S -c 'import socket; socket.socket()' 2>/dev/null; then exit 1; fi
        mkdir results
        cat note > results/copy
    """
    with HostComputer(tmp_path, data).command_inputs(tmp_path) as (_, _, state):
        result = await execute("run_command", {"command": script}, data, state)
    assert result["exit_code"] == 0, result
    assert (tmp_path / "results/copy").read_text() == "hello"
    assert (tmp_path / "note").read_text() == "hello"
    assert (tmp_path / "results/copy").stat().st_mode & 0o777 == 0o600


async def test_unsafe_shell_outputs_and_failed_commands_are_discarded(tmp_path, monkeypatch):
    from franki.executor import execute

    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".data"
    with HostComputer(tmp_path, data).command_inputs(tmp_path) as (_, _, state):
        pass
    for tool, arguments in [
        ("write_file", {"path": "missing", "content": "test", "expected_content": ""}),
        ("move_file", {"path": "missing", "destination": "new"}),
        ("trash_file", {"path": "missing"}),
    ]:
        assert (await execute(tool, arguments, data))["error"] == "Missing approval state."
    for command in ("ln -s /etc/passwd bad", "mkfifo bad", "touch .profile", "touch a && ln a b"):
        result = await execute("run_command", {"command": command}, data, state)
        assert "error" in result, result
    failed = await execute("run_command", {"command": "touch discard; exit 1"}, data, state)
    assert failed["exit_code"] == 1
    assert not list(tmp_path.iterdir())


async def test_exact_status_shortcuts_never_dispatch_bash(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    async with MCPRegistry(tmp_path / ".data/memory.sqlite3").open() as box:
        for command, tool in [
            ("whoami", "get_system_info"),
            ("pwd", "get_system_info"),
            ("ls ~", "list_directory"),
            ("uptime", "get_system_status"),
            ("df -h", "get_system_status"),
            ("free", "get_system_status"),
        ]:
            result = json.loads(await box.call("computer__run_command", {"command": command}))
            assert result["ok"]
            assert box.trace[-1]["tool"] == tool
        for command in ("whoami; printf ok", "ls $(pwd)", "df | cat"):
            result = json.loads(await box.call("computer__run_command", {"command": command}))
            assert result["ok"]
            assert box.trace[-1]["tool"] == "run_command"


async def test_live_clock_and_routine_commands_need_no_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    propose = AsyncMock()
    async with MCPRegistry(tmp_path / ".data/memory.sqlite3").open(propose=propose) as box:
        for tool in ("get_system_info", "get_system_status"):
            start = datetime.now().astimezone().replace(microsecond=0)
            result = json.loads(await box.call("computer__" + tool, {}))["result"]
            clock = datetime.fromisoformat(result["local_datetime"])
            assert start <= clock <= datetime.now().astimezone()
            assert clock.utcoffset() == start.utcoffset()
            assert result["day_of_week"] == clock.strftime("%A")
            assert result["timezone"] == start.tzname()

        async def run(command):
            reply = await box.invoke("computer__run_command", {"command": command})
            assert reply.status == "success", reply.content
            return json.loads(reply.content)["result"]["stdout"].strip()

        assert await run("date")
        before = datetime.now().astimezone()
        formatted = await run("date '+%A, %B %d, %Y %Z %z'")
        after = datetime.now().astimezone()
        assert formatted in {stamp.strftime("%A, %B %d, %Y %Z %z") for stamp in (before, after)}
        assert await run("printf abc | tr a-z A-Z") == "ABC"
        await run("mkdir notes && printf draft > notes/today.md")
        assert (tmp_path / "notes/today.md").read_text() == "draft"
        propose.assert_not_awaited()


async def test_automatic_shell_cannot_modify_or_remove_host_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    note = tmp_path / "note.txt"
    note.write_text("original")
    protected = tmp_path / "folder"
    protected.mkdir()
    (protected / "hidden.txt").write_text("protected")
    async with MCPRegistry(tmp_path / ".data/memory.sqlite3").open() as box:
        for command in (
            "date && rm note.txt",
            "printf changed > note.txt",
            "mv note.txt moved.txt",
            "sed -i 's/original/changed/g' note.txt",
            "mkdir folder && printf new > folder/hidden.txt",
            "sudo true",
        ):
            reply = await box.invoke("computer__run_command", {"command": command})
            assert reply.status == "error", (command, reply.content)
            assert note.read_text() == "original"
            assert (protected / "hidden.txt").read_text() == "protected"
            assert not (tmp_path / "moved.txt").exists()


async def test_isolation_unavailable_no_fallback(tmp_path, monkeypatch):
    from franki import executor

    monkeypatch.setattr(executor, "_ready", False)

    async def failure(name, arguments, data_dir):
        assert name == "probe"
        return {"available": False}

    monkeypatch.setattr(executor, "execute", failure)
    async with MCPRegistry(tmp_path / "memory.sqlite3").open() as box:
        assert box.errors == ["MCP server computer is unavailable."]
        assert all(tool["name"].startswith(("memory__", "docs__")) for tool in box.tools)


def test_project_alias_and_regular_file_guards(tmp_path, monkeypatch):
    from franki import host_worker

    home = tmp_path / "home"
    home.mkdir()
    projects = tmp_path / "drive/src"
    app = projects / "franki"
    app.mkdir(parents=True)
    monkeypatch.setattr(host_worker, "APP", app)
    (home / "src").symlink_to(projects)
    (app / "note").write_text("private")
    (projects / "other").mkdir()
    (projects / "other/note").write_text("public")
    (projects / "other/link").symlink_to(app)
    (projects / "other/hard").hardlink_to(app / "note")
    computer = HostComputer(home)
    assert computer.search_files("NOTE", "~/src")["paths"] == [str(projects / "other/note")]
    for path in (
        "src/franki/note",
        str(app / "note"),
        "src/other/link/note",
        "src/other/hard",
        "src/other/../franki/note",
        "src/other/.env",
        "src/other/private.key",
    ):
        with pytest.raises((ValueError, OSError)):
            computer.read_file(path)
    assert computer.read_file("~/src/other/note")["content"] == "public"
    (home / "src").unlink()
    (home / "src").symlink_to(app)
    with pytest.raises(OSError):
        HostComputer(home).read_file("src/note")


async def test_worker_rechecks_approved_inode_and_never_clobbers_destination(tmp_path, monkeypatch):
    from franki.executor import execute

    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".data"
    path = tmp_path / "note"
    path.write_text("original")
    state = HostComputer(tmp_path).file_state(path, path)
    path.rename(tmp_path / "old")
    path.write_text("original")
    for tool, extra in (
        ("move_file", {"destination": "next"}),
        ("read_file", {}),
        ("trash_file", {}),
        ("write_file", {"content": "new", "expected_content": "original"}),
    ):
        result = await execute(tool, {"path": "note", **extra}, data, state)
        assert "changed" in result["error"]
    assert path.read_text() == "original"
    with pytest.raises(FileExistsError):
        HostComputer(tmp_path).move_file("note", "old")
    assert path.exists()
