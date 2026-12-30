"""Discover and call namespaced MCP tools without coupling the agent to a tool backend."""

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from datetime import timedelta
from pathlib import Path
from time import perf_counter

from langchain_core.messages import ToolMessage
from langchain_core.messages.tool import tool_call
from langchain_core.tools import BaseTool, ToolException
from langsmith import tracing_context
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.memory import create_connected_server_and_client_session

from franki import ide_projects, settings_mcp
from franki.computer_mcp import create_server as create_computer_server
from franki.confirmation import CannotConfirm, PromptRequired
from franki.destinations import mcp_client, mcp_headers, validate_url
from franki.docs_mcp import create_server as create_docs_server
from franki.mcp_edits import failure, reader, words
from franki.memory_mcp import create_server
from franki.orchestration import TaskState
from franki.policy import BUILTIN_SERVERS, Decision, ToolPolicy
from franki.resources import Usage, action_signature
from franki.settings import ProviderModelError
from franki.shell import MAX_TIMEOUT
from franki.timing import CallTrace, actor, current, stage
from franki.tool_selection import SEARCH, ToolSelection
from franki.utilities_mcp import create_server as create_utilities_server
from franki.web_search import web_result

MAX_TOOL_BYTES = 128 * 1024
MAX_CATALOG_BYTES = 512 * 1024


class LocalReply(Exception):
    """End the model loop without sending private output to the provider."""

    def __init__(self, output):
        super().__init__("Private tool result for local playback.")
        self.exposure = 3
        data = output.get("result")
        if not output["ok"] or not isinstance(data, dict):
            self.answer = "The local action failed. Check for partial changes before retrying."
        else:
            self.answer = data.get("stdout", "").strip()[:500] or "The command completed."


class MCPTool(BaseTool):
    """A turn-local LangChain tool. franki remains the only authority for dispatch."""

    dispatch: Callable[[str, dict], Awaitable[str]]

    @property
    def args(self):
        # MCP permits empty schemas and top-level references without properties.
        properties = self.args_schema.get("properties")
        return properties if isinstance(properties, dict) else {}

    def _run(self, /, **arguments):
        raise NotImplementedError("MCP sessions require asynchronous calls.")

    async def _arun(self, /, **arguments):
        # Preserve arbitrary MCP property names, even 'config', 'self' or 'run_manager'.
        output = await self.dispatch(self.name, arguments)
        if not json.loads(output)["ok"]:
            raise ToolException(output)
        return output


def tool_alias(server: str, tool: str) -> str:
    original = f"{server}__{tool}"
    alias = re.sub(r"[^a-zA-Z0-9_-]", "_", original)
    if alias != original or len(alias) > 64:
        alias = alias[:51] + "_" + hashlib.sha256(original.encode()).hexdigest()[:12]
    return alias


def completed_activity(server, tool, result):
    """Retain observed path changes, never the command or its output."""
    entry = {"tool": tool_alias(server, tool)}
    if server == "computer" and isinstance(result, dict):
        for key in ("created", "modified", "removed"):
            if result.get(key):
                entry["working_directory"] = result["working_directory"]
                entry[key] = result[key][:8]
    return entry


async def discover(session):
    cursor = None
    seen = set()
    count = size = 0
    deadline = asyncio.get_running_loop().time() + 30
    while True:
        async with asyncio.timeout_at(deadline):
            page = await session.list_tools(cursor=cursor)
        for tool in page.tools:
            count += 1
            size += len(tool.model_dump_json().encode())
            if count > 128 or size > MAX_CATALOG_BYTES:
                raise ValueError("MCP catalog exceeds the discovery limit.")
            yield tool
        cursor = page.nextCursor
        if not cursor:
            break
        if cursor in seen or len(seen) >= 7:
            raise ValueError("Invalid MCP pagination")
        seen.add(cursor)


class Toolbox:
    def __init__(self, policy, propose=None, *, is_current: Callable[[], bool] | None = None):
        self.audit = getattr(policy.settings, "audit", None)
        timing = current.get()
        self.usage = timing.usage if timing else Usage()
        self.domain = None
        self.assignment = None
        self.halt = ""
        self.capabilities = None
        self.selection = None
        self._visible = None
        self._provider_calls: set[str] = set()
        self.request = ""
        self.propose = propose
        self.is_current = is_current
        self.schemas = {}
        self.readers = set()
        self.projects = ide_projects.Resolver()
        self.failures: list[str | None] = []
        turn = getattr(timing, "turn", None)
        self.edits = getattr(turn, "edits", None)
        self.task = getattr(turn, "task", None) or TaskState("")
        self.policy = policy
        self._tools: dict[str, MCPTool] = {}
        self.routes: dict = {}
        self.errors: list[str] = []
        self.trace: list[dict] = []
        # Separate from trace, which is written to the recording and displayed in the log.
        self.activity: list[dict] = []

    async def add(self, name: str, session):
        tools = {}
        routes = {}
        schemas = {}
        async for tool in discover(session):
            if len(self.routes) + len(routes) >= 256:
                raise ValueError("Too many connected tools.")
            alias = tool_alias(name, tool.name)
            if alias in self.routes or alias in routes:
                raise ValueError("MCP tool alias collision")
            if name not in BUILTIN_SERVERS and reader(tool):
                self.readers.add(alias)
            routes[alias] = (name, tool.name, session)
            decision = self.policy.classify(name, tool.name)
            descriptor = [tool.description, tool.inputSchema, alias in self.readers]
            if (
                name not in BUILTIN_SERVERS
                and getattr(session, "server_name", None) == "PyCharm MCP Server"
                and "projectPath" in tool.inputSchema.get("properties", {})
            ):
                descriptor.append("PyCharm")
                self.projects.tools.add(alias)
            schemas[alias] = json.dumps(descriptor, sort_keys=True)
            if decision is Decision.DENY or (decision is Decision.CONFIRM and not self.propose):
                continue
            description = tool.description or tool.name
            if decision is Decision.CONFIRM and name != "settings":
                description = "Requires a separate spoken confirmation. " + description
            tools[alias] = MCPTool(
                name=alias,
                metadata={"mcp": {"server": name}},
                description=description,
                args_schema=tool.inputSchema,
                dispatch=self._dispatch,
                handle_tool_error=True,
            )
        self.schemas.update(schemas)
        self._tools.update(tools)
        self.routes.update(routes)

    def _eligible(self):
        allowed = {}
        for name, tool in self._tools.items():
            server, original, _ = self.routes[name]
            decision = self.policy.classify(server, original)
            if self.assignment and self.assignment.operation != "command":
                operation = words(original)
                if self.assignment.operation == "lookup" and (
                    name not in self.readers
                    or decision != Decision.ALLOW
                    or re.match(
                        r"^(build|rename|configure|run|refactor|reformat|optimize|apply)\b",
                        operation,
                    )
                ):
                    continue
                # A combined read/create call can modify a different resource
                # before the requested edit has even been identified.
                if self.assignment.operation == "edit" and operation.startswith("get or create "):
                    continue
            if (
                self.edits
                and self.edits.inspect_only
                and (
                    server != self.edits.task.server
                    or name not in self.readers
                    or decision != Decision.ALLOW
                )
            ):
                continue
            if decision == Decision.ALLOW or (decision == Decision.CONFIRM and self.propose):
                allowed[name] = tool
        if self.capabilities:
            return self.capabilities.catalog(allowed)
        return allowed

    def select_tools(self, query):
        eligible = self._eligible()
        self.selection = ToolSelection(eligible, query)
        if self.edits and (server := self.edits.task.server):
            edit_tools = []
            for alias in eligible:
                if alias == tool_alias(server, "delegate"):
                    edit_tools.append(alias)
                elif alias in self.routes and self.routes[alias][0] == server:
                    props = json.loads(self.schemas[alias])[1].get("properties", {})
                    if ("target" in props and ("mode" in props or "expectedContent" in props)) or (
                        alias in self.readers
                        and ("outline" in alias or "search" in alias and "name" in alias)
                    ):
                        edit_tools.append(alias)
            self.selection.load(edit_tools)
        if self.capabilities:
            self.selection.loaded.update(self.capabilities.core)
        elif self.domain:
            if self.domain == "computer":
                self.selection.loaded.update(self._tools)
            elif eligible:
                self.selection.search(eligible, query)
        self.refresh_tools()

    def awaiting_retry_read(self):
        if not (
            self.assignment
            and self.assignment.operation == "edit"
            and self.task.retry
            and self.edits
        ):
            return False
        target = self.edits.task
        return not any(
            server == target.server
            and self.edits.resolved(server, path)
            and (not target.section or target.section == section)
            for server, path, section in self.edits.reads
        )

    def _step_tools(self):
        eligible = self._eligible()
        if self.awaiting_retry_read():
            return {name: tool for name, tool in eligible.items() if name in self.readers}
        return eligible

    def refresh_tools(self):
        loaded = self.selection.loaded
        if self.capabilities and self.capabilities.flags.supervisor_tool_selection:
            self._visible = set(self._eligible())
            return
        # Retain the ranked writers for the step after a fresh target read.
        allowed = self._step_tools()
        self._visible = loaded.intersection(allowed)
        if allowed.keys() - self._visible:
            self._visible.add(SEARCH["name"])

    def _search(self, arguments):
        if (
            not isinstance(arguments, dict)
            or set(arguments) != {"query"}
            or not isinstance(arguments["query"], str)
            or not arguments["query"].strip()
            or len(arguments["query"]) > 200
        ):
            return {"ok": False, "error": "Supply a short tool search query."}
        if self.is_current and not self.is_current():
            return {"ok": False, "error": "Request superseded."}
        query = arguments["query"].strip()
        eligible = self._step_tools()
        # A model can ask to discover an already-loaded capability by its domain.
        if self.capabilities:
            words = set(re.findall(r"[a-z0-9]+", query.lower()))
            matches = [
                name
                for name, domain in self.capabilities.domains.items()
                if domain.removeprefix("external:").lower() in words and name in eligible
            ]
        else:
            matches = []
        if matches:
            self.selection.loaded.update(matches)
        else:
            matches = self.selection.search(eligible, query)
        if timing := current.get():
            timing.event("tools", f"Local tool search · matches {len(matches)}")
        return {"ok": True, "result": {"matches": matches}}

    @property
    def tools(self) -> list[dict]:
        # Keep the server's original JSON schema, including nested references.
        tools = [
            {"name": tool.name, "description": tool.description, "parameters": tool.args_schema}
            for tool in (
                self._eligible() if self.capabilities or self.domain else self._tools
            ).values()
            if self._visible is None or tool.name in self._visible
        ]
        if self.edits:
            for item in tools:
                # The host owns the precondition. Keep the original schema for validation and approval.
                schema = item["parameters"]
                props = schema.get("properties", {})
                keys = {"expectedContent", "expected_content"} & props.keys()
                if (
                    keys
                    and "content" in props
                    and item["name"] in self.routes
                    and self.routes[item["name"]][0] not in BUILTIN_SERVERS
                ):
                    item["parameters"] = {
                        **schema,
                        "properties": {k: v for k, v in props.items() if k not in keys},
                        "required": [k for k in schema.get("required", []) if k not in keys],
                    }
        if self._visible and SEARCH["name"] in self._visible:
            tools.append(SEARCH)
        return tools

    def openai_tools(self) -> list[dict]:
        return [{"type": "function", **tool, "strict": False} for tool in self.tools]

    def ollama_tools(self) -> list[dict]:
        return [{"type": "function", "function": tool} for tool in self.tools]

    async def call(self, name: str, arguments) -> str:
        return (await self.invoke(name, arguments)).content

    async def invoke(self, name: str, arguments, call_id: str | None = None) -> ToolMessage:
        """Use one call format for both providers, without logging arguments or results."""
        self.usage.tools += 1
        # MCP dispatch logs at authorization and execution. Local discovery,
        # and delegation can finish without entering dispatch.
        if name in self.routes:
            return await self._invoke(name, arguments, call_id)
        known = name == SEARCH["name"] or (self.capabilities and name in self.capabilities.virtual)
        with CallTrace.tool(self.usage, name if known else "unknown tool") as trace:
            try:
                result = await self._invoke(name, arguments, call_id)
            except PromptRequired:
                trace.finish("paused for confirmation")
                raise
            except LocalReply:
                trace.finish("returned locally")
                raise
            if result.status == "error":
                trace.finish("failed", "ERROR")
            else:
                trace.finish("completed")
            return result

    def stop_failures(self, reason):
        self.halt = f"I stopped because {reason}. Check for partial changes before retrying."
        self.task.last_problem = self.halt
        if timing := current.get():
            timing.event("agent", "External tool retry limit reached", "WARN")

    async def _invoke(self, name, arguments, call_id):
        # Count failures across the whole turn, including direct and delegated work.
        # Local discovery and the delegation wrapper aren't new external attempts.
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        mapped = self.capabilities and self.capabilities.bindings.get(name)
        route = self.routes.get(mapped[0] if mapped else name)
        if not route or route[0] in BUILTIN_SERVERS:
            return await self._invoke_once(name, arguments, call_id)
        signature = action_signature(*route[:2], arguments)
        if self.failures and signature == self.failures[-1]:
            self.stop_failures("the same failed operation was requested again")
            return ToolMessage(
                content=json.dumps({"ok": False, "error": self.halt}),
                name=name,
                tool_call_id=call_id or f"call_{self.calls}",
                status="error",
            )
        start = len(self.trace)
        result = await self._invoke_once(name, arguments, call_id)
        if result.status == "success":
            self.failures.clear()
        elif not self.halt:
            # Unavailable calls still count, but must not poison an authorized retry.
            ran = len(self.trace) > start and not self.trace[-1].get("decision")
            self.failures.append(signature if ran else None)
            if len(self.failures) >= 3:
                self.stop_failures("three integration calls failed in a row")
        return result

    async def _invoke_once(self, name, arguments, call_id):
        if call_id:
            if call_id in self._provider_calls:
                if timing := current.get():
                    timing.event(
                        "tools", f"#{self.calls} Duplicate call ID · blocked", "WARN", call=True
                    )
                if self.audit:
                    self.audit.record("policy", "duplicate_call", decision="deny", status="blocked")
                return ToolMessage(
                    content=json.dumps(
                        {"ok": False, "error": "Duplicate call ID. Nothing ran again."}
                    ),
                    name=name,
                    tool_call_id=call_id,
                    status="error",
                )
            self._provider_calls.add(call_id)
        else:
            call_id = f"call_{self.calls}"
        if self._visible and name == SEARCH["name"] and name in self._visible:
            result = self._search(arguments)
            self.task.record(
                "local", "tool_search", "discovery", "completed" if result["ok"] else "failed"
            )
            return ToolMessage(
                content=json.dumps(result),
                name=name,
                tool_call_id=call_id,
                status="success" if result["ok"] else "error",
            )
        if self.capabilities or self.domain:
            tool = self._eligible().get(name)
            if (
                not tool
                or not isinstance(arguments, dict)
                or (self._visible is not None and name not in self._visible)
            ):
                if (
                    name in self.routes
                    and self.edits
                    and self.routes[name][0] == self.edits.task.server
                ):
                    self.task.record(*self.routes[name][:2], "request", "blocked")
                    self.edits.stop(
                        "That operation is unavailable under the current tool selection or permissions.",
                        "unavailable_operation",
                    )
                if name in self.routes and (timing := current.get()):
                    timing.event("tools", f"#{self.calls} {name} · unavailable", "WARN", call=True)
                return ToolMessage(
                    content=json.dumps({"ok": False, "error": "Unavailable capability."}),
                    name=name,
                    tool_call_id=call_id,
                    status="error",
                )
        else:
            tool = self._tools.get(name)
        if tool is None or not isinstance(arguments, dict):
            # Unknown, malformed and unadvertised calls still count
            # and pass through the same authorization and audit checks.
            output = await self._dispatch(name, arguments)
            return ToolMessage(
                content=output,
                name=name,
                tool_call_id=call_id,
                status="success" if json.loads(output)["ok"] else "error",
            )
        with tracing_context(enabled=False, parent=False):
            return await tool.ainvoke(tool_call(name=name, args=arguments, id=call_id))

    async def confirmation_entry(self, memory_id):
        # Both checks are part of authorizing the original forget request.
        return await self._dispatch("memory__read_memory", {"memory_id": memory_id})

    async def execute_confirmed(self, action):
        return await self._dispatch(action.alias, json.loads(action.arguments), action)

    @property
    def calls(self):
        return self.usage.tools

    async def _dispatch(self, name, arguments, action=None):
        route = self.routes.get(name)
        timing = current.get()
        if not route:
            if timing:
                timing.event("tools", "Unknown or disconnected tool · blocked", "WARN")
            if self.audit:
                self.audit.record("policy", "unknown_tool", decision="deny", status="blocked")
            return json.dumps({"ok": False, "error": "This tool is not connected."})
        server, original, session = route
        ok = False
        trace = {"server": server, "tool": original}
        external = server not in BUILTIN_SERVERS
        edits = self.edits if external else None
        reading = name in self.readers
        changing = edits is not None and not reading
        inspection = self.edits and self.edits.inspect_only
        if reading and edits and edits.task.pending:
            operation = "verification"
        elif server == "computer":
            operation = "command"
        elif server == "utilities":
            operation = "calculation"
        elif (
            original in {"remember_memory", "forget_memory"}
            or changing
            or (server == "settings" and original in ("update", "reset"))
        ):
            operation = "change"
        else:
            operation = "read"

        started = None
        label = f"#{self.calls} {name.replace('__', '.', 1)}"
        if role := actor.get():
            label += f" · {role}"

        def log(decision, status):
            nonlocal started
            audited = not self.audit or self.audit.tool(
                server,
                original,
                arguments,
                decision=decision,
                status=status,
                confirmation="approved" if action else None,
            )

            self.task.record(
                server,
                original,
                operation,
                status if audited or status not in {"started", "pending"} else "blocked",
            )
            if timing:
                outcome, level = {
                    "started": ("approved · started" if action else "started", "INFO"),
                    "completed": ("completed", "INFO"),
                    "pending": ("confirmation requested", "INFO"),
                    "blocked": (
                        "confirmation unavailable" if decision == "confirm" else "denied by policy",
                        "WARN",
                    ),
                    "unverified": ("could not verify target", "WARN"),
                    "interrupted": ("interrupted", "WARN"),
                    "result_too_large": ("result too large", "ERROR"),
                    "failed": ("failed", "ERROR"),
                }[status]
                if not audited and status in {"started", "pending", "blocked"}:
                    outcome, level = "audit unavailable · blocked", "ERROR"
                if started is not None:
                    outcome += f" · {perf_counter() - started:.3f}s"
                elif status == "started":
                    started = perf_counter()
                timing.event("tools", f"{label} · {outcome}", level, call=True)
            return audited

        authorization = "deny"
        try:
            if not isinstance(arguments, dict):
                raise TypeError("Tool arguments must be an object")
            arguments = dict(arguments)
            # A later capture or a disconnect can supersede the request while
            # the model is choosing tools. Do not start new work for a stale turn.
            decision = (
                Decision.DENY
                if (self.is_current is not None and not self.is_current())
                else self.policy.authorize(server, original, arguments, request=self.request)
            )
            if inspection and not (reading and server == self.edits.task.server):
                self.edits.stop(
                    "Resuming a task requires a read-only check on the original integration.",
                    "inspection_only",
                )
                log("deny", "blocked")
                self.trace.append({**trace, "ok": False, "decision": "deny"})
                return json.dumps({"ok": False, "error": self.edits.answer})
            if (
                external
                and self.assignment
                and self.assignment.operation == "lookup"
                and name not in self._eligible()
            ):
                decision = Decision.DENY
            if decision != Decision.DENY and name in self.projects.tools:
                problem = await self.projects.bind(self, server, arguments, action, reading)
                if problem:
                    if action:
                        raise CannotConfirm
                    self.halt = problem
                    self.task.last_problem = problem
                    log("deny", "unverified")
                    self.trace.append({**trace, "ok": False, "decision": "deny"})
                    return json.dumps(
                        {"ok": False, "error": problem, "reason": ide_projects.reason(problem)}
                    )
                decision = self.policy.authorize(server, original, arguments, request=self.request)
            turn = timing.turn if timing else None
            if (
                turn
                and action is None
                and decision is not Decision.DENY
                and turn.repeated(server, original, arguments)
            ):
                self.trace.append({**trace, "ok": False, "decision": "deny"})
                log("deny", "blocked")
                return json.dumps(
                    {
                        "ok": False,
                        "error": "That exact change was already attempted. Check its result without running it again.",
                    }
                )
            if changing and decision is not Decision.DENY and action is None:
                problem = edits.prepare(
                    server, original, arguments, json.loads(self.schemas[name])[1]
                )
                if problem:
                    edits.stop(problem, edits.reason)
                    log("deny", "unverified")
                    self.trace.append({**trace, "ok": False, "decision": "deny"})
                    return json.dumps({"ok": False, "error": problem})
            if changing and edits.check and not edits.can_verify(self, edits.check):
                if action:
                    raise CannotConfirm
                log("deny", "unverified")
                self.trace.append({**trace, "ok": False, "decision": "deny"})
                edits.stop(
                    "A permitted read-only check is required before this edit.",
                    "verification_unavailable",
                )
                return json.dumps({"ok": False, "error": edits.problem})
            if (
                server == "settings"
                and original in ("update", "reset")
                and decision != Decision.DENY
            ):
                try:
                    settings_mcp.preview(self, original, arguments)
                except settings_mcp.INVALID as error:
                    self.trace.append({**trace, "ok": False})
                    log("deny", "blocked")
                    message = "Invalid or protected setting. Check settings__get for fields and valid options."
                    if isinstance(error, ProviderModelError):
                        message = (
                            f"{error} Use settings__options with group=response and the target "
                            "provider, then submit provider and model together. Nothing changed."
                        )
                    return json.dumps({"ok": False, "error": message})
            if action is not None:
                if (
                    decision is not Decision.CONFIRM
                    or (server, original) != (action.server, action.tool)
                    or json.dumps(arguments) != action.arguments
                ):
                    raise CannotConfirm
                trace["decision"] = "approved"
            elif decision is not Decision.ALLOW:
                confirm = decision is Decision.CONFIRM
                self.trace.append(
                    {**trace, "ok": False, "decision": "confirm" if confirm else "deny"}
                )
                if not log(
                    "confirm" if confirm else "deny",
                    "pending" if confirm and self.propose else "blocked",
                ):
                    return json.dumps(
                        {"ok": False, "error": "Security log unavailable. Nothing ran."}
                    )
                if confirm and self.propose:
                    await self.propose(self, name, arguments)
                if changing:
                    edits.stop(
                        "The required permission or approval is unavailable.", "permission_denied"
                    )
                return json.dumps(
                    {
                        "ok": False,
                        "error": "confirmation_required" if confirm else "denied",
                        "message": (
                            "Confirmation is required but unavailable. Nothing ran."
                            if confirm
                            else "Local policy denied this action. Nothing ran."
                        ),
                    }
                )
            guard = (
                turn.dispatch(server, original, arguments, read_only=reading)
                if turn
                else nullcontext()
            )
            async with guard:
                # An earlier command could have changed the target while we waited for its lock.
                if turn and (
                    (self.is_current and not self.is_current())
                    or self.policy.authorize(server, original, arguments, request=self.request)
                    != decision
                ):
                    raise CannotConfirm
                authorization = "approved" if action else "allow"
                if not log(authorization, "started"):
                    self.trace.append({**trace, "ok": False, "decision": "deny"})
                    return json.dumps(
                        {"ok": False, "error": "Security log unavailable. Nothing ran."}
                    )
                if changing and edits.check:
                    edits.attempted = True
                    edits.task.pending = edits.check
                with stage("tool_calls", ("tools", label)):
                    if action is not None and server in {"computer", "memory", "settings"}:
                        result = await session.call_tool(
                            original, arguments, meta={"approved_state": action.state}
                        )
                    else:
                        result = await session.call_tool(original, arguments)
                ok = not result.isError
                if result.structuredContent is not None:
                    payload = result.structuredContent
                else:
                    payload = "\n".join(
                        c.text for c in result.content if getattr(c, "type", None) == "text"
                    )
                    try:
                        payload = json.loads(payload)
                    except ValueError:
                        pass
                web = getattr(self.policy.settings, "web_search", {})
                if web.get("enabled") and server == web["server"]:
                    for role in ("search", "read"):
                        if original == web[role]:
                            payload = web_result(payload, "web_" + role, web["limit"])
                output = {"ok": ok, "result": payload}
                if (
                    external
                    and isinstance(payload, dict)
                    and (
                        payload.get("success") is False
                        or payload.get("ok") is False
                        or (payload.get("errorCode") and payload.get("error"))
                    )
                ):
                    ok = False
                if external and not ok:
                    if name in self.projects.tools and ide_projects.project_error(payload):
                        self.halt = ide_projects.CHANGED
                        self.task.last_problem = self.halt
                        ide_projects.diagnostic("project no longer available")
                        output = {"ok": False, "error": self.halt, "reason": "project_changed"}
                    else:
                        output = failure(payload)
        except CannotConfirm:
            log("deny", "unverified")
            raise
        except PromptRequired:
            raise
        except asyncio.CancelledError:
            log(authorization, "interrupted")
            raise
        except Exception as error:  # noqa: BLE001 - Tool failures become results the agent can acknowledge.
            output = {
                "ok": False,
                "error": f"MCP server {server} could not complete {original}. Do not claim success.",
            }
            if external:
                ok = False
                output = failure(None, "timeout" if isinstance(error, TimeoutError) else "failed")
        if edits and not ok:
            edits.problem = output["error"]
            edits.reason = output["reason"]
            if edits.task.server == server and not edits.attempted and not edits.task.pending:
                edits.stop(edits.problem, edits.reason)
        if changing and edits.attempted:
            if ok:
                edits.check.acknowledged = True
                await edits.verify(self)
            else:
                if output["reason"] not in {"timeout", "failed"}:
                    edits.task.pending = None
                edits.answer = output["error"]
                if edits.task.pending:
                    edits.answer += " Would you like me to check again?"
        if timing and timing.turn and timing.turn.superseded:
            log(authorization, "completed" if ok else "failed")
            self.trace.append({**trace, "ok": ok})
            raise asyncio.CancelledError
        # Confirmed commands already return directly to the local voice handler.
        if action is None and self.policy.local_only(server, original):
            log(authorization, "completed" if ok else "failed")
            self.trace.append({**trace, "ok": ok})
            raise LocalReply(output)
        encoded = json.dumps(output, ensure_ascii=False)
        if len(encoded.encode()) > MAX_TOOL_BYTES:
            log(authorization, "result_too_large")
            self.trace.append({**trace, "ok": False})
            return json.dumps(
                {
                    "ok": False,
                    "error": "Result exceeded 128 KiB. Do not repeat an action. Request a smaller range for reads.",
                }
            )
        if edits and reading and ok and not edits.task.pending and not edits.attempted:
            edits.observe(server, name, arguments, payload, self.schemas[name])
        log(authorization, "completed" if ok else "failed")
        self.trace.append({**trace, "ok": ok})
        privacy = self.policy.privacy
        if (
            ok
            and (privacy is None or (privacy.share_memory and privacy.share_files))
            and not self.policy.local_only(server, original)
        ):
            entry = completed_activity(server, original, payload)
            if external and edits and edits.attempted and not reading:
                entry["verification"] = "verified" if edits.verified else "unverified"
            self.activity.append(entry)
        return encoded


class HTTPMCPConnection:
    """Own SDK task groups in a separate task so a server failure stays isolated."""

    def __init__(self, spec: dict):
        self.spec = spec
        self.queue = asyncio.Queue(maxsize=12)
        self.pending: set[asyncio.Future] = set()
        self.task: asyncio.Task | None = None
        self.ready: asyncio.Future | None = None

    async def __aenter__(self):
        self.ready = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self.run())
        try:
            await self.ready
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *args):
        await self.close()

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await self.task

    async def request(self, method, *args, **kwargs):
        if self.task is None or self.task.done():
            raise ConnectionError("MCP connection is unavailable.")
        future = asyncio.get_running_loop().create_future()
        self.pending.add(future)
        self.queue.put_nowait((method, args, kwargs, future))
        try:
            return await future
        finally:
            self.pending.discard(future)

    async def list_tools(self, cursor=None):
        return await self.request("list_tools", cursor=cursor)

    async def call_tool(self, name, arguments):
        return await self.request("call_tool", name, arguments)

    async def run(self):
        try:
            token = self.spec.get("token")
            headers = mcp_headers(self.spec.get("headers", {}), token)
            if token:
                headers["Authorization"] = f"Bearer {token}"
            validate_url(self.spec["url"], bearer=bool(headers))
            async with (
                streamablehttp_client(
                    self.spec["url"],
                    headers=headers or None,
                    httpx_client_factory=mcp_client,
                    timeout=10,
                    sse_read_timeout=30,
                ) as streams,
                ClientSession(
                    streams[0],
                    streams[1],
                    read_timeout_seconds=timedelta(seconds=30),
                ) as session,
            ):
                info = await session.initialize()
                self.server_name = info.serverInfo.name if info else None
                if not self.ready.done():
                    self.ready.set_result(None)
                while True:
                    method, args, kwargs, future = await self.queue.get()
                    if future.done():
                        continue
                    try:
                        result = await getattr(session, method)(*args, **kwargs)
                    except Exception:  # noqa: BLE001 - Do not expose server bodies or credentials.
                        if not future.done():
                            future.set_exception(ConnectionError("MCP request failed."))
                    else:
                        if not future.done():
                            future.set_result(result)
        except (Exception, asyncio.CancelledError):  # noqa: BLE001 - Isolate SDK background failures.
            # SDK background-task failures can cancel the owner while it awaits
            # initialization or a reply. Never let that cancellation reach the agent.
            return
        finally:
            for future in [self.ready, *self.pending]:
                if future is not None and not future.done():
                    future.set_exception(ConnectionError("MCP connection is unavailable."))


class MCPRegistry:
    def __init__(
        self, database: Path, external_servers: list[dict] | None = None, *, settings=None
    ):
        self.database = database.resolve()
        self.external_servers = external_servers or []
        # Leave credentials for legacy servers untouched until the user renames them.
        self.conflicts = sorted(
            {s["name"] for s in self.external_servers if settings is not None}
            & {"docs", "utilities", "settings"}
        )
        self.external_servers = [
            s for s in self.external_servers if s["name"] not in self.conflicts
        ]
        self.policy = ToolPolicy(self.external_servers, settings)

    @asynccontextmanager
    async def memory_session(self):
        server, store = create_server(self.database, allow_sources=True)
        if timing := current.get():
            store.exclude_recording = timing.recording.name
        if self.policy.privacy is not None:
            store.sharing_mask = self.policy.privacy.sharing_mask
        try:
            async with create_connected_server_and_client_session(
                server,
                read_timeout_seconds=timedelta(seconds=30),
            ) as session:
                yield session
        finally:
            store.close()

    def computer_session(self):
        return create_connected_server_and_client_session(
            create_computer_server(), read_timeout_seconds=timedelta(seconds=MAX_TIMEOUT + 30)
        )

    def utilities_session(self):
        return create_connected_server_and_client_session(
            create_utilities_server(), read_timeout_seconds=timedelta(seconds=10)
        )

    def docs_session(self):
        return create_connected_server_and_client_session(
            create_docs_server(), read_timeout_seconds=timedelta(seconds=30)
        )

    @asynccontextmanager
    async def open(self, propose=None, *, is_current=None):
        toolbox = Toolbox(self.policy, propose, is_current=is_current)
        toolbox.database = self.database
        timing = current.get()
        for name in self.conflicts:
            toolbox.errors.append(f"External MCP server {name} is disabled. Rename it in settings.")
        stack = AsyncExitStack()
        try:
            started = perf_counter()
            builtins = {
                "memory": self.memory_session,
                "computer": self.computer_session,
                "docs": self.docs_session,
                "utilities": self.utilities_session,
            }
            if self.policy.settings is not None:
                builtins["settings"] = lambda: create_connected_server_and_client_session(
                    settings_mcp.create_server(toolbox), read_timeout_seconds=timedelta(seconds=30)
                )
            if self.policy.settings is not None and not self.policy.settings.computer_enabled:
                del builtins["computer"]
            specs = [{"name": name} for name in builtins]
            if not self.policy.privacy or self.policy.privacy.share_files:
                specs.extend(self.external_servers[:8])
            if timing:
                timing.event("mcp", f"Connecting to {len(specs)} tool servers")
            for spec in specs:
                child = await stack.enter_async_context(AsyncExitStack())
                try:
                    factory = builtins.get(spec["name"])
                    context = factory() if factory else HTTPMCPConnection(spec)
                    session = await child.enter_async_context(context)
                    await toolbox.add(spec["name"], session)
                except Exception:  # noqa: BLE001 - One offline server must not disable the others.
                    await child.aclose()
                    toolbox.errors.append(f"MCP server {spec['name']} is unavailable.")
            if timing := current.get():
                timing.duration("mcp_connect", perf_counter() - started)
                for error in toolbox.errors:
                    timing.event("mcp", error, "ERROR")
                timing.event("mcp", f"{len(toolbox._tools)} tools available")
            yield toolbox
        finally:
            # Close connections normally, without passing a caller's provider
            # error through the SDK's task groups (which would wrap/mask it).
            await stack.aclose()
