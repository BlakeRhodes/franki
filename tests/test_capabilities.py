"""Feature-flag, isolation, supervision and end-to-end approval regressions."""

import json
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations
from test_tool_selection import names
from test_turns import command, echo, reply, tool

from franki.capabilities import Capabilities
from franki.mcp_tools import MCPRegistry
from franki.receiver import Receiver
from franki.responses import ResponseClient
from franki.settings import FeatureFlags, ResponseSettings, Settings

OFF = FeatureFlags().public()
ALL = dict.fromkeys(OFF, True)


@pytest.mark.parametrize("legacy", [True, False])
def test_retired_routing_flags_are_ignored(tmp_path, legacy):
    settings = Settings(tmp_path)
    settings.commit(
        {
            **settings.data,
            "feature_flags": dict(ALL, mcp_subagents=legacy, computer_specialist=legacy),
        }
    )
    reloaded = Settings(tmp_path)
    assert set(reloaded.feature_flags.public()) == {
        "memory_consolidation",
        "supervisor_tool_selection",
    }
    assert reloaded.feature_flags.public() == ALL
    reloaded.save_feature_flags(OFF)
    assert Settings(tmp_path).data["feature_flags"] == OFF


async def test_routing_configuration_is_private_atomic_and_persistent(tmp_path):
    receiver = Receiver(tmp_path)
    settings = receiver.settings
    epoch = settings.data
    async with TestClient(TestServer(receiver.setup_app())) as client:
        url = "/feature-flags"
        assert (await client.get(url)).status == 401
        login = await (
            await client.post("/login", json={"key": (tmp_path / "admin.key").read_text().strip()})
        ).json()
        headers = {"X-franki-Session": login["session"]}
        assert await (await client.get(url, headers=headers)).json() == OFF
        assert (await client.post(url, headers=headers, json=ALL)).status == 403
        headers["X-franki-CSRF"] = login["csrf"]
        for bad in (
            {},
            dict(OFF, unknown=False),
            dict(OFF, mcp_subagents=True),
            dict(OFF, computer_specialist=True),
            dict(OFF, memory_consolidation=1),
            dict(OFF, supervisor_tool_selection=True),
        ):
            assert (await client.post(url, headers=headers, json=bad)).status == 400
            assert settings.feature_flags.public() == OFF
        for values in (ALL, OFF):
            assert await (await client.post(url, headers=headers, json=values)).json() == values
            assert Settings(tmp_path).feature_flags.public() == values
            assert settings.data is epoch


async def test_supervisor_catalog_and_hidden_tool_dispatch(tmp_path):
    settings = Settings(tmp_path)
    settings.save_tool_policy({"computer_enabled": True})
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open(
        propose=AsyncMock()
    ) as box:
        Capabilities(
            box,
            FeatureFlags(**ALL),
            "Hi",
        )
        box.select_tools("Hi")
        assert names(box) == {
            "computer__run_command",
            "memory__remember",
            "memory__recall",
            "memory__forget",
            "docs__lookup",
            "settings__list",
            "settings__get",
            "settings__options",
            "settings__update",
            "settings__reset",
            "utilities__calculate",
            "utilities__convert_units",
            "utilities__date_time",
            "utilities__statistics",
            "utilities__count_compare",
        }
        for name in (
            "tool_search",
            "computer__delegate",
            "memory__search_memory",
        ):
            assert not json.loads(await box.call(name, {}))["ok"]
        assert not box.trace
        assert json.loads(await box.call("memory__recall", {"query": "hiking"}))["ok"]


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_direct_lookup_and_revocation(tmp_path, provider):
    settings = Settings(tmp_path)
    spec = {
        "name": "obsidian",
        "url": "http://localhost",
        "permissions": {"get_note_outline": "allow", "delete": "deny"},
    }
    settings.data["mcp_servers"] = [spec]
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(
        tools=[
            Tool(
                name=name,
                description="Read heading",
                annotations=ToolAnnotations(read_only_hint=name == "get_note_outline"),
                input_schema={"type": "object"},
            )
            for name in spec["permissions"]
        ]
    )
    session.call_tool.return_value = CallToolResult(
        content=[TextContent(type="text", text="private-tool-body")]
    )
    registry = MCPRegistry(tmp_path / "memory.sqlite3", settings=settings)
    registry.policy.servers["obsidian"] = spec
    async with registry.open() as box:
        await box.add("obsidian", session)
        client = ResponseClient()
        settings.data["response"] = {"provider": provider, "model": "test"}
        Capabilities(box, FeatureFlags(), "Read Obsidian")
        model = client.openai = client.ollama = AsyncMock(
            side_effect=[tool("obsidian__get_note_outline", {}), reply("First heading")]
        )
        assert (
            await client.generate("Read Obsidian", settings.response, toolbox=box)
            == "First heading"
        )
        assert model.await_count == 2
        assert all(call.args[2] is box for call in model.await_args_list)
        assert "private-tool-body" in str(model.await_args.args[0])
        assert "obsidian__get_note_outline" in names(box)
        assert "obsidian__delete" not in names(box)
        session.call_tool.assert_awaited_once()
        spec["permissions"]["get_note_outline"] = "deny"
        box.refresh_tools()
        assert "obsidian__get_note_outline" not in names(box)


async def test_direct_command_approvals_survive_flag_change(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("old")
    (tmp_path / "b").write_text("old")
    steps = [
        command("printf first > a"),
        command("cat a"),
        command("printf second > b"),
        command("cat b"),
        reply("Updated both."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        h.settings.save_feature_flags(ALL)
        first = await h.say("Use the terminal to replace both files.")
        assert h.result(first)["confirmation"] == "requested"
        h.settings.save_feature_flags(OFF)
        second = await h.say("Yes, go ahead.")
        assert h.result(second)["confirmation"] == "requested"
        assert (tmp_path / "a").read_text() == "first"
        assert (tmp_path / "b").read_text() == "old"
        third = await h.say("Sure!")
        assert h.result(third)["text"] == "Updated both."
        assert (tmp_path / "b").read_text() == "second"
        assert h.provider.await_count == 5


async def test_memory_aliases_search_read_and_confirm_forgetting(tmp_path, monkeypatch):
    async with echo(tmp_path, monkeypatch, []) as h:
        h.settings.save_feature_flags(ALL)
        h.provider.side_effect = [
            tool("memory__remember", {"topic": "test", "content": "favorite fruit mango"}),
            reply("Saved."),
        ]
        assert h.result(await h.say("Remember my favorite fruit is mango."))["text"] == "Saved."
        ref = h.store.search("mango", kind="note")["matches"][0]["id"]
        h.provider.side_effect = [
            tool("memory__recall", {"query": "mango"}),
            tool("memory__recall", {"memory_id": ref}),
            tool("memory__forget", {"memory_id": ref}),
            reply("Forgotten."),
        ]
        assert h.result(await h.say("Forget my favorite fruit."))["confirmation"] == "requested"
        assert h.store.read(ref)["found"]
        assert h.result(await h.say("Yes."))["text"] == "Forgotten."
        assert not h.store.read(ref)["found"]


async def test_declining_direct_write_with_all_flags_enabled(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("original")
    steps = [command("printf updated > a")]
    async with echo(tmp_path, monkeypatch, steps) as h:
        h.settings.save_feature_flags(ALL)
        assert h.result(await h.say("Update file a."))["confirmation"] == "requested"
        await h.say("No.")
        assert h.voice.action is None and h.provider.await_count == 1
        assert (tmp_path / "a").read_text() == "original"


async def test_internal_narration_repaired_without_repeating_operation(tmp_path, monkeypatch):
    calls = iter(
        [
            command("printf 123"),
            reply("The user wants me to report the time."),
            reply("123"),
        ]
    )

    def provider(messages, config, box, extra):
        step = next(calls)
        if box is None:
            assert "Rewrite" in extra
        return step

    async with echo(tmp_path, monkeypatch, provider) as h:
        h.settings.save_feature_flags(ALL)
        t = await h.say("Get the time.")
        assert h.result(t)["text"] == "123"
        assert [r["tool"] for r in h.result(t)["tools_used"]] == ["run_command"]
        assert h.provider.await_args.args[2] is None
        events = [e["message"] for e in t.data["events"] if e.get("call")]
        assert any(
            "Model request 3 · spoken delivery repair" in e and "started" in e for e in events
        )
        assert any(
            "Model request 3 · spoken delivery repair" in e and "returned" in e for e in events
        )


@pytest.mark.parametrize("full", [False, True])
async def test_external_servers_are_independent_of_supervisor_selection(tmp_path, full):
    settings = Settings(tmp_path)
    servers = ["calendar", "tickets", "blocked"]
    registry = MCPRegistry(tmp_path / "memory.sqlite3", settings=settings)
    sessions = {}
    async with registry.open() as box:
        for server in servers:
            spec = {
                "name": server,
                "url": "http://localhost",
                "permissions": {"lookup": "deny" if server == "blocked" else "allow"},
            }
            settings.data.setdefault("mcp_servers", []).append(spec)
            registry.policy.servers[server] = spec
            session = sessions[server] = AsyncMock()
            session.list_tools.return_value = ListToolsResult(
                tools=[
                    Tool(
                        name="lookup",
                        description="Lookup",
                        annotations=ToolAnnotations(read_only_hint=True),
                        input_schema={"type": "object"},
                    )
                ]
            )
            session.call_tool.return_value = CallToolResult(
                content=[TextContent(type="text", text="Found")]
            )
            await box.add(server, session)
        settings.data["feature_flags"] = dict(ALL if full else OFF, mcp_subagents=True)
        Capabilities(box, settings.feature_flags, "Check calendar")
        box.select_tools("Check calendar")
        assert not any(name.startswith("blocked__") for name in box._eligible())
        assert {"calendar__lookup", "tickets__lookup"} <= box._eligible().keys()
        assert not {"calendar__delegate", "tickets__delegate"} & box._eligible().keys()
        assert "calendar__lookup" in names(box)
        if full:
            assert "tickets__lookup" in names(box)
        assert not json.loads(await box.call("calendar__delegate", {"request": "Lookup"}))["ok"]
        assert json.loads(await box.call("calendar__lookup", {}))["ok"]
        sessions["calendar"].call_tool.assert_awaited_once()
        sessions["tickets"].call_tool.assert_not_awaited()
        registry.policy.servers["calendar"]["permissions"]["lookup"] = "deny"
        box.refresh_tools()
        assert "calendar__lookup" not in names(box)
        assert "tickets__lookup" in box._eligible()


@pytest.mark.parametrize("provider", ["ollama", "openai"])
async def test_spoken_draft_mid_reply_repaired_before_speech_and_memory(
    tmp_path, monkeypatch, provider
):
    draft = (
        "Nothing was scheduled. According to the system prompt, I should explain that.\n"
        "I should give a concise spoken-language response.\nNothing was scheduled."
    )
    async with echo(
        tmp_path, monkeypatch, [reply(draft), reply("Nothing was scheduled.")], provider=provider
    ) as h:
        turn = await h.say("Did that get scheduled?")
        assert h.speech == ["Nothing was scheduled."]
        assert h.result(turn)["text"] == h.speech[0]
        assert h.store.one("SELECT assistant_text FROM exchanges")["assistant_text"] == h.speech[0]
        assert h.provider.await_count == 2
        assert h.provider.await_args.args[2] is None


async def test_repeated_spoken_draft_is_not_delivered_even_without_tools():
    client = ResponseClient()
    client.ollama = AsyncMock(
        side_effect=[
            reply("I should tell the user what happened."),
            reply("So I should give a concise spoken-language response."),
        ]
    )

    answer = await client.generate("Did it finish?", ResponseSettings(provider="ollama"))
    assert answer.startswith("I couldn't give you a clear answer.")
    assert client.ollama.await_count == 2
