"""The host owns both decisions even when a provider asks to do something else."""

import json
import os

import pytest
import test_browser_voice as voice
from test_background import api, status
from test_browser_chat import chat, send
from test_ide_projects import connect
from test_mcp_edits import result
from test_orchestration import use_model
from test_skills import review
from test_turns import reply, tool, until

from franki.advisory import FileAccess, InspectionError, Intent, intent
from franki.settings import Settings
from franki.skills import Bundle, choose

host = voice.host
REQUEST = "Franki, use your Ponytail skill to review how we built that web page."
MARKDOWN = b"""---
name: ponytail
description: Simplify code and implementations.
---
Check existing functionality first.
"""


def install(host):
    library = host.receiver.settings.skills
    library.install(Bundle("local", {"SKILL.md": MARKDOWN}))
    return library


async def decide(ws, message, approve=True):
    prompt = message["confirmation"]
    assert 0 < prompt["seconds_left"] <= 60 and not prompt.get("choices")
    return await send(ws, confirmation=prompt["recording"], approve=approve)


@pytest.mark.parametrize(
    "text",
    [
        REQUEST,
        "Could we try Ponytail's skill?",
        "Use your Ponytail skill",
        "Can you do that using Ponytail?",
        "Please, with the Ponytail skill",
        "For this, use the skill Ponytail.",
    ],
)
def test_explicit(text):
    assert choose(text, {"ponytail": {"trust": "unreviewed"}}) == ("ponytail", True)


@pytest.mark.parametrize("text", ["Don't use your Ponytail skill.", "Without the Ponytail skill"])
def test_negative(text):
    assert choose(text, {"ponytail": {"trust": "trusted"}}) == (None, False)


@pytest.mark.parametrize("supervisor", [False, True])
async def test_ponytail(host, tmp_path, supervisor, monkeypatch):
    settings = host.receiver.settings
    connect(host, monkeypatch)
    settings.data["feature_flags"] = {
        "memory_consolidation": True,
        "supervisor_tool_selection": supervisor,
    }
    library = install(host)
    script = tmp_path / "periodic_table.py"
    html = script.with_suffix(".html")
    html.write_text("<style>.elements { display: grid }</style>")

    async def create(text, config, history, toolbox):
        await toolbox.call(
            "computer__run_command",
            {"command": "printf 'placements = list(range(118))' > periodic_table.py"},
        )
        return "Private prior answer"

    host.model.generate.side_effect = create
    async with await chat(host) as ws:
        first = await send(ws, text="Private unrelated data computer shell")
        assert first["text"] == "Private prior answer"
        model = use_model(
            host,
            [
                tool("computer__run_command", {"command": "touch forbidden"}),
                reply("CSS Grid is already present. No change needed."),
            ],
        )
        prompt = await send(ws, text=REQUEST)
        assert "Restricted" in prompt["confirmation"]["prompt"]
        files = await decide(ws, prompt)
        assert "reply model" in files["confirmation"]["prompt"]
        assert (
            str(script) in files["confirmation"]["detail"]
            and str(html) in files["confirmation"]["detail"]
        )
        profile = Settings(settings.directory).skills.profile("ponytail")
        assert profile["trust"] == "restricted" and profile["grants"] == []
        model.assert_not_awaited()
        answer = await decide(ws, files)
        assert "CSS Grid" in answer["text"], answer
        messages, _, box, _ = model.await_args.args
        assert "display: grid" in str(messages) and "range(118)" in str(messages)
        assert REQUEST in str(messages) and "Private" not in str(messages)
        assert not any(
            t["name"].startswith(("computer__", "studio__", "settings__", "memory__"))
            for t in box.tools
        )
        assert not (tmp_path / "forbidden").exists()
        assert not host.receiver.confirmations.valid()
        assert library.profile("ponytail")["grants"] == []
        host.model.generate.side_effect = None
        await send(ws, text="Did your last answer match my question?")
        actual = host.model.generate.await_args.args[0]
        assert "CSS Grid" in actual and REQUEST in actual and "Private" not in actual
        await send(ws, text="What time is it?")
        assert "display: grid" not in str(host.model.generate.await_args)
    audit = str(settings.audit.recent())
    assert all(s not in audit for s in ("periodic_table", "forbidden", "display: grid"))


@pytest.mark.parametrize("decision", ["decline", "changed", "skill", "disconnect"])
async def test_scoped_access_invalidated(host, tmp_path, decision):
    library = install(host)
    await review(host, name="ponytail", grants=["computer"])
    path = tmp_path / "test.py"
    path.write_text("a=1")
    async with await chat(host) as ws:
        prompt = await send(ws, text=f"Use Ponytail to review {path}")
        assert str(path) in prompt["confirmation"]["detail"]
        if decision == "disconnect":
            await ws.close()
            await until(lambda: not host.receiver.confirmations.valid())
        else:
            if decision == "changed":
                path.write_text("b=2")
            if decision == "skill":
                (library.root / "ponytail" / "SKILL.md").write_bytes(MARKDOWN + b"more")
            answer = await decide(ws, prompt, decision != "decline")
            assert (
                "didn't read" in answer["text"]
                if decision == "decline"
                else "changed" in answer["text"]
            )
    host.model.generate.assert_not_awaited()


async def test_stale_activation(host):
    library = install(host)
    async with await chat(host) as ws:
        prompt = await send(ws, text=REQUEST)
        (library.root / "ponytail" / "SKILL.md").write_bytes(MARKDOWN + b"changed")
        answer = await decide(ws, prompt)
        assert "Skills" in answer["text"] and library.catalog()["ponytail"]["changed"]
        assert "confirmation" not in await send(ws, text=REQUEST)
    host.model.generate.assert_not_awaited()


def test_reject_unsafe_paths(tmp_path):
    path = tmp_path / "regular"
    path.write_text("text")
    link = tmp_path / "link"
    link.symlink_to(path)
    folder = tmp_path / "folder"
    folder.symlink_to(tmp_path)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    os.link(path, tmp_path / "second")
    for p in (path, link, folder / "regular", tmp_path, fifo):
        with pytest.raises((OSError, InspectionError)):
            FileAccess.prepare([p])


@pytest.mark.parametrize(
    "text",
    [
        "What would you change?",
        "Tell me how you would fix it.",
        "Don't make any changes.",
        "Plan how to edit it.",
        REQUEST,
    ],
)
def test_advisory(text):
    assert intent(text) != Intent.EXECUTE


@pytest.mark.parametrize("talk", [True, False])
async def test_cancel_keep_advice(host, tmp_path, talk):
    target = tmp_path / "output"
    target.write_text("original")
    model = use_model(
        host,
        [
            tool("computer__run_command", {"command": "printf new > output"}),
            tool("computer__run_command", {"command": "touch forbidden"}),
            reply("Keep the original."),
        ],
    )
    request = "Replace output"
    cancel = "Cancel, just tell me what you would change."
    if talk:
        await voice.say(host, request)
        await voice.play(host.ws)
        await until(lambda: host.receiver.confirmations.deadline is not None)
        await voice.say(host, cancel)
        await voice.play(host.ws)
    else:
        async with await chat(host) as ws:
            assert "confirmation" in await send(ws, text=request)
            assert (await send(ws, text=cancel))["text"] == "Keep the original."
    assert cancel in str(model.await_args.args[0])
    assert target.read_text() == "original" and not (tmp_path / "forbidden").exists()


async def test_spoken_activation_and_followup(host):
    install(host)
    await voice.say(host, "Use your Ponytail skill.")
    await voice.play(host.ws)
    await until(lambda: host.receiver.confirmations.deadline is not None)
    await voice.say(host, "Yes, activate it.")
    await voice.play(host.ws)
    assert "Use your Ponytail skill" in host.model.generate.await_args.args[0]
    await host.speech.queue.join()
    await voice.say(host, "Use that skill again.")
    await voice.play(host.ws)
    assert "Check existing functionality" in host.model.generate.await_args.args[0]


async def test_background_never_activates(host, tmp_path):
    library = install(host)
    async with await chat(host) as ws:
        await send(ws, text="/background " + REQUEST)
        await until(lambda: status(host) == "failed")
        assert library.profile("ponytail")["trust"] == "unreviewed"
        await review(host, name="ponytail", grants=["computer"])
        path = tmp_path / "example.py"
        path.write_text("data = 123")
        await send(ws, text=f"/background Use Ponytail to review {path}")
        await until(lambda: status(host, 2) == "awaiting approval")
        prompt = await api(host, id=2, review=True)
        await api(host, id=2, token=prompt["token"], choice="ALLOW_ONCE")
        await until(lambda: status(host, 2) == "completed")
        assert "data = 123" in host.model.generate.await_args.args[0]
        assert "computer__run_command" not in {
            t["name"] for t in host.model.generate.await_args.kwargs["toolbox"].tools
        }


async def test_inspection_failure(host, monkeypatch):
    session = connect(host, monkeypatch)
    session.server_name = "Other"
    session.call_tool.return_value = result({"errorCode": "permission_denied"}, error=True)
    use_model(host, [tool("studio__read_file", {}), tool("studio__read_file", {})])
    async with await chat(host) as ws:
        answer = await send(ws, text="Review code in studio.")
        assert "denied" in answer["text"] and "partial changes" not in answer["text"]
    session.call_tool.assert_awaited_once()


async def test_ambiguous_selection_and_fresh_read(host, tmp_path):
    install(host)
    await review(host, name="ponytail")

    async def create(text, config, history, toolbox):
        await toolbox.call(
            "computer__run_command", {"command": "printf first > a.py; printf second > b.py"}
        )
        return "Created"

    host.model.generate.side_effect = create
    async with await chat(host) as ws:
        await send(ws, text="Create two scripts")
        host.model.generate.side_effect = None
        response = await send(ws, text=REQUEST)
        assert "Which files" in response["text"]
        choice = await send(ws, text=str(tmp_path / "b.py"))
        assert "a.py" not in choice["confirmation"]["detail"]
        await decide(ws, choice)
        call = host.model.generate.await_args
        assert "second" in call.args[0] and "first >" not in call.args[0]
        assert REQUEST in call.args[0] and "Check existing functionality" in call.args[0]
        assert call.kwargs["toolbox"].policy.intent == Intent.REVIEW
        prompt = await send(ws, text=f"Use Ponytail to review {tmp_path}/b.py")
        assert "read_files" in prompt["confirmation"]["tool"]


async def test_advice_blocks_permitted_mcp_and_settings_even_after_go_ahead(host, monkeypatch):
    session = connect(host, monkeypatch)

    async def advice(text, config, history, toolbox):
        for name, args in (
            ("computer__run_command", {"command": "touch forbidden"}),
            ("studio__build_project", {}),
            ("settings__reset", {"group": "response"}),
            ("memory__remember_memory", {"topic": "private", "content": "never store this"}),
        ):
            assert not json.loads(await toolbox.call(name, args))["ok"]
        return "Keep it as it is."

    host.model.generate.side_effect = advice
    async with await chat(host) as ws:
        for text in ("Tell me what changes you would make.", "Go ahead", "Continue"):
            answer = await send(ws, text=text)
            assert answer["text"] == "Keep it as it is.", answer
        host.model.generate.side_effect = None
        await send(ws, text="Now implement the plan")
        assert host.model.generate.await_args.kwargs["toolbox"].policy.intent == Intent.EXECUTE
    session.call_tool.assert_not_awaited()


async def test_unavailable_project_and_alternative_reader(host, monkeypatch):
    from test_ide_projects import projects

    session = connect(host, monkeypatch)
    session.call_tool.return_value = projects()
    use_model(host, [tool("studio__read_file", {})])
    async with await chat(host) as ws:
        response = await send(ws, text="Review the project in studio.")
        assert "local file paths" in response["text"] and "partial" not in response["text"]
        session.server_name = "Other"
        session.call_tool.side_effect = [
            result({"errorCode": "file_not_found"}, error=True),
            result("exact source"),
        ]
        model = use_model(
            host,
            [
                tool("studio__read_file", {}),
                tool("studio__search_file", {}),
                reply("No changes needed."),
            ],
        )
        response = await send(ws, text="Review the implementation in studio.", new_chat=True)
        assert "No changes" in response["text"], response
        assert "alternatives" in str(model.await_args.args[0])


async def test_decline_expiry_and_privacy(host, tmp_path):
    library = install(host)
    async with await chat(host) as ws:
        prompt = await send(ws, text=REQUEST)
        await decide(ws, prompt, False)
        assert library.profile("ponytail")["trust"] == "unreviewed"
        prompt = await send(ws, text=REQUEST)
        host.receiver.confirmations.deadline = 0
        assert "error" in await decide(ws, prompt)
        assert library.profile("ponytail")["trust"] == "unreviewed"
        await review(host, name="ponytail")
        host.receiver.settings.data["response"]["share_files"] = False
        blocked = await send(ws, text=REQUEST, new_chat=True)
        assert "file sharing" in blocked["error"]
    host.model.generate.assert_not_awaited()


async def test_large_inspection_checks_cold_model_allocation(host, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from franki import responses

    host.receiver.settings.data["response"].update(provider="ollama", model="qwen4:latest")
    monkeypatch.setattr(responses, "ollama_context_length", AsyncMock(return_value=None))
    load = AsyncMock(return_value=64000)
    monkeypatch.setattr(responses, "load_inspection_model", load)
    source = tmp_path / "large.py"
    source.write_text("# data\n" * 6000)
    async with await chat(host) as ws:
        prompt = await send(ws, text=f"Review {source}")
        load.assert_not_awaited()
        answer = await decide(ws, prompt)
        assert answer["status"] == "completed", answer
        load.assert_awaited_once_with(host.receiver.settings.response)
        assert "# data" in host.model.generate.await_args.args[0]


@pytest.mark.parametrize("share", [True, False])
async def test_failed_literal_read_never_warns_of_partial_writes(host, share):
    host.receiver.settings.data["response"]["share_commands"] = share
    read = tool("computer__run_command", {"command": "cat -- absent.txt"})
    use_model(host, [read, read])
    async with await chat(host) as ws:
        answer = await send(ws, text="Read absent.txt")
        assert "find the file" in answer["text"] and "partial" not in answer["text"], answer


def test_paths_do_not_determine_intent():
    assert intent("Create /tmp/plan/review/index.html") == Intent.EXECUTE
    assert intent("Review /tmp/execute/index.html") == Intent.REVIEW
    assert intent("Tell me how you would fix /tmp/review/foo") != Intent.EXECUTE
