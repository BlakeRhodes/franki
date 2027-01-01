import json
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_memory_responses import final_message, mock_openai, response_output
from test_responses import config_body

from franki import docs_mcp, documentation
from franki.mcp_tools import MCPRegistry
from franki.policy import Decision, ToolPolicy
from franki.receiver import Receiver
from franki.responses import ResponseClient
from franki.settings import Settings


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag in {"a", "link"}:
            self.links.append(dict(attrs)["href"])


def test_readme_links_resolve_and_index_reaches_every_guide():
    root = Path(__file__).resolve().parents[1]
    readme = Links()
    readme.feed(documentation.MARKDOWN.render((root / "README.md").read_text()))
    paths = {urlsplit(link).path for link in readme.links if not urlsplit(link).scheme}
    assert "src/franki/docs/index.md" in paths
    for path in paths:
        assert (root / path).is_file(), path

    index = Links()
    index.feed(documentation.MARKDOWN.render(documentation.read_guide("index.md")))
    assert set(documentation.GUIDES) - {"index.md"} <= set(index.links)


@pytest.mark.parametrize(
    ("query", "guide"),
    [
        ("Echo button controls", "firmware.md"),
        ("Echo light colors", "network.md"),
        ("Retry latest", "troubleshooting.md"),
        ("Which settings need approval?", "settings.md"),
        ("Switch reply providers", "settings.md"),
        ("hide saved chats", "memory.md"),
        ("background tasks", "memory.md"),
        ("install skills", "skills.md"),
        ("default skill permissions", "skills.md"),
        ("changed or suspended skills", "skills.md"),
        ("skill approvals", "security.md"),
        ("WireGuard phone", "install.md"),
    ],
)
def test_spoken_help_finds_instructions_before_examples(query, guide):
    assert docs_mcp.lookup(query=query)["matches"][0]["guide"] == guide


async def test_local_guides_are_readable_and_linked_before_login(tmp_path):
    receiver = Receiver(tmp_path)
    assert {p.name for p in documentation.DIRECTORY.glob("*.md")} == set(documentation.GUIDES)
    async with TestClient(TestServer(receiver.setup_app())) as client:
        root = await (await client.get("/")).text()
        assert 'href="/docs/"' in root
        assert (await client.get("/docs", allow_redirects=False)).headers["Location"] == "/docs/"
        assert (await client.get("/static/docs.css")).content_type == "text/css"
        for path in documentation.PAGES:
            page = await client.get(path)
            assert page.status == 200 and page.content_type == "text/html"
            assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
            assert page.headers["Referrer-Policy"] == "no-referrer"
            text = await page.text()
            assert text.count("<h1>") == 1 and 'aria-current="page"' in text
            assert receiver.settings.token not in text
            assert (tmp_path / "admin.key").read_text().strip() not in text
            links = Links()
            links.feed(text)
            for link in links.links:
                if not urlsplit(link).scheme:
                    assert urlsplit(urljoin(path, link)).path in {
                        "/",
                        "/static/docs.css",
                        *documentation.PAGES,
                    }
        index = await (await client.get("/docs/")).text()
        assert "<table>" in index and '<a href="install.md">' in index
        assert (await client.get("/settings")).status == 401
        for path in ("/docs/admin.key", "/docs/private.md", "/docs/../settings", "/debug-log"):
            assert (await client.get(path)).status in {401, 404}
        for headers in ({"Host": "example.org"}, {"Origin": "https://example.org"}):
            assert (await client.get("/docs/", headers=headers)).status == 403
        assert (await client.post("/docs/", json={})).status == 401

    async with TestClient(TestServer(receiver.device_app())) as device:
        assert (await device.get("/docs/")).status == 404


async def test_guides_escape_html_and_exclude_unlisted_files_and_symlinks(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    monkeypatch.setattr(documentation, "DIRECTORY", docs)
    (docs / "index.md").write_text("<script>alert(1)</script>\n\n[link](javascript:alert(2))")
    (docs / "private.md").write_text("private")
    (docs / "install.md").symlink_to(tmp_path / "admin.key")
    async with TestClient(TestServer(Receiver(tmp_path).setup_app())) as client:
        text = await (await client.get("/docs/")).text()
        assert "&lt;script&gt;" in text and "<script>" not in text
        assert 'href="javascript:' not in text
        assert (await client.get("/docs/install.md")).status == 404
        assert (await client.get("/docs/private.md")).status in {401, 404}


async def test_docs_lookup_uses_public_guides_with_personal_sharing_off(tmp_path):
    settings = Settings(tmp_path)
    settings.save_response(config_body(share_files=False, share_commands=False, share_memory=False))
    settings.save_tool_policy({"computer_enabled": False})
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as tools:
        assert "docs__lookup" in {tool["name"] for tool in tools.tools}
        assert tools.policy.classify("docs", "write_file") is Decision.DENY

        async def lookup(**args):
            response = json.loads(await tools.call("docs__lookup", args))
            assert response["ok"]
            return response["result"]

        assert (await lookup())["guides"] == documentation.GUIDES
        results = await lookup(query="How do I pair my Echo?")
        assert 1 <= len(results["matches"]) <= 3
        assert results["matches"][0]["guide"] == "network.md"
        assert results["unavailable"] == []
        guide = await lookup(guide="network.md")
        assert guide["text"] == (documentation.DIRECTORY / "network.md").read_text()
        results = await lookup(query="AMBER led", guide="network.md")
        assert any("Connecting or offline" in m["text"] for m in results["matches"])
        assert (await lookup(query="nonexistent_keyword"))["matches"] == []
        assert tools.trace[-1] == {"server": "docs", "tool": "lookup", "ok": True}
        events = settings.audit.recent()
        assert events[0]["category"] == "docs" and events[0]["operation"] == "lookup"
        assert "nonexistent_keyword" not in json.dumps(events)


async def test_docs_tool_rejects_unlisted_files_links_and_invalid_requests(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    monkeypatch.setattr(documentation, "DIRECTORY", docs)
    private = docs / "private.md"
    private.write_text("private marker")
    (docs / "index.md").write_text("# Public marker")
    (docs / "install.md").symlink_to(private)
    (docs / "security.md").hardlink_to(private)
    (docs / "tools.md").write_bytes(b"x" * (documentation.MAX_GUIDE_BYTES + 1))
    (docs / "network.md").write_bytes(b"\xff")
    async with MCPRegistry(tmp_path / "memory.sqlite3").open() as tools:
        for arguments in (
            {"guide": "private.md"},
            {"guide": "../settings.json"},
            {"guide": str(private)},
            {"guide": "install.md"},
            {"guide": "security.md"},
            {"guide": "tools.md"},
            {"guide": "network.md"},
            {"query": "x" * 201},
            {"path": str(private)},
        ):
            output = await tools.call("docs__lookup", arguments)
            assert not json.loads(output)["ok"] and "private marker" not in output
        results = json.loads(await tools.call("docs__lookup", {"query": "marker"}))["result"]
        assert results["matches"] == [{"guide": "index.md", "text": "# Public marker"}]
        assert set(results["unavailable"]) == set(documentation.GUIDES) - {"index.md"}


def test_external_server_cannot_impersonate_docs(tmp_path):
    with pytest.raises(ValueError, match="reserved"):
        ToolPolicy([{"name": "docs", "permissions": {"lookup": "allow"}}])


async def test_spoken_question_uses_bundled_docs_even_with_legacy_server_name(
    tmp_path, monkeypatch
):
    settings = Settings(tmp_path)
    settings.save_response(config_body())
    legacy = {"name": "docs", "url": "https://example.invalid/mcp"}
    settings.commit({**settings.data, "mcp_servers": [legacy]})

    def handle(request):
        body = json.loads(request.content)
        last = body["input"][-1]
        if last.get("role") == "user":
            output = {
                "type": "function_call",
                "id": "fc_led",
                "call_id": "call_led",
                "name": "docs__lookup",
                "arguments": json.dumps({"query": "cyan", "guide": "network.md"}),
                "status": "completed",
            }
        else:
            assert last["type"] == "function_call_output" and last["call_id"] == "call_led"
            matches = json.loads(last["output"])["result"]["matches"]
            assert "Playing a reply" in matches[0]["text"]
            output = final_message("Cyan means I'm playing a reply.")
        return httpx.Response(200, json=response_output([output]))

    mock_openai(monkeypatch, handle)
    registry = MCPRegistry(tmp_path / "memory.sqlite3", settings.mcp_servers, settings=settings)
    async with registry.open() as tools:
        assert any("Rename" in error for error in tools.errors)
        answer = await ResponseClient().generate(
            "What does the cyan light mean?", settings.response, toolbox=tools
        )
        assert answer == "Cyan means I'm playing a reply."
        assert tools.trace == [{"server": "docs", "tool": "lookup", "ok": True}]
    assert settings.mcp_servers == [legacy]
