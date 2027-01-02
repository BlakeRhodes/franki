"""Bounded command evidence for the dispatcher, conversation and local follow-ups."""

import json
import re
from pathlib import Path

from franki.shell import actions
from franki.timing import TurnTiming

# Never retain arbitrary executable names, command lines, arguments or output.
PROGRAMS = frozenset(
    [
        "java",
        "javac",
        "kotlin",
        "kotlinc",
        "gradle",
        "gradlew",
        "mvn",
        "sdk",
        "python",
        "python3",
        "uv",
        "pip",
        "pip3",
        "node",
        "npm",
        "npx",
        "yarn",
        "pnpm",
        "cargo",
        "rustc",
        "go",
        "gcc",
        "g++",
        "make",
        "cmake",
        "git",
        "curl",
        "wget",
        "apt",
        "apt-get",
        "dpkg",
        "tar",
        "unzip",
        "zip",
        "cat",
        "cp",
        "mv",
        "sed",
        "mkdir",
        "rm",
        "touch",
        "chmod",
        "ls",
    ]
)
ERRORS = {
    "command_not_found": "The shell couldn't find a command.",
    "permission_denied": "The host denied access.",
    "not_executable": "The shell couldn't execute the program.",
    "missing_file": "A required file or directory was missing.",
    "missing_module": "A required module was unavailable.",
    "disk_full": "The device ran out of space.",
    "read_only": "The filesystem was read-only.",
    "port_in_use": "The requested port was already in use.",
    "network": "The host reported a network connection problem.",
    "syntax": "The interpreter reported a syntax error.",
    "failed": "The exact cause wasn't identified.",
}
PATTERNS = (
    ("command_not_found", r"command not found|: [^\n:]+: not found\b"),
    ("permission_denied", r"permission denied|operation not permitted|access denied"),
    ("not_executable", r"cannot execute|exec format error"),
    ("missing_file", r"no such file or directory|filenotfounderror"),
    ("missing_module", r"no module named|cannot find module"),
    ("disk_full", r"no space left on device"),
    ("read_only", r"read-only file system"),
    ("port_in_use", r"address already in use"),
    ("network", r"could not resolve host|connection refused|network is unreachable"),
    ("syntax", r"syntaxerror|syntax error|parse error"),
)


def command_record(arguments, result, step, approved):
    report = result.get("verification", {})
    code = result["exit_code"]
    record = {
        "step": step,
        "operation": report.get("operation", "command"),
        "exit_code": code,
        "verification": report.get("status", "unknown"),
        "outcome": "timeout" if result.get("timed_out") else "failed" if code else "completed",
    }
    if approved:
        record["authorization"] = "approved"
    if not code and report.get("status") in {"failed", "incomplete"}:
        # Only the host's check identifier, never its target or free-text detail.
        for check in report.get("checks", []):
            if check["passed"] is False or check["check"] == "identify_outputs":
                record["check"] = check["check"]
                break
    names = [name for _, _, name, _ in actions(arguments["command"], None) if name in PROGRAMS]
    if names:
        record["programs"] = list(dict.fromkeys(names))[:6]
    if record["outcome"] == "failed":
        error = result.get("stderr", "").casefold()
        reason = next((key for key, pattern in PATTERNS if re.search(pattern, error)), "failed")
        record["reason"] = reason
        if reason == "command_not_found":
            for name in names:
                if re.search(
                    rf"(?:command not found: {re.escape(name)}|: {re.escape(name)}: (?:command )?not found)\s*$",
                    error,
                    re.MULTILINE,
                ):
                    record["missing_program"] = name
                    break
    if result.get("partial_changes"):
        record["partial_changes"] = result["partial_changes"]
    return record


def explain(record):
    step = record["step"]
    prefix = f"Step {step}" if step else "The command"
    programs = [p for p in record.get("programs", []) if p in PROGRAMS]
    if programs:
        prefix += " (" + ", ".join(programs) + ")"
    if record.get("authorization") == "approved":
        prefix += " ran after approval and"
    if record["outcome"] == "timeout":
        message = f"{prefix} timed out."
    else:
        code = record["exit_code"]
        message = (
            f"{prefix} exited with code {code}."
            if code >= 0
            else f"{prefix} stopped on signal {-code}."
        )
        if record.get("missing_program") in PROGRAMS:
            message += f" The shell couldn't find {record['missing_program']}."
        else:
            message += " " + ERRORS.get(record.get("reason"), ERRORS["failed"])
        if record.get("reason") == "command_not_found":
            message += (
                " Each command starts in a fresh shell. Check the program's path in that shell."
            )
    if changes := record.get("partial_changes"):
        counts = ", ".join(
            f"{changes[k]} {k}" for k in ("created", "modified", "removed") if changes.get(k)
        )
        message += (
            f" I observed changes to tracked paths ({counts}). I couldn't verify the final result."
        )
    elif record["operation"] != "read":
        message += " I couldn't verify the changes. Check for partial changes before retrying."
    return message


def failure_question(text):
    phrase = " ".join(re.findall(r"\w+", text.casefold()))
    return bool(
        re.fullmatch(
            r"(?:(?:please|can you|could you|tell me|explain) )*"
            r"(?:(?:what|which step) (?:failed|went wrong|broke)|what (?:was|is) the (?:error|failure)|"
            r"what (?:has|had) (?:gone wrong|failed)|what caused (?:it|that|the (?:error|failure))|"
            r"why (?:did (?:it|that|this|you|the (?:command|setup|install|installation|build)) fail|"
            r"didn t (?:it|that|this) work))"
            r"(?: here| there| just now| last time| this time| with (?:that|this|it))?",
            phrase,
        )
    )


def legacy_failure(recording):
    """Older exchanges omitted failed commands. Use only recognized local event labels."""
    if recording.with_suffix(".timing.json").is_symlink():
        return
    data = TurnTiming.read(recording) or {}
    if data.get("recording") != recording.name:
        return
    started = {}
    completed = 0
    verification = None
    answer = None
    for event in data.get("events", []):
        message = event.get("message", "")
        if event.get("component") == "verify" and message.startswith("Local "):
            verification = message
        if event.get("component") != "tools":
            continue
        match = re.fullmatch(r"#(\d+) computer\.run_command · (.+)", message)
        if not match:
            continue
        step, status = match.groups()
        if status in {"started", "approved · started"}:
            started[step] = status
            verification = None
        elif status.startswith("completed"):
            completed += 1
            answer = None
            if (
                verification
                and " · incomplete · " in verification
                and data.get("status") == "response_partial"
            ):
                answer = f"Step {step} ran successfully, but I couldn't verify its outputs."
        elif status.startswith("failed") and step in started:
            approval = " after approval" if started[step].startswith("approved") else ""
            answer = f"Step {step} ran{approval} and failed."
            if completed:
                answer += (
                    f" {completed} earlier shell command{'s' if completed != 1 else ''} completed."
                )
            if verification and verification.startswith("Local write · incomplete"):
                answer += " I couldn't verify the file write."
            answer += " That record doesn't include the exit code or the underlying shell error."
        elif status == "denied by policy":
            answer = f"Policy blocked step {step} before the command ran."
    return answer


def explain_previous(store, cid, path, config):
    if not (config.share_memory and config.share_commands and config.share_files):
        return "I can't use earlier command records with the current sharing settings."
    rows = store.rows(
        """SELECT recording,user_text,activity,exposure FROM exchanges
        WHERE conversation_id=? AND seq<(SELECT seq FROM exchanges WHERE recording=?)
        ORDER BY seq DESC LIMIT 8""",
        cid,
        path.name,
    )
    for row in rows:
        if row["exposure"] & ~config.sharing_mask:
            break
        if failure_question(row["user_text"]):
            continue
        entries = json.loads(row["activity"] or "[]")
        for index, entry in reversed(list(enumerate(entries))):
            if entry.get("tool") != "computer__run_command":
                continue
            if entry.get("check") == "identify_outputs":
                return f"Step {entry['step']} exited successfully, but I couldn't identify which outputs changed."
            if entry.get("verification") == "failed" and entry.get("check"):
                check = entry["check"].replace("_", " ")
                return f"Step {entry['step']} exited successfully. The {check} check failed when I verified the result."
            if entry.get("outcome") in {"failed", "timeout"}:
                previous = sum(
                    e.get("tool") == "computer__run_command" and e.get("outcome") == "completed"
                    for e in entries[:index]
                )
                summary = explain(entry)
                if previous:
                    summary += f" {previous} earlier shell command{'s' if previous != 1 else ''} completed."
                return summary
        name = row["recording"]
        if name and Path(name).name == name and (answer := legacy_failure(path.parent / name)):
            return answer
        break
    return "I couldn't establish the cause from the preceding request in this conversation."
