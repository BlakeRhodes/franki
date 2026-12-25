#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
uv audit --locked
uv run --locked --no-sync python -m franki.assets
