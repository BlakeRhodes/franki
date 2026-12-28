"""External edits through real chat/voice turns with disposable MCP resources."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations
from test_browser_chat import chat, send
from test_browser_voice import host  # noqa: F401
from test_turns import echo, reply, tool

from franki import mcp_tools
from franki.mcp_edits import UNSAVED, UNVERIFIED, Edits, Interview
from franki.responses import ResponseClient
from franki.settings import FeatureFlags

PATH = "Lab/Inventory.md"
OLD = "| Device | Count |\n| --- | --- |\n| Tester | 1 |"
NEW = "| Device | Count | Use |\n| --- | --- | --- |\n| Tester | 1 | Bench |"
READ = {"filename": PATH, "mode": "heading", "target": "Devices"}
WRITE = {
    "path": PATH,
    "targetType": "heading",
    "target": "Devices",
    "operation": "replace",
    "content": NEW,
}
TOOLS = {
    "search_files_by_name": ["query"],
    "get_note_outline": ["path"],
    "get_vault_file_partial": list(READ),
    "patch_vault_file": [*WRITE, "expectedContent", "createTargetIfMissing"],
    "update_active_file": ["content"],
    "read_ticket": ["id"],
    "update_ticket": ["id", "status"],
}


def configure(settings, monkeypatch, server, delegated=False, permission="confirm"):
    url = "http://example.invalid/mcp"
    settings.save_mcp_servers([{"name": server, "url": url}])
    settings.save_tool_policy(
        {
            "server": server,
            "url": url,
            "permissions": {
                k: permission if k.startswith(("patch", "update")) else "allow" for k in TOOLS
            },
        }
    )
    settings.save_feature_flags(FeatureFlags(mcp_subagents=delegated).public())
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(
        tools=[
            Tool(
                name=name,
                inputSchema={"type": "object", "properties": {k: {} for k in keys}},
                annotations=ToolAnnotations(
                    readOnlyHint=name.startswith(("get", "search", "read"))
                ),
            )
            for name, keys in TOOLS.items()
        ]
    )

    @asynccontextmanager
    async def connect(spec):
        yield session

    monkeypatch.setattr(mcp_tools, "HTTPMCPConnection", connect)
    return session


def result(value, error=False):
    return CallToolResult(isError=error, content=[TextContent(type="text", text=json.dumps(value))])


def outline():
    return result(
        {"path": PATH, "headings": [{"level": 1, "text": "Devices"}, {"level": 1, "text": "Other"}]}
    )


@pytest.mark.parametrize(
    ("server", "delegated", "provider"),
    [("obsidian", False, "openai"), ("journal", True, "ollama")],
)
async def test_section_interview(host, monkeypatch, server, delegated, provider):  # noqa: F811
    settings = host.receiver.settings
    settings.data["response"]["provider"] = provider
    session = configure(settings, monkeypatch, server, delegated)
    session.call_tool.side_effect = [
        result({"results": [{"path": PATH}]}),
        outline(),
        result("# Devices\n\n" + OLD),
        result("OK"),
        result("# Devices\n" + OLD),
        result("# Devices\n" + NEW),
    ]

    def call(name, args):
        return tool(server + "__" + name, args)

    delegation = (
        [
            call(
                "delegate",
                {
                    "request": "Search files by name Inventory, get note outline, read heading and patch if asked"
                },
            )
        ]
        if delegated
        else []
    )
    script = [
        *delegation,
        call("search_files_by_name", {"query": "Inventory"}),
        call("get_note_outline", {"path": PATH}),
        *([reply("Found two headings")] if delegated else []),
        reply("What is Devices used for?"),
        reply("Saved. Next!"),
        *delegation,
        call("get_vault_file_partial", READ),
        call("patch_vault_file", WRITE),
        reply("New chat"),
    ]
    client = ResponseClient()
    client.openai = client.ollama = AsyncMock(side_effect=script)
    host.model.generate.side_effect = client.generate

    async def choose(text, config, candidates, active):
        return {"action": "continue", "topic_id": active["id"], "title": "Inventory"}

    host.model.choose_topic.side_effect = choose
    async with await chat(host) as ws:
        first = await send(
            ws, text=f"Update Inventory in {server} section by section", new_chat=True
        )
        assert "Devices" in first["text"]
        action = (await send(ws, text="Tester is used at the bench"))["confirmation"]
        assert PATH in action["prompt"] and "Devices" in action["prompt"]
        assert "expectedContent" not in action["detail"]
        approved = await send(ws, confirmation=action["recording"], approve=True)
        assert approved["text"] == UNVERIFIED
        assert (await send(ws, text="next section"))["text"] == UNVERIFIED
        answer = (await send(ws, text="check again"))["text"]
        assert "verified Devices" in answer and "section 2, Other" in answer
        assert (await send(ws, text="Hi", new_chat=True))["text"] == "New chat"
    assert [
        c.args[1] for c in session.call_tool.await_args_list if c.args[0] == "patch_vault_file"
    ] == [dict(WRITE, expectedContent=OLD, createTargetIfMissing=False)]


@pytest.mark.parametrize("error", [True, False])
async def test_voice_record_edit(tmp_path, monkeypatch, error):
    script = [
        tool("tickets__read_ticket", {"id": "T1"}),
        tool("tickets__update_ticket", {"id": "T1", "status": "closed"}),
    ]
    async with echo(tmp_path, monkeypatch, script) as h:
        session = configure(h.settings, monkeypatch, "tickets")
        session.call_tool.side_effect = [
            result({"id": "T1", "status": "open"}),
            result({"errorCode": "stale_precondition", "error": "private body"}, True)
            if error
            else result("OK"),
            result({"id": "T1", "status": "closed"}),
        ]
        one = await h.say("Update T1 in tickets")
        assert h.result(one)["confirmation"] == "requested"
        two = await h.say("yes")
        answer = h.result(two)["text"]
        assert ("changed since" if error else "verified") in answer
        assert "private body" not in str(two.data) + answer
        assert session.call_tool.await_count == (2 if error else 3)


async def test_no_write_no_claim(tmp_path, monkeypatch):
    async with echo(tmp_path, monkeypatch, [reply("Saved."), reply("All set!")]) as h:
        session = configure(h.settings, monkeypatch, "journal")
        turn = await h.say("Update Inventory in journal")
        assert h.result(turn)["text"] == UNSAVED
        assert h.provider.await_count == 2
        session.call_tool.assert_not_awaited()


def test_ambiguous_and_active_targets():
    state = Edits(Interview(), "Update Inventory in journal", {"journal"})
    state.observe(
        "journal", "search", {}, {"results": [{"path": PATH}, {"path": "Other/Inventory.md"}]}, ""
    )
    state.observe(
        "journal", "outline", {"path": PATH}, {"headings": [{"level": 1, "text": "Devices"}]}, ""
    )
    state.observe("journal", "read", READ, OLD, "")
    assert "ambiguous" in state.prepare("journal", "patch", WRITE.copy(), {})
    assert "fixed" in state.prepare("journal", "update_active_file", {"content": "new"}, {})


@pytest.mark.parametrize("case", ["no hint", "allow", "timeout", "mismatch", "denied"])
async def test_direct_verification(tmp_path, monkeypatch, case):
    script = [
        tool("tickets__read_ticket", {"id": "T1"}),
        tool("tickets__update_ticket", {"id": "T1", "status": "closed"}),
        reply("Saved!"),
        reply("Done!"),
    ]
    async with echo(tmp_path, monkeypatch, script) as h:
        session = configure(h.settings, monkeypatch, "tickets", permission="allow")
        if case == "no hint":
            for entry in session.list_tools.return_value.tools:
                entry.annotations = None
        if case == "denied":
            h.settings.data["mcp_servers"][0]["permissions"]["update_ticket"] = "deny"
        session.call_tool.side_effect = [
            result({"id": "T1", "status": "open"}),
            TimeoutError() if case == "timeout" else result("OK"),
            result({"id": "T2" if case == "mismatch" else "T1", "status": "closed"}),
        ]
        turn = await h.say("Update T1 in tickets to closed")
        answer = h.result(turn)["text"]
        if case == "allow":
            assert "saved and verified" in answer
        elif case == "timeout":
            assert "timed out" in answer
        elif case == "mismatch":
            assert answer == UNVERIFIED
        else:
            assert answer not in {"Saved!", "Done!"}
        assert session.call_tool.await_count == {"denied": 1, "no hint": 1, "timeout": 2}.get(
            case, 3
        )


def test_bind_current_resource_and_reject_lost_table_data():
    task = Interview()
    state = Edits(task, "Edit the current note in journal section by section", {"journal"})
    state.observe("journal", "get_active_file", {}, {"path": PATH}, "")
    state.observe("journal", "get_active_file", {}, {"path": "other.md"}, "")
    assert task.path == PATH
    state.observe(
        "journal", "outline", {"path": PATH}, {"headings": [{"level": 1, "text": "Devices"}]}, ""
    )
    state.observe("journal", "read", READ, OLD, "")
    schema = {"properties": {"expectedContent": {}, "createTargetIfMissing": {}}}
    assert "rows" in state.prepare("journal", "patch", dict(WRITE, content="Missing rows"), schema)
    assert "target" in state.prepare("journal", "patch", dict(WRITE, path="other.md"), schema)
    task.headings.append("Devices")
    assert "unique" in state.prepare("journal", "patch", WRITE.copy(), schema)


def test_wrong_record_cannot_override_named_target():
    state = Edits(Interview(), "Update T1 in tickets", {"tickets"})
    state.observe("tickets", "read_ticket", {"id": "T2"}, {"id": "T2", "status": "open"}, "")
    assert state.prepare("tickets", "update_ticket", {"id": "T2", "status": "closed"}, {})
    assert state.check is None
