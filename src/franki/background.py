"""Explicit, host-owned requests. Only the original live input can enqueue a task."""

import asyncio
import re
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import uuid4

from franki import advisory
from franki.agent import ResponseError
from franki.capabilities import Capabilities
from franki.confirmation import CHANGED, CannotConfirm, PromptRequired, VoiceConfirmations
from franki.conversation import TopicContext
from franki.image_tools import bind_images
from franki.mcp_tools import LocalReply
from franki.memory import SKILL_OUTPUT
from franki.orchestration import TaskState
from franki.resources import digest
from franki.retrieval import History, recent_history
from franki.timing import TurnTiming, current
from franki.turns import LiveTurn

ADDRESS = re.compile(r"^(?:(?:hey|hi|okay|ok)[, ]+)?frankie?\b[,.! ]+", re.IGNORECASE)
POLITE = r"(?:please )?(?:(?:can|could|would) you (?:please )?)?"
PREFIX = re.compile(
    rf"^(?:/background(?=\s|$)|{POLITE}"
    r"(?:(?:run|do|work on) (?:this |the following )?in (?:the )?background\b"
    r"|in the background\b(?! of\b)"
    r"|(?:start|run|queue|create|launch) (?:a )?background task\b"
    r"(?: (?:to|(?:that|which)(?: will| can)?)\b)?"
    r"|background task(?=[:,])))"
    r"[\s,:.?!]*",
    re.IGNORECASE,
)
SUFFIX = re.compile(
    rf"^{POLITE}"
    r"(?P<task>(?:research|find|look up|check|review|run|build|write|create|prepare|compare|"
    r"investigate|analy[sz]e|summari[sz]e|search|calculate|test|update|generate|draw|paint|read|"
    r"/skill|use (?:the )?[\w -]+ skill|work on|do|list|count|make|draft|compile|process|monitor)\s+.+?)"
    r"[, ]+in (?:the )?background(?:,? please)?[.!?]*$",
    re.IGNORECASE | re.DOTALL,
)
NUMBERS = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
]
ACTIVE = ("queued", "running", "awaiting approval")
SELECT = """SELECT b.*, e.user_text, e.assistant_text, e.seq, e.created_at, e.exposure,
    e.conversation_id FROM background_tasks b JOIN exchanges e USING(recording)"""
INTERRUPTED = "Interrupted after a possible change. Check the outcome before requesting it again."


def command(text):
    """Match complete user commands, never a model suggestion, history or elapsed time."""
    text = ADDRESS.sub("", text.strip())
    words = text.lower().rstrip(".?!")
    if words in {
        "list tasks",
        "list background tasks",
        "show background tasks",
        "show my tasks",
        "what are you working on",
        "what background tasks are running",
        "/tasks",
    }:
        return "list", None
    match = re.fullmatch(
        r"(?:please )?(?:(cancel|stop|check|show|read|status of|result of|what is the status of) )?"
        r"(?:background )?task (?:number |#)?([0-9]{1,18}|[a-z]+)",
        words,
    )
    if match:
        action, number = match.groups()
        if number.isdigit() or number in NUMBERS:
            return (
                "cancel" if action in ("stop", "cancel") else "show",
                int(number) if number.isdigit() else NUMBERS.index(number),
            )
    if prefix := PREFIX.match(text):
        objective = text[prefix.end() :].strip()
        if re.search(r"\b(?:that|which)\s*$", prefix[0], re.IGNORECASE):
            # Convert a relative clause to an instruction without altering the target.
            objective = re.sub(
                r"^(update|check|find|create|run|review|compare|list|download|install|write|read)s\b",
                r"\1",
                objective,
                flags=re.IGNORECASE,
            )
        return "start", objective
    if suffix := SUFFIX.fullmatch(text):
        task = suffix["task"]
        if not re.search(
            r"\b(?:not|never|don['’]t|do not)\b|\b(?:running|playing|is|are|runs|happens)$",
            task,
            re.IGNORECASE,
        ):
            return "start", task
    return None


def configuration(settings):
    # Do not copy credentials or a provider conversation into a checkpoint.
    return digest(
        {
            k: settings.data.get(k)
            for k in (
                "response",
                "images",
                "mcp_servers",
                "computer_enabled",
                "strict_computer_approvals",
                "web_search",
                "semantic",
                "feature_flags",
                "disabled_skills",
                "skill_reviews",
            )
        }
    )


class BackgroundTasks:
    def __init__(self, worker, fit_history):
        self.worker = worker
        self.fit_history = fit_history
        self.settings = worker.settings
        self.store = worker.conversations.store
        self.jobs = {}
        self.slot = asyncio.Semaphore(1)

    def update(self, sql, *args):
        with self.store.connection as db:
            return db.execute(sql, args)

    def start(self):
        for row in self.store.rows(
            SELECT + " WHERE status IN ('queued','running','awaiting approval') ORDER BY id"
        ):
            if row["dispatched"]:
                self.finish(row, "interrupted", INTERRUPTED)
            else:
                self.launch(row)

    async def close(self):
        runners = [job.runner for job in self.jobs.values()]
        for runner in runners:
            runner.cancel()
        await asyncio.gather(*runners, return_exceptions=True)

    def launch(self, row):
        number = row["id"]
        self.status(number, "queued")
        parsed = command(row["user_text"])
        if not parsed or parsed[0] != "start" or not parsed[1]:
            self.finish(row, "interrupted", "Could not restore this request. Please ask again.")
            return
        job = self.jobs[number] = BackgroundTurn(self, row, parsed[1])
        job.runner = asyncio.create_task(job.run())

        def finished(runner):
            self.jobs.pop(number, None)
            if not runner.cancelled() and runner.exception() is not None:
                self.settings.audit.record("service", "background", status="failed")

        job.runner.add_done_callback(finished)

    def status(self, number, status):
        self.update("UPDATE background_tasks SET status=? WHERE id=?", status, number)

    def finish(self, row, status, answer, *, activity=None, exposure=0):
        if not self.store.one("SELECT 1 FROM background_tasks WHERE id=?", row["id"]):
            return
        topic = self.store.one("SELECT * FROM conversations WHERE id=?", row["conversation_id"])
        self.store.archive_turn(
            topic,
            row["recording"],
            row["user_text"],
            f"Task {row['id']} · {status}\n{answer}",
            exposure=row["exposure"] | exposure,
            activity=activity,
            background_status=status,
        )

    def lookup(self, recording):
        return self.store.one("SELECT id,status FROM background_tasks WHERE recording=?", recording)

    def submit(self, recording):
        number = self.update(
            "INSERT INTO background_tasks(recording,status,configuration) VALUES(?,'queued',?)",
            recording,
            configuration(self.settings),
        ).lastrowid
        self.launch(self.store.one(SELECT + " WHERE b.id=?", number))
        return f"Queued background task {number}. Ask “Check task {number}” or open the Tasks tab."

    def cancel(self, number):
        job = self.jobs.get(number)
        if not job or not job.active():
            raise ValueError
        job.superseded = True
        self.finish(job.row, "cancelled", "Already dispatched actions may still finish.")
        job.runner.cancel()

    def control(self, action, number):
        if action == "list":
            rows = self.store.rows(
                """SELECT id,status FROM background_tasks
                ORDER BY (status IN ('queued','running','awaiting approval')) DESC,id DESC LIMIT 10"""
            )
            return (
                ". ".join(f"Task {r['id']} is {r['status']}" for r in rows)
                or "No background tasks."
            )
        row = self.store.one(SELECT + " WHERE b.id=?", number)
        if not row:
            return f"I couldn't find task {number}."
        if action == "cancel" and row["status"] in ACTIVE:
            self.cancel(number)
            return f"Cancelled task {number}. Already dispatched actions may still finish."
        message = f"Task {number} is {row['status']}."
        if row["status"] == "running" and number in self.jobs:
            return message + " " + self.jobs[number].progress()
        if row["status"] == "awaiting approval":
            return message + " Open the Tasks tab to review it."
        config = self.settings.response
        if (
            row["assistant_text"]
            and config.share_memory
            and not row["exposure"] & ~(config.sharing_mask | SKILL_OUTPUT)
        ):
            answer = row["assistant_text"]
            if len(answer) > 3000:
                return answer[:2950] + "… Open the Tasks tab for the full result."
            return answer
        return message

    def summary(self):
        return self.store.one("""SELECT count(*) total, coalesce(sum(status IN
            ('queued','running')),0) busy, coalesce(sum(status='awaiting approval'),0) waiting,
            max(id) latest, status latest_status FROM background_tasks""")

    def request(self, body):
        if not body:
            return {
                "tasks": self.store.rows("""SELECT b.id,b.status,e.created_at,
                substr(e.user_text,1,120) request FROM background_tasks b JOIN exchanges e USING(recording)
                ORDER BY (b.status IN ('queued','running','awaiting approval')) DESC,b.id DESC LIMIT 50""")
            }
        number = body.get("id")
        if type(number) is not int or not 0 < number < 2**63:
            raise ValueError
        row = self.store.one(SELECT + " WHERE b.id=?", number)
        if not row:
            raise ValueError
        if set(body) == {"id"}:
            job = self.jobs.get(number)
            return {
                "progress": job.progress() if job and row["status"] == "running" else "",
                "id": number,
                "request": row["user_text"],
                "status": row["status"],
                "answer": row["assistant_text"],
                "images": self.worker.images.refs(row["recording"], "assistant"),
            }
        if set(body) == {"id", "cancel"} and body["cancel"] is True:
            self.cancel(number)
            return {}
        job = self.jobs.get(number)
        if (
            not job
            or not job.future
            or job.future.done()
            or not job.valid()
            or not job.prompts.valid()
        ):
            raise ValueError
        if set(body) == {"id", "review"} and body["review"] is True:
            if job.prompts.prompt_timing:
                job.prompts.presented(job.timing)
            return {"token": job.token, "approval": job.prompts.public()}
        if (
            set(body) != {"id", "token", "choice"}
            or body["token"] != job.token
            or job.prompts.deadline is None
            or not isinstance(body["choice"], str)
            or body["choice"] not in (job.prompts.action.choices or {"ALLOW_ONCE"})
            or body["choice"] == "DENY_ONCE"
        ):
            raise ValueError
        self.status(number, "queued")
        job.future.set_result(body["choice"])
        return {}


class BackgroundTurn(LiveTurn):
    """Share path locks with live turns, never their session, consent or audio."""

    def __init__(self, queue, row, text):
        super().__init__(queue.worker.turns)
        self.queue, self.row = queue, row
        self.number = row["id"]
        self.text = text
        parent = current.get()
        self.request_log = parent if parent and parent.recording.name == row["recording"] else None
        self.task = TaskState(self.text)
        self.prompts = VoiceConfirmations(queue.settings)
        self.future = None
        self.activity = []
        self.exposure = 0

    def progress(self):
        if not self.task.evidence:
            return "Preparing the request and waiting for the model."
        latest = self.task.evidence[-1]
        return f"Latest tool · {latest.server}.{latest.tool} · {latest.outcome}"

    def active(self):
        return not self.superseded and bool(
            self.queue.store.one(
                "SELECT 1 FROM background_tasks WHERE id=? AND status IN ('queued','running','awaiting approval')",
                self.number,
            )
        )

    def valid(self):
        return self.active() and self.row["configuration"] == configuration(self.queue.settings)

    @asynccontextmanager
    async def dispatch(self, server, tool, arguments, *, read_only=False):
        async with super().dispatch(server, tool, arguments, read_only=read_only):
            if self.in_flight:
                # Commit before handing a potentially mutating call to an external process.
                self.queue.update(
                    "UPDATE background_tasks SET dispatched=1 WHERE id=?", self.number
                )
            yield

    def build_context(self):
        row, store = self.row, self.queue.store
        window = History()
        if self.config.share_memory and (not self.skill or "memory.read" in self.skill["grants"]):
            # Later messages (including cancellations) must never become task instructions.
            rows = store.rows(
                """SELECT *,1 recent FROM exchanges WHERE conversation_id=? AND seq<?
                AND user_text!='' AND assistant_text!='' AND (exposure & ~?)=0
                ORDER BY seq DESC LIMIT 12""",
                row["conversation_id"],
                row["seq"],
                self.config.sharing_mask,
            )
            window = recent_history(rows, share_files=self.config.share_files)
        return TopicContext({"id": row["conversation_id"]}, window, "background", skill=self.skill)

    def new_timing(self, text):
        path = self.queue.worker.directory / "recordings" / self.row["recording"]
        self.timing = TurnTiming(path, "background")
        self.timing.chat = True
        self.timing.request_log = self.request_log
        self.timing.turn = self
        current.set(self.timing)
        self.prompts.begin(self)
        self.prompts.captured(self.timing)
        self.prompts.transcribed(self.timing, {"status": "completed", "text": text})

    async def approval(self):
        self.queue.status(self.number, "awaiting approval")
        self.future = asyncio.get_running_loop().create_future()
        self.token = uuid4().hex
        while self.valid() and self.prompts.valid():
            done, _ = await asyncio.wait([self.future], timeout=1)
            if done:
                return self.future.result()
        raise ResponseError("Approval expired or settings changed. No approval was applied.")

    async def step(self, choice):
        worker = self.queue.worker
        registry = worker.registry()
        if not choice:
            self.new_timing(self.text)
            prior = advisory.previous(
                self.queue.store, self.row["conversation_id"], self.row["recording"], self.config
            )
            self.intent = advisory.classify(self.text, prior)
            if advisory.MATCH.search(self.text):
                self.exposure |= SKILL_OUTPUT
                return await worker.evaluate_previous(self.text, self.config, prior)
            previous = None
            if advisory.FOLLOWUP.search(self.text):
                if not prior:
                    raise ResponseError("Which installed skill should I use?")
                previous = prior["request"]
            self.skill = await worker.select_skill(self.text, self.config, previous=previous)
            self.context = self.build_context()
        registry.policy.intent = self.intent
        if self.skill:
            registry.policy.skill = self.skill
            self.exposure |= SKILL_OUTPUT
        approved = {}
        if choice:
            if not self.prompts.valid():
                raise ResponseError("The approval expired. Please request the task again.")
            reading = isinstance(self.prompts.action.state, advisory.FileAccess)
            self.prompts.action = replace(self.prompts.action, choice=choice)
            self.new_timing("Yes")
            result = {}
            answer = await self.prompts.execute(
                registry,
                self.timing,
                "Yes",
                result,
                activity=self.activity,
                approved=approved if self.continuation or reading else None,
            )
            if answer == CHANGED or result.get("confirmation") == "declined":
                raise ResponseError(answer)
            if result.get("confirmation") == "requested":
                return None
            if notice := result.get("permission_notice"):
                self.notice = notice
                self.row["configuration"] = configuration(self.queue.settings)
            if not approved:
                if reading or (result.get("tools_used") and not result["tools_used"][-1].get("ok")):
                    raise ResponseError(answer)
                return answer
            if reading:
                self.context.evidence = approved.pop("files")
        else:
            try:
                scope = advisory.scope(
                    self.queue.settings,
                    self.queue.store,
                    self.context,
                    self.row["recording"],
                    self.text,
                    self.intent,
                )
            except advisory.READ_ERRORS as error:
                advisory.diagnostic(advisory.obstacle(error))
                raise ResponseError(advisory.obstacle(error)) from None
            if scope:
                self.prompts.offer(self.timing, scope, self.skill)
                return None
        registry.policy.local_evidence = bool(self.context.evidence)

        async def propose(box, alias, args, *, form=None):
            await self.prompts.propose(box, alias, args, self.timing, self.prompts.text, form=form)

        async with registry.open(propose=propose, is_current=self.valid) as box:
            box.request = self.text
            bind_images(box, worker.images, self, self.row["recording"], self.context, self.config)
            if any(self.flags.public().values()) or self.queue.settings.web_search.get("server"):
                Capabilities(box, self.flags, self.text)
            try:
                if self.continuation:
                    return await worker.client.generate(
                        self.continuation.text,
                        self.config,
                        toolbox=box,
                        continuation=self.continuation,
                        approved=approved,
                    )
                context = self.context
                await self.queue.fit_history(context, self.text, self.config, box)
                if not self.valid():
                    raise CannotConfirm
                return await worker.client.generate(
                    context.prompt(self.text), self.config, history=context.history, toolbox=box
                )
            except PromptRequired:
                self.continuation = getattr(box, "continuation", None)
                return None
            except LocalReply as reply:
                self.exposure |= reply.exposure
                return reply.answer
            finally:
                self.activity.extend(box.activity)

    async def run(self):
        self.continuation = self.notice = choice = None
        self.config = self.queue.settings.response
        try:
            while self.active():
                async with self.queue.slot:
                    if not self.valid() or not self.config.ready:
                        raise ResponseError("Configuration changed. Request the task again.")
                    self.queue.status(self.number, "running")
                    answer = await self.step(choice)
                if answer is not None:
                    if self.notice:
                        answer += "\n\n" + self.notice
                    self.queue.worker._check_size(answer)
                    if self.active():
                        self.queue.finish(
                            self.row,
                            "partial" if self.timing.usage.reason else "completed",
                            answer,
                            activity=self.activity,
                            exposure=self.exposure,
                        )
                    return
                choice = await self.approval()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - Keep other tasks running and provider data private.
            if self.active():
                error = (
                    str(exc)
                    if isinstance(exc, ResponseError)
                    else "Task failed." + (" Check for partial changes." if self.effects else "")
                )
                self.queue.finish(self.row, "failed", error)
                self.queue.settings.audit.record("service", "background", status="failed")
        finally:
            self.prompts.reset()
