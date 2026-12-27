"""Provider-independent selection, discovery and authorization regression tests."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp.types import ListToolsResult, Tool
from test_memory_responses import final_message, mock_openai, response_output
from test_web import WEB

from franki.mcp_tools import MCPRegistry, Toolbox
from franki.policy import ToolPolicy
from franki.responses import ResponseClient, instructions, tool_overhead
from franki.settings import ResponseSettings, Settings
from franki.tool_selection import DOCUMENTS, DRAFT, PAPERS


def names(box):
    result = {tool["name"] for tool in box.openai_tools()}
    assert result == {tool["function"]["name"] for tool in box.ollama_tools()}
    return result


async def test_automatic_workflows_and_research_boundaries(tmp_path):
    settings = Settings(tmp_path)
    settings.save_research(WEB)
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as box:
        full = tool_overhead(settings.response, box)
        box.select_tools("Hey Franki, how are you?")
        assert "files__create_markdown" not in names(box)
        assert {"files__start_draft", "docs__lookup", "tool_search"} <= names(box)
        assert not names(box) & (
            (DRAFT - {"files__start_draft"}) | PAPERS | DOCUMENTS | {"computer__run_command"}
        )
        assert tool_overhead(settings.response, box) < full * 0.7
        assert "files__write_section" not in instructions(settings.response, box)
        box.select_tools("Expand the report with research from papers.")
        assert (DRAFT - {"files__publish"}) | DOCUMENTS | PAPERS <= names(box)
        assert "files__start_draft" in instructions(settings.response, box)
        box.select_tools("Run a shell command.")
        assert "computer__run_command" in names(box)
        box.research_only = True
        box.refresh_tools()
        assert not names(box) & (DOCUMENTS | {"computer__run_command", "memory__search_memory"})
        for query in ("computer__run_command", "memory__search_memory", "files__list"):
            matches = json.loads(await box.call("tool_search", {"query": query}))
            assert query not in matches.get("result", {}).get("matches", [])
            box.refresh_tools()
            assert query not in names(box)
        box.workspace.data["source"] = "selected.md"
        box.select_tools("Expand my report.")
        assert "files__read" in names(box) and "files__list" not in names(box)
        denied = await box.call("files__read", {"filename": "different.md"})
        assert json.loads(denied)["error"] == "denied"


async def test_publication_is_available_only_after_review(tmp_path):
    settings = Settings(tmp_path)
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as box:
        box.select_tools("Prepare a report for me on the AI innovations in the year 2026.")
        assert "files__create_markdown" not in names(box)
        assert "files__publish" not in names(box)
        box.workspace.pages["https://example.org/"] = {"url": "https://example.org/"}
        for tool, args, ready in [
            ("start_draft", {"title": "AI", "outline": ["Findings", "Implications"]}, False),
            ("write_section", {"heading": "Findings", "content": "First."}, False),
            ("read_draft", {}, False),
            ("write_section", {"heading": "Implications", "content": "Second."}, False),
            ("read_draft", {}, False),
            (
                "write_section",
                {"heading": "Findings", "content": "[Study](https://example.org/)"},
                False,
            ),
            ("read_draft", {}, True),
            ("write_section", {"heading": "Implications", "content": "Updated."}, False),
            ("read_draft", {}, True),
            ("publish", {"review": "Checked both sections."}, False),
        ]:
            assert json.loads(await box.call("files__" + tool, args))["ok"]
            box.refresh_tools()
            assert ("files__publish" in names(box)) == ready
            if tool == "write_section" and not box.workspace.status()["missing"]:
                assert names(box) == {"files__read_draft"}


async def test_local_catalog_ranking_revocation_and_schema_fidelity():
    permissions = {f"station_{i}": "allow" for i in range(20)}
    permissions.update(
        {"forecast": "allow", "search_records": "allow", "hidden": "deny", "send": "confirm"}
    )
    box = Toolbox(ToolPolicy([{"name": "climate", "permissions": permissions}]))
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(
        tools=[
            Tool(
                name=name,
                description="Temperature prediction" if name == "forecast" else "Weather station",
                inputSchema={"type": "object"},
            )
            for name in permissions
        ]
    )
    await box.add("climate", session)
    box.select_tools("What's the climate forecast?")
    assert "climate__forecast" in names(box)
    assert len(names(box)) <= 6
    box.select_tools("Find a record")
    assert "climate__search_records" in names(box)
    box.select_tools("Remember my favorite color")
    assert names(box) == {"tool_search"}
    result = await box.invoke("tool_search", '{"query":"temperature"}', "first")
    assert json.loads(result.content)["result"]["matches"] == ["climate__forecast"]
    box.refresh_tools()
    assert box.openai_tools()[0]["parameters"] == {"type": "object"}
    assert "Duplicate" in (await box.invoke("tool_search", {"query": "station"}, "first")).content
    assert not json.loads(await box.call("tool_search", {"query": " "}))["ok"]
    permissions["forecast"] = "deny"
    box.refresh_tools()
    assert names(box) == {"tool_search"}
    assert not json.loads(await box.call("tool_search", {"query": "temperature"}))["result"][
        "matches"
    ]
    result = json.loads(await box.call("tool_search", {"query": "station"}))
    assert len(result["result"]["matches"]) == 5
    assert set(result["result"]["matches"]) <= {f"climate__station_{i}" for i in range(20)}
    assert box.calls == 5
    session.call_tool.assert_not_awaited()


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_discover_then_execute_with_real_provider_payloads(provider, tmp_path, monkeypatch):
    requests = []
    answer = "There are no saved documents."

    def step(body):
        requests.append(body)
        available = {t.get("function", t)["name"] for t in body["tools"]}
        last = (body.get("messages") or body["input"])[-1]
        if len(requests) == 1:
            assert "tool_search" in available and "files__list" not in available
            return "tool_search", {"query": "files__list"}
        assert DOCUMENTS <= available and not (DRAFT - {"files__start_draft"}) & available
        output = json.loads(last.get("output") or last["content"])["result"]
        if len(requests) == 2:
            assert output["matches"] == ["files__list"]
            return "files__list", {}
        assert output["files"] == []

    def openai(request):
        call = step(json.loads(request.content))
        item = final_message(answer)
        if call:
            item = {
                "type": "function_call",
                "id": f"fc_{len(requests)}",
                "call_id": f"call_{len(requests)}",
                "name": call[0],
                "arguments": json.dumps(call[1]),
                "status": "completed",
            }
        return httpx.Response(200, json=response_output([item]))

    async def ollama(request):
        call = step(await request.json())
        message = {"role": "assistant", "content": "" if call else answer}
        if call:
            message["tool_calls"] = [{"function": {"name": call[0], "arguments": call[1]}}]
        return web.json_response({"done": True, "message": message})

    mock_openai(monkeypatch, openai)
    app = web.Application()
    app.router.add_post("/api/chat", ollama)
    registry = MCPRegistry(tmp_path / "memory.sqlite3")
    async with TestServer(app) as server, registry.open() as box:
        config = ResponseSettings(
            provider=provider, api_key="test", ollama_url=str(server.make_url("/"))
        )
        response = await ResponseClient().generate("Look it up please", config, toolbox=box)
        assert response == answer and len(requests) == 3
        assert box.calls == 2
        assert box.trace == [{"server": "files", "tool": "list", "ok": True}]
    async with registry.open() as fresh:
        fresh.select_tools("Hello")
        assert not DOCUMENTS & names(fresh)
