"""Host-owned Linux process groups. No MCP session owns a pipe or a child."""

import asyncio
import contextvars
import ipaddress
import os
import signal
import socket
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import httpx

from franki.executor import OUTPUT_LIMIT


def members(group):
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            try:
                if os.getpgid(int(entry.name)) == group:
                    yield entry
            except OSError:
                continue


def listeners(group):
    """Join the group's open socket descriptors with Linux's TCP LISTEN table."""
    inodes = set()
    for entry in members(group):
        try:
            for fd in (entry / "fd").iterdir():
                try:
                    link = os.readlink(fd)
                    if link.startswith("socket:["):
                        inodes.add(link[8:-1])
                except OSError:
                    continue
        except OSError:
            continue
    found = {}
    other = set()
    if inodes:
        for family, suffix in ((socket.AF_INET, ""), (socket.AF_INET6, "6")):
            try:
                with open("/proc/net/tcp" + suffix) as table:
                    next(table, None)
                    for line in table:
                        fields = line.split()
                        if fields[3] != "0A":
                            continue
                        address, port = fields[1].split(":")
                        raw = bytes.fromhex(address)
                        packed = b"".join(raw[i : i + 4][::-1] for i in range(0, len(raw), 4))
                        host = socket.inet_ntop(family, packed)
                        if host == "0.0.0.0":
                            host = "127.0.0.1"
                        elif host == "::":
                            host = "::1"
                        endpoint = host, int(port, 16)
                        if fields[9] in inodes:
                            found[endpoint] = fields[9]
                        else:
                            other.add(endpoint)
            except FileNotFoundError:
                continue
    # A shared SO_REUSEPORT endpoint cannot prove which group answered HTTP.
    return {key: inode for key, inode in found.items() if key not in other}


def address(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


@dataclass
class Tail:
    data: bytearray = field(default_factory=bytearray)
    truncated: bool = False

    async def drain(self, stream):
        while block := await stream.read(16384):
            self.data.extend(block)
            if len(self.data) > OUTPUT_LIMIT:
                self.truncated = True
                del self.data[:-OUTPUT_LIMIT]


@dataclass
class Managed:
    owner: str
    folder: str
    process: asyncio.subprocess.Process
    readiness: dict
    identifier: str = field(default_factory=lambda: uuid4().hex)
    tails: dict = field(default_factory=lambda: {"stdout": Tail(), "stderr": Tail()})
    endpoints: list = field(default_factory=list)
    ready: bool = False
    exited: bool = False

    def __post_init__(self):
        self.drains = [
            asyncio.create_task(
                tail.drain(getattr(self.process, name)), context=contextvars.Context()
            )
            for name, tail in self.tails.items()
        ]

    def alive(self):
        if self.process.returncode is None:
            return True
        if self.exited:
            return False
        try:
            os.killpg(self.process.pid, 0)
            return True
        except ProcessLookupError:
            self.exited = True
            return False

    def summary(self):
        alive = self.alive()
        return {
            "process_id": self.identifier,
            "working_directory": self.folder,
            "status": "running" if alive else "exited",
            "readiness": self.readiness["type"],
            "ready": alive and self.ready,
            "endpoints": self.endpoints if alive else [],
        }

    def result(self):
        result = self.summary()
        result["exit_code"] = self.process.returncode
        for name, tail in self.tails.items():
            result[name] = tail.data.decode(errors="replace")
            result[name + "_truncated"] = tail.truncated
        return result

    async def probe(self):
        kind = self.readiness["type"]
        sockets = await asyncio.to_thread(listeners, self.process.pid)
        self.endpoints = []
        for (host, port), inode in sockets.items():
            if port != self.readiness.get("port", port):
                continue
            endpoint = address(host, port)
            if kind in {"port", "running"}:
                self.endpoints.append(endpoint)
                continue
            if not ipaddress.ip_address(host).is_loopback:
                continue
            url = "http://" + endpoint + self.readiness.get("path", "/")
            try:
                async with (
                    httpx.AsyncClient(trust_env=False, timeout=0.75) as client,
                    client.stream("GET", url) as response,
                ):
                    if not 200 <= response.status_code < 400:
                        continue
            except httpx.HTTPError:
                continue
            after = await asyncio.to_thread(listeners, self.process.pid)
            if after.get((host, port)) == inode:
                self.endpoints.append(url)
        return (kind == "running" or bool(self.endpoints)) and self.alive()

    async def startup(self, timeout):
        async with asyncio.timeout(timeout):
            await asyncio.sleep(0.15 if self.readiness["type"] == "running" else 0.04)
            while self.alive():
                if await self.probe():
                    self.ready = True
                    return
                await asyncio.sleep(0.08)
            raise ValueError("Process exited during startup.")

    async def terminate(self):
        for sig, seconds in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
            if not self.alive():
                break
            try:
                os.killpg(self.process.pid, sig)
            except ProcessLookupError:
                break
            deadline = asyncio.get_running_loop().time() + seconds
            while self.alive() and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.04)
        if self.alive():
            raise ValueError("Process group has not exited.")
        await self.process.wait()
        await asyncio.gather(*self.drains)
        self.ready = False


class ProcessManager:
    def __init__(self):
        self.entries = {}
        self.pending = 0
        self.cleanup = set()
        self.closed = False

    def owned(self, owner, process_id):
        item = self.entries.get(process_id)
        if not owner or not item or item.owner != owner:
            raise ValueError("No such managed process in this conversation.")
        return item

    def active(self, owner):
        return [p.summary() for p in self.entries.values() if p.owner == owner and p.alive()]

    async def start(
        self,
        owner,
        executable,
        args,
        working_directory,
        readiness=None,
        startup_timeout=10,
        destructive=False,
        *,
        env=None,
    ):
        if self.closed or not owner:
            raise ValueError("Process management needs an active conversation.")
        if self.pending + sum(p.alive() for p in self.entries.values()) >= 8:
            raise ValueError("Eight managed processes are already active.")
        if not os.path.isabs(working_directory) or not 0 < startup_timeout <= 60:
            raise ValueError("Use an absolute working directory and timeout up to 60 seconds.")
        readiness = readiness or {"type": "running"}
        if readiness["type"] not in {"running", "http", "port"}:
            raise ValueError("Unknown readiness condition.")
        self.pending += 1
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                executable,
                *args,
                cwd=working_directory,
                env=env,
                start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            ),
            context=contextvars.Context(),
        )
        try:
            try:
                process = await asyncio.shield(launch)
            except asyncio.CancelledError:

                async def cleanup_launch():
                    child = await launch
                    await Managed(owner, working_directory, child, readiness).terminate()

                self.schedule(cleanup_launch())
                raise
        finally:
            self.pending -= 1
        item = Managed(owner, working_directory, process, readiness)
        self.entries[item.identifier] = item
        # Keep recent natural exits inspectable without accumulating dead processes.
        expired = [key for key, p in self.entries.items() if not p.alive()]
        for key in expired[:-8]:
            self.entries.pop(key)
        try:
            if self.closed:
                raise ValueError("Host shutting down.")
            await item.startup(startup_timeout)
        except BaseException as error:
            await asyncio.shield(self.schedule(self.stop(owner, item.identifier)))
            if isinstance(error, (TimeoutError, ValueError)):
                timeout = isinstance(error, TimeoutError)
                return {
                    **item.result(),
                    "error": "Readiness timed out." if timeout else str(error),
                    "reason": "readiness_timeout" if timeout else "startup_failed",
                }
            raise
        return item.result()

    def schedule(self, coro):
        task = asyncio.create_task(coro, context=contextvars.Context())
        self.cleanup.add(task)
        task.add_done_callback(self.cleanup.discard)
        return task

    async def inspect(self, owner, process_id):
        item = self.owned(owner, process_id)
        try:
            async with asyncio.timeout(2):
                item.ready = item.alive() and await item.probe()
        except TimeoutError:
            item.ready = False
        return item.result()

    async def stop(self, owner, process_id):
        item = self.owned(owner, process_id)
        await item.terminate()
        self.entries.pop(process_id, None)
        return {"process_id": process_id, "status": "stopped", "exit_code": item.process.returncode}

    async def close(self):
        self.closed = True
        while self.pending:
            await asyncio.sleep(0.01)
        await asyncio.gather(*self.cleanup)
        await asyncio.gather(*(item.terminate() for item in self.entries.values()))
        self.entries.clear()
