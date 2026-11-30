"""One zone set per PTZ preset, one set on at a time.

Frigate draws zones in frame coordinates, so a set is right only at its own preset. All sets live in Frigate's config
(``rv_<preset>_<zone>``, written by the shared writer). Which set is *on* is a runtime switch, Frigate 0.18's per-zone
ON/OFF, flipped when the camera arrives at a preset. Frigate Profiles cannot do this: they are global (one active for all
cameras, and Kestrel's home/away use them) and may only override zones that already exist.

The switch is runtime-only (Frigate forgets it on restart), so ``reconcile`` reads the live state and fixes the difference.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from ..third_party.raptor_vision.frigate import DEFAULT_PREFIX, FrigateClient, FrigateError

log = logging.getLogger(__name__)


def slug(preset: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", preset).strip("_").lower() or "preset"


def zone_id(preset: str, zone: str) -> str:
    return f"{DEFAULT_PREFIX}{slug(preset)}_{zone}"[:64]


def sets_of(suggestion: dict[str, Any]) -> dict[str, list[str]]:
    """``{preset: [frigate zone ids]}`` of a Survey Frigate suggestion."""
    return {p: [zone_id(p, z) for z in entry["zones"]] for p, entry in suggestion.get("presets", {}).items()}


def _live(client: FrigateClient, camera: str) -> dict[str, bool]:
    zones = ((client.config().get("cameras") or {}).get(camera) or {}).get("zones") or {}
    return {n: bool(z.get("enabled", True)) for n, z in zones.items() if isinstance(z, dict)}


SETTLE_SEC = 20.0   # measured on Frigate 0.18.3: OFF lands at once, ON takes about 6 s


def switch(client: FrigateClient, camera: str, sets: dict[str, list[str]], active: str | None,
           settle: float = SETTLE_SEC) -> dict[str, bool]:
    """Turn the zones of ``active`` on and every other set off, changing only what differs. Returns what was changed.

    A preset with no set (or ``None``) turns every set off: a view without zones beats the wrong zones.
    Only ``rv_`` zones are touched.
    """
    want = {z: preset == active for preset, zones in sets.items() for z in zones if z.startswith(DEFAULT_PREFIX)}
    live = _live(client, camera)
    changed: dict[str, bool] = {}
    for zone, on in want.items():
        if zone in live and live[zone] != on:
            client._send("PUT", f"/api/camera/{camera}/set/zone/{zone}", {}, {"value": "ON" if on else "OFF"})  # noqa: SLF001
            changed[zone] = on
    if changed:
        end = time.monotonic() + settle
        while True:   # Frigate applies the switch a moment later: read back until it lands
            after = _live(client, camera)
            bad = [z for z, on in changed.items() if after.get(z) != on]
            if not bad or time.monotonic() >= end:
                break
            time.sleep(0.5)
        if bad:
            raise FrigateError("zone switch not confirmed: " + ", ".join(sorted(bad)))
        log.info("zones for %s: %s on", camera, active)
    return changed


def dumps(sets: dict[str, list[str]]) -> str:
    return json.dumps(sets, sort_keys=True)
