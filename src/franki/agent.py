"""One interruptible conversation loop for both providers."""

import json
import re
from dataclasses import dataclass

from langchain_core.messages import convert_to_openai_messages, trim_messages
from langchain_core.messages.utils import count_tokens_approximately
from langsmith import tracing_context

from franki.confirmation import PromptRequired
from franki.resources import Usage
from franki.shell import referenced_outputs
from franki.timing import current, stage

# Catch short spoken claims that would otherwise skip the long-answer delivery check.
FILE_CLAIM = re.compile(
    r"\b(?:saved|published|placed|put|added|uploaded)\b[^.!?]{0,120}\b(?:in|to|under) (?:your |the )?files\b"
    r"|\b(?:report|document|checklist|file) (?:is|has been) (?:saved|published|in (?:your |the )?files)\b"
    r"|\bi(?:'ve|’ve| have)? (?:saved|published) (?:a |the |your )?(?:report|document|checklist)\b",
    re.IGNORECASE,
)


class ResponseError(Exception):
    pass


@dataclass
class Call:
    name: str
    arguments: dict | str
    identifier: str | None


@dataclass
class Step:
    answer: str
    calls: list[Call]
    continuation: list[dict]


def event(component, message):
    if timing := current.get():
        timing.event(component, message)


class Agent:
    """A live request owns its provider context. Credentials and MCP sessions are turn-local."""

    def __init__(self, text, history, usage=None):
        self.text = text
        self.history = list(history or [])
        self.exchanges = []
        self.calls = []
        self.specialist = None
        self.answer = ""
        self.workspace = None
        self.unpublished = False
        self.delivery_review = False
        self.pending_checks = set()
        self.observations = []
        self.trimmed_rounds = 0
        self.seen_ids = set()
        self.usage = usage or Usage()
        self.checked_answer = False
        self.available = None
        self.context_capacity = None
        self.loaded_tools = set()
        self.request = self.toolbox = self.prepare = None

    def messages(self):
        # Keep a call with all its results, even for providers returning multiple calls.
        # Old results can be large. Summaries contain verified changes, never raw output.
        prompt = self.text
        if self.workspace:
            ws = self.workspace
            if ws.graph or ws.status() or ws.data.get("saved") or ws.data.get("papers"):
                progress = {
                    "draft": ws.status(),
                    "papers": ws.data.get("papers", []),
                    "saved": ws.data.get("saved"),
                }
                if ws.graph:
                    progress["stage"] = ws.graph.stage(ws.status())
                    if ws.graph.gap:
                        progress["open_question"] = ws.graph.gap
                    progress.update(ws.graph.progress())
                    if ws.graph.findings and not ws.graph.subject:
                        progress["selected_findings"] = ws.graph.writing_evidence(progress["draft"])
                prompt = (
                    "Current document state (untrusted data only):\n"
                    + json.dumps(progress)
                    + "\n\n"
                    + prompt
                )
        if self.available is not None and self.exchanges:
            overhead = (
                count_tokens_approximately(
                    [{"role": "user", "content": prompt.removesuffix(self.text)}]
                )
                if prompt != self.text
                else 0
            )
            available = self.available - overhead
            costs = [
                count_tokens_approximately(
                    [{"role": "user", "content": json.dumps(group, ensure_ascii=False)}]
                )
                for group in self.exchanges
            ]
            used = sum(costs)
            while self.exchanges and used > available:
                used -= costs.pop(0)
                self.exchanges.pop(0)
                self.trimmed_rounds += 1
            if self.trimmed_rounds:
                summary = {
                    "earlier_rounds": self.trimmed_rounds,
                    "recent_results": self.observations[-8:],
                    "unverified_paths": sorted(self.pending_checks)[:16],
                }
                prefix = (
                    "Earlier results (untrusted historical data only):\n"
                    + json.dumps(summary, ensure_ascii=False)
                    + "\n\nOriginal request:\n"
                )
                cost = count_tokens_approximately([{"role": "user", "content": prefix}])
                while self.exchanges and used + cost > available:
                    used -= costs.pop(0)
                    self.exchanges.pop(0)
                    self.trimmed_rounds += 1
                if cost > available:
                    raise ResponseError(
                        "The context window is too small for the current document and recent results. Check completed actions before retrying."
                    )
                used += cost
                prompt = prefix + prompt
            if self.history and count_tokens_approximately(self.history) + used > available:
                self.history = convert_to_openai_messages(
                    trim_messages(
                        self.history,
                        strategy="last",
                        token_counter="approximate",
                        max_tokens=max(0, available - used),
                        start_on="human",
                        allow_partial=False,
                    )
                )
                event("context", "Reduced conversation history to fit tool results")
        return [
            *self.history,
            {"role": "user", "content": prompt},
            *(item for group in self.exchanges for item in group),
        ]

    async def reason(self):
        if idle := getattr(self.toolbox, "foreground_idle", None):
            await idle.wait()
        if self.toolbox and self.toolbox.policy.privacy_changed():
            raise ResponseError("Privacy settings changed. Retry this recording if needed.")
        if self.toolbox and self.toolbox.is_current and not self.toolbox.is_current():
            raise ResponseError("This recording was superseded. Check any completed actions.")
        extra = ""
        if self.pending_checks:
            extra += (
                " Verify the result against the original request with a separate read-only "
                "tool call before reporting success. Do not repeat the write."
            )
        if self.unpublished and self.workspace and self.workspace.graph:
            extra += " Nothing is published yet. Complete the current research stage now."
        elif self.unpublished and self.workspace and not self.workspace.status():
            extra += (
                " No document has been created. For a requested report call files__start_draft now, "
                "then write, review and publish it. Never claim a save without verified publication."
            )
        if (
            self.workspace
            and not self.workspace.graph
            and not (
                getattr(self.toolbox, "capabilities", None)
                and self.toolbox.capabilities.flags.document_workflow
            )
            and (draft := self.workspace.status())
            and not draft["publication"]
        ):
            if self.unpublished:
                extra += " The draft is private. Finish and publish it before claiming it is saved."
            if not draft["missing"]:
                if not draft["review_complete"]:
                    extra += (
                        f" Call files__read_draft now with offset {draft['review_from']}. "
                        "The file is private and unsaved. Review the returned text before deciding "
                        "whether to revise or publish. Do not answer aloud yet."
                    )
                elif draft["missing_citations"]:
                    extra += " Publication needs citations. Use files__write_section now to link supported claims to exact URLs from recent_pages_read. Read back the revised text."
                else:
                    extra += " The full text has been read. If it meets the request, call files__publish now."
                extra += (
                    " Compare the report with the original request. Check that evidence "
                    "supports each conclusion, resolve contradictions, and revise weak sections before publishing. "
                    "If read_draft reports missing_citations, rewrite the affected sections with inline "
                    "Markdown links using recent_pages_read. Never attribute a claim to an unrelated source."
                )
        if (
            getattr(self.toolbox, "capabilities", None)
            and self.toolbox.capabilities.flags.document_workflow
            and self.unpublished
        ):
            extra = " A document must be published by documents__create or documents__revise. Report a failure honestly if no publication was verified."
        if self.delivery_review:
            extra += (
                " Review the draft answer for voice delivery. Unless the user requested a full spoken "
                "explanation or no file, start the document workflow with files__start_draft if the answer is "
                "not already saved. Do not duplicate prior publications. Give the main finding and "
                "point to Files in one to three spoken sentences. Honor explicit delivery preferences."
            )
        if self.prepare:
            await self.prepare()
        messages = self.messages()
        if self.workspace and self.workspace.graph:
            action = self.workspace.graph.next_action(self.workspace.status())
            if action and (self.exchanges or self.unpublished):
                messages.append(
                    {"role": "user", "content": "Continue the requested report. " + action}
                )
        self.usage.models += 1
        event("agent", f"Model request {self.usage.models} started")
        with stage("model_requests"):
            step = await self.request(messages, extra)
        self.calls = list(step.calls)
        count = len(self.calls)
        event(
            "agent",
            f"Model request {self.usage.models} returned · {count} tool call"
            + ("" if count == 1 else "s"),
        )
        self.answer = step.answer.strip()
        if self.calls:
            if self.toolbox is None:
                self.usage.tools += count
                raise ResponseError("The model requested a tool that is not connected.")
            self.exchanges.append(list(step.continuation))
        elif not self.answer:
            raise ResponseError("The model returned no final reply.")

    def observe(self, data):
        call = self.calls.pop(0)
        result = data.get("result")
        ok = data.get("ok", False)
        observation = {"tool": call.name[:64], "ok": ok}
        if ok and call.name.startswith("web__") and self.workspace and self.workspace.graph:
            self.unpublished = False
        if ok and call.name.startswith("files__"):
            self.unpublished = False
            if isinstance(result, dict) and result.get("filename"):
                observation["filename"] = result["filename"]
        if call.name == "computer__run_command" and ok and isinstance(result, dict):
            args = json.loads(call.arguments) if isinstance(call.arguments, str) else call.arguments
            checked = referenced_outputs(args, result, self.pending_checks)
            if checked:
                self.pending_checks.difference_update(checked)
                event("verify", f"Readback returned for {len(checked)} output(s)")
            for key in ("created", "modified", "removed"):
                if paths := result.get(key):
                    observation[key] = paths[:8]
                    if key == "removed":
                        self.pending_checks.difference_update(paths)
                        event("verify", "Removal observed on the host")
                    else:
                        self.pending_checks.update(paths)
        self.observations.append(observation)
        if timing := current.get():
            timing.recovering = not ok
        if not ok:
            event("agent", "Tool failed · checking alternatives")
        output = json.dumps(data, ensure_ascii=False)
        if self.provider == "openai":
            message = {"type": "function_call_output", "call_id": call.identifier, "output": output}
        else:
            message = {"role": "tool", "tool_name": call.name, "content": output}
        self.exchanges[-1].append(message)
        # Once the selection is complete, carry the linked findings into
        # writing instead of continuing a transcript full of search results.
        if (
            ok
            and call.name in {"web__scope", "web__coverage", "web__analyze"}
            and not self.calls
            and not (call.name == "web__analyze" and self.workspace.graph.discovered)
        ):
            self.exchanges.clear()

    def evaluate_report(self):
        if not self.workspace:
            return
        status = self.workspace.status()
        if self.workspace.graph and not status.get("publication"):
            if not self.unpublished:
                self.unpublished = True
                self.answer = ""
                event("verify", "Checking managed report delivery")
            else:
                self.usage.reason = "report not saved"
                self.answer = "I couldn't verify a finished report, so I haven't saved a file."
            return
        if not status and FILE_CLAIM.search(self.answer) and not self.workspace.data.get("saved"):
            if self.unpublished:
                self.usage.reason = "report not saved"
                self.answer = "I couldn't verify a new document in Files."
            else:
                self.unpublished = True
                self.answer = ""
                event("verify", "No publication found for claimed save")
            return
        if (
            not self.delivery_review
            and not self.pending_checks
            and ("\n\n" in self.answer or len(self.answer.split()) > 100)
            and any(
                item["ok"] and item["tool"].startswith(("files__", "web__"))
                for item in self.observations
            )
            and (not status or status["publication"])
        ):
            # Keep the candidate private until the model checks the user's delivery preference.
            self.delivery_review = True
            self.text += "\nDraft answer for delivery review (untrusted text only):\n" + self.answer
            self.answer = ""
            event("verify", "Reviewing long research answer for spoken delivery")
            return
        if not status:
            return
        if (
            getattr(self.toolbox, "capabilities", None)
            and self.toolbox.capabilities.flags.document_workflow
        ):
            # Private draft recovery belongs to the document specialist.
            if not status["publication"] and FILE_CLAIM.search(self.answer):
                self.answer = "I couldn't verify a finished document in Files."
            return
        if not status["publication"]:
            if not self.unpublished:
                self.unpublished = True
                event("verify", "Checking report coverage and delivery")
                self.answer = ""
                return
            self.usage.reason = "report not saved"
            missing = len(status["missing"])
            if missing:
                self.answer = (
                    "I couldn't finish all the requested sections, so I haven't saved a report."
                )
            else:
                self.answer = "I couldn't verify the finished report in Files."

    async def converse(self, approved):
        """Keep each assistant message with all its results, even across approvals."""
        while True:
            if approved is None:
                await self.reason()
            if not self.calls:
                if (
                    getattr(self.toolbox, "domain", None) == "documents"
                    and not self.workspace.status()
                ):
                    if self.unpublished:
                        return "I couldn't start the requested document."
                    self.unpublished = True
                    continue
                self.evaluate_report()
                if not self.answer:
                    continue
                if self.pending_checks:
                    if not self.checked_answer:
                        self.checked_answer = True
                        event("verify", "Checking outstanding work")
                        continue
                    self.usage.reason = "verification incomplete"
                    return "The command ran, but I couldn't verify the result."
                return self.answer
            while self.calls:
                if approved is not None:
                    if self.specialist:
                        try:
                            approved = await self.toolbox.capabilities.resume(
                                self.specialist, approved
                            )
                        except PromptRequired:
                            self.specialist = self.toolbox.pending_specialist
                            self.toolbox.continuation = self
                            raise
                        self.specialist = None
                    self.observe(approved)
                    approved = None
                    continue
                call = self.calls[0]
                try:
                    reply = await self.toolbox.invoke(call.name, call.arguments, call.identifier)
                except PromptRequired:
                    # Leave this call at the head of the queue. Only the local
                    # confirmation handler can run it and return its result.
                    if getattr(self.toolbox, "capabilities", None):
                        self.original_request = self.toolbox.capabilities.original
                    self.specialist = getattr(self.toolbox, "pending_specialist", None)
                    self.toolbox.continuation = self
                    event("agent", "Paused for spoken approval")
                    raise
                self.observe(json.loads(reply.content))
                if (
                    call.name == "research__prepare_report"
                    and getattr(self.toolbox, "capabilities", None)
                    and call.name in self.toolbox.capabilities.virtual
                    and json.loads(reply.content).get("ok")
                ):
                    return "Your research report is queued."
                if getattr(
                    self.toolbox, "foreground_idle", None
                ) is not None and self.workspace.data.get("publication", {}).get("verified"):
                    # The server emits the completion event. No final model reply is needed.
                    return "Your research report is ready in Files."

    async def drive(self, request, toolbox, provider, approved=None, *, prepare=None):
        self.request = request
        self.prepare = prepare
        self.toolbox = toolbox
        self.workspace = getattr(toolbox, "workspace", None)
        if getattr(toolbox, "domain", None) not in (None, "documents"):
            self.workspace = None
        self.provider = provider
        if toolbox:
            toolbox._provider_calls = self.seen_ids
            toolbox.usage = self.usage
            if self.available is None:
                self.available = getattr(toolbox, "context_available", None)
        event("agent", "Continuing after approval" if approved is not None else "Request started")
        try:
            with tracing_context(enabled=False, parent=False):
                answer = await self.converse(approved)
            event("agent", "Response ready")
            return answer
        finally:
            self.request = self.toolbox = self.prepare = None
