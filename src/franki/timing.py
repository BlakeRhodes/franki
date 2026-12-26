"""Local per-attempt latency measurements; durations use a monotonic clock."""

import json
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from franki.resources import TaskBudget
from franki.storage import write_private

current: ContextVar["TurnTiming | None"] = ContextVar("turn_timing", default=None)


class TurnTiming:
    def __init__(self, recording: Path, origin: str, started: float | None = None):
        self.device_session = None
        self.speaker = None
        self.on_result = None
        self.budget = None
        self.recording = recording
        self.started = perf_counter() if started is None else started
        self.saved = False
        self.feedback = None
        self.background = False
        self.task_id = None
        self.job = None
        self.control_reply = self.resume_goal = None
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

    def resources(self, config):
        if self.budget is None:
            self.budget = TaskBudget(config.task_limits)
        return self.budget

    @staticmethod
    def read(recording: Path) -> dict | None:
        try:
            data = json.loads(recording.with_suffix(".timing.json").read_text())
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def duration(self, name: str, seconds: float):
        item = self.data["stages"].setdefault(name, {"seconds": 0.0, "calls": 0})
        item["seconds"] += max(0.0, seconds)
        item["calls"] += 1

    def mark(self, name: str):
        self.data["milestones"].setdefault(name, max(0.0, perf_counter() - self.started))

    def event(self, component, message, level="INFO"):
        # Only diagnostic labels and counters belong here, never a prompt or tool payload.
        events = self.data.setdefault("events", [])
        events.append(
            {
                "elapsed": perf_counter() - self.started,
                "component": component,
                "message": message,
                "level": level,
                "task": self.task_id,
            }
        )
        # Task totals live separately from this bounded history.
        if len(events) > 512:
            del events[:-512]
            self.data["truncated"] = True
        if self.saved:
            self.save(self.data["status"])

    def quiet(self):
        if self.feedback is not None:
            self.feedback.stop(self)

    def save(self, status: str):
        self.data["status"] = status
        if self.budget and self.budget.started is not None:
            self.data["metadata"]["resources"] = self.budget.diagnostics("running")
        try:
            previous = self.read(self.recording) if self.saved else None
            if previous and previous.get("attempt") != self.data["attempt"]:
                return  # An older playback must not overwrite a newer retry's measurements.
            write_private(
                self.recording.with_suffix(".timing.json"),
                json.dumps(self.data),
            )
            self.saved = True
        except OSError:
            # Diagnostics must never prevent a reply or stop a worker.
            print(f"Could not save timing for {self.recording.name}", file=sys.stderr)


@contextmanager
def stage(name: str):
    timing = current.get()
    started = perf_counter()
    try:
        yield
    finally:
        if timing is not None:
            timing.duration(name, perf_counter() - started)


def metadata(**values):
    if timing := current.get():
        timing.data["metadata"].update(values)
