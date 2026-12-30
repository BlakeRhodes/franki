"""Connect an OAuth MCP server while the Franki host is stopped. Run from the checkout root."""

import argparse
import asyncio
import json
import secrets
from pathlib import Path

import httpx
from aiohttp import web

from franki import mcp_oauth
from franki.settings import Settings, SettingsDraft


async def connect(profile, path, directory, allow):
    name = profile["name"]
    url = mcp_oauth.https(profile["url"])
    settings = Settings(directory)
    draft = SettingsDraft(settings.data)
    servers = [{"name": s["name"], "url": s["url"]} for s in settings.mcp_servers]
    existing = next((s for s in settings.mcp_servers if s["name"] == name), None)
    if not existing:
        servers.append({"name": name, "url": url})
    elif existing["url"] != url or existing.get("token") or existing.get("headers"):
        raise ValueError("The server name is already in use by another connection.")
    draft.save_mcp_servers(servers)
    spec = draft.configured_server(name, url)
    if allow:
        draft.save_tool_policy(
            {"server": name, "url": url, "permissions": dict.fromkeys(allow, "allow")}
        )
        spec = draft.configured_server(name, url)
    spec.pop("readback_fields", None)
    if profile.get("readback_fields"):
        spec["readback_fields"] = profile["readback_fields"]
    client = json.loads(path.read_text())
    client = client.get("web", client)
    credentials = {
        "client_id": client["client_id"],
        "client_secret": client.get("client_secret", ""),
        "resource": url,
        "token_endpoint": mcp_oauth.https(profile["token_endpoint"]),
        "scopes": profile["scopes"],
    }
    callback = f"/oauth/{name}/callback"
    redirect = "http://127.0.0.1:8766" + callback
    state = secrets.token_urlsafe()
    verifier = secrets.token_urlsafe(64)
    start = f"/oauth/{name}/start/" + secrets.token_urlsafe()
    done = asyncio.Event()
    used = False
    connected = False
    authorize_url = mcp_oauth.authorization(
        profile, credentials["client_id"], redirect, state, verifier
    )

    async def begin(request):
        if request.host != "127.0.0.1:8766" or used:
            raise web.HTTPForbidden()
        raise web.HTTPFound(authorize_url)

    async def finish(request):
        nonlocal used, connected
        if used or request.host != "127.0.0.1:8766" or request.query.get("state") != state:
            raise web.HTTPForbidden()
        used = True
        message = "OAuth consent was cancelled or incomplete. Run setup again."
        try:
            if code := request.query.get("code"):
                result = await mcp_oauth.exchange(
                    credentials,
                    grant_type="authorization_code",
                    code=code,
                    code_verifier=verifier,
                    redirect_uri=redirect,
                )
                spec["oauth"] = {**credentials, "refresh_token": result["refresh_token"]}
                if json.loads(settings.path.read_text()) != settings.data:
                    raise ValueError("Settings changed. Run setup again.")
                settings.commit(draft.data)
                connected = True
                message = f"{name} connected to Franki. You can close this tab."
        except (KeyError, httpx.HTTPError):
            message = "OAuth authorization failed. Check the client and retry setup."
        except ValueError as error:
            message = str(error)
        finally:
            done.set()
        print(message, flush=True)
        return web.Response(
            text=message, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        )

    app = web.Application()
    app.router.add_get(start, begin, allow_head=False)
    app.router.add_get(callback, finish, allow_head=False)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 8766).start()
        print(
            "Open on this computer within 10 minutes:", "http://127.0.0.1:8766" + start, flush=True
        )
        await asyncio.wait_for(done.wait(), 600)
    finally:
        await runner.cleanup()
    return connected


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--allow", nargs="+", help="Replace tool grants with this allow list")
    parser.add_argument("client_json", type=Path)
    parser.add_argument("--data-dir", default=Path(".local"), type=Path)
    args = parser.parse_args()
    try:
        connected = asyncio.run(
            connect(
                json.loads(args.profile.read_text()), args.client_json, args.data_dir, args.allow
            )
        )
        if not connected:
            raise SystemExit(1)
    except TimeoutError:
        parser.error("Sign-in expired. Run setup again.")
    except ValueError as error:
        parser.error(str(error))
    except OSError:
        parser.error("Check the input files and stop Franki before connecting.")
    except KeyError:
        parser.error("Check the OAuth profile and client JSON files.")
