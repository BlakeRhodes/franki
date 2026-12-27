"""Opt-in evaluation against a real local routing model using a disposable archive."""

import asyncio
import csv
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from franki.conversation import Conversations
from franki.memory import MemoryStore
from franki.responses import ResponseClient
from franki.settings import ResponseSettings


async def evaluate(model, fixture_name):
    client = ResponseClient()
    config = ResponseSettings(provider="ollama", model=model)
    scores = Counter()
    with (
        TemporaryDirectory() as tmp,
        Path(__file__).with_name(fixture_name).open() as fixture,
    ):
        cases = list(csv.DictReader(fixture, delimiter="\t"))
        assert len(cases) == 20
        now = 100000
        store = MemoryStore(Path(tmp) / "evaluation.sqlite3", lambda: now)
        manager = Conversations(store)
        for i, r in enumerate(cases):

            async def check(field, action, expected_id=None, i=i, r=r):
                ctx = await manager.prepare(client, r[field], config, f"{i}-{field}.wav")
                if ctx.route == action and (not expected_id or ctx.topic["id"] == expected_id):
                    scores["route"] += 1
                else:
                    print("miss", i, field, action, ctx.route, flush=True)
                if (action == "new" and ctx.history) or (
                    expected_id
                    and any(
                        not name.startswith(f"{i}-") or "change" in name
                        for name in ctx.window.recordings
                    )
                ):
                    scores["leaks"] += 1
                return ctx

            first = await check("initial", "new")
            manager.complete(first, f"{i}-initial.wav", r["initial"], r["assistant"])
            cid = first.topic["id"]
            follow = await check("followup", "continue", cid)
            manager.complete(follow, f"{i}-followup.wav", r["followup"], "Got it.")
            change = await check("change", "new")
            manager.complete(change, f"{i}-change.wav", r["change"], "Interesting question.")
            now += 3600
            resume = await check("return", "resume", cid)
            manager.complete(resume, f"{i}-return.wav", r["return"], "Let's continue.")
            now += 21601
            recall = await check("recall", "new")
            if any(m["conversation_id"] == cid for m in recall.memories[:5]):
                scores["recall"] += 1
            print(i + 1, scores, flush=True)
            now += 21601
        store.close()
    assert scores["leaks"] == 0
    assert scores["route"] >= 90 and scores["recall"] >= 18


if __name__ == "__main__":
    fixture_name = "conversations_heldout.tsv" if "--held-out" in sys.argv else "conversations.tsv"
    asyncio.run(evaluate(sys.argv[1], fixture_name))
