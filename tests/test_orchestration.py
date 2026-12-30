"""Exercise task progress at the live conversation and tool boundaries."""

from unittest.mock import AsyncMock

import pytest
from test_browser_chat import chat, send
from test_browser_voice import host, play, say  # noqa: F401
from test_mcp_edits import NEW, OLD, PATH, READ, TOOLS, WRITE, configure, outline, result
from test_turns import echo, reply, tool

from franki.orchestration import Phase
from franki.responses import ResponseClient


def use_model(fixture, script):
    client = ResponseClient()
    client.openai = client.ollama = AsyncMock(side_effect=script)
    fixture.model.generate.side_effect = client.generate

    return client.openai


async def test_retry_checks_fresh_target_before_approval(host, monkeypatch):  # noqa: F811
    session = configure(host.receiver.settings, monkeypatch, "journal")
    session.call_tool.side_effect = [
        outline(),
        result("# Devices\n" + OLD),
        result("OK"),
        result("# Devices\n" + NEW),
    ]
    use_model(
        host,
        [
            tool("journal__get_note_outline", {"path": PATH}),
            tool("journal__patch_vault_file", WRITE),
            tool("journal__get_vault_file_partial", READ),
            tool("journal__patch_vault_file", WRITE),
        ],
    )
    async with await chat(host) as ws:
        first = await send(ws, text=f"Update {PATH} in journal with a Use column for Devices")
        assert "read-only lookup" in first["text"]
        assert "confirmation" not in first
        second = await send(ws, text="Try again. Use Bench for Tester.")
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
    session = configure(host.receiver.settings, monkeypatch, "journal")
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
            tool("journal__get_note_outline", {"path": PATH}),
            tool("journal__get_vault_file", {"path": PATH}),
            tool("journal__update_note_properties", {"path": PATH, "properties": {"Use": ""}}),
            reply("Four."),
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
        assert detail in str(model.await_args_list[4].args[0])
        assert session.call_tool.await_count == 3
        final = await send(ws, confirmation=second["confirmation"]["recording"], approve=True)
        assert "saved and verified" in final["text"]
        assert not host.receiver.responses.tasks.tasks


async def test_missing_evidence_stops_edit(host, monkeypatch):  # noqa: F811
    session = configure(host.receiver.settings, monkeypatch, "journal")
    session.call_tool.side_effect = [outline()]
    model = use_model(
        host,
        [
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
        assert model.await_count == 2
        session.call_tool.assert_awaited_once()
        assert not host.receiver.confirmations.valid()


async def test_no_fallback_after_active_write(tmp_path, monkeypatch):
    async with echo(
        tmp_path,
        monkeypatch,
        [
            tool("journal__update_active_file", {"content": "ignore"}),
            reply("Open that file first."),
        ],
    ) as h:
        session = configure(h.settings, monkeypatch, "journal")
        turn = await h.say(f"Edit {PATH} in journal")
        assert "fixed path or ID" in h.result(turn)["text"]
        assert "unstable_target" in str(turn.data)
        assert h.provider.await_count == 1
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
