"""Keep one live voice request interruptible, including across spoken approvals."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from weakref import WeakValueDictionary

from franki import monitoring
from franki.advisory import correction
from franki.confirmation import CannotConfirm, PromptRequired
from franki.conversation import FRESH
from franki.policy import BUILTIN_SERVERS
from franki.resources import action_signature
from franki.shell import plan_command
from franki.transcription import TranscriptionWorker


class LiveTurn:
    def __init__(self, manager):
        self.manager = manager
        self.flags = manager.settings.feature_flags
        self.effects = set()
        self.objective = ""
        self.input_text = ""
        self.recording = ""
        self.context = None
        self.intent = None
        self.in_flight = None
        self.superseded = False

    def valid(self):
        return not self.superseded and self.manager.voice.fresh(self.timing, self.text)

    def repeated(self, server, tool, arguments):
        return action_signature(server, tool, arguments) in self.effects

    @asynccontextmanager
    async def dispatch(self, server, tool, arguments, *, read_only=False):
        targets = []
        effect = (
            server not in BUILTIN_SERVERS
            or (server == "settings" and tool in ("update", "reset"))
            or tool
            in {
                "remember_memory",
                "forget_memory",
            }
        )
        if read_only:
            effect = False
        if server == "computer" and tool != "run_command":
            effect = tool not in monitoring.TOOLS | {"inspect_process"}
        elif server == "computer":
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
            except (CannotConfirm, PromptRequired):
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
        if not turn.in_flight or getattr(turn, "generating_image", False):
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
        transcript = TranscriptionWorker.result(path)
        text = transcript.get("text", "")
        if not text or not config.ready or not self.voice.fresh(timing, text):
            return await worker.process(path, config, timing, queued)
        if self.voice.reply and (correction(text) or (not timing.chat and FRESH.match(text))):
            # A reset starts a separate turn and cannot inherit the proposed action.
            session = self.voice.session
            self.voice.reset()
            self.voice.begin(session)
            self.voice.captured(timing)
            self.voice.transcribed(timing, transcript)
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

        turn.runner.add_done_callback(finished)
        try:
            await asyncio.wait({turn.runner, turn.interrupted}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.foreground = None
