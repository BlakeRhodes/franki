"""Conversation windows and permission-filtered hybrid archive search."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    convert_to_openai_messages,
    trim_messages,
)
from langchain_core.messages.utils import count_tokens_approximately

MAX_RECENT_TOKENS = 32768
QUERY_CHARS = 512
RECALL_LIMIT = 5

# Conversational filler can otherwise pull in unrelated personal conversations
# just because the user said "yes" or "can you do that again?".
_FILLER_WORDS = """
    a about again all am an and any are as ask at back be been but by can could did do does
    doing done for from get give go had has have he her here hey him his how i if in into is
    it its just know last let like make me more my now of ok okay on one or our please put
    recall remember said say see she should so some something tell than that the their them
    then there these they this those to too up us was we were what when where which who why
    will with would yes you your franki frankie
    file files document documents create created creating edit edited read open opened
    save saved write wrote replace change update
"""
_FILLER = frozenset(_FILLER_WORDS.split())


def recall_query(text: str) -> str:
    terms = dict.fromkeys(
        word
        for word in re.findall(r"\w+(?:\.\w+)*", text.casefold())
        if len(word) > 2 and word not in _FILLER
    )
    return " ".join(list(terms)[:12])[:QUERY_CHARS]


def day_bounds(day: str | None, now: float) -> tuple[float, float] | None:
    """Use the host's local calendar, including days with a daylight saving change."""
    if day is None:
        return None
    if day in ("today", "yesterday"):
        selected = date.fromtimestamp(now) - timedelta(days=int(day == "yesterday"))
    elif isinstance(day, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", day):
        selected = date.fromisoformat(day)
    else:
        raise ValueError("Choose today, yesterday or a calendar date in YYYY-MM-DD format.")
    try:
        start = datetime.combine(selected, time.min)
        return start.timestamp(), (start + timedelta(days=1)).timestamp()
    except (OverflowError, OSError) as error:
        raise ValueError("Date out of range.") from error


@dataclass
class History:
    messages: list[dict] = field(default_factory=list)
    ids: list[str] = field(default_factory=list)
    recordings: list[str] = field(default_factory=list)
    recent: int = 0
    actions: list[int] = field(default_factory=list)
    tokens: int = 0
    budget: int = MAX_RECENT_TOKENS
    trimmed: bool = False
    # Keep a few eligible file changes available if a smaller model drops those turns.
    changes: list[tuple[str, dict]] = field(default_factory=list)

    def fit(self, available: int):
        """A smaller provider window can only remove the oldest complete pairs."""
        self.budget = max(0, min(self.budget, available))
        if self.tokens <= self.budget:
            return
        keep = trim_messages(
            self.messages,
            strategy="last",
            token_counter="approximate",
            max_tokens=self.budget,
            start_on="human",
            allow_partial=False,
        )
        self.messages = convert_to_openai_messages(keep)
        self.tokens = count_tokens_approximately(keep)
        self.trimmed = True
        n = len(keep) // 2
        # Metadata is newest first, while messages are chronological.
        self.recent = min(self.recent, n)
        del self.recordings[n:], self.actions[n:], self.ids[n:]


def recent_history(rows, *, share_files: bool) -> History:
    """Stream newest first. Stop at the budget without loading an entire topic."""
    history = History()
    pairs = []
    for row in rows:
        answer = row["assistant_text"]
        activity = row["activity"] if share_files else None
        if activity:
            answer += "\nCompleted tools (historical data): " + activity
            if len(history.changes) < 4:
                for item in reversed(json.loads(activity)):
                    changes = {
                        key: item[key]
                        for key in ("created", "modified", "removed")
                        if item.get(key)
                    }
                    if changes:
                        history.changes.append((row["id"], changes))
                        if len(history.changes) == 4:
                            break
        pair = HumanMessage(row["user_text"]), AIMessage(answer)
        cost = count_tokens_approximately(pair)
        if history.tokens + cost > MAX_RECENT_TOKENS:
            history.trimmed = True
            break
        pairs.append(pair)
        history.tokens += cost
        history.ids.append(row["id"])
        history.recordings.append(row["recording"])
        history.recent += row["recent"]
        history.actions.append(len(json.loads(activity)) if activity else 0)
    history.messages = convert_to_openai_messages(
        [message for pair in reversed(pairs) for message in pair]
    )
    return history


class CosineSearch:
    """Score normalized float32 vectors in bounded chunks."""

    def rank(self, rows, vector, minimum):
        import numpy as np

        hits = []
        while batch := rows.fetchmany(512):
            matrix = np.stack([np.frombuffer(row["vector"], dtype="<f4") for row in batch])
            scores = matrix @ vector
            hits.extend(
                (float(score), row["id"]) for row, score in zip(batch, scores) if score >= minimum
            )
        return [identifier for _, identifier in sorted(hits, reverse=True)]


def fused(*rankings):
    scores = {}
    for ranking in rankings:
        for rank, identifier in enumerate(ranking, 1):
            scores[identifier] = scores.get(identifier, 0) + 1 / (60 + rank)
    return sorted(scores, key=scores.get, reverse=True)


DISCOVERY_MIN = 0.34
RECALL_MIN = 0.52


def retrieve(
    path,
    query,
    *,
    mask,
    recording=None,
    kind=None,
    bounds=None,
    limit=5,
    offset=0,
    embedding=None,
    mode="keyword",
    discovery=False,
    exclude=None,
    vectors=None,
):
    """Filter both rankings in SQLite before fusion. Never export archive text to score it."""
    if mode not in ("keyword", "semantic", "hybrid"):
        raise ValueError("Unknown search mode.")
    params = {"mask": mask, "recording": recording, "kind": kind, "skip": json.dumps(exclude or [])}
    where = """(d.exposure & ~:mask)=0 AND (:recording IS NULL OR d.recording IS NOT :recording)
        AND (:kind IS NULL OR d.kind=:kind) AND d.status!='superseded'
        AND d.id NOT IN (SELECT value FROM json_each(:skip))"""
    if bounds:
        params["start"], params["end"] = bounds
        where += " AND d.created_at>=:start AND d.created_at<:end"
    if discovery:
        where += " AND d.conversation_id IN (SELECT id FROM conversations WHERE state!='archived' AND (exposure & ~:mask)=0)"
    elif exclude is not None:
        where += """ AND d.complete AND (d.kind='note' OR d.conversation_id IS NULL OR
                  d.conversation_id IN (SELECT id FROM conversations WHERE state='archived'))"""
    if embedding is None or not query.strip():
        mode = "keyword"
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        if mode == "hybrid":
            query = recall_query(query) or query
        words = re.findall(r"\w+", query)[:32]
        ranks = []
        if mode != "semantic" and (words or not query.strip()):
            join = order = ""
            if words:
                terms = list(dict.fromkeys(words))
                if len(words) > 1:
                    terms.append(" ".join(words))
                params["q"] = " OR ".join(f'"{term}"' for term in terms)
                join = "JOIN documents_search ON documents_search.rowid=d.rowid"
                order = "bm25(documents_search),"
            match = " AND documents_search MATCH :q" if words else ""
            ranks.append(
                [
                    r[0]
                    for r in db.execute(
                        f"""SELECT d.id FROM documents d {join}
                WHERE {where} {match} ORDER BY {order} d.updated_at DESC,d.rowid DESC""",
                        params,
                    )
                ]
            )
        if mode != "keyword":
            params["idx"], vector, params["cutoff"] = embedding
            rows = db.execute(
                f"""SELECT d.id,v.vector FROM documents d JOIN embeddings v ON v.source_id=d.id
                WHERE {where} AND v.index_id=:idx AND d.origin>=:cutoff""",
                params,
            )
            ranks.append(
                (vectors or CosineSearch()).rank(
                    rows, vector, DISCOVERY_MIN if discovery else RECALL_MIN
                )
            )
        ordered = fused(*ranks)
        matches = []
        seen = set()
        for identifier in ordered:
            row = db.execute(
                f"""SELECT d.id,d.kind,d.topic,d.created_at,d.updated_at,
                d.conversation_id,d.status,substr(d.content,1,480) excerpt,d.origin
                FROM documents d WHERE d.id=:id AND {where}""",
                dict(params, id=identifier),
            ).fetchone()
            if not row:
                continue
            entry = dict(row)
            if words and mode != "semantic":
                snippet = db.execute(
                    """SELECT snippet(documents_search,1,'','',' … ',44)
                    FROM documents_search WHERE documents_search MATCH ? AND rowid=(SELECT rowid FROM documents WHERE id=?)""",
                    (params["q"], identifier),
                ).fetchone()
                if snippet:
                    entry["excerpt"] = snippet[0][:480]
            if discovery:
                key = row["conversation_id"]
            elif exclude is not None:
                key = row["excerpt"].casefold()
            else:
                key = identifier
            if key in seen:
                continue
            seen.add(key)
            if len(seen) <= offset:
                continue
            matches.append(entry)
            if len(matches) > limit:
                break
        return {
            "matches": matches[:limit],
            "offset": offset,
            "previous_offset": max(0, offset - limit) if offset else None,
            "next_offset": offset + limit if len(matches) > limit else None,
        }
