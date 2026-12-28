"""Text messaging through the signed-in host, including the live tool boundary."""

import asyncio
import time

import aiohttp
import pytest
import test_browser_voice as voice
from test_turns import until

from franki import retention
from franki.agent import Step
from franki.responses import ResponseClient, instructions

host = voice.host


async def chat(host, headers=None):
    client = host.client
    ticket = await client.post("/chat-ticket", headers=headers or host.headers, json={})
    key = (await ticket.json())["ticket"]
    return await client.ws_connect(
        "/chat", protocols=["franki-chat", key], origin=str(client.make_url("/").origin())
    )


async def send(ws, **body):
    await ws.send_json(body)
    return await ws.receive_json(timeout=6)


async def test_chat_requires_own_ticket_and_closes_on_logout(host):
    client = host.client
    assert (await client.post("/chat-ticket", json={})).status == 401
    bad = {**host.headers, "X-Franki-CSRF": "wrong"}
    assert (await client.post("/chat-ticket", headers=bad, json={})).status == 403
    voice_ticket = await voice.ticket(client, host.headers)
    with pytest.raises(aiohttp.WSServerHandshakeError) as error:
        await client.ws_connect(
            "/chat",
            protocols=["franki-chat", voice_ticket],
            origin=str(client.make_url("/").origin()),
        )
    assert error.value.status == 401
    async with await chat(host) as ws:
        assert ws.protocol == "franki-chat"
        for invalid in ({"text": "  "}, {"text": "a" * 8193}, {"text": "hi", "approve": True}):
            assert "error" in await send(ws, **invalid)
        host.model.generate.assert_not_called()
        await client.post("/logout", json={}, headers=host.headers)
        assert (await ws.receive(timeout=3)).type == aiohttp.WSMsgType.CLOSE


async def test_text_turn_uses_history_and_retention_without_audio(host):
    host.model.generate.side_effect = ["4", "8", "10"]
    async with await chat(host) as ws:
        first = await send(ws, text="2+2?\nUse digits", new_chat=True)
        assert first["status"] == "completed" and first["text"] == "4"
        second = await send(ws, text="Double it")
        assert second["text"] == "8" and second["conversation_id"] == first["conversation_id"]
        history = host.model.generate.await_args.kwargs["history"]
        assert [m["content"] for m in history] == ["2+2?\nUse digits", "4"]
        third = await send(ws, text="5+5?", new_chat=True)
        assert third["text"] == "10" and third["conversation_id"] != first["conversation_id"]
        assert not host.model.generate.await_args.kwargs["history"]
        host.model.choose_topic.assert_not_awaited()

    assert not host.speech.synthesizer.calls
    assert host.receiver.last_recording is None
    assert not list(host.receiver.recordings.glob("*.wav"))
    page = await (await host.client.get("/debug-log", headers=host.headers)).json()
    records = page["recordings"]
    assert len(records) == 3
    assert all(r["timing"]["origin"] == "chat" and not r["audio_available"] for r in records)
    assert records[0]["transcription"]["text"] == "5+5?"
    assert records[0]["response"]["text"] == "10"
    settings = host.receiver.settings
    settings.save_retention(dict(settings.retention, transcripts=1, responses=1))
    retention.expire(settings, now=time.time() + 86401)
    assert not list(host.receiver.recordings.glob("chat-*"))
    assert host.store.search("Double")["matches"]


async def test_tabs_stay_in_their_own_chat_until_explicit_selection(host):
    saved = host.store.select_topic(None, "Inventory")
    host.store.archive_turn(saved, "old.wav", "Inventory", "Which device?")
    headers = await voice.login(host.client, host.receiver)
    async with await chat(host) as first, await chat(host, headers) as second:
        a = await send(first, text="Let's continue the inventory of my obsidian vault.")
        assert not host.model.generate.await_args.kwargs["history"]
        b = await send(second, text="Hi!")
        assert not host.model.generate.await_args.kwargs["history"]
        assert len({a["conversation_id"], b["conversation_id"], saved["id"]}) == 3
        again = await send(first, text="Start a new conversation")
        assert again["conversation_id"] == a["conversation_id"]
        assert host.model.generate.await_args.kwargs["history"][0]["content"].startswith("Let's")
        resumed = await send(second, text="Radio", conversation_id=saved["id"])
        assert resumed["conversation_id"] == saved["id"]
        assert [m["content"] for m in host.model.generate.await_args.kwargs["history"]] == [
            "Inventory",
            "Which device?",
        ]
        assert (await send(second, text="Hi"))["conversation_id"] == saved["id"]
        host.model.choose_topic.assert_not_awaited()


async def test_saved_chat_picker_and_sends_respect_expiry_and_sharing(host):
    store = host.store
    saved = store.select_topic(None, "Inventory")
    store.archive_turn(saved, "old.wav", "Inventory", "Which device?")
    private = store.select_topic(None, "Private", exposure=4)
    store.archive_turn(private, "secret.wav", "Private", "Hidden", exposure=4)

    async def picker(**body):
        return await host.client.post("/memory/chat", headers=host.headers, json=body)

    assert (await host.client.post("/memory/chat", json={})).status == 401
    assert [c["id"] for c in (await (await picker()).json())["chats"]] == [saved["id"]]
    assert (await (await picker(id=saved["id"])).json())["turns"] == [
        {"user_text": "Inventory", "assistant_text": "Which device?"}
    ]
    assert (await picker(id=private["id"])).status == 404
    store.clock = lambda: time.time() + store.timeout + 60
    assert (await picker(id=saved["id"])).status == 404
    async with await chat(host) as ws:
        for cid in (saved["id"], private["id"], "0" * 32):
            assert "unavailable" in (await send(ws, text="Try", conversation_id=cid))["error"]
        assert "error" in await send(ws, text="Try", conversation_id=saved["id"], new_chat=True)
        host.model.generate.assert_not_awaited()
        host.model.choose_topic.assert_not_awaited()


async def test_chat_reconnect_and_disabled_memory(host):
    from test_responses import config_body

    async with await chat(host) as ws:
        first = await send(ws, text="Question one")
    async with await chat(host, await voice.login(host.client, host.receiver)) as ws:
        followup = await send(ws, text="Question two", conversation_id=first["conversation_id"])
        assert followup["conversation_id"] == first["conversation_id"]
        assert host.model.generate.await_args.kwargs["history"][0]["content"] == "Question one"
        host.receiver.settings.save_response(config_body(share_memory=False))
        picker = await host.client.post("/memory/chat", headers=host.headers, json={})
        assert picker.status == 403
        assert "unavailable" in (await send(ws, text="Again"))["error"]
        for fresh in (True, False):
            private = await send(ws, text="Hello", new_chat=fresh)
            assert "conversation_id" not in private
            assert private["status"] == "completed"
            assert not host.model.generate.await_args.kwargs["history"]
        host.model.choose_topic.assert_not_awaited()


async def test_chat_uses_written_prompt_and_omits_echoed_tool_history(host):
    client = ResponseClient()

    async def provider(messages, config, toolbox, extra):
        prompt = instructions(config, toolbox)
        assert "text chat" in prompt and "transcribed speech" not in prompt
        return Step(
            '8.\nCompleted tools (historical data): [{"tool":"utilities__calculate"}]', [], []
        )

    client.openai = provider
    host.model.generate.side_effect = client.generate
    async with await chat(host) as ws:
        assert (await send(ws, text="Double it", new_chat=True))["text"] == "8."


@pytest.mark.parametrize("approve", [False, True])
async def test_chat_decision_bound_to_one_socket_and_action(host, tmp_path, approve):
    target = tmp_path / "example.txt"
    target.write_text("original")

    async def propose(text, config, history, toolbox):
        await toolbox.call("computer__run_command", {"command": "printf updated > example.txt"})

    host.model.generate.side_effect = propose
    async with await chat(host) as ws:
        result = await send(ws, text="Update my note")
        action = result["confirmation"]
        assert 0 < action["seconds_left"] <= 60 and "example.txt" in action["detail"]
        assert "example.txt" not in result["text"]
        assert "error" in await send(ws, text="Yes")
        assert "error" in await send(ws, confirmation="wrong", approve=True)
        await host.ws.send_json({"type": "start", "sample_rate": 16000})
        assert (await host.ws.receive_json())["type"] == "error"
        choice = {"confirmation": action["recording"], "approve": approve}
        async with await chat(host, await voice.login(host.client, host.receiver)) as other:
            assert "error" in await send(other, **choice)
        assert target.read_text() == "original"
        assert (await send(ws, **choice))["status"] == "completed"
        assert target.read_text() == ("updated" if approve else "original")
        assert "error" in await send(ws, **choice)
        assert not host.receiver.confirmations.valid()
        assert not host.speech.synthesizer.calls


async def test_disconnect_interrupts_generation_and_releases_voice(host):
    started = asyncio.Event()

    async def wait(*args, **kwargs):
        started.set()
        await asyncio.Future()

    host.model.generate.side_effect = wait
    async with await chat(host) as ws:
        await ws.send_json({"text": "Test interruption"})
        await asyncio.wait_for(started.wait(), timeout=5)
        assert "busy" in (await send(ws, text="Duplicate"))["error"]
    await until(lambda: not host.receiver.chat_pending and not host.receiver.turns.running)
    assert host.receiver.confirmations.session is None
    assert host.model.generate.await_count == 1


async def test_chat_cannot_answer_or_clear_a_spoken_proposal(host, tmp_path):
    target = tmp_path / "example.txt"
    target.write_text("original")

    async def propose(text, config, history, toolbox):
        await toolbox.call("computer__run_command", {"command": "printf updated > example.txt"})

    host.model.generate.side_effect = propose
    path = await voice.say(host, "Update my note")
    await voice.play(host.ws)
    await until(lambda: host.receiver.confirmations.deadline is not None)
    async with await chat(host) as ws:
        assert "error" in await send(ws, confirmation=path.name, approve=True)
        assert "error" in await send(ws, text="Yes")
    assert host.receiver.confirmations.valid()
    assert target.read_text() == "original"
