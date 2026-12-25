"""Short, interruptible foreground cues. No synthesis, recording, or model calls."""

import asyncio
import random
import sys
import wave
from array import array
from collections import deque
from functools import lru_cache
from pathlib import Path
from time import perf_counter

from franki.speech import SpeechError

CLIPS = tuple(sorted(Path(__file__).with_name("grumbles").glob("*.wav")))
INTERVALS = {"often": (4, 7), "normal": (6, 12), "occasionally": (12, 22)}
DEFAULTS = {"enabled": True, "volume": 40, "delay": 3, "frequency": "normal"}


def validate(values):
    if (
        not isinstance(values, dict)
        or values.keys() != DEFAULTS.keys()
        or type(values["enabled"]) is not bool
        or type(values["volume"]) is not int
        or not 0 <= values["volume"] <= 100
        or type(values["delay"]) is not int
        or not 1 <= values["delay"] <= 30
        or not isinstance(values["frequency"], str)
        or values["frequency"] not in INTERVALS
    ):
        raise ValueError("Check the working sound settings.")
    return values.copy()


@lru_cache(maxsize=32)
def clip_audio(path, volume):
    with wave.open(str(path), "rb") as clip:
        if clip.getsampwidth() != 2 or clip.getnchannels() != 1:
            raise ValueError("Invalid working sound.")
        samples = array("h", clip.readframes(clip.getnframes()))
        if sys.byteorder == "big":
            samples.byteswap()
        scaled = array("h", (round(x * volume / 100) for x in samples))
        if sys.byteorder == "big":
            scaled.byteswap()
        return clip.getframerate(), scaled.tobytes()


class WorkingSounds:
    def __init__(self, speaker, settings, confirmations):
        self.speaker = speaker
        speaker.feedback = self
        self.settings = settings
        self.confirmations = confirmations
        self.recent = deque(maxlen=4)
        self.active = None
        self.task = None
        self.preview_task = None

    def start(self, timing):
        self.stop()
        self.active = timing
        timing.feedback = self
        self.refresh()

    def refresh(self):
        if self.task:
            self.task.cancel()
            self.task = None
        config = self.settings.working_sounds
        if (
            self.active
            and self.speaker.working_sounds
            and config["enabled"]
            and config["volume"]
            and not self.confirmations.valid()
        ):
            self.task = asyncio.create_task(self.run(self.active, config))

    def stop(self, timing=None):
        if timing is not None and timing is not self.active:
            return
        if self.task:
            self.task.cancel()
        if self.preview_task:
            self.preview_task.cancel()
        self.task = self.active = None

    def stop_for_reply(self, path):
        if self.preview_task or self.active and self.active.recording == path:
            self.stop()

    def choose(self, recovering=False):
        pool = [p for p in CLIPS if p not in self.recent]
        if recovering:
            choices = [p for p in pool if p.name.startswith("exasperated")]
            if choices:
                pool = choices
        clip = random.choice(pool)
        self.recent.append(clip)
        return clip

    def idle(self):
        return (
            self.speaker.working_sounds
            and not self.speaker.capturing
            and not self.speaker.lock.locked()
            and not self.confirmations.valid()
        )

    async def preview(self, volume):
        if self.active or self.preview_task or not self.idle():
            raise ValueError("An idle Echo with working sound support is required.")
        clip = self.choose()
        self.preview_task = asyncio.create_task(
            self.speaker.send_pcm(
                None, self.speaker.token, *clip_audio(clip, volume), working=True, announcement=True
            )
        )
        try:
            await self.preview_task
        except (asyncio.CancelledError, SpeechError):
            raise ValueError("Preview interrupted.") from None
        finally:
            self.preview_task = None
        return clip.stem

    async def run(self, timing, config):
        token = self.speaker.token
        try:
            await asyncio.sleep(max(0, timing.started + config["delay"] - perf_counter()))
            while self.active is timing and token is self.speaker.token:
                if self.idle():
                    clip = self.choose(getattr(timing, "recovering", False))
                    timing.recovering = False
                    timing.event("audio", "Working sound · " + clip.stem, "DEBUG")
                    await self.speaker.send_pcm(
                        timing.recording, token, *clip_audio(clip, config["volume"]), working=True
                    )
                await asyncio.sleep(random.uniform(*INTERVALS[config["frequency"]]))
        except asyncio.CancelledError:
            if self.speaker.working or self.speaker.capturing:
                timing.event("audio", "Working sound interrupted", "DEBUG")
            raise
        except Exception:  # noqa: BLE001 - An optional cue must never fail a reply.
            timing.event("audio", "Working sound unavailable", "DEBUG")
