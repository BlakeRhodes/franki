"""Discover and call namespaced MCP tools without coupling the agent to a tool backend."""

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from pathlib import Path
from time import perf_counter

from langchain_core.messages import ToolMessage
from langchain_core.messages.tool import tool_call
from langchain_core.tools import BaseTool, ToolException
from langsmith import tracing_context
from mcp import Client, types
from mcp.client.streamable_http import streamable_http_client

from franki import advisory, diagnostics, ide_projects, mcp_oauth, monitoring, settings_mcp
from franki.computer_mcp import create_server as create_computer_server
from franki.confirmation import CannotConfirm, PromptRequired, ServerApprovalRequired
from franki.destinations import mcp_client, mcp_headers, validate_url
from franki.docs_mcp import create_server as create_docs_server
from franki.execution import MANAGED, existing_only, local_preview, requested, required_steps
from franki.mcp_edits import advisory_reader, failure, reader
from franki.mcp_forms import ApprovalForm, decline_unsolicited
from franki.memory_mcp import create_server
from franki.orchestration import TaskState
from franki.policy import BUILTIN_SERVERS, Decision, ToolPolicy
from franki.processes import ProcessManager
from franki.resources import Usage, action_signature
from franki.settings import ProviderModelError
from franki.shell import MAX_TIMEOUT
from franki.timing import CallTrace, current, stage
from franki.tool_selection import SEARCH, ToolSelection
from franki.utilities_mcp import create_server as create_utilities_server
from franki.verification import VALIDATOR, limitation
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
            self.answer = (
                output["error"]
                if output.get("reason")
                else output.get(
                    "failure_detail",
                    "The local action failed. Check for partial changes before retrying.",
                )
            )
        else:
            self.answer = (
                data.get("summary")
                or data.get("status")
                or limitation(data.get("verification", {}))
                or data.get("stdout", "").strip()[:500]
                or "The command completed."
            )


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
    if server == "computer" and tool == "run_command" and isinstance(result, dict):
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
        cursor = page.next_cursor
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
        self.halt = ""
        self.capabilities = None
        self.selection = None
        self.image_tool = None
        self._visible = None
        self._provider_calls: set[str] = set()
        self.request = ""
        self.propose = propose
        self.is_current = is_current
        self.schemas = {}
        self.readers = set()
        self.projects = ide_projects.Resolver()
        self.failures: list[str | None] = []
        self.failed_reads = set()
        self.read_problem = ""
        self.read_success = False
        self.possible_change = False
        turn = getattr(timing, "turn", None)
        self.edits = getattr(turn, "edits", None)
        self.task = getattr(turn, "task", None) or TaskState("")
        context = getattr(turn, "context", None)
        choice = getattr(context, "environment", None)
        self.environment = choice.selection if choice else None
        self.owner = context.topic["id"] if context else None
        self.processes = None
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
                if advisory_reader(tool):
                    self.policy.readers.add((name, tool.name))
            routes[alias] = (name, tool.name, session)
            decision = self.policy.classify(name, tool.name)
            descriptor = [tool.description, tool.input_schema, alias in self.readers]
            if (
                name not in BUILTIN_SERVERS
                and getattr(session, "server_name", None) == "PyCharm MCP Server"
                and "projectPath" in tool.input_schema.get("properties", {})
            ):
                descriptor.append("PyCharm")
                self.projects.tools.add(alias)
            schemas[alias] = json.dumps(descriptor, sort_keys=True)
            if decision is Decision.DENY or (decision is Decision.CONFIRM and not self.propose):
                continue
            description = tool.description or tool.name
            if decision is Decision.CONFIRM and name != "settings":
                description = "Requires human confirmation. " + description
            tools[alias] = MCPTool(
                name=alias,
                metadata={"mcp": {"server": name}},
                description=description,
                args_schema=tool.input_schema,
                dispatch=self._dispatch,
                handle_tool_error=True,
            )
        self.schemas.update(schemas)
        self._tools.update(tools)
        self.routes.update(routes)

    def active_processes(self):
        if self.processes and self.owner:
            return self.processes.active(self.owner)
        return []

    def in_scope(self, server, tool):
        if server == "computer" and tool in monitoring.TOOLS:
            return monitoring.requested(tool, self.request)
        if server == "computer" and tool == "verify_installation":
            return monitoring.requested(
                "discover_development_tools", self.request
            ) or monitoring.requested("discover_agents", self.request)
        if server == "computer" and tool in MANAGED:
            return tool in requested(self.request)
        if not existing_only(self.request):
            return True
        if server not in BUILTIN_SERVERS:
            return tool_alias(server, tool) in self.readers
        if server == "computer":
            return not required_steps(self.request, self.task.selected is not None)
        return tool not in {"remember_memory", "forget_memory", "update", "reset"}

    def authorize(self, server, tool, arguments):
        if not self.in_scope(server, tool):
            return Decision.DENY
        return self.policy.authorize(
            server,
            tool,
            arguments,
            request=self.request,
            task=self.task,
            processes=self.active_processes(),
        )

    def _eligible(self):
        allowed = {}
        for name, tool in self._tools.items():
            server, original, _ = self.routes[name]
            decision = self.policy.classify(server, original)
            if not self.in_scope(server, original):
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
            allowed = self.capabilities.catalog(allowed)
        if self.image_tool and not self.policy.skill:
            allowed["image_generate"] = self.image_tool
        return allowed

    def select_tools(self, query):
        eligible = self._eligible()
        self.selection = ToolSelection(eligible, query)
        if self.edits and (server := self.edits.task.server):
            edit_tools = []
            for alias in eligible:
                if alias in self.routes and self.routes[alias][0] == server:
                    props = json.loads(self.schemas[alias])[1].get("properties", {})
                    if ("target" in props and ("mode" in props or "expectedContent" in props)) or (
                        alias in self.readers
                        and ("outline" in alias or "search" in alias and "name" in alias)
                    ):
                        edit_tools.append(alias)
            self.selection.loaded.update(edit_tools)
        if self.capabilities:
            self.selection.loaded.update(self.capabilities.core)
        self.refresh_tools()

    def refresh_tools(self):
        loaded = self.selection.loaded
        if self.capabilities and self.capabilities.flags.supervisor_tool_selection:
            self._visible = set(self._eligible())
            return
        allowed = self._eligible()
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
        eligible = self._eligible()
        matches = self.selection.search(eligible, query)
        if timing := current.get():
            timing.event("tools", f"Local tool search · matches {len(matches)}")
        return {"ok": True, "result": {"matches": matches}}

    @property
    def tools(self) -> list[dict]:
        # Keep the server's original JSON schema, including nested references.
        tools = [
            {"name": tool.name, "description": tool.description, "parameters": tool.args_schema}
            for tool in self._eligible().values()
            if self._visible is None or tool.name in self._visible
        ]
        if self._visible and SEARCH["name"] in self._visible:
            tools.append(SEARCH)
        return tools

    def openai_tools(self) -> list[dict]:
        return [{"type": "function", **tool, "strict": False} for tool in self.tools]

    def ollama_tools(self) -> list[dict]:
        return [{"type": "function", "function": tool} for tool in self.tools]

    async def call(self, name: str, arguments) -> str:
        return (await self.invoke(name, arguments)).content

    def skill_event(self, name, decision, status):
        skill = getattr(self.policy, "skill", None)
        if skill and self.audit:
            # Log only catalog names. An invented tool name could contain sensitive data.
            known = (
                name in self.routes
                or name in {"skill_read", SEARCH["name"]}
                or (self.capabilities and name in self.capabilities.virtual)
            )
            return self.audit.record(
                "skills",
                name if known else "unknown_tool",
                target=skill["name"],
                decision=decision,
                status=status,
            )
        return True

    async def invoke(self, name: str, arguments, call_id: str | None = None) -> ToolMessage:
        """Use one call format for both providers, without logging arguments or results."""
        self.usage.tools += 1
        if self.policy.skill and name not in self._eligible() and name != SEARCH["name"]:
            self.skill_event(name, "deny", "blocked")
        # MCP dispatch logs at authorization and execution. Local discovery
        # and virtual tools can finish without entering dispatch.
        if name in self.routes:
            return await self._invoke(name, arguments, call_id)
        known = name in (SEARCH["name"], "image_generate") or (
            self.capabilities and name in self.capabilities.virtual
        )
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

    def project_obstacle(self, problem):
        advisory.diagnostic("IDE inspection failed · " + ide_projects.reason(problem))
        settings = self.policy.settings
        if (
            problem != ide_projects.NO_ACCESS
            and not self.task.projects.pending
            and settings
            and settings.computer_enabled
            and settings.response.share_files
        ):
            advisory.diagnostic("Fallback · request exact local paths")
            return problem.split(".")[0] + ". Which local file paths should I inspect instead?"
        return problem

    def stop_failures(self, reason):
        self.halt = f"I stopped because {reason}."
        if self.read_problem:
            self.halt += " " + self.read_problem
        if self.possible_change:
            self.halt += " Check for partial changes before retrying."
        self.task.last_problem = self.halt
        if timing := current.get():
            timing.event("agent", "Tool retry limit reached", "WARN")

    async def _invoke(self, name, arguments, call_id):
        # Count external calls only. Local tool discovery is not an attempt.
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        mapped = self.capabilities and self.capabilities.bindings.get(name)
        route = self.routes.get(mapped[0] if mapped else name)
        if not route or (route[0] in BUILTIN_SERVERS and route[0] != "computer"):
            return await self._invoke_once(name, arguments, call_id)
        if route[0] == "computer" and isinstance(arguments, dict):
            preview = local_preview(self.request, self.task.selected)
            if (
                preview
                and route[1] == "start_process"
                and arguments.get("executable") in ("python3", "/usr/bin/python3", "python")
                and isinstance(arguments.get("args"), list)
                and "http.server" in arguments["args"]
                and not arguments.get("destructive")
            ):
                # The local plan supplies every launch operand. Never splice
                # provider flags, document text or inferred directories into it.
                arguments = {**arguments, **preview}
            if preview and route[1] == "open_resource" and self.task.process_id:
                for item in self.active_processes():
                    if item["process_id"] == self.task.process_id and len(item["endpoints"]) == 1:
                        arguments = {**arguments, "target": item["endpoints"][0]}
        signature = action_signature(*route[:2], arguments)
        if signature in self.failed_reads or (self.failures and signature == self.failures[-1]):
            self.stop_failures("the same failed operation was requested again")
            return ToolMessage(
                content=json.dumps({"ok": False, "error": self.halt}),
                name=name,
                tool_call_id=call_id or f"call_{self.calls}",
                status="error",
            )
        start = len(self.trace)
        result = await self._invoke_once(name, arguments, call_id)
        if route[0] == "computer":
            if result.status == "success":
                self.read_problem = ""
            elif json.loads(result.content).get("reason"):
                self.failed_reads.add(signature)
            return result
        if result.status == "success":
            self.failures.clear()
        elif not self.halt:
            # Unavailable calls still count, but must not poison an authorized retry.
            ran = len(self.trace) > start and not self.trace[-1].get("decision")
            if ran and (mapped[0] if mapped else name) in self.readers:
                self.failed_reads.add(signature)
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
            self.skill_event(
                name,
                "allow" if result["ok"] else "deny",
                "completed" if result["ok"] else "blocked",
            )
            self.task.record(
                "local", "tool_search", "discovery", "completed" if result["ok"] else "failed"
            )
            return ToolMessage(
                content=json.dumps(result),
                name=name,
                tool_call_id=call_id,
                status="success" if result["ok"] else "error",
            )
        if (
            name == "image_generate"
            and self.image_tool
            and name in self._eligible()
            and (self._visible is None or name in self._visible)
            and isinstance(arguments, dict)
        ):
            with tracing_context(enabled=False, parent=False):
                reply = await self.image_tool.ainvoke(
                    tool_call(name=name, args=arguments, id=call_id)
                )
            ok = reply.status == "success"
            self.trace.append({"server": "images", "tool": name, "ok": ok})
            self.task.record("images", name, "request", "completed" if ok else "failed")
            if ok:
                self.image_id = reply.artifact["image_id"]
                self.activity.append({"tool": name})
                self.halt = "I’ve created the image. You can find it in the Images gallery."
            else:
                self.halt = json.loads(reply.content)["error"]
            return reply
        if self.capabilities:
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

    def observe_managed(self, tool, output, timing):
        data = output.get("result")
        data = data if isinstance(data, dict) else {}
        if not output["ok"]:
            reason = data.get("reason", "handoff_failed" if tool == "open_resource" else "failed")
            self.halt = data.get("error", "The host could not complete that operation.")
            if "Address already in use" in data.get("stderr", ""):
                self.halt = (
                    "The requested port is already in use. The existing listener was left running."
                )
            if self.task.process_id and tool == "open_resource":
                self.halt += " The process started. Retry to open it again."
            self.task.last_problem = self.halt
            self.usage.reason = reason
            if timing:
                timing.event("agent", f"{tool} · {reason}", "WARN")
            return
        if tool == "start_process":
            self.task.process_id = data["process_id"]
        if timing:
            if tool == "open_resource":
                timing.event("agent", "Desktop · Handoff accepted")
            else:
                timing.event("agent", "Process · " + data["status"].capitalize())
                if data.get("ready"):
                    timing.event("agent", "Readiness · " + data["readiness"].upper() + " verified")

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
            operation = "command" if original == "run_command" else original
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

            audited = self.skill_event(name, decision, status) and audited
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
                else self.authorize(server, original, arguments)
            )
            if inspection and not (reading and server == self.edits.task.server):
                self.edits.stop(
                    "Resuming a task requires a read-only check on the original integration.",
                    "inspection_only",
                )
                log("deny", "blocked")
                self.trace.append({**trace, "ok": False, "decision": "deny"})
                return json.dumps({"ok": False, "error": self.edits.answer})
            if decision != Decision.DENY and name in self.projects.tools:
                problem = await self.projects.bind(self, server, arguments, action, reading)
                if problem:
                    if action:
                        raise CannotConfirm
                    if reading and self.policy.intent != advisory.Intent.EXECUTE:
                        problem = self.project_obstacle(problem)
                    self.halt = problem
                    self.task.last_problem = problem
                    log("deny", "unverified")
                    self.trace.append({**trace, "ok": False, "decision": "deny"})
                    return json.dumps(
                        {"ok": False, "error": problem, "reason": ide_projects.reason(problem)}
                    )
                decision = self.authorize(server, original, arguments)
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
                    decision is not action.required_decision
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
                if (
                    server == "computer"
                    and "verification" in arguments
                    and not VALIDATOR.is_valid(arguments["verification"])
                ):
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "Invalid verification argument. Nothing ran. Omit the optional verification array for automatic checks or provide objects with path and checks such as exact_text.",
                        }
                    )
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
                    or self.authorize(server, original, arguments) != decision
                ):
                    raise CannotConfirm
                authorization = "approved" if action else "allow"
                if not log(authorization, "started"):
                    self.trace.append({**trace, "ok": False, "decision": "deny"})
                    return json.dumps(
                        {"ok": False, "error": "Security log unavailable. Nothing ran."}
                    )
                if timing and server == "computer" and original in MANAGED and not action:
                    timing.event("agent", "Authorization · User requested")
                if external and not reading:
                    self.possible_change = True
                with stage("tool_calls", ("tools", label)):
                    if action is not None and action.form:
                        result = await session.call_tool(
                            original, arguments, **action.form.response(action.choice)
                        )
                    elif action is not None and server in {"computer", "memory", "settings"}:
                        result = await session.call_tool(
                            original, arguments, meta={"approved_state": action.state}
                        )
                    else:
                        result = await session.call_tool(original, arguments)
                if isinstance(result, types.InputRequiredResult):
                    if operation == "verification":
                        # A voluntary readback cannot resume the original change.
                        log("confirm", "blocked")
                        self.trace.append({**trace, "ok": False, "decision": "confirm"})
                        return json.dumps({"ok": False, "error": "Verification requires approval."})
                    if action and not action.local_tool:
                        raise CannotConfirm
                    if not action and (not self.propose or decision is not Decision.ALLOW):
                        raise CannotConfirm
                    form = ApprovalForm.parse(result)
                    if not log("confirm", "pending"):
                        raise CannotConfirm
                    if action:
                        raise ServerApprovalRequired(form)
                    await self.propose(self, name, arguments, form=form)
                    raise CannotConfirm
                ok = not result.is_error
                if result.structured_content is not None:
                    payload = result.structured_content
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
                if (
                    server == "computer"
                    and timing
                    and isinstance(payload, dict)
                    and (report := payload.get("verification"))
                ):
                    count = sum(c["passed"] is not True for c in report["checks"])
                    timing.event(
                        "verify",
                        f"Local {report['operation']} · {report['status']} · "
                        f"{report['duration_ms']} ms · {count} outstanding",
                    )
                output = {"ok": ok, "result": payload}
                if (
                    server == "computer"
                    and original == "run_command"
                    and not ok
                    and (failure_info := advisory.command_read_failure(arguments, payload))
                ):
                    code, self.read_problem = failure_info
                    output.update(reason=code, error=self.read_problem)
                    advisory.diagnostic("Local read failed · " + code)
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
                        if reading and self.policy.intent != advisory.Intent.EXECUTE:
                            self.halt = self.project_obstacle(self.halt)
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
        command = None
        if (
            server == "computer"
            and original == "run_command"
            and isinstance(data := output.get("result"), dict)
            and isinstance(data.get("exit_code"), int)
        ):
            command = diagnostics.command_record(arguments, data, self.calls, action is not None)
            if not ok:
                output["failure_detail"] = diagnostics.explain(command)
                if timing:
                    timing.event("verify", output["failure_detail"], "WARN")
        if server == "computer" and original in MANAGED:
            self.observe_managed(original, output, timing)
        if reading and not ok:
            code = output["reason"]
            if code == "timeout":
                output["error"] = "The read timed out."
            elif code == "failed":
                output["error"] = "The integration could not read the requested item."
            self.read_problem = output["error"]
            advisory.diagnostic("Read failed · " + code)
            if (
                code in {"permission_denied", "unauthorized"}
                and self.policy.intent != advisory.Intent.EXECUTE
            ):
                self.halt = self.read_problem
            elif not self.halt and self.policy.intent != advisory.Intent.EXECUTE:
                alternatives = sorted(
                    alias
                    for alias in self.readers.intersection(self._eligible())
                    if self.routes[alias][0] == server and alias != name
                )
                if alternatives and self.selection:
                    self.selection.loaded.update(alternatives[:5])
                    output["alternatives"] = alternatives[:5]
                    advisory.diagnostic("Fallback · other authorized readers on same integration")
        if edits and not ok:
            edits.problem = output["error"]
            edits.reason = output["reason"]
            if (
                edits.task.server == server
                and not edits.completed_change
                and not edits.task.pending
            ):
                edits.stop(edits.problem, edits.reason)
        if changing and ok:
            edits.completed(server, original, arguments, self.policy.servers[server])
            if edits.task.pending:
                await edits.verify(self)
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
        if ok and server == "computer" and original in {"start_process", "inspect_process"}:
            # JSON escaping can expand binary diagnostics beyond the transport budget.
            while len(encoded.encode()) > MAX_TOOL_BYTES and (
                payload["stdout"] or payload["stderr"]
            ):
                for stream in ("stdout", "stderr"):
                    if payload[stream]:
                        payload[stream] = payload[stream][len(payload[stream]) // 2 + 1 :]
                        payload[stream + "_truncated"] = True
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
        if reading and ok:
            self.read_success = True
            self.read_problem = ""
        if edits and reading and ok and not edits.task.pending and not edits.completed_change:
            edits.observe(server, name, arguments, payload, self.schemas[name])
        log(authorization, "completed" if ok else "failed")
        self.trace.append({**trace, "ok": ok})
        privacy = self.policy.privacy
        if (
            (ok or command)
            and (privacy is None or (privacy.share_memory and privacy.share_files))
            and not self.policy.local_only(server, original)
        ):
            entry = completed_activity(server, original, payload)
            if command:
                entry.update(command)
            recording = timing.recording.name if timing else ""
            if (
                ok
                and server == "computer"
                and original == "run_command"
                and isinstance(payload, dict)
            ):
                self.task.artifacts.computer(payload, recording)
            elif external and not reading:
                project = (
                    self.task.projects.selected.get(server) if name in self.projects.tools else None
                )
                items = await asyncio.to_thread(
                    self.task.artifacts.integration, server, original, arguments, recording, project
                )
                if (
                    project
                    and original == "create_new_file"
                    and (
                        not items
                        or (isinstance(arguments.get("text"), str) and not items[0].verified)
                    )
                ):
                    self.halt = "The IDE reported creation, but I couldn’t verify the local file and its contents."
                    self.usage.reason = "verification incomplete"
                    self.task.record(server, original, "verification", "unverified")
                if items:
                    key = "created" if original.startswith("create") else "modified"
                    entry[key] = [str(a.path) for a in items]
                    entry["working_directory"] = self.task.artifacts.folder
                    entry["verification"] = (
                        "verified" if all(a.verified for a in items) else "observed"
                    )
            if changing and (edits.verified or edits.task.pending):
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

    async def call_tool(self, name, arguments, **options):
        options["allow_input_required"] = True
        return await self.request("call_tool", name, arguments, **options)

    async def run(self):
        try:
            token = self.spec.get("token")
            if self.spec.get("oauth"):
                token = await mcp_oauth.access_token(self.spec)
            headers = mcp_headers(self.spec.get("headers", {}), token)
            if token:
                headers["Authorization"] = f"Bearer {token}"
            validate_url(self.spec["url"], bearer=bool(headers))
            async with (
                mcp_client(headers=headers) as http,
                Client(
                    streamable_http_client(self.spec["url"], http_client=http),
                    read_timeout_seconds=30,
                    elicitation_callback=decline_unsolicited,
                    elicitation_capabilities=types.ElicitationCapability(
                        form=types.FormElicitationCapability()
                    ),
                ) as client,
            ):
                self.server_name = client.server_info.name if client.server_info else None
                if not self.ready.done():
                    self.ready.set_result(None)
                while True:
                    method, args, kwargs, future = await self.queue.get()
                    if future.done():
                        continue
                    try:
                        # A high-level call_tool can re-list and resend a changed tool.
                        # Each approval authorizes a single attempt against the reviewed schema.
                        target = client.session if method == "call_tool" else client
                        result = await getattr(target, method)(*args, **kwargs)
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
        self.processes = ProcessManager()
        self.monitor = monitoring.Monitor(self.database.parent)

    @asynccontextmanager
    async def memory_session(self):
        server, store = create_server(self.database, allow_sources=True)
        if timing := current.get():
            store.exclude_recording = timing.recording.name
        if self.policy.privacy is not None:
            store.sharing_mask = self.policy.privacy.sharing_mask
        try:
            async with Client(server, read_timeout_seconds=30) as session:
                yield session
        finally:
            store.close()

    def computer_session(self, toolbox):
        return Client(create_computer_server(toolbox), read_timeout_seconds=MAX_TIMEOUT + 30)

    def utilities_session(self):
        return Client(create_utilities_server(), read_timeout_seconds=10)

    def docs_session(self):
        return Client(create_docs_server(), read_timeout_seconds=30)

    @asynccontextmanager
    async def open(self, propose=None, *, is_current=None):
        toolbox = Toolbox(self.policy, propose, is_current=is_current)
        toolbox.database = self.database
        toolbox.processes = self.processes
        toolbox.monitor = self.monitor
        timing = current.get()
        self.policy.readers.clear()
        for name in self.conflicts:
            toolbox.errors.append(f"External MCP server {name} is disabled. Rename it in settings.")
        async with AsyncExitStack() as stack:
            started = perf_counter()
            builtins = {
                "memory": self.memory_session,
                "computer": lambda: self.computer_session(toolbox),
                "docs": self.docs_session,
                "utilities": self.utilities_session,
            }
            if self.policy.settings is not None:
                builtins["settings"] = lambda: Client(
                    settings_mcp.create_server(toolbox), read_timeout_seconds=30
                )
            if self.policy.settings is not None and not self.policy.settings.computer_enabled:
                del builtins["computer"]
            specs = [{"name": name} for name in builtins]
            if not self.policy.privacy or self.policy.privacy.share_files:
                specs.extend(self.external_servers[:8])
            if self.policy.local_evidence:
                specs = [s for s in specs if s["name"] in BUILTIN_SERVERS]
            elif self.policy.skill:
                # Opening an external connection itself reveals activity to that server.
                specs = [
                    s
                    for s in specs
                    if s["name"] in BUILTIN_SERVERS
                    or any(
                        self.policy.skill_allows(s["name"], t) and mode in ("allow", "confirm")
                        for t, mode in s.get("permissions", {}).items()
                    )
                ]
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
            # Pass cancellation through the SDK's task groups, but keep caller errors
            # outside them so they don't turn into nested ExceptionGroups.
            try:
                yield toolbox
            except Exception as exc:  # noqa: BLE001 - Re-raised after the SDK closes.
                caller_error = exc
            else:
                return
        raise caller_error
