"""Host software observations, verification boundaries and spoken inventory answers."""

import json
import os
from unittest.mock import AsyncMock, Mock

import pytest
from test_browser_chat import chat, send
from test_browser_voice import host, play, say  # noqa: F401
from test_orchestration import use_model
from test_turns import reply, tool

from franki import discovery, executor, monitoring, probes
from franki.advisory import Intent
from franki.mcp_tools import MCPRegistry
from franki.policy import Decision, ToolPolicy

SPOKEN = (
    "Hey, tell me about this computer that we're on, what do we have set up, what does it do, etc."
)


def install(path, body="exit 99"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for key in (
        "NVM_DIR",
        "SDKMAN_DIR",
        "CODEX_HOME",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "RUSTUP_TOOLCHAIN",
        "VIRTUAL_ENV",
        "PYENV_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(discovery, "SYSTEM_BINS", ())
    folder = tmp_path / ".local/bin"
    folder.mkdir(parents=True)
    monkeypatch.setenv("PATH", str(folder))
    return tmp_path


def agents(home):
    folder = home / ".local/bin"
    codex = install(
        home / ".codex/packages/standalone/releases/0.180.0-x86_64-unknown-linux-musl/bin/codex"
    )
    (home / ".codex/packages/standalone/current").symlink_to(codex.parents[1])
    (folder / "codex").symlink_to(home / ".codex/packages/standalone/current/bin/codex")
    (folder / "claude").symlink_to(install(home / ".local/share/claude/versions/2.1.358"))


def nodes(home):
    for version in ("24.18.0", "26.15.0", "26.15.1"):
        node = install(home / ".nvm/versions/node" / ("v" + version) / "bin/node")
    (home / ".local/bin/node").symlink_to(node)


async def test_startup_and_changes(home, monkeypatch):
    monkeypatch.setattr(
        executor.asyncio, "create_subprocess_exec", Mock(side_effect=AssertionError)
    )
    monkeypatch.setattr(monitoring, "status", lambda _: {"disks": {}})
    nodes(home)
    agents(home)
    monitor = monitoring.Monitor(home)
    await monitor.startup(Mock(computer_enabled=True))
    before = (await monitor.report("discover_system", "startup"))["startup"]
    assert before["sampled_at"]
    software = before["software"]
    assert software["node"]["active_version"] == "26.15.1"
    assert software["node"]["installed_versions"] == ["24.18.0", "26.15.0", "26.15.1"]
    assert software["node"]["managed_by"] == "nvm"
    assert software["codex"]["version"] == "0.180.0"
    assert software["claude"]["version"] == "2.1.358"
    for key in ("claude", "codex"):
        agent = software[key]
        assert agent["authentication"] == "unknown" and agent["verified_at"] is None
        assert "debugging" in agent["capabilities"] and "documentation" in agent["capabilities"]
        assert not agent["delegation_enabled"] and agent["executable_available"]
    assert str(home) not in json.dumps(before)
    install(home / ".local/bin/aider")
    (home / ".local/bin/claude").unlink()
    (home / ".local/bin/codex").write_text("replaced")
    check = await monitor.report("discover_agents", "compare")
    assert check["changes"] == {"changed": ["codex"], "unavailable": ["claude"], "added": ["aider"]}
    assert "node" not in check["now"]["software"]
    assert check["startup"]["software"]["claude"]["status"] == "installed"
    (home / ".local/share/claude/versions/2.1.358").unlink()
    check = await monitor.report("discover_agents", "compare", tool_id="claude")
    assert check["changes"] == {"removed": ["claude"]}
    executor.asyncio.create_subprocess_exec.assert_not_called()


def test_unknown_broken_missing_and_inaccessible(home, monkeypatch):
    install(home / ".local/bin/gemini")
    (home / ".local/bin/goose").symlink_to(home / "missing")
    (home / ".nvm/versions/node/v20.0.0").mkdir(parents=True)
    result = discovery.software(["gemini", "goose", "node", "aider"])
    assert result["gemini"]["status"] == "installed" and result["gemini"]["version"] is None
    assert result["goose"]["status"] == result["node"]["status"] == "incomplete"
    assert result["aider"]["status"] == "not_found"
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", Mock(side_effect=PermissionError))
        assert discovery.software(["node"])["node"]["status"] == "discovery_failed"


def test_manager_metadata(home, monkeypatch):
    folder = home / ".local/bin"
    go = install(home / "sdk/go/bin/go")
    go.parents[1].joinpath("VERSION").write_text("go1.26.1\ntime ignored")
    (folder / "go").symlink_to(go)
    (folder / "rustc").symlink_to(install(folder / "rustup"))
    rustup = home / ".rustup"
    for name in ("stable-x86_64-unknown-linux-gnu", "1.90.0-x86_64-unknown-linux-gnu"):
        install(rustup / "toolchains" / name / "bin/rustc")
    (rustup / "settings.toml").write_text('default_toolchain = "stable-x86_64-unknown-linux-gnu"')
    manifest = (
        rustup
        / "toolchains/stable-x86_64-unknown-linux-gnu/lib/rustlib/multirust-channel-manifest.toml"
    )
    manifest.parent.mkdir(parents=True)
    manifest.write_text('[pkg.rustc]\nversion = "1.94.0 (build)"')
    install(home / ".pyenv/versions/3.11.0/bin/python3")
    install(home / ".venv/bin/python")
    (home / ".venv/pyvenv.cfg").write_text("version = 3.12.5")
    npm = install(home / ".nvm/versions/node/v26.15.1/lib/node_modules/npm/bin/npm-cli.js")
    (npm.parents[1] / "package.json").write_text('{"name":"npm","version":"11.22.0"}')
    (folder / "npm").symlink_to(npm)
    results = discovery.software(["go", "rustc", "venv", "python", "npm"])
    assert results["go"]["active_version"] == "1.26.1"
    assert results["rustc"]["active_version"] == "1.94.0"
    assert results["rustc"]["installed_versions"] == ["1.90.0", "1.94.0"]
    assert results["venv"]["installed_versions"] == ["3.12.5"]
    assert "3.11.0" in results["python"]["installed_versions"]
    assert results["npm"]["active_version"] == "11.22.0"


@pytest.mark.parametrize(
    ("key", "args", "code", "status"),
    [
        ("codex", "login status", 0, "verified"),
        ("claude", "auth status", 1, "unavailable"),
        ("codex", "login status", 3, "unknown"),
    ],
)
async def test_authentication_discards_both_streams(home, key, args, code, status):
    install(
        home / ".local/bin" / key,
        f'''[ "$*" = "{args}" ] || exit 99
echo "private-account"
echo "private-token" >&2
exit {code}''',
    )
    async with MCPRegistry(home / "memory.sqlite3").open() as box:
        box.request = f"Is {key} ready to use?"
        output = await box.call(
            "computer__verify_installation", {"tool_id": key, "check": "authentication"}
        )
        data = json.loads(output)["result"]
        assert data["installation"]["authentication"] == status
        assert bool(data["installation"]["verified_at"]) == (code in (0, 1))
        assert not data["installation"]["delegation_enabled"]
        assert "private-" not in str([output, box.trace, box.activity])
        assert str(home) not in output


async def test_command_policy_and_fixed_arguments(home, monkeypatch):
    install(home / ".local/bin/codex", 'echo "codex-cli 0.180.0"')
    async with MCPRegistry(home / "memory.sqlite3").open() as box:
        box.request = "Verify the Codex version"
        alias = "computer__verify_installation"
        check = {"tool_id": "codex"}
        for invalid in (
            {"tool_id": "/tmp/codex"},
            {"tool_id": "goose"},
            {**check, "command": "pwd"},
            {**check, "check": "authentication"},
            {**check, "check": "models"},
        ):
            assert not json.loads(await box.call(alias, invalid))["ok"]
        result = json.loads(await box.call(alias, check))["result"]
        assert result["confirmed"] and result["installation"]["version_source"] == "command"
        assert result["installation"]["version"] == "0.180.0"
        box.policy.intent = Intent.REVIEW
        assert box.authorize("computer", "verify_installation", check) == Decision.DENY
        box.policy.intent = Intent.EXECUTE
        monkeypatch.setattr(box.policy, "computer_plan", Mock(side_effect=ValueError))
        assert box.authorize("computer", "verify_installation", check) == Decision.DENY
    settings = Mock(computer_enabled=True)
    policy = ToolPolicy(settings=settings)
    policy.skill = {"grants": ["computer"]}
    assert (
        policy.authorize("computer", "verify_installation", check, request="check codex version")
        == Decision.CONFIRM
    )
    settings.computer_enabled = False
    assert (
        policy.authorize("computer", "verify_installation", check, request="check codex version")
        == Decision.DENY
    )


async def test_ollama_only_lists_model_names(home):
    install(
        home / ".local/bin/ollama",
        """[ "$*" = list ] || exit 99
echo 'NAME ID SIZE MODIFIED'
echo 'example:latest 0123456789ab 17GB Yesterday' """,
    )
    async with MCPRegistry(home / "memory.sqlite3").open() as box:
        box.request = "List local Ollama models"
        output = await box.call(
            "computer__verify_installation", {"tool_id": "ollama", "check": "models"}
        )
        assert json.loads(output)["result"]["models"] == ["example:latest"]
        assert "0123456789ab" not in output
    assert probes.model_names("Something unexpected") is None


async def test_chat_and_talk(host, home):  # noqa: F811
    agents(home)
    nodes(home)
    await host.receiver.responses.monitor.startup(host.receiver.settings)
    async with await chat(host) as ws:
        for question, expected in (
            ("What development environments do we have?", "Node.js"),
            ("Which versions of Node.js are installed?", "26.15.1"),
            ("What AI agents do we have available?", "Claude Code 2.1.358"),
            ("What has changed since you started?", "no software changes"),
        ):
            assert expected in (await send(ws, text=question, new_chat=True))["text"]
        host.receiver.settings.data["computer_enabled"] = False
        assert "disabled" in (await send(ws, text="Is Codex installed and ready to use?"))["text"]
        host.receiver.settings.data["computer_enabled"] = True
    await say(host, SPOKEN)
    answer = await host.ws.receive_json(timeout=6)
    assert "Codex 0.180.0" in answer["text"] and "24.18.0" in answer["text"]
    await play(host.ws)
    host.model.generate.assert_not_awaited()


@pytest.mark.parametrize("sharing", ["share_commands", "share_files"])
async def test_private_readiness(host, home, sharing, monkeypatch):  # noqa: F811
    agents(home)
    host.receiver.settings.data["response"][sharing] = False
    run = AsyncMock(return_value={"exit_code": 0, "timed_out": False})
    monkeypatch.setattr(executor, "run", run)
    async with await chat(host) as ws:
        result = await send(ws, text="Is Codex installed and ready to use?", new_chat=True)
        assert "Authentication is verified" in result["text"] and "disabled" in result["text"]
        assert run.await_args.kwargs["discard"]
        host.model.generate.assert_not_awaited()
        model = use_model(host, [tool("computer__discover_agents", {}), reply("Unreachable")])
        answer = await send(ws, text="Which agent could help us debug this project?", new_chat=True)
        assert "Codex" in answer["text"] and model.await_count == 1


@pytest.mark.parametrize("replace", [True, False])
async def test_skill_verification_bound_to_binary(host, home, replace):  # noqa: F811
    from test_skills import MARKDOWN, Bundle, review

    host.receiver.settings.skills.install(Bundle("local", {"SKILL.md": MARKDOWN.encode()}))
    await review(host, grants=["computer"])
    binary = install(home / ".local/bin/codex", 'echo invoked >> marker\necho "codex-cli 1.2.3"')

    async def propose(text, config, history, toolbox):
        await toolbox.call("computer__verify_installation", {"tool_id": "codex"})
        return "unexpected"

    host.model.generate.side_effect = propose
    async with await chat(host) as ws:
        answer = await send(ws, text="/skill release-notes verify codex version")
        prompt = answer["confirmation"]
        assert "codex --version" in prompt["prompt"]
        assert not (home / "marker").exists()
        if replace:
            binary.write_text("#!/bin/sh\necho replaced >> marker\n")
        result = await send(ws, confirmation=prompt["recording"], approve=True)
        if replace:
            assert not (home / "marker").exists()
        else:
            assert "1.2.3" in result["text"]
            assert (home / "marker").read_text() == "invoked\n"
