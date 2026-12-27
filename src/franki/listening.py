"""Find the end of a tapped utterance in the existing local PCM stream."""

import asyncio
from time import perf_counter

import numpy as np

RATE = 16_000
CHECK_INTERVAL = 3_072  # Six 32 ms Silero frames.
WINDOW = RATE * 4
QUIET = int(RATE * 2.4)  # With the check interval, about 2.5 s after speech.
START_TIMEOUT = RATE * 6


def speech_end(pcm):
    """Return the last voiced sample in the window, without transcription."""
    from faster_whisper.vad import get_speech_timestamps

    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    spans = get_speech_timestamps(
        samples,
        sampling_rate=RATE,
        min_speech_duration_ms=100,
        min_silence_duration_ms=300,
        speech_pad_ms=0,
    )
    return spans[-1]["end"] if spans else None


class TapEndpoint:
    """One detector per tap. Measure silence in received audio, never network delays."""

    def __init__(self, timing=None):
        self.timing = timing
        self.next_check = CHECK_INTERVAL
        self.last_voice = None
        self.reason = None
        self.failed = False

    async def should_finish(self, pcm):
        length = len(pcm) // 2
        if self.reason or self.failed or length < self.next_check:
            return False
        self.next_check = length + CHECK_INTERVAL
        start = max(0, length - WINDOW)
        started = perf_counter()
        try:
            end = await asyncio.to_thread(speech_end, pcm[start * 2 :])
        except Exception:  # noqa: BLE001 - Manual stop and the Echo time limit still work.
            self.failed = True
            return False
        finally:
            if self.timing:
                result = "failed" if self.failed else "returned"
                self.timing.event(
                    "stt",
                    f"Silero voice detection · {result} · {perf_counter() - started:.3f}s",
                    "WARN" if self.failed else "INFO",
                    call=True,
                )
        if end is not None:
            self.last_voice = max(self.last_voice or 0, start + end)
        if self.last_voice is None:
            if length >= START_TIMEOUT:
                self.reason = "No speech detected"
        elif length - self.last_voice >= QUIET:
            self.reason = "Pause after speech"
        return self.reason is not None
