"""Validate service destinations at configuration time and again before connecting."""

import ipaddress
import re
from urllib.parse import urlsplit

import httpx
import httpx2

# The transport owns routing, framing, encoding and MCP session negotiation.
_RESERVED_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "expect",
        "host",
        "keep-alive",
        "last-event-id",
        "mcp-method",
        "mcp-name",
        "mcp-protocol-version",
        "mcp-session-id",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def mcp_headers(headers, token, *, previous=None):
    """Validate custom headers and reuse blank values only for the same saved header."""
    if not isinstance(headers, dict):
        raise TypeError("Provide custom HTTP headers as name and value pairs.")
    saved = {key.lower(): value for key, value in (previous or {}).items()}
    result = {}
    seen = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+", name):
            raise ValueError("Enter a valid HTTP header name without spaces or a colon.")
        key = name.lower()
        if key in _RESERVED_HEADERS or key.startswith("mcp-param-"):
            raise ValueError("franki manages this HTTP header. Choose a different name.")
        if key == "authorization" and token:
            raise ValueError("Choose either a bearer token or a custom Authorization header.")
        if key in seen:
            raise ValueError("Each HTTP header name must be unique, ignoring case.")
        seen.add(key)
        if value == "":
            value = saved.get(key)
        if not value:
            raise ValueError("Enter a value for each new or renamed header, or remove it.")
        if (
            not isinstance(value, str)
            or not value.isascii()
            or not value.isprintable()
            or value.strip() != value
        ):
            raise ValueError(
                "Use printable ASCII header values without leading or trailing spaces."
            )
        result[name] = value
    return result


def validate_url(url, *, bearer=False):
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 500
        or not url.isascii()
        or any(c.isspace() or not c.isprintable() or c in "\\?#@" for c in url)
    ):
        raise ValueError(
            "Enter a plain HTTP or HTTPS service URL without credentials or query parameters."
        )
    parsed = urlsplit(url)
    host = parsed.hostname
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.port == 0
        or parsed.netloc.endswith(":")
        or "%" in parsed.netloc
    ):
        raise ValueError("Invalid service address or port.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split(".")
        ) or re.fullmatch(r"[0-9.]+", host):
            raise ValueError("Invalid service hostname.") from None
        local = host == "localhost"
    else:
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        if address.is_unspecified or address.is_link_local or address.is_multicast:
            raise ValueError("Unsupported service address.")
        local = address.is_loopback
    if bearer and parsed.scheme != "https" and not local:
        raise ValueError("Remote servers with bearer tokens or custom headers require HTTPS.")
    return url


def direct_client(**options):
    return httpx.AsyncClient(**options, follow_redirects=False, trust_env=False)


class LimitedStream(httpx2.AsyncByteStream):
    """Stop an MCP HTTP or SSE response before the SDK buffers an unbounded message."""

    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        remaining = 1024 * 1024
        async for chunk in self.stream:
            remaining -= len(chunk)
            if remaining < 0:
                raise httpx2.StreamError("MCP response exceeds 1 MiB.")
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


async def bound_response(response):
    # The SDK follows same-origin redirects independently of follow_redirects.
    if response.is_redirect:
        await response.aclose()
        raise httpx2.StreamError("MCP redirects are unsupported.")
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        await response.aclose()
        raise httpx2.StreamError("Compressed MCP responses are unsupported.")
    response.stream = LimitedStream(response.stream)


def mcp_client(**options):
    headers = {**(options.pop("headers", None) or {}), "Accept-Encoding": "identity"}
    return httpx2.AsyncClient(
        headers=headers,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx2.Timeout(10, read=30),
        event_hooks={"response": [bound_response]},
        **options,
    )
