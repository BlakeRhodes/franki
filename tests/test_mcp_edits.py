"""External edits through real chat/voice turns with disposable MCP resources."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations
from test_browser_chat import chat, send
from test_browser_voice import host  # noqa: F401
from test_mcp_oauth import approval_form
from test_turns import echo, reply, tool

from franki import mcp_tools
from franki.mcp_edits import UNSAVED, UNVERIFIED
from franki.responses import ResponseClient
from franki.settings import Settings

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


def configure(settings, monkeypatch, server, *, permission="allow"):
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
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(
        tools=[
            Tool(
                name=name,
                input_schema={"type": "object", "properties": {k: {} for k in keys}},
                annotations=ToolAnnotations(
                    read_only_hint=name.startswith(("get", "search", "read"))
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
    return CallToolResult(
        is_error=error, content=[TextContent(type="text", text=json.dumps(value))]
    )


def outline():
    return result(
        {"path": PATH, "headings": [{"level": 1, "text": "Devices"}, {"level": 1, "text": "Other"}]}
    )


@pytest.mark.parametrize(
    ("server", "provider"),
    [("obsidian", "openai"), ("journal", "ollama")],
)
async def test_section_interview(host, monkeypatch, server, provider):  # noqa: F811
    settings = host.receiver.settings
    settings.data["response"]["provider"] = provider
    session = configure(settings, monkeypatch, server)
    session.call_tool.side_effect = [
        result({"results": [{"path": PATH}]}),
        outline(),
        result("# Devices\n\n" + OLD),
        approval_form(),
        result("OK"),
        result("# Devices\n" + OLD),
        result("# Devices\n" + NEW),
    ]

    def call(name, args):
        return tool(server + "__" + name, args)

    script = [
        call("search_files_by_name", {"query": "Inventory"}),
        call("get_note_outline", {"path": PATH}),
        reply("What is Devices used for?"),
        reply("Saved. Next!"),
        call("get_vault_file_partial", READ),
        call("patch_vault_file", WRITE),
        reply("New chat"),
    ]
    client = ResponseClient()
    client.openai = client.ollama = AsyncMock(side_effect=script)
    host.model.generate.side_effect = client.generate

    async with await chat(host) as ws:
        first = await send(
            ws, text=f"Update Inventory in {server} section by section", new_chat=True
        )
        assert "Devices" in first["text"]
        action = (await send(ws, text="Tester is used at the bench"))["confirmation"]
        assert PATH in action["detail"] and "Devices" in action["detail"]
        assert "expectedContent" not in action["detail"]
        approved = await send(ws, confirmation=action["recording"], approve=True)
        assert approved["text"] == UNVERIFIED
        assert (await send(ws, text="next section"))["text"] == UNVERIFIED
        answer = (await send(ws, text="check again"))["text"]
        assert "verified Devices" in answer and "section 2, Other" in answer
        assert (await send(ws, text="Hi", new_chat=True))["text"] == "New chat"
    assert [
        c.args[1] for c in session.call_tool.await_args_list if c.args[0] == "patch_vault_file"
    ] == [WRITE, WRITE]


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
        assert "confirmation" not in h.result(one)
        answer = h.result(one)["text"]
        assert ("changed since" if error else "verified") in answer
        assert "private body" not in str(one.data) + answer
        assert session.call_tool.await_count == (2 if error else 3)


async def test_no_write_no_claim(tmp_path, monkeypatch):
    async with echo(tmp_path, monkeypatch, [reply("Saved."), reply("All set!")]) as h:
        session = configure(h.settings, monkeypatch, "journal")
        turn = await h.say("Update Inventory in journal")
        assert h.result(turn)["text"] == UNSAVED
        assert h.provider.await_count == 2
        session.call_tool.assert_not_awaited()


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
        if case == "no hint":
            assert answer == "Saved!"
        elif case == "allow":
            assert "saved and verified" in answer
        elif case == "timeout":
            assert "timed out" in answer
        elif case == "mismatch":
            assert answer == UNVERIFIED
        else:
            assert answer not in {"Saved!", "Done!"}
        assert session.call_tool.await_count == {"denied": 1, "no hint": 2, "timeout": 2}.get(
            case, 3
        )


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_new_kms_proposal_remembers_explicit_approval(host, monkeypatch, provider):  # noqa: F811
    args = {"title": "Pi projects", "body": "Projects", "evidence": ["https://example.org/"]}
    monkeypatch.setitem(TOOLS, "propose_knowledge", list(args))
    settings = host.receiver.settings
    settings.data["response"]["provider"] = provider
    session = configure(settings, monkeypatch, "kms")
    spec = settings.mcp_servers[0]
    settings.save_tool_policy(
        {
            "server": "kms",
            "url": spec["url"],
            "permissions": {"propose_knowledge": "confirm", "update_ticket": "confirm"},
        }
    )
    other = dict(args, title="More projects")
    session.call_tool.return_value = result({"proposal_id": "P1", "status": "pending"})
    client = ResponseClient()
    client.openai = client.ollama = AsyncMock(
        side_effect=[
            tool("kms__propose_knowledge", args),
            reply("P1 is pending review."),
            tool("kms__propose_knowledge", other),
            reply("Submitted again."),
            tool("kms__propose_knowledge", args),
        ]
    )
    host.model.generate.side_effect = client.generate
    async with await chat(host) as ws:
        response = await send(ws, text="Save the results in the kms", new_chat=True)
        prompt = response["confirmation"]
        assert set(prompt["choices"]) == {"ALLOW_ONCE", "ALLOW_TOOL_ALWAYS"}
        assert "Pi projects" in prompt["detail"]
        session.call_tool.assert_not_awaited()
        first = await send(
            ws, confirmation=prompt["recording"], approve=True, choice="ALLOW_TOOL_ALWAYS"
        )
        assert "P1 is pending review." in first["text"]
        assert "future calls to kms.propose_knowledge" in first["text"]
        assert "proposal_id" in str(client.openai.await_args.args[0])
        assert not host.receiver.responses.tasks.tasks
        session.call_tool.assert_awaited_once_with("propose_knowledge", args)
        assert Settings(settings.directory).mcp_servers[0]["permissions"] == {
            "propose_knowledge": "allow",
            "update_ticket": "confirm",
        }
        assert settings.mcp_revisions["permissions"] == settings.revision
        assert any(e["confirmation"] == "remembered" for e in settings.audit.recent())
        second = await send(ws, text="Save more projects in the kms", new_chat=True)
        assert second["text"] == "Submitted again."
        session.call_tool.assert_awaited_with("propose_knowledge", other)
        settings.save_tool_policy(
            {"server": "kms", "url": spec["url"], "permissions": {"propose_knowledge": "confirm"}}
        )
        third = await send(ws, text="Save the results in the kms", new_chat=True)
        assert "confirmation" in third
        assert session.call_tool.await_count == 2


async def test_prior_readback_does_not_block_new_submission(host, monkeypatch):  # noqa: F811
    args = {"title": "New issue", "body": "Follow up"}
    monkeypatch.setitem(TOOLS, "create_ticket", list(args))
    session = configure(host.receiver.settings, monkeypatch, "tickets")
    session.call_tool.side_effect = [
        result({"id": "T1", "status": "open"}),
        result("OK"),
        result({"id": "T1", "status": "open"}),
        result({"id": "T2"}),
    ]
    client = ResponseClient()
    client.openai = client.ollama = AsyncMock(
        side_effect=[
            tool("tickets__read_ticket", {"id": "T1"}),
            tool("tickets__update_ticket", {"id": "T1", "status": "closed"}),
            tool("tickets__create_ticket", args),
            reply("Created T2."),
        ]
    )
    host.model.generate.side_effect = client.generate
    async with await chat(host) as ws:
        first = await send(ws, text="Update T1 in tickets to closed", new_chat=True)
        assert first["text"] == UNVERIFIED
        second = await send(ws, text="Save a new issue in tickets and show me the ID.")
        assert second["text"] == "Created T2."
    assert session.call_tool.await_count == 4
    session.call_tool.assert_awaited_with("create_ticket", args)


@pytest.mark.parametrize(
    "decision",
    ["once", "cancel", "failure", "save_error", "server_cancel", "server_once", "server_always"],
)
async def test_scoped_approval(host, monkeypatch, decision):  # noqa: F811
    settings = host.receiver.settings
    session = configure(settings, monkeypatch, "tickets", permission="confirm")
    args = {"id": "T1", "status": "closed"}
    if decision.startswith("server"):
        session.call_tool.side_effect = [approval_form(), result("OK")]
    else:
        session.call_tool.return_value = result("OK", error=decision == "failure")
    client = ResponseClient()
    client.openai = client.ollama = AsyncMock(
        side_effect=[tool("tickets__update_ticket", args), reply("Ticket closed.")]
    )
    host.model.generate.side_effect = client.generate
    async with await chat(host) as ws:
        start = await send(ws, text="Update T1 in tickets to closed", new_chat=True)
        local = start["confirmation"]
        assert "tickets.update_ticket" in local["prompt"]
        session.call_tool.assert_not_awaited()
        if decision == "cancel":
            await send(ws, confirmation=local["recording"], approve=False)
            session.call_tool.assert_not_awaited()
        else:
            if decision == "save_error":

                def unavailable(*args):
                    raise OSError("read-only")

                monkeypatch.setattr(settings, "remember_tool", unavailable)
            choice = "ALLOW_ONCE" if decision in {"once", "server_always"} else "ALLOW_TOOL_ALWAYS"
            response = await send(ws, confirmation=local["recording"], approve=True, choice=choice)
            session.call_tool.assert_awaited_once_with("update_ticket", args)
            if decision == "save_error":
                assert "Ticket closed." in response["text"] and "couldn’t save" in response["text"]
            if decision.startswith("server"):
                remote = response["confirmation"]
                assert remote["recording"] != local["recording"]
                assert "Message preview" in remote["detail"]
                assert settings.mcp_servers[0]["permissions"]["update_ticket"] == "confirm"
                if decision == "server_cancel":
                    await send(ws, confirmation=remote["recording"], approve=False)
                    session.call_tool.assert_awaited_once()
                else:
                    scope = "ALLOW_ONCE" if decision == "server_once" else "ALLOW_TOOL_ALWAYS"
                    final = await send(
                        ws, confirmation=remote["recording"], approve=True, choice=scope
                    )
                    assert "Ticket closed." in final["text"]
                    options = session.call_tool.await_args.kwargs
                    assert options["request_state"] == "opaque-value"
                    assert (
                        options["input_responses"]["approval_choice"].content["approval_choice"]
                        == scope
                    )
                    assert session.call_tool.await_count == 2
    saved = Settings(settings.directory).mcp_servers[0]["permissions"]
    assert saved["update_ticket"] == ("allow" if decision == "server_once" else "confirm")
    assert saved["patch_vault_file"] == "confirm"


@pytest.mark.parametrize("spoken", ["Yes.", "Always allow this tool."])
async def test_spoken_scope(tmp_path, monkeypatch, spoken):
    args = {"id": "T1", "status": "closed"}
    script = [tool("tickets__update_ticket", args), reply("Ticket closed.")]
    async with echo(tmp_path, monkeypatch, script) as h:
        session = configure(h.settings, monkeypatch, "tickets", permission="confirm")
        session.call_tool.return_value = result("OK")
        initial = await h.say("Update T1 in tickets to closed")
        assert h.result(initial)["confirmation"] == "requested"
        assert "always allow this tool" in h.speech[-1].lower()
        session.call_tool.assert_not_awaited()
        answer = h.result(await h.say(spoken))
        assert "Ticket closed" in answer["text"]
        session.call_tool.assert_awaited_once_with("update_ticket", args)
        expected = "allow" if spoken.startswith("Always") else "confirm"
        assert Settings(tmp_path).mcp_servers[0]["permissions"]["update_ticket"] == expected
