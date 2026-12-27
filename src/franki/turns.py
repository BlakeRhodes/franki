"""Keep one live voice request interruptible, including across spoken approvals."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from weakref import WeakValueDictionary

from franki import papers
from franki.confirmation import CannotConfirm
from franki.resources import action_signature
from franki.shell import plan_command
from franki.transcription import TranscriptionWorker

# Only known side-effect-free operations may be repeated for verification.
OBSIDIAN_READS = frozenset(
    [
        "get_active_file",
        "get_vault_file",
        "get_vault_files",
        "get_vault_file_partial",
        "get_file_info",
        "get_note_outline",
        "get_note_properties",
        "get_note_property",
        "get_vault_tree",
        "list_vault_files",
        "list_vault_folders",
        "search_files_by_name",
        "search_vault_simple",
        "search_vault_smart",
        "get_canvas",
        "get_backlinks",
        "get_outgoing_links",
        "list_tasks",
        "get_files_by_tag",
        "list_tags",
    ]
)


class LiveTurn:
    def __init__(self, manager):
        self.manager = manager
        self.flags = manager.settings.feature_flags
        self.effects = set()
        self.in_flight = None
        self.workspace = None
        self.superseded = False

    def release(self):
        if not self.workspace or self.workspace.closed:
            return
        try:
            self.workspace.close()
            papers.collect(self.manager.settings.directory, finished=self.workspace.key)
        except (OSError, sqlite3.Error):
            self.manager.settings.audit.record("service", "cleanup", status="failed")

    def valid(self):
        return not self.superseded and self.manager.voice.fresh(self.timing, self.text)

    def repeated(self, server, tool, arguments):
        return action_signature(server, tool, arguments) in self.effects

    @asynccontextmanager
    async def dispatch(self, server, tool, arguments):
        targets = []
        effect = server not in {"computer", "docs", "memory", "web", "files"} or tool in {
            "remember_memory",
            "forget_memory",
        }
        if server == "obsidian" and self.flags.obsidian_specialist and tool in OBSIDIAN_READS:
            effect = False
        if server == "computer":
            plan = plan_command(**arguments)
            targets = [str(Path(p).resolve()) for p in plan.state["targets"]]
            effect = plan.destructive or bool(targets)
        digest = action_signature(server, tool, arguments)
        if digest in self.effects or digest == self.in_flight:
            raise CannotConfirm
        async with self.manager.lock_paths(targets):
            if not self.valid():
                raise CannotConfirm
            if self.in_flight:
                raise CannotConfirm
            if effect or server == "computer":
                self.in_flight = digest
            try:
                yield
            except CannotConfirm:
                effect = False
                raise
            finally:
                # Even unsuccessful commands can have changed their targets.
                if effect:
                    self.effects.add(digest)
                self.in_flight = None


class VoiceTurns:
    def __init__(self, settings, voice):
        self.settings, self.voice = settings, voice
        self.foreground = None
        self.running = set()
        self.locks = WeakValueDictionary()
        directory = settings.directory
        if (directory / "research").exists():
            # Preserve drafts and paper references from pre-upgrade checkpoints.
            legacy = directory / "tasks.sqlite3"
            try:
                active = set()
                if legacy.exists():
                    with closing(
                        sqlite3.connect(legacy.resolve().as_uri() + "?mode=ro", uri=True)
                    ) as db:
                        active = {
                            json.loads(row[0]).get("workspace")
                            for row in db.execute("SELECT data FROM tasks")
                        }
                papers.collect(directory, active=active)
            except (OSError, sqlite3.Error, ValueError, AttributeError):
                settings.audit.record("service", "cleanup", status="failed")

    @asynccontextmanager
    async def lock_paths(self, targets):
        held = []
        try:
            for path in sorted(set(targets)):
                lock = self.locks.setdefault(path, asyncio.Lock())
                await lock.acquire()
                held.append(lock)
            yield
        finally:
            for lock in reversed(held):
                lock.release()

    def new_capture(self):
        turn = self.foreground
        if not turn or turn.runner.done() or turn.interrupted.done():
            return
        turn.superseded = True
        turn.timing.quiet()
        turn.interrupted.set_result(None)
        # Let an already dispatched command finish under its path locks. The
        # previous turn cannot issue another call or speak over the new one.
        if not turn.in_flight:
            turn.runner.cancel()

    def disconnect(self, session=None):
        if self.foreground and (session is None or self.foreground.session is session):
            self.new_capture()

    async def close(self):
        self.disconnect()
        for task in self.running:
            task.cancel()
        if self.running:
            await asyncio.gather(*self.running, return_exceptions=True)

    async def run(self, worker, path, config, timing, queued):
        text = TranscriptionWorker.result(path).get("text", "")
        if not text or not config.ready or not self.voice.fresh(timing, text):
            return await worker.process(path, config, timing, queued)
        turn = self.voice.original.turn if self.voice.reply else None
        if turn:
            timing.usage = turn.timing.usage
        else:
            turn = LiveTurn(self)
            turn.flags = getattr(timing, "flags", turn.flags)
        self.foreground = timing.turn = turn
        turn.timing, turn.text, turn.session = timing, text, self.voice.session
        turn.interrupted = asyncio.get_running_loop().create_future()
        turn.runner = asyncio.create_task(worker.process(path, config, timing, queued))
        self.running.add(turn.runner)

        def finished(task):
            self.running.discard(task)
            worker.queued.discard(path)
            if not task.cancelled() and task.exception() is not None:
                timing.quiet()
                timing.event("agent", "Worker could not finish request", "ERROR")
                self.settings.audit.record("service", "response", status="failed")
            if getattr(self.voice.original, "turn", None) is not turn:
                turn.release()

        turn.runner.add_done_callback(finished)
        try:
            await asyncio.wait({turn.runner, turn.interrupted}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.foreground = None
