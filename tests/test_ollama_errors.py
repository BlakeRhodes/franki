import asyncio
import json

import pytest
from test_responses import config_body, transcript

from franki.conversation import Conversations
from franki.memory import MemoryStore
from franki.responses import ResponseWorker
from franki.settings import Settings
from franki.timing import TurnTiming


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            {
                "done": True,
                "done_reason": "length",
                "eval_count": 4096,
                "message": {"thinking": "private-model-field", "content": ""},
            },
            "generation limit",
        ),
        (
            {"done": True, "message": {"thinking": "private-model-field", "content": ""}},
            "no spoken answer",
        ),
        ({"done": True}, "without an assistant message"),
        ({"done": False, "message": {"content": "Partial reply"}}, "unfinished chat response"),
        ({"done": True, "message": {"tool_calls": [{}]}}, "valid function name"),
        ({"done": True, "message": {"tool_calls": "invalid"}}, "invalid tool-call list"),
        ([], "invalid chat response"),
        (
            {
                "done": True,
                "done_reason": "length",
                "message": {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "memory__remember_memory",
                                "arguments": {
                                    "topic": "Test",
                                    "content": "Do not persist a truncated command.",
                                },
                            }
                        }
                    ]
                },
            },
            "generation limit",
        ),
    ],
)
async def test_ollama_failures_reach_ui_without_exception_groups_or_private_fields(
    tmp_path, monkeypatch, capsys, body, expected
):
    from franki import responses

    requests = []

    class Result:
        status = 200

        def __init__(self, value):
            self.value = value

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def json(self):
            return self.value

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def post(self, url, **kwargs):
            value = kwargs["json"]
            requests.append(value)
            if "format" in value:
                return Result(
                    {
                        "done": True,
                        "done_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"action": "new", "topic_id": None, "title": "Greetings"}
                            )
                        },
                    }
                )
            return Result(body)

    monkeypatch.setattr(responses, "ClientSession", Session)
    settings = Settings(tmp_path)
    settings.save_response(config_body(provider="ollama", model="qwen3.5:0.8b", api_key=""))
    path = transcript(tmp_path, text="Hello")
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    worker = ResponseWorker(tmp_path, settings, conversations=Conversations(memory))
    try:
        await worker.start()
        await asyncio.wait_for(worker.queue.join(), timeout=5)
        await worker.close()
        result = worker.result(path)
        assert result["status"] == "error"
        assert expected in result["error"]
        assert not result["topic_routing_error"]
        assert len(requests) == 2
        assert all(request["think"] is False for request in requests)
        assert not memory.search("truncated")["matches"]
        diagnostic = TurnTiming.read(path)
        assert len(diagnostic["metadata"]["ollama_responses"]) >= 1
        assert "private-model-field" not in json.dumps(diagnostic)
        assert "private-model-field" not in worker.sidecar(path).read_text()
        logged = capsys.readouterr().err
        assert "ResponseError" in logged and "ExceptionGroup" not in logged
    finally:
        memory.close()


@pytest.mark.parametrize(
    "error, expected",
    [
        (
            "the prompt is longer than the context length currently available to the model",
            "4,096 tokens",
        ),
        ("model private-marker does not support tools", "does not support tool calls"),
        ("model private-marker not found", "Model not found"),
        ("unknown private-marker", "server log"),
        ("context length " + "x" * 9000, "server log"),
    ],
)
async def test_ollama_http_failure_diagnostics(tmp_path, error, expected):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    async def chat(request):
        return web.json_response({"error": error + " private-marker"}, status=400)

    async def loaded(request):
        return web.json_response({"models": [{"name": "qwen4:latest", "context_length": 4096}]})

    app = web.Application()
    app.router.add_post("/api/chat", chat)
    app.router.add_get("/api/ps", loaded)
    async with TestServer(app) as server:
        settings = Settings(tmp_path)
        settings.save_response(
            config_body(
                provider="ollama",
                model="qwen4:latest",
                api_key="",
                ollama_url=str(server.make_url("/")),
            )
        )
        path = transcript(tmp_path)
        memory = MemoryStore(tmp_path / "memory.sqlite3")
        worker = ResponseWorker(tmp_path, settings, conversations=Conversations(memory))
        try:
            await worker.start()
            await asyncio.wait_for(worker.queue.join(), timeout=5)
            result = worker.result(path)
            assert result["status"] == "error"
            assert "HTTP 400" in result["error"] and expected in result["error"]
            diagnostic = TurnTiming.read(path)
            assert any(
                "topic selection returned HTTP 400" in e["message"] for e in diagnostic["events"]
            )
            assert "private-marker" not in json.dumps([result, diagnostic])
        finally:
            await worker.close()
            memory.close()
