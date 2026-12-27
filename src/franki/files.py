"""Private Markdown publication, local viewer and document tools."""

import asyncio
import os
import re
import stat
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from aiohttp import web
from jsonschema import ValidationError, validate
from markdown_it import MarkdownIt
from mcp.server import Server

from franki import drafts
from franki.timing import current

MAX_BYTES = 128 * 1024
FILENAME = re.compile(r"\d{8}-\d{6}-[a-f0-9]{12}-(?P<title>[\w -]+)\.md")
MARKDOWN = MarkdownIt("js-default", {"html": False}).disable("image")
MARKDOWN.validateLink = lambda url: url.lower().startswith(("https://", "http://"))


@contextmanager
def folder(directory: Path):
    path = directory / "files"
    path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Use a private files directory.")
        yield fd
    finally:
        os.close(fd)


def document_name(title):
    if not title.strip() or len(title) > 240 or any(c in title for c in "/\\\0"):
        raise ValueError("Supply a short title without a path.")
    # Bound the filename in bytes even for multi-byte Unicode titles.
    label = " ".join(re.sub(r"[^\w -]", " ", title).split())
    label = label.encode()[:200].decode(errors="ignore").strip() or "Document"
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid4().hex[:12]}-{label}.md"


def create_markdown(directory, title, content):
    if len(title) > 200 or len(content.encode()) > MAX_BYTES:
        raise ValueError("Supply a short title and Markdown up to 128 KiB.")
    return publish_markdown(directory, document_name(title), content)


def publish_markdown(directory, name, content):
    data = content.encode()
    if (
        not FILENAME.fullmatch(name)
        or not content.strip()
        or "\0" in content
        or len(data) > drafts.REPORT_BYTES
    ):
        raise ValueError("Invalid document or report exceeds 1 MiB.")
    temporary = f".{uuid4().hex}.tmp"
    with folder(directory) as fd:
        output = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        try:
            with os.fdopen(output, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Publish the finished file atomically. An existing name always wins.
            os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=fd)
    return {"filename": name}


def private_document(info):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077
        and 0 < info.st_size <= drafts.REPORT_BYTES
    )


def list_files(directory):
    files = []
    with folder(directory) as fd, os.scandir(fd) as entries:
        for entry in entries:
            if not (match := FILENAME.fullmatch(entry.name)):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if private_document(info):
                files.append(
                    {
                        "filename": entry.name,
                        "title": match["title"],
                        "created": info.st_mtime,
                        "size": info.st_size,
                    }
                )
    return sorted(files, key=lambda item: item["created"], reverse=True)


def read_file(directory, filename):
    if not isinstance(filename, str) or not FILENAME.fullmatch(filename):
        raise FileNotFoundError
    with folder(directory) as fd:
        source = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(source, "rb") as stream:
            if not private_document(os.fstat(source)):
                raise FileNotFoundError
            data = stream.read(drafts.REPORT_BYTES + 1)
            if len(data) > drafts.REPORT_BYTES:
                raise ValueError
            return data.decode("utf-8")


def register_routes(app, directory):
    async def files(request):
        try:
            body = await request.json()
            if request.path == "/files/list":
                if body != {}:
                    raise ValueError
                return web.json_response({"files": await asyncio.to_thread(list_files, directory)})
            if not isinstance(body, dict) or body.keys() != {"filename"}:
                raise ValueError
            text = await asyncio.to_thread(read_file, directory, body["filename"])
            if request.path == "/files/download":
                return web.Response(
                    body=text.encode("utf-8"),
                    content_type="text/markdown",
                    headers={"Content-Disposition": "attachment"},
                )
            return web.json_response({"html": await asyncio.to_thread(MARKDOWN.render, text)})
        except ValueError:
            return web.json_response({"error": "Invalid file request or Markdown."}, status=400)
        except OSError:
            return web.json_response({"error": "Files or document unavailable."}, status=404)

    for operation in ("list", "read", "download"):
        app.router.add_post(f"/files/{operation}", files)


def create_server(directory, workspace=None):
    workspace = workspace or drafts.Workspace(directory)
    operations = {t.name: t for t in drafts.tools()}
    server = Server("Franki files")

    @server.list_tools()
    async def list_tools():
        return list(operations.values())

    # The SDK's schema errors can include the entire rejected document.
    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        if name not in operations:
            raise ValueError("Unknown document operation.")
        try:
            validate(arguments, operations[name].inputSchema)
            return await asyncio.to_thread(workspace.run, name, **arguments)
        except ValidationError as exc:
            if workspace.graph and (timing := current.get()):
                timing.event("research", f"Invalid document arguments · {exc.validator}", "WARN")
            raise ValueError("Invalid document arguments.") from None
        except ValueError as exc:
            if workspace.graph and (timing := current.get()):
                # Only classify known document validation errors. No user text in logs.
                category = next(
                    (
                        word
                        for word in ("citation", "review", "heading", "evidence", "PDF", "size")
                        if word in str(exc)
                    ),
                    "validation",
                )
                timing.event("research", f"Document check · {category}", "WARN")
            raise
        except (OSError, StopIteration):
            raise ValueError("Document unavailable or storage failed.") from None

    return server
