"""Shared MCP v2 handlers for franki's built-in tools."""

import json
from collections.abc import Awaitable, Callable, Iterable

import jsonschema
from mcp.server import Server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

Handler = Callable[[str, dict, dict | None], Awaitable[dict | CallToolResult]]


def tool_server(name: str, tools: Iterable[Tool], handler: Handler) -> Server:
    catalog = {tool.name: tool for tool in tools}

    async def list_tools(ctx, params):
        return ListToolsResult(tools=list(catalog.values()))

    async def call_tool(ctx, params):
        tool = catalog.get(params.name)
        arguments = params.arguments or {}
        try:
            if tool is None:
                raise ValueError("Unknown tool.")
            # The low-level v2 server passes arguments through without validating them.
            jsonschema.validate(arguments, tool.input_schema)
            approved = (ctx.meta or {}).get("approved_state")
            result = await handler(tool.name, arguments, approved)
        except jsonschema.ValidationError:
            # Validation exceptions can include the full arguments.
            return error_result("Invalid tool arguments. Check the tool's input schema.")
        except ValueError as error:
            return error_result(str(error))
        if isinstance(result, CallToolResult):
            return result
        return CallToolResult(
            structured_content=result,
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        )

    return Server(name, on_list_tools=list_tools, on_call_tool=call_tool)


def error_result(message: str) -> CallToolResult:
    return CallToolResult(is_error=True, content=[TextContent(type="text", text=message)])
