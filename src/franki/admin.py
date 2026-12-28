"""Local administration credentials and short-lived, per-tab sessions."""

import asyncio
import hmac
import os
import secrets
import stat
from pathlib import Path
from time import monotonic

from aiohttp import web

from franki.documentation import PUBLIC_PATHS
from franki.storage import write_private

LIFETIME = 30 * 60
BROWSER_SESSION = (
    web.RequestKey("browser_session", str) if hasattr(web, "RequestKey") else "browser_session"
)
PUBLIC = (
    frozenset(
        {
            "/",
            "/static/style.css",
            "/static/app.js",
            "/static/chat.js",
            "/static/talk.js",
            "/static/microphone.js",
        }
    )
    | PUBLIC_PATHS
)


class Administration:
    def __init__(self, directory: Path, clock=monotonic, *, audit=None):
        self.audit = audit
        self.clock = clock
        self.sessions = {}
        self.tickets = {}
        self.sockets = {}
        self.failures = []
        path = directory / "admin.key"
        if not path.exists():
            write_private(path, secrets.token_urlsafe(32) + "\n")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise PermissionError("Use a private, owner-controlled admin.key.")
        path.chmod(0o600)
        self.key = path.read_text(encoding="ascii").strip()
        if len(self.key) < 32:
            raise ValueError("Invalid local admin.key. Remove it and restart to regenerate it.")

    async def login(self, request):
        now = self.clock()
        self.failures = [at for at in self.failures if now - at < 60]
        if len(self.failures) >= 10:
            raise web.HTTPTooManyRequests(text="Wait a minute before signing in again.")
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        key = body.get("key") if isinstance(body, dict) else None
        if not isinstance(key, str) or not key.isascii() or not hmac.compare_digest(key, self.key):
            self.failures.append(now)
            if self.audit:
                self.audit.record("authentication", "admin", decision="deny", status="failed")
            raise web.HTTPUnauthorized(text="Invalid admin key.")
        if len(self.sessions) >= 16:
            self.revoke(next(iter(self.sessions)))
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        if self.audit:
            self.audit.record("authentication", "admin", decision="allow", status="signed_in")
        self.sessions[token] = (self.clock() + LIFETIME, csrf)
        return web.json_response({"session": token, "csrf": csrf, "expires_in": LIFETIME})

    def authorize(self, request):
        # No ambient cookies. The UI holds both secrets only in the current page.
        if request.method in {"GET", "HEAD"} and request.path in PUBLIC:
            return
        if request.method == "POST" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        for token, (deadline, _) in list(self.sessions.items()):
            if self.clock() >= deadline:
                self.revoke(token)
        if request.path == "/login" and request.method == "POST":
            return
        if request.method == "GET" and request.path in {"/talk", "/chat"}:
            # Browsers cannot set custom WebSocket headers. Redeem a one-use
            # subprotocol ticket issued by a CSRF-protected POST, never a URL token.
            if request.headers.get("Origin") != f"{request.scheme}://{request.host}":
                raise web.HTTPForbidden()
            for name in request.headers.get("Sec-WebSocket-Protocol", "").split(","):
                ticket = self.tickets.pop(name.strip(), None)
                if (
                    ticket
                    and ticket[2] == request.path
                    and self.clock() < ticket[1]
                    and ticket[0] in self.sessions
                ):
                    request[BROWSER_SESSION] = ticket[0]
                    return
            raise web.HTTPUnauthorized()
        token = request.headers.get("X-Franki-Session", "")
        if token not in self.sessions:
            raise web.HTTPUnauthorized(text="Sign in to Franki.")
        if request.method not in {"GET", "HEAD"}:
            csrf = request.headers.get("X-Franki-CSRF", "")
            if not csrf.isascii() or not hmac.compare_digest(csrf, self.sessions[token][1]):
                raise web.HTTPForbidden(text="Invalid request token.")

    def revoke(self, token):
        self.sessions.pop(token, None)
        for path in ("/talk", "/chat"):
            ws = self.sockets.pop((token, path), None)
            if ws is not None:
                asyncio.create_task(ws.close(code=1008, message=b"Session ended"))

    async def socket_ticket(self, request):
        token = request.headers["X-Franki-Session"]
        path = request.path.removesuffix("-ticket")
        self.tickets = {
            key: value
            for key, value in self.tickets.items()
            if self.clock() < value[1]
            and value[0] in self.sessions
            and (value[0], value[2]) != (token, path)
        }
        ticket = secrets.token_urlsafe(32)
        self.tickets[ticket] = (token, self.clock() + 10, path)
        return web.json_response({"ticket": ticket})

    async def logout(self, request):
        self.revoke(request.headers["X-Franki-Session"])
        return web.json_response({"signed_out": True})
