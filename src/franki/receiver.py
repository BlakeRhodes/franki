"""Run franki, a voice assistant for the local browser and ATOM Echo."""

import argparse
import asyncio
import hmac
import io
import json
import os
import sqlite3
import sys
import wave
from collections import deque
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from aiohttp import WSMsgType, web

from franki import browser_voice, documentation, echo_tls, image_api, retention, working
from franki.admin import BROWSER_SESSION, Administration
from franki.browser_chat import BrowserChat
from franki.confirmation import VoiceConfirmations
from franki.conversation import CHAT_UNAVAILABLE, Conversations
from franki.embeddings import PROVIDER_ERRORS, VectorIndex
from franki.formation import Maintenance
from franki.listening import RATE, TapEndpoint
from franki.mcp_tools import HTTPMCPConnection, discover
from franki.memory import SKILL_OUTPUT, MemoryStore
from franki.oidc import OIDCConfig
from franki.policy import external_decision
from franki.responses import ResponseClient, ResponseError, ResponseWorker
from franki.settings import MAX_RECORDING_SECONDS, ResponseSettings, Settings, validate_ollama_url
from franki.skills import SkillError
from franki.speech import EchoSpeaker, SpeechWorker
from franki.timing import TurnTiming, current
from franki.transcription import TranscriptionWorker
from franki.turns import VoiceTurns
from franki.web_search import OPERATIONS, binding
from franki.wireguard import Phone

MAX_BYTES = RATE * 2 * MAX_RECORDING_SECONDS
ROOT = Path(__file__).parent
LOOPBACK = "127.0.0.1"
LAN_RANGES = tuple(IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def network_addresses(directory: Path, listen=None, echo_ip=None) -> tuple[str, str]:
    """Use a complete explicit address pair or stay local. Never learn a peer on connect."""
    if listen is None and echo_ip is None:
        try:
            config = json.loads((directory / "network.json").read_text())
        except FileNotFoundError:
            return LOOPBACK, LOOPBACK
        if not isinstance(config, dict) or set(config) != {"listen", "echo_ip"}:
            raise ValueError("network.json must contain listen and echo_ip.")
        listen, echo_ip = config["listen"], config["echo_ip"]
    if not all(isinstance(address, str) for address in (listen, echo_ip)):
        raise ValueError("Specify both --listen and --echo-ip as IPv4 addresses.")
    if listen == echo_ip == LOOPBACK:
        return listen, echo_ip
    for address in (listen, echo_ip):
        ip = IPv4Address(address)
        if not any(ip in net for net in LAN_RANGES):
            raise ValueError("Use private LAN IPv4 addresses for the receiver and Echo.")
    if listen == echo_ip:
        raise ValueError("The receiver and Echo must have different LAN addresses.")
    return listen, echo_ip


class MinuteLimit:
    """One rolling window per receiver, shared across reconnects."""

    def __init__(self, limit):
        self.limit = limit
        self.events = deque()

    def full(self):
        now = perf_counter()
        while self.events and self.events[0] <= now - 60:
            self.events.popleft()
        return len(self.events) >= self.limit

    def take(self):
        if self.full():
            return False
        self.events.append(perf_counter())
        return True


def wav_bytes(pcm: bytes, rate: int = RATE) -> bytes:
    if not pcm or len(pcm) % 2 or len(pcm) > MAX_BYTES:
        raise ValueError("Invalid recording length or incomplete 16-bit samples.")
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(pcm)
    return output.getvalue()


class Receiver:
    def __init__(
        self,
        directory: Path,
        transcriptions: TranscriptionWorker | None = None,
        responses: ResponseWorker | None = None,
        settings: Settings | None = None,
        speaker: EchoSpeaker | None = None,
        speech: SpeechWorker | None = None,
        *,
        echo_ip: str = LOOPBACK,
    ):
        self.settings = settings or Settings(directory)
        self.oidc = OIDCConfig.load(directory)
        self.audit = self.settings.audit
        self.audit.record("service", "receiver", status="ready")
        self.cleaning = False
        self.workers = {
            name: worker
            for name, worker in (
                ("transcription", transcriptions),
                ("response", responses),
                ("speech", speech),
            )
            if worker is not None
        }
        self.recordings = directory / "recordings"
        self.recordings.mkdir(exist_ok=True, mode=0o700)
        self.connected = False
        self.tap_to_talk = False
        self.tls_info = None
        self.tls_version = None
        self.last_recording: str | None = None
        self.connection: web.WebSocketResponse | None = None
        self.transcriptions = transcriptions
        self.responses = responses
        if responses and getattr(responses, "conversations", None):
            store = responses.conversations.store
            store.sharing_mask = (
                7 | SKILL_OUTPUT
            )  # Authenticated local browser, including private exchanges.
            store.timeout = self.settings.timeout
            store.index = VectorIndex(store, self.settings)
        self.speaker = speaker or EchoSpeaker()
        self.browser = EchoSpeaker()
        self.speech = speech
        self.confirmations = VoiceConfirmations(self.settings)
        self.sounds = working.WorkingSounds(self.speaker, self.settings, self.confirmations)
        self.settings.on_change = self.apply_live_setting
        self.browser_sounds = working.WorkingSounds(self.browser, self.settings, self.confirmations)
        for worker in (speech, transcriptions, responses):
            if worker is not None:
                worker.confirmations = self.confirmations
        self.turns = None
        if responses and responses.conversations:
            self.turns = responses.turns = VoiceTurns(self.settings, self.confirmations)
        self.echo_ip = echo_ip
        self.connections = MinuteLimit(12)
        self.auth_failures = MinuteLimit(5)
        self.rejected_sources = MinuteLimit(5)
        self.captures = MinuteLimit(12)
        self.capturing = None
        self.chat_pending = None
        previous = sorted(self.recordings.glob("*.wav"), key=lambda path: path.stat().st_mtime)
        if previous:
            self.last_recording = previous[-1].name
            if not self.last_recording.startswith("browser-"):
                self.speaker.latest_recording = self.last_recording

    def apply_live_setting(self, name):
        if name == "working_sounds":
            self.sounds.refresh()
            self.browser_sounds.refresh()
        elif self.responses and self.responses.conversations:
            store = self.responses.conversations.store
            if name == "conversation":
                store.change_timeout(self.settings.timeout)
            elif name == "semantic":
                store.index.configure(changed=True)

    def reset_work(self):
        if self.turns:
            self.turns.disconnect()
        self.confirmations.reset()

    def capacity(self, recording_bytes=0):
        outstanding = sum(w.queue.qsize() + int(w.busy) for w in self.workers.values())
        if self.turns:
            outstanding += len(self.turns.running)
        if any(w.queue.full() for w in self.workers.values()):
            return "queue"
        if not retention.has_capacity(self.settings, outstanding, recording_bytes):
            return "storage"
        return None

    async def cleanup(self):
        if (
            self.cleaning
            or self.speaker.capturing
            or self.browser.capturing
            or self.confirmations.valid()
            or (self.turns and self.turns.running)
            or any(w.busy or not w.queue.empty() for w in self.workers.values())
        ):
            return
        self.cleaning = True
        try:
            await asyncio.to_thread(retention.expire, self.settings)
        except (ValueError, OSError, sqlite3.Error):
            self.audit.record("service", "retention", status="failed")
        finally:
            self.cleaning = False

    async def maintenance(self):
        while True:
            await asyncio.sleep(3600)
            await self.cleanup()

    async def audio(self, request: web.Request):
        # Check the socket peer before accounting attempts. Ignore proxy headers.
        if request.remote != self.echo_ip:
            if self.rejected_sources.take():
                self.audit.record(
                    "authentication", "echo_source", decision="deny", status="blocked"
                )
            raise web.HTTPForbidden()
        if self.auth_failures.full() or not self.connections.take():
            raise web.HTTPTooManyRequests(headers={"Retry-After": "60"})
        expected = f"Bearer {self.settings.token}".encode()
        actual = request.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(actual, expected):
            self.auth_failures.take()
            self.audit.record("authentication", "echo", decision="deny", status="failed")
            raise web.HTTPUnauthorized()
        if self.connection is not None:
            raise web.HTTPConflict(text="An ATOM Echo is already connected.")
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=4096)
        self.connection = ws
        try:
            await ws.prepare(request)
            self.speaker.connect(ws)
            self.connected = True
            if self.tls_info:
                self.tls_version = request.transport.get_extra_info("ssl_object").version()
            await self.voice_loop(
                ws,
                self.speaker,
                lambda: hmac.compare_digest(actual, f"Bearer {self.settings.token}".encode()),
            )
        finally:
            self.connected = False
            self.tap_to_talk = False
            self.tls_version = None
            self.connection = None
        return ws

    async def browser_socket(self, request, admin):
        chat = request.path == "/chat"
        token = request[BROWSER_SESSION]
        key = (token, request.path)
        if key in admin.sockets or (not chat and self.browser.connection is not None):
            raise web.HTTPConflict(text="Browser connection already in use.")
        deadline, _ = admin.sessions[token]
        protocol = "franki-chat" if chat else "franki-voice"
        ws = web.WebSocketResponse(
            protocols=(protocol,), heartbeat=20, max_msg_size=65536 if chat else 4096
        )
        if not chat:
            self.browser.connect(ws)
        admin.sockets[key] = ws

        def authorized():
            return token in admin.sessions and admin.clock() < deadline

        try:
            await ws.prepare(request)
            async with asyncio.timeout(deadline - admin.clock()):
                if chat:
                    await BrowserChat(self, ws).run(authorized)
                else:
                    await self.voice_loop(ws, self.browser, authorized)
        except TimeoutError:
            await ws.close(code=1008, message=b"Session expired")
        finally:
            admin.sockets.pop(key, None)
            if not chat:
                self.browser.disconnect(ws)
        return ws

    async def voice_loop(self, ws, speaker, authorized):
        browser = speaker is self.browser
        other = self.speaker if browser else self.browser
        tap_to_talk = False
        browser_client = (
            browser_voice.BrowserVoice(ws, self.transcriptions, wav_bytes)
            if browser and self.transcriptions
            else None
        )

        def reset_capture():
            if speaker.capturing:
                self.capturing = None
            if browser_client:
                browser_client.stop()
            if self.confirmations.session is ws:
                self.confirmations.reset()
            speaker.finish_capture()

        try:
            session = uuid4().hex[:16]
            self.audit.record(
                "authentication",
                "browser" if browser else "echo",
                session=session,
                decision="allow",
                status="connected",
            )
            pcm: bytearray | None = None
            endpoint = None
            started = 0.0
            async for message in ws:
                if not authorized():
                    await ws.close(code=1008, message=b"Voice session ended")
                    break
                if message.type == WSMsgType.TEXT:
                    try:
                        event = json.loads(message.data)
                        if not isinstance(event, dict):
                            raise TypeError("Expected a JSON object")
                        action = event.get("type")
                        if speaker.receive(event):
                            if action == "hello":
                                tap_to_talk = (
                                    event.get("protocol") == 2 and event.get("tap_to_talk") is True
                                )
                                if not browser:
                                    self.tap_to_talk = tap_to_talk
                            continue
                        if action == "start" and pcm is None:
                            if (
                                self.chat_pending is not None
                                or other.capturing
                                or other.playing
                                or other.feedback.active
                                or (
                                    self.confirmations.valid()
                                    and self.confirmations.session is not ws
                                )
                            ):
                                await ws.send_json(
                                    {
                                        "type": "error",
                                        "message": "Finish the turn on the other device first.",
                                    }
                                )
                                continue
                            if speaker.playing and not speaker.working:
                                await ws.send_json(
                                    {
                                        "type": "error",
                                        "message": "Speaker playback is still in progress",
                                    }
                                )
                                continue
                            if event.get("sample_rate") != RATE:
                                raise ValueError("Expected 16000 Hz mono PCM16LE")
                            if not self.captures.take():
                                await ws.send_json(
                                    {"type": "error", "message": "Recording rate limit reached"}
                                )
                                continue
                            # Freeze the limit for this capture, even if another tab saves a change.
                            max_seconds = self.settings.recording_seconds
                            max_bytes = max_seconds * RATE * 2
                            if reason := self.capacity(max_bytes):
                                self.audit.record(
                                    "capacity",
                                    reason,
                                    session=session,
                                    decision="deny",
                                    status="full",
                                )
                                await ws.send_json(
                                    {"type": "error", "message": f"Recording {reason} full"}
                                )
                                continue
                            pcm = bytearray()
                            source = "browser" if browser else "atom"
                            filename = f"{source}-{uuid4().hex}.wav"
                            destination = self.recordings / filename
                            timing = TurnTiming(destination, "capture_end_received")
                            self.capturing = timing
                            if browser_client:
                                browser_client.begin(timing)
                            endpoint = None
                            if self.turns:
                                self.turns.new_capture()
                            self.confirmations.begin(ws)
                            speaker.begin_capture()
                            started = asyncio.get_running_loop().time()
                            ready = {"type": "ready"}
                            if browser or tap_to_talk:
                                ready["max_seconds"] = max_seconds
                            if tap_to_talk:
                                ready["tap_to_talk"] = True
                            await ws.send_json(ready)
                        elif (
                            action == "tap" and tap_to_talk and pcm is not None and endpoint is None
                        ):
                            endpoint = TapEndpoint(timing)
                        elif action == "end" and pcm is not None:
                            end_received = perf_counter()
                            if browser_client:
                                browser_client.stop()
                            if reason := self.capacity(len(pcm)):
                                pcm = None
                                reset_capture()
                                self.audit.record(
                                    "capacity",
                                    reason,
                                    session=session,
                                    decision="deny",
                                    status="full",
                                )
                                await ws.send_json(
                                    {"type": "error", "message": f"Recording {reason} full"}
                                )
                                continue
                            data = wav_bytes(bytes(pcm))
                            self.capturing = None
                            timing.capture_finished(end_received)
                            timing.device_session = session
                            timing.speaker = speaker
                            if browser_client:
                                timing.on_result = browser_client.report
                            timing.data["metadata"]["source"] = source
                            timing.data["metadata"]["recording_seconds"] = len(pcm) / (RATE * 2)
                            if endpoint:
                                if endpoint.failed:
                                    timing.event(
                                        "receiver",
                                        "Tap to talk · automatic stop unavailable",
                                        "WARN",
                                    )
                                else:
                                    manual = "Stopped in browser" if browser else "Stopped on Echo"
                                    timing.event(
                                        "receiver", "Tap to talk · " + (endpoint.reason or manual)
                                    )
                            # Unique names and exclusive creation never replace a recording.
                            with destination.open("xb") as stream:
                                os.chmod(destination, 0o600)
                                stream.write(data)
                            self.last_recording = filename
                            self.confirmations.captured(timing)
                            speaker.finish_capture(filename)
                            await ws.send_json(
                                {
                                    "type": "captured",
                                    "recording": filename,
                                    "seconds": len(pcm) / (RATE * 2),
                                }
                            )
                            pcm = None
                            timing.save("captured")
                            if self.transcriptions is not None:
                                context = current.set(timing)
                                try:
                                    if self.transcriptions.enqueue(destination) and self.responses:
                                        speaker.feedback.start(timing)
                                finally:
                                    current.reset(context)
                        elif action == "cancel" and pcm is not None:
                            pcm = None
                            reset_capture()
                        else:
                            raise ValueError("Unexpected recording event")
                    except OSError:
                        pcm = None
                        reset_capture()
                        self.audit.record("capacity", "storage", session=session, status="failed")
                        await ws.send_json({"type": "error", "message": "Could not save recording"})
                    except (ValueError, TypeError):
                        pcm = None
                        reset_capture()
                        await ws.send_json({"type": "error", "message": "Invalid recording event"})
                elif message.type == WSMsgType.BINARY:
                    if (
                        pcm is None
                        or len(message.data) % 2
                        or len(pcm) + len(message.data) > max_bytes
                        or asyncio.get_running_loop().time() - started > max_seconds + 5
                    ):
                        pcm = None
                        await ws.close(code=1008, message=b"Invalid audio or recording too long")
                        break
                    pcm.extend(message.data)
                    if browser_client:
                        browser_client.update(pcm)
                    if endpoint and await endpoint.should_finish(pcm):
                        # The Echo closes its microphone and sends the normal end event.
                        # Keep accepting any frames already in transit until then.
                        await ws.send_json({"type": "finish"})
                elif message.type == WSMsgType.ERROR:
                    break
        finally:
            reset_capture()
            if self.turns:
                self.turns.disconnect(ws)
            speaker.feedback.stop()
            if browser:
                # A later tab must not inherit a reply still being generated for this one.
                speaker.latest_recording = None
            speaker.disconnect(ws)

    def device_app(self) -> web.Application:
        app = web.Application(client_max_size=4096)

        async def secure_audio(request):
            if not request.transport.get_extra_info("ssl_object"):
                raise web.HTTPForbidden()
            return await self.audio(request)

        app.router.add_get("/audio", secure_audio)
        return app

    def setup_app(self, *, phone: Phone | None = None, port: int = 8766) -> web.Application:
        if phone:
            origin = f"https://{phone.listen}" + (f":{port}" if port != 443 else "")
        else:
            origin = "http://127.0.0.1" + (f":{port}" if port != 80 else "")
        admin = Administration(
            self.settings.directory, audit=self.audit, oidc=self.oidc, origin=origin
        )

        @web.middleware
        async def browser_access(request, handler):
            if phone is not None:
                host = phone.listen if port == 443 else f"{phone.listen}:{port}"
                if not request.secure or request.remote != phone.peer or request.host != host:
                    raise web.HTTPForbidden()
            else:
                if request.remote not in {"127.0.0.1", "::1"}:
                    raise web.HTTPForbidden()
                hostname = urlsplit(f"http://{request.host}").hostname
                if hostname not in {"localhost", "127.0.0.1", "::1"}:
                    raise web.HTTPForbidden()
            origin = request.headers.get("Origin")
            if origin and origin != f"{request.scheme}://{request.host}":
                raise web.HTTPForbidden()
            admin.authorize(request)
            return await handler(request)

        async def protect_response(request, response):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' blob:; script-src 'self'; style-src 'self'; frame-ancestors 'none'"
            )

        app = web.Application(middlewares=[browser_access], client_max_size=512 * 1024)
        app.on_response_prepare.append(protect_response)
        if getattr(self.responses, "images", None):
            image_api.routes(app, self)

        async def browser(request):
            return await self.browser_socket(request, admin)

        async def close_browser(app):
            for ws in list(admin.sockets.values()):
                await ws.close(code=1001)

        app.on_shutdown.append(close_browser)

        async def page(request):
            return web.FileResponse(ROOT / "static" / "index.html")

        async def settings(request):
            if request.method == "POST":
                if request.content_type != "application/json":
                    raise web.HTTPUnsupportedMediaType()
                try:
                    body = await request.json()
                    if not isinstance(body, dict):
                        raise TypeError("Expected settings object")
                    self.settings.save(body.get("device_token"))
                    self.reset_work()
                    if self.connection is not None:
                        await self.connection.close(code=1008, message=b"Pairing key changed")
                except (ValueError, TypeError):
                    raise web.HTTPBadRequest(
                        text="Use a pairing key of 24–128 printable ASCII characters without spaces."
                    ) from None
            topic = None
            if self.responses is not None and self.responses.conversations is not None:
                topic = self.responses.conversations.store.current_topic()
            return web.json_response(
                {
                    "connected": self.connected,
                    "tap_to_talk": self.tap_to_talk,
                    "confirmation": self.confirmations.public(),
                    "settings_revisions": self.settings.mcp_revisions,
                    "last_recording": self.last_recording,
                    "transcription": (
                        TranscriptionWorker.result(self.recordings / self.last_recording)
                        if self.last_recording and self.transcriptions is not None
                        else None
                    ),
                    "response": (
                        ResponseWorker.result(self.recordings / self.last_recording)
                        if self.last_recording and self.responses is not None
                        else None
                    ),
                    "speech": (
                        SpeechWorker.result(self.recordings / self.last_recording)
                        if self.last_recording and self.speech is not None
                        else None
                    ),
                    "conversation": topic,
                    "tasks": self.responses.background.summary() if self.turns else None,
                    "timing": (
                        TurnTiming.read(self.recordings / self.last_recording)
                        if self.last_recording
                        else None
                    ),
                }
            )

        async def recording_settings(request):
            if request.method == "POST":
                try:
                    body = await request.json()
                    if not isinstance(body, dict) or set(body) != {"max_seconds"}:
                        raise ValueError("Supply the maximum recording length in seconds.")
                    self.settings.save_recording_limit(body["max_seconds"])
                except ValueError as error:
                    return web.json_response({"error": str(error)}, status=400)
            return web.json_response({"max_seconds": self.settings.recording_seconds})

        async def working_sounds(request):
            try:
                if request.method == "POST":
                    body = working.validate(await request.json())
                    if request.path == "/working-sounds/preview-browser":
                        if (
                            self.browser.capturing
                            or self.browser.playing
                            or self.confirmations.valid()
                        ):
                            raise ValueError("Finish the current voice request before previewing.")
                        clip = self.browser_sounds.choose()
                        rate, pcm = working.clip_audio(clip, body["volume"])
                        return web.Response(
                            body=wav_bytes(pcm, rate),
                            content_type="audio/wav",
                            headers={"X-franki-Clip": clip.stem},
                        )
                    if request.path.endswith("/preview"):
                        if self.speech and (self.speech.busy or not self.speech.queue.empty()):
                            raise ValueError("Wait for franki to finish speaking.")
                        return web.json_response(
                            {"clip": await self.sounds.preview(body["volume"])}
                        )
                    self.settings.save_working_sounds(body)
                return web.json_response(
                    {
                        **self.settings.working_sounds,
                        "supported": self.speaker.working_sounds,
                    }
                )
            except (ValueError, OSError, TypeError) as error:
                return web.json_response({"error": str(error)}, status=400)

        async def response_settings(request):
            if request.method == "POST":
                if request.content_type != "application/json":
                    raise web.HTTPUnsupportedMediaType()
                try:
                    body = await request.json()
                    if not isinstance(body, dict):
                        raise TypeError("Expected settings object")
                    self.settings.save_response(body)
                    self.reset_work()
                except (ValueError, TypeError) as error:
                    return web.json_response({"error": str(error)}, status=400)
            return web.json_response(self.settings.response.public())

        async def reveal(request):
            self.audit.record("admin", "pairing_key", status="revealed")
            return web.json_response({"device_token": self.settings.token})

        async def retry(request):
            try:
                body = await request.json()
            except ValueError:
                raise web.HTTPBadRequest() from None
            if not self.last_recording or body != {"recording": self.last_recording}:
                return web.json_response(
                    {"error": "Latest recording changed. Refresh and retry."}, status=409
                )
            path = self.recordings / self.last_recording
            if (
                self.responses is None
                or self.cleaning
                or self.capacity()
                or not self.settings.response.ready
                or path in self.responses.queued
                or self.confirmations.valid()
                or TranscriptionWorker.result(path).get("status") != "completed"
            ):
                return web.json_response(
                    {"error": "A reply is pending, or the transcript or model is unavailable."},
                    status=409,
                )
            self.responses.enqueue(path)
            return web.json_response({"queued": True})

        async def models(request):
            try:
                provider = request.query.get("provider", self.settings.response.provider)
                if provider not in {"openai", "ollama"}:
                    raise ValueError("Choose OpenAI or Ollama.")
                url = validate_ollama_url(
                    request.query.get("ollama_url", self.settings.response.ollama_url)
                )
                names = await ResponseClient().models(
                    ResponseSettings(provider=provider, ollama_url=url)
                )
            except ValueError as error:
                return web.json_response({"error": str(error)}, status=400)
            except ResponseError as error:
                return web.json_response({"error": str(error)}, status=503)
            return web.json_response({"models": names})

        async def feature_flags(request):
            if request.method == "POST":
                try:
                    self.settings.save_feature_flags(await request.json())
                except (TypeError, ValueError) as error:
                    return web.json_response({"error": str(error)}, status=400)
            return web.json_response(self.settings.feature_flags.public())

        async def mcp_settings(request):
            if request.method == "POST":
                if request.content_type != "application/json":
                    raise web.HTTPUnsupportedMediaType()
                try:
                    body = await request.json()
                    if not isinstance(body, dict):
                        raise TypeError("Expected a settings object")
                    self.settings.save_mcp_servers(body.get("servers"))
                    self.reset_work()
                except (ValueError, TypeError) as error:
                    return web.json_response({"error": str(error)}, status=400)
            return web.json_response(
                {
                    "servers": self.settings.public_mcp_servers(),
                    "web_search": self.settings.web_search,
                    "computer_enabled": self.settings.computer_enabled,
                    "strict_computer_approvals": self.settings.strict_computer_approvals,
                }
            )

        async def tool_policy(request):
            if request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType()
            try:
                body = await request.json()
                self.settings.save_tool_policy(body)
                self.reset_work()
            except (ValueError, TypeError) as error:
                return web.json_response({"error": str(error)}, status=400)
            return web.json_response(
                {
                    "computer_enabled": self.settings.computer_enabled,
                    "strict_computer_approvals": self.settings.strict_computer_approvals,
                }
            )

        async def web_settings(request):
            return await tool_catalog(request, save_web=True)

        async def tool_catalog(request, save_web=False):
            if request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType()
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise TypeError("Expected a saved server.")
                # Validate the mapping against the saved endpoint on every enable.
                if save_web and body.get("enabled") is False:
                    self.settings.save_web_search(body, {})
                    self.reset_work()
                    return web.json_response(self.settings.web_search)
                spec = self.settings.configured_server(body.get("server"), body.get("url"))
            except (ValueError, TypeError) as error:
                return web.json_response({"error": str(error)}, status=400)
            try:
                async with asyncio.timeout(30), HTTPMCPConnection(spec) as session:
                    tools = [
                        {
                            "name": t.name,
                            "description": (t.description or "")[:500],
                            "permission": external_decision(t.name, spec.get("permissions")),
                            "web_roles": [
                                role for role in OPERATIONS if binding(role, t.input_schema)
                            ],
                        }
                        async for t in discover(session)
                    ]
            except Exception:  # noqa: BLE001 - Never return server bodies or tokens.
                return web.json_response({"error": "Tool discovery failed."}, status=503)
            if save_web:
                try:
                    self.settings.save_web_search(body, {t["name"]: t["web_roles"] for t in tools})
                    self.reset_work()
                except (ValueError, TypeError) as error:
                    return web.json_response({"error": str(error)}, status=400)
                return web.json_response(self.settings.web_search)
            return web.json_response({"tools": tools})

        async def security(request):
            if request.method == "POST":
                try:
                    self.settings.save_retention(await request.json())
                except (TypeError, ValueError) as error:
                    return web.json_response({"error": str(error)}, status=400)
                self.reset_work()
            events = self.audit.recent()
            return web.json_response(
                {
                    "retention": self.settings.retention,
                    "used_bytes": await asyncio.to_thread(retention.usage, self.settings.directory),
                    "queues": {name: w.queue.qsize() for name, w in self.workers.items()},
                    "audit_available": self.audit.available,
                    "computer_enabled": self.settings.computer_enabled,
                    "echo_tls": {**self.tls_info, "version": self.tls_version}
                    if self.tls_info
                    else None,
                    "events": events,
                }
            )

        async def memory_settings(request):
            if not self.responses or not self.responses.conversations:
                return web.json_response({"error": "Memory is unavailable."}, status=503)
            store = self.responses.conversations.store
            index = store.index
            try:
                if request.method == "POST":
                    body = await request.json()
                    if not isinstance(body, dict):
                        raise ValueError
                    action = request.match_info["action"]
                    if action == "timeout":
                        self.settings.save_conversation(body)
                    elif action == "semantic":
                        self.settings.save_semantic(body)
                    elif action == "rebuild":
                        index.configure(rebuild=True)
                    elif action in ("models", "test"):
                        c = self.settings.semantic.updated(body, discovery=action == "models")
                        if action == "models":
                            return web.json_response({"models": await index.client.models(c)})
                        if not c.model:
                            raise ValueError
                        vector = await index.client.embed(c, "franki connection test")
                        return web.json_response({"dimensions": len(vector)})
                    else:
                        raise ValueError
                return web.json_response(
                    {
                        "conversation": self.settings.conversation,
                        "semantic": self.settings.semantic.public(),
                        "index": index.status(),
                    }
                )
            except PROVIDER_ERRORS:
                return web.json_response(
                    {
                        "error": "Check the duration, destination, authorization, model and credentials."
                    },
                    status=400,
                )

        async def skills(request):
            try:
                data = await request.json()
                return web.json_response(
                    await self.settings.skills.request(
                        data, request.headers["X-franki-Session"], ResponseClient()
                    )
                )
            except SkillError as error:
                return web.json_response({"error": str(error)}, status=400)
            except (ValueError, TypeError, OSError):
                return web.json_response(
                    {"error": "Could not process the skill or its files."}, status=400
                )

        async def tasks(request):
            if not self.turns:
                return web.json_response({"error": "Tasks unavailable."}, status=503)
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise TypeError
                return web.json_response(self.responses.background.request(body))
            except (ValueError, TypeError):
                return web.json_response(
                    {"error": "Task or approval unavailable. Refresh Tasks."}, status=400
                )
            except sqlite3.Error:
                return web.json_response({"error": "Could not access tasks."}, status=503)

        async def memory(request):
            # Keep private searches out of URLs and access logs. These are local
            # admin reads, independent of the provider's narrower sharing mask.
            if self.responses is None or self.responses.conversations is None:
                return web.json_response({"error": "Memory is unavailable."}, status=503)
            store = self.responses.conversations.store
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise TypeError
                if request.path == "/memory/chat":
                    config = self.settings.response
                    if not config.share_memory:
                        return web.json_response({"error": "Memory sharing is off."}, status=403)
                    mask = config.sharing_mask
                    if not body:
                        return web.json_response({"chats": store.active_topics(mask)})
                    if set(body) != {"id"} or not isinstance(body["id"], str):
                        raise ValueError
                    topics = store.active_topics(mask, topic_id=body["id"])
                    if not topics:
                        return web.json_response({"error": CHAT_UNAVAILABLE}, status=404)
                    turns = store.rows(
                        """SELECT user_text,assistant_text,recording FROM exchanges
                        WHERE conversation_id=? AND (exposure & ~?)=0 ORDER BY seq""",
                        body["id"],
                        mask | SKILL_OUTPUT,
                    )
                    self.responses.images.decorate_turns(body["id"], turns)
                    return web.json_response({"topic": topics[0], "turns": turns})
                if request.path == "/memory/conversations":
                    offset = body.get("offset", 0)
                    if type(offset) is not int or not 0 <= offset < 2**63:
                        raise ValueError
                    return web.json_response(store.browse(offset))
                if request.path == "/memory/search":
                    if body.keys() - {"query", "kind", "day", "offset", "mode"}:
                        raise ValueError
                    page = await store.asearch(
                        body.get("query", ""),
                        kind=body.get("kind"),
                        mode=body.get("mode", "keyword"),
                        day=body.get("day"),
                        limit=10,
                        offset=body.get("offset", 0),
                    )
                    return web.json_response(page)
                if set(body) != {"id"} or not isinstance(body["id"], str) or not body["id"].strip():
                    raise ValueError
                if request.path == "/memory/thread":
                    return web.json_response(store.thread(body["id"]))
                return web.json_response(store.read(body["id"], context=2))
            except (ValueError, TypeError):
                return web.json_response({"error": "Invalid memory request."}, status=400)
            except sqlite3.Error:
                return web.json_response({"error": "Could not read memory."}, status=503)

        async def debug_log(request):
            try:
                offset = int(request.query.get("offset", 0))
                limit = int(request.query.get("limit", 20))
                if offset < 0 or not 1 <= limit <= 50:
                    raise ValueError
            except ValueError:
                raise web.HTTPBadRequest(text="Invalid history page.") from None
            records = []
            # A transcript or response can outlive its audio. Keep retained
            # records visible without recreating any expired capture.
            times = {}
            for item in self.recordings.iterdir():
                stem, _, suffix = item.name.partition(".")
                if item.suffix == ".wav":
                    path = item
                elif retention.CAPTURE.fullmatch(stem) and suffix in {
                    "json",
                    "response.json",
                    "speech.json",
                    "timing.json",
                }:
                    path = self.recordings / (
                        stem + (".json" if stem.startswith("chat-") else ".wav")
                    )
                else:
                    continue
                try:
                    if item.is_symlink() or not item.is_file():
                        continue
                    timestamp = item.stat().st_mtime
                except OSError:
                    continue
                if item == path:
                    times[path] = timestamp
                else:
                    times.setdefault(path, timestamp)
            paths = sorted(((stamp, path) for path, stamp in times.items()), reverse=True)
            selected = paths[offset : offset + limit]
            for captured_at, path in selected:
                records.append(
                    {
                        "recording": path.name,
                        "captured_at": datetime.fromtimestamp(captured_at, UTC).isoformat(),
                        "transcription": TranscriptionWorker.result(path)
                        if path.exists() or path.with_suffix(".json").exists()
                        else {"status": "removed"},
                        "audio_available": path.suffix == ".wav" and path.is_file(),
                        "response": ResponseWorker.result(path),
                        "speech": SpeechWorker.result(path),
                        "timing": TurnTiming.snapshot(path),
                    }
                )
            page = {
                "recordings": records,
                "next_offset": offset + limit if offset + limit < len(paths) else None,
            }
            if not offset and self.capturing:
                page["capture"] = {
                    "recording": self.capturing.recording.name,
                    "capturing": True,
                    "timing": self.capturing.live_data(),
                }
            # Full action details live only while the proposal is active.
            if offset == 0 and (pending := self.confirmations.public()):
                page["confirmation"] = pending
            return web.json_response(page)

        app.router.add_get("/", page)
        app.router.add_get("/auth", admin.method)
        if self.oidc:
            app.router.add_post("/auth/start", admin.begin)
            app.router.add_get("/auth/callback", page)
        for path in ("/docs", *documentation.PAGES):
            app.router.add_get(path, documentation.guide)
        app.router.add_post("/login", admin.login)
        app.router.add_post("/logout", admin.logout)
        for path in ("/talk", "/chat"):
            app.router.add_post(path + "-ticket", admin.socket_ticket)
            app.router.add_get(path, browser)
        app.router.add_post("/reveal-key", reveal)
        app.router.add_post("/retry-recording", retry)
        app.router.add_static("/static/", ROOT / "static")
        app.router.add_get("/settings", settings)
        app.router.add_post("/settings", settings)
        app.router.add_get("/recording-settings", recording_settings)
        app.router.add_post("/recording-settings", recording_settings)
        app.router.add_get("/working-sounds", working_sounds)
        app.router.add_post("/working-sounds", working_sounds)
        app.router.add_post("/working-sounds/preview", working_sounds)
        app.router.add_post("/working-sounds/preview-browser", working_sounds)
        app.router.add_get("/response-settings", response_settings)
        app.router.add_post("/response-settings", response_settings)
        app.router.add_get("/models", models)
        app.router.add_get("/feature-flags", feature_flags)
        app.router.add_post("/feature-flags", feature_flags)
        app.router.add_get("/mcp-settings", mcp_settings)
        app.router.add_post("/mcp-settings", mcp_settings)
        app.router.add_post("/tool-policy", tool_policy)
        app.router.add_post("/tool-catalog", tool_catalog)
        app.router.add_post("/web-settings", web_settings)
        app.router.add_get("/memory/settings", memory_settings)
        app.router.add_post("/memory/settings/{action}", memory_settings)
        app.router.add_post("/memory/conversations", memory)
        app.router.add_post("/skills", skills)
        app.router.add_post("/tasks", tasks)
        app.router.add_post("/memory/chat", memory)
        app.router.add_post("/memory/thread", memory)
        app.router.add_post("/memory/search", memory)
        app.router.add_post("/memory/read", memory)
        app.router.add_get("/debug-log", debug_log)
        app.router.add_get("/security", security)
        app.router.add_post("/security", security)
        return app


async def start_phone(receiver, directory, port):
    phone = Phone.load(directory)
    if phone is None:
        return None
    context = phone.server_context(directory)
    runner = web.AppRunner(receiver.setup_app(phone=phone, port=port), access_log=None)
    await runner.setup()
    try:
        sock = phone.bind(port)
        try:
            await web.SockSite(runner, sock, ssl_context=context).start()
        except BaseException:
            sock.close()
            raise
    except BaseException:
        await runner.cleanup()
        raise
    print(f"WireGuard browser: https://{phone.listen}:{port}/ (peer {phone.peer})", flush=True)
    return runner


async def serve(args):
    directory = Path(args.data_dir)
    listen, echo_ip = network_addresses(directory, args.listen, args.echo_ip)
    if not (1 <= args.port <= 65535 and 1 <= args.setup_port <= 65535):
        raise ValueError("Ports must be between 1 and 65535.")
    if args.port == args.setup_port:
        raise ValueError("Audio and setup must use separate ports.")
    settings = Settings(directory)
    tls_context, tls_info = echo_tls.server_context(directory, listen)
    memory = MemoryStore(directory / "memory.sqlite3")
    speaker = EchoSpeaker()
    speech = SpeechWorker(directory, speaker)
    responses = ResponseWorker(
        directory, settings, on_response=speech.enqueue, conversations=Conversations(memory)
    )
    transcriptions = TranscriptionWorker(directory, on_transcribed=responses.enqueue)
    receiver = Receiver(
        directory, transcriptions, responses, settings, speaker, speech, echo_ip=echo_ip
    )
    receiver.tls_info = tls_info
    await receiver.cleanup()
    maintenance = asyncio.create_task(receiver.maintenance())
    learning = asyncio.create_task(Maintenance(memory, settings, responses.client).run(receiver))
    setup = web.AppRunner(receiver.setup_app(port=args.setup_port), access_log=None)
    device = web.AppRunner(receiver.device_app(), access_log=None)
    phone = None
    try:
        await setup.setup()
        await device.setup()
        await web.TCPSite(setup, LOOPBACK, args.setup_port).start()
        await web.TCPSite(device, listen, args.port, ssl_context=tls_context).start()
        # Explicit loopback startup also suppresses saved phone access.
        if args.listen != LOOPBACK:
            try:
                phone = await start_phone(receiver, directory, args.setup_port)
            except (OSError, ValueError) as error:
                print(f"WireGuard browser disabled: {error}", file=sys.stderr)
        await responses.monitor.startup(settings)
        await speech.start()
        await responses.start()
        await transcriptions.start()
        print(f"franki web interface: http://127.0.0.1:{args.setup_port}", flush=True)
        print(
            f"Audio receiver: wss://{listen}:{args.port}/audio, allowed Echo: {echo_ip}. "
            f"Recordings: {receiver.recordings.resolve()}",
            flush=True,
        )
        await asyncio.Event().wait()
    finally:
        maintenance.cancel()
        learning.cancel()
        await asyncio.gather(maintenance, learning, return_exceptions=True)
        if receiver.connection is not None:
            await receiver.connection.close()
        await device.cleanup()
        if phone is not None:
            await phone.cleanup()
        await setup.cleanup()
        await transcriptions.close()
        await responses.close()
        await speech.close()
        memory.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", help="Host LAN IPv4 address (requires --echo-ip)")
    parser.add_argument("--echo-ip", help="Only allowed Echo IPv4 address (requires --listen)")
    parser.add_argument("--port", type=int, default=8765, help="Echo audio port (default 8765)")
    parser.add_argument(
        "--setup-port",
        type=int,
        default=8766,
        help="Local and optional WireGuard browser port (default 8766)",
    )
    parser.add_argument(
        "--data-dir",
        default=".local",
        help="Private data directory (default .local in the working directory)",
    )
    args = parser.parse_args()
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as error:
        print(f"Could not start franki: {error}", file=sys.stderr)
        raise SystemExit(1) from None
