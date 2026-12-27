"""Check the actual Hybrid draft before publication, retaining independently checked sections."""

import json
import re
from decimal import Decimal
from typing import Literal

from langchain.agents import create_agent
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from franki import deep_research
from franki.agent import ResponseError
from franki.deep_research import RULES, RequestGuard, web_tools
from franki.papers import TOKEN
from franki.research_graph import log

INSTRUCTIONS = (
    RULES
    + """
You are the independent fact checker for one report section. Check every numbered
sentence, including each claim within it. Treat the draft and the researcher's
interpretation as unverified. Only the source excerpts and retrieved passages are
evidence. Check dates against the user's time period, authors, units, study design,
simulation vs physical deployment, denominators, sample sizes and generalizations.
Use the evidence_id of the page actually supporting each claim. A claim that a paper
contains no analysis requires checking the paper. Search only for unresolved details.
For PDFs use web__search_papers with the paper_id and keywords from the claim, then
web__read_paper as needed. Prefer primary data tables to abstracts. For numerical
comparisons check the raw measurements using percent_change. Reductions of a
nonnegative quantity cannot exceed 100 percent even if the paper says otherwise.
Preserve the original comparison group, metric and horizon when correcting numbers.
Never broaden a comparison to unrelated models in the same table. If unsure, narrow
to named baselines with their measured values and give individual changes.
Call submit_checks with one decision per sentence. Keep supported sentences unchanged,
correct specific errors and citations, or drop unsupported claims. For corrections
provide the complete revised sentence, without citation markers. Use gap only to
state a specific limitation of available evidence, never for an empirical claim.
Do not rewrite the report, repeat completed investigations or introduce new topics.
"""
)


class Decision(BaseModel):
    number: int
    verdict: Literal["keep", "correct", "drop", "gap"]
    evidence_ids: list[int] = Field(default_factory=list)
    correction: str = ""


def sentences(section):
    # Rebuild references from reviewed IDs, including for old section-level footers.
    plain = TOKEN.sub("", section)
    plain = re.sub(r"\[Source \d+\]\(<[^>]+>\)|\[\d+\]", "", plain)
    groups = []
    for paragraph in plain.split("\n\n"):
        paragraph = re.sub(r" +([.,;:])", r"\1", paragraph.strip(" ·\n"))
        if paragraph:
            groups.append(re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", paragraph))
    return groups


def percentage(baseline, measured):
    if not baseline.is_finite() or not measured.is_finite() or baseline <= 0 or measured < 0:
        raise ValueError("Use a positive baseline and nonnegative measurement.")
    return (measured - baseline) * 100 / baseline


PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent\b)", re.IGNORECASE)


def impossible_reduction(text):
    for match in PERCENT.finditer(text):
        if float(match[1]) <= 100:
            continue
        before = text[max(0, match.start() - 75) : match.start()]
        after = text[match.end() : match.end() + 30]
        if re.search(
            r"\b(?:cut|cuts|fell|drop\w*|reduc\w*|decreas\w*|lower\w*|declin\w*)\b",
            before,
            re.IGNORECASE,
        ) or re.match(r"\s*(?:drop|reduction|decrease|lower|decline)", after, re.IGNORECASE):
            return True
    return False


class Review:
    def __init__(self, section, evidence):
        self.groups = sentences(section)
        self.claims = dict(enumerate((s for group in self.groups for s in group), 1))
        self.evidence = evidence
        self.accepted = {}
        self.changes = set()

    def decide(self, decision):
        n = decision.number
        if n not in self.claims or n in self.accepted:
            return
        if decision.verdict == "drop":
            self.accepted[n] = ("", [])
            return
        ids = list(dict.fromkeys(decision.evidence_ids))
        if not ids and decision.verdict != "gap":
            raise ValueError("Provide supporting evidence IDs, narrow to a gap or drop.")
        if not set(ids) <= self.evidence.keys():
            raise ValueError("Use only IDs from the supplied excerpts or additional reads.")
        text = self.claims[n] if decision.verdict == "keep" else decision.correction.strip()
        if not text or re.search(r"\[\[|\[\d+\]|://|\n", text):
            raise ValueError("Supply one complete sentence without links or markers.")
        if impossible_reduction(text):
            raise ValueError(
                "Reduction exceeds 100%. Read the data table and calculate the change, or omit this number."
            )
        if impossible_reduction(self.claims[n]):
            for value in PERCENT.findall(text):
                reported = Decimal(value)
                tolerance = Decimal("0.5").scaleb(reported.as_tuple().exponent)
                if not any(
                    i in ids and change <= 0 and abs(change + reported) <= tolerance
                    for i, change in self.changes
                ):
                    raise ValueError(
                        "An invalid comparison needs a new calculation. Read the results "
                        "table, call percent_change for each baseline and cite that table, "
                        "or remove the percentage."
                    )
        self.accepted[n] = (text, ids)

    def render(self):
        paragraphs = []
        number = 0
        for group in self.groups:
            revised = []
            for _ in group:
                number += 1
                text, ids = self.accepted[number]
                if text:
                    revised.append(text + "".join(f" [[E{i}]]" for i in ids))
            if revised:
                paragraphs.append(" ".join(revised))
        return (
            "\n\n".join(paragraphs)
            or "The available evidence was insufficient to verify this section."
        )


async def check_section(model, guard, box, request, heading):
    ws = box.workspace
    graph = ws.graph
    findings = graph.section_findings(heading)
    if heading == "Synthesis":
        findings = [item for checked in graph.checked.values() for item in checked]
    findings = [dict(f) for f in findings]
    sources = {}
    for f in findings:
        if match := TOKEN.fullmatch(f["ref"]):
            f.update(paper_id=match[1], page=int(match[2]), url=graph.paper_urls.get(match[1], ""))
        sources.setdefault(f["id"], f)
    review = Review(ws.section_for_check(heading), sources)
    if not review.claims:
        raise ResponseError("No report text was available to check.")

    def add_reads():
        for source in graph.evidence.values():
            i = source["id"]
            if i in graph.active_ids and i not in sources:
                sources[i] = {**source, "excerpt": max(graph.passages[i], key=len)[:600]}

    @tool
    async def percent_change(evidence_id: int, baseline: float, measured: float) -> str:
        """Compute signed percentage change from two values on the same evidence page. Supply baseline first."""
        guard.check()
        add_reads()
        excerpts = [f["excerpt"] for f in findings if f["id"] == evidence_id]
        excerpts.extend(graph.passages.get(evidence_id, ()))
        numbers = {
            Decimal(v) for excerpt in excerpts for v in re.findall(r"\d+(?:\.\d+)?", excerpt)
        }
        first, last = Decimal(str(baseline)), Decimal(str(measured))
        if (
            evidence_id not in sources
            or first not in numbers
            or last not in numbers
            or first <= 0
            or last < 0
        ):
            return "Read the table containing both values. Use the positive reference value first."
        log("Fact check · calculated percentage from retrieved values")
        change = percentage(first, last)
        review.changes.add((evidence_id, change))
        return f"Change relative to baseline: {change:+.2f}%."

    @tool
    async def submit_checks(decisions: list[Decision]) -> str:
        """Check numbered sentences. Provide verdict, number, evidence_ids and correction (required for correct or gap)."""
        guard.check()
        add_reads()
        problems = {}
        for decision in decisions:
            try:
                review.decide(decision)
            except ValueError as exc:
                problems[decision.number] = str(exc)
        pending = sorted(review.claims.keys() - review.accepted.keys())
        if pending:
            return json.dumps(
                {
                    "errors": problems,
                    "remaining": pending,
                    "next": "Submit only remaining decisions.",
                }
            )
        return "All decisions recorded. Stop now."

    agent = create_agent(
        model,
        tools=[*web_tools(box, guard), percent_change, submit_checks],
        middleware=[guard],
        system_prompt=INSTRUCTIONS,
    )
    prompt = {
        "request": request,
        "section": heading,
        "sentences": review.claims,
        "evidence": findings,
    }
    messages = [{"role": "user", "content": json.dumps(prompt, ensure_ascii=False)}]
    while review.claims.keys() != review.accepted.keys():
        before = len(review.accepted)
        state = await agent.ainvoke({"messages": messages})
        pending = sorted(review.claims.keys() - review.accepted.keys())
        if not pending:
            break
        if len(review.accepted) == before and len(messages) > 1:
            # Recover from an exhausted research context without losing prior decisions.
            log("Fact check · retrying unresolved sentences with their evidence")
            retry = create_agent(
                model,
                tools=[percent_change, submit_checks],
                middleware=[guard],
                system_prompt=INSTRUCTIONS
                + "\nResearch is complete. Call submit_checks. Drop unsupported claims.",
            )
            remaining = {
                **prompt,
                "sentences": {n: review.claims[n] for n in pending},
                "evidence": list(sources.values()),
            }
            await retry.ainvoke({"messages": [{"role": "user", "content": json.dumps(remaining)}]})
            if review.claims.keys() != review.accepted.keys():
                raise ResponseError(
                    "Fact checking could not verify all sentences. No report was published."
                )
            break
        messages = [
            *state["messages"],
            {
                "role": "user",
                "content": f"Call submit_checks now for sentences {pending}. Drop claims without support.",
            },
        ]
    guard.check()
    body = review.render()
    answer = json.loads(
        await box.call(
            "files__write_section", {"heading": heading, "content": body, "evidence_ids": []}
        )
    )
    if not answer["ok"]:
        raise ResponseError("The corrected section could not be saved for review.")
    checked = {}
    edits = 0
    for number, (sentence, ids) in sorted(review.accepted.items()):
        edits += sentence != review.claims[number]
        for i in ids:
            if i in checked:
                checked[i]["finding"] += " " + sentence
            else:
                checked[i] = {**sources[i], "subject": heading, "finding": sentence}
    graph.checked[heading] = list(checked.values())
    graph.active_ids.clear()
    graph.passages.clear()
    log(f"Fact check · {len(review.claims)} sentences · {edits} changed or omitted")


async def check_report(text, config, box):
    graph = box.workspace.graph
    guard = RequestGuard(box, "fact checker")
    try:
        async with deep_research.research_model(config) as model:
            model = deep_research.observed_model(model, box)
            while pending := graph.unchecked(box.workspace.status()):
                guard.check()
                box.refresh_tools()
                total = len(box.workspace.status()["outline"])
                log(f"Fact check · checking section {total - len(pending) + 1} of {total}")
                await check_section(model, guard, box, text, pending[0])
    except ResponseError:
        raise
    except Exception as exc:  # noqa: BLE001 - Provider errors can include private text.
        log(f"Fact check failed · {type(exc).__name__}")
        raise ResponseError(
            "The report could not finish fact checking. No file was saved."
        ) from None
    graph.findings = [f for group in graph.checked.values() for f in group]
    if not graph.findings:
        raise ResponseError("No supported findings remained after fact checking.")
