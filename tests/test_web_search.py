"""Provider-neutral web tools, dispatch permissions, privacy and the configuration API."""

import json
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from test_tool_selection import names

from franki.agent import Agent, Call, Step
from franki.capabilities import Capabilities
from franki.confirmation import PromptRequired
from franki.mcp_tools import Toolbox
from franki.policy import ToolPolicy
from franki.receiver import Receiver
from franki.responses import instructions
from franki.settings import FeatureFlags, Settings
from franki.web_search import binding, web_result

IDENTITY = {"server": "sim", "url": "https://example.test/mcp"}
GRANTS = {"web_search_exa": "allow", "web_fetch_exa": "allow"}
CONFIG = {
    **IDENTITY,
    "enabled": True,
    "search": "web_search_exa",
    "read": "web_fetch_exa",
    "limit": 3,
}
ROLES = {"web_search_exa": ["web_search"], "web_fetch_exa": ["web_read"]}


def schema(required, **fields):
    return {
        "type": "object",
        "required": required,
        "properties": {k: {"type": v} for k, v in fields.items()},
    }


def simulated():
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(
        tools=[
            Tool(
                name="web_search_exa",
                inputSchema=schema(
                    ["query", "objective"], query="string", objective="string", numResults="number"
                ),
            ),
            Tool(
                name="web_fetch_exa",
                inputSchema=schema(["urls"], urls="array", query="string", maxCharacters="number"),
            ),
        ]
    )
    session.call_tool.return_value = CallToolResult(
        content=[TextContent(type="text", text="simulated public evidence")]
    )
    return session


def configure(settings):
    settings.save_mcp_servers([{"name": "sim", "url": IDENTITY["url"], "token": "secret-token"}])
    settings.save_tool_policy({**IDENTITY, "permissions": GRANTS})
    settings.save_web_search(CONFIG, ROLES)


async def live_box(settings, session, *, delegate=True, propose=None):
    box = Toolbox(ToolPolicy(settings.mcp_servers, settings), propose=propose)
    await box.add("sim", session)
    Capabilities(
        box,
        FeatureFlags(mcp_subagents=delegate),
        None,
        settings.response,
        "Read https://truck.example.com/s10",
    )
    box.select_tools("How many coins?")
    return box


@pytest.mark.parametrize("delegate", [True, False])
async def test_core_web_tools_and_live_revocation(tmp_path, delegate):
    s = Settings(tmp_path)
    configure(s)
    session = simulated()
    box = await live_box(s, session, delegate=delegate)
    assert names(box) == {"web_search", "web_read"}
    assert "web_search automatically" in instructions(s.response, box)
    assert json.loads(await box.call("web_search", {"query": "S10 payload"}))["ok"]
    name, args = session.call_tool.await_args.args
    assert name == "web_search_exa" and args["numResults"] == 3
    assert args["query"] == "S10 payload" and "S10 payload" in args["objective"]
    url = "https://truck.example.com/s10"
    assert json.loads(await box.call("web_read", {"url": url}))["ok"]
    session.call_tool.assert_awaited_with("web_fetch_exa", {"urls": [url], "maxCharacters": 6000})
    assert box.trace == [{"server": "sim", "tool": name, "ok": True} for name in GRANTS]
    for args in ({"query": ""}, {"query": "x", "objective": "other"}, {"query": "x", "limit": 400}):
        assert not json.loads(await box.call("web_search", args))["ok"]
    assert not json.loads(await box.call("sim__web_search_exa", {"query": "x"}))["ok"]
    s.save_tool_policy({**IDENTITY, "permissions": {}})
    assert not names(box)
    assert not json.loads(await box.call("web_search", {"query": "x"}))["ok"]
    assert session.call_tool.await_count == 2


async def test_confirmation_and_sharing(tmp_path):
    s = Settings(tmp_path)
    configure(s)
    session = simulated()
    s.save_tool_policy({**IDENTITY, "permissions": {"web_search_exa": "confirm"}})
    propose = AsyncMock(side_effect=PromptRequired)
    box = await live_box(s, session, propose=propose)
    assert names(box) == {"web_search"}
    with pytest.raises(PromptRequired):
        await box.call("web_search", {"query": "coin mass"})
    _, alias, args = propose.await_args.args
    assert alias == "sim__web_search_exa" and args["query"] == "coin mass"
    s.data["response"] = {"share_files": False}
    assert not names(box)
    assert not names(await live_box(s, session, propose=propose))
    session.call_tool.assert_not_awaited()


async def test_switch_off_and_endpoint_change(tmp_path):
    s = Settings(tmp_path)
    configure(s)
    session = simulated()
    box = await live_box(s, session)
    s.save_web_search({**CONFIG, "enabled": False}, {})
    assert not names(box)
    assert not names(await live_box(s, session, delegate=False))
    assert s.mcp_servers[0]["permissions"] == GRANTS
    s.save_mcp_servers([{"name": "sim", "url": "https://other.test/mcp"}])
    assert not Settings(tmp_path).web_search["server"]


def test_different_signatures_and_result_limits():
    search = binding("web_search", schema(["q"], q="string", count="integer"))
    assert search.arguments({"query": "coins"}, 2) == {"q": "coins", "count": 2}
    reader = binding("web_read", schema(["url"], url="string"))
    assert reader.arguments({"url": "https://example.org"}, 2) == {"url": "https://example.org"}
    for bad in (
        "file:///tmp/x",
        "http://localhost",
        "http://[::1]",
        "http://192.168.1.1",
        "https://token@host.test/",
        "http://example.org:bad",
    ):
        with pytest.raises(ValueError):
            reader.arguments({"url": bad}, 2)
    assert not binding("web_search", schema(["query", "secret"], query="string"))
    assert web_result({"results": [1, 2, 3]}, "web_search", 2) == {"results": [1, 2]}
    assert web_result("z" * 16000, "web_read", 3).endswith("[Truncated]")


async def test_admin_discovery_save_disabled_and_rejection(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    s = receiver.settings
    configure(s)
    s.save_tool_policy({**IDENTITY, "permissions": {}})
    s.save_web_search({**CONFIG, "enabled": False}, {})
    session = simulated()
    manager = AsyncMock()
    manager.__aenter__.return_value = session
    monkeypatch.setattr("franki.receiver.HTTPMCPConnection", lambda spec: manager)
    async with TestClient(TestServer(receiver.setup_app())) as client:
        url = "/web-settings"
        assert (await client.post(url, json=CONFIG)).status == 401
        login = await (
            await client.post("/login", json={"key": (tmp_path / "admin.key").read_text().strip()})
        ).json()
        headers = {"X-Franki-Session": login["session"]}
        assert (await client.post(url, headers=headers, json=CONFIG)).status == 403
        headers["X-Franki-CSRF"] = login["csrf"]

        async def save(**updates):
            return await client.post(url, headers=headers, json={**CONFIG, **updates})

        catalog = await (await client.post("/tool-catalog", headers=headers, json=IDENTITY)).json()
        assert {t["name"]: t["web_roles"] for t in catalog["tools"]} == ROLES
        assert (await save()).status == 400
        s.save_tool_policy({**IDENTITY, "permissions": GRANTS})
        for bad in (
            {"limit": True},
            {"limit": 11},
            {"search": "web_fetch_exa"},
            {"read": "gone"},
            {"url": "https://wrong.test"},
        ):
            assert (await save(**bad)).status == 400
        assert not s.web_search["enabled"]
        response = await save(read="")
        assert response.status == 200 and "secret-token" not in await response.text()
        assert Settings(tmp_path).web_search == await response.json()
        manager.__aenter__.side_effect = ConnectionError
        assert (await save()).status == 503
        assert (await save(enabled=False)).status == 200
        assert not s.web_search["enabled"]
        session.call_tool.assert_not_awaited()


async def test_reader_uses_only_request_or_search_urls_and_warns_on_repeated_evidence(tmp_path):
    s = Settings(tmp_path)
    configure(s)
    session = simulated()
    url = "https://mint.example.com/coins?type=pound"
    session.call_tool.return_value = CallToolResult(
        content=[], structuredContent={"results": [{"url": url}]}
    )
    box = await live_box(s, session)
    assert not json.loads(await box.call("web_read", {"url": url}))["ok"]
    session.call_tool.assert_not_awaited()
    agent = Agent("How much does a pound weigh?", [])
    steps = iter(
        [
            Step("", [Call("web_search", {"query": "coin"}, None)], []),
            Step("", [Call("web_search", {"query": "coin weight"}, None)], []),
            Step("", [Call("web_read", {"url": url}, None)], []),
            Step("Checked the source.", [], []),
        ]
    )

    async def request(messages, extra):
        return next(steps)

    assert await agent.drive(request, box, "ollama") == "Checked the source."
    assert "same results" in str(agent.exchanges[1])
    session.call_tool.assert_awaited_with("web_fetch_exa", {"urls": [url], "maxCharacters": 6000})
    assert not json.loads(await box.call("web_read", {"url": url + "&extra=private"}))["ok"]
    assert session.call_tool.await_count == 3
