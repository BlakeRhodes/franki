"""Pinned, size-limited local model downloads. Verify even previously cached files."""

import hashlib
import os
import tempfile
from pathlib import Path
from urllib.request import urlopen

WHISPER_REVISION = "d1d751a5f8271d482d14ca55d9e2deeebbae577f"
PIPER_REVISION = "6f75de497640247e030d7607ac2a5fe335b6f8e9"
WHISPER = {
    "config.json": (2657, "666a9605530ac1f61fa8177f3702b4dacec9966749e42610839fcc32661d5fae"),
    "model.bin": (483545366, "62b2a45b05ee59acb4a5341b33ee35e041395d378d418a18acfe4c9e768ee37a"),
    "tokenizer.json": (2128466, "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df"),
    "vocabulary.txt": (422309, "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf"),
}
PIPER = {
    "en_US-lessac-medium.onnx": (
        63201294,
        "5efe09e69902187827af646e1a6e9d269dee769f9877d17b16b1b46eeaaf019f",
    ),
    "en_US-lessac-medium.onnx.json": (
        4885,
        "efe19c417bed055f2d69908248c6ba650fa135bc868b0e6abb3da181dab690a0",
    ),
}


def verify(path, size, digest):
    if path.is_file() and path.stat().st_size == size:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == digest:
                return
    raise ValueError(f"Model integrity check failed for {path.name}")


def prepare(folder, base, manifest):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, (size, digest) in manifest.items():
        target = folder / name
        if target.exists() or target.is_symlink():
            verify(target, size, digest)
            continue
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            path = Path(tmp) / name
            with urlopen(base + name, timeout=60) as source, path.open("xb") as stream:
                remaining = size
                while chunk := source.read(min(1024**2, remaining + 1)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("Oversized model download.")
                    stream.write(chunk)
            verify(path, size, digest)
            path.chmod(0o600)
            os.replace(path, target)
    return folder


def whisper(folder):
    snapshot = folder / "models--Systran--faster-whisper-small.en" / "snapshots" / WHISPER_REVISION
    if (snapshot / "preprocessor_config.json").exists():
        raise ValueError("Unexpected Whisper preprocessor configuration.")
    return prepare(
        snapshot,
        f"https://huggingface.co/Systran/faster-whisper-small.en/resolve/{WHISPER_REVISION}/",
        WHISPER,
    )


def piper(folder):
    return prepare(
        folder,
        f"https://huggingface.co/rhasspy/piper-voices/resolve/{PIPER_REVISION}/en/en_US/lessac/medium/",
        PIPER,
    )


if __name__ == "__main__":
    root = Path(".local")
    whisper(root / "models")
    piper(root / "voices")
    print("Verified Whisper and Piper assets.")
