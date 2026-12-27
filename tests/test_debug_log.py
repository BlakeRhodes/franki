import json
import os

from test_responses import config_body, request, route, transcript

from franki.receiver import Receiver
from franki.settings import Settings
from franki.storage import write_private
from franki.timing import CallTrace, TurnTiming, current


async def test_debug_log_reads_recording_history_errors_and_timings_without_settings(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    receiver = Receiver(tmp_path, settings=settings)
    older = transcript(tmp_path, "older.wav", "Earlier request")
    newer = transcript(tmp_path, "newer.wav", "Latest request")
    os.utime(older, (1000, 1000))
    os.utime(newer, (2000, 2000))
    write_private(
        older.with_suffix(".response.json"),
        json.dumps({"status": "error", "error": "The model did not complete a reply."}),
    )
    write_private(
        newer.with_suffix(".response.json"),
        json.dumps(
            {
                "status": "completed",
                "text": "A saved reply.",
                "tools_used": [{"server": "memory", "tool": "read_memory", "ok": True}],
            }
        ),
    )
    measured = TurnTiming(newer, "capture_end_received")
    measured.duration("topic_selection", 0.2)
    measured.save("played")
    response = await route(receiver.setup_app(), "GET", "/debug-log")(request())
    assert response.status == 200
    records = json.loads(response.body)["recordings"]
    assert [record["recording"] for record in records] == ["newer.wav", "older.wav"]
    assert records[0]["transcription"]["text"] == "Latest request"
    assert records[0]["response"]["tools_used"][0]["ok"]
    assert records[0]["timing"]["stages"]["topic_selection"]["seconds"] == 0.2
    assert records[1]["response"]["error"] == "The model did not complete a reply."
    assert "sk-test-placeholder" not in response.text
    assert settings.token not in response.text
    assert "character_prompt" not in response.text


async def test_empty_log_and_incomplete_recording_sidecars_are_readable(tmp_path):
    receiver = Receiver(tmp_path)
    handler = route(receiver.setup_app(), "GET", "/debug-log")
    assert json.loads((await handler(request())).body) == {"recordings": [], "next_offset": None}
    path = transcript(tmp_path)
    path.with_suffix(".json").write_text("interrupted JSON")
    path.with_suffix(".response.json").write_text("[]")
    records = json.loads((await handler(request())).body)["recordings"]
    assert len(records) == 1
    assert records[0]["transcription"]["status"] == "pending"
    assert records[0]["response"]["status"] == "not_configured"
    assert records[0]["speech"]["status"] == "idle"
    assert records[0]["timing"] is None


def test_long_journal_keeps_all_events_separate_from_retries_and_reports(tmp_path):
    path = tmp_path / "test.wav"
    voice = TurnTiming(path, "capture_end_received")
    voice.save("queued")
    report = TurnTiming(path, "background_research")
    report.save("research_running")
    for i in range(1500):
        report.event("web", str(i))
    assert report.journal.stat().st_mode & 0o777 == 0o600
    assert "events" not in json.loads(report.summary.read_text())
    voice.event("agent", "old attempt")
    retry = TurnTiming(path, "response_enqueued")
    retry.event("agent", "retry")
    retry.save("response_queued")
    voice.event("agent", "late playback")
    assert TurnTiming.read(path)["events"] == retry.data["events"]
    with report.journal.open("a") as stream:
        stream.write('{"elapsed":')
    assert [e["message"] for e in TurnTiming.read(path, research=True)["events"]] == [
        str(i) for i in range(1500)
    ]


async def test_debug_log_follows_active_report_beyond_first_page(tmp_path):
    from franki.responses import ResponseWorker

    settings = Settings(tmp_path)
    worker = ResponseWorker(tmp_path, settings)
    receiver = Receiver(tmp_path, responses=worker, settings=settings)
    path = transcript(tmp_path, "older.wav")
    os.utime(path, (1000, 1000))
    transcript(tmp_path, "newer.wav")
    handler = route(receiver.setup_app(), "GET", "/debug-log")
    timing = TurnTiming(path, "background_research")
    timing.save("research_running")
    job = {"recording": path.name, "id": "abc", "status": "running"}
    worker.research.jobs["abc"] = (job, None)
    token = current.set(timing)
    try:
        with CallTrace.model(timing.usage, "research subagent"):
            page = json.loads((await handler(request(query={"limit": "1"}))).body)
            assert page["next_offset"] == 1 and len(page["recordings"]) == 1
            (row,) = page["other_reports"]
            assert row["research"] == job
            live = row["research_timing"]
            assert live["events"][-1]["message"].endswith("started")
            assert live["active"][0]["label"] == "Model request 1 · research subagent"
            assert live["active"][0]["seconds"] >= 0
        page = json.loads((await handler(request(query={"offset": "1"}))).body)
        assert "other_reports" not in page
        final = page["recordings"][0]["research_timing"]
        assert not final["active"]
        assert "returned" in final["events"][-1]["message"]
        assert "active" not in TurnTiming.read(path, research=True)
    finally:
        current.reset(token)
