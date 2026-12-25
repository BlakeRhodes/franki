import asyncio
import json
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from franki.mcp_tools import MCPRegistry, tool_alias
from franki.receiver import Receiver
from franki.settings import Settings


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
            assert observed["headers"] == {"Authorization": "Bearer test-token"}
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
        assert len(tools.tools) == 10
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


async def test_mcp_ui_routes_redact_saved_bearer_token(tmp_path):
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
