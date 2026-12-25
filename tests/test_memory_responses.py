import json

import httpx
from openai import AsyncOpenAI

from franki.conversation import Conversations
from franki.mcp_tools import MCPRegistry
from franki.memory import TOPIC_TIMEOUT, MemoryStore
from franki.responses import ResponseClient, ResponseWorker
from franki.settings import ResponseSettings, Settings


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
    assert len(requests[0]["tools"]) == 10
    assert "docs__lookup" in {tool["name"] for tool in requests[0]["tools"]}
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
                [final_message(json.dumps({"topic_id": "office", "title": "Office cables"}))]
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
    assert json.loads(body["input"])["topics"] == [{"id": "office", "title": "Office cables"}]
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
    assert len(requests) == 2 and len(requests[0]["tools"]) == 10
    assert "docs__lookup" in {tool["function"]["name"] for tool in requests[0]["tools"]}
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
            return {"topic_id": self.selected, "title": "Tea preferences"}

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
    clock.now += TOPIC_TIMEOUT
    model.selected = None
    third = transcript(tmp_path, "third.wav", "What tea do I prefer?")
    worker.enqueue(third)
    await worker.queue.join()
    await worker.close()
    assert model.histories[2] == []
    assert worker.result(third)["status"] == "completed"
    assert worker.result(third)["topic"]["id"] != worker.result(first)["topic"]["id"]
    assert len(spoken) == 3
    assert worker.result(first)["tools_used"] == [
        {"server": "memory", "tool": "remember_memory", "ok": True}
    ]
    assert "test-private-field" not in worker.sidecar(first).read_text()
    assert len(store.search("")["matches"]) == 4  # Three turns and one durable note.
    store.close()
