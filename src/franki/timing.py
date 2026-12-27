"""Local per-attempt latency measurements; durations use a monotonic clock."""

import asyncio
import json
import os
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from weakref import WeakValueDictionary

from franki.resources import Usage
from franki.storage import write_private

current: ContextVar["TurnTiming | None"] = ContextVar("turn_timing", default=None)

# A saved start without a matching finish (e.g. after a host restart) is history,
# never evidence of a live operation.
_live = WeakValueDictionary()
actor = ContextVar("call_actor", default="")


class TurnTiming:
    def __init__(self, recording: Path, origin: str, started: float | None = None):
        self.device_session = None
        self.speaker = None
        self.on_result = None
        self.usage = Usage()
        self.recording = recording
        self.started = perf_counter() if started is None else started
        self.saved = False
        self.feedback = None
        self.turn = None
        # Align events with the audit clock even when capture started the timer earlier.
        origin_time = datetime.now(UTC) - timedelta(seconds=perf_counter() - self.started)
        self.data = {
            "attempt": uuid4().hex,
            "recording": recording.name,
            "started_at": origin_time.isoformat(),
            "origin": origin,
            "status": "pending",
            "stages": {},
            "milestones": {},
            "metadata": {},
        }

        prefix = ".research" if origin == "background_research" else ""
        self.summary = recording.with_suffix(prefix + ".timing.json")
        self.journal = recording.with_suffix(prefix + ".events.jsonl")
        self.written = 0
        self.active = {}
        _live[self.data["attempt"]] = self

    def capture_finished(self, end_received):
        # Draft and voice detection calls precede the latency clock's origin.
        # Until the capture is accepted, these measurements exist only in memory.
        shift = end_received - self.started
        for event in self.data.get("events", ()):
            event["elapsed"] -= shift
        self.started = end_received
        self.data["started_at"] = (
            datetime.now(UTC) - timedelta(seconds=perf_counter() - end_received)
        ).isoformat()

    def live_data(self):
        now = perf_counter()
        data = dict(self.data)
        if self.usage.started is not None:
            data["metadata"] = dict(data["metadata"], resources=self.usage.diagnostics("running"))
        data["active"] = [
            {"component": component, "label": label, "seconds": now - started}
            for component, label, started in self.active.values()
        ]
        return data

    @staticmethod
    def snapshot(recording, *, research=False):
        return TurnTiming.read(recording, research=research, live=True)

    @staticmethod
    def read(recording: Path, *, research=False, events=True, live=False) -> dict | None:
        prefix = ".research" if research else ""
        try:
            data = json.loads(recording.with_suffix(prefix + ".timing.json").read_text())
            if not isinstance(data, dict):
                return None
        except (OSError, ValueError):
            return None
        if live and isinstance(data.get("attempt"), str):
            timing = _live.get(data["attempt"])
            if timing and timing.recording == recording:
                return timing.live_data()
        # Older recordings have inline events. A retry replaces both files,
        # so check the journal header before attaching any entries.
        if events and "events" not in data:
            journal = recording.with_suffix(prefix + ".events.jsonl")
            try:
                if journal.is_symlink():
                    return data
                with journal.open() as stream:
                    if json.loads(stream.readline()) == data.get("attempt"):
                        for line in stream:
                            item = json.loads(line)
                            if isinstance(item, dict):
                                data.setdefault("events", []).append(item)
            except (OSError, ValueError):
                pass  # A partial last line must not hide completed entries.
        return data

    def duration(self, name: str, seconds: float):
        item = self.data["stages"].setdefault(name, {"seconds": 0.0, "calls": 0})
        item["seconds"] += max(0.0, seconds)
        item["calls"] += 1

    def mark(self, name: str):
        self.data["milestones"].setdefault(name, max(0.0, perf_counter() - self.started))

    def event(self, component, message, level="INFO", *, call=False):
        # Only diagnostic labels and counters belong here, never a prompt or tool payload.
        events = self.data.setdefault("events", [])
        events.append(
            {
                "elapsed": perf_counter() - self.started,
                "component": component,
                "message": message,
                "level": level,
                **({"call": True} if call else {}),
            }
        )
        if self.saved:
            self._persist(summary=False)

    def quiet(self):
        if self.feedback is not None:
            self.feedback.stop(self)

    def save(self, status: str):
        self.data["status"] = status
        if self.usage.started is not None:
            self.data["metadata"]["resources"] = self.usage.diagnostics("running")
        self._persist(summary=True)

    def _persist(self, *, summary):
        try:
            if self.saved:
                previous = self.read(
                    self.recording,
                    research=self.data["origin"] == "background_research",
                    events=False,
                )
                if not previous or previous.get("attempt") != self.data["attempt"]:
                    return  # Never mix an older playback with a retry.
            else:
                write_private(self.journal, json.dumps(self.data["attempt"]) + "\n")
            if summary:
                write_private(
                    self.summary, json.dumps({k: v for k, v in self.data.items() if k != "events"})
                )
                self.saved = True
            events = self.data.get("events", ())
            if self.written < len(events):
                fd = os.open(self.journal, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
                with os.fdopen(fd, "a") as stream:
                    for event in events[self.written :]:
                        stream.write(json.dumps(event) + "\n")
                self.written = len(events)
        except OSError:
            # Diagnostics must never prevent a reply or stop a worker.
            print(f"Could not save timing for {self.recording.name}", file=sys.stderr)


@contextmanager
def stage(name: str, activity=None):
    timing = current.get()
    started = perf_counter()
    key = object()
    if timing and activity:
        timing.active[key] = (*activity, started)
    try:
        yield
    finally:
        if timing is not None:
            timing.active.pop(key, None)
            timing.duration(name, perf_counter() - started)


class CallTrace:
    """One observed call. Keep its number stable across nested and parallel calls."""

    def __init__(self, component, label, *, measure=False, timing=None):
        self.timing = timing or current.get()
        self.component = component
        self.label = label
        self.measure = measure
        self.started = perf_counter()
        if self.timing:
            self.timing.active[self] = (component, label, self.started)
            self.timing.event(component, label + " · started", call=True)

    @classmethod
    def model(cls, usage, purpose, *, measure=True):
        usage.models += 1
        label = f"Model request {usage.models} · {purpose}"
        if timing := current.get():
            meta = timing.data["metadata"]
            if meta.get("provider") and meta.get("model"):
                label += f" · {meta['provider']} / {meta['model']}"
        return cls("agent", label, measure=measure)

    @staticmethod
    def blocked_tools(usage, count, reason):
        # Names in a malformed or unadvertised batch may contain private data.
        timing = current.get()
        for _ in range(count):
            usage.tools += 1
            if timing:
                timing.event("tools", f"#{usage.tools} blocked · {reason}", "WARN", call=True)

    @classmethod
    def tool(cls, usage, name):
        role = actor.get()
        label = f"#{usage.tools} {name.replace('__', '.', 1)}"
        return cls("tools", label + (f" · {role}" if role else ""))

    def finish(self, outcome, level="INFO"):
        if not self.timing or self.timing.active.pop(self, None) is None:
            return
        elapsed = perf_counter() - self.started
        if self.measure:
            self.timing.duration("model_requests", elapsed)
        self.timing.event(
            self.component, f"{self.label} · {outcome} · {elapsed:.3f}s", level, call=True
        )

    def failed(self, error):
        if isinstance(error, asyncio.CancelledError):
            self.finish("cancelled", "WARN")
        else:
            self.finish(f"failed · {type(error).__name__}", "ERROR")

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        if error is not None:
            self.failed(error)
        else:
            self.finish("returned")


async def wait_for_voice(idle):
    if idle is None or idle.is_set():
        return
    timing = current.get()
    if timing:
        timing.event("research", "Waiting for the voice request to finish")
    with stage("voice_wait", ("research", "Waiting for the voice request")):
        await idle.wait()
    if timing:
        timing.event("research", "Voice request finished · resuming report")


def metadata(**values):
    if timing := current.get():
        timing.data["metadata"].update(values)
