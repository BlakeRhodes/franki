"""Run a command directly under franki's account with its normal environment."""

import asyncio
import os
import signal
from time import monotonic

from franki import verification
from franki.shell import plan_command, snapshot

OUTPUT_LIMIT = 32_768


async def capture(stream):
    if stream is None:
        return "", False
    data = bytearray()
    truncated = False
    while chunk := await stream.read(8192):
        remaining = OUTPUT_LIMIT - len(data)
        data.extend(chunk[:remaining])
        truncated |= len(chunk) > remaining
    return data.decode("utf-8", errors="replace"), truncated


async def run(argv, folder, timeout, *, env=None, discard=False):
    output = asyncio.subprocess.DEVNULL if discard else asyncio.subprocess.PIPE
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=folder,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=output,
        stderr=output,
        start_new_session=True,
    )
    completion = asyncio.gather(process.wait(), capture(process.stdout), capture(process.stderr))
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.shield(completion), timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await completion
        if isinstance(error, asyncio.CancelledError):
            raise
        timed_out = True

    exit_code, (out, out_truncated), (err, err_truncated) = completion.result()
    return {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "stdout": out,
        "stderr": err,
        "stdout_truncated": out_truncated,
        "stderr_truncated": err_truncated,
        "working_directory": str(folder),
    }


async def execute(arguments, approved_state=None, *, request="", toolbox=None):
    def current_plan():
        if toolbox is not None and approved_state is None:
            return toolbox.policy.computer_plan(arguments, toolbox.request)
        return plan_command(**arguments)

    plan = current_plan()
    if plan.destructive or approved_state is not None:
        if approved_state is None:
            raise PermissionError("Missing approval state.")
        if approved_state != plan.approval():
            raise ValueError("Command or target changed since approval.")

    started = monotonic()
    try:
        async with asyncio.timeout(verification.SECONDS):
            outputs = await asyncio.to_thread(
                verification.prepare, plan, arguments.get("verification"), request
            )
    except TimeoutError:
        outputs = [verification.Output("change", plan.folder)]
    if (
        plan.argv
        and plan.argv[0] == "/usr/bin/sed"
        and (len(outputs) != 1 or outputs[0].expected is None or outputs[0].checks)
    ):
        raise ValueError(
            "Could not verify a matching text change. Nothing ran. Read the file again."
        )
    # Inspection can take time. A new overwrite or a changed approval is still blocked.
    if (outputs or plan.argv) and current_plan() != plan:
        raise ValueError("Command or target changed before execution.")
    elapsed = monotonic() - started
    environment = getattr(toolbox, "environment", None)
    result = await run(
        plan.argv or (plan.shell, "-c", plan.command),
        plan.folder,
        plan.timeout,
        env=environment.environment() if environment else None,
    )
    for path, before in plan.state["targets"].items():
        after = snapshot(path)
        if after != before:
            change = "created" if before is None else "removed" if after is None else "modified"
            if result["exit_code"] == 0 and not result["timed_out"]:
                result.setdefault(change, []).append(path)
            else:
                # A failed compound command may already have written files.
                # Count observed effects without promoting them to usable artifacts.
                changes = result.setdefault("partial_changes", {})
                changes[change] = changes.get(change, 0) + 1
    started = monotonic()
    try:
        async with asyncio.timeout(verification.SECONDS):
            report = await asyncio.to_thread(verification.finish, outputs, result)
    except TimeoutError:
        report = verification.finish([verification.Output("change", plan.folder)], result)
    report["duration_ms"] = round((elapsed + monotonic() - started) * 1000, 2)
    result["verification"] = report
    return result
