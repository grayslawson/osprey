"""Safe Frigate config writer shared by Kestrel and Osprey. See docs/frigate-writer.md.

Stdlib only. Read-only unless ``Writer(..., allow_write=True)``. ONE writer per Frigate (Kestrel if present, else Osprey).
Endpoints (Frigate 0.18, frigate/api/app.py): GET /api/version, /api/config, /api/config/raw, /api/config/schema.json;
PUT /api/config/set (JSON body: config_data, requires_restart, update_topic); POST /api/config/save?save_option=...
(text body, whole YAML).
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

SUPPORTED_VERSIONS = ("0.18", "0.17")  # current stable + previous; anything else is refused
NAMED_MASKS_FROM = (0, 18)  # before this, masks were bare coordinate lists: zones only
DEFAULT_PREFIX = "rv_"  # preserved for backward compatibility with existing Frigate configs; everything else is "not ours"
SETTLE = 10.0  # seconds a read-back may wait: Frigate applies /api/config/set asynchronously (about 2 s on 0.17)
_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CAM = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

Kind = Literal["zone", "motion_mask", "object_mask"]
ExpectKind = Literal["zone", "motion_mask", "object_mask", "setting", "profile", "profile_zone", "profile_setting"]
_SECTION = {"zone": "zones", "motion_mask": "motion", "object_mask": "objects"}
PROFILES_FROM = (0, 18)  # Frigate Profiles and runtime zone toggles (verified in the 0.18.0 source)
_SETTING_FIXED = {("review", "alerts"), ("review", "detections"), ("detect", "stationary"), ("audio",), ("detect",), ("ffmpeg",),
                  ("record",)}
# nodes where only these keys may be written
_SETTING_KEYS: dict[tuple[str, ...], set[str]] = {("detect",): {"width", "height", "fps"}, ("ffmpeg",): {"hwaccel_args"}}
_SETTING_LABELLED = {("objects", "filters"), ("audio", "filters")}
_PROFILE_SETTING_EXTRA = {("notifications",), ("objects",)}  # ("objects",) only with the key "track" (see _keys_ok)
_UNORDERED = {"labels", "required_zones", "listen", "objects"}  # lists whose order means nothing
_MAX_RESPONSE_BYTES = 20 * 1024 * 1024  # 20 MiB


class FrigateError(Exception):
    """Network, HTTP or protocol failure."""


class WriteRefused(FrigateError):
    """A safety rule said no (read-only, version, locked, foreign, stale, approval)."""


def _cam(name: str) -> str:
    if not _CAM.match(name):
        raise ValueError(f"bad camera name: {name!r}")
    return name


def _fmt_ts(ts: float) -> str:
    return f"{ts:.3f}".rstrip("0").rstrip(".") or "0"


class FrigateClient:
    """HTTP client. ``get`` is public; the only write path is the private ``_send``, used by Writer."""

    def __init__(self, base_url: str, token_file: str | None = None, timeout: float = 20) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("frigate url must be http(s)")
        self.base, self.timeout, self.token_file = base_url.rstrip("/"), timeout, token_file

    def _headers(self) -> dict[str, str]:
        if not self.token_file:
            return {}
        try:
            return {"Authorization": f"Bearer {Path(self.token_file).read_text(encoding='utf-8').strip()}"}
        except OSError as exc:
            raise FrigateError("token file unreadable") from exc

    def _open(self, method: str, path: str, params: dict[str, str] | None, data: bytes | None, ctype: str | None) -> bytes:
        q = urllib.parse.urlencode(params or {})
        headers = self._headers()
        if ctype:
            headers["Content-Type"] = ctype
        req = urllib.request.Request(f"{self.base}{path}{'?' + q if q else ''}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                out: bytes = r.read(_MAX_RESPONSE_BYTES + 1)
                if len(out) > _MAX_RESPONSE_BYTES:
                    raise FrigateError(f"response too large for {method} {path}")
                return out
        except urllib.error.HTTPError as exc:
            detail = exc.read(300).decode("utf-8", "replace") if exc.fp else ""
            raise FrigateError(f"http {exc.code} for {method} {path}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise FrigateError(f"network: {type(exc).__name__}") from None

    def get(self, path: str, **params: Any) -> bytes:
        return self._open("GET", path, {k: str(v) for k, v in params.items() if v is not None}, None, None)

    def _send(self, method: str, path: str, params: dict[str, str], body: dict[str, Any] | str) -> bytes:
        if isinstance(body, str):
            return self._open(method, path, params, body.encode(), "text/plain")
        return self._open(method, path, params, json.dumps(body).encode(), "application/json")

    def json(self, path: str, **params: Any) -> Any:
        try:
            return json.loads(self.get(path, **params))
        except ValueError:
            raise FrigateError(f"non-json reply for {path}") from None

    def version(self) -> str:
        return self.get("/api/version").decode().strip()

    def config(self) -> dict[str, Any]:
        d = self.json("/api/config")
        if not isinstance(d, dict):
            raise FrigateError("config is not an object")
        return d

    def schema(self) -> dict[str, Any]:
        d = self.json("/api/config/schema.json")
        if not isinstance(d, dict):
            raise FrigateError("schema is not an object")
        return d

    def latest(self, camera: str, height: int = 720) -> bytes:
        """The newest picture of a camera (JPEG bytes)."""
        return self.get(f"/api/{_cam(camera)}/latest.jpg", h=height)

    def recording_snapshot(self, camera: str, ts: float, height: int = 720) -> bytes:
        """A JPEG cut from the recording at unix time ``ts``."""
        return self.get(f"/api/{_cam(camera)}/recordings/{ts:.3f}/snapshot.jpg", height=height)

    def events(self, camera: str | None = None, limit: int = 100, after: float | None = None, before: float | None = None,
               label: str | None = None) -> list[dict[str, Any]]:
        """Frigate's event history (newest first), optionally for one camera, label and time window. Never None."""
        d = self.json("/api/events", cameras=_cam(camera) if camera else None, limit=limit,
                      after=None if after is None else _fmt_ts(after), before=None if before is None else f"{before:.0f}",
                      labels=label)
        return [e for e in d if isinstance(e, dict)] if isinstance(d, list) else []

    def profiles(self) -> dict[str, Any]:
        """``{"profiles": [{"name", "friendly_name"}], "active_profile": name | None, ...}`` (Frigate 0.18+)."""
        d = self.json("/api/profiles")
        if not isinstance(d, dict):
            raise FrigateError("profiles is not an object")
        return d

    def active_profile(self) -> str | None:
        d = self.json("/api/profile/active")
        name = d.get("active_profile") if isinstance(d, dict) else None
        return name if isinstance(name, str) and name else None

    def zone_states(self, camera: str) -> dict[str, bool]:
        """``{zone: enabled}`` as Frigate runs it now (runtime toggles included)."""
        _cam(camera)
        cameras = self.config().get("cameras")
        cam_cfg = cameras.get(camera) if isinstance(cameras, dict) else None
        zones = cam_cfg.get("zones") if isinstance(cam_cfg, dict) else None
        if not isinstance(zones, dict):
            return {}
        return {n: bool(z.get("enabled", True)) for n, z in zones.items() if isinstance(z, dict)}

    def raw_config(self) -> str:
        """The YAML on disk (admin only). Frigate sends it as a JSON string; a plain body is accepted too."""
        text = self.get("/api/config/raw").decode()
        if text.startswith('"'):
            try:
                v = json.loads(text)
                if isinstance(v, str):
                    return v
            except ValueError:
                pass
        return text


@dataclass(frozen=True)
class Change:
    """One zone or mask on one camera. ``name`` is the final Frigate id; without the writer's prefix it counts as foreign.

    ``coordinates`` are relative (0..1) polygon points. ``privacy=True`` marks a mask that hides a private area
    (neighbour, window): it always needs ``approved_by``. ``allow_foreign=True`` lets you modify an item we did not create.
    """

    kind: Kind
    camera: str
    name: str
    coordinates: tuple[tuple[float, float], ...]
    objects: tuple[str, ...] = ()  # zones only
    friendly_name: str | None = None
    enabled: bool = True
    privacy: bool = False
    allow_foreign: bool = False

    def fields(self) -> dict[str, Any]:
        out: dict[str, Any] = {"coordinates": ",".join(f"{round(v, 4):g}" for p in self.coordinates for v in p), "enabled": self.enabled}
        if self.friendly_name:
            out["friendly_name"] = self.friendly_name
        if self.kind == "zone" and self.objects:
            out["objects"] = list(self.objects)
        return out


@dataclass(frozen=True)
class Removal:
    """Delete one zone or mask. Only items whose id starts with the writer's prefix (made by us) can be removed, never
    locked ones, and never with ``allow_foreign``. Removing a mask needs ``approved_by`` (it uncovers an area)."""

    kind: Kind
    camera: str
    name: str


@dataclass(frozen=True)
class SettingChange:
    """Merge ``values`` into one camera setting node. ``path`` must be one of ``("objects","filters",label)``,
    ``("review","alerts")``, ``("review","detections")``, ``("detect","stationary")``, ``("audio",)``,
    ``("audio","filters",label)``, ``("record",)`` (any keys), ``("detect",)`` (only width, height, fps) or ``("ffmpeg",)``
    (only hwaccel_args). Detect size, fps and ffmpeg arguments are saved and applied in memory, but the camera's ffmpeg
    process only picks them up when Frigate restarts it; the writer never restarts Frigate.
    Keys the YAML on disk already sets by hand are refused ("user-set, never modified").
    Needs PyYAML (``raptor-optics[yaml]``) to read the raw config."""

    camera: str
    path: tuple[str, ...]
    values: dict[str, Any]


@dataclass(frozen=True)
class ProfileSettingChange:
    """Merge ``values`` into a setting node of one camera INSIDE a Frigate Profile (``cameras.<cam>.profiles.<profile>.<path>``).

    ``path`` is one of the ``SettingChange`` paths, ``("notifications",)``, or ``("objects",)`` with the single key ``track``
    (a list). The profile must exist in Frigate or be defined by a ``ProfileChange`` in the same plan.
    Keys the YAML already sets by hand are refused. Needs PyYAML.
    Rollback deletes the keys (or the whole camera entry of a profile the same plan created).
    """

    camera: str
    profile: str
    path: tuple[str, ...]
    values: dict[str, Any]


@dataclass(frozen=True)
class ProfileChange:
    """Define a Frigate Profile (0.18+) and, per camera, zones it overrides.

    Frigate rules (0.18 source): a profile zone must already exist in the camera's base zones, and it REPLACES that zone
    completely (unset fields fall back to defaults), so each ``Change`` carries the full zone. One profile is active at a
    time for all cameras. A profile that already exists is only touched with ``allow_foreign=True`` or a prefixed name.
    """

    name: str
    friendly_name: str
    zones: tuple[Change, ...] = ()
    allow_foreign: bool = False


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    params: dict[str, str]
    body: dict[str, Any] | str | None
    note: str = ""


@dataclass(frozen=True)
class Expect:
    """Read-back check: ``fields=None`` means the item must be absent."""

    kind: ExpectKind
    camera: str
    name: str  # zone/mask id; for "setting" the dotted path; for "profile" the profile; for "profile_zone" "profile/zone"
    fields: dict[str, Any] | None


@dataclass(frozen=True)
class Plan:
    base: str
    version: str
    raw_hash: str | None
    changes: tuple[Change, ...]
    calls: tuple[Call, ...]
    inverse: tuple[Call, ...]
    expect: tuple[Expect, ...]
    undo_expect: tuple[Expect, ...]
    diff: str
    needs_approval: tuple[str, ...]  # human reasons; non-empty means apply() needs approved_by


@dataclass(frozen=True)
class RollbackHandle:
    base: str
    backup_path: str
    inverse: tuple[Call, ...]
    undo_expect: tuple[Expect, ...]

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> RollbackHandle:
        d = json.loads(text)
        return cls(d["base"], d["backup_path"], tuple(Call(**c) for c in d["inverse"]), tuple(Expect(**e) for e in d["undo_expect"]))


@dataclass(frozen=True)
class ApplyResult:
    ok: bool
    approved_by: str | None
    backup_path: str
    handle: RollbackHandle
    messages: list[str] = field(default_factory=list)


def _coords(v: Any) -> tuple[float, ...]:
    parts = [v] if isinstance(v, str) else list(v or [])
    try:
        return tuple(round(float(x), 4) for s in parts for x in str(s).split(",") if x.strip())
    except ValueError:
        return ()


def _norm(key: str, v: Any) -> Any:
    if key == "coordinates":
        return _coords(v)
    if key in _UNORDERED and isinstance(v, list):
        return tuple(sorted(v, key=str))
    if key == "objects":
        return ()
    return v


def _covers(live: Any, want: Any, key: str = "") -> bool:
    """True when ``live`` holds ``want``: dicts as a recursive subset (Frigate fills in defaults around what we wrote), the rest exact."""
    if isinstance(want, dict):
        return isinstance(live, dict) and all(k in live and _covers(live[k], v, k) for k, v in want.items())
    return bool(_norm(key, live) == _norm(key, want))


def _merge(into: dict[str, Any], new: dict[str, Any]) -> None:
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(into.get(k), dict):
            _merge(into[k], v)
        else:
            into[k] = v


def _nest(path: Sequence[str], value: Any) -> dict[str, Any]:
    for k in reversed(path):
        value = {k: value}
    return value  # type: ignore[no-any-return]


def _walk(node: Any, path: Sequence[str]) -> Any:
    for k in path:
        node = node.get(k) if isinstance(node, dict) else None
    return node


def _profile_setting_ok(path: tuple[str, ...]) -> bool:
    return path in _PROFILE_SETTING_EXTRA or (path != ("ffmpeg",) and _setting_ok(path))  # profiles cannot override ffmpeg


def _keys_ok(path: tuple[str, ...], values: dict[str, Any], profile: bool = False) -> bool:
    allowed: dict[tuple[str, ...], set[str]] = {**_SETTING_KEYS, **({("objects",): {"track"}} if profile else {})}
    return set(values) <= allowed.get(path, set(values))


def _setting_ok(path: tuple[str, ...]) -> bool:
    return path in _SETTING_FIXED or (len(path) == 3 and path[:2] in _SETTING_LABELLED and bool(_NAME.match(path[2])))


def _items(cfg: dict[str, Any], kind: Kind, cam: str) -> dict[str, Any] | None:
    c = cfg.get("cameras", {}).get(cam)
    if not isinstance(c, dict):
        return None
    node = c.get("zones") if kind == "zone" else (c.get("motion" if kind == "motion_mask" else "objects") or {}).get("mask")
    return node if isinstance(node, dict) else {}


def _minor(version: str) -> tuple[int, int] | None:
    m = re.match(r"(\d+)\.(\d+)", version)
    return (int(m.group(1)), int(m.group(2))) if m else None


def minor_of(version: str) -> str | None:
    """``"0.18.3-abc"`` -> ``"0.18"``; None when the string is not a Frigate version."""
    m = _minor(version)
    return f"{m[0]}.{m[1]}" if m else None


def is_supported(version: str, supported: tuple[str, ...] = SUPPORTED_VERSIONS) -> bool:
    """The version gate: True when the minor line of ``version`` is in ``supported``."""
    return minor_of(version) in supported


def _config_data(kind: Kind, cam: str, items: dict[str, Any]) -> dict[str, Any]:
    inner: dict[str, Any]
    inner = {"zones": items} if kind == "zone" else {"motion" if kind == "motion_mask" else "objects": {"mask": items}}
    return {"cameras": {cam: inner}}


def _is_locked(name: str, item: dict[str, Any] | None) -> bool:
    if name.lower().endswith("_locked"):
        return True
    return bool(item) and "[locked]" in str((item or {}).get("friendly_name") or "").lower()


_KEEP = ("coordinates", "enabled", "friendly_name", "objects")  # what a zone or mask restore needs (Frigate's other fields are derived)


def _item_path(kind: Kind, cam: str) -> tuple[str, ...]:
    return ("cameras", cam, *({"zone": ("zones",), "motion_mask": ("motion", "mask"), "object_mask": ("objects", "mask")}[kind]))


class _Ctx:
    """Planning state for one ``Writer.plan`` call."""

    def __init__(self, w: Writer, cfg: dict[str, Any], minor: tuple[int, int], raw: str | None, schema: dict[str, Any] | None) -> None:
        self.w, self.cfg, self.minor, self.raw, self.schema = w, cfg, minor, raw, schema
        self.problems: list[str] = []
        self.approval: list[str] = []
        self.groups: dict[str | None, dict[str, Any]] = {}
        self.undo: dict[str | None, dict[str, Any]] = {}
        self.expect: list[Expect] = []
        self.undo_expect: list[Expect] = []
        self.lines: list[str] = []
        self.seen: set[tuple[str, ...]] = set()
        self.new_defs: set[str] = set()  # profiles this plan defines for the first time
        self.undo_roots: set[tuple[str, str]] = set()  # (camera, profile) entries removed whole on undo (Frigate refuses a dangling one)

    def put(self, store: dict[str | None, dict[str, Any]], topic: str | None, path: Sequence[str], value: Any) -> None:
        _merge(store.setdefault(topic, {}), _nest(path, value))

    def fail(self, tag: str, why: str) -> None:
        self.problems.append(f"{tag}: {why}")

    def check_schema(self, tag: str, path: Sequence[str], value: Any) -> None:
        if self.schema is not None:
            from .schema import validate_fragment

            for e in validate_fragment(self.schema, path, value):
                self.fail(tag, f"Frigate's schema says: {e}")

    def _common(self, kind: Kind, cam: str, name: str, tag: str) -> dict[str, Any] | None:
        """Checks every zone/mask change shares. Returns the live items of that kind, or None after recording a problem."""
        w = self.w
        if not _CAM.match(cam) or not _NAME.match(name):
            self.fail(tag, "bad camera/name or fewer than 3 points")
            return None
        key = (kind, cam, name)
        if key in self.seen:
            self.fail(tag, "listed twice")
            return None
        self.seen.add(key)
        if cam in w.locked or tag in w.locked:
            self.fail(tag, "locked by the caller")
            return None
        existing = _items(self.cfg, kind, cam)
        if existing is None:
            self.fail(cam, "no such camera")
            return None
        if kind != "zone" and self.minor < NAMED_MASKS_FROM:
            self.fail(tag, f"masks are only written on Frigate {NAMED_MASKS_FROM[0]}.{NAMED_MASKS_FROM[1]}+ (zones are fine)")
            return None
        old = existing.get(name)
        if _is_locked(name, old if isinstance(old, dict) else None):
            self.fail(tag, "marked locked, never modified")
            return None
        return existing

    def _tracked(self, ch: Change, tag: str) -> bool:
        track = ((self.cfg.get("cameras", {}).get(ch.camera) or {}).get("objects") or {}).get("track")
        if ch.kind == "zone" and isinstance(track, list) and (missing := sorted(set(ch.objects) - set(track))):
            # Frigate rejects the whole config otherwise (found against a real 0.17 container)
            self.fail(tag, f"objects {missing} are not in the camera's objects.track {sorted(track)}")
            return False
        return True

    # -- zone / mask add or modify ------------------------------------------------------------------------------
    def change(self, ch: Change) -> None:
        tag = f"{ch.camera}/{ch.name}"
        if len(ch.coordinates) < 3:
            self.fail(tag, "bad camera/name or fewer than 3 points")
            return
        if any(not (0 <= x <= 1 and 0 <= y <= 1) for x, y in ch.coordinates):
            self.fail(tag, "coordinates must be relative (0..1)")
            return
        if (existing := self._common(ch.kind, ch.camera, ch.name, tag)) is None:
            return
        old = existing.get(ch.name)
        if old is not None and (not self.w.prefix or not ch.name.startswith(self.w.prefix)) and not ch.allow_foreign:
            self.fail(tag, "exists and was not created by us (needs allow_foreign=True)")
            return
        if not self._tracked(ch, tag):
            return
        new = ch.fields()
        self.check_schema(tag, (*_item_path(ch.kind, ch.camera), ch.name), new)
        topic = f"config/cameras/{ch.camera}/{_SECTION[ch.kind]}"
        base = _item_path(ch.kind, ch.camera)
        if ch.privacy:
            self.approval.append(f"{tag}: privacy mask")
        if old is None:
            self.lines.append(f"+ {ch.kind} {tag}: " + ", ".join(f"{k}={v}" for k, v in new.items()))
            self.put(self.undo, topic, (*base, ch.name), None)
            self.undo_expect.append(Expect(ch.kind, ch.camera, ch.name, None))
        else:
            old_dict = old if isinstance(old, dict) else {}
            diffs = [f"{k}: {old_dict.get(k)!r} -> {v!r}" for k, v in new.items() if _norm(k, old_dict.get(k)) != _norm(k, v)]
            if not diffs:
                return
            self.lines.append(f"~ {ch.kind} {tag}: " + "; ".join(diffs))
            prior = {k: old_dict.get(k) for k in new if old_dict.get(k) is not None}
            self.put(self.undo, topic, (*base, ch.name), prior)
            self.undo_expect.append(Expect(ch.kind, ch.camera, ch.name, prior))
        self.put(self.groups, topic, (*base, ch.name), new)
        self.expect.append(Expect(ch.kind, ch.camera, ch.name, new))

    # -- removal of something we made ---------------------------------------------------------------------------
    def removal(self, rm: Removal) -> None:
        tag = f"{rm.camera}/{rm.name}"
        if (existing := self._common(rm.kind, rm.camera, rm.name, tag)) is None:
            return
        if not self.w.prefix or not rm.name.startswith(self.w.prefix):
            self.fail(tag, "was not created by us, never removed")
            return
        old = existing.get(rm.name)
        if not isinstance(old, dict):
            return  # already gone: nothing to do
        prior = {k: old[k] for k in _KEEP if old.get(k) is not None and (k != "objects" or rm.kind == "zone")}
        if rm.kind != "zone":
            self.approval.append(f"{tag}: removing a {rm.kind.replace('_', ' ')} uncovers its area")
        topic = f"config/cameras/{rm.camera}/{_SECTION[rm.kind]}"
        path = (*_item_path(rm.kind, rm.camera), rm.name)
        self.lines.append(f"- {rm.kind} {tag}")
        self.put(self.groups, topic, path, None)
        self.put(self.undo, topic, path, prior)
        self.expect.append(Expect(rm.kind, rm.camera, rm.name, None))
        self.undo_expect.append(Expect(rm.kind, rm.camera, rm.name, prior))

    # -- other camera settings ----------------------------------------------------------------------------------
    def setting(self, sc: SettingChange) -> None:
        dotted = ".".join(sc.path)
        tag = f"{sc.camera}/{dotted}"
        if (not _CAM.match(sc.camera) or not _setting_ok(sc.path) or not sc.values or not all(isinstance(k, str) for k in sc.values)
                or not _keys_ok(sc.path, sc.values)):
            self.fail(tag, "not an allowed setting path or no values")
            return
        key = ("setting", sc.camera, dotted)
        if key in self.seen:
            self.fail(tag, "listed twice")
            return
        self.seen.add(key)
        if sc.camera in self.w.locked or tag in self.w.locked:
            self.fail(tag, "locked by the caller")
            return
        cam = (self.cfg.get("cameras") or {}).get(sc.camera)
        if not isinstance(cam, dict):
            self.fail(sc.camera, "no such camera")
            return
        hand = self._hand_node(tag, ("cameras", sc.camera, *sc.path))
        if hand is None:
            return
        hand_set = [k for k in sc.values if k in hand]
        if hand_set:
            self.fail(tag, f"{', '.join(sorted(hand_set))} user-set, never modified")
            return
        old = _walk(cam, sc.path)
        old = old if isinstance(old, dict) else {}
        diffs = [f"{k}: {old.get(k)!r} -> {v!r}" for k, v in sc.values.items() if not _covers(old.get(k), v, k)]
        if not diffs:
            return
        self.check_schema(tag, ("cameras", sc.camera, *sc.path), sc.values)
        topic = f"config/cameras/{sc.camera}/{sc.path[0]}"
        base = ("cameras", sc.camera, *sc.path)
        # None deletes the key again: none of them is in the YAML (hand-set ones were refused), so Frigate's default returns
        # and the file is byte-for-byte what it was. Writing the default back would turn it into a "user-set" key.
        self.lines.append(f"~ setting {tag}: " + "; ".join(diffs))
        self.put(self.groups, topic, base, dict(sc.values))
        # a node the YAML never had (or had empty) is deleted whole, so rollback leaves no empty `alerts: {}` behind
        self.put(self.undo, topic, base, None if not hand else dict.fromkeys(sc.values))
        self.expect.append(Expect("setting", sc.camera, dotted, dict(sc.values)))
        self.undo_expect.append(Expect("setting", sc.camera, dotted, {k: old[k] for k in sc.values if k in old}))

    # -- settings inside a profile --------------------------------------------------------------------------
    def profile_setting(self, ps: ProfileSettingChange) -> None:
        dotted = ".".join(ps.path)
        tag = f"{ps.camera}/{ps.profile}/{dotted}"
        if self.minor < PROFILES_FROM:
            self.fail(tag, f"profiles need Frigate {PROFILES_FROM[0]}.{PROFILES_FROM[1]}+")
            return
        if (not _CAM.match(ps.camera) or not _NAME.match(ps.profile) or not _profile_setting_ok(ps.path) or not ps.values
                or not all(isinstance(k, str) for k in ps.values) or not _keys_ok(ps.path, ps.values, profile=True)):
            self.fail(tag, "not an allowed profile setting path or no values")
            return
        key = ("profile_setting", ps.camera, f"{ps.profile}/{dotted}")
        if key in self.seen:
            self.fail(tag, "listed twice")
            return
        self.seen.add(key)
        if ps.camera in self.w.locked or f"{ps.camera}/{ps.profile}" in self.w.locked or tag in self.w.locked:
            self.fail(tag, "locked by the caller")
            return
        cam = (self.cfg.get("cameras") or {}).get(ps.camera)
        known: dict[str, Any] = self.cfg.get("profiles") or {}
        if not isinstance(cam, dict):
            self.fail(ps.camera, "no such camera")
            return
        if ps.profile not in known and ps.profile not in self.new_defs:
            self.fail(tag, "no such profile (define it with a ProfileChange)")
            return
        hand = self._hand_node(tag, ("cameras", ps.camera, "profiles", ps.profile, *ps.path))
        if hand is None:
            return
        hand_set = [k for k in ps.values if k in hand]
        if hand_set:
            self.fail(tag, f"{', '.join(sorted(hand_set))} user-set, never modified")
            return
        old = _walk(cam, ("profiles", ps.profile, *ps.path))
        old = old if isinstance(old, dict) else {}
        diffs = [f"{k}: {old.get(k)!r} -> {v!r}" for k, v in ps.values.items() if not _covers(old.get(k), v, k)]
        if not diffs:
            return
        self.check_schema(tag, ("cameras", ps.camera, "profiles", ps.profile, *ps.path), ps.values)
        base = ("cameras", ps.camera, "profiles", ps.profile, *ps.path)
        self.lines.append(f"~ profile-setting {tag}: " + "; ".join(diffs))
        self.put(self.groups, None, base, dict(ps.values))
        if ps.profile in self.new_defs:
            self.undo_roots.add((ps.camera, ps.profile))
        else:
            self.put(self.undo, None, base, dict.fromkeys(ps.values))
            if prior := {k: old[k] for k in ps.values if k in old}:
                self.undo_expect.append(Expect("profile_setting", ps.camera, f"{ps.profile}/{dotted}", prior))
        self.expect.append(Expect("profile_setting", ps.camera, f"{ps.profile}/{dotted}", dict(ps.values)))

    def _hand_node(self, tag: str, path: tuple[str, ...]) -> dict[str, Any] | None:
        """The node at ``path`` in the raw YAML as a dict ({} when absent), or None after recording why it cannot be read."""
        if self.raw is None:
            self.fail(tag, "raw config unreadable (admin token needed): cannot tell which keys were set by hand")
            return None
        try:
            import yaml
        except ImportError:
            self.fail(tag, 'reading the raw config needs PyYAML: pip install "raptor-optics[yaml]"')
            return None
        try:
            node = _walk(yaml.safe_load(self.raw), path)
        except yaml.YAMLError:
            self.fail(tag, "raw config is not valid YAML")
            return None
        return node if isinstance(node, dict) else {}

    # -- profiles -----------------------------------------------------------------------------------------------
    def profile(self, pc: ProfileChange) -> None:
        tag = f"profile {pc.name}"
        if self.minor < PROFILES_FROM:
            self.fail(tag, f"profiles need Frigate {PROFILES_FROM[0]}.{PROFILES_FROM[1]}+")
            return
        if not _NAME.match(pc.name) or not pc.friendly_name.strip() or pc.name.lower().endswith("_locked"):
            self.fail(tag, "bad name or empty friendly name")
            return
        if ("profile", "", pc.name) in self.seen:
            self.fail(tag, "listed twice")
            return
        self.seen.add(("profile", "", pc.name))
        known = (self.cfg.get("profiles") or {}) if isinstance(self.cfg.get("profiles"), dict) else {}
        old = known.get(pc.name)
        if old is not None and (not self.w.prefix or not pc.name.startswith(self.w.prefix)) and not pc.allow_foreign:
            self.fail(tag, "exists and was not created by us (needs allow_foreign=True)")
            return
        new = {"friendly_name": pc.friendly_name}
        if old is None:
            self.new_defs.add(pc.name)
        if old is None or old.get("friendly_name") != pc.friendly_name:
            self.lines.append(f"{'+' if old is None else '~'} profile {pc.name}: friendly_name={pc.friendly_name!r}")
            self.put(self.groups, None, ("profiles", pc.name), new)
            self.put(self.undo, None, ("profiles", pc.name), None if old is None else {"friendly_name": old.get("friendly_name")})
            self.expect.append(Expect("profile", "", pc.name, new))
            self.undo_expect.append(Expect("profile", "", pc.name, None if old is None else {"friendly_name": old.get("friendly_name")}))
        for ch in pc.zones:
            ztag = f"{ch.camera}/{ch.name} in {tag}"
            cam = (self.cfg.get("cameras") or {}).get(ch.camera)
            base_zone = _items(self.cfg, "zone", ch.camera)
            if ch.kind != "zone" or not isinstance(cam, dict) or base_zone is None:
                self.fail(ztag, "profiles override zones of an existing camera only")
                continue
            if not _NAME.match(ch.name) or len(ch.coordinates) < 3 or any(not (0 <= x <= 1 and 0 <= y <= 1) for x, y in ch.coordinates):
                self.fail(ztag, "bad name or coordinates (relative 0..1, at least 3 points)")
                continue
            if ch.name not in base_zone:
                self.fail(ztag, "Frigate only lets a profile override a zone that exists in the base config; plan the base zone first")
                continue
            if (ch.camera in self.w.locked or f"{ch.camera}/{ch.name}" in self.w.locked
                    or _is_locked(ch.name, base_zone[ch.name] if isinstance(base_zone[ch.name], dict) else None)):
                self.fail(ztag, "locked, never modified")
                continue
            if (not self.w.prefix or not ch.name.startswith(self.w.prefix)) and not ch.allow_foreign:
                self.fail(ztag, "base zone was not created by us (needs allow_foreign=True)")
                continue
            if ("profile_zone", ch.camera, f"{pc.name}/{ch.name}") in self.seen:
                self.fail(ztag, "listed twice")
                continue
            self.seen.add(("profile_zone", ch.camera, f"{pc.name}/{ch.name}"))
            if not self._tracked(ch, ztag):
                continue
            fields = ch.fields()
            self.check_schema(ztag, ("cameras", ch.camera, "profiles", pc.name, "zones", ch.name), fields)
            prior = _walk(cam, ("profiles", pc.name, "zones", ch.name))
            prior = {k: prior[k] for k in _KEEP if k in prior} if isinstance(prior, dict) else None
            if prior is not None and all(_norm(k, prior.get(k)) == _norm(k, v) for k, v in fields.items()):
                continue
            path = ("cameras", ch.camera, "profiles", pc.name, "zones", ch.name)
            self.lines.append(f"{'+' if prior is None else '~'} profile-zone {ztag}: " + ", ".join(f"{k}={v}" for k, v in fields.items()))
            self.put(self.groups, None, path, fields)
            if old is None and prior is None:
                self.undo_roots.add((ch.camera, pc.name))
            else:
                self.put(self.undo, None, path, prior)
            self.expect.append(Expect("profile_zone", ch.camera, f"{pc.name}/{ch.name}", fields))
            self.undo_expect.append(Expect("profile_zone", ch.camera, f"{pc.name}/{ch.name}", prior))


class Writer:
    """Plan, apply and roll back zone/mask changes. Create one Writer per Frigate, per process."""

    def __init__(
        self,
        client: FrigateClient,
        *,
        allow_write: bool = False,
        supported: tuple[str, ...] = SUPPORTED_VERSIONS,
        prefix: str = DEFAULT_PREFIX,
        locked: tuple[str, ...] = (),
        settle: float | None = None,
        validate_schema: bool = False,
        schema: dict[str, Any] | None = None,
    ) -> None:
        self.validate_schema = validate_schema  # check every written fragment against Frigate's own schema (needs [validate])
        self._schema = schema
        self.settle = settle  # seconds read-back may wait for Frigate's async apply; None = module SETTLE
        self.client, self.allow_write, self.supported, self.prefix, self.locked = client, allow_write, supported, prefix, set(locked)
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(client.base, threading.Lock())

    # -- planning -----------------------------------------------------------------------------------------------
    def plan(self, changes: Sequence[Change | Removal | SettingChange | ProfileChange | ProfileSettingChange]) -> Plan:
        if not changes:
            raise ValueError("no changes")
        version = self.client.version()
        minor = _minor(version)
        if minor is None or not is_supported(version, self.supported):
            raise WriteRefused(f"Frigate {version!r} is not a supported version ({', '.join(self.supported)})")
        try:
            raw: str | None = self.client.raw_config()
        except FrigateError:
            raw = None  # not admin: planning works, apply() will refuse
        cfg = self.client.config()
        schema = self._schema if self._schema is not None else (self.client.schema() if self.validate_schema else None)
        ctx = _Ctx(self, cfg, minor, raw, schema)
        for ch in sorted(changes, key=lambda c: isinstance(c, ProfileSettingChange)):  # profile settings last: they need the profiles
            if isinstance(ch, Change):
                ctx.change(ch)
            elif isinstance(ch, Removal):
                ctx.removal(ch)
            elif isinstance(ch, SettingChange):
                ctx.setting(ch)
            elif isinstance(ch, ProfileChange):
                ctx.profile(ch)
            elif isinstance(ch, ProfileSettingChange):
                ctx.profile_setting(ch)
            else:
                raise TypeError(f"not a change: {type(ch).__name__}")
        for cam_name, prof in sorted(ctx.undo_roots):
            ctx.put(ctx.undo, None, ("cameras", cam_name, "profiles", prof), None)
        if ctx.problems:
            raise WriteRefused("; ".join(ctx.problems))
        if not ctx.groups:
            raise WriteRefused("nothing to change: the live config already matches")

        def calls(src: dict[str | None, dict[str, Any]], what: str) -> tuple[Call, ...]:
            return tuple(
                Call("PUT", "/api/config/set", {},
                     {"config_data": data, "requires_restart": 0, **({"update_topic": topic} if topic else {})},
                     f"{what} {topic or 'profiles'}")
                for topic, data in src.items()
            )

        return Plan(
            self.client.base,
            version,
            hashlib.sha256(raw.encode()).hexdigest() if raw is not None else None,
            tuple(changes),  # type: ignore[arg-type]
            calls(ctx.groups, "apply"),
            calls(ctx.undo, "undo"),
            tuple(ctx.expect),
            tuple(ctx.undo_expect),
            "\n".join(ctx.lines),
            tuple(ctx.approval),
        )

    # -- runtime switches (not config edits: nothing is saved to the YAML) -------------------------------------
    def select_zones(self, camera: str, on: Iterable[str] = (), off: Iterable[str] = ()) -> dict[str, bool]:
        """Turn zones on and off at runtime (Frigate 0.18 ``PUT /api/camera/<cam>/set/zone/<zone>``), for per-preset zone sets.

        Only zones made by us (prefix), not locked, and enabled in the config can be switched. Frigate forgets the switch on
        a restart and on a profile change: call again then. Returns the earlier ``{zone: enabled}``. On a failed read-back
        the earlier states are put back and ``FrigateError`` is raised.
        """
        on_, off_ = list(dict.fromkeys(on)), list(dict.fromkeys(off))
        self._need_write(self.client.base)
        if not _CAM.match(camera) or camera in self.locked:
            raise WriteRefused(f"{camera}: bad or locked camera")
        if set(on_) & set(off_):
            raise WriteRefused("a zone cannot be both on and off")
        version = self.client.version()
        minor = _minor(version)
        if minor is None or minor < PROFILES_FROM or not is_supported(version, self.supported):
            raise WriteRefused(f"runtime zone switching needs Frigate {PROFILES_FROM[0]}.{PROFILES_FROM[1]}+ (got {version!r}); "
                               "plan a config change instead")
        with self._lock:
            cfg = self.client.config()
            zones = _items(cfg, "zone", camera)
            if zones is None:
                raise WriteRefused(f"{camera}: no such camera")
            for n in (*on_, *off_):
                z = zones.get(n)
                if not _NAME.match(n) or not isinstance(z, dict):
                    raise WriteRefused(f"{camera}/{n}: no such zone")
                if not self.prefix or not n.startswith(self.prefix) or f"{camera}/{n}" in self.locked or _is_locked(n, z):
                    raise WriteRefused(f"{camera}/{n}: not ours or locked, never switched")
                if n in on_ and z.get("enabled_in_config") is False:
                    raise WriteRefused(f"{camera}/{n}: disabled in the config, Frigate cannot switch it on at runtime")
            before = self.client.zone_states(camera)
            want = {**dict.fromkeys(on_, True), **dict.fromkeys(off_, False)}
            todo = {n: v for n, v in want.items() if before.get(n) != v}

            def put(states: dict[str, bool]) -> None:
                for n, v in states.items():
                    self.client._send("PUT", f"/api/camera/{camera}/set/zone/{n}", {}, {"value": "ON" if v else "OFF"})

            def settled(states: dict[str, bool]) -> bool:
                deadline = time.monotonic() + (SETTLE if self.settle is None else self.settle)
                while True:
                    now = self.client.zone_states(camera)
                    if all(now.get(n) == v for n, v in states.items()):
                        return True
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.5)

            try:
                put(todo)
                ok = settled(todo)
            except FrigateError as exc:
                put_back = {n: before[n] for n in todo if n in before}
                with contextlib.suppress(FrigateError):
                    put(put_back)
                raise FrigateError(f"zone switch failed ({exc}); earlier states restored") from None
            if not ok:
                with contextlib.suppress(FrigateError):
                    put({n: before[n] for n in todo if n in before})
                raise FrigateError("zone switch failed: read-back mismatch; earlier states restored")
            return {n: before[n] for n in want if n in before}

    def activate_profile(self, name: str | None) -> str | None:
        """Make Frigate Profile ``name`` the active one (``None`` = no profile). Global for all cameras. Returns the earlier one.

        The profile must exist. Frigate clears its runtime toggles on a switch, so call ``select_zones`` again afterwards.
        """
        self._need_write(self.client.base)
        version = self.client.version()
        minor = _minor(version)
        if minor is None or minor < PROFILES_FROM or not is_supported(version, self.supported):
            raise WriteRefused(f"profiles need Frigate {PROFILES_FROM[0]}.{PROFILES_FROM[1]}+ (got {version!r})")
        with self._lock:
            known = {p.get("name") for p in self.client.profiles().get("profiles", []) if isinstance(p, dict)}
            if name is not None and (not _NAME.match(name) or name not in known):
                raise WriteRefused(f"profile {name!r} is not defined in Frigate")
            before = self.client.active_profile()
            if before == name:
                return before

            def put(value: str | None) -> None:
                self.client._send("PUT", "/api/camera/*/set/profile", {}, {"value": value or "none"})

            put(name)
            deadline = time.monotonic() + (SETTLE if self.settle is None else self.settle)
            try:
                while self.client.active_profile() != name:
                    if time.monotonic() >= deadline:
                        with contextlib.suppress(FrigateError):
                            put(before)
                        raise FrigateError("profile switch failed: read-back mismatch; earlier profile restored")
                    time.sleep(0.5)
            except FrigateError as exc:
                if "read-back mismatch" not in str(exc):
                    with contextlib.suppress(FrigateError):
                        put(before)
                raise
            return before

    # -- applying -----------------------------------------------------------------------------------------------
    def apply(self, plan: Plan, *, approved_by: str | None = None, backup_dir: str | Path) -> ApplyResult:
        self._need_write(plan.base)
        if plan.needs_approval and not approved_by:
            raise WriteRefused("approval required: " + "; ".join(plan.needs_approval))
        if plan.raw_hash is None:
            raise WriteRefused("raw config unreadable (admin token needed): cannot back up or detect staleness")
        with self._lock:
            raw = self.client.raw_config()
            if hashlib.sha256(raw.encode()).hexdigest() != plan.raw_hash:
                raise WriteRefused("stale: the Frigate config changed since the plan; plan again")
            d = Path(backup_dir)
            d.mkdir(parents=True, exist_ok=True)
            backup = d / f"frigate-config-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S.%fZ')}-{plan.raw_hash[:8]}.yaml"
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:  # O_EXCL: never overwrite an existing backup
                f.write(raw)
            handle = RollbackHandle(plan.base, str(backup), plan.inverse, plan.undo_expect)
            handle_path = backup.with_suffix(".handle.json")
            hfd = os.open(handle_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(hfd, "w", encoding="utf-8") as hf:
                hf.write(handle.to_json())
            try:
                for c in plan.calls:
                    self._call(c)
                bad = self._verify(plan.expect)
            except FrigateError as exc:
                bad = [str(exc)]
            if bad:
                undone = self._rollback_locked(handle, restart=False)
                state = "verified" if undone else f"FAILED, restore {backup}"
                raise FrigateError(f"apply failed ({'; '.join(bad)}); rollback {state}")
            return ApplyResult(True, approved_by, str(backup), handle)

    def rollback(self, handle: RollbackHandle, *, restart: bool = False) -> bool:
        """Undo an apply. Tries the inverse API calls first (live), then restores the whole backup file. True if verified."""
        self._need_write(handle.base)
        with self._lock:
            return self._rollback_locked(handle, restart=restart)

    # -- internals ----------------------------------------------------------------------------------------------
    def _need_write(self, base: str) -> None:
        if not self.allow_write:
            raise WriteRefused("read-only: construct Writer(..., allow_write=True) to write")
        if base != self.client.base:
            raise WriteRefused("plan or handle belongs to a different Frigate")

    def _call(self, c: Call) -> None:
        assert c.body is not None
        self.client._send(c.method, c.path, c.params, c.body)

    def _verify(self, expects: tuple[Expect, ...]) -> list[str]:
        deadline = time.monotonic() + (SETTLE if self.settle is None else self.settle)
        while True:
            bad = self._check(expects)
            if not bad or time.monotonic() >= deadline:
                return bad
            time.sleep(0.5)

    def _check(self, expects: tuple[Expect, ...]) -> list[str]:
        cfg = self.client.config()
        bad: list[str] = []
        for e in expects:
            if e.kind == "setting":
                item = _walk((cfg.get("cameras") or {}).get(e.camera), e.name.split("."))
            elif e.kind == "profile":
                item = (cfg.get("profiles") or {}).get(e.name) if isinstance(cfg.get("profiles"), dict) else None
            elif e.kind == "profile_setting":
                prof, dotted = e.name.split("/", 1)
                item = _walk((cfg.get("cameras") or {}).get(e.camera), ("profiles", prof, *dotted.split(".")))
            elif e.kind == "profile_zone":
                prof, zone = e.name.split("/", 1)
                item = _walk((cfg.get("cameras") or {}).get(e.camera), ("profiles", prof, "zones", zone))
            else:
                item = (_items(cfg, e.kind, e.camera) or {}).get(e.name)
            if e.fields is None:
                ok = item is None
            elif e.kind in ("setting", "profile_setting"):
                ok = (item is None or isinstance(item, dict)) if not e.fields else _covers(item, e.fields)
            else:
                # 0.17 zones have no `enabled` field: Frigate drops it, so an absent key is not a mismatch (found on a real 0.17)
                ok = isinstance(item, dict) and all(
                    _norm(k, item.get(k)) == _norm(k, v) for k, v in e.fields.items() if not (k == "enabled" and k not in item)
                )
            if not ok:
                bad.append(f"read-back mismatch for {e.camera}/{e.name}".replace("//", "/").lstrip("/"))
        return bad

    def _rollback_locked(self, handle: RollbackHandle, *, restart: bool) -> bool:
        try:
            for c in handle.inverse:
                self._call(c)
            if not self._verify(handle.undo_expect):
                return True
        except FrigateError:
            pass
        try:  # fallback: put the whole file back; live state only follows after a restart
            text = Path(handle.backup_path).read_text(encoding="utf-8")
            self.client._send("POST", "/api/config/save", {"save_option": "restart" if restart else "saveonly"}, text)
        except (FrigateError, OSError):
            return False
        try:
            return not self._verify(handle.undo_expect)  # after save-only the live config is unchanged, so this is False
        except FrigateError:
            return False  # restarting
