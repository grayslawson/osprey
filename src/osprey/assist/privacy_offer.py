"""Console privacy zones, offered to the Frigate writer as privacy masks. Always asked first, never applied alone.

Osprey keeps its own blackout of a zone (the console picture, snapshots and Assist frames). This adds the Frigate side: a
motion mask, so Frigate stops detecting there. A mask hides nothing in Frigate's recordings, and it is fixed to the picture,
so on a moving camera it is right only at the preset the zone was drawn on. Both are said in every offer.

Who is asked depends on who writes to Frigate here:

* ``survey.frigate.offer_url`` set: Kestrel. The zones are posted to ``POST {offer_url}/api/privacy-offers`` and Kestrel keeps
  them as a proposal for a person to approve in its own UI. Deleted zones are sent as ``retract``, which Kestrel turns into an
  approval-only removal.
* else ``survey.frigate.writer: osprey``: Osprey, through the shared raptor-vision writer, after someone accepts in the console.
* else nobody: the blackout stays console-only.

What was offered is remembered per camera. A zone's id carries a hash of its box, so moving or resizing one is a new zone: the
old one is retracted and the new one offered.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ..third_party.raptor_vision.frigate import Change, FrigateClient, FrigateError, Removal
from .client import OspreyError
from .config import Frigate
from .frigate_writer import make_writer

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("osprey.assist.privacy")
EVERY_SEC: Final = 60.0
MAX_ZONES: Final = 50   # Kestrel's limit per offer
WARNING: Final = ("Frigate stops detecting in this area but still records it, and the mask is fixed to the picture: on this "
                  "moving camera it covers the same part of the picture at every preset. Osprey's own blackout is what hides "
                  "it in Osprey, and only at its preset.")


class PrivacyRefused(Exception):
    """Nothing to do, or it cannot be done now."""


def zone_id(zone: dict[str, Any]) -> str:
    """Stable while the zone stays as it is: preset token, name and a hash of the box."""
    box = ",".join(f"{float(zone[k]):.4f}" for k in "xywh")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(zone["name"])).strip("-").lower()[:24] or "zone"
    return f"p{int(zone['preset'])}-{slug}-{hashlib.sha1(box.encode()).hexdigest()[:6]}"[:48]  # noqa: S324 - not security


def coordinates(zone: dict[str, Any]) -> str:
    x, y, w, h = (float(zone[k]) for k in "xywh")
    pts = (x, y, x + w, y, x + w, y + h, x, y + h)
    return ",".join(f"{min(1.0, max(0.0, v)):.4f}" for v in pts)


def mask_name(zid: str) -> str:
    return "rv_osprey_" + re.sub(r"[^a-z0-9_]+", "_", zid.lower())


class PrivacyOffers:
    def __init__(self, engine: Engine) -> None:
        self.e = engine
        self._last = 0.0

    # ------------------------------------------------------------ inputs
    def _frigate(self) -> Frigate | None:
        return self.e.cfg.survey.frigate

    def mode(self) -> str:
        fr = self._frigate()
        if fr is None:
            return "off"
        if fr.offer_url:
            return "kestrel"
        return "osprey" if fr.writer == "osprey" and fr.camera else "off"

    def _current(self, cam: str) -> dict[str, dict[str, Any]]:
        """The console's zones by stable id, each with its preset's name."""
        cs = self.e.cams[cam]
        names = {int(p["token"]): str(p["name"]) for p in cs.camera.presets()}
        out: dict[str, dict[str, Any]] = {}
        for z in cs.camera.privacy().get("zones", []):
            zone = {**z, "preset_name": names.get(int(z["preset"]), f"preset {z['preset']}")}
            out[zone_id(zone)] = zone
        return out

    def _offered(self, cam: str) -> dict[str, dict[str, Any]]:
        return dict(self.e.store.get(f"privacy_offered:{cam}", {}))

    def _fcam(self, cam: str) -> str | None:
        fr = self._frigate()
        return self.e.frigate_camera(cam) or (fr.camera if fr else None)

    # ------------------------------------------------------------- state
    def pending(self, cam: str) -> dict[str, Any] | None:
        row = self.e.store.get(f"privacy_pending:{cam}")
        return dict(row) if row else None

    def status(self, cam: str) -> dict[str, Any]:
        mode = self.mode()
        return {"mode": mode, "pending": self.pending(cam), "offered": sorted(self._offered(cam)),
                "warning": WARNING, "last_error": self.e.store.get(f"privacy_error:{cam}")}

    # -------------------------------------------------------------- sync
    def tick(self, now: float) -> None:
        if self.mode() == "off" or now - self._last < EVERY_SEC:
            return
        self._last = now
        for cam in list(self.e.cams):
            try:
                self.sync(cam)
            except (OspreyError, PrivacyRefused, FrigateError, OSError) as exc:
                self.e.store.put(f"privacy_error:{cam}", str(exc)[:200])
                log.debug("privacy offers for %s: %s", cam, exc)

    def sync(self, cam: str) -> dict[str, Any]:
        """Compare the console's zones with what was offered. Kestrel is told at once; with Osprey as the writer a pending
        proposal is made (or replaced) for the console to accept."""
        mode = self.mode()
        if mode == "off":
            raise PrivacyRefused("no Frigate writer is set up for privacy masks (survey.frigate.writer or offer_url)")
        now, offered = self._current(cam), self._offered(cam)
        declined = set(self.e.store.get(f"privacy_declined:{cam}", []))
        add = {i: z for i, z in now.items() if i not in offered and i not in declined}
        gone = sorted(i for i in offered if i not in now)
        self.e.store.put(f"privacy_declined:{cam}", sorted(declined & set(now)))   # a deleted zone is forgotten
        if not add and not gone:
            self.e.store.put(f"privacy_pending:{cam}", None)
            self.e.store.put(f"privacy_error:{cam}", None)
            return self.status(cam)
        if mode == "kestrel":
            self._post_kestrel(cam, add, gone)
        else:
            prev = self.pending(cam)
            unchanged = (
                prev is not None
                and json.dumps(prev.get("add"), sort_keys=True) == json.dumps(add, sort_keys=True)
                and prev.get("remove") == gone
            )
            if not unchanged:
                self.e.store.put(f"privacy_pending:{cam}", {
                    "ts": self.e.clock(), "add": add, "remove": gone,
                    "summary": _summary(len(add), len(gone)), "warning": WARNING})
                self.e._announce()
        self.e.store.put(f"privacy_error:{cam}", None)
        return self.status(cam)

    def _post_kestrel(self, cam: str, add: dict[str, dict[str, Any]], gone: list[str]) -> None:
        fr = self._frigate()
        fcam = self._fcam(cam)
        if fr is None or not fr.offer_url or not fr.offer_token_file or not fcam:
            raise PrivacyRefused("survey.frigate.offer_url, offer_token_file and camera are needed")
        try:
            token = Path(fr.offer_token_file).read_text(encoding="utf-8").strip()
        except OSError:
            raise PrivacyRefused("the Kestrel offer token file cannot be read") from None
        by_preset: dict[str, list[dict[str, Any]]] = {}
        for zid, z in add.items():
            by_preset.setdefault(z["preset_name"], []).append({"id": zid, "name": z["name"], "coordinates": coordinates(z)})
        bodies: list[dict[str, Any]] = [{"camera": fcam, "preset": preset, "zones": zones[:MAX_ZONES]} for preset, zones in by_preset.items()]
        if gone:
            bodies.append({"camera": fcam, "retract": gone[:MAX_ZONES]})
        done_add: dict[str, dict[str, Any]] = {}
        for body in bodies:
            self._send(fr.offer_url, token, body)
            for z in body.get("zones", []):
                done_add[z["id"]] = add[z["id"]]
        offered = {**self._offered(cam), **{i: {"name": z["name"], "preset": z["preset"]} for i, z in done_add.items()}}
        for zid in gone[:MAX_ZONES]:
            offered.pop(zid, None)
        self.e.store.put(f"privacy_offered:{cam}", offered)

    @staticmethod
    def _send(base: str, token: str, body: dict[str, Any]) -> None:
        req = urllib.request.Request(f"{base}/api/privacy-offers", data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as reply:  # noqa: S310 - operator-set URL
                reply.read(65536)
        except urllib.error.HTTPError as exc:
            raise PrivacyRefused(f"Kestrel answered {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PrivacyRefused(f"Kestrel is not reachable ({type(exc).__name__})") from None

    # --------------------------------------------------- Osprey as writer
    def accept(self, cam: str, principal: str) -> dict[str, Any]:
        """Write the pending masks to Frigate with the shared writer (backup, version gate, locked-config check, read-back)."""
        if self.mode() != "osprey":
            raise PrivacyRefused("Osprey is not the Frigate writer here")
        row, fr, fcam = self.pending(cam), self._frigate(), self._fcam(cam)
        if row is None or fr is None or not fcam:
            raise PrivacyRefused("there is nothing waiting")
        changes: list[Change | Removal] = [
            Change("motion_mask", fcam, mask_name(i), _pts(z), friendly_name=str(z["name"])[:80], privacy=True)
            for i, z in row["add"].items()]
        changes += [Removal("motion_mask", fcam, mask_name(i)) for i in row["remove"]]
        writer = make_writer(FrigateClient(fr.url, fr.api_key_file), allow_write=True)
        try:
            plan = writer.plan(changes)
            writer.apply(plan, approved_by=principal, backup_dir=self.e.store.dir / "frigate-backups")
        except (FrigateError, ValueError) as exc:
            self.e.store.put(f"privacy_error:{cam}", str(exc)[:200])
            raise PrivacyRefused(str(exc)[:300]) from None
        offered = {**self._offered(cam), **{i: {"name": z["name"], "preset": z["preset"]} for i, z in row["add"].items()}}
        for zid in row["remove"]:
            offered.pop(zid, None)
        self.e.store.put(f"privacy_offered:{cam}", offered)
        self.e.store.put(f"privacy_pending:{cam}", None)
        self.e._announce()
        return self.status(cam)

    def reject(self, cam: str) -> dict[str, Any]:
        """Not now: these zones are not asked about again until they change. Deleted zones stay masked until accepted."""
        row = self.pending(cam)
        if row is None:
            raise PrivacyRefused("there is nothing waiting")
        declined = set(self.e.store.get(f"privacy_declined:{cam}", [])) | set(row["add"])
        self.e.store.put(f"privacy_declined:{cam}", sorted(declined))
        self.e.store.put(f"privacy_pending:{cam}", None)
        self.e._announce()
        return self.status(cam)


def _summary(add: int, gone: int) -> str:
    text = " and ".join(x for x in (f"mask {add} privacy zone(s) in Frigate" if add else "", f"unmask {gone} deleted one(s)" if gone else "") if x)
    return text[0].upper() + text[1:]


def _pts(zone: dict[str, Any]) -> tuple[tuple[float, float], ...]:
    nums = [float(v) for v in coordinates(zone).split(",")]
    return tuple(zip(nums[0::2], nums[1::2], strict=True))
