"""Bounded, passive Linux software discovery. Paths and identities stay on the host."""

import json
import os
import re
import stat
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from franki.storage import fingerprint

CAPABILITIES = (
    "repository_analysis",
    "code_generation",
    "debugging",
    "testing",
    "refactoring",
    "documentation",
)


@dataclass(frozen=True)
class Agent:
    name: str
    provider: str
    package: str = ""
    auth: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = CAPABILITIES


AGENTS = {
    "codex": Agent("Codex", "OpenAI", "@openai/codex", ("login", "status")),
    "claude": Agent("Claude Code", "Anthropic", "@anthropic-ai/claude-code", ("auth", "status")),
    "gemini": Agent("Gemini CLI", "Google", "@google/gemini-cli"),
    "opencode": Agent("OpenCode", "Anomaly", "opencode-ai"),
    "aider": Agent("Aider", "Aider"),
    "copilot": Agent("GitHub Copilot CLI", "GitHub", "@github/copilot"),
    "goose": Agent("Goose", "Block"),
}
GROUPS = {
    "version_manager": ("nvm", "sdkman", "pyenv", "rustup"),
    "runtime": ("node", "python", "go"),
    "sdk": ("java", "kotlin", "rustc"),
    "package_manager": ("npm", "yarn", "pnpm", "pip", "uv", "cargo"),
    "environment": ("venv",),
    "build": ("gradle", "maven", "gcc", "clang", "make", "cmake"),
    "container": ("docker", "podman", "compose"),
    "source_control": ("git", "gh", "glab"),
    "local_ai": ("ollama",),
    "coding_agent": tuple(AGENTS),
}
CATEGORY = {key: group for group, keys in GROUPS.items() for key in keys}
NAMES = {
    "nvm": "NVM",
    "sdkman": "SDKMAN",
    "node": "Node.js",
    "python": "Python",
    "go": "Go",
    "java": "JDK",
    "kotlin": "Kotlin",
    "rustc": "Rust (rustc)",
    "cargo": "Cargo",
    "venv": "Python virtual environment",
    "gradle": "Gradle",
    "maven": "Maven",
    "gcc": "GCC",
    "clang": "Clang",
    "make": "Make",
    "cmake": "CMake",
    "docker": "Docker",
    "podman": "Podman",
    "compose": "Docker Compose",
    "git": "Git",
    "gh": "GitHub CLI",
    "glab": "GitLab CLI",
    "ollama": "Ollama",
    "yarn": "Yarn",
    **{k: agent.name for k, agent in AGENTS.items()},
}
COMMANDS = {
    "java": ("javac",),
    "kotlin": ("kotlinc",),
    "maven": ("mvn",),
    "python": ("python3", "python"),
    "pip": ("pip3", "pip"),
    "compose": ("docker-compose",),
    "nvm": (),
    "sdkman": (),
    "venv": (),
}
PACKAGES = {
    **{key: key for key in ("npm", "yarn", "pnpm")},
    **{key: agent.package for key, agent in AGENTS.items() if agent.package},
}
ALIASES = {
    **{key: key for key in CATEGORY},
    **{name.lower().replace(".", " "): key for key, name in NAMES.items()},
    "rust": "rustc",
}
SYSTEM_BINS = (Path("/usr/local/bin"), Path("/usr/bin"), Path("/bin"), Path("/snap/bin"))
VERSION = r"\d{1,6}(?:\.\d{1,6}){0,4}(?:[-+][a-zA-Z0-9.-]{1,24})?"


def version(value):
    if isinstance(value, str) and re.fullmatch(VERSION, value, re.ASCII):
        return value


def root(name, default):
    value = Path(os.getenv(name) or default)
    return value if value.is_absolute() else default


def search_path():
    return list(dict.fromkeys(Path(p) for p in os.get_exec_path() if os.path.isabs(p)))[:128]


def metadata(path, limit=16384):
    """Read only regular, size-bounded installation metadata, never evaluate scripts."""
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            with path.open("rb") as stream:
                return stream.read(limit).decode(errors="replace")
    except OSError:
        pass
    return ""


def match(pattern, text):
    found = re.search(pattern, text, re.MULTILINE | re.ASCII)
    return version(found[1]) if found else None


def package_version(binary, package):
    for parent in binary.parents[:4]:
        if parent.as_posix().endswith("/node_modules/" + package):
            try:
                data = json.loads(metadata(parent / "package.json", 65536))
                if isinstance(data, dict) and data.get("name") == package:
                    return version(data.get("version"))
            except (ValueError, RecursionError):
                pass


def binary_version(key, binary):
    home = binary.parent.parent
    if key == "node" and home.parent.name == "node":
        return version(home.name.removeprefix("v"))
    if key == "codex" and home.parent.name == "releases":
        return match(r"^(\d+\.\d+\.\d+)(?:-|$)", home.name)
    if key == "claude" and binary.parent.name == "versions":
        return version(binary.name)
    if key in PACKAGES:
        return package_version(binary, PACKAGES[key])
    if key == "java":
        return match(r'^JAVA_VERSION="([^"]+)"', metadata(home / "release")) or match(
            r"^(?:java-|jdk-?)([0-9.]+)", home.name
        )
    if key == "go":
        return match(r"^go([0-9.]+)$", metadata(home / "VERSION"))
    if key in {"python", "gcc", "clang"}:
        return match(r"(?:python|gcc-|clang-)([0-9.]+)$", binary.name)


class Scan:
    def __init__(self, key, path):
        self.key = key
        self.path = path
        self.files = {}
        self.active = None
        self.failed = self.incomplete = False
        self.toolchains = []

    def children(self, folder):
        try:
            with os.scandir(folder) as entries:
                for entry in islice(entries, 128):
                    yield Path(entry.path)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            self.failed = True

    def add(self, path, release=None, manager=None, *, on_path=False, script=False, expected=False):
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or not (script or os.access(path, os.X_OK)):
                self.incomplete = True
                return
            binary = path.resolve(strict=True)
            if self.key == "java" and not os.access(binary.with_name("java"), os.X_OK):
                self.incomplete = True
                return
            if on_path and self.active is None:
                self.active = binary
            old_version, old_manager, _ = self.files.get(binary, (None, None, None))
            self.files[binary] = (
                version(release) or old_version or binary_version(self.key, binary),
                manager or old_manager,
                fingerprint(info),
            )
        except (FileNotFoundError, NotADirectoryError):
            self.incomplete |= expected or path.is_symlink()
        except (OSError, RuntimeError):
            self.failed = True

    def inspect(self):
        key = self.key
        home = Path.home()
        nvm = root("NVM_DIR", home / ".nvm")
        sdk = root("SDKMAN_DIR", home / ".sdkman")
        pyenv = root("PYENV_ROOT", home / ".pyenv")
        cargo = root("CARGO_HOME", home / ".cargo") / "bin"
        commands = COMMANDS.get(key, (key,))
        extra = [home / ".local/bin", home / "bin", *SYSTEM_BINS]
        if key in {"rustup", "cargo", "rustc"}:
            extra.append(cargo)
        if key == "pyenv":
            extra.append(pyenv / "bin")
        if key == "go":
            extra.extend(
                [
                    Path("/usr/local/go/bin"),
                    Path("/usr/lib/go/bin"),
                    root("GOROOT", Path("/usr/local/go")) / "bin",
                ]
            )
            for folder in self.children(home / "sdk"):
                if re.fullmatch(r"go[0-9.]+", folder.name):
                    self.add(folder / "bin/go", expected=True)
        if key == "opencode":
            extra.append(home / ".opencode/bin")
        if key == "compose":
            extra.extend(
                base / "cli-plugins"
                for base in (
                    home / ".docker",
                    Path("/usr/lib/docker"),
                    Path("/usr/libexec/docker"),
                    Path("/usr/local/lib/docker"),
                )
            )
        for command in commands:
            for folder in dict.fromkeys([*self.path, *extra]):
                self.add(folder / command, on_path=folder in self.path)
        if key == "nvm":
            self.add(nvm / "nvm.sh", script=True, expected=(nvm / "versions/node").is_dir())
        if key == "sdkman":
            self.add(
                sdk / "bin/sdkman-init.sh",
                metadata(sdk / "var/version").strip(),
                script=True,
                expected=(sdk / "candidates").is_dir(),
            )
        if key == "node" or key in PACKAGES:
            for folder in self.children(nvm / "versions/node"):
                if release := version(folder.name.removeprefix("v")):
                    self.add(
                        folder / "bin" / key,
                        release if key == "node" else None,
                        "nvm",
                        expected=key == "node",
                    )
        if key == "codex":
            self.add(root("CODEX_HOME", home / ".codex") / "packages/standalone/current/bin/codex")
        if key == "claude":
            self.add(home / ".claude/local/claude")
            for child in self.children(home / ".local/share/claude/versions"):
                if version(child.name):
                    self.add(child, child.name)
        if key in {"java", "kotlin", "gradle", "maven"}:
            candidates = sdk / "candidates" / key
            for child in self.children(candidates):
                if version(child.name):
                    self.add(child / "bin" / commands[0], child.name, "sdkman", expected=True)
            self.add(candidates / "current/bin" / commands[0], manager="sdkman")
            if (value := os.getenv(key.upper() + "_HOME")) and Path(value).is_absolute():
                self.add(Path(value) / "bin" / commands[0], expected=True)
            if key == "java":
                for folder in (Path("/usr/lib/jvm"), home / ".jdks"):
                    for child in self.children(folder):
                        if child.is_dir():
                            self.add(child / "bin/javac", expected=True)
        if key in {"python", "pip", "venv"}:
            self.python(pyenv)
        if key in {"rustc", "cargo"}:
            self.rust(root("RUSTUP_HOME", home / ".rustup"))

    def python(self, pyenv):
        key = self.key
        commands = COMMANDS[key]
        for folder in {Path.cwd() / ".venv", root("VIRTUAL_ENV", Path.cwd() / ".venv")}:
            config = metadata(folder / "pyvenv.cfg")
            if config:
                release = match(r"^version(?:_info)?\s*=\s*([0-9.]+)", config)
                if key == "venv":
                    self.add(
                        folder / "bin/python",
                        release,
                        "venv",
                        on_path=folder / "bin" in self.path,
                        expected=True,
                    )
                elif key == "python":
                    self.add(folder / "bin/python", release, "venv")
                elif key == "pip":
                    self.add(folder / "bin/pip", manager="venv")
        if key != "venv":
            shim = self.active and self.active.parent == pyenv / "shims"
            selected = os.getenv("PYENV_VERSION") or metadata(pyenv / "version").strip()
            for folder in self.children(pyenv / "versions"):
                if version(folder.name):
                    self.add(
                        folder / "bin" / commands[0],
                        folder.name if key == "python" else None,
                        "pyenv",
                        expected=key == "python",
                    )
                    if shim and folder.name == selected:
                        binary = (folder / "bin" / commands[0]).resolve()
                        if binary in self.files:
                            self.active = binary

    def rust(self, rustup):
        default = re.search(
            r'^default_toolchain\s*=\s*"([^"]+)"', metadata(rustup / "settings.toml"), re.MULTILINE
        )
        selected = os.getenv("RUSTUP_TOOLCHAIN") or (default[1] if default else "")
        proxy = self.active and self.active.name == "rustup"
        for binary in list(self.files):
            if binary.name == "rustup":
                self.files.pop(binary)
        if proxy:
            self.active = None
        for folder in self.children(rustup / "toolchains"):
            if not re.fullmatch(
                r"(?:stable|nightly|beta|[0-9.]+)(?:-[a-zA-Z0-9_.-]{1,64})?", folder.name
            ):
                continue
            manifest = metadata(folder / "lib/rustlib/multirust-channel-manifest.toml", 2**21)
            release = match(rf'^\[pkg\.{self.key}\]\s+version = "([0-9.]+)', manifest)
            if self.key == "rustc":
                release = release or version(folder.name.split("-")[0])
            binary = folder / "bin" / self.key
            self.add(binary, release, "rustup", expected=True)
            if binary in self.files:
                self.toolchains.append(folder.name)
                if proxy and selected in {folder.name, folder.name.split("-")[0]}:
                    self.active = binary
        if proxy and not self.files:
            self.incomplete = True

    def record(self):
        active, manager, _ = self.files.get(self.active, (None, None, None))
        versions = sorted(
            {v for v, _, _ in self.files.values() if v},
            key=lambda v: (tuple(map(int, re.match(r"[0-9.]+", v)[0].split("."))), v),
        )
        if self.files:
            status = "installed" if self.active else "unavailable"
        elif self.failed:
            status = "discovery_failed"
        else:
            status = "incomplete" if self.incomplete else "not_found"
        if not self.active and len({m for _, m, _ in self.files.values()}) == 1:
            manager = next(iter(self.files.values()))[1]
        record = {
            "id": self.key,
            "name": NAMES.get(self.key, self.key),
            "category": CATEGORY[self.key],
            "status": status,
            "executable_available": bool(self.active),
            "active_version": active,
            "installed_versions": versions,
            "managed_by": manager,
            "version_source": "installation_metadata"
            if active or (not self.active and versions)
            else "unknown",
        }
        if self.failed or self.incomplete:
            record["partial"] = True
        if self.toolchains:
            record["toolchains"] = sorted(self.toolchains)
        if agent := AGENTS.get(self.key):
            record.update(
                provider=agent.provider,
                version=active if self.active else (versions[0] if len(versions) == 1 else None),
                capabilities=list(agent.capabilities),
                authentication="unknown",
                delegation_enabled=False,
                verified_at=None,
            )
        return record


class Inventory(dict):
    """Only public fields serialize. File identities detect even unversioned replacements."""

    def __init__(self):
        super().__init__()
        self.identities = {}


def software(keys=None):
    path = search_path()
    records = Inventory()
    for key in CATEGORY if keys is None else keys:
        scan = Scan(key, path)
        try:
            scan.inspect()
        except (OSError, RuntimeError):
            # A concurrent uninstall or inaccessible directory must not lose other records.
            scan.failed = True
        records[key] = scan.record()
        records.identities[key] = (scan.active, scan.files)
    return records


def describe(record, detailed=False):
    name = record["name"]
    status = record["status"]
    if status not in {"installed", "unavailable"}:
        return name + " " + status.replace("_", " ")
    active = record["active_version"]
    versions = record["installed_versions"]
    if active:
        name += (" active version " if detailed and len(versions) > 1 else " ") + active
    elif not versions or status == "installed":
        name += " (version unknown)"
    if others := [v for v in versions if v != active]:
        name += (" (also " if active else " (") + ", ".join(others[:8]) + ")"
    if status == "unavailable":
        name += " (installed, unavailable in this session)"
    if detailed and record["managed_by"]:
        name += " via " + record["managed_by"]
    return name


def summary(records, *, overview=False):
    dev, agents, issues, unknown = [], [], [], []
    for key, record in records.items():
        if record["status"] == "not_found" and len(records) > 1:
            continue
        if record["status"] in {"incomplete", "discovery_failed", "not_found"}:
            issues.append(describe(record))
        elif key in AGENTS:
            agents.append(describe(record))
        elif not overview or key in {
            "java",
            "kotlin",
            "gradle",
            "node",
            "python",
            "rustc",
            "go",
        }:
            if record["status"] == "installed" and not record["active_version"]:
                unknown.append(record["name"])
            elif overview and key != "node" and record["active_version"]:
                dev.append(record["name"] + " " + record["active_version"])
            else:
                dev.append(describe(record, not overview))
    parts = []
    if dev:
        parts.append("Development tools include " + ", ".join(dev))
    if unknown:
        parts.append("Installed with unknown versions — " + ", ".join(unknown))
    if overview:
        uses = [
            purpose
            for key, purpose in (
                ("git", "version control with Git"),
                ("docker", "containers with Docker"),
                ("ollama", "local AI with Ollama"),
            )
            if records.get(key, {}).get("executable_available")
        ]
        if uses:
            parts.append("I also found tools for " + ", ".join(uses))
    if agents:
        parts.append("Local coding agents include " + ", ".join(agents))
        if not overview:
            capabilities = dict.fromkeys(
                capability.replace("_", " ")
                for item in records.values()
                if item["status"] in {"installed", "unavailable"}
                for capability in item.get("capabilities", ())
            )
            parts.append("General capabilities include " + ", ".join(capabilities))
        parts.append("Authentication is unverified and delegation is disabled")
    if issues:
        parts.append(". ".join(issues))
    if not parts:
        noun = "coding agents" if records.keys() <= AGENTS.keys() else "development tools"
        parts.append(f"I found no registered {noun} in the locations checked")
    return ". ".join(parts)


def changes(before, after):
    groups = {}
    for key, record in after.items():
        old = before[key]
        start, end = old["status"], record["status"]
        if old == record and before.identities[key] == after.identities[key]:
            continue
        if "discovery_failed" in {start, end}:
            kind = "uncertain"
        elif end == "not_found":
            kind = "removed"
        elif end in {"unavailable", "incomplete"} and start == "installed":
            kind = "unavailable"
        elif start in {"not_found", "incomplete"} and end in {"installed", "unavailable"}:
            kind = "added"
        else:
            kind = "changed"
        groups.setdefault(kind, []).append(key)
    return groups
