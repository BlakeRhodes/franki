"""Authorization for model-initiated actions. No approval comes from model arguments."""

from enum import StrEnum
from pathlib import Path

from franki.host_worker import REMOVES_PATH, TOOLS, Workspace, needs_approval, validate_command


class Decision(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


BUILTIN_SERVERS = frozenset({"memory", "computer", "docs"})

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
    def __init__(self, data_dir, servers=(), settings=None):
        self.data_dir = Path(data_dir).resolve()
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
        if server == "docs":
            return Decision.ALLOW if tool == "lookup" else Decision.DENY
        if server == "memory":
            if tool == "forget_memory":
                return Decision.CONFIRM
            if tool in {"search_memory", "read_memory", "remember_memory"}:
                return Decision.ALLOW
            return Decision.DENY
        if server == "computer":
            if tool not in TOOLS or (
                self.settings is not None and not self.settings.computer_enabled
            ):
                return Decision.DENY
            return Decision.CONFIRM if tool in REMOVES_PATH else Decision.ALLOW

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
            ):
                return Decision.DENY
            spec = current
        return external_decision(tool, spec.get("permissions"))

    def authorize(self, server, tool, arguments):
        decision = self.classify(server, tool)
        if (
            decision == Decision.DENY
            or server != "computer"
            or tool in {"get_system_info", "get_system_status"}
        ):
            return decision
        try:
            workspace = Workspace(data_dir=self.data_dir)
            if tool in {"list_directory", "search_files", "run_command"}:
                if tool == "run_command":
                    if arguments.keys() - {"command", "working_directory", "timeout"}:
                        return Decision.DENY
                    validate_command(arguments.get("command"), arguments.get("timeout", 30))
                key = "working_directory" if tool == "run_command" else "path"
                folder = workspace.path(arguments.get(key, "."))
                with workspace.folder(folder):
                    arguments[key] = str(folder)
                return decision
            target = workspace.path(arguments.get("path"))
            arguments["path"] = str(target)
            info = workspace.metadata(target)
            if tool == "move_file":
                destination = workspace.path(arguments.get("destination"))
                if workspace.metadata(destination) is not None:
                    return Decision.DENY
                arguments["destination"] = str(destination)
            if tool in REMOVES_PATH:
                return decision if info else Decision.DENY
        except FileNotFoundError:
            # A missing parent can never be created implicitly by the file service.
            return Decision.DENY
        except (ValueError, OSError, RuntimeError):
            return Decision.DENY
        if needs_approval(tool, arguments) or (tool == "write_file" and info is not None):
            return Decision.CONFIRM
        return Decision.ALLOW

    def local_only(self, server, tool):
        """A read can be allowed even when its result must never reach the provider."""
        if server != "computer" or self.privacy is None:
            return False
        if tool == "run_command":
            return not (self.privacy.share_files and self.privacy.share_commands)
        return tool == "read_file" and not self.privacy.share_files
