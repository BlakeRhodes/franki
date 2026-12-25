import json

import pytest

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
    clock.now += 1200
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


def test_existing_recordings_are_archived_once_and_never_bulk_loaded(memory, tmp_path):
    store, _ = memory
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    path = recordings / "before.wav"
    path.touch()
    path.with_suffix(".json").write_text(
        json.dumps({"status": "completed", "text": "The notebook is blue."})
    )
    path.with_suffix(".response.json").write_text(
        json.dumps({"status": "completed", "text": "Blue notebook, got it."})
    )
    store.import_recordings(recordings)
    store.import_recordings(recordings)
    assert store.active_topics() == []
    assert store.current_topic() is None
    results = store.search("notebook")["matches"]
    assert len(results) == 1
    assert "Blue notebook" in store.read(results[0]["id"])["content"]


class Router:
    def __init__(self):
        self.selected = None
        self.calls = []

    async def choose_topic(self, text, config, candidates, active):
        self.calls.append((text, candidates, active))
        return {"topic_id": self.selected, "title": text}


async def test_routing_loads_only_selected_topic_and_keeps_followup_pairs(memory):
    store, _ = memory
    conversations = Conversations(store)
    router = Router()
    config = ResponseSettings()
    office = await conversations.prepare(router, "Office cables", config, "a.wav")
    assert office.history == []
    conversations.complete(office, "a.wav", "Office cables", "The cable is in the drawer.")
    tea = await conversations.prepare(router, "Tea preference", config, "b.wav")
    conversations.complete(tea, "b.wav", "Tea preference", "You prefer green tea.")
    router.selected = office.topic["id"]
    followup = await conversations.prepare(router, "Where was the cable?", config, "c.wav")
    assert followup.topic["id"] == office.topic["id"]
    assert [m["content"] for m in followup.history] == [
        "Office cables",
        "The cable is in the drawer.",
    ]
    assert "green tea" not in json.dumps(followup.history)
    assert all(set(t) == {"id", "title", "last_active"} for t in router.calls[-1][1])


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
            "INSERT INTO entries_search(entries_search, rank) VALUES ('integrity-check', 1)"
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
        restored.import_recordings(recordings)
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
