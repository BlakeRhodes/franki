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

from franki.computer_mcp import create_server as create_computer_server
from franki.confirmation import CannotConfirm, PromptRequired
from franki.destinations import mcp_client, validate_url
from franki.docs_mcp import create_server as create_docs_server
from franki.memory_mcp import create_server
from franki.policy import Decision, ToolPolicy
from franki.resources import TaskBudget
from franki.shell import MAX_TIMEOUT
from franki.timing import current, stage
from franki.web_mcp import create_server as create_web_server

MAX_TOOL_BYTES = 128 * 1024
MAX_CATALOG_BYTES = 512 * 1024


class ToolLimit(Exception):
    pass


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
    """A turn-local LangChain tool. Franki remains the only authority for dispatch."""

    dispatch: Callable[[str, dict], Awaitable[str]]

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
        self.budget = timing.budget if timing and timing.budget else TaskBudget()
        self.research_only = False
        self._provider_calls: set[str] = set()
        self.propose = propose
        self.is_current = is_current
        self.schemas = {}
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
            routes[alias] = (name, tool.name, session)
            decision = self.policy.classify(name, tool.name)
            schemas[alias] = json.dumps([tool.description, tool.inputSchema], sort_keys=True)
            if decision is Decision.DENY or (decision is Decision.CONFIRM and not self.propose):
                continue
            description = tool.description or tool.name
            if decision is Decision.CONFIRM:
                description = "Requires a separate spoken confirmation. " + description
            tools[alias] = MCPTool(
                name=alias,
                description=description,
                args_schema=tool.inputSchema,
                dispatch=self._dispatch,
                handle_tool_error=True,
            )
        self.schemas.update(schemas)
        self._tools.update(tools)
        self.routes.update(routes)

    @property
    def tools(self) -> list[dict]:
        # Keep the server's original JSON schema, including nested references.
        return [
            {"name": tool.name, "description": tool.description, "parameters": tool.args_schema}
            for tool in self._tools.values()
        ]

    def openai_tools(self) -> list[dict]:
        return [{"type": "function", **tool, "strict": False} for tool in self.tools]

    def ollama_tools(self) -> list[dict]:
        return [{"type": "function", "function": tool} for tool in self.tools]

    async def call(self, name: str, arguments) -> str:
        return (await self.invoke(name, arguments)).content

    async def invoke(self, name: str, arguments, call_id: str | None = None) -> ToolMessage:
        """Use one call format for both providers, without logging arguments or results."""
        self._count_call()
        if call_id:
            if call_id in self._provider_calls:
                if timing := current.get():
                    timing.event("tools", "Duplicate call ID · blocked", "WARN")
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
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        tool = self._tools.get(name)
        if tool is None or not isinstance(arguments, dict):
            # Unknown, malformed and unadvertised calls still consume the budget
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
        return self.budget.tools

    def _count_call(self):
        if self.calls >= self.budget.tool_allowance:
            if timing := current.get():
                timing.event("tools", "Tool call limit reached · blocked", "WARN")
            if self.audit:
                self.audit.record("capacity", "tool_budget", decision="deny", status="exhausted")
            raise ToolLimit
        self.budget.tools += 1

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

        started = None
        if timing:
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
                timing.event("tools", f"{label} · {outcome}", level)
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
                or (self.research_only and server not in {"web", "docs"})
                else self.policy.authorize(server, original, arguments)
            )
            job = timing.job if timing else None
            if (
                job
                and action is None
                and decision is not Decision.DENY
                and job.repeated(server, original, arguments)
            ):
                self.trace.append({**trace, "ok": False, "decision": "deny"})
                log("deny", "blocked")
                return json.dumps(
                    {
                        "ok": False,
                        "error": "That exact change was already attempted. Check its result without running it again.",
                    }
                )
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
            guard = job.dispatch(server, original, arguments) if job else nullcontext()
            async with guard:
                # Another task could have changed the target while we waited for its lock.
                if job and (
                    (self.is_current and not self.is_current())
                    or self.policy.authorize(server, original, arguments) != decision
                ):
                    raise CannotConfirm
                authorization = "approved" if action else "allow"
                if not log(authorization, "started"):
                    self.trace.append({**trace, "ok": False, "decision": "deny"})
                    return json.dumps(
                        {"ok": False, "error": "Security log unavailable. Nothing ran."}
                    )
                if server == "web" and original != "sources":
                    self.research_only = True
                with stage("tool_calls"):
                    if action is not None and server in {"computer", "memory"}:
                        result = await session.call_tool(
                            original, arguments, meta={"approved_state": action.state}
                        )
                    else:
                        result = await session.call_tool(original, arguments)
                if server == "web" and self.policy.classify(server, original) != Decision.ALLOW:
                    raise ValueError("Web access changed")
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
                output = {"ok": ok, "result": payload}
                if job:
                    privacy = self.policy.privacy
                    share = not self.policy.local_only(server, original) and (
                        privacy is None or (privacy.share_memory and privacy.share_files)
                    )
                    job.observed(
                        ok, completed_activity(server, original, payload if share else None)
                    )
        except CannotConfirm:
            log("deny", "unverified")
            raise
        except (PromptRequired, ToolLimit):
            raise
        except asyncio.CancelledError:
            log(authorization, "interrupted")
            raise
        except Exception:  # noqa: BLE001 - Tool failures become results the agent can acknowledge.
            output = {
                "ok": False,
                "error": f"MCP server {server} could not complete {original}. Do not claim success.",
            }
        if timing and timing.job and (timing.job.pausing or timing.job.state != "running"):
            log(authorization, "completed" if ok else "failed")
            self.trace.append({**trace, "ok": ok})
            if timing.job.pausing and timing.job.state == "running":
                timing.job.stop("paused")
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
        log(authorization, "completed" if ok else "failed")
        self.trace.append({**trace, "ok": ok})
        privacy = self.policy.privacy
        if (
            ok
            and (privacy is None or (privacy.share_memory and privacy.share_files))
            and not self.policy.local_only(server, original)
        ):
            self.activity.append(completed_activity(server, original, payload))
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
        headers = (
            {"Authorization": f"Bearer {self.spec['token']}"} if self.spec.get("token") else None
        )
        try:
            validate_url(self.spec["url"], bearer=bool(self.spec.get("token")))
            async with (
                streamablehttp_client(
                    self.spec["url"],
                    headers=headers,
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
                await session.initialize()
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
        # Older settings could use "docs" for an external service. Leave its
        # credentials untouched and keep other tools available until renamed.
        self.docs_conflict = settings is not None and any(
            spec["name"] == "docs" for spec in self.external_servers
        )
        if self.docs_conflict:
            self.external_servers = [s for s in self.external_servers if s["name"] != "docs"]
        self.web_conflict = settings is not None and any(
            spec["name"] == "web" for spec in self.external_servers
        )
        if self.web_conflict:
            self.external_servers = [s for s in self.external_servers if s["name"] != "web"]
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

    def docs_session(self):
        return create_connected_server_and_client_session(
            create_docs_server(), read_timeout_seconds=timedelta(seconds=30)
        )

    @asynccontextmanager
    async def open(self, propose=None, *, is_current=None):
        toolbox = Toolbox(self.policy, propose, is_current=is_current)
        toolbox.database = self.database
        if self.docs_conflict:
            toolbox.errors.append("External MCP server docs is disabled. Rename it in settings.")
        if self.web_conflict:
            toolbox.errors.append("External MCP server web is disabled. Rename it in settings.")
        stack = AsyncExitStack()
        try:
            started = perf_counter()
            builtins = {
                "memory": self.memory_session,
                "computer": self.computer_session,
                "docs": self.docs_session,
            }
            if self.policy.settings is not None and not self.policy.settings.computer_enabled:
                del builtins["computer"]
            config = self.policy.web
            if config and config.tools():

                def valid():
                    return (
                        not is_current or is_current()
                    ) and self.policy.settings.research == config

                def web_session():
                    return create_connected_server_and_client_session(
                        create_web_server(config, valid),
                        read_timeout_seconds=timedelta(
                            seconds=2 * config.read_timeout
                            + config.browser_timeout
                            + 2 * config.search_timeout
                            + 5
                        ),
                    )

                builtins["web"] = web_session
            specs = [{"name": name} for name in builtins]
            if not self.policy.privacy or self.policy.privacy.share_files:
                specs.extend(self.external_servers[:8])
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
                web = any(name.startswith("web__") for name in toolbox._tools)
                timing.event(
                    "mcp",
                    f"{len(toolbox._tools)} tools available · web research "
                    + (config.mode if web and config else "unavailable"),
                )
            yield toolbox
        finally:
            # Close connections normally, without passing a caller's provider
            # error through the SDK's task groups (which would wrap/mask it).
            await stack.aclose()
