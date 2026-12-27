"""Bounded, stateless retrieval. Only saved service endpoints may be non-public."""

import asyncio
import ipaddress
import json
import socket
from dataclasses import dataclass

import httpx

from franki.destinations import direct_client
from franki.web_settings import page_url

MAX_BYTES = 2 * 1024 * 1024
PDF_LIMIT = 25 * 1024 * 1024
FORMATS = {
    "pdf": {"application/pdf"},
    "page": {"text/html", "application/xhtml+xml", "text/plain", "text/markdown"},
    "feed": {"application/rss+xml", "application/atom+xml", "application/xml", "text/xml"},
    "json": {
        "application/geo+json",
        "application/json",
        "application/vnd.crossref-api-message+json",
    },
}


class Unavailable(Exception):
    """A safe error to return to the model without URLs, credentials or server text."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


async def resolve(url):
    rows = await asyncio.get_running_loop().getaddrinfo(
        url.raw_host.decode(),
        url.port or (443 if url.scheme == "https" else 80),
        type=socket.SOCK_STREAM,
        flags=socket.AI_NUMERICSERV,
    )
    addresses = [ipaddress.ip_address(row[4][0]) for row in rows]
    for addr in addresses:
        if (
            not addr.is_global
            or addr.is_multicast
            or addr.is_reserved
            or addr == ipaddress.ip_address("168.63.129.16")  # Azure host services
            or (addr.version == 6 and (addr.ipv4_mapped or addr.sixtofour or addr.teredo))
        ):
            raise Unavailable("Blocked non-public destination.")
    if not addresses:
        raise Unavailable("No public address.")
    return str(next((a for a in addresses if a.version == 4), addresses[0]))


@dataclass
class Document:
    url: str
    text: str | bytes
    mime: str

    def data(self):
        data = json.loads(self.text)
        if not isinstance(data, dict):
            raise Unavailable("Expected a JSON object.")
        return data


class Network:
    def __init__(self, current=lambda: True):
        self.current = current

    async def public(self, url, *, hosts=None, params=None, fmt="page", timeout=10, exact=False):
        async with asyncio.timeout(timeout):
            target = page_url(url)
            if params:
                target = target.copy_merge_params(params)
            for _ in range(5):
                if fmt == "pdf" and target.scheme != "https":
                    raise Unavailable("PDF downloads require HTTPS.")
                if not exact and hosts is not None and target.host not in hosts:
                    raise Unavailable("Destination outside approved domains.")
                # Connect to the validated IP, keeping the original HTTP host and TLS name.
                ip = await resolve(target)
                host = target.raw_host.decode()
                response = await self._request(
                    target.copy_with(host=ip),
                    fmt,
                    headers={"Host": target.netloc.decode()},
                    extensions={"sni_hostname": host},
                )
                if isinstance(response, Document):
                    response.url = str(target)
                    return response
                if exact:
                    raise Unavailable("Single-page sources must use the final URL.")
                target = page_url(str(target.join(response)))
            raise Unavailable("Too many redirects.")

    async def service(self, resource, body, timeout, fmt="json"):
        headers = {"Authorization": "Bearer " + resource.token} if resource.token else {}
        payload = {"data": body} if resource.kind == "searxng" else {"json": body}
        async with asyncio.timeout(timeout):
            result = await self._request(
                httpx.URL(resource.url), fmt, method="POST", headers=headers, **payload
            )
            if not isinstance(result, Document):
                raise Unavailable("Service redirects are disabled.")
            return result

    async def _request(self, target, fmt, *, headers, method="GET", **options):
        if not self.current():
            raise Unavailable("Web settings changed or request ended.")
        headers.update(
            {
                "Accept-Encoding": "identity",
                "User-Agent": "Franki/0.1 (personal research assistant)",
            }
        )
        async with (
            direct_client(timeout=None) as client,
            client.stream(method, target, headers=headers, **options) as response,
        ):
            if response.is_redirect and response.headers.get("location"):
                return response.headers["location"]
            if not response.is_success:
                raise Unavailable(
                    f"Source returned HTTP {response.status_code}.", response.status_code
                )
            mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if (
                mime not in FORMATS[fmt]
                or response.headers.get("content-encoding", "identity").lower() != "identity"
            ):
                raise Unavailable("Unsupported content type or encoding.")
            limit = PDF_LIMIT if fmt == "pdf" else MAX_BYTES
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if not self.current():
                    raise Unavailable("Request ended.")
                if fmt == "pdf" and len(content) + len(chunk) > limit:
                    raise Unavailable("Paper exceeds 25 MiB.")
                if len(content) + len(chunk) > limit:
                    raise Unavailable("Response exceeds 2 MiB.")
                content.extend(chunk)
            if fmt == "pdf":
                if not content.startswith(b"%PDF-"):
                    raise Unavailable("Invalid PDF signature.")
                return Document(str(target), bytes(content), mime)
            return Document(str(target), content.decode("utf-8", "replace"), mime)
