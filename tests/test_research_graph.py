"""Exercise managed report routing, discovery, evidence and publication offline."""

import json

import pytest

from franki import files
from franki.mcp_tools import MCPRegistry
from franki.research_graph import ResearchGraph
from franki.settings import Settings
from franki.web_http import Unavailable
from franki.web_mcp import Research
from franki.web_settings import WebSettings

REQUEST = "Prepare a report for me on the AI innovations in the year 2026."
SOURCES = {
    "enabled": True,
    "share": True,
    "mode": "direct",
    "resources": [
        {"name": kind, "kind": kind, "enabled": True}
        for kind in ("openalex", "arxiv", "crossref", "wikipedia")
    ],
}
ABSTRACT = "https://arxiv.org/abs/2601.01234"
PAGE = "https://en.wikipedia.org/wiki/AI"
FULL = ABSTRACT.replace("/abs/", "/html/")
PDF = ABSTRACT.replace("/abs/", "/pdf/")
SECRET_ABSTRACT = "discovery excerpt must stay private"


@pytest.mark.parametrize("method", ["managed", "hybrid", "deepagents"])
def test_new_reports_accept_any_subject(method):
    config = WebSettings.model_validate({**SOURCES, "report_method": method})
    for request in (
        "Prepare a report on eye diseases common to the United States.",
        "Write a report about medieval architecture.",
        "Put together a report on coral reefs.",
    ):
        assert ResearchGraph.for_request(request, config).method == method


def test_explicit_requests_controls_and_ordinary_questions():
    config = WebSettings.model_validate(SOURCES)
    assert ResearchGraph.for_request(REQUEST, config)
    for query in (
        "Tell me about AI.",
        "Write a packing list.",
        "Expand my AI report.",
        "Write an AI report without web searches.",
        "Prepare an AI report using only Wikipedia.",
        "Write a technology report based on the attached document.",
        "Read my AI report aloud.",
        "Prepare a report on eye diseases without web searches.",
        "Prepare a report on coral reefs using Wikipedia.",
        "Give me a report based on my private notes.",
    ):
        assert not ResearchGraph.for_request(query, config)
    for change in ({"mode": "general"}, {"enabled": False}, {"share": False}, {"resources": []}):
        assert not ResearchGraph.for_request(
            REQUEST, WebSettings.model_validate({**SOURCES, **change})
        )


async def test_real_registry_routes_reports_and_checks_evidence(tmp_path, monkeypatch):
    calls = {}

    async def lookup(self, resource, query, period=None):
        calls[resource.kind] = period
        if resource.kind == "crossref":
            raise Unavailable("limited", 429)
        row = {
            "url": {"arxiv": ABSTRACT, "wikipedia": PAGE, "openalex": "https://openalex.org/W1"}[
                resource.kind
            ],
            "title": "Test result",
            "snippet": SECRET_ABSTRACT if resource.kind == "arxiv" else "",
        }
        return {"kind": resource.kind, "source": resource.name, "results": [row]}

    async def read(self, url, **kwargs):
        return {"url": url, "text": "Evidence on this page.", "title": "Title"}

    monkeypatch.setattr(Research, "lookup", lookup)
    monkeypatch.setattr(Research, "read", read)
    settings = Settings(tmp_path)
    settings.save_research(SOURCES)
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as box:

        def valid_ids():
            tool = next(t for t in box.tools if t["name"] == "web__analyze")
            return tool["parameters"]["properties"]["findings"]["items"]["properties"]["id"]["enum"]

        def available():
            box.refresh_tools()
            names = {t["name"] for t in box.openai_tools()}
            assert names == {t["function"]["name"] for t in box.ollama_tools()}
            return names

        async def call(name, **args):
            response = json.loads(await box.call(name, args))
            assert response["ok"], response
            return response["result"]

        async def rejected(name, **args):
            assert not json.loads(await box.call(name, args))["ok"]

        box.select_tools(REQUEST)
        assert available() == {"web__scope"}
        await call("web__scope", subjects=["Evidence"])
        assert available() == {"web__research"}
        await rejected("files__start_draft", title="Early", outline=["A"])
        data = await call(
            "web__research",
            query="artificial intelligence",
            start_date="2026-01-01",
            end_date="2026-12-31",
        )
        assert set(calls) == {"arxiv", "openalex", "crossref", "wikipedia"}
        assert calls["arxiv"] == calls["openalex"] and calls["openalex"]
        assert calls["crossref"] is calls["wikipedia"] is None
        assert any(group.get("unavailable") for group in data["sources"])
        assert not box.workspace.graph.evidence and SECRET_ABSTRACT not in json.dumps(data)
        followup = await call("web__search", query="more", source="arxiv")
        assert SECRET_ABSTRACT not in json.dumps(followup)
        assert "web__analyze" not in available()
        await rejected("web__read", url=ABSTRACT)
        assert not box.workspace.graph.evidence
        assert "files__start_draft" not in available()
        await rejected("web__search", source="crossref", query="again")
        await rejected("web__analyze", findings=[{"id": 99, "finding": "invented"}], limitations="")
        await rejected("web__download_paper", standalone=True, url=ABSTRACT)
        await call("web__read", url=FULL)
        read_result = await call("web__read", url=PAGE)
        findings = [
            {"id": 1, "finding": "Observed result."},
            {"id": read_result["evidence_id"], "finding": "Background."},
        ]
        assert available() == {"web__analyze"}
        assert valid_ids() == [1, read_result["evidence_id"]]
        await rejected(
            "web__analyze", findings=[{"id": 99, "finding": "fabricated"}], limitations=""
        )
        await call("web__analyze", findings=findings, limitations="")
        assert available() == {"web__research"}
        await rejected("web__coverage", assessment="Enough.")
        await rejected("web__research", query="Artificial   Intelligence")
        await call("web__research", query="AI evaluation benchmarks")
        await call("web__read", url=PAGE)
        assert available() == {"web__analyze"}
        assert valid_ids() == [read_result["evidence_id"]]
        await call("web__analyze", findings=findings[1:], limitations="Only one primary study.")
        assert available() == {"web__coverage"}
        await rejected("files__start_draft", title="Early", outline=["Evidence"])
        await call("web__coverage", assessment="Both sources support the conclusion.")
        assert "files__start_draft" in available()
        await call("files__start_draft", title="AI", outline=["Evidence"])
        section = {"heading": "Evidence", "content": f"[Overview]({PAGE})"}
        await call("files__write_section", **section)
        assert available() == {"files__read_draft"}
        await rejected("files__publish", review="skip")
        report = await call("files__read_draft")
        assert report["uncited_evidence_ids"] == [1]
        assert "files__publish" not in available()
        await rejected("files__publish", review="ignore missing source")
        assert available() == {"files__write_section"}
        await rejected("files__write_section", **section, evidence_ids=[99])
        section["content"] += " Study results."
        section["evidence_ids"] = [1]
        await call("files__write_section", **section)
        await call("files__read_draft")
        assert "files__publish" in available()
        # Revisions can arrive together. Neither makes publication possible
        # before a fresh readback.
        await call("files__write_section", heading="Evidence", content="Revised.", evidence_ids=[1])
        await call("files__write_section", **section)
        await rejected("files__publish", review="still needs readback")
        assert available() == {"files__read_draft"}
        await call("files__read_draft")
        assert "files__publish" in available()
        saved = await call("files__publish", review="Both sources and scope checked.")
        assert not available()
        text = files.read_file(tmp_path, saved["filename"])
        assert section["content"] in text and FULL in text
        assert not box.workspace._scratch
        assert "artificial intelligence" not in json.dumps(settings.audit.recent())


def unsuccessful_followup(graph, explanation):
    assert graph.actions({}) == {"web__research"}
    graph.discovered = graph.attempted = True
    graph.analyze([], explanation)


def test_single_source_limitation_is_visible():
    graph = ResearchGraph()
    graph.plan(["Evidence"])
    graph.discovered = True
    graph.record(PAGE, "Title", "page")
    findings = [{"id": 1, "finding": "Background"}]
    graph.analyze(findings, "")
    assert graph.subject == "Evidence"
    graph.discovered = graph.attempted = True
    with pytest.raises(Unavailable):
        graph.analyze([], "")
    graph.analyze([], "Independent confirmation unavailable.")
    graph.review_coverage("Background only.")
    assert "Independent confirmation unavailable." in graph.limits


def test_followup_question_reopens_collection_and_preserves_evidence():
    graph = ResearchGraph()
    graph.plan(["Evidence"])
    graph.discovered = True
    graph.capture(
        "read", {"text": "Evidence", "title": "First", "url": "https://example.org/study"}
    )
    assert graph.actions({}) == {"web__analyze"}
    findings = [{"id": 1, "finding": "Some background."}]
    graph.analyze(findings, "", "What was measured?")
    assert "web__read" in graph.actions({})
    assert "files__start_draft" not in graph.actions({})
    graph.capture("read", {"text": "Measurements", "title": "Study", "url": FULL})
    findings.append({"id": 2, "finding": "Measurements reported."})
    graph.analyze(findings, "")
    graph.review_coverage("Measurements obtained.")
    assert graph.actions({}) == {"files__start_draft"}
    assert FULL in graph.expand_citations("Measured [[E2]]")
    with pytest.raises(ValueError):
        graph.expand_citations("Unknown [[E3]]")
    with pytest.raises(ValueError):
        graph.expand_citations("Unverified [[1234567890abcdef:12]]")


@pytest.mark.parametrize("provider", ["ollama", "openai"])
async def test_report_handoff_through_both_provider_loops(tmp_path, monkeypatch, provider):
    from test_research_documents import A
    from test_responses import config_body
    from test_turns import reply, tool

    from franki.responses import ResponseClient
    from franki.web_http import Document, Network

    independent = "https://example.org/independent-study"
    settings = Settings(tmp_path)
    settings.save_response(config_body(provider=provider))
    settings.save_research(SOURCES)

    async def lookup(self, resource, query, period=None):
        rows = (
            [{"url": ABSTRACT, "title": "Study", "snippet": SECRET_ABSTRACT, "pdf_url": PDF}]
            if resource.kind == "arxiv"
            else []
        )
        return {"kind": resource.kind, "source": resource.name, "results": rows}

    async def read(self, url, **kwargs):
        return {"url": url, "text": "Independent account.", "title": "Account"}

    monkeypatch.setattr(Research, "lookup", lookup)
    monkeypatch.setattr(Research, "read", read)

    async def fetch(self, url, **kwargs):
        assert url == PDF and kwargs["fmt"] == "pdf"
        return Document(PDF, A, "application/pdf")

    monkeypatch.setattr(Network, "public", fetch)
    calls = iter(
        [
            ("web__scope", {"subjects": ["Evidence", "Context"]}),
            ("web__research", {"query": "AI advances"}),
            ("web__download_paper", {"url": PDF}),
            ("web__read_paper", {"page": 2}),
            (
                "web__analyze",
                {
                    "findings": [
                        {"id": 1, "finding": "Study result"},
                    ],
                    "limitations": "One study.",
                },
            ),
            ("web__research", {"query": "AI trials"}),
            ("web__read", {"url": independent}),
            ("web__analyze", {"findings": [{"finding": "Second account."}], "limitations": ""}),
            ("web__research", {"query": "AI background"}),
            ("web__read", {"url": PAGE}),
            (
                "web__analyze",
                {
                    "findings": [{"finding": "Independent account."}],
                    "limitations": "Background only.",
                },
            ),
            ("web__research", {"query": "AI historical context"}),
            ("web__read", {"url": PAGE}),
            (
                "web__analyze",
                {
                    "findings": [{"finding": "Independent account."}],
                    "limitations": "Only background available.",
                },
            ),
            ("web__coverage", {"assessment": "Study and background cover the requested topic."}),
            (
                "files__write_section",
                {"heading": "Evidence", "content": "Research [[E1]]."},
            ),
            ("files__write_section", {"heading": "Context", "content": "Background."}),
            (
                "files__write_section",
                {"heading": "Synthesis", "content": "Results with limited background."},
            ),
            ("files__read_draft", {}),
            ("files__publish", {"review": "Checked."}),
        ]
    )

    async def respond(messages, config, box, extra):
        assert SECRET_ABSTRACT not in json.dumps(messages)
        step = next(calls, None)
        if not step:
            assert not box.tools and box.workspace.status()["publication"]["verified"]
            return reply("Saved the report.")
        assert step[0] in {x["name"] for x in box.tools}
        if step[0] == "web__read_paper":
            assert "web__analyze" not in {x["name"] for x in box.tools}
            step[1]["paper_id"] = box.workspace.data["papers"][0]
        if step[0] == "web__research" and step[1]["query"] == "AI background":
            assert "12 participants" not in json.dumps(messages)
        if step[0] == "web__analyze" and step[1]["findings"][0]["finding"] == "Second account.":
            step[1]["findings"][0]["id"] = box.workspace.graph.evidence[independent]["id"]
        if step[0] == "files__write_section" and step[1]["heading"] == "Evidence":
            step[1]["evidence_ids"] = [box.workspace.graph.evidence[independent]["id"]]
        if step[0] == "web__analyze" and box.workspace.graph.subject == "Context":
            step[1]["findings"][0]["id"] = box.workspace.graph.evidence[PAGE]["id"]
        if step[0] == "files__write_section" and step[1]["heading"] == "Context":
            step[1]["evidence_ids"] = [box.workspace.graph.evidence[PAGE]["id"]]
        if step[0] == "files__write_section" and step[1]["heading"] == "Evidence":
            assert box.workspace.status()["outline"] == ["Evidence", "Context", "Synthesis"]
            assert "Independent account." in messages[-1]["content"]
            assert "12 participants" in messages[-1]["content"]
            assert "Study result" in messages[-1]["content"]
        return tool(*step)

    client = ResponseClient()
    monkeypatch.setattr(client, provider, respond)
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as box:
        assert await client.generate(REQUEST, settings.response, toolbox=box) == "Saved the report."
    text = next((tmp_path / "files").glob("*.md")).read_text()
    assert "## Context" in text and PAGE in text and "## Synthesis" in text
    assert PDF + "#page=2" in text and SECRET_ABSTRACT not in text and "[[E" not in text


@pytest.mark.parametrize("kind", ["arxiv", "openalex", "crossref"])
def test_search_and_abstract_redirects_never_supply_evidence(kind):
    graph = ResearchGraph()
    graph.plan(["Evidence"])
    graph.discovered = True
    result = {
        "kind": kind,
        "results": [
            {
                "url": ABSTRACT,
                "title": "Title",
                "pdf_url": PDF,
                "snippet": SECRET_ABSTRACT,
                "abstract": SECRET_ABSTRACT,
            }
        ],
    }
    graph.capture("search", result)
    assert result["results"] == [{"title": "Title", "url": ABSTRACT, "pdf_url": PDF}]
    for url in (
        ABSTRACT + "?test=yes",
        "https://openalex.org/W1",
        "https://example.org/abstract/42",
    ):
        page = {"url": url, "title": "Title", "text": SECRET_ABSTRACT}
        graph.capture("browse", page)
        assert SECRET_ABSTRACT not in json.dumps(page)
    assert not graph.evidence and not graph.collected
    graph.capture("read", {"url": FULL, "title": "Title", "text": "Full text."})
    graph.analyze([{"id": 1, "finding": "Finding."}], "", "More evidence?")
    graph.capture("search", result)
    assert "web__analyze" not in graph.actions({})


def test_subjects_require_fresh_evidence_and_coverage_can_reopen_research():
    graph = ResearchGraph()
    for invalid in ([], ["Agents", " agents "]):
        with pytest.raises(Unavailable):
            graph.plan(invalid)
    graph.plan(["Robotics", "Agents"])
    graph.discovered = True
    graph.capture("read", {"url": FULL, "title": "Robot", "text": "Results"})
    first = [{"id": 1, "finding": "Measured speed."}]
    graph.analyze(first, "One trial.")
    unsuccessful_followup(graph, "One trial.")
    assert graph.subject == "Agents" and not graph.progress()["current_evidence"]
    assert graph.actions({}) == {"web__research"}
    with pytest.raises(Unavailable):
        graph.review_coverage("Too early.")
    graph.discovered = graph.attempted = True
    with pytest.raises(Unavailable):
        graph.analyze(first, "Unrelated trial.")
    graph.analyze([], "No accessible studies.")
    unsuccessful_followup(graph, "No accessible studies.")
    assert graph.actions({}) == {"web__coverage"}
    graph.review_coverage("Try another study.", "agents")
    assert graph.subject == "Agents"
    graph.discovered = True
    graph.capture("read", {"url": PAGE, "title": "Agent", "text": "Results"})
    graph.analyze([{"id": 2, "finding": "Measured accuracy."}], "Small sample.")
    graph.review_coverage("Investigate chips.", "Hardware")
    assert graph.subject == "Hardware"
    graph.discovered = graph.attempted = True
    graph.analyze([], "No chip data.")
    unsuccessful_followup(graph, "No chip data.")
    graph.review_coverage("Report the two studies and flag the gap.")
    assert [item["subject"] for item in graph.findings] == ["Robotics", "Agents"]
    assert "No accessible studies" not in graph.limits and "No chip data" in graph.limits
    assert graph.actions({}) == {"files__start_draft"}


def test_pages_of_one_paper_require_a_source_limitation():
    graph = ResearchGraph()
    graph.plan(["Evidence"])
    graph.discovered = True
    for page in (1, 2):
        graph.record(f"[[1234567890abcdef:{page}]]", "Paper", "PDF page")
    graph.analyze([{"id": i, "finding": "Result"} for i in (1, 2)], "")
    assert "opening pages" in graph.gap and "one source" in graph.gap
    assert graph.actions({}) == {"web__research"}
    graph.discovered = True
    number = graph.record("[[1234567890abcdee:8]]", "Other paper", "PDF page")
    graph.analyze([{"id": number, "finding": "Independent measurement"}], "")
    assert graph.actions({}) == {"web__coverage"}
    assert not graph.progress()["subject_limits"]
    assert len(graph.findings) == 3


def test_unwritten_subjects_come_before_citation_repairs():
    graph = ResearchGraph()
    graph.plan(["Evidence", "Applications"])
    for url in (FULL, PAGE):
        graph.discovered = True
        number = graph.record(url, "Title", "page")
        graph.analyze([{"id": number, "finding": "Result"}], "One source.")
        unsuccessful_followup(graph, "Single source.")
    graph.review_coverage("Both topics addressed.")
    draft = {"missing": ["Applications"], "missing_citations": True, "uncited_evidence_ids": [2]}
    assert "draft.missing" in graph.instructions(draft)
    assert "draft.missing" in graph.next_action(draft)


def test_coverage_distinguishes_works_from_versions_and_passages():
    graph = ResearchGraph()
    graph.capture("download_paper", {"paper_id": "1234567890abcdef", "url": PDF + "v2.pdf"})
    page = "[[1234567890abcdef:7]]"
    assert "one source" in graph.weakness({page, FULL + "v1", PAGE})
    assert not graph.weakness({page, "https://example.org/report"})
    assert "opening pages" in graph.weakness(
        {"[[1234567890abcdef:1]]", "[[1234567890abcdee:2]]", PAGE}
    )
    assert "Only Wikipedia" in graph.weakness({PAGE, PAGE + "_history"})
    assert "No usable" in graph.weakness(set())


def test_first_readable_format_wins_across_subjects_and_mixed_search_results():
    graph = ResearchGraph()
    graph.plan(["Research", "Applications"])
    graph.discovered = True
    pid = "1234567890abcdef"
    graph.capture("download_paper", {"paper_id": pid, "url": PDF + "v2.pdf"})
    graph.capture("read_paper", {"results": [{"paper_id": pid, "text": ""}]})
    graph.capture("read", {"url": FULL, "title": "Web", "text": "Readable full text"})
    graph.capture("read", {"url": "https://example.org/study", "title": "Other", "text": "Results"})
    graph.analyze([{"id": 1, "finding": "Study one."}, {"id": 2, "finding": "Study two."}], "")
    assert graph.subject == "Applications"
    with pytest.raises(Unavailable, match="HTML"):
        graph.require_format(ABSTRACT, "PDF")
    graph.require_format(FULL + "v3", "HTML")
    mixed = {
        "results": [
            {"paper_id": pid, "text": "duplicate", "citation": f"[[{pid}:4]]", "title": "Title"},
            {
                "paper_id": "aaaaaaaaaaaaaaaa",
                "text": "new",
                "citation": "[[aaaaaaaaaaaaaaaa:1]]",
                "title": "Other",
            },
        ]
    }
    graph.capture("search_papers", mixed)
    assert [r["text"] for r in mixed["results"]] == ["new"]
    assert len(graph.evidence) == 3
    fresh = ResearchGraph()
    fresh.require_format(PDF, "PDF")


def test_pdf_read_blocks_alternate_html_and_doi_redirects():
    graph = ResearchGraph()
    pid = "1234567890abcdef"
    graph.capture("download_paper", {"paper_id": pid, "url": PDF})
    graph.capture(
        "read_paper",
        {
            "results": [
                {"paper_id": pid, "text": "Study", "citation": f"[[{pid}:4]]", "title": "Title"}
            ]
        },
    )
    graph.require_format(PDF, "PDF")
    for url in (FULL + "v1", "https://doi.org/10.48550/arXiv.2601.01234"):
        with pytest.raises(Unavailable, match="PDF"):
            graph.require_format(url, "HTML")
    page = {"text": "duplicate", "url": FULL, "title": "HTML"}
    graph.capture("browse", page)
    assert "text" not in page and len(graph.evidence) == 1
    graph.capture(
        "search",
        {
            "kind": "openalex",
            "results": [
                {"url": "https://openalex.org/W3", "pdf_url": PDF, "doi": "10.1111/example"}
            ],
        },
    )
    assert not graph.allows("https://doi.org/10.1111/example", "HTML")


async def test_managed_read_filters_indexed_pdf_when_html_was_read_first(tmp_path, monkeypatch):
    from test_research_documents import A

    from franki.web_http import Document, Network

    async def fetch(self, url, **kwargs):
        return Document(PDF, A, "application/pdf")

    async def read(self, url, **kwargs):
        return {"url": url, "title": "Study", "text": "HTML results"}

    monkeypatch.setattr(Network, "public", fetch)
    monkeypatch.setattr(Research, "read", read)
    settings = Settings(tmp_path)
    settings.save_research(SOURCES)
    async with MCPRegistry(tmp_path / "memory.sqlite3", settings=settings).open() as box:
        box.select_tools(REQUEST)
        graph = box.workspace.graph
        graph.plan(["Study"])
        graph.discovered = True
        box.refresh_tools()

        async def invoke(tool, **args):
            return json.loads(await box.call("web__" + tool, args))

        pid = (await invoke("download_paper", url=PDF))["result"]["paper_id"]
        assert (await invoke("read", url=FULL))["ok"]
        for tool, args in [
            ("read_paper", {"paper_id": pid, "page": 2}),
            ("download_paper", {"url": PDF}),
        ]:
            result = await invoke(tool, **args)
            assert not result["ok"] and "HTML" in str(result)
        assert (await invoke("search_papers", query="participants"))["result"]["results"] == []
        assert list(graph.evidence) == [FULL]


def test_publisher_error_document_cannot_supply_evidence_or_select_a_format():
    graph = ResearchGraph()
    for url, title in (
        ("https://example.org/en/page-not-found/", "Publisher"),
        (FULL, "404 | Content missing"),
    ):
        page = {"title": title, "url": url, "text": "Publisher navigation"}
        graph.capture("read", page)
        assert "text" not in page and not graph.collected
    assert not graph.evidence and not graph.formats


def test_invalid_findings_identify_the_item_and_allow_correction():
    graph = ResearchGraph()
    graph.plan(["Trials"])
    graph.discovered = True
    graph.record(FULL, "A", "page")
    graph.record("https://example.org/results", "B", "page")
    first = {"id": 1, "finding": "Observed."}
    with pytest.raises(Unavailable, match=r"Finding 2 .*ID 99.*current subject IDs \[1, 2\]"):
        graph.analyze([first, {"id": 99, "finding": "Wrong."}], "")
    with pytest.raises(Unavailable, match="Finding 2 must state"):
        graph.analyze([first, {"id": 2, "finding": " "}], "")
    assert not graph.findings and graph.active_ids == {1, 2}
    graph.analyze([first, {"id": 2, "finding": "Replicated."}], "")
    assert len(graph.findings) == 2
    graph.review_coverage("Covered.", title="Trials/Results\n2023")
    assert graph.title == "Trials Results 2023"


@pytest.mark.parametrize("method", ["managed", "hybrid"])
def test_single_section_combines_subjects_and_preserves_evidence(method):
    config = WebSettings.model_validate({**SOURCES, "report_method": method})
    graph = ResearchGraph.for_request(REQUEST + " Use one section and cite the paper.", config)
    graph.plan(["Motion", "Speed"])
    graph.findings = [{"subject": name, "id": i} for i, name in enumerate(graph.subjects, 1)]
    assert graph.outline() == ["Findings"]
    assert graph.writing_evidence({"missing": graph.outline()}) == graph.findings
    assert graph.section_findings("Findings") == graph.findings
    separate = ResearchGraph.for_request(REQUEST + " Use one section per topic.", config)
    separate.plan(graph.subjects)
    assert separate.outline() == ["Motion", "Speed", "Synthesis"]
