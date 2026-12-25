"""Validate service destinations at configuration time and again before connecting."""

import ipaddress
import re
from urllib.parse import urlsplit

import httpx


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
        raise ValueError("Remote MCP servers with bearer tokens require HTTPS.")
    return url


def direct_client(**options):
    return httpx.AsyncClient(**options, follow_redirects=False, trust_env=False)


class LimitedStream(httpx.AsyncByteStream):
    """Stop an MCP HTTP or SSE response before the SDK buffers an unbounded message."""

    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        remaining = 1024 * 1024
        async for chunk in self.stream:
            remaining -= len(chunk)
            if remaining < 0:
                raise httpx.StreamError("MCP response exceeds 1 MiB.")
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


async def bound_response(response):
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        await response.aclose()
        raise httpx.StreamError("Compressed MCP responses are unsupported.")
    response.stream = LimitedStream(response.stream)


def mcp_client(**options):
    headers = {**(options.pop("headers", None) or {}), "Accept-Encoding": "identity"}
    return direct_client(headers=headers, event_hooks={"response": [bound_response]}, **options)
