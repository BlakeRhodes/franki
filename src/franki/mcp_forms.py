"""Stateless MCP approval forms. Opaque request state stays on the host."""

from dataclasses import dataclass

from mcp import types

PERSISTENT = {
    "ALLOW_TOOL_ALWAYS",
    "ALLOW_AUDIENCE_ALWAYS",
    "ALLOW_RESOURCE_ALWAYS",
    "ALLOW_OWNER_ALWAYS",
}


async def decline_unsolicited(context, params):
    # Only process input_required responses bound to an active tool invocation.
    return types.ElicitResult(action="decline")


@dataclass(frozen=True)
class ApprovalForm:
    state: str
    message: str
    question: str
    choices: dict[str, str]

    @classmethod
    def parse(cls, result):
        requests = result.input_requests or {}
        if set(requests) != {"approval_choice"} or not result.request_state:
            raise ValueError("Unsupported input request.")
        params = requests["approval_choice"].params
        if not isinstance(params, types.ElicitRequestFormParams):
            raise TypeError("Expected a form.")
        schema = params.requested_schema
        props = schema.get("properties", {})
        if set(props) != {"approval_choice"} or schema.get("required") != ["approval_choice"]:
            raise ValueError("Unsupported form fields.")
        field = props["approval_choice"]
        keys, labels = field["enum"], field["enumNames"]
        choices = dict(zip(keys, labels, strict=True))
        if (
            len(choices) != len(keys)
            or not {"ALLOW_ONCE", "DENY_ONCE"} <= choices.keys()
            or choices.keys() - PERSISTENT - {"ALLOW_ONCE", "DENY_ONCE"}
            or not all(isinstance(s, str) and s.strip() for s in labels)
        ):
            raise ValueError("Unsupported approval options.")
        return cls(result.request_state, params.message, field["title"], choices)

    def response(self, choice):
        if choice not in self.choices or choice == "DENY_ONCE":
            raise ValueError("Invalid approval.")
        return {
            "request_state": self.state,
            "input_responses": {
                "approval_choice": types.ElicitResult(
                    action="accept", content={"approval_choice": choice}
                )
            },
        }
