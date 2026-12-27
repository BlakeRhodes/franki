"""Rolling conversation history, topic context and a searchable local archive."""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from langsmith import tracing_context

from franki.retention import remove_sources, source_state
from franki.retrieval import (
    QUERY_CHARS,
    RECALL_LIMIT,
    ArchiveRetriever,
    History,
    day_bounds,
    recall_query,
    recent_history,
)

TOPIC_TIMEOUT = 30 * 60
ARCHIVE_TOPIC = "recording_archive"
MAX_CONTEXT = 3
MAX_TOPICS = 24


class MemoryStore:
    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock
        # Bit 1 permits file/external content, bit 2 command results, bit 4 web research.
        # Unclassified legacy entries require both. A provider-facing store
        # receives the narrower mask from the active administration settings.
        self.sharing_mask = 3
        self.exclude_recording = None
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            path.touch(mode=0o600)
        self.connection = sqlite3.connect(path, timeout=10)
        self.connection.row_factory = sqlite3.Row
        first_index = (
            self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='entries_search'"
            ).fetchone()
            is None
        )
        self.connection.executescript("""
            PRAGMA foreign_keys=ON;
            BEGIN;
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
            CREATE INDEX IF NOT EXISTS topic_turns ON entries(topic_id,created_at);
            CREATE INDEX IF NOT EXISTS recent_entries ON entries(updated_at);
            CREATE INDEX IF NOT EXISTS entries_by_date ON entries(created_at);
            CREATE INDEX IF NOT EXISTS recent_topics ON topics(last_active);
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

        with self.connection:
            columns = {row[1] for row in self.connection.execute("PRAGMA table_info(entries)")}
            if "exposure" not in columns:
                self.connection.execute(
                    "ALTER TABLE entries ADD COLUMN exposure INTEGER NOT NULL DEFAULT 3"
                )
            if "activity" not in columns:
                # Keep tool metadata out of the FTS index, reply text and audit logs.
                self.connection.execute("ALTER TABLE entries ADD COLUMN activity TEXT")
            if first_index:
                # External-content FTS triggers only index future writes.
                self.connection.execute(
                    "INSERT INTO entries_search(entries_search) VALUES ('rebuild')"
                )

    def close(self):
        self.connection.close()

    def active_topics(self, mask=3) -> list[dict]:
        rows = self.connection.execute(
            """SELECT id,title,last_active FROM topics WHERE last_active > ?
               AND EXISTS (SELECT 1 FROM entries WHERE topic_id=topics.id AND (exposure & ~?)=0)
               ORDER BY last_active DESC,rowid DESC LIMIT ?""",
            (self.clock() - TOPIC_TIMEOUT, mask, MAX_TOPICS),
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

    def topic_for_recording(self, recording: str, *, mask=3) -> dict | None:
        row = self.connection.execute(
            """
            SELECT t.id,t.title,t.last_active FROM topics t JOIN entries e ON e.topic_id=t.id
            WHERE e.recording=? AND t.last_active > ? AND (e.exposure & ~?)=0
        """,
            (recording, self.clock() - TOPIC_TIMEOUT, mask),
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
        return self.history(topic_id, exclude_recording, mask=mask).messages

    def history(self, topic_id, recording, *, mask, rolling=False, limit=-1) -> History:
        # Disjoint date ranges let SQLite stream from the date and topic indexes
        # without sorting, duplicating exchanges or scanning the entire archive.
        rows = self.connection.execute(
            """
            WITH eligible AS NOT MATERIALIZED (
                SELECT e.rowid AS seq,e.created_at,e.topic_id,e.id,e.recording,
                       e.user_text,e.assistant_text,e.activity,e.created_at > :cutoff AS recent
                FROM entries e JOIN topics t ON e.topic_id=t.id
                WHERE t.last_active > :cutoff AND t.id != :archive AND e.kind='conversation'
                  AND e.user_text != '' AND e.assistant_text != ''
                  AND e.recording IS NOT :current AND (e.exposure & ~:mask)=0
            )
            SELECT * FROM eligible WHERE :rolling AND created_at > :cutoff
            UNION ALL
            SELECT * FROM eligible WHERE topic_id=:topic AND (NOT :rolling OR created_at <= :cutoff)
            ORDER BY created_at DESC,seq DESC LIMIT :limit
        """,
            {
                "topic": topic_id,
                "current": recording,
                "mask": mask,
                "rolling": rolling,
                "archive": ARCHIVE_TOPIC,
                "cutoff": self.clock() - TOPIC_TIMEOUT,
                "limit": limit,
            },
        )
        with closing(rows):
            return recent_history(rows, share_files=bool(mask & 1))

    async def recall(self, text, recording, *, mask, history_ids):
        """Look up a few related excerpts without changing the local browser's permissions."""
        query = recall_query(text)
        if not query:
            return []
        retriever = ArchiveRetriever(
            database=self.path,
            mask=mask,
            exclude_recording=recording,
            history_ids=history_ids,
            kind=None,
            bounds=None,
            limit=RECALL_LIMIT,
            offset=0,
        )
        with tracing_context(enabled=False, parent=False):
            docs = await retriever.ainvoke(query)
        return retriever.page(docs, self.clock())["matches"]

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
        activity=None,
    ):
        now = self.clock()
        content = f"User: {user_text}"
        if assistant_text:
            content += f"\nFranki: {assistant_text}"
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO entries
                (id,kind,topic,content,created_at,updated_at,topic_id,recording,user_text,assistant_text,exposure,activity)
                SELECT ?,'conversation',?,?,?,?,?,?,?,?,?,?
                WHERE NOT EXISTS (SELECT 1 FROM forgotten_recordings WHERE recording=?)
                ON CONFLICT(recording) DO UPDATE SET
                    topic=excluded.topic, content=excluded.content, updated_at=excluded.updated_at,
                    topic_id=excluded.topic_id, user_text=excluded.user_text,
                    assistant_text=excluded.assistant_text, exposure=entries.exposure | excluded.exposure,
                    activity=coalesce(excluded.activity,entries.activity)
                WHERE excluded.assistant_text != ''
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
                    json.dumps(activity, ensure_ascii=False) if activity else None,
                    recording,
                ),
            )

    def finish_research(self, record):
        """Update only the originating acknowledgment, even after a topic change."""
        tracking = {"tool": "research", "id": record["id"]}
        result = {**tracking, "status": record["status"]}
        if record.get("filename"):
            result["filename"] = record["filename"]
            if record.get("follow_up"):
                result["pending"] = "The original note update needs a live request to continue."
        with self.connection:
            row = self.connection.execute(
                "SELECT activity FROM entries WHERE recording=?", (record["recording"],)
            ).fetchone()
            if not row or not row[0]:
                return
            actions = json.loads(row[0])
            if tracking in actions:
                actions[actions.index(tracking)] = result
                self.connection.execute(
                    "UPDATE entries SET activity=? WHERE recording=? AND activity=?",
                    (json.dumps(actions, ensure_ascii=False), record["recording"], row[0]),
                )

    def _archive_topic(self):
        legacy = {"id": ARCHIVE_TOPIC, "title": "Earlier conversations"}
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO topics VALUES (?,?,?,?)",
                (legacy["id"], legacy["title"], self.clock(), self.clock() - TOPIC_TIMEOUT - 1),
            )
        return legacy

    def archive_unrouted(self, path: Path, text: str, answer: str = "", *, exposure: int):
        """Keep an offline transcript or retry without reviving a topic or routing it again."""
        row = self.connection.execute(
            "SELECT topic_id AS id, topic AS title FROM entries WHERE recording=?",
            (path.name,),
        ).fetchone()
        if row and not answer:
            return
        created_at = None
        if not row:
            try:
                created_at = path.stat().st_mtime
            except FileNotFoundError:
                pass  # Retention can remove the audio before a transcript is retried.
        self.archive_turn(
            row or self._archive_topic(), path.name, text, answer, created_at, exposure=exposure
        )

    def import_recordings(self, directory: Path):
        """Archive old recordings without pretending their topics were classified."""
        legacy = self._archive_topic()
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
                    legacy,
                    path.name,
                    transcript["text"],
                    answer,
                    path.stat().st_mtime,
                    exposure=7
                    if any(
                        isinstance(t, dict) and t.get("server") == "web"
                        for t in (response.get("tools_used") or [])
                    )
                    else 3,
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

    def _retriever(self, query, limit, offset, kind, day):
        if (
            type(limit) is not int
            or type(offset) is not int
            or not 1 <= limit <= 100
            or not 0 <= offset < 2**63
        ):
            raise ValueError("Use 1 to 100 results and a non-negative offset.")
        if kind not in (None, "conversation", "note"):
            raise ValueError("Choose conversation or note.")
        if not isinstance(query, str) or len(query) > QUERY_CHARS:
            raise ValueError(f"Use at most {QUERY_CHARS} search characters.")
        return ArchiveRetriever(
            database=self.path,
            mask=self.sharing_mask,
            exclude_recording=self.exclude_recording,
            kind=kind,
            bounds=day_bounds(day, self.clock()),
            limit=limit,
            offset=offset,
        )

    def search(self, query: str, limit: int = 5, offset: int = 0, *, kind=None, day=None) -> dict:
        retriever = self._retriever(query, limit, offset, kind, day)
        # Do not let environment-based LangSmith tracing export private queries or results.
        with tracing_context(enabled=False, parent=False):
            return retriever.page(retriever.invoke(query), self.clock())

    async def asearch(
        self, query: str, limit: int = 5, offset: int = 0, *, kind=None, day=None
    ) -> dict:
        retriever = self._retriever(query, limit, offset, kind, day)
        with tracing_context(enabled=False, parent=False):
            return retriever.page(await retriever.ainvoke(query), self.clock())

    def read(self, memory_id: str, *, context: int = 0) -> dict:
        if type(context) is not int or not 0 <= context <= MAX_CONTEXT:
            raise ValueError(f"Use 0 to {MAX_CONTEXT} surrounding turns.")
        row = self.connection.execute(
            """SELECT id,kind,topic,content,created_at,updated_at,topic_id,rowid
               FROM entries WHERE id=? AND (exposure & ~?)=0
                 AND (? IS NULL OR recording IS NOT ?)""",
            (memory_id, self.sharing_mask, self.exclude_recording, self.exclude_recording),
        ).fetchone()
        if not row:
            return {"found": False}
        entry = dict(row)
        topic_id = entry.pop("topic_id")
        rowid = entry.pop("rowid")
        # Imported recordings share a placeholder topic, not a real conversation.
        if context and topic_id and topic_id != ARCHIVE_TOPIC:
            for side, comparison, order in (("before", "<", "DESC"), ("after", ">", "ASC")):
                rows = self.connection.execute(
                    f"""SELECT id,created_at,substr(content,1,2000) AS content,
                               length(content)>2000 AS truncated
                        FROM entries WHERE topic_id=? AND kind='conversation'
                          AND (created_at,rowid) {comparison} (?,?)
                          AND (exposure & ~?)=0 AND (? IS NULL OR recording IS NOT ?)
                        ORDER BY created_at {order},rowid {order} LIMIT ?""",
                    (
                        topic_id,
                        row["created_at"],
                        rowid,
                        self.sharing_mask,
                        self.exclude_recording,
                        self.exclude_recording,
                        context,
                    ),
                ).fetchall()
                entry[side] = [
                    {**item, "truncated": bool(item["truncated"])}
                    for item in (reversed(rows) if side == "before" else rows)
                ]
        return {"found": True, **entry}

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
                "SELECT recording,topic_id FROM entries WHERE id=? AND (exposure & ~?)=0",
                (memory_id, self.sharing_mask),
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
            if row["topic_id"] and row["topic_id"] != ARCHIVE_TOPIC:
                removed = self.connection.execute(
                    """DELETE FROM topics WHERE id=?
                       AND NOT EXISTS (SELECT 1 FROM entries WHERE topic_id=topics.id)""",
                    (row["topic_id"],),
                )
                if removed.rowcount:
                    self.connection.execute(
                        "DELETE FROM state WHERE key='active_topic' AND value=?", (row["topic_id"],)
                    )
        result = {"deleted": True, "id": memory_id}
        if approved_sources is not None:
            result["sources_removed"] = True
        return result
