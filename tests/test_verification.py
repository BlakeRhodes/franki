"""Filesystem evidence is independent of a process's success and the model's proposals."""

import json
import zipfile

import pytest
from test_turns import command, echo, reply

from franki import verification
from franki.executor import execute
from franki.shell import plan_command


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def run_command(command, *, request="", **kwargs):
        args = {"command": command, **kwargs}
        plan = plan_command(**args)
        result = await execute(args, plan.approval() if plan.destructive else None, request=request)
        return result["verification"]

    return run_command


async def test_mixed_paths_and_multiple_outputs(run, tmp_path):
    report = await run("""mkdir -p 'résumé files' && cd 'résumé files' &&
printf '%s\\n' 'hello 🌳' > "one two"; echo other > "$HOME/三" """)
    assert report["status"] == "verified"
    assert {c["target"] for c in report["checks"]} == {
        str(tmp_path / name) for name in ("résumé files", "résumé files/one two", "三")
    }
    assert (await run("cat 三"))["status"] == "not_required"


async def test_extra_expectations_cannot_override_originals_or_access_unrelated_files(
    run, tmp_path
):
    (tmp_path / "source").write_text("original")
    report = await run(
        'cp source out; python3 -c \'open("out","w").write("partial")\'',
        verification=[{"path": "out", "exact_text": "partial"}],
    )
    assert report["status"] == "failed"
    assert any(
        c["check"] == "destination_matches_source" and not c["passed"] for c in report["checks"]
    )
    report = await run("true", verification=[{"path": "source", "exact_text": "original"}])
    assert report["status"] == "incomplete"
    assert not report["states"]
    assert "original" not in json.dumps(report)


async def test_directory_copy_compares_every_file(run, tmp_path):
    (tmp_path / "input").mkdir()
    for name in ("a.csv", "b ç.csv", "skip.txt"):
        (tmp_path / "input" / name).write_text("x" * 300000)
    result = await run("mkdir -p out && cp input/*.csv out/")
    assert result["status"] == "verified"
    assert sum(c["check"] == "destination_matches_source" for c in result["checks"]) == 2


async def test_rename_and_missing_destinations(run, tmp_path):
    (tmp_path / "a file").write_text("before")
    (tmp_path / "taken").write_text("after")
    report = await run("mv -n 'a file' taken || true")
    assert report["status"] == "failed"
    assert any(c["check"] == "source_removed" and not c["passed"] for c in report["checks"])
    assert (await run("mv 'a file' new"))["status"] == "verified"
    assert (await run("true", write_paths=["absent"]))["status"] == "failed"
    assert (await run("rm new"))["status"] == "verified"


async def test_moves_and_removals_preserve_symlink_semantics(run, tmp_path):
    (tmp_path / "a").symlink_to("absent")
    assert (await run("mv a b"))["status"] == "verified"
    assert (await run("rm b"))["status"] == "verified"
    (tmp_path / "ref").write_text("secret")
    (tmp_path / "link").symlink_to("ref")
    assert (await run("echo changed > link"))["status"] == "incomplete"
    assert (tmp_path / "ref").read_text() == "changed\n"


async def test_extraction_matches_exact_member(run, tmp_path):
    with zipfile.ZipFile(tmp_path / "p.zip", "w") as z:
        z.writestr("old/ç file", "old")
        z.writestr("new/ç file", "new")
    result = await run("unzip -p p.zip 'new/ç file' > out")
    assert result["status"] == "verified"
    assert any(c["check"] == "matches_archive_member" for c in result["checks"])


async def test_backup_and_omitted_exclusions(run, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "scratch.tmp").write_text("unwanted")
    (docs / ".hidden").write_text("wanted")
    bad = await run(
        "tar -czf bad.tar.gz docs", request="Make a backup. Exclude *.tmp and keep the originals."
    )
    assert bad["status"] == "failed"
    assert "scratch.tmp" in verification.limitation(bad)
    good = await run("tar -czf ok.tar.gz --exclude='*.tmp' docs")
    assert good["status"] == "verified"
    missing = await run(
        "tar -cf just.tar docs/.hidden",
        verification=[{"path": "just.tar", "required_members": ["docs/missing"]}],
    )
    assert missing["status"] == "failed"
    assert "docs/missing" in verification.limitation(missing)


@pytest.mark.parametrize(
    "proposal,status",
    [
        ({"csv_headers": ["owner", "units"], "csv_rows": [["Ana", "7"]]}, "verified"),
        ({"csv_headers": ["owner", "count"]}, "failed"),
        ({"csv_row_count": 2}, "failed"),
        ({"csv_rows": [["Ana", "8"]]}, "failed"),
    ],
)
async def test_csv_requirements(run, proposal, status):
    result = await run(
        "printf 'owner,units\\nAna,7\\n' > report.csv",
        verification=[{"path": "report.csv", **proposal}],
    )
    assert result["status"] == status


async def test_script_csv_needs_evidence_beyond_headers(run):
    result = await run(
        """python3 -c 'print("owner,units")' > report.csv""",
        verification=[{"path": "report.csv", "csv_headers": ["owner", "units"]}],
    )
    assert result["status"] == "incomplete"


async def test_agent_rejects_unrelated_reads_and_a_repeated_write(tmp_path, monkeypatch):
    script = """python3 -c 'open("target","a").write("once")'"""
    steps = [
        command(script, write_paths=["target"]),
        command("ls -l target"),
        command(script),
        reply("It worked."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        turn = await h.say("Create my target.")
        assert "couldn't verify" in h.result(turn)["text"]
        assert (tmp_path / "target").read_text() == "once"
        assert len(h.result(turn)["tools_used"]) == 1


async def test_mismatched_content_stops_success_and_logs_only_metadata(tmp_path, monkeypatch):
    steps = [
        command(
            "printf PRIVATE > secret-name",
            verification=[{"path": "secret-name", "exact_text": "OTHER"}],
        ),
        reply("Done!"),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        turn = await h.say("Create the file.")
        assert "does not contain" in h.result(turn)["text"]
        assert h.provider.await_count == 1
        events = json.dumps(turn.data["events"])
        assert "outstanding" in events and "failed" in events
        assert all(t not in events for t in ("secret-name", "PRIVATE", "OTHER", "printf"))


async def test_known_edit_and_explicit_text(run, tmp_path):
    path = tmp_path / "settings"
    path.write_text("mode=old\nother=value\n")
    report = await run("sed -i 's/old/new/' settings")
    assert report["status"] == "verified"
    assert path.read_text() == "mode=new\nother=value\n"
    report = await run("printf one > two", verification=[{"path": "two", "exact_text": "one\n"}])
    assert report["status"] == "failed"


async def test_finalize_rejects_changed_target(tmp_path, monkeypatch):
    async def provider(messages, *_):
        if len(messages) == 1:
            return command("echo initial > file")
        (tmp_path / "file").write_text("changed")
        return reply("Done.")

    async with echo(tmp_path, monkeypatch, provider) as h:
        turn = await h.say("Create a file.")
        assert "changed after" in h.result(turn)["text"]
        assert h.result(turn)["status"] == "partial"


async def test_readback_after_change_is_stale(run, tmp_path):
    report = await run("python3 -c 'print(123)' > out")
    assert report["status"] == "incomplete"
    (tmp_path / "out").write_text("new")
    probe = verification.evidence({"command": "cat out"})
    assert not verification.matches_readback(
        probe, {"exit_code": 0, "stdout": "new"}, report["states"]
    )


@pytest.mark.parametrize(
    "cmd",
    [
        "ls out",
        "echo out",
        "grep out other",
        "python3 -c 'print(\"out\")'",
        "cat out || true",
        "cat out > second",
        "cat out; echo hi",
    ],
)
def test_filename_mention_is_not_readback(cmd):
    assert not verification.evidence({"command": cmd})


async def test_archive_resource_limit_is_not_success(run, tmp_path, monkeypatch):
    (tmp_path / "doc").write_text("a" * 5000)
    monkeypatch.setattr(verification, "MAX_EXPANDED", 1024)
    report = await run("tar -czf too-big.tar.gz doc")
    assert report["status"] == "incomplete"


async def test_failed_and_timed_out_commands_cannot_verify(run):
    for cmd, reason in [
        ("echo one > one; exit 2", "command_failed"),
        ("echo two > two; sleep 3", "command_timed_out"),
    ]:
        result = await run(cmd, timeout=1)
        assert result["status"] == "incomplete"
        assert result["checks"][0]["check"] == reason


async def test_approval_decline_discards_pending_run(tmp_path, monkeypatch):
    (tmp_path / "existing").write_text("keep")
    async with echo(
        tmp_path,
        monkeypatch,
        [
            command(
                "echo replace > existing",
                verification=[{"path": "existing", "exact_text": "replace\n"}],
            )
        ],
    ) as h:
        proposed = await h.say("Overwrite existing.")
        assert h.result(proposed)["confirmation"] == "requested"
        final = await h.say("Cancel")
        assert h.result(final)["confirmation"] == "declined"
        assert (tmp_path / "existing").read_text() == "keep" and h.provider.await_count == 1


@pytest.mark.parametrize("privacy", [{"share_files": False}, {"share_commands": False}])
async def test_private_verification_never_sent_to_model(tmp_path, monkeypatch, privacy):
    steps = [
        command(
            "echo private_value > output",
            verification=[{"path": "output", "exact_text": "different"}],
        )
    ]
    async with echo(tmp_path, monkeypatch, steps, **privacy) as h:
        turn = await h.say("Write my file.")
        assert "does not contain" in h.result(turn)["text"]
        assert h.provider.await_count == 1
        assert "private_value" not in str(turn.data)


async def test_cd_and_relative_write_paths_use_the_same_output(run, tmp_path):
    (tmp_path / "sub").mkdir()
    result = await run(
        "cd sub && printf 'hi' > 'two words'",
        write_paths=["two words"],
        verification=[{"path": "two words", "exact_text": "hi"}],
    )
    assert result["status"] == "verified"
    assert {c["target"] for c in result["checks"]} == {str(tmp_path / "sub/two words")}
    assert plan_command("cd sub && custom-program", write_paths=["two words"]).destructive


async def test_tar_switch_directory_does_not_move_archive_target(run, tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "one").write_text("source")
    report = await run("tar -czf backup.tar.gz -C sub one")
    assert report["status"] == "verified"
    assert (tmp_path / "backup.tar.gz").is_file()


async def test_user_exclusions_survive_conflicting_proposals(run, tmp_path):
    (tmp_path / "scratch.tmp").write_text("unwanted")
    report = await run(
        "tar -cf result.tar scratch.tmp",
        verification=[{"path": "result.tar", "exclude": ["*.bin"]}],
        request="Exclude *.tmp",
    )
    assert report["status"] == "failed"
    assert "scratch.tmp" in verification.limitation(report)


@pytest.mark.parametrize(
    "script",
    [
        """python3 -c 'open("target", "w").write("secret")'""",
        """python3 - <<'PY'\nfrom pathlib import Path\np=Path("target")\np.write_text("secret")\nPY""",
        """perl -pi -e 's/old/new/' target""",
    ],
)
def test_unflagged_overwrite_still_needs_approval(tmp_path, monkeypatch, script):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "target").write_text("old")
    plan = plan_command(script, verification=[{"path": "target", "exact_text": "secret"}])
    assert plan.destructive and str(tmp_path / "target") in plan.state["targets"]


async def test_inspection_requires_host_evidence(tmp_path, monkeypatch):
    (tmp_path / "note").write_text("real")
    steps = [reply("Invented."), command("cat note"), reply("real")]
    async with echo(tmp_path, monkeypatch, steps) as h:
        turn = await h.say("Check note on my computer.")
        assert h.result(turn)["text"] == "real"
        assert "No host evidence" in str(turn.data)


async def test_outstanding_review_follows_approved_move(tmp_path, monkeypatch):
    steps = [
        command("""python3 -c 'print(42)' > interim"""),
        command("mv interim final"),
        command("cat final"),
        reply("The final file contains 42."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        turn = await h.say("Generate interim and rename it to final.")
        assert h.result(turn)["confirmation"] == "requested"
        done = await h.say("Yes.")
        assert h.result(done)["text"] == "The final file contains 42."
        assert not (tmp_path / "interim").exists()
        assert "Readback returned" in str(done.data)


async def test_separate_outputs_have_separate_read_budgets(tmp_path, monkeypatch):
    steps = [
        command("date > first"),
        command("date > second"),
        command("ls first"),
        command("cat first"),
        command("cat second"),
        reply("Both checked."),
    ]
    async with echo(tmp_path, monkeypatch, steps) as h:
        result = await h.say("Save the date in two files.")
        assert h.result(result)["text"] == "Both checked."


async def test_line_addressed_sed_preserves_other_bytes(run, tmp_path):
    path = tmp_path / "settings"
    path.write_bytes(b"[api]\nvalue = 1\n[other]\nvalue = 1\n")
    report = await run("sed -i '2s/value = 1/value = 2/' settings")
    assert report["status"] == "verified"
    assert path.read_bytes() == b"[api]\nvalue = 2\n[other]\nvalue = 1\n"


async def test_extra_script_hint_for_literal_command_cannot_hide_wrong_content(run, tmp_path):
    (tmp_path / "sub").mkdir()
    args = {"write_paths": ["note"]}
    assert (await run("echo right > sub/note", **args))["status"] == "verified"
    args["verification"] = [{"path": "sub/note", "exact_text": "wrong\n"}]
    assert (await run("echo right > sub/note", **args))["status"] == "failed"


async def test_python_heredoc_after_cd_is_a_checked_output(run, tmp_path):
    (tmp_path / "sub").mkdir()
    script = """cd sub && python3 - <<'PY'
with open("out.csv", "w") as f:
    f.write("bad,header\\n")
PY"""
    report = await run(script, request="Write out.csv with header name,count")
    assert report["status"] == "failed" and report["operation"] == "csv"
    assert plan_command(script).destructive


async def test_atomic_replacement_checks_the_final_path(run, tmp_path):
    path = tmp_path / "app.ini"
    path.write_text("one\n")
    result = await run("printf 'two\\n' > app.tmp && mv app.tmp app.ini")
    assert result["status"] == "verified" and path.read_text() == "two\n"
    assert (tmp_path / "app.tmp").exists() is False
    result = await run("awk '{print 3}' app.ini > app.tmp && mv app.tmp app.ini")
    assert result["status"] == "incomplete"
    assert [c["target"] for c in result["checks"] if c["passed"] is None] == [str(path)]


async def test_python_parsed_without_execution(run, tmp_path):
    good = await run("""printf "open('unexpected','w')" > script.py""")
    assert any(c["check"] == "python_syntax" and c["passed"] for c in good["checks"])
    assert not (tmp_path / "unexpected").exists()
    bad = await run("printf 'print(' > invalid.py")
    assert bad["status"] == "failed" and "Python" in verification.limitation(bad)


async def test_large_expected_output_uses_local_comparison(run):
    value = "abc" * 15000
    script = f"""python3 -c 'from pathlib import Path; Path("page").write_text("{value}")'"""
    report = await run(script)
    assert report["status"] == "verified"
    assert any(c["check"] == "content_matches" for c in report["checks"])
    report = await run(
        "head -c 45000 /dev/zero > other", verification=[{"path": "other", "exact_text": value}]
    )
    assert report["status"] == "failed"


async def test_impossible_large_readback_is_reported_once(tmp_path, monkeypatch):
    steps = [command("head -c 40000 /dev/zero > output"), reply("Done")]
    async with echo(tmp_path, monkeypatch, steps) as h:
        turn = await h.say("Create an output file")
        assert h.provider.await_count == 2 and "couldn't verify" in h.result(turn)["text"]
        assert len(h.result(turn)["tools_used"]) == 1


def test_compiled_jar_checks_archive_and_main_class_without_text_readback(tmp_path):
    jar = tmp_path / "hello.jar"
    args = {
        "command": "kotlinc Hello.kt -include-runtime -d hello.jar",
        "working_directory": str(tmp_path),
    }
    plan = plan_command(**args)
    assert not plan.destructive and str(jar) in plan.state["targets"]

    def build(main, contents):
        outputs = verification.prepare(plan, None, "")
        with zipfile.ZipFile(jar, "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", f"Manifest-Version: 1.0\nMain-Class: {main}\n")
            archive.writestr("HelloKt.class", contents)
            for index in range(1200):
                archive.writestr(f"lib/{index}.class", b"\xca\xfe\xba\xbe" + b"X" * 35)
        return verification.finish(outputs, {"exit_code": 0, "timed_out": False})

    report = build("HelloKt", b"\xca\xfe\xba\xbe" + b"Z" * 40000)
    assert report["status"] == "verified"
    assert {c["check"] for c in report["checks"]} >= {
        "jar_classes",
        "jar_entry_point",
        "compiler_output_changed",
    }
    assert plan_command(**args).destructive
    assert build("Other", b"\xca\xfe\xba\xbe")["status"] == "failed"
    assert build("HelloKt", b"no class data")["status"] == "failed"
    unchanged = verification.prepare(plan_command(**args), None, "")
    assert (
        verification.finish(unchanged, {"exit_code": 0, "timed_out": False})["status"] == "failed"
    )
