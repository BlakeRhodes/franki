"""Integration tests with a real worker, MCP shell and simulated Echo."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from test_responses import config_body, transcript
from test_speech import SilentSynthesizer, connected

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
async def echo(tmp_path, monkeypatch, script, **options):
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
    client.openai = client.ollama = AsyncMock(side_effect=script)
    worker = ResponseWorker(tmp_path, settings, client, speech.enqueue, Conversations(store))
    receiver = Receiver(
        tmp_path, responses=worker, settings=settings, speaker=speaker, speech=speech
    )
    voice = receiver.confirmations
    manager = receiver.turns

    async def say(text):
        path = transcript(tmp_path, "atom-" + uuid4().hex + ".wav", text)
        timing = TurnTiming(path, "capture_end_received")
        timing.device_session = "test"
        timing.speaker = speaker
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
        assert one.usage is two.usage is three.usage
        resources = [turn.data["metadata"]["resources"] for turn in (one, two, three)]
        assert [r["model_requests"] for r in resources] == [1, 3, 5]
        assert [r["tool_attempts"] for r in resources] == [1, 3, 4]
        assert all(
            "Replace both" in str(args[0][0]) and "Yes, go ahead" not in str(args[0][0])
            for args in h.provider.await_args_list
        )
        assert "printf" not in str(three.data)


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
        assert not h.voice.valid() and len(t.turn.effects) == 1
        assert "already attempted" in h.provider.await_args_list[2].args[0][-1]["output"]
        assert h.result(t)["tools_used"][1]["decision"] == "deny"


async def test_new_capture_preempts_a_slow_foreground_model(tmp_path, monkeypatch):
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
        assert not (tmp_path / "tasks.sqlite3").exists()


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


async def test_disconnect_stops_request_and_discards_unpublished_work(tmp_path, monkeypatch):
    started = asyncio.Event()

    async def provider(messages, *_):
        if len(messages) == 1:
            return tool("files__start_draft", {"title": "Example", "outline": ["One"]})
        started.set()
        await asyncio.Event().wait()

    async with echo(tmp_path, monkeypatch, provider) as h:
        run = asyncio.create_task(h.say("Write a report"))
        await until(started.is_set)
        directory = Path(h.manager.foreground.workspace._scratch.name)
        assert directory.exists()
        h.manager.disconnect(h.speaker.connection)
        turn = await run
        await until(lambda: not h.manager.running)
        assert h.result(turn)["status"] == "superseded"
        assert not directory.exists()
        assert not h.speech and not list((tmp_path / "drafts").glob("*.json"))
        assert not (tmp_path / "tasks.sqlite3").exists()


async def test_legacy_drafts_are_preserved_without_restoring_jobs(tmp_path, monkeypatch):
    key = uuid4().hex
    path = tmp_path / "drafts" / (key + ".json")
    path.parent.mkdir(mode=0o700)
    path.write_text('{"title":"Unfinished"}')
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as db:
        db.execute("CREATE TABLE tasks(number INTEGER PRIMARY KEY, data TEXT)")
        db.execute("INSERT INTO tasks VALUES (1, ?)", (json.dumps({"workspace": key}),))
    async with echo(tmp_path, monkeypatch, [reply("What report?")]) as h:
        turn = await h.say("Resume task one")
        assert h.result(turn)["text"] == "What report?"
        assert path.exists()


async def test_interrupted_writes_recheck_overwrite_after_path_lock(tmp_path, monkeypatch):
    stages = [
        command("touch started; sleep .4; printf original > target"),
        command("printf newer > target"),
    ]
    async with echo(tmp_path, monkeypatch, stages) as h:
        first = asyncio.create_task(h.say("First write."))
        await until((tmp_path / "started").exists)
        second = await h.say("Write to the same target.")
        await first
        await until(lambda: not h.manager.running)
        assert (tmp_path / "target").read_text() == "original"
        assert "couldn't verify" in h.result(second)["text"]
