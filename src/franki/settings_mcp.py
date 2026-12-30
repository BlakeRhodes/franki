"""In-process settings tools. Only the host supplies the live request and approval."""

import json
import re
from dataclasses import replace

import jsonschema
from mcp.server import Server
from mcp.types import CallToolResult, TextContent, Tool

from franki.embeddings import EmbeddingClient, local
from franki.policy import BLOCKED, BUILTIN_SERVERS, RESTRICTED, external_decision
from franki.settings import SettingsDraft
from franki.web_search import OPERATIONS, binding

INVALID = (KeyError, ValueError, TypeError, AttributeError, jsonschema.ValidationError)
GROUPS = {
    "working_sounds": "Grumbles: enabled, volume (0-100), delay (1-30 seconds), frequency (often, normal, occasionally)",
    "recording": "Voice recording max_seconds (1-600)",
    "conversation": "Chat archive duration (1-100000) and unit (minutes, hours, days)",
    "response": "Reply provider (ollama or openai), model, ollama_url and character_prompt",
    "privacy": "Provider access: share_files, share_commands, share_memory",
    "computer": "Computer shell access: enabled",
    "mcp_servers": "Integrations. Supply server name and changes with url, rename_to or remove=true",
    "permissions": "Supply server and map tool names to allow, confirm or deny",
    "web_search": "Web search enabled, server, search and read tools, limit (1-10)",
    "semantic": "Memory embeddings: enabled, provider, url, model, historical consent",
    "retention": "audio, transcripts, responses and audit in days (0-3650, 0 forever), storage_mib (64-65536)",
    "feature_flags": "Specialist routing, memory consolidation and supervisor tool selection",
}
EVERYDAY = {
    "working_sounds": r"grumbl\w*|working sounds?|volume|cues?",
    "recording": r"record\w*|voice limit",
    "conversation": r"archive\w*|chats?|conversations?|timeout",
}
PRIVACY = ("share_files", "share_commands", "share_memory")
SEMANTIC = ("enabled", "provider", "url", "model", "historical")
GROUP = {"type": "string", "enum": list(GROUPS)}
TEXT = {"type": "string", "minLength": 1}
TARGET = {"group": GROUP, "server": TEXT}


def tool(name, description, properties, *required):
    return Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    )


TOOLS = {
    t.name: t
    for t in [
        tool("list", "List franki configuration groups, fields and approval rules.", {}),
        tool(
            "get",
            "Read franki's live settings, defaults and choices. Optional field or integration server. credentials gives presence only.",
            {"group": {"enum": [*GROUPS, "credentials"]}, "server": TEXT, "field": TEXT},
            "group",
        ),
        tool(
            "options",
            "Discover reply or embedding models, integrations, permissions and compatible web tools.",
            {
                "group": {
                    "type": "string",
                    "enum": ["response", "semantic", "mcp_servers", "permissions", "web_search"],
                },
                "server": TEXT,
                "provider": {"enum": ["openai", "ollama"]},
            },
            "group",
        ),
        tool(
            "update",
            "Change only explicitly requested franki settings. Use get first for field names. "
            "Switch reply providers with provider and model together in changes. Use settings__options "
            "with group=response and the target provider. Ask which model to use if unspecified. "
            "Grumbles use working_sounds.volume, recording uses max_seconds. Supply server for permissions or mcp_servers.",
            {
                **TARGET,
                "changes": {
                    "type": "object",
                    "minProperties": 1,
                    "additionalProperties": {"type": ["boolean", "integer", "string"]},
                },
            },
            "group",
            "changes",
        ),
        tool(
            "reset",
            "Restore requested franki defaults. Omit fields for a whole group. "
            "Supply server to remove one integration or reset its permissions.",
            {
                **TARGET,
                "fields": {"type": "array", "items": TEXT, "minItems": 1, "uniqueItems": True},
            },
            "group",
        ),
    ]
}


def immediate(tool, args, text):
    """Require a direct request in the current user message, never tool output or history."""
    group = args.get("group")
    if not isinstance(group, str) or group not in EVERYDAY or not text:
        return False
    text = text.casefold().strip()
    if re.search(r"\b(?:not|never|don't|don’t|without|if|whether|example|instructions?)\b", text):
        return False
    if tool == "reset" and not re.search(r"\b(reset|restore|default[s]?)\b", text):
        return False
    if (
        group in ("conversation", "recording")
        and tool == "update"
        and not re.search(
            r"\b(limit|timeout|duration|seconds?|minutes?|hours?|days?|longer|shorter)\b", text
        )
    ):
        return False
    if group == "working_sounds" and tool == "update":
        cues = {
            "volume": r"volume|quieter|louder|down|up|soft\w*|percent|%|lower|raise",
            "delay": r"delay|wait|start|seconds?",
            "frequency": r"frequen\w*|often|occasionally|normal|less|more",
            "enabled": r"on|off|disable|enable|mute|unmute|start|stop",
        }
        changes = args.get("changes")
        if not isinstance(changes, dict) or any(
            k not in cues or not re.search(cues[k], text) for k in changes
        ):
            return False
    return bool(
        re.search(r"\b(?:" + EVERYDAY[group] + r")\b", text)
        and re.match(
            r"^(?:(?:hey |okay )?franki[, ]+)?(?:(?:can|could|would|will) you |please |i want you to )*"
            r"(?:set|change|make|adjust|turn|switch|enable|disable|mute|unmute|lower|raise|increase|"
            r"decrease|reduce|reset|restore|give|let|limit|extend|stop|start|keep|archive|grumble)\b",
            text,
        )
    )


def values(settings, group, server=None):
    if group == "credentials":
        return {
            "pairing_key_set": bool(settings.data.get("device_token")),
            "provider_key_set": bool(settings.response.api_key),
            "embedding_key_set": bool(settings.semantic.api_key),
        }
    if group == "recording":
        return {"max_seconds": settings.recording_seconds}
    if group == "computer":
        return {"enabled": settings.computer_enabled}
    if group == "response":
        return {
            k: v
            for k, v in settings.response.public().items()
            if k in ("provider", "model", "ollama_url", "character_prompt", "api_key_set", "ready")
        }
    if group == "privacy":
        return {k: getattr(settings.response, k) for k in PRIVACY}
    if group == "semantic":
        data = settings.semantic.public()
        return {k: data[k] for k in (*SEMANTIC, "api_key_set")}
    if group == "feature_flags":
        return settings.feature_flags.public()
    if group == "mcp_servers":
        return {
            s["name"]: {k: s[k] for k in ("url", "token_set", "header_names")}
            for s in settings.public_mcp_servers()
            if not server or s["name"] == server
        }
    if group == "permissions":
        return {
            s["name"]: {k: external_decision(k, s["permissions"]) for k in s.get("permissions", {})}
            for s in settings.mcp_servers
            if not server or s["name"] == server
        }
    if group in ("working_sounds", "retention", "conversation", "web_search"):
        current = getattr(settings, group)
        return {key: current[key] for key in getattr(SettingsDraft({}), group)}
    raise ValueError("Unknown settings group.")


def catalog(box, server):
    if server in BUILTIN_SERVERS:
        return
    for alias, (name, original, _) in box.routes.items():
        if name == server:
            schema = json.loads(box.schemas[alias])[1]
            yield original, [op for op in OPERATIONS if binding(op, schema)]


async def options(box, group, server=None, provider=None):
    settings = box.policy.settings
    if group == "response":
        from franki.responses import ResponseClient

        config = settings.response
        return {
            "models": await ResponseClient().models(
                replace(config, provider=provider or config.provider)
            )
        }
    if group == "semantic":
        if provider and provider != settings.semantic.provider:
            raise ValueError("Only the saved embedding destination can be queried.")
        return {"models": await EmbeddingClient().models(settings.semantic)}
    if group == "mcp_servers":
        return values(settings, group, server)
    result = {}
    for spec in settings.mcp_servers:
        name = spec["name"]
        if server and server != name:
            continue
        tools = dict(catalog(box, name))
        permissions = spec.get("permissions", {})
        result[name] = {
            "connected": bool(tools),
            "tools": {
                key: {
                    "permission": external_decision(key, permissions),
                    "web_roles": tools.get(key, []),
                    "blocked": key in BLOCKED,
                    "restricted": key in RESTRICTED,
                }
                for key in dict.fromkeys([*tools, *permissions])
                if group == "permissions" or tools.get(key)
            },
        }
    return result


def change_server(settings, name, changes):
    if changes.keys() - {"url", "remove", "rename_to"} or not name:
        raise ValueError("Supply server and url, rename_to or remove.")
    servers = [{"name": s["name"], "url": s["url"]} for s in settings.mcp_servers]
    previous = next((s for s in servers if s["name"] == name), None)
    if "remove" in changes:
        if not previous or len(changes) != 1 or changes["remove"] is not True:
            raise ValueError("To remove a server, specify only remove=true.")
        servers.remove(previous)
    elif previous:
        previous.update(
            name=changes.get("rename_to", name), url=changes.get("url", previous["url"])
        )
    elif set(changes) == {"url"}:
        servers.append({"name": name, "url": changes["url"]})
    else:
        raise ValueError("Adding an integration requires its URL.")
    settings.save_mcp_servers(servers)


def apply(settings, box, name, args):
    """Used both on a detached draft for review and on the live host after authorization."""
    group, server = args["group"], args.get("server")
    if bool(server) != (group in ("permissions", "mcp_servers")):
        raise ValueError("Only integration and permission changes require a server.")
    current = values(settings, group, server)
    if group == "mcp_servers":
        if args.get("fields"):
            raise ValueError("Reset an entire named integration.")
        change_server(settings, server, args.get("changes", {"remove": True}))
        return
    if group == "permissions":
        if server not in current:
            raise ValueError("Unknown server.")
        spec = next(s for s in settings.mcp_servers if s["name"] == server)
        permissions = current[server].copy()
        if name == "reset":
            for key in args.get("fields", list(permissions)):
                permissions.pop(key, None)
        else:
            for key, decision in args["changes"].items():
                if decision != "deny" and key not in dict(catalog(box, server)):
                    raise ValueError("Check the connected server's available tools first.")
                permissions[key] = decision
        settings.save_tool_policy(
            {"server": server, "url": spec["url"], "permissions": permissions}
        )
        return

    defaults = values(SettingsDraft({}), group)
    for key in ("api_key_set", "ready"):
        defaults.pop(key, None)
    fields = args.get("fields", defaults)
    changes = args.get("changes")
    if not changes:
        if set(fields) - defaults.keys():
            raise ValueError("Unknown or protected setting.")
        changes = {k: defaults[k] for k in fields}
    if changes.keys() - defaults.keys():
        raise ValueError("Unknown or protected setting.")
    data = {k: changes.get(k, current[k]) for k in defaults}
    if group == "recording":
        settings.save_recording_limit(data["max_seconds"])
    elif group == "computer":
        settings.save_tool_policy({"computer_enabled": data["enabled"]})
    elif group in ("response", "privacy"):
        settings.save_response({**settings.response.public(), **data})
    elif group == "web_search":
        target = data["server"]
        roles = dict(catalog(box, target)) if data["enabled"] else {}
        url = next((s["url"] for s in settings.mcp_servers if s["name"] == target), "")
        settings.save_web_search({**data, "url": url}, roles, replace_disabled=True)
    elif group == "semantic":
        changed = any(current[k] != data[k] for k in ("url", "provider"))
        if changed or not data["enabled"]:
            data["historical"] = changes.get("historical", False)
        if data["historical"] and (not data["enabled"] or local(data["url"])):
            raise ValueError("Historical consent applies only to enabled remote indexing.")
        settings.save_semantic({**data, "destination": data["url"].rstrip("/")})
    else:
        {
            "working_sounds": settings.save_working_sounds,
            "conversation": settings.save_conversation,
            "retention": settings.save_retention,
            "feature_flags": settings.save_feature_flags,
        }[group](data)


def preview(box, name, args):
    jsonschema.validate(args, TOOLS[name].inputSchema)
    settings = box.policy.settings
    draft = SettingsDraft(settings.data)
    group = args["group"]
    apply(draft, box, name, args)
    old, new = values(settings, group), values(draft, group)
    if group == "permissions":
        old, new = old[args["server"]], new[args["server"]]
    changes = [k for k in dict.fromkeys([*old, *new]) if old.get(k) != new.get(k)]
    before = {k: old.get(k) for k in changes}
    after = {k: new.get(k) for k in changes}
    notice = ""
    if group == "retention" and any(
        k != "storage_mib" and new[k] and (not old[k] or new[k] < old[k]) for k in changes
    ):
        notice = "Cleanup can permanently delete older data."
    elif group == "semantic" and changes:
        if new["enabled"]:
            notice = f"Send eligible {'past and future' if draft.semantic.cutoff == 0 else 'new'} memory to {new['url']} for indexing."
        if old["api_key_set"] and not new["api_key_set"]:
            notice += " The saved embedding key will be cleared."
    elif group == "mcp_servers" and changes:
        if any(k in old for k in changes):
            notice = "Removed or replaced endpoints lose their credentials and permissions."
        if settings.web_search != draft.web_search:
            notice += " Web search will reset."
    elif group == "response" and {"provider", "ollama_url", "model"} & after.keys():
        notice = (
            "Future requests go to "
            + (new["ollama_url"] if new["provider"] == "ollama" else "OpenAI")
            + "."
        )
        if not new["ready"]:
            notice += " The provider needs configuration before it can reply."
    elif group == "privacy" and any(after.values()):
        notice = "The reply provider can receive additional private data."
    elif group == "computer" and after.get("enabled"):
        notice = "Shell commands will have your Linux account's access."
    elif group == "permissions" and changes:
        notice = "Allowed tools can run without further approval. Unset permissions deny access."
    elif group == "web_search" and changes and new["enabled"]:
        notice = f"Search queries may go to {new['server']}."
    return {
        "group": group,
        "server": args.get("server"),
        "before": before,
        "after": after,
        "notice": notice.strip(),
        "revision": settings.revision,
    }


def summary(state):
    target = state["group"].replace("_", " ")
    if state["server"]:
        target += " for " + state["server"]
    if not state["after"]:
        return f"Keep {target} unchanged"

    def display(value):
        if isinstance(value, bool):
            return "on" if value else "off"
        return json.dumps(value, ensure_ascii=False)

    diff = ", ".join(
        f"{k} from {display(state['before'][k])} to {display(v)}" for k, v in state["after"].items()
    )
    return f"{state['notice']} Change {target}: {diff}".strip()


def execute(box, name, args, approved):
    state = preview(box, name, args)
    settings = box.policy.settings
    group = state["group"]
    if (
        not box.is_current
        or not box.is_current()
        or (approved != state and not immediate(name, args, box.request))
    ):
        raise ValueError("The request or settings changed. Ask again.")
    if state["after"]:
        apply(settings, box, name, args)
        settings.mcp_revisions[group] = settings.revision
        saved = values(settings, group)
        if group == "permissions":
            saved = saved[args["server"]]
        if any(saved.get(k) != v for k, v in state["after"].items()):
            raise RuntimeError("Could not verify settings.")
    state.pop("revision")
    state["effective"] = {
        "recording": "next recording",
        "working_sounds": "now",
        "conversation": "now",
        "retention": "next cleanup",
        "semantic": "now",
    }.get(group, "next request")
    return state


def create_server(box):
    server = Server("franki settings")

    @server.list_tools()
    async def list_tools():
        return list(TOOLS.values())

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            jsonschema.validate(arguments, TOOLS[name].inputSchema)
            if name == "list":
                return {
                    k: {
                        "description": v,
                        "approval": "explicit request" if k in EVERYDAY else "confirm",
                    }
                    for k, v in GROUPS.items()
                }
            if name == "get":
                group = arguments["group"]
                current = values(box.policy.settings, group, arguments.get("server"))
                defaults = values(SettingsDraft({}), group)
                if field := arguments.get("field"):
                    if field not in current:
                        raise ValueError("Unknown field.")
                    current, defaults = {field: current[field]}, {field: defaults.get(field)}
                return {
                    "current": current,
                    "defaults": defaults,
                    "description": GROUPS.get(group, "Credential presence only"),
                }
            if name == "options":
                return await options(box, **arguments)
            if name in ("update", "reset"):
                return execute(
                    box,
                    name,
                    arguments,
                    getattr(server.request_context.meta, "approved_state", None),
                )
            raise ValueError("Unknown tool.")
        except Exception:  # noqa: BLE001 - Never include provider responses in tool errors.
            # SDK and provider errors can contain untrusted arguments or credentials.
            return CallToolResult(
                isError=True,
                content=[
                    TextContent(
                        type="text",
                        text="Could not verify this settings operation. Check the current settings and available options.",
                    )
                ],
            )

    return server
