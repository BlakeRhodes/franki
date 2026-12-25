import asyncio
import json
import os
import shlex
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from franki.executor import execute
from franki.host_worker import OUTPUT_LIMIT, Workspace
from franki.mcp_tools import MCPRegistry
from franki.responses import instructions
from franki.settings import ResponseSettings


@pytest.fixture
def shell(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".data"

    async def run(command, *, state=None, **options):
        return await execute("run_command", {"command": command, **options}, data, state)

    return run


async def test_shell_uses_real_working_directory_and_exit_status(shell, tmp_path):
    folder = tmp_path / "a folder"
    folder.mkdir()
    result = await shell(
        "pwd; stat -c %i .; printf problem >&2; exit 7", working_directory="a folder"
    )
    assert result["exit_code"] == 7 and not result["timed_out"]
    assert result["stdout"].splitlines() == [str(folder), str(folder.stat().st_ino)]
    assert result["stderr"] == "problem"
    assert not result["stdout_truncated"]
    assert (await shell("read answer"))["exit_code"] != 0


async def test_shell_changes_are_visible_to_host_before_exit(shell, tmp_path):
    target = tmp_path / "created"
    # The host should see the shell's actual inode, including before an unsuccessful exit.
    job = asyncio.create_task(
        shell("printf first > created; sleep 1; printf second >> created; exit 4")
    )
    for _ in range(75):
        if target.exists() and target.read_bytes():
            break
        await asyncio.sleep(0.01)
    assert not job.done() and target.read_text() == "first"
    inode = target.stat().st_ino
    assert (await job)["exit_code"] == 4
    assert target.read_text() == "firstsecond" and target.stat().st_ino == inode


async def test_command_output_is_bounded_and_drained(shell):
    result = await shell("head -c 100000 /dev/zero; head -c 100000 /dev/zero >&2")
    assert result["exit_code"] == 0
    assert len(result["stdout"]) == len(result["stderr"]) == OUTPUT_LIMIT
    assert result["stdout_truncated"] and result["stderr_truncated"]


async def test_command_timeout_kills_child_processes(shell, tmp_path):
    result = await shell("printf started; (sleep 1.3; touch unexpected) & wait", timeout=1)
    assert result["exit_code"] != 0 and result["timed_out"]
    assert result["stdout"] == "started"
    await asyncio.sleep(0.5)
    assert not (tmp_path / "unexpected").exists()


async def test_command_cancellation_kills_children(shell, tmp_path):
    task = asyncio.create_task(shell("touch ready; (sleep 1; touch unexpected) & wait"))
    for _ in range(75):
        if (tmp_path / "ready").exists():
            break
        await asyncio.sleep(0.01)
    assert (tmp_path / "ready").exists() and not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(1.1)
    assert not (tmp_path / "unexpected").exists()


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


async def test_all_computer_requests_use_the_single_shell_tool(tmp_path, monkeypatch):
    from franki import computer_mcp

    monkeypatch.setenv("HOME", str(tmp_path))
    spy = AsyncMock(wraps=execute)
    monkeypatch.setattr(computer_mcp, "execute", spy)
    propose = AsyncMock()
    async with MCPRegistry(tmp_path / ".data/memory.sqlite3").open(propose=propose) as box:
        assert {t["name"] for t in box.tools if t["name"].startswith("computer__")} == {
            "computer__run_command"
        }
        prompt = instructions(ResponseSettings(), box)
        assert "computer__run_command" in prompt and "computer__get_system_info" not in prompt
        commands = [
            "whoami",
            "pwd",
            "ls -la ~",
            "uptime",
            "df -h",
            "free -h",
            "date",
            "date '+%F'",
            "printf abc | tr a-z A-Z",
        ]
        for command in commands:
            reply = await box.invoke("computer__run_command", {"command": command})
            assert reply.status == "success", (command, reply.content)
            out = json.loads(reply.content)["result"]["stdout"].strip()
            assert out
            if command == "date '+%F'":
                assert out == datetime.now().date().isoformat()
        assert out == "ABC"
        assert [call.args[1]["command"] for call in spy.await_args_list] == commands
        assert all(call.args[0] == "run_command" for call in spy.await_args_list)
        assert all(trace["tool"] == "run_command" for trace in box.trace)
        propose.assert_not_awaited()


async def test_no_legacy_file_operation_or_approval_argument_dispatches(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "keep"
    target.write_text("untouched")
    async with MCPRegistry(tmp_path / ".data/memory.sqlite3").open(propose=AsyncMock()) as box:
        for obsolete in (
            "read_file",
            "write_file",
            "delete_file",
            "trash_file",
            "move_file",
            "list_directory",
        ):
            output = json.loads(await box.call("computer__" + obsolete, {"path": "keep"}))
            assert not output["ok"]
        for args in (
            {"command": "rm keep", "approved_state": {}},
            {"command": "rm keep", "approved": True},
            {"command": "touch bad", "timeout": 0},
            {"command": 42},
            {"command": "  "},
            {"command": "true", "unexpected": True},
        ):
            reply = await box.invoke("computer__run_command", args)
            assert reply.status == "error"
        assert target.read_text() == "untouched"
        assert not (tmp_path / "bad").exists()
        box.propose.assert_not_awaited()


async def test_service_isolates_files_environment_processes_and_network(
    shell, tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "never-inherit")
    data = tmp_path / ".data"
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
        for path in alias hard .data/settings pipe .env id_ed25519 api_key key.pem passwords /run/user /etc/shadow /sys /dev/log; do
            test ! -r "$path"
        done
        test "$(cat note)" = "hello"
        grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
        grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
        if python3 -I -S -c 'import socket; socket.socket()' 2>/dev/null; then exit 1; fi
    """
    result = await shell(script)
    assert result["exit_code"] == 0, result
    result = await shell("mkdir results && cat note > results/copy")
    assert result["exit_code"] == 0, result
    assert (tmp_path / "results/copy").read_text() == "hello"
    assert (tmp_path / "results/copy").stat().st_mode & 0o777 == 0o600


async def test_new_files_and_routine_commands_do_not_need_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    propose = AsyncMock()
    async with MCPRegistry(tmp_path / ".data/memory.sqlite3").open(propose=propose) as box:
        for cmd in ("mkdir notes", "printf '%s' 'rm old' > 'text file.md'", "cat 'text file.md'"):
            assert (await box.invoke("computer__run_command", {"command": cmd})).status == "success"
        assert (tmp_path / "text file.md").read_text() == "rm old"
        assert (tmp_path / "notes").is_dir()
        propose.assert_not_awaited()
        assert "rm old" not in str(box.activity)
        assert box.activity[1]["created"] == [str(tmp_path / "text file.md")]


async def test_automatic_shell_cannot_modify_existing_entries(tmp_path, monkeypatch):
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
            "echo changed | tee note.txt",
        ):
            reply = await box.invoke("computer__run_command", {"command": command})
            assert json.loads(reply.content)["error"] == "confirmation_required"
        for command in (
            "sh -c 'rm note.txt'",
            "touch extra && sh -c 'rm note.txt'",
            "printf changed > folder/hidden.txt",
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
    workspace = Workspace(home)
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
            workspace.plan(
                "rm -- " + shlex.quote(str(home / path)), working_directory="~/src/other"
            )
    plan = workspace.plan("rm -- note", working_directory="~/src/other")
    assert plan.destructive and str(projects / "other/note") in plan.state["targets"]
    (home / "src").unlink()
    (home / "src").symlink_to(app)
    with pytest.raises(OSError):
        Workspace(home).plan("pwd", working_directory="src")


async def test_worker_rechecks_command_folder_and_target_before_execution(tmp_path, shell):
    target = tmp_path / "a file"
    target.write_text("original")
    command = "rm -- 'a file'"
    state = Workspace().plan(command).approval()
    assert "Missing approval" in (await shell(command))["error"]
    assert "changed" in (await shell("rm -f -- 'a file'", state=state))["error"]
    target.rename(tmp_path / "old")
    target.write_text("original")
    assert "changed" in (await shell(command, state=state))["error"]
    assert target.read_text() == "original"
    target.unlink()
    assert "changed" in (await shell(command, state=state))["error"]
    assert (tmp_path / "old").read_text() == "original"


@pytest.mark.parametrize("name", ["-draft", "one > two", "we're done.md", "Résumé 2026!"])
async def test_shell_respects_literal_filenames_and_heredoc_contents(shell, tmp_path, name):
    path = tmp_path / name
    quoted = shlex.quote(name)
    text = "It's literal > text and rm -- untouched."
    untouched = tmp_path / "untouched"
    untouched.write_text("keep")
    result = await shell(f"cat <<'END' > {quoted}\n{text}\nEND")
    assert result["exit_code"] == 0 and result["created"] == [str(path)]
    assert path.read_text() == text + "\n"
    assert not Workspace().plan("printf '%s' '>' untouched").destructive
    assert (await shell("printf '%s' '>' untouched"))["stdout"] == ">untouched"
    command = f"rm -- {quoted}"
    state = Workspace().plan(command).approval()
    assert list(state["targets"]) == [str(path)]
    result = await shell(command, state=state)
    assert result["exit_code"] == 0 and result["removed"] == [str(path)]
    assert not path.exists() and untouched.read_text() == "keep"


async def test_approved_command_keeps_unrelated_files_read_only(shell, tmp_path):
    named = tmp_path / "named"
    other = tmp_path / "other"
    named.write_text("one")
    other.write_text("two")
    command = "printf changed > named && test ! -w other"
    plan = Workspace().plan(command)
    assert plan.destructive
    result = await shell(command, state=plan.approval())
    assert result["exit_code"] == 0
    assert named.read_text() == "changed" and other.read_text() == "two"


@pytest.mark.parametrize(
    "expression", ["*.txt", '"$file"', "$(printf note.txt)", "`printf note.txt`"]
)
async def test_access_to_dynamic_names_is_read_only(shell, tmp_path, expression):
    path = tmp_path / "note.txt"
    path.write_text("hello")
    assert (await shell("cat *.txt"))["stdout"] == "hello"
    result = await shell(f"rm -- {expression}")
    assert "literal path" in result["error"]
    assert path.read_text() == "hello"


async def test_nested_folder_is_the_real_working_directory(shell, tmp_path):
    work = tmp_path / "docs"
    work.mkdir()
    (tmp_path / "same.txt").write_text("keep")
    target = work / "same.txt"
    target.write_text("old")
    args = {"working_directory": "~/docs"}
    command = 'rm -- "$HOME/docs/same.txt"'
    plan = Workspace().plan(command, **args)
    assert list(plan.state["targets"]) == [str(target)]
    result = await shell(command, state=plan.approval(), **args)
    assert result["exit_code"] == 0 and result["removed"] == [str(target)]
    assert (tmp_path / "same.txt").read_text() == "keep"


@pytest.mark.parametrize(
    "suffix",
    ["sh -c 'touch .hidden'", "ln -s new .hidden", "./touch .hidden", "eval 'touch .hidden'"],
)
async def test_regular_output_does_not_grant_a_script_write_access(shell, tmp_path, suffix):
    result = await shell(f"touch new && {suffix}")
    assert "error" in result
    assert not (tmp_path / ".hidden").exists()
    assert not (tmp_path / "new").exists()
