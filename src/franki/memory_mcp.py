"""Franki's local long-term memory exposed as an MCP stdio server."""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool

from franki.memory import MAX_CONTEXT, MemoryStore
from franki.retrieval import QUERY_CHARS


def create_server(database: Path, *, allow_sources=False):
    store = MemoryStore(database)
    server = Server("Franki memory")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(
                name="remember_memory",
                description=(
                    "Save a durable fact, user preference or agreed decision. Do not save secrets "
                    "or speculation as facts. Identical notes are deduplicated. The result confirms saving."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["topic", "content"],
                    "additionalProperties": False,
                },
            ),
            Tool(
                name="search_memory",
                description=(
                    "Search saved facts AND archived conversations by relevant keywords. Returns IDs "
                    "and excerpts, not the whole archive. Read matching IDs with read_memory. "
                    "An empty query lists recent entries. Filter by kind to distinguish saved "
                    "notes from past exchanges. Pass next_offset as offset for another page."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "maxLength": QUERY_CHARS},
                        "kind": {"type": "string", "enum": ["note", "conversation"]},
                        "day": {
                            "type": "string",
                            "description": "Creation date on the host. Use today, yesterday or YYYY-MM-DD.",
                            "maxLength": 10,
                        },
                        "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 100},
                        "offset": {"type": "integer", "default": 0, "minimum": 0},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            Tool(
                name="read_memory",
                description=(
                    "Read one saved fact or exchange by ID from search_memory. For a conversation, "
                    "context optionally includes that many turns before and after in the same "
                    "conversation. Notes include supporting exchange IDs and timestamps. Use the ID of a truncated turn to read it in full."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "string", "minLength": 1},
                        "context": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": MAX_CONTEXT,
                            "default": 0,
                        },
                    },
                    "required": ["memory_id"],
                    "additionalProperties": False,
                },
            ),
            Tool(
                name="forget_memory",
                description=(
                    "Delete one saved fact or archived conversation by an ID from search_memory, "
                    "when the user asks to forget it. Removes the whole entry from retrieval and "
                    "future context. Forgetting a note also forgets its supporting exchanges. Forget individual source exchanges for summaries. "
                    + (
                        "Set remove_sources only if asked to permanently remove the original audio and transcript too. "
                        if allow_sources
                        else "Recordings are retained. "
                    )
                    + "Logs and context already sent to the provider are unaffected. "
                    "Check deleted: false means the ID was not found."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "string", "minLength": 1},
                        **(
                            {"remove_sources": {"type": "boolean", "default": False}}
                            if allow_sources
                            else {}
                        ),
                    },
                    "required": ["memory_id"],
                    "additionalProperties": False,
                },
            ),
        ]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name == "remember_memory":
            return store.remember(arguments["topic"], arguments["content"])
        if name == "search_memory":
            page = await store.asearch(
                arguments["query"],
                arguments.get("limit", 5),
                arguments.get("offset", 0),
                kind=arguments.get("kind"),
                day=arguments.get("day"),
            )
            store.inherit_sources(page["matches"])
            return page
        if name == "read_memory":
            entry = store.read(arguments["memory_id"], context=arguments.get("context", 0))
            store.inherit_sources([entry, *entry.get("before", []), *entry.get("after", [])])
            return entry
        if name == "forget_memory":
            if arguments.get("remove_sources"):
                state = getattr(server.request_context.meta, "approved_state", None)
                if (
                    not allow_sources
                    or not state
                    or not state.get("sources")
                    or state["entry"] != store.read(arguments["memory_id"])
                ):
                    raise ValueError("Source removal needs a fresh spoken confirmation.")
                return store.forget(arguments["memory_id"], approved_sources=state["sources"])
            return store.forget(arguments["memory_id"])
        raise ValueError("Unknown memory tool")

    return server, store


async def run_stdio(server):
    """Use native asyncio pipes for the Linux host, without blocking stdin threads."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=sys.maxsize)
    read_transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader),
        sys.stdin.buffer,
    )
    write_transport, protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin,
        sys.stdout.buffer,
    )
    writer = asyncio.StreamWriter(write_transport, protocol, None, loop)

    class Input:
        def __aiter__(self):
            return self

        async def __anext__(self):
            line = await reader.readline()
            if not line:
                raise StopAsyncIteration
            return line.decode("utf-8", errors="replace")

    class Output:
        async def write(self, value):
            writer.write(value.encode("utf-8"))
            await writer.drain()

        async def flush(self):
            await writer.drain()

    try:
        async with stdio_server(stdin=Input(), stdout=Output()) as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        read_transport.close()
        write_transport.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path(".local/memory.sqlite3"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    server, store = create_server(args.database)
    try:
        asyncio.run(run_stdio(server))
    finally:
        store.close()


if __name__ == "__main__":
    main()
