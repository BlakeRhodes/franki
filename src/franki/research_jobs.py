"""Host-owned report runs. A voice connection is a notification destination only."""

import asyncio
import json
import re
import sqlite3
from contextvars import Context
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4

from franki import papers
from franki.agent import ResponseError
from franki.storage import write_private
from franki.timing import TurnTiming, current, wait_for_voice

# An explicitly sequenced local step stays on the original conversation turn.
FOLLOW_UP = re.compile(
    r"\s+(?:and\s+)?then\s+(?=(?:save|add|append|copy|put|update|file|organize|store)\b.*\b(?:vault|obsidian|notes?)\b)",
    re.IGNORECASE,
)
STATUS = re.compile(
    r"(?:frank\w*[, ]+)?(?:is (?:my|the) (?:research )?report (?:ready|done|finished)"
    r"|(?:what(?:'s| is) the )?(?:status of (?:my|the) (?:report|research)|research status|report status)"
    r"|how(?:'s| is) (?:my|the) (?:report|research)(?: going)?)\s*[?.!]*",
    re.IGNORECASE,
)


class ResearchJobs:
    def __init__(self, settings):
        self.settings = settings
        self.jobs = {}
        self.tasks = set()
        self.recent = []
        self.active_graph = None
        self.slot = asyncio.Lock()
        self.notify = None
        self.idle = asyncio.Event()
        self.idle.set()

    def restore(self):
        # Do not replay interrupted work, which may have incurred provider charges.
        for path in (self.settings.directory / "recordings").glob("*.research.json"):
            try:
                if path.is_symlink():
                    continue
                record = json.loads(path.read_text())
                if not isinstance(record, dict) or not all(
                    isinstance(record.get(k), str) for k in ("id", "status", "started", "recording")
                ):
                    continue
                if record["status"] in {"running", "queued", "stopping"}:
                    record.update(status="interrupted", finished=datetime.now(UTC).isoformat())
                    write_private(path, json.dumps(record))
                self.recent.append((path, record))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        self.recent.sort(key=lambda item: item[1].get("started", ""), reverse=True)
        del self.recent[5:]

    def public(self):
        self.recent = [(p, r) for p, r in self.recent if p.exists()]
        records = [dict(record) for record, _ in self.jobs.values()]
        for record in records:
            if record["status"] == "running" and self.active_graph and self.active_graph.last_stage:
                record["stage"] = self.active_graph.last_stage.value
        return records + [dict(r) for _, r in self.recent]

    def cancel(self, identifier):
        if identifier not in self.jobs:
            return False
        record, task = self.jobs[identifier]
        if record["status"] != "stopping":
            record["status"] = "stopping"
            # Let a just-submitted coroutine enter its cleanup block first.
            asyncio.get_running_loop().call_soon(task.cancel)
        return True

    def status_reply(self, text):
        if not STATUS.fullmatch(text.strip()):
            return None
        records = self.public()
        if not records:
            return "I don't have a recent research request."
        return self.message(records[0])

    @staticmethod
    def message(record):
        if record["status"] == "completed":
            if record.get("follow_up"):
                return "Your research report is ready in Files. Ask me to continue with the note update when you're ready."
            return "Your research report is ready in Files."
        if record["status"] in {"queued", "running"}:
            return (
                "Your report is queued."
                if record["status"] == "queued"
                else "I'm still working on your report."
            )
        if record["status"] == "stopping":
            return "I'm stopping your research request."
        if record["status"] == "cancelled":
            return "Your research request was cancelled."
        if record["status"] == "interrupted":
            return "Your research request was interrupted."
        return "I couldn't finish your research report. Check the debug log."

    def submit(self, path, registry, graph, execute, destination, title, *, follow_up=False):
        identifier = uuid4().hex[:10]
        timing = TurnTiming(path, "background_research")
        record = {
            "id": identifier,
            "title": title,
            "method": registry.policy.web.report_method,
            "recording": path.name,
            "status": "queued",
            "started": timing.data["started_at"],
        }
        if follow_up:
            record["follow_up"] = True
        sidecar = path.with_suffix(".research.json")
        write_private(sidecar, json.dumps(record))
        config = registry.policy.privacy
        timing.data["metadata"].update(
            report_id=identifier,
            method=record["method"],
            provider=config.provider,
            model=config.model,
        )
        method = {
            "managed": "Franki research graph",
            "hybrid": "Hybrid",
            "deepagents": "LangChain Deep Research",
        }
        timing.event("research", f"Queued · {method.get(record['method'], record['method'])}")
        timing.save("research_queued")
        task = asyncio.create_task(
            self.run(sidecar, timing, record, registry, graph, execute, destination),
            name=f"research-{identifier}",
            context=Context(),
        )
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        self.jobs[identifier] = (record, task)
        return dict(record)

    async def run(self, path, timing, record, registry, graph, execute, destination):
        token = current.set(timing)
        status = "failed"
        workspace = None
        failure = "No verified report was published."
        try:
            if self.slot.locked():
                timing.event("research", "Waiting for the previous report")
            async with self.slot:
                await wait_for_voice(self.idle)
                if record["status"] == "stopping":
                    raise asyncio.CancelledError
                record["status"] = "running"
                write_private(path, json.dumps(record))
                timing.usage.start()
                timing.save("research_running")
                timing.event(
                    "research", f"Started after {perf_counter() - timing.started:.2f}s in queue"
                )

                def valid():
                    return (
                        record["status"] == "running"
                        and self.settings.response == registry.policy.privacy
                        and self.settings.research == registry.policy.web
                    )

                if not valid():
                    raise ResponseError("Research settings changed.")
                async with registry.open(is_current=valid, background=True) as box:
                    workspace = box.workspace
                    box.foreground_idle = self.idle
                    self.active_graph = workspace.graph = graph
                    try:
                        await execute(box)
                    finally:
                        self.active_graph = None
        except asyncio.CancelledError:
            status = "cancelled" if record["status"] == "stopping" else "interrupted"
        except Exception as exc:  # noqa: BLE001 - Never include provider payloads in events.
            failure = str(exc) if isinstance(exc, ResponseError) else type(exc).__name__
        finally:
            current.reset(token)
            if workspace:
                publication = workspace.data.get("publication")
                if publication and publication.get("verified"):
                    record["filename"] = publication["filename"]
                    status = "completed"
                try:
                    papers.collect(self.settings.directory, finished=workspace.key)
                except (OSError, sqlite3.Error):
                    self.settings.audit.record("service", "cleanup", status="failed")
            record.update(status=status, finished=datetime.now(UTC).isoformat())
            phase = f" · stage {graph.last_stage.value}" if graph.last_stage else ""
            detail = f" · {failure}" if status == "failed" else ""
            level = "INFO" if status == "completed" else "ERROR" if status == "failed" else "WARN"
            timing.event(
                "research",
                f"Report {status}{phase} · {perf_counter() - timing.started:.2f}s total{detail}",
                level,
            )
            timing.usage.stop()
            timing.data["metadata"]["resources"] = timing.usage.diagnostics(status)
            timing.save("research_" + status)
            try:
                write_private(path, json.dumps(record))
            except OSError:
                self.settings.audit.record("service", "research", status="failed")
            self.recent.insert(0, (path, record))
            del self.recent[5:]
            self.jobs.pop(record["id"], None)
        if self.notify:
            token = current.set(timing)
            try:
                await self.notify(dict(record), self.message(record), destination)
            except Exception as exc:  # noqa: BLE001 - The published result remains available.
                timing.event("research", f"Notification failed · {type(exc).__name__}", "WARN")
            finally:
                current.reset(token)

    async def close(self):
        await asyncio.sleep(0)  # Allow newly submitted jobs to enter their cleanup blocks.
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
