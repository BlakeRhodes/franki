"""Per-task execution limits and ephemeral evidence of progress."""

import hashlib
import json
from collections import Counter
from dataclasses import asdict, dataclass, replace
from time import perf_counter

from langchain_core.messages.ai import UsageMetadata, add_usage


@dataclass(frozen=True)
class TaskLimits:
    foreground_models: int = 8
    foreground_tools: int = 12
    foreground_seconds: int = 180
    background_models: int = 32
    background_tools: int = 48
    background_seconds: int = 3600
    max_models: int = 128
    max_tools: int = 256
    model_extension: int = 16
    tool_extension: int = 32
    auto_promote: bool = True
    auto_extend: bool = True
    promotion_percent: int = 75
    extension_percent: int = 80
    promotion_seconds: int = 15

    def updated(self, values):
        fields = asdict(self)
        if not isinstance(values, dict) or values.keys() - fields.keys():
            raise ValueError("Invalid task resource limits.")
        for key, value in values.items():
            if type(value) is not type(fields[key]) or (
                type(value) is int and not 0 < value < 2**53
            ):
                raise ValueError(
                    f"Invalid task setting: {key}. Use positive whole numbers for limits."
                )
            if key.endswith("_percent") and value > 100:
                raise ValueError("Task thresholds must be between 1 and 100 percent.")
        new = replace(self, **values)
        if new.background_models > new.max_models or new.background_tools > new.max_tools:
            raise ValueError("Initial background allowances cannot exceed their maximums.")
        return new

    @property
    def graph_limit(self):
        models = max(self.foreground_models, self.max_models)
        tools = max(self.foreground_tools, self.max_tools)
        return 2 * models + 3 * tools + 8


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def action_signature(server, tool, arguments):
    key = arguments
    if server == "computer" and isinstance(arguments, dict) and "command" in arguments:
        key = [arguments["command"], arguments.get("working_directory", ".")]
    return digest([server, tool, key])


class ProgressTracker:
    """Only counters leave the live task. A batch of tool calls is one model round."""

    def __init__(self):
        self.results = set()
        self.attempts = Counter()
        self.progress = self.last_round = self.idle = 0
        self.stalls = self.recoveries = 0
        self.guidance = self.stalled = False
        self.evidence = self.supported_steps = 0

    @property
    def productive(self):
        return self.progress > 0 and self.idle < 4 and not self.stalled

    def observe(self, name, arguments, ok, result, *, verified=False, effect=False):
        if name == "write_todos" and ok:
            # A plan update can acknowledge work only once per piece of evidence.
            completed = min(result["completed"], self.evidence)
            if completed > self.supported_steps:
                self.supported_steps = completed
                self.advance()
            return
        server, _, tool = name.partition("__")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                pass
        action = action_signature(server, tool, arguments)
        if server == "web" and isinstance(result, dict):
            result = {k: v for k, v in result.items() if k != "retrieved"}
        if server == "computer" and isinstance(result, dict):
            result = [result.get(k) for k in ("stdout", "stderr") if result.get(k)]
        if isinstance(result, dict) and ("matches" in result or "results" in result):
            result = result.get("matches", result.get("results"))
        fingerprint = digest(result) if ok else None
        key = (action, fingerprint)
        new_info = result not in (None, "", [], {}) and fingerprint not in self.results
        if ok and (verified or (effect and action not in self.results) or new_info):
            self.results.update((action, fingerprint))
            self.evidence += 1
            self.advance()
        self.attempts[key] += 1
        if self.attempts[key] == 3:
            self.stall()

    def advance(self):
        self.progress += 1
        self.idle = 0
        self.attempts.clear()
        self.guidance = self.stalled = False

    def stall(self):
        if not self.stalled:
            self.stalls += 1
        self.guidance = self.stalled = True

    def end_round(self):
        if self.progress == self.last_round:
            self.idle += 1
        self.last_round = self.progress
        if self.idle == 4:
            self.stall()


class TaskBudget:
    def __init__(self, limits=TaskLimits(), previous=None):
        self.limits = limits
        self.previous = previous or {}
        self.models = self.tools = 0
        self.model_allowance = limits.foreground_models
        self.tool_allowance = limits.foreground_tools
        self.usage = add_usage(None, None)
        self.tracker = ProgressTracker()
        self.background = False
        self.started = None
        self.elapsed = 0.0
        self.extensions = {"model": 0, "tool": 0}
        self.last_progress = {"model": 0, "tool": 0}
        self.extension_decisions = {}
        self.promotion = "foreground" if limits.auto_promote else "resource promotion disabled"
        self.reason = None

    def start(self):
        self.started = perf_counter()

    def stop(self):
        self.elapsed = self.active
        self.started = None

    @property
    def active(self):
        return self.elapsed + (perf_counter() - self.started if self.started is not None else 0)

    @property
    def remaining(self):
        return (
            self.limits.background_seconds if self.background else self.limits.foreground_seconds
        ) - self.active

    def promote(self, reason):
        if self.background:
            return
        self.background = True
        self.promotion = reason
        self.model_allowance = self.limits.background_models
        self.tool_allowance = self.limits.background_tools

    @property
    def can_promote(self):
        limits = self.limits
        return (
            not self.background
            and limits.auto_promote
            and self.tracker.productive
            and self.active < limits.background_seconds
            and self.models < limits.background_models
            and self.tools <= limits.background_tools
            and (
                self.models * 100 >= limits.promotion_percent * self.model_allowance
                or self.tools * 100 >= limits.promotion_percent * self.tool_allowance
            )
        )

    def extend(self, event):
        limits = self.limits
        if not self.background:
            return
        for resource, used, allowance, maximum, increment in (
            ("model", self.models, self.model_allowance, limits.max_models, limits.model_extension),
            ("tool", self.tools, self.tool_allowance, limits.max_tools, limits.tool_extension),
        ):
            if used * 100 < allowance * limits.extension_percent:
                continue
            if not limits.auto_extend:
                decision = "disabled"
            elif allowance >= maximum:
                decision = "at maximum"
            elif self.remaining < 1:
                decision = "near deadline"
            elif (
                not self.tracker.productive or self.last_progress[resource] >= self.tracker.progress
            ):
                decision = "waiting for progress"
            else:
                decision = "extended"
            self.extension_decisions[resource] = decision
            if decision != "extended":
                continue
            self.last_progress[resource] = self.tracker.progress
            self.extensions[resource] += 1
            new = min(allowance + increment, maximum)
            if resource == "model":
                self.model_allowance = new
            else:
                self.tool_allowance = new
            event("agent", f"Extended {resource} allowance to {new}")

    def request_model(self, *, routing=False):
        # Routing is optional. Keep one request available for a spoken response.
        if self.models + int(routing) >= self.model_allowance:
            return False
        self.models += 1
        return True

    def final_reason(self, steps):
        if self.reason:
            return self.reason
        if self.tracker.idle >= 6:
            return "stalled"
        if steps <= 5:
            return "graph capacity"
        if self.tools >= self.tool_allowance:
            return "tool allowance"
        if self.models + 1 >= self.model_allowance:
            return "model allowance"
        return None

    def reject_calls(self, count):
        # A malformed batch or calls returned with tools disabled never reach dispatch.
        self.tools = min(self.tools + count, self.tool_allowance)

    def report(self, inputs, outputs):
        def tokens(value):
            return value if type(value) is int and value >= 0 else 0

        inputs, outputs = tokens(inputs), tokens(outputs)
        self.usage = add_usage(
            self.usage,
            UsageMetadata(
                input_tokens=inputs, output_tokens=outputs, total_tokens=inputs + outputs
            ),
        )

    def totals(self):
        run = {
            "model_requests": self.models,
            "tool_attempts": self.tools,
            **self.usage,
            "active_seconds": round(self.active, 3),
        }
        return {key: value + self.previous.get(key, 0) for key, value in run.items()}

    def diagnostics(self, outcome):
        return {
            "model_requests": self.models,
            "tool_attempts": self.tools,
            "model_allowance": self.model_allowance,
            "tool_allowance": self.tool_allowance,
            "max_models": self.limits.max_models if self.background else self.model_allowance,
            "max_tools": self.limits.max_tools if self.background else self.tool_allowance,
            **self.usage,
            "active_seconds": round(self.active, 3),
            "promotion": self.promotion,
            "extensions": self.extensions.copy(),
            "extension_decisions": self.extension_decisions.copy(),
            "stalls": self.tracker.stalls,
            "recoveries": self.tracker.recoveries,
            "reason": self.reason or outcome,
            "cumulative": self.totals(),
        }
