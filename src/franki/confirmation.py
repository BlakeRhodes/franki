"""One-shot consent bound to the requesting chat or voice connection."""

import asyncio
import json
import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from time import monotonic

from franki import advisory, probes, settings_mcp
from franki.execution import launch_plan
from franki.mcp_forms import ApprovalForm
from franki.memory import MemoryStore
from franki.orchestration import Phase
from franki.policy import BUILTIN_SERVERS, Decision
from franki.shell import plan_command
from franki.skills import Activation, Bundle, SkillError
from franki.verification import limitation

WINDOW = 60
REPLY_GUIDANCE = "Say yes to approve, or say cancel."
CLARIFY = "I wasn't sure. " + REPLY_GUIDANCE
CANCELLED = "Cancelled. I didn't run the pending action."
CHANGED = "The target or permissions changed. Please ask again."
NO_PENDING = "There's no current request to confirm."


class Reply(StrEnum):
    APPROVE = "approve"
    DECLINE = "decline"
    UNCLEAR = "unclear"


def normalize_reply(text):
    # Whisper inserts pauses and sentence breaks. Preserve questions and
    # unexpected characters so they cannot disappear into an approval.
    text = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    return re.sub(r"[\s,.!…:;–—-]+", " ", text).strip()


def explicit_confirmation(text):
    return normalize_reply(text) in {"yes confirm", "yes confirmed", "always allow this tool"}


_STOP_WORDS = {
    "no",
    "nope",
    "nah",
    "not",
    "never",
    "nevermind",
    "don't",
    "dont",
    "cancel",
    "stop",
    "wait",
    "hold",
    "abort",
    "decline",
    "reject",
    "pause",
}
_ASSENT = {"yes", "yeah", "yep", "yup", "okay", "ok", "sure", "absolutely", "affirmative"}
_COURTESY = {"please", "franki", "frankie"}
_TARGET_VERBS = {
    ("settings", "install_skill"): {"install"},
    ("settings", "activate_skill"): {"activate"},
    ("settings", "read_files"): {"read"},
    ("computer", "delete"): {"delete", "remove"},
    ("computer", "write"): {"replace", "overwrite", "write", "save"},
    ("computer", "move"): {"move", "rename"},
    ("memory", "forget_memory"): {"forget"},
}


def interpret_reply(text: str, *, server=None, tool=None) -> Reply:
    """Understand short spoken replies locally. Never guess at a destructive action."""
    phrase = normalize_reply(text)
    if _STOP_WORDS.intersection(re.findall(r"[a-z']+", phrase)):
        return Reply.DECLINE
    if not re.fullmatch(r"[a-z' ]+", phrase):
        return Reply.UNCLEAR

    # Parse the entire reply, allowing a greeting, an assent, an instruction
    # and polite modifiers in combination. Unconsumed words require clarification.
    words = phrase.split()
    polite = "please" in words
    if words[-2:] == ["thank", "you"]:
        words = words[:-2]
    while words and words[-1] in _COURTESY | {"thanks"}:
        words.pop()
    while words and words[0] in _COURTESY | {"um", "uh"}:
        words.pop(0)
    assent = False
    while words and words[0] in _ASSENT:
        assent = True
        words.pop(0)
    if words[:1] == ["please"]:
        words.pop(0)
    if assent and not words:
        return Reply.APPROVE
    if words == ["do"] and (polite or assent):
        return Reply.APPROVE
    if words[:3] == ["go", "ahead", "and"]:
        words = words[3:]
    # A verb must match the pending action. A new target requires clarification.
    if (
        len(words) == 2
        and words[1] in {"it", "that"}
        and words[0] in _TARGET_VERBS.get((server, tool), ())
    ):
        return Reply.APPROVE
    if re.fullmatch(
        r"(?:let's )?do (?:it|that|so)|proceed|confirm|approve|confirmed"
        r"|go ahead|go for it|sounds good|i (?:confirm|approve)(?: (?:it|that))?",
        " ".join(words),
    ):
        return Reply.APPROVE
    return Reply.UNCLEAR


class PromptRequired(Exception):
    """Stop the provider loop before it can choose another tool."""


class ServerApprovalRequired(PromptRequired):
    """The server requested its own decision after local approval."""

    def __init__(self, form):
        super().__init__()
        self.form = form


class CannotConfirm(Exception):
    """A trustworthy target could not be established."""


async def details(box, server, tool, args):
    if server == "settings":
        try:
            state = settings_mcp.preview(box, tool, args)
            return state, settings_mcp.summary(state)
        except settings_mcp.INVALID:
            raise CannotConfirm from None
    if server == "computer":
        try:
            if tool == "verify_installation":
                state = probes.approval(args)
                return (
                    state,
                    f"Run this installation check in {state['working_directory']}. {state['command']}",
                )
            plan = launch_plan(args) if tool == "start_process" else plan_command(**args)
        except (ValueError, TypeError, OSError, RuntimeError):
            raise CannotConfirm from None
        if tool == "start_process":
            return plan.approval(), f"Start this process in {plan.folder}. {plan.command}"
        if not plan.destructive:
            raise CannotConfirm
        targets = list(plan.state["targets"])
        if plan.simple_delete and len(targets) == 1:
            path = Path(targets[0])
            location = "your home folder" if path.parent == Path.home() else str(path.parent)
            return plan.approval(), f"Permanently delete {path.name} from {location}"
        warning = "This can permanently delete files. " if plan.operation == "delete" else ""
        return plan.approval(), f"{warning}Run this command in {plan.folder}. {plan.command}"

    if server == "memory":
        if box.policy.classify(server, "read_memory") is not Decision.ALLOW:
            raise CannotConfirm
        result = json.loads(await box.confirmation_entry(args["memory_id"]))
        if not result.get("ok"):
            raise CannotConfirm
        entry = result["result"]
        if not entry.get("found"):
            raise CannotConfirm
        if args.get("remove_sources"):
            if args["remove_sources"] is not True or entry["kind"] != "conversation":
                raise CannotConfirm
            store = MemoryStore(box.database)
            try:
                sources = store.source(entry["id"])
                if not sources["files"]:
                    raise CannotConfirm
            except (OSError, ValueError):
                raise CannotConfirm from None
            finally:
                store.close()
            source = (
                "chat message"
                if sources["recording"].startswith("chat-")
                else "recording and transcript"
            )
            return {"entry": entry, "sources": sources}, (
                f"Permanently delete the original {source} and forget the "
                f"conversation about {entry['topic'][:80]}, ending in ID {entry['id'][-6:]}"
            )
        if entry["kind"] == "summary":
            raise CannotConfirm
        kind = "conversation" if entry["kind"] == "conversation" else "note"
        if entry.get("sources"):
            kind += f" and its {len(entry['sources'])} supporting exchanges"
        return (
            entry,
            f"Forget one whole {kind} about {entry['topic'][:80]}, ending in ID {entry['id'][-6:]}",
        )

    fields = []
    for key, value in args.items():
        if key in {"content", "text", "data", "body", "expectedContent", "expected_content"}:
            value = f"{len(str(value))} characters"
        fields.append(f"{key} {value}")
    summary = f"{server}, {tool.replace('_', ' ')}"
    if fields:
        summary += ". " + ", ".join(fields)
    return None, summary


@dataclass(frozen=True)
class Action:
    alias: str
    server: str
    tool: str
    arguments: str
    schema: str
    state: object
    summary: str
    form: ApprovalForm | None = None
    choice: str = "ALLOW_ONCE"

    # A server form can follow a local decision. Never apply a choice from one
    # prompt to the other, even when the option names coincide.
    prior_local_choice: str | None = None
    skill: dict | None = None
    advisory: bool = False

    @property
    def local_tool(self):
        return self.form is None and self.server not in BUILTIN_SERVERS

    @property
    def choices(self):
        if self.form:
            if self.advisory or self.skill:
                return {"ALLOW_ONCE": self.form.choices["ALLOW_ONCE"]}
            return self.form.choices
        if self.local_tool and not self.advisory and not self.skill:
            return {
                "ALLOW_ONCE": "Allow once",
                "ALLOW_TOOL_ALWAYS": "Always allow this tool on this host",
            }
        return {}

    @property
    def guidance(self):
        if self.local_tool and self.choices:
            return (
                "Say yes for this call, cancel, or always allow this tool "
                "to allow future calls on this host."
            )
        return REPLY_GUIDANCE

    @property
    def required_decision(self):
        if self.form and self.prior_local_choice is None:
            return Decision.ALLOW
        return Decision.CONFIRM

    @property
    def remember(self):
        local = self.choice if self.local_tool else self.prior_local_choice
        return local == "ALLOW_TOOL_ALWAYS"

    @property
    def prompt(self):
        ending = "" if self.summary.endswith("?") else "."
        return f"{self.summary}{ending} After I finish, you have {WINDOW} seconds. {self.guidance}"


class VoiceConfirmations:
    def __init__(self, settings, clock=monotonic):
        self.settings = settings
        self.clock = clock
        self.timer = None
        self.reset()

    def audit(self, action, confirmation, status):
        self.settings.audit.tool(
            action.server,
            action.tool,
            json.loads(action.arguments),
            session=getattr(self.original, "device_session", None),
            confirmation=confirmation,
            status=status,
            decision="confirm",
        )

    def reset(self, reason="cancelled"):
        if getattr(self, "action", None):
            if self.deadline is not None and self.clock() >= self.deadline:
                reason = "expired"
            self.audit(self.action, reason, "blocked")
            if task := getattr(getattr(self.original, "turn", None), "task", None):
                task.transition(Phase.CANCELLED, blocker="approval cancelled")
        if self.timer:
            self.timer.cancel()
        self.timer = None
        self.session = self.live = self.original = self.action = self.deadline = None
        self.phase_started = self.prompt_timing = None
        self.config = self.text = self.continuation = None
        self.reply = False

    def begin(self, session):
        pending = (
            self.valid()
            and self.deadline is not None
            and self.prompt_timing is None
            and not self.reply
            and self.session is session
        )
        if not pending:
            self.reset()
        self.session = session
        self.config = self.settings.data
        self.reply = pending
        self.live = self.text = None

    def captured(self, timing):
        self.live = timing

    def transcribed(self, timing, result):
        if timing is self.live:
            if result.get("status") == "completed" and result.get("text"):
                self.text = result["text"]
            elif result.get("status") == "no_speech" and self.reply and self.valid():
                # A silent button tap neither approves nor consumes the request.
                self.reply = False
                self.live = self.text = None
                self.audit(self.action, "no_speech", "awaiting_reply")
            else:
                self.reset()

    def fresh(self, timing, text):
        return (
            timing is not None
            and self.live is timing
            and self.session is not None
            and self.config is self.settings.data
            and self.text == text
        )

    def valid_deadline(self):
        return self.deadline is not None and self.clock() < self.deadline

    def valid(self):
        return (
            self.action is not None
            and self.config is self.settings.data
            and (self.deadline is None or self.clock() < self.deadline)
        )

    def public(self):
        if not self.valid():
            return None
        args = json.loads(self.action.arguments)
        detail = json.dumps(args, ensure_ascii=False)
        if isinstance(self.action.state, Bundle):
            detail = self.action.state.detail()
        elif isinstance(self.action.state, advisory.FileAccess):
            detail = "\n".join(args["files"])
        elif isinstance(self.action.state, Activation):
            detail = (
                f"{self.action.state.name} · {self.action.state.version} · no extra permissions"
            )
        elif self.action.server == "settings":
            detail = settings_mcp.summary(self.action.state)
        form = self.action.form
        if form:
            detail = f"Server request · {form.message}\n{detail}"
        prompt = (
            self.prompt_for(self.prompt_timing) or f"{self.action.summary}. {self.action.guidance}"
        )
        if getattr(self.original, "chat", False):
            prompt = form.question if form else self.action.summary
            if self.action.local_tool and self.action.choices:
                prompt = (
                    f"Allow franki to call {self.action.server}.{self.action.tool}? "
                    "Always allow covers future calls with different arguments."
                )
        if self.action.skill:
            detail = f"Skill {self.action.skill['name']}\n{detail}"
        choices = self.action.choices if self.original.chat else {}
        return {
            **({"choices": choices} if choices else {}),
            "recording": self.original.recording.name,
            "timestamp": self.phase_started,
            "tool": f"{self.action.server}.{self.action.tool}",
            "prompt": prompt,
            "detail": detail,
            "seconds_left": None
            if self.prompt_timing is not None
            else max(0, int(self.deadline - self.clock())),
        }

    def prompt_for(self, timing):
        if timing is None or timing is not self.prompt_timing or not self.valid():
            return None
        if timing is self.original:
            return self.action.prompt
        return f"I wasn't sure. {self.action.summary}. {self.action.guidance}"

    def playback(self, timing, text, played):
        expected = self.prompt_for(timing)
        if expected is None:
            return
        if not played or text != expected:
            self.reset("playback_failed")
            return
        self.presented(timing)

    def presented(self, timing):
        if self.prompt_timing is not timing or not self.valid():
            return
        self.prompt_timing = None
        if self.deadline is None:
            self.deadline = self.clock() + WINDOW
            self.timer = asyncio.get_running_loop().call_later(WINDOW, self.reset, "expired")
        self.phase_started = datetime.now(UTC).isoformat()
        self.audit(
            self.action, "waiting" if timing is self.original else "resumed", "awaiting_reply"
        )

    async def propose(self, box, alias, args, timing, text, *, form=None):
        if not self.fresh(timing, text) or self.action or self.reply:
            raise CannotConfirm
        server, tool, _ = box.routes[alias]
        schema = json.loads(box.schemas[alias])[1]
        if not set(schema.get("required", ())) <= args.keys():
            raise CannotConfirm
        if (
            schema.get("additionalProperties") is False
            and args.keys() - schema.get("properties", {}).keys()
        ):
            raise CannotConfirm
        state, summary = await details(box, server, tool, args)
        if not self.fresh(timing, text):
            raise CannotConfirm
        self.present_action(
            timing,
            Action(
                alias,
                server,
                tool,
                json.dumps(args),
                box.schemas[alias],
                state,
                summary,
                form,
                skill=getattr(box.policy, "skill", None),
                advisory=box.policy.intent != advisory.Intent.EXECUTE,
            ),
        )
        raise PromptRequired

    def offer(self, timing, state, skill=None):
        if isinstance(state, Activation):
            tool = "activate_skill"
            args = {"name": state.name}
            summary = (
                f"{state.name} is installed but inactive. Activate it in Restricted mode "
                "with no additional permissions?"
            )
            timing.event("skill", f"{state.name} · Restricted activation requested")
        else:
            tool = "read_files"
            paths = [str(path) for path, _ in state.files]
            args = {"files": paths}
            config = self.settings.response
            summary = (
                f"May I read {', '.join(paths)} once for this request? "
                f"I'll share the contents with the configured reply model, {config.provider} {config.model}"
            )
        self.present_action(
            timing,
            Action(
                "settings__" + tool,
                "settings",
                tool,
                json.dumps(args),
                "",
                state,
                summary,
                skill=skill,
            ),
        )

    def present_action(self, timing, action):
        if self.timer:
            self.timer.cancel()
        self.timer = self.deadline = None
        self.reply = False
        self.original = self.prompt_timing = timing
        self.phase_started = datetime.now(UTC).isoformat()
        summary = action.summary
        if form := action.form:
            summary = (
                f"{action.server}, {action.tool.replace('_', ' ')}. {form.message}. {form.question}"
            )
        if action.skill and not summary.startswith("Skill "):
            summary = f"Skill {action.skill['name']}. {summary}"
        if len(summary) > 360 and not isinstance(action.state, advisory.FileAccess):
            summary = f"{summary[:180]}. The full action is longer. Review it in the local interface first"
        self.action = replace(action, summary=summary)
        self.audit(
            self.action,
            "requested",
            "awaiting_display" if getattr(timing, "chat", False) else "awaiting_playback",
        )

    def remember_permission(self, action, box, timing, text):
        label = f"{action.server}.{action.tool}"
        try:
            if not self.fresh(timing, text):
                raise ValueError("The request changed.")
            url = box.policy.servers[action.server]["url"]
            self.settings.remember_tool(action.server, url, action.tool)
        except (OSError, ValueError):
            self.audit(action, "permission_save_failed", "failed")
            return f"I couldn’t save the permission for {label}."
        self.config = self.settings.data
        self.audit(action, "remembered", "saved")
        return f"I’ll allow future calls to {label} on this host."

    async def execute(self, registry, timing, text, result, *, activity=None, approved=None):
        # Claim the sole action synchronously. No provider participates in approval.
        action = self.action
        live_reply = (
            self.valid()
            and self.reply
            and self.deadline is not None
            and self.prompt_timing is None
            and timing is not self.original
            and self.fresh(timing, text)
        )
        reply = (
            interpret_reply(
                text,
                server=action.server,
                tool=action.state["operation"] if action.server == "computer" else action.tool,
            )
            if live_reply
            else Reply.DECLINE
        )
        if (
            live_reply
            and action.local_tool
            and action.choices
            and not timing.chat
            and normalize_reply(text) == "always allow this tool"
        ):
            action = replace(action, choice="ALLOW_TOOL_ALWAYS")
            reply = Reply.APPROVE
        if reply is Reply.UNCLEAR:
            # Consume this recording, not the frozen proposal. Wait for a new
            # playback acknowledgement without extending the original deadline.
            self.reply = False
            self.live = self.text = None
            self.prompt_timing = timing
            self.phase_started = datetime.now(UTC).isoformat()
            self.audit(action, "unclear", "awaiting_playback")
            result["confirmation"] = "clarify"
            return CLARIFY
        if reply is Reply.DECLINE:
            result["confirmation"] = "declined"
            self.reset()
            if action and isinstance(action.state, advisory.FileAccess):
                timing.event("inspection", "One-time read declined")
                return "I didn't read the files. I can't verify the implementation without access."
            if action and isinstance(action.state, Activation):
                timing.event("skill", "Restricted activation declined")
            return CANCELLED
        self.action = None
        if timing.feedback and timing.feedback.active is timing:
            timing.feedback.refresh()
        dispatched = False
        try:
            if isinstance(action.state, (Activation, advisory.FileAccess)):
                if approved is None or timing.turn is not self.original.turn:
                    return CHANGED
                if isinstance(action.state, Activation) and timing.data["origin"] == "background":
                    return CHANGED
                if action.skill and not self.settings.skills.verified(action.skill):
                    return CHANGED
                if not self.settings.audit.record(
                    "skills" if isinstance(action.state, Activation) else "computer",
                    action.tool,
                    decision="approved",
                    status="started",
                ):
                    return "Security log unavailable. Nothing ran."
                if not self.valid_deadline() or not self.fresh(timing, text):
                    return CHANGED
                if isinstance(action.state, Activation):
                    try:
                        skill = self.settings.skills.activate(action.state, self.valid_deadline)
                    except (OSError, SkillError):
                        timing.event("skill", "Activation invalidated")
                        return "The skill or review changed. Check the Skills tab."
                    timing.event("skill", f"{skill['name']} · activated Restricted · zero grants")
                    approved["skill"] = skill
                else:
                    if not self.settings.response.share_files or not self.settings.computer_enabled:
                        return CHANGED
                    try:
                        files = action.state.read()
                    except advisory.READ_ERRORS as error:
                        timing.event("inspection", "One-time read invalidated")
                        return advisory.obstacle(error)
                    if not self.valid_deadline():
                        return CHANGED
                    timing.event("inspection", f"One-time read completed · {len(files)} files")
                    approved["files"] = files
                dispatched = True
                self.audit(action, "approved", "completed")
                return ""
            if isinstance(action.state, Bundle):
                # Only a direct, live skill request can stage these exact bytes.
                dispatched = True
                try:
                    answer = self.settings.skills.install(action.state)
                except (SkillError, OSError) as error:
                    self.audit(action, "approved", "failed")
                    return (
                        str(error) if isinstance(error, SkillError) else "Could not save the skill."
                    )
                self.audit(action, "approved", "completed")
                return answer
            if action.skill:
                registry.policy.skill = action.skill
                if not self.settings.skills.verified(action.skill):
                    return CHANGED
            async with registry.open() as box:
                result["tools_used"] = box.trace
                result["tool_errors"] = box.errors
                route = box.routes.get(action.alias)
                if (
                    not route
                    or route[:2] != (action.server, action.tool)
                    or box.schemas[action.alias] != action.schema
                ):
                    return CHANGED
                args = json.loads(action.arguments)
                if (
                    action.tool in {"start_process", "verify_installation"}
                    and action.server == "computer"
                ):
                    box.request = box.task.objective
                if box.authorize(action.server, action.tool, args) is not action.required_decision:
                    return CHANGED
                state, _ = await details(box, action.server, action.tool, args)
                if (
                    state != action.state
                    or json.dumps(args) != action.arguments
                    or not self.fresh(timing, text)
                    or self.clock() >= self.deadline
                ):
                    return CHANGED

                def still_approved():
                    return (
                        self.fresh(timing, text)
                        and self.deadline is not None
                        and self.clock() < self.deadline
                    )

                box.is_current = still_approved
                dispatched = True
                output = json.loads(await box.execute_confirmed(action))
                if not output.get("ok") and action.server == "computer":
                    result["status"] = "partial"
                if output.get("ok") and action.remember:
                    result["permission_notice"] = self.remember_permission(
                        action, box, timing, text
                    )
                if activity is not None:
                    activity.extend(box.activity)
                if box.edits and box.edits.answer:
                    return box.edits.answer
                if (
                    approved is not None
                    and action.server != "settings"
                    and output.get("ok")
                    and self.fresh(timing, text)
                    and not box.policy.local_only(action.server, action.tool)
                ):
                    approved.update(output)
                return outcome(action, output)
        except ServerApprovalRequired as request:
            if (
                not self.fresh(timing, text)
                or self.deadline is None
                or self.clock() >= self.deadline
            ):
                return CHANGED
            self.present_action(
                timing,
                replace(
                    action, form=request.form, prior_local_choice=action.choice, choice="ALLOW_ONCE"
                ),
            )
            result["confirmation"] = "requested"
            return "The server also requests approval."
        except Exception:  # noqa: BLE001 - never retry ambiguous completion
            return "I couldn't verify completion. Check the result before trying again."
        finally:
            if not dispatched:
                self.audit(action, "changed", "blocked")
                if task := getattr(getattr(timing, "turn", None), "task", None):
                    task.transition(Phase.BLOCKED, blocker="approval invalidated")
            if self.live is timing and self.action is None:
                session = self.session
                self.reset()
                if approved:
                    # Only the original request continues. Re-arm the channel for a *new* proposal.
                    self.session, self.live, self.text = session, timing, text
                    self.config = self.settings.data


def outcome(action, output):
    data = output.get("result")
    if not output.get("ok"):
        if output.get("reason"):
            return output["error"]
        if output.get("failure_detail"):
            return output["failure_detail"]
        if isinstance(data, dict) and data.get("timed_out"):
            return "The command timed out. Check for partial changes before retrying."
        return "The action failed. Check for partial changes before retrying."
    if action.server == "settings":
        if not data["after"]:
            return "Those settings were already in effect."
        return f"I saved the {data['group'].replace('_', ' ')} settings. Effective {data['effective']}."
    if action.server == "memory":
        if data.get("sources_removed"):
            return "I forgot the conversation and removed its original source files."
        return "I forgot that entry." if data.get("deleted") else "I couldn't find that entry."
    if action.server == "computer":
        if action.tool == "verify_installation":
            return data["summary"]
        if problem := limitation(data.get("verification", {})):
            return problem
        if data.get("removed") and action.state["operation"] == "delete":
            return "I deleted the file." if len(data["removed"]) == 1 else "I deleted the files."
        if data.get("created") and data.get("removed") and action.state["operation"] == "move":
            return "I moved the file."
        if data.get("modified") and action.state["operation"] == "write":
            return "I saved the file."
        return "The command completed."
    return f"{action.server} completed {action.tool.replace('_', ' ')}."
