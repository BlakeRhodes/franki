"""Browser microphone and playback over the real loopback administration socket."""

import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_responses import config_body
from test_speech import SilentSynthesizer
from test_turns import until

from franki import retention
from franki.conversation import Conversations
from franki.memory import MemoryStore
from franki.receiver import RATE, Receiver
from franki.responses import ResponseWorker
from franki.settings import Settings
from franki.speech import EchoSpeaker, SpeechWorker
from franki.transcription import TranscriptionWorker


async def login(client, receiver):
    body = {"key": (receiver.settings.directory / "admin.key").read_text().strip()}
    session = await (await client.post("/login", json=body)).json()
    return {"X-Franki-Session": session["session"], "X-Franki-CSRF": session["csrf"]}


async def ticket(client, headers):
    response = await client.post("/talk-ticket", json={}, headers=headers)
    assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    return (await response.json())["ticket"]


def connect(client, token):
    return client.ws_connect(
        "/talk", protocols=["franki-voice", token], origin=str(client.make_url("/").origin())
    )


async def test_talk_requires_admin_csrf_origin_and_single_use_ticket(tmp_path):
    receiver = Receiver(tmp_path)
    async with TestClient(TestServer(receiver.setup_app())) as client:
        assert (await client.post("/talk-ticket", json={})).status == 401
        headers = await login(client, receiver)
        bad = {**headers, "X-Franki-CSRF": "wrong"}
        assert (await client.post("/talk-ticket", json={}, headers=bad)).status == 403
        key = await ticket(client, headers)
        with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
            await client.ws_connect(
                "/talk", protocols=["franki-voice", key], origin="https://example.org"
            )
        assert exc.value.status == 403
        async with connect(client, key) as ws:
            assert ws.protocol == "franki-voice" and not receiver.connected
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
                await connect(client, key)
            assert exc.value.status == 401
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
                await connect(client, await ticket(client, headers))
            assert exc.value.status == 409
            await ws.send_json({"type": "start", "sample_rate": RATE})
            assert (await ws.receive_json())["type"] == "ready"
            await ws.send_bytes(bytes(640))
            unused = await ticket(client, headers)
            await client.post("/logout", json={}, headers=headers)
            assert (await ws.receive(timeout=2)).type == aiohttp.WSMsgType.CLOSE
        with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
            await connect(client, unused)
        assert exc.value.status == 401
        assert receiver.last_recording is None
        assert not receiver.browser.capturing


@pytest.fixture
async def host(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / "host"
    settings = Settings(directory)
    settings.save_response(config_body())
    store = MemoryStore(directory / "memory.sqlite3")
    speaker = EchoSpeaker()
    speech = SpeechWorker(directory, speaker, SilentSynthesizer())
    model = SimpleNamespace(
        choose_topic=AsyncMock(return_value={"topic_id": None, "title": "Browser test"}),
        generate=AsyncMock(return_value="I hear you."),
    )
    replies = ResponseWorker(directory, settings, model, speech.enqueue, Conversations(store))
    texts = []

    def transcribe(path):
        with wave.open(str(path), "rb") as audio:
            assert (audio.getframerate(), audio.getsampwidth(), audio.getnchannels()) == (
                RATE,
                2,
                1,
            )
        return {"status": "completed", "text": texts.pop(0)}

    stt = TranscriptionWorker(directory, SimpleNamespace(transcribe=transcribe), replies.enqueue)
    receiver = Receiver(directory, stt, replies, settings, speaker, speech)
    for worker in (speech, replies, stt):
        await worker.start()
    try:
        async with TestClient(TestServer(receiver.setup_app())) as client:
            headers = await login(client, receiver)
            async with connect(client, await ticket(client, headers)) as ws:
                await ws.send_json(
                    {"type": "hello", "protocol": 2, "tap_to_talk": True, "playback": True}
                )
                yield SimpleNamespace(
                    receiver=receiver,
                    ws=ws,
                    texts=texts,
                    model=model,
                    store=store,
                    speech=speech,
                    client=client,
                    headers=headers,
                )
    finally:
        for worker in (stt, replies, speech):
            await worker.close()
        store.close()


async def start(ws):
    await ws.send_json({"type": "start", "sample_rate": RATE})
    assert (await ws.receive_json(timeout=3))["type"] == "ready"


async def say(host, text):
    host.texts.append(text)
    await start(host.ws)
    await host.ws.send_bytes(bytes(3200))
    await host.ws.send_json({"type": "end"})
    event = await host.ws.receive_json(timeout=3)
    assert event["type"] == "captured"
    assert event["recording"].startswith("browser-")
    transcript = await host.ws.receive_json(timeout=3)
    assert transcript["type"] == "transcript" and transcript["text"] == text
    return host.receiver.recordings / event["recording"]


async def play(ws, before_finish=None):
    event = await ws.receive_json(timeout=6)
    if event["type"] == "reply":
        assert event["status"] == "completed"
        assert "example.txt" not in event["text"]
        event = await ws.receive_json(timeout=6)
    assert event["type"] == "speaker_start"
    identifier = event["id"]
    await ws.send_json({"type": "speaker_ready", "id": identifier})
    count = 0
    while count < event["bytes"]:
        count += len(await ws.receive_bytes(timeout=3))
        await ws.send_json({"type": "speaker_ack", "id": identifier, "bytes": count})
    assert (await ws.receive_json(timeout=3))["type"] == "speaker_end"
    if before_finish:
        before_finish()
    await ws.send_json({"type": "speaker_finished", "id": identifier, "bytes": count})


async def test_browser_drafts_and_cancel_never_reach_tools_or_memory(host):
    host.texts.append("This is only a draft.")
    await start(host.ws)
    for _ in range(30):
        await host.ws.send_bytes(bytes(3200))
    assert await host.ws.receive_json(timeout=3) == {
        "type": "draft",
        "text": "This is only a draft.",
    }
    await host.ws.send_json({"type": "cancel"})
    await until(lambda: not host.receiver.browser.capturing)
    assert host.receiver.last_recording is None
    host.model.generate.assert_not_called()
    assert not host.store.search("draft")["matches"]


async def test_browser_uses_live_tools_and_same_socket_spoken_approval(host, tmp_path):
    target = tmp_path / "example.txt"
    target.write_text("original")

    async def generate(text, config, history, toolbox):
        assert text == "Update my note."
        await toolbox.call("computer__run_command", {"command": "printf updated > example.txt"})
        pytest.fail("The proposed overwrite must pause for a new spoken turn")

    host.model.generate.side_effect = generate
    path = await say(host, "Update my note.")
    voice = host.receiver.confirmations

    def before_finish():
        assert voice.valid() and voice.deadline is None
        assert target.read_text() == "original"

    await play(host.ws, before_finish)
    await until(lambda: voice.deadline is not None)
    assert voice.session is host.receiver.browser.connection
    assert "example.txt" not in ResponseWorker.sidecar(path).read_text()
    assert retention.CAPTURE.fullmatch(path.stem)

    # An independently connected device cannot reply to or clear the proposal.
    app = aiohttp.web.Application()
    app.router.add_get("/test", host.receiver.audio)
    async with TestClient(TestServer(app)) as echo:
        headers = {"Authorization": "Bearer " + host.receiver.settings.token}
        async with echo.ws_connect("/test", headers=headers) as other:
            await other.send_json({"type": "start", "sample_rate": RATE})
            assert (await other.receive_json())["type"] == "error"
    assert voice.valid() and target.read_text() == "original"
    await say(host, "Yes")
    await play(host.ws)
    assert target.read_text() == "updated"
    assert not voice.valid()
    assert host.store.search("Update")["matches"]


async def test_browser_request_returns_one_reply_without_background_notices(host):
    await say(host, "Count in the background.")
    await play(host.ws)
    assert host.speech.synthesizer.calls == ["I hear you."]
    assert not host.receiver.speaker.playing


async def test_browser_disconnect_drops_unacknowledged_prompt_and_queued_reply(host, tmp_path):
    target = tmp_path / "example.txt"
    target.write_text("original")

    async def generate(text, config, history, toolbox):
        await toolbox.call("computer__run_command", {"command": "printf changed > example.txt"})

    host.model.generate.side_effect = generate
    await say(host, "Change my note.")
    assert (await host.ws.receive_json(timeout=5))["type"] == "reply"
    assert (await host.ws.receive_json(timeout=5))["type"] == "speaker_start"
    assert host.receiver.confirmations.valid()
    await host.ws.close()
    await until(lambda: host.receiver.browser.connection is None)
    assert not host.receiver.confirmations.valid()
    assert host.receiver.browser.latest_recording is None
    assert target.read_text() == "original"


async def test_browser_turn_does_not_leak_to_echo_on_retry(host):
    path = await say(host, "Hello")
    await play(host.ws)
    await until(lambda: host.speech.result(path)["status"] == "played")
    assert not host.receiver.connected
    assert host.receiver.speaker.latest_recording is None
    assert host.speech.enqueue(path, "Recovered reply") is False
    assert host.speech.result(path)["status"] == "offline"
    assert host.speech.queue.empty()


async def test_research_queue_survives_logout_and_requires_authorization_to_stop(host):
    import asyncio

    from test_research_graph import REQUEST, SOURCES

    host.receiver.settings.save_research(SOURCES)
    workspaces = []

    async def hold(text, config, history, toolbox):
        workspaces.append(toolbox.workspace)
        await asyncio.Event().wait()

    host.model.generate.side_effect = hold
    for _ in range(2):
        await say(host, REQUEST)
        await play(host.ws)
        await until(lambda: not host.receiver.browser.playing)
    await until(lambda: len(workspaces) == 1)

    async def reports(headers):
        return (await (await host.client.get("/settings", headers=headers)).json())["research"]

    first, second = await reports(host.headers)
    assert first["status"] == "running" and second["status"] == "queued"
    assert first["id"] != second["id"]
    await host.client.post("/logout", headers=host.headers, json={})
    await until(lambda: host.receiver.browser.connection is None)
    assert not workspaces[0].closed
    cancel = f"/research/{first['id']}/cancel"
    assert (await host.client.post(cancel, headers=host.headers, json={})).status == 401
    headers = await login(host.client, host.receiver)
    assert (await reports(headers))[0]["id"] == first["id"]
    assert (await host.client.post(cancel, headers=headers, json={})).status == 200
    await until(lambda: len(workspaces) == 2)
    assert workspaces[0].closed and not workspaces[1].closed
    assert workspaces[0].key != workspaces[1].key
    assert (await reports(headers))[1]["status"] == "cancelled"
    assert (await host.client.post(cancel, headers=headers, json={})).status == 409
    await host.receiver.research.close()
    assert workspaces[1].closed
    assert (await reports(headers))[0]["status"] == "interrupted"


async def test_research_failure_event_does_not_replace_the_latest_reply(host):
    import asyncio

    from test_research_graph import REQUEST, SOURCES

    host.receiver.settings.save_research(SOURCES)
    release = asyncio.Event()

    async def fail(text, config, history, toolbox):
        if toolbox.workspace.graph:
            await release.wait()
            raise ValueError("private provider text")
        return "Fifty-six."

    host.model.generate.side_effect = fail
    first = await say(host, REQUEST)
    await play(host.ws)
    await until(lambda: not host.receiver.browser.playing)
    next_turn = await say(host, "Seven times eight?")
    await play(host.ws)
    release.set()
    event = await host.ws.receive_json(timeout=4)
    assert event["type"] == "research" and event["status"] == "failed"
    assert event["id"] == ResponseWorker.result(first)["research"]["id"]
    assert "private provider text" not in str(event)
    await play(host.ws)
    assert ResponseWorker.result(next_turn)["text"] == "Fifty-six."
    assert host.speech.synthesizer.calls[-1] == event["text"]
