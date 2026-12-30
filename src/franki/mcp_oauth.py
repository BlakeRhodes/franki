"""OAuth 2.0 authorization code and refresh grants for pre-registered MCP clients."""

import base64
import hashlib
import json
from time import monotonic
from urllib.parse import urlencode

from franki.destinations import direct_client, validate_url


def https(url):
    if not validate_url(url).startswith("https://"):
        raise ValueError("OAuth requires HTTPS.")
    return url


def authorization(profile, client_id, redirect, state, verifier):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return (
        https(profile["authorization_endpoint"])
        + "?"
        + urlencode(
            {
                **profile.get("authorization_params", {}),
                "client_id": client_id,
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": " ".join(profile["scopes"]),
                "state": state,
                "code_challenge_method": "S256",
                "code_challenge": challenge.rstrip(b"="),
            }
        )
    )


async def exchange(oauth, **grant):
    async with direct_client(timeout=10) as http:
        response = await http.post(
            https(oauth["token_endpoint"]),
            data={
                "client_id": oauth["client_id"],
                **({"client_secret": oauth["client_secret"]} if oauth.get("client_secret") else {}),
                **grant,
            },
        )
        response.raise_for_status()
        result = response.json()
        if "scope" in result and not set(oauth["scopes"]) <= set(result["scope"].split()):
            raise ValueError("The provider did not grant all requested scopes.")
        if not result.get("access_token") or result["token_type"].lower() != "bearer":
            raise ValueError("Expected an OAuth bearer token.")
        return result


# Connections are per turn. Only keep short-lived access tokens in memory.
_cached = {}


async def access_token(spec):
    oauth = spec["oauth"]
    if https(spec["url"]) != oauth["resource"] or spec.get("token") or spec.get("headers"):
        raise ValueError("OAuth credentials do not match the MCP server.")
    key = hashlib.sha256(json.dumps(oauth, sort_keys=True).encode()).digest()
    now = monotonic()
    if key in _cached and now < _cached[key][0]:
        return _cached[key][1]
    result = await exchange(oauth, grant_type="refresh_token", refresh_token=oauth["refresh_token"])
    token = result["access_token"]
    if len(_cached) >= 8:
        _cached.clear()
    _cached[key] = now + int(result.get("expires_in", 0)) - 90, token
    return token
