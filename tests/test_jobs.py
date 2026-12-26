"""Integration tests with a real worker, graph, MCP shell and simulated Echo."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_responses import config_body, transcript
from test_speech import SilentSynthesizer, connected

from franki import jobs
from franki.agent import Call, Step
from franki.conversation import Conversations
from franki.memory import MemoryStore
from franki.receiver import Receiver
from franki.responses import ResponseClient, ResponseWorker
from franki.settings import Settings
from franki.speech import SpeechWorker
from franki.timing import TurnTiming, current


def command(text, **kwargs):
    args = {"command": text, **kwargs}
    return tool("computer__run_command", args)


def tool(name, args):
    cid = uuid4().hex
    return Step(
        "",
        [Call(name, args, cid)],
        [{"type": "function_call", "name": name, "arguments": json.dumps(args), "call_id": cid}],
    )


def reply(text):
    return Step(text, [], [])


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def echo(tmp_path, monkeypatch, provider, **options):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings(tmp_path)
    settings.save_response(config_body(**options))
    settings.save_tool_policy({"computer_enabled": True})
    speaker, connection = connected(tmp_path / "initial.wav")
    synth = SilentSynthesizer()
    speech = SpeechWorker(tmp_path, speaker, synth)
    store = MemoryStore(tmp_path / "memory.sqlite3")
    client = ResponseClient()
    client.choose_topic = AsyncMock(return_value={"topic_id": None, "title": "A task"})
    client.openai = AsyncMock(side_effect=provider)
    worker = ResponseWorker(tmp_path, settings, client, speech.enqueue, Conversations(store))
    receiver = Receiver(
        tmp_path, responses=worker, settings=settings, speaker=speaker, speech=speech
    )
    voice = receiver.confirmations
    manager = receiver.jobs

    async def say(text):
        path = transcript(tmp_path, "atom-" + uuid4().hex + ".wav", text)
        timing = TurnTiming(path, "capture_end_received")
        timing.device_session = "test"
        manager.new_capture()
        speaker.begin_capture()
        voice.begin(connection)
        voice.captured(timing)
        speaker.finish_capture(path.name)
        receiver.sounds.start(timing)
        voice.transcribed(timing, {"status": "completed", "text": text})
        ctx = current.set(timing)
        try:
            worker.enqueue(path)
        finally:
            current.reset(ctx)
        async with asyncio.timeout(6):
            await worker.queue.join()
            await speech.queue.join()
        return timing

    await speech.start()
    await worker.start()
    try:
        yield SimpleNamespace(
            say=say,
            manager=manager,
            speech=synth.calls,
            speaker=speaker,
            voice=voice,
            store=store,
            provider=client.openai,
            settings=settings,
            result=lambda t: worker.result(t.recording),
        )
    finally:
        await worker.close()
        voice.reset()
        await speech.close()
        store.close()


async def test_multiple_spoken_approvals_resume_the_same_objective_once(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("old a")
    (tmp_path / "b").write_text("old b")
    steps = [
        command("printf first > a"),
        command("cat a"),
        command("printf second > b"),
        command("cat b"),
        reply("Both are updated."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        one = await h.say("Replace both documents and check them.")
        assert h.result(one)["confirmation"] == "requested"
        assert h.voice.deadline and (tmp_path / "a").read_text() == "old a"
        two = await h.say("Yes, go ahead.")
        assert h.result(two)["confirmation"] == "requested"
        assert (tmp_path / "a").read_text() == "first"
        assert (tmp_path / "b").read_text() == "old b"
        assert len(h.speech) == 2 and "second" in h.speech[-1]
        three = await h.say("Sure!")
        assert (tmp_path / "b").read_text() == "second"
        assert h.result(three)["text"] == "Both are updated."
        assert h.voice.action is None and h.provider.await_count == 5
        assert one.budget is two.budget is three.budget
        resources = [turn.data["metadata"]["resources"] for turn in (one, two, three)]
        assert [r["model_requests"] for r in resources] == [1, 3, 5]
        assert [r["tool_attempts"] for r in resources] == [1, 3, 4]
        assert all(
            "Replace both" in str(args[0][0]) and "Yes, go ahead" not in str(args[0][0])
            for args in h.provider.await_args_list
        )
        assert "printf" not in str(three.data)


async def test_long_request_promotes_and_yields_to_conversation(tmp_path, monkeypatch):
    release = asyncio.Event()

    async def provider(messages, *_):
        if "the slow task" in messages[0]["content"]:
            if messages[-1].get("type") == "function_call_output":
                return reply("I checked the clock.")
            await release.wait()
            return command("date")
        return reply("Four.")

    async with echo(tmp_path, monkeypatch, provider, task_limits={"promotion_seconds": 1}) as h:
        original = await h.say("Start the slow task.")
        assert original.background and original.task_id == "1"
        assert not h.speaker.feedback.active
        await until(lambda: any("background" in t for t in h.speech))
        quick = await h.say("What's two plus two?")
        assert h.result(quick)["text"] == "Four." and h.speech[-1] == "Four."
        status = await h.say("How's it going?")
        assert "Task 1 is running" in h.result(status)["text"]
        release.set()
        await until(lambda: any("checked the clock" in t for t in h.speech))
        assert h.result(original)["tools_used"] == [
            {"server": "computer", "tool": "run_command", "ok": True}
        ]
        assert not h.manager.jobs and not h.manager.store.load()
        assert h.speaker.latest_recording == status.recording.name


async def test_background_prompt_waits_for_the_foreground_and_requires_a_new_reply(
    tmp_path, monkeypatch
):
    target = tmp_path / "f"
    target.write_text("old")
    ready = asyncio.Event()

    async def provider(messages, *_):
        if "background" in messages[0]["content"]:
            await ready.wait()
            if messages[-1].get("type") == "function_call_output":
                return reply("Removed it.")
            return command("rm -- f")
        ready.set()
        await asyncio.sleep(0.1)
        return reply("The answer is four.")

    async with echo(tmp_path, monkeypatch, provider) as h:
        original = await h.say("Remove f in the background.")
        await until(lambda: h.provider.await_count == 1)
        await h.say("What is two plus two?")
        await until(lambda: h.voice.deadline is not None)
        assert original.background
        assert "The answer is four." in h.speech and "Permanently delete f" in h.speech[-1]
        assert target.exists()
        assert h.manager.jobs[1].state == "waiting for approval"
        result = await h.say("Yes.")
        assert h.result(result)["text"] == "Removed it."
        assert not target.exists() and not h.manager.jobs


async def test_pause_restart_resume_preserves_progress_without_raw_outputs(tmp_path, monkeypatch):
    started = asyncio.Event()

    async def provider(messages, *_):
        if len(messages) == 1:
            return command("printf secret_output > artifact")
        started.set()
        await asyncio.Event().wait()

    async with echo(tmp_path, monkeypatch, provider) as h:
        original = await h.say("Create the sample file in the background.")
        await until(started.is_set)
        pause = await h.say("Pause the task.")
        assert h.result(pause)["text"] == "Task 1 paused."
        await until(lambda: not h.manager.running)
        assert h.result(original)["status"] == "paused"
        assert h.manager.store.load()[0][1].usage["model_requests"] == 2
        assert h.manager.jobs[1].checkpoint.actions[0]["created"] == [str(tmp_path / "artifact")]
        db = tmp_path / "tasks.sqlite3"
        assert db.stat().st_mode & 0o777 == 0o600
        assert (
            b"secret_output" not in db.read_bytes() and b"Create the sample" not in db.read_bytes()
        )
    async with echo(
        tmp_path, monkeypatch, [command("cat artifact"), reply("I checked the file.")]
    ) as h:
        assert h.manager.jobs[1].state == "paused" and not h.manager.running
        status = await h.say("What's the status of task one?")
        assert "paused" in h.result(status)["text"] and h.provider.await_count == 0
        resume = await h.say("Resume task one.")
        assert resume.background
        await until(lambda: not h.manager.running)
        assert h.result(resume)["text"] == "I checked the file."
        prompt = h.provider.await_args_list[0].args[0][-1]["content"]
        assert (
            "Create the sample file" in prompt
            and "artifact" in prompt
            and "secret_output" not in prompt
        )
        assert not h.manager.store.load()


async def test_cancel_and_capacity_are_local_and_dont_restart_work(tmp_path, monkeypatch):
    async def wait(*_):
        await asyncio.Event().wait()

    async with echo(tmp_path, monkeypatch, wait) as h:
        first = await h.say("Do this in the background.")
        await until(lambda: h.provider.await_count == 1)
        await h.say("Do another in the background.")
        await until(lambda: h.provider.await_count == 2)
        third = await h.say("Do a third thing in the background.")
        assert "two tasks" in h.result(third)["text"]
        ambiguous = await h.say("Pause the task.")
        assert "Which task number" in h.result(ambiguous)["text"]
        await h.say("Cancel task one.")
        await until(lambda: h.result(first)["status"] == "cancelled")
        assert list(h.manager.jobs) == [2]
        h.manager.disconnect()
        await until(lambda: not h.manager.running)
        assert h.provider.await_count == 2
        assert h.manager.jobs[2].state == "paused"
        assert len(h.manager.store.load()) == 1


async def test_cooperative_pause_waits_for_the_current_shell_step(tmp_path, monkeypatch):
    stages = [command("touch started; sleep .45; printf settled > result")]
    async with echo(tmp_path, monkeypatch, stages) as h:
        turn = await h.say("Do the work in the background.")
        await until((tmp_path / "started").exists)
        pause = await h.say("Pause my task.")
        assert "after the current action" in h.result(pause)["text"]
        await until(lambda: not h.manager.running)
        assert h.result(turn)["status"] == "paused"
        assert (tmp_path / "result").read_text() == "settled"
        cp = h.manager.store.load()[0][1]
        assert cp.in_flight is None and len(cp.effects) == 1
        assert len(cp.actions) == 1 and h.provider.await_count == 1


@pytest.mark.parametrize("reason", ["cancel", "disconnect"])
async def test_interrupt_actually_terminates_a_running_shell_group(tmp_path, monkeypatch, reason):
    stages = [command("touch started; sleep .7; touch late")]
    async with echo(tmp_path, monkeypatch, stages) as h:
        turn = await h.say("Start in the background.")
        await until((tmp_path / "started").exists)
        if reason == "cancel":
            await h.say("Cancel that.")
        else:
            h.manager.disconnect()
        await until(lambda: not h.manager.running)
        assert h.result(turn)["status"] == ("cancelled" if reason == "cancel" else "paused")
        if reason == "disconnect":
            assert h.manager.store.load()[0][1].in_flight
            resume = await h.say("Resume task one.")
            assert "may have run" in h.result(resume)["text"]
        await asyncio.sleep(0.8)
        assert not (tmp_path / "late").exists()
        assert h.provider.await_count == 1


async def test_simultaneous_writes_recheck_overwrite_after_path_lock(tmp_path, monkeypatch):
    stages = [
        command("touch started; sleep .4; printf original > target"),
        command("printf newer > target"),
        command("cat target"),
        reply("Done."),
    ]
    async with echo(tmp_path, monkeypatch, stages) as h:
        await h.say("Start in the background.")
        await until((tmp_path / "started").exists)
        second = await h.say("Write to the same target.")
        await until(lambda: not h.manager.running)
        assert (tmp_path / "target").read_text() == "original"
        assert "couldn't verify" in h.result(second)["text"]


async def test_background_progress_waits_for_capture_and_is_coalesced(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "PROGRESS_EVERY", 0.05)
    gate = asyncio.Event()

    async def provider(messages, *_):
        if len(messages) == 1:
            return tool(
                "write_todos",
                {
                    "todos": [
                        {"content": "do not speak this step", "status": "completed"},
                        {"content": "another step", "status": "pending"},
                    ]
                },
            )
        await gate.wait()
        return reply("All done.")

    async with echo(tmp_path, monkeypatch, provider) as h:
        await h.say("In the background, run the steps.")
        h.speaker.capturing = True
        await until(lambda: h.provider.await_count >= 2)
        await asyncio.sleep(0.25)
        assert not h.speech
        h.speaker.capturing = False
        await until(lambda: any("1 of 2" in t for t in h.speech))
        await asyncio.sleep(0.25)
        assert len(h.speech) == 1
        assert "do not speak" not in str(h.speech)
        await h.say("Cancel task one.")


async def test_background_request_cannot_resume_after_forgetting_goal(tmp_path, monkeypatch):
    async def wait(*_):
        await asyncio.Event().wait()

    async with echo(tmp_path, monkeypatch, wait) as h:
        await h.say("Count the stars in the background.")
        await until(lambda: h.provider.await_count == 1)
        await h.say("Pause task one.")
        await until(lambda: not h.manager.running)
        h.store.forget(h.store.search("stars")["matches"][0]["id"])
        response = await h.say("Resume task one.")
        assert not response.background and h.provider.await_count == 1
        assert (
            "can’t access" in h.result(response)["text"] or "matching" in h.result(response)["text"]
        )


async def test_repeated_change_gets_no_second_prompt_even_with_a_new_call_id(tmp_path, monkeypatch):
    steps = [
        command("printf done > artifact"),
        command("printf done > artifact"),
        command("cat artifact"),
        reply("It reads done."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        t = await h.say("Write my artifact.")
        assert h.result(t)["text"] == "It reads done."
        assert not h.voice.valid() and len(t.job.checkpoint.effects) == 1
        assert "already attempted" in h.provider.await_args_list[2].args[0][-1]["output"]
        assert h.result(t)["tools_used"][1]["decision"] == "deny"


async def test_concurrent_proposals_never_share_an_approval(tmp_path, monkeypatch):
    for name in ("first", "second"):
        (tmp_path / name).write_text(name)
    gate = asyncio.Event()

    async def provider(messages, *_):
        if messages[-1].get("type") == "function_call_output":
            return reply("Removed one file.")
        name = "first" if "first" in messages[-1]["content"] else "second"
        await gate.wait()
        return command("rm -- " + name)

    async with echo(tmp_path, monkeypatch, provider) as h:
        await h.say("Remove first in the background.")
        await h.say("Remove second in the background.")
        await until(lambda: h.provider.await_count == 2)
        gate.set()
        await until(lambda: h.voice.deadline is not None)
        target = h.voice.action.arguments
        await h.say("Yes please.")
        await until(lambda: h.voice.deadline is not None)
        assert h.voice.action.arguments != target
        assert sum((tmp_path / p).exists() for p in ("first", "second")) == 1
        await h.say("Cancel.")
        assert sum((tmp_path / p).exists() for p in ("first", "second")) == 1
        assert not h.manager.jobs


async def test_new_capture_preempts_a_slow_foreground_model_before_automatic_promotion(
    tmp_path, monkeypatch
):
    started = asyncio.Event()

    async def provider(messages, *_):
        if messages[-1]["content"] == "First question":
            started.set()
            await asyncio.Event().wait()
        return reply("I heard the new question.")

    async with echo(tmp_path, monkeypatch, provider) as h:
        first = asyncio.create_task(h.say("First question"))
        await until(started.is_set)
        second = await h.say("Let me rephrase")
        original = await first
        assert h.result(original)["status"] == "superseded"
        assert h.speech == [h.result(second)["text"]] == ["I heard the new question."]
        assert not h.manager.jobs


async def test_new_capture_leaves_a_dispatched_command_to_finish_without_further_calls(
    tmp_path, monkeypatch
):
    steps = [command("touch started; sleep .65; touch finished"), reply("New answer.")]
    async with echo(tmp_path, monkeypatch, steps) as h:
        first = asyncio.create_task(h.say("First"))
        await until((tmp_path / "started").exists)
        second = await h.say("Second")
        assert h.result(second)["text"] == "New answer." and not (tmp_path / "finished").exists()
        previous = await first
        await until(lambda: not h.manager.running)
        assert h.result(previous)["status"] == "superseded"
        assert (tmp_path / "finished").exists()
        assert h.provider.await_count == 2 and h.speech == ["New answer."]


async def test_checkpoint_failure_rejects_background_launch_and_keeps_voice_available(
    tmp_path, monkeypatch
):
    async with echo(tmp_path, monkeypatch, [reply("I can still answer.")]) as h:

        def unavailable(*args):
            raise sqlite3.OperationalError("store unavailable")

        monkeypatch.setattr(h.manager.store, "save", unavailable)
        request = await h.say("Do it in the background.")
        assert "didn’t start" in h.result(request)["text"]
        assert h.provider.await_count == 0 and not h.manager.jobs
        next_turn = await h.say("Hello?")
        assert h.result(next_turn)["text"] == "I can still answer."
