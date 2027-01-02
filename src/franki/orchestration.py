"""Conversation progress is volatile. Only the dispatcher can supply tool evidence."""

import re
from dataclasses import dataclass, field
from enum import StrEnum

from franki.artifacts import Artifact, Artifacts
from franki.execution import MANAGED, requested
from franki.ide_projects import Projects, choice
from franki.mcp_edits import EDIT, Edits, Interview
from franki.timing import current


class Phase(StrEnum):
    PLANNING = "planning"
    INFORMATION = "awaiting information"
    EXECUTING = "executing"
    APPROVAL = "awaiting approval"
    VERIFYING = "verifying"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


def event(message):
    if timing := current.get():
        timing.event("agent", message)


@dataclass(frozen=True)
class ToolEvidence:
    server: str
    tool: str
    operation: str
    outcome: str


@dataclass
class TaskState:
    objective: str
    projects: Projects = field(default_factory=Projects)
    target: Interview = field(default_factory=Interview)
    phase: Phase = Phase.PLANNING
    step: str = "identify target"
    blocker: str = ""
    last_problem: str = ""
    question: str = ""
    sources: set[str] = field(default_factory=set)
    evidence: list[ToolEvidence] = field(default_factory=list)
    session: str | None = None
    details: str = ""
    artifacts: Artifacts = field(default_factory=Artifacts)
    selected: Artifact | None = None
    options: list[Artifact] = field(default_factory=list)
    failed: str = ""
    process_id: str = ""
    resumed: bool = False

    @property
    def retain(self):
        return bool(self.projects.selected or self.artifacts.recent or self.process_id)

    def next_task(self, text):
        return TaskState(
            text, projects=self.projects, artifacts=self.artifacts, sources=self.sources.copy()
        )

    def select_artifact(self, text):
        if self.options:
            path = choice(text, [str(a.path) for a in self.options])
            self.selected = next((a for a in self.options if str(a.path) == path), None)
            if self.selected:
                self.options.clear()
        elif not self.selected:
            matches = self.artifacts.candidates(self.objective)
            if len(matches) == 1:
                self.selected = matches[0]
            else:
                self.options = matches
        if self.options:
            self.transition(Phase.INFORMATION, "choose artifact")
            event("Artifact · Ambiguous")
            return "Which one should I use? " + ", ".join(
                f"{i}. {a.path}" for i, a in enumerate(self.options, 1)
            )
        if self.selected:
            if not self.selected.current():
                self.transition(Phase.BLOCKED, blocker="stale artifact")
                event("Artifact · Missing or replaced")
                return f"{self.selected.path} is missing or has changed. Which file should I use?"
            event("Artifact · Resolved from conversation")

    def working_context(self):
        data = {}
        if self.selected:
            data["selected_artifact"] = self.selected.context()
            data["working_directory"] = str(self.selected.folder)
        elif self.artifacts.recent:
            recent = [a for a in self.artifacts.recent if a.current()]
            if recent:
                data["working_directory"] = str(recent[0].folder)
                data["recent_artifacts"] = [a.context() for a in recent[:6]]
        if self.projects.selected:
            data["projects"] = self.projects.selected
        if self.resumed:
            data["last_failed_operation"] = self.failed
            data["completed_steps"] = [
                e.tool for e in self.evidence if e.outcome in {"completed", "verified"}
            ][-8:]
        return data

    def transition(self, phase, step="", blocker=""):
        if step:
            self.step = step
        if phase != self.phase or blocker != self.blocker:
            event(f"Task · {phase}" + (f" · {blocker}" if blocker else ""))
        self.phase, self.blocker = phase, blocker

    def record(self, server, tool, operation, outcome):
        self.evidence.append(ToolEvidence(server, tool, operation, outcome))
        if outcome in {"blocked", "failed", "interrupted", "unverified", "result_too_large"}:
            self.failed = tool
        elif outcome in {"completed", "verified"} and tool == self.failed:
            self.failed = ""
        if outcome == "pending":
            self.transition(Phase.APPROVAL, "await approval")
        elif outcome == "started":
            if operation == "verification":
                self.transition(Phase.VERIFYING, "verify change")
            else:
                self.transition(Phase.EXECUTING, operation)
        elif outcome in {"blocked", "failed", "interrupted", "unverified", "result_too_large"}:
            self.transition(Phase.BLOCKED, blocker=outcome)

    def finish(self, edits):
        if self.phase in {Phase.CANCELLED, Phase.APPROVAL}:
            return
        if self.options:
            self.transition(Phase.INFORMATION, "choose artifact")
            return
        if self.projects.pending:
            self.transition(Phase.INFORMATION, "choose project")
            return
        if edits and edits.completed_change and not edits.verified and not self.target.pending:
            self.target = Interview()
        if edits and (edits.verified or edits.completed_change):
            self.details = ""
            self.last_problem = ""
            self.question = ""
        if edits and (edits.problem or self.target.pending):
            self.last_problem = edits.answer or edits.problem
            self.question = edits.question
        if self.target.pending:
            self.transition(Phase.BLOCKED, "check again", "unverified")
        elif edits and edits.problem:
            self.transition(Phase.BLOCKED, "resolve blocker", edits.reason)
        elif self.target.server:
            self.transition(Phase.INFORMATION, "collect details")
        elif self.failed in MANAGED:
            self.transition(Phase.BLOCKED, blocker="operation failed")
        elif self.phase != Phase.BLOCKED:
            self.transition(Phase.COMPLETED, "finished")
            # Only failed objectives need their original request for a retry.
            if not requested(self.objective):
                self.objective = ""
        del self.evidence[:-64]


FOLLOWUP = re.compile(
    r"(?:(?:yes|yeah|yep|okay|ok|please)\s+)?(?:yes|yeah|yep|ok|okay|go ahead|"
    r"try again|retry|check(?: it)? again|recheck|verify|continue|resume|next(?: section)?|"
    r"section (?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)|"
    r"what do you mean|what happened|why|stop|cancel|never mind|pull it up)"
)
RESUME = re.compile(r"\b(back to|resume|continue|pick up|where were we)\b", re.IGNORECASE)
RETRY = re.compile(r"(?:(?:please|okay|ok|yes|yeah|yep) )*(?:try (?:(?:it|that) )?again|retry)\b")


def phrase(text):
    return " ".join(re.findall(r"\w+", text.casefold()))


def named_server(text, servers):
    return any(
        re.search(r"(?<!\w)" + re.escape(s) + r"(?!\w)", text, re.IGNORECASE) for s in servers
    )


class TaskBook:
    """One unfinished objective per eligible conversation. No approval is kept here."""

    def __init__(self):
        self.tasks = {}
        self.config = None

    def prune(self, store, settings, config):
        if settings.data is not self.config or not config.share_memory or not config.share_files:
            self.tasks.clear()
            self.config = settings.data
        if not self.tasks:
            return
        topics = {row["id"] for row in store.active_topics(config.sharing_mask)}
        for cid, state in list(self.tasks.items()):
            if (
                cid not in topics
                or state.phase == Phase.CANCELLED
                or (state.phase == Phase.COMPLETED and not state.retain)
            ):
                del self.tasks[cid]
                continue
            # Forgetting even one supporting turn invalidates the derived task.
            sources = store.rows(
                "SELECT recording FROM exchanges WHERE conversation_id=? AND (exposure & ~?)=0",
                cid,
                config.sharing_mask,
            )
            if not state.sources.issubset(row["recording"] for row in sources):
                del self.tasks[cid]

    def start(self, store, context, text, timing, config, servers):
        cid = context.topic["id"]
        shared = config.share_memory and config.share_files and not getattr(context, "skill", None)
        state = self.tasks.get(cid) if shared else None
        completed = state and state.phase == Phase.COMPLETED
        normal = phrase(text)
        retry = bool(state and state.phase == Phase.BLOCKED and RETRY.fullmatch(normal))
        resume = bool(
            state
            and (retry or state.options)
            and requested(state.objective)
            and not requested(text)
            and normal not in {"cancel", "stop", "never mind"}
        )
        if resume:
            state.resumed = True
            event("Task · Resuming original objective")
        elif state and (
            completed
            or requested(text)
            or (
                requested(state.objective)
                and normal
                not in {"why", "what happened", "what do you mean", "cancel", "stop", "never mind"}
            )
        ):
            state = state.next_task(text)
            self.tasks[cid] = state
            completed = True
        if requested(text) or resume:
            if not state:
                state = TaskState(text)
            state.sources.add(timing.recording.name)
            if shared:
                self.tasks[cid] = state
            if requested(state.objective) & {"open_resource", "start_process"}:
                event("Task · Open existing work")
                if answer := state.select_artifact(text):
                    return state, None, answer
            state.transition(Phase.PLANNING)
            return state, None, ""
        if (
            state
            and state.phase == Phase.BLOCKED
            and state.last_problem
            and normal in {"what happened", "what do you mean", "why"}
        ):
            return state, None, state.last_problem
        if state and normal in {"cancel", "stop", "never mind"}:
            state.transition(Phase.CANCELLED)
            self.tasks.pop(cid)
            return state, None, "I stopped that task. Any changes already made are still in place."
        chose_project = False
        if state and state.projects.pending:
            projects = state.projects
            if projects.answer(text):
                chose_project = True
                context.retry = {"request": projects.request, "project_selected": True}
                state.last_problem = ""
            elif len(normal.split()) <= 4 and "?" not in text:
                return state, None, projects.question()
            else:
                state = None
        if (
            state
            and state.question
            and (
                RETRY.fullmatch(normal)
                or normal
                in {"yes", "yeah", "yep", "ok", "okay", "please", "go ahead", "yes please"}
            )
        ):
            return state, None, state.question
        # Side questions run independently and can't inherit a pending edit.
        if (
            state
            and not chose_project
            and not completed
            and not FOLLOWUP.fullmatch(normal)
            and not RESUME.search(text)
            and (
                text.rstrip().endswith("?")
                and not EDIT.search(text)
                and not (state.target.path and state.target.path.casefold() in text.casefold())
            )
        ):
            state = None

        recovering = False
        if state is None:
            state = TaskState(text)
            if (
                shared
                and servers
                and RESUME.search(text)
                and context.session in {"resume", "continue"}
            ):
                # User messages can identify an objective. They can't prove a past operation.
                rows = store.rows(
                    """SELECT recording,user_text FROM exchanges WHERE conversation_id=?
                    AND recording!=? AND (exposure & ~?)=0 ORDER BY seq DESC LIMIT 64""",
                    cid,
                    timing.recording.name,
                    config.sharing_mask,
                )
                for row in rows:
                    request = row["user_text"]
                    if phrase(request) in {"stop", "cancel", "never mind"}:
                        break
                    if EDIT.search(request) and named_server(request, servers):
                        state.objective = request
                        state.sources.add(row["recording"])
                        Edits(state.target, request, servers)
                        recovering = True
                        break
                    if "section by section" in phrase(request):
                        state.target.sequential = True
                        state.sources.add(row["recording"])
        # A previous readback is optional. A new edit can use a different
        # integration, including one that creates resources without IDs.
        if state.target.server and EDIT.search(text) and named_server(text, servers):
            state.target = Interview()
            state.details = ""
            state.question = ""
        target = state.target
        handoff = bool(state.session and state.session != timing.device_session)
        if handoff:
            event("Task · connection changed · fresh evidence required")
            target.headings.clear()
        state.session = timing.device_session
        state.sources.add(timing.recording.name)
        edits = Edits(target, text, servers) if servers else None
        if edits:
            edits.inspect_only = not edits.requested and (
                recovering
                or bool(
                    target.server
                    and (
                        RESUME.search(text)
                        or normal.endswith("pull it up")
                        or re.search(
                            r"\b(did you|was it|what changed|has it been|show me|read back)\b",
                            normal,
                        )
                    )
                )
            )
            if edits.inspect_only:
                edits.details = False
                event("Task · inspecting current state")
            if (
                target.sequential
                and target.section
                and not target.pending
                and FOLLOWUP.fullmatch(normal)
                and ("section" in normal or normal == "next")
            ):
                return (
                    state,
                    edits,
                    f"The current section is {target.section}. What details should I enter?",
                )
            if edits.details and not FOLLOWUP.fullmatch(normal):
                state.details = text
            edits.input_details = state.details
        if shared and (cid not in self.tasks or self.tasks[cid] is state or target.server):
            self.tasks[cid] = state
        state.transition(Phase.PLANNING)
        return state, edits, ""
