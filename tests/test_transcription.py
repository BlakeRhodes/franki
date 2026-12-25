import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import WSMessage, WSMsgType
from test_receiver import connect, event


def test_installed_whisper_decoder_accepts_echo_wav(tmp_path):
    from faster_whisper.audio import decode_audio

    wav = tmp_path / "echo.wav"
    wav.write_bytes(wav_bytes(bytes(3200)))
    samples = decode_audio(str(wav), sampling_rate=RATE)
    assert samples.shape == (1600,)
    assert str(samples.dtype) == "float32"
    assert not samples.any()


from franki.receiver import RATE, Receiver, wav_bytes
from franki.transcription import MODEL, Transcriber, TranscriptionWorker, write_private


class Speech:
    def transcribe(self, path):
        return {
            "recording": path.name,
            "status": "completed",
            "text": "Put the cable in the drawer.",
            "language": "en",
            "model": MODEL,
            "segments": [{"start": 0.0, "end": 1.0, "text": "Put the cable in the drawer."}],
        }


def test_local_transcriber_consumes_segments_and_filters_silence(tmp_path):
    consumed = False

    def segments():
        nonlocal consumed
        consumed = True
        yield SimpleNamespace(start=0, end=1, text="  First sentence. ")
        yield SimpleNamespace(start=1, end=2, text=" ")
        yield SimpleNamespace(start=2, end=3, text="Second sentence.")

    class Model:
        def transcribe(self, path, **kwargs):
            assert kwargs["vad_filter"] is True
            assert kwargs["condition_on_previous_text"] is False
            assert kwargs["language"] == "en"
            return segments(), SimpleNamespace(language="en")

    transcriber = Transcriber(tmp_path / "models")
    transcriber.model = Model()
    result = transcriber.transcribe(tmp_path / "atom.wav")
    assert consumed
    assert result["text"] == "First sentence. Second sentence."
    assert len(result["segments"]) == 2
    assert result["status"] == "completed"


def test_no_speech_is_empty_text(tmp_path):
    transcriber = Transcriber(tmp_path / "models")
    transcriber.model = SimpleNamespace(
        transcribe=lambda *args, **kwargs: (iter([]), SimpleNamespace(language="en"))
    )
    result = transcriber.transcribe(tmp_path / "quiet.wav")
    assert result["status"] == "no_speech"
    assert result["text"] == ""


async def test_capture_queues_local_transcription_and_preserves_wav(tmp_path, monkeypatch):
    worker = TranscriptionWorker(tmp_path, Speech())
    receiver = Receiver(tmp_path, worker)
    socket, request = connect(
        receiver,
        monkeypatch,
        [
            event({"type": "start", "sample_rate": RATE}),
            WSMessage(WSMsgType.BINARY, bytes(3200), ""),
            event({"type": "end"}),
        ],
    )
    await worker.start()
    try:
        await receiver.audio(request)
        await asyncio.wait_for(worker.queue.join(), timeout=5)
        assert socket.sent[-1]["type"] == "captured"
        wav = receiver.recordings / receiver.last_recording
        assert wav.exists()
        assert wav.with_suffix(".txt").read_text() == "Put the cable in the drawer.\n"
        result = worker.result(wav)
        assert result["status"] == "completed"
        assert result["text"] == "Put the cable in the drawer."
        assert wav.with_suffix(".txt").stat().st_mode & 0o777 == 0o600
        assert wav.with_suffix(".json").stat().st_mode & 0o777 == 0o600
    finally:
        await worker.close()


async def test_existing_recording_processed_once_across_restarts(tmp_path):
    receiver = Receiver(tmp_path)
    wav = receiver.recordings / "existing.wav"
    wav.write_bytes(wav_bytes(bytes(3200)))
    worker = TranscriptionWorker(tmp_path, Speech())
    await worker.start()
    await asyncio.wait_for(worker.queue.join(), timeout=5)
    await worker.close()
    assert worker.result(wav)["status"] == "completed"

    class ShouldNotRun:
        def transcribe(self, path):
            pytest.fail("A completed recording was transcribed again")

    next_worker = TranscriptionWorker(tmp_path, ShouldNotRun())
    await next_worker.start()
    assert next_worker.queue.empty()
    await next_worker.close()


async def test_inference_failure_keeps_audio_and_retries_after_restart(tmp_path):
    receiver = Receiver(tmp_path)
    wav = receiver.recordings / "retry.wav"
    original = wav_bytes(bytes(3200))
    wav.write_bytes(original)

    class BrokenModel:
        def transcribe(self, path):
            raise RuntimeError("Cannot load local model")

    worker = TranscriptionWorker(tmp_path, BrokenModel())
    await worker.start()
    await asyncio.wait_for(worker.queue.join(), timeout=5)
    await worker.close()
    assert worker.result(wav)["status"] == "error"
    assert wav.read_bytes() == original
    assert not wav.with_suffix(".txt").exists()

    retry = TranscriptionWorker(tmp_path, Speech())
    await retry.start()
    await asyncio.wait_for(retry.queue.join(), timeout=5)
    await retry.close()
    assert retry.result(wav)["status"] == "completed"


async def test_settings_page_reports_transcript_after_restart(tmp_path):
    Receiver(tmp_path)
    wav = tmp_path / "recordings" / "previous.wav"
    wav.write_bytes(wav_bytes(bytes(3200)))
    write_private(wav.with_suffix(".json"), json.dumps(Speech().transcribe(wav)))
    worker = TranscriptionWorker(tmp_path, Speech())
    receiver = Receiver(tmp_path, worker)
    app = receiver.setup_app()
    route = next(
        r for r in app.router.routes() if r.method == "GET" and r.resource.canonical == "/settings"
    )
    response = await route.handler(SimpleNamespace(method="GET"))
    data = json.loads(response.body)
    assert data["last_recording"] == "previous.wav"
    assert data["transcription"]["text"] == "Put the cable in the drawer."
