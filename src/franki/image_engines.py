"""Per-request image engines. Only the local adapter launches a process."""

import asyncio
import base64
import json
import os
import secrets
import signal
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import ClassVar

import httpx

from franki.destinations import direct_client, validate_url
from franki.image_assets import EXECUTABLE, PROFILES, verify_runtime

MAX_BYTES = 12 * 1024**2
SIZES = ("1024x1024", "1536x1024", "1024x1536", "512x512")
QUALITY = ("Draft", "Balanced", "High")


class ImageError(ValueError):
    """Safe to return to the user."""


@dataclass(frozen=True)
class ImageSettings:
    enabled: bool = False
    engine: str = "stable-diffusion.cpp"
    profile: str = "Z-Image-Turbo"
    device: str = "auto"
    offload: bool = True
    executable: str = ""
    diffusion: str = ""
    encoder: str = ""
    vae: str = ""
    size: str = "1024x1024"
    quality: str = "Balanced"
    seed: int | None = None
    server: str = ""
    server_model: str = ""
    token: str = field(default="", repr=False)
    openai_model: str = "gpt-image-2.5-flare"
    acknowledge: bool = False

    @property
    def local(self):
        return ENGINES[self.engine].capabilities["local"]

    def public(self):
        data = asdict(self)
        data["token_set"] = bool(data.pop("token"))
        return data

    def updated(self, values):
        if not isinstance(values, dict) or values.keys() - (asdict(self).keys() | {"clear_token"}):
            raise ImageError("Invalid image settings.")
        changes = values.copy()
        clear = changes.pop("clear_token", False)
        if type(clear) is not bool:
            raise ImageError("Invalid credential option.")
        if clear or (
            changes.get("server", self.server) != self.server and not changes.get("token")
        ):
            changes["token"] = ""
        config = ImageSettings(**(asdict(self) | changes))
        config.validate()
        return config

    def validate(self):
        for key, value in asdict(self).items():
            if key == "seed":
                if value is not None and (type(value) is not int or not 0 <= value <= 2147483647):
                    raise ImageError("Use a seed from 0 to 2147483647, or leave it blank.")
            elif type(value) is not type(getattr(ImageSettings, key)) or (
                isinstance(value, str)
                and (not value.isprintable() or len(value) > 1024 or value.strip() != value)
            ):
                raise ImageError("Invalid image setting.")
        if (
            self.engine not in ENGINES
            or self.profile not in PROFILES
            or self.quality not in QUALITY
            or self.size not in SIZES
        ):
            raise ImageError("Choose a supported engine, profile, size and quality.")
        if self.device not in {"auto", "cpu"} and not (
            self.device.isdecimal() and len(self.device) < 3
        ):
            raise ImageError("Choose automatic, CPU or a GPU index.")
        if self.token and (not self.token.isascii() or " " in self.token):
            raise ImageError("Invalid bearer token.")
        if self.server:
            validate_url(self.server, bearer=bool(self.token))
        for path in (self.executable, self.diffusion, self.encoder, self.vae):
            if path and not Path(path).is_absolute():
                raise ImageError("Use absolute paths for existing installations.")
        if self.executable and Path(self.executable).name != "sd-cli":
            raise ImageError("Choose the full path to sd-cli.")
        if self.enabled:
            ENGINES[self.engine].validate(self)


@dataclass(frozen=True)
class Request:
    prompt: str

    def __post_init__(self):
        if (
            not isinstance(self.prompt, str)
            or not self.prompt.strip()
            or len(self.prompt) > 4000
            or "\0" in self.prompt
        ):
            raise ImageError("Supply one image prompt of up to 4,000 characters.")


@dataclass(frozen=True)
class Result:
    data: bytes = field(repr=False)
    model: str
    seed: int | None = None


class Engine:
    capabilities: ClassVar = {"text_to_image": True, "seed": False, "local": False}

    async def discover(self):
        return {**self.capabilities, "models": await self.models()}

    def __init__(self, settings, config):
        self.settings = settings
        self.config = config
        self.task = None

    @staticmethod
    def validate(config):
        pass

    async def models(self):
        raise NotImplementedError

    async def check(self):
        if self.model not in (await self.discover())["models"]:
            raise ImageError("The server did not list the selected model.")

    async def _generate(self, request):
        raise NotImplementedError

    async def generate(self, request):
        if not self.config.enabled:
            raise ImageError("Enable image generation first.")
        self.validate(self.config)
        if self.task:
            raise ImageError("This engine is already generating an image.")
        self.task = asyncio.create_task(self._generate(request))
        try:
            async with asyncio.timeout(300):
                return await self.task
        except TimeoutError:
            raise ImageError("Image generation timed out. Check Images before retrying.") from None
        finally:
            self.task = None

    async def cancel(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def close(self):
        await self.cancel()


async def process(args, env=None, cwd=None):
    proc = await asyncio.create_subprocess_exec(
        *args,
        env=env,
        cwd=cwd,
        start_new_session=True,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        tail = b""
        while chunk := await proc.stdout.read(65536):
            tail = (tail + chunk)[-16384:]
        return await proc.wait(), tail.decode(errors="replace")
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()


async def devices():
    try:
        async with asyncio.timeout(5):
            code, out = await process(
                [
                    "nvidia-smi",
                    "--query-gpu=index,uuid,memory.free",
                    "--format=csv,noheader,nounits",
                ]
            )
        if not code:
            return {
                index: (uuid, int(free))
                for index, uuid, free in (line.split(", ") for line in out.splitlines())
            }
    except (OSError, TimeoutError, ValueError):
        pass
    return {}


class LocalEngine(Engine):
    capabilities: ClassVar = {"text_to_image": True, "seed": True, "local": True}

    async def models(self):
        return list(PROFILES)

    def paths(self):
        cfg = self.config
        root = self.settings.directory.resolve()
        paths = {
            k: Path(getattr(cfg, k)) if getattr(cfg, k) else asset.path(root)
            for k, asset in PROFILES[cfg.profile].components().items()
        }
        paths["executable"] = Path(cfg.executable) if cfg.executable else root / EXECUTABLE
        for key, asset in PROFILES[cfg.profile].components().items():
            path = paths[key]
            if not getattr(cfg, key) and path.is_file() and path.stat().st_size != asset.size:
                raise ImageError(f"Unexpected {key} file size. Reinstall this model.")
        for key, path in paths.items():
            if not path.is_file() or not os.access(
                path, os.X_OK if key == "executable" else os.R_OK
            ):
                raise ImageError(
                    f"Missing or inaccessible {key}. Check paths or use Manage models."
                )
        return paths

    async def device(self):
        cfg = self.config
        env = {
            k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH") if k in os.environ
        }
        if cfg.device == "cpu":
            return ["--backend", "cpu"], env
        cards = await devices()
        if not cards and cfg.device == "auto" and cfg.executable:
            return ["--offload-to-cpu"] if cfg.offload else [], env
        index = (
            max(cards, key=lambda k: cards[k][1], default=None)
            if cfg.device == "auto"
            else cfg.device
        )
        if index not in cards:
            raise ImageError("GPU unavailable. Check the driver or select CPU.")
        uuid, free = cards[index]
        if free < (1900 if cfg.offload else 7800):
            raise ImageError(
                "Too little free GPU memory. Enable CPU offloading, free VRAM or choose another device."
            )
        env["CUDA_VISIBLE_DEVICES"] = uuid
        flags = ["--backend", "cuda0"]
        if cfg.offload:
            flags += ["--offload-to-cpu", "--max-vram", f"{(free - 640) / 1024:.2f}"]
            if free < 6500:
                flags += ["--vae-tiling"]
        return flags, env

    async def check(self):
        paths = self.paths()
        if not self.config.executable:
            await asyncio.to_thread(verify_runtime, self.settings.directory)
        flags, env = await self.device()
        code, output = await process([paths["executable"], "--list-devices"], env)
        if code or ("cuda0" in flags and "CUDA0" not in output):
            raise ImageError("sd-cli could not initialize the selected device.")

    async def _generate(self, request):
        cfg = self.config
        profile = PROFILES[cfg.profile]
        paths = self.paths()
        if not cfg.executable:
            await asyncio.to_thread(verify_runtime, self.settings.directory)
        flags, env = await self.device()
        seed = cfg.seed if cfg.seed is not None else secrets.randbelow(2**31)
        width, height = cfg.size.split("x")
        steps = profile.steps + (-2, 0, 2)[QUALITY.index(cfg.quality)]
        root = self.settings.directory.resolve() / "images"
        root.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            target = Path(tmp) / "result.png"
            code, log = await process(
                [
                    paths["executable"],
                    *flags,
                    "--diffusion-model",
                    paths["diffusion"],
                    "--llm",
                    paths["encoder"],
                    "--vae",
                    paths["vae"],
                    "--steps",
                    str(steps),
                    "--sampling-method",
                    profile.sampler,
                    "--cfg-scale",
                    str(profile.guidance),
                    "-W",
                    width,
                    "-H",
                    height,
                    "-s",
                    str(seed),
                    "-o",
                    target,
                    "-p",
                    request.prompt,
                ],
                env,
                tmp,
            )
            if code or not target.is_file():
                if any(x in log.lower() for x in ("memory", "alloc", "vram", "cuda error")):
                    raise ImageError(
                        "GPU allocation failed. Free VRAM, lower resolution or enable CPU offloading."
                    )
                raise ImageError(
                    "sd-cli failed. Check component compatibility and device settings."
                )
            if target.stat().st_size > MAX_BYTES:
                raise ImageError("Generated file exceeds 12 MiB.")
            return Result(target.read_bytes(), cfg.profile, seed)


class CompatibleEngine(Engine):
    @staticmethod
    def validate(config):
        validate_url(config.server, bearer=bool(config.token))
        if not config.server_model:
            raise ImageError("Specify a server model.")

    def __init__(self, settings, config):
        super().__init__(settings, config)
        self.url = config.server.rstrip("/")
        self.model = config.server_model
        self.key = config.token

    async def send(self, path, payload=None):
        self.validate(self.config)
        headers = {"Authorization": "Bearer " + self.key} if self.key else {}
        async with (
            direct_client(timeout=290) as client,
            client.stream(
                "POST" if payload else "GET", self.url + path, headers=headers, json=payload
            ) as response,
        ):
            if response.status_code != 200:
                raise ImageError(
                    f"Image server returned HTTP {response.status_code}. Check credentials and settings."
                )
            body = bytearray()
            async for chunk in response.aiter_bytes(65536):
                body.extend(chunk)
                if len(body) > MAX_BYTES * 4 // 3 + 65536:
                    raise ImageError("Image server response too large.")
            return json.loads(body)

    async def models(self):
        return [r["id"] for r in (await self.send("/models"))["data"]]

    def options(self):
        return {"response_format": "b64_json"}

    async def _generate(self, request):
        payload = dict(
            model=self.model, prompt=request.prompt, n=1, size=self.config.size, **self.options()
        )
        item = (await self.send("/images/generations", payload))["data"][0]
        if "b64_json" not in item:
            raise ImageError("The server must return b64_json image data.")
        return Result(base64.b64decode(item["b64_json"], validate=True), self.model)


class OpenAIEngine(CompatibleEngine):
    def __init__(self, settings, config):
        super().__init__(settings, config)
        self.url = "https://api.openai.com/v1"
        self.model = config.openai_model
        self.key = settings.response.api_key
        if not self.key:
            raise ImageError("Save an OpenAI API key under Model & character.")

    @staticmethod
    def validate(config):
        if (
            not config.acknowledge
            or not config.openai_model.startswith("gpt-image-")
            or config.size == "512x512"
        ):
            raise ImageError(
                "Select a GPT Image model and supported size, and accept OpenAI cost and privacy terms."
            )

    def options(self):
        return {"quality": ("low", "medium", "high")[QUALITY.index(self.config.quality)]}


ENGINES = {
    "stable-diffusion.cpp": LocalEngine,
    "compatible": CompatibleEngine,
    "openai": OpenAIEngine,
}


async def execute(settings, request=None):
    config = settings.images
    config.validate()
    engine = ENGINES[config.engine](settings, config)
    try:
        if request is None:
            async with asyncio.timeout(20):
                await engine.check()
            return
        return await engine.generate(request)
    except ImageError:
        raise
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):
        raise ImageError(
            "Image engine unavailable or returned invalid data. Check the engine and model."
        ) from None
    finally:
        await engine.close()
