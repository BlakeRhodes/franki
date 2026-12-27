"""Persist device pairing and response configuration without exposing API keys."""

import json
import re
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path

from franki import working
from franki.destinations import mcp_headers, validate_url
from franki.policy import BUILTIN_SERVERS, external_decision
from franki.retention import DEFAULTS, validate
from franki.security import Audit
from franki.storage import write_private

OPENAI_MODELS = (
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-6-luna",
)

DEFAULT_CHARACTER = (
    "You are Franki, a warm, capable personal assistant. Speak in a natural, conversational "
    "voice. Be concise and direct, usually one to three sentences. Use light, dry wit when "
    "it fits, without forcing a joke. Be candid about uncertainty and mistakes. Avoid "
    "flattery, canned introductions, and long lists. Ask a brief clarifying question when "
    "you need one. Your replies are spoken aloud through the ATOM Echo. Use plain spoken "
    "language without Markdown or other visual formatting."
)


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
    mcp_subagents: bool = False
    computer_specialist: bool = False
    memory_consolidation: bool = False
    supervisor_tool_selection: bool = False

    def public(self):
        return asdict(self)

    def __post_init__(self):
        values = self.public()
        if not all(type(v) is bool for v in values.values()):
            raise ValueError("Feature flags must be boolean.")
        # External MCP routing is independent of the built-in workflows.
        values.pop("mcp_subagents")
        if self.supervisor_tool_selection and not all(values.values()):
            raise ValueError(
                "Enable computer delegation and combined memory search before showing all capabilities."
            )


class Settings:
    @property
    def feature_flags(self):
        return FeatureFlags(**self.data.get("feature_flags", {}))

    def save_feature_flags(self, values):
        if not isinstance(values, dict) or values.keys() != FeatureFlags().public().keys():
            raise ValueError("Supply the complete set of feature flags.")
        flags = FeatureFlags(**values).public()
        # Voice confirmations use the identity of data as a security epoch.
        # Changing the routing of future turns grants no new permissions.
        write_private(
            self.path, json.dumps({**self.data, "feature_flags": flags}, ensure_ascii=False)
        )
        self.data["feature_flags"] = flags
        self.audit.record("admin", "feature_flags", status="saved")

    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.name == ".local" and not directory.is_symlink():
            directory.chmod(0o700)
        self.audit = Audit(directory)
        self.path = directory / "settings.json"
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}
        flags = self.data.get("feature_flags", {})
        if "obsidian_specialist" in flags:
            flags.setdefault("mcp_subagents", flags.pop("obsidian_specialist"))
        # Discard retired settings when upgrading an existing installation.
        supported = FeatureFlags().public()
        if "web" in self.data or flags.keys() - supported.keys():
            self.data.pop("web", None)
            self.data["feature_flags"] = {k: v for k, v in flags.items() if k in supported}
            self.commit(self.data)
        if "device_token" not in self.data:
            self.save(secrets.token_urlsafe(32))

    @property
    def working_sounds(self):
        return working.validate(self.data.get("working_sounds", working.DEFAULTS))

    def save_working_sounds(self, values):
        # Changing a cue should not invalidate a live voice approval.
        sounds = working.validate(values)
        write_private(self.path, json.dumps({**self.data, "working_sounds": sounds}, indent=2))
        self.data["working_sounds"] = sounds

    @property
    def retention(self):
        return validate(self.data.get("retention", DEFAULTS))

    def save_retention(self, values):
        self.commit({**self.data, "retention": validate(values)})
        self.audit.record("admin", "retention", status="saved")

    @property
    def token(self) -> str:
        return self.data["device_token"]

    @property
    def response(self) -> ResponseSettings:
        saved = self.data.get("response", {}).copy()
        saved.pop("task_limits", None)  # Older installations stored limits here.
        return ResponseSettings(**saved)

    @property
    def mcp_servers(self) -> list[dict]:
        return self.data.get("mcp_servers", [])

    @property
    def computer_enabled(self) -> bool:
        return self.data.get("computer_enabled", True) is True

    def configured_server(self, name, url):
        for server in self.mcp_servers:
            if server["name"] == name and server["url"] == url:
                return server
        raise ValueError("Server changed. Save the server settings and reload permissions.")

    def save_tool_policy(self, body):
        if not isinstance(body, dict):
            raise TypeError("Expected a policy object.")
        if set(body) == {"computer_enabled"} and isinstance(body["computer_enabled"], bool):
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
            or external_decision(tool, permissions) != choice
            for tool, choice in permissions.items()
        ):
            raise ValueError("Invalid or restricted tool permission.")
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
                "header_names": list(s.get("headers", {})),
                "enabled": {
                    name: external_decision(name, s["permissions"])
                    for name in s.get("permissions", {})
                    if external_decision(name, s["permissions"]) != "deny"
                },
            }
            for s in self.mcp_servers
        ]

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
            validate_url(url, bearer=bool(credential or headers))
            saved.append(
                {
                    "name": name,
                    "url": url,
                    "token": credential,
                    **({"headers": headers} if headers else {}),
                    "permissions": prior.get("permissions", {}),
                }
            )
            names.add(name)
        self.commit({**self.data, "mcp_servers": saved})

    def commit(self, data: dict):
        write_private(self.path, json.dumps(data, ensure_ascii=False))
        self.data = data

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
