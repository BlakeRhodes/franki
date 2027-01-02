"""Image privacy, vision adapters, tool delivery and optional engine lifecycle."""

import asyncio
import base64
import io
import os

import httpx
import pytest
import test_browser_voice as voice
from langchain_core.messages import HumanMessage
from PIL import Image
from test_browser_chat import chat, send
from test_turns import until

from franki import image_engines, retention
from franki.agent import Call, Step
from franki.image_assets import PROFILES, manifest
from franki.image_engines import ImageError, Request, Result, execute
from franki.image_tools import provider_messages
from franki.images import Images, decode
from franki.memory import MemoryStore
from franki.responses import ResponseClient
from franki.settings import Settings

host = voice.host


def picture(color="red"):
    buffer = io.BytesIO()
    Image.new("RGB", (32, 20), color).save(buffer, format="PNG")
    return buffer.getvalue()


async def upload(host, color="red"):
    r = await host.client.put("/images/upload", headers=host.headers, data=picture(color))
    assert r.status == 200
    return (await r.json())["id"]


async def test_private_image_lifecycle(host):
    client, headers = host.client, host.headers
    assert (await client.put("/images/upload", data=picture())).status == 401
    assert (
        await client.put(
            "/images/upload", headers={**headers, "X-franki-CSRF": "bad"}, data=picture()
        )
    ).status == 403
    assert (await client.put("/images/upload", headers=headers, data=b"fake.png")).status == 400
    key = await upload(host)
    url = "/images/" + key
    assert (await client.get(url)).status == 401
    full = await client.get(url, headers=headers)
    assert full.headers["Cache-Control"] == "no-store"
    assert full.content_type == "image/png" and await full.read() == picture()
    thumb = await client.get(url + "?thumbnail=1", headers=headers)
    assert thumb.content_type == "image/jpeg"
    assert Image.open(io.BytesIO(await thumb.read())).size == (32, 20)
    root = host.receiver.settings.directory
    assert (root / "images/uploads" / key).stat().st_mode & 0o777 == 0o600
    assert retention.usage(root) >= len(picture())
    delete = "/images/delete"
    assert (await client.post(delete, headers=headers, json={"id": key})).status == 400
    assert (
        await client.post(delete, headers=headers, json={"id": key, "confirm": True})
    ).status == 200
    assert (
        not (root / "images/uploads" / key).exists()
        and not (root / "images/thumbnails" / key).exists()
    )
    assert (await client.get(url, headers=headers)).status >= 400


async def test_multimodal_followup_and_sharing(host):
    ids = [await upload(host), await upload(host, "blue")]
    model = ResponseClient()
    received = []

    async def provider(messages, *args):
        received.append(messages)
        return Step("Two colors.", [], [])

    model.openai = provider
    host.model.generate.side_effect = model.generate
    async with await chat(host) as ws:
        assert "error" in await send(ws, text="Compare", images=ids * 3)
        first = await send(ws, text="Compare these pictures", images=ids)
        assert first["status"] == "completed"
        assert (await send(ws, text="What about the second?"))["status"] == "completed"
        for messages in received:
            assert isinstance(messages[0], HumanMessage)
            blocks = provider_messages(messages, "openai")[0]["content"]
            assert len(blocks) == 3 and blocks[1]["type"] == "input_image"
            assert blocks[1]["image_url"].startswith("data:image/jpeg;base64,")
            assert provider_messages(messages, "ollama")[0]["images"] == [
                b["image_url"].split(",")[1] for b in blocks[1:]
            ]
        turns = await host.client.post(
            "/memory/chat", headers=host.headers, json={"id": first["conversation_id"]}
        )
        assert (await turns.json())["turns"][0]["user_images"] == ids
        assert "base64" not in str(host.store.rows("SELECT * FROM documents"))
        settings = host.receiver.settings
        settings.save_response({**settings.response.public(), "share_memory": False})
        await send(ws, text="Fresh question", new_chat=True)
        assert len(received[-1]) == 1 and isinstance(received[-1][0], dict)
        settings.save_response({**settings.response.public(), "share_files": False})
        assert "error" in await send(ws, text="Look", new_chat=True, images=ids)


async def test_generation_tool_artifact_and_persistence(host, monkeypatch):
    settings = host.receiver.settings
    settings.save_images({"enabled": True})
    calls = []

    async def run(self, request):
        calls.append(request)
        return Result(picture(), "Z-Image-Turbo", 42)

    monkeypatch.setattr(image_engines.LocalEngine, "_generate", run)
    client = ResponseClient()

    async def provider(messages, config, box, extra):
        assert "image_generate" in {x["name"] for x in box.tools}
        return Step(
            "",
            [Call("image_generate", {"prompt": "A boat"}, str(i)) for i in range(2)],
            [{"role": "assistant", "content": ""}],
        )

    client.openai = provider
    host.model.generate.side_effect = client.generate
    async with await chat(host) as ws:
        reply = await send(ws, text="Draw a boat")
    assert reply["status"] == "completed" and len(calls) == 1
    (key,) = reply["images"]
    reopened = MemoryStore(host.store.path)
    try:
        storage = Images(settings, reopened)
        row = storage.gallery("generated", 0)["images"][0]
        assert row["id"] == key and row["prompt"] == "A boat" and row["seed"] == 42
        assert row["conversations"][0]["id"] == reply["conversation_id"]
        with reopened.connection as db:
            db.execute("DELETE FROM exchanges")
        assert storage.gallery("", 0)["images"][0]["conversations"] == []
        assert storage.path("generated", key).read_bytes() == picture()
    finally:
        reopened.close()


async def test_credentials_engine_switch_and_unbilled_check(tmp_path, monkeypatch):
    settings = Settings(tmp_path)
    settings.save_response(
        {"provider": "ollama", "model": "local", "character_prompt": "Test", "api_key": "existing"}
    )
    reply = settings.response
    assert not settings.images.enabled
    with pytest.raises(ImageError):
        await execute(settings, Request("cat"))
    with pytest.raises(ImageError):
        settings.save_images({"enabled": True, "engine": "openai"})
    with pytest.raises(ValueError):
        settings.save_images({"server": "http://example.org/v1", "token": "secret"})
    settings.save_images(
        {
            "enabled": True,
            "engine": "compatible",
            "server": "http://localhost:8989/v1",
            "server_model": "custom",
            "token": "secret",
        }
    )
    assert "secret" not in str(settings.images.public())
    requests = []

    def serve(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": settings.images.server_model}]})
        return httpx.Response(
            200, json={"data": [{"b64_json": base64.b64encode(picture()).decode()}]}
        )

    monkeypatch.setattr(
        image_engines,
        "direct_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(serve)),
    )
    await execute(settings)
    assert [r.method for r in requests] == ["GET"]
    assert (await execute(settings, Request("cat"))).data == picture()
    assert requests[-1].headers["Authorization"] == "Bearer secret"
    settings.save_images(
        {"engine": "openai", "acknowledge": True, "server": "https://example.org/v1"}
    )
    assert not settings.images.token
    await execute(settings, Request("cat"))
    assert str(requests[-1].url) == "https://api.openai.com/v1/images/generations"
    assert requests[-1].headers["Authorization"] == "Bearer existing"
    assert settings.response == reply


async def test_cancel_local_generation_reaps_process(tmp_path):
    cli = tmp_path / "sd-cli"
    pid = tmp_path / "pid"
    cli.write_text(f"#!/bin/sh\necho $$ > {pid}\nexec sleep 60\n")
    cli.chmod(0o700)
    settings = Settings(tmp_path)
    settings.save_images(
        {
            "enabled": True,
            "executable": str(cli),
            "device": "cpu",
            "diffusion": str(cli),
            "encoder": str(cli),
            "vae": str(cli),
        }
    )
    engine = image_engines.LocalEngine(settings, settings.images)
    task = asyncio.create_task(engine.generate(Request("one")))
    await until(pid.exists)
    await engine.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
    assert not list((tmp_path / "images").iterdir())


def test_manifest_limits_and_validation(tmp_path):
    for name in PROFILES:
        data = manifest(tmp_path, name)
        assert len(data["files"]) == 4 and data["required"] > 5_000_000_000
        assert all(f["license"] for f in data["files"])
    for value in ("", " ", None, "a" * 4001, "hi\0"):
        with pytest.raises(ImageError):
            Request(value)
    buf = io.BytesIO()
    Image.new("L", (8193, 2)).save(buf, "PNG")
    with pytest.raises(ImageError):
        decode(buf.getvalue())


async def test_background_dispatch_and_gallery_link(host, monkeypatch):
    host.receiver.settings.save_images({"enabled": True})

    async def render(self, request):
        assert host.store.one("SELECT dispatched FROM background_tasks")["dispatched"] == 1
        return Result(picture(), "test", 123)

    monkeypatch.setattr(image_engines.LocalEngine, "_generate", render)

    async def generate(text, config, history, toolbox):
        message = await toolbox.invoke("image_generate", {"prompt": "An owl"})
        assert message.artifact["image_id"]
        return toolbox.halt

    host.model.generate.side_effect = generate
    async with await chat(host) as ws:
        result = await send(ws, text="/background Draw an owl")
        assert "task 1" in result["text"]
    await until(
        lambda: (
            host.store.one("SELECT status FROM background_tasks")["status"]
            in ("completed", "failed")
        )
    )
    view = await host.client.post("/tasks", headers=host.headers, json={"id": 1})
    task = await view.json()
    assert task["status"] == "completed" and len(task["images"]) == 1
    gallery = await host.client.post(
        "/images/gallery", headers=host.headers, json={"kind": "generated"}
    )
    (row,) = (await gallery.json())["images"]
    assert row["id"] == task["images"][0]
    assert row["conversations"][0]["id"] == result["conversation_id"]


async def test_chat_stop_cancels_image_and_next_turn_succeeds(host, monkeypatch):
    host.receiver.settings.save_images({"enabled": True})
    started = asyncio.Event()
    finished = asyncio.Event()

    async def render(self, request):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    monkeypatch.setattr(image_engines.LocalEngine, "_generate", render)

    async def generate(text, config, history, toolbox):
        if text == "hello":
            return "Hello."
        await toolbox.invoke("image_generate", {"prompt": "A bird"})

    host.model.generate.side_effect = generate
    async with await chat(host) as ws:
        await ws.send_json({"text": "Draw a bird"})
        await asyncio.wait_for(started.wait(), 5)
    await asyncio.wait_for(finished.wait(), 5)
    await until(lambda: not host.receiver.responses.busy)
    async with await chat(host) as ws:
        assert (await send(ws, text="hello", new_chat=True))["text"] == "Hello."
    assert not host.store.rows("SELECT * FROM images")


async def test_local_serialization_and_memory_guard(tmp_path, monkeypatch):
    settings = Settings(tmp_path)
    settings.save_images({"enabled": True})
    store = MemoryStore(tmp_path / "memory.sqlite3")
    images = Images(settings, store)

    async def cards():
        return {"0": ("first", 500), "1": ("second", 3100)}

    monkeypatch.setattr(image_engines, "devices", cards)
    engine = image_engines.LocalEngine(settings, settings.images)
    args, env = await engine.device()
    assert env["CUDA_VISIBLE_DEVICES"] == "second" and "--vae-tiling" in args
    settings.save_images({"device": "0"})
    with pytest.raises(ImageError, match="memory"):
        await image_engines.LocalEngine(settings, settings.images).device()
    active = 0

    async def render(self, request):
        nonlocal active
        active += 1
        await asyncio.sleep(0.02)
        assert active == 1
        active -= 1
        return Result(picture(), "demo", 2)

    monkeypatch.setattr(image_engines.LocalEngine, "_generate", render)
    try:
        await asyncio.gather(*(images.generate(Request(str(i))) for i in range(2)))
        assert len(images.gallery("generated", 0)["images"]) == 2
    finally:
        store.close()
