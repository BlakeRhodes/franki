"""Persistent requests through the signed-in Chat and Talk interfaces."""

import asyncio
from unittest.mock import AsyncMock

import pytest
import test_browser_voice as voice
from test_browser_chat import chat, send
from test_mcp_edits import TOOLS, configure, result
from test_mcp_oauth import approval_form
from test_turns import reply, tool, until

from franki.background import command
from franki.responses import ResponseClient, instructions

host = voice.host


@pytest.mark.parametrize(
    "text",
    [
        "What is a background task?",
        "Don't run this in the background.",
        "Explain how to use /background",
        "Write about background tasks",
        "What processes are running in the background?",
        "Can you work in the background?",
        "This could take a long time.",
        "Do not do that in the background.",
        "List processes running in the background.",
        "In the background of the picture, what is that?",
        "Background task management is confusing.",
        "Say 'in the background, start a task'.",
    ],
)
def test_no_automatic_promotion(text):
    assert command(text) is None


async def api(host, **kwargs):
    response = await host.client.post("/tasks", json=kwargs, headers=host.headers)
    data = await response.json()
    assert response.status == 200, data
    return data


def status(host, number=1):
    return host.store.one("SELECT status FROM background_tasks WHERE id=?", number)["status"]


async def test_queue_survives_disconnect_and_does_not_block_chat(host):
    release = asyncio.Event()

    async def reply(text, config, history, toolbox):
        if text == "Compare the results":
            assert history[-1]["content"] == "old results"
            await release.wait()
            return "Seven matches"
        return "old results"

    host.model.generate.side_effect = reply
    async with await chat(host) as ws:
        await send(ws, text="Find the data")
        result = await send(ws, text="Compare the results in the background.")
        assert "task 1" in result["text"]
    async with await chat(host) as ws:
        await until(lambda: host.model.generate.await_count == 2)
        assert (await send(ws, text="Another question"))["text"] == "old results"
        assert "running" in (await send(ws, text="What are you working on?"))["text"]
        assert (await api(host))["tasks"][0]["status"] == "running"
        release.set()
        await until(lambda: status(host) == "completed")
        assert "Seven matches" in (await send(ws, text="Check task one."))["text"]
        assert "Seven matches" in (await api(host, id=1))["answer"]
        thread = await host.client.post(
            "/memory/chat", headers=host.headers, json={"id": result["conversation_id"]}
        )
        assert "Seven matches" in (await thread.json())["turns"][-1]["assistant_text"]
    assert not host.speech.synthesizer.calls


async def test_explicit_voice_task_and_cancellation(host):
    async def slow(*args, **kwargs):
        await asyncio.Event().wait()

    host.model.generate.side_effect = slow
    path = await voice.say(host, "In the background, check the forecast.")
    await voice.play(host.ws)
    await until(lambda: host.model.generate.await_count)
    assert host.model.generate.await_args.args[0] == "check the forecast."
    await until(lambda: host.speech.result(path)["status"] == "played")
    await voice.say(host, "Cancel task one.")
    await voice.play(host.ws)
    await until(lambda: status(host) == "cancelled")
    assert host.model.generate.await_count == 1


async def test_restart_recovers_unfinished_work_but_never_replays_a_write(host, tmp_path):
    wrote = asyncio.Event()

    async def slow(text, config, history, toolbox):
        await toolbox.call("computer__run_command", {"command": "printf hi > sample.txt"})
        wrote.set()
        await asyncio.Event().wait()

    host.model.generate.side_effect = slow
    worker = host.receiver.responses
    async with await chat(host) as ws:
        await send(ws, text="/background Write sample.txt")
        await asyncio.wait_for(wrote.wait(), 5)
        assert (tmp_path / "sample.txt").read_text() == "hi"
        await send(ws, text="/background Do another task")
    assert status(host, 2) == "queued"
    await worker.close()
    host.model.generate.side_effect = None
    await worker.start()
    await until(lambda: status(host, 2) == "completed")
    assert status(host) == "interrupted"
    assert host.model.generate.await_count == 2
    assert host.model.generate.await_args.args[0] == "Do another task"
    await worker.close()
    await worker.start()
    assert not worker.background.jobs


async def test_review_is_separate_and_cannot_be_replayed(host, tmp_path):
    target = tmp_path / "example.txt"
    target.write_text("original")

    async def propose(text, config, history, toolbox):
        await toolbox.call("computer__run_command", {"command": "printf updated > example.txt"})

    host.model.generate.side_effect = propose
    async with await chat(host) as ws:
        await send(ws, text="/background Update my note")
    await until(lambda: status(host) == "awaiting approval")
    assert not host.receiver.confirmations.valid()
    assert (await host.client.post("/tasks", json={})).status == 401
    assert target.read_text() == "original"
    review = await api(host, id=1, review=True)
    assert "example.txt" in review["approval"]["detail"]
    body = {"id": 1, "token": "wrong", "choice": "ALLOW_ONCE"}
    assert (await host.client.post("/tasks", headers=host.headers, json=body)).status == 400
    assert target.read_text() == "original"
    body["token"] = review["token"]
    await api(host, **body)
    assert (await host.client.post("/tasks", headers=host.headers, json=body)).status == 400
    await until(lambda: status(host) == "completed")
    assert target.read_text() == "updated"


async def test_confirm_and_server_form_are_distinct_and_resume_the_task(host, monkeypatch):
    args = {"title": "Hello", "body": "Hello from a task"}
    monkeypatch.setitem(TOOLS, "propose_knowledge", list(args))
    settings = host.receiver.settings
    session = configure(settings, monkeypatch, "kms")
    settings.save_tool_policy(
        {
            "server": "kms",
            "url": settings.mcp_servers[0]["url"],
            "permissions": {"propose_knowledge": "confirm"},
        }
    )
    session.call_tool.side_effect = [
        approval_form(),
        result({"proposal_id": "P1", "status": "pending"}),
    ]
    client = ResponseClient()
    client.openai = AsyncMock(
        side_effect=[tool("kms__propose_knowledge", args), reply("P1 pending review.")]
    )
    host.model.generate.side_effect = client.generate
    async with await chat(host) as ws:
        await send(ws, text="/background Submit my KMS proposal")
    await until(lambda: status(host) == "awaiting approval")
    first = await api(host, id=1, review=True)
    session.call_tool.assert_not_awaited()
    await api(host, id=1, token=first["token"], choice="ALLOW_TOOL_ALWAYS")
    await until(lambda: status(host) == "awaiting approval")
    second = await api(host, id=1, review=True)
    assert "Message preview" in second["approval"]["detail"]
    assert second["token"] != first["token"]
    assert settings.mcp_servers[0]["permissions"]["propose_knowledge"] == "confirm"
    await api(host, id=1, token=second["token"], choice="ALLOW_ONCE")
    await until(lambda: status(host) not in ("queued", "running", "awaiting approval"))
    answer = await api(host, id=1)
    assert "P1 pending review." in answer["answer"], answer
    assert session.call_tool.await_count == 2
    assert settings.mcp_servers[0]["permissions"]["propose_knowledge"] == "allow"


async def test_forgetting_removes_work_and_blocks_late_tool_calls(host, tmp_path):
    release = asyncio.Event()

    async def slow(text, config, history, toolbox):
        await release.wait()
        await toolbox.call("computer__run_command", {"command": "printf hi > unwanted.txt"})
        return "Late reply"

    host.model.generate.side_effect = slow
    async with await chat(host) as ws:
        await send(ws, text="/background Check my files")
    await until(lambda: host.model.generate.await_count)
    identifier = host.store.one("SELECT id FROM exchanges")["id"]
    assert host.store.forget(identifier)["deleted"]
    release.set()
    await until(lambda: not host.receiver.responses.background.jobs)
    assert not (await api(host))["tasks"]
    assert not (tmp_path / "unwanted.txt").exists()
    assert not host.store.one("SELECT id FROM exchanges")


async def test_restart_drops_pending_consent_and_changed_configuration(host, tmp_path):
    target = tmp_path / "example.txt"
    target.write_text("original")

    async def propose(text, config, history, toolbox):
        await toolbox.call("computer__run_command", {"command": "printf updated > example.txt"})

    host.model.generate.side_effect = propose
    worker = host.receiver.responses
    async with await chat(host) as ws:
        await send(ws, text="/background Update my note")
    await until(lambda: status(host) == "awaiting approval")
    first = await api(host, id=1, review=True)
    await worker.close()
    await worker.start()
    await until(lambda: status(host) == "awaiting approval")
    second = await api(host, id=1, review=True)
    assert second["token"] != first["token"]
    response = await host.client.post(
        "/tasks",
        json={"id": 1, "token": first["token"], "choice": "ALLOW_ONCE"},
        headers=host.headers,
    )
    assert response.status == 400
    await worker.close()
    host.receiver.settings.save_tool_policy({"computer_enabled": False})
    await worker.start()
    await until(lambda: status(host) == "failed")
    assert host.model.generate.await_count == 2
    assert target.read_text() == "original"


async def test_cancel_queued_task_and_continue_past_provider_failure(host):
    release = asyncio.Event()

    async def provider(text, config, history, toolbox):
        if text == "First":
            await release.wait()
            raise RuntimeError("private provider details")
        return "Next result"

    host.model.generate.side_effect = provider
    async with await chat(host) as ws:
        for text in ("First", "Cancelled", "Last"):
            await send(ws, text="/background " + text)
    assert status(host, 2) == "queued"
    assert (
        await host.client.post(
            "/tasks",
            headers={**host.headers, "X-franki-CSRF": "wrong"},
            json={"id": 2, "cancel": True},
        )
    ).status == 403
    await api(host, id=2, cancel=True)
    release.set()
    await until(lambda: status(host, 3) == "completed")
    assert status(host) == "failed"
    assert "private provider details" not in (await api(host, id=1))["answer"]
    assert status(host, 2) == "cancelled"
    assert [call.args[0] for call in host.model.generate.await_args_list] == ["First", "Last"]
    assert "Next result" in (await api(host, id=3))["answer"]


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        (
            "Hey Frankie, run a background task that updates all of my installed software.",
            ("start", "update all of my installed software."),
        ),
        (
            "Hi, Franki, could you please run a background task to check disk space?",
            ("start", "check disk space?"),
        ),
        (
            "Frankie, queue a background task that will compare A and B.",
            ("start", "compare A and B."),
        ),
        ("Hey Franki, check task two.", ("show", 2)),
        ("Hey Frankie, don't run a background task that updates my laptop.", None),
        ("How do I run a background task to update software?", None),
        ("Explain what 'run a background task' means.", None),
        ("Hey Frankie, can you run a background task?", ("start", "")),
    ],
)
def test_explicit_spoken_background_commands(spoken, expected):
    assert command(spoken) == expected


async def test_addressed_voice_task_queues_once_with_execution_prompt(host):
    async def respond(text, config, history, toolbox):
        prompt = instructions(config, toolbox)
        assert "already requested this background task" in prompt
        assert "how to start one" not in prompt
        assert text == "check the installed software."
        assert "computer__run_command" in {tool["name"] for tool in toolbox.tools}
        return "Test inventory complete."

    host.model.generate.side_effect = respond
    await voice.say(host, "Hey Frankie, run a background task that checks the installed software.")
    await voice.play(host.ws)
    await until(lambda: status(host) in {"failed", "completed"})
    assert (await api(host, id=1))["answer"].endswith("Test inventory complete.")
    assert host.model.generate.await_count == 1
    assert len(host.speech.synthesizer.calls) == 1
    assert host.speech.synthesizer.calls[0].startswith("Queued background task 1.")
