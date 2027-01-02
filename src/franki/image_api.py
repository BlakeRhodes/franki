"""Image routes share the host's session, origin and CSRF checks."""

import asyncio
import sqlite3
import subprocess

from aiohttp import web

from franki import image_assets
from franki.image_engines import MAX_BYTES, ImageError, Request, devices, execute


def routes(app, host):
    settings = host.settings
    images = host.responses.images

    async def handle(request):
        action = request.match_info.get("action")
        try:
            if request.method == "PUT":
                if host.cleaning or not settings.response.share_files:
                    raise ImageError("Enable file sharing before uploading images.")
                data = bytearray()
                async for chunk in request.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ImageError("Choose an image up to 12 MiB.")
                return web.json_response(await images.save(data))
            if request.method in ("GET", "HEAD"):
                try:
                    row = images.get(request.match_info["key"])
                except ImageError:
                    raise web.HTTPNotFound() from None
                thumb = request.query.get("thumbnail") == "1"
                path = images.path("thumbnails" if thumb else row["kind"], row["id"])
                fmt = "jpeg" if thumb else row["format"].lower()
                return web.Response(
                    body=await asyncio.to_thread(path.read_bytes),
                    content_type="image/" + fmt,
                    headers={"Content-Disposition": f'attachment; filename="{row["id"]}.{fmt}"'},
                )
            body = await request.json()
            if not isinstance(body, dict):
                raise ImageError("Invalid image request.")
            if action == "details":
                return web.json_response(images.details(images.get(body["id"])))
            if action == "gallery":
                return web.json_response(
                    images.gallery(body.get("kind", ""), body.get("offset", 0))
                )
            if action == "delete" and body.get("confirm") is True:
                images.delete(body["id"])
                return web.json_response({"deleted": True})
            if action == "settings":
                if body:
                    settings.save_images(body)
                return web.json_response(
                    {
                        "settings": settings.images.public(),
                        "devices": list(await devices()),
                        "profiles": list(image_assets.PROFILES),
                    }
                )
            if action == "check":
                await execute(settings)
                return web.json_response({"message": "Engine and model available."})
            if action == "test" and body.get("confirm") is True:
                return web.json_response(
                    await images.generate(Request("A red sailboat on a mountain lake, watercolor."))
                )
            if action in ("manifest", "install") and body.get("profile") in image_assets.PROFILES:
                profile = body["profile"]
                if action == "install":
                    if body.get("confirm") is not True:
                        raise ImageError("Confirm installation after reviewing the download.")
                    async with images.local_slot:
                        await asyncio.to_thread(image_assets.install, settings.directory, profile)
                return web.json_response(image_assets.manifest(settings.directory, profile))
            raise ImageError("Invalid image action.")
        except (KeyError, TypeError, ValueError) as exc:
            return web.json_response(
                {"error": str(exc) if isinstance(exc, ValueError) else "Invalid image request."},
                status=400,
            )
        except (OSError, sqlite3.Error, subprocess.SubprocessError):
            return web.json_response(
                {"error": "Check image files, disk space and download access."}, status=503
            )

    app.router.add_put("/images/upload", handle)
    app.router.add_post("/images/{action}", handle)
    app.router.add_get("/images/{key}", handle)
