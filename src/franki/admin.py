"""Local administration credentials and short-lived, per-tab sessions."""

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
PUBLIC = frozenset({"/", "/static/style.css", "/static/app.js"}) | PUBLIC_PATHS


class Administration:
    def __init__(self, directory: Path, clock=monotonic, *, audit=None):
        self.audit = audit
        self.clock = clock
        self.sessions = {}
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
            del self.sessions[next(iter(self.sessions))]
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
                del self.sessions[token]
        if request.path == "/login" and request.method == "POST":
            return
        token = request.headers.get("X-Franki-Session", "")
        if token not in self.sessions:
            raise web.HTTPUnauthorized(text="Sign in to Franki.")
        if request.method not in {"GET", "HEAD"}:
            csrf = request.headers.get("X-Franki-CSRF", "")
            if not csrf.isascii() or not hmac.compare_digest(csrf, self.sessions[token][1]):
                raise web.HTTPForbidden(text="Invalid request token.")

    async def logout(self, request):
        self.sessions.pop(request.headers["X-Franki-Session"], None)
        return web.json_response({"signed_out": True})
