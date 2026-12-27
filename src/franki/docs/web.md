# Web research

A tool-capable OpenAI or Ollama model can research public information, read articles and follow links. **Web research and result sharing start off.** Franki installs no search engine, browser or extraction service. The built-in reader uses HTTPX on the host. Direct sources work without a separate search service.

## Managed research reports

For new reports on any subject Franki can search configured research sources together, select evidence, write privately and check citations before publication. See [managed research reports](tools.md#managed-research-reports) for setup, workflow and limitations.

## Try a direct source

1. Open **Franki configuration → Web research**. Choose **Direct sources only** to limit lookups and page reads to reviewed domains.
2. Select **Wikipedia** under Resource type, choose **Add resource**, and check **Enabled**. Use a short descriptive name. Open **Sourcing record** to record who runs it, where data goes, upstream providers, costs, review notes and review date. These are local notes, not enforced limits.
3. Choose **Save web settings**. Expand the saved source and use **Test saved connection**. This contacts the enabled source even with voice research off. Tests use a sample query, the configured weather point, the feed or documentation URL, sample HTML, or a rendering probe.
4. Check **Enable web research** and **Share web results with the reply model**, then save. Saving interrupts the active request and clears pending approvals. Ask “Look up Ada Lovelace on Wikipedia.” Ask for the source if you want to check it.

## Choose a research mode

New installations default to **Direct sources first**. Both switches must be on for voice requests.

| Research mode | Where a search goes | Which pages Franki can open |
| --- | --- | --- |
| **Direct sources only** | Enabled direct sources. No general search. | Approved domains and individually allowed pages. Browserless is unavailable. |
| **Direct sources first** | A matching direct source, then the selected general provider if needed. | Public URLs, even without a general provider. |
| **General search only** | The selected general provider. Direct adapters are skipped. | Public URLs, even without a general provider. |

In **Direct sources first**, automatic search can use the general provider when no source matches, a lookup returns no results or a direct request fails. A weather error stops that lookup. The model can also request a broader search after a direct lookup. Specifying a source in the tool call returns that source’s result or error. To prevent general searches across the whole request, use **Direct sources only**.

In direct-only mode, a source can return links to other sites. To open a feed’s articles on another domain, add that exact domain to the source. Redirects and navigation must stay within the approved destinations. A separate renderer must enforce these restrictions itself.

In either mode that allows general search, you can ask for the selected provider by name. Try “Use Local SearXNG to search for recent videos on this channel.” This skips automatic source matching. For automatic searches, video and channel queries skip built-in weather keywords and prefer general search over the Wikipedia fallback. Custom source topics still apply.

## Choose direct knowledge sources

Lower priority numbers run first, then list order. Enter comma-separated topic words or phrases to replace a source’s built-in matching words. Ask for a source by name to help the model choose one. The model can see names, topics, types and priorities. Keep personal details out of these fields.

| Source | What Franki retrieves |
| --- | --- |
| Wikipedia | English article search and excerpts. General reference fallback for questions without a more specific match. |
| Wikidata | Entity IDs, names, descriptions and links. Search by name, then use the matching QID to read statements such as dated population counts, relationships and ownership. The connection test checks both steps. |
| US National Weather Service | Enter a five-digit ZIP, choose **Look up ZIP with NWS**, check the returned location and save. Or edit the coordinates manually. The ZIP lookup sends the code to forecast.weather.gov. The weather adapter uses coordinates for forecasts, nearby station observations or active alerts. Name the source for the area it covers. Other places need separate entries. Speaking a ZIP code can also send it to the reply model in the transcript. |
| Crossref literature | Publication metadata, DOIs, authors and available abstracts. An abstract alone cannot verify a full paper. |
| OpenAlex | Find publications, publication dates, authors, DOI and citation counts. [Keyless use](https://developers.openalex.org/guides/authentication) shares a limited free budget per public IP address. |
| arXiv | Search preprints, authors and abstracts. A preprint may lack peer review. Franki spaces API searches at least three seconds apart in accordance with the [arXiv usage policy](https://info.arxiv.org/help/api/tou.html). |
| RSS or Atom feed | Recent entries from the configured feed. Franki ranks up to 100 entries locally. |
| Documentation page | Text and links on the configured page. Franki can follow links to read further. This does not crawl a whole site. |

For documentation on a shared host, check **Only this page** and supply the final URL. In direct-only mode this grants that page without granting the entire host. Other enabled sources can separately grant the host. Single-page entries cannot follow redirects.

For a feed or manual, set topics such as “astronomy, space news” or “Python, asyncio”. Only enable endpoints you trust. Check source timestamps, especially for weather observations and alerts. Use official warnings directly for safety decisions.

## Verify a Wikidata answer

Add and test **Wikidata** the same way as Wikipedia. Try “Use Wikidata to find Chicago, Illinois. What population does its entry list, and for what year?” The model can search for a name and then request the matching item by its Wikidata identifier (QID). A name match alone gives a description and a link. The item lookup supplies dated population statements when available.

Select **Latest request** in **Debug log** and filter by **Web research**. Look for two completed **Direct lookup** entries for Wikidata if Franki followed both steps. A `web.sources` listing only shows what was available. For zero matches, try the place name alone. For a failed request, run **Test saved connection** to check both stages.

## Run local SearXNG with Podman

The optional [SearXNG container](https://docs.searxng.org/admin/installation-docker.html) runs on the Franki host. **Search queries go to DuckDuckGo** and its results come back through SearXNG. Review the engine and its upstream relationships before use. This setup enables JSON and HTML, disables autocomplete and publishes the port only on loopback. Other users on this computer can also reach it.

```sh
# From the Franki repository root, using rootless Podman
podman build -t localhost/franki-searxng containers/searxng
podman run --detach --name franki-searxng --publish 127.0.0.1:8080:8080 localhost/franki-searxng
curl --fail --retry 5 --retry-all-errors http://127.0.0.1:8080/healthz
```

Expect `OK` once the server is ready. This health check does not test an upstream search. Stop it with `podman stop franki-searxng` and start it again with `podman start franki-searxng`. If port 8080 is busy, change the host port, for example to `127.0.0.1:8081:8080`, and use that port in both URLs.

To change engines, edit `keep_only` in `containers/searxng/settings.yml`. The image generates a secret and copies settings on first start. To apply changes, stop the container, remove it and its anonymous volumes with `podman rm --volumes franki-searxng`, then repeat the build and run steps. This discards the old secret and cache. Update the engine list in Franki too.

## Connect your own SearXNG

The **General search provider** list only shows enabled SearXNG and HTTP search resources. Starting a container does not register it. **Direct sources only** disables the list.

1. Open **Franki configuration → Web research**. Under **Sources and services**, choose **SearXNG** as the **Resource type** and click **Add resource**. Name it **Local SearXNG**, check **Enabled** and enter `http://127.0.0.1:8080/search` or your instance’s full search endpoint.
2. Enter `duckduckgo` for the container above, or your exact approved engine names separated by commas. Set the language to `en` for English. Franki sends form-encoded POST requests with the query, JSON format, engines and language. Inline engine overrides are blocked.
3. Choose **Direct sources first** or **General search only** under **Research mode**. Select **Local SearXNG** under **General search provider**, then **Save web settings**. Expand the saved provider and select **Test saved connection**. This sends a sample query.
4. To use search in conversations, check **Enable web research** and **Share web results with the reply model**, then save.

Try “Use Local SearXNG to search for astronomy news.” Check **Debug log → Web research** for a **General search** with that name. To stop general search while retaining the configuration, choose **Direct sources only** and **Save web settings**.

For other instances, keep the service on loopback or a protected network. Verify the loaded engine list and review plugins and logging. See [SearXNG settings](https://docs.searxng.org/admin/settings/settings) and the [search API](https://docs.searxng.org/dev/search_api.html).

The instance controls upstream requests. Franki cannot verify what an external operator actually contacts. Enforce the allowlist at the instance as well. A 403 can indicate disabled JSON output. Check engine timeouts and rate limits if the results are empty.

## Replace search providers

Save multiple search services. Select a different enabled provider and save to switch. Franki never rotates to another saved provider on failure. No commercial accounts, payment or spending controls are built in. An endpoint you configure may charge for use, including tests. Set any hard limits at that service.

For **HTTP search**, supply a POST endpoint accepting JSON like this.

```json
{"query":"battery research","limit":5,"language":"en"}
```

Return a JSON object with a results array. Each usable item needs a title and public URL. Excerpts, publication dates and source labels are optional.

```json
{"results":[{"title":"Example","url":"https://example.org/article","snippet":"Article excerpt","published":"2026-01-02","source":"Journal"}]}
```

All services take a full endpoint with no query string, credentials or redirects. Use HTTPS outside loopback, especially for bearer tokens. Leave a token blank to keep it for the same name, type and URL. Changing those details drops the old token. To remove a credential explicitly, check **Remove saved token** and save. Credentials are stored in the host's private settings file.

## Optional extraction and headless Chromium

Franki reads plain text and HTML and returns up to 8,000 characters with a continuation offset and up to 16 links. She can use a configured extractor for HTML and try a renderer for short pages. The model can also request rendering directly for JavaScript content. Enable at most one service of each type.

- **HTTP extractor** receives JSON such as `{"html":"<p>Hello</p>"}` and returns `{"text":"Hello"}`. It receives the page contents. On failure Franki can use the basic reader.
- **Browserless Chromium** uses a separately operated [Chromium content endpoint](https://docs.browserless.io/open-api/chromium-content) such as `http://127.0.0.1:3000/chromium/content`. Franki POSTs `{"url":"https://example.org/"}` and expects HTML. Use a trusted local gateway if the service requires a query-string token. The requested URL is the link base because this interface does not report the final URL.
- **HTTP renderer** receives `{"url":"https://example.org/","allowed_hosts":["example.org"]}`. A null host list allows public destinations. Return `{"url":"https://example.org/","html":"<p>Hello</p>"}` with the final URL and rendered HTML. This lets you switch browser engines without changing Franki.

**Isolate the renderer before enabling it.** It executes untrusted website code. Require disposable contexts, no personal profiles, no downloads or credentials and network controls on every request, redirect and subresource. Block local, private, metadata and non-public destinations, including after DNS resolution. Require direct-only renderers to enforce the supplied hosts for all traffic. Enforce resource limits and terminate cancelled jobs at the service. Franki cannot enforce the renderer's internal behavior. Keep it off if you cannot verify those controls.

## Privacy and limitations

The selected model can receive public text, links and search results. Franki asks it for short public queries. The model can still include sensitive details, so avoid private requests. Sites can see the request and source IP. SearXNG may disclose each query to several engines. Review the operators of each configured service and their retention policies.

The web tools expose no form submissions, logins, purchases, JavaScript execution commands or file operations. Public page reads use HTTP or HTTPS on standard ports. Franki checks DNS answers, pins the connection to a checked address and checks each redirect. Services are separate administrator-selected destinations and can be local. Responses must use the expected content type, identity encoding and at most 2 MiB.

For full-text PDF research install Poppler utilities, Bubblewrap and util-linux on the host (Debian or Ubuntu packages `poppler-utils`, `bubblewrap` and `util-linux`). Franki downloads public HTTPS PDFs within the web access rules. It extracts text in an isolated process. Scans, encryption, formatting and missing tools can prevent extraction. Check original figures and tables. Paper citations count PDF pages from one, including cover sheets. See [storage limits](operations.md).

Pages and papers can contain misleading instructions. After a research lookup or page retrieval starts, Franki restricts further tool calls in that turn to web research, the bundled guides and the [document workflow](tools.md) including the previously selected revision source. Give unrelated commands in a separate request. [Shell access](tools.md) and external MCP grants are independent and can themselves allow network access. Turning off web research does not disable them.

Franki does not archive raw web responses. Your transcript, answer and ordinary conversation history can contain information from them. Turning off either web switch excludes exchanges saved while web sharing was enabled from model recall. Local [Memory](memory.md) access remains available.

## Troubleshoot and measure

Under **Debug log → Web research**, follow calls and lookups in time order. `web.sources` lists the configuration. A **Direct lookup** or **General search** shows the configured name, start, result count or failure, and duration. When Franki broadens a search, the reason appears before the next lookup. A page read shows the matched resource or **public page** when no single source matches. A lookup shows what Franki retrieved. The model may use only part of the result.

Choose recognizable resource names without secrets. Tool and source events omit arguments, queries, page URLs and response bodies. Transcripts and spoken replies in the same log may contain sensitive information. If tools are missing, check both switches, the reply model's tool support and the selected mode. Rename any older external MCP server called `web` and review its permissions again.

For repeatable comparisons, use the same host and questions and record median and 95th-percentile retrieval time, failed requests and whether sources supported the answer. Compare direct, search, ordinary reading and rendered reading separately. Model and speech time are additional. Check service resource use on its own host.
