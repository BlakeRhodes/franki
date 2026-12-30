import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
import test_browser_chat as chat_tests
from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp.types import LATEST_PROTOCOL_VERSION
from test_browser_chat import chat, send

from franki import mcp_oauth
from franki.policy import Decision, ToolPolicy
from franki.settings import Settings

host = chat_tests.host
OAUTH = {
    "client_id": "example",
    "client_secret": "private-client",
    "refresh_token": "private-refresh",
    "resource": "https://example.org/mcp",
    "token_endpoint": "https://example.org/token",
    "scopes": ["read", "compose"],
}


def test_authorization_uses_pkce_and_request_state():
    url = mcp_oauth.authorization(
        {
            **OAUTH,
            "authorization_endpoint": "https://example.org/authorize",
            "authorization_params": {"access_type": "offline"},
        },
        "example",
        "http://127.0.0.1:8766/oauth/example/callback",
        "random-state",
        "secret-verifier",
    )
    query = parse_qs(urlsplit(url).query)
    assert query["state"] == ["random-state"] and query["scope"] == ["read compose"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["access_type"] == ["offline"]
    assert "secret-verifier" not in url and "private" not in url


async def test_access_tokens_expire_and_stay_bound_to_endpoint(monkeypatch):
    token = AsyncMock(side_effect=[{"access_token": t, "expires_in": 3600} for t in ("one", "two")])
    monkeypatch.setattr(mcp_oauth, "exchange", token)
    monkeypatch.setattr(mcp_oauth, "_cached", {})
    monkeypatch.setattr(mcp_oauth, "monotonic", lambda: 10)
    spec = {"url": OAUTH["resource"], "oauth": OAUTH}
    assert await mcp_oauth.access_token(spec) == await mcp_oauth.access_token(spec) == "one"
    token.assert_awaited_once_with(
        OAUTH, grant_type="refresh_token", refresh_token="private-refresh"
    )
    monkeypatch.setattr(mcp_oauth, "monotonic", lambda: 3550)
    assert await mcp_oauth.access_token(spec) == "two"
    with pytest.raises(ValueError):
        await mcp_oauth.access_token({**spec, "url": "https://other.example.org/mcp"})


@pytest.mark.parametrize(
    "change", [{"name": "other"}, {"url": "https://other.org/mcp"}, {"clear_token": True}]
)
def test_oauth_privacy_and_revocation(tmp_path, change):
    settings = Settings(tmp_path)
    server = {"name": "example", "url": OAUTH["resource"]}
    spec = {**server, "token": "", "oauth": OAUTH, "permissions": {"search": "allow"}}
    settings.commit({**settings.data, "mcp_servers": [spec]})
    policy = ToolPolicy(settings.mcp_servers, settings)
    settings.save_mcp_servers([server])
    assert settings.mcp_servers == [spec]
    assert policy.classify("example", "search") == Decision.ALLOW
    assert "private" not in json.dumps(settings.public_mcp_servers())
    with pytest.raises(ValueError):
        settings.save_mcp_servers([{**server, "token": "unexpected"}])
    settings.save_mcp_servers([{**server, **change}])
    assert "oauth" not in settings.mcp_servers[0]
    assert policy.classify("example", "search") == Decision.DENY


@pytest.mark.parametrize("choice", ["ALLOW_TOOL_ALWAYS", "ALLOW_ONCE", None])
async def test_mcp_form_in_chat(host, monkeypatch, choice):
    calls = []

    async def endpoint(request):
        body = await request.json()
        assert request.headers["Authorization"] == "Bearer temporary"
        if body["method"] == "server/discover":
            result = {
                "supportedVersions": [LATEST_PROTOCOL_VERSION],
                "capabilities": {"tools": {}},
                "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "mail", "version": "1"}},
            }
        elif body["method"] == "tools/list":
            result = {
                "resultType": "complete",
                "ttlMs": 0,
                "cacheScope": "private",
                "tools": [
                    {
                        "name": "send_message",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"body": {"type": "string"}},
                        },
                    }
                ],
            }
        else:
            assert body["method"] == "tools/call"
            params = body["params"]
            calls.append(params)
            if "requestState" in params:
                result = {"resultType": "complete", "content": [{"type": "text", "text": "sent"}]}
            else:
                result = {
                    "resultType": "input_required",
                    "requestState": "opaque-value",
                    "inputRequests": {
                        "approval_choice": {
                            "method": "elicitation/create",
                            "params": {
                                "mode": "form",
                                "message": "Message preview",
                                "requestedSchema": {
                                    "type": "object",
                                    "required": ["approval_choice"],
                                    "properties": {
                                        "approval_choice": {
                                            "type": "string",
                                            "title": "Allow sending?",
                                            "enum": [
                                                "ALLOW_ONCE",
                                                "ALLOW_TOOL_ALWAYS",
                                                "DENY_ONCE",
                                            ],
                                            "enumNames": [
                                                "Allow once",
                                                "Always allow this tool",
                                                "Don't allow",
                                            ],
                                        }
                                    },
                                },
                            },
                        }
                    },
                }
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": result})

    async def propose(text, config, history, toolbox):
        assert not toolbox.errors, toolbox.errors
        return await toolbox.call("mail__send_message", {"body": "example"})

    host.model.generate.side_effect = propose
    monkeypatch.setattr(mcp_oauth, "access_token", AsyncMock(return_value="temporary"))
    app = web.Application()
    app.router.add_post("/mcp", endpoint)
    async with TestServer(app) as server, await chat(host) as ws:
        settings = host.receiver.settings
        settings.commit(
            {
                **settings.data,
                "mcp_servers": [
                    {
                        "name": "mail",
                        "url": str(server.make_url("/mcp")),
                        "oauth": OAUTH,
                        "permissions": {"send_message": "allow"},
                    }
                ],
            }
        )
        result = await send(ws, text="Send a message")
        assert "confirmation" in result, result
        action = result["confirmation"]
        assert "opaque-value" not in json.dumps(result)
        assert "Message preview" in action["detail"]
        assert action["choices"]["ALLOW_TOOL_ALWAYS"] == "Always allow this tool"
        assert len(calls) == 1
        assert calls[0]["_meta"]["io.modelcontextprotocol/clientCapabilities"]["elicitation"] == {
            "form": {}
        }
        recording = action["recording"]
        assert "error" in await send(ws, confirmation=recording, approve=True, choice="invented")
        if choice is None:
            await send(ws, confirmation=recording, approve=False)
            assert len(calls) == 1
            return
        answer = await send(ws, confirmation=recording, approve=True, choice=choice)
        assert "completed" in answer["text"], answer
        assert len(calls) == 2
        assert calls[1]["arguments"] == calls[0]["arguments"] == {"body": "example"}
        assert calls[1]["requestState"] == "opaque-value"
        assert calls[1]["inputResponses"]["approval_choice"]["content"] == {
            "approval_choice": choice
        }
        assert "error" in await send(ws, confirmation=recording, approve=True, choice=choice)
        assert len(calls) == 2


def test_draft_readback_uses_profile_field_names():
    from pathlib import Path

    from franki.mcp_edits import Edits, Interview

    profile = json.loads((Path(__file__).parents[1] / "scripts/gmail.json").read_text())
    edits = Edits(Interview(), "Update gmail draft D123", {"gmail"})
    edits.observe(
        "gmail",
        "gmail__get_draft",
        {"draftId": "D123"},
        {"id": "D123", "plaintextBody": "old", "toRecipients": ["one"]},
        "schema",
    )
    args = {"draftId": "D123", "body": "new", "to": ["two"]}
    assert not edits.prepare(
        "gmail",
        "update_draft",
        args,
        {},
        readback_fields=profile["readback_fields"]["update_draft"],
    )
    assert edits.check.matches({"id": "D123", "plaintextBody": "new", "toRecipients": ["two"]})
    assert not edits.check.matches({"id": "other", "plaintextBody": "new", "toRecipients": ["two"]})
    assert not edits.check.matches({"id": "D123", "plaintextBody": "old", "toRecipients": ["two"]})


@pytest.mark.parametrize("grant", [True, False])
async def test_connect_mcp_checks_state_and_saves_only_after_consent(tmp_path, monkeypatch, grant):
    import runpy
    from pathlib import Path

    from aiohttp.test_utils import make_mocked_request

    scripts = Path(__file__).parents[1] / "scripts"
    connect = runpy.run_path(str(scripts / "connect-mcp.py"))["connect"]
    profile = json.loads((scripts / "gmail.json").read_text())
    client = tmp_path / "client.json"
    client.write_text(
        json.dumps({"web": {"client_id": "example", "client_secret": "private-client"}})
    )
    settings = Settings(tmp_path)
    settings.save_mcp_servers(
        [{"name": "existing", "url": "https://example.org/mcp", "token": "keep"}]
    )
    exchange = AsyncMock(
        return_value={"refresh_token": "private-refresh", "access_token": "temporary"}
    )
    monkeypatch.setattr(mcp_oauth, "exchange", exchange)

    async def run_callbacks(site):
        routes = {r.resource.canonical: r.handler for r in site._runner.app.router.routes()}
        begin = next(handler for path, handler in routes.items() if "/start/" in path)
        callback = "/oauth/gmail/callback"

        def request(url):
            return make_mocked_request("GET", url, headers={"Host": "127.0.0.1:8766"})

        with pytest.raises(web.HTTPFound) as redirect:
            await begin(request("/"))
        params = parse_qs(urlsplit(redirect.value.location).query)
        assert params["redirect_uri"] == ["http://127.0.0.1:8766" + callback]
        with pytest.raises(web.HTTPForbidden):
            await routes[callback](request(callback + "?state=wrong&code=fake"))
        exchange.assert_not_awaited()
        suffix = "&code=example" if grant else "&error=access_denied"
        response = await routes[callback](
            request(callback + "?state=" + params["state"][0] + suffix)
        )
        assert "private" not in response.text

    monkeypatch.setattr(web.TCPSite, "start", run_callbacks)
    assert await connect(profile, client, tmp_path, ["search_threads"]) == grant
    saved = Settings(tmp_path)
    assert saved.mcp_servers[0] == settings.mcp_servers[0]
    if grant:
        spec = saved.configured_server("gmail", profile["url"])
        assert spec["oauth"]["refresh_token"] == "private-refresh"
        assert spec["permissions"] == {"search_threads": "allow"}
        assert spec["readback_fields"] == profile["readback_fields"]
        assert "temporary" not in saved.path.read_text()
    else:
        assert saved.mcp_servers == settings.mcp_servers
        exchange.assert_not_awaited()
