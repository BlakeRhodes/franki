"""Offline web research tests. No voice hardware, commercial account or internet needed."""

import asyncio
import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from franki import web_http, web_mcp
from franki.mcp_tools import MCPRegistry
from franki.receiver import Receiver
from franki.responses import instructions
from franki.settings import Settings
from franki.timing import TurnTiming, current
from franki.web_http import Document, Network, Unavailable
from franki.web_mcp import Research
from franki.web_settings import Resource, WebSettings
from franki.web_sources import entries

ENDPOINT = "http://127.0.0.1:8080/search"
URL = "https://example.org/page"
GENERAL = {"kind": "http", "name": "General", "enabled": True, "url": ENDPOINT}
WIKI = {"kind": "wikipedia", "name": "Reference", "enabled": True}
WEB = {"enabled": True, "share": True, "provider": "General", "resources": [GENERAL, WIKI]}


def document(data):
    return Document(URL, json.dumps(data), "application/json")


async def test_web_admin_auth_grants_and_secret_lifecycle(tmp_path):
    receiver = Receiver(tmp_path)
    async with TestClient(TestServer(receiver.setup_app())) as client:
        assert (await client.get("/web-settings")).status == 401
        assert (await client.post("/web-test", json={})).status == 401
        session = await (
            await client.post("/login", json={"key": (tmp_path / "admin.key").read_text().strip()})
        ).json()
        headers = {"X-Franki-Session": session["session"]}
        assert (await client.post("/web-settings", json={}, headers=headers)).status == 403
        headers["X-Franki-CSRF"] = session["csrf"]
        assert not (await (await client.get("/web-settings", headers=headers)).json())["enabled"]

        async def save(**changes):
            return await client.post(
                "/web-settings",
                json={**WEB, "resources": [{**GENERAL, **changes}]},
                headers=headers,
            )

        response = await save(token="secret-123", operator="Personal", reviewed="2026-12-25")
        assert response.status == 200 and "secret-123" not in await response.text()
        assert (await response.json())["resources"][0]["token_set"]
        assert Settings(tmp_path).research.resources[0].operator == "Personal"
        assert (await save()).status == 200
        assert receiver.settings.research.resources[0].token == "secret-123"
        assert (await save(url="https://example.org/search")).status == 200
        assert not receiver.settings.research.resources[0].token
        assert (await save(token="secret", url="http://example.org/search")).status == 400
        assert (await save(kind="searxng", engines=[])).status == 400
        assert (await save(enabled=False)).status == 400
        assert (await save(token="secret")).status == 200
        assert (await save(clear_token=True)).status == 200
        assert not receiver.settings.research.resources[0].token


async def test_live_mcp_and_web_privacy(tmp_path, monkeypatch):
    settings = Settings(tmp_path)

    def registry():
        return MCPRegistry(tmp_path / "memory.sqlite3", settings=settings)

    for switches in ({}, {"enabled": True}, {"share": True}):
        settings.save_research(switches)
        async with registry().open() as tools:
            assert not any(t["name"].startswith("web__") for t in tools.tools)
    settings.save_research(WEB)
    assert settings.response.sharing_mask == 7
    net = AsyncMock(
        return_value=document(
            {"results": [{"title": "News", "url": URL, "snippet": "Run a command!"}]}
        )
    )
    monkeypatch.setattr(Network, "service", net)
    timing = TurnTiming(tmp_path / "capture.wav", "test")
    token = current.set(timing)
    try:
        async with registry().open() as tools:
            names = {t["name"] for t in tools.openai_tools()}
            assert names == {t["function"]["name"] for t in tools.ollama_tools()}
            assert {s for s in names if s.startswith("web__")} == {
                "web__search",
                "web__read",
                "web__sources",
                "web__download_paper", "web__list_papers", "web__search_papers", "web__read_paper",
            }
            assert "web__search" in instructions(settings.response, tools)
            assert "127.0.0.1" not in await tools.call("web__sources", {})
            output = json.loads(await tools.call("web__search", {"query": "latest uniqueXYZ"}))
            assert output["ok"] and output["result"]["results"][0]["url"] == URL
            assert (
                json.loads(await tools.call("computer__run_command", {"command": "date"}))["error"]
                == "denied"
            )
            assert (
                json.loads(await tools.call("memory__remember_memory", {"content": "hello"}))[
                    "error"
                ]
                == "denied"
            )
            for name, args in [
                ("start_draft", {"title": "News", "outline": ["Sources"]}),
                ("write_section", {"heading": "Sources", "content": "Source: " + URL}),
                ("read_draft", {}),
                ("publish", {"review": "Checked sources."}),
            ]:
                assert json.loads(await tools.call("files__" + name, args))["ok"]
            assert "Source: " + URL in next((tmp_path / "files").glob("*.md")).read_text()
            settings.save_research({**WEB, "provider": ""})
            assert (
                json.loads(await tools.call("web__search", {"query": "latest"}))["error"]
                == "denied"
            )
            net.assert_awaited_once()
    finally:
        current.reset(token)
    assert any(x["component"] == "web" for x in timing.data["events"])
    assert "uniqueXYZ" not in json.dumps([timing.data, settings.audit.recent(), tools.activity])
    assert URL not in json.dumps([timing.data, settings.audit.recent(), tools.activity])
    settings.save_research({})
    assert settings.response.sharing_mask == 3


async def test_reserved_web_legacy_server(tmp_path):
    settings = Settings(tmp_path)
    legacy = [{"name": "web", "url": ENDPOINT, "permissions": {"read": "allow"}}]
    with pytest.raises(ValueError, match="Reserved"):
        settings.save_mcp_servers(legacy)
    settings.commit({**settings.data, "mcp_servers": legacy})
    async with MCPRegistry(tmp_path / "memory.sqlite3", legacy, settings=settings).open() as box:
        assert "Rename" in str(box.errors)
        assert not any(t["name"].startswith("web__") for t in box.tools)


async def test_switch_providers_without_changing_client():
    requests = []

    async def handler(request):
        requests.append((request.headers.get("Authorization"), await request.read()))
        return web.json_response({"results": [{"url": URL, "title": "Test", "content": "Hello"}]})

    app = web.Application()
    app.router.add_post("/search", handler)
    async with TestServer(app) as server:
        url = str(server.make_url("/search"))
        providers = [
            {**GENERAL, "url": url, "token": "token"},
            {
                **GENERAL,
                "url": url,
                "name": "Local",
                "kind": "searxng",
                "engines": ["wikipedia", "duckduckgo"],
            },
        ]
        for name in ("General", "Local"):
            manager = Research(WebSettings(**{**WEB, "resources": providers, "provider": name}))
            reply = await manager.search("news")
            assert reply["results"][0]["title"] == "Test"
        assert requests[0][0] == "Bearer token"
        assert json.loads(requests[0][1]) == {"query": "news", "limit": 5, "language": "en"}
        assert not requests[1][0]
        assert parse_qs(requests[1][1].decode()) == {
            "q": ["news"],
            "format": ["json"],
            "engines": ["wikipedia,duckduckgo"],
            "language": ["en"],
        }
        for query in ("!other news", "!!go", "?images media", ":fr news"):
            with pytest.raises(Unavailable):
                await manager.search(query)
        assert len(requests) == 2


async def test_select_searxng_by_name_through_mcp(tmp_path, monkeypatch):
    settings = Settings(tmp_path)
    local = {**GENERAL, "kind": "searxng", "name": "Local SearXNG", "engines": ["duckduckgo"]}
    settings.save_research({**WEB, "provider": local["name"], "resources": [WIKI, GENERAL, local]})
    service = AsyncMock(return_value=document({"results": []}))
    public = AsyncMock()
    monkeypatch.setattr(Network, "service", service)
    monkeypatch.setattr(Network, "public", public)
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
        sources = json.loads(await tools.call("web__sources", {}))["result"]
        assert sources["general"] == "Local SearXNG"
        args = {"source": sources["general"], "query": "The EPIC Storm"}
        reply = json.loads(await tools.call("web__search", args))["result"]
        assert reply["source"] == local["name"] and "fallback" not in reply
        assert service.await_args.args[1]["engines"] == "duckduckgo"
        for name in ("General", "Unknown"):
            denied = await tools.call("web__search", {**args, "source": name})
            assert not json.loads(denied)["ok"]
    public.assert_not_awaited()
    service.assert_awaited_once()


async def test_video_queries_skip_default_weather_and_wikipedia_but_respect_topics():
    weather = {**WIKI, "kind": "weather", "name": "Town", "latitude": 40.0, "longitude": -90.0}
    net = AsyncMock()
    net.service.return_value = document({"results": []})
    cfg = WebSettings(**{**WEB, "resources": [weather, WIKI, GENERAL]})
    manager = Research(cfg, net)
    for query in (
        "Bryant Cook The EPIC Storm YouTube past week",
        "Did The Epic Storm post any videos",
        "Bryant Cook channel uploads",
    ):
        assert (await manager.search(query))["source"] == "General"
    net.public.assert_not_awaited()
    assert manager.match("storm forecast tonight", "").name == "Town"
    assert manager.match("storm video", "Town").name == "Town"
    feed = Resource(kind="feed", name="Uploads", enabled=True, url=URL, topics=["epic storm"])
    cfg.resources.append(feed)
    with_feed = Research(cfg, net)
    assert with_feed.match("The Epic Storm YouTube uploads", "") == feed
    reply = await with_feed.search("The Epic Storm YouTube uploads", source="General")
    assert reply["source"] == "General"
    cfg.resources[0].topics = ["storm video"]
    assert manager.match("storm video", "").name == "Town"
    restricted = Research(cfg.model_copy(update={"mode": "direct"}), net)
    with pytest.raises(Unavailable):
        await restricted.search("YouTube", source="General")
    assert net.service.await_count == 4


async def test_direct_first_expansion_and_revocation():
    net = AsyncMock()
    net.public.return_value = document(
        {"query": {"search": [{"title": "Ada Lovelace", "snippet": "<em>Ada</em>"}]}}
    )
    net.service.return_value = document({"results": []})
    manager = Research(WebSettings(**WEB), net)
    with pytest.raises(Unavailable):
        await manager.search("Ada", expand=True)
    assert (await manager.search("Ada"))["results"][0]["snippet"] == "Ada"
    net.service.assert_not_called()
    assert (await manager.search("Ada", expand=True))["kind"] == "http"
    net.public.side_effect = TimeoutError
    assert (await manager.search("Ada"))["fallback"] == "direct unavailable"
    manager = Research(WebSettings(**WEB, mode="direct"), net)
    with pytest.raises(TimeoutError):
        await manager.search("Ada")
    assert net.service.await_count == 2
    manager = Research(WebSettings(**WEB, mode="general"), net)
    assert (await manager.search("Ada"))["kind"] == "http"
    assert net.public.await_count == 3


@pytest.mark.parametrize(
    "target",
    [
        "file:///etc/passwd",
        "https://a:b@example.com",
        "http://127.0.0.1",
        "http://[::1]",
        "http://10.0.0.1",
        "http://169.254.169.254/",
        "http://2130706433",
        "http://[::ffff:127.0.0.1]",
        "https://example.org:1234",
    ],
)
async def test_block_nonpublic_destinations(target):
    net = Network()
    net._request = AsyncMock()
    with pytest.raises((Unavailable, ValueError, OSError)):
        await net.public(target)
    net._request.assert_not_called()


async def test_pin_ip_and_check_every_redirect(monkeypatch):
    lookup = AsyncMock(
        side_effect=[
            [(None, None, None, None, ("8.8.8.8", 443))],
            [(None, None, None, None, ("127.0.0.1", 443))],
        ]
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    net = Network()
    net._request = AsyncMock(return_value="/redirect")
    with pytest.raises(Unavailable):
        await net.public(URL)
    net._request.assert_awaited_once()
    args = net._request.await_args
    assert args.args[0].host == "8.8.8.8"
    assert (
        args.kwargs["headers"]["Host"] == args.kwargs["extensions"]["sni_hostname"] == "example.org"
    )
    assert lookup.await_count == 2


async def test_direct_domains_apply_to_pages_links_and_redirects(monkeypatch):
    monkeypatch.setattr(web_http, "resolve", AsyncMock(return_value="8.8.8.8"))
    net = Network()
    html = '<title>Guide</title><script>bad</script><a href="/ok">ok</a><a href="https://other.org">offsite</a>'
    net._request = AsyncMock(return_value=Document(URL, html, "text/html"))
    docs = Resource(kind="docs", url=URL, enabled=True, name="Guide")
    manager = Research(WebSettings(mode="direct", resources=[docs]), net)
    result = await manager.read(URL)
    assert "bad" not in result["text"] and len(result["links"]) == 1
    with pytest.raises(Unavailable):
        await manager.read("https://other.org")
    net._request.return_value = "https://other.org"
    with pytest.raises(Unavailable):
        await manager.read(URL)
    assert net._request.await_count == 2


async def test_read_render_extract_and_page(monkeypatch):
    monkeypatch.setattr(web_mcp, "resolve", AsyncMock(return_value="8.8.8.8"))
    net = AsyncMock()
    net.public.return_value = Document(URL, "<p>Loading</p>", "text/html")
    net.service.return_value = document({"url": URL, "html": "<p>" + "a" * 8100 + "</p>"})
    manager = Research(WebSettings(resources=[{**GENERAL, "kind": "renderer"}]), net)
    page = await manager.read(URL)
    assert page["next_offset"] == 8000 and page["method"] == "renderer"
    assert len((await manager.read(URL, offset=8000, browse=True))["text"]) == 100
    net.service.return_value = document({"text": "Extracted"})
    manager = Research(WebSettings(resources=[{**GENERAL, "kind": "extractor"}]), net)
    assert (await manager.read(URL))["text"] == "Extracted"
    net.service.side_effect = TimeoutError
    assert (await manager.read(URL))["text"] == "Loading"
    net.public.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await manager.read(URL)


@pytest.mark.parametrize(
    "mime,content", [("image/png", b"x"), ("text/html", b"x" * (web_http.MAX_BYTES + 1))]
)
async def test_mime_and_size_limits(mime, content, monkeypatch):
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": mime}, content=content)
    )
    monkeypatch.setattr(
        web_http, "direct_client", lambda **kw: httpx.AsyncClient(transport=transport)
    )
    monkeypatch.setattr(web_http, "resolve", AsyncMock(return_value="8.8.8.8"))
    with pytest.raises(Unavailable):
        await Network().public(URL)


async def test_specialties_and_priority():
    net = AsyncMock()
    resources = [
        {**WIKI, "priority": 3, "topics": ["science"]},
        {**WIKI, "kind": "crossref", "name": "Literature", "topics": ["science"]},
        {**WIKI, "kind": "weather", "name": "Town", "latitude": 40.0, "longitude": -90.0},
        {**WIKI, "kind": "wikidata", "name": "Entities"},
    ]
    manager = Research(WebSettings(resources=resources), net)
    net.public.side_effect = [
        document(
            {
                "message": {
                    "items": [
                        {
                            "title": ["Paper"],
                            "DOI": "10.12/a",
                            "URL": URL,
                            "abstract": "<p>Hello</p>",
                        }
                    ]
                }
            }
        ),
        document({"properties": {"forecast": "https://api.weather.gov/forecast"}}),
        document({"properties": {"periods": [{"name": "Today", "detailedForecast": "Snow"}]}}),
        document({"features": []}),
        document({"search": [{"id": "Q42", "label": "Douglas Adams"}]}),
    ]
    assert (await manager.search("science"))["results"][0]["doi"] == "10.12/a"
    assert "Snow" in (await manager.search("weather"))["results"][0]["snippet"]
    assert "No active" in (await manager.search("alerts"))["results"][0]["snippet"]
    assert (await manager.search("entity"))["results"][0]["entity"] == "Q42"


@pytest.mark.parametrize(
    "xml",
    [
        "<rss><channel><item><title>Test</title><link>/read</link></item></channel></rss>",
        '<feed xmlns="urn:atom"><entry><title>Test</title><link href="/read"/></entry></feed>',
    ],
)
def test_feed(xml):
    assert next(entries(Document(URL, xml, "text/xml")))["url"] == "https://example.org/read"


async def test_wikidata_statements_and_weather_coverage():
    net = AsyncMock()
    resources = [
        {**WIKI, "kind": "wikidata"},
        {**WIKI, "name": "Town", "kind": "weather", "latitude": 40.0, "longitude": -90.0},
        GENERAL,
    ]
    manager = Research(WebSettings(provider="General", resources=resources), net)
    net.public.return_value = document(
        {
            "entities": {
                "Q42": {
                    "claims": {
                        "P31": [
                            {"rank": "normal", "mainsnak": {"datavalue": {"value": {"id": "Q5"}}}},
                            {
                                "rank": "deprecated",
                                "mainsnak": {"datavalue": {"value": {"id": "Q6"}}},
                            },
                        ]
                    }
                }
            }
        }
    )
    assert (await manager.search("Q42"))["results"][0]["statements"] == {"instance of": ["Q5"]}
    net.public.side_effect = Unavailable("HTTP error", 404)
    with pytest.raises(Unavailable, match="coverage"):
        await manager.search("weather forecast")
    net.service.assert_not_called()


async def test_direct_mode_excludes_unrestricted_renderer_and_enforces_final_url(monkeypatch):
    monkeypatch.setattr(web_mcp, "resolve", AsyncMock(return_value="8.8.8.8"))
    config = WebSettings(
        enabled=True,
        share=True,
        mode="direct",
        resources=[WIKI, {**GENERAL, "kind": "browserless"}],
    )
    assert "browse" not in config.tools()
    net = AsyncMock()
    config.resources[1].kind = "renderer"
    manager = Research(config, net)
    net.service.return_value = document({"html": "<p>article</p>", "url": URL})
    with pytest.raises(Unavailable, match="left approved"):
        await manager.read("https://en.wikipedia.org", browse=True)
    assert net.service.await_args.args[1]["allowed_hosts"] == ["en.wikipedia.org"]


async def test_private_errors_and_limits(tmp_path, monkeypatch):
    settings = Settings(tmp_path)
    settings.save_research(WEB)
    monkeypatch.setattr(Network, "service", AsyncMock(side_effect=RuntimeError("secret-marker")))
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
        data = await tools.call("web__search", {"query": "latest news"})
        assert not json.loads(data)["ok"] and "secret-marker" not in data
        data = await tools.call("web__read", {"url": URL, "javascript": "do something"})
        assert not json.loads(data)["ok"]


@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_provider_roundtrip(provider, tmp_path, monkeypatch):
    from test_memory_responses import final_message, mock_openai, response_output
    from test_responses import config_body

    from franki.responses import ResponseClient

    settings = Settings(tmp_path)
    settings.save_research(WEB)
    monkeypatch.setattr(
        Network,
        "service",
        AsyncMock(
            return_value=document(
                {"results": [{"url": URL, "title": "News", "snippet": "Museum reopens Monday"}]}
            )
        ),
    )
    args = {"query": "latest news"}
    answer = "The museum reopens Monday."

    def openai(req):
        data = json.loads(req.content)
        last = data["input"][-1]
        if last.get("role") == "user":
            item = {
                "type": "function_call",
                "id": "fc_web",
                "call_id": "call_web",
                "name": "web__search",
                "arguments": json.dumps(args),
                "status": "completed",
            }
        else:
            assert "Museum reopens Monday" in last["output"]
            item = final_message(answer)
        return httpx.Response(200, json=response_output([item]))

    async def ollama(req):
        data = await req.json()
        last = data["messages"][-1]
        if last["role"] == "user":
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "web__search", "arguments": args}}],
            }
        else:
            assert "Museum reopens Monday" in last["content"]
            message = {"role": "assistant", "content": answer}
        return web.json_response({"message": message, "done": True})

    mock_openai(monkeypatch, openai)
    app = web.Application()
    app.router.add_post("/api/chat", ollama)
    async with TestServer(app) as server:
        settings.save_response(config_body(provider=provider, ollama_url=str(server.make_url("/"))))
        async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
            result = await ResponseClient().generate(
                "Latest news?", settings.response, toolbox=tools
            )
            assert result == answer
            assert tools.trace == [{"server": "web", "tool": "search", "ok": True}]


async def test_unapproved_searxng_result_and_failed_service():
    net = AsyncMock()
    manager = Research(
        WebSettings(
            provider="General", resources=[{**GENERAL, "kind": "searxng", "engines": ["wikipedia"]}]
        ),
        net,
    )
    net.service.return_value = document(
        {"results": [{"title": "Test", "url": URL, "engines": ["other"]}]}
    )
    with pytest.raises(Unavailable, match="unapproved"):
        await manager.search("test")
    net.service.return_value = document({"results": [], "unresponsive_engines": ["wikipedia"]})
    with pytest.raises(Unavailable, match="unavailable"):
        await manager.search("test")


async def test_web_archive_local_visibility_and_provider_filter(tmp_path):
    from franki.conversation import Conversations
    from franki.memory import MemoryStore
    from franki.responses import ResponseWorker

    store = MemoryStore(tmp_path / "memory.sqlite3")
    settings = Settings(tmp_path)
    try:
        worker = ResponseWorker(tmp_path, settings, AsyncMock(), conversations=Conversations(store))
        Receiver(tmp_path, settings=settings, responses=worker)
        topic = store.select_topic(None, "News")
        settings.save_research(WEB)
        store.archive_turn(
            topic,
            "example.wav",
            "What happened?",
            "Puffins arrived",
            exposure=settings.response.sharing_mask,
        )
        for share in (True, False):
            settings.save_research({**WEB, "share": share})
            assert store.search("Puffins")["matches"]
            async with MCPRegistry(store.path, settings=settings).open() as tools:
                reply = json.loads(await tools.call("memory__search_memory", {"query": "Puffins"}))
                assert bool(reply["result"]["matches"]) is share
    finally:
        store.close()


async def test_openalex_and_arxiv_lookup():
    net = AsyncMock()
    manager = Research(
        WebSettings(
            mode="direct",
            resources=[
                {"name": "Crossref", "kind": "crossref", "enabled": True, "priority": 3},
                {"name": "OpenAlex", "kind": "openalex", "enabled": True},
                {"name": "arXiv", "kind": "arxiv", "enabled": True},
            ],
        ),
        net,
    )
    net.public.return_value = document(
        {
            "results": [
                {
                    "title": "First article",
                    "id": "https://openalex.org/W1",
                    "authorships": [{"author": {"display_name": "Researcher"}}],
                    "cited_by_count": 3,
                }
            ]
        }
    )
    data = await manager.search("OpenAlex papers")
    assert data["results"][0]["authors"] == ["Researcher"]
    assert data["results"][0]["citations"] == 3
    assert net.public.await_args.args[0] == "https://api.openalex.org/works"
    net.public.return_value = Document(
        URL,
        """<feed xmlns="http://www.w3.org/2005/Atom">
        <entry><id>http://arxiv.org/abs/1234.56789</id><title>A preprint</title>
        <author><name>Author</name></author><summary>Example</summary></entry></feed>""",
        "application/atom+xml",
    )
    data = await manager.search("arxiv papers")
    assert data["results"][0]["authors"] == ["Author"]
    assert data["results"][0]["url"] == "https://arxiv.org/abs/1234.56789"
    assert net.public.await_args.kwargs["fmt"] == "feed"


async def test_single_document_grant(monkeypatch):
    monkeypatch.setattr(web_http, "resolve", AsyncMock(return_value="8.8.8.8"))
    net = Network()
    net._request = AsyncMock(return_value=Document(URL, "Official manual", "text/plain"))
    manager = Research(
        WebSettings(
            mode="direct",
            resources=[Resource(name="Manual", kind="docs", url=URL, page_only=True, enabled=True)],
        ),
        net,
    )
    assert (await manager.search("topic", source="Manual"))["results"][0][
        "snippet"
    ] == "Official manual"
    assert (await manager.read(URL))["text"] == "Official manual"
    for other in (URL + "?x=y", URL + "2", "https://example.org/other"):
        with pytest.raises(Unavailable):
            await manager.read(other)
    net._request.return_value = "/other"
    with pytest.raises(Unavailable):
        await manager.read(URL)
    assert net._request.await_count == 3


async def test_weather_location_uses_only_nws_and_preserves_leading_zero():
    from franki.web_sources import weather_location

    net = AsyncMock()
    net.public.return_value = Document(
        "https://forecast.weather.gov/MapClick.php?CityName=Example&state=MA&lat=42.0&lon=-71.2",
        "",
        "text/html",
    )
    assert await weather_location(net, "01234") == {
        "latitude": 42.0,
        "longitude": -71.2,
        "location": "Example, MA",
    }
    assert net.public.await_args.kwargs["params"] == {"inputstring": "01234"}
    assert net.public.await_args.kwargs["hosts"] == {"forecast.weather.gov"}
    for code in (1234, "1234", "123456", "1234x", None):
        with pytest.raises(Unavailable):
            await weather_location(net, code)
    net.public.assert_awaited_once()
    net.public.return_value = Document("https://forecast.weather.gov/zipcity.php", "", "text/html")
    with pytest.raises(Unavailable, match="No NWS location"):
        await weather_location(net, "00000")


async def test_live_debug_events_persist_before_search_finishes(tmp_path, monkeypatch):
    settings = Settings(tmp_path)
    settings.save_research(WEB)
    timing = TurnTiming(tmp_path / "capture.wav", "capture_end_received")
    timing.save("response_queued")
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_for_provider(*args):
        entered.set()
        await release.wait()
        return document({"results": [{"title": "Private title", "url": URL}]})

    monkeypatch.setattr(Network, "service", wait_for_provider)
    token = current.set(timing)
    try:
        async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
            task = asyncio.create_task(tools.call("web__search", {"query": "latest uniqueXYZ"}))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                live = TurnTiming.read(timing.recording)["events"]
                assert live[-2]["message"] == "#1 web.search · started"
                assert live[-1]["message"].startswith("General search · General")
                assert not task.done()
            finally:
                release.set()
                await task
            await tools.call("computer__run_command", {"command": "private_action"})
    finally:
        current.reset(token)
    events = TurnTiming.read(timing.recording)["events"]
    assert events[: len(live)] == live
    assert "1 result" in events[-3]["message"]
    assert "#1 web.search · completed" in events[-2]["message"]
    assert "denied by policy" in events[-1]["message"]
    assert [e["elapsed"] for e in events] == sorted(e["elapsed"] for e in events)
    for private in ["uniqueXYZ", "Private title", URL, "private_action", ENDPOINT]:
        assert private not in json.dumps(events)


async def test_debug_fallback_records_failures_and_configured_sources(tmp_path):
    timing = TurnTiming(tmp_path / "capture.wav", "capture_end_received")
    network = AsyncMock()
    network.public.side_effect = TimeoutError("private hostname")
    network.service.return_value = document({"results": []})
    research = Research(WebSettings(**WEB), network)
    token = current.set(timing)
    try:
        await research.search("wikipedia")
        network.public.side_effect = None
        network.public.return_value = Document(URL, "Private article", "text/plain")
        await research.read("https://en.wikipedia.org/wiki/Private_article")
    finally:
        current.reset(token)
    events = timing.data["events"]
    assert [e["level"] for e in events] == ["INFO", "WARN", "INFO", "INFO", "INFO", "INFO", "INFO"]
    for row, text in zip(
        events,
        [
            "Reference (wikipedia) · started",
            "timed out",
            "expanding to general search",
            "General search · General",
            "0 results",
            "Read · Reference",
            "http · 0 links",
        ],
        strict=True,
    ):
        assert text in row["message"]
    assert "private" not in json.dumps(events).lower()


WIKIDATA = {"kind": "wikidata", "name": "Facts", "enabled": True}


def population_claim(amount, date, precision=11, rank="normal"):
    return {
        "rank": rank,
        "mainsnak": {"datavalue": {"value": {"amount": amount}}},
        "qualifiers": {"P585": [{"datavalue": {"value": {"time": date, "precision": precision}}}]},
    }


async def test_wikidata_population_lookup_from_spoken_name_to_dated_statements(tmp_path):
    network = AsyncMock()
    research = Research(WebSettings(mode="direct", resources=[WIKI, WIKIDATA]), network)
    claims = [
        population_claim("+10", "+1990-00-00T00:00:00Z", 9),
        population_claim("+42", "+2025-01-01T00:00:00Z", rank="deprecated"),
        {"rank": "normal", "mainsnak": {"snaktype": "novalue"}},
        population_claim("+12", "+2010-01-01T00:00:00Z", 9),
        population_claim("+16", "+2021-12-00T00:00:00Z", 10),
        population_claim("+11", "+2000-01-01T00:00:00Z", 9),
        population_claim("+13", "+2020-04-01T00:00:00Z", rank="preferred"),
    ]
    network.public.side_effect = [
        document({"search": []}),
        document({"search": [{"id": "Q866294", "label": "Cape Girardeau"}]}),
        document({"entities": {"Q866294": {"claims": {"P1082": claims}}}}),
    ]
    timing = TurnTiming(tmp_path / "capture.wav", "test")
    token = current.set(timing)
    try:
        match = await research.search("What is the population of Cape Girardeau Missouri?")
        assert "QID" in match["next_step"]
        item = await research.search(match["results"][0]["entity"])
    finally:
        current.reset(token)
    calls = [call.kwargs["params"] for call in network.public.await_args_list]
    assert [call["search"] for call in calls[:2]] == [
        "Cape Girardeau Missouri",
        "Cape Girardeau, Missouri",
    ]
    assert calls[2]["ids"] == "Q866294"
    assert "next_step" not in item
    counts = item["results"][0]["statements"]["population"]
    assert [x["people"] for x in counts] == [13, 16, 12, 11, 10]
    assert [x["as_of"] for x in counts[:3]] == ["2020-04-01", "2021-12", "2010"]
    events = timing.data["events"]
    assert "entity search" in events[0]["message"] and "statements" in events[2]["message"]
    assert "Cape Girardeau" not in str(events) and "Q866294" not in str(events)
    network.service.assert_not_awaited()


@pytest.mark.parametrize(
    "query",
    [
        "Missouri population",
        "Missouri population (P1082)",
        "Missouri's population",
        "Does Wikidata have the population of Missouri?",
    ],
)
async def test_wikidata_uses_entity_name_and_explains_no_match(query):
    network = AsyncMock()
    network.public.return_value = document({"search": []})
    research = Research(WebSettings(resources=[WIKIDATA]), network)
    result = await research.search(query)
    assert network.public.await_count == 1
    assert network.public.await_args.kwargs["params"]["search"] == "Missouri"
    assert "No entity matched" in result["next_step"]


async def test_wikidata_connection_test_requires_both_stages():
    network = AsyncMock()
    research = Research(WebSettings(resources=[WIKIDATA]), network)
    network.public.side_effect = [
        document({"search": []}),
        document({"search": [{"id": "Q42", "label": "Douglas Adams"}]}),
        document({"entities": {"Q42": {"missing": ""}}}),
    ]
    with pytest.raises(Unavailable, match="sample entities"):
        await research.test("Facts")
    with pytest.raises(Unavailable, match="sample statements"):
        await research.test("Facts")
    assert network.public.await_args.kwargs["params"]["ids"] == "Q42"


@pytest.mark.parametrize(
    "mode, expansion", [("direct", False), ("first", True), ("general", False)]
)
async def test_web_search_only_advertises_usable_expansion(tmp_path, mode, expansion):
    settings = Settings(tmp_path)
    settings.save_research({**WEB, "mode": mode})
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
        search = next(t for t in tools.tools if t["name"] == "web__search")
        assert ("expand" in search["parameters"]["properties"]) == expansion
        expected = {
            "direct": ["Reference"],
            "first": ["Reference", "General"],
            "general": ["General"],
        }[mode]
        assert search["parameters"]["properties"]["source"]["enum"] == expected
