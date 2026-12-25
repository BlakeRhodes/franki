"""Authorization for model-initiated actions. No approval comes from model arguments."""

from enum import StrEnum
from pathlib import Path

from franki.host_worker import Workspace


class Decision(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


# These operations can change the tool surface or invoke arbitrary plugin code.
BLOCKED = frozenset(
    {
        "activate_tool",
        "activate_tools",
        "execute_obsidian_command",
        "execute_template",
    }
)
# Minimum restrictions even if the local operator selects Allow.
RESTRICTED = frozenset(
    [
        "update_active_file",
        "append_to_active_file",
        "patch_active_file",
        "delete_active_file",
        "set_task_status",
        "update_note_properties",
        "rename_tag",
        "ensure_block_id",
        "create_vault_file",
        "create_vault_binary_file",
        "append_to_vault_file",
        "patch_vault_file",
        "delete_vault_file",
        "rename_vault_file",
        "rename_heading",
        "create_vault_directory",
        "delete_vault_directory",
        "set_note_property",
        "delete_note_property",
        "search_and_replace",
        "add_canvas_node",
        "connect_canvas_nodes",
        "update_canvas_node",
        "delete_canvas_node",
        "get_or_create_daily_note",
        "get_or_create_periodic_note",
        "append_to_periodic_note",
        "fetch",
        "run_command",
        "write_file",
        "move_file",
        "trash_file",
        "forget_memory",
    ]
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
        if {"memory", "computer"} & self.servers.keys() or len(self.servers) != len(servers):
            raise ValueError("Duplicate or reserved server name.")

    def classify(self, server, tool):
        if self.privacy is not None:
            current = self.settings.response
            if (self.privacy.sharing_mask, self.privacy.share_memory) != (
                current.sharing_mask,
                current.share_memory,
            ):
                return Decision.DENY
            if server == "memory" and not current.share_memory and tool != "remember_memory":
                return Decision.DENY
            if server not in {"memory", "computer"} and not current.share_files:
                return Decision.DENY
        if server == "memory":
            if tool == "forget_memory":
                return Decision.CONFIRM
            if tool in {"search_memory", "read_memory", "remember_memory"}:
                return Decision.ALLOW
            return Decision.DENY
        if server == "computer":
            if self.settings is not None and not self.settings.computer_enabled:
                return Decision.DENY
            if tool in {"run_command", "move_file", "trash_file"}:
                return Decision.CONFIRM
            if tool in {
                "get_system_info",
                "get_system_status",
                "list_directory",
                "search_files",
                "read_file",
                "write_file",
            }:
                return Decision.ALLOW
            return Decision.DENY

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
            if tool in {"move_file", "trash_file"}:
                return decision if info else Decision.DENY
        except FileNotFoundError:
            # A missing parent can never be created implicitly by the file service.
            return Decision.DENY
        except (ValueError, OSError, RuntimeError):
            return Decision.DENY
        if tool == "read_file" and self.privacy is not None and not self.privacy.share_files:
            return Decision.CONFIRM
        if not workspace.ordinary_document(target):
            return Decision.CONFIRM
        if tool == "write_file" and ("expected_content" in arguments or info is not None):
            return Decision.CONFIRM
        return Decision.ALLOW
