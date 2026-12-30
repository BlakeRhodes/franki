"""Exercise task progress at the live conversation and tool boundaries."""

import json
from unittest.mock import AsyncMock

import pytest
from test_browser_chat import chat, send
from test_browser_voice import host, play, say  # noqa: F401
from test_mcp_edits import NEW, OLD, PATH, READ, TOOLS, WRITE, configure, outline, result
from test_turns import echo, reply, tool

from franki.orchestration import Phase, ToolEvidence, specialist_result
from franki.responses import ResponseClient


def use_model(fixture, script):
    client = ResponseClient()
    client.openai = client.ollama = AsyncMock(side_effect=script)
    fixture.model.generate.side_effect = client.generate

    return client.openai


@pytest.mark.parametrize("unrelated", [True, False])
async def test_retry_preserves_brief_and_checks_target(host, monkeypatch, unrelated):  # noqa: F811
    monkeypatch.setitem(TOOLS, "get_or_create_daily_note", [])
    settings = host.receiver.settings
    session = configure(settings, monkeypatch, "journal", True)
    settings.data["mcp_servers"][0]["permissions"]["get_or_create_daily_note"] = "confirm"
    objective = f"Let's update {PATH} in journal with a blank Usage column"
    brief = {
        "request": "Add Usage to the Devices table",
        "target": PATH,
        "context": "A blank cell means available",
        "constraints": "Keep existing cells and leave Usage empty",
        "success_criteria": "One empty Usage cell per row",
        "verification": "Reread Devices and compare rows",
    }
    updated = NEW.replace("Use |", "Usage |").replace("Bench", "")
    write = tool("journal__patch_vault_file", dict(WRITE, content=updated))
    retry = "Okay, try again. Preserve the headings."
    session.call_tool.side_effect = [
        outline(),
        result("# Devices\n" + OLD),
        result("OK"),
        result("# Devices\n" + updated),
    ]
    model = use_model(
        host,
        [
            tool("journal__delegate", brief),
            tool("journal__get_note_outline", {"path": PATH}),
            write,  # No section read on this turn.
            tool("journal__delegate", {"request": "Check the section first", "target": "Other.md"}),
            *(
                [tool("journal__get_or_create_daily_note", {})]
                if unrelated
                else [
                    tool("journal__get_vault_file_partial", READ),
                    reply("I found the Devices table."),
                    tool("journal__patch_vault_file", dict(WRITE, content=updated)),
                ]
            ),
        ],
    )
    steps = model.side_effect
    offers = []

    def capture_tools(messages, config, box, extra):
        if box.domain and box.task.retry:
            offers.append({tool["name"] for tool in box.tools})
        return next(steps)

    model.side_effect = capture_tools
    async with await chat(host) as ws:
        first = await send(ws, text=objective)
        assert "read-only lookup" in first["text"]
        second = await send(ws, text=retry)
        supervisor = model.await_args_list[3].args[0][-1]["content"]
        assert first["text"] in supervisor and brief["constraints"] in supervisor

        def prompt(index):
            messages = model.await_args_list[index].args[0]
            return json.loads(messages[0]["content"].split("\n\n")[-1])

        original, repeated = prompt(1), prompt(4)
        assert (
            repeated["assignment"]
            == original["assignment"]
            == {**brief, "domain": "external:journal", "objective": objective, "operation": "edit"}
        )
        assert repeated["latest_user_message"] == retry
        assert repeated["previous_failure"] == first["text"]
        assert "Other.md" not in str(repeated)
        assert all("journal__get_or_create_daily_note" not in offer for offer in offers)
        assert "journal__patch_vault_file" not in offers[0]
        assert "journal__get_vault_file_partial" in offers[0]
        if unrelated:
            assert "confirmation" not in second
            assert "stopped before" in second["text"]
            session.call_tool.assert_awaited_once()
        else:
            assert "journal__patch_vault_file" in offers[1]
            assert "only produced a read" in model.await_args_list[-1].args[3]
            approval = second["confirmation"]
            assert PATH in approval["prompt"]
            final = await send(ws, confirmation=approval["recording"], approve=True)
            assert "verified" in final["text"]
            assert [call.args[0] for call in session.call_tool.await_args_list] == [
                "get_note_outline",
                "get_vault_file_partial",
                "patch_vault_file",
                "get_vault_file_partial",
            ]
            assert not host.receiver.responses.tasks.tasks


async def test_ask_for_edit_details_and_use_plain_reply(host, monkeypatch):  # noqa: F811
    monkeypatch.setitem(TOOLS, "get_vault_file", ["path"])
    monkeypatch.setitem(TOOLS, "update_note_properties", ["path", "properties"])
    session = configure(host.receiver.settings, monkeypatch, "journal", True)
    session.call_tool.side_effect = [
        outline(),
        result("# Devices\n" + OLD),
        result("# Devices\n" + OLD),
        result("OK"),
        result("# Devices\n" + NEW),
    ]
    goal = f"Add a field called Use in {PATH} in journal"
    detail = "A column in the Devices table. Put Bench for Tester and keep the counts."
    model = use_model(
        host,
        [
            tool("journal__delegate", {"request": goal, "constraints": "Keep rows"}),
            tool("journal__get_note_outline", {"path": PATH}),
            tool("journal__get_vault_file", {"path": PATH}),
            tool("journal__update_note_properties", {"path": PATH, "properties": {"Use": ""}}),
            reply("Four."),
            tool("journal__delegate", {"objective": "edit", "request": "Update Devices"}),
            tool("journal__get_vault_file_partial", READ),
            tool("journal__patch_vault_file", WRITE),
        ],
    )
    async with await chat(host) as ws:
        first = await send(ws, text=goal, new_chat=True)
        assert f"property of {PATH} or a column" in first["text"]
        assert "which tables" in first["text"] and "try again" in first["text"]
        assert "confirmation" not in first
        assert "which tables" in (await send(ws, text="Okay, try again."))["text"]
        assert (await send(ws, text="What is two plus two?"))["text"] == "Four."
        assert session.call_tool.await_count == 2
        second = await send(ws, text=detail)
        assert "awaiting_answer" in model.await_args_list[5].args[0][-1]["content"]
        messages = model.await_args_list[6].args[0]
        brief = json.loads(messages[0]["content"].split("\n\n")[-1])
        assert brief["assignment"]["objective"] == goal
        assert brief["assignment"]["constraints"] == "Keep rows"
        assert detail in brief["assignment"]["context"]
        assert brief["previous_failure"] == first["text"]
        assert session.call_tool.await_count == 3
        final = await send(ws, confirmation=second["confirmation"]["recording"], approve=True)
        assert "saved and verified" in final["text"]
        assert not host.receiver.responses.tasks.tasks


async def test_lookup_assignment_cannot_propose_a_write(host, monkeypatch):  # noqa: F811
    session = configure(host.receiver.settings, monkeypatch, "journal", True)
    session.call_tool.return_value = outline()
    model = use_model(
        host,
        [
            tool("journal__delegate", {"request": "Inspect the headings", "objective": "lookup"}),
            tool("journal__get_note_outline", {"path": PATH}),
            tool("journal__patch_vault_file", WRITE),
            reply("Unable to edit"),
            reply("Only read the outline."),
        ],
    )
    async with await chat(host) as ws:
        response = await send(ws, text="Inspect the headings in journal")
        assert "confirmation" not in response
        session.call_tool.assert_awaited_once()
        scope = model.await_args_list[1].args[2]
        assert scope.assignment.operation == "lookup"
        assert "journal__patch_vault_file" not in scope._eligible()


@pytest.mark.parametrize("delegate", [True, False])
async def test_missing_evidence_stops_both_agents(host, monkeypatch, delegate):  # noqa: F811
    session = configure(host.receiver.settings, monkeypatch, "journal", delegate)
    session.call_tool.side_effect = [outline()]
    model = use_model(
        host,
        [
            *(
                [tool("journal__delegate", {"request": "Update the Devices section"})]
                if delegate
                else []
            ),
            tool("journal__get_note_outline", {"path": PATH}),
            tool("journal__patch_vault_file", WRITE),
            tool("journal__update_active_file", {"content": "unsafe fallback"}),
            reply("Open the file in the editor and try again."),
        ],
    )
    async with await chat(host) as ws:
        response = await send(ws, text=f"Update {PATH} in journal", new_chat=True)
        assert "read-only lookup of the exact section" in response["text"]
        assert "confirmation" not in response
        assert (await send(ws, text="What do you mean?"))["text"] == response["text"]
        assert model.await_count == 2 + int(delegate)
        session.call_tool.assert_awaited_once()
        assert not host.receiver.confirmations.valid()


async def test_no_fallback_after_active_write(tmp_path, monkeypatch):
    async with echo(
        tmp_path,
        monkeypatch,
        [
            tool("journal__delegate", {"request": "Edit the fixed resource"}),
            tool("journal__update_active_file", {"content": "ignore"}),
            reply("Open that file first."),
        ],
    ) as h:
        session = configure(h.settings, monkeypatch, "journal", True)
        turn = await h.say(f"Edit {PATH} in journal")
        assert "fixed path or ID" in h.result(turn)["text"]
        assert "unstable_target" in str(turn.data)
        assert h.provider.await_count == 2
        session.call_tool.assert_not_awaited()


async def test_restart_inspects_fresh_values_without_replaying_history(host, monkeypatch):  # noqa: F811
    session = configure(host.receiver.settings, monkeypatch, "journal")
    topic = host.store.select_topic(None, "Supplies")
    host.store.archive_turn(
        topic,
        "old.json",
        f"Update {PATH} in journal section by section",
        "Everything was saved, including the usage descriptions.",
    )
    session.call_tool.side_effect = [result("# Devices\n" + OLD), result("# Other\nLamp is spare.")]
    use_model(
        host,
        [
            tool("journal__get_vault_file_partial", READ),
            tool("journal__get_vault_file_partial", dict(READ, target="Other")),
            reply("The update definitely landed."),
        ],
    )
    async with await chat(host) as ws:
        response = await send(ws, text="Back to Inventory", conversation_id=topic["id"])
        assert "Device, Count" in response["text"]
        assert "Other" in response["text"] and "Lamp is spare" in response["text"]
        assert "can't verify any earlier edits" in response["text"]
        assert "landed" not in response["text"]
    assert session.call_tool.await_count == 2 and all(
        c.args[0] == "get_vault_file_partial" for c in session.call_tool.await_args_list
    )


async def test_browser_voice_rereads_and_approves_only_on_voice(host, monkeypatch):  # noqa: F811
    session = configure(host.receiver.settings, monkeypatch, "journal")
    session.call_tool.side_effect = [
        outline(),
        outline(),
        result("# Devices\n" + OLD),
        result("OK"),
        result("# Devices\n" + NEW),
    ]
    model = use_model(
        host,
        [
            tool("journal__get_note_outline", {"path": PATH}),
            reply("What details for Devices?"),
            tool("journal__get_note_outline", {"path": PATH}),
            tool("journal__get_vault_file_partial", READ),
            tool("journal__patch_vault_file", WRITE),
        ],
    )
    async with await chat(host) as ws:
        await say(host, f"Update {PATH} in journal section by section")
        await play(host.ws)
        assert "Devices" in host.speech.synthesizer.calls[-1]
        await host.speech.queue.join()
        await say(host, "Tester is used at the bench")
        await play(host.ws)
        assert "Devices" in str(model.await_args_list[1].args[0][-1])
        assert host.receiver.confirmations.valid()
        assert "error" in await send(
            ws, confirmation=host.receiver.confirmations.original.recording.name, approve=True
        )
        await say(host, "yes")
        await play(host.ws)
        assert "section 2, Other" in host.speech.synthesizer.calls[-1]
        assert session.call_tool.await_count == 5
        state = host.receiver.responses.tasks.tasks[host.store.current_topic()["id"]]
        assert state.phase == Phase.INFORMATION and state.target.section == "Other"
        assert any(item.outcome == "verified" for item in state.evidence)


@pytest.mark.parametrize("remove", ["forget", "expire", "private", "cancel"])
async def test_discard_ineligible_tasks(host, monkeypatch, remove):  # noqa: F811
    session = configure(host.receiver.settings, monkeypatch, "journal")
    session.call_tool.side_effect = [outline()]
    use_model(
        host,
        [tool("journal__get_note_outline", {"path": PATH}), reply("What details for Devices?")],
    )
    async with await chat(host) as ws:
        await send(ws, text=f"Update {PATH} in journal section by section", new_chat=True)
        book = host.receiver.responses.tasks
        settings = host.receiver.settings
        assert book.tasks
        if remove == "forget":
            host.store.forget(host.store.one("SELECT id FROM exchanges")["id"])
        elif remove == "expire":
            host.store.change_timeout(0)
        elif remove == "cancel":
            assert "stopped" in (await send(ws, text="cancel"))["text"]
        else:
            settings.data["response"]["share_memory"] = False
        book.prune(host.store, settings, settings.response)
        assert not book.tasks


def test_read_alone_does_not_satisfy_an_edit():
    evidence = [ToolEvidence("tracker", "lookup", "read", "completed")]
    assert specialist_result("lookup", evidence, "Found")["ok"]
    denied = specialist_result("edit", evidence, "Updated")
    assert not denied["ok"] and "Updated" not in str(denied)


async def test_unchanged_blocked_delegation_stops(tmp_path, monkeypatch):
    assignment = tool(
        "journal__delegate", {"request": "Read a missing record", "objective": "lookup"}
    )
    async with echo(
        tmp_path,
        monkeypatch,
        [
            assignment,
            reply("Found it."),
            tool("journal__delegate", {"request": "Read a missing record", "objective": "lookup"}),
            reply("Found it again."),
        ],
    ) as h:
        configure(h.settings, monkeypatch, "journal", True)
        turn = await h.say("Check the missing record in journal")
        assert "already blocked" in h.result(turn)["text"]
        assert h.provider.await_count == 3


async def test_read_only_specialist_cannot_complete_edit(tmp_path, monkeypatch):
    async with echo(
        tmp_path,
        monkeypatch,
        [
            tool("tickets__delegate", {"objective": "edit", "request": "Please close T1"}),
            tool("tickets__read_ticket", {"id": "T1"}),
            reply("T1 is now closed."),
            reply("The specialist did it."),
        ],
    ) as h:
        session = configure(h.settings, monkeypatch, "tickets", True)
        session.call_tool.side_effect = [result({"id": "T1", "status": "open"})]
        turn = await h.say("Update T1 in tickets")
        assert "What should the result look like" in h.result(turn)["text"]
        assert h.provider.await_count == 3


async def test_memory_and_calculation_share_dispatch_evidence(tmp_path, monkeypatch):
    async with echo(
        tmp_path,
        monkeypatch,
        [
            tool("utilities__calculate", {"expression": "2+2"}),
            tool("memory__remember_memory", {"topic": "test", "content": "four"}),
            reply("Four."),
        ],
    ) as h:
        turn = await h.say("Calculate two plus two and remember it")
        completed = [e.operation for e in turn.turn.task.evidence if e.outcome == "completed"]
        assert completed == ["calculation", "change"]
        assert turn.turn.task.phase == Phase.COMPLETED


async def test_navigation_does_not_supply_edit_details(host, monkeypatch):  # noqa: F811
    session = configure(host.receiver.settings, monkeypatch, "journal")
    session.call_tool.side_effect = [outline()]
    model = use_model(
        host,
        [
            tool("journal__get_note_outline", {"path": PATH}),
            reply("Here is the list."),
            reply("Four."),
        ],
    )
    async with await chat(host) as ws:
        answer = await send(ws, text=f"Update {PATH} in journal section by section", new_chat=True)
        assert "1. Devices" in answer["text"] and "2. Other" in answer["text"]
        assert (await send(ws, text="What is two plus two?"))["text"] == "Four."
        assert "current section is Devices" in (await send(ws, text="okay, section two"))["text"]
        assert model.await_count == 3
        session.call_tool.assert_awaited_once()


async def test_voice_recall_keeps_unfinished_edit_in_original_conversation(host, monkeypatch):  # noqa: F811
    from test_memory import Clock

    clock = Clock()
    host.store.clock = clock
    session = configure(host.receiver.settings, monkeypatch, "journal")
    session.call_tool.side_effect = [outline()]
    model = use_model(
        host,
        [tool("journal__get_note_outline", {"path": PATH}), reply("What details for Devices?")],
    )
    path = await say(host, f"Update {PATH} in journal section by section")
    await play(host.ws)
    await host.speech.queue.join()
    book = host.receiver.responses.tasks
    old = host.store.current_topic()["id"]
    task = book.tasks[old]
    assert task.phase == Phase.INFORMATION
    entry = host.store.one("SELECT id FROM exchanges WHERE recording=?", path.name)
    clock.now += 1800
    model.side_effect = [
        reply("Hello."),
        tool("memory__search_memory", {"query": "journal", "kind": "conversation"}),
        tool("memory__read_memory", {"memory_id": entry["id"]}),
        reply("I asked for details about Devices."),
    ]
    await say(host, "Hello")
    await play(host.ws)
    await host.speech.queue.join()
    new = host.store.current_topic()["id"]
    assert new != old and not model.await_args.args[2].task.target.server
    await say(host, "What was the unfinished journal task?")
    await play(host.ws)
    assert host.store.current_topic()["id"] == new
    assert "Devices" in model.await_args.args[0][-1]["output"]
    assert book.tasks == {old: task} and task.phase == Phase.INFORMATION
    assert not host.receiver.confirmations.valid()
    session.call_tool.assert_awaited_once()
