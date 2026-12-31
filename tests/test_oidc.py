import base64
import hashlib
import json
from time import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric import rsa

from franki import oidc
from franki.receiver import Receiver

ISSUER = "http://127.0.0.1:18080/keycloak/realms/franki"
CONFIG = {
    "method": "oidc",
    "issuer": ISSUER,
    "client_id": "franki",
    "required_role": "admin",
    "label": "Keycloak",
}
HOST = "127.0.0.1:18766"
ORIGIN = "http://" + HOST
REDIRECT = ORIGIN + "/auth/callback"


def test_config_is_explicit_and_fails_closed(tmp_path):
    path = tmp_path / "auth.json"
    assert oidc.OIDCConfig.load(tmp_path) is None
    path.write_text('{"method":"admin_key"}')
    assert oidc.OIDCConfig.load(tmp_path) is None
    for invalid in (
        "xxx",
        "null",
        "{}",
        '{"method":"none"}',
        '{"method":"oidc"}',
        json.dumps(CONFIG | {"issuer": "http://example.org"}),
        json.dumps(CONFIG | {"issuer": "https://example.org/?x=y"}),
        json.dumps(CONFIG | {"required_role": ""}),
        json.dumps(CONFIG | {"client_secret": "unexpected"}),
    ):
        path.write_text(invalid)
        with pytest.raises(ValueError, match="auth.json"):
            oidc.OIDCConfig.load(tmp_path)
    path.unlink()
    path.symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError):
        oidc.OIDCConfig.load(tmp_path)


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
async def provider(tmp_path, monkeypatch, signing_key):
    config = tmp_path / "auth.json"
    config.write_text(json.dumps(CONFIG))
    metadata = {
        "issuer": ISSUER,
        "authorization_endpoint": ISSUER + "/auth",
        "token_endpoint": ISSUER + "/token",
        "jwks_uri": ISSUER + "/keys",
    }
    claims = {
        "sub": "user",
        "iss": ISSUER,
        "aud": "franki",
        "roles": ["admin"],
        "iat": int(time()),
        "exp": int(time()) + 300,
    }
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    exchanges = []

    def reply(request):
        if str(request.url) == ISSUER + "/.well-known/openid-configuration":
            return httpx.Response(200, json=metadata)
        if str(request.url) == ISSUER + "/keys":
            return httpx.Response(200, json={"keys": [jwk | {"kid": "current", "use": "sig"}]})
        assert request.method == "POST" and str(request.url) == ISSUER + "/token"
        form = parse_qs(request.content.decode())
        assert form["client_id"] == ["franki"] and form["redirect_uri"] == [REDIRECT]
        assert form["code"] == ["test-code"] and form["grant_type"] == ["authorization_code"]
        digest = hashlib.sha256(form["code_verifier"][0].encode()).digest()
        exchanges.append(base64.urlsafe_b64encode(digest).decode().rstrip("="))
        token = jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "current"})
        return httpx.Response(200, json={"id_token": token, "access_token": "private"})

    monkeypatch.setattr(
        oidc,
        "direct_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(reply), **kw),
    )
    app = Receiver(tmp_path).setup_app(port=18766)
    async with TestClient(TestServer(app), headers={"Host": HOST, "Origin": ORIGIN}) as client:

        async def start():
            result = await (await client.post("/auth/start", json={})).json()
            url = urlsplit(result["url"])
            assert result["url"].startswith(ISSUER + "/auth?")
            assert result["binding"] not in result["url"]
            query = parse_qs(url.query)
            assert query["redirect_uri"] == [REDIRECT]
            assert query["code_challenge_method"] == ["S256"]
            assert query["scope"] == ["openid"] and query["response_type"] == ["code"]
            claims["nonce"] = query["nonce"][0]
            return {
                "binding": result["binding"],
                "state": query["state"][0],
                "code": "test-code",
                "iss": ISSUER,
            }, query["code_challenge"][0]

        yield client, start, metadata, claims, exchanges, jwk


async def test_oidc_session_and_logout(provider, tmp_path):
    client, start, _, _, exchanges, _ = provider
    assert not (tmp_path / "admin.key").exists()
    assert await (await client.get("/auth")).json() == {
        "method": "oidc",
        "label": "Keycloak",
        "unavailable": "",
    }
    assert (await client.get("/settings")).status == 401
    assert (
        await client.post("/auth/start", json={}, headers={"Origin": "https://other.test"})
    ).status == 403
    callback = await client.get("/auth/callback?code=private")
    assert callback.status == 200 and callback.headers["Referrer-Policy"] == "no-referrer"
    assert callback.headers["Cache-Control"] == "no-store"
    body, challenge = await start()
    response = await client.post("/login", json=body)
    session = await response.json()
    assert set(session) == {"session", "csrf", "expires_in"} and not response.cookies
    assert (await client.post("/login", json=body)).status == 401
    assert exchanges == [challenge]
    headers = {"X-franki-Session": session["session"]}
    assert (await client.get("/settings", headers=headers)).status == 200
    assert (await client.post("/chat-ticket", json={}, headers=headers)).status == 403
    headers["X-franki-CSRF"] = session["csrf"]
    for path in ("/chat-ticket", "/talk-ticket"):
        assert (await client.post(path, json={}, headers=headers)).status == 200
    assert (await client.post("/logout", json={}, headers=headers)).status == 200
    assert (await client.get("/settings", headers=headers)).status == 401


async def test_no_key_fallback_or_cross_tab_exchange(provider, tmp_path):
    client, start, metadata, _, exchanges, _ = provider
    (tmp_path / "admin.key").write_text("a" * 40)
    assert (await client.post("/login", json={"key": "a" * 40})).status == 401
    for change in ({"state": "wrong"}, {"binding": "wrong"}, {"iss": "https://other.test"}):
        body, _ = await start()
        assert (await client.post("/login", json=body | change)).status == 401
    assert exchanges == []
    metadata["token_endpoint"] = "https://other.test/token"
    assert (await client.post("/auth/start", json={})).status == 503
    metadata["token_endpoint"] = ISSUER + "/token"
    metadata["issuer"] = "https://other.test"
    assert (await client.post("/auth/start", json={})).status == 503


@pytest.mark.parametrize(
    "change",
    [
        {"roles": []},
        {"roles": "admin"},
        {"roles": ["reader"]},
        {"nonce": "wrong"},
        {"iss": "https://other.test"},
        {"aud": "other"},
        {"aud": ["franki", "other"]},
        {"azp": "other"},
        {"sub": ""},
        {"exp": 1},
        {"iat": None},
    ],
)
async def test_reject_invalid_claims(provider, change):
    client, start, _, claims, _, _ = provider
    body, _ = await start()
    claims.update(change)
    assert (await client.post("/login", json=body)).status == 401


async def test_reject_untrusted_signature(provider):
    client, start, _, _, _, jwk = provider
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk.update(jwt.algorithms.RSAAlgorithm.to_jwk(other.public_key(), as_dict=True))
    body, _ = await start()
    assert (await client.post("/login", json=body)).status == 401


async def test_phone_local_provider_and_expired_binding(provider, tmp_path):
    config = oidc.OIDCConfig.load(tmp_path)
    phone = oidc.OIDCLogin(config, "https://10.0.0.1", time)
    assert phone.unavailable(phone.origin)
    now = 0
    login = oidc.OIDCLogin(config, ORIGIN, lambda: now)
    start = await login.begin()
    now = 301
    state = parse_qs(urlsplit(start["url"]).query)["state"][0]
    assert not await login.authenticate(
        {"binding": start["binding"], "state": state, "code": "test-code"}
    )
    assert not login.pending
