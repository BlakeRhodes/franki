from decimal import Decimal

import pytest

from franki.drafts import Workspace
from franki.fact_check import Decision, Review, percentage
from franki.research_graph import ResearchGraph


def test_hybrid_corrects_only_the_unsupported_comparison():
    review = Review(
        "The trial measured error. It cut error by 10–185%. [Source 1](<https://example.org/abstract>)\n\nA guess.",
        {1: {}, 7: {}},
    )
    review.decide(Decision(number=1, verdict="keep", evidence_ids=[1]))
    review.decide(Decision(number=1, verdict="drop"))
    with pytest.raises(ValueError, match="exceeds"):
        review.decide(Decision(number=2, verdict="keep", evidence_ids=[1]))
    change = percentage(Decimal("3.789"), Decimal("1.327"))
    review.changes.add((7, change))

    def correction(value, ref):
        review.decide(
            Decision(
                number=2,
                verdict="correct",
                correction=f"It cut error by {value}%.",
                evidence_ids=[ref],
            )
        )

    with pytest.raises(ValueError, match="only IDs"):
        correction(65, 9)
    with pytest.raises(ValueError, match="calculation"):
        correction(65, 1)
    with pytest.raises(ValueError, match="calculation"):
        correction(10, 7)
    correction("64.98", 7)
    review.decide(Decision(number=3, verdict="drop"))
    assert review.render() == "The trial measured error. [[E1]] It cut error by 64.98%. [[E7]]"


def test_hybrid_rechecks_edits_and_synthesis_before_publication(tmp_path):
    workspace = Workspace(tmp_path)
    graph = workspace.graph = ResearchGraph("hybrid")
    graph.plan(["Safety", "Speed"])
    graph.coverage = "Both covered"
    headings = graph.outline()
    try:
        workspace.run("start_draft", title="Robots", outline=headings)
        for heading in headings:
            workspace.run("write_section", heading=heading, content="First.")
        graph.checked = {h: [] for h in headings}
        graph.checked["Speed"] = [{"id": 7, "ref": "https://example.org/table"}]
        assert "https://example.org/table" in graph.expand_citations("[[E7]]")
        workspace.run("write_section", heading="Safety", content="Revised.")
        assert graph.unchecked(workspace.status()) == ["Safety", "Synthesis"]
        workspace.run("read_draft")
        with pytest.raises(ValueError, match="Check each section"):
            workspace.run("publish", review="Read all.")
        assert not list(tmp_path.glob("*.md"))
    finally:
        workspace.close()
