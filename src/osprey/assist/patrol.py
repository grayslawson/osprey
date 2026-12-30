"""Smart patrol: learn which patrol points earn their time, and shift dwell towards them.

No model is involved. Each patrol point is an arm; its payoff is weighted Frigate events per minute of
dwell, kept per context (day or night, a four hour block, weekday or weekend) with an exponential
half-life. Thompson sampling from a Gamma posterior picks each cycle's shares. Every point keeps at least
``min_dwell_sec`` so it can keep earning evidence, the cycle's total stays what the owner configured, and
no point moves more than ``max_change_per_cycle`` from its configured dwell.

The override goes out through ``POST /sentry/dwell`` with a TTL, so it dies with Assist. Assist never moves the
camera here. Frigate tracking, a person's hold and travel are never attributed to a point.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from .client import OspreyError
from .config import PatrolConfig
from .frigate_events import FrigateEvent

if TYPE_CHECKING:
    from .engine import Engine, _Cam

log = logging.getLogger("osprey.assist.patrol")
PRIOR_MIN: Final = 3.0              # minutes of exposure the shared prior is worth
MIN_CYCLE_SEC: Final = 60.0
SUGGEST_EVERY_SEC: Final = 86400.0
KEEP_SEC: Final = 7 * 86400.0       # a rejected card keeps the points it would have shortened at full dwell this long
SUGGEST_MIN_CHANGE: Final = 0.10    # no card for a schedule that is within 10 % of the configured one
NOT_AT_A_POINT: Final = ("tracking", "assist", "disabled", "error", "camera_busy", "busy")
LOG_KEEP: Final = 100


def context(ts: float, scene: str) -> tuple[str, int, bool]:
    t = time.localtime(ts)
    return (scene.upper(), t.tm_hour // 4, t.tm_wday >= 5)


def allocate(base: dict[str, float], shares: dict[str, float], min_dwell: float, max_change: float,
             keep: dict[str, float] | None = None) -> dict[str, float]:
    """Spread the cycle's total dwell by ``shares``; every point within +-max_change of its configured dwell.

    ``keep`` raises the lower bound of a point (a rejected card's "keep this point longer"); at most its configured dwell.
    """
    total = sum(base.values())
    floor = {k: min(min_dwell, v) for k, v in base.items()}
    lo = {k: max(floor[k], v * (1 - max_change), min(base[k], (keep or {}).get(k, 0.0))) for k, v in base.items()}
    hi = {k: v * (1 + max_change) for k, v in base.items()}
    flex = total - sum(floor.values())
    want = {k: floor[k] + shares[k] * flex for k in base}
    out = {k: min(hi[k], max(lo[k], want[k])) for k in base}
    for _ in range(6):   # hand what clamping took or gave back to the points that still have room
        gap = total - sum(out.values())
        room = {k: (hi[k] - out[k]) if gap > 0 else (out[k] - lo[k]) for k in out}
        free = sum(room.values())
        if abs(gap) < 0.01 or free <= 1e-9:
            break
        for k in out:
            out[k] += gap * room[k] / free if abs(gap) < free else (room[k] if gap > 0 else -room[k])
    return {k: round(v, 1) for k, v in out.items()}


def posterior(points: list[str], events: list[tuple[float, str, float]], visits: list[tuple[str, float, float]],
              now: float, half_life_days: float) -> dict[str, tuple[float, float]]:
    """Gamma(alpha, beta) per point: alpha counts weighted events, beta counts minutes, both decayed.

    ``events`` are (ts, point, weight); ``visits`` are (point, start, end). The prior is the all-points rate,
    worth ``PRIOR_MIN`` minutes, so a point with no data starts equal to the average.
    """
    def decay(ts: float) -> float:
        return float(0.5 ** (max(0.0, now - ts) / (half_life_days * 86400)))

    reward = dict.fromkeys(points, 0.0)
    minutes = dict.fromkeys(points, 0.0)
    for ts, point, weight in events:
        if point in reward:
            reward[point] += weight * decay(ts)
    for point, start, end in visits:
        if point in minutes and end > start:
            minutes[point] += (end - start) / 60.0 * decay(end)
    prior = max(0.01, (sum(reward.values()) + 0.1) / (sum(minutes.values()) + 1.0))
    return {p: (prior * PRIOR_MIN + reward[p], PRIOR_MIN + minutes[p]) for p in points}


def thompson(post: dict[str, tuple[float, float]], rng: random.Random) -> dict[str, float]:
    draws = {p: rng.gammavariate(a, 1.0 / b) for p, (a, b) in post.items()}
    total = sum(draws.values()) or 1.0
    return {p: v / total for p, v in draws.items()}


@dataclass
class _Track:
    point: str | None = None
    scene: str = "DAY"
    since: float = 0.0
    at: tuple[str | None, str] = (None, "DAY")   # where the camera is parked right now, for attribution
    at_ts: float = 0.0
    last_plan: float = 0.0
    plan: dict[str, Any] | None = None


class SmartPatrol:
    def __init__(self, engine: Engine, rng: random.Random | None = None) -> None:
        self.engine = engine
        self.rng = rng or random.Random()
        self._lock = threading.Lock()
        self.tracks: dict[str, _Track] = {}
        self._seen: dict[str, float] = {}

    @property
    def cfg(self) -> PatrolConfig:
        return self.engine.cfg.patrol

    def mode(self) -> str:
        # Without the Frigate feed there is nothing to learn from, so it stays idle.
        return self.engine.mode("patrol") if self.engine.cfg.frigate else "off"

    # ------------------------------------------------------------- inputs
    def tick(self, cs: _Cam, state: dict[str, Any], sentry: dict[str, Any], scene: str) -> None:
        """Called every poll: note which point the camera is parked at, close visits, and run the cycle."""
        if self.mode() == "off":
            self._close(cs.id, self.engine.clock())
            return
        now = self.engine.clock()
        point = self._parked_at(cs, state, sentry)
        closed: tuple[str, str, float] | None = None
        run_cycle = False
        cycle = 0.0
        base = self._base_dwell(sentry)
        with self._lock:
            tr = self.tracks.setdefault(cs.id, _Track())
            if point != tr.point or scene != tr.scene:
                if tr.point and now > tr.since:
                    closed = (tr.point, tr.scene, tr.since)
                tr.point, tr.scene, tr.since = point, scene, now
            tr.at, tr.at_ts = (point, scene), now
            if len(base) >= 2:
                cycle = max(MIN_CYCLE_SEC, sum(base.values()))
                if now - tr.last_plan >= cycle:
                    tr.last_plan = now
                    run_cycle = True
        if closed is not None:
            self.engine.store.add_visit(cs.id, closed[0], closed[1], closed[2], now)
        if run_cycle:
            self._cycle(cs, base, scene, cycle)

    def _close(self, cam: str, now: float) -> None:
        closed: tuple[str, str, float] | None = None
        with self._lock:
            tr = self.tracks.get(cam)
            if tr and tr.point and now > tr.since:
                closed = (tr.point, tr.scene, tr.since)
            if tr:
                tr.point = None
        if closed is not None:
            self.engine.store.add_visit(cam, closed[0], closed[1], closed[2], now)

    def _parked_at(self, cs: _Cam, state: dict[str, Any], sentry: dict[str, Any]) -> str | None:
        s = sentry.get("state") or {}
        point = s.get("point")
        if not point or not s.get("enabled") or s.get("state") in NOT_AT_A_POINT:
            return None
        if (state.get("ptz") or {}).get("status") not in ("IDLE", None):
            return None
        sig = state.get("assist_signals") or {}
        age = sig.get("auto_active_age_sec")
        if (age is not None and float(age) < self.engine.hold_sec(cs)) or float(sig.get("manual_hold_remaining_sec") or 0) > 0:
            return None
        fcam = self.engine.frigate_camera(cs.id)
        if self.engine.frigate is not None and fcam and self.engine.frigate.busy(fcam, self.engine.hold_sec(cs)):
            return None
        # A night view is a different preset for the same point.
        for item in (sentry.get("config") or {}).get("points", []):
            if str(point).casefold() in (str(item.get("name", "")).casefold(), str(item.get("night_preset") or "").casefold()):
                return str(item["name"])
        return str(point)

    def on_event(self, ev: FrigateEvent) -> None:
        """A Frigate event: count it once, against the point the camera was parked at, or against nothing."""
        weight = self.cfg.labels.get(ev.label)
        if self.mode() == "off" or weight is None or ev.kind == "end" or ev.score < self.cfg.min_score:
            return
        with self._lock:
            if ev.id in self._seen:
                return
            if len(self._seen) > 2000:
                self._seen = {k: v for k, v in self._seen.items() if ev.ts - v < 3600}
            self._seen[ev.id] = ev.ts
            matches: list[tuple[str, str | None, str]] = []
            for cam, fcam in (self.engine.cfg.frigate.camera_map if self.engine.cfg.frigate else {}).items():
                if fcam != ev.camera:
                    continue
                tr = self.tracks.get(cam)
                fresh = tr is not None and self.engine.clock() - tr.at_ts < 15
                point, scene = tr.at if tr is not None and fresh else (None, "DAY")
                matches.append((cam, point, scene))
        for cam, point, scene in matches:
            self.engine.store.add_activity(cam, ev.ts, ev.id, ev.label, ev.score, point or "none", scene, weight)

    # --------------------------------------------------------------- cycle
    def _base_dwell(self, sentry: dict[str, Any]) -> dict[str, float]:
        cfg = sentry.get("config") or {}
        interval = float(cfg.get("interval_sec") or 0)
        return {str(p["name"]): float(p.get("dwell_sec") or interval) for p in cfg.get("points", []) if p.get("name")
                and float(p.get("dwell_sec") or interval) > 0}

    def plan(self, cam: str, base: dict[str, float], scene: str, now: float | None = None) -> dict[str, Any]:
        now = self.engine.clock() if now is None else now
        ctx = context(now, scene)
        since = now - 6 * self.cfg.half_life_days * 86400
        store = self.engine.store
        events = [(r["ts"], r["point"], r["weight"]) for r in store.activity(cam, since)
                  if context(r["ts"], r["scene"]) == ctx]
        visits = [(r["point"], r["start"], r["end"]) for r in store.visits(cam, since) if context(r["start"], r["scene"]) == ctx]
        post = posterior(list(base), events, visits, now, self.cfg.half_life_days)
        shares = thompson(post, self.rng)
        kept = self.engine.store.get(f"patrol_keep:{cam}") or {}
        keep = kept.get("points", {}) if now < float(kept.get("until", 0)) else {}
        dwell = allocate(base, shares, self.cfg.min_dwell_sec, self.cfg.max_change_per_cycle, keep)
        dwell_minutes = sum(max(0.0, end - start) / 60.0 for _, start, end in visits)
        return {"ts": now, "context": {"scene": ctx[0], "block": ctx[1], "weekend": ctx[2]}, "base": base, "dwell": dwell,
                "evidence": {"events": len(events), "visits": len(visits), "dwell_min": round(dwell_minutes, 2)},
                "posterior": {p: {"rate_per_min": round(a / b, 4), "events": round(a, 2), "minutes": round(b, 2)}
                              for p, (a, b) in post.items()}}

    def _cycle(self, cs: _Cam, base: dict[str, float], scene: str, cycle: float) -> None:
        plan = self.plan(cs.id, base, scene)
        with self._lock:
            self.tracks[cs.id].plan = plan
        mode = self.mode()
        store = self.engine.store
        if mode == "observe":
            self._log(cs.id, plan, "observed")
            return
        approved = self.engine.clock() < float(store.get(f"patrol_approved_until:{cs.id}", 0))
        if mode in ("act", "auto") or approved:
            self._apply(cs, plan, min(86400.0, 2 * cycle))
            return
        self._log(cs.id, plan, "observed")
        self._suggest(cs, plan)

    def _apply(self, cs: _Cam, plan: dict[str, Any], ttl: float) -> None:
        try:
            cs.camera.set_dwell(plan["dwell"], ttl)
            self._log(cs.id, plan, "applied")
        except OspreyError as exc:
            self._log(cs.id, plan, f"refused: {exc.code}")

    def _log(self, cam: str, plan: dict[str, Any], outcome: str) -> None:
        store = self.engine.store
        rows: list[dict[str, Any]] = store.get(f"patrol_log:{cam}", [])
        rows.append({**plan, "outcome": outcome})
        store.put(f"patrol_log:{cam}", rows[-LOG_KEEP:])

    def _has_evidence(self, plan: dict[str, Any]) -> bool:
        ev = plan.get("evidence") or {}
        events = int(ev.get("events", 0))
        dwell_min = float(ev.get("dwell_min", 0.0))
        return events >= self.cfg.min_suggest_events and dwell_min >= self.cfg.min_suggest_dwell_min

    def _suggest(self, cs: _Cam, plan: dict[str, Any]) -> None:
        eng = self.engine
        store = eng.store
        now = eng.clock()
        if not self._has_evidence(plan):
            return
        if now - float(store.get(f"patrol_suggested_at:{cs.id}", 0)) < SUGGEST_EVERY_SEC:
            return
        moved = {p: (plan["dwell"][p] - b) / b for p, b in plan["base"].items()}
        if max(abs(v) for v in moved.values()) < SUGGEST_MIN_CHANGE:
            return
        store.put(f"patrol_suggested_at:{cs.id}", now)
        lines = ", ".join(f"{p} {plan['base'][p]:g}s to {plan['dwell'][p]:g}s" for p in plan["base"] if abs(moved[p]) >= 0.02)
        body = {"summary": f"Patrol schedule for the next day: {lines}", "change": f"Dwell time: {lines}",
                "expect": "More time where Frigate sees people and vehicles; the cycle length stays the same.",
                "warning": None, "plan": {"steps": [], "kind": "patrol", "dwell": plan["dwell"], "base": plan["base"]}, "reason": "",
                "metrics": None, "model_json": {"posterior": plan["posterior"], "context": plan["context"]},
                "outcome": None, "after_metrics": None}
        row = {"camera": cs.id, "capability": "patrol", "preset": "(patrol)", "scene": plan["context"]["scene"],
               "trigger": "daily", "problem": "schedule", "confidence": 1.0, "source": "bandit", "status": "pending",
               "structural": False, "expires_at": eng.clock() + eng.cfg.guardrails.pending_expire_hours * 3600,
               "before_frame": None, "after_frame": None}
        decision = store.add_decision(row, body)
        eng._notify(store.decision(decision), "suggested")

    def approve(self, cs: _Cam, row: dict[str, Any]) -> None:
        """Approving the daily card lets the schedule run as in ``act`` for a day."""
        eng = self.engine
        eng.store.put(f"patrol_approved_until:{cs.id}", eng.clock() + SUGGEST_EVERY_SEC)
        plan = row["plan"]
        ttl = SUGGEST_EVERY_SEC
        try:
            cs.camera.set_dwell({str(k): float(v) for k, v in plan["dwell"].items()}, ttl)
        except OspreyError as exc:
            from .engine import Refused
            raise Refused(f"Osprey refused the dwell override: {exc.code}") from None
        eng.store.update_decision(row["id"], status="applied", resolved_at=eng.clock(), expires_at=None)

    def reject(self, cs: _Cam, row: dict[str, Any]) -> None:
        """Rejecting the daily card is the owner saying "not that": the points it would have shortened keep their configured
        dwell for ``KEEP_SEC``. The points it would have lengthened may still grow; the rest of the learning is untouched."""
        eng = self.engine
        base = {str(k): float(v) for k, v in (row.get("plan") or {}).get("base", {}).items()}
        dwell = {str(k): float(v) for k, v in (row.get("plan") or {}).get("dwell", {}).items()}
        cut = {k: base[k] for k in base if dwell.get(k, base[k]) < base[k] - 0.05}
        if cut:
            eng.store.put(f"patrol_keep:{cs.id}", {"until": eng.clock() + KEEP_SEC, "points": cut})

    def release(self, cs: _Cam) -> None:
        """Kill switch: end any override and the day's approval."""
        self.engine.store.put(f"patrol_approved_until:{cs.id}", 0)
        try:
            cs.camera.clear_dwell()
        except OspreyError:
            pass

    def status(self, cam: str) -> dict[str, Any]:
        with self._lock:
            tr = self.tracks.get(cam)
            at = tr.at[0] if tr else None
            plan = tr.plan if tr else None
        store = self.engine.store
        return {"mode": self.mode(), "at": at, "plan": plan,
                "approved_until": store.get(f"patrol_approved_until:{cam}") or None,
                "keep": store.get(f"patrol_keep:{cam}") or None,
                "log": store.get(f"patrol_log:{cam}", [])[-10:]}


__all__ = ["SmartPatrol", "allocate", "context", "posterior", "thompson"]
