import json
import shlex
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from openai import AsyncOpenAI

from franki.conversation import Conversations
from franki.mcp_tools import MCPRegistry
from franki.memory import TOPIC_TIMEOUT, MemoryStore
from franki.responses import ResponseClient, ResponseError, ResponseWorker, instructions
from franki.settings import ResponseSettings, Settings
from franki.timing import TurnTiming, current


def response_output(output):
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 0,
        "status": "completed",
        "model": "gpt-6.3-astra",
        "output": output,
    }


def final_message(text):
    return {
        "type": "message",
        "id": "msg_test",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def mock_openai(monkeypatch, handle):
    from franki import responses

    def factory(**kwargs):
        client = AsyncOpenAI(**kwargs)
        client._platform = "Linux"
        return client

    monkeypatch.setattr(
        responses,
        "direct_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(responses, "AsyncOpenAI", factory)


async def test_instructions_describe_only_tools_available_on_this_turn(tmp_path):
    from test_responses import config_body

    settings = Settings(tmp_path)
    settings.save_tool_policy({"computer_enabled": False})
    settings.save_response(config_body(share_memory=False))
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
        prompt = instructions(settings.response, tools)
        assert not any(server == "computer" for server, _, _ in tools.routes.values())
        assert "memory__remember_memory" in prompt
        assert "docs__lookup" in prompt
        assert "memory__search_memory" not in prompt
        assert "memory__read_memory" not in prompt
        assert "computer__" not in prompt
    settings.save_response(config_body(share_memory=True))
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
        prompt = instructions(settings.response, tools)
        assert "memory__read_memory" in prompt and "memory__search_memory" in prompt
        assert "memory__forget_memory" not in prompt  # No live confirmation channel.
    assert "memory__" not in instructions(settings.response)


async def test_no_provider_archives_transcripts_immediately_without_inventing_a_topic(tmp_path):
    from test_responses import transcript

    store = MemoryStore(tmp_path / "memory.sqlite3")
    client = AsyncMock()
    worker = ResponseWorker(
        tmp_path, Settings(tmp_path), client, conversations=Conversations(store)
    )
    try:
        first = transcript(tmp_path, "question.wav", "Which bus goes north?")
        await worker.start()
        await worker.queue.join()
        second = transcript(tmp_path, "another.wav", "How long to boil eggs?")
        worker.enqueue(second)
        await worker.queue.join()
        assert worker.result(first)["status"] == "not_configured"
        client.generate.assert_not_called()
        client.choose_topic.assert_not_called()
        assert not store.active_topics()
        assert len(store.search("")["matches"]) == 2
        (match,) = store.search("north")["matches"]
        assert match["created_at"] == first.stat().st_mtime
        entry = store.read(match["id"], context=2)
        assert entry["content"] == "User: Which bus goes north?"
        assert "before" not in entry and "after" not in entry
        assert len(store.search("")["matches"]) == 2
    finally:
        await worker.close()
        store.close()


async def test_openai_tool_roundtrip_executes_real_mcp_and_preserves_only_final_reply(
    tmp_path, monkeypatch
):
    requests = []

    def handle(req):
        body = json.loads(req.content)
        requests.append(body)
        if len(requests) == 1:
            return httpx.Response(
                200,
                json=response_output(
                    [
                        {
                            "type": "reasoning",
                            "id": "rs_test",
                            "summary": [],
                            "encrypted_content": "opaque-test-state",
                        },
                        {
                            "type": "function_call",
                            "id": "fc_test",
                            "call_id": "call_test",
                            "name": "memory__remember_memory",
                            "status": "completed",
                            "arguments": json.dumps(
                                {"topic": "Preferences", "content": "I prefer green tea."}
                            ),
                        },
                    ]
                ),
            )
        assert body["input"][3]["encrypted_content"] == "opaque-test-state"
        result = body["input"][-1]
        assert result["type"] == "function_call_output"
        assert result["call_id"] == "call_test"
        assert json.loads(result["output"])["result"]["saved"]
        return httpx.Response(
            200, json=response_output([final_message("I'll remember green tea.")])
        )

    mock_openai(monkeypatch, handle)
    history = [{"role": "user", "content": "Tea?"}, {"role": "assistant", "content": "Which kind?"}]
    async with MCPRegistry(tmp_path / "memory.sqlite3").open() as tools:
        answer = await ResponseClient().generate(
            "Remember I prefer green tea.", ResponseSettings(api_key="test"), history, tools
        )
        assert tools.trace == [{"server": "memory", "tool": "remember_memory", "ok": True}]
    assert answer == "I'll remember green tea."
    assert len(requests) == 2
    assert requests[0]["input"] == [
        *history,
        {"role": "user", "content": "Remember I prefer green tea."},
    ]
    names = {tool["name"] for tool in requests[0]["tools"]}
    assert "computer__run_command" not in names
    assert {"tool_search", "memory__search_memory", "memory__remember_memory"} <= names
    assert "docs__lookup" in names
    assert "docs__lookup" in requests[0]["instructions"]
    assert all(request["store"] is False for request in requests)
    assert len(history) == 2  # Tool continuations never mutate saved topic history.
    store = MemoryStore(tmp_path / "memory.sqlite3")
    assert store.search("green tea")["matches"]
    store.close()


async def test_topic_router_receives_metadata_without_other_topics_messages(tmp_path, monkeypatch):
    seen = []

    def handle(req):
        seen.append(json.loads(req.content))
        return httpx.Response(
            200,
            json=response_output(
                [
                    final_message(
                        json.dumps(
                            {"action": "continue", "topic_id": "A", "title": "Office cables"}
                        )
                    )
                ]
            ),
        )

    mock_openai(monkeypatch, handle)
    decision = await ResponseClient().choose_topic(
        "Where did I leave it?",
        ResponseSettings(api_key="test", character_prompt="Custom persona"),
        [
            {
                "id": "office",
                "title": "Office cables",
                "last_active": 100,
                "messages": "must-never-be-sent",
            }
        ],
        {"id": "office"},
    )
    assert decision["topic_id"] == "office"
    body = seen[0]
    assert json.loads(body["input"])["topics"] == [{"id": "A", "title": "Office cables"}]
    assert "must-never-be-sent" not in json.dumps(body)
    assert "Custom persona" not in body["instructions"]
    assert body["text"]["format"]["strict"]
    assert body["store"] is False


async def test_ollama_tool_roundtrip_uses_real_mcp_and_returns_final_only(tmp_path, monkeypatch):
    from franki import responses

    requests = []

    class Result:
        status = 200

        def __init__(self, message):
            self.message = message

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def json(self):
            return {"message": self.message, "done": True, "done_reason": "stop"}

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def post(self, url, **kwargs):
            body = json.loads(json.dumps(kwargs["json"]))
            requests.append(body)
            if len(requests) == 1:
                return Result(
                    {
                        "role": "assistant",
                        "content": "",
                        "thinking": "test-private-field",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "memory__search_memory",
                                    "arguments": {"query": "notebook"},
                                }
                            }
                        ],
                    }
                )
            assert body["messages"][-1]["role"] == "tool"
            matches = json.loads(body["messages"][-1]["content"])["result"]["matches"]
            assert matches and "blue" in matches[0]["excerpt"]
            return Result(
                {
                    "role": "assistant",
                    "content": "Your notebook is blue.",
                    "thinking": "test-private-field",
                }
            )

    store = MemoryStore(tmp_path / "memory.sqlite3")
    store.remember("Notebook", "Your notebook is blue.")
    store.close()
    monkeypatch.setattr(responses, "ClientSession", Session)
    async with MCPRegistry(tmp_path / "memory.sqlite3").open() as tools:
        answer = await ResponseClient().generate(
            "What color is my notebook?",
            ResponseSettings(provider="ollama", model="local"),
            toolbox=tools,
        )
    assert answer == "Your notebook is blue."
    assert len(requests) == 2
    names = {tool["function"]["name"] for tool in requests[0]["tools"]}
    assert "computer__run_command" not in names
    assert {"tool_search", "memory__search_memory", "memory__remember_memory"} <= names
    assert "docs__lookup" in names
    assert "docs__lookup" in requests[0]["messages"][0]["content"]
    assert all(request["think"] is False for request in requests)


async def test_voice_response_worker_topic_context_expiry_and_long_term_tool(tmp_path):
    from test_memory import Clock
    from test_responses import config_body, transcript

    clock = Clock()
    store = MemoryStore(tmp_path / "memory.sqlite3", clock)
    settings = Settings(tmp_path)
    settings.save_response(config_body())

    class Model:
        selected = None

        def __init__(self):
            self.histories = []

        async def choose_topic(self, text, config, candidates, active):
            return {
                "action": "continue" if self.selected else "new",
                "topic_id": self.selected,
                "title": "Tea preferences",
            }

        async def generate(self, text, config, history, toolbox):
            self.histories.append(history)
            if text == "Remember I prefer green tea.":
                result = json.loads(
                    await toolbox.call(
                        "memory__remember_memory",
                        {"topic": "Preferences", "content": "The user prefers green tea."},
                    )
                )
                assert result["ok"]
            else:
                result = json.loads(
                    await toolbox.call("memory__search_memory", {"query": "green tea"})
                )
                assert result["result"]["matches"]
            return "Green tea it is."

    model = Model()
    spoken = []
    worker = ResponseWorker(
        tmp_path,
        settings,
        model,
        lambda path, text: spoken.append(text),
        conversations=Conversations(store),
    )
    first = transcript(tmp_path, "first.wav", "Remember I prefer green tea.")
    await worker.start()
    await worker.queue.join()
    assert worker.result(first)["status"] == "completed"
    model.selected = worker.result(first)["topic"]["id"]
    second = transcript(tmp_path, "second.wav", "Which tea?")
    worker.enqueue(second)
    await worker.queue.join()
    assert len(model.histories[1]) == 2
    assert TurnTiming.read(second)["metadata"]["history_turns"] == 1
    clock.now += TOPIC_TIMEOUT
    model.selected = None
    third = transcript(tmp_path, "third.wav", "What tea do I prefer?")
    worker.enqueue(third)
    await worker.queue.join()
    await worker.close()
    assert model.histories[2] == []
    assert TurnTiming.read(third)["metadata"]["history_turns"] == 0
    assert worker.result(third)["status"] == "completed"
    assert worker.result(third)["topic"]["id"] != worker.result(first)["topic"]["id"]
    assert len(spoken) == 3
    assert worker.result(first)["tools_used"] == [
        {"server": "memory", "tool": "remember_memory", "ok": True}
    ]
    assert "test-private-field" not in worker.sidecar(first).read_text()
    assert len(store.search("")["matches"]) == 4  # Three turns and one durable note.
    store.close()


async def test_revoking_memory_during_lookup_blocks_next_model_request(tmp_path, monkeypatch):
    from test_responses import config_body

    settings = Settings(tmp_path)
    settings.save_response(config_body())
    count = 0

    def handle(request):
        nonlocal count
        count += 1
        assert count == 1
        call = {
            "type": "function_call",
            "name": "memory__search_memory",
            "arguments": json.dumps({"query": "tea"}),
            "id": "fc_1",
            "call_id": "call_1",
            "status": "completed",
        }
        return httpx.Response(200, json=response_output([call]))

    mock_openai(monkeypatch, handle)
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
        original = tools.invoke

        async def revoke(*args):
            output = await original(*args)
            assert output.status == "success"
            settings.save_response(config_body(share_memory=False))
            return output

        monkeypatch.setattr(tools, "invoke", revoke)
        with pytest.raises(ResponseError, match="Privacy settings changed"):
            await ResponseClient().generate("Which tea?", settings.response, toolbox=tools)
    assert count == 1


@pytest.mark.parametrize("provider", ["openai", "ollama"])
@pytest.mark.parametrize(
    ("share_files", "share_commands"),
    [(False, False), (True, False), (False, True)],
)
async def test_automatic_private_result_is_spoken_locally_and_excluded_from_history(
    tmp_path, monkeypatch, provider, share_files, share_commands
):
    from test_responses import config_body

    from franki import responses
    from franki.confirmation import VoiceConfirmations

    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".data"
    settings = Settings(data)
    settings.save_response(
        config_body(provider=provider, share_files=share_files, share_commands=share_commands)
    )
    (tmp_path / "note.txt").write_text("hidden sentence")
    name = "computer__run_command"
    args = {"command": "cat note.txt"}
    requests = []
    if provider == "openai":

        def handle(request):
            requests.append(json.loads(request.content))
            assert len(requests) == 1
            call = {
                "type": "function_call",
                "id": "fc_test",
                "call_id": "call_test",
                "name": name,
                "status": "completed",
                "arguments": json.dumps(args),
            }
            return httpx.Response(200, json=response_output([call]))

        mock_openai(monkeypatch, handle)
    else:

        def respond(url, json, **options):
            requests.append(json)
            assert len(requests) == 1
            result = MagicMock()
            result.__aenter__.return_value.status = 200
            result.__aenter__.return_value.json = AsyncMock(
                return_value={
                    "done": True,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"function": {"name": name, "arguments": args}}],
                    },
                }
            )
            return result

        client = MagicMock()
        client.return_value.__aenter__.return_value.post = respond
        client.return_value.__aenter__.return_value.get = MagicMock()
        monkeypatch.setattr(responses, "ClientSession", client)

    store = MemoryStore(data / "memory.sqlite3")
    model = ResponseClient()
    model.choose_topic = AsyncMock(
        return_value={"action": "new", "topic_id": None, "title": "Reading"}
    )
    worker = ResponseWorker(data, settings, model, conversations=Conversations(store))
    voice = worker.confirmations = VoiceConfirmations(settings)
    voice.begin(object())
    timing = TurnTiming(tmp_path / "question.wav", "capture_end_received")
    voice.captured(timing)
    voice.transcribed(timing, {"status": "completed", "text": "Read the note"})
    token = current.set(timing)
    try:
        result = {}
        answer = await worker.answer("Read the note", settings.response, timing.recording, result)
        assert answer == "hidden sentence" and not voice.public()
        assert len(requests) == 1 and answer not in str(requests)
        assert result["tools_used"] == [{"server": "computer", "tool": "run_command", "ok": True}]
        assert store.search("hidden")["matches"]
        store.sharing_mask = settings.response.sharing_mask
        assert not store.search("hidden")["matches"]
        assert not store.context(result["topic"]["id"], mask=store.sharing_mask)
        assert answer not in str(settings.audit.recent())
    finally:
        current.reset(token)
        store.close()


async def test_retry_updates_archive_once_without_reopening_topic_or_getting_tools(tmp_path):
    from test_memory import Clock
    from test_responses import config_body

    from franki.confirmation import VoiceConfirmations

    clock = Clock()
    clock.now = datetime(2026, 3, 8, 12).timestamp()
    store = MemoryStore(tmp_path / "memory.sqlite3", clock)
    settings = Settings(tmp_path)
    settings.save_response(config_body(share_files=False, share_commands=False))
    client = AsyncMock()
    client.generate.return_value = "Revised answer"
    worker = ResponseWorker(tmp_path, settings, client, conversations=Conversations(store))
    worker.confirmations = VoiceConfirmations(settings)
    path = tmp_path / "repeat.wav"
    try:
        topic = store.select_topic(None, "Earlier")
        store.archive_turn(topic, path.name, "Earlier question", "Original answer")
        saved = store.search("Original")["matches"][0]
        clock.now = datetime(2026, 3, 9, 12).timestamp()
        result = await worker.answer("Earlier question", settings.response, path, {})
        assert result == "Revised answer"
        client.generate.assert_awaited_once_with("Earlier question", settings.response)
        client.choose_topic.assert_not_called()
        (updated,) = store.search("")["matches"]
        assert updated["id"] == saved["id"] and updated["created_at"] == saved["created_at"]
        assert "Revised" in updated["excerpt"]
        assert store.search("", day="yesterday")["matches"] == [updated]
        assert not store.search("", day="today")["matches"]
        assert not store.active_topics()
        client.generate.return_value = "x" * 65537
        with pytest.raises(ResponseError, match="too large"):
            await worker.answer("Earlier question", settings.response, path, {})
        assert store.search("")["matches"] == [updated]
        store.sharing_mask = 0
        assert not store.search("")["matches"]
    finally:
        store.close()


@pytest.mark.parametrize("reply", ["cancel", "Yes. Confirmed."])
async def test_file_followup_uses_selected_conversation_target(tmp_path, monkeypatch, reply):
    """Reproduce the alphabet-table exchange through the real provider and MCP adapters."""
    from test_responses import config_body

    from franki.confirmation import VoiceConfirmations

    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".data"
    settings = Settings(data)
    settings.save_response(config_body())
    target = tmp_path / "Frankie.md"
    original = "| A | 1 |\n| B | 2 |"
    updated = original.replace("A", "🌭").replace("B", "🌭")
    requests = []
    routes = []
    create = "Create a Markdown table of alphabet letters in my home directory."
    edit = "Now replace the letters with hot dog emojis."

    def handle(req):
        body = json.loads(req.content)
        if "text" in body:
            routes.append(json.loads(body["input"]))
            title = "Home directory" if len(routes) == 1 else "Hot dog emojis"
            output = [
                final_message(
                    json.dumps(
                        {
                            "topic_id": routes[-1]["active_topic_id"],
                            "action": "continue" if len(routes) > 1 else "new",
                            "title": title,
                        }
                    )
                )
            ]
        else:
            messages = body["input"]
            requests.append(messages)

            def call(command):
                return [
                    {
                        "type": "function_call",
                        "id": "fc_test",
                        "call_id": f"call_{len(requests)}",
                        "name": "computer__run_command",
                        "arguments": json.dumps({"command": command}),
                        "status": "completed",
                    }
                ]

            match len(requests):
                case 1:
                    output = call(f"printf %s {shlex.quote(original)} > Frankie.md")
                case 2:
                    assert json.loads(messages[-1]["output"])["ok"]
                    output = call("cat -- Frankie.md")
                case 3:
                    assert json.loads(messages[-1]["output"])["result"]["stdout"] == original
                    output = [final_message("I created the alphabet table.")]
                case 4:
                    assert messages[0] == {"role": "user", "content": create}
                    assert messages[-1] == {"role": "user", "content": edit}
                    summary = messages[1]["content"]
                    assert "I created the alphabet table." in summary
                    assert "computer__run_command" in summary and "created" in summary
                    assert original not in summary and "printf" not in summary
                    activity = json.loads(summary.split("historical data): ")[1])
                    (created,) = activity[0]["created"]
                    assert created == str(target)
                    output = call(f"cat -- {shlex.quote(created)}")
                case 5:
                    assert json.loads(messages[-1]["output"])["result"]["stdout"] == original
                    output = call(f"printf %s {shlex.quote(updated)} > {shlex.quote(str(target))}")
                case 6:
                    assert json.loads(messages[-1]["output"])["result"]["modified"] == [str(target)]
                    assert messages[2]["content"] == edit
                    output = call("cat -- Frankie.md")
                case 7:
                    assert json.loads(messages[-1]["output"])["result"]["stdout"] == updated
                    output = [final_message("I replaced the letters and checked the table.")]
                case _:
                    pytest.fail("Unexpected model request")
        return httpx.Response(200, json=response_output(output))

    mock_openai(monkeypatch, handle)
    store = MemoryStore(data / "memory.sqlite3")
    worker = ResponseWorker(data, settings, conversations=Conversations(store))
    voice = worker.confirmations = VoiceConfirmations(settings)
    device = object()

    async def record(text, name):
        voice.begin(device)
        timing = TurnTiming(tmp_path / name, "capture_end_received")
        voice.captured(timing)
        voice.transcribed(timing, {"status": "completed", "text": text})
        token = current.set(timing)
        try:
            result = {}
            answer = await worker.answer(text, settings.response, timing.recording, result)
            return timing, result, answer
        finally:
            current.reset(token)

    try:
        _, first, _ = await record(create, "atom-aaaa0000.wav")
        assert target.read_text() == original
        # Check that context still works after a process reopens SQLite.
        store.close()
        store = MemoryStore(data / "memory.sqlite3")
        worker.conversations = Conversations(store)
        timing, second, _ = await record(edit, "atom-bbbb0000.wav")
        assert first["topic"]["id"] == second["topic"]["id"]
        assert routes[1]["active_topic_id"] == routes[1]["topics"][0]["id"]
        assert str(target) in routes[1]["topics"][0]["recent"][1]["content"]
        assert second["confirmation"] == "requested"
        assert target.read_text() == original
        assert voice.action.tool == "run_command" and voice.action.server == "computer"
        assert str(target) in voice.action.state["targets"]
        diagnostic = timing.data["metadata"]["context"]
        assert diagnostic["recordings"] == ["aaaa0000"]
        assert diagnostic["recent"] == 1 and diagnostic["actions"] == 2
        assert diagnostic["memories"] == []
        assert str(target) not in str(diagnostic) + str(first) + str(second)
        assert str(target) not in str(settings.audit.recent())
        voice.playback(timing, voice.action.prompt, True)
        await record(reply, "atom-cccc0000.wav")
        approved = reply != "cancel"
        assert target.read_text() == (updated if approved else original)
        restored = store.history(first["topic"]["id"], None, mask=3)
        history = str(restored.messages)
        assert ("modified" in history) == approved
        assert "computer__run_command" in history
        assert "printf" not in history and "🌭" not in history
        assert not store.history(first["topic"]["id"], None, mask=0).messages
        assert len(requests) == (7 if approved else 5) and len(routes) == 2
    finally:
        voice.reset()
        store.close()


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_automatic_recall_reaches_only_current_user_input_and_respects_revocation(
    tmp_path, monkeypatch, provider
):
    from test_responses import config_body

    from franki import responses

    settings = Settings(tmp_path)
    settings.save_tool_policy({"computer_enabled": False})
    settings.save_response(
        config_body(provider=provider, model="local" if provider == "ollama" else "gpt-6-luna")
    )
    store = MemoryStore(tmp_path / "memory.sqlite3")
    saved = store.remember("Plants", "Juniper grows on the balcony.")
    topic = store.select_topic(None, "Herbs")
    store.archive_turn(topic, "atom-0123abcd.wav", "Basil", "Use the sunny shelf.")
    calls = []
    if provider == "openai":

        def receive(req):
            body = json.loads(req.content)
            calls.append((body["instructions"], body["input"]))
            return httpx.Response(200, json=response_output([final_message("Done.")]))

        mock_openai(monkeypatch, receive)
    else:

        def post(url, json, **kwargs):
            messages = json["messages"]
            calls.append((messages[0]["content"], messages[1:]))
            response = MagicMock()
            response.__aenter__.return_value.status = 200
            response.__aenter__.return_value.json = AsyncMock(
                return_value={"done": True, "message": {"role": "assistant", "content": "Done."}}
            )
            return response

        session = MagicMock()
        client = session.return_value.__aenter__.return_value
        client.post = post
        client.get = MagicMock()
        client.get.return_value.__aenter__.return_value.status = 200
        client.get.return_value.__aenter__.return_value.json = AsyncMock(
            return_value={
                "models": [
                    {"name": "other", "context_length": 2048},
                    {"name": "local:latest", "context_length": 16384},
                ]
            }
        )
        monkeypatch.setattr(responses, "ClientSession", session)

    agent = ResponseClient()
    agent.choose_topic = AsyncMock(
        return_value={"action": "continue", "topic_id": topic["id"], "title": "Plants"}
    )
    worker = ResponseWorker(tmp_path, settings, agent, conversations=Conversations(store))
    text = "Where is Juniper?"
    turn = TurnTiming(tmp_path / "atom-abcd1234.wav", "capture_end_received")
    token = current.set(turn)
    try:
        await worker.answer(text, settings.response, turn.recording, {})
        instructions, messages = calls[0]
        assert "balcony" not in instructions and "balcony" in messages[-1]["content"]
        assert messages[-1]["role"] == "user" and messages[-1]["content"].endswith(text)
        assert messages[1]["content"] == "Use the sunny shelf."
        assert "balcony" not in str(turn.data)
        selected = turn.data["metadata"]["context"]
        assert selected["recordings"] == ["0123abcd"] and selected["memories"] == [saved["id"][:8]]
        if provider == "ollama":
            assert 0 < selected["budget"] < 16384
            client.get.assert_called_once_with(
                "http://127.0.0.1:11434/api/ps", allow_redirects=False
            )
        settings.save_response(config_body(provider=provider, share_memory=False))
        await worker.answer(text, settings.response, tmp_path / "new.wav", {})
        assert calls[1][1] == [{"role": "user", "content": text}]
        assert turn.data["metadata"]["context"]["route"] == "disabled"
        agent.choose_topic.assert_awaited_once()
    finally:
        current.reset(token)
        store.close()
