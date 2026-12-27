"""Turn-local capability catalog. Only the supervisor can delegate."""

import json
from dataclasses import dataclass
from time import perf_counter

from franki.agent import Agent
from franki.confirmation import PromptRequired
from franki.mcp_tools import MCPTool, Toolbox, tool_alias
from franki.policy import BUILTIN_SERVERS
from franki.timing import actor, current
from franki.web_search import OPERATIONS, READ, binding, source_urls

ASSIGNMENT = {
    "type": "object",
    "properties": {"request": {"type": "string", "minLength": 1}},
    "required": ["request"],
    "additionalProperties": False,
}
EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}
PROMPTS = {
    "obsidian": "Use the vault tools to complete the assignment. Find exact paths before reading. Prefer filename search for known titles, simple search for words and smart search for concepts. Inspect headings with get_note_outline. Preserve frontmatter, links and unrelated text. Verify edits by reading back. Return exact paths and relevant findings. Never infer a missing filename or path. Use only the requested fields.",
    "computer": "Perform only requested host operations. Verify changes separately. Never use the shell to access denied integrations or bypass other capabilities.",
}


@dataclass
class Pending:
    name: str
    domain: str
    agent: Agent


def failure(message):
    return {"ok": False, "error": message}


class Capabilities:
    def __init__(self, box, flags, client, config, original):
        self.box, self.flags = box, flags
        self.client, self.config, self.original = client, config, original
        self.core = set()
        self.aliases = {}
        self.domains = {}
        self.hidden = set()
        self.virtual = {}
        self.web = getattr(box.policy.settings, "web_search", {})
        self.bindings = {}
        self.mapped = set()
        self.web_urls = source_urls(original) if self.web.get("enabled") else set()
        self._build()
        box.capabilities = self

    def _add(self, name, description, schema=ASSIGNMENT, *, domain=None, alias=None, core=False):
        if name in self.box.routes and self.box.routes[name][0] not in self.hidden:
            self.box.errors.append(f"Name collision. {name} is unavailable.")
            self.box._tools.pop(name, None)
            return
        self.virtual[name] = MCPTool(
            name=name,
            description=description,
            args_schema=schema,
            dispatch=self.dispatch,
            handle_tool_error=True,
        )
        if domain:
            self.domains[name] = domain
        if alias:
            self.aliases[name] = alias
        if core:
            self.core.add(name)

    def _alias(self, name, source, core=False):
        if tool := self.box._tools.get(source):
            self._add(
                name,
                tool.description.replace("search_memory", "memory__recall"),
                tool.args_schema,
                alias=source,
                core=core,
            )

    def _build_web(self):
        if not self.web.get("server"):
            return
        for operation, (key, description) in OPERATIONS.items():
            name = self.web[operation.removeprefix("web_")]
            if not name:
                continue
            source = tool_alias(self.web["server"], name)
            self.mapped.add(source)
            if not self.web["enabled"]:
                continue
            tool = self.box._tools.get(source)
            adapter = binding(operation, tool.args_schema) if tool else None
            if not adapter:
                self.box.errors.append(
                    f"{operation} is unavailable. Check the MCP connection, tool mapping and permissions."
                )
                continue
            if self.box.policy.classify(self.web["server"], name) == "confirm":
                description += " Requires separate spoken confirmation."
            schema = {
                **EMPTY,
                "properties": {key: {"type": "string", "minLength": 1, "maxLength": 2048}},
                "required": [key],
            }
            self.bindings[operation] = (source, adapter)
            self._add(operation, description, schema, core=True)

    def _build(self):
        self._build_web()
        flags = self.flags
        if flags.mcp_subagents:
            servers = {server for server, _, _ in self.box.routes.values()}
            for server in sorted(servers - BUILTIN_SERVERS):
                self.hidden.add(server)
                obsidian = server == "obsidian"
                self._add(
                    tool_alias(server, "delegate"),
                    "Find, read, summarize, organize or edit Obsidian notes, projects, links, tags and canvases. Describe the desired outcome."
                    if obsidian
                    else f"Delegate a request to the {server} integration. Describe the desired outcome and constraints.",
                    domain=server if obsidian else "external:" + server,
                    core=True,
                )
        if flags.computer_specialist:
            self.hidden.add("computer")
            self._add(
                "computer__delegate",
                "Perform host system, folder, script or terminal operations. Never delegate denied actions here.",
                domain="computer",
            )
        if flags.memory_consolidation:
            self.hidden.add("memory")
            self._alias("memory__remember", "memory__remember_memory", True)
            self._alias("memory__forget", "memory__forget_memory")
            if search := self.box._tools.get("memory__search_memory"):
                fields = dict(search.args_schema["properties"])
                fields.update(self.box._tools["memory__read_memory"].args_schema["properties"])
                self._add(
                    "memory__recall",
                    "Search saved facts and conversations by query (empty for recent) or read a matching memory_id with optional context.",
                    {**EMPTY, "properties": fields},
                    core=True,
                )

    def catalog(self, allowed):
        raw = allowed
        allowed = {n: t for n, t in allowed.items() if n not in self.mapped}
        visible = {n: t for n, t in allowed.items() if self.box.routes[n][0] not in self.hidden}
        servers = {self.box.routes[n][0] for n in allowed}
        for name, tool in self.virtual.items():
            if name in self.bindings and (
                self.bindings[name][0] not in raw or self.web != self.box.policy.settings.web_search
            ):
                continue
            domain = self.domains.get(name)
            if domain and domain.removeprefix("external:") not in servers:
                continue
            if name in self.aliases and self.aliases[name] not in allowed:
                continue
            if name == "memory__recall" and "memory__search_memory" not in allowed:
                continue
            visible[name] = tool
        return visible

    async def dispatch(self, name, args):
        if (self.box.is_current and not self.box.is_current()) or name not in self.box._eligible():
            return json.dumps(failure("Request or permission changed."))
        if timing := current.get():
            timing.event("capability", name)
        if name in self.bindings:
            source, adapter = self.bindings[name]
            try:
                mapped = adapter.arguments(args, self.web["limit"])
            except ValueError as error:
                return json.dumps(failure(str(error)))
            if name == READ and args["url"].strip() not in self.web_urls:
                return json.dumps(
                    failure(
                        "That URL was not in the request or search results. Use web_search to find "
                        "the page, then copy the exact URL. Never guess a link."
                    )
                )
            return await self.box._dispatch(source, mapped)
        if name in self.aliases:
            return await self.box._dispatch(self.aliases[name], args)
        if name == "memory__recall":
            read = "memory_id" in args
            if read == ("query" in args):
                return json.dumps(failure("Provide query or memory_id."))
            return await self.box._dispatch(
                "memory__read_memory" if read else "memory__search_memory", args
            )
        if (
            name not in self.domains
            or set(args) != {"request"}
            or not isinstance(args["request"], str)
            or not args["request"].strip()
        ):
            return json.dumps(failure("Invalid capability arguments."))
        domain = self.domains[name]
        prompt = json.dumps(
            {"original_request": self.original, "assignment": args["request"]}, ensure_ascii=False
        )
        agent = Agent(prompt, [], self.box.usage)
        agent.context_capacity = getattr(self.box, "context_capacity", None)
        return json.dumps(await self.run(Pending(name, domain, agent)))

    def child(self, pending):
        parent = self.box
        child = Toolbox(parent.policy, parent.propose, is_current=parent.is_current)
        child.domain = pending.domain
        child.database = parent.database
        child.trace, child.activity = parent.trace, parent.activity
        child.usage = parent.usage
        for name, tool in parent._tools.items():
            server = parent.routes[name][0]
            if child.domain.removeprefix("external:") == server and name not in self.mapped:
                child.routes[name] = parent.routes[name]
                child.schemas[name] = parent.schemas[name]
                child._tools[name] = tool.model_copy(update={"dispatch": child._dispatch})
        child.select_tools(pending.agent.text)
        if child.domain == "obsidian":
            child.selection.loaded.update(
                {
                    "obsidian__search_files_by_name",
                    "obsidian__get_note_outline",
                    "obsidian__get_vault_file_partial",
                }
            )
            child.refresh_tools()
        child.context_capacity = getattr(parent, "context_capacity", None)
        return child

    async def resume(self, pending, approved):
        return await self.run(pending, approved)

    async def run(self, pending, approved=None):
        child = self.child(pending)
        timing = current.get()
        start = perf_counter()
        token = actor.set(pending.name.replace("__", ".", 1) + " specialist")
        if timing:
            timing.event("specialist", pending.name + " started")
        try:
            if not child.tools and approved is None:
                return failure("No permitted operations are available.")
            answer = await self.client.generate(
                pending.agent.text,
                self.config,
                toolbox=child,
                continuation=pending.agent,
                approved=approved,
            )
        except PromptRequired:
            self.box.pending_specialist = pending
            raise
        finally:
            actor.reset(token)
            if timing:
                timing.event(
                    "specialist", f"{pending.name} returned in {perf_counter() - start:.2f}s"
                )
        if not any(o["ok"] and o["tool"] != "tool_search" for o in pending.agent.observations):
            return failure("No successful specialist operation. " + answer)
        limitations = []
        if pending.agent.pending_checks:
            limitations.append("Output verification incomplete.")
        if pending.agent.observations[-1]["ok"] is False:
            limitations.append("Last operation failed. Verify any partial changes before retrying.")
        return {
            "ok": True,
            "result": {
                "status": "partial" if limitations else "completed",
                "summary": answer,
                "limitations": limitations,
            },
        }
