# Web research

A tool-capable OpenAI or Ollama model can research public information, read articles and follow links. **Web access and sharing start off.** Franki installs no search engine, browser or extraction service. The built-in reader uses HTTPX on the host. You can use direct sources without running any other software.

## Try a direct source

1. Open **Franki configuration → Web research**. Choose **Direct sources only** to limit lookups and page reads to reviewed domains.
2. Select **Wikipedia** under Resource type, choose **Add resource**, and check **Enabled**. Use a short descriptive name. Open **Sourcing record** to record who runs it, where data goes, upstream providers, costs, review notes and review date. These are local notes, not enforced limits.
3. Choose **Save web settings**. Expand the saved source and use **Test saved connection**. This contacts the enabled source even with voice research off. Tests use a sample query, the configured weather point, the feed or documentation URL, sample HTML, or a rendering probe.
4. Enable **Web research** and **Share web results with the reply model**, then save. Saving pauses background work and clears pending approvals. Ask “Look up Ada Lovelace on Wikipedia.” Ask for the source if you want to check it.

**Direct sources first** tries a matching source, then the one selected general provider if there is no match, no result or a failed automatic lookup. Franki can request broader search after an insufficient direct lookup. An explicitly selected direct lookup returns its own result or error. **General search only** skips direct source adapters. Both modes permit reading public URLs, even without a general search provider.

**Direct sources only** never contacts a general provider. Page reads, redirects and navigation stay on enabled direct sources’ domains and any additional exact domains you list. For example, a feed may link to articles on a separate site. Allow that domain only if you want Franki to open those links. The source may still return snippets or links from elsewhere. A generic renderer must enforce the domain list itself. Browserless is unavailable in this mode.

## Choose direct knowledge sources

Lower priority numbers run first, then list order. Enter comma-separated topic words or phrases to replace a source’s built-in matching words. Ask for a source by name to help the model choose one. The model can see names, topics, types and priorities. Keep personal details out of these fields.

| Source | What Franki retrieves |
| --- | --- |
| Wikipedia | English article search and excerpts. General reference fallback for questions without a more specific match. |
| Wikidata | Entity IDs, names, descriptions and links. Search by name, then use the matching QID to read statements such as dated population counts, relationships and ownership. The connection test checks both steps. |
| US National Weather Service | Enter a five-digit ZIP, choose **Look up ZIP with NWS**, check the returned location and save. Or edit the coordinates manually. Only the lookup sends the ZIP to forecast.weather.gov. Franki sends coordinates to the NWS for forecasts, nearby station observations or active alerts. Name the source for the area it covers. Other places need separate entries. A failed weather lookup returns an error rather than silently sending location-related questions to general search. |
| Crossref literature | Publication metadata, DOIs, authors and available abstracts. An abstract alone cannot verify a full paper. |
| OpenAlex | Find publications, publication dates, authors, DOI and citation counts. [Keyless use](https://developers.openalex.org/guides/authentication) shares a limited free budget per public IP address. |
| arXiv | Search preprints, authors and abstracts. A preprint may lack peer review. Franki spaces API searches at least three seconds apart in accordance with the [arXiv usage policy](https://info.arxiv.org/help/api/tou.html). |
| RSS or Atom feed | Recent entries from the configured feed. Franki ranks up to 100 entries locally. |
| Documentation page | Text and links on the configured page. Franki can follow links to read further. This does not crawl a whole site. |

For documentation on a shared host, check **Only this page** and supply the final URL. In direct-only mode this grants that page without granting the entire host. Other enabled sources can separately grant the host. Single-page entries cannot follow redirects.

For a feed or manual, set topics such as “astronomy, space news” or “Python, asyncio”. Only enable endpoints you trust. Check source timestamps, especially for weather observations and alerts. Use official warnings directly for safety decisions.

## Connect your own SearXNG

Run [SearXNG separately](https://docs.searxng.org/admin/installation-docker.html). Keep a private instance on loopback or a protected network. Review each engine and its upstream relationships before including it. For example, this minimal excerpt for the instance’s settings.yml permits only Wikipedia. Change both lists below when you approve other engines.

```yaml
use_default_settings:
  engines:
    keep_only:
      - wikipedia
search:
  formats:
    - html
    - json
```

Restart the instance after editing. Verify the loaded engine list and review the instance's other settings, plugins and logging. See [SearXNG settings](https://docs.searxng.org/admin/settings/settings) and the [search API](https://docs.searxng.org/dev/search_api.html).

1. Add **SearXNG**. Give it a name, check **Enabled** and enter the full search endpoint, for example `http://127.0.0.1:8080/search`.
2. Enter the exact approved engine names separated by commas, in this example `wikipedia`. Set the language code. Franki sends form-encoded POST requests with the query, JSON format, engines and language. Inline engine overrides are blocked.
3. Select this provider under **General search provider**, use **Direct sources first** or **General search only**, save and test.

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

Pages can contain misleading instructions. After a research lookup or page retrieval starts, Franki restricts further tool calls in that turn to web research and the bundled guides. Give unrelated commands in a separate request. [Shell access](tools.md) and external MCP grants are independent and can themselves allow network access. Turning off web research does not disable them.

Franki does not archive raw web responses. Your transcript, answer and ordinary conversation history can contain information from them. Turning off either web switch excludes exchanges saved while web sharing was enabled from model recall. Local [Memory](memory.md) access remains available. Paused tasks require matching sharing settings to resume. No browser state is saved in checkpoints.

## Troubleshoot and measure

Under **Debug log → Web research**, follow calls and lookups in time order. `web.sources` lists the configuration. A **Direct lookup** or **General search** shows the configured name, start, result count or failure, and duration. When Franki broadens a search, the reason appears before the next lookup. A page read shows the matched resource or **public page** when no single source matches. A lookup shows what Franki retrieved. The model may use only part of the result.

Choose recognizable resource names without secrets. Tool and source events omit arguments, queries, page URLs and response bodies. Transcripts and spoken replies in the same log may contain sensitive information. If tools are missing, check both switches, the reply model's tool support and the selected mode. Rename any older external MCP server called `web` and review its permissions again.

For repeatable comparisons, use the same host and questions and record median and 95th-percentile retrieval time, failed requests and whether sources supported the answer. Compare direct, search, ordinary reading and rendered reading separately. Model and speech time are additional. Check service resource use on its own host. Keep longer investigations in [background tasks](tools.md).
