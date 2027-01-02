"""Optional, pinned stable-diffusion.cpp CUDA runtime and complete model profiles."""

import argparse
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from franki.assets import prepare, verify

RELEASE = "master-1352-400a530"
ARCHIVE = "sd-master-400a530-bin-Linux-Ubuntu-24.04-x86_64-cuda12.zip"
RUNTIME = Path("engines/stable-diffusion-cpp")
EXECUTABLE = RUNTIME / RELEASE / "sd-cli"


@dataclass(frozen=True)
class Asset:
    folder: Path
    source: str
    name: str
    size: int
    sha256: str
    license: str = "Apache-2.0"

    def path(self, root):
        return root / self.folder / self.name

    def install(self, root):
        prepare(root / self.folder, self.source, {self.name: (self.size, self.sha256)})


ENGINE = Asset(
    RUNTIME,
    f"https://github.com/leejet/stable-diffusion.cpp/releases/download/{RELEASE}/",
    ARCHIVE,
    1110108999,
    "371de58a09cde25469771796e8d7fdd49d81d902bd8c722ec7bf110aa2abb4ef",
    "MIT · bundled CUDA libraries subject to NVIDIA terms",
)


def weights(folder, repo, name, size, digest):
    return Asset(
        Path("models/images") / folder, f"https://huggingface.co/{repo}/", name, size, digest
    )


@dataclass(frozen=True)
class Profile:
    diffusion: Asset
    encoder: Asset
    vae: Asset
    steps: int
    sampler: str = "euler"
    guidance: float = 1.0

    def components(self):
        return {"diffusion": self.diffusion, "encoder": self.encoder, "vae": self.vae}


PROFILES = {
    "Z-Image-Turbo": Profile(
        weights(
            "diffusion",
            "leejet/Z-Image-Turbo-GGUF/resolve/c61c0e422dc8b541b7548cf33a4ef8302b0f8085",
            "z_image_turbo-Q4_K.gguf",
            3864250304,
            "14b375ab4f226bc5378f68f37e899ef3c2242b8541e61e2bc1aff40976086fbd",
        ),
        weights(
            "text-encoders",
            "unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/a06e946bb6b655725eafa393f4a9745d460374c9",
            "Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
            2497281120,
            "3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597",
        ),
        weights(
            "vae",
            "Comfy-Org/z_image_turbo/resolve/6fc90a3b1b653e935a0d175e260736de25b84df5/split_files/vae",
            "ae.safetensors",
            335304388,
            "afc8e28272cd15db3919bacdb6918ce9c1ed22e96cb12c4d5ed0fba823529e38",
        ),
        8,
    ),
    "FLUX.2 Klein 4B": Profile(
        weights(
            "diffusion",
            "leejet/FLUX.2-klein-4B-GGUF/resolve/3b1f5a9dc3abb32238b053aeb3d823c30afdacbd",
            "flux-2-klein-4b-Q4_0.gguf",
            2460378560,
            "d1023499ef3f2f82ff7c50e6778495195c1b6cc34835741778868428111f9ff4",
        ),
        weights(
            "text-encoders",
            "unsloth/Qwen3-4B-GGUF/resolve/22c9fc8a8c7700b76a1789366280a6a5a1ad1120",
            "Qwen3-4B-Q4_K_M.gguf",
            2497281312,
            "f6f851777709861056efcdad3af01da38b31223a3ba26e61a4f8bf3a2195813a",
        ),
        weights(
            "vae",
            "Comfy-Org/flux2-klein-4B/resolve/5b3abca5c0dc1ecd4eaf3340868d09063fc1c965/split_files/vae",
            "flux2-vae.safetensors",
            336211292,
            "868fe7b343cc8f3a19dbcfcafbc3d5f888802be3f89bd81b65b3621a066ce8f3",
        ),
        4,
    ),
}


def manifest(root, profile):
    files = []
    needed = 0
    for asset in (ENGINE, *PROFILES[profile].components().values()):
        path = asset.path(root)
        cached = path.is_file() and path.stat().st_size == asset.size
        if not cached:
            needed += asset.size
        files.append(
            {"name": asset.name, "bytes": asset.size, "license": asset.license, "cached": cached}
        )
    if not (root / EXECUTABLE).exists():
        needed += 1_700_000_000
    return {"files": files, "required": needed, "free": shutil.disk_usage(root).free}


def verify_runtime(root):
    verify(
        root / EXECUTABLE,
        7682752,
        "9d01e32f8b3a40be6ec3604a1e1b0d3e6c56d0d9e58433f6dd443b1732122593",
    )


def install(root, profile):
    info = manifest(root, profile)
    if info["required"] > info["free"]:
        raise ValueError("Free more disk space before installing.")
    ENGINE.install(root)
    if not (root / EXECUTABLE).exists():
        # The verified Linux release includes relative symlinks for its shared libraries.
        with tempfile.TemporaryDirectory(dir=root / RUNTIME) as folder:
            subprocess.run(
                ["/usr/bin/unzip", "-q", ENGINE.path(root), "-d", folder], check=True, timeout=180
            )
            Path(folder).rename(root / EXECUTABLE.parent)
    verify_runtime(root)
    for asset in PROFILES[profile].components().values():
        asset.install(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=PROFILES, default="Z-Image-Turbo")
    parser.add_argument("--data-dir", type=Path, default=Path(".local"))
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = manifest(args.data_dir, args.model)
    for item in info["files"]:
        print(
            item["name"],
            item["bytes"],
            "bytes",
            item["license"],
            "cached" if item["cached"] else "",
        )
    print(info["required"], "bytes needed,", info["free"], "bytes free.")
    if args.install:
        install(args.data_dir, args.model)
        print("Verified image assets.")
    else:
        print("Add --install to download and verify.")


if __name__ == "__main__":
    main()
