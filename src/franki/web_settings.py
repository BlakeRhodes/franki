"""Saved, explicit web resource grants. Only admins may supply service endpoints."""

import re
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from franki.destinations import validate_url

SEARCH = {"searxng", "http"}
RENDER = {"browserless", "renderer"}
SERVICES = SEARCH | RENDER | {"extractor"}
HOSTS = {
    "wikipedia": {"en.wikipedia.org"},
    "wikidata": {"www.wikidata.org"},
    "weather": {"api.weather.gov"},
    "crossref": {"api.crossref.org"},
    "openalex": {"api.openalex.org", "openalex.org"},
    "arxiv": {"export.arxiv.org", "arxiv.org"},
}


def page_url(value: str) -> httpx.URL:
    if (
        not value
        or len(value) > 2048
        or "\\" in value
        or any(not c.isprintable() or c.isspace() for c in value)
    ):
        raise ValueError("Invalid public URL.")
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("Invalid public URL.") from None
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.userinfo
        or url.port is not None
        or "%" in url.host
    ):
        raise ValueError("Use public HTTP(S) pages on standard ports without credentials.")
    return url.copy_with(fragment=None)


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_max_length=2048)


class Resource(StrictModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,59}$")
    kind: Literal[
        "wikipedia",
        "wikidata",
        "weather",
        "crossref",
        "openalex",
        "arxiv",
        "feed",
        "docs",
        "searxng",
        "http",
        "browserless",
        "renderer",
        "extractor",
    ]
    enabled: bool = False
    priority: int = Field(default=1, ge=1, le=99)
    topics: list[str] = Field(default_factory=list, max_length=24)
    domains: list[str] = Field(default_factory=list, max_length=24)
    url: str = ""
    page_only: bool = False
    engines: list[str] = Field(default_factory=list, max_length=24)
    language: str = Field(default="en", pattern=r"^[a-z]{2}(-[A-Za-z]{2})?$")
    zip_code: str = Field(default="", pattern=r"^([0-9]{5})?$")
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    token: str = Field(default="", repr=False, pattern=r"^[!-~]*$")
    clear_token: bool = Field(default=False, exclude=True)
    operator: str = ""
    hosting: str = ""
    upstream: str = ""
    financial: str = ""
    disclosure: str = ""
    notes: str = ""
    reviewed: str = ""

    @model_validator(mode="after")
    def validate_resource(self):
        if self.page_only and (self.kind != "docs" or self.domains):
            raise ValueError(
                "Single-page access requires a documentation URL without additional domains."
            )
        if self.kind in SERVICES:
            validate_url(self.url, bearer=bool(self.token))
        elif self.kind in ("feed", "docs"):
            page_url(self.url)
        elif self.url:
            raise ValueError("This source uses a fixed public endpoint.")
        if self.token and (self.kind not in SERVICES or self.clear_token):
            raise ValueError("Check the service credential.")
        if self.kind == "weather" and None in (self.latitude, self.longitude):
            raise ValueError("Enter latitude and longitude for the weather location.")
        if self.kind == "searxng" and (
            not self.engines
            or any(not re.fullmatch(r"[a-z0-9][a-z0-9 ._-]{0,63}", e) for e in self.engines)
        ):
            raise ValueError("Choose one or more reviewed SearXNG engine names.")
        if any(not re.fullmatch(r"[a-z0-9.-]+", d) for d in self.domains):
            raise ValueError("Enter exact lower-case domain names.")
        if any(not t.strip() or len(t) > 80 for t in self.topics):
            raise ValueError("Use short, nonempty topic names.")
        return self

    def hosts(self):
        hosts = HOSTS.get(self.kind, set()) | set(self.domains)
        if self.kind in ("feed", "docs") and not self.page_only:
            hosts.add(page_url(self.url).host)
        return hosts


class WebSettings(StrictModel):
    enabled: bool = False
    share: bool = False
    report_method: Literal["managed", "deepagents", "hybrid"] = "managed"
    mode: Literal["first", "direct", "general"] = "first"
    provider: str = ""
    limit: int = Field(default=5, ge=1, le=10)
    search_timeout: int = Field(default=5, ge=1, le=30)
    read_timeout: int = Field(default=10, ge=1, le=30)
    browser_timeout: int = Field(default=15, ge=1, le=60)
    resources: list[Resource] = Field(default_factory=list, max_length=48)

    @model_validator(mode="after")
    def check(self):
        if len({r.name.casefold() for r in self.resources}) != len(self.resources):
            raise ValueError("Give each resource a unique name.")
        if self.provider and not any(
            r.enabled and r.kind in SEARCH and r.name == self.provider for r in self.resources
        ):
            raise ValueError("Select an enabled general search provider or clear the selection.")
        for kinds in (RENDER, {"extractor"}):
            if sum(r.enabled and r.kind in kinds for r in self.resources) > 1:
                raise ValueError("Enable only one renderer and one extractor at a time.")
        return self

    def tools(self):
        if not self.enabled or not self.share:
            return set()
        result = {
            "sources",
            "read",
            "search",
            "list_papers",
            "read_paper",
            "download_paper",
            "search_papers",
        }
        if self.mode != "general" and any(
            r.enabled and r.kind in {"openalex", "arxiv", "crossref"} for r in self.resources
        ):
            result.update({"scope", "coverage", "research", "analyze"})
        if any(
            r.enabled and r.kind in RENDER and (self.mode != "direct" or r.kind != "browserless")
            for r in self.resources
        ):
            result.add("browse")
        return result

    def public(self):
        body = self.model_dump()
        for item in body["resources"]:
            item["token_set"] = bool(item.pop("token"))
        return body

    def updated(self, data):
        try:
            new = WebSettings.model_validate(data)
        except ValidationError as exc:
            issue = exc.errors(include_input=False)[0]
            raise ValueError(" ".join(map(str, issue["loc"])) + " " + issue["msg"]) from None
        for r in new.resources:
            if not r.clear_token and not r.token:
                r.token = next(
                    (
                        old.token
                        for old in self.resources
                        if (old.name, old.kind, old.url) == (r.name, r.kind, r.url)
                    ),
                    "",
                )
        return new
