"""Subject follow-up: zoom in on a small, still subject for one good frame, then go back.

Rules decide, with no model before the move, because a model call would take longer than the subject stays.
All of these must hold: the label and score qualify, the box is small, the subject is still or slow, Frigate
has had ``min_event_age_sec`` to start tracking it first, this event was not followed up before, the
budgets allow it, and Assist's gate is clear (no Frigate tracking or tracking hold, no event of Frigate's
moving, no person, no lease, no quiet hour). The gate is checked again before every step; if Frigate or a
person takes the camera mid-sequence Assist abandons it without returning and leaves the return to Frigate.

``observe`` and ``suggest`` log "would have followed up"; a follow-up is over in seconds, so there is nothing
to wait on an approval for. ``act`` and ``auto`` do it.
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from .client import OspreyError
from .frigate_events import FrigateEvent
from .metrics import crop_center

if TYPE_CHECKING:
    from .engine import Engine, _Cam

log = logging.getLogger("osprey.assist.followup")
LOG_KEEP: Final = 100
MAX_CANDIDATES: Final = 200
MAX_ZOOM_GAIN: Final = 8.0     # the zoom step is sized for a subject that needs this much magnification
GOOD: Final = 0.5              # followup.grade probability that counts as a usable frame


@dataclass
class _Cand:
    event: FrigateEvent
    first: float
    prev: tuple[float, float, float] | None = None      # centroid x, y (share of the frame) and when
    speed: float = 0.0                                  # share of the frame per second, from the last two updates
    done: bool = False


@dataclass
class _Learn:
    cands: dict[str, _Cand] = field(default_factory=dict)


def box_geometry(box: tuple[float, float, float, float], size: tuple[int, int]) -> tuple[float, float, float]:
    """(centre x, centre y, area), each a share of the frame."""
    w, h = size
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2 / w, (y1 + y2) / 2 / h, max(0.0, (x2 - x1) * (y2 - y1)) / (w * h))


def centre_offset(cx: float, cy: float) -> tuple[float, float]:
    """Frame shares to Osprey's centre offsets: x right, y up, -1 to 1."""
    return max(-1.0, min(1.0, (cx - 0.5) * 2)), max(-1.0, min(1.0, -(cy - 0.5) * 2))


def zoom_step(area: float, target: float, base: float, cap: float) -> float:
    """Zoom delta (a share of the zoom range) that should grow a box of ``area`` towards ``target``."""
    if area <= 0 or area >= target:
        return 0.0
    gain = math.sqrt(target / area)   # linear magnification wanted
    return round(min(cap, base * min(1.0, math.log(gain) / math.log(MAX_ZOOM_GAIN))), 4)


class Followup:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._lock = threading.Lock()
        self.cands: dict[str, _Cand] = {}
        self.done: dict[str, float] = {}

    @property
    def cfg(self) -> Any:
        return self.engine.cfg.followup

    def mode(self) -> str:
        return self.engine.mode("followup") if self.engine.cfg.frigate else "off"

    # -------------------------------------------------------------- inputs
    def on_event(self, ev: FrigateEvent) -> None:
        """Called from the MQTT thread: remember small, qualifying subjects. Nothing else happens here."""
        if self.mode() == "off" or ev.label not in self.cfg.labels or ev.score < self.cfg.min_score or ev.box is None:
            return
        if ev.kind == "end":
            with self._lock:
                self.cands.pop(ev.id, None)
            return
        size = self.engine.cfg.frigate.detect_size.get(ev.camera) if self.engine.cfg.frigate else None
        if size is None:
            return
        cx, cy, _ = box_geometry(ev.box, size)
        with self._lock:
            if ev.id in self.done:
                return
            cand = self.cands.get(ev.id)
            if cand is None:
                if len(self.cands) >= MAX_CANDIDATES:
                    self.cands.pop(next(iter(self.cands)))
                self.cands[ev.id] = _Cand(ev, ev.ts, (cx, cy, ev.ts))
                return
            if cand.prev and ev.ts > cand.prev[2]:
                cand.speed = math.hypot(cx - cand.prev[0], cy - cand.prev[1]) / (ev.ts - cand.prev[2])
            cand.prev = (cx, cy, ev.ts)
            cand.event = ev

    # ---------------------------------------------------------------- tick
    def tick(self, cs: _Cam, state: dict[str, Any], sentry: dict[str, Any]) -> None:
        """Called each poll with the camera lock held. At most one follow-up per call."""
        if self.mode() == "off":
            return
        fcam = self.engine.frigate_camera(cs.id)
        now = self.engine.clock()
        fresh_sec = self.engine.cfg.frigate.event_fresh_sec if self.engine.cfg.frigate else 30
        picked: _Cand | None = None
        with self._lock:
            if not self.cands:
                return
            for eid, cand in list(self.cands.items()):
                if cand.event.camera != fcam:
                    continue
                if now - cand.event.ts > fresh_sec:
                    del self.cands[eid]          # went quiet: Frigate stopped updating it
                    continue
                if now - cand.first < self.cfg.min_event_age_sec:
                    continue
                if not self._eligible(cand):
                    continue
                del self.cands[eid]
                self.done[eid] = now
                if len(self.done) > 1000:
                    self.done = {k: v for k, v in self.done.items() if now - v < 3600}
                picked = cand
                break
        if picked is not None:
            self._follow(cs, state, sentry, picked)

    def _frac(self, cand: _Cand) -> float:
        size = self.engine.cfg.frigate.detect_size[cand.event.camera]  # type: ignore[union-attr]  # checked in on_event
        return box_geometry(cand.event.box, size)[2]  # type: ignore[arg-type]

    def _limit(self, label: str) -> float:
        """The small-subject limit, tightened or loosened by how useful past zoomed frames of this label were."""
        return float(self.cfg.max_box_frac) * float(self.engine.store.get(f"fu_frac:{label}", 1.0))

    def _eligible(self, cand: _Cand) -> bool:
        ev = cand.event
        return self._frac(cand) < self._limit(ev.label) and (ev.stationary or cand.speed < self.cfg.slow_frac_per_sec)

    # ------------------------------------------------------------ sequence
    def _log(self, cam: str, cand: _Cand, outcome: str, **extra: Any) -> None:
        store = self.engine.store
        rows: list[dict[str, Any]] = store.get(f"followup_log:{cam}", [])
        rows.append({"ts": self.engine.clock(), "event": cand.event.id, "label": cand.event.label,
                     "score": cand.event.score, "box_frac": round(self._frac(cand), 5), "outcome": outcome, **extra})
        store.put(f"followup_log:{cam}", rows[-LOG_KEEP:])

    def _follow(self, cs: _Cam, state: dict[str, Any], sentry: dict[str, Any], cand: _Cand) -> None:
        eng = self.engine
        mode = self.mode()
        if mode in ("observe", "suggest"):
            self._log(cs.id, cand, "would follow up")
            return
        if reason := eng._gate(cs, state, moves=True, ignore_events=frozenset({cand.event.id})):
            self._log(cs.id, cand, f"skipped: {reason}")
            return
        if eng.store.spent(cs.id, "followup", 3600) >= self.cfg.per_hour or eng.store.spent(cs.id, "move", 3600) + 2 > eng.cfg.guardrails.moves_per_hour:
            self._log(cs.id, cand, "skipped: budget")
            return
        preset = eng._preset_name(state, sentry)
        token = eng._token_for(cs, preset)
        if token is None:
            self._log(cs.id, cand, "skipped: not at a saved preset, so it could not go back")
            return
        ev = cand.event
        size = eng.cfg.frigate.detect_size[ev.camera]  # type: ignore[union-attr]
        cx, cy, area = box_geometry(ev.box, size)  # type: ignore[arg-type]
        x, y = centre_offset(cx, cy)
        base = float(eng.store.get(f"fu_zoom:{cs.id}:{preset}:{ev.label}", self.cfg.zoom))
        zoom = zoom_step(area, self.cfg.target_box_frac, base, self.cfg.max_zoom)
        started = eng.clock()
        frame: bytes | None = None
        outcome = "done"
        held = False
        try:
            try:
                held = bool(cs.camera.hold(self.cfg.max_away_sec + 10, "assist-followup"))
            except OspreyError as exc:
                outcome = f"skipped: cannot pause the patrol ({exc.code})"
                return
            if not held:
                outcome = "skipped: could not pause the patrol"
                return
            eng.store.spend(cs.id, "followup")
            eng.store.spend(cs.id, "move")
            eng.store.spend(cs.id, "move")
            try:
                cs.camera.center(x, y, zoom)
                eng.sleep(self.cfg.settle_sec)
                after = cs.camera.state()
                if reason := eng._gate(cs, after, ignore_events=frozenset({cand.event.id})):
                    outcome = f"abandoned: {reason}"      # Frigate or a person has the camera: leave the return to them
                    return
                frame = cs.camera.snapshot()
            except OspreyError as exc:
                outcome = f"abandoned: {exc.code}"
                return
            if eng.clock() - started > self.cfg.max_away_sec:
                outcome = "slow: over max_away_sec"
            try:
                cs.camera.goto(token)
            except OspreyError as exc:
                outcome = f"could not return: {exc.code}"
        finally:
            if held:
                try:
                    cs.camera.release()
                except OspreyError:
                    pass
            extra: dict[str, Any] = {"preset": preset, "zoom": zoom}
            if frame is not None:
                extra.update(self._keep(cs, ev, preset, frame))
            self._log(cs.id, cand, outcome, **extra)

    def _keep(self, cs: _Cam, ev: FrigateEvent, preset: str, frame: bytes) -> dict[str, Any]:
        eng = self.engine
        extra: dict[str, Any] = {"frame": eng.store.save_frame(eng._fit(frame), kind="f")}
        sig = eng.signals.usable(crop_center(frame, self.cfg.crop)) if eng.signals is not None else None
        if sig is None:
            return extra
        extra["usable"] = round(sig.p, 3)
        zkey, fkey = f"fu_zoom:{cs.id}:{preset}:{ev.label}", f"fu_frac:{ev.label}"
        zoom = float(eng.store.get(zkey, self.cfg.zoom))
        frac = float(eng.store.get(fkey, 1.0))
        if sig.p >= GOOD:     # a good frame: this reach works, and the subject could have been a little bigger
            eng.store.put(fkey, min(2.0, frac * 1.1))
        else:                 # not usable: zoom closer next time, and be pickier about what is worth the trip
            eng.store.put(zkey, min(self.cfg.max_zoom, zoom + 0.1))
            eng.store.put(fkey, max(0.5, frac * 0.9))
        return extra

    def status(self, cam: str) -> dict[str, Any]:
        with self._lock:
            waiting = len(self.cands)
        return {"mode": self.mode(), "waiting": waiting, "log": self.engine.store.get(f"followup_log:{cam}", [])[-10:]}
