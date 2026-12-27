import json
from types import SimpleNamespace

import httpx
import pytest
from aiohttp import WSMessage, WSMsgType

from franki import timing
from franki.conversation import Conversations
from franki.memory import MemoryStore
from franki.receiver import RATE, Receiver
from franki.responses import ResponseWorker
from franki.settings import Settings
from franki.speech import EchoSpeaker, SpeechWorker
from franki.timing import TurnTiming, current, stage


def test_monotonic_stages_accumulate_and_failed_spans_are_measured(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(timing, "perf_counter", lambda: clock.now)
    measured = TurnTiming(tmp_path / "test.wav", "capture_end_received")
    context = current.set(measured)
    try:
        with stage("model_requests"):
            clock.now += 2
        with pytest.raises(RuntimeError), stage("model_requests"):
            clock.now += 3
            raise RuntimeError("provider failed")
        measured.mark("first_audio_ack")
        clock.now += 5
        measured.mark("first_audio_ack")
        measured.save("played")
    finally:
        current.reset(context)
    result = TurnTiming.read(measured.recording)
    assert result["stages"]["model_requests"] == {"seconds": 5, "calls": 2}
    assert result["milestones"]["first_audio_ack"] == 5
    assert measured.recording.with_suffix(".timing.json").stat().st_mode & 0o777 == 0o600


def test_older_playback_cannot_overwrite_newer_attempt_measurements(tmp_path):
    path = tmp_path / "test.wav"
    old = TurnTiming(path, "capture_end_received")
    old.save("speaking")
    retry = TurnTiming(path, "response_enqueued")
    retry.save("response_queued")
    old.mark("playback_finished")
    old.save("played")
    result = TurnTiming.read(path)
    assert result["attempt"] == retry.data["attempt"]
    assert "playback_finished" not in result["milestones"]


def test_diagnostic_write_failure_is_nonfatal_and_does_not_log_contents(
    tmp_path, monkeypatch, capsys
):
    def fail(*args):
        raise OSError("private detail")

    monkeypatch.setattr(timing, "write_private", fail)
    measured = TurnTiming(tmp_path / "test.wav", "capture_end_received")
    measured.save("captured")
    assert "Could not save timing" in capsys.readouterr().err


def test_cold_start_measurements_are_distinct_from_subsequent_warm_requests(tmp_path, monkeypatch):
    import faster_whisper
    import piper_tts

    from franki import assets
    from franki.speech import PiperSpeech
    from franki.transcription import Transcriber

    model = SimpleNamespace(
        transcribe=lambda *args, **kwargs: (iter([]), SimpleNamespace(language="en"))
    )
    monkeypatch.setattr(faster_whisper, "WhisperModel", lambda *args, **kwargs: model)

    class Voice:
        def synthesize_wav(self, text, output, syn_config):
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(22050)
            output.writeframes(bytes(200))  # Silence; no generated speech.

    monkeypatch.setattr(piper_tts.PiperVoice, "load", lambda *args, **kwargs: Voice())
    monkeypatch.setattr(assets, "piper", lambda folder: folder)
    monkeypatch.setattr(assets, "whisper", lambda folder: folder)
    transcriber = Transcriber(tmp_path / "models")
    synthesizer = PiperSpeech(tmp_path / "voices")
    for number in range(2):
        measured = TurnTiming(tmp_path / f"input-{number}.wav", "transcription_enqueued")
        context = current.set(measured)
        try:
            transcriber.transcribe(measured.recording)
            synthesizer.synthesize("Test", tmp_path / "silent.wav")
        finally:
            current.reset(context)
        assert measured.data["metadata"]["whisper_cold_start"] == (number == 0)
        assert measured.data["metadata"]["piper_cold_start"] == (number == 0)
        assert ("whisper_load" in measured.data["stages"]) == (number == 0)
        assert ("piper_load" in measured.data["stages"]) == (number == 0)


async def test_complete_voice_pipeline_measures_real_mcp_and_mocked_provider_requests(
    tmp_path, monkeypatch
):
    from test_memory_responses import final_message, mock_openai, response_output
    from test_receiver import event
    from test_responses import config_body, request, route
    from test_speech import Connection, SilentSynthesizer, drain_queue
    from test_transcription import Speech

    from franki.transcription import TranscriptionWorker

    requests = []

    def handle(req):
        body = json.loads(req.content)
        requests.append(body)
        if "text" in body:
            output = [final_message(json.dumps({"topic_id": None, "title": "Office cables"}))]
        elif len(requests) == 2:
            output = [
                {
                    "type": "function_call",
                    "id": "fc_test",
                    "call_id": "call_test",
                    "name": "memory__remember_memory",
                    "status": "completed",
                    "arguments": json.dumps(
                        {"topic": "Office", "content": "The cable is in the drawer."}
                    ),
                }
            ]
        else:
            output = [final_message("I'll remember where the cable is.")]
        result = response_output(output)
        result["usage"] = {"input_tokens": 20, "output_tokens": 3, "total_tokens": 23}
        return httpx.Response(200, json=result)

    mock_openai(monkeypatch, handle)
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    speaker = EchoSpeaker()

    class Transcriber(Speech):
        def transcribe(self, path):
            assert current.get().recording == path  # Context crosses the inference thread.
            return super().transcribe(path)

    class Synthesizer(SilentSynthesizer):
        def synthesize(self, text, destination):
            assert current.get() is not None
            super().synthesize(text, destination)

    speech = SpeechWorker(tmp_path, speaker, Synthesizer())
    responses = ResponseWorker(
        tmp_path, settings, on_response=speech.enqueue, conversations=Conversations(memory)
    )
    transcriptions = TranscriptionWorker(tmp_path, Transcriber(), on_transcribed=responses.enqueue)
    receiver = Receiver(tmp_path, transcriptions, responses, settings, speaker, speech)

    class Socket(Connection):
        async def prepare(self, request):
            pass

        async def close(self, **kwargs):
            pass

        def __aiter__(self):
            return self.iterate()

        async def iterate(self):
            for message in [
                event({"type": "hello", "protocol": 2, "playback": True}),
                event({"type": "start", "sample_rate": RATE}),
                WSMessage(WSMsgType.BINARY, bytes(3200), ""),
                event({"type": "end"}),
            ]:
                yield message
            # Keep the fake socket connected while the workers process the recording.
            await drain_queue(transcriptions.queue)
            await drain_queue(responses.queue)
            await drain_queue(speech.queue)

    socket = Socket(speaker)
    from franki import receiver as receiver_module

    monkeypatch.setattr(receiver_module.web, "WebSocketResponse", lambda **kwargs: socket)
    await speech.start()
    await responses.start()
    await transcriptions.start()
    try:
        await receiver.audio(
            SimpleNamespace(
                remote="127.0.0.1", headers={"Authorization": f"Bearer {settings.token}"}
            )
        )
        path = receiver.recordings / receiver.last_recording
        result = TurnTiming.read(path)
        assert result["origin"] == "capture_end_received"
        assert result["status"] == "played"
        assert result["metadata"]["recording_seconds"] == 0.1
        stages = result["stages"]
        assert stages["model_requests"]["calls"] == 2
        resources = result["metadata"]["resources"]
        assert resources["model_requests"] == len(requests) == 3
        calls = [e["message"] for e in result["events"] if e.get("call")]
        starts = [m for m in calls if m.startswith("Model request") and m.endswith("started")]
        assert len(starts) == 3
        assert "topic selection" in starts[0]
        assert all("openai" in m for m in starts)
        assert any("Whisper transcription · returned" in m for m in calls)
        assert any("Piper speech synthesis · returned" in m for m in calls)
        assert resources["tool_attempts"] == 1
        assert resources["input_tokens"] == 60 and resources["output_tokens"] == 9
        assert stages["tool_calls"]["calls"] == 1
        assert {
            "transcription_queue",
            "transcription",
            "response_queue",
            "topic_selection",
            "mcp_connect",
            "answer_generation",
            "speech_queue",
            "speech_synthesis",
            "audio_start",
            "playback",
        } <= stages.keys()
        assert all(item["seconds"] >= 0 for item in stages.values())
        milestones = result["milestones"]
        assert (
            milestones["transcription_ready"]
            <= milestones["response_ready"]
            <= milestones["speech_ready"]
            <= milestones["first_audio_ack"]
            <= milestones["playback_finished"]
        )
        assert result["metadata"]["provider"] == "openai"
        assert "sk-test-placeholder" not in json.dumps(result)
        assert "The cable is in the drawer." not in json.dumps(result)
        state = await route(receiver.setup_app(), "GET", "/settings")(request())
        assert json.loads(state.body)["timing"] == result
        assert current.get() is None
    finally:
        await transcriptions.close()
        await responses.close()
        await speech.close()
        memory.close()


async def test_retry_starts_new_measurement_without_stale_transcription_or_capture_time(tmp_path):
    from test_responses import Replies, config_body, transcript

    path = transcript(tmp_path)
    old = TurnTiming(path, "capture_end_received")
    old.duration("transcription", 15)
    old.mark("first_audio_ack")
    old.save("played")
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    worker = ResponseWorker(tmp_path, settings, Replies())
    await worker.start()
    await worker.queue.join()
    await worker.close()
    result = TurnTiming.read(path)
    assert result["origin"] == "response_enqueued"
    assert result["attempt"] != old.data["attempt"]
    assert result["status"] == "response_completed"
    assert "transcription" not in result["stages"]
    assert "first_audio_ack" not in result["milestones"]


async def test_playback_error_never_claims_a_first_audio_acknowledgement(tmp_path):
    from test_speech import SilentSynthesizer, connected, drain_queue

    path = tmp_path / "test.wav"
    speaker, connection = connected(path)

    async def fail_frame(data):
        speaker.receive({"type": "speaker_error", "id": speaker.speech_id})

    connection.send_bytes = fail_frame
    worker = SpeechWorker(tmp_path, speaker, SilentSynthesizer())
    worker.enqueue(path, "Hello")
    await worker.start()
    await drain_queue(worker.queue)
    await worker.close()
    result = TurnTiming.read(path)
    assert result["status"] == "error"
    assert "playback" in result["stages"]
    assert "speech_ready" in result["milestones"]
    assert "first_audio_ack" not in result["milestones"]
