"""Run a command directly under Franki's account with its normal environment."""

import asyncio
import os
import signal

from franki.shell import plan_command, snapshot

OUTPUT_LIMIT = 32_768


async def capture(stream):
    data = bytearray()
    truncated = False
    while chunk := await stream.read(8192):
        remaining = OUTPUT_LIMIT - len(data)
        data.extend(chunk[:remaining])
        truncated |= len(chunk) > remaining
    return data.decode("utf-8", errors="replace"), truncated


async def execute(arguments, approved_state=None):
    plan = plan_command(**arguments)
    if plan.destructive or approved_state is not None:
        if approved_state is None:
            raise PermissionError("Missing approval state.")
        if approved_state != plan.approval():
            raise ValueError("Command or target changed since approval.")

    process = await asyncio.create_subprocess_exec(
        plan.shell,
        "-c",
        plan.command,
        cwd=plan.folder,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    completion = asyncio.gather(process.wait(), capture(process.stdout), capture(process.stderr))
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.shield(completion), plan.timeout)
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
    result = {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "stdout": out,
        "stderr": err,
        "stdout_truncated": out_truncated,
        "stderr_truncated": err_truncated,
        "working_directory": str(plan.folder),
    }
    if exit_code == 0 and not timed_out:
        for path, before in plan.state["targets"].items():
            after = snapshot(path)
            if after != before:
                change = "created" if before is None else "removed" if after is None else "modified"
                result.setdefault(change, []).append(path)
    return result
