"""Frigate's MQTT feed as Assist sees it: events, and whether Frigate's autotracker is tracking.

Only exact topics are subscribed (``<prefix>/events`` and ``<prefix>/<camera>/ptz_autotracker/active``
for each mapped camera). Payloads come from a network peer, so they are size-bounded and validated.
Nothing here moves a camera; ``busy`` is what the engine's gate asks.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from .config import FrigateIngest
from .notify import MqttAdapter, PahoAdapter

log = logging.getLogger("osprey.assist.frigate")
MAX_PAYLOAD: Final = 64 * 1024
MAX_OPEN: Final = 500          # open events kept; a runaway feed cannot grow memory


@dataclass(frozen=True)
class FrigateEvent:
    """One Frigate event update, reduced to what Assist uses. ``box`` is [x1, y1, x2, y2] in detect pixels."""

    id: str
    camera: str
    kind: str                  # new, update or end
    label: str
    score: float
    box: tuple[float, float, float, float] | None
    stationary: bool
    start: float
    end: float | None
    ts: float                  # when Assist heard it


def parse_event(payload: bytes, now: float) -> FrigateEvent | None:
    """A ``frigate/events`` message, or None when it is not a usable one."""
    if len(payload) > MAX_PAYLOAD:
        return None
    try:
        raw = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(raw, dict) or raw.get("type") not in ("new", "update", "end"):
        return None
    after = raw.get("after")
    if not isinstance(after, dict):
        return None
    eid, cam, label = after.get("id"), after.get("camera"), after.get("label")
    if not (isinstance(eid, str) and isinstance(cam, str) and isinstance(label, str) and eid and cam):
        return None
    def _finite(v: object) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    def _finite_float(v: object) -> float | None:
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            return float(v)
        return None

    box = after.get("box")
    parsed: tuple[float, float, float, float] | None = None
    if isinstance(box, list) and len(box) == 4 and all(_finite(v) for v in box):
        parsed = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
    score = _finite_float(after.get("top_score", after.get("score")))
    start = _finite_float(after.get("start_time"))
    end = _finite_float(after.get("end_time"))
    return FrigateEvent(eid, cam, str(raw["type"]), label[:64],
                        score if score is not None else 0.0,
                        parsed, bool(after.get("stationary")),
                        start if start is not None else now,
                        end, now)


class FrigateEvents:
    def __init__(self, cfg: FrigateIngest, adapter: MqttAdapter | None = None, *,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.clock = cfg, clock
        self.adapter: MqttAdapter | None = adapter
        self._lock = threading.Lock()
        self._open: dict[str, FrigateEvent] = {}
        self._active: dict[str, tuple[bool, float]] = {}   # frigate camera -> (on, when it changed)
        self._listeners: list[Callable[[FrigateEvent], None]] = []
        self.last_message = 0.0
        self.started = False

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.adapter is None:
            self.adapter = PahoAdapter(self.cfg.broker)
        p = self.cfg.topic_prefix
        self.adapter.subscribe(f"{p}/events", self._on_event)
        for cam in sorted(set(self.cfg.camera_map.values())):
            self.adapter.subscribe(f"{p}/{cam}/ptz_autotracker/active", self._on_active)
        self.adapter.start()
        self.started = True

    def stop(self) -> None:
        if self.adapter is not None and self.started:
            self.adapter.stop()
        self.started = False

    def listen(self, callback: Callable[[FrigateEvent], None]) -> None:
        self._listeners.append(callback)

    # ------------------------------------------------------------- inbound
    def _on_active(self, topic: str, payload: bytes, retained: bool) -> None:
        parts = topic.split("/")
        if len(parts) < 3 or len(payload) > 16:
            return
        text = payload.decode("utf-8", "replace").strip().upper()
        if text not in ("ON", "OFF"):
            return
        now = self.clock()
        self.last_message = now
        with self._lock:
            self._active[parts[-3]] = (text == "ON", now)

    def _on_event(self, topic: str, payload: bytes, retained: bool) -> None:
        if retained:
            return   # a retained event is history, not something happening now
        now = self.clock()
        event = parse_event(payload, now)
        if event is None:
            return
        self.last_message = now
        mapped = set(self.cfg.camera_map.values())
        if mapped and event.camera not in mapped:
            return
        with self._lock:
            if event.kind == "end":
                self._open.pop(event.id, None)
            else:
                if len(self._open) >= MAX_OPEN and event.id not in self._open:
                    self._prune(now)
                if event.id in self._open or len(self._open) < MAX_OPEN:
                    self._open[event.id] = event
        for cb in list(self._listeners):
            try:
                cb(event)
            except Exception:  # noqa: BLE001 - a listener must not stop the feed
                log.exception("assist: frigate event listener failed")

    def _prune(self, now: float) -> None:
        stale = [i for i, e in self._open.items() if now - e.ts > max(self.cfg.event_fresh_sec * 10, 600)]
        for i in stale:
            del self._open[i]

    # -------------------------------------------------------------- queries
    def active_for(self, camera: str) -> float | None:
        """Seconds since Frigate's autotracker went inactive (0 while it is tracking), or None if never heard."""
        now = self.clock()
        with self._lock:
            known = self._active.get(camera)
        if known is None:
            return None
        on, since = known
        if on:
            return 0.0 if now - since <= self.cfg.active_max_sec else None   # a missed OFF cannot pin Assist forever
        return now - since

    def moving_events(self, camera: str, ignore: frozenset[str] = frozenset()) -> list[FrigateEvent]:
        """Events open on this camera, heard recently, that are not stationary: a parked car is not 'in progress'."""
        now = self.clock()
        with self._lock:
            return [e for e in self._open.values()
                    if e.camera == camera and e.id not in ignore and not e.stationary and now - e.ts <= self.cfg.event_fresh_sec]

    def busy(self, camera: str, hold_sec: float, ignore: frozenset[str] = frozenset()) -> str | None:
        """Why Assist must stay still because of Frigate, or None.

        ``hold_sec`` is the tracking hold: Frigate's autotracker stays the camera's owner that long after it
        stops, because it returns the camera to its preset on its own timer.
        """
        age = self.active_for(camera)
        if age is not None and age < hold_sec:
            return "Frigate's autotracker is tracking" if age == 0 else "Frigate's autotracker only just stopped"
        if self.cfg.gate_on_events and self.moving_events(camera, ignore):
            return "a Frigate event is in progress"
        return None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"connected_feed": self.last_message > 0, "last_message": self.last_message or None,
                    "open_events": len(self._open), "autotracker": {c: on for c, (on, _) in self._active.items()}}
