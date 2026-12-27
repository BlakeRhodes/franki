"""Exercise the utilities through Franki's live MCP and permission paths."""

import json
from datetime import UTC, datetime

import pytest
from test_tool_selection import names

from franki.capabilities import Capabilities
from franki.mcp_tools import MCPRegistry
from franki.policy import UTILITY_TOOLS, Decision
from franki.settings import FeatureFlags, Settings
from franki.utilities_mcp import calculate, convert_units, count_compare, date_time, statistics


async def test_utilities_available_with_no_external_access_or_commands(tmp_path):
    settings = Settings(tmp_path)
    settings.save_tool_policy({"computer_enabled": False})
    settings.data["response"] = {
        "share_files": False,
        "share_commands": False,
        "share_memory": False,
    }
    registry = MCPRegistry(tmp_path / "memory.sqlite3", settings=settings)
    assert registry.policy.classify("utilities", "unknown") == Decision.DENY
    async with registry.open() as box:
        Capabilities(
            box,
            FeatureFlags(mcp_subagents=True, computer_specialist=True),
            None,
            settings.response,
            "Hello",
        )
        box.select_tools("Hello")
        assert {name for name in names(box) if name.startswith("utilities__")} == {
            "utilities__" + name for name in UTILITY_TOOLS
        }
        assert "computer__delegate" not in names(box)

        async def run(name, **args):
            result = json.loads(await box.call("utilities__" + name, args))
            assert result["ok"], result
            return result["result"]

        grams = await run("convert_units", value=1200, from_unit="lb", to_unit="grams")
        assert grams == {"value": "544310.844", "unit": "gram"}
        for _ in range(2):
            assert await run("calculate", expression=f"floor({grams['value']} / 8.75)") == {
                "value": "62206"
            }
        assert (await run("date_time", start="2024-02-28", days=1, timezone="UTC"))[
            "weekday"
        ] == "Thursday"
        assert (await run("statistics", values=[4, 5, 7, 20]))["median"] == "6"
        assert (await run("count_compare", text="strawberry", substring="r"))["occurrences"] == 3
        assert box.trace[-1] == {"server": "utilities", "tool": "count_compare", "ok": True}
        events = settings.audit.recent()
        assert "strawberry" not in str(events)
        assert any(e["category"] == "utilities" and e["operation"] == "calculate" for e in events)
        for name, args in [
            ("calculate", {"expression": "1/0"}),
            ("calculate", {"expression": "1+1", "path": "/tmp/test"}),
            ("convert_units", {"value": 3, "from_unit": "kg", "to_unit": "m"}),
            ("convert_units", {"value": 1, "from_unit": "inch", "to_unit": "not_a_real_unit"}),
            ("statistics", {"values": []}),
            ("statistics", {"values": [0] * 501}),
            ("date_time", {"timezone": "../other"}),
            ("count_compare", {"text": "abc", "substring": ""}),
        ]:
            assert not json.loads(await box.call("utilities__" + name, args))["ok"]
        assert (await run("calculate", expression="3+3"))["value"] == "6"


async def test_name_conflicts_cannot_substitute_external_tools(tmp_path):
    settings = Settings(tmp_path)
    spec = {
        "name": "utilities",
        "url": "http://127.0.0.1:1/mcp",
        "permissions": {"calculate": "allow"},
    }
    with pytest.raises(ValueError, match="Reserved names"):
        settings.save_mcp_servers([spec])
    settings.data["mcp_servers"] = [spec]
    registry = MCPRegistry(tmp_path / "memory.sqlite3", [spec], settings=settings)
    assert not registry.external_servers
    async with registry.open() as box:
        assert "External MCP server utilities is disabled" in box.errors[0]
        assert (
            json.loads(await box.call("utilities__calculate", {"expression": "2*3"}))["result"][
                "value"
            ]
            == "6"
        )


@pytest.mark.parametrize(
    "expression",
    [
        "open('file')",
        "__import__('os')",
        "pi.real",
        "10**999",
        "1e999",
        "(1+1)" * 105,
        "1+" * 55 + "1",
        "abs(pi,2)",
        "lambda:0",
    ],
)
def test_unsupported_expressions_fail_closed(expression):
    with pytest.raises(ValueError):
        calculate(expression)


def test_arithmetic_and_units():
    assert calculate("0.1 + 0.2")["value"] == "0.3"
    assert calculate("50 * 15%")["value"] == "7.5"
    assert calculate("ceil(sqrt(10)) + abs(-2) + 2^3")["value"] == "14"
    assert calculate("floor(pi * 2**2)")["value"] == "12"
    assert convert_units(32, "degF", "degC")["value"] == "0"
    assert convert_units(1, "cubic inches", "cm^3")["value"] == "16.387064"
    assert convert_units(60, "miles per hour", "km/h")["value"] == "96.56064"


def test_calendar_and_clock_changes():
    now = datetime.now(UTC)
    assert (
        abs((datetime.fromisoformat(date_time(timezone="UTC")["datetime"]) - now).total_seconds())
        < 5
    )
    assert date_time()["timezone"] == "local"
    kwargs = {"timezone": "America/Chicago"}
    span = date_time("2026-03-08", end="2026-03-09", **kwargs)
    assert span["calendar_days"] == 1 and span["elapsed_seconds"] == 23 * 3600
    assert (
        date_time("2026-11-01T01:30:00-06:00", to_timezone="UTC", **kwargs)["datetime"]
        == "2026-11-01T07:30:00+00:00"
    )
    for stamp in ["2026-03-08T02:15", "2026-11-01T01:30"]:
        with pytest.raises(ValueError):
            date_time(stamp, **kwargs)


def test_statistics_and_text():
    assert statistics([1, 2, 3])["sample_stdev"] == "1"
    assert statistics([1])["sample_stdev"] is None
    assert statistics([0.1, 0.2])["mean"] == "0.15"
    assert count_compare("one\ntwo", "o", "one two") == {
        "lines": 2,
        "words": 2,
        "characters": 7,
        "occurrences": 2,
        "equal": False,
    }
