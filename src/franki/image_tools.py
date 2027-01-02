"""Turn-local LangChain integration. Provider image data never enters text history."""

import json
import sqlite3

from langchain_core.messages import HumanMessage
from langchain_core.tools import StructuredTool, ToolException

from franki.advisory import Intent
from franki.agent import ResponseError
from franki.image_engines import ImageError, Request
from franki.images import MAX_IMAGES


def bind_images(box, images, turn, recording, context, config):
    if not images or not turn or box.policy.skill:
        return
    box.image_context = (images, getattr(turn, "recording", "") or recording, context)
    settings = images.settings
    selected = settings.images
    if not selected.enabled or box.policy.intent != Intent.EXECUTE:
        return
    if not config.share_files and not selected.local:
        return

    async def generate(**args):
        try:
            if args.keys() != {"prompt"}:
                raise ImageError("Provide only an image prompt.")
            request = Request(args["prompt"])
            if selected != settings.images or box.policy.privacy_changed() or not turn.valid():
                raise ImageError("Settings or request changed. Ask again.")
            if turn.repeated("images", "generate", {}) or images.refs(recording, "assistant"):
                raise ImageError("Only one image per request. Check the Images gallery.")
            if not settings.audit.record(
                "tools",
                "image_generate",
                target=selected.engine,
                decision="allow",
                status="started",
            ):
                raise ImageError("Image generation blocked because the audit log is unavailable.")
            async with turn.dispatch("images", "generate", {}):
                turn.generating_image = True
                try:
                    row = await images.generate(request, recording)
                finally:
                    turn.generating_image = False
        except (ValueError, OSError, sqlite3.Error) as error:
            message = (
                str(error)
                if isinstance(error, ImageError)
                else "Could not save the image. Check storage."
            )
            raise ToolException(json.dumps({"ok": False, "error": message})) from None
        return json.dumps({"ok": True, "result": "Image saved to the Images gallery."}), {
            "image_id": row["id"]
        }

    box.image_tool = StructuredTool.from_function(
        coroutine=generate,
        name="image_generate",
        description="Draw or generate one new image when explicitly requested. Write a self-contained visual prompt. Do not use for analysis or editing.",
        args_schema={
            "type": "object",
            "properties": {"prompt": {"type": "string", "minLength": 1, "maxLength": 4000}},
            "required": ["prompt"],
            "additionalProperties": False,
        },
        response_format="content_and_artifact",
        handle_tool_error=True,
    )


async def multimodal(messages, toolbox, config):
    binding = getattr(toolbox, "image_context", None)
    if not binding or not config.share_files:
        return messages
    images, recording, context = binding
    history = context.window.recordings if context and config.share_memory else []
    # History metadata is newest first. Align after any complete-pair truncation.
    users = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    result = list(messages)
    remaining = MAX_IMAGES
    for index, source in zip(reversed(users), [recording, *history]):
        ids = images.refs(source, "user" if source == recording else None)[:remaining]
        if not ids:
            continue
        try:
            encoded = await images.vision(ids)
        except (ValueError, OSError):
            raise ResponseError(
                "An attached image is unavailable. Check the Images gallery."
            ) from None
        if toolbox.policy.privacy_changed() or images.settings.response != config:
            raise ResponseError("Privacy settings changed. Please try again.")
        result[index] = HumanMessage(
            content=[
                {"type": "text", "text": messages[index]["content"]},
                *({"type": "image", "base64": data, "mime_type": "image/jpeg"} for data in encoded),
            ]
        )
        remaining -= len(ids)
        if not remaining:
            break
    return result


def provider_messages(messages, provider):
    converted = []
    for message in messages:
        if not isinstance(message, HumanMessage):
            converted.append(message)
            continue
        text, *pictures = message.content
        if provider == "ollama":
            converted.append(
                {"role": "user", "content": text["text"], "images": [p["base64"] for p in pictures]}
            )
        else:
            converted.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": text["text"]},
                        *(
                            {
                                "type": "input_image",
                                "image_url": "data:image/jpeg;base64," + p["base64"],
                            }
                            for p in pictures
                        ),
                    ],
                }
            )
    return converted
