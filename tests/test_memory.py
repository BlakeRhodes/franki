import json
import sqlite3
from datetime import datetime

import pytest
from langchain_core.messages.utils import count_tokens_approximately

from franki.conversation import Conversations
from franki.memory import TOPIC_TIMEOUT, MemoryStore
from franki.settings import ResponseSettings


class Clock:
    def __init__(self):
        self.now = 10000.0

    def __call__(self):
        return self.now


@pytest.fixture
def memory(tmp_path):
    clock = Clock()
    store = MemoryStore(tmp_path / "memory.sqlite3", clock)
    yield store, clock
    store.close()


def test_topic_isolation_and_independent_rolling_expiry(memory):
    store, clock = memory
    office = store.select_topic(None, "Office cables")
    store.archive_turn(office, "office.wav", "The spare cable is in the drawer.", "Noted.")
    clock.now += 600
    tea = store.select_topic(None, "Tea preferences")
    store.archive_turn(tea, "tea.wav", "I prefer green tea.", "Green tea it is.")
    clock.now += 600
    store.select_topic(office["id"], office["title"])
    office_context = store.context(office["id"])
    assert [m["content"] for m in office_context] == ["The spare cable is in the drawer.", "Noted."]
    assert "tea" not in json.dumps(office_context)
    clock.now += TOPIC_TIMEOUT - 600
    assert not store.context(tea["id"])
    assert store.context(office["id"])
    clock.now += 600
    assert not store.context(office["id"])
    assert not store.active_topics()
    assert store.current_topic() is None
    # Expiring live context never erases the searchable archive.
    matches = store.search("spare cable")["matches"]
    assert matches
    assert "drawer" in store.read(matches[0]["id"])["content"]


def test_expired_topic_cannot_be_reactivated_with_its_old_context(memory):
    store, clock = memory
    old = store.select_topic(None, "Old topic")
    store.archive_turn(old, "old.wav", "Old detail", "Old answer")
    clock.now += TOPIC_TIMEOUT
    new = store.select_topic(old["id"], old["title"])
    assert new["id"] != old["id"]
    assert store.context(new["id"]) == []
    assert store.context(old["id"]) == []


def test_note_deduplication_persistence_and_private_database(tmp_path):
    path = tmp_path / "memory.sqlite3"
    store = MemoryStore(path)
    first = store.remember("Preferences", "The user prefers green tea.")
    second = store.remember("Preferences", "The user prefers green tea.")
    assert first["saved"] and first["id"] == second["id"]
    store.close()
    restored = MemoryStore(path)
    assert restored.read(first["id"])["content"] == "The user prefers green tea."
    assert len(restored.search("green tea")["matches"]) == 1
    assert path.stat().st_mode & 0o777 == 0o600
    restored.close()


def test_regeneration_replaces_one_turn_but_repeated_utterances_are_kept(memory):
    store, _ = memory
    topic = store.select_topic(None, "Greetings")
    store.archive_turn(topic, "a.wav", "Hello", "Hi")
    store.archive_turn(topic, "a.wav", "Hello", "Hello again")
    store.archive_turn(topic, "b.wav", "Hello", "Hello again")
    assert len(store.context(topic["id"])) == 4
    assert store.context(topic["id"], "a.wav") == [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hello again"},
    ]


def test_keyword_search_pagination_and_literal_query_handling(memory):
    store, _ = memory
    for number in range(4):
        store.remember("Workshop", f"Cable number {number} is stored in the office.")
    first = store.search('"Cable" OR (office)', limit=2, offset=0)["matches"]
    second = store.search("Cable office", limit=2, offset=2)["matches"]
    assert len(first) == len(second) == 2
    assert {e["id"] for e in first}.isdisjoint(e["id"] for e in second)
    assert store.search("!!!")["matches"] == []
    assert store.read("missing") == {"found": False}


class Router:
    def __init__(self):
        self.selected = None
        self.calls = []

    async def choose_topic(self, text, config, candidates, active):
        self.calls.append((text, candidates, active))
        return {
            "action": ("continue" if active and active["id"] == self.selected else "resume")
            if self.selected
            else "new",
            "topic_id": self.selected,
            "title": text,
        }


async def test_history_is_isolated_on_switch_and_resume(memory):
    store, _ = memory
    conversations = Conversations(store)
    router = Router()
    config = ResponseSettings()
    office = await conversations.prepare(router, "Office cables", config, "a.wav")
    assert office.history == []
    conversations.complete(office, "a.wav", "Office cables", "The cable is in the drawer.")
    tea = await conversations.prepare(router, "Tea preference", config, "b.wav")
    assert tea.history == []
    conversations.complete(tea, "b.wav", "Tea preference", "You prefer green tea.")
    router.selected = office.topic["id"]
    followup = await conversations.prepare(router, "Where was the cable?", config, "c.wav")
    assert followup.topic["id"] == office.topic["id"]
    assert [m["content"] for m in followup.history] == [
        "Office cables",
        "The cable is in the drawer.",
    ]
    assert router.calls[-1][2]["recent"] != followup.history
    assert not followup.memories
    assert all("recent" in t and "elapsed_seconds" in t for t in router.calls[-1][1])


async def test_invalid_routing_starts_fresh_and_cannot_load_expired_context(memory):
    store, clock = memory
    old = store.select_topic(None, "Expired")
    store.archive_turn(old, "a.wav", "Old private detail", "Old reply")
    clock.now += TOPIC_TIMEOUT
    router = Router()
    router.selected = old["id"]
    context = await Conversations(store).prepare(
        router, "New utterance", ResponseSettings(), "b.wav"
    )
    assert context.history == []
    assert context.routing_error
    assert context.topic["id"] != old["id"]


async def test_retry_uses_existing_topic_without_duplicating_current_utterance(memory):
    store, _ = memory
    conversations = Conversations(store)
    router = Router()
    first = await conversations.prepare(router, "Hello", ResponseSettings(), "a.wav")
    conversations.complete(first, "a.wav", "Hello", "Hi")
    repeated = await conversations.prepare(router, "Hello", ResponseSettings(), "a.wav")
    assert repeated.history == []
    assert repeated.topic["id"] == first.topic["id"]
    assert len(router.calls) == 1


async def test_reply_activity_resets_only_its_own_topic_timeout(memory):
    store, clock = memory
    conversations = Conversations(store)
    context = await conversations.prepare(Router(), "Office", ResponseSettings(), "a.wav")
    clock.now += 60
    conversations.complete(context, "a.wav", "Office", "Hello")
    clock.now += TOPIC_TIMEOUT - 1
    assert store.context(context.topic["id"])
    clock.now += 1
    assert not store.context(context.topic["id"])


def test_forget_note_removes_search_index_and_survives_restart(tmp_path):
    path = tmp_path / "memory.sqlite3"
    store = MemoryStore(path)
    forgotten = store.remember("Tea", "Jasmine preference")
    kept = store.remember("Tea", "Oolong preference")
    assert store.forget(forgotten["id"]) == {"deleted": True, "id": forgotten["id"]}
    assert store.forget(forgotten["id"])["deleted"] is False
    assert store.forget("missing")["reason"] == "not_found"
    store.close()
    restored = MemoryStore(path)
    try:
        assert restored.read(forgotten["id"]) == {"found": False}
        assert restored.search("Jasmine")["matches"] == []
        assert [m["id"] for m in restored.search("")["matches"]] == [kept["id"]]
        # Verify the external-content FTS index against the remaining table rows.
        restored.connection.execute(
            "INSERT INTO documents_search(documents_search, rank) VALUES ('integrity-check', 1)"
        )
        # Explicitly remembering the same note again remains possible.
        new = restored.remember("Tea", "Jasmine preference")
        assert new["id"] != forgotten["id"]
        assert len(restored.search("Jasmine")["matches"]) == 1
    finally:
        restored.close()


def test_forget_conversation_blocks_context_import_and_regeneration(tmp_path):
    database = tmp_path / "memory.sqlite3"
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    recording = recordings / "tea.wav"
    recording.touch()
    recording.with_suffix(".json").write_text(
        json.dumps({"status": "completed", "text": "Jasmine preference"})
    )
    store = MemoryStore(database)
    topic = store.select_topic(None, "Tea")
    store.archive_turn(topic, recording.name, "Jasmine preference", "Noted")
    store.archive_turn(topic, "other.wav", "Oolong preference", "Okay")
    memory_id = store.search("Jasmine")["matches"][0]["id"]
    assert store.forget(memory_id)["deleted"]
    assert [m["content"] for m in store.context(topic["id"])] == ["Oolong preference", "Okay"]
    store.close()
    restored = MemoryStore(database)
    try:
        restored.archive_turn(topic, recording.name, "Jasmine preference", "Regenerated")
        assert restored.search("Jasmine")["matches"] == []
        assert restored.read(memory_id) == {"found": False}
        assert len(restored.search("Oolong")["matches"]) == 1
        assert restored.topic_for_recording(recording.name) is None
        assert recording.exists()  # Forgetting memory leaves source files in place.
    finally:
        restored.close()


@pytest.mark.parametrize("memory_id", ["", "   ", None])
def test_forget_rejects_empty_id_without_changing_entries(memory, memory_id):
    store, _ = memory
    saved = store.remember("Tea", "Oolong")
    with pytest.raises(ValueError, match="memory ID"):
        store.forget(memory_id)
    assert store.read(saved["id"])["found"]


def test_nearby_turns_respect_topic_identity_order_privacy_and_forgetting(memory):
    store, clock = memory
    topic = store.select_topic(None, "Project")
    unrelated = store.select_topic(None, "Project")
    # Use identical timestamps to exercise the stable tie-breaker.
    for i in range(8):
        store.archive_turn(
            unrelated if i == 3 else topic,
            f"{i}.wav",
            f"Turn{i}",
            "ok",
            exposure=1 if i == 2 else 0,
        )
    store.forget(store.search("Turn5")["matches"][0]["id"])
    hidden = store.search("Turn2")["matches"][0]["id"]
    store.sharing_mask = 0
    store.exclude_recording = "7.wav"
    clock.now += TOPIC_TIMEOUT
    assert not store.context(topic["id"])
    anchor = store.search("Turn4")["matches"][0]["id"]
    entry = store.read(anchor, context=3)
    assert [m["content"] for m in entry["before"]] == [
        "User: Turn0\nFranki: ok",
        "User: Turn1\nFranki: ok",
    ]
    assert [m["content"] for m in entry["after"]] == ["User: Turn6\nFranki: ok"]
    assert "before" not in store.read(anchor)
    assert store.read(hidden, context=2) == {"found": False}
    assert store.search("Turn7")["matches"] == []
    assert len(store.search("")["matches"]) == 5
    assert not store.forget(hidden)["deleted"]
    with pytest.raises(ValueError):
        store.read(anchor, context=100)


def test_long_neighbors_have_a_readable_id_and_explicit_preview_limit(memory):
    store, _ = memory
    topic = store.select_topic(None, "Travel")
    store.archive_turn(topic, "a.wav", "Trip ideas?", "A" * 3000 + " Finish")
    store.archive_turn(topic, "b.wav", "Where next?", "North")
    anchor = store.search("North")["matches"][0]["id"]
    (neighbor,) = store.read(anchor, context=1)["before"]
    assert neighbor["truncated"] is True
    assert len(neighbor["content"]) == 2000
    assert store.read(neighbor["id"])["content"].endswith(" Finish")


def test_search_boosts_phrases_and_paginates_each_kind(memory):
    store, _ = memory
    topic = store.select_topic(None, "Orders")
    store.archive_turn(topic, "one.wav", "Tea in a green cup", "Okay")
    first = store.remember("Orders", "Try green tea")
    second = store.remember("Orders", "Green coffee")
    page = store.search("green tea", limit=1, kind="note")
    assert page["matches"][0]["id"] == first["id"]
    assert page["next_offset"] == 1
    page = store.search("green tea", limit=1, offset=page["next_offset"], kind="note")
    assert page["matches"][0]["id"] == second["id"]
    assert page["next_offset"] is None
    assert len(store.search("", kind="conversation")["matches"]) == 1
    assert store.search("green tea")["matches"][0]["id"] == first["id"]
    assert "after" not in store.read(first["id"], context=1)
    with pytest.raises(ValueError):
        store.search("green", kind="private")


async def test_archive_day_uses_creation_time_and_local_midnights(memory):
    store, clock = memory
    midnight = datetime(2026, 3, 9).timestamp()
    clock.now = midnight - 1
    first = store.remember("Pets", "Meet Juniper")
    clock.now = midnight
    topic = store.select_topic(None, "Pets")
    store.archive_turn(topic, "today.wav", "Where is Juniper?", "On the sofa.")
    store.remember("Pets", "Meet Juniper")  # The update does not change its creation date.
    yesterday = await store.asearch("Juniper", day="yesterday")
    assert [item["id"] for item in yesterday["matches"]] == [first["id"]]
    assert yesterday == store.search("Juniper", day="2026-03-08")
    assert not store.search("", day="today", kind="note")["matches"]
    assert len(store.search("", day="today", kind="conversation")["matches"]) == 1
    assert not store.search("Juniper", day="2026-03-10")["matches"]
    for day in ("later", "2026-02-31", "9999-12-31", 1):
        with pytest.raises(ValueError):
            store.search("", day=day)


async def test_router_failure_starts_clean(memory):
    store, clock = memory
    topic = store.select_topic(None, "Files")
    store.archive_turn(topic, "one.wav", "Create a table", "I made a file.")
    clock.now += 17
    router = Router()
    router.selected = "not-a-valid-id"
    context = await Conversations(store).prepare(
        router, "Now replace the letters", ResponseSettings(), "two.wav"
    )
    assert context.routing_error
    assert context.history == []
    assert context.diagnostics()["route"] == "fallback"


async def test_automatic_recall_filters_before_ranking_and_never_archives_the_prompt(memory):
    store, clock = memory
    config = ResponseSettings(share_files=False, share_commands=False)
    store.sharing_mask = 0
    note = store.remember("Plants", "Juniper belongs outside.")
    old = store.select_topic(None, "Garden")
    store.archive_turn(old, "garden.wav", "Juniper", "Water weekly.", exposure=0)
    clock.now += TOPIC_TIMEOUT
    restricted = store.select_topic(None, "Restricted")
    for i in range(8):
        store.archive_turn(restricted, f"hidden{i}.wav", "Juniper", "Never include.", exposure=1)
    router = Router()
    conversations = Conversations(store)
    text = "What about Juniper?"
    selected = await conversations.prepare(router, text, config, "next.wav")
    assert not selected.history
    assert len(selected.memories) == 2
    assert note["id"] in {entry["id"] for entry in selected.memories}
    assert "Never include" not in selected.prompt(text)
    assert "Water weekly" in selected.prompt(text)
    assert "outside" in selected.prompt(text)
    assert selected.prompt(text).endswith(text)
    assert router.calls[-1][2] is None
    assert "Restricted" not in str(router.calls)
    assert "outside" not in str(selected.diagnostics())
    conversations.complete(selected, "next.wav", text, "Okay.")
    latest = store.search("", kind="conversation")["matches"][0]
    assert store.read(latest["id"])["content"] == "User: What about Juniper?\nFranki: Okay."
    assert store.forget(note["id"])["deleted"]
    after = await conversations.prepare(router, text, config, "more.wav")
    assert "outside" not in after.prompt(text)
    assert "Never include" not in str(after.history)
    assert (
        await conversations.prepare(router, "Okay, can you do it?", config, "ok.wav")
    ).memories == []


async def test_recall_failure_keeps_recent_context_and_reports_diagnostic(memory, monkeypatch):
    store, _ = memory
    topic = store.select_topic(None, "Files")
    store.archive_turn(topic, "first.wav", "Document", "Created.")

    async def fail(*args, **kwargs):
        raise sqlite3.OperationalError("private details")

    router = Router()
    router.selected = topic["id"]
    monkeypatch.setattr(store, "recall", fail)
    context = await Conversations(store).prepare(
        router, "Read the document", ResponseSettings(), "next.wav"
    )
    assert len(context.history) == 2
    assert context.diagnostics()["recall_error"]
    assert "private details" not in str(context.diagnostics())


def test_smaller_provider_window_keeps_recent_complete_pairs_and_matching_metadata(memory):
    store, _ = memory
    topic = store.select_topic(None, "Files")
    for i in range(3):
        store.archive_turn(
            topic, f"file{i}.wav", f"Read file {i}", "A" * 80, activity=[{"tool": "read"}]
        )
    history = store.history(topic["id"], None, mask=3)
    target = count_tokens_approximately(history.messages[-2:])
    history.fit(target)
    assert len(history.messages) == 2 and history.messages[0]["content"] == "Read file 2"
    assert history.tokens == target
    assert history.trimmed and history.recent == 1
    assert history.recordings == ["file2.wav"] and history.actions == [1]
    history.fit(0)
    assert not history.messages and not history.recordings and history.tokens == 0


async def test_generic_file_reference_does_not_pull_in_other_old_documents(memory):
    store, clock = memory
    old = store.select_topic(None, "Files")
    store.archive_turn(old, "old.wav", "Create a file", "I created a file named old.txt.")
    clock.now += TOPIC_TIMEOUT
    latest = store.select_topic(None, "Documents")
    router = Router()
    router.selected = latest["id"]
    store.archive_turn(latest, "new.wav", "Make a table", "I made Frankie.md.")
    context = await Conversations(store).prepare(
        router, "In the file you just created.", ResponseSettings(), "followup.wav"
    )
    assert not context.memories and "old.txt" not in str(context.history)
    assert "Frankie.md" in str(context.history)
