"""Embed only the host's public CA in the local PlatformIO build."""

import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

Import("env")  # noqa: F821
project = Path(env.subst("$PROJECT_DIR"))  # noqa: F821
public = Path(os.environ.get("FRANKI_CA", project.parents[1] / ".local/tls/ca.pem"))
if public.is_symlink() or not public.is_file():
    raise RuntimeError("Missing Echo CA. Run uv run --no-sync python -m franki.echo_tls first.")
root = x509.load_pem_x509_certificate(public.read_bytes())
root.verify_directly_issued_by(root)
if not root.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
    raise ValueError("Expected a Franki CA certificate")
print("Echo CA SHA-256:", root.fingerprint(hashes.SHA256()).hex())

# Re-encode the parsed certificate, never copy arbitrary input into the binary.
target = Path(env.subst("$BUILD_DIR")) / "trust"  # noqa: F821
target.mkdir(mode=0o700, parents=True, exist_ok=True)
header = target / "franki_ca.h"
pem = root.public_bytes(serialization.Encoding.PEM).decode("ascii")
contents = f'''#pragma once
static const char FRANKI_CA[] = R"PEM({pem})PEM";
constexpr int64_t CA_START = {int(root.not_valid_before_utc.timestamp())}LL;
constexpr int64_t CA_END = {int(root.not_valid_after_utc.timestamp())}LL;
'''
if not header.exists() or header.read_text() != contents:
    header.write_text(contents)
env.Append(CPPPATH=[str(target)])  # noqa: F821
