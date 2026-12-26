import json
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_responses import config_body, transcript

from franki import admin
from franki.confirmation import PromptRequired
from franki.conversation import Conversations
from franki.destinations import direct_client, validate_url
from franki.mcp_tools import LocalReply, MCPRegistry
from franki.memory import MemoryStore
from franki.receiver import Receiver
from franki.responses import ResponseWorker
from franki.settings import Settings
from franki.timing import TurnTiming


async def test_admin_session_guards_reads_changes_and_key_reveal(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path / ".local")
    directory = receiver.settings.directory
    directory.chmod(0o775)
    Settings(directory)
    assert directory.stat().st_mode & 0o777 == 0o700
    monkeypatch.setattr(admin, "LIFETIME", 60)
    async with TestClient(TestServer(receiver.setup_app())) as client:
        assert (await client.get("/")).status == 200
        assert (await client.get("/static/app.js")).status == 200
        for path in ("settings", "debug-log", "mcp-settings", "response-settings", "models"):
            assert (await client.get("/" + path)).status == 401
        assert (await client.post("/login", json={"key": receiver.settings.token})).status == 401
        path = directory / "admin.key"
        assert path.stat().st_mode & 0o777 == 0o600
        login = {"key": path.read_text().strip()}
        session = await (await client.post("/login", json=login)).json()
        headers = {"X-Franki-Session": session["session"]}
        status = await client.get("/settings", headers=headers)
        assert status.status == 200 and "device_token" not in await status.json()
        assert receiver.settings.token not in await status.text()
        assert status.headers["Cache-Control"] == "no-store"
        for path in ("settings", "tool-policy", "reveal-key", "retry-recording", "logout"):
            assert (await client.post("/" + path, json={}, headers=headers)).status == 403
        headers["X-Franki-CSRF"] = session["csrf"]
        assert (
            await client.post(
                "/reveal-key", json={}, headers={**headers, "Origin": "https://example.invalid"}
            )
        ).status == 403
        result = await client.post("/reveal-key", json={}, headers=headers)
        assert await result.json() == {"device_token": receiver.settings.token}
        large = config_body(character_prompt="x" * (512 * 1024))
        assert (await client.post("/response-settings", json=large, headers=headers)).status == 413
        assert not receiver.settings.response.ready
        defaults = await (await client.get("/response-settings", headers=headers)).json()
        assert defaults["task_limits"]["foreground_models"] == 8
        for limit, status in [(False, 400), (6, 200)]:
            body = config_body(task_limits={"foreground_models": limit})
            saved = await client.post("/response-settings", json=body, headers=headers)
            assert saved.status == status
        assert (await saved.json())["task_limits"]["foreground_models"] == 6
        assert (await client.post("/logout", json={}, headers=headers)).status == 200
        assert (await client.get("/settings", headers=headers)).status == 401
        monkeypatch.setattr(admin, "LIFETIME", 0)
        expired = await (await client.post("/login", json=login)).json()
        assert (
            await client.get("/settings", headers={"X-Franki-Session": expired["session"]})
        ).status == 401


async def test_debug_pages_and_login_rate_limit(tmp_path):
    for i in range(5):
        transcript(tmp_path, f"{i}.wav")
    async with TestClient(TestServer(Receiver(tmp_path).setup_app())) as client:
        login = {"key": (tmp_path / "admin.key").read_text().strip()}
        session = await (await client.post("/login", json=login)).json()
        headers = {"X-Franki-Session": session["session"]}
        seen = []
        offset = 0
        while offset is not None:
            page = await (
                await client.get(f"/debug-log?offset={offset}&limit=2", headers=headers)
            ).json()
            assert 1 <= len(page["recordings"]) <= 2
            seen.extend(record["recording"] for record in page["recordings"])
            offset = page["next_offset"]
        assert len(set(seen)) == len(seen) == 5
        for query in ("offset=-1", "limit=51", "limit=0", "limit=oops"):
            assert (await client.get("/debug-log?" + query, headers=headers)).status == 400
        for _ in range(10):
            assert (await client.post("/login", json={"key": "invalid"})).status == 401
        assert (await client.post("/login", json=login)).status == 429


async def test_debug_log_shows_only_current_proposal_and_keeps_audit_redacted(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".data"
    receiver = Receiver(data)
    voice = receiver.confirmations
    registry = MCPRegistry(data / "memory.sqlite3", settings=receiver.settings)
    target = tmp_path / "draft.txt"
    target.write_text("sensitive original")
    timing = TurnTiming(tmp_path / "atom-1234.wav", "capture_end_received")
    voice.begin(object())
    voice.captured(timing)
    voice.transcribed(timing, {"status": "completed", "text": "Replace my draft"})

    async def submit(box, alias, params):
        await voice.propose(box, alias, params, timing, "Replace my draft")

    async with registry.open(propose=submit) as tools:
        with pytest.raises(PromptRequired):
            await tools.call(
                "computer__run_command",
                {"command": "printf 'private update' > draft.txt"},
            )
    async with TestClient(TestServer(receiver.setup_app())) as client:
        assert (await client.get("/debug-log")).status == 401
        login = {"key": (data / "admin.key").read_text().strip()}
        session = await (await client.post("/login", json=login)).json()
        headers = {"X-Franki-Session": session["session"]}

        async def read(offset=0):
            response = await client.get(f"/debug-log?offset={offset}", headers=headers)
            assert response.headers["Cache-Control"] == "no-store"
            return (await response.json()).get("confirmation")

        assert "pending-action" not in await (await client.get("/")).text()
        request = await read()
        assert request["seconds_left"] is None
        assert request["tool"] == "computer.run_command"
        assert "private update" in request["detail"]
        assert "sensitive original" not in str(request)
        assert (await read())["timestamp"] == request["timestamp"]
        assert await read(offset=20) is None
        voice.playback(timing, request["prompt"], True)
        assert 0 < (await read())["seconds_left"] <= 60
        voice.reset()
        assert await read() is None
        assert target.read_text() == "sensitive original"
        events = (await (await client.get("/security", headers=headers)).json())["events"]
        phases = [event["confirmation"] for event in reversed(events) if event["confirmation"]]
        assert phases == ["requested", "waiting", "cancelled"]
        assert "private update" not in str(events) and "draft.txt" not in str(events)


async def test_credentials_never_follow_redirects_or_use_remote_http(tmp_path, monkeypatch):
    settings = Settings(tmp_path)
    spec = {"name": "notes", "url": "http://example.invalid/mcp", "token": "private"}
    with pytest.raises(ValueError, match="HTTPS"):
        settings.save_mcp_servers([spec])
    for url in (
        "http://[::1]:8000/mcp",
        "http://127.0.0.1/mcp",
        "http://localhost/mcp",
        "https://example.invalid/mcp",
    ):
        settings.save_mcp_servers([{**spec, "url": url}])
    for url in (
        "http://169.254.169.254",
        "http://0.0.0.0",
        "https://example.invalid:0",
        "http://127.0.0.1\\@example.invalid",
        "http://user@localhost",
        "http://localhost\n/",
    ):
        with pytest.raises(ValueError):
            validate_url(url)
    # Existing configuration is also checked at connection time.
    from franki import mcp_tools

    transport = AsyncMock()
    monkeypatch.setattr(mcp_tools, "streamablehttp_client", transport)
    async with MCPRegistry(tmp_path / "memory.sqlite3", [spec]).open() as box:
        assert box.errors == ["MCP server notes is unavailable."]
    transport.assert_not_called()

    requests = []

    def redirect(request):
        requests.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://other.invalid/mcp"})

    async with direct_client(transport=httpx.MockTransport(redirect)) as client:
        assert (await client.get("https://example.invalid/mcp")).status_code == 307
    assert requests == ["https://example.invalid/mcp"]


async def test_privacy_controls_cover_routes_context_search_and_lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings(tmp_path / ".local")
    settings.save_response(config_body(share_files=False, share_commands=False))
    assert Settings(settings.directory).response.sharing_mask == 0
    store = MemoryStore(settings.directory / "memory.sqlite3")
    try:
        topic = store.select_topic(None, "Test")
        store.archive_turn(topic, "file.wav", "request", "hidden file detail", exposure=1)
        store.archive_turn(topic, "command.wav", "request", "hidden command detail", exposure=2)
        store.archive_turn(topic, "ordinary.wav", "request", "ordinary answer", exposure=0)
        hidden_id = store.search("command")["matches"][0]["id"]
        assert len(store.context(topic["id"], mask=0)) == 2
        assert "hidden file" not in str(store.context(topic["id"], mask=2))
        assert "hidden command" not in str(store.context(topic["id"], mask=1))
        assert len(store.context(topic["id"])) == 6
        (tmp_path / "note").write_text("hidden file")
        async with MCPRegistry(store.path, settings=settings).open() as box:
            for query in ("hidden", ""):
                result = json.loads(await box.call("memory__search_memory", {"query": query}))
                assert result["ok"] and "hidden" not in str(result)
            read = json.loads(await box.call("memory__read_memory", {"memory_id": hidden_id}))
            assert read["ok"] and not read["result"]["found"]
            with pytest.raises(LocalReply) as private:
                await box.call("computer__run_command", {"command": "cat note"})
            assert private.value.answer == "hidden file"
            assert "hidden file" not in str(private.value)
            settings.save_response(config_body(share_memory=False))
            assert (
                json.loads(await box.call("memory__search_memory", {"query": ""}))["error"]
                == "denied"
            )
        async with MCPRegistry(store.path, settings=settings).open() as box:
            assert "memory__read_memory" not in {tool["name"] for tool in box.tools}
            assert (
                json.loads(await box.call("memory__search_memory", {"query": ""}))["error"]
                == "denied"
            )
        router = AsyncMock()
        context = await Conversations(store).prepare(
            router, "current request", settings.response, "new.wav"
        )
        assert not context.history
        router.choose_topic.assert_not_called()
        assert "hidden command" in store.read(hidden_id)["content"]
    finally:
        store.close()


async def test_local_archive_requires_sign_in_and_searches_without_provider(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body(share_files=False, share_memory=False))
    store = MemoryStore(tmp_path / "memory.sqlite3")
    client = AsyncMock()
    worker = ResponseWorker(tmp_path, settings, client, conversations=Conversations(store))
    receiver = Receiver(tmp_path, settings=settings, responses=worker)
    topic = store.select_topic(None, "Trips")
    store.archive_turn(topic, "a.wav", "Which train?", "The first one.")
    store.archive_turn(topic, "b.wav", "When is it?", "At dawn.")
    for i in range(10):
        store.remember("Trips", f"Note {i}")
    try:
        async with TestClient(TestServer(receiver.setup_app())) as ui:
            login = {"key": (tmp_path / "admin.key").read_text().strip()}
            session = await (await ui.post("/login", json=login)).json()
            headers = {"X-Franki-Session": session["session"]}
            for url in ("/memory/search", "/memory/read"):
                assert (await ui.post(url, json={})).status == 401
                assert (await ui.post(url, json={}, headers=headers)).status == 403
            headers["X-Franki-CSRF"] = session["csrf"]

            async def search(**args):
                return await ui.post("/memory/search", json=args, headers=headers)

            page = await (await search()).json()
            assert page["next_offset"] == 10
            assert len((await (await search(offset=10)).json())["matches"]) == 2
            response = await search(query="train", kind="conversation", day="today")
            assert response.headers["Cache-Control"] == "no-store"
            (match,) = (await response.json())["matches"]
            assert "a.wav" not in str(match)
            read = await ui.post("/memory/read", json={"id": match["id"]}, headers=headers)
            entry = await read.json()
            assert "At dawn" in entry["after"][0]["content"]
            assert "b.wav" not in str(entry)
            for args in (
                {"day": "nope"},
                {"offset": True},
                {"offset": -1},
                {"query": 2},
                {"limit": 5000},
            ):
                assert (await search(**args)).status == 400
            for body in ({"id": []}, {"id": " "}, {"id": match["id"], "delete": True}):
                bad = await ui.post("/memory/read", json=body, headers=headers)
                assert bad.status == 400
            client.generate.assert_not_awaited()
            client.choose_topic.assert_not_awaited()
        async with TestClient(TestServer(receiver.device_app())) as device:
            assert (await device.post("/memory/search", json={})).status == 404
    finally:
        store.close()
