from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from aiohttp.test_utils import TestClient, TestServer

from franki import documentation
from franki.receiver import Receiver


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag in {"a", "link"}:
            self.links.append(dict(attrs)["href"])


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
