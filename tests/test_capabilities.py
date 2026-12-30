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
from franki.settings import FeatureFlags, Settings

OFF = FeatureFlags().public()
ALL = dict.fromkeys(OFF, True)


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
            dict(OFF, computer_specialist=1),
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
            ResponseClient(),
            settings.response,
            "Hi",
        )
        box.select_tools("Hi")
        assert names(box) == {
            "computer__delegate",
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
            "computer__run_command",
            "memory__search_memory",
        ):
            assert not json.loads(await box.call(name, {}))["ok"]
        assert not box.trace
        assert json.loads(await box.call("memory__recall", {"query": "hiking"}))["ok"]


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_obsidian_isolated_lookup_and_revocation(tmp_path, provider):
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
                annotations=ToolAnnotations(readOnlyHint=name == "get_note_outline"),
                inputSchema={"type": "object"},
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
        steps = iter(
            [
                tool("obsidian__delegate", {"request": "Read heading"}),
                tool("obsidian__get_note_outline", {}),
                reply("First heading"),
                reply("Done"),
            ]
        )

        async def provider_call(messages, config, scope, extra):
            if scope.domain:
                assert names(scope) == {"obsidian__get_note_outline"}
                assert "private-history" not in str(messages)
            else:
                assert "obsidian__delegate" in names(scope)
                assert "private-tool-body" not in str(messages)
                assert "obsidian__get_note_outline" not in names(scope)
            return next(steps)

        client.openai = client.ollama = provider_call
        settings.data["response"] = {"provider": provider, "model": "test"}
        Capabilities(
            box, FeatureFlags(mcp_subagents=True), client, settings.response, "Read Obsidian"
        )
        assert (
            await client.generate(
                "Read Obsidian",
                settings.response,
                toolbox=box,
                history=[{"role": "user", "content": "private-history"}],
            )
            == "Done"
        )
        session.call_tool.assert_awaited_once()
        spec["permissions"]["get_note_outline"] = "deny"
        box.refresh_tools()
        assert "obsidian__delegate" not in names(box)


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_specialist_fits_two_searches_and_can_reload_an_evicted_tool(tmp_path, provider):
    from franki.responses import tool_overhead

    settings = Settings(tmp_path)
    settings.data["response"] = {"provider": provider, "model": "test"}
    tools = [
        Tool(
            name=f"{group}_{i}",
            description=f"{group} lookup",
            annotations=ToolAnnotations(readOnlyHint=True),
            inputSchema={"type": "object", "description": "x" * 960},
        )
        for group, count in (("workspace", 10), ("outline", 5), ("section", 5), ("other", 1))
        for i in range(count)
    ]
    spec = {
        "name": "obsidian",
        "url": "http://localhost",
        "permissions": {t.name: "allow" for t in tools},
    }
    settings.data["mcp_servers"] = [spec]
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(tools=tools)
    session.call_tool.side_effect = [
        CallToolResult(content=[TextContent(type="text", text="workspace evidence")]),
        CallToolResult(content=[TextContent(type="text", text="large result " * 3000)]),
    ]
    registry = MCPRegistry(tmp_path / "memory.sqlite3", settings=settings)
    registry.policy.servers["obsidian"] = spec
    async with registry.open() as box:
        await box.add("obsidian", session)
        client = ResponseClient()
        box.input_budget = 6144
        box.context_capacity = 5400
        calls = 0
        initial = set()
        missing = ""

        async def request(messages, config, scope, extra):
            nonlocal calls, initial, missing
            if not scope.domain:
                if calls:
                    return reply("Done")
                return tool("obsidian__delegate", {"request": "workspace"})
            calls += 1
            visible = names(scope)
            assert "tool_search" in visible
            assert tool_overhead(config, scope) < box.input_budget
            assert "obsidian__other_0" not in visible
            if calls == 1:
                initial = visible - {"tool_search"}
                assert len(initial) == 10
                return tool(min(initial), {})
            if calls == 5:
                assert "earlier_rounds" in messages[0]["content"]
                assert missing in messages[0]["content"]
                assert "large result" not in str(messages)
                return reply("Read complete")
            assert "workspace evidence" in str(messages)
            if calls == 2:
                first = tool("tool_search", {"query": "outline"})
                second = tool("tool_search", {"query": "section"})
                first.calls.extend(second.calls)
                first.continuation.extend(second.continuation)
                return first
            if calls == 3:
                assert len(visible) < 21
                for item in messages[-2:]:
                    hits = json.loads(item.get("output") or item["content"])["result"]["matches"]
                    assert len(hits) == 5 and hits[0] in visible
                missing = min(initial - visible)
                return tool("tool_search", {"query": missing})
            assert calls == 4 and missing in visible
            return tool(missing, {})

        client.openai = client.ollama = request
        Capabilities(box, FeatureFlags(mcp_subagents=True), client, settings.response, "workspace")
        assert await client.generate("workspace", settings.response, toolbox=box) == "Done"
        assert calls == 5
        assert session.call_tool.await_count == 2


async def test_nested_approvals_survive_flag_change(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("old")
    (tmp_path / "b").write_text("old")
    steps = [
        tool("computer__delegate", {"request": "Update both files"}),
        command("printf first > a"),
        command("cat a"),
        command("printf second > b"),
        command("cat b"),
        reply("Verified both."),
        reply("Updated both."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        h.settings.save_feature_flags(dict(OFF, computer_specialist=True))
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
        assert h.provider.await_count == 7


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


async def test_declining_specialist_write_ends_both_loops(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("original")
    steps = [tool("computer__delegate", {"request": "Change a"}), command("printf updated > a")]
    async with echo(tmp_path, monkeypatch, steps) as h:
        h.settings.save_feature_flags(ALL)
        assert h.result(await h.say("Update file a."))["confirmation"] == "requested"
        await h.say("No.")
        assert h.voice.action is None and h.provider.await_count == 2
        assert (tmp_path / "a").read_text() == "original"


async def test_delegation_cannot_access_another_domain_or_invent_success(tmp_path, monkeypatch):
    steps = iter(
        [
            tool("computer__delegate", {"request": "check time"}),
            tool("docs__lookup", {}),
            reply("Done."),
            reply("Unable to verify."),
        ]
    )

    def provider(messages, config, scope, extra):
        step = next(steps)
        if step.answer == "Unable to verify.":
            assert "No successful specialist operation" in str(messages)
        return step

    async with echo(tmp_path, monkeypatch, provider) as h:
        h.settings.save_feature_flags(ALL)
        timing = await h.say("Check the time.")
        assert h.result(timing)["text"] == "Unable to verify."
        assert not h.result(timing)["tools_used"]


async def test_internal_narration_repaired_without_repeating_operation(tmp_path, monkeypatch):
    calls = iter(
        [
            tool("computer__delegate", {"request": "Show time"}),
            command("printf 123"),
            reply("123"),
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
        brief = json.loads(h.provider.await_args_list[1].args[0][0]["content"])["assignment"]
        assert brief["operation"] == "command"
        assert brief["objective"] == "Get the time." and brief["request"] == "Show time"
        assert brief["constraints"] and brief["success_criteria"] and brief["verification"]
        assert [r["tool"] for r in h.result(t)["tools_used"]] == ["run_command"]
        assert h.provider.await_args.args[2] is None
        events = [e["message"] for e in t.data["events"] if e.get("call")]
        assert any(
            "Model request 5 · spoken delivery repair" in e and "started" in e for e in events
        )
        assert any(
            "Model request 5 · spoken delivery repair" in e and "returned" in e for e in events
        )


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("delegate", [False, True])
async def test_external_servers_are_independent_of_supervisor_selection(tmp_path, full, delegate):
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
                        annotations=ToolAnnotations(readOnlyHint=True),
                        inputSchema={"type": "object"},
                    )
                ]
            )
            session.call_tool.return_value = CallToolResult(
                content=[TextContent(type="text", text="Found")]
            )
            await box.add(server, session)
        flags = FeatureFlags(**dict(ALL if full else OFF, mcp_subagents=delegate))
        client = ResponseClient()
        Capabilities(box, flags, client, settings.response, "Check calendar")
        box.select_tools("Check calendar")
        visible = names(box)
        assert not any(name.startswith("blocked__") for name in box._eligible())
        if not delegate:
            assert "calendar__lookup" in box._eligible()
            assert "calendar__delegate" not in box._eligible()
            if full:
                assert {"calendar__lookup", "tickets__lookup"} <= visible
            return
        assert {"calendar__delegate", "tickets__delegate"} <= visible
        assert not json.loads(await box.call("calendar__lookup", {}))["ok"]
        steps = iter([tool("calendar__lookup", {}), reply("Found")])

        async def provider(messages, config, scope, extra):
            assert names(scope) == {"calendar__lookup"}
            assert not json.loads(await scope.call("tickets__lookup", {}))["ok"]
            return next(steps)

        client.openai = client.ollama = provider
        assert json.loads(await box.call("calendar__delegate", {"request": "Lookup"}))["ok"]
        sessions["calendar"].call_tool.assert_awaited_once()
        sessions["tickets"].call_tool.assert_not_awaited()
        registry.policy.servers["calendar"]["permissions"]["lookup"] = "deny"
        box.refresh_tools()
        assert "calendar__delegate" not in names(box)
        assert "tickets__delegate" in names(box)
