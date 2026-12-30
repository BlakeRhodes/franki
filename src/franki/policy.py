"""Authorization for model-initiated actions. No approval comes from model arguments."""

from enum import StrEnum

from franki.routine import computer_plan


class Decision(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


BUILTIN_SERVERS = frozenset({"memory", "computer", "docs", "utilities", "settings"})
UTILITY_TOOLS = frozenset(
    {"calculate", "convert_units", "date_time", "statistics", "count_compare"}
)

# Apply these limits to every external server, regardless of its name.
BLOCKED = frozenset({"activate_tool", "activate_tools"})
RESTRICTED = frozenset(
    {"fetch", "run_command", "write_file", "move_file", "trash_file", "forget_memory"}
)


def external_decision(tool, permissions):
    if tool in BLOCKED or not isinstance(permissions, dict):
        return Decision.DENY
    value = permissions.get(tool)
    if value == "allow" and tool not in RESTRICTED:
        return Decision.ALLOW
    if value in ("allow", "confirm"):
        return Decision.CONFIRM
    return Decision.DENY


class ToolPolicy:
    def __init__(self, servers=(), settings=None):
        self.settings = settings
        self.privacy = settings.response if settings else None
        self.servers = {spec["name"]: spec for spec in servers}
        if BUILTIN_SERVERS & self.servers.keys() or len(self.servers) != len(servers):
            raise ValueError("Duplicate or reserved server name.")

    def privacy_changed(self):
        if self.privacy is None:
            return False
        current = self.settings.response
        return (self.privacy.sharing_mask, self.privacy.share_memory) != (
            current.sharing_mask,
            current.share_memory,
        )

    def classify(self, server, tool):
        if self.privacy_changed():
            return Decision.DENY
        if self.privacy is not None:
            if server == "memory" and not self.privacy.share_memory and tool != "remember_memory":
                return Decision.DENY
            if server not in BUILTIN_SERVERS and not self.privacy.share_files:
                return Decision.DENY
        if server == "settings":
            if self.settings is None:
                return Decision.DENY
            if tool in {"update", "reset"}:
                return Decision.CONFIRM
            return Decision.ALLOW if tool in {"list", "get", "options"} else Decision.DENY
        if server == "utilities":
            return Decision.ALLOW if tool in UTILITY_TOOLS else Decision.DENY
        if server == "docs":
            return Decision.ALLOW if tool == "lookup" else Decision.DENY
        if server == "memory":
            if tool == "forget_memory":
                return Decision.CONFIRM
            if tool in {"search_memory", "read_memory", "remember_memory"}:
                return Decision.ALLOW
            return Decision.DENY
        if server == "computer":
            if tool != "run_command" or (
                self.settings is not None and not self.settings.computer_enabled
            ):
                return Decision.DENY
            return Decision.ALLOW

        spec = self.servers.get(server)
        if spec is None:
            return Decision.DENY
        if self.settings is not None:
            # Recheck live settings so an open turn cannot retain a revoked grant.
            current = next((s for s in self.settings.mcp_servers if s["name"] == server), None)
            if (
                not current
                or current["url"] != spec["url"]
                or current.get("token") != spec.get("token")
                or current.get("oauth") != spec.get("oauth")
                or current.get("headers", {}) != spec.get("headers", {})
            ):
                return Decision.DENY
            spec = current
        return external_decision(tool, spec.get("permissions"))

    def computer_plan(self, arguments, request):
        strict = self.settings is not None and self.settings.strict_computer_approvals
        return computer_plan(arguments, request, strict)

    def authorize(self, server, tool, arguments, *, request=""):
        decision = self.classify(server, tool)
        if server == "settings" and decision is Decision.CONFIRM:
            from franki.settings_mcp import immediate

            if immediate(tool, arguments, request):
                return Decision.ALLOW
        if decision is Decision.DENY or server != "computer":
            return decision
        if arguments.keys() - {
            "command",
            "working_directory",
            "timeout",
            "destructive",
            "write_paths",
            "verification",
        }:
            return Decision.DENY
        try:
            plan = self.computer_plan(arguments, request)
        except (ValueError, TypeError, OSError, RuntimeError):
            return Decision.DENY
        arguments["working_directory"] = str(plan.folder)
        return Decision.CONFIRM if plan.destructive else Decision.ALLOW

    def local_only(self, server, tool):
        return (
            server == "computer"
            and self.privacy is not None
            and not (self.privacy.share_files and self.privacy.share_commands)
        )
