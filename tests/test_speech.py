import asyncio
import wave

import pytest
from aiohttp import WSMessage, WSMsgType
from test_receiver import connect, event
from test_responses import Replies, config_body, transcript


async def drain_queue(queue):
    # Keep normal event-loop activity while the synthetic inference thread
    # completes, as HTTP polling and socket heartbeats do in the running app.
    joined = asyncio.create_task(queue.join())
    try:
        async with asyncio.timeout(5):
            while not joined.done():
                await asyncio.sleep(0.01)
            await joined
    finally:
        if not joined.done():
            joined.cancel()


from franki.receiver import RATE, Receiver, wav_bytes
from franki.responses import ResponseWorker
from franki.settings import Settings
from franki.speech import VOICE, EchoSpeaker, PiperSpeech, SpeechError, SpeechWorker


class Connection:
    def __init__(self, speaker):
        self.speaker = speaker
        self.messages = []
        self.frames = []
        self.count = 0

    async def send_json(self, message):
        self.messages.append(message)
        if message["type"] == "speaker_start":
            self.count = 0
            self.speaker.receive({"type": "speaker_ready", "id": message["id"], "bytes": 0})
        elif message["type"] == "speaker_end":
            self.speaker.receive(
                {"type": "speaker_finished", "id": message["id"], "bytes": self.count}
            )

    async def send_bytes(self, data):
        self.frames.append(data)
        self.count += len(data)
        # Wrong IDs and byte counts cannot release the sender's next frame.
        self.speaker.receive({"type": "speaker_ack", "id": "wrong", "bytes": self.count})
        assert not self.speaker.waiter.done()
        self.speaker.receive(
            {"type": "speaker_ack", "id": self.speaker.speech_id, "bytes": self.count + 2}
        )
        assert not self.speaker.waiter.done()
        self.speaker.receive(
            {"type": "speaker_ack", "id": self.speaker.speech_id, "bytes": self.count}
        )


def connected(path):
    speaker = EchoSpeaker()
    connection = Connection(speaker)
    connection.closed = False
    speaker.connect(connection)
    speaker.latest_recording = path.name
    speaker.receive({"type": "hello", "protocol": 2, "playback": True})
    return speaker, connection


class SilentSynthesizer:
    """A deterministic stand-in; tests never generate speech or music."""

    def __init__(self):
        self.calls = []

    def synthesize(self, text, destination):
        self.calls.append(text)
        destination.write_bytes(wav_bytes(bytes(2500)))


async def test_playback_preserves_pcm_with_bounded_acknowledged_frames(tmp_path):
    path = tmp_path / "recording.wav"
    audio = tmp_path / "reply.wav"
    pcm = bytes(2500)
    audio.write_bytes(wav_bytes(pcm))
    speaker, connection = connected(path)
    await speaker.play(path, speaker.token, audio)
    assert b"".join(connection.frames) == pcm
    assert [len(frame) for frame in connection.frames] == [1024, 1024, 452]
    assert connection.messages[0]["sample_rate"] == RATE
    assert connection.messages[0]["bytes"] == len(pcm)
    assert connection.messages[-1]["type"] == "speaker_end"
    assert not speaker.playing


async def test_disconnect_mid_playback_stops_frames(tmp_path):
    path = tmp_path / "recording.wav"
    audio = tmp_path / "reply.wav"
    audio.write_bytes(wav_bytes(bytes(2500)))
    speaker, connection = connected(path)

    async def disconnect(data):
        connection.frames.append(data)
        speaker.disconnect(connection)

    connection.send_bytes = disconnect
    with pytest.raises(SpeechError):
        await speaker.play(path, speaker.token, audio)
    assert len(connection.frames) == 1
    assert connection.messages[-1]["type"] == "speaker_cancel"
    assert not speaker.playing


async def test_missing_acknowledgement_cancels_playback(tmp_path, monkeypatch):
    from franki import speech

    path = tmp_path / "recording.wav"
    audio = tmp_path / "reply.wav"
    audio.write_bytes(wav_bytes(bytes(2500)))
    speaker, connection = connected(path)

    async def no_ack(message):
        connection.messages.append(message)

    connection.send_json = no_ack
    wait_for = asyncio.wait_for

    async def short_wait(awaitable, timeout):
        return await wait_for(awaitable, timeout=0.01)

    monkeypatch.setattr(speech.asyncio, "wait_for", short_wait)
    with pytest.raises(SpeechError, match="acknowledge playback"):
        await speaker.play(path, speaker.token, audio)
    assert not connection.frames
    assert connection.messages[-1]["type"] == "speaker_cancel"


@pytest.mark.parametrize(
    "condition,expected",
    [
        ("old_firmware", "needs_firmware"),
        ("offline", "offline"),
        ("new_recording", "superseded"),
        ("reconnected", "superseded"),
    ],
)
async def test_unavailable_or_stale_reply_never_generates_or_plays_audio(
    tmp_path, condition, expected
):
    path = tmp_path / "recording.wav"
    speaker, connection = connected(path)
    synth = SilentSynthesizer()
    worker = SpeechWorker(tmp_path, speaker, synth)
    worker.enqueue(path, "Hello.")
    if condition == "old_firmware":
        speaker.supported = False
    elif condition == "offline":
        speaker.disconnect(connection)
    elif condition == "new_recording":
        speaker.begin_capture()
    elif condition == "reconnected":
        speaker.disconnect(connection)
        speaker.connect(Connection(speaker))
    await worker.start()
    await drain_queue(worker.queue)
    await worker.close()
    assert not synth.calls
    assert not connection.frames
    assert worker.result(path)["status"] == expected


async def test_new_capture_during_synthesis_prevents_old_reply_playing(tmp_path):
    path = tmp_path / "recording.wav"
    speaker, connection = connected(path)

    class Superseded(SilentSynthesizer):
        def synthesize(self, text, destination):
            super().synthesize(text, destination)
            speaker.begin_capture()

    worker = SpeechWorker(tmp_path, speaker, Superseded())
    worker.enqueue(path, "Hello.")
    await worker.start()
    await drain_queue(worker.queue)
    await worker.close()
    assert worker.result(path)["status"] == "superseded"
    assert not connection.frames


def test_piper_writes_private_atomic_wav_and_reuses_voice(tmp_path, monkeypatch):
    import piper_tts

    from franki import assets

    calls = []
    downloads = []

    class Voice:
        def synthesize_wav(self, text, output, syn_config):
            calls.append((text, syn_config.volume))
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(22050)
            output.writeframes(bytes(200))

    monkeypatch.setattr(piper_tts.PiperVoice, "load", lambda *args, **kwargs: Voice())

    def download(folder):
        downloads.append((VOICE, folder))

    monkeypatch.setattr(assets, "piper", download)
    synth = PiperSpeech(tmp_path / "voices")
    destination = tmp_path / "reply.wav"
    synth.synthesize("First reply.", destination)
    synth.synthesize("Second reply.", destination)
    assert len(downloads) == 1
    assert downloads[0][0] == VOICE
    assert calls == [("First reply.", 0.5), ("Second reply.", 0.5)]
    with wave.open(str(destination), "rb") as audio:
        assert audio.getframerate() == 22050
        assert audio.getnchannels() == 1
        assert audio.getsampwidth() == 2
    assert destination.stat().st_mode & 0o777 == 0o600


async def test_response_pipeline_plays_final_text_and_preserves_transcript(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    path = transcript(tmp_path)
    original = path.with_suffix(".json").read_bytes()
    speaker, connection = connected(path)
    synth = SilentSynthesizer()
    speech = SpeechWorker(tmp_path, speaker, synth)
    responses = ResponseWorker(tmp_path, settings, Replies(), on_response=speech.enqueue)
    await speech.start()
    await responses.start()
    await responses.queue.join()
    await drain_queue(speech.queue)
    await responses.close()
    await speech.close()
    assert synth.calls == ["Loud and clear."]
    assert speech.result(path)["status"] == "played"
    assert speech.sidecar(path).stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "speech" / path.name).exists()
    assert path.with_suffix(".json").read_bytes() == original
    assert responses.result(path)["text"] == "Loud and clear."
    assert connection.frames
    assert not list((tmp_path / "recordings").glob("*.response.wav"))


async def test_speech_failure_keeps_completed_written_reply(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    path = transcript(tmp_path)
    speaker, connection = connected(path)

    class Broken:
        def synthesize(self, text, destination):
            raise RuntimeError("Voice unavailable")

    speech = SpeechWorker(tmp_path, speaker, Broken())
    responses = ResponseWorker(tmp_path, settings, Replies(), on_response=speech.enqueue)
    await speech.start()
    await responses.start()
    await responses.queue.join()
    await drain_queue(speech.queue)
    await responses.close()
    await speech.close()
    assert responses.result(path)["status"] == "completed"
    assert speech.result(path)["status"] == "error"
    assert not connection.frames


async def test_receiver_accepts_playback_handshake_without_breaking_microphone(
    tmp_path, monkeypatch
):
    receiver = Receiver(tmp_path)
    socket, req = connect(
        receiver,
        monkeypatch,
        [
            event({"type": "hello", "protocol": 2, "playback": True}),
            event({"type": "speaker_ack", "id": "stale", "bytes": 1024}),
            event({"type": "start", "sample_rate": RATE}),
            WSMessage(WSMsgType.BINARY, bytes(3200), ""),
            event({"type": "end"}),
        ],
    )
    await receiver.audio(req)
    assert [message["type"] for message in socket.sent] == ["ready", "captured"]
    assert receiver.speaker.latest_recording == receiver.last_recording
