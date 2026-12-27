"""Local paper extraction, turn-scoped retrieval and citation retention."""

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import threading
from contextlib import closing, contextmanager
from pathlib import Path

from langchain_core.document_loaders import BaseLoader
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

from franki.drafts import PAGE, TEXT, private_dir, tool
from franki.web_http import Unavailable
from franki.web_settings import page_url
from franki.web_sources import timestamp

MIB = 1024**2
CAPACITY = 2048 * MIB
PAPER_TOOLS = {"download_paper", "list_papers", "search_papers", "read_paper"}
LOCK = threading.RLock()
IDENTIFIER = {"type": "string", "pattern": "^[0-9a-f]{16}$"}
TOKEN = re.compile(r"\[\[([0-9a-f]{16}):(\d{1,3})\]\]")


def tools():
    return [
        tool(
            "download_paper",
            "Acquire a public HTTPS PDF (arXiv abstract URLs accepted). Read pages before citing. Use standalone only for an explicit standalone download to save a source note.",
            {"url": {**TEXT, "maxLength": 2048}, "standalone": {"type": "boolean"}},
            ["url"],
        ),
        tool(
            "list_papers",
            "Find papers by title, author, DOI or arXiv ID. Select retained papers before online research.",
            {"query": TEXT},
        ),
        tool(
            "search_papers",
            "Search indexed full text for passages. Use returned citation markers in drafts.",
            {"query": TEXT, "paper_id": IDENTIFIER},
            ["query"],
        ),
        tool(
            "read_paper",
            "Read from a PDF page (one based). Continue with next_page and next_offset.",
            {
                "paper_id": IDENTIFIER,
                "page": {"type": "integer", "minimum": 1, "maximum": 500},
                "offset": {"type": "integer", "minimum": 0, "maximum": 8388608},
            },
            ["paper_id", "page"],
        ),
    ]


def poppler(data, program, *args):
    # No filesystem mounts from the user's home, network, shell or inherited credentials.
    command = [
        "/usr/bin/prlimit",
        "--cpu=12",
        "--as=536870912",
        "--fsize=8388608",
        "--",
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--dev",
        "/dev",
        "--chdir",
        "/",
        "/usr/bin/" + program,
        *args,
    ]
    try:
        with tempfile.TemporaryFile() as out:
            subprocess.run(
                command,
                input=data,
                stdout=out,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=16,
                env={"LC_ALL": "C", "PATH": "/usr/bin"},
            )
            out.seek(0)
            return out.read().decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        raise Unavailable("Unable to extract this PDF in isolation. Try full-text HTML.") from None


class PaperLoader(BaseLoader):
    def __init__(self, data, metadata):
        self.data = data
        self.metadata = metadata

    def lazy_load(self):
        info = poppler(self.data, "pdfinfo", "-")
        pages = re.search(r"(?m)^Pages:\s+(\d+)", info)
        if not pages or not 1 <= int(pages[1]) <= 500 or re.search(r"Encrypted:\s+yes", info):
            raise Unavailable("Encrypted or invalid page count (maximum 500).")
        text = poppler(self.data, "pdftotext", "-enc", "UTF-8", "-", "-")
        parts = text.split("\f")
        if len(parts) - 1 != int(pages[1]) or len(text.strip()) < 40:
            raise Unavailable("Incomplete or image-only PDF. Use another source.")
        for number, part in enumerate(parts[:-1], 1):
            yield Document(page_content=part.strip(), metadata={**self.metadata, "page": number})


class PaperRetriever(BaseRetriever):
    database: Path
    ids: list[str]

    def _get_relevant_documents(self, query, *, run_manager):
        terms = list(dict.fromkeys(re.findall(r"\w+", query)))[:20]
        if not terms or not self.ids:
            return []
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute(
                """SELECT paper,page,body,rowid FROM passages
                WHERE passages MATCH ? AND paper IN (SELECT value FROM json_each(?))
                ORDER BY bm25(passages) LIMIT 4""",
                (" OR ".join(f'"{t}"' for t in terms), json.dumps(self.ids)),
            )
            return [
                Document(page_content=body, metadata={"paper_id": pid, "page": num, "passage": idx})
                for pid, num, body, idx in rows
            ]


@contextmanager
def database(root):
    path = root / "research.sqlite3"
    with LOCK:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise PermissionError
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS papers(id TEXT PRIMARY KEY, url TEXT, metadata TEXT, size INTEGER);
            CREATE TABLE IF NOT EXISTS refs(owner TEXT,id TEXT,PRIMARY KEY(owner,id));
            CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5(paper UNINDEXED,page UNINDEXED,body);
            CREATE TABLE IF NOT EXISTS seen(owner TEXT,id TEXT,page INTEGER,PRIMARY KEY(owner,id,page));
            """)
            yield db


def collect(directory, *, finished=None, active=None):
    """Release one owner or sweep orphan workspace references at startup."""
    with LOCK:
        if not (directory / "research").exists():
            return
        root = private_dir(directory / "research")
        papers = private_dir(root / "papers")
        with database(root) as db:
            owners = {
                row[0] for row in db.execute("SELECT owner FROM refs UNION SELECT owner FROM seen")
            }
            for owner in owners:
                if owner == finished or (
                    active is not None
                    and (
                        (owner.endswith(".md") and not (directory / "files" / owner).is_file())
                        or (not owner.endswith(".md") and owner not in active)
                    )
                ):
                    db.execute("DELETE FROM refs WHERE owner=?", (owner,))
                    db.execute("DELETE FROM seen WHERE owner=?", (owner,))
            db.execute("DELETE FROM passages WHERE paper NOT IN (SELECT id FROM refs)")
            db.execute("DELETE FROM papers WHERE id NOT IN (SELECT id FROM refs)")
            existing = {r[0] for r in db.execute("SELECT id FROM papers")}
        for p in papers.glob("*.pdf"):
            if re.fullmatch("[a-f0-9]{16}", p.stem) and p.stem not in existing:
                p.unlink(missing_ok=True)


class Library:
    def __init__(self, workspace):
        self.workspace = workspace
        self.owner = workspace.key
        self.root = private_dir(workspace.directory / "research")
        self.folder = private_dir(self.root / "papers")
        self.sources = {}

    def available(self, db):
        return {
            pid: json.loads(meta)
            for pid, meta in db.execute(
                """SELECT id,metadata FROM papers WHERE id IN
            (SELECT id FROM refs WHERE owner=? OR (? AND owner LIKE '%.md'))""",
                (self.owner, self.workspace.share and not self.workspace.restricted),
            )
        }

    def select_report(self, filename):
        # Pin papers from the explicitly chosen revision source before web access.
        if not self.workspace.share or self.workspace.restricted:
            return
        with database(self.root) as db:
            db.execute(
                "INSERT OR IGNORE INTO refs SELECT ?,id FROM refs WHERE owner=?",
                (self.owner, filename),
            )
            db.execute(
                "INSERT OR IGNORE INTO seen SELECT ?,id,page FROM seen WHERE owner=?",
                (self.owner, filename),
            )

    def retain(self, owner, ids):
        with database(self.root) as db:
            db.executemany("INSERT OR IGNORE INTO refs VALUES (?,?)", [(owner, p) for p in ids])
            if owner.endswith(".md"):
                db.executemany(
                    "INSERT OR IGNORE INTO seen SELECT ?,id,page FROM seen WHERE owner=? AND id=?",
                    [(owner, self.owner, p) for p in ids],
                )

    async def download(self, research, valid, url, standalone=False):
        url = str(page_url(url))
        if url.startswith("https://arxiv.org/abs/"):
            url = url.replace("/abs/", "/pdf/", 1)
        if (
            research.hosts is not None
            and url not in research.exact
            and page_url(url).host not in research.hosts
        ):
            raise Unavailable("Paper outside approved domains.")
        ws = self.workspace
        source = self.sources.get(url, {})
        with database(self.root) as db:
            for pid, meta in self.available(db).items():
                if meta["url"] == url or (source.get("doi") and meta.get("doi") == source["doi"]):
                    return self.attach(meta, standalone)
        doc = await research.net.public(
            url,
            hosts=research.hosts,
            fmt="pdf",
            timeout=research.config.read_timeout,
            exact=research.hosts is not None and url in research.exact,
        )
        if not valid() or ws.closed:
            raise Unavailable("Research stopped.")
        pid = hashlib.sha256(doc.text).hexdigest()[:16]
        meta = {k: source[k] for k in ("title", "authors", "published", "doi") if source.get(k)}
        meta.update(
            paper_id=pid,
            url=url,
            retrieved=timestamp(),
            title=meta.get("title", page_url(url).path.split("/")[-1] or "Publication"),
        )
        pages = await asyncio.to_thread(PaperLoader(doc.text, meta).load)
        if not valid() or ws.closed:
            raise Unavailable("Research stopped.")
        meta.update(
            pages=len(pages),
            extraction="text only",
            empty_pages=sum(not p.page_content for p in pages),
        )
        await asyncio.to_thread(self.store, meta, pages, doc.text)
        return self.attach(meta, standalone)

    def store(self, meta, pages, data):
        pid = meta["paper_id"]
        with database(self.root) as db:
            if self.workspace.closed:
                raise Unavailable("Research stopped.")
            if not db.execute("SELECT id FROM papers WHERE id=?", (pid,)).fetchone():
                used = db.execute("SELECT coalesce(sum(size),0) FROM papers").fetchone()[0]
                if used + len(data) > CAPACITY:
                    raise Unavailable("Research storage full. Cited papers retained.")
                path = self.folder / (pid + ".pdf")
                try:
                    with open(path, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
                        stream.write(data)
                except FileExistsError:
                    raise Unavailable("Unindexed paper exists. Restart to clean up.") from None
                db.execute(
                    "INSERT INTO papers VALUES (?,?,?,?)",
                    (pid, meta["url"], json.dumps(meta), len(data)),
                )
                db.executemany(
                    "INSERT INTO passages VALUES (?,?,?)",
                    (
                        (pid, p.metadata["page"], p.page_content[start : start + 1900])
                        for p in pages
                        for start in range(0, len(p.page_content), 1750)
                    ),
                )
            db.execute("INSERT OR IGNORE INTO refs VALUES (?,?)", (self.owner, pid))

    def attach(self, meta, standalone):
        from franki.files import create_markdown

        pid = meta["paper_id"]
        self.retain(self.owner, [pid])
        ws = self.workspace
        ws.save(papers=sorted(set(ws.data.get("papers", [])) | {pid}))
        if standalone:
            notes = ws.data.get("notes", {})
            if pid not in notes:
                note = create_markdown(
                    ws.directory,
                    "Paper " + pid,
                    f"# {meta['title']}\n\n[Original publication](<{meta['url']}>)\n\n{meta['pages']} PDF pages. Paper ID `{pid}`.\n",
                )
                self.retain(note["filename"], [pid])
                ws.save(notes={**notes, pid: note["filename"]})
            return {**meta, "filename": ws.data["notes"][pid]}
        return meta

    def query(self, name, query="", paper_id=None, page=1, offset=0):
        with database(self.root) as db:
            available = self.available(db)
            if graph := self.workspace.graph:
                for pid, meta in list(available.items()):
                    graph.link_work(meta["url"], meta.get("doi"))
                    if not graph.allows(meta["url"], "PDF"):
                        if pid == paper_id:
                            graph.require_format(meta["url"], "PDF")
                        del available[pid]
                    else:
                        graph.paper_urls[pid] = meta["url"]
            if name == "list_papers":
                return {
                    "papers": [
                        m
                        for m in available.values()
                        if query.casefold() in json.dumps(m, ensure_ascii=False).casefold()
                    ][:20]
                }
            if paper_id and paper_id not in available:
                raise Unavailable("Unknown or unavailable paper.")
            if name == "search_papers":
                retriever = PaperRetriever(
                    database=self.root / "research.sqlite3",
                    ids=[paper_id] if paper_id else list(available),
                )
                docs = retriever.invoke(query)
                results = [{**d.metadata, "text": d.page_content} for d in docs]
                output = {"results": results}
            else:
                meta = available[paper_id]
                if page > meta["pages"]:
                    raise Unavailable("Page outside paper.")
                results = []
                remaining = PAGE
                while page <= meta["pages"] and remaining and len(results) < 8:
                    chunks = [
                        r[0]
                        for r in db.execute(
                            "SELECT body FROM passages WHERE paper=? AND page=? ORDER BY rowid",
                            (paper_id, page),
                        )
                    ]
                    text = "".join(c[:1750] for c in chunks[:-1]) + "".join(chunks[-1:])
                    results.append(
                        {
                            "paper_id": paper_id,
                            "page": page,
                            "text": text[offset : offset + remaining],
                        }
                    )
                    remaining -= len(results[-1]["text"])
                    if offset + len(results[-1]["text"]) < len(text):
                        offset += len(results[-1]["text"])
                        break
                    page += 1
                    offset = 0
                output = {
                    "results": results,
                    "next_page": page if page <= meta["pages"] else None,
                    "next_offset": offset,
                }
            for item in results:
                pid, num = item["paper_id"], item["page"]
                item["title"] = available[pid]["title"]
                if item["text"].strip():
                    item["citation"] = f"[[{pid}:{num}]]"
                    db.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?)", (self.owner, pid, num))
                    db.execute("INSERT OR IGNORE INTO refs VALUES (?,?)", (self.owner, pid))
            return output

    def citations(self, text):
        ids = set()
        with database(self.root) as db:
            available = self.available(db)

            def expand(match):
                pid, num = match.groups()
                if (
                    pid not in available
                    or not db.execute(
                        "SELECT 1 FROM seen WHERE owner=? AND id=? AND page=?",
                        (self.owner, pid, int(num)),
                    ).fetchone()
                ):
                    raise ValueError("Retrieve each cited PDF page before publication.")
                ids.add(pid)
                url = available[pid]["url"].partition("#")[0]
                return f"[PDF p. {num}](<{url}#page={num}>)"

            text = TOKEN.sub(expand, text)
            if "[[" in text:
                raise ValueError(
                    "Invalid citation. Use the exact returned [[paper_id:page]] marker."
                )
            for pid, meta in available.items():
                url = meta["url"].partition("#")[0]
                if re.search(re.escape(url) + r"(?=[#)>\s]|$)", text):
                    for number in re.findall(re.escape(url) + r"#page=(\d+)", text):
                        if not db.execute(
                            "SELECT 1 FROM seen WHERE owner=? AND id=? AND page=?",
                            (self.owner, pid, int(number)),
                        ).fetchone():
                            raise ValueError("Retrieve the cited PDF page before linking to it.")
                    ids.add(pid)
        return text, ids
