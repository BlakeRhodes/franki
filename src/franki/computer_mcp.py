"""Expose the host shell to Franki through one MCP tool."""

import json

from mcp.server import Server
from mcp.types import CallToolResult, TextContent, Tool

from franki.executor import execute
from franki.shell import MAX_TIMEOUT, user_shell


def create_server():
    server = Server("Franki host shell")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(
                name="run_command",
                description=(
                    f"Run a command on the host with {user_shell()} -c as the current user. "
                    "Use for all computer tasks, including file creation, scripts and pipelines. "
                    "Each call starts a fresh noninteractive shell with Franki's environment, "
                    "normal filesystem and network access, and the user's home as default cwd. "
                    "Set destructive for changes that need confirmation. Check exit_code, "
                    "timed_out, stdout and stderr. Each stream is capped at 32768 bytes."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "minLength": 1},
                        "working_directory": {"type": "string", "default": "."},
                        "destructive": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Set true to request confirmation for destructive effects, "
                                "including overwrites, moves or removals inside scripts. "
                                "False cannot override local confirmation checks."
                            ),
                        },
                        "write_paths": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                            "maxItems": 32,
                            "description": (
                                "For scripts, include known output filenames as literal paths so "
                                "Franki can check for overwrites and track what actually changed. "
                                "Omit for reads and simple redirects."
                            ),
                        },
                        "timeout": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_TIMEOUT,
                            "default": 30,
                        },
                    },
                    "required": ["command"],
                    "additionalProperties": False,
                },
            )
        ]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name != "run_command":
            raise ValueError("Unknown computer tool")
        try:
            state = getattr(server.request_context.meta, "approved_state", None)
            result = await execute(arguments, state)
            failed = "error" in result or result["timed_out"] or result["exit_code"] != 0
        except (OSError, ValueError) as error:
            result, failed = {"error": str(error)}, True
        return CallToolResult(
            isError=failed,
            structuredContent=result,
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        )

    return server
