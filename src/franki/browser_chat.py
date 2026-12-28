"""Signed-in text turns, isolated from microphone capture and audio delivery."""

import asyncio
import json
from uuid import uuid4

from aiohttp import WSMsgType

from franki.storage import write_private
from franki.timing import TurnTiming, current


class BrowserChat:
    def __init__(self, host, socket):
        self.host = host
        self.socket = socket
        self.session = uuid4().hex[:16]
        self.confirmations = host.confirmations

    async def run(self, authorized):
        try:
            async for message in self.socket:
                if not authorized() or message.type != WSMsgType.TEXT:
                    break
                try:
                    event = message.json()
                    error = self.submit(event)
                except (ValueError, TypeError, RecursionError):
                    error = "Invalid chat message."
                except OSError:
                    error = "Could not save the message. Check local storage."
                if error:
                    await self.socket.send_json({"error": error})
        finally:
            if self.host.turns:
                self.host.turns.disconnect(self.socket)
            if self.confirmations.session is self.socket:
                self.confirmations.reset()
            if getattr(self.host.chat_pending, "device_session", None) == self.session:
                self.host.chat_pending = None

    def submit(self, event):
        host = self.host
        prompts = self.confirmations
        if not isinstance(event, dict):
            raise TypeError
        decision = set(event) == {"confirmation", "approve"} and type(event["approve"]) is bool
        if decision:
            if not (
                prompts.valid()
                and prompts.session is self.socket
                and prompts.deadline is not None
                and prompts.original.recording.name == event["confirmation"]
            ):
                return "This approval is no longer available."
            text = "Yes" if event["approve"] else "Cancel"
        elif (
            not event.keys() - {"text", "new_chat"}
            and isinstance(event.get("text"), str)
            and type(event.get("new_chat", False)) is bool
        ):
            text = event["text"].strip()
            if not text or len(text) > 8192 or "\x00" in text:
                return "Enter a message of up to 8,192 characters."
            text.encode("utf-8")  # Reject unpaired surrogates before storage.
            if prompts.valid():
                return "Resolve the pending approval where it was requested first."
        else:
            raise ValueError

        if not host.turns or not host.settings.response.ready:
            return "Choose a reply model in Franki configuration and save settings first."
        if (
            host.chat_pending is not None
            or host.capturing
            or any(s.playing or s.feedback.active for s in (host.speaker, host.browser))
            or any(w.busy or not w.queue.empty() for w in host.workers.values())
        ):
            return "Franki is busy. Wait for the current request to finish."
        if host.cleaning or host.capacity():
            return "Check available recording storage and try again."
        if not host.captures.take():
            return "Request limit reached. Wait a minute before sending again."

        # The JSON input itself identifies the exchange. No WAV means no automatic
        # transcription, speech or startup replay, even after an interrupted turn.
        path = host.recordings / f"chat-{uuid4().hex}.json"
        message = {"recording": path.name, "status": "completed", "text": text}
        write_private(path, json.dumps(message, ensure_ascii=False))
        timing = TurnTiming(path, "chat")
        timing.device_session = self.session
        timing.new_chat = event.get("new_chat", False)
        timing.on_result = self.report
        timing.data["metadata"]["source"] = "chat"
        prompts.begin(self.socket)
        if decision and not prompts.reply:
            prompts.reset()
            return "This approval has expired."
        prompts.captured(timing)
        prompts.transcribed(timing, message)
        host.chat_pending = timing
        token = current.set(timing)
        try:
            host.responses.enqueue(path)
        finally:
            current.reset(token)

    async def report(self, recording, kind, result):
        timing = self.host.chat_pending
        if not timing or timing.recording.name != recording:
            return
        self.host.chat_pending = None
        reply = {key: result[key] for key in ("status", "text", "error") if key in result}
        prompts = self.confirmations
        if result.get("confirmation") == "requested" and prompts.prompt_timing is timing:
            prompts.presented(timing)
            reply["confirmation"] = prompts.public()
        try:
            async with asyncio.timeout(2):
                await self.socket.send_json(reply)
        except (ConnectionError, TimeoutError, RuntimeError):
            if prompts.session is self.socket:
                prompts.reset()
            await self.socket.close()
