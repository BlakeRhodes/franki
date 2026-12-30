"""In-process MCP access to franki's documentation."""

import re
from collections import Counter

from mcp.server import Server
from mcp.types import Tool

from franki.documentation import GUIDES, read_guide

COMMON_WORDS = {"a", "are", "do", "does", "how", "i", "is", "my", "the", "to", "what", "where"}


def lookup(guide=None, query=""):
    query = query.strip().casefold()
    if not query:
        if guide is None:
            return {"guides": GUIDES}
        try:
            return {"guide": guide, "title": GUIDES[guide], "text": read_guide(guide)}
        except (KeyError, OSError, ValueError):
            raise ValueError("Documentation page unavailable.") from None

    keywords = set(re.findall(r"\w+", query)) - COMMON_WORDS
    matches = []
    unavailable = []
    for name in [guide] if guide else GUIDES:
        try:
            source = read_guide(name)
        except (OSError, ValueError):
            unavailable.append(name)
            continue
        for section in re.split(r"(?m)(?=^## )", source):
            text = section.casefold()
            words = Counter(re.findall(r"\w+", text))
            hits = keywords.intersection(words)
            if not hits and query not in text:
                continue
            # Prefer specific headings and detailed guides over links in the index.
            heading = re.findall(r"\w+", text.partition("\n")[0])
            score = (
                query in text,
                len(hits),
                len(hits.intersection(heading)),
                name != "index.md",
                sum(words[word] for word in hits) / max(words.total(), 1),
            )
            matches.append((score, {"guide": name, "text": section.strip()}))
    matches.sort(key=lambda match: match[0], reverse=True)
    return {"matches": [result for _, result in matches[:3]], "unavailable": unavailable}


def create_server():
    server = Server("franki documentation")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(
                name="lookup",
                description=(
                    "Look up franki's bundled documentation. Supply a few keywords in query "
                    "for the three best matching sections, optionally within one page. "
                    "Supply only guide to read it in full, or no arguments to list documentation pages."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "maxLength": 200},
                        "guide": {"type": "string", "enum": list(GUIDES)},
                    },
                    "additionalProperties": False,
                },
            )
        ]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name != "lookup":
            raise ValueError("Unknown documentation tool")
        return lookup(**arguments)

    return server
