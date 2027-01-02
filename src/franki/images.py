"""Private image files and durable, many-to-many links to exchanges."""

import asyncio
import base64
import io
import os
import re
from uuid import uuid4

from PIL import Image, ImageOps

from franki import retention
from franki.image_engines import MAX_BYTES, ImageError, execute

MAX_IMAGES = 4
FORMATS = ("PNG", "JPEG", "WEBP")


def decode(data, *, vision=False):
    if not 0 < len(data) <= MAX_BYTES:
        raise ImageError("Choose an image up to 12 MiB.")
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as image:
            if (
                max(image.size) > 8192
                or image.width * image.height > 16_000_000
                or getattr(image, "is_animated", False)
            ):
                raise ImageError("Use a still image up to 16 megapixels and 8,192 pixels per side.")
            fmt = image.format
            image.load()
            frame = ImageOps.exif_transpose(image)
            dimensions = frame.size
            limit = 1536 if vision else 384
            frame.thumbnail((limit, limit), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            frame.convert("RGB").save(buffer, format="JPEG", quality=92 if vision else 84)
            return fmt, dimensions, buffer.getvalue()
    except ImageError:
        raise
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError, OverflowError):
        raise ImageError("Choose a valid PNG, JPEG or WebP still image.") from None


class Images:
    def __init__(self, settings, store):
        self.settings = settings
        self.store = store
        self.root = settings.directory / "images"
        self.write_lock = asyncio.Lock()
        self.local_slot = asyncio.Lock()

    def path(self, kind, key):
        if not re.fullmatch("[0-9a-f]{32}", key) or kind not in {
            "generated",
            "uploads",
            "thumbnails",
        }:
            raise ImageError("Invalid image reference.")
        folder = self.root / kind
        if self.root.is_symlink() or folder.is_symlink() or (folder / key).is_symlink():
            raise ImageError("Unsafe image path.")
        return folder / key

    def get(self, key):
        if not isinstance(key, str):
            raise ImageError("Invalid image reference.")
        row = self.store.one("SELECT * FROM images WHERE id=?", key)
        if not row:
            raise ImageError("Image no longer available.")
        return row

    def validate(self, ids):
        if (
            not isinstance(ids, list)
            or len(ids) > MAX_IMAGES
            or not all(isinstance(i, str) for i in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ImageError("Attach up to four different images.")
        if ids and not self.settings.response.share_files:
            raise ImageError("Enable file sharing to send images to your reply model.")
        for key in ids:
            self.get(key)

    def link(self, recording, ids, role="user"):
        with self.store.connection as db:
            db.executemany(
                "INSERT OR IGNORE INTO exchange_images VALUES(?,?,?)",
                [(recording, key, role) for key in ids],
            )

    def refs(self, recording, role=None):
        return [
            row["image_id"]
            for row in self.store.rows(
                "SELECT image_id FROM exchange_images WHERE recording=? AND (? IS NULL OR role=?) ORDER BY rowid",
                recording,
                role,
                role,
            )
        ]

    def decorate_turns(self, topic_id, turns):
        links = {}
        for row in self.store.rows(
            """SELECT recording,role,image_id FROM exchange_images i JOIN exchanges USING(recording)
               WHERE conversation_id=? ORDER BY i.rowid""",
            topic_id,
        ):
            group = links.setdefault(row["recording"], {})
            group.setdefault(row["role"] + "_images", []).append(row["image_id"])
        for turn in turns:
            turn.update(links.get(turn.pop("recording"), {}))

    async def save(self, data, *, result=None, prompt=None, recording=None, engine=None):
        async with self.write_lock:
            fmt, (width, height), small = await asyncio.to_thread(decode, data)
            if not retention.has_capacity(self.settings, recording_bytes=len(data) + len(small)):
                raise ImageError("Image storage is full. Delete images or raise the storage limit.")
            self.root.mkdir(exist_ok=True, mode=0o700)
            key = uuid4().hex
            kind = "generated" if result else "uploads"
            paths = []
            try:
                for part, body in ((kind, data), ("thumbnails", small)):
                    path = self.path(part, key)
                    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    paths.append(path)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(body)
                with self.store.connection as db:
                    db.execute(
                        "INSERT INTO images VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            key,
                            kind,
                            fmt,
                            width,
                            height,
                            self.store.clock(),
                            engine,
                            result.model if result else None,
                            prompt,
                            result.seed if result else None,
                        ),
                    )
                    if recording:
                        db.execute(
                            "INSERT INTO exchange_images VALUES(?,?,'assistant')", (recording, key)
                        )
            except BaseException:
                for path in paths:
                    path.unlink(missing_ok=True)
                raise
            return self.get(key)

    async def generate(self, request, recording=None):
        config = self.settings.images
        if self.root.is_symlink():
            raise ImageError("Unsafe image directory.")
        if not retention.has_capacity(self.settings, recording_bytes=MAX_BYTES):
            raise ImageError("Make room for a generated image before starting.")
        if config.local:
            async with self.local_slot:
                if self.settings.images != config:
                    raise ImageError("Image settings changed. Please try again.")
                result = await execute(self.settings, request)
        else:
            result = await execute(self.settings, request)
        return await self.save(
            result.data,
            result=result,
            recording=recording,
            prompt=request.prompt,
            engine=config.engine,
        )

    def delete(self, key):
        row = self.get(key)
        for part in (row["kind"], "thumbnails"):
            self.path(part, key).unlink(missing_ok=True)
        with self.store.connection as db:
            db.execute("DELETE FROM images WHERE id=?", (key,))

    def gallery(self, kind, offset):
        if (
            kind not in ("", "generated", "uploads")
            or type(offset) is not int
            or not 0 <= offset < 2**63
        ):
            raise ImageError("Invalid gallery filter.")
        rows = self.store.rows(
            "SELECT * FROM images WHERE (?='' OR kind=?) ORDER BY created_at DESC,rowid DESC LIMIT 41 OFFSET ?",
            kind,
            kind,
            offset,
        )
        return {"images": [self.details(row) for row in rows[:40]], "more": len(rows) > 40}

    def details(self, row):
        row["conversations"] = self.store.rows(
            """SELECT DISTINCT c.id,c.title,c.state FROM exchange_images i
            JOIN exchanges e USING(recording) JOIN conversations c ON c.id=e.conversation_id
            WHERE i.image_id=?""",
            row["id"],
        )
        return row

    async def vision(self, ids):
        paths = [self.path(self.get(key)["kind"], key) for key in ids]

        def encode():
            return [
                base64.b64encode(decode(path.read_bytes(), vision=True)[2]).decode()
                for path in paths
            ]

        return await asyncio.to_thread(encode)
