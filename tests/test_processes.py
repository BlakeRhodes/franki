"""Linux process ownership, startup and cleanup with real children and local sockets."""

import asyncio
import os
import socket
import sys
from unittest.mock import AsyncMock

import pytest

from franki import desktop
from franki.advisory import Intent
from franki.policy import Decision, ToolPolicy
from franki.processes import ProcessManager


@pytest.fixture
async def manager():
    processes = ProcessManager()
    try:
        yield processes
    finally:
        await processes.close()


def server_args(folder, port=0):
    return {
        "executable": "/usr/bin/python3",
        "args": ["-I", "-m", "http.server", str(port), "--bind", "127.0.0.1"],
        "working_directory": str(folder),
        "readiness": {"type": "http", "path": "/index.html"},
    }


async def test_unrelated_listener_and_requested_port(manager, tmp_path):
    (tmp_path / "index.html").write_text("test")
    with socket.socket() as occupied:
        try:
            occupied.bind(("127.0.0.1", 8000))
        except OSError:
            occupied.bind(("127.0.0.1", 0))
        port = occupied.getsockname()[1]
        occupied.listen()
        failed = await manager.start("a", **server_args(tmp_path, port))
        assert failed["reason"] == "startup_failed" and not manager.entries
        assert "Address already in use" in failed["stderr"]
        result = await manager.start("a", **server_args(tmp_path))
        assert result["ready"] and result["endpoints"][0].endswith("/index.html")
        assert f":{port}/" not in result["endpoints"][0]
        key = result["process_id"]
        assert not manager.active("b")
        for method in (manager.inspect, manager.stop):
            with pytest.raises(ValueError):
                await method("b", key)
            with pytest.raises(ValueError):
                await method("a", os.getpid())
        assert (await manager.inspect("a", key))["ready"]
        assert (await manager.stop("a", key))["status"] == "stopped"
        assert occupied.getsockname()[1] == port
        assert not manager.active("a")


async def test_bounded_output_survives_session_and_shutdown(manager, tmp_path):
    args = ["-c", "import os,time;os.write(1,b'a'*120000);os.write(2,b'b'*120000);time.sleep(20)"]
    result = await manager.start("a", sys.executable, args, str(tmp_path))
    item = manager.entries[result["process_id"]]
    for stream in ("stdout", "stderr"):
        assert len(result[stream]) == 32768 and result[stream + "_truncated"]
    assert not list(tmp_path.iterdir())
    await manager.close()
    assert item.process.returncode is not None and not item.alive()
    assert all(t.done() for t in item.drains)


async def test_descendant_listener_and_group_stop(manager, tmp_path):
    result = await manager.start(
        "a",
        "/bin/sh",
        ["-c", "python3 -I -m http.server 0 --bind 127.0.0.1 & wait"],
        str(tmp_path),
        {"type": "port"},
        startup_timeout=3,
    )
    assert result["ready"] and result["endpoints"]
    await manager.stop("a", result["process_id"])


async def test_timeout_and_cancellation(manager, tmp_path):
    script = (
        "import socket,time;s=socket.socket();s.bind(('127.0.0.1',0));s.listen();time.sleep(60)"
    )

    async def hang(timeout):
        return await manager.start(
            "a",
            sys.executable,
            ["-c", script],
            str(tmp_path),
            {"type": "http"},
            startup_timeout=timeout,
        )

    failed = await hang(0.3)
    assert failed["reason"] == "readiness_timeout" and not manager.entries
    task = asyncio.create_task(hang(10))
    while not manager.entries:
        await asyncio.sleep(0.01)
    item = next(iter(manager.entries.values()))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not manager.entries and not item.alive()


async def test_capacity_including_concurrent_starts(manager, tmp_path):
    async def launch():
        return await manager.start("a", "/usr/bin/sleep", ["15"], str(tmp_path))

    results = await asyncio.gather(*(launch() for _ in range(9)), return_exceptions=True)
    assert sum(isinstance(r, ValueError) for r in results) == 1
    assert len(manager.active("a")) == 8


async def test_literal_desktop_handoff(tmp_path, monkeypatch):
    file = tmp_path / "report ; ls.pdf"
    file.touch()
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(ValueError, match="graphical"):
        await desktop.open_resource(str(file))
    monkeypatch.setenv("DISPLAY", ":1")
    process = AsyncMock()
    process.wait.return_value = 0
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    for target in (str(file), str(tmp_path), "https://example.org/a?b&c"):
        assert not (await desktop.open_resource(target))["rendering_verified"]
        assert launch.await_args.args == ("xdg-open", target)
    process.wait.return_value = 2
    with pytest.raises(ValueError, match="exit 2"):
        await desktop.open_resource(str(file))
    shortcut = tmp_path / "launch.desktop"
    shortcut.touch()
    for target in (
        "relative",
        "file:///etc",
        "javascript:foo",
        "https://",
        "http://u@host",
        "http://bad host",
        "https://host:99999",
        str(shortcut),
        "/bin/sh",
    ):
        with pytest.raises(ValueError):
            await desktop.open_resource(target)


def test_user_scope_and_protected_launch(tmp_path):
    policy = ToolPolicy()

    def check(text, **kwargs):
        return policy.authorize(
            "computer",
            "start_process",
            {"executable": "/usr/bin/sleep", "args": ["10"], "working_directory": str(tmp_path)}
            | kwargs,
            request=text,
        )

    assert check("Start sleep 10") == Decision.ALLOW
    assert check("Start sleep 10", executable="./sleep") == Decision.DENY
    assert check("Start /tmp/sleep 10") == Decision.DENY
    assert check('Start sleep "10 20"', args=["10", "20"]) == Decision.DENY
    assert check("How can I start sleep 10?") == Decision.DENY
    assert check("Start sleep 10", args=["20"]) == Decision.DENY
    assert check("Open my file") == Decision.DENY
    assert check("Start sudo sleep 10", executable="sudo", args=["sleep", "10"]) == Decision.CONFIRM
    assert check("Start rm foo", executable="rm", args=["foo"]) == Decision.CONFIRM
    policy.intent = Intent.REVIEW
    assert check("Start sleep 10") == Decision.DENY
