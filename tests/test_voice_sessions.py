"""Voice continuity and on-demand recall, with no live provider dependency."""

import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_memory import Clock
from test_turns import command, echo, reply, tool

from franki.conversation import Conversations
from franki.memory import MemoryStore
from franki.settings import ResponseSettings


@pytest.mark.parametrize("fixture", ["conversations.tsv", "conversations_heldout.tsv"])
async def test_subject_changes_and_returns_never_select_history(tmp_path, fixture):
    clock = Clock()
    store = MemoryStore(tmp_path / "archive.sqlite3", clock)
    manager = Conversations(store)
    config = ResponseSettings()
    try:
        with Path(__file__).with_name(fixture).open() as stream:
            cases = list(csv.DictReader(stream, delimiter="\t"))
        for i, row in enumerate(cases):
            ids = []
            for field in ("initial", "followup", "change", "return", "recall"):
                if field in ("return", "recall"):
                    clock.now += 3600 if field == "return" else 21601
                name = f"{i}-{field}.wav"
                text = row[field]
                ctx = await manager.prepare(text, config, name)
                if field in ("initial", "return", "recall"):
                    assert not ctx.history and not ctx.memories
                ids.append(ctx.topic["id"])
                manager.complete(ctx, name, text, row["assistant"] if field == "initial" else "OK")
            assert ids[0] == ids[1] == ids[2]
            assert len(set(ids)) == 3
            matches = store.search(row["initial"], kind="conversation")["matches"]
            original = next(m for m in matches if m["conversation_id"] == ids[0])
            assert row["followup"] in str(store.read(original["id"], context=1))
            assert store.current_topic()["id"] == ids[-1]
            clock.now += 1800
    finally:
        store.close()


async def test_voice_recall_reads_archived_neighbors_without_reopening(tmp_path, monkeypatch):
    yesterday = (datetime.now() - timedelta(days=1)).replace(hour=12).timestamp()
    async with echo(tmp_path, monkeypatch, []) as h:
        store = h.store
        now = store.clock
        store.clock = lambda: yesterday
        old = store.select_topic(None, "New conversation")
        anchor = store.archive_turn(old, "a", "Plan the greenhouse", "Where should it go?")
        store.archive_turn(old, "b", "By the barn.", "Agreed.")
        store.clock = now
        h.provider.side_effect = [
            reply("Good morning."),
            tool(
                "memory__search_memory",
                {"query": "greenhouse", "kind": "conversation", "day": "yesterday"},
            ),
            tool("memory__read_memory", {"memory_id": anchor, "context": 1}),
            reply("We agreed on a spot by the barn."),
        ]
        first = await h.say("Hello")
        second = await h.say("What did we decide about the greenhouse yesterday?")
        assert h.result(second)["topic"]["id"] == h.result(first)["topic"]["id"]
        assert store.thread(old["id"])["state"] == "archived"
        assert "barn" not in str(h.provider.await_args_list[1].args[0])
        search = json.loads(h.provider.await_args_list[2].args[0][-1]["output"])["result"]
        assert [m["id"] for m in search["matches"]] == [anchor]
        entry = json.loads(h.provider.await_args_list[3].args[0][-1]["output"])["result"]
        assert "By the barn" in entry["after"][0]["content"]
        assert "barn" in h.result(second)["text"]
        assert h.provider.await_count == 4


async def test_voice_reset_cancels_approval_and_starts_separate_turn(tmp_path, monkeypatch):
    target = tmp_path / "example"
    target.write_text("original")
    async with echo(
        tmp_path, monkeypatch, [command("printf changed > example"), reply("Ready.")]
    ) as h:
        first = await h.say("Change example.")
        assert h.voice.valid()
        second = await h.say("Start a new conversation.")
        assert h.result(second)["topic"]["id"] != h.result(first)["topic"]["id"]
        assert not h.voice.valid() and second.turn is not first.turn
        assert second.data["metadata"]["history_turns"] == 0
        assert target.read_text() == "original"


async def test_spoken_decision_refreshes_voice_timer_without_extending_approval(
    tmp_path, monkeypatch
):
    target = tmp_path / "example"
    target.write_text("original")
    clock = Clock()
    async with echo(
        tmp_path, monkeypatch, [command("printf changed > example"), reply("Hello.")]
    ) as h:
        h.store.clock = clock
        first = await h.say("Change example.")
        deadline = h.voice.deadline
        clock.now += 10
        await h.say("What did you say?")
        assert h.voice.deadline == deadline
        clock.now += 10
        await h.say("Cancel")
        assert not h.voice.valid() and target.read_text() == "original"
        clock.now += 1799
        followup = await h.say("Hello.")
        assert h.result(followup)["topic"]["id"] == h.result(first)["topic"]["id"]
