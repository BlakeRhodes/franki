"""Topic-scoped working context and a searchable local conversation archive."""

import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from franki.retention import remove_sources, source_state

TOPIC_TIMEOUT = 30 * 60


class MemoryStore:
    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock
        # Bit 1 permits file/external content, bit 2 permits command results.
        # Unclassified legacy entries require both. A provider-facing store
        # receives the narrower mask from the active administration settings.
        self.sharing_mask = 3
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            path.touch(mode=0o600)
        self.connection = sqlite3.connect(path, timeout=10)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS topics (
                id TEXT PRIMARY KEY, title TEXT NOT NULL,
                created_at REAL NOT NULL, last_active REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS forgotten_recordings (recording TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS entries (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, topic TEXT NOT NULL,
                content TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                topic_id TEXT REFERENCES topics(id), recording TEXT UNIQUE,
                user_text TEXT, assistant_text TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS unique_notes ON entries(topic,content) WHERE kind='note';
            CREATE VIRTUAL TABLE IF NOT EXISTS entries_search USING fts5(
                topic, content, content='entries', content_rowid='rowid'
            );
            CREATE TRIGGER IF NOT EXISTS entries_insert AFTER INSERT ON entries BEGIN
                INSERT INTO entries_search(rowid, topic, content)
                VALUES (new.rowid, new.topic, new.content);
            END;
            CREATE TRIGGER IF NOT EXISTS entries_update AFTER UPDATE ON entries BEGIN
                INSERT INTO entries_search(entries_search, rowid, topic, content)
                VALUES ('delete', old.rowid, old.topic, old.content);
                INSERT INTO entries_search(rowid, topic, content)
                VALUES (new.rowid, new.topic, new.content);
            END;
            CREATE TRIGGER IF NOT EXISTS entries_delete AFTER DELETE ON entries BEGIN
                INSERT INTO entries_search(entries_search, rowid, topic, content)
                VALUES ('delete', old.rowid, old.topic, old.content);
            END;
        """)

        if "exposure" not in {
            row[1] for row in self.connection.execute("PRAGMA table_info(entries)")
        }:
            self.connection.execute(
                "ALTER TABLE entries ADD COLUMN exposure INTEGER NOT NULL DEFAULT 3"
            )

    def close(self):
        self.connection.close()

    def active_topics(self, mask=3) -> list[dict]:
        rows = self.connection.execute(
            """SELECT id,title,last_active FROM topics WHERE last_active > ?
               AND (? = 3 OR EXISTS (SELECT 1 FROM entries WHERE topic_id=topics.id AND (exposure & ~?)=0))
               ORDER BY last_active DESC""",
            (self.clock() - TOPIC_TIMEOUT, mask, mask),
        ).fetchall()
        return [dict(row) for row in rows]

    def current_topic(self) -> dict | None:
        row = self.connection.execute(
            """
            SELECT t.id,t.title,t.last_active FROM topics t JOIN state s ON s.value=t.id
            WHERE s.key='active_topic' AND t.last_active > ?
        """,
            (self.clock() - TOPIC_TIMEOUT,),
        ).fetchone()
        return dict(row) if row else None

    def topic_for_recording(self, recording: str) -> dict | None:
        row = self.connection.execute(
            """
            SELECT t.id,t.title,t.last_active FROM topics t JOIN entries e ON e.topic_id=t.id
            WHERE e.recording=? AND t.last_active > ?
        """,
            (recording, self.clock() - TOPIC_TIMEOUT),
        ).fetchone()
        return dict(row) if row else None

    def select_topic(self, topic_id: str | None, title: str) -> dict:
        now = self.clock()
        existing = self.connection.execute(
            "SELECT id,title FROM topics WHERE id=? AND last_active > ?",
            (topic_id, now - TOPIC_TIMEOUT),
        ).fetchone()
        with self.connection:
            if existing:
                topic_id, title = existing["id"], existing["title"]
                self.connection.execute(
                    "UPDATE topics SET last_active=? WHERE id=?", (now, topic_id)
                )
            else:
                topic_id = uuid4().hex
                self.connection.execute(
                    "INSERT INTO topics VALUES (?,?,?,?)", (topic_id, title, now, now)
                )
            self.connection.execute(
                "INSERT INTO state VALUES ('active_topic',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (topic_id,),
            )
        return {"id": topic_id, "title": title, "last_active": now}

    def context(self, topic_id: str, exclude_recording: str | None = None, *, mask=3) -> list[dict]:
        # Only an unexpired topic can produce live context. Archive entries do
        # not become context unless the model explicitly retrieves them by MCP.
        rows = self.connection.execute(
            """
            SELECT e.user_text,e.assistant_text FROM entries e JOIN topics t ON e.topic_id=t.id
            WHERE t.id=? AND t.last_active > ? AND e.kind='conversation'
              AND (? IS NULL OR e.recording != ?) AND (e.exposure & ~?)=0
            ORDER BY e.created_at,e.rowid
        """,
            (topic_id, self.clock() - TOPIC_TIMEOUT, exclude_recording, exclude_recording, mask),
        ).fetchall()
        return [
            message
            for row in rows
            for message in (
                {"role": "user", "content": row["user_text"]},
                {"role": "assistant", "content": row["assistant_text"]},
            )
            if message["content"]
        ]

    def touch_topic(self, topic_id: str):
        now = self.clock()
        with self.connection:
            self.connection.execute(
                "UPDATE topics SET last_active=? WHERE id=? AND last_active > ?",
                (now, topic_id, now - TOPIC_TIMEOUT),
            )

    def archive_turn(
        self,
        topic: dict,
        recording: str,
        user_text: str,
        assistant_text: str,
        created_at: float | None = None,
        *,
        exposure=3,
    ):
        now = self.clock()
        content = f"User: {user_text}\nFranki: {assistant_text}"
        with self.connection:
            if self.connection.execute(
                "SELECT 1 FROM forgotten_recordings WHERE recording=?", (recording,)
            ).fetchone():
                return
            self.connection.execute(
                """
                INSERT INTO entries
                (id,kind,topic,content,created_at,updated_at,topic_id,recording,user_text,assistant_text,exposure)
                VALUES (?,'conversation',?,?,?,?,?,?,?,?,?)
                ON CONFLICT(recording) DO UPDATE SET
                    topic=excluded.topic, content=excluded.content, updated_at=excluded.updated_at,
                    topic_id=excluded.topic_id, user_text=excluded.user_text,
                    assistant_text=excluded.assistant_text, exposure=excluded.exposure
            """,
                (
                    uuid4().hex,
                    topic["title"],
                    content,
                    created_at if created_at is not None else now,
                    created_at if created_at is not None else now,
                    topic["id"],
                    recording,
                    user_text,
                    assistant_text,
                    exposure,
                ),
            )

    def import_recordings(self, directory: Path):
        """Archive old recordings without pretending their topics were classified."""
        import json

        legacy = {"id": "recording_archive", "title": "Earlier conversations"}
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO topics VALUES (?,?,?,?)",
                (legacy["id"], legacy["title"], self.clock(), self.clock() - TOPIC_TIMEOUT - 1),
            )
        for path in sorted(directory.glob("*.wav")):
            if self.connection.execute(
                "SELECT 1 FROM forgotten_recordings WHERE recording=?", (path.name,)
            ).fetchone():
                continue
            if self.connection.execute(
                "SELECT 1 FROM entries WHERE recording=?", (path.name,)
            ).fetchone():
                continue
            try:
                transcript = json.loads(path.with_suffix(".json").read_text())
                if transcript.get("status") != "completed" or not transcript.get("text"):
                    continue
                try:
                    response = json.loads(path.with_suffix(".response.json").read_text())
                except (OSError, ValueError):
                    response = {}
                answer = response.get("text", "") if response.get("status") == "completed" else ""
                self.archive_turn(
                    legacy, path.name, transcript["text"], answer, path.stat().st_mtime
                )
            except (OSError, ValueError, TypeError, AttributeError):
                continue

    def remember(self, topic: str, content: str) -> dict:
        if not topic.strip() or not content.strip():
            raise ValueError("A topic and non-empty memory are required.")
        now = self.clock()
        with self.connection:
            row = self.connection.execute(
                """
                INSERT INTO entries (id,kind,topic,content,created_at,updated_at,exposure)
                VALUES (?,'note',?,?,?,?,?)
                ON CONFLICT(topic,content) WHERE kind='note' DO UPDATE SET updated_at=excluded.updated_at
                RETURNING id
            """,
                (uuid4().hex, topic.strip(), content.strip(), now, now, self.sharing_mask),
            ).fetchone()
        return {"saved": True, "id": row["id"], "topic": topic.strip()}

    def search(self, query: str, limit: int = 5, offset: int = 0) -> dict:
        import re

        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Use 1 to 100 results and a non-negative offset.")
        if not query.strip():
            rows = self.connection.execute(
                """
                SELECT id,kind,topic,created_at,updated_at,substr(content,1,240) AS excerpt
                FROM entries WHERE (exposure & ~?)=0 ORDER BY updated_at DESC,rowid DESC LIMIT ? OFFSET ?
            """,
                (self.sharing_mask, limit, offset),
            ).fetchall()
            return {"matches": [dict(row) for row in rows], "offset": offset, "as_of": self.clock()}
        words = re.findall(r"\w+", query)
        if not words:
            return {"matches": []}
        expression = " OR ".join('"' + word.replace('"', '""') + '"' for word in words)
        rows = self.connection.execute(
            """
            SELECT e.id,e.kind,e.topic,e.created_at,e.updated_at,
                   snippet(entries_search,1,'','',' … ',32) AS excerpt
            FROM entries_search JOIN entries e ON e.rowid=entries_search.rowid
            WHERE entries_search MATCH ? AND (e.exposure & ~?)=0 ORDER BY bm25(entries_search),e.updated_at DESC
            LIMIT ? OFFSET ?
        """,
            (expression, self.sharing_mask, limit, offset),
        ).fetchall()
        return {"matches": [dict(row) for row in rows], "offset": offset, "as_of": self.clock()}

    def read(self, memory_id: str) -> dict:
        row = self.connection.execute(
            "SELECT id,kind,topic,content,created_at,updated_at FROM entries WHERE id=? AND (exposure & ~?)=0",
            (memory_id, self.sharing_mask),
        ).fetchone()
        return {"found": bool(row), **(dict(row) if row else {})}

    def source(self, memory_id):
        row = self.connection.execute(
            "SELECT recording FROM entries WHERE id=?", (memory_id,)
        ).fetchone()
        if not row or not row["recording"]:
            raise ValueError("This entry has no recording.")
        return source_state(self.path.parent, row["recording"])

    def forget(self, memory_id: str, *, approved_sources=None) -> dict:
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ValueError("A non-empty memory ID is required.")
        with self.connection:
            row = self.connection.execute(
                "SELECT recording FROM entries WHERE id=?", (memory_id,)
            ).fetchone()
            if row is None:
                return {"deleted": False, "id": memory_id, "reason": "not_found"}
            if approved_sources is not None:
                remove_sources(self.path.parent, row["recording"], approved_sources)
            if row["recording"] is not None:
                self.connection.execute(
                    "INSERT OR IGNORE INTO forgotten_recordings VALUES (?)", (row["recording"],)
                )
            self.connection.execute("DELETE FROM entries WHERE id=?", (memory_id,))
        result = {"deleted": True, "id": memory_id}
        if approved_sources is not None:
            result["sources_removed"] = True
        return result
