import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from test_agent import plan
from test_jobs import command, echo, reply, tool, until
from test_responses import config_body

from franki.agent import Agent, Call, ResponseError, Step
from franki.documentation import GUIDES
from franki.mcp_tools import Toolbox
from franki.policy import ToolPolicy
from franki.resources import TaskBudget, TaskLimits
from franki.settings import Settings


def guides():
    return [tool("docs__lookup", {"guide": guide}) for guide in list(GUIDES)[:10]]


async def test_fast_lookups_release_voice_queue_without_restarting(tmp_path, monkeypatch):
    release = asyncio.Event()
    script = iter(guides())

    async def provider(messages, *_):
        if "Quick" in messages[-1].get("content", ""):
            return reply("Four.")
        if len(messages) == 13:
            await release.wait()
        return next(script, reply("Checked ten guides."))

    async with echo(tmp_path, monkeypatch, provider) as h:
        task = await h.say("Check the guides")
        assert task.background and task.budget.models in (6, 7)
        quick = await h.say("Quick question.")
        assert h.result(quick)["text"] == "Four."
        release.set()
        await until(lambda: not h.manager.running)
        assert h.result(task)["text"] == "Checked ten guides."
        stats = task.data["metadata"]["resources"]
        assert stats["promotion"] == "resource use"
        assert stats["model_requests"] == 11 and stats["tool_attempts"] == 10
        assert stats["active_seconds"] < 15
        assert not h.manager.store.load()


@pytest.mark.parametrize("models, tools", [(60, 59), (128, 256)])
async def test_productive_graph_extends_within_ceiling(models, tools):
    budget = TaskBudget()
    budget.promote("explicit")
    box = Toolbox(ToolPolicy())

    async def lookup(name, args, identifier):
        box._count_call()
        return SimpleNamespace(content=json.dumps({"ok": True, "result": args}))

    box.invoke = lookup

    async def request(messages, extra):
        if budget.models == models:
            if models == 128:
                assert "Tools are disabled" in extra
                return reply("COMPLETE: All checked.")
            return reply("All checked.")
        count = 1 if models == 60 else (4 if budget.models == 1 else 2)
        calls = [Call("docs__lookup", {"number": budget.tools + i}, None) for i in range(count)]
        return Step("", calls, [])

    agent = Agent("Investigate", [], budget)
    assert budget.limits.graph_limit == 1032
    assert await agent.drive(request, box, "ollama") == "All checked."
    assert (budget.models, budget.tools) == (models, tools)
    assert budget.extensions == (
        {"model": 3, "tool": 1} if models == 60 else {"model": 6, "tool": 7}
    )
    assert not budget.reason
    assert len(agent.graph.checkpointer.storage[agent.thread][""]) == 1


def test_only_fresh_evidence_extends_and_volatile_fields_do_not_count():
    budget = TaskBudget(TaskLimits(background_tools=2, tool_extension=1))
    budget.promote("explicit")
    tracker = budget.tracker
    for n in range(4):
        tracker.observe(
            "web__search", {"q": "test"}, True, {"retrieved": str(n), "results": ["data"]}
        )
        tracker.end_round()
        budget.tools += 1
        budget.extend(lambda *_: None)
    assert tracker.progress == 1 and tracker.stalled and tracker.guidance
    assert budget.tool_allowance == 3 and budget.model_allowance == 32
    tracker.observe("web__search", {"q": "new"}, True, {"results": ["data"]})
    tracker.end_round()
    assert tracker.progress == 1 and tracker.idle == 4
    tracker.observe("web__search", {"q": "new"}, True, {"results": ["new"]})
    tracker.end_round()
    assert tracker.productive and not tracker.guidance and not tracker.idle
    for _ in range(3):
        tracker.observe("unknown", "malformed", False, None)
        tracker.end_round()
    assert tracker.stalled and tracker.stalls == 2


async def test_plan_only_stalls_and_resume_uses_fresh_allowance(tmp_path, monkeypatch):
    steps = [plan("pending") for _ in range(6)] + [reply("I still have work to do.")]
    limits = {"background_models": 9, "background_tools": 7}
    async with echo(tmp_path, monkeypatch, steps, task_limits=limits) as h:
        task = await h.say("Investigate in the background.")
        await until(lambda: not h.manager.running)
        result = h.result(task)
        assert result["status"] == "paused" and "Resume task 1" in result["text"]
        assert "different authorized" in h.provider.await_args_list[4].args[-1]
        assert h.provider.await_args_list[-1].args[2] is None
        stats = task.data["metadata"]["resources"]
        assert stats["extensions"] == {"model": 0, "tool": 0}
        assert stats["reason"] == "stalled" and stats["recoveries"] == 1
        assert h.manager.store.load()[0][1].usage["tool_attempts"] == 6
        await until(lambda: any("Resume task 1" in text for text in h.speech))

    async with echo(tmp_path, monkeypatch, [reply("Done.")]) as h:
        resumed = await h.say("Resume task one")
        await until(lambda: not h.manager.running)
        stats = resumed.data["metadata"]["resources"]
        assert stats["model_requests"] == 1
        assert stats["cumulative"]["model_requests"] == 8
        assert stats["cumulative"]["tool_attempts"] == 6


async def test_no_slots_finalization_failure_checkpoint_and_readback(tmp_path, monkeypatch):
    steps = iter([command("printf secret > file"), *guides()[:6], ResponseError("offline")])

    async def provider(messages, *_):
        if "background" in messages[0]["content"]:
            await asyncio.Event().wait()
        item = next(steps)
        if isinstance(item, Exception):
            raise item
        return item

    async with echo(tmp_path, monkeypatch, provider) as h:
        await h.say("Task A in the background")
        await h.say("Task B in the background")
        await until(lambda: h.provider.await_count == 2)
        task = await h.say("Check sources and create file.")
        result = h.result(task)
        assert not task.background and result["status"] == "paused"
        assert "7 actions" in result["text"] and "still need checking" in result["text"]
        assert "Resume task 3" in result["text"] and h.speech[-1] == result["text"]
        assert h.manager.jobs[3].checkpoint.unverified == [str(tmp_path / "file")]
        assert h.provider.await_args_list[-1].args[2] is None
        assert not h.manager.available()


@pytest.mark.parametrize("memory", [True, False])
async def test_disabled_extensions_and_missing_objective(tmp_path, monkeypatch, memory):
    limits = {"background_models": 4, "auto_extend": False, "extension_percent": 50}
    async with echo(
        tmp_path,
        monkeypatch,
        [*guides()[:3], reply("Three checked.")],
        share_memory=memory,
        task_limits=limits,
    ) as h:
        task = await h.say("Check guides in the background")
        await until(lambda: not h.manager.running)
        result = h.result(task)
        assert result["status"] == ("paused" if memory else "partial")
        assert ("Resume task" in result["text"]) is memory
        assert task.budget.models == 4 and task.budget.model_allowance == 4
        assert h.provider.await_args_list[-1].args[2] is None


async def test_deadline_mid_command_cannot_offer_resume(tmp_path, monkeypatch):
    async with echo(
        tmp_path,
        monkeypatch,
        [command("touch started; sleep 5; touch late")],
        task_limits={"background_seconds": 1},
    ) as h:
        task = await h.say("Start in the background")
        await until(lambda: not h.manager.running)
        result = h.result(task)
        assert result["status"] == "partial" and "may have run" in result["text"]
        assert "Resume" not in result["text"] and task.job.checkpoint.in_flight
        assert (tmp_path / "started").exists() and not (tmp_path / "late").exists()
        assert "may have run" in h.result(await h.say("Resume task one"))["text"]


async def test_failed_checkpoint_never_offers_resume(tmp_path, monkeypatch):
    async with echo(
        tmp_path,
        monkeypatch,
        [*guides()[:2], reply("More to check.")],
        task_limits={"foreground_tools": 2, "auto_promote": False},
    ) as h:
        import sqlite3

        def fail(*args):
            raise sqlite3.OperationalError()

        monkeypatch.setattr(h.manager.store, "save", fail)
        task = await h.say("Check guides.")
        result = h.result(task)
        assert result["status"] == "partial" and "Resume" not in result["text"]
        assert result["text"] == h.speech[-1]


def test_settings_migrate_validate_and_preserve(tmp_path):
    settings = Settings(tmp_path)
    assert settings.response.public()["task_limits"] == asdict(TaskLimits())
    settings.save_response(config_body(task_limits={"max_models": 40, "auto_promote": False}))
    settings.save_response(config_body())
    assert Settings(tmp_path).response.task_limits == TaskLimits(max_models=40, auto_promote=False)
    for value in (
        None,
        [],
        {"new": 1},
        {"max_models": 31},
        {"max_tools": 47},
        {"model_extension": 0},
        {"foreground_seconds": False},
        {"promotion_percent": 101},
        {"background_models": 1.5},
        {"auto_promote": 1},
    ):
        with pytest.raises(ValueError):
            settings.save_response(config_body(task_limits=value))


def test_active_time_and_usage_survive_approval_and_promotion(monkeypatch, tmp_path):
    from franki import resources
    from franki.responses import ResponseClient
    from franki.timing import TurnTiming, current

    clock = 10
    monkeypatch.setattr(resources, "perf_counter", lambda: clock)
    timing = TurnTiming(tmp_path / "input.wav", "test")
    token = current.set(timing)
    try:
        budget = timing.budget = TaskBudget()
        budget.start()
        for _ in range(2):
            ResponseClient.ollama_message({"message": {}, "eval_count": 3, "prompt_eval_count": 7})
        clock += 6
        budget.stop()
        clock += 49
        budget.start()
        budget.promote("resource use")
        clock += 4
        assert budget.remaining == 3590
        for i in range(550):
            timing.event("agent", str(i))
        assert len(timing.data["events"]) == 512
        timing.save("generating")
        stats = timing.data["metadata"]["resources"]
        assert stats["input_tokens"] == 14 and stats["output_tokens"] == 6
        assert stats["active_seconds"] == 10
    finally:
        current.reset(token)


async def test_batched_tool_trigger_and_disabled_tools_in_final_request(tmp_path, monkeypatch):
    calls = [step.calls[0] for step in guides()]
    batch = Step("", calls, [])
    async with echo(tmp_path, monkeypatch, [batch, reply("Done.")]) as h:
        task = await h.say("Read ten guides.")
        await until(lambda: not h.manager.running)
        assert task.background and task.budget.tools == 10 and task.budget.models == 2

    async with echo(
        tmp_path,
        monkeypatch,
        [batch, reply("Only two checked.")],
        task_limits={"auto_promote": False, "foreground_tools": 2},
    ) as h:
        task = await h.say("Check the list.")
        assert h.result(task)["status"] == "paused"
        assert len(h.result(task)["tools_used"]) == task.budget.tools == 2
        messages, _, toolbox, _ = h.provider.await_args_list[-1].args
        assert toolbox is None and "Batch interrupted" in messages[-1]["content"]


async def test_repeated_success_gets_guidance_then_productive_recovery(tmp_path, monkeypatch):
    steps = [guides()[0] for _ in range(3)] + [guides()[1], reply("Verified.")]
    async with echo(tmp_path, monkeypatch, steps) as h:
        task = await h.say("Compare two sources.")
        assert h.result(task)["status"] == "completed"
        assert "different authorized approach" in h.provider.await_args_list[3].args[-1]
        assert task.budget.tracker.productive and task.budget.tracker.recoveries == 1


async def test_forget_approval_rechecks_memory_without_charging_another_attempt(
    tmp_path, monkeypatch
):
    steps = []
    limits = {"foreground_tools": 1, "auto_promote": False}
    async with echo(tmp_path, monkeypatch, steps, task_limits=limits) as h:
        h.store.sharing_mask = h.settings.response.sharing_mask
        entry = h.store.remember("Sample", "Sample note")
        steps.extend(
            [
                tool("memory__forget_memory", {"memory_id": entry["id"]}),
                reply("COMPLETE: Forgotten."),
            ]
        )
        start = await h.say("Forget my sample note.")
        assert h.result(start)["confirmation"] == "requested"
        assert h.store.read(entry["id"])["found"]
        done = await h.say("Yes")
        assert not h.store.read(entry["id"])["found"]
        assert h.result(done)["text"] == "Forgotten."
        assert done.budget.tools == 1 and done.budget.models == 2
