"""Button, local speech detection, and capture protocol regression tests."""

import shutil
import subprocess
import wave
from pathlib import Path

import pytest
from aiohttp import WSMessage, WSMsgType
from test_receiver import connect, event

from franki import listening
from franki.listening import CHECK_INTERVAL, QUIET, RATE, START_TIMEOUT, TapEndpoint
from franki.receiver import Receiver
from franki.timing import TurnTiming


def test_esp32_capture_button_on_host(tmp_path):
    compiler = shutil.which("c++")
    if compiler is None:
        pytest.skip("Install a C++ compiler to exercise the firmware button logic.")
    binary = tmp_path / "echo_button"
    subprocess.run(
        [
            compiler,
            "-std=c++11",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(Path(__file__).with_name("echo_button.cpp")),
            "-o",
            str(binary),
        ],
        check=True,
    )
    subprocess.run([binary], check=True)


def pcm(data):
    return WSMessage(WSMsgType.BINARY, data, "")


def blocks(data):
    return [pcm(data[n : n + 1024]) for n in range(0, len(data), 1024)]


def start():
    return event({"type": "start", "sample_rate": RATE})


def hello():
    return event(
        {
            "type": "hello",
            "protocol": 2,
            "tap_to_talk": True,
            "playback": True,
            "working_sounds": True,
        }
    )


def tap():
    return event({"type": "tap"})


def finish():
    return event({"type": "end"})


def marking_speech(pcm):
    # In deterministic boundary tests, one non-zero sample means speech ended here.
    pos = pcm.rfind(b"\x01\x00")
    return (pos + 2) // 2 if pos >= 0 else None


async def test_end_detector_uses_audio_time_retains_pauses_and_waits_for_last_speech(monkeypatch):
    monkeypatch.setattr(listening, "speech_end", marking_speech)
    endpoint = TapEndpoint()
    audio = bytearray(bytes(4 * RATE * 2))
    audio[-2:] = b"\x01\x00"
    assert not await endpoint.should_finish(audio)
    audio.extend(bytes((QUIET - CHECK_INTERVAL) * 2))
    assert not await endpoint.should_finish(audio)
    audio.extend(bytes(CHECK_INTERVAL * 2))
    audio[-2:] = b"\x01\x00"
    assert not await endpoint.should_finish(audio)
    audio.extend(bytes((QUIET - CHECK_INTERVAL) * 2))
    assert not await endpoint.should_finish(audio)
    audio.extend(bytes(CHECK_INTERVAL * 2))
    assert await endpoint.should_finish(audio)
    assert endpoint.reason == "Pause after speech"
    assert not await endpoint.should_finish(audio + bytes(8192))


async def test_real_local_detector_handles_silence_without_transcribing():
    endpoint = TapEndpoint()
    assert not await endpoint.should_finish(bytes(2 * (START_TIMEOUT - CHECK_INTERVAL)))
    assert await endpoint.should_finish(bytes(2 * START_TIMEOUT))
    assert endpoint.reason == "No speech detected" and not endpoint.failed


async def test_tap_roundtrip_accepts_release_before_first_frame_and_finishes_once(
    tmp_path, monkeypatch
):
    receiver = Receiver(tmp_path)
    monkeypatch.setattr(listening, "speech_end", marking_speech)
    data = bytes(2 * RATE) + b"\x01\x00" + bytes(2 * (QUIET + 3 * CHECK_INTERVAL))
    socket, request = connect(
        receiver, monkeypatch, [hello(), start(), tap(), *blocks(data), finish()]
    )
    await receiver.audio(request)
    assert socket.sent[0] == {"type": "ready", "tap_to_talk": True, "max_seconds": 180}
    assert [m["type"] for m in socket.sent] == ["ready", "finish", "captured"]
    path = receiver.recordings / receiver.last_recording
    with wave.open(str(path)) as stream:
        assert stream.readframes(stream.getnframes()) == data
    assert "Pause after speech" in str(TurnTiming.read(path)["events"])
    assert not receiver.tap_to_talk and not receiver.speaker.capturing


async def test_hold_manual_stop_and_new_capture_share_one_session(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    monkeypatch.setattr(listening, "speech_end", lambda _: None)
    silence = bytes(2 * (START_TIMEOUT + CHECK_INTERVAL))
    socket, request = connect(
        receiver,
        monkeypatch,
        [
            hello(),
            start(),
            *blocks(silence),
            finish(),  # hold through a long pause
            start(),
            pcm(bytes(1024)),
            tap(),
            pcm(bytes(1024)),
            finish(),  # tap again
            start(),
            tap(),
            *blocks(silence),
            finish(),  # idle timeout
            start(),
            pcm(bytes(1024)),
            finish(),  # next hold has no leftover endpoint
        ],
    )
    await receiver.audio(request)
    assert [m["type"] for m in socket.sent] == [
        "ready",
        "captured",
        "ready",
        "captured",
        "ready",
        "finish",
        "captured",
        "ready",
        "captured",
    ]
    paths = [receiver.recordings / m["recording"] for m in socket.sent if m["type"] == "captured"]
    assert "events" not in TurnTiming.read(paths[0])
    assert "Stopped on Echo" in str(TurnTiming.read(paths[1])["events"])
    assert "No speech detected" in str(TurnTiming.read(paths[2])["events"])
    assert "events" not in TurnTiming.read(paths[3])


async def test_host_finish_request_alone_cannot_commit_an_incomplete_capture(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    monkeypatch.setattr(listening, "speech_end", lambda _: None)
    socket, request = connect(
        receiver,
        monkeypatch,
        [hello(), start(), tap(), *blocks(bytes(2 * (START_TIMEOUT + CHECK_INTERVAL)))],
    )
    await receiver.audio(request)
    assert [m["type"] for m in socket.sent] == ["ready", "finish"]
    assert receiver.last_recording is None and not list(receiver.recordings.iterdir())


async def test_detector_error_keeps_manual_stop_available(tmp_path, monkeypatch):
    def unavailable(_):
        raise RuntimeError("sensitive diagnostic text")

    monkeypatch.setattr(listening, "speech_end", unavailable)
    receiver = Receiver(tmp_path)
    socket, request = connect(
        receiver, monkeypatch, [hello(), start(), tap(), *blocks(bytes(2 * RATE)), finish()]
    )
    await receiver.audio(request)
    assert [m["type"] for m in socket.sent] == ["ready", "captured"]
    info = TurnTiming.read(receiver.recordings / receiver.last_recording)
    assert info["events"][0]["level"] == "WARN"
    assert "sensitive" not in str(info)


async def test_old_firmware_still_uses_the_original_handshake(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    socket, request = connect(
        receiver,
        monkeypatch,
        [
            event({"type": "hello", "protocol": 2, "playback": True}),
            start(),
            pcm(bytes(1024)),
            finish(),
        ],
    )
    await receiver.audio(request)
    assert socket.sent[0] == {"type": "ready"}
    assert socket.sent[-1]["type"] == "captured"


@pytest.mark.parametrize("limit", [None, 2, 240])
async def test_hold_saves_full_configured_length(tmp_path, monkeypatch, limit):
    receiver = Receiver(tmp_path)
    if limit is not None:
        receiver.settings.save_recording_limit(limit)
    seconds = limit or 180
    socket, request = connect(
        receiver, monkeypatch, [hello(), start(), *blocks(bytes(seconds * RATE * 2)), finish()]
    )
    await receiver.audio(request)
    ready, receipt = socket.sent
    assert ready["max_seconds"] == seconds
    assert receipt["seconds"] == seconds
    with wave.open(str(receiver.recordings / receipt["recording"])) as stream:
        assert stream.getnframes() == seconds * RATE


async def test_recording_limit_enforced_on_host(tmp_path, monkeypatch):
    receiver = Receiver(tmp_path)
    receiver.settings.save_recording_limit(1)
    socket, request = connect(
        receiver, monkeypatch, [hello(), start(), *blocks(bytes(RATE * 2 + 2)), finish()]
    )
    await receiver.audio(request)
    assert socket.closed and not receiver.last_recording


async def test_long_recording_reserves_storage_before_start(tmp_path, monkeypatch):
    from franki import retention

    receiver = Receiver(tmp_path)
    receiver.settings.save_retention({**retention.DEFAULTS, "storage_mib": 64})
    with (receiver.recordings / "earlier.wav").open("wb") as stream:
        stream.truncate(52 * retention.MIB)
    socket, request = connect(receiver, monkeypatch, [hello(), start()])
    await receiver.audio(request)
    assert "storage full" in socket.sent[0]["message"]
    receiver.settings.save_recording_limit(30)
    socket, request = connect(receiver, monkeypatch, [hello(), start()])
    await receiver.audio(request)
    assert socket.sent[0]["max_seconds"] == 30
