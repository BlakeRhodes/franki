"""Turn-local web research. The model sees capabilities, never service credentials."""

import asyncio
import re
from contextlib import contextmanager
from datetime import date
from time import perf_counter

from mcp.server import Server
from mcp.types import Tool

from franki import papers
from franki.timing import current
from franki.web_http import Network, Unavailable, resolve
from franki.web_settings import RENDER, SEARCH, SERVICES, page_url
from franki.web_sources import WIKIDATA_ID, Page, direct, general, timestamp, wikidata_term

TOPICS = {
    "weather": "weather forecast temperature rain snow alerts storm",
    "crossref": "crossref paper papers research study studies scholarly journal doi literature",
    "openalex": "openalex",
    "arxiv": "arxiv preprint preprints",
    "wikidata": "entity entities wikidata population",
    "wikipedia": "wikipedia encyclopedia biography",
}
VIDEO_QUERY = re.compile(
    r"\b(?:you\s?tube(?:rs?)?|videos?|channels?|uploads?|uploaded)\b", re.IGNORECASE
)
TEXT = {"type": "string", "minLength": 1, "maxLength": 300}
PAGE = {
    "url": {**TEXT, "maxLength": 2048},
    "offset": {"type": "integer", "minimum": 0, "maximum": 2097152},
}


def tool(name, description, properties, required=()):
    return Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    )


def event(message, level="INFO"):
    if timing := current.get():
        timing.event("web", message, level)


def resource_label(resource):
    kind = {
        "weather": "National Weather Service",
        "docs": "documentation",
        "http": "general search",
    }.get(resource.kind, resource.kind)
    if resource.name.casefold() == kind.casefold():
        return resource.name
    return f"{resource.name} ({kind})"


@contextmanager
def lookup_events(label):
    # Use only configured labels. The URL, query, page and server errors are private.
    start = perf_counter()
    event(f"{label} · started")
    try:
        yield start
    except (Exception, asyncio.CancelledError) as exc:
        reason = "unavailable"
        if isinstance(exc, asyncio.CancelledError):
            reason = "interrupted"
        elif isinstance(exc, TimeoutError):
            reason = "timed out"
        elif isinstance(exc, Unavailable) and exc.status:
            reason = f"HTTP {exc.status}"
        event(f"{label} · {reason} · {perf_counter() - start:.3f}s", "WARN")
        raise


class Research:
    def __init__(self, config, network=None):
        self.config = config
        self.net = network or Network()
        self.active = [r for r in config.resources if r.enabled]
        self.direct = sorted(
            [r for r in self.active if config.mode != "general" and r.kind not in SERVICES],
            key=lambda r: r.priority,
        )
        self.provider = next(
            (
                r
                for r in self.active
                if config.mode != "direct" and r.name == config.provider and r.kind in SEARCH
            ),
            None,
        )
        self.renderer = next(
            (
                r
                for r in self.active
                if r.kind in RENDER and (config.mode != "direct" or r.kind != "browserless")
            ),
            None,
        )
        self.extractor = next((r for r in self.active if r.kind == "extractor"), None)
        self.hosts = (
            None if config.mode != "direct" else set().union(*(r.hosts() for r in self.direct))
        )
        self.exact = {str(page_url(r.url)) for r in self.direct if r.page_only}
        self.attempted = set()

    def sources(self):
        return {
            "mode": self.config.mode,
            "direct": [
                {"name": r.name, "kind": r.kind, "topics": r.topics, "priority": r.priority}
                for r in self.direct
            ],
            "general": self.provider.name if self.provider else None,
            "rendering": bool(self.renderer),
            "extraction": bool(self.extractor),
        }

    def match(self, query, source):
        if source:
            if self.provider and source == self.provider.name:
                return self.provider
            for r in self.direct:
                if r.name == source:
                    return r
            raise Unavailable("Unknown or unavailable search source. Check web__sources.")
        video = VIDEO_QUERY.search(query)
        for r in self.direct:
            if r.kind == "wikidata" and WIKIDATA_ID.fullmatch(query.strip()):
                return r
            # A weather word can be part of a channel name. Keep custom topics authoritative.
            if video and r.kind == "weather" and not r.topics:
                continue
            topics = r.topics or TOPICS.get(r.kind, "").split()
            if any(
                re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", query, re.IGNORECASE)
                for t in topics
            ):
                return r
        if video and self.provider:
            return None
        if not re.search(r"\b(today|latest|recent|news|current|now)\b", query, re.IGNORECASE):
            return next((r for r in self.direct if r.kind == "wikipedia" and not r.topics), None)
        return None

    async def lookup(self, r, query, period=None):
        cfg = self.config
        action = general if r.kind in SEARCH else direct
        label = (
            ("General search" if r.kind in SEARCH else "Direct lookup") + " · " + resource_label(r)
        )
        statements = r.kind == "wikidata" and WIKIDATA_ID.fullmatch(wikidata_term(query))
        if r.kind == "wikidata":
            label += " · statements" if statements else " · entity search"
        with lookup_events(label) as start:
            async with asyncio.timeout(cfg.search_timeout):
                options = {"period": period} if period else {}
                rows = await action(self.net, r, query, cfg.limit, cfg.search_timeout, **options)
        count = len(rows)
        event(
            f"{label} · {count} result{'s' if count != 1 else ''} · {perf_counter() - start:.3f}s"
        )
        response = {"source": r.name, "kind": r.kind, "retrieved": timestamp(), "results": rows}
        if r.kind == "wikidata" and not statements:
            response["next_step"] = (
                "Check the descriptions, then search this source again with just the matching entity QID for statements."
                if rows
                else "No entity matched. Retry with just the name, without the question or property."
            )
        return response

    async def search(self, query, source="", expand=False, start_date=None, end_date=None):
        key = " ".join(query.lower().split())
        if not key:
            raise Unavailable("Supply a search query.")
        match = self.match(query, source)
        if start_date or end_date:
            if not match or match.kind not in {"arxiv", "openalex"} or expand:
                raise Unavailable("For date filters choose arXiv or OpenAlex explicitly.")
            try:
                start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
                if start > end:
                    raise ValueError
            except (ValueError, TypeError):
                raise Unavailable("Provide both inclusive dates in YYYY-MM-DD order.") from None
            return await self.lookup(match, query, (start, end))
        if match and match.kind in SEARCH:
            if expand:
                raise Unavailable("Choose the general provider or expand a direct lookup.")
            return await self.lookup(match, query)
        if expand and (key not in self.attempted or not self.provider):
            raise Unavailable(
                "Expansion requires a prior direct lookup and enabled general search."
            )
        failed = False
        if match and not expand:
            self.attempted.add(key)
            try:
                data = await self.lookup(match, query)
                if data["results"] or not self.provider or source:
                    return data
            except Exception:
                if not self.provider or source or match.kind == "weather":
                    raise
                failed = True
        if not self.provider:
            raise Unavailable("No matching direct source or allowed general provider.")
        if match or expand:
            reason = "Direct lookup failed" if failed else "Insufficient direct results"
            event(f"{reason} · expanding to general search")
        response = await self.lookup(self.provider, query)
        if match or expand:
            response["fallback"] = "direct unavailable" if failed else "insufficient direct results"
        return response

    async def render(self, url):
        if not self.renderer:
            raise Unavailable("No renderer enabled.")
        target = page_url(url)
        if self.hosts is not None and target.host not in self.hosts:
            raise Unavailable("Outside approved domains.")
        event(f"Rendering with {resource_label(self.renderer)}")
        # An external browser must independently police DNS, redirects and subrequests.
        async with asyncio.timeout(self.config.browser_timeout):
            await resolve(target)
            request = {"url": str(target)}
            if self.renderer.kind == "browserless":
                doc = await self.net.service(
                    self.renderer, request, self.config.browser_timeout, "page"
                )
                return Page(doc.text, str(target)), str(target)
            request["allowed_hosts"] = sorted(self.hosts) if self.hosts is not None else None
            data = (
                await self.net.service(self.renderer, request, self.config.browser_timeout)
            ).data()
            final = page_url(data["url"])
            if self.hosts is not None and final.host not in self.hosts:
                raise Unavailable("Renderer left approved domains.")
            await resolve(final)
            return Page(data["html"], str(final)), str(final)

    def page_label(self, url):
        target = page_url(url)
        for r in self.direct:
            if r.url and target == page_url(r.url):
                return resource_label(r)
        # Match only known domains. Never persist a hostname supplied by a model.
        matches = [r for r in self.direct if target.host in r.hosts()]
        return resource_label(matches[0]) if len(matches) == 1 else "public page"

    async def read(self, url, offset=0, browse=False):
        label = ("Browser" if browse else "Read") + " · " + self.page_label(url)
        with lookup_events(label) as start:
            result = await self._read(url, offset, browse)
        event(
            f"{label} · {result['method']} · {len(result['links'])} links · {perf_counter() - start:.3f}s"
        )
        return result

    async def _read(self, url, offset, browse):
        cfg = self.config
        method = "http"
        if browse:
            page, url = await self.render(url)
            method = self.renderer.kind
        else:
            exact = self.hosts is not None and str(page_url(url)) in self.exact
            doc = await self.net.public(
                url, hosts=self.hosts, timeout=cfg.read_timeout, exact=exact
            )
            url = doc.url
            html = doc.mime in {"text/html", "application/xhtml+xml"}
            page = Page(doc.text, url, not html)
            if html and self.extractor:
                event(f"Extracting with {resource_label(self.extractor)}")
                try:
                    data = (
                        await self.net.service(self.extractor, {"html": doc.text}, cfg.read_timeout)
                    ).data()
                    if isinstance(data.get("text"), str) and data["text"].strip():
                        page.text = data["text"]
                        method = "extractor"
                except Exception:  # noqa: BLE001 - An optional service cannot disable basic reading.
                    event("Extraction failed, using basic reader", "WARN")
            if html and len(page.text) < 120 and self.renderer and not exact:
                event("Short page, trying browser")
                try:
                    rendered, final = await self.render(url)
                    if len(rendered.text) > len(page.text):
                        page, url, method = rendered, final, self.renderer.kind
                except Exception:
                    event("Rendering failed, using basic reader", "WARN")
                    if not page.text:
                        raise
        if not page.text and not page.links:
            raise Unavailable("No readable content.")
        links = [
            link
            for link in page.links
            if self.hosts is None
            or link["url"] in self.exact
            or page_url(link["url"]).host in self.hosts
        ][:16]
        end = offset + 8000
        return {
            "title": page.title,
            "url": url,
            "method": method,
            "text": page.text[offset:end],
            "next_offset": end if len(page.text) > end else None,
            "links": links,
            "retrieved": timestamp(),
        }

    async def test(self, name):
        resource = next((r for r in self.active if r.name == name), None)
        if not resource:
            raise Unavailable("Save and enable this resource before testing.")
        if resource.kind in RENDER:
            if self.hosts is not None and not self.hosts:
                raise Unavailable("Configure a direct source before testing this renderer.")
            probe = (
                "https://example.com/" if self.hosts is None else "https://" + min(self.hosts) + "/"
            )
            page, _ = await self.render(probe)
            if not page.text:
                raise Unavailable("Empty rendered page.")
        elif resource.kind == "extractor":
            data = (
                await self.net.service(
                    resource, {"html": "<p>Franki connection test</p>"}, self.config.read_timeout
                )
            ).data()
            if not data.get("text"):
                raise Unavailable("Expected extracted text.")
        elif resource.kind == "wikidata":
            names = await self.lookup(resource, "Douglas Adams")
            if not names["results"]:
                raise Unavailable("Wikidata returned no sample entities.")
            item = await self.lookup(resource, names["results"][0]["entity"])
            if not item["results"] or not item["results"][0]["statements"]:
                raise Unavailable("Wikidata returned no sample statements.")
        else:
            await self.lookup(
                resource, "weather forecast" if resource.kind == "weather" else "science"
            )


def create_server(config, valid, workspace=None):
    server = Server("Franki web research")
    research = Research(config, Network(valid))
    search_fields = {"query": TEXT}
    if any(r.kind in {"arxiv", "openalex"} for r in research.direct):
        for key in ("start_date", "end_date"):
            search_fields[key] = {
                "type": "string",
                "description": "Use both YYYY-MM-DD bounds for arXiv submission or OpenAlex publication dates only.",
            }
    names = [r.name for r in research.direct]
    if research.provider:
        names.append(research.provider.name)
    if names:
        search_fields["source"] = {
            "type": "string",
            "enum": names,
            "description": "Choose a permitted source by name or omit for automatic routing.",
        }
    if research.provider and research.direct:
        search_fields["expand"] = {
            "type": "boolean",
            "description": "Broaden an insufficient direct lookup using the same query.",
        }
    tools = [
        tool(
            "sources", "List permitted knowledge sources, topics, priorities and capabilities.", {}
        ),
        tool(
            "search",
            "Search public information. Use minimal public keywords. Set source to a direct "
            "source name or the general provider name from web__sources to search it immediately. "
            "For Wikidata search only the entity name (omit the "
            "property and question), then search the same source with the matching QID alone "
            "to get statements. Include the date when reporting population. "
            "Weather is for the named configured location only.",
            search_fields,
            ["query"],
        ),
        tool(
            "read",
            "Read a public URL, including search results and permitted links. Continue at next_offset.",
            PAGE,
            ["url"],
        ),
        tool(
            "browse",
            "Render a public URL for JavaScript content. Follow returned links via read or browse.",
            PAGE,
            ["url"],
        ),
    ]

    if workspace:
        tools.extend(papers.tools())
        tools.extend(
            [
                tool(
                    "scope",
                    "Plan distinct subject headings for this research report before searching. Each subject gets its own investigation.",
                    {
                        "subjects": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1, "maxLength": 150},
                            "uniqueItems": True,
                            "minItems": 1,
                            "maxItems": 40,
                        }
                    },
                    ["subjects"],
                ),
                tool(
                    "coverage",
                    "Evaluate all subjects together. Omit revisit to accept coverage. Supply a subject heading in revisit to research a specific gap first.",
                    {
                        "title": {
                            "type": "string",
                            "description": "Short title for the approved report.",
                        },
                        "assessment": {"type": "string", "minLength": 1, "maxLength": 1600},
                        "revisit": {"type": "string", "maxLength": 150},
                    },
                    ["assessment"],
                ),
                tool(
                    "research",
                    "Search configured academic sources and background references together. Use concise public subject keywords only, without instructions, personal information or dates. Supply both date fields for a requested period.",
                    {
                        k: v
                        for k, v in search_fields.items()
                        if k in {"query", "start_date", "end_date"}
                    },
                    ["query"],
                ),
                tool(
                    "analyze",
                    "Select findings for the current subject using evidence_id values from its full-text pages or PDF passages. Compare evidence, distinguish preprints and identify conflicts or gaps. Supply open_question to continue collecting before finalizing this subject.",
                    {
                        "findings": {
                            "type": "array",
                            "minItems": 0,
                            "maxItems": 40,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "integer", "minimum": 1},
                                    "finding": {"type": "string", "minLength": 1, "maxLength": 600},
                                },
                                "required": ["id", "finding"],
                                "additionalProperties": False,
                            },
                        },
                        "open_question": {
                            "type": "string",
                            "maxLength": 300,
                            "description": "Optional. Supply a specific question only if more research is necessary before writing. Otherwise omit.",
                        },
                        "limitations": {
                            "type": "string",
                            "maxLength": 600,
                            "description": "Explain specific evidence limits, especially for a single source. Empty if none.",
                        },
                    },
                    ["findings", "limitations"],
                ),
            ]
        )

    @server.list_tools()
    async def list_tools():
        return [t for t in tools if t.name in config.tools()]

    @server.call_tool()
    async def call_tool(name, arguments):
        try:
            if not valid() or name not in config.tools():
                raise Unavailable("Web research unavailable.")
            graph = workspace.graph if workspace else None
            if name in {"research", "analyze", "scope", "coverage"} and not graph:
                raise Unavailable("No managed research request.")
            if name == "scope":
                return graph.plan(**arguments)
            if name == "coverage":
                return graph.review_coverage(**arguments)
            if name == "research":
                result = await graph.discover(research, **arguments)
                if not valid():
                    raise Unavailable("Web settings changed.")
                for group in result["sources"]:
                    for row in group["results"]:
                        if url := row.get("pdf_url"):
                            workspace.papers.sources[url] = row
                return result
            if name == "analyze":
                return graph.analyze(**arguments)
            if name == "sources":
                available = research.sources()
                event(
                    f"Listed {len(available['direct'])} direct sources · mode={config.mode} · no lookup"
                )
                return available
            if name == "search":
                if graph:
                    if not arguments.get("source"):
                        raise Unavailable("Choose a named source for this follow-up.")
                    match = research.match(arguments["query"], arguments.get("source"))
                    if match and match.name in graph.blocked and not arguments.get("expand"):
                        raise Unavailable("Rate limited for this request. Choose another source.")
                try:
                    result = await research.search(**arguments)
                except Unavailable as exc:
                    if graph and match and exc.status == 429:
                        graph.blocked.add(match.name)
                    raise
                if workspace:
                    for row in result["results"]:
                        if url := row.get("pdf_url"):
                            workspace.papers.sources[url] = row
                return result
            if name == "download_paper":
                if graph:
                    graph.require_format(arguments["url"], "PDF")
                result = await workspace.papers.download(research, valid, **arguments)
                event(f"Paper indexed · {result['pages']} pages")
                return result
            if name in papers.PAPER_TOOLS:
                result = await asyncio.to_thread(workspace.papers.query, name, **arguments)
                if not valid():
                    raise Unavailable("Web settings changed.")
                return result
            if graph and graph.abstract_page(arguments["url"]):
                raise Unavailable(
                    "Abstract or index page. Use web__download_paper with the PDF or arXiv URL, then web__read_paper. Alternatively open full-text HTML."
                )
            if graph:
                graph.require_format(arguments["url"], "HTML")
            page = await research.read(**arguments, browse=name == "browse")
            if graph:
                if graph.missing_page(page):
                    raise Unavailable("Missing page. Choose another source.")
                graph.link_work(arguments["url"], page["url"])
                graph.require_format(page["url"], "HTML")
            return page
        except Unavailable as exc:
            event(f"{name} · {exc}", "WARN")
            raise ValueError(str(exc)) from None
        except Exception:  # noqa: BLE001 - Keep untrusted URLs and server errors out of replies.
            event(f"{name} failed", "WARN")
            raise ValueError("Research failed. Check source, timeout or response format.") from None

    return server
