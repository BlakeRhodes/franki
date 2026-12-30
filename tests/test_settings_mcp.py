"""Exercise settings through the live MCP transport and ordinary confirmation path."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
import test_browser_voice
import test_confirmation
from test_browser_chat import chat, send
from test_responses import config_body
from test_web_search import configure, simulated

from franki.confirmation import CANCELLED, CHANGED
from franki.mcp_tools import MCPRegistry
from franki.settings import Settings
from franki.settings_mcp import GROUPS

host = test_browser_voice.host
flow = test_confirmation.flow


async def test_read_and_discovery_without_sharing(tmp_path):
    s = Settings(tmp_path)
    configure(s)
    s.save_response(config_body(share_files=False, share_memory=False, share_commands=False))
    s.save_tool_policy({"computer_enabled": False})
    s.data["mcp_servers"][0]["headers"] = {"X-Header": "private-value"}
    s.data["semantic"] = {"api_key": "embedding-secret"}
    async with MCPRegistry(tmp_path / "db", s.mcp_servers, settings=s).open() as box:
        result = await box.call("settings__list", {})
        assert set(json.loads(result)["result"]) == GROUPS.keys()
        for group in GROUPS:
            data = await box.call("settings__get", {"group": group})
            assert json.loads(data)["ok"], data
            assert all(
                secret not in data
                for secret in (
                    s.token,
                    s.response.api_key,
                    "private-value",
                    "secret-token",
                    "embedding-secret",
                )
            )
        assert "web_search_exa" in await box.call("settings__get", {"group": "permissions"})
        assert "gpt-" in await box.call("settings__options", {"group": "response"})
        assert not json.loads(await box.call("settings__reset", {"group": "computer"}))["ok"]
        assert not s.computer_enabled
        assert any(e["category"] == "settings" for e in s.audit.recent())


async def test_live_preferences_and_defaults(host):
    s = host.receiver.settings
    host.receiver.sounds.refresh = Mock()
    host.receiver.browser_sounds.refresh = Mock()

    async def generate(text, config, history, toolbox):
        return await toolbox.call(tool, params)

    host.model.generate.side_effect = generate
    async with await chat(host) as ws:
        for request, tool, params in [
            (
                "Turn grumbles down to 15 percent",
                "settings__update",
                {"group": "working_sounds", "changes": {"volume": 15}},
            ),
            (
                "Give me five minutes to record",
                "settings__update",
                {"group": "recording", "changes": {"max_seconds": 300}},
            ),
            (
                "Set the chat timeout to two hours",
                "settings__update",
                {"group": "conversation", "changes": {"duration": 2}},
            ),
            (
                "Restore default grumbles",
                "settings__reset",
                {"group": "working_sounds", "fields": ["volume"]},
            ),
        ]:
            answer = await send(ws, text=request)
            assert json.loads(answer["text"])["ok"], answer
    saved = Settings(s.directory)
    assert saved.working_sounds["volume"] == 40
    assert host.receiver.sounds.refresh.called and host.receiver.browser_sounds.refresh.called
    assert saved.recording_seconds == 300
    assert host.store.timeout == saved.timeout == 7200
    assert saved.response.api_key == "sk-test-placeholder"
    assert set(s.mcp_revisions) == {"working_sounds", "recording", "conversation"}


@pytest.mark.parametrize(
    ("group", "changes"),
    [
        ("computer", {"enabled": False}),
        ("response", {"character_prompt": "Be concise."}),
        ("response", {"provider": "ollama", "model": "test"}),
        ("privacy", {"share_memory": False}),
        ("retention", {"audio": 2}),
        ("feature_flags", {"memory_consolidation": True}),
        (
            "semantic",
            {"enabled": True, "url": "https://example.test", "model": "new", "historical": True},
        ),
    ],
)
async def test_confirmed_change_once(flow, group, changes):
    voice, registry, record, propose = flow
    s = registry.policy.settings
    original = s.path.read_bytes()
    await propose("settings__update", {"group": group, "changes": changes})
    assert original == s.path.read_bytes()
    assert "sk-test-placeholder" not in str(voice.public())
    assert voice.action.state["after"].items() >= changes.items()
    timing = record("Yes")
    approved = {}
    answer = await voice.execute(registry, timing, "Yes", {}, approved=approved)
    assert "saved" in answer and not approved, answer
    assert original != s.path.read_bytes()
    assert Settings(s.directory).response.api_key == "sk-test-placeholder"
    assert await voice.execute(registry, timing, "Yes", {}) == CANCELLED


async def test_live_edit_invalidates_pending_review(flow):
    voice, registry, record, propose = flow
    await propose("settings__update", {"group": "computer", "changes": {"enabled": False}})
    registry.policy.settings.save_recording_limit(42)
    assert await voice.execute(registry, record("Yes"), "Yes", {}) == CHANGED
    assert registry.policy.settings.computer_enabled


async def test_permissions_search_and_integration_changes(flow, monkeypatch):
    voice, registry, record, propose = flow
    s = registry.policy.settings
    configure(s)
    registry.external_servers = s.mcp_servers
    connection = AsyncMock()
    connection.__aenter__.return_value = simulated()
    monkeypatch.setattr("franki.mcp_tools.HTTPMCPConnection", lambda spec: connection)
    async with registry.open() as box:
        assert "web_search_exa" in await box.call("settings__options", {"group": "web_search"})
    for args in [
        {"group": "permissions", "server": "sim", "changes": {"web_search_exa": "confirm"}},
        {"group": "web_search", "changes": {"limit": 8}},
        {"group": "mcp_servers", "server": "sim", "changes": {"url": "https://other.test"}},
    ]:
        await propose("settings__update", args)
        assert "secret-token" not in str(voice.public())
        if args["group"] == "mcp_servers":
            assert s.web_search["limit"] == 8
            assert s.mcp_servers[0]["token"] == "secret-token"
            assert "credentials" in voice.action.summary
        assert "saved" in await voice.execute(registry, record("Yes"), "Yes", {})
    assert not s.web_search["enabled"] and not s.mcp_servers[0]["token"]
    assert not s.mcp_servers[0]["permissions"]


async def test_reject_protected_invalid_or_stale_writes(tmp_path):
    s = Settings(tmp_path)
    original = s.path.read_bytes()
    propose = AsyncMock()
    async with MCPRegistry(tmp_path / "db", settings=s).open(
        propose, is_current=lambda: True
    ) as box:
        box.request = "Set the recording limit to 500 seconds"
        for group, changes in [
            ("recording", {"max_seconds": 601}),
            ("recording", {"max_seconds": True}),
            ("response", {"api_key": "bad"}),
            ("semantic", {"clear_api_key": True}),
            ("device_token", {"value": "bad"}),
            ("privacy", {"share_files": 1}),
        ]:
            assert not json.loads(
                await box.call("settings__update", {"group": group, "changes": changes})
            )["ok"]
        box.is_current = lambda: False
        assert not json.loads(
            await box.call(
                "settings__update", {"group": "recording", "changes": {"max_seconds": 500}}
            )
        )["ok"]
    propose.assert_not_called()
    assert original == s.path.read_bytes()


@pytest.mark.parametrize("approve", [True, False])
async def test_chat_approval(host, approve):
    async def generate(text, config, history, toolbox):
        await toolbox.call("settings__update", {"group": "computer", "changes": {"enabled": False}})

    host.model.generate.side_effect = generate
    async with await chat(host) as ws:
        result = await send(ws, text="Disable computer access")
        action = result["confirmation"]
        assert "from on to off" in action["detail"]
        choice = {"confirmation": action["recording"], "approve": approve}
        assert (await send(ws, **choice))["status"] == "completed"
        assert host.receiver.settings.computer_enabled != approve
        assert "error" in await send(ws, **choice)


async def test_ordinary_preference_needs_direct_request_and_live_session(tmp_path):
    s = Settings(tmp_path)
    registry = MCPRegistry(tmp_path / "db", settings=s)
    original = s.path.read_bytes()
    async with registry.open() as box:
        assert not json.loads(await box.call("settings__reset", {"group": "recording"}))["ok"]
    propose = AsyncMock()
    async with registry.open(propose, is_current=lambda: True) as box:
        box.request = "What is your recording limit?"
        await box.call("settings__update", {"group": "recording", "changes": {"max_seconds": 5}})
        propose.assert_awaited_once()
        box.request = "Set the recording limit to five seconds"
        await box.call("settings__reset", {"group": "working_sounds"})
        assert propose.await_count == 2
    assert s.path.read_bytes() == original


async def test_legacy_settings_name_is_isolated(tmp_path):
    s = Settings(tmp_path)
    legacy = {
        "name": "settings",
        "url": "https://example.test",
        "token": "hidden",
        "permissions": {"update": "allow"},
    }
    s.commit({**s.data, "mcp_servers": [legacy]})
    async with MCPRegistry(tmp_path / "db", s.mcp_servers, settings=s).open() as box:
        assert any("Rename" in error for error in box.errors)
        result = await box.call("settings__get", {"group": "mcp_servers"})
        assert json.loads(result)["result"]["current"]["settings"]["token_set"]
        assert "hidden" not in result
    assert s.mcp_servers == [legacy]
    with pytest.raises(ValueError, match="reserved|Reserved"):
        s.save_mcp_servers([legacy])


async def test_expired_and_interrupted_settings_approval(flow):
    voice, registry, record, propose = flow
    s = registry.policy.settings
    original = s.path.read_bytes()
    args = {"group": "retention", "changes": {"audio": 1}}
    await propose("settings__update", args, played=False)
    assert not voice.valid()
    await propose("settings__update", args)
    assert "permanently delete" in voice.action.summary
    voice.clock = lambda: voice.deadline + 1
    assert await voice.execute(registry, record("Yes"), "Yes", {}) == CANCELLED
    assert original == s.path.read_bytes()


async def test_switch_provider_requires_new_model_before_approval(flow):
    voice, registry, record, propose = flow
    settings = registry.policy.settings
    local_model = "batiai/qwen4-35b:iq4"
    settings.save_response(config_body(provider="ollama", model=local_model))
    original = settings.path.read_bytes()
    pending = AsyncMock()
    async with registry.open(propose=pending) as box:
        for model in (None, "", local_model, f" {local_model} ", "different-local:latest"):
            changes = {"provider": "openai"}
            if model is not None:
                changes["model"] = model
            result = json.loads(
                await box.call("settings__update", {"group": "response", "changes": changes})
            )
            assert not result["ok"] and "settings__options" in result["error"]
        reset = await box.call("settings__reset", {"group": "response", "fields": ["provider"]})
        assert not json.loads(reset)["ok"]
    pending.assert_not_awaited()
    assert settings.path.read_bytes() == original

    pair = {"provider": "openai", "model": "gpt-6.2-sol"}
    await propose("settings__update", {"group": "response", "changes": pair})
    assert voice.action.state["after"] == pair
    assert settings.path.read_bytes() == original
    assert "saved" in await voice.execute(registry, record("Yes"), "Yes", {})
    saved = Settings(settings.directory).response
    assert (saved.provider, saved.model) == ("openai", "gpt-6.2-sol")
    assert saved.api_key == "sk-test-placeholder"
