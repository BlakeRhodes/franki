"""Finite commands, managed processes and host desktop handoff."""

import json

from mcp.types import CallToolResult, TextContent, Tool

from franki import discovery, monitoring, probes
from franki.builtin_mcp import tool_server
from franki.desktop import open_resource
from franki.execution import launch_plan
from franki.executor import execute
from franki.shell import MAX_TIMEOUT, user_shell
from franki.verification import SCHEMA

TEXT = {"type": "string", "minLength": 1, "maxLength": 4096, "pattern": "^[^\u0000]+$"}
PROCESS = {"process_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"}}
START = {
    "executable": TEXT,
    "args": {"type": "array", "items": {"type": "string"}, "maxItems": 256},
    "working_directory": {**TEXT, "pattern": "^/"},
    "readiness": {
        "type": "object",
        "properties": {
            "type": {"enum": ["running", "port", "http"]},
            "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            "path": {**TEXT, "pattern": "^/[^\\s#]*$"},
        },
        "required": ["type"],
        "additionalProperties": False,
    },
    "startup_timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 60, "default": 10},
    "destructive": {"type": "boolean", "default": False},
}


def capability(name, description, properties, required=None):
    return Tool(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": list(properties) if required is None else required,
            "additionalProperties": False,
        },
    )


async def managed(toolbox, name, arguments, approved):
    manager = toolbox.processes
    owner = toolbox.owner
    if name == "open_resource":
        if process_id := toolbox.task.process_id:
            # Even on a later retry, never open a port taken over by another service.
            current = await manager.inspect(owner, process_id)
            if not current["ready"] or arguments["target"] not in current["endpoints"]:
                raise ValueError("The managed endpoint is no longer ready.")
        return await open_resource(**arguments)
    if name == "start_process":
        plan = launch_plan(arguments)
        if (plan.destructive or approved is not None) and approved != plan.approval():
            raise ValueError("Launch or targets changed since approval.")
        environment = getattr(toolbox, "environment", None)
        return await manager.start(
            owner, **arguments, env=environment.environment() if environment else None
        )
    if name == "inspect_process":
        return await manager.inspect(owner, **arguments)
    if name == "stop_process":
        return await manager.stop(owner, **arguments)
    raise ValueError("Unknown computer tool")


def create_server(toolbox=None):
    when = {"when": {"enum": ["now", "startup", "compare"], "default": "now"}}
    tools = [
        capability(
            "discover_system",
            "Read host OS, kernel, CPU, graphics vendors, display, development software and local coding agents. "
            "Choose now, Franki startup or compare both.",
            when,
            [],
        ),
        capability(
            "discover_development_tools",
            "Passively check installed SDKs, runtimes, version managers, build tools and utilities. "
            "Choose now, startup or compare. Optionally limit to one tool.",
            {
                **when,
                "tool_id": {"enum": sorted(discovery.CATEGORY.keys() - discovery.AGENTS.keys())},
            },
            [],
        ),
        capability(
            "discover_agents",
            "Inspect local coding agent installations, availability and general capabilities. "
            "No authentication or delegation. Choose now, startup or compare.",
            {**when, "tool_id": {"enum": list(discovery.AGENTS)}},
            [],
        ),
        capability(
            "verify_installation",
            "Run a fixed noninteractive version check for a named tool on request. "
            "Use authentication only for requested Codex or Claude Code readiness checks. "
            "Use models only to list local Ollama models. Never delegates.",
            {
                "tool_id": {
                    "enum": [k for k in discovery.CATEGORY if discovery.COMMANDS.get(k, (k,))]
                },
                "check": {"enum": ["version", "authentication", "models"], "default": "version"},
            },
            ["tool_id"],
        ),
        capability(
            "system_status",
            "Sample CPU, load averages, RAM, swap, disk space, interfaces up and host uptime. "
            "Choose now, Franki startup or compare both.",
            {
                **when,
                "metrics": {
                    "type": "array",
                    "items": {"enum": list(monitoring.METRICS)},
                    "uniqueItems": True,
                    "minItems": 1,
                    "maxItems": len(monitoring.METRICS),
                    "description": "Readings to highlight in the summary.",
                },
            },
            [],
        ),
        capability(
            "top_processes",
            "Top five visible programs for the host account now by CPU or resident memory. "
            "Groups by executable name. Shared memory can be counted more than once.",
            {"by": {"enum": ["cpu", "memory"], "default": "cpu"}},
            [],
        ),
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
        ),
        capability(
            "start_process",
            "Start a persistent program directly with literal args, no shell. "
            "Use absolute working_directory. Readiness defaults to running. For TCP use port, "
            "for local HTTP use http with path. Omit port to discover owned listeners. "
            "Return process_id, readiness, endpoints and bounded diagnostics.",
            START,
            ["executable", "args", "working_directory"],
        ),
        capability(
            "inspect_process",
            "Check this conversation's managed process, readiness and latest output.",
            PROCESS,
        ),
        capability(
            "stop_process",
            "Stop this conversation's managed process group and verify exit.",
            PROCESS,
        ),
        capability(
            "open_resource",
            "Hand an existing absolute path or HTTP(S) URL to the host desktop. "
            "Use the exact returned endpoint. Handoff does not verify rendering.",
            {"target": TEXT},
        ),
    ]

    async def call_tool(name, arguments, approved):
        try:
            if name in monitoring.TOOLS:
                result = await toolbox.monitor.report(name, **arguments)
                failed = False
            elif name == "verify_installation":
                result = await probes.verify(toolbox, arguments, approved)
                failed = False
            elif name == "run_command":
                request = (toolbox.task.objective or toolbox.request) if toolbox else ""
                result = await execute(arguments, approved, request=request, toolbox=toolbox)
                failed = "error" in result or result["timed_out"] or result["exit_code"] != 0
            else:
                result = await managed(toolbox, name, arguments, approved)
                failed = "error" in result
        except (OSError, ValueError) as error:
            result, failed = {"error": str(error)}, True
        return CallToolResult(
            is_error=failed,
            structured_content=result,
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        )

    return tool_server("franki host shell", tools, call_tool)
