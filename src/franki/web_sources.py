"""Adapters for public knowledge, configured feeds, documentation and general search."""

import asyncio
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from time import monotonic
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from defusedxml import ElementTree

from franki.web_http import Unavailable
from franki.web_settings import page_url


async def weather_location(network, zip_code):
    """Resolve a ZIP once at the administrator's request, using only the NWS."""
    if not isinstance(zip_code, str) or not re.fullmatch("[0-9]{5}", zip_code):
        raise Unavailable("Enter a five-digit US ZIP code.")
    page = await network.public(
        "https://forecast.weather.gov/zipcity.php",
        params={"inputstring": zip_code},
        hosts={"forecast.weather.gov"},
    )
    fields = parse_qs(urlsplit(page.url).query)
    try:
        lat, lon = float(fields["lat"][0]), float(fields["lon"][0])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError
    except (KeyError, ValueError):
        raise Unavailable(
            "No NWS location found. Check the ZIP code or enter coordinates."
        ) from None
    return {
        "latitude": lat,
        "longitude": lon,
        "location": ", ".join(fields[k][0][:80] for k in ("CityName", "state") if k in fields),
    }


def clean(text):
    return " ".join(text.split())


class Page(HTMLParser):
    """Extract readable text and ordinary navigation targets, never executable content."""

    hidden = frozenset(
        {
            "script",
            "style",
            "template",
            "noscript",
            "svg",
            "iframe",
            "nav",
            "footer",
            "del",
            "s",
            "strike",
        }
    )

    def __init__(self, text, base="", plain=False):
        super().__init__()
        self.base = base
        self.parts = []
        self.title = ""
        self.links = []
        self.skip = None
        self.in_title = False
        self.anchor = None
        if plain:
            self.parts = [text]
        else:
            self.feed(text)
            self.close()
        self.text = clean(" ".join(self.parts))

    def handle_starttag(self, tag, attrs):
        if self.skip:
            return
        if tag in self.hidden:
            self.skip = tag
        elif tag == "title":
            self.in_title = True
        elif tag == "a" and len(self.links) < 60:
            href = dict(attrs).get("href")
            if href and not href.startswith("#"):
                try:
                    self.anchor = (str(page_url(urljoin(self.base, href))), len(self.parts))
                except ValueError:
                    self.anchor = None

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip == tag:
                self.skip = None
        elif tag == "title":
            self.in_title = False
        elif tag == "a" and self.anchor:
            url, start = self.anchor
            self.links.append({"url": url, "title": clean(" ".join(self.parts[start:]))[:150]})
            self.anchor = None

    def handle_data(self, data):
        if not self.skip:
            if self.in_title:
                self.title = (self.title + data)[:300]
            else:
                self.parts.append(data)


def result(title, url, snippet="", published=None, **extra):
    return {
        "title": clean(title)[:300],
        "url": str(page_url(url)),
        "snippet": clean(snippet or "")[:1200],
        "published": str(published or "")[:80],
        **extra,
    }


def words(query):
    return set(re.findall(r"\w{3,}", query.casefold())) - {
        "the",
        "and",
        "what",
        "how",
        "are",
        "for",
        "latest",
    }


def rank(items, query):
    terms = words(query)
    return sorted(
        items, key=lambda x: len(terms & words(x["title"] + " " + x["snippet"])), reverse=True
    )


def entries(doc):
    root = ElementTree.fromstring(doc.text, forbid_dtd=True)
    for node in [*root.iterfind(".//{*}item"), *root.iterfind(".//{*}entry")][:100]:

        def value(key, node=node):
            return node.findtext("{*}" + key, default="") or ""

        link = node.find("{*}link")
        href = link.get("href") or link.text if link is not None else None
        if href:
            try:
                yield result(
                    value("title"),
                    urljoin(doc.url, href),
                    Page(value("description") or value("summary") or value("content")).text,
                    value("pubDate") or value("updated") or value("published"),
                )
            except ValueError:
                continue


WIKIDATA_ID = re.compile(r"Q[1-9][0-9]*", re.IGNORECASE)


def wikidata_term(query):
    """wbsearchentities matches labels and aliases, not questions about a property."""
    term = clean(query).rstrip("?").strip()
    term = re.sub(r"^wikidata[\s:]+|[\s,]+(?:on |in )?wikidata$", "", term, flags=re.IGNORECASE)
    term = re.sub(r"\s*\(?\bP1082\b\)?\s*", " ", term, flags=re.IGNORECASE).strip()
    population = re.search(r"\bpopulation (?:of|in) (.+)$", term, re.IGNORECASE)
    if population:
        term = population[1]
    else:
        term = re.sub(
            r"(?:['’]s)? (?:current |latest )?population(?: \d{4})?$", "", term, flags=re.IGNORECASE
        )
    return term.strip() or query


def population_values(claims):
    values = []
    for claim in claims:
        if claim.get("rank") == "deprecated":
            continue
        quantity = claim["mainsnak"].get("datavalue", {}).get("value", {})
        amount = quantity.get("amount", "")
        if not re.fullmatch(r"\+?[0-9]{1,20}", amount):
            continue
        point = None
        for qualifier in claim.get("qualifiers", {}).get("P585", []):
            date = qualifier.get("datavalue", {}).get("value", {})
            # Coarser Wikidata dates can contain placeholder months and days.
            length = {9: 4, 10: 7, 11: 10}.get(date.get("precision"))
            stamp = date.get("time", "")
            if length and re.match(r"^\+\d{4}-\d\d-\d\dT", stamp):
                point = stamp[1 : 1 + length]
                break
        values.append({"people": int(amount), "as_of": point, "rank": claim["rank"]})
    # The preferred statement may be last, after decades of historical counts.
    values.sort(key=lambda x: (x["rank"] == "preferred", x["as_of"] or ""), reverse=True)
    return values[:5]


async def wikidata_item(get, identifier):
    """Read selected non-deprecated statements without accepting arbitrary SPARQL."""
    url = "https://www.wikidata.org/w/api.php"
    data = await get(
        url,
        action="wbgetentities",
        ids=identifier,
        props="labels|claims",
        languages="en",
        format="json",
    )
    entity = data["entities"][identifier]
    if "missing" in entity:
        return []
    properties = {
        "P31": "instance of",
        "P279": "subclass of",
        "P17": "country",
        "P361": "part of",
        "P569": "born",
        "P19": "place of birth",
        "P570": "died",
        "P571": "inception",
        "P50": "author",
        "P112": "founder",
        "P749": "parent organization",
        "P127": "owned by",
    }
    facts = {}
    for key, label in properties.items():
        values = []
        for claim in entity.get("claims", {}).get(key, []):
            if claim["rank"] == "deprecated":
                continue
            data = claim["mainsnak"].get("datavalue", {}).get("value")
            if isinstance(data, dict) and (value := data.get("id") or data.get("time")):
                values.append(value[:60])
            if len(values) == 5:
                break
        if values:
            facts[label] = values
    if population := population_values(entity.get("claims", {}).get("P1082", [])):
        facts["population"] = population
    title = entity.get("labels", {}).get("en", {}).get("value", identifier)
    return [
        result(
            title,
            "https://www.wikidata.org/wiki/" + identifier,
            entity=identifier,
            statements=facts,
        )
    ]


# The arXiv API permits one concurrent request and one request every three
# seconds. Share this limit across requests and connection tests.
_arxiv_lock = asyncio.Lock()
_arxiv_next = 0.0


async def arxiv_search(network, source, query, limit, timeout, period=None):
    global _arxiv_next
    params = {"search_query": "all:" + query, "max_results": limit}
    if re.search(r"\b(latest|recent|new)\b", query, re.IGNORECASE):
        params.update(sortBy="submittedDate", sortOrder="descending")
    if period:
        start, end = period
        terms = re.findall(r"[\w-]+", query)[:16]
        if not terms:
            raise Unavailable("Supply paper keywords.")
        params["search_query"] = (
            " AND ".join(f"all:{word}" for word in terms)
            + f" AND submittedDate:[{start:%Y%m%d}0000 TO {end:%Y%m%d}2359]"
        )
    async with _arxiv_lock:
        await asyncio.sleep(max(0, _arxiv_next - monotonic()))
        _arxiv_next = monotonic() + 3
        doc = await network.public(
            "https://export.arxiv.org/api/query",
            hosts=source.hosts(),
            params=params,
            fmt="feed",
            timeout=timeout,
        )
    root = ElementTree.fromstring(doc.text, forbid_dtd=True)
    items = []
    for node in root.findall("{*}entry")[:limit]:
        url = node.findtext("{*}id", "").replace("http://arxiv.org/", "https://arxiv.org/")
        if not url.startswith("https://arxiv.org/abs/"):
            raise Unavailable("arXiv could not complete this search.")
        items.append(
            result(
                node.findtext("{*}title", ""),
                url,
                node.findtext("{*}summary"),
                node.findtext("{*}published"),
                authors=[x.text[:100] for x in node.findall("{*}author/{*}name")[:6] if x.text],
                pdf_url=url.replace("/abs/", "/pdf/"),
                content="arXiv preprint abstract, peer review not established",
            )
        )
    return items


async def direct(network, source, query, limit, timeout, period=None):
    kind = source.kind

    async def get(url, **params):
        doc = await network.public(
            url, hosts=source.hosts(), params=params, fmt="json", timeout=timeout
        )
        return doc.data()

    if kind in ("feed", "docs"):
        doc = await network.public(
            source.url,
            hosts=source.hosts(),
            fmt="feed" if kind == "feed" else "page",
            exact=source.page_only,
            timeout=timeout,
        )
        if kind == "feed":
            return rank(list(entries(doc)), query)[:limit]
        page = Page(doc.text, doc.url, doc.mime.startswith("text/") and doc.mime != "text/html")
        items = [result(page.title or source.name, doc.url, page.text)]
        items.extend(
            result(link["title"], link["url"])
            for link in page.links
            if page_url(link["url"]).host in source.hosts()
        )
        return rank(items, query)[:limit]
    if kind == "wikipedia":
        data = await get(
            "https://en.wikipedia.org/w/api.php",
            action="query",
            list="search",
            srsearch=query,
            srlimit=limit,
            format="json",
        )
        return [
            result(
                x["title"],
                "https://en.wikipedia.org/wiki/" + quote(x["title"].replace(" ", "_")),
                Page(x["snippet"]).text,
                updated=x.get("timestamp"),
            )
            for x in data["query"]["search"][:limit]
        ]
    if kind == "wikidata":
        term = wikidata_term(query)
        if WIKIDATA_ID.fullmatch(term):
            return await wikidata_item(get, term.upper())

        async def find(name):
            data = await get(
                "https://www.wikidata.org/w/api.php",
                action="wbsearchentities",
                search=name,
                language="en",
                limit=limit,
                format="json",
            )
            return data["search"][:limit]

        matches = await find(term)
        # Speech often omits the comma in a city and state alias.
        if (
            not matches
            and "," not in term
            and (term.count(" ") >= 2 or (" " in term and "population" in query.casefold()))
        ):
            city, region = term.rsplit(" ", 1)
            matches = await find(f"{city}, {region}")
        return [
            result(
                x.get("label") or x["id"],
                "https://www.wikidata.org/wiki/" + x["id"],
                x.get("description"),
                entity=x["id"],
            )
            for x in matches
            if WIKIDATA_ID.fullmatch(x["id"])
        ]
    if kind == "arxiv":
        return await arxiv_search(network, source, query, limit, timeout, period)
    if kind == "openalex":
        data = await get(
            "https://api.openalex.org/works",
            **(
                {"filter": f"from_publication_date:{period[0]},to_publication_date:{period[1]}"}
                if period
                else {}
            ),
            search=query,
            per_page=limit,
            select="id,title,doi,publication_date,authorships,cited_by_count,best_oa_location",
        )
        items = []
        for work in data["results"][:limit]:
            if not work.get("title"):
                continue
            authors = [
                a["author"]["display_name"][:100]
                for a in work.get("authorships", [])[:6]
                if a.get("author", {}).get("display_name")
            ]
            items.append(
                result(
                    work["title"],
                    work["id"],
                    published=work.get("publication_date"),
                    authors=authors,
                    doi=work.get("doi"),
                    pdf_url=(work.get("best_oa_location") or {}).get("pdf_url"),
                    citations=work.get("cited_by_count"),
                    content="OpenAlex bibliographic metadata only",
                )
            )
        return items
    if kind == "crossref":
        params = {"query.bibliographic": query, "rows": limit}
        if re.search(r"\b(latest|recent|new)\b", query, re.IGNORECASE):
            params.update(sort="published", order="desc")
        data = await get("https://api.crossref.org/works", **params)
        items = []
        for x in data["message"]["items"][:limit]:
            date = x.get("published", {}).get("date-parts", [[]])[0]
            items.append(
                result(
                    (x.get("title") or [x["DOI"]])[0],
                    x["URL"],
                    Page(x.get("abstract") or "").text,
                    "-".join(map(str, date)),
                    doi=x["DOI"][:200],
                    authors=[
                        clean(a.get("given", "") + " " + a.get("family", ""))[:100]
                        for a in x.get("author", [])[:6]
                    ],
                    content="metadata and available abstract only",
                )
            )
        return items
    if kind == "weather":
        point = f"{source.latitude:.4f},{source.longitude:.4f}"
        base = "https://api.weather.gov"
        if re.search(r"\b(alerts?|warnings?|watches|advisories)\b", query, re.IGNORECASE):
            url = base + "/alerts/active"
            data = await get(url, point=point)
            return [
                result(
                    "Active alerts at configured location",
                    "https://www.weather.gov/",
                    "; ".join(x["properties"]["headline"] for x in data["features"])
                    or "No active alerts",
                )
            ]
        try:
            point_data = (await get(base + "/points/" + point))["properties"]
        except Unavailable as exc:
            if exc.status == 404:
                raise Unavailable(
                    "Configured location outside US National Weather Service coverage."
                ) from None
            raise
        if re.search(r"\b(now|current|currently|temperature right now)\b", query, re.IGNORECASE):
            stations = (await get(point_data["observationStations"]))["features"]
            url = stations[0]["id"] + "/observations/latest"
            obs = (await get(url))["properties"]
            return [
                result(
                    "Latest nearby station observation",
                    url,
                    obs["textDescription"],
                    obs["timestamp"],
                    temperature=obs["temperature"],
                    wind=obs["windSpeed"],
                )
            ]
        url = point_data["forecast"]
        forecast = (await get(url))["properties"]
        return [
            result(
                "Forecast for configured location",
                url,
                " ".join(p["name"] + ": " + p["detailedForecast"] for p in forecast["periods"][:4]),
                forecast.get("updated"),
            )
        ]
    raise Unavailable("Unknown knowledge source.")


async def general(network, source, query, limit, timeout):
    if source.kind == "searxng":
        # Never pass SearXNG's inline engine/category, language or redirect syntax.
        query = query.strip().removesuffix("?")
        if not query or re.search(r"[!?:<>]", query) or query.lstrip().startswith(("/", "\\")):
            raise Unavailable("Use plain search keywords without search operators.")
        body = {
            "q": query,
            "format": "json",
            "engines": ",".join(source.engines),
            "language": source.language,
        }
    else:
        body = {"query": query, "limit": limit, "language": source.language}
    data = (await network.service(source, body, timeout)).data()
    if not isinstance(data.get("results"), list):
        raise Unavailable("Expected a list of results.")
    items = []
    for x in data["results"][:limit]:
        if not isinstance(x, dict):
            continue
        if source.kind == "searxng":
            reported = x.get("engines") or ([x["engine"]] if x.get("engine") else [])
            if any(engine not in source.engines for engine in reported):
                raise Unavailable(
                    "SearXNG reported an unapproved engine. Check the instance configuration."
                )
        try:
            items.append(
                result(
                    x["title"],
                    x["url"],
                    x.get("snippet") or x.get("content"),
                    x.get("published") or x.get("publishedDate"),
                    source=str(x.get("source") or x.get("engine") or source.name)[:100],
                )
            )
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    if not items and data.get("unresponsive_engines"):
        raise Unavailable("Configured search engines unavailable.")
    return items


def timestamp():
    return datetime.now(UTC).isoformat(timespec="seconds")
