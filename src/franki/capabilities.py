"""Turn-local capability catalog. Only the supervisor can delegate."""

import json
from dataclasses import asdict, dataclass, replace
from time import perf_counter

from franki.agent import Agent
from franki.confirmation import PromptRequired
from franki.mcp_edits import EDIT
from franki.mcp_tools import MCPTool, Toolbox, tool_alias
from franki.orchestration import Assignment, specialist_result
from franki.policy import BUILTIN_SERVERS
from franki.timing import actor, current
from franki.web_search import OPERATIONS, READ, binding, source_urls

BRIEF_FIELDS = {
    "request": "Concrete operation to perform, including exact names.",
    "target": "Intended path, ID or resource to resolve.",
    "context": "Relevant user details and definitions.",
    "constraints": "Scope, exclusions and what to preserve.",
    "success_criteria": "Observable outcome required by the user.",
    "verification": "How to check that outcome independently.",
}
ASSIGNMENT = {
    "type": "object",
    "properties": {
        key: {"type": "string", "description": description}
        for key, description in BRIEF_FIELDS.items()
    },
    "required": ["request"],
    "additionalProperties": False,
}
EXTERNAL_ASSIGNMENT = {
    **ASSIGNMENT,
    "properties": {
        **ASSIGNMENT["properties"],
        "objective": {
            "type": "string",
            "enum": ["lookup", "edit"],
            "description": "Use lookup for inspection and edit to change an existing resource.",
        },
    },
}
EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}
PROMPTS = {
    "computer": "Perform only requested host operations. Verify changes separately. Never use the shell to access denied integrations or bypass other capabilities.",
}


@dataclass
class Pending:
    name: str
    assignment: Assignment
    agent: Agent
    start: int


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
        self.blocked_assignments = set()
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
                self._add(
                    tool_alias(server, "delegate"),
                    f"Delegate a request to the {server} integration. Describe the desired outcome and constraints.",
                    schema=EXTERNAL_ASSIGNMENT,
                    domain="external:" + server,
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

    def assignment(self, domain, args):
        task = self.box.task
        if task.retry:
            return task.retry
        edits = self.box.edits if domain.startswith("external:") else None
        target = edits.task if edits else None
        operation = "command" if domain == "computer" else args.get("objective", "lookup")
        if edits and (edits.inspect_only or (target.sequential and not edits.details)):
            operation = "lookup"
        elif (
            domain.startswith("external:")
            and "objective" not in args
            and (
                EDIT.match(args["request"].strip())
                or (edits and (edits.requested or edits.details or target.request))
            )
        ):
            operation = "edit"
        defaults = {
            "lookup": ("Read only.", "Return the requested facts.", "Cite the observed values."),
            "edit": (
                "Change only the requested target. Preserve unrelated content.",
                "The target contains the requested change.",
                "Read back the same target and compare it with the requested change.",
            ),
            "command": (
                "Stay within the requested host operation.",
                "The requested host state is observed.",
                "Check the result independently after changes.",
            ),
        }
        constraints, success, verification = defaults[operation]
        return Assignment(
            domain=domain,
            objective=(target.request if target else "") or self.original,
            target=(target.path if target else "") or args.get("target") or "Resolve from request",
            operation=operation,
            request=args["request"],
            context=args.get("context") or (edits.input_details if edits else ""),
            constraints=args.get("constraints") or constraints,
            success_criteria=args.get("success_criteria") or success,
            verification=args.get("verification") or verification,
        )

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
            or "request" not in args
            or args.keys() - BRIEF_FIELDS.keys() - {"objective"}
            or (
                "objective" in args
                and (
                    not self.domains[name].startswith("external:")
                    or args["objective"] not in ("edit", "lookup")
                )
            )
            or any(
                not isinstance(value, str) or len(value) > (4096 if key == "request" else 1024)
                for key, value in args.items()
            )
            or not args["request"].strip()
        ):
            return json.dumps(failure("Invalid capability arguments."))
        domain = self.domains[name]
        task = self.box.task
        if task.retry and domain != task.retry.domain:
            return json.dumps(failure("Retry the original assignment on its original integration."))
        assignment = self.assignment(domain, args)
        # A direct answer can continue the edit without the words "try again".
        # Never turn an inspection or a different integration into that edit.
        if (
            task.question
            and task.assignment
            and task.assignment.domain == domain
            and task.assignment.operation == assignment.operation == "edit"
            and not (self.box.edits and self.box.edits.inspect_only)
        ):
            context = f"{task.assignment.context}\nUser clarification: {self.original}"
            task.retry = assignment = replace(task.assignment, context=context.strip()[-4096:])
        key = (domain, " ".join(assignment.request.casefold().split()))
        if key in self.blocked_assignments:
            self.box.halt = (
                "I stopped because the same assignment was already blocked. No retry ran."
            )
            return json.dumps(failure(self.box.halt))
        edits = self.box.edits
        if (
            edits
            and edits.task.server
            and domain.startswith("external:")
            and domain != "external:" + edits.task.server
        ):
            return json.dumps(
                failure(
                    edits.stop(
                        "The requested integration differs from the task target.",
                        "wrong_integration",
                    )
                )
            )
        task.assignment = assignment
        task.question = ""
        brief = {"assignment": asdict(assignment)}
        if self.original != assignment.objective:
            brief["latest_user_message"] = self.original
        if task.retry:
            brief["previous_failure"] = task.last_problem or "Previous attempt incomplete."
            if not args.get("target") or args["target"] == assignment.target:
                brief["retry_guidance"] = args["request"]
        if timing:
            stage = "retry" if task.retry else "new"
            timing.event("specialist", f"{name} · {assignment.operation} assignment · {stage}")
        prompt = json.dumps(brief, ensure_ascii=False)
        agent = Agent(prompt, [], self.box.usage)
        agent.context_capacity = getattr(self.box, "context_capacity", None)
        if domain.startswith("external:"):
            agent.context_capacity = getattr(self.box, "input_budget", agent.context_capacity)
        result = await self.run(Pending(name, assignment, agent, len(task.evidence)))
        if not result["ok"]:
            self.blocked_assignments.add(key)
        return json.dumps(result)

    def child(self, pending):
        parent = self.box
        child = Toolbox(parent.policy, parent.propose, is_current=parent.is_current)
        child.domain = pending.assignment.domain
        child.assignment = pending.assignment
        child.request = parent.request or self.original
        child.projects = parent.projects
        child.failures = parent.failures
        child.database = parent.database
        child.trace, child.activity = parent.trace, parent.activity
        child.usage = parent.usage
        for name, tool in parent._tools.items():
            server = parent.routes[name][0]
            if child.domain.removeprefix("external:") == server and name not in self.mapped:
                child.routes[name] = parent.routes[name]
                child.schemas[name] = parent.schemas[name]
                child._tools[name] = tool.model_copy(update={"dispatch": child._dispatch})
        child.task = parent.task
        child.edits = parent.edits if child.domain.startswith("external:") else None
        child.readers = parent.readers
        brief = pending.assignment
        child.select_tools(f"{brief.objective} {brief.request} {brief.target}")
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
        if child.halt:
            self.box.halt = child.halt
            return failure(child.halt)
        edits = child.edits
        evidence = self.box.task.evidence[pending.start :]
        blocked = edits.answer if edits and edits.answer and not edits.verified else ""
        result = specialist_result(
            pending.assignment.operation,
            evidence,
            answer,
            blocked=blocked,
            incomplete=bool(
                pending.agent.pending_checks
                or (pending.agent.observations and not pending.agent.observations[-1]["ok"])
            ),
        )
        if pending.agent.pending_checks:
            self.box.halt = "The command ran, but I couldn't verify the result."
        self.box.task.last_problem = result["result"]["blocker"]
        if (
            pending.assignment.operation == "edit"
            and not result["ok"]
            and edits
            and not edits.answer
        ):
            edits.stop(
                "I didn't verify the requested edit. I need a read of the exact target and a matching change.",
                "edit_incomplete",
            )
        return result
