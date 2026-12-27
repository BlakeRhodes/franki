"""Exercise the real Deep Agents graph offline with scripted model messages."""

from contextlib import asynccontextmanager

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from test_research_graph import FULL, REQUEST, SOURCES
from test_responses import config_body
from test_turns import reply, tool

from franki import deep_research
from franki.agent import ResponseError
from franki.mcp_tools import MCPRegistry
from franki.research_graph import ResearchGraph
from franki.responses import ResponseClient
from franki.settings import Settings
from franki.timing import TurnTiming, current
from franki.web_mcp import Research


def test_method_is_opt_in_persistent_and_restricted_to_managed_reports(tmp_path):
    settings = Settings(tmp_path)
    settings.save_research(SOURCES)
    assert settings.research.report_method == "managed"
    settings.save_research({**SOURCES, "report_method": "deepagents"})
    saved = Settings(tmp_path).research
    assert saved.public()["report_method"] == "deepagents"
    assert ResearchGraph.for_request(REQUEST, saved).method == "deepagents"
    assert not ResearchGraph.for_request("What is artificial intelligence?", saved)
    assert not ResearchGraph.for_request(REQUEST, saved.model_copy(update={"share": False}))
    with pytest.raises(ValueError):
        settings.save_research({**SOURCES, "report_method": "other"})


class ScriptedModel(BaseChatModel):
    calls: list

    @property
    def _llm_type(self):
        return "test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, **kwargs):
        raise AssertionError("Use async model calls")

    async def _agenerate(self, messages, **kwargs):
        step = self.calls.pop(0)
        if isinstance(step, str):
            msg = AIMessage(content=step)
        else:
            name, args = step
            msg = AIMessage(
                content="",
                tool_calls=[{"id": f"step{len(self.calls)}", "name": name, "args": args}],
            )
        return ChatResult(generations=[ChatGeneration(message=msg)])


async def verified_calls(tmp_path, settings, client, model, native_calls):
    timing = TurnTiming(tmp_path / "recording.wav", "background_research")
    expected_models = len(model.calls) + native_calls
    token = current.set(timing)
    try:
        async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as box:
            assert await client.generate(REQUEST, settings.response, toolbox=box) == "Saved."
            assert box.workspace.status()["publication"]["verified"]
    finally:
        current.reset(token)
    assert not model.calls
    calls = [e["message"] for e in timing.data["events"] if e.get("call")]
    starts = [m for m in calls if m.startswith("Model request ") and m.endswith("started")]
    assert len(starts) == timing.usage.models == expected_models, calls
    assert not timing.active
    assert all(any(m.startswith(start[:-7] + "returned") for m in calls) for start in starts)
    return calls


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_deep_agent_delegates_and_uses_verified_publication(tmp_path, monkeypatch, provider):
    settings = Settings(tmp_path)
    settings.save_response(config_body(provider=provider))
    settings.save_research({**SOURCES, "report_method": "deepagents"})
    model = ScriptedModel(
        calls=[
            ("task", {"subagent_type": "general-purpose", "description": "Investigate the trial."}),
            ("web__read", {"url": FULL}),
            "Study results from evidence_id 1.",
            (
                "submit_report",
                {
                    "title": "AI",
                    "sections": [{"heading": "Trial", "content": "Results.", "evidence_ids": [99]}],
                },
            ),
            (
                "submit_report",
                {
                    "title": "AI",
                    "sections": [
                        {"heading": "Trial", "content": "Study results.", "evidence_ids": [1]}
                    ],
                },
            ),
            "Ready for review.",
        ]
    )

    @asynccontextmanager
    async def mocked(config):
        assert config.provider == provider
        yield model

    async def read(self, url, **kwargs):
        return {"title": "Trial", "url": url, "text": "Retrieved evidence."}

    monkeypatch.setattr(deep_research, "research_model", mocked)
    monkeypatch.setattr(Research, "read", read)
    client = ResponseClient()
    steps = iter(
        [
            tool("files__read_draft", {}),
            tool("files__publish", {"review": "Checked."}),
            reply("Saved."),
        ]
    )

    async def respond(messages, config, box, extra):
        return next(steps)

    monkeypatch.setattr(client, provider, respond)
    calls = await verified_calls(tmp_path, settings, client, model, native_calls=3)
    assert (
        sum(
            "research subagent" in m and m.startswith("Model request") and m.endswith("started")
            for m in calls
        )
        == 2
    )
    assert any("task · research supervisor · started" in m for m in calls)
    assert any("web.read · research subagent · started" in m for m in calls)
    assert sum("submit_report · research supervisor · started" in m for m in calls) == 2
    content = next((tmp_path / "files").glob("*.md")).read_text()
    assert "Study results." in content and FULL in content and "[[E" not in content


async def test_missing_evidence_cannot_publish(tmp_path, monkeypatch):
    settings = Settings(tmp_path)
    settings.save_research({**SOURCES, "report_method": "deepagents"})
    model = ScriptedModel(calls=["No evidence.", "Still missing."])

    @asynccontextmanager
    async def mocked(config):
        yield model

    monkeypatch.setattr(deep_research, "research_model", mocked)
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as box:
        with pytest.raises(ResponseError, match="No file"):
            await ResponseClient().generate(REQUEST, settings.response, toolbox=box)
    assert not list((tmp_path / "files").glob("*.md"))


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_hybrid_subjects_keep_matched_evidence_through_review(
    tmp_path, monkeypatch, provider
):
    settings = Settings(tmp_path)
    settings.save_response(config_body(provider=provider))
    settings.save_research({**SOURCES, "report_method": "hybrid"})
    assert Settings(tmp_path).research.public()["report_method"] == "hybrid"
    other = "https://example.org/replication"
    table = "https://example.org/table"
    quote = "The physical trial measured the robot's speed."
    second = "The field study measured the robot's accuracy."

    async def lookup(self, resource, query, period=None):
        return {
            "kind": resource.kind,
            "source": resource.name,
            "results": [{"title": "Study", "url": FULL}],
        }

    async def read(self, url, **kwargs):
        return {
            "title": "Study",
            "url": url,
            "text": {FULL: quote, other: second, table: "Error fell from 4 to 3."}[url],
        }

    def save(number, finding, excerpt):
        return ("record_finding", {"evidence_id": number, "finding": finding, "quote": excerpt})

    def investigate(topic):
        return ("web__research", {"query": topic})

    model = ScriptedModel(
        calls=[
            investigate("motion"),
            ("web__read", {"url": FULL}),
            save(1, "Incorrect attribution", second),
            save(1, "Trial speed", quote),
            "Done",
            investigate("motion replication"),
            ("web__read", {"url": other}),
            save(2, "Field accuracy", second),
            "Done",
            investigate("applications"),
            ("web__read", {"url": other}),
            save(1, "Borrowed from previous subject", quote),
            save(2, "Field application", second),
            ("web__read", {"url": FULL}),
            save(1, "Practical speed", quote),
            "Done",
            (
                "submit_checks",
                {
                    "decisions": [
                        {"number": 1, "verdict": "keep", "evidence_ids": [1]},
                        {"number": 2, "verdict": "keep", "evidence_ids": [2]},
                        {"number": 3, "verdict": "drop"},
                    ]
                },
            ),
            ("web__read", {"url": table}),
            ("percent_change", {"evidence_id": 3, "baseline": 4, "measured": 3}),
            "Incomplete review.",
            "Still missing a decision.",
            (
                "submit_checks",
                {
                    "decisions": [
                        {
                            "number": 2,
                            "verdict": "correct",
                            "correction": "Error fell by 25%.",
                            "evidence_ids": [3],
                        }
                    ]
                },
            ),
            "Checked.",
            (
                "submit_checks",
                {"decisions": [{"number": 1, "verdict": "keep", "evidence_ids": [2]}]},
            ),
            "Checked.",
            (
                "submit_checks",
                {"decisions": [{"number": 1, "verdict": "keep", "evidence_ids": [3]}]},
            ),
            "Checked.",
        ]
    )

    @asynccontextmanager
    async def mocked(config):
        yield model

    monkeypatch.setattr(deep_research, "research_model", mocked)
    monkeypatch.setattr(Research, "lookup", lookup)
    monkeypatch.setattr(Research, "read", read)
    client = ResponseClient()
    headings = ["Motion", "Applications", "Synthesis"]
    steps = iter(
        [
            tool("web__scope", {"subjects": headings[:2]}),
            tool(
                "web__coverage", {"assessment": "Both subjects have evidence.", "title": "Trials"}
            ),
            *[
                tool(
                    "files__write_section",
                    {
                        "heading": h,
                        "content": "Motion results. Error fell by 185%. Unsupported."
                        if h == "Motion"
                        else h + " results.",
                        "evidence_ids": [1, 2],
                    },
                )
                for h in headings
            ],
            tool("files__read_draft", {}),
            tool("files__publish", {"review": "Read all."}),
            reply("Saved."),
        ]
    )

    async def respond(messages, config, box, extra):
        graph = box.workspace.graph
        assert not graph.subject
        if (
            box.workspace.status().get("review_complete")
            and not box.workspace.status()["publication"]
        ):
            assert graph.actions(box.workspace.status()) == {"files__publish"}
        if graph.actions(box.workspace.status()) == {"web__coverage"}:
            assert [f["finding"] for f in graph.findings] == [
                "Trial speed",
                "Field accuracy",
                "Field application",
                "Practical speed",
            ]
            assert graph.findings[0]["excerpt"] == quote
            assert not graph.passages and not graph.active_ids
            assert not graph.progress()["subject_limits"]
        if box.workspace.status().get("missing") == headings:
            assert "Trial speed" in str(messages) and "Practical speed" not in str(messages)
        return next(steps)

    monkeypatch.setattr(client, provider, respond)
    calls = await verified_calls(tmp_path, settings, client, model, native_calls=8)
    assert any("record_finding · hybrid researcher · started" in m for m in calls)
    assert any("percent_change · fact checker · started" in m for m in calls)
    assert any("submit_checks · fact checker · started" in m for m in calls)
    text = next((tmp_path / "files").glob("*.md")).read_text()
    assert FULL in text and other in text and "## Synthesis" in text
    assert "Motion results." in text and "Error fell by 25%." in text
    assert "185%" not in text and "Unsupported." not in text
    assert table in text.split("## Synthesis")[1]
