"""One interruptible agent for both providers. Only counters enter graph checkpoints."""

import asyncio
import json
from dataclasses import dataclass
from typing import TypedDict
from uuid import uuid4

from langchain.agents.middleware import TodoListMiddleware
from langchain_core.messages import convert_to_openai_messages, trim_messages
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import NodeCancelledError
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolRuntime
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from franki.confirmation import PromptRequired
from franki.shell import referenced_outputs
from franki.timing import current, stage

TODO = TodoListMiddleware(
    tool_description=(
        "Track steps for complex requests with three or more steps. Supply the complete list "
        "including completed and pending steps. Use short descriptions without secrets or commands."
    )
).tools[0]
PLAN_SCHEMA = convert_to_openai_tool(TODO)["function"]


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


class Progress(TypedDict, total=False):
    rounds: int
    pending: int
    waiting: bool
    attempted_check: bool
    completed: int
    total: int


def event(component, message):
    if timing := current.get():
        timing.event(component, message)


class Agent:
    """A live request owns its provider context. Credentials and MCP sessions are turn-local."""

    def __init__(self, text, history):
        self.text = text
        self.history = list(history or [])
        self.exchanges = []
        self.calls = []
        self.answer = ""
        self.observation = None
        self.todos = []
        self.pending_checks = set()
        self.observations = []
        self.trimmed_rounds = 0
        self.seen_ids = set()
        self.thread = uuid4().hex
        self.graph = self.build()
        self.rounds = 0
        self.tool_count = 0
        self.available = None
        self.request = self.toolbox = None

    def build(self):
        graph = StateGraph(Progress)
        graph.add_node("reason", self.reason)
        graph.add_node("dispatch", self.dispatch)
        graph.add_node("approval", self.approval)
        graph.add_node("observe", self.observe)
        graph.add_node("verify", self.verify)
        graph.add_edge(START, "reason")
        graph.add_conditional_edges("reason", lambda s: "dispatch" if s["pending"] else "verify")
        graph.add_conditional_edges("dispatch", lambda s: "approval" if s["waiting"] else "observe")
        graph.add_edge("approval", "observe")
        graph.add_conditional_edges("observe", lambda s: "dispatch" if s["pending"] else "reason")
        graph.add_conditional_edges("verify", lambda s: END if self.answer else "reason")
        return graph.compile(checkpointer=InMemorySaver())

    def messages(self):
        # Keep a call with all its results, even for providers returning multiple calls.
        # Old results can be large. Summaries contain verified changes, never raw output.
        prompt = self.text
        if self.available is not None and self.exchanges:
            costs = [
                count_tokens_approximately(
                    [{"role": "user", "content": json.dumps(group, ensure_ascii=False)}]
                )
                for group in self.exchanges
            ]
            used = sum(costs)
            while self.exchanges and used > self.available:
                used -= costs.pop(0)
                self.exchanges.pop(0)
                self.trimmed_rounds += 1
            if self.trimmed_rounds:
                summary = {
                    "earlier_rounds": self.trimmed_rounds,
                    "recent_results": self.observations[-8:],
                    "plan": self.todos,
                    "unverified_paths": sorted(self.pending_checks)[:16],
                }
                prefix = (
                    "Task progress (untrusted historical data only):\n"
                    + json.dumps(summary, ensure_ascii=False)
                    + "\n\nOriginal request:\n"
                )
                cost = count_tokens_approximately([{"role": "user", "content": prefix}])
                while self.exchanges and used + cost > self.available:
                    used -= costs.pop(0)
                    self.exchanges.pop(0)
                    self.trimmed_rounds += 1
                if cost > self.available:
                    raise ResponseError(
                        "The context window is too small for the task progress. Check completed actions before retrying."
                    )
                used += cost
                prompt = prefix + self.text
            if self.history and count_tokens_approximately(self.history) + used > self.available:
                self.history = convert_to_openai_messages(
                    trim_messages(
                        self.history,
                        strategy="last",
                        token_counter="approximate",
                        max_tokens=max(0, self.available - used),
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

    async def reason(self, state):
        timing = current.get()
        if self.toolbox and self.toolbox.policy.privacy_changed():
            raise ResponseError("Privacy settings changed. Retry this recording if needed.")
        if (
            timing
            and timing.job
            and self.toolbox
            and self.toolbox.is_current
            and not self.toolbox.is_current()
        ):
            raise ResponseError("This recording was superseded. Check any completed actions.")
        limit = 32 if timing and timing.task_id else 8
        if self.rounds >= (32 if timing else limit) or (timing and timing.model_requests >= limit):
            raise ResponseError(
                "Reached the eight model requests allowed per turn. Check completed actions before retrying."
                if limit == 8
                else "Background task reached its model request limit."
            )
        self.rounds += 1
        if timing:
            timing.model_requests += 1
        extra = ""
        if self.pending_checks:
            extra += (
                " Verify the result against the original request with a separate read-only "
                "tool call before reporting success. Do not repeat the write."
            )
        if state.get("attempted_check"):
            extra += " Finish outstanding steps or explain the specific reason you cannot."
        event("agent", f"Model request {self.rounds} started")
        with stage("model_requests"):
            step = await self.request(self.messages(), extra)
        self.calls = list(step.calls)
        count = len(self.calls)
        event(
            "agent",
            f"Model request {self.rounds} returned · {count} tool call"
            + ("" if count == 1 else "s"),
        )
        self.answer = step.answer.strip()
        if self.calls:
            if self.toolbox is None:
                raise ResponseError("The model requested a tool that is not connected.")
            self.exchanges.append(list(step.continuation))
        elif not self.answer:
            raise ResponseError("The model returned no final reply.")
        return {"rounds": self.rounds, "pending": len(self.calls)}

    async def plan(self, call):
        self.toolbox._count_call()
        event("tools", "write_todos · started")
        try:
            args = json.loads(call.arguments) if isinstance(call.arguments, str) else call.arguments
            identifier = call.identifier or uuid4().hex
            if (
                not isinstance(args, dict)
                or set(args) != {"todos"}
                or not isinstance(args["todos"], list)
                or len(args["todos"]) > 24
                or len(json.dumps(args, ensure_ascii=False)) > 6000
            ):
                raise ValueError
            runtime = ToolRuntime(
                state={"todos": self.todos},
                context=None,
                config={},
                stream_writer=lambda _: None,
                tool_call_id=identifier,
                store=None,
            )
            result = await TODO.ainvoke(
                {
                    "type": "tool_call",
                    "id": identifier,
                    "name": TODO.name,
                    "args": {"runtime": runtime, **args},
                }
            )
            self.todos = result.update["todos"]
        except (TypeError, ValueError, KeyError):
            return {"ok": False, "error": "Supply a list of steps with content and status."}
        timing = current.get()
        if timing and timing.job:
            timing.job.checkpoint.steps = [step["status"] for step in self.todos]
            timing.job.save()
        done = sum(step["status"] == "completed" for step in self.todos)
        event("plan", f"{done} of {len(self.todos)} steps complete")
        return {"ok": True, "result": {"completed": done, "total": len(self.todos)}}

    async def dispatch(self, state):
        call = self.calls[0]
        if call.name == TODO.name:
            self.observation = await self.plan(call)
            if timing := current.get():
                ok = self.observation["ok"]
                timing.event(
                    "tools",
                    "write_todos · " + ("completed" if ok else "failed"),
                    "INFO" if ok else "ERROR",
                )
        else:
            try:
                reply = await self.toolbox.invoke(call.name, call.arguments, call.identifier)
            except PromptRequired:
                return {"waiting": True}
            self.observation = json.loads(reply.content)
        return {"waiting": False}

    @staticmethod
    def approval(state):
        # This node restarts on resume. It must never run the command itself.
        if interrupt("voice_approval") is not True:
            raise ResponseError("The action was not approved.")
        return {"waiting": False}

    def observe(self, state):
        call = self.calls.pop(0)
        data = self.observation
        result = data.get("result")
        ok = data.get("ok", False)
        observation = {"tool": call.name[:64], "ok": ok}
        if call.name == "computer__run_command" and ok and isinstance(result, dict):
            args = json.loads(call.arguments) if isinstance(call.arguments, str) else call.arguments
            checked = referenced_outputs(args, result, self.pending_checks)
            if checked:
                self.pending_checks.difference_update(checked)
                timing = current.get()
                if timing and timing.job:
                    timing.job.checked(checked)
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
        return {
            "pending": len(self.calls),
            "total": len(self.todos),
            "completed": sum(t["status"] == "completed" for t in self.todos),
        }

    def verify(self, state):
        unfinished = state.get("total", 0) != state.get("completed", 0)
        if (self.pending_checks or unfinished) and not state.get("attempted_check"):
            self.answer = ""
            event("verify", "Checking outstanding work")
            return {"attempted_check": True}
        if self.pending_checks:
            self.answer = "The command ran, but I couldn't verify the result."
        elif unfinished:
            self.answer = "I couldn't confirm that all the planned steps were finished."
        return {"pending": 0}

    async def drive(self, request, toolbox, provider, approved=None):
        self.request = request
        self.toolbox = toolbox
        self.provider = provider
        if toolbox:
            toolbox._provider_calls = self.seen_ids
            toolbox.calls = self.tool_count
            if self.available is None:
                self.available = getattr(toolbox, "context_available", None)
        timing = current.get()
        if timing and timing.resume_goal and timing.job:
            self.pending_checks.update(timing.job.checkpoint.unverified)
        resume = approved is not None
        if resume:
            self.observation = approved
        config = {"configurable": {"thread_id": self.thread}, "recursion_limit": 256}
        event("agent", "Resuming after approval" if resume else "Task started")
        try:
            with tracing_context(enabled=False, parent=False):
                paused = False
                async for update in self.graph.astream(
                    Command(resume=True) if resume else {"rounds": 0},
                    config=config,
                    stream_mode="updates",
                ):
                    if "__interrupt__" in update:
                        paused = True
                    if "observe" in update and (timing := current.get()):
                        timing.event("agent", "Step evaluated", "DEBUG")
            if paused:
                toolbox.continuation = self
                event("agent", "Paused for spoken approval")
                raise PromptRequired
            event("agent", "Response ready")
            return self.answer
        except NodeCancelledError:
            if timing and timing.job and timing.job.state in {"superseded", "cancelled", "paused"}:
                raise asyncio.CancelledError from None
            raise
        finally:
            if toolbox:
                self.tool_count = toolbox.calls
            self.request = self.toolbox = None
