import asyncio
import json
import os

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from test_browser_voice import login
from test_memory_responses import final_message, mock_openai, response_output
from test_responses import config_body
from test_turns import echo, reply, tool, until

from franki import files
from franki.mcp_tools import MCPRegistry
from franki.policy import Decision
from franki.receiver import Receiver
from franki.responses import ResponseClient
from franki.settings import Settings

ARGS = {"title": "Trip checklist", "content": "# Packing\n\n- private_marker\n- Water\n"}
WORKFLOW = [
    ("files__start_draft", {"title": ARGS["title"], "outline": ["Packing"]}),
    ("files__write_section", {"heading": "Packing", "content": "- private_marker\n- Water"}),
    ("files__read_draft", {}),
    ("files__publish", {"review": "Checked the packing list."}),
]
SUMMARY = "Pack water. The checklist is in Files."


async def test_concurrent_documents_are_private_and_never_overwritten(tmp_path, monkeypatch):
    title = "Café 東京"
    await asyncio.gather(
        *(asyncio.to_thread(files.create_markdown, tmp_path, title, f"Δ {n}") for n in range(8))
    )
    folder = tmp_path / "files"
    assert folder.stat().st_mode & 0o777 == 0o700
    items = files.list_files(tmp_path)
    assert len(items) == 8
    assert all(item["title"] == title for item in items)
    assert [i["created"] for i in items] == sorted((i["created"] for i in items), reverse=True)
    assert {files.read_file(tmp_path, i["filename"]) for i in items} == {f"Δ {n}" for n in range(8)}
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in folder.iterdir())

    def fail(*args, **kwargs):
        raise FileExistsError

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(FileExistsError):
        files.create_markdown(tmp_path, title, "replacement")
    assert len(list(folder.iterdir())) == 8 and files.list_files(tmp_path) == items


async def test_files_api_is_private_and_download_preserves_original(tmp_path):
    content = """# Résumé

| One | Two |
| --- | --- |
| 1 | 2 |

<script>alert(1)</script>
![tracking](https://example.org/pixel)
[link](javascript:alert(1))
[unsafe](file:///etc/passwd)
[reference](https://example.org/)
"""
    name = files.create_markdown(tmp_path, "Résumé", content)
    receiver = Receiver(tmp_path)
    async with TestClient(TestServer(receiver.setup_app())) as client:
        headers = await login(client, receiver)
        for route in ("list", "read", "download"):
            url = "/files/" + route
            body = {} if route == "list" else name
            assert (await client.post(url, json=body)).status == 401
            assert (
                await client.post(
                    url, json=body, headers={"X-Franki-Session": headers["X-Franki-Session"]}
                )
            ).status == 403
        listing = await (await client.post("/files/list", json={}, headers=headers)).json()
        assert listing["files"][0]["size"] == len(content.encode())
        assert listing["files"][0]["filename"] == name["filename"]
        data = await (await client.post("/files/read", json=name, headers=headers)).json()
        html = data["html"]
        assert "<table>" in html and "<h1>Résumé</h1>" in html
        assert '<a href="https://example.org/">' in html
        for forbidden in ("<script", "<img", 'href="javascript:', 'href="file:'):
            assert forbidden not in html
        download = await client.post("/files/download", json=name, headers=headers)
        assert download.content_type == "text/markdown"
        assert download.headers["Content-Disposition"] == "attachment"
        assert await download.read() == content.encode()
        for bad in ("../admin.key", "/etc/passwd", "other.md"):
            response = await client.post("/files/read", json={"filename": bad}, headers=headers)
            assert response.status == 404


def test_symlinks_hardlinks_and_invalid_files_are_excluded(tmp_path):
    folder = tmp_path / "files"
    name = files.create_markdown(tmp_path, **ARGS)["filename"]
    original = folder / name
    other = tmp_path / "private"
    original.rename(other)
    original.symlink_to(other)
    assert not files.list_files(tmp_path)
    with pytest.raises(OSError):
        files.read_file(tmp_path, name)
    original.unlink()
    original.hardlink_to(other)
    assert not files.list_files(tmp_path)
    with pytest.raises(OSError):
        files.read_file(tmp_path, name)
    folder.rename(tmp_path / "renamed")
    folder.symlink_to(tmp_path / "renamed")
    with pytest.raises(OSError):
        files.create_markdown(tmp_path, **ARGS)


async def test_create_only_with_sharing_and_computer_off(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body(share_files=False, share_commands=False, share_memory=False))
    settings.save_tool_policy({"computer_enabled": False})
    legacy = [{"name": "files", "url": "https://example.invalid/mcp"}]
    with pytest.raises(ValueError, match="Reserved"):
        settings.save_mcp_servers(legacy)
    async with MCPRegistry(tmp_path / "memory.sqlite3", legacy, settings=settings).open() as box:
        assert "Rename" in str(box.errors)
        assert {t["name"] for t in box.tools if t["name"].startswith("files__")} == {
            "files__start_draft",
            "files__write_section",
            "files__read_draft",
            "files__publish",
        }
        assert box.policy.classify("files", "read") is Decision.DENY
        assert box.policy.classify("files", "create_markdown") is Decision.DENY
        assert not json.loads(await box.call("files__create_markdown", ARGS))["ok"]
        for change in ({"title": "../note"}, {"path": "/tmp/no"}, {"outline": [123]}):
            output = await box.call("files__start_draft", {**WORKFLOW[0][1], **change})
            assert not json.loads(output)["ok"]
        for name, args in WORKFLOW:
            assert not files.list_files(tmp_path)
            result = json.loads(await box.call(name, args))
            assert result["ok"]
        assert result["result"]["verified"]
        assert len(files.list_files(tmp_path)) == 1
        events = settings.audit.recent()
        assert events[0]["category"] == "files"
        assert "private_marker" not in json.dumps([result, events, box.activity, box.trace])


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_providers_return_only_the_spoken_answer(provider, tmp_path, monkeypatch):
    steps = iter(enumerate(WORKFLOW))

    def openai(req):
        body = json.loads(req.content)
        assert "files__create_markdown" not in req.content.decode()
        last = body["input"][-1]
        if last.get("role") != "user":
            assert json.loads(last["output"])["ok"]
        if step := next(steps, None):
            index, (name, args) = step
            assert name in {t["name"] for t in body["tools"]}
            item = {
                "type": "function_call",
                "id": f"fc_file{index}",
                "call_id": f"call_file{index}",
                "name": name,
                "arguments": json.dumps(args),
                "status": "completed",
            }
        else:
            item = final_message(SUMMARY)
        return httpx.Response(200, json=response_output([item]))

    async def ollama(req):
        body = await req.json()
        messages = body["messages"]
        assert "files__create_markdown" not in json.dumps(body)
        if messages[-1]["role"] != "user":
            assert json.loads(messages[-1]["content"])["ok"]
        if step := next(steps, None):
            _, (name, args) = step
            assert name in {t["function"]["name"] for t in body["tools"]}
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": name, "arguments": args}}],
            }
        else:
            message = {"role": "assistant", "content": SUMMARY}
        return web.json_response({"message": message, "done": True})

    mock_openai(monkeypatch, openai)
    app = web.Application()
    app.router.add_post("/api/chat", ollama)
    settings = Settings(tmp_path)
    async with TestServer(app) as server:
        settings.save_response(config_body(provider=provider, ollama_url=str(server.make_url("/"))))
        async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as box:
            answer = await ResponseClient().generate(
                "Make a checklist.", settings.response, toolbox=box
            )
            assert answer == SUMMARY
            assert (
                next((tmp_path / "files").glob("*.md")).read_text()
                == "# Trip checklist\n\n## Packing\n\n- private_marker\n- Water\n"
            )


async def test_answer_and_duplicate_protection(tmp_path, monkeypatch):
    steps = [
        reply("Four."),
        *(tool(name, args) for name, args in WORKFLOW),
        tool(*WORKFLOW[-1]),
        reply(SUMMARY),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        await h.say("Two plus two?")
        assert h.speech == ["Four."] and not (tmp_path / "files").exists()
        turn = await h.say("Make a trip checklist in the background.")
        await until(lambda: not h.manager.running)
        await until(lambda: any(SUMMARY in line for line in h.speech))
        assert len(files.list_files(tmp_path)) == 1
        assert h.result(turn)["tools_used"][-1]["ok"]
        assert "private_marker" not in json.dumps([h.result(turn), turn.data, h.speech])
        assert not h.store.search("private_marker")["matches"]


async def test_short_save_claim_requires_verified_publication(tmp_path, monkeypatch):
    claim = "The document is saved in your files."
    steps = [
        reply(claim),
        reply(claim),
        reply(claim),
        *(tool(*step) for step in WORKFLOW),
        reply(SUMMARY),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        await h.say("Prepare a report for me on AI innovations.")
        assert h.speech == ["I couldn't verify a new document in Files."]
        assert not files.list_files(tmp_path)
        await h.say("Make a packing checklist.")
        assert h.speech[-1] == SUMMARY
        assert len(files.list_files(tmp_path)) == 1
