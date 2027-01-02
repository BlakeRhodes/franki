"""Exercise the shared planner through Chat, including an actual listening process."""

import json
from unittest.mock import AsyncMock

import pytest
from mcp.types import Tool
from test_browser_chat import chat, send
from test_browser_voice import host  # noqa: F401
from test_ide_projects import connect, projects
from test_mcp_edits import result
from test_orchestration import use_model
from test_processes import server_args
from test_turns import command, reply, tool

from franki import computer_mcp
from franki.orchestration import Phase

REQUEST = "Start up the server and open a browser for me"
HANDOFF = {"status": "handoff accepted", "rendering_verified": False}


@pytest.mark.parametrize("provider", ["openai", "ollama"])
@pytest.mark.parametrize("ide", [False, True])
@pytest.mark.parametrize("retry", [True, False])
async def test_two_calls_and_retry(host, monkeypatch, tmp_path, provider, ide, retry):  # noqa: F811
    settings = host.receiver.settings
    settings.data["response"]["provider"] = provider
    settings.data["strict_computer_approvals"] = True
    folder = tmp_path / "site"
    folder.mkdir()
    page = folder / "index.html"
    content = "X" * 41000
    if ide:
        session = connect(host, monkeypatch)
        settings.data["mcp_servers"][0]["permissions"]["create_new_file"] = "allow"
        session.list_tools.return_value.tools.append(
            Tool(
                name="create_new_file",
                input_schema={"type": "object", "properties": {"projectPath": {"type": "string"}}},
            )
        )

        async def dispatch(name, args):
            if name == "get_project_modules":
                return projects(str(tmp_path))
            assert args["projectPath"] == str(tmp_path)
            page.write_text(args["text"])
            return result("OK")

        session.call_tool.side_effect = dispatch
        create = tool(
            "studio__create_new_file", {"pathInProject": "site/index.html", "text": content}
        )
    else:
        create = command("printf '%s' '" + content + "' > site/index.html")
    handoff = AsyncMock(
        side_effect=[ValueError("Desktop handoff failed"), HANDOFF] if retry else [HANDOFF]
    )
    monkeypatch.setattr(computer_mcp, "open_resource", handoff)
    worker = host.receiver.responses
    first = use_model(host, [create, reply("Created")])
    async with await chat(host) as ws:
        created = await send(ws, text="Create a website", new_chat=True)
        assert created["text"] == "Created"
        cid = created["conversation_id"]
        assert first.await_count == 2
        item = worker.tasks.tasks[cid].artifacts.recent[0]
        assert item.path == page and item.verified
        if ide:
            # JetBrains can finish writing metadata just after returning success.
            page.chmod(0o640)
        calls = []

        async def launch(messages, config, box, extra):
            names = {t["name"] for t in box.tools}
            assert {"computer__start_process", "computer__open_resource"} <= names
            assert "computer__run_command" not in names
            assert str(page) in str(messages)
            calls.append(box)
            active = worker.processes.active(cid)
            if not active:
                # A proposed parent directory, path and fixed port must never override
                # the host's selection for this implicit preview.
                proposed = server_args(tmp_path, 8000) if ide else server_args(folder)
                return tool("computer__start_process", proposed)
            assert active[0]["working_directory"] == str(folder)
            url = active[0]["endpoints"][0]
            assert url in str(messages)
            if not box.trace or box.trace[-1]["tool"] == "start_process":
                return tool("computer__open_resource", {"target": url})
            return reply("Handoff accepted")

        use_model(host, launch)
        done = await send(ws, text=REQUEST)
        assert "confirmation" not in done
        assert [c["tool"] for c in calls[0].trace] == ["start_process", "open_resource"]
        state = worker.tasks.tasks[cid]
        assert len(worker.processes.active(cid)) == 1
        if retry:
            assert done["status"] == "partial"
            assert state.phase == Phase.BLOCKED and state.failed == "open_resource"
            done = await send(ws, text="Try again")
            assert [c["tool"] for c in calls[-1].trace] == ["open_resource"]
            assert handoff.await_args_list[0] == handoff.await_args_list[1]
        assert done["text"] == "Handoff accepted" and "confirmation" not in done
        assert state.phase == Phase.COMPLETED
        assert state.objective == REQUEST
        assert page.read_text() == content
        assert not any(content in str(entry) for entry in state.evidence)
        use_model(host, [reply("Hello")])
        await send(ws, text="Hello", new_chat=True)
        assert worker.processes.active(cid)
        assert not worker.processes.active(host.store.current_topic()["id"])
        key = state.process_id
        use_model(host, [tool("computer__stop_process", {"process_id": key}), reply("Stopped")])
        assert (await send(ws, text="Stop the server", conversation_id=cid))["text"] == "Stopped"
        assert not worker.processes.active(cid)


async def test_ambiguous_missing_replaced_and_forgotten(host, monkeypatch, tmp_path):  # noqa: F811
    desktop = AsyncMock(return_value=HANDOFF)
    monkeypatch.setattr(computer_mcp, "open_resource", desktop)
    use_model(host, [command("echo first > a.pdf; echo second > b.pdf"), reply("Made both")])
    async with await chat(host) as ws:
        created = await send(ws, text="Create two PDFs")
        cid = created["conversation_id"]
        question = await send(ws, text="Open it")
        assert "Which one" in question["text"]
        desktop.assert_not_awaited()
        file = tmp_path / "a.pdf"
        use_model(host, [tool("computer__open_resource", {"target": str(file)}), reply("Opened")])
        assert (await send(ws, text="a.pdf"))["text"] == "Opened"
        desktop.assert_awaited_once_with(target=str(file))
        file.rename(tmp_path / "old")
        file.write_text("replacement")
        assert "changed" in (await send(ws, text="Open a.pdf"))["text"]
        file.unlink()
        assert "missing" in (await send(ws, text="Try again"))["text"]
        desktop.assert_awaited_once()
        host.store.forget(host.store.one("SELECT id FROM exchanges ORDER BY seq LIMIT 1")["id"])
        worker = host.receiver.responses
        worker.tasks.prune(host.store, worker.settings, worker.settings.response)
        assert cid not in worker.tasks.tasks


async def test_no_false_success_or_regeneration(host, tmp_path):  # noqa: F811
    use_model(
        host,
        [
            command("echo original > index.html"),
            reply("Created"),
            command("mkdir unwanted"),
            reply("Done"),
            reply("Done"),
        ],
    )
    async with await chat(host) as ws:
        await send(ws, text="Create a website")
        result = await send(ws, text=REQUEST)
        assert "verify completion" in result["text"] and result["status"] == "partial"
        assert not (tmp_path / "unwanted").exists()
        assert (tmp_path / "index.html").read_text() == "original\n"


async def test_evidence_in_diagnostics(host, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(computer_mcp, "open_resource", AsyncMock(return_value=HANDOFF))
    folder = tmp_path / "private-directory"
    folder.mkdir()
    use_model(host, [tool("computer__open_resource", {"target": str(folder)}), reply("Opened")])
    async with await chat(host) as ws:
        response = await send(ws, text=f"Open {folder}")
        assert response["text"] == "Opened"
    logs = list(host.receiver.recordings.glob("*.events.jsonl"))
    log = logs[0].read_text()
    messages = [json.loads(line)["message"] for line in log.splitlines()[1:]]
    assert sum("#1 computer.open_resource" in m and "started" in m for m in messages) == 1
    assert "Desktop · Handoff accepted" in messages
    assert "private-directory" not in log


async def test_protected_start_resumes_once_after_confirmation(host, tmp_path):  # noqa: F811
    launch = {
        "executable": "/usr/bin/sleep",
        "args": ["20"],
        "working_directory": str(tmp_path),
        "destructive": True,
    }
    use_model(host, [tool("computer__start_process", launch), reply("Started")])
    async with await chat(host) as ws:
        first = await send(ws, text="Start sleep 20 as a managed process")
        manager = host.receiver.responses.processes
        assert not manager.entries
        result = await send(ws, confirmation=first["confirmation"]["recording"], approve=True)
        assert result["text"] == "Started"
        assert len(manager.active(first["conversation_id"])) == 1
        assert "error" in await send(
            ws, confirmation=first["confirmation"]["recording"], approve=True
        )


async def test_disabled_and_advisory_do_not_launch(host, tmp_path):  # noqa: F811
    async def provider(messages, config, box, extra):
        assert "computer__start_process" not in {t["name"] for t in box.tools}
        denied = json.loads(await box.call("computer__start_process", server_args(tmp_path)))
        assert not denied["ok"]
        return reply("No server started")

    model = use_model(host, provider)
    async with await chat(host) as ws:
        await send(ws, text="Explain how to start the server")
        host.receiver.settings.data["computer_enabled"] = False
        await send(ws, text=REQUEST)
    assert model.await_count == 2 and not host.receiver.responses.processes.entries


async def test_model_claim_is_not_ide_creation_evidence(host):  # noqa: F811
    use_model(host, [reply("Created."), reply("Created.")])
    async with await chat(host) as ws:
        answer = await send(ws, text="Use PyCharm to create a new file")
        assert answer["status"] == "partial" and "verify" in answer["text"]
