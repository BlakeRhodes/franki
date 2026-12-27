import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import anyio
import pytest
from langchain_core.messages import ToolMessage
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from franki.mcp_tools import MCPRegistry, Toolbox, tool_alias
from franki.memory import MemoryStore
from franki.policy import ToolPolicy
from franki.receiver import Receiver
from franki.settings import Settings
from franki.timing import TurnTiming, current


def mock_http_server(monkeypatch, failure_phase=None):
    from franki import mcp_tools

    trigger = anyio.Event()
    observed = {"closed": False}

    @asynccontextmanager
    async def transport(url, **kwargs):
        observed["headers"] = kwargs["headers"]
        try:
            async with anyio.create_task_group() as group:

                async def background():
                    await trigger.wait()
                    raise ConnectionError("private-server-detail")

                if failure_phase:
                    group.start_soon(background)
                yield (None, None, None)
                group.cancel_scope.cancel()
        finally:
            observed["closed"] = True

    class Session:
        def __init__(self, *args, **kwargs):
            self.owner = None

        async def __aenter__(self):
            self.owner = asyncio.current_task()
            return self

        async def __aexit__(self, *args):
            assert asyncio.current_task() is self.owner

        async def fail_at(self, phase):
            assert asyncio.current_task() is self.owner
            if failure_phase == phase:
                trigger.set()
                await asyncio.Future()  # The failing SDK background task cancels its owner.

        async def initialize(self):
            await self.fail_at("initialize")

        async def list_tools(self, **kwargs):
            await self.fail_at("discovery")
            return ListToolsResult(
                tools=[
                    Tool(
                        name="search_vault",
                        description="Search notes",
                        inputSchema={"type": "object", "properties": {"query": {"type": "string"}}},
                    )
                ]
            )

        async def call_tool(self, name, arguments):
            await self.fail_at("call")
            assert name == "search_vault" and arguments == {"query": "example"}
            return CallToolResult(
                content=[TextContent(type="text", text='{"matches": ["Example.md"]}')]
            )

    monkeypatch.setattr(mcp_tools, "streamablehttp_client", transport)
    monkeypatch.setattr(mcp_tools, "ClientSession", Session)
    return observed


async def test_http_mcp_auth_discovery_dispatch_and_error_cleanup(tmp_path, monkeypatch):
    from franki.responses import ResponseError

    observed = mock_http_server(monkeypatch)
    registry = MCPRegistry(
        tmp_path / "memory.sqlite3",
        [
            {
                "name": "obsidian",
                "headers": {"X-Team": "team"},
                "url": "https://example.invalid/mcp",
                "token": "test-token",
                "permissions": {"search_vault": "allow"},
            }
        ],
    )
    with pytest.raises(ResponseError, match="Provider failure"):
        async with registry.open() as tools:
            assert not tools.errors
            assert "obsidian__search_vault" in tools.routes
            result = json.loads(await tools.call("obsidian__search_vault", {"query": "example"}))
            assert result == {"ok": True, "result": {"matches": ["Example.md"]}}
            assert observed["headers"] == {"Authorization": "Bearer test-token", "X-Team": "team"}
            raise ResponseError("Provider failure")
    assert observed["closed"]


@pytest.mark.parametrize("phase", ["initialize", "discovery", "call"])
async def test_http_background_failure_cannot_cancel_agent_or_builtin_memory(
    tmp_path, monkeypatch, phase
):
    observed = mock_http_server(monkeypatch, phase)
    registry = MCPRegistry(
        tmp_path / "memory.sqlite3",
        [
            {
                "name": "obsidian",
                "url": "https://example.invalid/mcp",
                "token": "test-token",
                "permissions": {"search_vault": "allow"},
            }
        ],
    )
    async with asyncio.timeout(5):
        async with registry.open() as tools:
            if phase == "call":
                result = json.loads(
                    await tools.call("obsidian__search_vault", {"query": "example"})
                )
                assert not result["ok"]
                assert "private-server-detail" not in json.dumps(result)
            else:
                assert tools.errors == ["MCP server obsidian is unavailable."]
                assert "obsidian__search_vault" not in tools.routes
            result = json.loads(await tools.call("memory__search_memory", {"query": ""}))
            assert result["ok"]
    assert observed["closed"]


async def test_real_mcp_discovery_validation_persistence_and_retrieval(tmp_path):
    registry = MCPRegistry(tmp_path / "memory.sqlite3")
    async with registry.open() as tools:
        assert not tools.errors
        assert {tool["name"] for tool in tools.tools if tool["name"].startswith("memory__")} == {
            "memory__remember_memory",
            "memory__search_memory",
            "memory__read_memory",
        }
        saved = json.loads(
            await tools.call(
                "memory__remember_memory",
                {"topic": "Workshop", "content": "The spare cable is in the blue drawer."},
            )
        )
        assert saved["ok"] and saved["result"]["saved"]
        invalid = json.loads(
            await tools.call(
                "memory__remember_memory",
                {"topic": "Workshop", "content": "Must not be saved", "unexpected": True},
            )
        )
        assert not invalid["ok"]
        unknown = json.loads(await tools.call("unconnected__operate", {}))
        assert not unknown["ok"]
        assert all(set(item) == {"server", "tool", "ok"} for item in tools.trace)
    async with registry.open() as tools:
        found = json.loads(await tools.call("memory__search_memory", {"query": "cable"}))
        assert found["ok"] and len(found["result"]["matches"]) == 1
        entry = json.loads(
            await tools.call(
                "memory__read_memory", {"memory_id": found["result"]["matches"][0]["id"]}
            )
        )
        assert entry["result"]["content"] == "The spare cable is in the blue drawer."
        recent = json.loads(await tools.call("memory__search_memory", {"query": ""}))
        assert len(recent["result"]["matches"]) == 1


async def test_unavailable_external_server_does_not_disable_local_memory(tmp_path, monkeypatch):
    from franki import mcp_tools

    def offline(*args, **kwargs):
        raise ConnectionError("private-server-detail")

    monkeypatch.setattr(mcp_tools, "streamablehttp_client", offline)
    registry = MCPRegistry(
        tmp_path / "memory.sqlite3",
        [{"name": "devices", "url": "https://example.invalid/mcp", "token": "private-token"}],
    )
    async with registry.open() as tools:
        assert tools.errors == ["MCP server devices is unavailable."]
        assert {t["name"].split("__")[0] for t in tools.tools} == {
            "computer",
            "memory",
            "docs",
            "utilities",
        }
        assert json.loads(await tools.call("memory__search_memory", {"query": ""}))["ok"]


async def test_provider_errors_are_not_wrapped_by_mcp_cleanup(tmp_path):
    from franki.responses import ResponseError

    registry = MCPRegistry(tmp_path / "memory.sqlite3")
    with pytest.raises(ResponseError, match="Useful provider error"):
        async with registry.open():
            raise ResponseError("Useful provider error")
    # A failed generation must still close the MCP session and leave memory usable.
    async with registry.open() as tools:
        result = json.loads(await tools.call("memory__search_memory", {"query": ""}))
        assert result["ok"]


def test_aliases_are_valid_bounded_and_distinct():
    assert tool_alias("memory", "read_memory") == "memory__read_memory"
    first = tool_alias("a" * 80, "search.notes")
    second = tool_alias("a" * 80, "search_notes")
    assert len(first) <= 64 and len(second) <= 64
    assert first != second


def test_mcp_settings_preserve_tokens_and_other_configuration(tmp_path):
    settings = Settings(tmp_path)
    device_token = settings.token
    settings.save_mcp_servers(
        [{"name": "notes", "url": "https://example.invalid/mcp", "token": "private-token"}]
    )
    assert settings.token == device_token
    assert "private-token" not in json.dumps(settings.public_mcp_servers())
    assert settings.public_mcp_servers()[0]["token_set"]
    settings.save_mcp_servers(
        [{"name": "notes", "url": "https://example.invalid/mcp", "token": ""}]
    )
    assert Settings(tmp_path).mcp_servers[0]["token"] == "private-token"
    assert settings.path.stat().st_mode & 0o777 == 0o600
    settings.save_mcp_servers(
        [{"name": "notes", "url": "https://example.invalid/mcp", "clear_token": True}]
    )
    assert not settings.mcp_servers[0]["token"]


@pytest.mark.parametrize(
    "servers",
    [
        None,
        [{"name": "memory", "url": "http://localhost/mcp"}],
        [{"name": "computer", "url": "http://localhost/mcp"}],
        [{"name": "docs", "url": "http://localhost/mcp"}],
        [{"name": "notes", "url": "file:///etc/passwd"}],
        [{"name": "notes", "url": "http://user:secret@localhost/mcp"}],
        [{"name": "notes", "url": "http://localhost:bad/mcp"}],
        [{"name": "notes", "url": "http://localhost/mcp", "token": "bad\nheader"}],
        [{"name": "notes", "url": "http://localhost/mcp", "clear_token": "yes"}],
    ],
)
def test_invalid_mcp_settings_leave_saved_settings_unchanged(tmp_path, servers):
    settings = Settings(tmp_path)
    before = settings.path.read_bytes()
    with pytest.raises((ValueError, TypeError)):
        settings.save_mcp_servers(servers)
    assert settings.path.read_bytes() == before


def test_mcp_custom_header_lifecycle_and_live_revocation(tmp_path):
    settings = Settings(tmp_path)
    spec = {"name": "external", "url": "https://example.invalid/mcp"}
    headers = {"x-api-key": "one", "X-Team": "two"}
    settings.save_mcp_servers([{**spec, "headers": headers}])
    settings.save_tool_policy(
        {"server": spec["name"], "url": spec["url"], "permissions": {"lookup": "allow"}}
    )
    policy = ToolPolicy(settings.mcp_servers, settings)
    settings.save_mcp_servers([spec])  # A client predating custom headers.
    assert settings.mcp_servers[0]["headers"] == headers
    assert policy.classify("external", "lookup") == "allow"
    settings.save_mcp_servers([{**spec, "headers": {"X-Api-Key": "", "X-Team": "new"}}])
    assert Settings(tmp_path).mcp_servers[0]["headers"] == {"X-Api-Key": "one", "X-Team": "new"}
    assert policy.classify("external", "lookup") == "deny"
    settings.save_mcp_servers([{**spec, "headers": {"X-Team": ""}}])
    assert settings.mcp_servers[0]["headers"] == {"X-Team": "new"}
    settings.save_mcp_servers([{**spec, "headers": {}}])
    assert not Settings(tmp_path).mcp_servers[0].get("headers")


@pytest.mark.parametrize("change", [{"name": "other"}, {"url": "https://other.invalid/mcp"}])
def test_mcp_headers_never_move_to_a_different_server(tmp_path, change):
    settings = Settings(tmp_path)
    spec = {"name": "external", "url": "https://example.invalid/mcp"}
    settings.save_mcp_servers([{**spec, "headers": {"x-api-key": "private"}}])
    with pytest.raises(ValueError):
        settings.save_mcp_servers([{**spec, **change, "headers": {"x-api-key": ""}}])
    settings.save_mcp_servers([{**spec, **change}])
    assert not settings.mcp_servers[0].get("headers")


@pytest.mark.parametrize(
    "headers",
    [
        None,
        [],
        {"": "value"},
        {"bad name": "value"},
        {"x-test": 123},
        {"x-test": "bad\r\nvalue"},
        {"x-test": " trailing "},
        {"x-test": ""},
        {"x-test": "one", "X-Test": "two"},
        {"hOsT": "example.invalid"},
        {"Content-Length": "1"},
        {"Mcp-Session-Id": "test"},
        {"Authorization": "conflict"},
    ],
)
def test_invalid_mcp_headers_are_rejected_atomically(tmp_path, headers):
    settings = Settings(tmp_path)
    before = settings.path.read_bytes()
    spec = {"name": "external", "url": "https://example.invalid/mcp", "token": "token"}
    with pytest.raises((TypeError, ValueError)):
        settings.save_mcp_servers([{**spec, "headers": headers}])
    assert settings.path.read_bytes() == before


async def test_mcp_headers_require_secure_destination_at_save_and_connect(tmp_path, monkeypatch):
    from franki.mcp_tools import HTTPMCPConnection

    observed = mock_http_server(monkeypatch)
    settings = Settings(tmp_path)
    spec = {"name": "exa", "url": "http://example.invalid/mcp", "headers": {"x-api-key": "key"}}
    with pytest.raises(ValueError, match="HTTPS"):
        settings.save_mcp_servers([spec])
    with pytest.raises(ConnectionError):
        async with HTTPMCPConnection(spec):
            pytest.fail("Insecure remote connection accepted")
    assert "headers" not in observed
    for url in ("https://example.invalid/mcp", "http://127.0.0.1/mcp"):
        settings.save_mcp_servers([{**spec, "url": url}])
        async with HTTPMCPConnection(settings.mcp_servers[0]) as conn:
            await conn.list_tools()
            assert observed["headers"] == {"x-api-key": "key"}


async def test_mcp_ui_routes_redact_saved_credentials(tmp_path):
    from test_responses import request, route

    receiver = Receiver(tmp_path)
    app = receiver.setup_app()
    response = await route(app, "POST", "/mcp-settings")(
        request(
            {
                "servers": [
                    {
                        "name": "notes",
                        "url": "https://example.invalid/mcp",
                        "token": "private-token",
                        "headers": {"x-api-key": "private-header"},
                    }
                ]
            },
            method="POST",
        )
    )
    assert response.status == 200
    assert "private-token" not in response.text
    state = await route(app, "GET", "/mcp-settings")(request())
    assert json.loads(state.body)["servers"][0]["token_set"]
    assert "private-token" not in state.text
    for result in (response, state):
        assert json.loads(result.body)["servers"][0]["header_names"] == ["x-api-key"]
        assert "private-header" not in result.text


async def test_real_mcp_forget_validation_deletion_and_persistence(tmp_path):
    registry = MCPRegistry(tmp_path / "memory.sqlite3")
    async with registry.open() as tools:
        saved = json.loads(
            await tools.call(
                "memory__remember_memory", {"topic": "Tea", "content": "Jasmine preference"}
            )
        )["result"]
        memory_id = saved["id"]
        for arguments in (
            {},
            {"memory_id": ""},
            {"memory_id": 12},
            {"memory_id": memory_id, "unexpected": True},
        ):
            invalid = json.loads(await tools.call("memory__forget_memory", arguments))
            assert not invalid["ok"]
        entry = json.loads(await tools.call("memory__read_memory", {"memory_id": memory_id}))
        assert entry["result"]["found"]
        deleted = json.loads(await tools.call("memory__forget_memory", {"memory_id": memory_id}))
        assert deleted["error"] == "confirmation_required"
        assert not deleted["ok"]
    async with registry.memory_session() as session:
        # The storage backend still supports deletion for independent stdio clients.
        assert (await session.call_tool("read_memory", {"memory_id": memory_id})).structuredContent[
            "found"
        ]
        deleted = await session.call_tool("forget_memory", {"memory_id": memory_id})
        assert deleted.structuredContent == {"deleted": True, "id": memory_id}
        missing = await session.call_tool("forget_memory", {"memory_id": memory_id})
        assert missing.structuredContent["deleted"] is False
    async with registry.open() as tools:
        entry = json.loads(await tools.call("memory__read_memory", {"memory_id": memory_id}))
        assert entry["result"] == {"found": False}
        found = json.loads(await tools.call("memory__search_memory", {"query": "Jasmine"}))
        assert found["result"]["matches"] == []


async def test_langchain_calls_preserve_mcp_arguments_and_block_duplicate_ids(tmp_path):
    spec = {"name": "local", "permissions": {"save": "allow"}}
    session = AsyncMock()
    args = {"self": 1, "config": "raw", "run_manager": False, "type": "tool_call", "args": {}}
    schema = {"type": "object", "properties": {key: {} for key in args}}
    session.list_tools.return_value = ListToolsResult(tools=[Tool(name="save", inputSchema=schema)])
    session.call_tool.return_value = CallToolResult(content=[], structuredContent={"saved": True})
    tools = Toolbox(ToolPolicy([spec]))
    await tools.add("local", session)
    assert tools.openai_tools()[0]["parameters"] == schema
    assert tools.ollama_tools()[0]["function"]["parameters"] == schema
    reply = await tools.invoke("local__save", json.dumps(args), "provider-id")
    assert isinstance(reply, ToolMessage)
    assert reply.tool_call_id == "provider-id" and reply.status == "success"
    assert json.loads(reply.content) == {"ok": True, "result": {"saved": True}}
    duplicate = await tools.invoke("local__save", args, "provider-id")
    assert duplicate.status == "error" and not json.loads(duplicate.content)["ok"]
    bad = await tools.invoke("local__save", "{malformed", "bad")
    assert bad.status == "error" and "malformed" not in bad.content
    session.call_tool.assert_awaited_once_with("save", args)
    assert tools.calls == 3


async def test_mcp_history_search_excludes_live_and_private_turns_and_disables_tracing(
    tmp_path, monkeypatch
):
    from langchain_core.tracers import langchain
    from test_responses import config_body

    class NoRemoteTracing:
        def __init__(self, **kwargs):
            pytest.fail("Private memory or tool input reached a LangSmith tracer")

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setattr(langchain, "LangChainTracer", NoRemoteTracing)
    settings = Settings(tmp_path)
    settings.save_response(config_body(share_files=False, share_commands=False))
    store = MemoryStore(tmp_path / "memory.sqlite3")
    topic = store.select_topic(None, "Travel")
    store.archive_turn(topic, "past.wav", "Which train?", "The nine o'clock.", exposure=0)
    store.archive_turn(topic, "hidden.wav", "File", "private train", exposure=1)
    store.archive_turn(topic, "last.wav", "Which platform?", "Four.", exposure=0)
    store.archive_turn(topic, "live.wav", "Repeat the train details.", "", exposure=0)
    store.remember("Travel", "train note")
    live_id = store.search("repeat")["matches"][0]["id"]
    store.close()
    token = current.set(TurnTiming(tmp_path / "live.wav", "capture_end_received"))
    try:
        async with MCPRegistry(store.path, settings=settings).open() as tools:
            query = {"query": "", "kind": "conversation", "limit": 1, "day": "today"}
            page = json.loads(await tools.call("memory__search_memory", query))["result"]
            assert page["next_offset"] == 1
            match = page["matches"][0]
            assert "platform" in match["excerpt"]
            args = {"memory_id": match["id"], "context": 2}
            entry = json.loads(await tools.call("memory__read_memory", args))["result"]
            assert len(entry["before"]) == 1 and "nine" in entry["before"][0]["content"]
            assert not entry["after"] and "private train" not in str(entry)
            missing = await tools.call("memory__read_memory", {"memory_id": live_id})
            assert json.loads(missing)["result"] == {"found": False}
            for invalid in ({"context": 4}, {"context": -1}, {"context": "two"}):
                assert not json.loads(await tools.call("memory__read_memory", args | invalid))["ok"]
            for invalid in ({"kind": "unknown"}, {"query": "a" * 513}, {"offset": -1}):
                assert not json.loads(await tools.call("memory__search_memory", query | invalid))[
                    "ok"
                ]
    finally:
        current.reset(token)
