"""Fixed, on-demand computer commands. Only normalized facts leave this module."""

import asyncio
import os
import re
import shlex
import shutil
from pathlib import Path

from franki import discovery, executor
from franki.monitoring import timestamp
from franki.shell import plan_command, snapshot

FLAGS = {"go": ("version",), "kotlin": ("-version",), "java": ("-version",)}
AUTH = re.compile(
    r"\b(?:ready|readiness|auth(?:entication|enticated)?|logged in|signed in|login status)\b",
    re.IGNORECASE,
)
MODELS = re.compile(r"\bmodels?\b", re.IGNORECASE)
VERSION = re.compile(r"\b(?:check|verify|versions?|verify installation)\b", re.IGNORECASE)
NEGATIVE = re.compile(
    r"\b(?:never|don.t|do not|without|avoid|passive|no commands)\b", re.IGNORECASE
)


def requested(text, key, check):
    if NEGATIVE.search(text):
        return False
    names = {key, discovery.NAMES.get(key, key), *discovery.COMMANDS.get(key, ())}
    if key == "rustc":
        names.add("rust")
    if not any(re.search(r"\b" + re.escape(name) + r"\b", text, re.IGNORECASE) for name in names):
        return False
    return bool({"authentication": AUTH, "models": MODELS, "version": VERSION}[check].search(text))


def argv(tool_id, check="version"):
    if tool_id not in discovery.CATEGORY:
        raise ValueError("Unknown tool.")
    commands = discovery.COMMANDS.get(tool_id, (tool_id,))
    if not commands:
        raise ValueError("No standalone command.")
    if check == "version":
        return (commands[0], *FLAGS.get(tool_id, ("--version",)))
    if check == "models" and tool_id == "ollama":
        return ("ollama", "list")
    if (
        check == "authentication"
        and tool_id in discovery.AGENTS
        and (flags := discovery.AGENTS[tool_id].auth)
    ):
        return (commands[0], *flags)
    raise ValueError("Unsupported installation check.")


def command(**arguments):
    return {"command": shlex.join(argv(**arguments)), "timeout": 10}


def executable(key):
    path = os.pathsep.join(map(str, discovery.search_path()))
    for name in discovery.COMMANDS.get(key, (key,)):
        if binary := shutil.which(name, path=path):
            return Path(binary)


def approval(arguments):
    plan = plan_command(**command(**arguments))
    binary = executable(arguments["tool_id"])
    if not binary:
        raise ValueError("Executable unavailable.")
    return {**plan.approval(), "binary": str(binary), "identity": snapshot(binary)}


def model_names(output):
    lines = output.splitlines()
    if not lines or lines[0].split()[:2] != ["NAME", "ID"]:
        return None
    names = []
    for line in lines[1:]:
        fields = line.split()
        if len(fields) < 2 or not re.fullmatch(r"[0-9a-f]{12,64}", fields[1]):
            return None
        if not re.fullmatch(r"[A-Za-z0-9][\w./:-]{0,127}", fields[0], re.ASCII):
            return None
        names.append(fields[0])
    return names[:128]


async def verify(toolbox, arguments, approved):
    key = arguments["tool_id"]
    check = arguments.get("check", "version")
    _, *flags = argv(**arguments)
    record = (await asyncio.to_thread(discovery.software, [key]))[key]
    result = {"installation": record, "check": check, "confirmed": False}
    binary = executable(key)
    if not binary or not record["executable_available"]:
        result["summary"] = discovery.describe(record) + ". I couldn't run this check."
        return result
    if approved is not None and approval(arguments) != approved:
        raise ValueError("The executable changed since approval.")
    decision = toolbox.authorize("computer", "verify_installation", arguments)
    if decision != ("confirm" if approved is not None else "allow") or (
        toolbox.is_current and not toolbox.is_current()
    ):
        raise ValueError("Installation check no longer authorized.")
    # Never capture authentication output, including stderr and error messages.
    auth = check == "authentication"
    env = None
    if key in {"ollama", "yarn", "pnpm", "rustc", "cargo", "rustup"}:
        # Limit these clients to local resources and preinstalled toolchains.
        env = {
            name: os.environ[name]
            for name in ("HOME", "PATH", "RUSTUP_HOME", "CARGO_HOME", "RUSTUP_TOOLCHAIN")
            if name in os.environ
        }
        env.update(
            COREPACK_ENABLE_NETWORK="0",
            RUSTUP_AUTO_INSTALL="0",
            OLLAMA_HOST="http://127.0.0.1:11434",
        )
    try:
        data = await executor.run(
            (str(binary), *flags),
            Path.home(),
            10,
            discard=auth,
            env=env,
        )
    except OSError:
        data = None
    detail = "I couldn't verify authentication." if auth else "The check was inconclusive."
    if data and not data["timed_out"]:
        code = data["exit_code"]
        if auth and code in (0, 1):
            record["authentication"] = "verified" if code == 0 else "unavailable"
            result["confirmed"] = True
            detail = "Authentication is " + record["authentication"] + "."
            if code == 0:
                detail += " I haven't tested a task."
        elif check == "models" and code == 0 and not data["stdout_truncated"]:
            if (names := model_names(data["stdout"])) is not None:
                result.update(models=names, confirmed=True)
                detail = (
                    "Local models include " + ", ".join(names) + "."
                    if names
                    else "No local models listed."
                )
        elif check == "version" and code == 0:
            release = discovery.match(
                r"(?<![\d.])(\d{1,6}(?:\.\d{1,6}){1,4})(?![\d.])",
                data["stdout"] + "\n" + data["stderr"],
            )
            if release:
                record.update(active_version=release, version_source="command")
                if release not in record["installed_versions"]:
                    record["installed_versions"].append(release)
                if key in discovery.AGENTS:
                    record["version"] = release
                result["confirmed"] = True
                detail = "Version verified."
    if result["confirmed"]:
        record["verified_at"] = timestamp()
    if key in discovery.AGENTS:
        detail += " Delegation is disabled."
    result["summary"] = discovery.describe(record) + ". " + detail
    return result
