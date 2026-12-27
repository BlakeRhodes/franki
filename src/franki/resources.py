"""Usage measurements and duplicate detection for one voice turn."""

import hashlib
import json
from time import perf_counter

from langchain_core.messages.ai import UsageMetadata, add_usage


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def action_signature(server, tool, arguments):
    key = arguments
    if server == "computer" and isinstance(arguments, dict) and "command" in arguments:
        key = [arguments["command"], arguments.get("working_directory", ".")]
    return digest([server, tool, key])


class Usage:
    def __init__(self):
        self.models = self.tools = 0
        self.usage = add_usage(None, None)
        self.started = None
        self.elapsed = 0.0
        self.reason = None

    def start(self):
        self.started = perf_counter()

    def stop(self):
        self.elapsed = self.active
        self.started = None

    @property
    def active(self):
        return self.elapsed + (perf_counter() - self.started if self.started is not None else 0)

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

    def diagnostics(self, outcome):
        return {
            "model_requests": self.models,
            "tool_attempts": self.tools,
            **self.usage,
            "active_seconds": round(self.active, 3),
            "reason": self.reason or outcome,
        }
