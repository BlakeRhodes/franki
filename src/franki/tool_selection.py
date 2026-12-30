"""Local tool discovery for a single conversation turn."""

import re
from itertools import zip_longest

from langchain.agents.middleware import BM25ToolRetriever

from franki.policy import UTILITY_TOOLS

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
    *("utilities__" + name for name in UTILITY_TOOLS),
    "docs__lookup",
    "settings__get",
    "memory__remember_memory",
    "memory__search_memory",
    "memory__read_memory",
}

# Entry points for multi-step operations. Rank these by their purpose rather
# than incidental terms in argument schemas (e.g. "color" on a canvas node).
ENTRY_POINTS = {
    "settings__options": "models installed integrations tools permissions embedding",
    "settings__list": "settings configuration preferences",
    "settings__reset": "defaults reset restore",
    "settings__update": "settings change configure adjust turn enable disable lower raise quieter louder grumble grumbling grumbles sounds volume recording record timeout archive model personality provider sharing privacy retention permissions routing",
    "computer__delegate": "computer shell terminal directory folder rename mkdir",
    "memory__forget": "forget erase",
    "computer__run_command": "shell terminal directory folder rename mkdir",
    "memory__forget_memory": "forget erase",
}
# A generic verb alone is a poor reason to load every integration's list or write tools.
GENERIC = frozenset(
    "a an and are at be by can create do find for from get i in is it list me my of on "  # noqa: SIM905
    "open or read save set show the this to update with write".split()
)


class ToolSelection:
    def __init__(self, tools, query):
        self.retriever = BM25ToolRetriever(k=5)
        self.loaded = CORE.intersection(tools)
        self.ranked = []
        self.searches = []
        terms = set(re.findall(r"[a-z0-9]+", query.lower()))
        words = terms - GENERIC
        if "find" in terms:
            words.add("search")
        if not words:
            return
        entries = {}
        for name, tool in tools.items():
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
        self.load(matches)
        return matches

    def load(self, matches):
        self.loaded.update(matches)
        if matches:
            self.searches.append(matches)

    def rank_specialist_tools(self, eligible):
        # A single model step can issue several searches. Give each query its
        # best match before filling the remaining space with lower-ranked hits.
        hits = [name for row in zip_longest(*reversed(self.searches)) for name in row if name]
        self.searches.clear()
        order = dict.fromkeys([*hits, *self.ranked, *eligible])
        self.ranked = [name for name in order if name in eligible and name in self.loaded]
        return self.ranked
