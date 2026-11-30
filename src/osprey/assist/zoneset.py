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
from typing import Any

from ..third_party.raptor_vision.frigate import DEFAULT_PREFIX, Writer

log = logging.getLogger(__name__)


def slug(preset: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", preset).strip("_").lower() or "preset"


def zone_id(preset: str, zone: str) -> str:
    return f"{DEFAULT_PREFIX}{slug(preset)}_{zone}"[:64]


def sets_of(suggestion: dict[str, Any]) -> dict[str, list[str]]:
    """``{preset: [frigate zone ids]}`` of a Survey Frigate suggestion."""
    return {p: [zone_id(p, z) for z in entry["zones"]] for p, entry in suggestion.get("presets", {}).items()}


SETTLE_SEC = 20.0   # measured on Frigate 0.18.3: OFF lands at once, ON takes about 6 s


def switch(writer: Writer, camera: str, sets: dict[str, list[str]], active: str | None) -> dict[str, bool]:
    """Turn the zones of ``active`` on and every other set off with the shared writer. Returns what was changed.

    A preset with no set (or ``None``) turns every set off: a view without zones beats the wrong zones.
    Only zones the writer made (``rv_``) that exist in Frigate now are touched; ``Writer.select_zones`` reads back and restores on failure.
    """
    live = writer.client.zone_states(camera)
    want = {z: preset == active for preset, zones in sets.items() for z in zones if z.startswith(DEFAULT_PREFIX) and z in live}
    if not any(live[z] != on for z, on in want.items()):
        return {}
    writer.select_zones(camera, on=[z for z, on in want.items() if on], off=[z for z, on in want.items() if not on])
    log.info("zones for %s: %s on", camera, active)
    return {z: on for z, on in want.items() if live[z] != on}


def dumps(sets: dict[str, list[str]]) -> str:
    return json.dumps(sets, sort_keys=True)
