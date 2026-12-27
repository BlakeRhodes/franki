import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import WSMessage, WSMsgType, web
from test_responses import config_body
from test_speech import Connection, SilentSynthesizer, drain_queue

from franki.confirmation import (
    CANCELLED,
    CHANGED,
    CLARIFY,
    NO_PENDING,
    PromptRequired,
    Reply,
    VoiceConfirmations,
    interpret_reply,
)
from franki.conversation import Conversations
from franki.mcp_tools import MCPRegistry
from franki.memory import MemoryStore
from franki.receiver import RATE, Receiver
from franki.responses import ResponseWorker
from franki.settings import Settings
from franki.speech import EchoSpeaker, SpeechWorker
from franki.timing import TurnTiming, current
from franki.transcription import TranscriptionWorker


@pytest.fixture
def flow(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".data"
    settings = Settings(data)
    settings.save_response(config_body())
    voice = VoiceConfirmations(settings)
    session = object()
    registry = MCPRegistry(data / "memory.sqlite3", settings=settings)

    def record(text, device=session):
        voice.begin(device)
        timing = TurnTiming(tmp_path / "live.wav", "capture_end_received")
        voice.captured(timing)
        voice.transcribed(timing, {"status": "completed", "text": text})
        return timing

    async def propose(tool, args, played=True):
        timing = record("request")

        async def submit(box, alias, params):
            await voice.propose(box, alias, params, timing, "request")

        async with registry.open(propose=submit) as box:
            assert tool in {t["name"] for t in box.tools}
            with pytest.raises(PromptRequired):
                await box.call(tool, args)
        if played is not None:
            voice.playback(timing, voice.action.prompt, played)
        return timing

    yield voice, registry, record, propose
    voice.reset()


@pytest.mark.parametrize(
    "text",
    [
        "Yes",
        " YES! ",
        "Yes, please.",
        "Go ahead.",
        "Sure, please replace it.",
        "Yes, confirm.",
        "Yes. Confirm.",
        "YES… confirm!",
        "Yes—confirm",
        "Yes. Confirmed.",
        "yes confirmed",
    ],
)
async def test_confirmed_overwrite_runs_once_with_frozen_arguments(flow, tmp_path, text):
    voice, registry, record, propose = flow
    target = tmp_path / "counter"
    target.write_text("initial")
    args = {"command": "printf one > counter"}
    await propose("computer__run_command", args)
    assert "counter" in voice.public()["detail"]
    assert "initial" not in voice.public()["detail"]
    args["command"] = "printf tampered > counter"
    assert target.read_text() == "initial"
    timing = record(text)
    result = {}
    answer = await voice.execute(registry, timing, text, result)
    assert "saved" in answer and result["tools_used"][-1]["decision"] == "approved"
    assert not voice.public()
    assert await voice.execute(registry, timing, text, {}) == CANCELLED
    assert target.read_text() == "one"


@pytest.mark.parametrize(
    "reply",
    [
        "No!",
        "Nope, thanks.",
        "Wait",
        "Never mind.",
        "Franki, stop.",
        "Yep, but hold on.",
        "Yes, not confirmed.",
        "Yes confirmed but wait",
        "Yes. Don't confirm.",
        "Yes, don’t do that.",
        "No, yes confirm",
        "Cancel",
    ],
)
async def test_decline_consumes_pending_action(flow, tmp_path, reply):
    voice, registry, record, propose = flow
    target = tmp_path / "keep"
    target.write_text("safe")
    await propose("computer__run_command", {"command": "rm -- keep"})
    assert await voice.execute(registry, record(reply), reply, {}) == CANCELLED
    assert not voice.public() and target.read_text() == "safe"


@pytest.mark.parametrize(
    "text",
    [
        "Yes.",
        "Yeah",
        "yep",
        "Yes, please",
        "Okay, Franki",
        "I confirm.",
        "Please do",
        "Yeah, sure. Go ahead.",
        "Yes, yes please.",
        "go ahead",
        "Sure! Go ahead and do it.",
        "I approve that.",
        "Frankie, please proceed",
        "OK, go-ahead!",
        "Um, yes. Thank you.",
        "Confirm",
        "Please, go ahead and delete it",
        "Yeah, remove that.",
        "Let’s do it.",
    ],
)
def test_natural_approval(text):
    assert interpret_reply(text, server="computer", tool="delete") is Reply.APPROVE


@pytest.mark.parametrize(
    "text",
    [
        "yesconfirm",
        "yes?",
        "Yes? Confirm.",
        "Yes. Confirmed?",
        "yes confirm except the other file",
        "Yes, but only if it's empty",
        "Yes, and delete more",
        "go ahead tomorrow",
        "Yes, move it",
        "Yes, save a copy",
        "Send it to the trash",
        "What if I say yes",
        "yesterday",
        "I think so",
        "Maybe",
        "Yes no? wait",
        "What time is it?",
        "yes 👍",
        "?",
        "please",
        "do",
        "yes delete the other file",
        "do it twice",
    ],
)
def test_uncertain_or_modified_requests_never_approve(text):
    assert interpret_reply(text, server="computer", tool="delete") is not Reply.APPROVE


async def test_unclear_reply_repeats_same_target_without_resetting_deadline(flow, tmp_path):
    voice, registry, record, propose = flow
    now = 10
    voice.clock = lambda: now
    target = tmp_path / "Frankie.md"
    target.write_text("letters")
    original = await propose("computer__run_command", {"command": "rm -- Frankie.md"})
    action, timer = voice.action, voice.timer
    now += 15
    result = {}
    timing = record("Yes?")
    assert await voice.execute(registry, timing, "Yes?", result) == CLARIFY
    assert result == {"confirmation": "clarify"} and target.exists()
    assert voice.public()["seconds_left"] is None
    prompt = voice.prompt_for(timing)
    assert "Frankie.md" in prompt and "60 seconds" not in prompt
    assert voice.public()["prompt"] == prompt
    voice.playback(original, action.prompt, True)  # stale acknowledgement
    assert voice.public()["seconds_left"] is None
    now += 10
    voice.playback(timing, prompt, True)
    assert voice.public()["seconds_left"] == 35
    assert voice.action is action and voice.timer is timer
    assert voice.original is original
    events = voice.settings.audit.recent()
    assert [e["confirmation"] for e in events[:2]] == ["resumed", "unclear"]
    assert "Frankie.md" not in str(events)
    text = "Yes, please delete it."
    assert "deleted" in await voice.execute(registry, record(text), text, {})
    assert not target.exists() and voice.action is None


@pytest.mark.parametrize("case", ["changed", "expired", "failed", "early", "different_device"])
async def test_clarification_cannot_bypass_live_checks(flow, tmp_path, case):
    voice, registry, record, propose = flow
    now = 100
    voice.clock = lambda: now
    target = tmp_path / "keep"
    target.write_text("safe")
    await propose("computer__run_command", {"command": "rm -- keep"})
    timing = record("Maybe")
    assert await voice.execute(registry, timing, "Maybe", {}) == CLARIFY
    if case != "early":
        voice.playback(timing, voice.prompt_for(timing), case != "failed")
    if case == "changed":
        target.write_text("changed data")
    if case == "expired":
        now += 60
    final = record("Yes", object()) if case == "different_device" else record("Yes")
    expected = CHANGED if case == "changed" else CANCELLED
    assert await voice.execute(registry, final, "Yes", {}) == expected
    assert target.exists() and not voice.valid()


async def test_silent_tap_keeps_original_request_without_authorization(flow, tmp_path):
    voice, registry, record, propose = flow
    target = tmp_path / "keep"
    target.write_text("safe")
    await propose("computer__run_command", {"command": "rm -- keep"})
    deadline = voice.deadline
    voice.begin(voice.session)
    timing = TurnTiming(tmp_path / "silent.wav", "capture_end_received")
    voice.captured(timing)
    voice.transcribed(timing, {"status": "no_speech"})
    assert voice.valid() and voice.deadline == deadline and target.exists()
    assert await voice.execute(registry, record("Cancel"), "Cancel", {}) == CANCELLED
    assert target.exists() and not voice.valid()


@pytest.mark.parametrize(
    "case", ["no_playback", "failed", "expired", "disconnect", "policy", "replay", "tamper", "late"]
)
async def test_invalid_approval_cannot_dispatch(flow, tmp_path, case):
    voice, registry, record, propose = flow
    now = 0
    voice.clock = lambda: now
    target = tmp_path / "keep"
    target.write_text("safe")
    original = await propose("computer__run_command", {"command": "rm -- keep"}, played=None)
    now = 90
    assert voice.public()["seconds_left"] is None
    if case != "no_playback":
        voice.playback(original, voice.action.prompt, case != "failed")
    if case == "expired":
        now += 60
    if case == "disconnect":
        voice.reset()
    text = "Yes. Confirmed."
    timing = record("Cancel" if case == "tamper" else text)
    if case == "policy":
        voice.settings.save_tool_policy({"computer_enabled": False})
    if case == "replay":
        timing = TurnTiming(timing.recording, "response_enqueued")
    if case == "late":
        now += 61
    assert await voice.execute(registry, timing, text, {}) == CANCELLED
    assert target.read_text() == "safe"


async def test_changed_file_and_explicit_overwrite(flow, tmp_path):
    voice, registry, record, propose = flow
    path = tmp_path / "note"
    path.write_text("first")
    args = {"command": "printf second > ~/note"}
    await propose("computer__run_command", args)
    assert args["command"] in voice.public()["prompt"]
    path.write_text("edited")
    assert await voice.execute(registry, record("yes confirm"), "yes confirm", {}) == CHANGED
    assert path.read_text() == "edited"
    await propose("computer__run_command", args)
    assert "saved" in await voice.execute(registry, record("yes confirm"), "yes confirm", {})
    assert path.read_text() == "second"


@pytest.mark.parametrize("interruption", ["disconnect", "new_capture"])
async def test_stale_turn_cannot_start_automatic_actions(flow, tmp_path, interruption):
    voice, registry, record, _ = flow
    store = MemoryStore(registry.database)

    async def generate(text, config, history, toolbox):
        if interruption == "disconnect":
            voice.reset()
        else:
            record("New request")
        reply = await toolbox.invoke("computer__run_command", {"command": "mkdir stale"})
        assert json.loads(reply.content)["error"] == "denied"
        return "The request was interrupted."

    client = SimpleNamespace(
        choose_topic=AsyncMock(
            return_value={"action": "new", "topic_id": None, "title": "Folders"}
        ),
        generate=generate,
    )
    worker = ResponseWorker(
        voice.settings.directory, voice.settings, client, conversations=Conversations(store)
    )
    worker.confirmations = voice
    timing = record("Make a folder")
    token = current.set(timing)
    try:
        await worker.answer("Make a folder", voice.settings.response, timing.recording, {})
        assert not (tmp_path / "stale").exists()
    finally:
        current.reset(token)
        store.close()


async def test_confirmed_memory_delete(flow):
    voice, registry, record, propose = flow
    store = MemoryStore(registry.database)
    try:
        saved = store.remember("Tea", "The user likes tea.")
        await propose("memory__forget_memory", {"memory_id": saved["id"]})
        assert store.read(saved["id"])["found"]
        assert "forgot" in await voice.execute(registry, record("Yes confirm"), "Yes confirm", {})
        assert not store.read(saved["id"])["found"]
    finally:
        store.close()


async def test_live_echo_capture_playback_and_approval_no_model_reinterpretation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".franki"
    settings = Settings(data)
    settings.save_response(config_body())
    memory = MemoryStore(data / "memory.sqlite3")
    speaker = EchoSpeaker()
    synth = SilentSynthesizer()
    speech = SpeechWorker(data, speaker, synth)
    note = tmp_path / "note.txt"
    note.write_text("original")

    async def generate(text, config, history=None, toolbox=None):
        assert text == "Replace my note"
        await toolbox.call(
            "computer__run_command",
            {"command": "printf replacement > note.txt"},
        )
        pytest.fail("The model continued after proposing the overwrite")

    client = SimpleNamespace(
        choose_topic=AsyncMock(return_value={"action": "new", "topic_id": None, "title": "Notes"}),
        generate=AsyncMock(side_effect=generate),
    )
    responses = ResponseWorker(
        data, settings, client, on_response=speech.enqueue, conversations=Conversations(memory)
    )
    texts = iter(["Replace my note", "What did you say?", "Yes", "Yes. Confirmed."])
    transcriber = SimpleNamespace(
        transcribe=lambda path: {"status": "completed", "text": next(texts)}
    )
    transcriptions = TranscriptionWorker(data, transcriber, responses.enqueue)
    receiver = Receiver(data, transcriptions, responses, settings, speaker, speech)
    workers = (transcriptions, responses, speech)

    class Socket(Connection):
        async def prepare(self, request):
            pass

        def __aiter__(self):
            return self.iterate()

        async def iterate(self):
            def event(kind, **values):
                return WSMessage(WSMsgType.TEXT, json.dumps({"type": kind, **values}), "")

            yield event("hello", protocol=2, playback=True)
            for i in range(4):
                yield event("start", sample_rate=RATE)
                yield WSMessage(WSMsgType.BINARY, bytes(3200), "")
                yield event("end")
                for worker in workers:
                    await drain_queue(worker.queue)
                path = receiver.recordings / receiver.last_recording
                if not i:
                    assert note.read_text() == "original"
                    assert "Say yes to approve, or say cancel." in synth.calls[-1]
                    assert "60 seconds" in synth.calls[-1]
                    assert "replacement" not in responses.sidecar(path).read_text()
                    assert receiver.confirmations.public()["seconds_left"] is not None
                    retry = TurnTiming(path, "response_enqueued")
                    token = current.set(retry)
                    try:
                        assert (
                            await responses.answer("yes confirm", settings.response, path, {})
                            == NO_PENDING
                        )
                    finally:
                        current.reset(token)
                    assert note.read_text() == "original"
                elif i == 1:
                    assert note.read_text() == "original"
                    assert "I wasn't sure" in synth.calls[-1] and "note.txt" in synth.calls[-1]
                    assert "60 seconds" not in synth.calls[-1]
                    assert "note.txt" not in responses.sidecar(path).read_text()
                    assert receiver.confirmations.public()["seconds_left"] is not None
                elif i == 2:
                    assert note.read_text() == "replacement"
                    assert "saved" in synth.calls[-1]
                else:
                    assert synth.calls[-1] == NO_PENDING

    monkeypatch.setattr(web, "WebSocketResponse", lambda **kw: Socket(speaker))
    for worker in reversed(workers):
        await worker.start()
    try:
        await receiver.audio(
            SimpleNamespace(
                remote="127.0.0.1", headers={"Authorization": f"Bearer {settings.token}"}
            )
        )
        client.generate.assert_awaited_once()
        client.choose_topic.assert_awaited_once()
    finally:
        for worker in workers:
            await worker.close()
        memory.close()


@pytest.mark.parametrize("text", ["Yes", "Okay.", "Go ahead", "Sure, thanks."])
async def test_ordinary_answers_without_a_pending_prompt_go_to_the_conversation(flow, text):
    voice, registry, record, _ = flow
    store = MemoryStore(registry.database)
    client = SimpleNamespace(
        choose_topic=AsyncMock(
            return_value={"action": "new", "topic_id": None, "title": "Conversation"}
        ),
        generate=AsyncMock(return_value="Continuing the conversation."),
    )
    worker = ResponseWorker(
        voice.settings.directory, voice.settings, client, conversations=Conversations(store)
    )
    worker.confirmations = voice
    timing = record(text)
    token = current.set(timing)
    try:
        answer = await worker.answer(text, voice.settings.response, timing.recording, {})
        assert answer == "Continuing the conversation."
        client.generate.assert_awaited_once()
    finally:
        current.reset(token)
        store.close()


async def test_changed_move_target_and_changed_session(flow, tmp_path):
    voice, registry, record, propose = flow
    path = tmp_path / "note"
    path.write_text("first")
    move = {"command": "mv -- note moved"}
    await propose("computer__run_command", move)
    path.write_text("changed")
    assert await voice.execute(registry, record("yes confirm"), "yes confirm", {}) == CHANGED
    await propose("computer__run_command", move)
    assert (
        await voice.execute(registry, record("yes confirm", object()), "yes confirm", {})
        == CANCELLED
    )
    assert path.read_text() == "changed"


@pytest.mark.parametrize("server", ["obsidian", "notes"])
@pytest.mark.parametrize(
    ("tool", "args"),
    [("delete_vault_file", {"path": "example.md"}), ("get_or_create_daily_note", {})],
)
async def test_external_approval_binds_schema_and_original_arguments(
    tmp_path, monkeypatch, server, tool, args
):
    from contextlib import asynccontextmanager

    from mcp.types import CallToolResult, ListToolsResult, Tool

    from franki import mcp_tools

    session = AsyncMock()
    schema = {"type": "object", "required": list(args)}
    session.list_tools.return_value = ListToolsResult(tools=[Tool(name=tool, inputSchema=schema)])
    session.call_tool.return_value = CallToolResult(content=[])

    @asynccontextmanager
    async def connect(spec):
        yield session

    monkeypatch.setattr(mcp_tools, "HTTPMCPConnection", connect)
    settings = Settings(tmp_path)
    url = "http://example.invalid/mcp"
    settings.save_mcp_servers([{"name": server, "url": url}])
    settings.save_tool_policy({"server": server, "url": url, "permissions": {tool: "confirm"}})
    registry = MCPRegistry(tmp_path / "memory.sqlite3", settings.mcp_servers, settings=settings)
    voice = VoiceConfirmations(settings)
    device = object()

    async def ask():
        original = TurnTiming(tmp_path / "original.wav", "capture_end_received")
        voice.begin(device)
        voice.captured(original)
        voice.transcribed(original, {"status": "completed", "text": "request"})

        async def submit(box, alias, params):
            await voice.propose(box, alias, params, original, "request")

        async with registry.open(propose=submit) as box:
            with pytest.raises(PromptRequired):
                await box.call(f"{server}__{tool}", args)
        assert f"{server}, {tool.replace('_', ' ')}" in voice.action.prompt
        assert json.loads(voice.action.arguments) == args
        voice.playback(original, voice.action.prompt, True)
        voice.begin(device)
        reply = TurnTiming(tmp_path / "reply.wav", "capture_end_received")
        voice.captured(reply)
        voice.transcribed(reply, {"status": "completed", "text": "yes confirm"})
        return reply

    reply = await ask()
    session.list_tools.return_value.tools[0].inputSchema["additionalProperties"] = True
    assert await voice.execute(registry, reply, "yes confirm", {}) == CHANGED
    reply = await ask()
    session.call_tool.assert_not_awaited()
    assert "completed" in await voice.execute(registry, reply, "yes confirm", {})
    session.call_tool.assert_awaited_once_with(tool, args)


async def test_move_and_delete_need_separate_confirmations(flow, tmp_path):
    voice, registry, record, propose = flow
    source = tmp_path / "report"
    destination = tmp_path / "renamed"
    source.write_text("keep")
    source.chmod(0o640)
    move = {"command": "mv -- report renamed"}
    await propose("computer__run_command", move)
    assert "report" in voice.action.prompt and "renamed" in voice.action.prompt
    assert not destination.exists()
    destination.write_text("occupied")
    assert await voice.execute(registry, record("yes confirm"), "yes confirm", {}) == CHANGED
    assert destination.read_text() == "occupied"
    destination.unlink()
    await propose("computer__run_command", move)
    assert "moved" in await voice.execute(registry, record("yes confirm"), "yes confirm", {})
    assert not source.exists() and destination.read_text() == "keep"
    assert destination.stat().st_mode & 0o777 == 0o640
    await propose("computer__run_command", {"command": "rm -- renamed"})
    assert "Permanently delete renamed from your home folder" in voice.public()["prompt"]
    assert "rm -- renamed" in voice.public()["detail"]
    assert voice.public()["tool"] == "computer.run_command"
    before = set(tmp_path.iterdir())
    result = {}
    activity = []
    with destination.open("rb") as original:
        assert os.fstat(original.fileno()).st_nlink == 1
        timing = record("Yes")
        reply = await voice.execute(registry, timing, "Yes", result, activity=activity)
        assert reply == "I deleted the file."
        # A renamed file would still have a directory entry.
        assert os.fstat(original.fileno()).st_nlink == 0
    assert not destination.exists()
    assert set(tmp_path.iterdir()) == before - {destination}
    assert result["tools_used"] == [
        {"server": "computer", "tool": "run_command", "decision": "approved", "ok": True}
    ]
    assert activity == [
        {
            "tool": "computer__run_command",
            "working_directory": str(tmp_path),
            "removed": [str(destination)],
        }
    ]
    destination.write_text("new file")
    assert await voice.execute(registry, timing, "Yes", {}) == CANCELLED
    assert destination.read_text() == "new file"


async def test_confirmed_forgetting_can_remove_bound_sources(flow):
    voice, registry, record, propose = flow
    store = MemoryStore(registry.database)
    try:
        recordings = registry.database.parent / "recordings"
        recordings.mkdir()
        path = recordings / "source.wav"
        for suffix in (".wav", ".txt", ".json", ".response.txt"):
            path.with_suffix(suffix).write_text("original")
        topic = store.select_topic(None, "Private topic")
        store.archive_turn(topic, path.name, "request", "reply")
        args = {"memory_id": store.search("request")["matches"][0]["id"], "remove_sources": True}
        await propose("memory__forget_memory", args)
        assert "Permanently delete" in voice.action.prompt
        path.with_suffix(".txt").write_text("changed")
        assert await voice.execute(registry, record("yes confirm"), "yes confirm", {}) == CHANGED
        assert path.exists() and store.read(args["memory_id"])["found"]
        await propose("memory__forget_memory", args)
        assert await voice.execute(registry, record("cancel"), "cancel", {}) == CANCELLED
        assert path.exists()
        await propose("memory__forget_memory", args)
        answer = await voice.execute(registry, record("yes confirm"), "yes confirm", {})
        assert "removed" in answer
        assert not any(path.with_suffix(s).exists() for s in (".wav", ".txt", ".json"))
        assert path.with_suffix(".response.txt").exists()
        assert not store.read(args["memory_id"])["found"]
        assert any(
            e["operation"] == "forget_with_sources" and e["confirmation"] == "approved"
            for e in voice.settings.audit.recent()
        )
    finally:
        store.close()


async def test_expiry_is_audited_without_file_name(flow, monkeypatch, tmp_path):
    import asyncio

    from franki import confirmation

    voice, _, _, propose = flow
    monkeypatch.setattr(confirmation, "WINDOW", 0.01)
    (tmp_path / "never-log-this").write_text("keep")
    await propose("computer__run_command", {"command": "rm -- never-log-this"})
    await asyncio.sleep(0.05)
    assert not voice.action
    events = voice.settings.audit.recent()
    assert any(e["confirmation"] == "expired" for e in events)
    assert "never-log-this" not in str(events)


@pytest.mark.parametrize("share", [{"share_files": False}, {"share_commands": False}])
async def test_private_approval_finishes_locally_without_archiving_paths(flow, tmp_path, share):
    voice, registry, record, propose = flow
    voice.settings.save_response(config_body(**share))
    registry.policy.privacy = voice.settings.response
    target = tmp_path / "unshared"
    target.write_text("before")
    await propose("computer__run_command", {"command": "rm -- unshared"})
    activity = []
    result = {}
    answer = await voice.execute(registry, record("Yes"), "Yes", result, activity=activity)
    assert answer == "I deleted the file."
    assert not target.exists() and activity == []
    assert "unshared" not in str(result) + str(voice.settings.audit.recent())


async def test_script_can_request_confirmation_but_cannot_approve_itself(flow, tmp_path):
    voice, registry, record, propose = flow
    path = tmp_path / "report"
    path.write_text("original")
    command = """python3 -c 'from pathlib import Path; Path("report").write_text("edited")'"""
    await propose("computer__run_command", {"command": command, "destructive": True})
    assert path.read_text() == "original"
    assert "write_text" in voice.public()["detail"]
    assert await voice.execute(registry, record("Yes"), "Yes", {}) == "The command completed."
    assert path.read_text() == "edited"
