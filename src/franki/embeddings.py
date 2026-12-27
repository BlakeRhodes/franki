"""Independent embedding destination, consent boundary and rebuildable local index."""

import asyncio
import hashlib
import ipaddress
import json
import time
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

import httpx
import numpy as np

from franki.destinations import direct_client, validate_url
from franki.formation import SECRET

VERSION = 1
PROVIDER_ERRORS = (
    httpx.HTTPError,
    TimeoutError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
)


def local(url):
    host = urlsplit(url).hostname
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class SemanticSettings:
    enabled: bool = False
    provider: str = "ollama"
    url: str = "http://127.0.0.1:11434"
    model: str = ""
    api_key: str = ""
    enabled_at: float | None = None
    authorized_at: float | None = None
    destination: str = ""

    @property
    def identity(self):
        return hashlib.sha256(
            json.dumps([self.provider, self.url, self.model, VERSION]).encode()
        ).hexdigest()

    @property
    def cutoff(self):
        if local(self.url) or (self.authorized_at is not None and self.destination == self.url):
            return 0
        return self.enabled_at if self.enabled_at is not None else float("inf")

    def public(self):
        data = asdict(self)
        data["api_key_set"] = bool(data.pop("api_key"))
        data["historical"] = self.authorized_at is not None
        return data

    def updated(self, values, *, discovery=False, now=None):
        now = time.time() if now is None else now
        enabled, provider = values["enabled"], values["provider"]
        model = values["model"].strip()
        clear, historical = values.get("clear_api_key", False), values.get("historical", False)
        if not all(type(b) is bool for b in (enabled, clear, historical)) or provider not in (
            "ollama",
            "openai",
        ):
            raise ValueError("Invalid semantic search settings.")
        if (enabled and not discovery and not model) or len(model) > 200 or not model.isprintable():
            raise ValueError("Choose an embedding model.")
        url = validate_url(values["url"]).rstrip("/")
        same = (url, provider) == (self.url, self.provider)
        key = values.get("api_key", "")
        if (
            clear
            and key
            or not isinstance(key, str)
            or len(key) > 1024
            or not key.isascii()
            or not key.isprintable()
            or " " in key
        ):
            raise ValueError("Enter a valid API key.")
        if not clear and same and not key:
            key = self.api_key
        validate_url(url, bearer=bool(key))
        start = self.enabled_at if same and self.enabled else now
        consent = None
        if enabled and not local(url) and historical:
            if values.get("destination") != url:
                raise ValueError("Confirm historical indexing for this destination.")
            consent = self.authorized_at if same and self.authorized_at is not None else now
        elif self.authorized_at is not None:
            start = now
        return SemanticSettings(
            enabled,
            provider,
            url,
            model,
            key,
            start if enabled else None,
            consent,
            url if consent is not None else "",
        )


def normalized(values):
    vector = np.asarray(values, dtype="<f4")
    if vector.ndim != 1 or not 0 < vector.size <= 65536:
        raise ValueError("Invalid embedding dimensions.")
    length = np.linalg.norm(vector)
    if not np.isfinite(length) or length == 0:
        raise ValueError("Invalid embedding.")
    return vector / length


class EmbeddingClient:
    async def request(self, config, suffix, payload=None):
        url = validate_url(config.url, bearer=bool(config.api_key))
        if config.provider == "openai" and not url.endswith("/v1") and not urlsplit(url).path:
            url += "/v1"
        headers = {"Authorization": "Bearer " + config.api_key} if config.api_key else {}
        async with direct_client(timeout=10, headers=headers) as client:
            response = await client.request(
                "GET" if payload is None else "POST", url + suffix, json=payload
            )
            response.raise_for_status()
            return response.json()

    async def models(self, config):
        if config.provider == "ollama":
            return [m["name"] for m in (await self.request(config, "/api/tags"))["models"]]
        return [m["id"] for m in (await self.request(config, "/models"))["data"]]

    async def embed(self, config, text):
        payload = {"model": config.model, "input": text[:12000]}
        if config.provider == "ollama":
            values = (await self.request(config, "/api/embed", payload))["embeddings"][0]
        else:
            values = (await self.request(config, "/embeddings", payload))["data"][0]["embedding"]
        return normalized(values)


class VectorIndex:
    """Pending work is durable. Recheck generation and privacy after each network await."""

    def __init__(self, store, settings, client=None):
        self.store, self.settings = store, settings
        self.db = store.connection
        self.client = client or EmbeddingClient()
        self.error = False
        self.configure()

    @property
    def config(self):
        return self.settings.semantic

    def configure(self, rebuild=False, *, changed=False):
        c = self.config
        self.error = False
        with self.db:
            if rebuild:
                self.db.execute("DELETE FROM embedding_indexes WHERE id=?", (c.identity,))
            if c.enabled:
                self.db.execute(
                    "INSERT OR IGNORE INTO embedding_indexes VALUES(?,?,?,?,?,NULL)",
                    (c.identity, c.provider, c.url, c.model, VERSION),
                )
                self.db.execute(
                    """INSERT OR IGNORE INTO maintenance_jobs(operation,target)
                    SELECT 'index',id FROM documents WHERE NOT EXISTS
                    (SELECT 1 FROM embeddings WHERE index_id=? AND source_id=documents.id)""",
                    (c.identity,),
                )
                if rebuild or changed:
                    self.db.execute(
                        "UPDATE maintenance_jobs SET due=0,attempts=0 WHERE operation='index'"
                    )

    def eligibility(self):
        privacy = self.settings.response
        return {
            "mask": privacy.sharing_mask if privacy.share_memory else -1,
            "cutoff": self.config.cutoff,
            "idx": self.config.identity,
        }

    eligible = """d.complete AND d.status!='superseded' AND :mask>=0
        AND (d.exposure & ~:mask)=0 AND d.origin>=:cutoff"""

    def status(self):
        if not self.config.enabled:
            return {"status": "Disabled", "dimensions": None, "indexed": 0, "total": 0}
        row = self.db.execute(
            f"""SELECT count(*) total,count(v.source_id) AS [indexed],
            (SELECT dimensions FROM embedding_indexes WHERE id=:idx) dimensions
            FROM documents d LEFT JOIN embeddings v ON v.source_id=d.id AND v.index_id=:idx
            WHERE {self.eligible}""",
            self.eligibility(),
        ).fetchone()
        state = (
            "Unavailable · keyword fallback"
            if self.error
            else ("Ready" if row["indexed"] == row["total"] else "Indexing")
        )
        return dict(row, status=state)

    def check(self, c, vector):
        row = self.db.execute(
            "SELECT dimensions FROM embedding_indexes WHERE id=?", (c.identity,)
        ).fetchone()
        if not row or row[0] not in (None, len(vector)):
            raise ValueError("Embedding size changed. Rebuild the index.")

    async def query(self, text):
        c = self.config
        if (
            not c.enabled
            or not text.strip()
            or not self.settings.response.share_memory
            or SECRET.search(text)
        ):
            return None
        try:
            async with asyncio.timeout(3):
                vector = await self.client.embed(c, text)
            if c != self.config:
                return None
            self.check(c, vector)
            self.error = False
            return c.identity, vector, c.cutoff
        except PROVIDER_ERRORS:
            self.error = True
            return None

    async def batch(self, limit=8):
        c = self.config
        if not c.enabled:
            return 0
        count = 0
        for _ in range(limit):
            row = self.db.execute(
                f"""SELECT j.seq,d.id,d.content FROM maintenance_jobs j
                JOIN documents d ON d.id=j.target WHERE operation='index' AND due<=:now
                AND {self.eligible} ORDER BY seq LIMIT 1""",
                dict(self.eligibility(), now=self.store.clock()),
            ).fetchone()
            if not row:
                break
            try:
                vector = await self.client.embed(c, row["content"])
                if (
                    c != self.config
                    or not self.db.execute(
                        f"""SELECT 1 FROM maintenance_jobs j
                    JOIN documents d ON d.id=j.target WHERE j.seq=:seq AND {self.eligible}""",
                        dict(self.eligibility(), seq=row["seq"]),
                    ).fetchone()
                ):
                    break
                self.check(c, vector)
                with self.db:
                    self.db.execute(
                        "UPDATE embedding_indexes SET dimensions=? WHERE id=?",
                        (len(vector), c.identity),
                    )
                    self.db.execute(
                        "INSERT OR REPLACE INTO embeddings VALUES(?,?,?)",
                        (c.identity, row["id"], vector.tobytes()),
                    )
                    self.db.execute("DELETE FROM maintenance_jobs WHERE seq=?", (row["seq"],))
                count += 1
                self.error = False
            except PROVIDER_ERRORS:
                self.error = True
                self.store.defer(row["seq"])
                break
        return count
