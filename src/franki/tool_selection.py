"""Local tool discovery for a single conversation turn."""

import re

from langchain.agents.middleware import BM25ToolRetriever

from franki.execution import requested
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
    "image_generate",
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
    "memory__forget": "forget erase",
    "computer__discover_system": "host system hardware inventory linux environment machine kernel cpu gpu toolchains startup",
    "computer__discover_development_tools": "development environments developer tools sdk jdk kotlin java gradle maven node nvm python rust go docker installed versions compiler toolchains",
    "computer__discover_agents": "local coding agents installed available capabilities recommend debug project codex claude gemini opencode aider copilot goose",
    "computer__verify_installation": "verify check installation version ready readiness authenticated login codex claude ollama models",
    "computer__system_status": "system load uptime performance slow usage cpu ram memory disk storage swap resources startup",
    "computer__top_processes": "processes programs apps busiest consuming cpu ram",
    "computer__run_command": "shell terminal directory folder rename mkdir software packages package manager upgrade",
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
        self.loaded.update(
            "computer__" + name for name in requested(query) if "computer__" + name in tools
        )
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
        self.loaded.update(matches)
        return matches
