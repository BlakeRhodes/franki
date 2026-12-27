"""Host-owned research and foreground voice share no turn, workspace or playback file."""

import asyncio
import json

import pytest
from test_research_graph import REQUEST, SOURCES
from test_turns import echo, reply, tool, until

from franki.agent import ResponseError
from franki.research_jobs import ResearchJobs
from franki.settings import FeatureFlags
from franki.timing import TurnTiming
from franki.web_mcp import Research


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize("disconnect", [True, False])
async def test_report_survives_next_turn_and_disconnect(
    tmp_path, monkeypatch, disconnect, delegated
):
    started = asyncio.Event()
    resume = asyncio.Event()
    first = "https://example.org/first"
    second = "https://example.org/second"

    async def lookup(self, resource, query, period=None):
        return {
            "kind": resource.kind,
            "source": resource.name,
            "results": [{"title": "Study", "url": first}],
        }

    async def read(self, url, **kwargs):
        return {"url": url, "title": "Study", "text": "Trial results."}

    monkeypatch.setattr(Research, "lookup", lookup)
    monkeypatch.setattr(Research, "read", read)
    steps = iter(
        [
            tool("web__scope", {"subjects": ["Robots"]}),
            tool("web__research", {"query": "robots"}),
            tool("web__read", {"url": first}),
            tool(
                "web__analyze",
                {"findings": [{"id": 1, "finding": "One."}], "limitations": "One study."},
            ),
            tool("web__research", {"query": "replication"}),
            tool("web__read", {"url": second}),
            tool(
                "web__analyze",
                {
                    "findings": [{"id": 2, "finding": "Two."}],
                    "limitations": "",
                },
            ),
            tool("web__coverage", {"assessment": "Covered."}),
            tool(
                "files__write_section",
                {"heading": "Robots", "content": "Trial results.", "evidence_ids": [1, 2]},
            ),
            tool("files__read_draft", {}),
            tool("files__publish", {"review": "Checked." * 300}),
        ]
    )

    async def provider(messages, config, box, extra):
        if not box.workspace.graph:
            if delegated and not started.is_set():
                assert "research__prepare_report" in {t["name"] for t in box.tools}
                return tool("research__prepare_report", {})
            return reply("Fifty-six.")
        assert {s for s, _, _ in box.routes.values()} == {"web", "files"}
        started.set()
        await resume.wait()
        return next(steps)

    async with echo(tmp_path, monkeypatch, provider) as h:
        h.settings.save_research(SOURCES)
        defaults = FeatureFlags().public()
        if delegated:
            h.settings.save_feature_flags(dict.fromkeys(defaults, True))
        first_turn = await h.say(
            "Investigate robotics and deliver a study." if delegated else REQUEST
        )
        assert "queued" in h.result(first_turn)["text"]
        record = first_turn.recording.with_suffix(".research.json")
        await until(started.is_set)
        h.settings.save_feature_flags(dict.fromkeys(defaults, not delegated))
        next_turn = await h.say("Seven times eight?")
        assert h.result(next_turn)["text"] == "Fifty-six."
        status = await h.say("Is my report ready?")
        assert "still working" in h.result(status)["text"]
        if disconnect:
            h.manager.disconnect()
            h.speaker.disconnect(h.speaker.connection)
        resume.set()
        await until(lambda: json.loads(record.read_text())["status"] != "running")
        result = json.loads(record.read_text())
        assert result["status"] == "completed"
        assert result["id"] == h.result(first_turn)["research"]["id"]
        report = tmp_path / "files" / result["filename"]
        assert report.read_text().startswith("# Robots\n\n## Robots")
        assert list(report.parent.glob("*.md")) == [report]
        history = h.store.history(h.result(first_turn)["topic"]["id"], "later.wav", mask=7)
        assert result["filename"] in str(history.messages)
        assert result["id"] in str(history.messages)
        assert h.result(next_turn)["text"] == "Fifty-six."
        if not disconnect:
            await until(lambda: len(h.speech) == 4)
            assert h.speech[-1] == "Your research report is ready in Files."
        else:
            assert len(h.speech) == 3
        restored = ResearchJobs(h.settings)
        restored.restore()
        assert (
            restored.status_reply("Franki, is my report ready?")
            == "Your research report is ready in Files."
        )


async def test_unverified_research_cannot_notify_success(tmp_path, monkeypatch):
    async with echo(tmp_path, monkeypatch, [reply("Saved.")]) as h:
        h.settings.save_research(SOURCES)
        turn = await h.say(REQUEST)
        record = turn.recording.with_suffix(".research.json")
        await until(lambda: json.loads(record.read_text())["status"] == "failed")
        assert not list((tmp_path / "files").glob("*.md"))
        assert "couldn't finish" in h.result(await h.say("Report status?"))["text"]


@pytest.mark.parametrize(
    "error", [ResponseError("Context window exceeded."), RuntimeError("secret payload")]
)
async def test_report_failure_records_stage_and_only_user_safe_diagnoses(
    tmp_path, monkeypatch, error
):
    async with echo(tmp_path, monkeypatch, [error]) as h:
        h.settings.save_research(SOURCES)
        turn = await h.say(REQUEST)
        path = turn.recording
        await until(lambda: TurnTiming.read(path, research=True)["status"] == "research_failed")
        events = TurnTiming.read(path, research=True)["events"]
        assert events[0]["message"].startswith("Queued")
        failures = [e["message"] for e in events if e["level"] == "ERROR"]
        assert "Model request 1" in failures[0] and "failed" in failures[0]
        assert "Report failed · stage scope" in failures[-1]
        assert (
            "Context window exceeded." if isinstance(error, ResponseError) else "RuntimeError"
        ) in failures[-1]
        assert "secret payload" not in str(events)
