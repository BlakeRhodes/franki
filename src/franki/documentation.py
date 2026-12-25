"""Read-only guides bundled with Franki, served only by the local setup app."""

from html import escape
from pathlib import Path

from aiohttp import web
from markdown_it import MarkdownIt

GUIDES = {
    "index.md": "Start here",
    "install.md": "Install the host",
    "firmware.md": "Flash the Echo",
    "network.md": "Pair and connect",
    "providers.md": "Models and privacy",
    "security.md": "Security",
    "tools.md": "Computer and MCP tools",
    "memory.md": "Memory",
    "operations.md": "Storage and recovery",
    "troubleshooting.md": "Logs and troubleshooting",
    "development.md": "Development",
}
# Explicit public paths keep other files private, including any stray files in docs/.
PAGES = {"/docs/" + name: name for name in GUIDES}
PAGES["/docs/"] = "index.md"
PUBLIC_PATHS = frozenset({"/docs", "/static/docs.css", *PAGES})
DIRECTORY = Path(__file__).with_name("docs")
MARKDOWN = MarkdownIt("js-default")


async def guide(request):
    if request.path == "/docs":
        return web.Response(status=302, headers={"Location": "/docs/"})
    name = PAGES[request.path]
    source = DIRECTORY / name
    if source.is_symlink() or not source.is_file():
        raise web.HTTPNotFound()
    body = MARKDOWN.render(source.read_text(encoding="utf-8"))
    links = []
    for filename, title in GUIDES.items():
        current = ' aria-current="page"' if filename == name else ""
        links.append(f'<a href="{filename}"{current}>{escape(title)}</a>')
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{escape(GUIDES[name])} · Franki documentation</title>
  <link rel="stylesheet" href="/static/docs.css">
</head>
<body>
  <a class="skip" href="#guide">Skip to guide</a>
  <header><a href="/docs/">Franki <span>/ Docs</span></a><a href="/">Open Franki</a></header>
  <div class="layout">
    <nav aria-label="Guides">{"".join(links)}</nav>
    <main id="guide">{body}</main>
  </div>
</body>
</html>"""
    return web.Response(
        text=html, content_type="text/html", headers={"Referrer-Policy": "no-referrer"}
    )
