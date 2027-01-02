"""Monitor readings, access boundaries and live Chat behavior."""

import json
import os
from unittest.mock import AsyncMock, Mock

import pytest
from test_browser_chat import chat, send
from test_browser_voice import host  # noqa: F401
from test_orchestration import use_model
from test_turns import reply, tool

from franki import monitoring
from franki.mcp_tools import MCPRegistry


def test_linux_counters_and_missing_readings(tmp_path, monkeypatch):
    monkeypatch.setattr(monitoring, "PROC", tmp_path)
    monkeypatch.setattr(monitoring, "SYS", tmp_path)
    (tmp_path / "meminfo").write_text("MemTotal: 8388608 kB\nMemAvailable: 2621440 kB\n")
    (tmp_path / "stat").write_text("cpu 100 0 10 900 30 0 0 0 100 0\n")
    assert monitoring.cpu_ticks() == (1040, 930)

    def advance(_):
        (tmp_path / "stat").write_text("cpu 120 0 15 970 35 0 0 0 120 0\n")

    monkeypatch.setattr(monitoring.time, "sleep", advance)
    result = monitoring.status(tmp_path)
    assert result["cpu_busy_percent"] == 25
    assert result["ram_available_gib"] == 2.5
    assert "uptime_seconds" not in result and "interfaces_up" not in result
    assert "unavailable" in monitoring.describe(result, ["uptime"])


def test_program_totals_do_not_include_paths_or_recycled_pids(tmp_path, monkeypatch):
    monkeypatch.setattr(monitoring, "PROC", tmp_path)
    for pid in ("123", "456"):
        folder = tmp_path / pid
        folder.mkdir()
        (folder / "exe").symlink_to("/private/path/example")
        (folder / "cmdline").write_text("private argument")
        fields = ["0"] * 22
        fields[11], fields[12], fields[19], fields[21] = "5", "2", "55", "1024"
        (folder / "stat").write_text(pid + " (a ) secret) " + " ".join(fields))
    (tmp_path / "999").mkdir()
    assert monitoring.processes()["123", 55] == ("example", 7, 1024)
    result = monitoring.busiest("memory")
    assert result["programs"] == {"example": 2 * os.sysconf("SC_PAGE_SIZE") / 1024}
    assert "private" not in str(result) and "secret" not in str(result)
    samples = iter(
        [
            {("1", 1): ("old", 7, 123), ("2", 1): ("steady", 5, 1)},
            {("1", 2): ("new", 100, 456), ("2", 1): ("steady", 5 + os.sysconf("SC_CLK_TCK"), 1)},
        ]
    )
    monkeypatch.setattr(monitoring, "processes", lambda: next(samples))
    monkeypatch.setattr(monitoring.time, "sleep", lambda _: None)
    monkeypatch.setattr(monitoring.time, "monotonic", iter([1, 2]).__next__)
    assert monitoring.busiest("cpu")["programs"] == {"steady": 100}


async def test_startup_disabled_or_unaudited(tmp_path):
    monitor = monitoring.Monitor(tmp_path)
    monitor.sample = AsyncMock()
    settings = Mock(computer_enabled=False)
    await monitor.startup(settings)
    settings.audit.record.assert_not_called()
    settings.computer_enabled = True
    settings.audit.record.return_value = False
    await monitor.startup(settings)
    monitor.sample.assert_not_awaited()
    check = await monitor.report("system_status", when="startup")
    assert "No Franki startup" in check["summary"] and "now" not in check


async def test_chat_fresh_and_startup(host, monkeypatch):  # noqa: F811
    monitor = host.receiver.responses.monitor
    fetch = Mock(side_effect=[{"disks": {}, "cpu_busy_percent": n} for n in (1, 25, 72)])
    monkeypatch.setattr(monitoring, "status", fetch)
    monkeypatch.setattr(
        monitoring, "processes", lambda: pytest.fail("unexpected process inspection")
    )
    await monitor.startup(host.receiver.settings)
    async with await chat(host) as ws:
        first = await send(ws, text="Check CPU usage at startup.", new_chat=True)
        assert "1% busy" in first["text"] and fetch.call_count == 1
        comparison = await send(
            ws, text="How has CPU and RAM changed since startup?", new_chat=True
        )
        assert "1% busy" in comparison["text"] and "25% busy" in comparison["text"]
        assert "unavailable" in comparison["text"]
        fresh = await send(ws, text="Check CPU usage.")
        assert "72% busy" in fresh["text"] and fetch.call_count == 3
        row = host.store.one(
            "select * from exchanges where conversation_id=?", first["conversation_id"]
        )
        assert (
            "computer__system_status" in row["activity"]
            and "cpu_busy_percent" not in row["activity"]
        )
        host.receiver.settings.data["computer_enabled"] = False
        assert "disabled" in (await send(ws, text="Check my system status."))["text"]
        assert fetch.call_count == 3
    host.model.generate.assert_not_awaited()


async def test_inventory_and_process_access(tmp_path, monkeypatch):
    registry = MCPRegistry(tmp_path / "memory.sqlite3")
    monkeypatch.setattr(monitoring, "busiest", lambda by: {"summary": by})
    async with registry.open() as box:
        box.request = "Check the OS, CPU and disk on my computer"
        assert "computer__top_processes" not in box._eligible()
        assert not json.loads(await box.call("computer__top_processes", {}))["ok"]
        assert not json.loads(await box.call("computer__discover_system", {"path": "/"}))["ok"]
        inventory = json.loads(await box.call("computer__discover_system", {}))["result"]
        assert inventory["now"]["kernel"] and str(tmp_path) not in str(inventory)
        box.request = "Which programs are using the most RAM?"
        assert (
            json.loads(await box.call("computer__top_processes", {"by": "memory"}))["result"][
                "summary"
            ]
            == "memory"
        )


@pytest.mark.parametrize("private", [False, True])
async def test_agent_reads_current_data_with_sharing_controls(host, monkeypatch, private):  # noqa: F811
    host.receiver.settings.data["response"]["share_commands"] = not private
    monkeypatch.setattr(
        monitoring, "status", lambda _: {"disks": {}, "ram_available_gib": 12, "ram_total_gib": 16}
    )
    model = use_model(host, [tool("computer__system_status", {}), reply("Yes.")])
    async with await chat(host) as ws:
        answer = await send(
            ws,
            text="Give me a breakdown of current RAM usage on this system in GiB.",
            new_chat=True,
        )
    if private:
        assert model.await_count == 1 and "12 of 16" in answer["text"]
    else:
        assert "ram_available_gib" in str(model.await_args.args[0]) and answer["text"] == "Yes."


@pytest.mark.parametrize(
    "question",
    [
        "Set up a Kotlin development environment",
        "Inspect the server",
        "What did you find?",
        "What is your status?",
        "Check my memory settings",
        "Show CPU usage and create a report",
    ],
)
def test_leave_other_tasks_alone(question):
    assert not monitoring.direct_request(question)


@pytest.mark.parametrize("prefix", ["", "Using only your read-only monitoring tools, "])
async def test_capacity_question_gets_new_evidence_before_reasoning(host, monkeypatch, prefix):  # noqa: F811
    numbers = iter([24, 3])
    monkeypatch.setattr(
        monitoring,
        "status",
        lambda _: {"disks": {}, "ram_available_gib": next(numbers), "ram_total_gib": 32},
    )
    async with await chat(host) as ws:
        first = await send(ws, text="Check RAM usage.", new_chat=True)
        assert "24 of 32" in first["text"]
        await send(ws, text=prefix + "Do we have at least 8 GiB of RAM free now?")
        prompt = host.model.generate.await_args.args[0]
        assert "current_host_resources" in prompt and '"ram_available_gib": 3' in prompt


@pytest.mark.parametrize(
    ("question", "metric"),
    [
        ("Which programs are using the most CPU?", "cpu"),
        ("Which programs are using the most RAM?", "memory"),
        ("What's taking up the most memory?", "memory"),
        ("Show the top processes by CPU", "cpu"),
    ],
)
def test_select_program_metric(question, metric):
    assert monitoring.direct_request(question) == ("top_processes", {"by": metric})
    assert monitoring.requested("top_processes", question)
