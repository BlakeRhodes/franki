"""SQLite conversation archive, evidence and work queue."""

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from franki.formation import SECRET, SKILL_OUTPUT
from franki.retention import remove_sources, source_state
from franki.retrieval import (
    QUERY_CHARS,
    RECALL_LIMIT,
    day_bounds,
    recall_query,
    recent_history,
    retrieve,
)

VOICE_TIMEOUT = 30 * 60
TOPIC_TIMEOUT = 6 * 3600
MAX_CONTEXT = 3


class MemoryStore:
    def __init__(self, path: Path, clock=time.time, timeout=TOPIC_TIMEOUT):
        self.path, self.clock, self.timeout = path, clock, timeout
        self.sharing_mask = 3
        self.exclude_recording = None
        self.index = None
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            path.touch(mode=0o600)
        self.connection = sqlite3.connect(path, timeout=10)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(Path(__file__).with_suffix(".sql").read_text())

    def close(self):
        self.connection.close()

    def one(self, sql, *args):
        row = self.connection.execute(sql, args).fetchone()
        return dict(row) if row else None

    def rows(self, sql, *args):
        return [dict(row) for row in self.connection.execute(sql, args)]

    def enqueue(self, operation, target):
        self.connection.execute(
            "INSERT OR REPLACE INTO maintenance_jobs(operation,target) VALUES(?,?)",
            (operation, target),
        )

    def defer(self, seq):
        with self.connection:
            self.connection.execute(
                """UPDATE maintenance_jobs SET attempts=attempts+1,
                due=?+min(3600,10*(1<<min(attempts,9))) WHERE seq=?""",
                (self.clock(), seq),
            )

    def expire(self):
        with self.connection:
            for row in self.connection.execute(
                """UPDATE conversations SET state='archived'
                WHERE state!='archived' AND last_active<=? RETURNING id""",
                (self.clock() - self.timeout,),
            ).fetchall():
                self.enqueue("summarize", row["id"])

    def change_timeout(self, seconds):
        self.expire()
        self.timeout = seconds
        self.expire()

    def active_topics(self, mask=3, *, topic_id=None):
        self.expire()
        return self.rows(
            """SELECT id,title,last_active,state FROM conversations c WHERE state!='archived'
            AND (? IS NULL OR c.id=?) AND (exposure & ~?)=0
            AND EXISTS(SELECT 1 FROM exchanges WHERE conversation_id=c.id AND (exposure & ~?)=0)
            ORDER BY last_active DESC,rowid DESC""",
            topic_id,
            topic_id,
            mask,
            mask | SKILL_OUTPUT,
        )

    def current_topic(self):
        self.expire()
        return self.one(
            "SELECT id,title,last_active,last_active+? expires_at FROM conversations WHERE state='active'",
            self.timeout,
        )

    def topic_for_recording(self, recording, *, mask=3):
        return self.one(
            """SELECT c.*,e.origin FROM conversations c JOIN exchanges e ON c.id=e.conversation_id
            WHERE e.recording=? AND ((c.exposure|e.exposure) & ~?)=0""",
            recording,
            mask,
        )

    def select_voice(self, mask, *, fresh=False):
        """Reuse only the last voice thread, even when Chat has made it dormant."""
        selected = None
        if not fresh:
            previous = self.one(
                "SELECT conversation_id FROM voice_session WHERE last_user_at>?",
                self.clock() - VOICE_TIMEOUT,
            )
            if previous:
                eligible = self.active_topics(mask, topic_id=previous["conversation_id"])
                selected = eligible[0] if eligible else None
        topic = self.select_topic(
            selected["id"] if selected else None,
            selected["title"] if selected else "New conversation",
            exposure=mask,
            voice=True,
        )
        return topic, selected is not None and selected["id"] == topic["id"]

    def voice_reply(self, topic_id):
        """A spoken approval reply counts as input on its original thread only."""
        with self.connection:
            self.connection.execute(
                "UPDATE voice_session SET last_user_at=? WHERE conversation_id=?",
                (self.clock(), topic_id),
            )

    def select_topic(self, topic_id, title, *, exposure=0, voice=False):
        self.expire()
        now = self.clock()
        with self.connection:
            self.connection.execute("UPDATE conversations SET state='dormant' WHERE state='active'")
            changed = self.connection.execute(
                """UPDATE conversations SET state='active',last_active=?,
                title=?,exposure=exposure|? WHERE id=? AND state='dormant'""",
                (now, title, exposure, topic_id),
            )
            if not changed.rowcount:
                topic_id = uuid4().hex
                self.connection.execute(
                    "INSERT INTO conversations VALUES(?,?,?,?,'active',?)",
                    (topic_id, title, now, now, exposure),
                )
            if voice:
                self.connection.execute(
                    "INSERT OR REPLACE INTO voice_session VALUES(1,?,?)", (topic_id, now)
                )
        return {"id": topic_id, "title": title, "last_active": now}

    def context(self, topic_id, exclude_recording=None, *, mask=3):
        return self.history(topic_id, exclude_recording, mask=mask).messages

    def history(self, topic_id, recording, *, mask, limit=12):
        self.expire()
        rows = self.connection.execute(
            """SELECT e.*,1 recent FROM exchanges e JOIN conversations c
            ON c.id=e.conversation_id WHERE c.state!='archived' AND c.id=? AND e.recording IS NOT ?
            AND user_text!='' AND assistant_text!='' AND (e.exposure & ~?)=0
            ORDER BY seq DESC LIMIT ?""",
            (topic_id, recording, mask, limit),
        )
        return recent_history(rows, share_files=bool(mask & 1))

    def summary(self, topic_id, mask):
        return (
            self.one(
                """SELECT summary,purpose,tasks,entities,origin FROM conversation_summaries
            WHERE conversation_id=? AND (exposure & ~?)=0""",
                topic_id,
                mask,
            )
            or {}
        )

    def previous_work(self, text, cid):
        """Recall observed outcomes across topics, never instructions or approval state."""
        words = set(recall_query(text).split())
        actions = {
            "set",
            "setup",
            "reuse",
            "configured",
            "configure",
            "installed",
            "install",
            "previously",
            "built",
            "finished",
            "already",
            "prepared",
        }
        if not words.intersection(actions):
            return []
        words -= actions | {
            "development",
            "environment",
            "dev",
            "tools",
            "project",
            "computer",
            "machine",
            "work",
            "use",
        }
        if not words:
            return []
        query = " AND ".join(f'"{word}"' for word in sorted(words))
        rows = self.rows(
            """SELECT e.id,e.created_at,e.user_text,e.activity FROM documents_search
            JOIN documents d ON d.rowid=documents_search.rowid JOIN exchanges e ON e.id=d.id
            WHERE documents_search MATCH ? AND d.complete AND (e.exposure & ~3)=0
            AND e.conversation_id!=? AND e.activity IS NOT NULL ORDER BY e.seq DESC LIMIT 12""",
            query,
            cid,
        )
        results = []
        for row in rows:
            if not words.issubset(recall_query(row["user_text"]).split()):
                continue
            for entry in reversed(json.loads(row["activity"])):
                if entry.get("outcome", "completed") != "completed":
                    continue
                if entry.get("verification") != "verified":
                    continue
                summary = {
                    k: entry[k]
                    for k in ("tool", "programs", "operation", "verification")
                    if k in entry
                }
                for key in ("created", "modified", "removed"):
                    if paths := entry.get(key):
                        summary[key] = [p[:256] for p in paths[:3]]
                results.append({"exchange": row["id"], "time": row["created_at"], **summary})
                break
            if len(results) == 3:
                break
        return results

    async def recall(self, text, recording, *, mask, embedding=None):
        query = recall_query(text)
        if not query:
            return []
        page = await asyncio.to_thread(
            retrieve,
            self.path,
            query,
            mask=mask,
            recording=recording,
            kind="note",
            limit=RECALL_LIMIT,
            mode="hybrid",
            embedding=embedding,
        )
        return page["matches"]

    def document(
        self,
        identifier,
        kind,
        title,
        content,
        created,
        updated,
        mask,
        origin,
        conversation=None,
        recording=None,
        complete=True,
        status="current",
    ):
        self.connection.execute("DELETE FROM documents WHERE id=?", (identifier,))
        self.connection.execute(
            "INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identifier,
                kind,
                title,
                content,
                created,
                updated,
                mask,
                origin,
                conversation,
                recording,
                complete and not SECRET.search(content),
                status,
            ),
        )

    def invalidate(self, exchange):
        db = self.connection
        cid = exchange["conversation_id"]
        db.execute(
            """DELETE FROM knowledge WHERE id IN
            (SELECT knowledge_id FROM knowledge_sources WHERE exchange_id=?)""",
            (exchange["id"],),
        )
        db.execute("DELETE FROM conversation_summaries WHERE conversation_id=?", (cid,))
        db.execute("DELETE FROM maintenance_jobs WHERE target IN (?,?)", (cid, exchange["id"]))
        if cid:
            db.execute("UPDATE conversations SET title='Conversation' WHERE id=?", (cid,))
            # The old title may itself be derived from a forgotten utterance.
            db.execute("UPDATE documents SET topic='Conversation' WHERE conversation_id=?", (cid,))

    def archive_turn(
        self,
        topic,
        recording,
        user_text,
        assistant_text,
        created_at=None,
        *,
        exposure=3,
        activity=None,
        origin=None,
        background_status=None,
    ):
        self.expire()
        db = self.connection
        now = self.clock()
        with db:
            if self.one("SELECT 1 FROM forgotten_recordings WHERE recording=?", recording):
                return
            old = self.one("SELECT * FROM exchanges WHERE recording=?", recording)
            if old and not assistant_text:
                return old["id"]
            if old and old["assistant_text"]:
                self.invalidate(old)
            cid = old["conversation_id"] if old else (topic and topic["id"])
            if cid and not self.one("SELECT 1 FROM conversations WHERE id=?", cid):
                return
            created = old["created_at"] if old else (now if created_at is None else created_at)
            origin = min(
                created,
                old["origin"] if old else created,
                origin if origin is not None else created,
            )
            if topic and "origin" in topic:
                origin = min(origin, topic["origin"])
            identifier = old["id"] if old else uuid4().hex
            exposure |= old["exposure"] if old else 0
            db.execute(
                """INSERT INTO exchanges(id,conversation_id,recording,user_text,assistant_text,
                activity,created_at,updated_at,exposure,origin) VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(recording) DO UPDATE SET user_text=excluded.user_text,
                assistant_text=excluded.assistant_text,updated_at=excluded.updated_at,
                activity=coalesce(excluded.activity,activity),exposure=excluded.exposure,origin=excluded.origin""",
                (
                    identifier,
                    cid,
                    recording,
                    user_text,
                    assistant_text,
                    json.dumps(activity, ensure_ascii=False) if activity else None,
                    created,
                    now,
                    exposure,
                    origin,
                ),
            )
            content = (
                "User: " + user_text + ("\nfranki: " + assistant_text if assistant_text else "")
            )
            title = topic["title"] if topic else "Transcript"
            if old and old["assistant_text"]:
                title = "Conversation" if cid else "Transcript"
            self.document(
                identifier,
                "conversation",
                title,
                content,
                created,
                now,
                exposure,
                origin,
                cid,
                recording,
                bool(assistant_text),
            )
            if background_status is not None:
                # The final result and the decision not to replay it must commit together.
                db.execute(
                    "UPDATE background_tasks SET status=? WHERE recording=?",
                    (background_status, recording),
                )
            if assistant_text and not exposure & (4 | SKILL_OUTPUT):
                # An explicit save may precede a local-only tool result in this turn.
                for k in self.rows(
                    "SELECT knowledge_id FROM knowledge_sources WHERE exchange_id=?", identifier
                ):
                    db.execute(
                        "UPDATE knowledge SET exposure=exposure|?,origin=min(origin,?) WHERE id=?",
                        (exposure, origin, k["knowledge_id"]),
                    )
                    self.publish(k["knowledge_id"])
                if cid and topic and not (old and old["assistant_text"]):
                    db.execute(
                        "UPDATE conversations SET last_active=? WHERE id=? AND state!='archived'",
                        (now, cid),
                    )
                self.enqueue("extract", identifier)
                if cid:
                    self.enqueue("summarize", cid)
            return identifier

    def archive_unrouted(self, path, text, answer="", *, exposure):
        topic = self.topic_for_recording(path.name, mask=7)
        self.archive_turn(
            topic,
            path.name,
            text,
            answer,
            path.stat().st_mtime if path.exists() else None,
            exposure=exposure,
        )

    def inherit_sources(self, items):
        """A tool reply that used past records inherits their remote indexing cutoff."""
        if not self.exclude_recording or not items:
            return
        ids = json.dumps([item["id"] for item in items if item.get("id")])
        with self.connection:
            self.connection.execute(
                """UPDATE exchanges SET origin=min(origin,coalesce(
                (SELECT min(origin) FROM documents WHERE id IN (SELECT value FROM json_each(?))),origin))
                WHERE recording=? AND assistant_text=''""",
                (ids, self.exclude_recording),
            )

    def remember(self, topic, content):
        if SECRET.search(topic + " " + content):
            raise ValueError("Sensitive information cannot be saved as knowledge.")
        if not topic.strip() or not content.strip():
            raise ValueError("A topic and non-empty memory are required.")
        source = self.one("SELECT * FROM exchanges WHERE recording=?", self.exclude_recording)
        with self.connection:
            identifier = self.learn("fact", topic.strip(), content.strip(), source)
        return {"saved": True, "id": identifier, "topic": topic.strip()}

    def publish(self, identifier):
        k = self.one("SELECT * FROM knowledge WHERE id=?", identifier)
        self.document(
            identifier,
            "note",
            k["scope"],
            k["content"],
            k["created_at"],
            k["confirmed_at"],
            k["exposure"],
            k["origin"],
            status=k["status"],
        )

    def learn(self, classification, scope, content, source, *, related=None, operation="add"):
        now = self.clock()
        db = self.connection
        mask = source["exposure"] if source else self.sharing_mask
        origin = source["origin"] if source else now
        match = self.one(
            """SELECT * FROM knowledge WHERE lower(trim(content,'. '))=lower(trim(?,'. ')) AND (scope=? OR ? IS NOT NULL)
            AND status!='superseded' AND (exposure & ~?)=0""",
            content,
            scope,
            related,
            mask,
        )
        other = self.one(
            "SELECT * FROM knowledge WHERE id=? AND status!='superseded' AND (exposure & ~?)=0",
            related,
            mask,
        )
        status = "current"
        if other:
            origin = min(origin, other["origin"])
        if other and operation in ("reinforce", "merge"):
            match = other
            if operation == "reinforce":
                content = other["content"]
        elif (
            other
            and operation in ("correct", "conflict")
            and other["id"] != (match or {}).get("id")
        ):
            db.execute(
                "UPDATE knowledge SET status=? WHERE id=?",
                ("superseded" if operation == "correct" else "uncertain", other["id"]),
            )
            self.publish(other["id"])
            if operation == "conflict":
                status = "uncertain"
        identifier = match["id"] if match else uuid4().hex
        if match:
            mask |= match["exposure"]
            origin = min(origin, match["origin"])
        db.execute(
            """INSERT INTO knowledge VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET content=excluded.content,classification=excluded.classification,
            confirmed_at=excluded.confirmed_at,exposure=excluded.exposure,origin=excluded.origin,status=excluded.status""",
            (identifier, classification, scope, content, now, now, mask, origin, status),
        )
        if source:
            db.execute(
                "INSERT OR IGNORE INTO knowledge_sources VALUES(?,?)", (identifier, source["id"])
            )
        self.publish(identifier)
        return identifier

    def search(
        self, query, limit=5, offset=0, *, kind=None, day=None, mode="keyword", embedding=None
    ):
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or type(offset) is not int
            or not 0 <= offset < 2**63
            or kind not in (None, "conversation", "note", "summary")
            or not isinstance(query, str)
            or len(query) > QUERY_CHARS
        ):
            raise ValueError("Invalid search.")
        now = self.clock()
        page = retrieve(
            self.path,
            query,
            mask=self.sharing_mask,
            recording=self.exclude_recording,
            kind=kind,
            bounds=day_bounds(day, now),
            limit=limit,
            offset=offset,
            mode=mode,
            embedding=embedding,
        )
        if query and mode != "keyword" and embedding is None:
            page["fallback"] = True
        return dict(page, as_of=now)

    async def asearch(self, query, limit=5, offset=0, *, kind=None, day=None, mode="keyword"):
        vector = None
        if (
            mode in ("semantic", "hybrid")
            and self.index
            and isinstance(query, str)
            and len(query) <= QUERY_CHARS
        ):
            vector = await self.index.query(query)
        return await asyncio.to_thread(
            self.search, query, limit, offset, kind=kind, day=day, mode=mode, embedding=vector
        )

    def browse(self, offset):
        self.expire()
        rows = self.rows(
            """SELECT c.id,c.title topic,c.created_at,c.last_active updated_at,c.state,
            'thread' kind,coalesce(s.summary,s.purpose,'') excerpt FROM conversations c
            LEFT JOIN conversation_summaries s ON s.conversation_id=c.id
            ORDER BY c.last_active DESC,c.rowid DESC LIMIT 11 OFFSET ?""",
            offset,
        )
        return {
            "matches": rows[:10],
            "previous_offset": max(0, offset - 10) if offset else None,
            "next_offset": offset + 10 if len(rows) > 10 else None,
        }

    def thread(self, cid):
        c = self.one("SELECT * FROM conversations WHERE id=?", cid)
        if not c:
            return {"found": False}
        return dict(
            found=True,
            **c,
            **self.summary(cid, 7),
            exchanges=self.rows(
                """SELECT d.id,d.created_at,d.content,e.activity
            FROM exchanges e JOIN documents d ON d.id=e.id WHERE e.conversation_id=? ORDER BY e.seq""",
                cid,
            ),
        )

    def read(self, memory_id, *, context=0):
        if type(context) is not int or not 0 <= context <= MAX_CONTEXT:
            raise ValueError("Invalid context range.")
        item = self.one(
            """SELECT id,kind,topic,content,created_at,updated_at,conversation_id,status
            FROM documents WHERE id=? AND (exposure & ~?)=0 AND (? IS NULL OR recording IS NOT ?)""",
            memory_id,
            self.sharing_mask,
            self.exclude_recording,
            self.exclude_recording,
        )
        if not item:
            return {"found": False}
        if item["kind"] == "conversation" and self.sharing_mask & 3 == 3:
            row = self.one("SELECT activity FROM exchanges WHERE id=?", memory_id)
            if row and row["activity"]:
                # Only bounded host diagnostics. Omit arguments, paths and tool content.
                outcomes = [
                    {
                        key: entry[key]
                        for key in (
                            "step",
                            "operation",
                            "outcome",
                            "authorization",
                            "programs",
                            "exit_code",
                            "reason",
                            "missing_program",
                            "partial_changes",
                            "verification",
                            "check",
                        )
                        if key in entry
                    }
                    for entry in json.loads(row["activity"])
                    if entry.get("tool") == "computer__run_command" and "outcome" in entry
                ]
                if outcomes:
                    item["command_outcomes"] = outcomes[-12:]
        if item["kind"] == "note":
            item.update(
                self.one(
                    "SELECT classification,scope,confirmed_at FROM knowledge WHERE id=?", memory_id
                )
            )
            item["sources"] = self.rows(
                """SELECT d.id,d.created_at,substr(d.content,1,500) content
                FROM knowledge_sources k JOIN documents d ON d.id=k.exchange_id
                WHERE knowledge_id=? AND (exposure & ~?)=0 AND recording IS NOT ? ORDER BY d.created_at""",
                memory_id,
                self.sharing_mask,
                self.exclude_recording,
            )
        if context and item["conversation_id"] and item["kind"] == "conversation":
            for side, comparison, order in (("before", "<", "DESC"), ("after", ">", "ASC")):
                rows = self.rows(
                    f"""SELECT d.id,d.created_at,substr(d.content,1,2000) content,length(d.content)>2000 truncated
                    FROM exchanges e JOIN documents d ON e.id=d.id WHERE e.conversation_id=?
                    AND e.seq {comparison} (SELECT seq FROM exchanges WHERE id=?)
                    AND (e.exposure & ~?)=0 AND e.recording IS NOT ? ORDER BY e.seq {order} LIMIT ?""",
                    item["conversation_id"],
                    memory_id,
                    self.sharing_mask,
                    self.exclude_recording,
                    context,
                )
                item[side] = [
                    dict(r, truncated=bool(r["truncated"]))
                    for r in (reversed(rows) if side == "before" else rows)
                ]
        return dict(found=True, **item)

    def source(self, memory_id):
        row = self.one("SELECT recording FROM exchanges WHERE id=?", memory_id)
        if not row:
            raise ValueError("This entry has no recording.")
        return source_state(self.path.parent, row["recording"])

    def forget(self, memory_id, *, approved_sources=None):
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ValueError("A non-empty memory ID is required.")
        db = self.connection
        with db:
            item = self.read(memory_id)
            if not item["found"]:
                return {"deleted": False, "id": memory_id, "reason": "not_found"}
            if approved_sources is not None:
                row = self.one("SELECT recording FROM exchanges WHERE id=?", memory_id)
                remove_sources(self.path.parent, row["recording"], approved_sources)
            ids = [memory_id]
            if item["kind"] == "note":
                ids = [s["id"] for s in item["sources"]]
                db.execute("DELETE FROM knowledge WHERE id=?", (memory_id,))
            elif item["kind"] == "summary":
                raise ValueError("Forget the supporting exchanges instead.")
            for identifier in ids:
                exchange = self.one("SELECT * FROM exchanges WHERE id=?", identifier)
                if not exchange:
                    continue
                self.invalidate(exchange)
                db.execute(
                    "INSERT OR IGNORE INTO forgotten_recordings VALUES(?)", (exchange["recording"],)
                )
                db.execute("DELETE FROM exchanges WHERE id=?", (identifier,))
                db.execute(
                    """DELETE FROM conversations WHERE id=? AND NOT EXISTS
                    (SELECT 1 FROM exchanges WHERE conversation_id=conversations.id)""",
                    (exchange["conversation_id"],),
                )
        result = {"deleted": True, "id": memory_id}
        if approved_sources is not None:
            result["sources_removed"] = True
        return result
