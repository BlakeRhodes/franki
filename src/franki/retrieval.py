"""LangChain history and retrieval over Franki's existing SQLite archive."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from langchain_core.documents import Document
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    convert_to_openai_messages,
    trim_messages,
)
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.retrievers import BaseRetriever

HISTORY_TOKENS = 300_000
QUERY_CHARS = 512
RECALL_LIMIT = 4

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
    budget: int = HISTORY_TOKENS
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
        if history.tokens + cost > HISTORY_TOKENS:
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


class ArchiveRetriever(BaseRetriever):
    """Return excerpts and stable IDs only. Apply permissions before ranking and paging."""

    database: Path
    mask: int
    exclude_recording: str | None
    kind: str | None
    bounds: tuple[float, float] | None
    limit: int
    offset: int
    # None is an explicit archive search, including unanswered transcripts.
    history_ids: list[str] | None = None

    def _get_relevant_documents(self, query: str, *, run_manager) -> list[Document]:
        params = {
            "mask": self.mask,
            "current": self.exclude_recording,
            "kind": self.kind,
            "limit": self.limit + 1,
            "offset": self.offset,
        }
        # Only fixed SQL fragments are used below. Model and user inputs are bound.
        columns = "e.id, e.kind, e.topic, e.created_at, e.updated_at"
        dates = ""
        if self.bounds:
            dates = "AND e.created_at >= :start AND e.created_at < :end"
            params["start"], params["end"] = self.bounds
        automatic = ""
        if self.history_ids is not None:
            automatic = """AND (e.kind='note' OR (e.user_text != '' AND e.assistant_text != ''))
                           AND e.id NOT IN (SELECT value FROM json_each(:history))"""
            params["history"] = json.dumps(self.history_ids)
        if query.strip():
            words = re.findall(r"\w+", query)[:32]
            if not words:
                return []
            # Match any literal keyword but give the complete phrase an extra BM25 hit.
            terms = list(dict.fromkeys(words))
            if len(words) > 1:
                terms.append(" ".join(words))
            params["query"] = " OR ".join(f'"{term}"' for term in terms)
            select = f"""
                SELECT {columns}, substr(snippet(entries_search,1,'','',' … ',32),1,320) AS excerpt
                FROM entries_search JOIN entries e ON e.rowid=entries_search.rowid
                WHERE entries_search MATCH :query AND
            """
            rank = "bm25(entries_search),"
        else:
            select = f"SELECT {columns}, substr(e.content,1,320) AS excerpt FROM entries e WHERE"
            rank = ""
        # ainvoke runs here on a worker thread. Keep the writer on the receiver
        # thread and release this read-only connection before returning results.
        uri = self.database.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                f"""
                {select} (e.exposure & ~:mask)=0
                AND (:current IS NULL OR e.recording IS NOT :current)
                AND (:kind IS NULL OR e.kind=:kind)
                {dates} {automatic}
                ORDER BY {rank} e.updated_at DESC, e.rowid DESC LIMIT :limit OFFSET :offset
                """,
                params,
            ).fetchall()
        documents = []
        for row in rows:
            metadata = dict(row)
            documents.append(
                Document(
                    id=metadata.pop("id"), page_content=metadata.pop("excerpt"), metadata=metadata
                )
            )
        return documents

    def page(self, docs: list[Document], as_of: float) -> dict:
        return {
            "matches": [
                {"id": doc.id, **doc.metadata, "excerpt": doc.page_content}
                for doc in docs[: self.limit]
            ],
            "offset": self.offset,
            "previous_offset": max(0, self.offset - self.limit) if self.offset else None,
            "next_offset": self.offset + self.limit if len(docs) > self.limit else None,
            "as_of": as_of,
        }
