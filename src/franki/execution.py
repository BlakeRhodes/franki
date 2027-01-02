"""Interpret only direct user requests for managed operations."""

import re
import shlex
from pathlib import Path
from urllib.parse import quote

from franki.shell import plan_command

MANAGED = {"start_process", "inspect_process", "stop_process", "open_resource"}
CONTROL = re.compile(r"\b(?:server|process|service|daemon|job|it|that|[0-9a-f]{32})\b")
DIRECT = re.compile(
    r"^(?:(?:hey |okay )?frankie?[,! ]+)?(?:(?:can|could|will|would) you |please |"
    r"i (?:want|need) you to |let.s )*(start|launch|run|serve|open|view|display|"
    r"show|preview|stop|terminate|kill|inspect|check|is|what.s|what is)\b"
)


def requested(text):
    text = text.strip().casefold()
    match = DIRECT.match(text)
    if not match or re.search(
        r"\b(?:without|don.t|do not|never|avoid) (?:start|open|run|launch|stop)", text
    ):
        return set()
    verb = match[1]
    if verb in {"stop", "terminate", "kill"} and CONTROL.search(text):
        return {"stop_process"}
    if (
        verb in {"inspect", "check", "is", "what is", "what's", "show"}
        and CONTROL.search(text)
        and (
            re.search(
                r"\b(?:process|server|service|daemon|running|status|logs?|output|listening|[0-9a-f]{32})\b",
                text,
            )
        )
    ):
        return {"inspect_process"}
    if verb in {"check", "inspect", "is", "what is", "what's"}:
        return set()
    operations = set()
    if verb in {"start", "run", "launch", "serve"} and not re.search(
        r"\b(?:command|tests?|shell|query|search|backup|calculation|diagnostics?|new chat|new conversation)\b",
        text,
    ):
        operations.add("start_process")
    if verb in {"open", "view", "display", "preview"} or re.search(
        r"\b(?:and|then) (?:open|view|display|show|preview)\b|\bin (?:a |the |my )?browser\b|"
        r"^show me (?:what you (?:made|built|created)|it|that|this)\b",
        text[match.start(1) :],
    ):
        operations.add("open_resource")
        if re.search(r"\b(?:site|website|webpage|server|browser|preview)\b", text):
            operations.add("start_process")
    return operations


def existing_only(text):
    if text.lower().startswith("run ") and not re.search(
        r"\b(?:server|process|service|daemon|it|that|this|created|made|built|website|site)\b",
        text,
        re.IGNORECASE,
    ):
        return False
    if re.search(r"\b(?:editor|in pycharm|in obsidian)\b", text, re.IGNORECASE):
        return False
    return bool(requested(text)) and not re.search(
        r"\b(?:and|then) (?:create|edit|modify|make|write|change|update|regenerate|save)\b",
        text,
        re.IGNORECASE,
    )


def launch_plan(arguments):
    """Use existing protection checks on a literal representation, never execute it."""
    executable = arguments["executable"]
    args = arguments["args"]
    folder = arguments["working_directory"]
    if (
        not isinstance(args, list)
        or not isinstance(folder, str)
        or not Path(folder).is_absolute()
        or not all(isinstance(arg, str) and "\0" not in arg for arg in [executable, *args])
        or not executable
    ):
        raise ValueError
    return plan_command(
        shlex.join([executable, *args]), folder, destructive=arguments.get("destructive", False)
    )


def required_steps(text, selected=False):
    """Only insist on evidence for clear host actions, never advice or generic commands."""
    operations = requested(text)
    if not existing_only(text):
        return set()
    if operations & {"inspect_process", "stop_process"}:
        return operations
    if operations == {"open_resource"}:
        return operations
    if not selected and not re.search(
        r"\b(?:server|process|service|daemon|browser)\b|(?:^|\s)(?:/|https?://)",
        text,
        re.IGNORECASE,
    ):
        return set()
    if "open_resource" in operations and not re.search(
        r"\b(?:start|launch|serve|run)\b", text, re.IGNORECASE
    ):
        return {"open_resource"}
    return operations


def local_preview(request, selected):
    """Bind an implied local preview to a known document, never to a model-guessed root."""
    if (
        not selected
        or selected.path.suffix.lower() not in {".html", ".htm"}
        or "start_process" not in requested(request)
        or not re.search(
            r"\b(?:server|serve|site|website|webpage|browser|preview|run|launch)\b",
            request,
            re.IGNORECASE,
        )
        or re.search(
            r"\b(?:using|via|http\.server|https|public|lan|remote)\b", request, re.IGNORECASE
        )
    ):
        return
    port = re.search(r"\bport\s+(\d+)\b", request, re.IGNORECASE)
    return {
        "executable": "/usr/bin/python3",
        "args": ["-I", "-m", "http.server", port[1] if port else "0", "--bind", "127.0.0.1"],
        "working_directory": str(selected.folder),
        "readiness": {"type": "http", "path": "/" + quote(selected.path.name)},
    }
