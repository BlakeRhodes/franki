"""Browser sign-in using a public OpenID Connect authorization code client."""

import base64
import hashlib
import json
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from franki.destinations import direct_client, validate_url


@dataclass(frozen=True)
class OIDCConfig:
    issuer: str
    client_id: str
    required_role: str
    label: str = "OpenID Connect"

    @classmethod
    def load(cls, directory: Path):
        path = directory / "auth.json"
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected a regular auth.json file.")
        try:
            data = json.loads(path.read_text())
            if data == {"method": "admin_key"}:
                return None
            if not isinstance(data, dict) or data.pop("method") != "oidc":
                raise ValueError
            if not all(isinstance(v, str) and v.strip() and v.isprintable() for v in data.values()):
                raise ValueError
            config = cls(**data)
            if validate_url(config.issuer, bearer=True).endswith("/"):
                raise ValueError
            return config
        except (KeyError, TypeError, ValueError):
            raise ValueError("Invalid auth.json. Check the authentication settings.") from None


@dataclass(frozen=True)
class Attempt:
    deadline: float
    state: str
    nonce: str
    verifier: str
    token_endpoint: str
    jwks_uri: str


def document(response):
    data = response.raise_for_status().json()
    if not isinstance(data, dict):
        raise TypeError
    return data


class OIDCLogin:
    def __init__(self, config: OIDCConfig, origin: str, clock):
        self.config = config
        self.origin = origin
        self.redirect = origin + "/auth/callback"
        self.clock = clock
        self.pending: dict[str, Attempt] = {}

    def unavailable(self, origin):
        if self.origin.startswith("https:") and urlsplit(self.config.issuer).hostname in {
            "127.0.0.1",
            "::1",
            "localhost",
        }:
            return "The sign-in provider is only available on the host. Sign in there."
        if origin != self.origin:
            return f"Open {self.origin}/ to sign in."
        return ""

    async def begin(self):
        config = self.config
        async with direct_client(timeout=10) as http:
            metadata = document(await http.get(config.issuer + "/.well-known/openid-configuration"))
        if metadata["issuer"] != config.issuer:
            raise ValueError
        # Constrain every destination, including the browser redirect, to the trusted origin.
        issuer = urlsplit(config.issuer)
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            endpoint = urlsplit(validate_url(metadata[name], bearer=True))
            if (endpoint.scheme, endpoint.netloc) != (issuer.scheme, issuer.netloc):
                raise ValueError

        now = self.clock()
        self.pending = {k: v for k, v in self.pending.items() if v.deadline > now}
        if len(self.pending) >= 16:
            self.pending.pop(next(iter(self.pending)))
        attempt = Attempt(
            now + 300,
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(48),
            metadata["token_endpoint"],
            metadata["jwks_uri"],
        )
        # The tab retains this independent secret across the redirect. It never enters a URL.
        binding = secrets.token_urlsafe(32)
        self.pending[binding] = attempt
        challenge = hashlib.sha256(attempt.verifier.encode("ascii")).digest()
        params = urlencode(
            {
                "client_id": config.client_id,
                "redirect_uri": self.redirect,
                "response_type": "code",
                "scope": "openid",
                "prompt": "login",
                "state": attempt.state,
                "nonce": attempt.nonce,
                "code_challenge": base64.urlsafe_b64encode(challenge).rstrip(b"="),
                "code_challenge_method": "S256",
            }
        )
        return {"url": metadata["authorization_endpoint"] + "?" + params, "binding": binding}

    async def authenticate(self, body):
        attempt = self.pending.pop(body.get("binding"), None)
        code = body.get("code")
        if (
            not attempt
            or attempt.deadline <= self.clock()
            or body.get("state") != attempt.state
            or body.get("iss", self.config.issuer) != self.config.issuer
            or not isinstance(code, str)
            or not code
            or len(code) > 4096
        ):
            return False
        async with direct_client(timeout=10) as http:
            tokens = document(
                await http.post(
                    attempt.token_endpoint,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "client_id": self.config.client_id,
                        "redirect_uri": self.redirect,
                        "code_verifier": attempt.verifier,
                    },
                )
            )
            keys = document(await http.get(attempt.jwks_uri))
        token = tokens["id_token"]
        kid = jwt.get_unverified_header(token)["kid"]
        key = jwt.PyJWKSet.from_dict(keys)[kid]
        if not kid or key.algorithm_name != "RS256" or key.public_key_use not in (None, "sig"):
            return False
        client = self.config.client_id
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=client,
            issuer=self.config.issuer,
            options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]},
        )
        roles = claims.get("roles")
        return (
            bool(claims["sub"])
            and claims["aud"] in (client, [client])
            and claims.get("azp", client) == client
            and claims["nonce"] == attempt.nonce
            and isinstance(roles, list)
            and self.config.required_role in roles
        )


# Provider responses and their exception details can contain credentials.
PROVIDER_ERRORS = (httpx.HTTPError, jwt.PyJWTError, KeyError, TypeError, ValueError, OverflowError)
