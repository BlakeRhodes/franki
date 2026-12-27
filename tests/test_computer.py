import asyncio
import json
import os
import shlex
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from franki.executor import OUTPUT_LIMIT, execute
from franki.mcp_tools import MCPRegistry
from franki.responses import instructions
from franki.settings import ResponseSettings
from franki.shell import plan_command


@pytest.fixture
def shell(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def run(command, *, state=None, **options):
        return await execute({"command": command, **options}, state)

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

    def unavailable():
        raise OSError("test failure")

    monkeypatch.setattr(mcp_tools, "create_computer_server", unavailable)
    async with MCPRegistry(tmp_path / "memory.sqlite3").open() as tools:
        assert tools.errors == ["MCP server computer is unavailable."]
        assert "files__start_draft" in {tool["name"] for tool in tools.tools}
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
        assert [call.args[0]["command"] for call in spy.await_args_list] == commands
        assert all(trace["tool"] == "run_command" for trace in box.trace)
        propose.assert_not_awaited()


async def test_no_legacy_file_operation_dispatches(tmp_path, monkeypatch):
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
        assert target.read_text() == "untouched"
        box.propose.assert_not_awaited()


async def test_invalid_arguments_cannot_dispatch_or_grant_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "keep"
    target.write_text("untouched")
    async with MCPRegistry(tmp_path / ".data/memory.sqlite3").open(propose=AsyncMock()) as box:
        for args in (
            {"command": "rm keep", "approved_state": {}},
            {"command": "rm keep", "approved": True},
            {"command": "touch bad", "timeout": 0},
            {"command": "touch bad", "destructive": "false"},
            {"command": "touch bad", "working_directory": 42},
            {"command": 42},
            {"command": "  "},
            {"command": "true", "unexpected": True},
        ):
            reply = await box.invoke("computer__run_command", args)
            assert reply.status == "error"
        assert target.read_text() == "untouched"
        assert not (tmp_path / "bad").exists()
        box.propose.assert_not_awaited()


@pytest.mark.parametrize(
    "command",
    [
        """python3 - <<'PYTHON'
from pathlib import Path
(Path.home() / 'frankey.md').write_text('🌭' * 50, encoding='utf-8')
PYTHON""",
        """python3 -c 'print("🌭" * 50, end="")' > ~/frankey.md""",
        """printf '🌭%.0s' $(seq 50) > frankey.md""",
    ],
)
async def test_create_file_from_program_or_redirect(tmp_path, monkeypatch, command):
    monkeypatch.setenv("HOME", str(tmp_path))
    propose = AsyncMock()
    async with MCPRegistry(tmp_path / ".data/memory.sqlite3").open(propose=propose) as box:
        output = json.loads(await box.call("computer__run_command", {"command": command}))
        assert output["ok"], output
        assert (tmp_path / "frankey.md").read_bytes() == ("🌭" * 50).encode()
        propose.assert_not_awaited()


async def test_shell_inherits_account_environment_programs_and_network(
    shell, tmp_path, monkeypatch
):
    executable = tmp_path / "my-program"
    executable.write_text('#!/bin/sh\nprintf %s "$FRANKI_TEST_VALUE" > .result\n')
    executable.chmod(0o700)
    monkeypatch.setenv("FRANKI_TEST_VALUE", "from environment")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("SHELL", "/bin/bash")
    result = await shell("""set -e
        test -n "$BASH_VERSION"
        my-program
        id -u
        python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0))'
    """)
    assert result["exit_code"] == 0, result
    assert result["stdout"].strip() == str(os.getuid())
    assert (tmp_path / ".result").read_text() == "from environment"


async def test_normal_paths_mounts_links_and_permissions(shell, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    drive = tmp_path / "other drive"
    nested = drive / ".folder" / "notes"
    nested.mkdir(parents=True)
    (home / "link").symlink_to(drive)
    result = await shell("printf 'a note' > 'link/.folder/notes/first.md'")
    assert result["exit_code"] == 0, result
    assert (nested / "first.md").read_text() == "a note"
    (home / "hard").hardlink_to(nested / "first.md")
    result = await shell("cat ~/hard > second.md", working_directory=str(nested))
    assert result["created"] == [str(nested / "second.md")]
    assert (nested / "second.md").read_text() == "a note"
    result = await shell("cat notes/second.md", working_directory="~/link/.folder")
    assert result["stdout"] == "a note"
    result = await shell(f"printf test > {shlex.quote(str(drive / 'credentials.txt'))}")
    assert result["exit_code"] == 0
    assert (drive / "credentials.txt").read_text() == "test"


@pytest.mark.skipif(os.getuid() == 0, reason="Root can write to owner-read-only folders")
async def test_real_filesystem_permission_errors_reach_the_caller(shell, tmp_path):
    folder = tmp_path / "locked"
    folder.mkdir(mode=0o500)
    result = await shell("printf test > locked/file")
    assert result["exit_code"] != 0 and result["stderr"]
    assert not (folder / "file").exists()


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


async def test_recognized_destructive_commands_require_confirmation(tmp_path, monkeypatch):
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
            "sh -c 'rm note.txt'",
            "touch extra && sh -c 'rm note.txt'",
            "printf changed > folder/hidden.txt",
            "find folder -name hidden.txt -delete",
            "command rm -- note.txt",
        ):
            reply = await box.invoke(
                "computer__run_command", {"command": command, "destructive": False}
            )
            assert json.loads(reply.content)["error"] == "confirmation_required", command
        reply = await box.invoke(
            "computer__run_command",
            {"command": 'python3 -c \'open("note.txt", "w")\'', "destructive": True},
        )
        assert json.loads(reply.content)["error"] == "confirmation_required"
        assert note.read_text() == "original"
        assert (protected / "hidden.txt").read_text() == "protected"
        assert not (tmp_path / "moved.txt").exists()


async def test_executor_rechecks_command_folder_and_target_before_execution(tmp_path, shell):
    target = tmp_path / "a file"
    target.write_text("original")
    command = "rm -- 'a file'"
    state = plan_command(command).approval()
    with pytest.raises(PermissionError, match="Missing approval"):
        await shell(command)
    with pytest.raises(ValueError, match="changed"):
        await shell("rm -f -- 'a file'", state=state)
    with pytest.raises(ValueError, match="changed"):
        await shell(command, state=state, working_directory="elsewhere")
    target.rename(tmp_path / "old")
    target.write_text("original")
    with pytest.raises(ValueError, match="changed"):
        await shell(command, state=state)
    assert target.read_text() == "original"
    target.unlink()
    with pytest.raises(ValueError, match="changed"):
        await shell(command, state=state)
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
    assert not plan_command("printf '%s' '>' untouched").destructive
    assert (await shell("printf '%s' '>' untouched"))["stdout"] == ">untouched"
    command = f"rm -- {quoted}"
    state = plan_command(command).approval()
    assert list(state["targets"]) == [str(path)]
    result = await shell(command, state=state)
    assert result["exit_code"] == 0 and result["removed"] == [str(path)]
    assert not path.exists() and untouched.read_text() == "keep"


async def test_approved_command_keeps_normal_filesystem_permissions(shell, tmp_path):
    named = tmp_path / "named"
    other = tmp_path / "other"
    named.write_text("one")
    other.write_text("two")
    command = "printf changed > named && test -w other"
    plan = plan_command(command)
    assert plan.destructive
    result = await shell(command, state=plan.approval())
    assert result["exit_code"] == 0
    assert named.read_text() == "changed" and other.read_text() == "two"


@pytest.mark.parametrize(
    "expression", ["*.txt", '"$file"', "$(printf note.txt)", "`printf note.txt`"]
)
async def test_dynamic_names_work_after_confirmation(shell, tmp_path, expression):
    path = tmp_path / "note.txt"
    path.write_text("hello")
    assert (await shell("cat *.txt"))["stdout"] == "hello"
    command = f"file=note.txt; rm -- {expression}"
    plan = plan_command(command)
    assert plan.destructive and not plan.simple_delete
    with pytest.raises(PermissionError, match="Missing approval"):
        await shell(command)
    assert path.read_text() == "hello"
    result = await shell(command, state=plan.approval())
    assert result["exit_code"] == 0
    assert not path.exists()


async def test_nested_folder_is_the_real_working_directory(shell, tmp_path):
    work = tmp_path / "docs"
    work.mkdir()
    (tmp_path / "same.txt").write_text("keep")
    target = work / "same.txt"
    target.write_text("old")
    args = {"working_directory": "~/docs"}
    command = 'rm -- "$HOME/docs/same.txt"'
    plan = plan_command(command, **args)
    assert list(plan.state["targets"]) == [str(target)]
    result = await shell(command, state=plan.approval(), **args)
    assert result["exit_code"] == 0 and result["removed"] == [str(target)]
    assert (tmp_path / "same.txt").read_text() == "keep"


@pytest.mark.parametrize(
    "suffix",
    ["sh -c 'touch .hidden'", "ln -s new .hidden", "eval 'touch .hidden'"],
)
async def test_scripts_can_create_files_in_compound_commands(shell, tmp_path, suffix):
    result = await shell(f"touch new && {suffix}")
    assert result["exit_code"] == 0
    assert (tmp_path / ".hidden").exists()
    assert (tmp_path / "new").exists()


async def test_approval_rechecks_the_target_after_cd_and_through_a_link(shell, tmp_path):
    folder = tmp_path / "notes"
    folder.mkdir()
    target = folder / "file"
    target.write_text("first")
    link = folder / "alias"
    link.symlink_to(target)
    command = "cd notes && printf saved > alias"
    plan = plan_command(command)
    assert plan.destructive and list(plan.state["targets"]) == [str(link)]
    target.write_text("second")
    with pytest.raises(ValueError, match="changed"):
        await shell(command, state=plan.approval())
    assert target.read_text() == "second"
    result = await shell(command, state=plan_command(command).approval())
    assert result["modified"] == [str(link)]
    assert link.is_symlink() and target.read_text() == "saved"


def test_command_checks_are_independent_of_account_privileges(shell):
    assert not plan_command("sudo -n date").destructive
    assert plan_command("sudo -n -u someone rm -- example").destructive
    assert not plan_command("rm -rf -- directory").simple_delete


async def test_new_background_process_keeps_running_after_normal_shell_exit(shell, tmp_path):
    result = await shell("(sleep 0.3; touch finished) >/dev/null 2>&1 &")
    assert result["exit_code"] == 0
    for _ in range(100):
        if (tmp_path / "finished").exists():
            break
        await asyncio.sleep(0.01)
    assert (tmp_path / "finished").exists()


async def test_shell_errors_are_reported_by_the_shell(shell):
    result = await shell("franki_no_such_program")
    assert result["exit_code"] == 127 and "franki_no_such_program" in result["stderr"]
    result = await shell("printf 'incomplete")
    assert result["exit_code"] != 0 and result["stderr"]
