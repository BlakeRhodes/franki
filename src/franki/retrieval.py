"""LangChain history and retrieval over Franki's existing SQLite archive."""

import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

from langchain_core.documents import Document
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    convert_to_openai_messages,
    trim_messages,
)
from langchain_core.retrievers import BaseRetriever

HISTORY_TURNS = 24
HISTORY_TOKENS = 3000
QUERY_CHARS = 512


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


def recent_history(rows: list[sqlite3.Row]) -> list[dict]:
    """Convert newest-first complete turns to a chronological, bounded model history."""
    messages = [
        message
        for row in reversed(rows)
        for message in (HumanMessage(row["user_text"]), AIMessage(row["assistant_text"]))
    ]
    trimmed = trim_messages(
        messages,
        strategy="last",
        max_tokens=HISTORY_TOKENS,
        token_counter="approximate",
        start_on="human",
        allow_partial=False,
    )
    return convert_to_openai_messages(trimmed)


class ArchiveRetriever(BaseRetriever):
    """Return excerpts and stable IDs only. Apply permissions before ranking and paging."""

    database: Path
    mask: int
    exclude_recording: str | None
    kind: str | None
    bounds: tuple[float, float] | None
    limit: int
    offset: int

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
                {dates}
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
