"""Authorization for model-initiated actions. No approval comes from model arguments."""

import re
import shlex
from enum import StrEnum
from pathlib import Path

from franki import monitoring, probes
from franki.advisory import Intent
from franki.execution import MANAGED, existing_only, launch_plan, local_preview, requested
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
        self.intent = Intent.EXECUTE
        self.readers = set()
        self.local_evidence = False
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
        if self.intent != Intent.EXECUTE and (
            (server == "computer" and tool not in monitoring.TOOLS)
            or (server == "memory" and tool not in {"read_memory", "search_memory"})
            or (server == "settings" and tool not in {"get", "list", "options"})
            or (
                server not in BUILTIN_SERVERS
                and (self.local_evidence or (server, tool) not in self.readers)
            )
        ):
            return Decision.DENY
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
            if tool not in MANAGED | monitoring.TOOLS | {"run_command", "verify_installation"} or (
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

    def authorize(self, server, tool, arguments, *, request="", task=None, processes=()):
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
        if tool in monitoring.TOOLS:
            return Decision.ALLOW if monitoring.requested(tool, request) else Decision.DENY
        if tool == "verify_installation":
            try:
                command = probes.command(**arguments)
                if not probes.requested(
                    request, arguments["tool_id"], arguments.get("check", "version")
                ):
                    return Decision.DENY
            except (KeyError, TypeError, ValueError):
                return Decision.DENY
            return self.authorize(server, "run_command", command, request=request)
        if tool in MANAGED:
            try:
                return self.managed(tool, arguments, request, task, processes)
            except (KeyError, ValueError, TypeError, OSError, RuntimeError):
                return Decision.DENY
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
        if existing_only(request) and (plan.operation != "run" or plan.state["targets"]):
            return Decision.DENY
        arguments["working_directory"] = str(plan.folder)
        return Decision.CONFIRM if plan.destructive else Decision.ALLOW

    def managed(self, tool, args, request, task, processes):
        if tool not in requested(request):
            return Decision.DENY
        if tool in {"inspect_process", "stop_process"}:
            if not isinstance(args.get("process_id"), str) or not re.fullmatch(
                r"[0-9a-f]{32}", args["process_id"]
            ):
                return Decision.DENY
            if len(processes) > 1 and not any(
                p["process_id"] == args["process_id"]
                and (
                    args["process_id"] in request
                    or p["working_directory"] in request
                    or any(url in request for url in p["endpoints"])
                )
                for p in processes
            ):
                return Decision.DENY
            return Decision.ALLOW
        selected = task.selected if task else None
        if selected and not selected.current():
            return Decision.DENY
        if tool == "open_resource":
            target = args["target"]
            if not isinstance(target, str) or not target:
                return Decision.DENY
            if selected and target == str(selected.path) and not (task and task.process_id):
                return Decision.ALLOW
            if any(
                target in p["endpoints"]
                and p["ready"]
                and (not selected or p["working_directory"] == str(selected.folder))
                and (not task or not task.process_id or task.process_id == p["process_id"])
                for p in processes
            ):
                return Decision.ALLOW
            if re.search(
                r"""(?:^|[\s"'`])""" + re.escape(target) + r"""(?=[\s"'`]|[.!?,]?$)""", request
            ):
                return Decision.ALLOW
            return Decision.DENY
        plan = launch_plan(args)
        if task and task.process_id and any(p["process_id"] == task.process_id for p in processes):
            return Decision.DENY
        if selected and plan.folder != selected.folder:
            return Decision.DENY
        if plan.destructive:
            return Decision.CONFIRM
        if plan.operation != "run" or plan.state["targets"]:
            return Decision.DENY
        program = Path(args["executable"])
        argv = args["args"]
        # Permit an implied local static server only with isolated imports,
        # a loopback bind and no alternate document root or executable code.
        if "http.server" in argv and "http.server" not in request:
            if selected and not selected.directory:
                preview = local_preview(request, selected)
                if preview and all(args.get(k) == v for k, v in preview.items()):
                    return Decision.ALLOW
                return Decision.DENY
            port = re.search(r"\bport\s+(\d+)\b", request, re.IGNORECASE)
            number = port[1] if port else "0"
            if (
                str(program) in {"python3", "/usr/bin/python3"}
                and argv == ["-I", "-m", "http.server", number, "--bind", "127.0.0.1"]
                and re.search(
                    r"\b(?:server|serve|site|website|webpage|browser|preview|run|launch)\b",
                    request,
                    re.IGNORECASE,
                )
                and (
                    selected
                    or re.search(r"(?<!\S)" + re.escape(str(plan.folder)) + r"(?=\s|$)", request)
                )
            ):
                args["executable"] = "/usr/bin/python3"
                return Decision.ALLOW
            return Decision.DENY
        if selected and re.search(r"\b(?:run|launch|start)\b", request, re.IGNORECASE):
            suffix = selected.path.suffix.lower()
            interpreters = {".py": {"python", "python3"}, ".js": {"node"}, ".sh": {"bash", "sh"}}
            if (program == selected.path and not argv) or (
                args["executable"]
                in {program.name, "/usr/bin/" + program.name, "/bin/" + program.name}
                and program.name in interpreters.get(suffix, set())
                and argv in [[str(selected.path)], [selected.path.name]]
                and not argv[0].startswith("-")
            ):
                return Decision.ALLOW
        # An arbitrary program or extra flags require a matching user command.
        # Preserve argument boundaries and explicit paths. In particular, a
        # bare program name never authorizes a project-local ./program.
        programs = {args["executable"]}
        if args["executable"] in {"/usr/bin/" + program.name, "/bin/" + program.name}:
            programs.add(program.name)
        words = shlex.split(request.rstrip(".!?"))
        for index, word in enumerate(words):
            if word in programs and words[index + 1 : index + 1 + len(argv)] == argv:
                return Decision.ALLOW
        return Decision.DENY

    def local_only(self, server, tool):
        return (
            server == "computer"
            and self.privacy is not None
            and not (self.privacy.share_files and self.privacy.share_commands)
        )
