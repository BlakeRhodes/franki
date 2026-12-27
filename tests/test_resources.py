import json

from test_responses import config_body
from test_turns import echo, reply, tool

from franki.settings import Settings


def test_old_limits_are_ignored_on_load_and_removed_on_save(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    data = json.loads(settings.path.read_text())
    data["response"]["task_limits"] = {"foreground_seconds": 1}
    settings.path.write_text(json.dumps(data))
    loaded = Settings(tmp_path)
    assert "task_limits" not in loaded.response.public()
    loaded.save_response(config_body())
    assert "task_limits" not in loaded.data["response"]


def test_active_time_and_usage_survive_approval(monkeypatch, tmp_path):
    from franki import resources
    from franki.responses import ResponseClient
    from franki.timing import TurnTiming, current

    clock = 10
    monkeypatch.setattr(resources, "perf_counter", lambda: clock)
    timing = TurnTiming(tmp_path / "input.wav", "test")
    token = current.set(timing)
    try:
        usage = timing.usage
        usage.start()
        for _ in range(2):
            ResponseClient.ollama_message({"message": {}, "eval_count": 3, "prompt_eval_count": 7})
        clock += 6
        usage.stop()
        clock += 49
        usage.start()
        clock += 4
        for i in range(550):
            timing.event("agent", str(i))
        timing.save("generating")
        assert [e["message"] for e in TurnTiming.read(timing.recording)["events"]] == [
            str(i) for i in range(550)
        ]
        stats = timing.data["metadata"]["resources"]
        assert stats["input_tokens"] == 14 and stats["output_tokens"] == 6
        assert stats["active_seconds"] == 10
    finally:
        current.reset(token)


async def test_forget_approval_rechecks_memory_without_charging_another_attempt(
    tmp_path, monkeypatch
):
    steps = []
    async with echo(tmp_path, monkeypatch, steps) as h:
        h.store.sharing_mask = h.settings.response.sharing_mask
        entry = h.store.remember("Sample", "Sample note")
        steps.extend(
            [
                tool("memory__forget_memory", {"memory_id": entry["id"]}),
                reply("Forgotten."),
            ]
        )
        start = await h.say("Forget my sample note.")
        assert h.result(start)["confirmation"] == "requested"
        assert h.store.read(entry["id"])["found"]
        done = await h.say("Yes")
        assert not h.store.read(entry["id"])["found"]
        assert h.result(done)["text"] == "Forgotten."
        assert done.usage.tools == 1 and done.usage.models == 2


async def test_conversation_continues_beyond_the_old_graph_capacity():
    from types import SimpleNamespace

    from franki.agent import Agent
    from franki.mcp_tools import Toolbox
    from franki.policy import ToolPolicy

    box = Toolbox(ToolPolicy())

    async def lookup(name, arguments, identifier):
        box.usage.tools += 1
        return SimpleNamespace(content=json.dumps({"ok": True, "result": arguments}))

    box.invoke = lookup

    async def request(messages, extra):
        if box.calls == 360:
            return reply("Complete.")
        return tool("docs__lookup", {"offset": box.calls})

    agent = Agent("Inspect the evidence.", [])
    agent.available = 2000
    assert await agent.drive(request, box, "openai") == "Complete."
    assert agent.usage.models == 361 and agent.trimmed_rounds > 0
