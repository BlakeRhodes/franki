"""A private writing workspace for one voice request."""

import hashlib
import os
import re
import stat
import tempfile
import threading
from pathlib import Path
from uuid import uuid4

from mcp.types import Tool

PAGE = 8000
REPORT_BYTES = 1024**2
DRAFT_TOOLS = {"start_draft", "write_section", "read_draft", "publish"}
TEXT = {"type": "string", "minLength": 1, "maxLength": 200}
OFFSET = {"type": "integer", "minimum": 0, "maximum": REPORT_BYTES}


def tool(name, description, properties, required=()):
    return Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    )


def tools():
    return [
        tool(
            "list",
            "Find published Markdown documents by title, newest first, before web research.",
            {"query": TEXT, "offset": OFFSET},
        ),
        tool(
            "read",
            "Read a published document by exact filename before research. Follow next_offset.",
            {"filename": {**TEXT, "maxLength": 255}, "offset": OFFSET},
            ["filename"],
        ),
        tool(
            "start_draft",
            "Start any new Markdown document or revision. Supply ordered headings, one for a short answer. For a revision read the original first and supply its filename as source. One draft per request.",
            {
                "title": TEXT,
                "outline": {
                    "type": "array",
                    "items": TEXT,
                    "minItems": 1,
                    "maxItems": 40,
                    "uniqueItems": True,
                },
                "source": {**TEXT, "maxLength": 255},
            },
            ["title", "outline"],
        ),
        tool(
            "write_section",
            "Write or replace one entire section body by exact heading. New headings append a section. Cite retrieved PDF pages with [[paper_id:page]] and web sources with Markdown links.",
            {
                "heading": TEXT,
                "content": {"type": "string", "minLength": 1, "maxLength": 131072},
                "evidence_ids": {
                    "type": "array",
                    "uniqueItems": True,
                    "maxItems": 40,
                    "items": {"type": "integer", "minimum": 1},
                },
            },
            ["heading", "content"],
        ),
        tool(
            "read_draft",
            "Review assembled Markdown and outstanding coverage. Continue at next_offset until reviewed.",
            {"offset": OFFSET},
        ),
        tool(
            "publish",
            "Save the finished report once. Review all sections, supporting evidence, dates and limitations first. Explain uncertainty in the report itself. Give a one-sentence review.",
            {
                # This acknowledgment is discarded. The report has its own size limit.
                "review": {"type": "string", "minLength": 1},
            },
            ["review"],
        ),
    ]


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Unsafe private directory")
    return path


def page(text, offset=0):
    if offset > len(text):
        raise ValueError("Invalid offset.")
    end = offset + PAGE
    return {"text": text[offset:end], "next_offset": end if end < len(text) else None}


class Workspace:
    def __init__(self, directory: Path, *, share=True):
        self.directory = directory
        self.key = uuid4().hex
        self.share = share
        self.restricted = False
        self.selected = set()
        # Only the live request may use the pages it actually opened.
        self.pages = {}
        # Only document specialists in this request can reread these tool results.
        self.evidence = {}
        self.graph = None
        self.data = {}
        self.closed = False
        self._papers = None
        self._scratch = None
        self._sections = {}
        # Cancellation can release a turn while a file tool runs in a worker thread.
        self._lock = threading.Lock()

    def _discard(self):
        self.evidence.clear()
        for section in self._sections.values():
            section.close()
        self._sections.clear()
        if self._scratch:
            self._scratch.cleanup()
            self._scratch = None

    def close(self):
        with self._lock:
            self.closed = True
            self._discard()

    def section_for_check(self, heading):
        with self._lock:
            if self.closed or heading not in self.graph.unchecked(self.status()):
                raise ValueError("No pending section to check.")
            section = self._sections[heading]
            section.seek(0)
            return section.read()

    def _read_sections(self):
        sections = {}
        for heading, stream in self._sections.items():
            stream.seek(0)
            sections[heading] = stream.read()
        return sections

    def _write_section(self, heading, body):
        # No model-provided paths. Only this request holds the open descriptors.
        stream = tempfile.TemporaryFile(  # noqa: SIM115 - Owned by this workspace until replacement or cleanup.
            mode="w+", encoding="utf-8", newline="", dir=self._scratch.name
        )
        try:
            stream.write(body)
            stream.flush()
        except BaseException:
            stream.close()
            raise
        previous = self._sections.get(heading)
        self._sections[heading] = stream
        if previous:
            previous.close()

    @property
    def papers(self):
        if self._papers is None:
            from franki.papers import Library

            self._papers = Library(self)
        return self._papers

    def save(self, **changes):
        if self.closed:
            raise ValueError("This request ended.")
        self.data.update(changes)

    def status(self):
        d = self.data
        if "outline" not in d:
            return {}
        return {
            "title": d["title"],
            "source": d.get("source"),
            "outline": d["outline"],
            "missing": [h for h in d["outline"] if h not in d["sections"]],
            "review_from": d["reviewed"],
            "uncited_evidence_ids": d.get("uncited_evidence_ids", []),
            "missing_citations": d.get("missing_citations", False),
            "review_complete": d["reviewed"] == d["characters"],
            "publication": d.get("publication"),
        }

    def assemble(self, sections=None, outline=None):
        d = self.data
        sections = sections if sections is not None else self._read_sections()
        outline = outline if outline is not None else d["outline"]
        parts = ["# " + d["title"]] + [f"## {h}\n\n{sections[h]}" for h in outline if h in sections]
        if self.graph and self.graph.limits:
            parts.append("**Evidence limitations**\n\n" + self.graph.limits)
        return "\n\n".join(parts) + "\n"

    def source_review(self, text):
        """Surface attribution gaps without pretending to verify factual support."""
        from franki.files import MARKDOWN
        from franki.papers import TOKEN

        if not self.pages and not self.graph:
            return {}
        links = {
            child.attrGet("href").split("#")[0]
            for token in MARKDOWN.parse(text)
            for child in token.children or ()
            if child.type == "link_open"
        }
        if self.graph:
            missing = self.graph.missing(links, text)
            return {"missing_citations": bool(missing), "uncited_evidence_ids": missing}
        cited = self.pages.keys() & links
        return {
            "recent_pages_read": list(self.pages.values())[-8:],
            "pages_cited": len(cited),
            "missing_citations": not cited and not TOKEN.search(text),
        }

    def run(self, name, **args):
        with self._lock:
            if self.closed:
                raise ValueError("This request ended.")
            return self._run(name, **args)

    def _run(self, name, **args):
        from franki.files import list_files, read_file

        if name == "list":
            if self.restricted or not self.share:
                raise ValueError("Select documents before research.")
            query = args.get("query", "").casefold()
            rows = [r for r in list_files(self.directory) if query in r["title"].casefold()]
            start = args.get("offset", 0)
            return {
                "files": rows[start : start + 25],
                "next_offset": start + 25 if len(rows) > start + 25 else None,
            }
        if name == "read":
            filename = args["filename"]
            if not self.share or (self.restricted and filename != self.data.get("source")):
                raise ValueError("Select documents before research.")
            text = read_file(self.directory, filename)
            if (
                filename not in self.selected
                and not self.restricted
                and (self.directory / "research").exists()
            ):
                self.papers.select_report(filename)
            self.selected.add(filename)
            return page(text, args.get("offset", 0))
        if name == "start_draft":
            if "outline" in self.data:
                return self.status()
            source = args.get("source")
            if source and (not self.share or self.restricted or source not in self.selected):
                raise ValueError("Read the original before starting research.")
            title = args["title"].strip()
            if (
                not title
                or any(c in title for c in "/\\\0\n\r")
                or any(not h.strip() or any(c in h for c in "\0\r\n") for h in args["outline"])
            ):
                raise ValueError("Supply a simple title and headings.")
            if source:
                original = next(
                    (r["title"] for r in list_files(self.directory) if r["filename"] == source),
                    None,
                )
                if not original:
                    raise ValueError("Source unavailable.")
                title = re.sub(r" Revision \d+$", "", re.sub(r"^(Partial - )+", "", original))
            self._scratch = tempfile.TemporaryDirectory(prefix="franki-writing-")
            self.save(
                title=title,
                source=source,
                outline=self.graph.outline() if self.graph else args["outline"],
                sections=[],
                reviewed=0,
                characters=len(title) + 3,
            )
            return self.status()
        if "outline" not in self.data:
            raise ValueError("Start a draft first.")
        d = self.data
        if name == "write_section":
            if d.get("publication"):
                raise ValueError("The finished report is already in Files.")
            heading = args["heading"]
            body = args["content"].strip()
            if self.graph:
                if heading not in d["outline"]:
                    raise ValueError("Use the exact planned heading from the report outline.")
                body = self.graph.expand_citations(body, args.get("evidence_ids", []))
            elif args.get("evidence_ids"):
                raise ValueError("No selected research evidence.")
            if (
                not heading.strip()
                or any(c in heading for c in "\0\r\n")
                or not body
                or "\0" in body
            ):
                raise ValueError("Supply a single heading and nonempty body.")
            outline = d["outline"]
            if heading not in outline:
                if len(outline) >= 40:
                    raise ValueError("Use an existing heading in this 40-section draft.")
                outline = [*outline, heading]
            sections = self._read_sections()
            if sections.get(heading) == body:
                return self.status()
            sections[heading] = body
            text = self.assemble(sections, outline)
            if len(text.encode()) > REPORT_BYTES:
                raise ValueError("Assembled report exceeds 1 MiB.")
            self._write_section(heading, body)
            if self.graph and self.graph.method == "hybrid":
                self.graph.checked.pop(heading, None)
                self.graph.checked.pop("Synthesis", None)
            self.save(
                outline=outline,
                sections=list(sections),
                characters=len(text),
                reviewed=0,
                missing_citations=False,
                uncited_evidence_ids=[],
            )
            return self.status()
        if d.get("publication"):
            if name == "publish":
                return d["publication"]
            raise ValueError("The finished report is already in Files.")
        text = self.assemble()
        if name == "read_draft":
            offset = args.get("offset", 0)
            result = page(text, offset)
            if offset <= d["reviewed"]:
                self.save(reviewed=max(d["reviewed"], offset + len(result["text"])))
            sources = self.source_review(text)
            self.save(
                missing_citations=sources.get("missing_citations", False),
                uncited_evidence_ids=sources.get("uncited_evidence_ids", []),
            )
            return {**self.status(), **result, "characters": len(text), **sources}
        if name == "publish":
            return self.publish(text, **args)
        raise ValueError("Unknown document operation.")

    def publish(self, text, review):
        from franki.files import document_name, list_files, publish_markdown, read_file

        d = self.data
        if d.get("publication"):
            return d["publication"]
        if self.status()["missing"]:
            raise ValueError(
                "Address each missing section. Explain limitations where the evidence is uncertain."
            )
        if self.graph and self.graph.unchecked(self.status()):
            raise ValueError("Check each section against its evidence before publication.")
        if not d["sections"] or d["reviewed"] < len(text) or not review.strip():
            raise ValueError(
                f"Finish review with read_draft at offset {d['reviewed']} before saving."
            )
        missing = self.source_review(text).get("missing_citations")
        if self.graph and missing:
            raise ValueError(
                "Cite the selected evidence or revise the findings, then review again."
            )
        if missing:
            raise ValueError(
                "The report cites none of the pages read. Use write_section to add inline Markdown "
                "links beside supported claims, then read_draft again. If no source supports a "
                "claim, investigate it or remove it. Report unresolved evidence gaps explicitly."
            )
        title = d["title"]
        if d["source"]:
            titles = {re.sub(r"^(Partial - )+", "", r["title"]) for r in list_files(self.directory)}
            number = 2
            while f"{title} Revision {number}" in titles:
                number += 1
            title = f"{title} Revision {number}"
        ids = set()
        if "[[" in text or self._papers or d.get("papers"):
            text, ids = self.papers.citations(text)
        if len(text.encode()) > REPORT_BYTES:
            raise ValueError("Report with citations exceeds 1 MiB.")
        # A repeated save of the same content must never create a second file.
        digest = hashlib.sha256(text.encode()).hexdigest()
        if d.get("publishing") != digest:
            self.save(publishing=digest, target=document_name(title))
        target = self.data["target"]
        if ids:
            self.papers.retain(target, ids)
        try:
            result = publish_markdown(self.directory, target, text)
        except FileExistsError:
            result = {"filename": target}
        if read_file(self.directory, target) != text:
            raise ValueError("Publication verification failed.")
        result["verified"] = True
        self.save(publication=result)
        self._discard()
        return result
