"""Read-only guides shared by the local setup app and franki's documentation tool."""

import os
import stat
from html import escape
from pathlib import Path

from aiohttp import web
from markdown_it import MarkdownIt

GUIDES = {
    "index.md": "Start here",
    "install.md": "Install the host",
    "firmware.md": "Flash the Echo",
    "network.md": "Pair and connect",
    "settings.md": "Change settings",
    "providers.md": "Models and privacy",
    "security.md": "Security",
    "tools.md": "Computer and MCP tools",
    "processes.md": "Processes and desktop",
    "web-search.md": "Web search and privacy",
    "skills.md": "Install and use skills",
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
MAX_GUIDE_BYTES = 16 * 1024


def read_guide(name: str) -> str:
    """Read only a listed, regular guide without following links to private files."""
    if name not in GUIDES:
        raise FileNotFoundError
    directory = os.open(DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FileNotFoundError
        data = source.read(MAX_GUIDE_BYTES + 1)
        if len(data) > MAX_GUIDE_BYTES:
            raise ValueError("Guide too large")
        return data.decode("utf-8")


async def guide(request):
    if request.path == "/docs":
        return web.Response(status=302, headers={"Location": "/docs/"})
    name = PAGES[request.path]
    try:
        text = read_guide(name)
    except (OSError, ValueError):
        raise web.HTTPNotFound() from None
    body = MARKDOWN.render(text)
    links = []
    for filename, title in GUIDES.items():
        current = ' aria-current="page"' if filename == name else ""
        links.append(f'<a href="{filename}"{current}>{escape(title)}</a>')
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{escape(GUIDES[name])} · franki documentation</title>
  <link rel="stylesheet" href="/static/docs.css">
</head>
<body>
  <a class="skip" href="#guide">Skip to content</a>
  <header><a href="/docs/">franki <span>/ Docs</span></a><a href="/">Open franki</a></header>
  <div class="layout">
    <nav aria-label="Documentation">{"".join(links)}</nav>
    <main id="guide">{body}</main>
  </div>
</body>
</html>"""
    return web.Response(
        text=html, content_type="text/html", headers={"Referrer-Policy": "no-referrer"}
    )
