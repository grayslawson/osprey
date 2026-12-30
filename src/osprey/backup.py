"""Backup and restore of what an operator set up: presets (with focus), the patrol, and Assist.

A bundle is one JSON document. It never holds credentials, tokens or pictures. ``parse`` checks
the whole thing before anything is touched, so a bad file changes nothing; the caller then
applies it camera by camera and puts back the pre-restore snapshot if any step fails.
"""

from __future__ import annotations

import errno
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from . import ptz
from .model import Preset
from .presets import MAX_PRESETS_PER_CAMERA, preset_from_entry
from .sentry_runtime import SentryConfig
from .version import get_version

FORMAT: Final = "osprey-backup"
FORMAT_VERSION: Final = 1
MAX_BYTES: Final = 2 * 1024 * 1024
KEEP_SNAPSHOTS: Final = 10


class BackupError(ValueError):
    """The bundle is not one this Osprey can restore."""


@dataclass
class CameraPart:
    presets: list[Preset] = field(default_factory=list)
    sentry: SentryConfig | None = None


def preset_dict(preset: Preset) -> dict[str, object]:
    p = preset.position
    return {"index": preset.index, "name": preset.name, "pan": p.pan, "tilt": p.tilt, "zoom": p.zoom, "focus": p.focus}


def bundle(cameras: dict[str, CameraPart], assist: object | None) -> dict[str, Any]:
    return {
        "format": FORMAT, "version": FORMAT_VERSION, "osprey": get_version(),
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cameras": {
            cid: {"presets": [preset_dict(p) for p in sorted(part.presets, key=lambda p: p.index)],
                  "sentry": part.sentry.as_dict() if part.sentry else None}
            for cid, part in cameras.items()
        },
        "assist": assist,
    }


def parse(raw: object) -> tuple[dict[str, CameraPart], object | None]:
    """Validate a whole bundle. Raises BackupError naming the first problem."""
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise BackupError("this is not an Osprey backup file")
    if raw.get("version") != FORMAT_VERSION:
        raise BackupError(f"backup format {raw.get('version')!r} is not supported by this Osprey")
    cameras = raw.get("cameras")
    if not isinstance(cameras, dict):
        raise BackupError("the backup has no cameras")
    out: dict[str, CameraPart] = {}
    for cid, entry in cameras.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("presets"), list):
            raise BackupError(f"camera {cid}: presets must be a list")
        presets: list[Preset] = []
        for item in entry["presets"]:
            try:
                presets.append(preset_from_entry(item.get("index") if isinstance(item, dict) else None, item))
            except ValueError as exc:
                raise BackupError(f"camera {cid}: {exc}") from None
        slots = [p.index for p in presets]
        names = [p.name.strip().casefold() for p in presets]
        if len(set(slots)) != len(slots) or len(set(names)) != len(names):
            raise BackupError(f"camera {cid}: preset slots and names must be unique")
        if ptz.SCRATCH_INDEX in slots:
            raise BackupError(f"camera {cid}: slot {ptz.SCRATCH_INDEX} is reserved")
        if len(presets) > MAX_PRESETS_PER_CAMERA:
            raise BackupError(f"camera {cid}: too many presets")
        sentry = None
        if entry.get("sentry") is not None:
            try:
                sentry = SentryConfig.from_mapping(entry["sentry"])
            except (ValueError, TypeError) as exc:
                raise BackupError(f"camera {cid}: {exc}") from None
        out[str(cid)] = CameraPart(presets, sentry)
    return out, raw.get("assist")


def write_snapshot(directory: Path, document: dict[str, Any]) -> Path:
    """Keep the state as it was before a restore (0600), and prune old snapshots."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = datetime.now(timezone.utc)
    stem = f"{now.strftime('pre-restore-%Y%m%dT%H%M%SZ')}-{now.microsecond:06d}"
    fd, temporary = tempfile.mkstemp(prefix=".snap-", dir=directory)
    path: Path | None = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=1, sort_keys=True)
        os.chmod(temporary, 0o600)
        for counter in range(1000):
            candidate = directory / f"{stem}-{counter:03d}.json"
            try:
                os.link(temporary, candidate)
                path = candidate
                break
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EXDEV):
                    raise
                try:
                    excl_fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    continue
                with os.fdopen(excl_fd, "w", encoding="utf-8") as handle:
                    json.dump(document, handle, indent=1, sort_keys=True)
                path = candidate
                break
        if path is None:
            raise OSError("could not allocate unique snapshot filename")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    for old in sorted(directory.glob("pre-restore-*.json"))[:-KEEP_SNAPSHOTS]:
        old.unlink(missing_ok=True)
    return path
