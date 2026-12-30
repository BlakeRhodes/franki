import io
import json
import os
import time
from unittest.mock import AsyncMock

import httpx
import httpx2
import pytest
from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from test_receiver import connect, event

from franki import assets, retention
from franki.destinations import mcp_client
from franki.mcp_tools import MCPRegistry, Toolbox, discover
from franki.policy import ToolPolicy
from franki.receiver import RATE, Receiver
from franki.responses import ResponseClient, ResponseWorker
from franki.settings import ResponseSettings, Settings
from franki.speech import EchoSpeaker, SpeechWorker
from franki.timing import TurnTiming, current
from franki.transcription import TranscriptionWorker


async def test_backpressure_and_storage_admission_preserve_existing_captures(tmp_path, monkeypatch):
    stt = TranscriptionWorker(tmp_path)
    replies = ResponseWorker(tmp_path, Settings(tmp_path))
    speech = SpeechWorker(tmp_path, EchoSpeaker())
    receiver = Receiver(tmp_path, stt, replies, speech=speech)
    for index in range(8):
        path = receiver.recordings / f"{index}.wav"
        assert stt.enqueue(path)
        replies.enqueue(path)
        speech.enqueue(path, "text")
    extra = receiver.recordings / "extra.wav"
    assert stt.enqueue(extra) is False
    assert replies.enqueue(extra) is False
    assert speech.enqueue(extra, "text") is False
    assert all(w.queue.qsize() == 8 for w in (stt, replies, speech))
    socket, req = connect(receiver, monkeypatch, [event({"type": "start", "sample_rate": RATE})])
    await receiver.audio(req)
    assert "queue full" in socket.sent[0]["message"]
    for worker in (stt, replies, speech):
        while not worker.queue.empty():
            worker.queue.get_nowait()
            worker.queue.task_done()
        await worker.close()
    receiver.settings.save_retention({**retention.DEFAULTS, "storage_mib": 64})
    path = receiver.recordings / "prior.wav"
    with path.open("wb") as f:
        f.truncate(60 * retention.MIB)
    assert receiver.capacity() == "storage"
    assert path.stat().st_size == 60 * retention.MIB


async def test_audit_excludes_arguments_results_and_model_invented_names(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings(tmp_path / ".local")
    timing = TurnTiming(tmp_path / "dummy.wav", "test")
    timing.device_session = "test-device"
    token = current.set(timing)
    try:
        async with MCPRegistry(
            settings.directory / "memory.sqlite3", settings=settings
        ).open() as box:
            assert json.loads(
                await box.call(
                    "memory__remember_memory",
                    {"topic": "sensitive topic", "content": "private content"},
                )
            )["ok"]
            assert json.loads(
                await box.call("computer__run_command", {"command": "echo private-command"})
            )["ok"]
            (tmp_path / "private-document").write_text("private")
            assert (
                json.loads(
                    await box.call("computer__run_command", {"command": "rm -- private-document"})
                )["error"]
                == "confirmation_required"
            )
            await box.call("computer__run_command", {"command": "touch .private-name"})
            await box.call("unconnected__injected-secret", {})
    finally:
        current.reset(token)
    events = settings.audit.recent()
    assert all(e["session"] == "test-device" for e in events)
    assert {e["decision"] for e in events} == {"allow", "deny", "confirm"}
    assert any(e["status"] == "completed" for e in events)
    assert settings.audit.path.stat().st_mode & 0o777 == 0o600
    for text in ("private", "sensitive", "injected-secret", settings.token):
        assert text not in json.dumps(events)
        assert text.encode() not in settings.audit.path.read_bytes()
    settings.audit.path = tmp_path / "unavailable" / "audit.sqlite3"
    async with MCPRegistry(settings.directory / "memory.sqlite3", settings=settings).open() as box:
        output = json.loads(
            await box.call("computer__run_command", {"command": "printf text > test"})
        )
        assert not output["ok"] and not (tmp_path / "test").exists()


async def test_limits_for_discovery_and_result_only(tmp_path):
    session = AsyncMock()
    tool = Tool(name="read_memory", input_schema={"type": "object"})
    session.list_tools.return_value = ListToolsResult(tools=[tool] * 129)
    with pytest.raises(ValueError, match="catalog"):
        _ = [t async for t in discover(session)]
    session.list_tools.return_value = ListToolsResult(tools=[tool])
    session.call_tool.return_value = CallToolResult(
        content=[TextContent(type="text", text="x" * 140000)]
    )
    box = Toolbox(ToolPolicy())
    await box.add("memory", session)
    for _ in range(15):
        output = await box.call("memory__read_memory", {})
        assert not json.loads(output)["ok"] and len(output) < 256
    assert session.call_tool.await_count == 15


async def test_mcp_transport_rejects_oversized_body():
    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(17):
                yield b"x" * 65536

    def handle(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx2.Response(200, stream=Stream())

    async with mcp_client(transport=httpx2.MockTransport(handle)) as client:
        with pytest.raises(httpx2.StreamError):
            await client.get("https://example.invalid/mcp")


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_providers_keep_tools_after_repeated_failures(tmp_path, monkeypatch, provider):
    from test_memory_responses import final_message, mock_openai, response_output

    from franki import responses

    calls = []

    def handle(req):
        calls.append(1)
        if len(calls) == 16:
            return httpx.Response(200, json=response_output([final_message("Unavailable.")]))
        return httpx.Response(
            200,
            json=response_output(
                [
                    {
                        "type": "function_call",
                        "id": "fc_x",
                        "call_id": "fc_1",
                        "name": "unknown",
                        "arguments": "{}",
                        "status": "completed",
                    }
                ]
            ),
        )

    mock_openai(monkeypatch, handle)

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def post(self, *args, **kwargs):
            calls.append(1)
            return self

        status = 200

        async def json(self):
            if len(calls) == 16:
                return {"done": True, "message": {"role": "assistant", "content": "Unavailable."}}
            return {
                "done": True,
                "message": {
                    "role": "assistant",
                    "tool_calls": [{"function": {"name": "unknown", "arguments": {}}}],
                },
            }

    monkeypatch.setattr(responses, "ClientSession", Client)
    timing = TurnTiming(tmp_path / "input.wav", "test")
    timing.usage.models = 1
    token = current.set(timing)
    try:
        answer = await ResponseClient().generate(
            "test",
            ResponseSettings(api_key="dummy", provider=provider),
            toolbox=Toolbox(ToolPolicy()),
        )
        assert answer == "Unavailable."
        assert timing.usage.models == 17 and timing.usage.tools == 15
    finally:
        current.reset(token)


async def test_retention_is_opt_in_and_expiry_never_replays(tmp_path):
    receiver = Receiver(tmp_path)
    path = receiver.recordings / ("atom-" + "a" * 32 + ".wav")
    now = time.time()
    files = [path, *(path.with_suffix(s) for s in (*retention.TRANSCRIPTS, *retention.RESPONSES))]
    for file in files:
        file.write_text("old data")
        os.utime(file, (now - 172800, now - 172800))
    retention.expire(receiver.settings)
    assert all(f.read_text() == "old data" for f in files)
    receiver.settings.save_retention({**retention.DEFAULTS, "transcripts": 1, "responses": 1})
    retention.expire(receiver.settings)
    assert path.exists()
    assert ResponseWorker.result(path)["status"] == "expired"
    assert TranscriptionWorker.result(path)["status"] == "expired"
    assert not path.with_suffix(".txt").exists()
    worker = TranscriptionWorker(tmp_path)
    await worker.start()
    assert worker.queue.empty()
    await worker.close()
    assert path.with_suffix(".json").read_text().find("old data") == -1
    receiver.settings.save_retention({**retention.DEFAULTS, "audio": 1, "audit": 1})
    retention.expire(receiver.settings, now + 172800)
    assert not path.exists() and receiver.audit.recent() == []


async def test_security_api_is_authenticated_and_redacts_failures(tmp_path):
    async with TestClient(TestServer(Receiver(tmp_path).setup_app())) as client:
        assert (await client.get("/security")).status == 401
        assert (await client.post("/login", json={"key": "test-secret"})).status == 401
        login = await (
            await client.post("/login", json={"key": (tmp_path / "admin.key").read_text().strip()})
        ).json()
        headers = {"X-franki-Session": login["session"], "X-franki-CSRF": login["csrf"]}
        security = await (await client.get("/security", headers=headers)).json()
        assert "test-secret" not in json.dumps(security)
        assert any(e["status"] == "failed" for e in security["events"])
        assert security["retention"] == retention.DEFAULTS
        for value in (False, -1, 4000, 1.2):
            response = await client.post(
                "/security", headers=headers, json={**retention.DEFAULTS, "audio": value}
            )
            assert response.status == 400
        assert (
            await client.post(
                "/security", headers=headers, json={**retention.DEFAULTS, "responses": 7}
            )
        ).status == 200
        assert Settings(tmp_path).retention["responses"] == 7


def test_asset_integrity_rejects_corrupt_cache_and_bad_download(tmp_path, monkeypatch):
    manifest = {"asset": (4, "0" * 64)}
    monkeypatch.setattr(assets, "urlopen", lambda *a, **kw: io.BytesIO(b"test"))
    with pytest.raises(ValueError, match="integrity"):
        assets.prepare(tmp_path, "https://example.invalid/", manifest)
    assert not (tmp_path / "asset").exists()
    (tmp_path / "asset").write_bytes(b"test")
    with pytest.raises(ValueError, match="integrity"):
        assets.prepare(tmp_path, "https://example.invalid/", manifest)


async def test_startup_backlog_drains_through_bounded_queue(tmp_path):
    from test_transcription import Speech

    receiver = Receiver(tmp_path)
    paths = []
    for i in range(15):
        path = receiver.recordings / f"{i}.wav"
        path.touch()
        paths.append(path)
    worker = TranscriptionWorker(tmp_path, Speech())
    await worker.start()
    assert worker.queue.qsize() <= 8
    await worker.close()
    assert all(worker.result(path)["status"] == "completed" for path in paths)


async def test_echo_rejection_is_logged_without_the_pairing_value(tmp_path):
    from types import SimpleNamespace

    from aiohttp import web

    receiver = Receiver(tmp_path)
    with pytest.raises(web.HTTPUnauthorized):
        await receiver.audio(
            SimpleNamespace(remote="127.0.0.1", headers={"Authorization": "Bearer not-the-key"})
        )
    events = receiver.audit.recent()
    assert events[0]["operation"] == "echo" and events[0]["status"] == "failed"
    assert "not-the-key" not in str(events)
