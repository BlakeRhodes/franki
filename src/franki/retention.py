"""Retention applies only to franki capture files and audit events, never to memories."""

import json
import os
import re
import shutil
import stat
import time

from franki.storage import fingerprint, write_private

MIB = 1024**2
QUEUE_SIZE = 8
SPEECH_LIMIT = 8 * MIB
DEFAULTS = {"audio": 0, "transcripts": 0, "responses": 0, "audit": 0, "storage_mib": 2048}
CAPTURE = re.compile(r"(?:atom|browser|chat)-[0-9a-f]{32}")
TRANSCRIPTS = (".txt", ".json")
RESPONSES = (
    ".response.txt",
    ".response.json",
    ".speech.json",
    ".timing.json",
    ".events.jsonl",
)


def validate(values):
    if not isinstance(values, dict) or values.keys() != DEFAULTS.keys():
        raise ValueError("Supply all retention periods and the storage limit.")
    for key, value in values.items():
        low, high = (64, 65536) if key == "storage_mib" else (0, 3650)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"Use a whole number between {low} and {high} for {key}.")
    return dict(values)


def source_state(directory, recording):
    if not recording or not re.fullmatch(
        r"(?:[A-Za-z0-9_-]+\.wav|chat-[0-9a-f]{32}\.json)", recording
    ):
        raise ValueError("No associated source recording.")
    folder = directory / "recordings"
    if folder.is_symlink():
        raise ValueError("Unsafe recording folder.")
    path = folder / recording
    state = {"recording": recording, "files": {}}
    for suffix in (".wav", *TRANSCRIPTS):
        file = path.with_suffix(suffix)
        try:
            info = file.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unsafe recording file.")
        state["files"][suffix] = list(fingerprint(info))
    return state


def remove_sources(directory, recording, expected):
    state = source_state(directory, recording)
    if not state["files"] or state != expected:
        raise ValueError("Recording changed since approval.")
    path = directory / "recordings" / recording
    for suffix in state["files"]:
        path.with_suffix(suffix).unlink()


def usage(directory):
    total = 0
    for folder in (
        directory / "recordings",
        directory / "speech",
        *(directory / "images" / part for part in ("uploads", "generated", "thumbnails")),
    ):
        if folder.is_symlink():
            raise ValueError("Unsafe recording folder.")
        if folder.is_dir():
            with os.scandir(folder) as items:
                for entry in items:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        continue
    return total


def has_capacity(settings, outstanding=0, recording_bytes=0):
    # Reserve room for input, bounded synthesized audio and metadata for
    # each accepted recording before acknowledging another capture.
    needed = recording_bytes + (outstanding + 1) * (SPEECH_LIMIT + 2 * MIB)
    try:
        return (
            usage(settings.directory) + needed <= settings.retention["storage_mib"] * MIB
            and shutil.disk_usage(settings.directory).free >= needed + 128 * MIB
        )
    except (OSError, ValueError):
        return False


def expire(settings, now=None):
    limits = settings.retention
    now = time.time() if now is None else now
    if limits["audit"]:
        settings.audit.prune(now - limits["audit"] * 86400)
    if not any(limits[k] for k in ("audio", "transcripts", "responses")):
        return
    for name in ("recordings", "speech"):
        folder = settings.directory / name
        if folder.is_symlink() or not folder.is_dir():
            continue
        for path in folder.iterdir():
            stem, dot, tail = path.name.partition(".")
            suffix = dot + tail
            if not CAPTURE.fullmatch(stem):
                continue
            if suffix == ".wav":
                group = "audio"
            elif name == "recordings" and suffix in TRANSCRIPTS:
                group = "transcripts"
            elif name == "recordings" and suffix in RESPONSES:
                group = "responses"
            else:
                continue
            days = limits[group]
            if not days:
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime > now - days * 86400:
                continue
            # Missing sidecars on an existing WAV ordinarily trigger startup
            # recovery. Leave a content-free terminal status to prevent replay.
            if suffix in (".json", ".response.json") and (folder / (stem + ".wav")).exists():
                write_private(path, json.dumps({"status": "expired", "text": ""}))
            else:
                path.unlink()
