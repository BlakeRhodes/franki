"""Failure evidence must survive a turn without retaining arbitrary shell text."""

import json
from pathlib import Path

import pytest
from test_browser_chat import chat, send
from test_browser_voice import host  # noqa: F401
from test_orchestration import use_model
from test_turns import command

from franki import diagnostics
from franki.settings import ResponseSettings
from franki.timing import TurnTiming


@pytest.mark.parametrize("provider", ["ollama", "openai"])
async def test_explain_failed_write_from_history(host, tmp_path, provider):  # noqa: F811
    host.receiver.settings.data["response"]["provider"] = provider
    model = use_model(
        host,
        [
            command("printf SECRET_STDOUT"),
            command("printf PRIVATE > private-name && PATH=/nonexistent kotlinc private-name"),
        ],
    )
    async with await chat(host) as ws:
        result = await send(ws, text="Set up my development environment", new_chat=True)
        assert result["status"] == "partial"
        assert "code 127" in result["text"] and "couldn't find kotlinc" in result["text"]
        assert "1 created" in result["text"]
        assert (tmp_path / "private-name").read_text() == "PRIVATE"
        row = host.store.one("SELECT * FROM exchanges ORDER BY seq DESC LIMIT 1")
        entries = json.loads(row["activity"])
        assert entries[0]["outcome"] == "completed"
        assert entries[1]["outcome"] == "failed" and entries[1]["operation"] == "write"
        assert entries[1]["verification"] == "incomplete"
        assert entries[1]["reason"] == "command_not_found"
        assert host.store.read(row["id"])["command_outcomes"][-1]["exit_code"] == 127
        log = (host.receiver.recordings / row["recording"]).with_suffix(".events.jsonl").read_text()
        assert "code 127" in log and "Readback unavailable" not in log
        for private in ("private-name", "PRIVATE", "SECRET_STDOUT", "/nonexistent"):
            assert private not in row["activity"] + log + result["text"]
        host.receiver.responses.tasks.tasks.clear()
        for question in ("what failed here?", "What went wrong?", "Why did that fail?"):
            answer = await send(ws, text=question)
            assert "code 127" in answer["text"] and "1 earlier shell command" in answer["text"]
            assert "confirmation" not in answer
        other = await send(ws, text="What failed here?", new_chat=True)
        assert "kotlinc" not in other["text"]
    assert model.await_count == 2


async def test_approved_failure_is_not_denial(host):  # noqa: F811
    model = use_model(host, [command("exit 23", destructive=True)])
    async with await chat(host) as ws:
        proposal = await send(ws, text="Set up the tools")
        result = await send(ws, confirmation=proposal["confirmation"]["recording"], approve=True)
        assert result["status"] == "partial"
        assert "after approval" in result["text"] and "code 23" in result["text"]
        answer = await send(ws, text="What went wrong?")
        assert "after approval" in answer["text"] and "code 23" in answer["text"]
    assert model.await_count == 1


def test_old_record_and_sharing(tmp_path):
    path = tmp_path / "chat-old.json"
    timing = TurnTiming(path, "chat")
    timing.event("tools", "#11 computer.run_command · started")
    timing.event("verify", "Local write · incomplete · 2.65 ms · 1 outstanding")
    timing.event("tools", "#11 computer.run_command · failed · 0.044s")
    timing.summary.write_text(json.dumps(timing.data))
    assert "Step 11 ran and failed" in diagnostics.legacy_failure(path)
    assert "file write" in diagnostics.legacy_failure(path)
    assert "sharing" in diagnostics.explain_previous(
        None, "topic", Path("now"), ResponseSettings(share_commands=False)
    )


@pytest.mark.parametrize(
    ("code", "error", "reason"),
    [
        (1, "permission denied SECRET", "permission_denied"),
        (1, "no such file or directory SECRET", "missing_file"),
        (2, "unrecognized SECRET", "failed"),
        (127, "zsh:1: command not found: SECRET", "command_not_found"),
    ],
)
def test_error_categories(code, error, reason):
    record = diagnostics.command_record(
        {"command": "SECRET"}, {"stderr": error, "exit_code": code}, 2, False
    )
    assert record["reason"] == reason
    assert "SECRET" not in str(record) + diagnostics.explain(record)


async def test_verification_failure_is_distinct_from_command_failure(host):  # noqa: F811
    model = use_model(
        host,
        [
            command(
                "printf PRIVATE > report",
                verification=[{"path": "report", "exact_text": "expected"}],
            )
        ],
    )
    async with await chat(host) as ws:
        first = await send(ws, text="Create the report")
        assert first["status"] == "partial"
        answer = await send(ws, text="What has gone wrong?")
        assert "exited successfully" in answer["text"]
        assert "exact text check failed" in answer["text"]
        assert "PRIVATE" not in answer["text"]
    assert model.await_count == 1


def test_timeout_is_distinct_from_signal():
    record = diagnostics.command_record(
        {"command": "sleep 20"}, {"exit_code": -9, "timed_out": True}, 4, False
    )
    assert "timed out" in diagnostics.explain(record)
    assert "signal" not in diagnostics.explain(record)
