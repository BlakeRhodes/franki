"""Local Piper speech and acknowledged PCM playback on the ATOM Echo."""

import asyncio
import json
import os
import sys
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from franki import assets
from franki.retention import QUEUE_SIZE, SPEECH_LIMIT
from franki.storage import write_private
from franki.timing import TurnTiming, current, metadata, stage

VOICE = "en_US-lessac-medium"


class SpeechError(Exception):
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


class LimitedWave(wave.Wave_write):
    def writeframesraw(self, data):
        if self._datawritten + len(data) + 44 > SPEECH_LIMIT:
            raise SpeechError("error", "Spoken reply exceeds the audio size limit.")
        super().writeframesraw(data)


class PiperSpeech:
    def __init__(self, voices: Path):
        self.voices = voices
        self.voice = None

    def synthesize(self, text: str, destination: Path):
        metadata(piper_cold_start=self.voice is None, voice=VOICE)
        if self.voice is None:
            with stage("piper_load"):
                from piper_tts import PiperVoice

                self.voices.mkdir(parents=True, exist_ok=True, mode=0o700)
                assets.piper(self.voices)
                self.voice = PiperVoice.load(
                    self.voices / f"{VOICE}.onnx", download_dir=self.voices
                )
        from piper_tts import SynthesisConfig

        fd, temporary = tempfile.mkstemp(dir=destination.parent, suffix=".wav")
        os.close(fd)
        try:
            with LimitedWave(temporary) as output:
                self.voice.synthesize_wav(text, output, syn_config=SynthesisConfig(volume=0.5))
            os.replace(temporary, destination)
        finally:
            Path(temporary).unlink(missing_ok=True)


class EchoSpeaker:
    """One in-flight playback, with device acknowledgements for every chunk."""

    def __init__(self):
        self.connection = None
        self.supported = False
        self.working_sounds = False
        self.capturing = False
        self.latest_recording: str | None = None
        self.token = object()
        self.speech_id: str | None = None
        self.waiter: asyncio.Future | None = None
        self.expected: tuple[str, int | None] | None = None
        self.lock = asyncio.Lock()
        self.working = False
        self.feedback = None

    @property
    def playing(self) -> bool:
        return self.speech_id is not None

    def connect(self, connection):
        self.connection = connection
        self.supported = False
        self.working_sounds = False
        self.capturing = False
        self.token = object()

    def disconnect(self, connection):
        if self.connection is not connection:
            return
        self.connection = None
        self.supported = False
        self.working_sounds = False
        self.capturing = False
        self.token = object()
        if self.waiter is not None and not self.waiter.done():
            self.waiter.set_result({"type": "speaker_error"})

    def begin_capture(self):
        if self.feedback:
            self.feedback.stop()
        self.capturing = True
        self.token = object()

    def finish_capture(self, recording: str | None = None):
        self.capturing = False
        if recording is not None:
            self.latest_recording = recording

    def receive(self, event: dict) -> bool:
        kind = event.get("type")
        if kind == "hello":
            self.supported = event.get("playback") is True and event.get("protocol") == 2
            self.working_sounds = self.supported and event.get("working_sounds") is True
            return True
        if kind == "speaker_interrupted":
            if self.working and event.get("id") == self.speech_id and self.feedback:
                self.feedback.stop()
            return True
        if kind not in {"speaker_ready", "speaker_ack", "speaker_finished", "speaker_error"}:
            return False
        if event.get("id") != self.speech_id or self.waiter is None or self.waiter.done():
            return True
        expected_kind, expected_bytes = self.expected
        if kind == "speaker_error" or (
            kind == expected_kind
            and (expected_bytes is None or event.get("bytes") == expected_bytes)
        ):
            self.waiter.set_result(event)
        return True

    def check(self, path: Path, token: object):
        if self.connection is None:
            raise SpeechError("offline", "The device is offline. This reply was not played.")
        if token is not self.token or self.capturing or path.name != self.latest_recording:
            raise SpeechError(
                "superseded", "A newer recording replaced this reply; it was not played."
            )
        if not self.supported:
            raise SpeechError(
                "needs_firmware", "Update the ATOM Echo firmware to enable spoken replies."
            )

    async def exchange(self, send, kind: str, count: int | None = None):
        self.expected = kind, count
        self.waiter = asyncio.get_running_loop().create_future()
        try:
            await send()
            event = await asyncio.wait_for(self.waiter, timeout=10)
            if event.get("type") == "speaker_error":
                raise SpeechError("error", "Playback failed or the device disconnected.")
        finally:
            self.waiter = None
            self.expected = None

    async def play(self, path: Path, token: object, audio_path: Path):
        with wave.open(str(audio_path), "rb") as audio:
            if audio.getnchannels() != 1 or audio.getsampwidth() != 2:
                raise SpeechError("error", "Speech audio must be mono PCM16.")
            rate = audio.getframerate()
            pcm = audio.readframes(audio.getnframes())
        if not pcm or len(pcm) % 2 or not 8000 <= rate <= 48000:
            raise SpeechError("error", "Speech audio has an unsupported format.")
        if self.feedback:
            self.feedback.stop_for_reply(path)
        await self.send_pcm(path, token, rate, pcm)

    async def send_pcm(self, path, token, rate, pcm, *, working=False, announcement=False):
        delivery_started = perf_counter()

        def check():
            if not announcement:
                self.check(path, token)
            elif (
                self.connection is None
                or self.capturing
                or token is not self.token
                or not self.supported
            ):
                raise SpeechError("superseded", "A newer recording took priority.")

        async with self.lock:
            check()
            self.working = working
            connection = self.connection
            self.speech_id = uuid4().hex
            identifier = self.speech_id
            try:
                await self.exchange(
                    lambda: connection.send_json(
                        {
                            "type": "speaker_start",
                            **({"working": True} if working else {}),
                            "id": identifier,
                            "sample_rate": rate,
                            "bytes": len(pcm),
                        }
                    ),
                    "speaker_ready",
                )
                for offset in range(0, len(pcm), 1024):
                    check()
                    chunk = pcm[offset : offset + 1024]
                    await self.exchange(
                        lambda chunk=chunk: connection.send_bytes(chunk),
                        "speaker_ack",
                        offset + len(chunk),
                    )
                    if (
                        offset == 0
                        and not working
                        and not announcement
                        and (timing := current.get())
                    ):
                        timing.duration("audio_start", perf_counter() - delivery_started)
                        timing.mark("first_audio_ack")
                        timing.save("speaking")
                await self.exchange(
                    lambda: connection.send_json(
                        {
                            "type": "speaker_end",
                            "id": identifier,
                        }
                    ),
                    "speaker_finished",
                    len(pcm),
                )
            except (
                TimeoutError,
                ConnectionError,
                RuntimeError,
                SpeechError,
                asyncio.CancelledError,
            ) as error:
                try:
                    await connection.send_json({"type": "speaker_cancel", "id": identifier})
                except (ConnectionError, RuntimeError):
                    pass
                if isinstance(error, (SpeechError, asyncio.CancelledError)):
                    raise
                raise SpeechError(
                    "error",
                    "The device did not acknowledge playback. Check its connection.",
                ) from None
            finally:
                self.speech_id = None
                self.working = False


class SpeechWorker:
    def __init__(self, directory: Path, speaker: EchoSpeaker, synthesizer=None):
        self.confirmations = None
        self.speaker = speaker
        self.output = directory / "speech"
        self.output.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.synthesizer = synthesizer or PiperSpeech(directory / "voices")
        self.queue: asyncio.Queue[tuple[Path, str, object, TurnTiming, float]] = asyncio.Queue(
            QUEUE_SIZE
        )
        self.busy = False
        self.task: asyncio.Task | None = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="franki-speech")

    @staticmethod
    def sidecar(path: Path) -> Path:
        return path.with_suffix(".speech.json")

    @classmethod
    def result(cls, path: Path) -> dict:
        try:
            result = json.loads(cls.sidecar(path).read_text(encoding="utf-8"))
            if isinstance(result, dict):
                return result
        except (OSError, ValueError):
            pass
        return {"recording": path.name, "status": "idle"}

    def enqueue(self, path: Path, text: str):
        timing = current.get() or TurnTiming(path, "speech_enqueued")
        if self.queue.full():
            timing.quiet()
            if self.confirmations:
                self.confirmations.playback(timing, text, False)
                self.confirmations.settings.audit.record("capacity", "speech_queue", status="full")
            write_private(
                self.sidecar(path),
                json.dumps(
                    {
                        "status": "error",
                        "error": "Speech queue full. The written reply is available.",
                    }
                ),
            )
            return False
        timing.save("speech_queued")
        speaker = timing.speaker or self.speaker
        if path.name.startswith("browser-") and timing.speaker is None:
            # A retry or recovered recording has no authenticated browser destination.
            timing.quiet()
            write_private(self.sidecar(path), json.dumps({"status": "offline"}))
            return False
        self.queue.put_nowait((path, text, speaker.token, timing, perf_counter()))

    async def announce(self, text, ready, speaker):
        # Notifications have no recording, transcript, voice approval or latency side effects.
        token = speaker.token
        try:
            with tempfile.TemporaryDirectory(dir=self.output) as tmp:
                path = Path(tmp) / "notice.wav"
                await asyncio.get_running_loop().run_in_executor(
                    self.executor, self.synthesizer.synthesize, text, path
                )
                with wave.open(str(path), "rb") as audio:
                    rate = audio.getframerate()
                    pcm = audio.readframes(audio.getnframes())
            if not ready():
                raise SpeechError("superseded", "Foreground speech took priority.")
            await speaker.send_pcm(None, token, rate, pcm, announcement=True)
        except SpeechError:
            raise
        except Exception as error:
            raise SpeechError("error", "Could not deliver the announcement.") from error

    async def start(self):
        # Never replay old spoken replies merely because Franki restarted.
        self.task = asyncio.create_task(self.run())

    async def close(self):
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
            path, text, token, timing, queued = await self.queue.get()
            speaker = timing.speaker or self.speaker
            self.busy = True
            timing_context = current.set(timing)
            timing.duration("speech_queue", perf_counter() - queued)
            result = {"recording": path.name, "status": "synthesizing", "voice": VOICE}
            try:
                speaker.check(path, token)
                write_private(self.sidecar(path), json.dumps(result))
                timing.event("speech", "Speech synthesis started")
                output = self.output / path.name
                with stage("speech_synthesis"):
                    await asyncio.get_running_loop().run_in_executor(
                        self.executor, copy_context().run, self.synthesizer.synthesize, text, output
                    )
                timing.mark("speech_ready")
                timing.quiet()
                speaker.check(path, token)
                result.update(status="speaking", audio=output.name)
                write_private(self.sidecar(path), json.dumps(result))
                timing.event(
                    "speech",
                    "Sending audio to browser"
                    if path.name.startswith("browser-")
                    else "Sending audio to Echo",
                )
                with stage("playback"):
                    await speaker.play(path, token, output)
                if self.confirmations:
                    self.confirmations.playback(timing, text, True)
                timing.mark("playback_finished")
                result["status"] = "played"
            except Exception as error:  # noqa: BLE001 - Speech failures must preserve the written reply.
                if self.confirmations:
                    self.confirmations.playback(timing, text, False)
                result.update(
                    status=error.status if isinstance(error, SpeechError) else "error",
                    error=str(error)
                    if isinstance(error, SpeechError)
                    else "Local speech generation failed. Check the receiver terminal and Piper voice download.",
                )
                print(
                    f"Speech failed for {path.name}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
            finally:
                timing.quiet()
                try:
                    timing.mark("speech_finished")
                    write_private(self.sidecar(path), json.dumps(result))
                except OSError:
                    print(f"Could not save speech status for {path.name}", file=sys.stderr)
                timing.save(result["status"])
                current.reset(timing_context)
                self.busy = False
                self.queue.task_done()
