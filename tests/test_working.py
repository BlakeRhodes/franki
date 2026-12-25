import asyncio
from time import perf_counter
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_receiver import RATE, connect, event
from test_speech import connected

from franki.receiver import Receiver, wav_bytes
from franki.settings import Settings
from franki.timing import TurnTiming, current
from franki.working import CLIPS, DEFAULTS, clip_audio, validate


def test_cue_library_and_preferences(tmp_path):
    receiver = Receiver(tmp_path)
    assert 12 <= len(CLIPS) <= 16
    for clip in CLIPS:
        rate, pcm = clip_audio(clip, 40)
        assert 0.4 <= len(pcm) / (2 * rate) <= 1.8
        assert any(pcm) and not any(clip_audio(clip, 0)[1])
    choices = [receiver.sounds.choose() for _ in range(80)]
    assert all(len(set(choices[i : i + 5])) == 5 for i in range(76))
    assert receiver.settings.working_sounds == DEFAULTS
    saved = {**DEFAULTS, "enabled": False, "delay": 6}
    receiver.settings.save_working_sounds(saved)
    assert Settings(tmp_path).working_sounds == saved
    for wrong in ({"delay": 0}, {"frequency": "never"}, {"volume": 101}, {"enabled": 1}):
        with pytest.raises(ValueError):
            validate({**DEFAULTS, **wrong})


async def test_browser_preview_is_private_and_independent_of_echo(tmp_path):
    receiver = Receiver(tmp_path)
    url = "/working-sounds/preview-browser"
    async with TestClient(TestServer(receiver.setup_app())) as client:
        assert (await client.post(url, json=DEFAULTS)).status == 401
        login = await client.post(
            "/login", json={"key": (tmp_path / "admin.key").read_text().strip()}
        )
        session = await login.json()
        headers = {"X-Franki-Session": session["session"]}
        assert (await client.post(url, headers=headers, json=DEFAULTS)).status == 403
        headers["X-Franki-CSRF"] = session["csrf"]

        async def preview(volume):
            return await client.post(url, headers=headers, json={**DEFAULTS, "volume": volume})

        assert (await preview(101)).status == 400
        for volume in (0, 73):
            response = await preview(volume)
            assert response.status == 200 and response.content_type == "audio/wav"
            clip = next(p for p in CLIPS if p.stem == response.headers["X-Franki-Clip"])
            rate, pcm = clip_audio(clip, volume)
            assert await response.read() == wav_bytes(pcm, rate)
        assert receiver.settings.working_sounds == DEFAULTS
        assert not receiver.sounds.recent and not receiver.browser.connection
        assert not list(receiver.recordings.iterdir())
        receiver.browser.begin_capture()
        assert (await preview(40)).status == 400


def setup(tmp_path):
    path = tmp_path / "recording.wav"
    speaker, connection = connected(path)
    receiver = Receiver(tmp_path, speaker=speaker)
    return receiver, connection, TurnTiming(path, "capture_end_received")


def capability(receiver):
    receiver.speaker.receive(
        {"type": "hello", "protocol": 2, "playback": True, "working_sounds": True}
    )


async def test_short_response_and_legacy_firmware_silent(tmp_path):
    receiver, connection, timing = setup(tmp_path)
    sounds = receiver.sounds
    sounds.start(timing)
    assert sounds.task is None
    capability(receiver)
    sounds.start(timing)
    await asyncio.sleep(0.01)
    timing.quiet()
    await asyncio.sleep(0)
    assert not connection.messages
    assert sounds.active is None


async def test_cue_does_not_acknowledge_reply_or_enter_history(tmp_path):
    receiver, connection, timing = setup(tmp_path)
    capability(receiver)
    timing.started = perf_counter() - 3
    receiver.confirmations.playback = AsyncMock()
    token = current.set(timing)
    try:
        receiver.sounds.start(timing)
        async with asyncio.timeout(2):
            while not connection.messages or connection.messages[-1]["type"] != "speaker_end":
                await asyncio.sleep(0.005)
        assert connection.messages[0]["working"] and connection.frames
        assert timing.data["milestones"] == {}
        assert timing.data["events"][0]["level"] == "DEBUG"
        receiver.confirmations.playback.assert_not_called()
        assert not list((tmp_path / "recordings").iterdir())
        receiver.settings.save_working_sounds({**DEFAULTS, "enabled": False})
        receiver.sounds.refresh()
        assert receiver.sounds.task is None
    finally:
        timing.quiet()
        current.reset(token)


@pytest.mark.parametrize("interrupt", ["reply", "capture"])
async def test_grumble_yields_to_reply_or_capture_during_missing_ack(tmp_path, interrupt):
    receiver, connection, timing = setup(tmp_path)
    capability(receiver)
    timing.started -= 4
    started = asyncio.Event()
    original = connection.send_bytes

    async def hold(frame):
        started.set()

    connection.send_bytes = hold
    speaker = receiver.speaker
    receiver.sounds.start(timing)
    task = receiver.sounds.task
    await asyncio.wait_for(started.wait(), 1)
    assert speaker.working
    connection.send_bytes = original
    if interrupt == "capture":
        speaker.receive({"type": "speaker_interrupted", "id": speaker.speech_id})
        speaker.begin_capture()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 0.1)
        assert speaker.capturing
    else:
        path = timing.recording
        path.write_bytes(wav_bytes(bytes(3200)))
        await asyncio.wait_for(speaker.play(path, speaker.token, path), 0.1)
        assert connection.messages[-1]["type"] == "speaker_end"
    assert not speaker.playing and not receiver.sounds.active
    assert any(m["type"] == "speaker_cancel" for m in connection.messages)


async def test_start_is_accepted_while_working_sound_is_still_unwinding(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    socket, request = connect(
        receiver,
        monkeypatch,
        [
            event({"type": "hello", "protocol": 2, "playback": True, "working_sounds": True}),
            event({"type": "speaker_interrupted", "id": "grumble"}),
            event({"type": "start", "sample_rate": RATE}),
            event({"type": "cancel"}),
        ],
    )
    receiver.speaker.speech_id = "grumble"
    receiver.speaker.working = True
    await receiver.audio(request)
    assert socket.sent == [{"type": "ready"}]
