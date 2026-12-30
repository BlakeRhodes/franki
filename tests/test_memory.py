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


async def test_voice_session_survives_subject_device_and_chat_changes(memory):
    store, clock = memory
    manager = Conversations(store)
    config = ResponseSettings()
    first = await manager.prepare("Office cables", config, "browser-a.wav")
    assert not first.history and first.topic["title"] == "New conversation"
    manager.complete(first, "browser-a.wav", "Office cables", "In the drawer.")
    chat = await manager.prepare("Typed question", config, "chat-b.json", chat_topic="")
    manager.complete(chat, "chat-b.json", "Typed question", "Typed answer")
    clock.now += 1799
    tea = await manager.prepare("Which tea is green?", config, "atom-c.wav")
    assert tea.topic["id"] == first.topic["id"] != chat.topic["id"]
    assert tea.window.recordings == ["browser-a.wav"]
    manager.complete(tea, "atom-c.wav", "Which tea is green?", "Sencha.")
    for n, text in enumerate(("New topic. How far is Mars?", "Back to cables", "And the moon?")):
        clock.now += 1200
        followup = await manager.prepare(text, config, str(n))
        assert followup.topic["id"] == first.topic["id"]
        manager.complete(followup, str(n), text, "Answer")
    typed = await manager.prepare(
        "Start a new conversation", config, "chat-d.json", chat_topic=chat.topic["id"]
    )
    assert typed.window.recordings == ["chat-b.json"]
    reset = await manager.prepare("franki, start a new conversation.", config, "atom-e.wav")
    assert reset.topic["id"] not in {first.topic["id"], chat.topic["id"]}
    assert not reset.history and not reset.state and not reset.memories


async def test_voice_timer_counts_from_input_even_when_chat_resumes_voice(memory):
    store, clock = memory
    manager = Conversations(store)
    config = ResponseSettings()
    first = await manager.prepare("Office cables", config, "a.wav")
    clock.now += 100
    manager.complete(first, "a.wav", "Office cables", "In the drawer.")
    clock.now += 1600
    cid = first.topic["id"]
    await manager.prepare("More cables", config, "chat-b.json", chat_topic=cid)
    clock.now += 100
    next_turn = await manager.prepare("Back to office cables", config, "c.wav")
    assert next_turn.topic["id"] != cid
    assert not next_turn.history and not next_turn.memories
    assert store.active_topics(topic_id=cid)


@pytest.mark.parametrize("reason", ["expire", "forget", "sharing", "private"])
async def test_voice_never_reopens_ineligible_history(memory, reason):
    store, clock = memory
    manager = Conversations(store)
    config = ResponseSettings()
    first = await manager.prepare("A secret", config, "first.wav")
    manager.complete(first, "first.wav", "A secret", "Private")
    if reason == "expire":
        store.change_timeout(60)
        clock.now += 60
    elif reason == "forget":
        store.forget(store.search("secret")["matches"][0]["id"])
        assert not store.one("SELECT * FROM voice_session")
    elif reason == "sharing":
        config = ResponseSettings(share_files=False)
    else:
        private = await manager.prepare("A secret", ResponseSettings(share_memory=False), "p.wav")
        assert not private.history and not private.memories
    fresh = await manager.prepare("A secret", config, "next.wav")
    assert fresh.topic["id"] != first.topic["id"]
    assert not fresh.history and not fresh.state and not fresh.memories


async def test_upgrade_preserves_archive_and_restart_keeps_eligible_voice(tmp_path):
    path = tmp_path / "memory.sqlite3"
    clock = Clock()
    original = MemoryStore(path, clock)
    saved = original.select_topic(None, "Pre-upgrade chat")
    original.archive_turn(saved, "chat.json", "Old", "Preserved")
    original.connection.execute("DROP TABLE voice_session")
    original.close()
    upgraded = MemoryStore(path, clock)
    first = await Conversations(upgraded).prepare("Old", ResponseSettings(), "browser-a.wav")
    assert not first.history and first.topic["id"] != saved["id"]
    upgraded.archive_turn(first.topic, "browser-a.wav", "Old", "Hello")
    upgraded.close()
    clock.now += 1799
    restored = MemoryStore(path, clock)
    try:
        second = await Conversations(restored).prepare("Hi", ResponseSettings(), "atom-b.wav")
        assert second.topic["id"] == first.topic["id"]
        assert second.window.recordings == ["browser-a.wav"]
        assert "Preserved" in str(restored.context(saved["id"]))
        assert not restored.rows("PRAGMA foreign_key_check")
    finally:
        restored.close()


async def test_retry_uses_existing_topic_without_duplicating_current_utterance(memory):
    store, _ = memory
    conversations = Conversations(store)
    first = await conversations.prepare("Hello", ResponseSettings(), "a.wav")
    conversations.complete(first, "a.wav", "Hello", "Hi")
    repeated = await conversations.prepare("Hello", ResponseSettings(), "a.wav")
    assert repeated.history == []
    assert repeated.topic["id"] == first.topic["id"]


async def test_reply_activity_resets_only_its_own_topic_timeout(memory):
    store, clock = memory
    conversations = Conversations(store)
    context = await conversations.prepare("Office", ResponseSettings(), "a.wav")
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
        "User: Turn0\nfranki: ok",
        "User: Turn1\nfranki: ok",
    ]
    assert [m["content"] for m in entry["after"]] == ["User: Turn6\nfranki: ok"]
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
    conversations = Conversations(store)
    text = "What about Juniper?"
    selected = await conversations.prepare(text, config, "next.wav")
    assert not selected.history
    assert len(selected.memories) == 1
    assert note["id"] in {entry["id"] for entry in selected.memories}
    assert "Never include" not in selected.prompt(text)
    assert "Water weekly" not in selected.prompt(text)
    assert "outside" in selected.prompt(text)
    assert selected.prompt(text).endswith(text)
    assert "outside" not in str(selected.diagnostics())
    conversations.complete(selected, "next.wav", text, "Okay.")
    latest = store.search("", kind="conversation")["matches"][0]
    assert store.read(latest["id"])["content"] == "User: What about Juniper?\nfranki: Okay."
    assert store.forget(note["id"])["deleted"]
    after = await conversations.prepare(text, config, "more.wav")
    assert "outside" not in after.prompt(text)
    assert "Never include" not in str(after.history)
    assert (await conversations.prepare("Okay, can you do it?", config, "ok.wav")).memories == []


async def test_recall_failure_keeps_recent_context_and_reports_diagnostic(memory, monkeypatch):
    store, _ = memory
    topic, _ = store.select_voice(3)
    store.archive_turn(topic, "first.wav", "Document", "Created.")

    async def fail(*args, **kwargs):
        raise sqlite3.OperationalError("private details")

    monkeypatch.setattr(store, "recall", fail)
    context = await Conversations(store).prepare(
        "Read the document", ResponseSettings(), "next.wav"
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
    latest, _ = store.select_voice(3)
    store.archive_turn(latest, "new.wav", "Make a table", "I made frankie.md.")
    context = await Conversations(store).prepare(
        "In the file you just created.", ResponseSettings(), "followup.wav"
    )
    assert not context.memories and "old.txt" not in str(context.history)
    assert "frankie.md" in str(context.history)
