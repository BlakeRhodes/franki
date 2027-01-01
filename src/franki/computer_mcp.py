"""Expose the host shell to franki through one MCP tool."""

import json

from mcp.types import CallToolResult, TextContent, Tool

from franki.builtin_mcp import tool_server
from franki.executor import execute
from franki.shell import MAX_TIMEOUT, user_shell
from franki.verification import SCHEMA


def create_server(toolbox=None):
    tools = [
        Tool(
            name="run_command",
            description=(
                f"Run a command on the host with {user_shell()} -c as the current user. "
                "Use for computer tasks including software updates, package management, file creation, scripts and pipelines. "
                "Each call starts a fresh noninteractive shell with franki's environment, "
                "normal filesystem and network access, and the user's home as default cwd. "
                "Set destructive for changes that need confirmation. Check exit_code, "
                "timed_out, stdout and stderr. Each stream is capped at 32768 bytes."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "minLength": 1,
                        "description": "For routine file changes use one standalone command only. Never combine an edit, mv, cp, or unzip with cd or verification commands. Set working_directory and rely on automatic verification.",
                    },
                    "working_directory": {"type": "string", "default": "."},
                    "destructive": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true to request confirmation for destructive effects, "
                            "including overwrites, privileged operations or removals inside scripts. "
                            "Omit for new outputs and copies that cannot overwrite. "
                            "False cannot override local confirmation checks."
                        ),
                    },
                    "write_paths": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": 32,
                        "description": (
                            "For scripts, include known output filenames as literal paths so "
                            "franki can check for overwrites and track what actually changed. "
                            "Omit for reads and simple redirects."
                        ),
                    },
                    "verification": SCHEMA,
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

    async def call_tool(name, arguments, approved):
        if name != "run_command":
            raise ValueError("Unknown computer tool")
        try:
            request = (toolbox.task.objective or toolbox.request) if toolbox else ""
            result = await execute(arguments, approved, request=request, toolbox=toolbox)
            failed = "error" in result or result["timed_out"] or result["exit_code"] != 0
        except (OSError, ValueError) as error:
            result, failed = {"error": str(error)}, True
        return CallToolResult(
            is_error=failed,
            structured_content=result,
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        )

    return tool_server("franki host shell", tools, call_tool)
