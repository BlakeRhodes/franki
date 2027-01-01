"""Turn-local web and memory tools."""

import json

from franki.mcp_tools import MCPTool, tool_alias
from franki.skills import SkillError
from franki.timing import current
from franki.web_search import OPERATIONS, READ, binding, source_urls

EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}


def failure(message):
    return {"ok": False, "error": message}


class Capabilities:
    def __init__(self, box, flags, original):
        self.box, self.flags = box, flags
        self.core = set()
        self.aliases = {}
        self.hidden = set()
        self.virtual = {}
        self.web = getattr(box.policy.settings, "web_search", {})
        self.bindings = {}
        self.mapped = set()
        self.web_urls = source_urls(original) if self.web.get("enabled") else set()
        self._build()
        box.capabilities = self

    def _add(self, name, description, schema, *, alias=None, core=False):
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
            schema = {
                **EMPTY,
                "properties": {key: {"type": "string", "minLength": 1, "maxLength": 2048}},
                "required": [key],
            }
            self.bindings[operation] = (source, adapter)
            self._add(operation, description, schema, core=True)

    def enable_skill(self, skill):
        self.skill = skill
        self._add(
            "skill_read",
            "Read a listed text file from the selected skill by relative path.",
            {**EMPTY, "properties": {"path": {"type": "string"}}, "required": ["path"]},
            core=True,
        )

    def _build(self):
        self._build_web()
        if self.flags.memory_consolidation:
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
        for name, tool in self.virtual.items():
            if name in self.bindings and (
                self.bindings[name][0] not in raw or self.web != self.box.policy.settings.web_search
            ):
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
        if name == "skill_read":
            settings = self.box.policy.settings
            if not settings.response.share_files:
                return json.dumps(failure("File sharing is off."))
            try:
                text = settings.skills.resource(self.skill, args.get("path"))
            except (SkillError, OSError):
                self.box.skill_event(name, "deny", "blocked")
                return json.dumps(failure("Choose a listed UTF-8 text file up to 64 KiB."))
            if not self.box.skill_event(name, "allow", "completed"):
                return json.dumps(failure("Skill log unavailable."))
            return json.dumps({"ok": True, "text": text}, ensure_ascii=False)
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
        return json.dumps(failure("Unknown capability."))
