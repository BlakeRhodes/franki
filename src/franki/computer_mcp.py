"""Expose the host shell to Franki through one MCP tool."""

import json

from mcp.server import Server
from mcp.types import CallToolResult, TextContent, Tool

from franki.executor import execute


def create_server(data_dir):
    server = Server("Franki host shell")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(
                name="run_command",
                description=(
                    "Run a noninteractive shell command on the host as the current user. "
                    "Use this for all computer tasks, including date, ls, cat, file changes "
                    "and pipelines. The working directory defaults to the user's home. "
                    "Use the target file's parent as working_directory. Each call starts a fresh "
                    "Bash shell. Franki handles destructive command "
                    "approval locally. Check exit_code, timed_out, stdout and stderr. "
                    "Each output stream is capped at 32768 bytes."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "minLength": 1},
                        "working_directory": {"type": "string", "default": "."},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 120, "default": 30},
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
            result = await execute(name, arguments, data_dir, state)
            failed = "error" in result or result["timed_out"] or result["exit_code"] != 0
        except (OSError, ValueError) as error:
            result, failed = {"error": str(error)}, True
        return CallToolResult(
            isError=failed,
            structuredContent=result,
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        )

    return server
