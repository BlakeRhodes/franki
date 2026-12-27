"""Discover and call namespaced MCP tools without coupling the agent to a tool backend."""

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from copy import deepcopy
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
from franki.drafts import DRAFT_TOOLS, Workspace
from franki.files import create_server as create_files_server
from franki.memory_mcp import create_server
from franki.policy import Decision, ToolPolicy
from franki.research_graph import COLLECT, MANAGED, ResearchGraph, Stage
from franki.resources import Usage
from franki.shell import MAX_TIMEOUT
from franki.timing import CallTrace, actor, current, stage
from franki.tool_selection import DRAFT, PAPERS, SEARCH, WEB, ToolSelection
from franki.web_mcp import create_server as create_web_server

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
    """A turn-local LangChain tool. Franki remains the only authority for dispatch."""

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
    if server == "files" and isinstance(result, dict) and result.get("filename"):
        entry["filename"] = result["filename"]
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
        self.research_only = False
        self.domain = None
        self.evidence_reader = None
        self.capabilities = None
        self.selection = None
        self._visible = None
        self._provider_calls: set[str] = set()
        self.propose = propose
        self.is_current = is_current
        self.foreground_idle = None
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
                metadata={"mcp": {"server": name}},
                description=description,
                args_schema=tool.inputSchema,
                dispatch=self._dispatch,
                handle_tool_error=True,
            )
        self.schemas.update(schemas)
        self._tools.update(tools)
        self.routes.update(routes)

    def _permitted_during_research(self, server, tool):
        return (
            not self.research_only
            or server in {"web", "docs"}
            or (
                server == "files"
                and (
                    tool in DRAFT_TOOLS
                    or (tool == "read" and bool(self.workspace.data.get("source")))
                )
            )
        )

    def _eligible(self):
        allowed = {}
        for name, tool in self._tools.items():
            server, original, _ = self.routes[name]
            if not self._permitted_during_research(server, original):
                continue
            decision = self.policy.classify(server, original)
            if decision == Decision.ALLOW or (decision == Decision.CONFIRM and self.propose):
                allowed[name] = tool
        if "files__publish" in allowed:
            status = self.workspace.status()
            if (
                not status
                or status["missing"]
                or status["missing_citations"]
                or not status["review_complete"]
                or status["publication"]
            ):
                del allowed["files__publish"]
        if not getattr(getattr(self, "workspace", None), "graph", None):
            for name in MANAGED:
                allowed.pop(name, None)
        if self.evidence_reader and self.workspace.evidence:
            allowed[self.evidence_reader.name] = self.evidence_reader
        if self.capabilities:
            return self.capabilities.catalog(allowed)
        return allowed

    def select_tools(self, query):
        if (
            not self.domain
            and not self.capabilities
            and "web__research" in self._tools
            and not self.workspace.graph
        ):
            self.workspace.graph = ResearchGraph.for_request(query, self.policy.web)
        eligible = self._eligible()
        self.selection = ToolSelection(eligible, query)
        if self.capabilities:
            self.selection.loaded.update(self.capabilities.core)
        elif self.domain:
            if self.domain in {"documents", "computer", "web"}:
                self.selection.loaded.update(self._tools)
            elif eligible:
                self.selection.search(eligible, query)
        self.refresh_tools()

    def refresh_tools(self):
        loaded = self.selection.loaded
        workspace = getattr(self, "workspace", None)
        if workspace and workspace.graph:
            self._visible = workspace.graph.actions(workspace.status()).intersection(
                self._eligible()
            )
            return
        if self.domain == "documents":
            allowed = self._eligible()
            status = workspace.status()
            if not status:
                actions = {"files__start_draft", "files__list", "files__read"}
            elif status["publication"]:
                actions = set()
            elif status["missing"]:
                actions = {"files__write_section"}
            elif not status["review_complete"]:
                actions = {"files__read_draft"}
            else:
                actions = {"files__write_section", "files__publish", "files__read_draft"}
            if actions:
                actions.add("evidence__read")
            self._visible = actions.intersection(allowed)
            return
        if self.capabilities and self.capabilities.flags.supervisor_tool_selection:
            self._visible = set(self._eligible())
            return
        if (
            workspace
            and (not self.capabilities or not self.capabilities.flags.document_workflow)
            and (status := workspace.status())
        ):
            # A completed or edited document must be read back in full. Keep
            # selection.loaded intact so research and revision resume afterwards.
            if not status["missing"] and not status["review_complete"]:
                self._visible = {"files__read_draft"}.intersection(self._eligible())
                return
            loaded.update(DRAFT | PAPERS)
            if workspace.data.get("source"):
                loaded.add("files__read")
        if workspace and workspace.data.get("papers"):
            loaded.update(PAPERS)
        if self.research_only:
            loaded.update(WEB)
        self.selection.expand()
        allowed = self._eligible()
        # Offer the entry point even for unexpected long answers. The remaining
        # writing tools load together for reports or once a document is started.
        self._visible = (loaded | {"files__start_draft"}).intersection(allowed)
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
        graph = getattr(getattr(self, "workspace", None), "graph", None)
        for tool in tools:
            if tool["name"] == "files__write_section":
                schema = tool["parameters"]
                fields = dict(schema["properties"])
                if graph:
                    draft = self.workspace.status()
                    if draft:
                        fields["heading"] = {
                            **fields["heading"],
                            "enum": draft["missing"][:1] or draft["outline"],
                        }
                    ids = sorted({f["id"] for f in graph.writing_evidence(draft)})
                    fields["evidence_ids"] = {
                        **fields["evidence_ids"],
                        **({"items": {"type": "integer", "enum": ids}} if ids else {"maxItems": 0}),
                    }
                    tool["description"] = (
                        "Write or replace a section. Supply evidence_ids of selected findings supporting the section. Links are added automatically. Use [] for sections without source claims."
                    )
                else:
                    fields.pop("evidence_ids")
                tool["parameters"] = {**schema, "properties": fields, "required": list(fields)}
            if graph and tool["name"] == "web__analyze":
                # Provider hints only. The graph checks IDs again at execution.
                schema = deepcopy(tool["parameters"])
                findings = schema["properties"]["findings"]
                if graph.active_ids:
                    findings["items"]["properties"]["id"]["enum"] = sorted(graph.active_ids)
                else:
                    findings["maxItems"] = 0
                tool["parameters"] = schema
            if graph and tool["name"] == "web__search":
                tool["parameters"] = {**tool["parameters"], "required": ["query", "source"]}
                tool["description"] = (
                    "Follow up on a specific question using a named source. Never repeat a rate-limited lookup."
                )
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
        # delegation and evidence reads can finish without entering dispatch.
        if name in self.routes:
            return await self._invoke(name, arguments, call_id)
        known = (
            name == SEARCH["name"]
            or (self.capabilities and name in self.capabilities.virtual)
            or (self.evidence_reader and name == self.evidence_reader.name)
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

    async def _invoke(self, name, arguments, call_id):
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
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        if self._visible and name == SEARCH["name"] and name in self._visible:
            result = self._search(arguments)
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
                if name in self.routes and (timing := current.get()):
                    timing.event("tools", f"#{self.calls} {name} · unavailable", "WARN", call=True)
                return ToolMessage(
                    content=json.dumps({"ok": False, "error": "Unavailable capability."}),
                    name=name,
                    tool_call_id=call_id,
                    status="error",
                )
            if self.domain == "documents" and name == "files__write_section":
                # The assembler supplies both levels. Preserve any real subheadings.
                content = arguments.get("content")
                if isinstance(content, str):
                    while match := re.match(r"^\s*#{1,2}\s+([^\n]+)\n", content):
                        if match[1].strip() not in (
                            self.workspace.data.get("title"),
                            arguments.get("heading"),
                        ):
                            break
                        content = content[match.end() :]
                    arguments = {**arguments, "content": content}
            if (
                self.domain == "documents"
                and name == "files__start_draft"
                and bool(arguments.get("source")) != self.revision
            ):
                if timing := current.get():
                    timing.event(
                        "tools",
                        f"#{self.calls} files.start_draft · invalid source",
                        "WARN",
                        call=True,
                    )
                return ToolMessage(
                    content=json.dumps(
                        {"ok": False, "error": "Provide a read source only for a revision."}
                    ),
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
            graph = getattr(getattr(self, "workspace", None), "graph", None)
            # A single response may read several sources or revise several
            # sections. Finish that batch before switching to analysis or review.
            if graph:
                draft = self.workspace.status()
                phase = graph.stage(draft)
                same_batch = name in (self._visible or set()) and (
                    (phase == Stage.ANALYZE and name in COLLECT)
                    or (phase == Stage.REVIEW and name == "files__write_section")
                )
                blocked = not same_batch and name not in graph.actions(draft)
            else:
                blocked = name in MANAGED
            if blocked:
                log("deny", "blocked")
                return json.dumps(
                    {
                        "ok": False,
                        "error": "Unavailable at this research stage. Use the current workflow tools.",
                    }
                )
            if (
                graph
                and name == "web__download_paper"
                and isinstance(arguments, dict)
                and arguments.get("standalone")
            ):
                log("deny", "blocked")
                return json.dumps(
                    {"ok": False, "error": "Keep report papers private. Omit standalone."}
                )
            if not isinstance(arguments, dict):
                raise TypeError("Tool arguments must be an object")
            arguments = dict(arguments)
            # A later capture or a disconnect can supersede the request while
            # the model is choosing tools. Do not start new work for a stale turn.
            decision = (
                Decision.DENY
                if (self.is_current is not None and not self.is_current())
                or not self._permitted_during_research(server, original)
                or (
                    self.research_only
                    and server == "files"
                    and original == "read"
                    and self.workspace.data["source"] != arguments.get("filename")
                )
                else self.policy.authorize(server, original, arguments)
            )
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
            guard = turn.dispatch(server, original, arguments) if turn else nullcontext()
            async with guard:
                # An earlier command could have changed the target while we waited for its lock.
                if turn and (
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
                if server == "web" and original not in {"sources", "list_papers"}:
                    self.research_only = True
                    if original in {"research", "search", "read", "browse", "download_paper"}:
                        self.workspace.restricted = True
                with stage("tool_calls", ("tools", label)):
                    if action is not None and server in {"computer", "memory"}:
                        result = await session.call_tool(
                            original, arguments, meta={"approved_state": action.state}
                        )
                    else:
                        result = await session.call_tool(original, arguments)
                if server == "files" and self.policy.classify(server, original) == Decision.DENY:
                    raise ValueError("File access changed")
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
                if ok and server == "files" and original == "publish":
                    self.workspace.save(saved=payload["filename"])
                if (
                    graph
                    and server == "web"
                    and original
                    in {"read", "browse", "read_paper", "search_papers", "download_paper"}
                    and (not ok or original != "download_paper")
                ):
                    graph.attempted = True
                if ok and graph and server == "web":
                    graph.capture(original, payload)
                output = {"ok": ok, "result": payload}
        except CannotConfirm:
            log("deny", "unverified")
            raise
        except PromptRequired:
            raise
        except asyncio.CancelledError:
            log(authorization, "interrupted")
            raise
        except Exception:  # noqa: BLE001 - Tool failures become results the agent can acknowledge.
            output = {
                "ok": False,
                "error": f"MCP server {server} could not complete {original}. Do not claim success.",
            }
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
        if (
            ok
            and self.domain
            and (
                (server == "web" and original in {"read", "browse", "search_papers", "read_paper"})
                or (
                    server == "obsidian"
                    and original
                    in {
                        "get_vault_file",
                        "get_vault_file_partial",
                        "get_vault_files",
                        "get_note_outline",
                    }
                )
            )
        ):
            key = str(len(self.workspace.evidence) + 1)
            self.workspace.evidence[key] = (server, original, encoded)
        if ok and server == "web" and original in {"read", "browse"} and payload.get("text"):
            url = payload["url"].split("#")[0]
            self.workspace.pages[url] = {"url": url, "title": payload["title"]}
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
        # Leave credentials for legacy servers untouched until the user renames them.
        self.conflicts = sorted(
            {s["name"] for s in self.external_servers if settings is not None}
            & {"docs", "web", "files"}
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

    def files_session(self, workspace):
        directory = self.policy.settings.directory if self.policy.settings else self.database.parent
        return create_connected_server_and_client_session(
            create_files_server(directory, workspace), read_timeout_seconds=timedelta(seconds=30)
        )

    def docs_session(self):
        return create_connected_server_and_client_session(
            create_docs_server(), read_timeout_seconds=timedelta(seconds=30)
        )

    @asynccontextmanager
    async def open(self, propose=None, *, is_current=None, background=False):
        toolbox = Toolbox(self.policy, propose, is_current=is_current)
        toolbox.database = self.database
        directory = self.policy.settings.directory if self.policy.settings else self.database.parent
        timing = current.get()
        turn = timing.turn if timing else None
        workspace = (turn and turn.workspace) or Workspace(
            directory, share=not self.policy.privacy or self.policy.privacy.share_files
        )
        toolbox.workspace = workspace
        toolbox.research_only = workspace.restricted
        if turn:
            turn.workspace = workspace
        for name in self.conflicts:
            toolbox.errors.append(f"External MCP server {name} is disabled. Rename it in settings.")
        stack = AsyncExitStack()
        try:
            started = perf_counter()
            builtins = {
                "memory": self.memory_session,
                "computer": self.computer_session,
                "docs": self.docs_session,
                "files": lambda: self.files_session(workspace),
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
                        create_web_server(config, valid, workspace),
                        read_timeout_seconds=timedelta(
                            seconds=2 * config.read_timeout
                            + config.browser_timeout
                            + 2 * config.search_timeout
                            + 40
                        ),
                    )

                builtins["web"] = web_session
            if background:
                builtins = {k: v for k, v in builtins.items() if k in {"web", "files"}}
            specs = [{"name": name} for name in builtins]
            if not background and (not self.policy.privacy or self.policy.privacy.share_files):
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
            try:
                await stack.aclose()
            finally:
                if not turn:
                    workspace.close()
