import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI

from franki.receiver import Receiver
from franki.responses import ResponseClient, ResponseError, ResponseWorker, instructions
from franki.settings import (
    DEFAULT_CHARACTER,
    OPENAI_MODELS,
    ResponseSettings,
    Settings,
    validate_ollama_url,
)
from franki.storage import write_private
from franki.transcription import TranscriptionWorker


def config_body(**updates):
    return {
        "provider": "openai",
        "model": "local" if updates.get("provider") == "ollama" else "gpt-6.3-astra",
        "api_key": "sk-test-placeholder",
        "character_prompt": DEFAULT_CHARACTER,
        **updates,
    }


def transcript(directory, name="atom.wav", text="Can you hear me franki?", status="completed"):
    recordings = directory / "recordings"
    recordings.mkdir(exist_ok=True)
    path = recordings / name
    path.touch()
    write_private(path.with_suffix(".json"), json.dumps({"status": status, "text": text}))
    return path


def route(app, method, path):
    return next(
        r.handler
        for r in app.router.routes()
        if r.method == method and r.resource.canonical == path
    )


def request(body=None, method="GET", **kwargs):
    async def read():
        return body

    kwargs.setdefault("query", {})
    return SimpleNamespace(method=method, content_type="application/json", json=read, **kwargs)


def test_token_only_settings_migrate_and_key_never_appears_in_public_config(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"device_token": "a" * 32}))
    settings = Settings(tmp_path)
    assert settings.response.character_prompt == DEFAULT_CHARACTER
    assert not settings.response.ready
    settings.save_response(config_body())
    assert settings.token == "a" * 32
    assert settings.response.ready
    public = settings.response.public()
    assert public["api_key_set"] is True
    assert "api_key" not in public
    assert "sk-test-placeholder" not in json.dumps(public)
    assert path.stat().st_mode & 0o777 == 0o600
    assert Settings(tmp_path).response == settings.response


def test_model_character_and_pairing_key_updates_preserve_other_settings(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    settings.save_response(
        config_body(api_key="", model="custom-model", character_prompt="Be formal.")
    )
    assert settings.response.api_key == "sk-test-placeholder"
    assert settings.response.model == "custom-model"
    assert settings.response.character_prompt == "Be formal."
    settings.save("b" * 32)
    assert settings.response.api_key == "sk-test-placeholder"
    settings.save_response(config_body(api_key="", clear_api_key=True))
    assert not settings.response.api_key
    assert not settings.response.ready


@pytest.mark.parametrize(
    "patch",
    [
        {"provider": "invalid"},
        {"model": ""},
        {"model": "bad\nname"},
        {"character_prompt": None},
        {"api_key": "key\nheader"},
        {"clear_api_key": True},
        {"ollama_url": "file:///etc/passwd"},
        {"ollama_url": "http://user:password@localhost"},
    ],
)
def test_invalid_response_configuration_does_not_mutate_settings(tmp_path, patch):
    settings = Settings(tmp_path)
    before = settings.path.read_bytes()
    with pytest.raises((ValueError, TypeError)):
        settings.save_response(config_body(**patch))
    assert settings.path.read_bytes() == before


def test_local_settings_need_no_api_key(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body(provider="ollama", model="gemma4:31b", api_key=""))
    assert settings.response.ready
    assert validate_ollama_url("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"


@pytest.mark.parametrize("model", OPENAI_MODELS)
async def test_openai_request_uses_selected_model_and_character_and_only_final_output(
    monkeypatch, model
):
    from franki import responses

    seen = []

    def handle(req):
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": model,
                "output": [
                    {
                        "type": "reasoning",
                        "id": "reasoning_test",
                        "summary": [{"type": "summary_text", "text": "not-for-display"}],
                    },
                    {
                        "type": "message",
                        "id": "msg_test",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": "Loud and clear.", "annotations": []}
                        ],
                    },
                ],
            },
        )

    def factory(**kwargs):
        assert kwargs["max_retries"] == 0
        client = AsyncOpenAI(**kwargs)
        # Avoid SDK platform probing on a thread; HTTP is fully in-memory here.
        client._platform = "Linux"
        return client

    monkeypatch.setattr(
        responses,
        "direct_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(responses, "AsyncOpenAI", factory)
    config = ResponseSettings(
        model=model, api_key="sk-test-placeholder", character_prompt="Speak warmly."
    )
    answer = await ResponseClient().generate("Can you hear me franki?", config)
    assert answer == "Loud and clear."
    body = json.loads(seen[0].content)
    assert body["model"] == config.model
    assert body["input"] == "Can you hear me franki?"
    assert "Speak warmly." in body["instructions"]
    assert body["store"] is False
    assert body["reasoning"] == {"effort": "low"}
    assert str(seen[0].url) == "https://api.openai.com/v1/responses"


async def test_openai_failure_is_safe_and_not_retried(monkeypatch):
    from franki import responses

    calls = []

    def handle(req):
        calls.append(req)
        return httpx.Response(
            401, json={"error": {"message": "secret-provider-error", "type": "auth"}}
        )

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
    with pytest.raises(ResponseError, match="rejected the API key") as error:
        await ResponseClient().generate("Hello", ResponseSettings(api_key="sk-test-placeholder"))
    assert len(calls) == 1
    assert "secret-provider-error" not in str(error.value)
    assert "sk-test-placeholder" not in str(error.value)


async def test_ollama_request_discards_separate_thinking_and_lists_models(monkeypatch):
    from franki import responses

    calls = []

    class Result:
        status = 200

        def __init__(self, body):
            self.body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def json(self):
            return self.body

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def post(self, url, **kwargs):
            calls.append((url, kwargs["json"]))
            return Result(
                {
                    "done": True,
                    "done_reason": "stop",
                    "message": {"content": "Hello from the host.", "thinking": "not-for-display"},
                }
            )

        def get(self, url, *, allow_redirects):
            assert not allow_redirects
            assert url == "http://127.0.0.1:11434/api/tags"
            return Result({"models": [{"name": "gemma4:31b"}, {"name": "other:latest"}]})

    monkeypatch.setattr(responses, "ClientSession", Session)
    config = ResponseSettings(provider="ollama", model="gemma4:31b", character_prompt="Be witty.")
    client = ResponseClient()
    assert await client.generate("Hello", config) == "Hello from the host."
    assert calls[0][0] == "http://127.0.0.1:11434/api/chat"
    assert calls[0][1]["model"] == "gemma4:31b"
    assert calls[0][1]["stream"] is False
    assert calls[0][1]["messages"] == [
        {"role": "system", "content": instructions(config)},
        {"role": "user", "content": "Hello"},
    ]
    assert await client.models(config) == ["gemma4:31b", "other:latest"]


class Replies:
    def __init__(self):
        self.calls = []

    async def generate(self, text, config):
        self.calls.append((text, config))
        return "Loud and clear."


async def test_response_queue_snapshots_settings_and_writes_private_final_reply(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    path = transcript(tmp_path)
    client = Replies()
    worker = ResponseWorker(tmp_path, settings, client)
    worker.enqueue(path)
    worker.enqueue(path)  # Duplicate capture notification must not send two requests.
    settings.save_response(
        config_body(api_key="", model="different-model", character_prompt="Different voice.")
    )
    await worker.start()
    await worker.queue.join()
    await worker.close()
    assert len(client.calls) == 1
    assert client.calls[0][1].model == "gpt-6.3-astra"
    assert client.calls[0][1].character_prompt == DEFAULT_CHARACTER
    result = worker.result(path)
    assert result["status"] == "completed"
    assert result["model"] == "gpt-6.3-astra"
    assert path.with_suffix(".response.txt").read_text() == "Loud and clear.\n"
    assert worker.sidecar(path).stat().st_mode & 0o777 == 0o600
    assert "sk-test-placeholder" not in worker.sidecar(path).read_text()


@pytest.mark.parametrize(
    "ready,status,text,expected",
    [
        (False, "completed", "Hello", "not_configured"),
        (True, "no_speech", "", "no_speech"),
        (True, "error", "", "no_speech"),
    ],
)
async def test_no_model_call_without_configuration_or_recognized_speech(
    tmp_path, ready, status, text, expected
):
    settings = Settings(tmp_path)
    if ready:
        settings.save_response(config_body())
    path = transcript(tmp_path, status=status, text=text)
    client = Replies()
    worker = ResponseWorker(tmp_path, settings, client)
    worker.enqueue(path)
    await worker.start()
    await worker.queue.join()
    await worker.close()
    assert not client.calls
    assert worker.result(path)["status"] == expected


async def test_model_failure_preserves_transcript_and_does_not_retry_on_restart(tmp_path, capsys):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    path = transcript(tmp_path)
    original = path.with_suffix(".json").read_bytes()

    class Broken:
        async def generate(self, text, config):
            raise RuntimeError("sk-test-placeholder must not be logged")

    worker = ResponseWorker(tmp_path, settings, Broken())
    await worker.start()
    await worker.queue.join()
    await worker.close()
    assert worker.result(path)["status"] == "error"
    assert path.with_suffix(".json").read_bytes() == original
    assert "sk-test-placeholder" not in worker.sidecar(path).read_text()
    assert "sk-test-placeholder" not in capsys.readouterr().err
    client = Replies()
    retry = ResponseWorker(tmp_path, settings, client)
    await retry.start()
    await retry.queue.join()
    assert not client.calls
    retry.enqueue(path)  # Explicit save/reply may retry.
    await retry.queue.join()
    await retry.close()
    assert retry.result(path)["status"] == "completed"


async def test_ui_response_settings_are_redacted_and_save_preserves_echo_connection(tmp_path):
    settings = Settings(tmp_path)
    path = transcript(tmp_path)
    worker = ResponseWorker(tmp_path, settings, Replies())
    receiver = Receiver(tmp_path, responses=worker, settings=settings)
    active = object()
    receiver.connection = active
    receiver.connected = True
    app = receiver.setup_app()
    response = await route(app, "POST", "/response-settings")(request(config_body(), method="POST"))
    assert response.status == 200
    assert "sk-test-placeholder" not in response.text
    assert json.loads(response.body)["api_key_set"] is True
    assert receiver.connection is active
    assert path not in worker.queued
    retry = route(app, "POST", "/retry-recording")
    assert (await retry(request({"recording": "stale.wav"}, method="POST"))).status == 409
    assert (await retry(request({"recording": path.name}, method="POST"))).status == 200
    assert path in worker.queued
    state = await route(app, "GET", "/settings")(request())
    assert "sk-test-placeholder" not in state.text


async def test_interrupted_generation_is_visible_and_requires_explicit_retry(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    path = transcript(tmp_path)
    write_private(ResponseWorker.sidecar(path), json.dumps({"status": "generating", "text": ""}))
    client = Replies()
    worker = ResponseWorker(tmp_path, settings, client)
    await worker.start()
    await worker.queue.join()
    await worker.close()
    assert not client.calls
    assert worker.result(path)["status"] == "error"
    assert "interrupted" in worker.result(path)["error"]


async def test_ui_validates_settings_and_model_discovery_before_network(tmp_path):
    receiver = Receiver(tmp_path)
    app = receiver.setup_app()
    response = await route(app, "POST", "/response-settings")(
        request(config_body(model=""), method="POST")
    )
    assert response.status == 400
    response = await route(app, "GET", "/models")(
        request(query={"provider": "ollama", "ollama_url": "file:///etc/passwd"})
    )
    assert response.status == 400


async def test_large_character_prompt_survives_real_request_decoding_and_round_trip(tmp_path):
    from aiohttp.test_utils import make_mocked_request

    receiver = Receiver(tmp_path)
    app = receiver.setup_app()
    prompt = "franki’s character.\n" * 10000
    body = json.dumps(config_body(character_prompt=prompt)).encode("utf-8")
    chunks = iter([body, b""])

    async def readany():
        return next(chunks)

    req = make_mocked_request(
        "POST",
        "/response-settings",
        headers={"Content-Type": "application/json"},
        app=app,
        payload=SimpleNamespace(readany=readany, set_read_chunk_size=lambda size: None),
        client_max_size=app._client_max_size,
    )
    response = await route(app, "POST", "/response-settings")(req)
    assert response.status == 200
    assert json.loads(response.body)["character_prompt"] == prompt
    assert Settings(tmp_path).response.character_prompt == prompt


async def test_transcription_callback_queues_response_after_saved_text(tmp_path):
    from test_transcription import Speech

    settings = Settings(tmp_path)
    settings.save_response(config_body())
    path = transcript(tmp_path, status="pending", text="")
    client = Replies()
    responses = ResponseWorker(tmp_path, settings, client)
    transcriptions = TranscriptionWorker(tmp_path, Speech(), on_transcribed=responses.enqueue)
    await responses.start()
    await transcriptions.start()
    await asyncio.wait_for(transcriptions.queue.join(), timeout=5)
    await responses.queue.join()
    await transcriptions.close()
    await responses.close()
    assert client.calls[0][0] == "Put the cable in the drawer."
    assert responses.result(path)["status"] == "completed"
    assert json.loads(path.with_suffix(".json").read_text())["status"] == "completed"


async def test_browser_switch_rejects_stale_or_cross_provider_model(tmp_path):
    receiver = Receiver(tmp_path)
    save = route(receiver.setup_app(), "POST", "/response-settings")
    settings = receiver.settings
    settings.save_response(config_body())
    for provider, invalid, valid in [
        ("ollama", ["gpt-6.3-astra", "gpt-6.2-sol"], "batiai/qwen4-35b:iq4"),
        ("openai", ["batiai/qwen4-35b:iq4", "another:latest"], "gpt-6.2-sol"),
    ]:
        before = settings.path.read_bytes()
        for model in invalid:
            response = await save(
                request(config_body(provider=provider, model=model), method="POST")
            )
            assert response.status == 400
            assert "model" in json.loads(response.body)["error"]
            assert settings.path.read_bytes() == before
        response = await save(request(config_body(provider=provider, model=valid), method="POST"))
        assert response.status == 200
        assert (settings.response.provider, settings.response.model) == (provider, valid)
