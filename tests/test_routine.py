"""The host grants narrow exceptions only for direct, bounded file operations."""

import json
import zipfile

import pytest

from franki.mcp_tools import MCPRegistry
from franki.policy import Decision, ToolPolicy
from franki.settings import Settings


@pytest.fixture
def computer(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    settings = Settings(tmp_path / "settings")
    registry = MCPRegistry(tmp_path / "memory.sqlite3", settings=settings)

    async def run(request, command, **kwargs):
        async with registry.open() as box:
            box.request = request
            return json.loads(
                await box.call("computer__run_command", {"command": command, **kwargs})
            )

    return home, settings, run


async def test_edit_only_the_requested_line_and_leave_no_files(computer):
    home, settings, run = computer
    path = home / "app.ini"
    path.write_bytes(b"[web]\nport = 8080\n[other]\nport = 8080\n")
    request = "In app.ini change only the web port to 9091."
    cmd = "sed -i '2s/port = 8080/port = 9091/' -- app.ini"
    result = await run(request, cmd, destructive=True, write_paths=["app.ini"])
    assert result["ok"] and result["result"]["verification"]["status"] == "verified"
    assert path.read_bytes() == b"[web]\nport = 9091\n[other]\nport = 8080\n"
    assert list(home.iterdir()) == [path]
    settings.save_tool_policy({"strict_computer_approvals": True})
    assert Settings(settings.directory).strict_computer_approvals
    assert (await run(request, cmd))["error"] == "confirmation_required"
    assert (await run("Rename app.ini to new", "mv -n app.ini new"))[
        "error"
    ] == "confirmation_required"
    settings.save_tool_policy({"strict_computer_approvals": False})
    assert (await run("Rename app.ini to new", "mv app.ini new", destructive=True))["ok"]
    assert [p.name for p in home.iterdir()] == ["new"]


@pytest.mark.parametrize(
    "request_text,command",
    [
        ("Read app.ini and describe any edits", "sed -i 's/old/new/' app.ini"),
        ("Edit other.ini using app.ini", "sed -i 's/old/new/' app.ini"),
        ("Edit app.ini.bak", "sed -i 's/old/new/' app.ini"),
        ("Do not edit app.ini", "sed -i 's/old/new/' app.ini"),
        ("Edit app.ini", "sed -i.bak 's/old/new/' app.ini"),
        ("Edit app.ini", "sed -i 's/old/new/e' app.ini"),
        ("Edit app.ini", "sed -i 's/old/new/' app.ini && rm other"),
        ("Edit app.ini", "sed -i 's/old/new/' app.ini other"),
        ("Edit app.ini", "sed -i 's/old/new/' $(echo app.ini)"),
        ("Edit app.ini", "echo new > app.ini"),
        ("Edit app.ini", """python3 -c 'open("app.ini", "w").write("new")'"""),
        ("Rename app.ini to other", "mv app.ini other"),
        ("Rename app.ini to final notes.txt", "mv -n app.ini notes.txt"),
        ("Rename app.ini to other.ini", "mv -n app.ini new"),
        ("Rename app.ini to new", "mv -n other new"),
        ("Move app.ini", "mv app.ini new; rm other"),
        ("Move app.ini", "sudo mv app.ini new"),
        ("Move app.ini", "env sudo mv app.ini new"),
        ("Move app.ini", "mv -- app.ini new &"),
        ("Delete app.ini", "rm app.ini"),
        ("Copy app.ini to other", "cp app.ini other"),
        ("Edit alias", "sed -i 's/old/new/' alias"),
    ],
)
def test_still_asks_for_confirmation(tmp_path, request_text, command):
    (tmp_path / "app.ini").write_text("old")
    (tmp_path / "alias").symlink_to("app.ini")
    (tmp_path / "other").write_text("keep")
    args = {"command": command, "working_directory": str(tmp_path)}
    assert (
        ToolPolicy().authorize("computer", "run_command", args, request=request_text)
        == Decision.CONFIRM
    )


async def test_batch_moves_and_copies_check_real_destinations(computer):
    home, _, run = computer
    for name in ("a", "b c"):
        (home / name).write_text(name)
    assert (await run("Create out", "mkdir -p out", destructive=True))["ok"]
    result = await run("Copy the files to out", "cp -n -- a 'b c' out/", destructive=True)
    assert result["ok"] and result["result"]["verification"]["status"] == "verified"
    (home / "out/a").write_text("existing")
    assert (await run("Move both into out", "mv a 'b c' out"))["error"] == "confirmation_required"
    assert (home / "out/a").read_text() == "existing"
    (home / "dest").mkdir()
    result = await run("Move both into dest", "mv -- a 'b c' dest")
    assert result["ok"] and result["result"]["verification"]["status"] == "verified"
    assert (home / "dest/b c").read_text() == "b c"
    assert not (home / "a").exists()


async def test_new_archive_output_but_not_replacement(computer):
    home, _, run = computer
    with zipfile.ZipFile(home / "vendor.zip", "w") as archive:
        archive.writestr("docs/a b", "release")
    cmd = "unzip -p vendor.zip 'docs/a b' > release"
    result = await run("Extract release", cmd, destructive=True)
    assert result["ok"] and result["result"]["verification"]["status"] == "verified"
    assert (home / "release").read_text() == "release"
    assert (await run("Extract release", cmd))["error"] == "confirmation_required"


async def test_home_relative_copy_and_edit_from_another_working_directory(computer):
    home, _, run = computer
    (home / "Lab/out").mkdir(parents=True)
    (home / "Lab/a").write_text("old")
    prefix = "Work in ~/Lab on my computer. "
    copy = await run(prefix + "Copy a to out", "cp -n ~/Lab/a ~/Lab/out/")
    assert copy["ok"] and (home / "Lab/out/a").read_text() == "old"
    edit = "sed -i 's/old/new/' ~/Lab/a"
    assert (await run(prefix + "Edit a", edit))["ok"]
    assert (home / "Lab/a").read_text() == "new"
    assert not (await run(prefix + "Edit a", edit))["ok"]
    assert (await run(prefix + "Edit a", "sed -i 's/old/new/' ~/Lab/out/a"))[
        "error"
    ] == "confirmation_required"


async def test_new_target_during_preparation_is_never_overwritten(computer, monkeypatch):
    from franki import verification

    home, _, run = computer
    (home / "a").write_text("original")
    prepare = verification.prepare

    def race(*args):
        outputs = prepare(*args)
        (home / "b").write_text("other")
        return outputs

    monkeypatch.setattr(verification, "prepare", race)
    assert not (await run("Rename a to b", "mv a b"))["ok"]
    assert (home / "a").read_text() == "original"
    assert (home / "b").read_text() == "other"


async def test_wildcard_copy_uses_literal_matches_and_keeps_existing_files(computer):
    home, _, run = computer
    (home / "Lab/out").mkdir(parents=True)
    name = "$(touch unexpected).csv"
    (home / "Lab" / name).write_text("literal")
    (home / "Lab/b.csv").write_text("second")
    (home / "Lab/c.txt").write_text("ignore")
    command = "cp -n ~/Lab/*.csv ~/Lab/out/"
    result = await run("Copy the CSV files", command, destructive=True)
    assert result["ok"] and result["result"]["verification"]["status"] == "verified"
    assert (home / "Lab/out" / name).read_text() == "literal"
    assert not (home / "unexpected").exists() and not (home / "Lab/out/c.txt").exists()
    (home / "Lab/out/b.csv").write_text("keep")
    await run("Copy the CSV files", command)
    assert (home / "Lab/out/b.csv").read_text() == "keep"
    overwrite = await run("Copy the CSV files", "cp ~/Lab/*.csv ~/Lab/out/")
    assert overwrite["error"] == "confirmation_required"


async def test_missing_copy_source_returns_error_instead_of_requesting_approval(computer):
    home, _, run = computer
    (home / "dest").mkdir()
    result = await run("Copy missing into dest", "cp -n -- missing dest/")
    assert not result["ok"]
    assert result["result"]["exit_code"] != 0
    assert not list((home / "dest").iterdir())


@pytest.mark.parametrize(
    "source", [r"~/Lab/Team\ hours.csv", "~/Lab/'Team hours.csv'", '~/Lab/"Team hours.csv"']
)
async def test_copy_escaped_space_with_declared_target(computer, source):
    home, _, run = computer
    (home / "Lab/out").mkdir(parents=True)
    (home / "Lab/Team hours.csv").write_text("new")
    result = await run(
        "Copy the CSV files",
        f"cp -n {source} ~/Lab/out/",
        write_paths=["Lab/out/Team hours.csv"],
    )
    assert result["ok"] and result["result"]["verification"]["status"] == "verified"
    assert (home / "Lab/out/Team hours.csv").read_text() == "new"
