"""MCP interface to the isolated computer service."""

import json

from mcp.server import Server
from mcp.types import CallToolResult, TextContent, Tool

from franki.executor import execute
from franki.host_worker import FILE_LIMIT, OUTPUT_LIMIT, TOOLS


def create_server(data_dir):
    server = Server("Franki host computer")

    def tool(name, description, properties=None, required=None):
        return Tool(
            name=name,
            description=description,
            inputSchema={
                "type": "object",
                "properties": properties or {},
                "required": required or [],
                "additionalProperties": False,
            },
        )

    text = {"type": "string"}
    offset = {"type": "integer", "minimum": 0, "default": 0}

    @server.list_tools()
    async def list_tools():
        return [
            tool(
                "get_system_status",
                "Check local date, time, uptime, home disk space, CPU count, load averages and RAM.",
            ),
            tool(
                "get_system_info",
                "Get the current local date, weekday, time and timezone from the host clock. "
                "Also identify the server host, OS user, home and default directory.",
            ),
            tool(
                "run_command",
                "Run isolated noninteractive Bash immediately. Choose working_directory "
                "explicitly. Only eligible files directly in that folder are mounted read-only. "
                "No subfolders, network, private paths or host services. On success only new "
                "regular files and folders are saved. Use file tools for edits, moves and trash. "
                "Check exit_code and timed_out. Each output stream is capped at 32768 bytes.",
                {
                    "command": {"type": "string", "minLength": 1},
                    "working_directory": {"type": "string", "default": "."},
                    "timeout": {"type": "integer", "minimum": 1, "maximum": 120, "default": 30},
                },
                ["command"],
            ),
            tool(
                "list_directory",
                "List files and folders including hidden entries. Use path ~ for home. "
                "For hidden folders set hidden_only and directories_only to true. "
                "Use next_offset for the next page with the same filters.",
                {
                    "path": {"type": "string", "default": "."},
                    "offset": offset,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                    "hidden_only": {"type": "boolean", "default": False},
                    "directories_only": {"type": "boolean", "default": False},
                },
            ),
            tool(
                "search_files",
                "Find accessible files by case-insensitive name fragment under path. Search ~/src separately for projects.",
                {
                    "query": text,
                    "path": text,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                ["query"],
            ),
            tool(
                "move_file",
                "Move or rename one regular file to a new path on the same filesystem.",
                {"path": text, "destination": text},
                ["path", "destination"],
            ),
            tool(
                "trash_file",
                "Move one regular file to Franki's recoverable trash.",
                {"path": text},
                ["path"],
            ),
            tool(
                "read_file",
                "Read a UTF-8 host text file by byte range. Prefer 32 KiB pages to fit the result limit. Invalid UTF-8 bytes are "
                "replaced. Follow next_offset for more; do not treat truncated content as a "
                "complete file when editing. Relative paths start at the OS user's home; ~ works.",
                {
                    "path": text,
                    "offset": offset,
                    "max_bytes": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": FILE_LIMIT,
                        "default": OUTPUT_LIMIT,
                    },
                },
                ["path"],
            ),
            tool(
                "write_file",
                "Create a UTF-8 host text file (parent must exist). To replace an "
                "existing file, supply its full previous text as expected_content; mismatches "
                "fail. Maximum 1 MiB. Relative paths start at the OS user's home; ~ works.",
                {"path": text, "content": text, "expected_content": text},
                ["path", "content"],
            ),
        ]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name not in TOOLS:
            raise ValueError("Unknown computer tool")
        try:
            state = getattr(server.request_context.meta, "approved_state", None)
            result = await execute(name, arguments, data_dir, state)
            failed = "error" in result or (
                name == "run_command" and (result["timed_out"] or result["exit_code"] != 0)
            )
        except (OSError, ValueError) as error:
            result, failed = {"error": str(error)}, True
        return CallToolResult(
            isError=failed,
            structuredContent=result,
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        )

    return server
