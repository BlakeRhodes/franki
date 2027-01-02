"""Agent Skills folders, bounded imports and request-local selection."""

import asyncio
import io
import json
import os
import re
import secrets
import stat
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import yaml

from franki.destinations import direct_client
from franki.skill_security import ai_review, digest, fingerprint, options, scan

ACTIVE = ("restricted", "trusted")
MAX_MARKDOWN = 64 * 1024
MAX_PACKAGE = 8 * 1024 * 1024
MAX_ARCHIVE = 32 * 1024 * 1024
MAX_FILES = 256
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
REPO = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]*/[a-zA-Z0-9_-][a-zA-Z0-9._-]*")


class SkillError(ValueError):
    """Message suitable for a user. Never include remote response bodies."""


def valid_name(name):
    return isinstance(name, str) and len(name) <= 64 and NAME.fullmatch(name)


def parse(data):
    if len(data) > MAX_MARKDOWN:
        raise SkillError("SKILL.md exceeds 64 KiB.")
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
        parts = re.split(r"^---[ \t]*$", text, maxsplit=2, flags=re.MULTILINE)
        if len(parts) != 3 or parts[0] or not parts[2].strip() or "\0" in text:
            raise SkillError("Start SKILL.md with YAML between --- lines, then add instructions.")
        # BaseLoader leaves names such as 'on' as strings. Do not expand aliases.
        if any(
            isinstance(event, yaml.events.AliasEvent)
            for event in yaml.parse(parts[1], Loader=yaml.BaseLoader)
        ):
            raise SkillError("YAML aliases are unsupported.")
        meta = yaml.load(parts[1], Loader=yaml.BaseLoader)
    except (UnicodeError, yaml.YAMLError, RecursionError):
        raise SkillError("Invalid UTF-8 or YAML in SKILL.md.") from None
    if not isinstance(meta, dict) or not valid_name(meta.get("name")):
        raise SkillError(
            "Use a name of up to 64 lowercase letters or digits separated by single hyphens."
        )
    description = meta.get("description")
    if not isinstance(description, str) or not 1 <= len(description.strip()) <= 1024:
        raise SkillError("Provide a description of 1 to 1,024 characters.")
    return meta["name"], description.strip(), text


def safe_path(path, *, allow_hidden=False):
    return (
        isinstance(path, str)
        and len(path) <= 512
        and path.isprintable()
        and "\\" not in path
        and all(
            p not in ("", ".", "..")
            and (allow_hidden or not p.startswith("."))
            and len(p.encode()) <= 255
            for p in path.split("/")
        )
    )


def read_file(root, path, limit=MAX_MARKDOWN):
    if not safe_path(path):
        raise SkillError("Invalid skill file path.")
    # Walk each component without following links or blocking on special files.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.split("/"):
            child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise SkillError("File is too large or not a regular skill file.")
        return os.read(fd, limit + 1)
    finally:
        os.close(fd)


@dataclass
class Bundle:
    source: str
    files: dict[str, bytes]
    commit: str | None = None

    @cached_property
    def hashes(self):
        return {path: digest(data) for path, data in self.files.items()}

    @cached_property
    def version(self):
        return fingerprint([self.source, self.hashes])

    @cached_property
    def findings(self):
        return scan(self.files)

    def __post_init__(self):
        if "SKILL.md" not in self.files:
            raise SkillError("The selected folder has no SKILL.md.")
        self.name, self.description, self.markdown = parse(self.files["SKILL.md"])

    def public(self):
        return {
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "markdown": self.markdown,
            "files": sorted(self.files),
            "version": self.version,
            "commit": self.commit,
            "findings": self.findings,
        }

    def detail(self):
        return (
            self.source
            + "\n"
            + "\n".join(self.findings[:12])
            + "\n"
            + "\n".join(sorted(self.files))
            + "\n\n"
            + self.markdown
        )


async def fetch(url, limit):
    try:
        async with (
            asyncio.timeout(30),
            direct_client(timeout=15) as client,
            client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response,
        ):
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes(65536):
                if len(data) + len(chunk) > limit:
                    raise SkillError("Download too large. Import SKILL.md directly instead.")
                data.extend(chunk)
            return bytes(data)
    except (httpx.HTTPError, TimeoutError):
        raise SkillError(
            "Could not reach the public skill source. Check the address or try again."
        ) from None


async def search(query):
    if not isinstance(query, str) or not 2 <= len(query.strip()) <= 160 or not query.isprintable():
        raise SkillError("Enter a public search term of 2 to 160 characters.")
    raw = await fetch(
        "https://skills.sh/api/search?q=" + quote(query.strip(), safe="") + "&limit=12", 512 * 1024
    )
    try:
        results = json.loads(raw)["skills"]
        if not isinstance(results, list):
            raise TypeError
    except (TypeError, KeyError, ValueError, RecursionError):
        raise SkillError("The skills directory returned an unexpected response.") from None
    matches = []
    for item in results:
        if not isinstance(item, dict):
            continue
        name, repo = item.get("skillId"), item.get("source")
        if valid_name(name) and isinstance(repo, str) and REPO.fullmatch(repo):
            matches.append(
                {"name": name, "repository": repo, "url": f"https://skills.sh/{repo}/{name}"}
            )
    return matches[:8]


def source_parts(url):
    if not isinstance(url, str) or len(url) > 600 or not url.isascii() or not url.isprintable():
        raise SkillError("Enter a public GitHub or skills.sh link.")
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        raise SkillError("Invalid skill link.") from None
    path = parts.path.strip("/").split("/")
    repo = "/".join(path[:2])
    if parts.scheme != "https" or not REPO.fullmatch(repo) or parts.query or parts.fragment:
        raise SkillError("Use a public HTTPS skill link without credentials or query parameters.")
    if parts.netloc == "skills.sh" and len(path) == 3 and valid_name(path[2]):
        return repo, "HEAD", None, path[2]
    if parts.netloc == "github.com" and len(path) == 2:
        return repo, "HEAD", "", None
    if parts.netloc == "github.com" and len(path) >= 4 and path[2] in ("tree", "blob"):
        ref, folder = path[3], path[4:]
    elif parts.netloc == "raw.githubusercontent.com" and len(path) >= 4:
        ref, folder = path[2], path[3:]
    else:
        raise SkillError("Use a GitHub folder, a GitHub SKILL.md link or a skills.sh skill page.")
    if folder and folder[-1] == "SKILL.md":
        folder.pop()
    if not re.fullmatch("[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", ref) or (
        folder and not safe_path("/".join(folder), allow_hidden=True)
    ):
        raise SkillError("Invalid branch or folder in skill link.")
    return repo, ref, "/".join(folder), None


def unpack(raw, source, folder, wanted):
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > 20000:
                raise SkillError("Repository contains too many files.")
            if folder is None:
                choices = [
                    e.filename.partition("/")[2].removesuffix("SKILL.md").rstrip("/")
                    for e in entries
                    if e.filename.endswith("/SKILL.md")
                ]
                matches = [p for p in choices if p.split("/")[-1] == wanted]
                if not matches and "" in choices:
                    matches = [""]
                if len(matches) != 1:
                    raise SkillError(
                        "Could not identify one matching skill. Use its GitHub folder link."
                    )
                folder = matches[0]
            prefix = folder + "/" if folder else ""
            files = {}
            total = 0
            for entry in entries:
                path = entry.filename.partition("/")[2]
                if entry.is_dir() or not path.startswith(prefix):
                    continue
                rel = path[len(prefix) :]
                if (
                    not safe_path(rel)
                    or rel in files
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                ):
                    raise SkillError("The skill contains an unsafe path, duplicate file or link.")
                total += entry.file_size
                if len(files) >= MAX_FILES or total > MAX_PACKAGE:
                    raise SkillError("Choose a smaller folder. Maximum 256 files and 8 MiB.")
                if entry.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
                    raise SkillError("Unsupported archive compression.")
                files[rel] = archive.read(entry)
            commit = archive.comment.strip()
            bundle = Bundle(
                source,
                files,
                commit.decode() if re.fullmatch(rb"[a-fA-F0-9]{40,64}", commit) else None,
            )
            if wanted and bundle.name != wanted:
                raise SkillError("The downloaded skill name differs from the search result.")
            return bundle
    except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error, UnicodeError):
        raise SkillError("The repository archive could not be read.") from None


async def download(url):
    repo, ref, folder, wanted = source_parts(url)
    raw = await fetch(f"https://codeload.github.com/{repo}/zip/{ref}", MAX_ARCHIVE)
    return await asyncio.to_thread(unpack, raw, url, folder, wanted)


def management(text):
    """Only a direct user request may start a public search or installation."""
    text = re.sub(
        r"^(?:(?:(?:hey|hi|ok|okay)[, ]+)?frankie?[,!. ]+)?(?:please )?(?:(?:can|could|would) you )?(?:please )?",
        "",
        text.strip(),
        flags=re.IGNORECASE,
    ).rstrip("?.!")
    if re.fullmatch(
        r"(?:list|show(?: me)?) (?:my |the )?(?:installed )?skills|what skills (?:do you have|are installed)",
        text,
        re.IGNORECASE,
    ):
        return "list", ""
    if match := re.fullmatch(
        r"(?:find|look up|search)(?: (?:online|the internet|the web|skills\.sh))?(?: for)? "
        r"(?:me )?(?:(?:a|some) )?(?:agent )?skills?(?: online)? (?:for |about |to |on |that )?(.+)",
        text,
        re.IGNORECASE,
    ):
        return "search", match[1]
    if match := re.fullmatch(
        r"(?:find(?: me)? (?:a |some )|search(?: the internet| online) for (?:a |some )?)([\w -]{2,80}) skills?(?: online)?",
        text,
        re.IGNORECASE,
    ):
        return "search", match[1]
    if match := re.fullmatch(
        r"install (?:the |this )?skill (?:from )?(https://\S+)", text, re.IGNORECASE
    ):
        return "install", match[1]
    if match := re.fullmatch(r"install (https://skills\.sh/\S+)", text, re.IGNORECASE):
        return "install", match[1]
    if match := re.fullmatch(
        r"install (?:the )?(?:skill (?:number )?([\w-]+)|([\w-]+) (?:skill|one|result))",
        text,
        re.IGNORECASE,
    ):
        return "choose", (match[1] or match[2]).lower()
    return None


def words(value):
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


@dataclass(frozen=True)
class Activation:
    name: str
    version: str
    review: str


def choose(text, catalog):
    """Prefer explicit names, then an unambiguous phrase or description match."""
    command = re.match(r"^\s*(?:/skill\s+|[$/])([\w-]+)\b", text, re.IGNORECASE)
    if command and (
        command[1].lower() in catalog or re.match(r"^\s*/skill\s", text, re.IGNORECASE)
    ):
        return command[1].lower(), True
    normalized = words(text)
    if re.search(
        r"\b(?:without|ignore|avoid|don t use|do not use) (?:the |any )?(?:[a-z0-9 ]+ )?skills?\b",
        normalized,
    ):
        return None, False
    if re.search(r"\b(?:don t|do not|never|not to) (?:use|apply|try)\b", normalized):
        return None, False
    matches = []
    for name in catalog:
        phrase = re.escape(words(name))
        if re.search(
            rf"\b(?:use|using|apply|try|invoke|with|activate) (?:(?:the|your|my|our|installed) )*(?:skill )?{phrase}\b"
            rf"|\b{phrase}(?: s)? skill\b",
            normalized,
        ) or re.search(rf"(?<!\S)(?:/skill\s+|\$){re.escape(name)}\b", text, re.IGNORECASE):
            matches.append(name)
    if len(matches) > 1:
        raise SkillError("Which installed skill should I use? Please name one.")
    if matches:
        return matches[0], True
    spoken = re.search(r"\buse (?:(?:your|the|my) )?(.{1,90}?) skill\b", normalized)
    if spoken and spoken[1] not in {"that", "this", "same", "previous"}:
        return spoken[1].replace(" ", "-"), True
    terms = set(normalized.split())
    stop = {
        "with",
        "this",
        "that",
        "from",
        "your",
        "have",
        "make",
        "want",
        "please",
        "need",
        "some",
        "into",
        "using",
        "skill",
        "when",
        "user",
        "create",
        "write",
        "help",
        "about",
        "would",
        "could",
        "should",
        "franki",
    }
    scores = {}
    for name, item in catalog.items():
        if item["trust"] != "trusted":
            continue
        phrase = words(name)
        if len(phrase) >= 3 and f" {phrase} " in f" {normalized} ":
            scores[name] = 100 + len(phrase)
            continue
        keywords = {word for word in words(item["description"]).split() if len(word) >= 4} - stop
        overlap = terms & keywords
        if len(overlap) >= 3 and len(overlap) >= min(5, len(keywords) / 3):
            scores[name] = len(overlap)
    best = max(scores.values(), default=0)
    matches = [name for name, score in scores.items() if score == best]
    return (matches[0] if len(matches) == 1 else None), False


class SkillLibrary:
    def __init__(self, settings):
        self.settings = settings
        self.root = Path.home() / ".franki" / "skills"
        self.shared = Path.home() / ".agents" / "skills"
        self.previews = {}
        self.results = {}

    def profile(self, name):
        return self.settings.data.get("skill_reviews", {}).get(name, {})

    def marker(self, profile):
        # A revision-specific latch keeps a detected change suspended across restarts,
        # even if the previous bytes are later restored. Never write into the skill.
        return self.settings.directory / ("skill-suspended-" + profile["review"])

    def suspended(self, profile):
        return profile.get("trust") in ACTIVE and self.marker(profile).exists()

    def suspend(self, name, profile):
        if profile.get("trust") in ACTIVE:
            try:
                self.marker(profile).touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                return
            self.settings.audit.record(
                "skills", "integrity", target=name, decision="deny", status="changed"
            )

    def save_profile(self, name, profile):
        profiles = {**self.settings.data.get("skill_reviews", {}), name: profile}
        self.settings.commit({**self.settings.data, "skill_reviews": profiles})

    def snapshot(self, path):
        """Hash the same bounded, regular files that can be reviewed or used."""
        if path.parent.parent.is_symlink() or path.parent.is_symlink() or path.is_symlink():
            raise SkillError("Linked skill folders are unsupported.")
        files = {}
        remaining = MAX_PACKAGE

        def fail(error):
            raise error

        for folder, dirs, names in path.walk(on_error=fail):
            for d in dirs:
                if not safe_path((folder / d).relative_to(path).as_posix()):
                    raise SkillError("Unsafe directory in skill.")
            for file in names:
                rel = (folder / file).relative_to(path).as_posix()
                if len(files) >= MAX_FILES or not safe_path(rel):
                    raise SkillError("Unsafe path or too many files in skill.")
                content = read_file(path.parent, path.name + "/" + rel, remaining)
                remaining -= len(content)
                if remaining < 0:
                    raise SkillError("Skill package exceeds 8 MiB.")
                files[rel] = content
        bundle = Bundle(str(path), files)
        if bundle.name != path.name:
            raise SkillError("Skill name no longer matches its folder.")
        return bundle

    def catalog(self, *, verify=True):
        items = {}
        disabled = self.settings.data.get("disabled_skills", [])
        for root in (self.root, self.shared):
            if root.parent.is_symlink() or root.is_symlink() or not root.is_dir():
                continue
            try:
                folders = sorted(root.iterdir())
            except OSError:
                continue
            for folder in folders:
                name = folder.name
                if (
                    not valid_name(name)
                    or name in items
                    or folder.is_symlink()
                    or not folder.is_dir()
                ):
                    continue
                profile = self.profile(name)
                trust = profile.get("trust", "disabled" if name in disabled else "unreviewed")
                changed = False
                try:
                    actual, description, _ = parse(read_file(root, name + "/SKILL.md"))
                    if actual != name:
                        raise SkillError("Name mismatch")
                    if profile and verify:
                        changed = self.snapshot(folder).version != profile["version"]
                except (SkillError, OSError):
                    if not profile:
                        continue
                    changed, description = (
                        True,
                        "Invalid or unreadable skill files. Restore a valid package before review.",
                    )
                if changed:
                    self.suspend(name, profile)
                changed = changed or self.suspended(profile)
                if changed:
                    trust = "unreviewed" if trust != "disabled" else trust
                items[name] = {
                    "name": name,
                    "description": description,
                    "source": str(folder),
                    "trust": trust,
                    "changed": changed,
                    "enabled": trust in ACTIVE,
                }
        return items

    def detail(self, name, catalog):
        if not isinstance(name, str) or name not in catalog:
            raise SkillError("Skill unavailable. Refresh Skills.")
        item = catalog[name]
        profile = self.profile(name)
        try:
            bundle = self.snapshot(Path(item["source"]))
        except (OSError, SkillError):
            self.suspend(name, profile)
            raise SkillError(
                "Invalid files or links. Restore a valid package to review this skill."
            ) from None
        changed = bool(profile and profile["version"] != bundle.version)
        if changed:
            self.suspend(name, profile)
        changed = changed or self.suspended(profile)
        return bundle, {
            **item,
            "changed": changed,
            "trust": "unreviewed" if changed else item["trust"],
            "grants": [] if changed else profile.get("grants", []),
            "review": profile.get("review", ""),
            "installed": profile.get("installed"),
            "origin": profile.get("origin"),
            "commit": profile.get("commit"),
            "changes": sorted(
                p
                for p in profile.get("hashes", {}).keys() | bundle.hashes.keys()
                if changed and profile["hashes"].get(p) != bundle.hashes.get(p)
            ),
        }

    def activate(self, proposal, timely):
        catalog = self.catalog(verify=False)
        bundle, item = self.detail(proposal.name, catalog)
        if (
            not timely()
            or item["changed"]
            or item["trust"] != "unreviewed"
            or not self.settings.response.share_files
        ):
            raise SkillError("This skill needs manual review in Skills.")
        self.review(
            bundle,
            item,
            {
                "version": proposal.version,
                "review": proposal.review,
                "trust": "restricted",
                "grants": [],
            },
        )
        return self.select("/skill " + proposal.name, True)

    def select(self, text, share_files, *, offer=False, previous=None):
        catalog = self.catalog(verify=False)
        name, explicit = choose(text, catalog)
        if previous and not explicit:
            if re.search(r"\b(?:without|avoid|don t|do not|never)\b", words(text)):
                return None
            name, explicit = choose(previous, catalog)
            if not explicit:
                if "skill" not in words(text).split():
                    return None
                raise SkillError("Which installed skill should I use?")
        if not name:
            return None
        item = catalog.get(name, {})
        if not item.get("enabled") and not (
            offer and explicit and item.get("trust") == "unreviewed" and not item["changed"]
        ):
            raise SkillError(
                f"Skill {name} needs review, is missing or disabled. Check the Skills tab."
            )
        if not share_files:
            if explicit:
                raise SkillError("Using skills requires file sharing with the response provider.")
            return None
        try:
            bundle, item = self.detail(name, catalog)
        except (SkillError, OSError):
            raise SkillError("Skill unavailable or changed. Review it in Skills.") from None
        if item["changed"]:
            raise SkillError("Skill files changed. Review the new version in Skills.")
        if item["trust"] == "unreviewed":
            return Activation(name, bundle.version, item["review"])
        return {
            **item,
            "markdown": bundle.markdown,
            "files": sorted(bundle.files),
            "version": bundle.version,
        }

    def current(self, skill):
        profile = self.profile(skill["name"])
        return (
            profile.get("trust") in ACTIVE
            and not self.suspended(profile)
            and profile["trust"] == skill["trust"]
            and profile["review"] == skill["review"]
            and profile["version"] == skill["version"]
            and profile["grants"] == skill["grants"]
            and self.settings.response.share_files
        )

    def verified(self, skill):
        if not self.current(skill):
            return False
        return self.checked_bundle(skill) is not None

    def checked_bundle(self, skill):
        profile = self.profile(skill["name"])
        try:
            bundle = self.snapshot(Path(skill["source"]))
            if bundle.version == skill["version"]:
                return bundle
        except (SkillError, OSError):
            pass
        if profile.get("review") == skill["review"]:
            self.suspend(skill["name"], profile)
        return None

    def resource(self, skill, path):
        if not self.current(skill) or path not in skill["files"]:
            raise SkillError("That skill file is unavailable.")
        bundle = self.checked_bundle(skill)
        if bundle is None:
            raise SkillError("Skill changed. Review it again.")
        return file_text(bundle.files[path])

    def review(self, bundle, item, data):
        trust, grants = data.get("trust"), data.get("grants")
        if data.get("version") != bundle.version or data.get("review") != item["review"]:
            raise SkillError("Files or permissions changed. Open the skill again.")
        available = options(self.settings)
        if (
            trust not in (*ACTIVE, "disabled")
            or not isinstance(grants, list)
            or not all(isinstance(grant, str) and grant in available for grant in grants)
        ):
            raise SkillError("Select a valid trust level and permissions.")
        if trust == "disabled":
            grants = []
        self.save_profile(
            bundle.name,
            {
                **self.profile(bundle.name),
                "version": bundle.version,
                "hashes": bundle.hashes,
                "trust": trust,
                "grants": sorted(set(grants)),
                "review": secrets.token_urlsafe(18),
            },
        )
        self.settings.audit.record("skills", "review", target=bundle.name, status=trust)
        return {"message": f"Saved {bundle.name} as {trust}."}

    def check_destination(self, bundle):
        if any(
            (root / bundle.name).exists() or (root / bundle.name).is_symlink()
            for root in (self.root, self.shared)
        ):
            raise SkillError(f"{bundle.name} already exists. Choose a different skill.")

    def install(self, bundle):
        self.check_destination(bundle)
        for folder in (self.root.parent, self.root):
            if folder.is_symlink():
                raise SkillError("Cannot install through a linked skills directory.")
            folder.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as staging:
            folder = Path(staging) / bundle.name
            for path, data in bundle.files.items():
                if not safe_path(path):
                    raise SkillError("Unsafe skill file path.")
                dest = folder / path
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with dest.open("xb") as stream:
                    stream.write(data)
                dest.chmod(0o600)
            self.check_destination(bundle)
            folder.rename(self.root / bundle.name)
        saved = Bundle(str(self.root / bundle.name), bundle.files)
        self.save_profile(
            bundle.name,
            {
                "trust": "unreviewed",
                "grants": [],
                "review": secrets.token_urlsafe(18),
                "version": saved.version,
                "hashes": saved.hashes,
                "origin": bundle.source,
                "commit": bundle.commit,
                "installed": datetime.now(UTC).isoformat(),
            },
        )
        self.settings.audit.record("skills", "install", target=bundle.name, status="unreviewed")
        return f"Installed {bundle.name} inactive. Review permissions in Skills to activate it."

    async def inspect_ai(self, client, bundle, provider):
        config = self.settings.response
        if config.provider != provider:
            raise SkillError("Provider changed. Reopen the skill before sending it for review.")
        if not config.ready or not config.share_files or not client:
            raise SkillError("AI review requires a configured model with file sharing enabled.")
        try:
            async with asyncio.timeout(90):
                return await ai_review(client, config, bundle.files)
        except Exception:  # noqa: BLE001 - Never expose provider data in the UI.
            raise SkillError("AI review unavailable. No permissions changed.") from None

    async def request(self, data, session, client=None):
        if not isinstance(data, dict):
            raise SkillError("Invalid request.")
        action, name = data.get("action"), data.get("name")
        if action == "search":
            return {"results": await search(data.get("query"))}
        if action == "preview":
            if "markdown" in data:
                if not isinstance(data["markdown"], str) or len(data["markdown"]) > MAX_MARKDOWN:
                    raise SkillError("Choose a SKILL.md text file up to 64 KiB.")
                bundle = Bundle("Local upload", {"SKILL.md": data["markdown"].encode()})
            else:
                bundle = await download(data.get("url"))
            self.check_destination(bundle)
            token = secrets.token_urlsafe(24)
            self.previews.pop(session, None)
            if len(self.previews) >= 5:
                self.previews.pop(next(iter(self.previews)))
            self.previews[session] = token, time.monotonic(), bundle
            return dict(
                await asyncio.to_thread(bundle.public),
                preview=token,
                provider=self.settings.response.provider,
            )
        if action == "install" or (action in ("read", "ai") and "preview" in data):
            record = self.previews.get(session)
            if not record or record[0] != data.get("preview") or time.monotonic() - record[1] > 600:
                raise SkillError("Review the skill again before installing.")
            if action == "ai":
                return await self.inspect_ai(client, record[2], data.get("provider"))
            if action == "read":
                path = data.get("path")
                if not isinstance(path, str) or path not in record[2].files:
                    raise SkillError("File not in this package.")
                return {"text": file_text(record[2].files[path])}
            del self.previews[session]
            return {"message": self.install(record[2])}
        catalog = await asyncio.to_thread(self.catalog, verify=action == "list")
        if action == "list":
            return {
                "skills": list(catalog.values()),
                "share_files": self.settings.response.share_files,
            }
        bundle, item = self.detail(name, catalog)
        if action == "view":
            return {
                **await asyncio.to_thread(bundle.public),
                **item,
                "options": options(self.settings),
                "provider": self.settings.response.provider,
            }
        if action == "review":
            return self.review(bundle, item, data)
        if data.get("version") != bundle.version:
            raise SkillError("Skill files changed. Reopen the skill.")
        if action == "ai":
            return await self.inspect_ai(client, bundle, data.get("provider"))
        if action == "read":
            path = data.get("path")
            if not isinstance(path, str) or path not in bundle.files:
                raise SkillError("File not in this skill.")
            return {"text": file_text(bundle.files[path])}
        raise SkillError("Invalid skills action.")

    async def manage(self, command, key, chat):
        action, value = command
        if action == "list":
            items = await asyncio.to_thread(self.catalog)
            return (
                "Installed skills: "
                + ", ".join(n + " (" + i["trust"] + ")" for n, i in items.items())
                if items
                else "No skills installed. Try “Find skills for CSV” or open Skills."
            )
        if action == "search":
            self.results.pop(key, None)
            rows = (await search(value))[: 5 if chat else 3]
            if not rows:
                return "No matching skills on skills.sh. Try a different search."
            if len(self.results) >= 32:
                self.results.pop(next(iter(self.results)))
            self.results[key] = time.monotonic(), rows
            lines = [
                f"{i}. {row['name']} from {row['repository']}"
                + (f" — {row['url']}" if chat else "")
                for i, row in enumerate(rows, 1)
            ]
            return "\n".join([*lines, "Say “Install skill one” to review the first result."])
        if action == "choose":
            timestamp, rows = self.results.get(key, (0, []))
            numbers = {
                "one": 1,
                "first": 1,
                "two": 2,
                "second": 2,
                "three": 3,
                "third": 3,
                "four": 4,
                "fourth": 4,
                "five": 5,
                "fifth": 5,
            }
            number = numbers.get(value, int(value) if re.fullmatch("[1-5]", value) else 0)
            matches = [
                row
                for index, row in enumerate(rows, 1)
                if index == number or (not number and row["name"] == value)
            ]
            if len(matches) != 1 or time.monotonic() - timestamp > 600:
                return "Find skills first, then choose a result by number within ten minutes."
            value = matches[0]["url"]
        bundle = await download(value)
        self.check_destination(bundle)
        await asyncio.to_thread(lambda: bundle.findings)
        return bundle


def file_text(data):
    if len(data) > MAX_MARKDOWN or b"\0" in data:
        raise SkillError("Only text files up to 64 KiB can be viewed.")
    try:
        return data.decode()
    except UnicodeError:
        raise SkillError("This file is not UTF-8 text.") from None
