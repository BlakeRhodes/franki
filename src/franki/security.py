"""Private, structured security events. Never store arbitrary request or result text."""

import hashlib
import os
import secrets
import sqlite3
import stat
import time
from contextlib import contextmanager
from datetime import UTC, datetime

from franki import monitoring
from franki.execution import MANAGED
from franki.policy import UTILITY_TOOLS
from franki.timing import current

_KEY = secrets.token_bytes(32)
MEMORY = {"search_memory", "read_memory", "remember_memory", "forget_memory"}


class Audit:
    def __init__(self, directory):
        self.path = directory / "security.sqlite3"
        self.available = True

    @contextmanager
    def connect(self):
        fd = os.open(self.path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise PermissionError
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        db = sqlite3.connect(self.path, timeout=0.2)
        try:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS events(
                timestamp REAL, session TEXT, category TEXT, operation TEXT, target TEXT,
                decision TEXT, confirmation TEXT, status TEXT)""")
            with db:
                yield db
        finally:
            db.close()

    def record(
        self,
        category,
        operation,
        *,
        target=None,
        session=None,
        decision=None,
        confirmation=None,
        status=None,
    ):
        if session is None:
            timing = current.get()
            session = getattr(timing, "device_session", None)
            if category == "skills" and timing:
                # Match the request identifier in the debug log, including background jobs.
                session = timing.recording.stem.split("-", 1)[-1][:8]
        try:
            with self.connect() as db:
                db.execute(
                    "INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                    (
                        time.time(),
                        session,
                        category,
                        operation,
                        target,
                        decision,
                        confirmation,
                        status,
                    ),
                )
            self.available = True
        except (OSError, sqlite3.Error):
            self.available = False
        return self.available

    def tool(self, server, tool, args, **event):
        if (
            (
                server == "computer"
                and tool in MANAGED | monitoring.TOOLS | {"run_command", "verify_installation"}
            )
            or (server == "memory" and tool in MEMORY)
            or (server == "settings" and tool in {"get", "list", "options", "update", "reset"})
            or (server == "docs" and tool == "lookup")
            or (server == "utilities" and tool in UTILITY_TOOLS)
        ):
            category, operation = server, tool
        else:
            category, operation = "external", "tool"
        if (
            operation == "forget_memory"
            and isinstance(args, dict)
            and args.get("remove_sources") is True
        ):
            operation = "forget_with_sources"
        # A process-local key allows correlation without persisting paths, shell
        # text, memory IDs or tool names supplied by untrusted servers.
        selected = [server, tool]
        if isinstance(args, dict):
            selected += [
                str(args.get(k, ""))
                for k in (
                    "path",
                    "destination",
                    "memory_id",
                    "working_directory",
                    "command",
                    "target",
                    "process_id",
                    "executable",
                    "tool_id",
                    "check",
                    "remove_sources",
                )
            ]
        target = hashlib.blake2s(repr(selected).encode(), key=_KEY, digest_size=8).hexdigest()
        return self.record(category, operation, target=target, **event)

    def recent(self):
        try:
            with self.connect() as db:
                rows = db.execute("SELECT * FROM events ORDER BY rowid DESC LIMIT 50").fetchall()
            return [
                {**row, "timestamp": datetime.fromtimestamp(row["timestamp"], UTC).isoformat()}
                for row in rows
            ]
        except (OSError, sqlite3.Error):
            self.available = False
            return []

    def prune(self, cutoff):
        with self.connect() as db:
            db.execute("DELETE FROM events WHERE timestamp < ?", (cutoff,))
