"""Literal desktop handoff on the Franki host."""

import asyncio
import ipaddress
import os
import re
from pathlib import Path
from urllib.parse import urlsplit


def validate(target):
    if not target or not target.isprintable():
        raise ValueError("Invalid resource.")
    path = Path(target)
    if path.is_absolute():
        resolved = path.resolve(strict=True)
        if resolved.is_dir():
            return
        if (
            not resolved.is_file()
            or os.access(resolved, os.X_OK)
            or any(
                p.suffix.lower() in {".desktop", ".lnk", ".url", ".appimage", ".directory"}
                for p in (path, resolved)
            )
        ):
            raise ValueError("Only regular documents and directories can be opened.")
        return
    url = urlsplit(target)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.port == 0
        or url.netloc.endswith(":")
        or "\\" in target
        or re.search(r"\s", target)
    ):
        raise ValueError("Use an absolute local path or an HTTP(S) URL.")
    host = url.hostname
    if ":" in host:
        if not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", url.netloc):
            raise ValueError("Invalid HTTP host.")
        ipaddress.IPv6Address(host)
    elif not all(
        re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
        for label in host.rstrip(".").encode("idna").decode().split(".")
    ):
        raise ValueError("Invalid HTTP host.")


async def open_resource(target):
    validate(target)
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise ValueError("No graphical desktop session is available on the host.")
    process = await asyncio.create_subprocess_exec(
        "xdg-open",
        target,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        status = await asyncio.wait_for(process.wait(), 10)
    except (TimeoutError, asyncio.CancelledError) as error:
        if process.returncode is None:
            process.kill()
        await process.wait()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise ValueError("Desktop handoff timed out. Opening is unverified.") from None
    if status:
        raise ValueError(f"Desktop handoff failed (xdg-open exit {status}).")
    return {"status": "handoff accepted", "rendering_verified": False}
