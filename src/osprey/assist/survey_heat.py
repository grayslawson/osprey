"""Event heat: where in the picture Frigate sees things happen. Pure functions over ``FrigateClient.events()`` rows.

``event_center`` and ``event_points`` read the box Frigate stores for an event (``data.box = [x, y, w, h]`` as picture
fractions). ``heat_grid`` turns points into a 0..1 density grid you can feed to ``survey_interest.interest(heat=...)``
through ``cell_heat``. Mapping a point to pan/tilt (PTZ) is the caller's job: it needs the camera's geometry.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import Any


def event_center(event: dict[str, Any]) -> tuple[float, float] | None:
    """The middle of the event's box as picture fractions (x right, y down), or None when it has none or it is off the picture."""
    data = event.get("data")
    box = data.get("box") if isinstance(data, dict) else None
    if (not isinstance(box, list) or len(box) != 4
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in box)):
        return None
    x, y, w, h = (float(v) for v in box)
    cx, cy = x + w / 2, y + h / 2
    return (cx, cy) if 0 <= cx <= 1 and 0 <= cy <= 1 else None


def event_points(events: Iterable[dict[str, Any]], *, after: float | None = None) -> list[tuple[float, float, float]]:
    """``(x, y, start_time)`` for every event with a usable box and start time (and ``start_time > after`` when given)."""
    out: list[tuple[float, float, float]] = []
    for e in events:
        start, c = e.get("start_time"), event_center(e)
        if (c is None or not isinstance(start, (int, float)) or isinstance(start, bool)
                or not math.isfinite(start) or (after is not None and start <= after)):
            continue
        out.append((c[0], c[1], float(start)))
    return out


def heat_grid(points: Sequence[tuple[float, float, float]], cols: int = 16, rows: int = 9, *, now: float | None = None,
              half_life_days: float | None = None) -> list[list[float]]:
    """``rows`` x ``cols`` densities scaled so the hottest cell is 1.0 (all zero with no points).

    With ``now`` and ``half_life_days`` an event's weight halves every ``half_life_days`` (old traffic fades).
    """
    if cols < 1 or rows < 1:
        raise ValueError("grid must be at least 1x1")
    if half_life_days is not None and (not math.isfinite(half_life_days) or half_life_days < 0):
        raise ValueError("half_life_days must be finite and non-negative")
    grid = [[0.0] * cols for _ in range(rows)]
    for x, y, ts in points:
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(ts)):
            continue
        age = max(0.0, now - ts) if now is not None else 0.0
        w = 0.5 ** (age / (half_life_days * 86400)) if now is not None and half_life_days else 1.0
        grid[min(rows - 1, max(0, int(y * rows)))][min(cols - 1, max(0, int(x * cols)))] += w
    top = max((v for row in grid for v in row), default=0.0)
    return [[v / top for v in row] for row in grid] if top else grid


def cell_heat(grid: Sequence[Sequence[float]], x: float, y: float) -> float:
    """The grid value under the picture fraction (x, y)."""
    if not grid or not grid[0] or not (math.isfinite(x) and math.isfinite(y)):
        return 0.0
    rows, cols = len(grid), len(grid[0])
    return float(grid[min(rows - 1, max(0, int(y * rows)))][min(cols - 1, max(0, int(x * cols)))])
