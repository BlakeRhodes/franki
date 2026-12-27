"""Stable public-web operations mapped to discovered MCP input schemas."""

import ipaddress
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

SEARCH = "web_search"
READ = "web_read"
OPERATIONS = {
    SEARCH: (
        "query",
        "Search the public web for facts and sources. Use a self-contained public query.",
    ),
    READ: ("url", "Read a public HTTP or HTTPS page from a search result or user-provided URL."),
}


def source_urls(content):
    """Only the user's current request and successful searches can supply reader URLs."""
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return {url.rstrip(".,;:!?)]}") for url in re.findall(r"""https?://[^\s<>"'\\]+""", text)}


def public_url(value):
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").rstrip(".").lower()
        if (
            parsed.scheme not in ("http", "https")
            or parsed.username is not None
            or not host
            or parsed.port == 0
            or "%" in host
            or "\\" in value
            or any(c.isspace() or not c.isprintable() for c in value)
        ):
            return False
        host = host.encode("idna").decode()
    except ValueError:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return (
            "." in host
            and not host.endswith((".local", ".localhost", ".internal"))
            and not host.rsplit(".", 1)[-1].isnumeric()
        )
    return address.is_global and not address.is_multicast


@dataclass(frozen=True)
class Binding:
    operation: str
    field: str
    count: str | None = None
    objective: bool = False
    characters: str | None = None

    def arguments(self, args, limit):
        key = OPERATIONS[self.operation][0]
        if not isinstance(args, dict) or set(args) != {key} or not isinstance(args[key], str):
            raise ValueError(f"Supply only a {key} string.")
        value = args[key].strip()
        if not value or len(value) > 2048:
            raise ValueError(f"Supply a {key} of 1 to 2048 characters.")
        if self.operation == READ and not public_url(value):
            raise ValueError("Supply a public HTTP or HTTPS URL without credentials.")
        mapped = {self.field: [value] if self.field == "urls" else value}
        if self.count:
            mapped[self.count] = limit
        if self.objective:
            mapped["objective"] = "Find reliable primary sources and exact facts for " + value
        if self.characters:
            mapped[self.characters] = 6000
        return mapped


def binding(operation, schema):
    """Only map supported flat signatures. Never guess extra required arguments."""
    props = schema.get("properties")
    required = schema.get("required", [])
    if (
        not isinstance(props, dict)
        or not isinstance(required, list)
        or not all(isinstance(k, str) for k in required)
    ):
        return None

    def field(names, types):
        for name in names:
            spec = props.get(name)
            if isinstance(spec, dict) and spec.get("type") in types:
                return name

    numeric = ("integer", "number")
    query = field(("query", "q", "search_query", "searchQuery"), ("string",))
    url = field(("url", "uri"), ("string",)) or field(("urls",), ("array",))
    if url == "urls":
        items = props[url].get("items", {})
        if not isinstance(items, dict) or items.get("type", "string") != "string":
            return None
    if operation == SEARCH and query and not url:
        count = field(
            ("numResults", "num_results", "limit", "count", "max_results", "maxResults", "k"),
            numeric,
        )
        objective = field(("objective",), ("string",))
        if set(required) <= {query, count, objective}:
            return Binding(SEARCH, query, count=count, objective=bool(objective))
    if operation == READ and url:
        chars = field(("maxCharacters", "max_characters", "max_length"), numeric)
        if set(required) <= {url, chars}:
            return Binding(READ, url, characters=chars)
    return None


def web_result(payload, operation, limit):
    """Bound the evidence sent back to the voice model, including after confirmation."""
    # Some MCP servers wrap their text or list inside a structured result.
    if isinstance(payload, dict) and isinstance(payload.get("result"), (str, list)):
        return {**payload, "result": web_result(payload["result"], operation, limit)}
    if operation == SEARCH:
        if isinstance(payload, list):
            payload = payload[:limit]
        elif isinstance(payload, dict) and isinstance(payload.get("results"), list):
            payload = {**payload, "results": payload["results"][:limit]}
    if isinstance(payload, str) and len(payload) > 12000:
        return payload[:12000] + "\n[Truncated]"
    return payload
