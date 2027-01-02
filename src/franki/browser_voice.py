"""Best-effort local draft transcripts for the browser microphone."""

import asyncio
import tempfile
from pathlib import Path

from franki.listening import RATE
from franki.timing import CallTrace


class BrowserVoice:
    """Keep draft inference out of the agent and return completed turns to their own tab."""

    def __init__(self, socket, worker, wav_bytes):
        self.socket = socket
        self.worker = worker
        self.wav_bytes = wav_bytes
        self.task = None
        self.next_sample = 0

    async def report(self, recording, kind, result):
        if self.socket.closed:
            return
        # Only displayable fields from sidecars, never tool arguments or live prompts.
        event = {key: result[key] for key in ("status", "text", "error", "images") if key in result}
        try:
            async with asyncio.timeout(1):
                await self.socket.send_json({"type": kind, "recording": recording, **event})
        except (ConnectionError, TimeoutError, RuntimeError):
            pass  # A tab closing must not disrupt the shared workers.

    def begin(self, timing=None):
        self.stop()
        self.timing = timing
        self.next_sample = 3 * RATE

    def update(self, pcm):
        count = len(pcm) // 2
        if count < self.next_sample or self.task and not self.task.done():
            return
        self.next_sample = count + 3 * RATE
        # Bound draft work on long prompts. The final transcript uses the full recording.
        recent = bytes(memoryview(pcm)[-30 * RATE * 2 :])
        self.task = asyncio.create_task(self.preview(recent, self.timing))

    def stop(self):
        if self.task:
            self.task.cancel()
            self.task = None

    def transcribe(self, pcm):
        # Cleanup belongs to the thread, even if recording ends during inference.
        with tempfile.TemporaryDirectory(dir=self.worker.directory) as directory:
            path = Path(directory) / "draft.wav"
            path.write_bytes(self.wav_bytes(pcm))
            return self.worker.transcriber.transcribe(path)["text"]

    async def preview(self, pcm, timing):
        try:
            with CallTrace("stt", "Whisper browser draft", timing=timing):
                text = await asyncio.get_running_loop().run_in_executor(
                    self.worker.executor, self.transcribe, pcm
                )
            if text:
                await self.socket.send_json({"type": "draft", "text": text})
        except Exception:  # noqa: BLE001 - Drafts must not interrupt the actual recording.
            return
