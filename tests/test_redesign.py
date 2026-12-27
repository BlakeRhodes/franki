"""Memory boundaries, persistent work, evidence, and embedding consent."""

import json
import time
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_memory import Clock
from test_responses import config_body

from franki.conversation import Conversations
from franki.embeddings import EmbeddingClient, SemanticSettings, VectorIndex, normalized
from franki.formation import Maintenance
from franki.memory import MemoryStore
from franki.receiver import Receiver
from franki.responses import ResponseWorker
from franki.settings import Settings

LOCAL = {"enabled": True, "url": "http://127.0.0.1:11434", "model": "mini", "provider": "ollama"}
REMOTE = {**LOCAL, "url": "https://remote.example/v1", "provider": "openai", "api_key": "private"}


class Encoder:
    def __init__(self):
        self.sent = []
        self.down = False

    async def embed(self, config, text):
        self.sent.append(text)
        if self.down:
            raise httpx.ConnectError("unavailable")
        return normalized([3, 4] if "car" in text or "automobile" in text else [-1, 0])


def test_timer_persistence_and_no_revival(tmp_path):
    clock = Clock()
    settings = Settings(tmp_path)
    assert settings.timeout == 21600
    store = MemoryStore(tmp_path / "memory.sqlite3", clock)
    a = store.select_topic(None, "first")
    store.archive_turn(a, "1", "one", "ok")
    clock.now += 90
    b = store.select_topic(None, "second")
    store.archive_turn(b, "2", "two", "ok")
    settings.save_conversation({"unit": "minutes", "duration": 1})
    store.change_timeout(settings.timeout)
    assert [r["state"] for r in store.browse(0)["matches"]] == ["active", "archived"]
    store.close()
    store = MemoryStore(store.path, clock, Settings(tmp_path).timeout)
    assert store.current_topic()["expires_at"] == clock.now + 60
    clock.now += 60
    store.change_timeout(86400)
    assert not store.active_topics()
    assert store.select_topic(a["id"], "fresh")["id"] != a["id"]
    assert store.one("PRAGMA integrity_check")["integrity_check"] == "ok"
    store.close()


@pytest.mark.parametrize("config", [LOCAL, REMOTE])
async def test_independent_provider_model_lookup_and_normalization(config, monkeypatch):
    def handle(request):
        if config == REMOTE:
            assert request.headers["Authorization"] == "Bearer private"
            if request.method == "GET":
                assert request.url.path == "/v1/models"
                return httpx.Response(200, json={"data": [{"id": "mini"}]})
            assert request.url.path == "/v1/embeddings"
            return httpx.Response(200, json={"data": [{"embedding": [3, 4]}]})
        assert "Authorization" not in request.headers
        if request.method == "GET":
            assert request.url.path == "/api/tags"
            return httpx.Response(200, json={"models": [{"name": "mini"}]})
        assert request.url.path == "/api/embed"
        return httpx.Response(200, json={"embeddings": [[3, 4]]})

    monkeypatch.setattr(
        "franki.embeddings.direct_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handle), **kw),
    )
    client = EmbeddingClient()
    c = SemanticSettings().updated(config)
    assert await client.models(c) == ["mini"]
    assert np.allclose(await client.embed(c, "test"), [0.6, 0.8])
    for bad in ([], [0, 0], [[1]], [float("nan")]):
        with pytest.raises(ValueError):
            normalized(bad)


async def test_consent_inheritance_and_rebuild(tmp_path):
    settings = Settings(tmp_path)
    clock = Clock()
    clock.now = time.time() - 100
    s = MemoryStore(tmp_path / "memory.sqlite3", clock)
    c = s.select_topic(None, "private")
    source = s.archive_turn(c, "past", "historical", "old")
    settings.save_semantic(REMOTE)
    encoder = Encoder()
    idx = s.index = VectorIndex(s, settings, encoder)
    clock.now += 200
    s.remember("new", "after setup")
    with s.connection:
        s.learn(
            "fact", "user", "derived history", s.one("SELECT * FROM exchanges WHERE id=?", source)
        )
    s.archive_turn(c, "restricted", "local only", "no", exposure=7)
    assert await idx.batch() == 1 and encoder.sent == ["after setup"]
    idx.configure(rebuild=True)
    await idx.batch()
    assert encoder.sent == ["after setup"] * 2
    settings.save_semantic({**REMOTE, "historical": True, "destination": REMOTE["url"]})
    idx.configure()
    assert await idx.batch() == 2
    assert "historical" in str(encoder.sent) and "derived history" in encoder.sent
    assert "local only" not in str(encoder.sent)
    assert Settings(tmp_path).semantic.authorized_at
    with pytest.raises(ValueError):
        settings.save_semantic(
            {
                **REMOTE,
                "url": "https://other.example",
                "historical": True,
                "destination": REMOTE["url"],
            }
        )
    settings.save_semantic({**REMOTE, "url": "https://other.example", "api_key": ""})
    assert not settings.semantic.api_key and not settings.semantic.authorized_at
    idx.configure(rebuild=True)
    encoder.sent.clear()
    await idx.batch()
    assert "historical" not in str(encoder.sent)
    s.close()


async def test_vector_restart_paraphrase_keyword_fallback_and_forgetting(tmp_path):
    settings = Settings(tmp_path)
    settings.save_semantic(LOCAL)
    s = MemoryStore(tmp_path / "memory.sqlite3")
    keep = s.remember("other", "lemons")
    forgotten = s.remember("work", "park the car outside")
    encoder = Encoder()
    idx = s.index = VectorIndex(s, settings, encoder)
    assert await idx.batch(1) == 1
    assert idx.status()["indexed"] == 1
    s.close()
    s = MemoryStore(s.path)
    idx = s.index = VectorIndex(s, settings, encoder)
    assert await idx.batch() == 1 and idx.status()["status"] == "Ready"
    assert not s.search("automobile")["matches"]
    for mode in ["semantic", "hybrid"]:
        page = await s.asearch("automobile", mode=mode)
        assert [r["id"] for r in page["matches"]] == [forgotten["id"]]
    encoder.down = True
    page = await s.asearch("lemons", mode="hybrid")
    assert page["fallback"] and page["matches"][0]["id"] == keep["id"]
    settings.save_semantic({**LOCAL, "model": "other"})
    idx.configure()
    assert idx.status()["indexed"] == 0
    encoder.down = False
    await idx.batch()
    assert s.forget(forgotten["id"])["deleted"]
    assert not s.one("SELECT 1 FROM embeddings WHERE source_id=?", forgotten["id"])
    idx.configure(rebuild=True)
    assert (
        await idx.batch() == 1 and not (await s.asearch("automobile", mode="semantic"))["matches"]
    )
    s.close()


async def test_forgetting_during_embedding(tmp_path):
    settings = Settings(tmp_path)
    settings.save_semantic(LOCAL)
    s = MemoryStore(tmp_path / "memory.sqlite3")
    note = s.remember("work", "car")

    class Delayed:
        async def embed(self, config, text):
            s.forget(note["id"])
            return normalized([1, 2])

    idx = VectorIndex(s, settings, Delayed())
    assert await idx.batch() == 0
    assert not s.rows("SELECT * FROM embeddings")
    s.close()


class Learner:
    async def structured(self, config, instructions, schema, value, name):
        data = json.loads(value)
        if name == "summary":
            return {
                "title": "Tea",
                "summary": "Afternoon tea",
                "tasks": "Buy tea",
                "purpose": "Drinks",
                "entities": "tea",
            }
        existing = next(iter(data["existing"]), None)
        text = data["user"]
        operation = "add"
        if existing:
            operation = "correct" if "instead" in text else "reinforce"
        return {
            "items": [
                {
                    "classification": "preference",
                    "scope": "user",
                    "operation": operation,
                    "related": existing,
                    "content": text,
                    "evidence": text if "guess" not in text else "invented quote",
                }
            ]
        }


async def test_persistent_learning_correcting_finalizing_and_erasing(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    clock = Clock()
    s = MemoryStore(tmp_path / "memory.sqlite3", clock)
    c = s.select_topic(None, "Tea")
    first = s.archive_turn(c, "1", "I like green tea", "noted")
    s.close()
    s = MemoryStore(s.path, clock)
    worker = Maintenance(s, settings, Learner())

    async def drain():
        for _ in range(10):
            if not await worker.step():
                return
        pytest.fail("Jobs did not drain")

    await drain()
    s.archive_turn(c, "2", "I really like green tea", "ok")
    await drain()
    (old,) = s.search("", kind="note")["matches"]
    assert {r["id"] for r in s.read(old["id"])["sources"]} == {
        first,
        s.one("SELECT id FROM exchanges WHERE recording='2'")["id"],
    }
    clock.now += 60
    latest = s.archive_turn(c, "3", "I prefer black tea instead", "noted")
    await drain()
    (current,) = s.search("", kind="note")["matches"]
    assert "black" in current["excerpt"] and s.read(old["id"])["status"] == "superseded"
    assert s.read(current["id"])["sources"][0]["id"] == latest
    assert s.summary(c["id"], 3)["tasks"] == "Buy tea"
    clock.now += 21600
    await drain()
    assert s.one("SELECT final FROM conversation_summaries")["final"]
    assert s.search("Afternoon", kind="summary")["matches"]
    assert s.forget(latest)["deleted"]
    assert not s.search("black")["matches"] and not s.search("", kind="summary")["matches"]
    assert not s.rows("SELECT * FROM maintenance_jobs WHERE target IN (?,?)", latest, c["id"])
    assert not s.rows("PRAGMA foreign_key_check")
    s.close()


async def test_private_unverified_and_forgotten_sources_cannot_form_knowledge(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    s = MemoryStore(tmp_path / "memory.sqlite3")
    c = s.select_topic(None, "Test")
    s.archive_turn(c, "1", "My password is private", "ok")
    s.archive_turn(c, "2", "guess", "ok")
    s.archive_turn(c, "3", "private", "ok", exposure=7)
    worker = Maintenance(s, settings, Learner())
    for _ in range(4):
        await worker.step()
    assert not s.search("", kind="note")["matches"]
    assert not s.summary(c["id"], 3)
    target = s.archive_turn(c, "4", "I prefer tea", "ok")

    class Interrupted(Learner):
        async def structured(self, *args):
            result = await super().structured(*args)
            s.forget(target)
            return result

    worker.client = Interrupted()
    await worker.step()
    assert not s.search("", kind="note")["matches"]
    s.close()


async def test_memory_configuration_auth_and_independence(tmp_path):
    settings = Settings(tmp_path)
    s = MemoryStore(tmp_path / "memory.sqlite3")
    worker = ResponseWorker(tmp_path, settings, conversations=Conversations(s))
    receiver = Receiver(tmp_path, responses=worker, settings=settings)
    async with TestClient(TestServer(receiver.setup_app())) as ui:
        url = "/memory/settings"
        assert (await ui.get(url)).status == 401
        auth = await (
            await ui.post("/login", json={"key": (tmp_path / "admin.key").read_text().strip()})
        ).json()
        headers = {"X-Franki-Session": auth["session"]}
        assert (await ui.post(url + "/semantic", headers=headers, json=REMOTE)).status == 403
        headers["X-Franki-CSRF"] = auth["csrf"]
        original = settings.response
        data = await (await ui.post(url + "/semantic", headers=headers, json=REMOTE)).json()
        assert original == settings.response and "private" not in json.dumps(data)
        assert data["semantic"]["api_key_set"] and not data["semantic"]["historical"]
        settings.save_response(config_body(provider="ollama"))
        assert settings.semantic.api_key == "private"
        for n, status in [(0, 400), (True, 400), (2, 200)]:
            assert (
                await ui.post(
                    url + "/timeout", headers=headers, json={"duration": n, "unit": "days"}
                )
            ).status == status
        assert s.timeout == Settings(tmp_path).timeout == 172800
        assert (await ui.post(url + "/rebuild", headers=headers, json={})).status == 200
    s.close()


async def test_relevant_five_plus_active_and_explicit_reset(tmp_path):
    s = MemoryStore(tmp_path / "memory.sqlite3")
    for i in range(12):
        topic = s.select_topic(None, str(i))
        s.archive_turn(topic, str(i), "blueberries" if i == 0 else "other", "ok")
    manager = Conversations(s)
    candidates, active = await manager.discover("blueberries", "new", 3, None)
    assert len(candidates) == 6 and candidates[0]["title"] == "0" and active in candidates
    client = AsyncMock()
    reset = await manager.prepare(
        client, "Start a new conversation", Settings(tmp_path).response, "new"
    )
    assert not reset.history and reset.route == "new"
    client.choose_topic.assert_not_called()
    s.close()


async def test_router_uses_lifecycle_for_valid_candidate_and_never_opens_a_clarification(tmp_path):
    s = MemoryStore(tmp_path / "memory.sqlite3")
    earlier = s.select_topic(None, "Garden")
    s.archive_turn(earlier, "a", "Mint", "Parsley")
    s.archive_turn(s.select_topic(None, "Train"), "b", "Paris", "Venice")
    manager = Conversations(s)
    client = AsyncMock()
    config = Settings(tmp_path).response
    client.choose_topic.return_value = {
        "action": "continue",
        "topic_id": earlier["id"],
        "title": "Herbs",
    }
    resumed = await manager.prepare(client, "Back to mint", config, "c")
    assert resumed.route == "resume" and resumed.window.recordings == ["a"]
    client.choose_topic.return_value = {
        "action": "clarify",
        "topic_id": None,
        "title": "Clarification",
    }
    question = await manager.prepare(client, "Which one?", config, "d")
    assert question.route == "clarify" and not question.history and not question.memories
    s.close()


async def test_secret_and_question_are_excluded_from_automatic_learning(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    settings.save_semantic(LOCAL)
    s = MemoryStore(tmp_path / "memory.sqlite3")
    s.archive_turn(None, "1", "My password is private.", "Noted")
    s.archive_turn(None, "2", "What is the capital of France?", "Paris.")
    client = AsyncMock()
    worker = Maintenance(s, settings, client)
    await worker.step()
    await worker.step()
    client.structured.assert_not_called()
    idx = VectorIndex(s, settings, Encoder())
    assert not await idx.query("My API key is private")
    assert await idx.batch() == 1 and idx.status()["status"] == "Ready"
    assert "private" not in str(idx.client.sent)
    s.close()


def test_complementary_evidence_conflict_and_forgetting(tmp_path):
    s = MemoryStore(tmp_path / "memory.sqlite3")
    c = s.select_topic(None, "Cabin")

    def source(n, text):
        xid = s.archive_turn(c, str(n), text, "ok", exposure=1)
        return s.one("SELECT * FROM exchanges WHERE id=?", xid)

    a = source(1, "My cabin is green")
    b = source(2, "My cabin has two rooms")
    other = source(3, "My cabin is blue")
    with s.connection:
        ident = s.learn("fact", "Cabin", "Green cabin", a)
        s.learn("fact", "Cabin", "Green cabin, two rooms", b, related=ident, operation="merge")
        separate = s.learn(
            "fact", "Cabin", "Blue cabin", other, related=ident, operation="conflict"
        )
    assert len(s.read(ident)["sources"]) == 2
    assert s.read(ident)["status"] == s.read(separate)["status"] == "uncertain"
    s.sharing_mask = 0
    assert not s.read(ident)["found"] and not s.forget(ident)["deleted"]
    s.sharing_mask = 3
    assert s.forget(ident)["deleted"]
    assert not s.search("green")["matches"] and s.read(separate)["found"]
    assert s.one(
        "SELECT 1 FROM maintenance_jobs WHERE operation='extract' AND target=?", other["id"]
    )
    assert not s.rows("PRAGMA foreign_key_check")
    s.close()


async def test_delayed_tool_lookup_inherits_history_cutoff(tmp_path):
    clock = Clock()
    clock.now = time.time() - 50
    settings = Settings(tmp_path)
    s = MemoryStore(tmp_path / "memory.sqlite3", clock)
    s.remember("Garage", "old car")
    settings.save_semantic(REMOTE)
    clock.now += 100
    c = s.select_topic(None, "Cars")
    s.archive_turn(c, "fresh", "Where is it?", "")
    s.exclude_recording = "fresh"
    s.inherit_sources(s.search("car")["matches"])
    s.archive_turn(c, "fresh", "Where is it?", "Your old car is in the garage.")
    encoder = Encoder()
    assert await VectorIndex(s, settings, encoder).batch() == 0 and not encoder.sent
    s.close()


async def test_conflicting_subject_evidence_does_not_pass_unrelated_history(tmp_path):
    s = MemoryStore(tmp_path / "memory.sqlite3")
    garden = s.select_topic(None, "Greenhouse")
    s.archive_turn(garden, "a", "Plant tulips", "Use sandy soil")
    trip = s.select_topic(None, "Paris")
    s.archive_turn(trip, "b", "Book a train", "Where to?")
    client = AsyncMock()
    client.choose_topic.return_value = {
        "action": "continue",
        "topic_id": trip["id"],
        "title": "Paris",
    }
    ctx = await Conversations(s).prepare(
        client, "Water the greenhouse tulips", Settings(tmp_path).response, "c"
    )
    assert ctx.route == "clarify" and ctx.history == [] and not ctx.memories
    s.close()


async def test_single_distinctive_subject_after_pause_protects_against_wrong_selection(tmp_path):
    clock = Clock()
    store = MemoryStore(tmp_path / "memory.sqlite3", clock)
    store.archive_turn(
        store.select_topic(None, "Treehouse"), "one", "Design a treehouse.", "Try pine."
    )
    other = store.select_topic(None, "Moon")
    store.archive_turn(other, "two", "How far away is the moon?", "Very far.")
    clock.now += 900
    client = AsyncMock()
    client.choose_topic.return_value = {
        "action": "continue",
        "topic_id": other["id"],
        "title": "Moon",
    }
    ctx = await Conversations(store).prepare(
        client, "Can the treehouse have windows?", Settings(tmp_path).response, "three"
    )
    assert ctx.route == "clarify" and not ctx.history
    store.close()
