"""Frigate's event history as heat on the survey map. Read only. The client and the box maths are raptor-vision's."""

from __future__ import annotations

import math
from typing import Final

from ..third_party.raptor_vision.frigate import FrigateClient
from ..third_party.raptor_vision.heat import event_center
from . import survey_plan as sp
from .config import Frigate
from .survey_store import SurveyStore

BLOCK: Final = 10.0


def heat_client(cfg: Frigate, timeout: float = 15.0) -> FrigateClient:
    """A client for the event history. With ``heat_from: kestrel`` it reads Kestrel's Frigate-shaped ``/api/events`` instead."""
    if cfg.heat_from == "kestrel" and cfg.heat_url:
        return FrigateClient(cfg.heat_url, cfg.heat_key_file, timeout)
    return FrigateClient(cfg.url, cfg.api_key_file, timeout)


def refresh_heat(store: SurveyStore, client: FrigateClient, camera: str, geo: sp.Geometry, cfg: Frigate,
                 now: float, projection: str = "rectilinear") -> dict[str, int]:
    """Add the events since the last refresh to the heat map. Returns how many were placed and skipped."""
    cursor_key = f"survey_heat_cursor:{camera}"
    after = float(store.s.get(cursor_key, now - cfg.lookback_days * 86400))
    placed = skipped = 0
    latest = after
    for event in client.events(cfg.camera, limit=1000, after=after):
        start = event.get("start_time")
        if not isinstance(start, (int, float)) or start <= after:
            continue
        latest = max(latest, float(start))
        center = event_center(event)
        pos = store.position_at(camera, float(start))
        if center is None or pos is None:
            skipped += 1
            continue
        fov = geo.fov(pos[2])
        dx, dy = sp.to_angles(2 * center[0] - 1, 1 - 2 * center[1], fov, projection)
        az, el = geo.az(pos[0]) + dx, geo.el(pos[1]) + dy
        store.add_heat(camera, math.floor(az / BLOCK), math.floor(el / BLOCK), 1.0, cfg.half_life_days)
        placed += 1
    store.s.put(cursor_key, max(latest, after))
    return {"placed": placed, "skipped": skipped}
