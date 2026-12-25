"""Start a fresh, resource-limited user service for each computer request."""

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

from franki import host_worker

_ready = False


async def execute(name, arguments, data_dir, state=None):
    unit = "franki-job-" + uuid.uuid4().hex + ".service"
    timeout = arguments.get("timeout", 30) if name == "run_command" else 10
    payload = json.dumps(
        {
            "name": name,
            "arguments": arguments,
            "state": state,
            "home": str(Path.home().resolve()),
            "data": str(data_dir),
        }
    ).encode()
    if len(payload) > 14 * 1024**2:
        raise ValueError("Computer request too large.")
    env = {
        key: os.environ[key]
        for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
        if key in os.environ
    }
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/systemd-run",
        "--user",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        "--unit",
        unit,
        "-p",
        "MemoryMax=512M",
        "-p",
        "MemorySwapMax=0",
        "-p",
        "TasksMax=48",
        "-p",
        "CPUQuota=100%",
        "-p",
        "LimitFSIZE=67108864",
        "-p",
        "LimitCORE=0",
        "-p",
        "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
        "-p",
        "NoNewPrivileges=yes",
        "-p",
        "UMask=0077",
        "-p",
        "KillMode=control-group",
        "-p",
        f"RuntimeDirectory={unit[:-8]}",
        "-p",
        "RuntimeDirectoryMode=0700",
        "-p",
        "TimeoutStopSec=1",
        "-p",
        f"RuntimeMaxSec={timeout + 5}",
        "--",
        "/usr/bin/env",
        "-i",
        "LANG=C.UTF-8",
        "PATH=/usr/bin:/bin",
        "TMPDIR=${RUNTIME_DIRECTORY}",
        sys.executable,
        "-I",
        "-B",
        str(Path(host_worker.__file__).resolve()),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(payload), timeout + 8)
    except BaseException:
        stop = await asyncio.create_subprocess_exec(
            "/usr/bin/systemctl",
            "--user",
            "stop",
            unit,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await stop.wait()
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode or len(output) > 8 * 1024**2:
        raise OSError("Computer service unavailable.")
    return json.loads(output)


async def require_isolation(data_dir):
    global _ready
    if not _ready:
        if not (await execute("probe", {}, data_dir)).get("available"):
            raise OSError("Computer isolation unavailable.")
        _ready = True
