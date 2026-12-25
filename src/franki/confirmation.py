"""One-shot spoken consent bound to live capture and acknowledged playback."""

import asyncio
import json
import re
import shlex
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from time import monotonic

from franki.host_worker import Workspace
from franki.memory import MemoryStore
from franki.policy import Decision

WINDOW = 60
CANCELLED = "Cancelled. I didn't run the pending action."
CHANGED = "The target or permissions changed. Please ask again."
NO_PENDING = "There's no current request to confirm."


def affirmative(text):
    return bool(re.fullmatch(r"yes[, ]+confirm[.!]?", text.strip(), re.IGNORECASE))


class PromptRequired(Exception):
    """Stop the provider loop before it can choose another tool."""


class CannotConfirm(Exception):
    """A trustworthy target could not be established."""


def command_details(args, data_dir):
    command = args["command"]
    workspace = Workspace(data_dir=data_dir)
    folder = workspace.path(args.get("working_directory", "."))
    if not command.strip() or not folder.is_dir():
        raise CannotConfirm
    args["working_directory"] = str(folder)
    try:
        words = shlex.split(command)
    except ValueError:
        raise CannotConfirm from None
    if not words or any(Path(word).name in {"sudo", "su", "pkexec", "doas"} for word in words):
        raise CannotConfirm
    try:
        with workspace.command_inputs(folder) as (_, _, state):
            return (
                state,
                f"Run in {folder} with read-only inputs and save new files and folders: {command}",
            )
    except (ValueError, OSError):
        raise CannotConfirm from None


async def details(box, server, tool, args):
    if server == "computer":
        if tool == "run_command":
            return await asyncio.to_thread(command_details, args, box.policy.data_dir)
        path = Path(args["path"])
        workspace = Workspace(data_dir=box.policy.data_dir)
        destination = (
            Path(args["destination"])
            if tool == "move_file"
            else path
            if tool == "write_file"
            else None
        )
        state = workspace.file_state(path, destination)
        exists = state["file"] is not None
        if tool in {"move_file", "trash_file"}:
            if not exists:
                raise CannotConfirm
            if tool == "trash_file":
                return state, f"Move {path} to Franki's recoverable trash"
            if workspace.metadata(destination) is not None:
                raise CannotConfirm
            return state, f"Move {path} to {destination}"
        if tool == "read_file":
            if not exists:
                raise CannotConfirm
            return state, f"Read {path} aloud, up to 500 characters"
        if tool != "write_file" or exists != ("expected_content" in args):
            raise CannotConfirm
        verb = "Replace" if exists else "Create"
        return state, f"{verb} {path} with {len(args['content'])} characters"

    async def inspect(name, parameters, *, missing_ok=False):
        if box.policy.classify(server, name) is not Decision.ALLOW:
            raise CannotConfirm
        value = json.loads(await box.call(f"{server}__{name}", parameters))
        if not value.get("ok"):
            error = value.get("result")
            if (
                missing_ok
                and isinstance(error, dict)
                and error.get("errorCode") == "file_not_found"
            ):
                return None
            raise CannotConfirm
        return value["result"]

    if server == "memory":
        entry = await inspect("read_memory", {"memory_id": args["memory_id"]})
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
            return {"entry": entry, "sources": sources}, (
                "Permanently delete the original recording and transcript and forget the "
                f"conversation about {entry['topic'][:80]}, ending in ID {entry['id'][-6:]}"
            )
        kind = "conversation" if entry["kind"] == "conversation" else "note"
        return (
            entry,
            f"Forget one whole {kind} about {entry['topic'][:80]}, ending in ID {entry['id'][-6:]}",
        )

    state = None
    target = ""
    if server == "obsidian":
        if tool.endswith("_active_file"):
            state = await inspect("get_active_file", {"format": "json"})
            if not isinstance(state, dict) or not state.get("path"):
                raise CannotConfirm
            target = str(state["path"])
        elif tool in {"rename_tag", "search_and_replace", "delete_vault_directory"}:
            directory = args["path"] if tool == "delete_vault_directory" else ""
            listing = await inspect("list_vault_files", {"directory": directory, "limit": 10000})
            if isinstance(listing, dict) and listing.get("truncated"):
                raise CannotConfirm
            state = listing
            target = (
                "in the specified scope" if directory or args.get("scope") else "across the vault"
            )
        elif tool in {
            "get_or_create_daily_note",
            "get_or_create_periodic_note",
            "append_to_periodic_note",
        }:
            args.setdefault("date", date.today().isoformat())
        elif "path" in args or tool == "rename_vault_file":
            path = args.get("path", args.get("from"))
            if tool in {
                "create_vault_file",
                "create_vault_directory",
                "create_vault_binary_file",
                "append_to_vault_file",
                "add_canvas_node",
            }:
                state = await inspect("get_file_info", {"path": path}, missing_ok=True)
                target = "existing file" if state else "new path"
            else:
                state = await inspect("get_file_info", {"path": path})
                if tool == "rename_vault_file":
                    destination = await inspect(
                        "get_file_info", {"path": args["to"]}, missing_ok=True
                    )
                    if destination is not None:
                        raise CannotConfirm
    fields = []
    for key, value in args.items():
        if key in {"expectedContent", "expected_content"}:
            continue
        if key in {"content", "text", "data"}:
            value = f"{len(str(value))} characters"
        fields.append(f"{key} {value}")
    return state, f"{server}, {tool.replace('_', ' ')} {target}. " + ", ".join(fields)


@dataclass(frozen=True)
class Action:
    alias: str
    server: str
    tool: str
    arguments: str
    schema: str
    state: object
    prompt: str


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
        if self.timer:
            self.timer.cancel()
        self.timer = None
        self.session = self.live = self.original = self.action = self.deadline = None
        self.config = self.text = None
        self.reply = False

    def begin(self, session):
        pending = (
            self.valid()
            and self.deadline is not None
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
        command = args.get("command") if self.action.server == "computer" else None
        detail = (
            f"Working directory: {args['working_directory']}\n{command}"
            if command
            else json.dumps(
                {k: v for k, v in args.items() if k not in {"expected_content", "expectedContent"}},
                ensure_ascii=False,
                indent=2,
            )
        )
        return {
            "recording": self.original.recording.name,
            "prompt": self.action.prompt,
            "detail": detail,
            "seconds_left": None
            if self.deadline is None
            else max(0, int(self.deadline - self.clock())),
        }

    def playback(self, timing, text, played):
        if timing is not self.original or not self.valid() or self.deadline is not None:
            return
        if not played or text != self.action.prompt:
            self.reset("playback_failed")
            return
        self.deadline = self.clock() + WINDOW
        self.timer = asyncio.get_running_loop().call_later(WINDOW, self.reset, "expired")

    async def propose(self, box, alias, args, timing, text):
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
        if len(summary) > 360:
            summary = f"{summary[:180]}. The full action is longer. Review it in the local interface first"
        prompt = (
            f"{summary}. To proceed, say yes, confirm within sixty seconds. Otherwise say cancel."
        )
        self.original = timing
        self.action = Action(
            alias, server, tool, json.dumps(args), box.schemas[alias], state, prompt
        )
        self.audit(self.action, "requested", "awaiting_playback")
        raise PromptRequired

    async def execute(self, registry, timing, text, result):
        # Claim the sole action synchronously. No provider participates in approval.
        action = self.action
        approved = (
            self.valid()
            and self.reply
            and self.deadline is not None
            and timing is not self.original
            and self.fresh(timing, text)
            and affirmative(text)
        )
        self.action = None
        if not approved:
            if action:
                self.audit(
                    action,
                    "expired"
                    if self.deadline is not None and self.clock() >= self.deadline
                    else "cancelled",
                    "blocked",
                )
            self.reset()
            return CANCELLED
        dispatched = False
        try:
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
                if box.policy.authorize(action.server, action.tool, args) is not Decision.CONFIRM:
                    return CHANGED
                state, _ = await details(box, action.server, action.tool, args)
                if (
                    state != action.state
                    or json.dumps(args) != action.arguments
                    or not self.fresh(timing, text)
                    or self.clock() >= self.deadline
                ):
                    return CHANGED
                dispatched = True
                output = json.loads(await box.execute_confirmed(action))
                return outcome(action, output)
        except Exception:  # noqa: BLE001 - never retry ambiguous completion
            return "I couldn't verify completion. Check the result before trying again."
        finally:
            if not dispatched:
                self.audit(action, "changed", "blocked")
            if self.live is timing:
                self.reset()


def outcome(action, output):
    data = output.get("result")
    if not output.get("ok"):
        if isinstance(data, dict) and data.get("timed_out"):
            return "The command timed out. Check for partial changes before retrying."
        return "The action failed. Check for partial changes before retrying."
    if action.server == "memory":
        if data.get("sources_removed"):
            return "I forgot the conversation and removed the original recording and transcript."
        return "I forgot that entry." if data.get("deleted") else "I couldn't find that entry."
    if action.server == "computer":
        if action.tool == "move_file":
            return "I moved the file."
        if action.tool == "trash_file":
            return "I moved the file to Franki's trash."
        if action.tool == "write_file":
            return "I saved the file."
        if action.tool == "run_command":
            return "The command completed. " + data.get("stdout", "").strip()[:500]
        return data["content"][:500] or "The file is empty."
    return f"{action.server} completed {action.tool.replace('_', ' ')}."
