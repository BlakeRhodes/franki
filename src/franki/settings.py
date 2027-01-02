"""Persist device pairing and response configuration without exposing API keys."""

import json
import re
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path

from franki import working
from franki.destinations import mcp_headers, validate_url
from franki.embeddings import SemanticSettings
from franki.image_engines import ImageSettings
from franki.policy import BUILTIN_SERVERS, external_decision
from franki.retention import DEFAULTS, validate
from franki.security import Audit
from franki.skills import SkillLibrary
from franki.storage import write_private

DEFAULT_RECORDING_SECONDS = 3 * 60
MAX_RECORDING_SECONDS = 10 * 60

OPENAI_MODELS = (
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-6-luna",
)

DEFAULT_CHARACTER = (
    "You are franki, a warm, capable personal assistant. Speak in a natural, conversational "
    "voice. Be concise and direct, usually one to three sentences. Use light, dry wit when "
    "it fits, without forcing a joke. Be candid about uncertainty and mistakes. Avoid "
    "flattery, canned introductions, and long lists. Ask a brief clarifying question when "
    "you need one. Your replies are spoken aloud through the ATOM Echo. Use plain spoken "
    "language without Markdown or other visual formatting."
)


class ProviderModelError(ValueError):
    """A provider switch needs a new reply model in the same save."""


def validate_recording_seconds(seconds: int) -> int:
    if type(seconds) is not int or not 1 <= seconds <= MAX_RECORDING_SECONDS:
        raise ValueError(f"Choose a whole number of seconds from 1 to {MAX_RECORDING_SECONDS}.")
    return seconds


def validate_ollama_url(url: str) -> str:
    return validate_url(url).rstrip("/")


@dataclass(frozen=True)
class ResponseSettings:
    provider: str = "openai"
    model: str = "gpt-6.3-astra"
    api_key: str = ""
    ollama_url: str = "http://127.0.0.1:11434"
    character_prompt: str = DEFAULT_CHARACTER
    share_files: bool = True
    share_commands: bool = True
    share_memory: bool = True

    @property
    def sharing_mask(self):
        return int(self.share_files) | (int(self.share_commands) << 1)

    @property
    def ready(self) -> bool:
        return bool(self.model and (self.provider == "ollama" or self.api_key))

    def public(self) -> dict:
        return {
            "provider": self.provider,
            "model": self.model,
            "api_key_set": bool(self.api_key),
            "ollama_url": self.ollama_url,
            "character_prompt": self.character_prompt,
            "ready": self.ready,
            "share_files": self.share_files,
            "share_commands": self.share_commands,
            "share_memory": self.share_memory,
        }


@dataclass(frozen=True)
class FeatureFlags:
    memory_consolidation: bool = False
    supervisor_tool_selection: bool = False

    def public(self):
        return asdict(self)

    def __post_init__(self):
        values = self.public()
        if not all(type(v) is bool for v in values.values()):
            raise ValueError("Feature flags must be boolean.")
        if self.supervisor_tool_selection and not self.memory_consolidation:
            raise ValueError("Enable combined memory search before showing all capabilities.")


class SettingsDraft:
    """Apply the same validation to a proposed configuration without writing it."""

    def __init__(self, data):
        self.data = data.copy()

    def commit(self, data):
        self.data = data

    def _save_live_setting(self, name, value):
        self.data[name] = value

    @property
    def feature_flags(self):
        saved = self.data.get("feature_flags", {})
        return FeatureFlags(**{key: saved[key] for key in FeatureFlags().public() if key in saved})

    def save_feature_flags(self, values):
        if not isinstance(values, dict) or values.keys() != FeatureFlags().public().keys():
            raise ValueError("Supply the complete set of feature flags.")
        flags = FeatureFlags(**values).public()
        self._save_live_setting("feature_flags", flags)

    @property
    def recording_seconds(self):
        return validate_recording_seconds(
            self.data.get("recording_seconds", DEFAULT_RECORDING_SECONDS)
        )

    def save_recording_limit(self, seconds):
        self._save_live_setting("recording_seconds", validate_recording_seconds(seconds))

    @property
    def working_sounds(self):
        return working.validate(self.data.get("working_sounds", working.DEFAULTS))

    def save_working_sounds(self, values):
        self._save_live_setting("working_sounds", working.validate(values))

    @property
    def retention(self):
        return validate(self.data.get("retention", DEFAULTS))

    def save_retention(self, values):
        self.commit({**self.data, "retention": validate(values)})

    @property
    def token(self) -> str:
        return self.data["device_token"]

    @property
    def response(self) -> ResponseSettings:
        saved = self.data.get("response", {}).copy()
        return ResponseSettings(**saved)

    @property
    def images(self):
        return ImageSettings(**self.data.get("images", {}))

    def save_images(self, values):
        self.commit({**self.data, "images": asdict(self.images.updated(values))})

    @property
    def mcp_servers(self) -> list[dict]:
        return self.data.get("mcp_servers", [])

    @property
    def computer_enabled(self) -> bool:
        return self.data.get("computer_enabled", True) is True

    @property
    def strict_computer_approvals(self) -> bool:
        return self.data.get("strict_computer_approvals", False) is not False

    def configured_server(self, name, url):
        for server in self.mcp_servers:
            if server["name"] == name and server["url"] == url:
                return server
        raise ValueError("Server changed. Save the server settings and reload permissions.")

    def save_tool_policy(self, body):
        if not isinstance(body, dict):
            raise TypeError("Expected a policy object.")
        if set(body) in ({"computer_enabled"}, {"strict_computer_approvals"}) and isinstance(
            next(iter(body.values())), bool
        ):
            self.commit({**self.data, **body})
            return
        if set(body) != {"server", "url", "permissions"}:
            raise ValueError("Invalid tool policy.")
        server = self.configured_server(body["server"], body["url"])
        permissions = body["permissions"]
        if not isinstance(permissions, dict) or any(
            not isinstance(tool, str)
            or not tool.strip()
            or choice not in ("allow", "confirm", "deny")
            for tool, choice in permissions.items()
        ):
            raise ValueError("Invalid tool permission.")
        saved = [
            {**s, "permissions": dict(permissions)} if s is server else s for s in self.mcp_servers
        ]
        self.commit({**self.data, "mcp_servers": saved})

    def public_mcp_servers(self) -> list[dict]:
        return [
            {
                "name": s["name"],
                "url": s["url"],
                "token_set": bool(s.get("token")),
                **({"oauth_set": True} if s.get("oauth") else {}),
                "header_names": list(s.get("headers", {})),
                "enabled": {
                    name: external_decision(name, s["permissions"])
                    for name in s.get("permissions", {})
                    if external_decision(name, s["permissions"]) != "deny"
                },
            }
            for s in self.mcp_servers
        ]

    @property
    def web_search(self):
        return self.data.get(
            "web_search",
            {
                "enabled": False,
                "server": "",
                "search": "",
                "read": "",
                "limit": 5,
            },
        )

    def save_web_search(self, body, catalog, *, replace_disabled=False):
        if not isinstance(body, dict) or set(body) != {
            "enabled",
            "server",
            "url",
            "search",
            "read",
            "limit",
        }:
            raise ValueError("Invalid web search settings.")
        if (
            type(body["enabled"]) is not bool
            or type(body["limit"]) is not int
            or not 1 <= body["limit"] <= 10
            or not all(isinstance(body[k], str) for k in ("server", "url", "search", "read"))
        ):
            raise ValueError("Choose a server and a result count from 1 to 10.")
        if not body["enabled"]:
            config = (
                {k: v for k, v in body.items() if k != "url"}
                if replace_disabled
                else {**self.web_search, "enabled": False}
            )
        else:
            spec = self.configured_server(body["server"], body["url"])
            for role in ("search", "read"):
                name = body[role]
                if role == "read" and not name:
                    continue
                if not name or "web_" + role not in catalog.get(name, ()):
                    raise ValueError(f"Choose a compatible {role} tool.")
                if external_decision(name, spec.get("permissions")) == "deny":
                    raise ValueError(
                        f"Review tools and grant permission for the {role} tool first."
                    )
            config = {k: v for k, v in body.items() if k != "url"}
        self.commit({**self.data, "web_search": config})

    def save_mcp_servers(self, servers: list):
        if not isinstance(servers, list):
            raise TypeError("MCP servers must be a list.")
        if len(servers) > 8:
            raise ValueError("Configure at most eight external MCP servers.")
        previous = {s["name"]: s for s in self.mcp_servers}
        saved = []
        names = set(BUILTIN_SERVERS)
        for server in servers:
            if not isinstance(server, dict):
                raise TypeError("Each MCP server must have a name and URL.")
            name, url, token = server.get("name"), server.get("url"), server.get("token", "")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name):
                raise ValueError(
                    "MCP names must start with a letter and contain letters, numbers, underscores or hyphens."
                )
            if name in names:
                raise ValueError(
                    "MCP server names must be unique. Reserved names include "
                    + ", ".join(sorted(BUILTIN_SERVERS))
                    + "."
                )
            if not isinstance(url, str):
                raise TypeError("Enter an HTTP MCP endpoint URL.")
            if (
                not isinstance(token, str)
                or not token.isascii()
                or any(c.isspace() or not c.isprintable() for c in token)
            ):
                raise ValueError(
                    "Enter a valid bearer token without whitespace or control characters."
                )
            clear = server.get("clear_token", False)
            if not isinstance(clear, bool) or (clear and token):
                raise ValueError("Choose a replacement token or remove the saved token.")
            prior = previous.get(name, {})
            if prior.get("url") != url:
                prior = {}
            credential = "" if clear else token or prior.get("token", "")
            # Older clients omit headers. An explicit empty mapping removes all of them.
            previous_headers = prior.get("headers", {})
            headers = mcp_headers(
                server.get("headers", previous_headers), credential, previous=previous_headers
            )
            oauth = None if clear else prior.get("oauth")
            if oauth and (credential or headers):
                raise ValueError("Remove the saved OAuth connection before adding credentials.")
            validate_url(url, bearer=bool(credential or headers))
            saved.append(
                {
                    "name": name,
                    "url": url,
                    "token": credential,
                    **({"oauth": oauth} if oauth else {}),
                    **(
                        {"readback_fields": prior["readback_fields"]}
                        if oauth and prior.get("readback_fields")
                        else {}
                    ),
                    **({"headers": headers} if headers else {}),
                    "permissions": prior.get("permissions", {}),
                }
            )
            names.add(name)
        data = {**self.data, "mcp_servers": saved}
        source = self.web_search["server"]
        if source and not any(
            s["name"] == source and s["url"] == previous.get(source, {}).get("url") for s in saved
        ):
            data.pop("web_search", None)
        self.commit(data)

    def save(self, token: str):
        if not isinstance(token, str) or not 24 <= len(token) <= 128 or not token.isascii():
            raise ValueError("Use an ASCII pairing key of 24–128 characters.")
        if any(c.isspace() or not c.isprintable() for c in token):
            raise ValueError("Pairing keys cannot contain spaces or control characters.")
        self.commit({**self.data, "device_token": token})

    def save_response(self, body: dict):
        current = self.response
        provider = body.get("provider")
        model = body.get("model")
        character = body.get("character_prompt")
        url = body.get("ollama_url", current.ollama_url)
        key = body.get("api_key", "")
        clear_key = body.get("clear_api_key", False)
        if provider not in {"openai", "ollama"}:
            raise ValueError("Choose OpenAI or Ollama.")
        if provider != current.provider:
            selected = model.strip() if isinstance(model, str) else ""
            if not selected or selected == current.model:
                raise ProviderModelError("Choose a different model when switching providers.")
            if provider == "openai" and selected not in OPENAI_MODELS:
                raise ProviderModelError("Choose a model from franki's OpenAI list.")
            if provider == "ollama" and selected in OPENAI_MODELS:
                raise ProviderModelError("Choose an installed Ollama model.")
        if not isinstance(model, str) or not 1 <= len(model.strip()) <= 200:
            raise ValueError("Enter a model name of 1–200 characters.")
        if any(c.isspace() or not c.isprintable() for c in model.strip()):
            raise ValueError("Model names cannot contain spaces or control characters.")
        if not isinstance(character, str):
            raise TypeError("The character prompt must be text.")
        url = validate_ollama_url(url)
        if not isinstance(key, str) or len(key) > 1024 or not key.isascii():
            raise ValueError("Enter a valid API key.")
        if key and any(c.isspace() or not c.isprintable() for c in key):
            raise ValueError("API keys cannot contain spaces or control characters.")
        if not isinstance(clear_key, bool) or (clear_key and key):
            raise ValueError("Choose either a replacement API key or remove the saved key.")
        sharing = {
            name: body.get(name, getattr(current, name))
            for name in ("share_files", "share_commands", "share_memory")
        }
        if not all(isinstance(value, bool) for value in sharing.values()):
            raise ValueError("Invalid provider privacy settings.")
        config = ResponseSettings(
            **sharing,
            provider=provider,
            model=model.strip(),
            character_prompt=character,
            ollama_url=url.rstrip("/"),
            api_key="" if clear_key else key or current.api_key,
        )
        response = asdict(config)
        self.commit({**self.data, "response": response})

    @property
    def semantic(self):
        return SemanticSettings(**self.data.get("semantic", {}))

    def save_semantic(self, values):
        config = self.semantic.updated(values)
        self._save_live_setting("semantic", asdict(config))

    @property
    def conversation(self):
        return self.data.get("conversation", {"duration": 6, "unit": "hours"})

    @property
    def timeout(self):
        return (
            self.conversation["duration"]
            * {"minutes": 60, "hours": 3600, "days": 86400}[self.conversation["unit"]]
        )

    def save_conversation(self, values):
        if (
            set(values) != {"duration", "unit"}
            or type(values["duration"]) is not int
            or not 1 <= values["duration"] <= 100000
            or values["unit"] not in ("minutes", "hours", "days")
        ):
            raise ValueError("Choose a positive whole duration and a unit.")
        self._save_live_setting("conversation", dict(values))


class Settings(SettingsDraft):
    def __init__(self, directory: Path):
        self.on_change = None
        self.revision = 0
        self.mcp_revisions = {}
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.name == ".local" and not directory.is_symlink():
            directory.chmod(0o700)
        self.audit = Audit(directory)
        self.path = directory / "settings.json"
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}
        if "device_token" not in self.data:
            self.save(secrets.token_urlsafe(32))
        self.skills = SkillLibrary(self)

    def commit(self, data: dict):
        write_private(self.path, json.dumps(data, ensure_ascii=False))
        self.data = data
        self.revision += 1

    def remember_tool(self, server, url, tool):
        spec = self.configured_server(server, url)
        if spec.get("permissions", {}).get(tool) != "confirm":
            raise ValueError("The tool permission changed.")
        self.save_tool_policy(
            {
                "server": server,
                "url": url,
                "permissions": {**spec["permissions"], tool: "allow"},
            }
        )
        self.mcp_revisions["permissions"] = self.revision

    def _save_live_setting(self, name, value):
        # These settings apply to future requests without invalidating pending approval.
        write_private(self.path, json.dumps({**self.data, name: value}, ensure_ascii=False))
        self.data[name] = value
        self.revision += 1
        if self.on_change:
            self.on_change(name)

    def save_feature_flags(self, values):
        super().save_feature_flags(values)
        self.audit.record("admin", "feature_flags", status="saved")

    def save_retention(self, values):
        super().save_retention(values)
        self.audit.record("admin", "retention", status="saved")
