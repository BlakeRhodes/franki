"""Local tool discovery for a single conversation turn."""

import re

from langchain.agents.middleware import BM25ToolRetriever

from franki.drafts import DRAFT_TOOLS

SEARCH = {
    "name": "tool_search",
    "description": (
        "Load additional permitted tools for the next step of this request. "
        "Use short action keywords, a server name or an exact tool name. "
        "Search locally without executing an action. Never include secrets."
    ),
    "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 200}},
        "required": ["query"],
        "additionalProperties": False,
    },
}
CORE = {
    "docs__lookup",
    "memory__remember_memory",
    "memory__search_memory",
    "memory__read_memory",
    "web__search",
}
DOCUMENTS = {"files__list", "files__read"}
DRAFT = {"files__" + name for name in DRAFT_TOOLS}
WEB = {"web__sources", "web__read", "web__browse"}
PAPERS = {"web__list_papers", "web__download_paper", "web__read_paper", "web__search_papers"}

# Entry points for multi-step operations. Rank these by their purpose rather
# than incidental terms in argument schemas (e.g. "color" on a canvas node).
ENTRY_POINTS = {
    "obsidian__delegate": "obsidian vault notes canvases tags backlinks projects",
    "computer__delegate": "computer shell terminal directory folder rename mkdir time date",
    "knowledge__search": "web news search weather latest public papers pdf research",
    "research__prepare_report": "investigate research report detailed study evidence synthesis",
    "documents__create": "create write save checklist document markdown file",
    "documents__revise": "revise update expand document report edit",
    "documents__find": "find list documents files",
    "documents__read": "read files document",
    "memory__forget": "forget erase",
    "jobs__status": "research job status progress",
    "jobs__cancel": "research job stop cancel",
    "files__start_draft": "report reports revision revise expand depth dive",
    "files__read": "document documents",
    "web__sources": "latest news online website weather",
    "web__download_paper": "papers pdf arxiv studies research",
    "computer__run_command": "shell terminal directory folder rename mkdir time date",
    "memory__forget_memory": "forget erase",
}
# A generic verb alone is a poor reason to load every integration's list or write tools.
GENERIC = frozenset(
    "a an and are at be by can create do find for from get i in is it list me my of on "  # noqa: SIM905
    "open or read save set show the this to update with write".split()
)
WORKFLOW = DRAFT | DOCUMENTS | WEB | PAPERS


class ToolSelection:
    def __init__(self, tools, query):
        self.retriever = BM25ToolRetriever(k=5)
        self.loaded = CORE.intersection(tools)
        terms = set(re.findall(r"[a-z0-9]+", query.lower()))
        words = terms - GENERIC
        if "find" in terms:
            words.add("search")
        if not words:
            return
        entries = {}
        for name, tool in tools.items():
            if name in WORKFLOW and name not in ENTRY_POINTS:
                continue
            # For a named integration, rank the server's actual descriptions too.
            if name not in ENTRY_POINTS and name.partition("__")[0].casefold() in words:
                entries[name] = tool
                continue
            entries[name] = tool.model_copy(
                update={
                    "description": ENTRY_POINTS.get(name, ""),
                    "args_schema": {"properties": {}},
                }
            )
        self.search(entries, " ".join(sorted(words)))

    def search(self, tools, query):
        if query in tools:
            candidates = [tools[query]]
        else:
            candidates = [tool for name, tool in tools.items() if name not in self.loaded]
        # BM25 is local and stateless. It doesn't need the agent runtime.
        hits = self.retriever.retrieve(query, candidates, runtime=None)
        matches = [hit.tool.name for hit in hits]
        self.loaded.update(matches)
        self.expand()
        return matches

    def expand(self):
        if self.loaded & DRAFT:
            self.loaded.update(DRAFT | DOCUMENTS)
        if self.loaded & DOCUMENTS:
            self.loaded.update(DOCUMENTS)
        if self.loaded & PAPERS:
            self.loaded.update(PAPERS | WEB)
        if self.loaded & WEB:
            self.loaded.update(WEB)
