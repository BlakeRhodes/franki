"""Authorization for model-initiated actions. No approval comes from model arguments."""

from enum import StrEnum

from franki.routine import computer_plan
from franki.skill_security import required


class Decision(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


BUILTIN_SERVERS = frozenset({"memory", "computer", "docs", "utilities", "settings"})
UTILITY_TOOLS = frozenset(
    {"calculate", "convert_units", "date_time", "statistics", "count_compare"}
)


def external_decision(tool, permissions):
    value = permissions.get(tool) if isinstance(permissions, dict) else None
    if value in ("allow", "confirm"):
        return Decision(value)
    return Decision.DENY


class ToolPolicy:
    def __init__(self, servers=(), settings=None):
        self.settings = settings
        self.skill = None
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

    def skill_allows(self, server, tool):
        if not self.skill:
            return True
        grant = required(server, tool, self.servers)
        return (
            grant == "built-in" or grant in self.skill["grants"]
        ) and self.settings.skills.current(self.skill)

    def classify(self, server, tool):
        if not self.skill_allows(server, tool):
            return Decision.DENY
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
        if (
            self.skill
            and decision != Decision.DENY
            and not self.settings.skills.verified(self.skill)
        ):
            return Decision.DENY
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
            if self.skill:
                # Even a routine shell command runs as the host account.
                arguments["destructive"] = True
                request = ""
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
