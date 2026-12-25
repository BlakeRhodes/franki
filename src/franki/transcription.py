"""Local Whisper transcription; audio is never sent to a remote service."""

import asyncio
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from time import perf_counter

from franki import assets
from franki.retention import QUEUE_SIZE
from franki.storage import write_private
from franki.timing import TurnTiming, current, metadata, stage

MODEL = "small.en"


class Transcriber:
    def __init__(self, model_directory: Path):
        self.model_directory = model_directory
        self.model = None

    def transcribe(self, path: Path) -> dict:
        metadata(whisper_cold_start=self.model is None, transcription_model=MODEL)
        if self.model is None:
            with stage("whisper_load"):
                from faster_whisper import WhisperModel

                self.model_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                # Weights download once. Audio stays on the host; subsequent runs use
                # the cached model. CPU/int8 also works without a CUDA installation.
                self.model = WhisperModel(
                    str(assets.whisper(self.model_directory)),
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=min(8, os.cpu_count() or 1),
                    local_files_only=True,
                )
        segments, info = self.model.transcribe(
            str(path),
            language="en",
            beam_size=5,
            vad_filter=True,
            vad_parameters={"min_speech_duration_ms": 100, "min_silence_duration_ms": 300},
            condition_on_previous_text=False,
        )
        # Inference runs while consuming this generator, not in transcribe().
        parts = [
            {"start": segment.start, "end": segment.end, "text": segment.text.strip()}
            for segment in segments
            if segment.text.strip()
        ]
        text = " ".join(part["text"] for part in parts)
        return {
            "recording": path.name,
            "status": "completed" if text else "no_speech",
            "text": text,
            "language": info.language,
            "model": MODEL,
            "segments": parts,
        }


class TranscriptionWorker:
    def __init__(self, directory: Path, transcriber=None, on_transcribed=None):
        self.directory = directory
        self.recordings = directory / "recordings"
        self.transcriber = transcriber or Transcriber(directory / "models")
        self.confirmations = None
        self.on_transcribed = on_transcribed
        self.queue: asyncio.Queue[tuple[Path, TurnTiming, float]] = asyncio.Queue(QUEUE_SIZE)
        self.busy = False
        self.task: asyncio.Task | None = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="franki-stt")

    @staticmethod
    def result(path: Path) -> dict:
        try:
            result = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            if isinstance(result, dict):
                return result
        except (OSError, ValueError):
            pass
        return {"recording": path.name, "status": "pending", "text": ""}

    def enqueue(self, path: Path):
        if self.queue.full():
            return False
        self.queue.put_nowait(self.prepare(path))
        return True

    def prepare(self, path):
        write_private(
            path.with_suffix(".json"),
            json.dumps({"recording": path.name, "status": "pending", "text": ""}),
        )
        timing = current.get() or TurnTiming(path, "transcription_enqueued")
        timing.save("transcription_queued")
        return path, timing, perf_counter()

    async def start(self):
        self.task = asyncio.create_task(self.run())
        for path in sorted(self.recordings.glob("*.wav")):
            if self.result(path).get("status") not in {"completed", "no_speech", "expired"}:
                await self.queue.put(self.prepare(path))

    async def close(self):
        # Finish queued work before shutdown; killing the process leaves WAVs
        # intact and unfinished transcripts are picked up on the next start.
        await self.queue.join()
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        self.executor.shutdown(wait=True, cancel_futures=True)

    async def run(self):
        while True:
            path, timing, queued = await self.queue.get()
            self.busy = True
            context = current.set(timing)
            timing.duration("transcription_queue", perf_counter() - queued)
            status = "transcription_error"
            try:
                write_private(
                    path.with_suffix(".json"),
                    json.dumps({"recording": path.name, "status": "transcribing", "text": ""}),
                )
                timing.event("stt", "Transcription started")
                with stage("transcription"):
                    result = await asyncio.get_running_loop().run_in_executor(
                        self.executor, copy_context().run, self.transcriber.transcribe, path
                    )
                write_private(
                    path.with_suffix(".txt"), result["text"] + ("\n" if result["text"] else "")
                )
                write_private(path.with_suffix(".json"), json.dumps(result, ensure_ascii=False))
                timing.mark("transcription_ready")
                status = "transcription_" + result["status"]
                if timing.on_result:
                    await timing.on_result(path.name, "transcript", result)
                print(f"Transcription {result['status']}: {path.name}", flush=True)
                if self.confirmations:
                    self.confirmations.transcribed(timing, result)
                if (
                    self.on_transcribed is not None
                    and self.on_transcribed(path) is False
                    and self.confirmations
                ):
                    self.confirmations.reset()
            except Exception as error:  # noqa: BLE001 - Isolate inference failures from capture.
                if self.confirmations:
                    self.confirmations.transcribed(timing, {})
                print(
                    f"Transcription failed for {path.name}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                try:
                    write_private(
                        path.with_suffix(".json"),
                        json.dumps(
                            {
                                "recording": path.name,
                                "status": "error",
                                "text": "",
                                "error": "Local transcription failed. See the receiver terminal for details and restart Franki to retry.",
                            }
                        ),
                    )
                except OSError:
                    print(f"Could not save transcription status for {path.name}", file=sys.stderr)
            finally:
                if status == "transcription_error":
                    timing.mark("transcription_ready")
                if status != "transcription_completed" or self.on_transcribed is None:
                    timing.quiet()
                timing.save(status)
                current.reset(context)
                self.busy = False
                self.queue.task_done()
