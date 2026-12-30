import json
from unittest.mock import AsyncMock

from test_turns import command, echo, reply

from franki.agent import Agent, Call, Step
from franki.mcp_tools import MCPRegistry


async def test_readback_verifies_generated_content(tmp_path, monkeypatch):
    script = """python3 -c 'from pathlib import Path; Path("hotdogs").write_text("🌭"*500)'"""
    steps = [
        command(script, write_paths=["hotdogs"]),
        command("python3 -c 'print(len(open(\"hotdogs\").read()))'"),
        reply("The file contains five hundred hot dogs."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        turn = await h.say("Create and count five hundred hot dogs in a file.")
        assert h.result(turn)["text"] == "The file contains five hundred hot dogs."
        messages = h.provider.await_args_list[2].args[0]
        assert json.loads(messages[-1]["output"])["result"]["stdout"] == "500\n"
        assert (tmp_path / "hotdogs").read_text() == "🌭" * 500
        assert "Readback returned" in str(turn.data)
        assert not h.voice.action


async def test_verification_requires_the_correct_target(tmp_path, monkeypatch):
    steps = [
        command(
            'python3 -c \'open("a","w").write("one"); open("b","w").write("two")\'',
            write_paths=["a", "b"],
        ),
        command("cat a"),
        command("date"),
        reply("Everything’s fine."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        turn = await h.say("Write and verify both files.")
        assert "couldn't verify" in h.result(turn)["text"]
        assert h.provider.await_count == 4
        assert "Verify the result" in h.provider.await_args_list[-1].args[-1]
        assert "1 outstanding" in str(turn.data)


async def test_provider_can_recover_with_a_read_instead_of_repeating_the_write(
    tmp_path, monkeypatch
):
    steps = [
        command('python3 -c \'print("one",end="")\' > a'),
        reply("All done."),
        command("cat ./a"),
        reply("It reads one."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        turn = await h.say("Create a.")
        assert h.result(turn)["text"] == "It reads one."
        assert len(h.result(turn)["tools_used"]) == 2


async def test_ollama_batch_and_unknown_tool_recover_with_a_complete_exchange(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    calls = [
        Call("write_todos", {"todos": [{"status": "unknown", "content": "abc"}]}, None),
        Call("computer__run_command", {"command": "date"}, None),
    ]
    assistant = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"function": {"name": c.name, "arguments": c.arguments}} for c in calls],
    }
    request = AsyncMock(side_effect=[Step("", calls, [assistant]), reply("Checked.")])
    async with MCPRegistry(tmp_path / "memory.sqlite3").open() as tools:
        assert await Agent("Check.", []).drive(request, tools, "ollama") == "Checked."
        assert tools.calls == 2
        messages = request.await_args_list[1].args[0]
        assert messages[1] == assistant
        assert [json.loads(m["content"])["ok"] for m in messages[2:]] == [False, True]
        assert [m["tool_name"] for m in messages[2:]] == [c.name for c in calls]


def test_large_results_trim_whole_rounds_and_keep_a_compact_summary():
    agent = Agent(
        "Finish my task.",
        [
            {"role": "user", "content": "old transcript" * 300},
            {"role": "assistant", "content": "old answer"},
        ],
    )
    agent.available = 250
    agent.exchanges = [
        [
            {"type": "function_call", "call_id": "large"},
            {"type": "function_call_output", "call_id": "large", "output": "raw content" * 1000},
        ],
        [
            {"type": "function_call", "call_id": "recent"},
            {"type": "function_call_output", "call_id": "recent", "output": "small"},
        ],
    ]
    agent.observations = [{"tool": "computer__run_command", "ok": True, "modified": ["/a"]}]
    agent.pending_checks[("write", "/a", "review_contents")] = {
        "target": "/a",
        "check": "review_contents",
        "attempts": 1,
    }
    messages = agent.messages()
    assert len(messages) == 3 and messages[0]["role"] == "user"
    assert "unverified_paths" in messages[0]["content"] and "/a" in messages[0]["content"]
    assert messages[0]["content"].endswith("Finish my task.")
    assert "raw content" not in str(messages) and "old transcript" not in str(messages)
    assert messages[1]["call_id"] == messages[2]["call_id"] == "recent"
    assert agent.messages() == messages


async def test_confirmation_never_releases_private_command_output_to_provider(
    tmp_path, monkeypatch
):
    target = tmp_path / "secret"
    target.write_text("old")
    steps = [command("printf local_only > secret && printf private_result")]
    async with echo(tmp_path, monkeypatch, steps, share_commands=False) as h:
        turn = await h.say("Overwrite my file.")
        assert h.result(turn)["confirmation"] == "requested"
        approved = await h.say("Yes.")
        assert target.read_text() == "local_only"
        assert h.provider.await_count == 1
        assert "private_result" not in str(approved.data)
        assert h.voice.action is None


async def test_small_provider_window_keeps_only_observed_changes_from_trimmed_pairs(
    tmp_path, monkeypatch
):
    from franki import responses
    from franki.conversation import TopicContext
    from franki.memory import MemoryStore
    from franki.settings import ResponseSettings

    path = tmp_path / "memory.sqlite3"
    store = MemoryStore(path)
    try:
        topic = store.select_topic(None, "Changes")
        store.archive_turn(
            topic,
            "a.wav",
            "private input " * 10000,
            "old answer",
            activity=[{"tool": "computer__run_command", "created": ["/tmp/exact target"]}],
        )
        store.archive_turn(topic, "b.wav", "other topic", "recent answer")
        config = ResponseSettings(provider="ollama", model="small")
        monkeypatch.setattr(responses, "ollama_context_length", AsyncMock(return_value=8192))
        async with MCPRegistry(path).open() as box:
            for shared in (True, False):
                history = store.history(topic["id"], "new.wav", mask=3)
                context = TopicContext(topic, history, "existing")
                from dataclasses import replace

                await responses.fit_provider_history(
                    context, "Edit it.", replace(config, share_files=shared), box
                )
                assert history.trimmed and history.recordings == ["b.wav"]
                prompt = context.prompt("Edit it.")
                assert ("/tmp/exact target" in prompt) == shared
                assert "private input" not in prompt and "old answer" not in prompt
                assert "exact target" not in str(context.diagnostics())
                assert box.context_available >= history.tokens
    finally:
        store.close()


async def test_cold_ollama_rechecks_window_before_fitting_mcp_results(tmp_path, monkeypatch):
    from test_turns import tool

    from franki import responses
    from franki.settings import ResponseSettings

    config = ResponseSettings(provider="ollama", model="cold")
    lookup = AsyncMock(return_value=300_000)
    monkeypatch.setattr(responses, "ollama_context_length", lookup)
    client = responses.ResponseClient()
    client.ollama = AsyncMock(
        side_effect=[tool("utilities__calculate", {"expression": "2+2"}), reply("Four.")]
    )
    async with MCPRegistry(tmp_path / "memory.sqlite3").open() as box:
        # A large tool catalog already consumed the fallback budget.
        box.ollama_window = None
        box.context_capacity = 1000
        answer = await client.generate("Calculate two plus two", config, toolbox=box)
        assert answer == "Four." and box.ollama_window == 300_000
        lookup.assert_awaited_once_with(config)
        assert client.ollama.await_args_list[-1].args[0][-1]["role"] == "tool"
