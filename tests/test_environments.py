"""Exercise local environment choices through Chat, voice and the actual shell."""

import json
import os

import pytest
from test_browser_chat import chat, send
from test_browser_voice import host, play, say  # noqa: F401
from test_orchestration import use_model
from test_responses import config_body
from test_turns import command, reply

from franki import environments
from franki.memory import MemoryStore

SETUP = "Set up a Kotlin development environment for me to use."


@pytest.fixture
def sdks(tmp_path, monkeypatch):
    root = tmp_path / ".sdkman" / "candidates"
    monkeypatch.setenv("SDKMAN_DIR", str(root.parent))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    for key in environments.HOMES.values():
        monkeypatch.delenv(key, raising=False)
    for tool, version in [
        ("java", "25.0.2-graalce"),
        ("java", "21.0.7-tem"),
        ("kotlin", "2.5.0"),
        ("gradle", "9.9.4"),
    ]:
        folder = root / tool / version / "bin"
        folder.mkdir(parents=True)
        for name in environments.TOOLS[tool]:
            program = folder / name
            program.write_text("#!/bin/sh\necho " + version + "\n")
            program.chmod(0o755)
        link = root / tool / "current"
        if not link.exists():
            link.symlink_to(version)
    return root


async def test_reuse_switch_and_restart(host, sdks, tmp_path):  # noqa: F811
    async with await chat(host) as ws:
        first = await send(ws, text=SETUP, new_chat=True)
        assert "Should I reuse" in first["text"] and "2.5.0" in first["text"]
        yes = await send(ws, text="Yes, please.")
        assert "25.0.2" in yes["text"] and "9.9.4" in yes["text"]
        before = environments.latest(host.store, first["conversation_id"])
        switch = await send(ws, text="Switch to JDK 21 instead")
        assert "21.0.7-tem" in switch["text"] and "Kotlin 2.5.0" in switch["text"]
        after = environments.latest(host.store, first["conversation_id"])
        assert [k for k, v in after["identities"].items() if before["identities"][k] != v] == [
            "java"
        ]
        assert os.readlink(sdks / "java" / "current") == "25.0.2-graalce"
        assert "JAVA_HOME" not in os.environ
        host.model.generate.assert_not_awaited()
        reopened = MemoryStore(host.store.path)
        try:
            assert environments.latest(reopened, first["conversation_id"]) == after
        finally:
            reopened.close()
        second = await send(ws, text=SETUP, new_chat=True)
        assert "saved setup" in second["text"] and "21.0.7-tem" in second["text"]
        await send(ws, text="No thanks")
        assert environments.latest(host.store, second["conversation_id"], selected=True) is None
        provider = use_model(
            host,
            [
                command('java -version && kotlinc -version && gradle -v && echo "$JAVA_HOME"'),
                reply("Checked"),
            ],
        )
        result = await send(
            ws, text="Print my compiler versions", conversation_id=first["conversation_id"]
        )
        assert result["text"] == "Checked"
        messages = str(provider.await_args.args[0])
        assert "selected_environment" in messages and "21.0.7-tem" in messages
        assert str(sdks / "java" / "21.0.7-tem") in messages and "identities" not in messages
        reset = await send(ws, text="Use the default environment")
        assert "host defaults" in reset["text"]


async def test_stale_and_unavailable(host, sdks):  # noqa: F811
    async with await chat(host) as ws:
        first = await send(ws, text=SETUP, new_chat=True)
        binary = sdks / "kotlin/current/bin/kotlinc"
        binary.write_text("#!/bin/sh\necho replacement\n")
        answer = await send(ws, text="Yes")
        assert "changed" in answer["text"] and "Should I reuse" in answer["text"]
        binary.unlink()
        missing = await send(ws, text="Yes")
        assert "couldn't find Kotlin" in missing["text"]
        unavailable = await send(ws, text="Set up a Kotlin environment with JDK 87")
        assert "couldn't find JDK 87" in unavailable["text"]
        assert environments.latest(host.store, first["conversation_id"], selected=True) is None
        host.model.generate.assert_not_awaited()


async def test_environment_evidence_forgotten_and_gated(host, sdks, monkeypatch):  # noqa: F811
    async with await chat(host) as ws:
        reply1 = await send(ws, text=SETUP, new_chat=True)
        row = host.store.one(
            "select * from exchanges where conversation_id=?", reply1["conversation_id"]
        )
        assert "identities" in row["activity"] and str(sdks) not in row["activity"]
        host.store.forget(row["id"])
        assert environments.latest(host.store) is None
        monkeypatch.setattr(
            environments, "discover", lambda key: pytest.fail("unexpected inspection")
        )
        host.receiver.settings.save_response(config_body(share_memory=False))
        await send(ws, text=SETUP, new_chat=True)
        host.receiver.settings.save_response(config_body())
        host.receiver.settings.data["computer_enabled"] = False
        await send(ws, text=SETUP, new_chat=True)
        assert environments.latest(host.store) is None


async def test_voice_environment_reuse(host, sdks):  # noqa: F811
    await say(host, SETUP)
    await play(host.ws)
    await host.speech.queue.join()
    await say(host, "Yes, reuse it.")
    await play(host.ws)
    assert environments.latest(host.store)["state"] == "selected"
    host.model.generate.assert_not_awaited()


async def test_previous_work_uses_verified_evidence(host):  # noqa: F811
    store = host.store
    topic = store.select_topic(None, "Files")
    key = store.archive_turn(
        topic,
        "one.wav",
        "Create Nimbus",
        "Done",
        activity=[
            {
                "tool": "computer__run_command",
                "outcome": "completed",
                "verification": "verified",
                "created": ["/tmp/report"],
                "stdout": "SENSITIVE",
            },
            {
                "tool": "computer__run_command",
                "outcome": "failed",
                "verification": "incomplete",
                "created": ["unverified"],
            },
        ],
    )
    results = store.previous_work("What have you already built for Nimbus?", "other")
    assert len(results) == 1 and results[0]["created"] == ["/tmp/report"]
    assert "SENSITIVE" not in json.dumps(results)
    assert not store.previous_work("What have you already built for someone else?", "other")
    store.forget(key)
    assert not store.previous_work("What have you already built for Nimbus?", "other")


async def test_setup_must_be_observed_after_install(host, sdks):  # noqa: F811
    compiler = sdks / "kotlin" / "2.5.0" / "bin" / "kotlinc"
    compiler.unlink()
    host.model.generate.return_value = "Installed successfully."
    async with await chat(host) as ws:
        failed = await send(ws, text=SETUP, new_chat=True)
        assert failed["status"] == "partial" and "couldn't locate Kotlin" in failed["text"]

        async def install(text, config, history, toolbox):
            assert "missing_tools" in text and "25.0.2-graalce" in text
            compiler.write_text("#!/bin/sh\necho ok\n")
            compiler.chmod(0o755)
            return "Installation finished."

        host.model.generate.side_effect = install
        done = await send(ws, text=SETUP, new_chat=True)
        assert done["status"] == "completed"
        assert environments.latest(host.store)["state"] == "ready"
        asked = await send(ws, text=SETUP, new_chat=True)
        assert "saved setup" in asked["text"] and "Should I reuse" in asked["text"]
    assert host.model.generate.await_count == 2


async def test_ambiguous_version_and_user_choice(host, sdks):  # noqa: F811
    extra = sdks / "java" / "21.0.8-tem" / "bin"
    extra.mkdir(parents=True)
    for exe in ("java", "javac"):
        (extra / exe).write_text("#!/bin/sh\nexit 0\n")
        (extra / exe).chmod(0o755)
    async with await chat(host) as ws:
        result = await send(ws, text="Set up a Kotlin environment with JDK 21", new_chat=True)
        assert "multiple matches" in result["text"]
        assert "21.0.7-tem" in result["text"] and "21.0.8-tem" in result["text"]
        chosen = await send(ws, text="21.0.8-tem")
        assert "21.0.8-tem" in chosen["text"] and "Kotlin" in chosen["text"]
        assert environments.latest(host.store)["state"] == "selected"
        assert "21.0.7-tem" in (await send(ws, text="Which JDKs are available?"))["text"]
    host.model.generate.assert_not_awaited()


async def test_no_choice_from_another_thread_or_unrelated_reply(host, sdks):  # noqa: F811
    async with await chat(host) as ws:
        request = await send(ws, text=SETUP, new_chat=True)
        await send(ws, text="Yes", new_chat=True)
        await send(ws, text="What's the weather?", conversation_id=request["conversation_id"])
        await send(ws, text="Yes")
    assert environments.latest(host.store, selected=True) is None
    assert host.model.generate.await_count == 3


async def test_specific_sdk_without_a_version_keeps_the_stack(host, sdks):  # noqa: F811
    async with await chat(host) as ws:
        result = await send(
            ws, text="I want a Kotlin development environment with a specific SDK", new_chat=True
        )
        assert "Which SDK" in result["text"]
        selection = await send(ws, text="JDK 21")
        assert "Kotlin 2.5.0" in selection["text"] and "21.0.7-tem" in selection["text"]
        assert "9.9.4" in selection["text"]
    host.model.generate.assert_not_awaited()
