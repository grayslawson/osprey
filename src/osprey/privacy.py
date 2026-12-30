"""Privacy zones: rectangles Osprey blacks out of every picture it serves to the browser and to Assist.

What this is not: a camera-side mask. Nothing here is written to the camera, whose firmware has no
privacy-zone message Osprey knows (see docs/camera-models.md). The camera, ONVIF and RTSP still carry
the full picture to Frigate, which needs it. So a zone covers the console's live picture, snapshots,
preset thumbnails and the frames Assist reads, and it only matters while the camera is at the view
the zone was drawn on.

A zone belongs to a saved preset (a view). It applies when the head is within a small tolerance of
that preset. While the head is moving, and zones exist, the browser gets nothing rather than a
picture that might show a zone's area.
"""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import tempfile
import threading
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from .model import Camera

log = logging.getLogger("osprey.privacy")

FILE_VERSION: Final = 1
MAX_ZONES: Final = 16
NAME_MAX: Final = 64
MIN_SIDE: Final = 0.02
# How near a preset the head must be, as a share of the axis travel.
PAN_TILT_TOLERANCE: Final = 0.02
ZOOM_TOLERANCE: Final = 0.03
REDACT_TIMEOUT_SEC: Final = 5.0
CAMERA_SIDE: Final = {
    "supported": False,
    "reason": "The G5 PTZ has privacy zones in UniFi Protect, but Osprey knows no controller message that "
              "sets them, so none is written to the camera.",
}


class PrivacyError(ValueError):
    """The zones are not valid."""


@dataclass(frozen=True)
class Zone:
    name: str
    preset: int
    x: float
    y: float
    w: float
    h: float

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, "preset": self.preset, "x": self.x, "y": self.y, "w": self.w, "h": self.h}


def parse(raw: object, presets: set[int]) -> list[Zone]:
    """Validate a whole zone list. Every zone sits on a saved preset and inside the picture."""
    if not isinstance(raw, list) or len(raw) > MAX_ZONES:
        raise PrivacyError(f"zones must be a list of at most {MAX_ZONES}")
    out: list[Zone] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"name", "preset", "x", "y", "w", "h"}:
            raise PrivacyError("each zone needs name, preset, x, y, w and h")
        name, preset = item["name"], item["preset"]
        if not isinstance(name, str) or not name.strip() or len(name) > NAME_MAX:
            raise PrivacyError("a zone name must be 1-64 characters")
        if isinstance(preset, bool) or not isinstance(preset, int) or preset not in presets:
            raise PrivacyError(f"zone {name!r}: draw it while the camera is at a saved preset")
        box = [item[k] for k in "xywh"]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v == v for v in box):
            raise PrivacyError(f"zone {name!r}: x, y, w and h must be numbers")
        x, y, w, h = (float(item[k]) for k in "xywh")
        if w < MIN_SIDE or h < MIN_SIDE or x < 0 or y < 0 or x + w > 1.0001 or y + h > 1.0001:
            raise PrivacyError(f"zone {name!r}: it must lie inside the picture and be at least 2% on each side")
        out.append(Zone(name.strip(), preset, round(x, 4), round(y, 4), round(min(w, 1 - x), 4), round(min(h, 1 - y), 4)))
    return out


class PrivacyStore:
    """Atomic JSON in the state directory, keyed by camera MAC. A bad file means no zones, loudly."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.error("privacy zones file %s is unreadable (%s); fix or remove it", self.path, exc)
            return {}
        cameras = raw.get("cameras") if isinstance(raw, dict) else None
        return cameras if isinstance(cameras, dict) else {}

    def _read_for_save(self) -> dict[str, Any]:
        """Read existing cameras for a write; refuse to clobber a non-empty corrupt file."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        if not text.strip():
            return {}
        try:
            raw = json.loads(text)
        except ValueError as exc:
            log.error("refusing to overwrite corrupt privacy zones file %s: %s", self.path, exc)
            raise OSError(f"refusing to overwrite corrupt privacy zones file {self.path}: {exc}") from exc
        if not isinstance(raw, dict):
            log.error("refusing to overwrite corrupt privacy zones file %s: expected JSON object", self.path)
            raise OSError(f"refusing to overwrite corrupt privacy zones file {self.path}: expected JSON object")
        cameras = raw.get("cameras")
        if cameras is None and "cameras" not in raw:
            return {}
        if not isinstance(cameras, dict):
            log.error("refusing to overwrite corrupt privacy zones file %s: 'cameras' must be an object", self.path)
            raise OSError(f"refusing to overwrite corrupt privacy zones file {self.path}: 'cameras' must be an object")
        return cameras

    def load(self, mac: str) -> list[Zone]:
        with self._lock:
            entries = self._read().get(mac)
        out: list[Zone] = []
        for item in entries if isinstance(entries, list) else []:
            try:
                x, y, w, h = (float(item[k]) for k in "xywh")
                if not all(math.isfinite(v) for v in (x, y, w, h)):
                    raise ValueError("non-finite zone coordinate")
                if w < MIN_SIDE or h < MIN_SIDE or x < 0 or y < 0 or x + w > 1.0001 or y + h > 1.0001:
                    raise ValueError("zone out of bounds")
                out.append(Zone(str(item["name"]), int(item["preset"]), x, y, w, h))
            except (KeyError, TypeError, ValueError):
                log.error("ignoring a malformed privacy zone in %s", self.path)
        return out

    def save(self, mac: str, zones: list[Zone]) -> None:
        """Raises OSError when the file cannot be written or existing JSON is corrupt."""
        with self._lock:
            cameras = self._read_for_save()
            cameras[mac] = [z.as_dict() for z in zones]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".privacy-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump({"version": FILE_VERSION, "cameras": cameras}, handle, indent=1, sort_keys=True)
                os.replace(temporary, self.path)
            finally:
                with suppress(OSError):
                    if os.path.exists(temporary):
                        os.unlink(temporary)


def at_preset(camera: Camera, token: int) -> bool:
    preset = camera.presets.get(token)
    if preset is None:
        return False
    here, there = camera.motion.position, preset.position
    pan = abs(here.pan - there.pan) <= PAN_TILT_TOLERANCE * (camera.pan_range.maximum - camera.pan_range.minimum)
    tilt = abs(here.tilt - there.tilt) <= PAN_TILT_TOLERANCE * (camera.tilt_range.maximum - camera.tilt_range.minimum)
    zoom = abs(here.zoom - there.zoom) <= ZOOM_TOLERANCE * (camera.zoom_range.maximum - camera.zoom_range.minimum)
    return pan and tilt and zoom


def current(camera: Camera | None, zones: list[Zone]) -> tuple[list[Zone], bool]:
    """(zones that cover the picture now, whether to withhold it entirely)."""
    if camera is None or not zones:
        return [], False
    if camera.motion.status != "IDLE":
        return [], True
    return [z for z in zones if at_preset(camera, z.preset)], False


def key(zones: list[Zone], withhold: bool) -> str:
    return "all" if withhold else ",".join(f"{z.x}:{z.y}:{z.w}:{z.h}" for z in zones)


def video_filter(zones: list[Zone], withhold: bool) -> str:
    """FFmpeg drawbox chain that fills each zone (or the whole picture) with black. Empty for none."""
    if withhold:
        return "drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill"
    return ",".join(f"drawbox=x=iw*{z.x}:y=ih*{z.y}:w=iw*{z.w}:h=ih*{z.h}:color=black:t=fill" for z in zones)


def redact_jpeg(image: bytes, zones: list[Zone], withhold: bool = False) -> bytes | None:
    """The picture with its zones blacked out, or None when that cannot be done (fail closed)."""
    if not zones and not withhold:
        return image
    try:
        done = subprocess.run(  # noqa: S603
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-vf", video_filter(zones, withhold),
             "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "pipe:1"],
            input=image, capture_output=True, timeout=REDACT_TIMEOUT_SEC, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 and done.stdout.startswith(b"\xff\xd8") else None
