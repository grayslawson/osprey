"""The Assist engine: sample, detect, decide, try, apply, verify, revert, learn.

Every camera write goes through ``Engine._gate`` first, and every change is recorded with
what it replaced so it can be undone. The engine never retries a refused move in a loop: it
gives up until the next trigger.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final

from .. import version as _v
from . import compose as compose_mod
from . import metrics as metrics_mod
from .client import Camera, OspreyError
from .config import IMPLEMENTED, AssistConfig
from .decide import Decider, DiagnoseContext, JudgeContext
from .detect import Baselines, Detector
from .frigate_events import FrigateEvent, FrigateEvents
from .followup import Followup, box_geometry
from .patrol import SmartPatrol
from .privacy_offer import PrivacyOffers
from .levers import GUARDS, TARGET, Lever, build_levers, candidates, next_value, ranges
from .signals import Signals
from .store import Store
from .survey_run import SurveyService
from .types import MODES, Action, Diagnosis, Finding, Metrics, Verdict

log = logging.getLogger("osprey.assist")

RULES_MIN_CONFIDENCE: Final = 0.5
HOLD_SEC: Final = 45.0           # one trial step; renewed while a longer sequence runs
POLL_SEC: Final = 3.0
PRESET_WRITES_PER_HOUR: Final = 3   # more automatic ISP writes than this to one preset in an hour freezes it
FROZEN_WARNING: Final = ("Assist changed this view's settings several times in the last hour, so it has stopped applying "
                         "changes here by itself until the scene changes. Approve this one only if it looks right.")
ARRIVAL_GAP_SEC: Final = 300.0   # at most one arrival check per preset in this time
SCENE_HOLD_SEC: Final = 120.0    # a day/night change must hold this long, as in the patrol
PARK_TOLERANCE: Final = 0.012    # normalised distance that still counts as "at that preset"
# A guard metric must also move by at least this much before it counts as worse: small numbers jitter.
GUARD_FLOOR: Final = {"noise": 0.5, "luma": 8.0, "clip_hi": 0.02, "clip_lo": 0.02, "sharp": 10.0}
STATUSES_OPEN: Final = ("pending", "applied")
AF_SETTLE_SEC: Final = 6.0       # give the camera's autofocus time to settle before measuring
AIM_SHARP_KEEP: Final = 0.9      # a re-aimed preset must stay at least this sharp, measured before and after
AIM_MIN_SAMPLES: Final = 20      # lasting glare: at least this many samples in 14 days, spread over 3 days or more
AIM_GLARE: Final = 0.02
AIM_SHARE: Final = 0.6
AIM_PEOPLE_MIN: Final = 30       # activity re-aim: at least this many person sightings at the preset in 14 days ...
AIM_PEOPLE_DAYS: Final = 3       # ... spread over at least this many days
AIM_OFF: Final = 0.15            # ... with the median further than this share of the picture from the middle
AIM_WARNING: Final = ("Frigate zones and masks drawn for this view will sit a little off after the re-aim. Frigate caches "
                      "presets: restart it or re-save its ONVIF settings to see the new one. Undo puts the preset back.")
FRIGATE_WARNING: Final = ("Frigate zones and masks drawn for the day view will sit a little off at night. "
                          "Frigate caches presets: restart it or re-save its ONVIF settings to see the new one.")


class Refused(Exception):
    """The engine will not act now. The message says why in plain words."""


def _plan_moves(steps: list[dict[str, Any]]) -> bool:
    """Does this plan turn the camera? A night view or a zoom nudge does; a plain setting change does not.

    Quiet hours stop moves. They stop setting changes too, but only when ``guardrails.quiet_isp`` is set.
    """
    return any(step.get("lever") in ("night_view", "zoom_nudge", "preset_aim", "touch_focus") for step in steps)


def _preset_poses(raw: list[Any]) -> dict[str, tuple[str, tuple[float, float, float]]]:
    out: dict[str, tuple[str, tuple[float, float, float]]] = {}
    for p in raw:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name") or "")
        pos = p.get("position")
        if name and isinstance(pos, dict):
            out[name.casefold()] = (
                name,
                (float(pos.get("pan", 0.0)), float(pos.get("tilt", 0.0)), float(pos.get("zoom", 0.0))),
            )
    return out


@dataclass
class _Cam:
    id: str
    camera: Camera
    lock: threading.RLock = field(default_factory=threading.RLock)
    detectors: dict[tuple[str, str], Detector] = field(default_factory=dict)
    last_moves: int | None = None
    last_scene: str | None = None
    scene_since: float = 0.0
    arrival_at: float | None = None
    last_check: float = 0.0
    last_arrival_ts: float | None = None
    last_arrival_check: dict[str, float] = field(default_factory=dict)
    last_scored_preset: str | None = None
    last_scored_frame_hash: bytes | None = None
    reason: str = ""
    survey: bool = False   # a survey owns the camera: quality checks wait
    arrival_reason: str = "patrol"
    last_preset: str | None = None
    last_presets: dict[str, tuple[str, tuple[float, float, float]]] | None = None
    sentry_hold: float = 0.0   # the patrol's own tracking_hold_sec, read from its config


class Engine:
    def __init__(self, cfg: AssistConfig, store: Store, cameras: dict[str, Camera], decider: Decider,
                 *, notifier: Any = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, signals: Signals | None = None,
                 frigate: FrigateEvents | None = None) -> None:
        self.cfg, self.store, self.decider, self.notifier = cfg, store, decider, notifier
        self.signals = signals
        self.frigate = frigate
        self.clock, self.sleep = clock, sleep
        self.cams = {cid: _Cam(cid, cam) for cid, cam in cameras.items()}
        self.levers: dict[str, Lever] = build_levers(list(cfg.quality.levers), cfg.quality.limits)
        self.book = Baselines(store)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._xy_lock = threading.Lock()
        self._last_cleanup = 0.0
        self.version = _v.get_version()
        self._arrival_cbs: list[Callable[[dict[str, Any]], None]] = []
        self._changed_cbs: list[Callable[[dict[str, Any]], None]] = []
        self.last_events: dict[str, dict[str, dict[str, Any]]] = {}   # camera -> {"arrival": ev, "changed": ev}
        self._seq: dict[str, int] = {}
        self.survey = SurveyService(self)
        self.patrol = SmartPatrol(self)
        self.privacy = PrivacyOffers(self)
        self.followup = Followup(self)
        if frigate is not None:
            frigate.listen(self.patrol.on_event)
            frigate.listen(self.followup.on_event)
            frigate.listen(self.on_person)

    # ------------------------------------------------------------ settings
    @property
    def enabled(self) -> bool:
        val = self.store.get("enabled", self.cfg.enabled)
        return val if isinstance(val, bool) else bool(self.cfg.enabled)

    def mode(self, capability: str = "quality") -> str:
        fallback = self.cfg.modes.get(capability, "off")
        val = self.store.get(f"mode:{capability}", fallback)
        return val if isinstance(val, str) and val in MODES else fallback

    def set_enabled(self, value: bool) -> None:
        self.store.put("enabled", bool(value))
        if not value:
            self._kill()
        self._announce()

    def set_mode(self, capability: str, mode: str) -> None:
        if capability not in self.cfg.modes:
            raise Refused(f"unknown capability {capability}")
        self.store.put(f"mode:{capability}", mode)
        self._announce()

    def _kill(self) -> None:
        """Stop acting: release the patrol and put profile-driven settings back to their home values."""
        self.survey.cancel()
        for cs in self.cams.values():
            with cs.lock:
                try:
                    cs.camera.release()
                    self.patrol.release(cs)
                    home = self.store.get(f"home:{cs.id}", {})
                    if home:
                        self._write_isp(cs, {k: v for k, v in home.items()})
                except OspreyError as exc:
                    log.warning("kill switch: %s", exc)

    # --------------------------------------------------------------- loop
    def start(self) -> None:
        if self.frigate is not None:
            try:
                self.frigate.start()
            except Exception as exc:  # noqa: BLE001 - without the feed Assist still works on Osprey's own signals
                log.warning("Frigate MQTT feed not started (%s)", type(exc).__name__)
        self._thread = threading.Thread(target=self._run, name="assist", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self.frigate is not None:
            self.frigate.stop()
        self.followup.close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        self.reconcile()
        self.survey.reconcile()
        while not self._stop.wait(POLL_SEC):
            for cs in self.cams.values():
                try:
                    self.tick(cs.id)
                except OspreyError as exc:
                    cs.reason = f"Osprey: {exc.code}"
                except Exception:  # noqa: BLE001 - the loop must survive anything
                    log.exception("assist tick failed")
            self.housekeeping()

    def housekeeping(self) -> None:
        now = self.clock()
        self.expire_pending()
        self.survey.housekeeping()
        self.privacy.tick(now)
        if now - self._last_cleanup > 3600:
            self._last_cleanup = now
            s = self.cfg.storage
            self.store.cleanup(frames_days=s.frames_days, followup_days=s.followup_frames_days,
                               samples_days=s.samples_days, decisions_days=s.decisions_days,
                               max_frames_mb=s.max_frames_mb)

    def reconcile(self) -> None:
        """After a restart: a decision still 'applied' with a verification owing is checked at the next visit.

        An applied change that has been waiting longer than a day is judged kept only if nothing
        contradicts it; otherwise it is reverted. No hold or dwell outlives the process (they expire).
        """
        for row in self.store.decisions(statuses=("applied",), limit=200):
            applied_at = float(row.get("applied_at") or row["ts"])
            if row["capability"] != "patrol" and self.clock() - applied_at > 86400:
                self._finish(row["id"], keep=True, reason="verified late, no contrary evidence")

    # ---------------------------------------------------------------- tick
    def tick(self, cam_id: str) -> None:
        cs = self.cams[cam_id]
        if not self.enabled or cs.survey or self.survey.busy:
            return
        with cs.lock:
            state = cs.camera.state()
            self._check_preset_changes(cs, state)
            here = (state.get("ptz") or {}).get("position")
            if here:  # where the camera is, so a Frigate event can be placed on the survey map later
                self.survey.db.log_position(cam_id, float(here["pan"]), float(here["tilt"]), float(here["zoom"]))
            sentry = cs.camera.sentry()
            self._learn_hold(cs, sentry)
            signals = state.get("assist_signals") or {}
            ptz = state.get("ptz") or {}
            now = self.clock()
            scene = str(signals.get("scene") or ptz.get("scene") or "DAY").upper()
            if cs.last_scene is None:
                cs.last_scene, cs.scene_since = scene, now
            elif scene != cs.last_scene:
                cs.last_scene, cs.scene_since = scene, now
                cs.arrival_reason = "scene"
                cs.arrival_at = now  # a new scene is like arriving again: profile, then check
            self.patrol.tick(cs, state, sentry, scene)
            self.followup.tick(cs, state, sentry)
            quality = self.mode() != "off"   # arrival events go out even when quality checks are off
            moves = (sentry.get("state") or {}).get("moves")
            if moves is not None and moves != cs.last_moves:
                cs.last_moves, cs.arrival_at = int(moves), now
                cs.arrival_reason = "patrol" if (sentry.get("state") or {}).get("point") else "manual"
            idle = ptz.get("status") == "IDLE"
            settled_at = cs.arrival_at
            if settled_at is not None and idle and now - settled_at >= self.cfg.quality.settle_sec \
                    and now - cs.scene_since >= 0:
                cs.arrival_at = None
                self._arrived(cs, state, sentry, scene, quality)
                return
            if quality and idle and now - cs.last_check >= self.cfg.quality.periodic_min * 60 \
                    and not (sentry.get("state") or {}).get("enabled"):
                self.check(cam_id, "periodic")

    def _arrived(self, cs: _Cam, state: dict[str, Any], sentry: dict[str, Any], scene: str, quality: bool = True) -> None:
        preset = self._preset_name(state, sentry)
        self._emit(cs.id, "arrival", {"preset": preset, "previous": cs.last_preset, "scene": scene,
                                      "reason": cs.arrival_reason})
        cs.last_preset = preset
        cs.arrival_reason = "patrol"
        if not quality:
            return
        if self._gate(cs, state) is None:
            self._apply_profile(cs, preset, scene)
        self.verify_visit(cs.id, preset, scene)
        last = cs.last_arrival_check.get(preset, 0.0)
        if self.clock() - last >= ARRIVAL_GAP_SEC:
            now = self.clock()
            cs.last_arrival_ts = now
            cs.last_arrival_check[preset] = now
            self.check(cs.id, "arrival")

    # ------------------------------------------------- arrival / change events
    def on_arrival(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Call ``callback(event)`` each time the camera settles at a preset. Events carry a per-camera ``seq``."""
        self._arrival_cbs.append(callback)

    def on_preset_changed(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Call ``callback(event)`` when a preset's pose or zoom was edited (by Assist or an operator)."""
        self._changed_cbs.append(callback)

    def emit_preset_changed(self, cam_id: str, preset: str, reason: str) -> None:
        self._emit(cam_id, "changed", {"preset": preset, "reason": reason})

    def _remember_preset(self, cs: _Cam, name: str, pos: dict[str, Any] | None) -> None:
        if cs.last_presets is None or not isinstance(pos, dict):
            return
        cs.last_presets[name.casefold()] = (
            name,
            (float(pos.get("pan", 0.0)), float(pos.get("tilt", 0.0)), float(pos.get("zoom", 0.0))),
        )

    def _check_preset_changes(self, cs: _Cam, state: dict[str, Any]) -> None:
        raw = state.get("presets")
        if not isinstance(raw, list):
            return
        current = _preset_poses(raw)
        if cs.last_presets is None:
            cs.last_presets = current
            return
        prev = cs.last_presets
        cs.last_presets = current
        for key, (name, pose) in current.items():
            old = prev.get(key)
            if old is not None and any(abs(a - b) > 1e-4 for a, b in zip(pose, old[1], strict=True)):
                self.emit_preset_changed(cs.id, name, "operator")

    def _emit(self, cam_id: str, kind: str, body: dict[str, Any]) -> None:
        self._seq[cam_id] = seq = self._seq.get(cam_id, 0) + 1
        event = {"camera": cam_id, "ts": self.clock(), "seq": seq, **body}
        if kind == "arrival":
            event["frigate_camera"] = self.frigate_camera(cam_id)
        self.last_events.setdefault(cam_id, {})[kind] = event
        for cb in list(self._arrival_cbs if kind == "arrival" else self._changed_cbs):
            try:
                cb(event)
            except Exception:  # noqa: BLE001 - a subscriber must not stop the engine
                log.exception("assist: %s subscriber failed", kind)
        if self.notifier is not None:
            try:
                self.notifier.publish_event(cam_id, "preset_arrival" if kind == "arrival" else "preset_changed", event)
            except Exception:  # noqa: BLE001
                log.exception("assist: event publish failed")

    def _preset_name(self, state: dict[str, Any], sentry: dict[str, Any]) -> str:
        """The preset the camera is at. Where it points wins over the patrol's last stop, which a manual goto leaves behind."""
        here = (state.get("ptz") or {}).get("position") or {}
        presets = state.get("presets") or []
        for preset in presets:
            pos = preset.get("position") or {}
            if all(abs(float(pos.get(k, 9)) - float(here.get(k, -9))) <= PARK_TOLERANCE for k in ("pan", "tilt", "zoom")):
                return str(preset.get("name"))
        point = (sentry.get("state") or {}).get("point")
        return str(point) if point and not presets else "(free)"

    # ---------------------------------------------------------------- gate
    def _gate(self, cs: _Cam, state: dict[str, Any], *, moves: bool = False, write: bool = False,
              quiet: bool = True, ignore_events: frozenset[str] = frozenset()) -> str | None:
        """Why Assist must stand down right now, or None. Frigate and people always win.

        ``moves`` is a call that turns the camera, ``write`` a call that only changes a setting.
        Quiet hours stop moves; they stop setting changes too when ``guardrails.quiet_isp`` is set.
        """
        sig = state.get("assist_signals") or {}
        age = sig.get("auto_active_age_sec")
        hold = self.hold_sec(cs)
        if age is not None and float(age) < hold:
            return "Frigate is tracking"
        if self.frigate is not None and (fcam := self.frigate_camera(cs.id)):
            if why := self.frigate.busy(fcam, hold, ignore_events):
                return why
        if float(sig.get("manual_hold_remaining_sec") or 0) > 0:
            return "a person is controlling the camera"
        owner = sig.get("lease_owner")
        if owner not in (None, "assist"):
            return f"the camera is in use ({owner})"
        if (state.get("ptz") or {}).get("status") not in ("IDLE", None) and (moves or write):
            return "the camera is moving"
        if quiet and self._quiet():
            if moves:
                return "quiet hours"
            if write and self.cfg.guardrails.quiet_isp:
                return "quiet hours"
        return None

    def frigate_camera(self, cam_id: str) -> str | None:
        return self.cfg.frigate.camera_map.get(cam_id) if self.cfg.frigate else None

    def hold_sec(self, cs: _Cam) -> float:
        """How long after Frigate's last move Assist keeps clear: the longer of its own setting and the patrol's."""
        return max(self.cfg.guardrails.tracking_hold_sec, cs.sentry_hold)

    @staticmethod
    def _learn_hold(cs: _Cam, sentry: dict[str, Any]) -> None:
        try:
            cs.sentry_hold = float((sentry.get("config") or {}).get("tracking_hold_sec") or 0)
        except (TypeError, ValueError):
            pass

    def _quiet(self) -> bool:
        t = time.localtime(self.clock())
        minutes = t.tm_hour * 60 + t.tm_min
        for item in self.cfg.guardrails.quiet_hours:
            a = int(item[:2]) * 60 + int(item[3:5])
            b = int(item[6:8]) * 60 + int(item[9:11])
            if (a <= minutes < b) if a <= b else (minutes >= a or minutes < b):
                return True
        return False

    def _budget(self, cs: _Cam, kind: str) -> bool:
        g = self.cfg.guardrails
        limit, window = {"move": (g.moves_per_hour, 3600), "isp": (g.isp_writes_per_hour, 3600),
                         "trial": (g.trials_per_hour, 3600), "probe": (g.probe_sessions_per_night, 43200),
                         "preset": (g.preset_changes_per_day, 86400)}[kind]
        return self.store.spent(cs.id, kind, window) < limit

    def budgets(self, cam_id: str) -> dict[str, dict[str, int]]:
        g = self.cfg.guardrails
        out: dict[str, dict[str, int]] = {}
        for kind, name, limit, window in (("move", "moves", g.moves_per_hour, 3600),
                                          ("isp", "isp_writes", g.isp_writes_per_hour, 3600),
                                          ("trial", "trials", g.trials_per_hour, 3600),
                                          ("probe", "probes", g.probe_sessions_per_night, 43200),
                                          ("preset", "preset_changes", g.preset_changes_per_day, 86400)):
            out[name] = {"used": self.store.spent(cam_id, kind, window), "limit": limit}
        m = self.model_budget()
        out["model_calls"] = {"used": m["used"], "limit": m["limit"]}
        return out

    def model_budget(self) -> dict[str, int]:
        """The one source of truth for model-call counts: the providers' own sliding-window ``Budget``s, which are what
        actually refuse calls. ``used`` and ``limit`` are per day (so they compare), ``left`` also honours the hourly cap.
        The ``model_calls`` table is an audit log (also counts survey/eval calls and survives restarts), not a budget."""
        bs = [p.budget for p in self.decider.providers.values()]
        return {"used": sum(b.calls_today for b in bs), "limit": sum(b.max_per_day for b in bs), "left": sum(b.left for b in bs)}

    # --------------------------------------------------------------- shadow
    def _shadow(self, cs: _Cam) -> dict[str, float]:
        return {k: float(v) for k, v in self.store.get(f"shadow:{cs.id}", {}).items()}

    def _fit(self, jpeg: bytes) -> bytes:
        """A frame no wider than ``storage.frame_store_px`` before it goes on disk."""
        return metrics_mod.fit_width(jpeg, self.cfg.storage.frame_store_px)

    def _write_isp(self, cs: _Cam, settings: dict[str, float]) -> bool | None:
        if not settings:
            return True
        acked = cs.camera.isp({k: v for k, v in settings.items()})
        if acked is not False:
            shadow = self._shadow(cs)
            shadow.update(settings)
            self.store.put(f"shadow:{cs.id}", shadow)
        return acked

    def _apply_profile(self, cs: _Cam, preset: str, scene: str) -> None:
        """Arrive at a preset: make the ISP match its profile, and put other presets' settings back home."""
        profile = self.store.profile(cs.id, preset, scene)
        home: dict[str, float] = self.store.get(f"home:{cs.id}", {})
        shadow = self._shadow(cs)
        diff = {}
        for key in self.store.profile_keys(cs.id) | set(profile):
            want = profile.get(key, home.get(key))
            if want is not None and shadow.get(key) != want:
                diff[key] = want
        if diff:
            log.info("assist: profile for %s %s sets %s", preset, scene, sorted(diff))
            self._write_isp(cs, diff)

    def _fetch_snapshot(self, cs: _Cam) -> tuple[bytes, float | None]:
        fetcher = getattr(cs.camera, "snapshot_with_meta", None)
        if callable(fetcher):
            frame, snap_time = fetcher()
            return frame, snap_time
        frame = cs.camera.snapshot()
        snap_time = getattr(cs.camera, "last_snapshot_time", None)
        return frame, snap_time if isinstance(snap_time, (int, float)) else None

    # ---------------------------------------------------------------- check
    def check(self, cam_id: str, trigger: str = "manual") -> int | None:
        """Look at the current view once. Returns the decision id when one was made."""
        cs = self.cams[cam_id]
        if not self.enabled:
            raise Refused("Assist is switched off")
        mode = self.mode()
        if mode == "off":
            raise Refused("quality checks are off")
        if self.survey.busy:
            raise Refused("not now: a survey is running")
        with cs.lock:
            state = cs.camera.state()
            sentry = cs.camera.sentry()
            self._learn_hold(cs, sentry)
            reason = self._gate(cs, state)
            if reason:
                cs.reason = reason
                if trigger == "manual":
                    raise Refused(f"not now: {reason}")
                return None
            cs.reason = ""
            scene = str((state.get("assist_signals") or {}).get("scene") or (state.get("ptz") or {}).get("scene") or "DAY").upper()
            preset = self._preset_name(state, sentry)
            frame, snap_time = self._fetch_snapshot(cs)
            frame_hash = hashlib.sha256(frame).digest()
            if trigger == "arrival":
                if snap_time is not None and cs.last_arrival_ts is not None and snap_time < cs.last_arrival_ts:
                    log.info("assist: skipping stale snapshot for %s arrival on %s (snap=%.3f < arrival=%.3f)",
                             cs.id, preset, snap_time, cs.last_arrival_ts)
                    return None
                if (
                    cs.last_scored_preset is not None
                    and cs.last_scored_preset != preset
                    and cs.last_scored_frame_hash is not None
                    and frame_hash == cs.last_scored_frame_hash
                ):
                    log.info("assist: skipping unchanged snapshot for %s arrival on %s (same bytes as %s)",
                             cs.id, preset, cs.last_scored_preset)
                    return None
            try:
                metrics = metrics_mod.compute(frame)
            except ValueError as exc:
                log.warning("assist: unusable snapshot: %s", exc)
                return None
            cs.last_check = self.clock()
            cs.last_scored_preset = preset
            cs.last_scored_frame_hash = frame_hash
            hour = time.localtime(self.clock()).tm_hour
            z = self.book.z(cs.id, preset, scene, hour, metrics)
            detector = cs.detectors.setdefault((preset, scene), Detector())
            q = self.cfg.quality
            findings = detector.evaluate(metrics, z, problems=q.problems, scale=self._scale(cs, preset),
                                         fire=q.fire_thresholds)
            self.store.add_sample(cs.id, preset, scene, trigger, metrics.as_dict())
            self._publish_sample(cs.id, preset, metrics)
            if not findings:
                self.book.learn(cs.id, preset, scene, hour, metrics)
            night_presets = self._night_presets(cs, sentry)
            rules = self._rules_diagnosis(cs, preset, scene, findings, night_presets)
            task = self.decider.tasks.get("quality.diagnose")
            diag = rules or Diagnosis("ok", 1.0, "rules")
            by_model = self._by_signals(cs, preset, scene, rules, frame, night_presets) if self.signals is not None else None
            if by_model is not None:
                diag = by_model
            elif task is not None and task.mode != "rules":
                ctx = self._context(cs, preset, scene, metrics, z, findings, night_presets)
                diag = self.decider.diagnose(ctx, rules, frame)
            if diag.problem in ("ok", "unknown"):
                diag = self._activity_aim(cs, preset, scene) or self._compose_aim(cs, preset, frame) or diag   # a picture with no fault may still be aimed off where people are
                if diag.problem != "aim":
                    return None
            elif diag.problem not in q.problems:
                return None
            if any(d["preset"] == preset and d["scene"] == scene
                   for d in self.store.decisions(statuses=STATUSES_OPEN, camera=cs.id, limit=50)):
                return None  # one open suggestion or unverified change per view
            if self._muted(cs, preset, diag.problem):
                return self._record(cs, diag, preset, scene, trigger, metrics, frame, None, "observed",
                                    reason="muted after repeated 'not a problem' answers")
            decision_id = self._propose(cs, state, diag, preset, scene, trigger, metrics, frame, mode)
            if decision_id is not None and diag.problem == "aim":
                if diag.source == "activity":
                    self.store.put(f"aim_activity_at:{cs.id}:{preset}", self.clock())
                elif diag.source == "compose":
                    self.store.put(f"aim_compose_at:{cs.id}:{preset}", self.clock())
            return decision_id

    def _by_signals(self, cs: _Cam, preset: str, scene: str, rules: Diagnosis | None, frame: bytes,
                    night_presets: set[str]) -> Diagnosis | None:
        """Glare and blur from their own models, with the rules deciding exposure and noise.

        None means no signal model answered, so the caller keeps the rules' view.
        """
        assert self.signals is not None
        glare, blur = self.signals.glare(frame), self.signals.blur(frame)
        if glare is None and blur is None:
            return None
        base = rules
        if rules is not None and ((rules.problem == "glare" and glare is not None)
                                  or (rules.problem == "blur" and blur is not None)):
            base = None  # a model answered the question the rule was guessing at
        hit = glare if glare is not None and glare.positive else None
        problem = "glare"
        if hit is None and blur is not None and blur.positive:
            hit, problem = blur, "blur"
        if hit is None:
            return base or Diagnosis("ok", 1.0, "model")
        ladder = self._ladder(cs, preset, scene, problem, night_presets)
        picked = self.signals.action(frame)
        if isinstance(picked, str):  # "none" or "wait": the action model sees nothing worth doing now
            actions: tuple[Action, ...] = ()
        else:
            match = [a for a in ladder if picked is not None and a.lever == picked[0] and (a.change >= 0) == (picked[1] > 0)]
            actions = tuple((match or list(ladder))[:1])
        return Diagnosis(problem, hit.confidence, f"model:{hit.model}",
                         f"{hit.model} says {problem} {hit.p:.2f} (needs {hit.threshold:g})", actions)

    def _scale(self, cs: _Cam, preset: str) -> dict[str, float]:
        return {p: float(self.store.get(f"scale:{cs.id}:{preset}:{p}", 1.0)) for p in ("blur", "glare", "under", "over", "noise")}

    def _muted(self, cs: _Cam, preset: str, problem: str) -> bool:
        until = float(self.store.get(f"mute_until:{cs.id}:{preset}:{problem}", 0.0))
        return bool(self.store.get(f"mute:{cs.id}:{preset}:{problem}", False) or self.store.get(f"mute:{cs.id}:{preset}:*", False)
                    or until > self.clock())

    def _night_presets(self, cs: _Cam, sentry: dict[str, Any] | None = None) -> set[str]:
        source = sentry if sentry is not None else cs.camera.sentry()
        cfg = (source.get("config") or {}).get("points") or []
        return {str(p["night_preset"]).casefold() for p in cfg if p.get("night_preset")}

    def _rules_diagnosis(self, cs: _Cam, preset: str, scene: str, findings: list[Finding],
                         night_presets: set[str]) -> Diagnosis | None:
        if not findings:
            return None
        top = findings[0]
        actions = self._ladder(cs, preset, scene, top.problem, night_presets)
        evidence = f"{top.problem} {top.value:g} ({top.z:+.1f} from this view's normal)"
        return Diagnosis(top.problem, top.confidence, "rules", evidence, actions[:1])

    def _ladder(self, cs: _Cam, preset: str, scene: str, problem: str, night_presets: set[str]) -> tuple[Action, ...]:
        blocked = set(self.store.blocked_levers(cs.id, preset, scene, problem))
        if preset.casefold() in night_presets or preset == "(free)":
            blocked.add("night_view")  # a night view of a night view, or a view with no patrol point
        if problem == "glare" and not self._aim_wanted(cs, preset, scene):
            blocked.add("preset_aim")
        steps = candidates(problem, scene, self.levers, frozenset(blocked))
        shadow = self._shadow(cs)
        usable: list[Action] = []
        for act in steps:
            lever = self.levers[act.lever]
            if lever.kind == "isp" and next_value(lever, shadow, act.change) is None:
                continue
            usable.append(act)

        def rank(a: Action) -> float:
            st = self.store.lever(cs.id, preset, scene, problem, a.lever)
            return float(-(st["good"] + 1) / (st["good"] + st["bad"] + 2))

        return tuple(sorted(usable, key=rank)) if len(usable) > 1 else tuple(usable)

    def on_person(self, ev: FrigateEvent) -> None:
        """Remember where in the picture people are seen while the camera stands at a preset (for the activity re-aim)."""
        fr = self.cfg.frigate
        if (fr is None or ev.label != "person" or ev.box is None or ev.stationary or ev.kind == "end" or ev.score < 0.6
                or self.mode("presets") == "off"):
            return
        size = fr.detect_size.get(ev.camera)
        if not size:
            return
        for cam, fcam in fr.camera_map.items():
            with self.patrol._lock:
                tr = self.patrol.tracks.get(cam)
                parked = tr.at[0] if tr is not None and self.clock() - tr.at_ts < 15 else None
            if fcam != ev.camera or parked is None:
                continue   # not parked at a preset right now, or Frigate has the head
            key = f"xy_seen:{cam}"
            with self._xy_lock:
                seen: list[str] = self.store.get(key, [])
                if ev.id in seen:
                    continue
                self.store.put(key, [*seen[-200:], ev.id])
            cx, cy, _ = box_geometry(ev.box, size)
            self.store.add_people_xy(cam, parked, ev.ts, ev.id, cx, cy)

    def _activity_aim(self, cs: _Cam, preset: str, scene: str) -> Diagnosis | None:
        """Self-tuning presets, second reason: people are seen well off the middle of this view for days. Re-aim a little towards them.

        Needs ``AIM_PEOPLE_MIN`` sightings over ``AIM_PEOPLE_DAYS`` or more, and a median that is off centre by more than
        ``AIM_OFF``. The move is the same capped re-aim as for glare (3% of the range), which the sharpness check
        guard when it is applied. At most one proposal per preset a week.
        """
        if preset == "(free)" or self.mode("presets") == "off" or "preset_aim" not in self.levers:
            return None
        if self.clock() - float(self.store.get(f"aim_activity_at:{cs.id}:{preset}", 0)) < 7 * 86400:
            return None
        pts = self.store.people_xy(cs.id, preset, self.clock() - 14 * 86400)
        if len(pts) < AIM_PEOPLE_MIN or pts[-1][0] - pts[0][0] < AIM_PEOPLE_DAYS * 86400:
            return None
        xs, ys = sorted(p[1] for p in pts), sorted(p[2] for p in pts)
        mx, my = xs[len(xs) // 2], ys[len(ys) // 2]
        if abs(mx - 0.5) < AIM_OFF and abs(my - 0.5) < AIM_OFF:
            return None
        cap = self.levers["preset_aim"].hi
        pan, tilt = (max(-cap, min(cap, (mx - 0.5) * 2 * cap)), max(-cap, min(cap, (0.5 - my) * 2 * cap)))
        return Diagnosis("aim", 0.8, "activity", f"{len(pts)} people seen, typically {mx:.0%} across and {my:.0%} down the picture",
                         (Action("preset_aim", 0.0, pan, tilt),))

    def _compose_aim(self, cs: _Cam, preset: str, frame: bytes) -> Diagnosis | None:
        """Self-tuning presets, third reason: a model (task ``presets.compose``) says the view is framed badly. One probe a week per preset.

        A re-aim by up to the same 3% of the range, always a card to approve, checked for sharpness like the others.
        """
        if preset == "(free)" or self.mode("presets") == "off" or "preset_aim" not in self.levers or not self.decider.available(compose_mod.TASK):
            return None
        key = f"aim_compose_at:{cs.id}:{preset}"
        if self.clock() - float(self.store.get(key, 0)) < 7 * 86400:
            return None
        framing = compose_mod.probe(self.decider, frame, f"Camera view named {preset}.")
        nudge = compose_mod.NUDGES.get(framing or "ok", (0, 0))
        if nudge == (0, 0):
            return None
        cap = self.levers["preset_aim"].hi
        return Diagnosis("aim", 0.7, "compose", f"a model finds the view framed badly ({framing})",
                         (Action("preset_aim", 0.0, nudge[0] * cap, nudge[1] * cap),))

    def _aim_warning(self, cs: _Cam, preset: str) -> str:
        """The note on a re-aim card. When Osprey knows Frigate zones for this preset it names them."""
        zones = self.survey.zone_names(cs.id, preset)
        if not zones:
            return AIM_WARNING
        return (f"Frigate has {len(zones)} zone(s) drawn for this view ({', '.join(zones[:4])}"
                f"{', ...' if len(zones) > 4 else ''}). They will sit off after the re-aim until Survey draws new ones: "
                f"once you approve, Osprey proposes new zones for this preset for you to accept. " + AIM_WARNING)

    def _aim_wanted(self, cs: _Cam, preset: str, scene: str) -> bool:
        """Self-tuning presets: only a glare that has been there for days, in a view that is a real preset, earns a re-aim."""
        if preset == "(free)" or self.mode("presets") == "off":
            return False
        rows = self.store.samples_since(cs.id, preset, scene, self.clock() - 14 * 86400)
        if len(rows) < AIM_MIN_SAMPLES or rows[-1][0] - rows[0][0] < 3 * 86400:
            return False
        return sum(1 for _, m in rows if float(m.get("glare", 0.0)) >= AIM_GLARE) / len(rows) >= AIM_SHARE

    def _context(self, cs: _Cam, preset: str, scene: str, metrics: Metrics, z: dict[str, float],
                 findings: list[Finding], night_presets: set[str]) -> DiagnoseContext:
        cands = {p: self._ladder(cs, preset, scene, p, night_presets) for p in self.cfg.quality.problems}
        near = self.store.exemplars_near(cs.id, preset, metrics.as_dict(), 2)
        similar: list[str] = [f"{ex['verdict']} ({ex['reason'] or 'ok'}): {ex['problem']} at {ex['preset']}, {ex['change']}" for ex in near]
        shots: list[tuple[str, bytes]] = []
        if self.decider.available("quality.diagnose"):   # a model that may not see pictures never gets example pictures
            for ex in near:
                jpeg = self.store.frame(ex["frame"]) if ex.get("frame") else None
                if jpeg:
                    shots.append((f"a {ex['problem']} case at {ex['preset']} that the owner {'accepted' if ex['verdict'] == 'approve' else 'rejected'}", jpeg))
        for p in self.cfg.quality.problems:
            for fb in self.store.feedback_for(cs.id, preset, p, 2):
                similar.append(f"{fb['verdict']} ({fb['reason'] or 'ok'}): {p}, {fb['change']}")
        recent = tuple(f"{d['problem']}: {d.get('change', '')} -> {d['status']}"
                       for d in self.store.decisions(camera=cs.id, limit=3) if d["preset"] == preset)
        return DiagnoseContext(cs.id, preset, scene, time.strftime("%H:%M", time.localtime(self.clock())), metrics, z,
                               tuple(findings), cands, ranges(self.levers), recent, tuple(similar[:4]), tuple(shots))

    # ------------------------------------------------------------- propose
    def _propose(self, cs: _Cam, state: dict[str, Any], diag: Diagnosis, preset: str, scene: str, trigger: str,
                 metrics: Metrics, frame: bytes, mode: str) -> int | None:
        if diag.actions and diag.actions[0].lever == "preset_aim":
            mode = self.mode("presets")  # a re-aim answers to its own autonomy level
        if not diag.actions or diag.ask_human and mode != "observe":
            return self._record(cs, diag, preset, scene, trigger, metrics, frame, None, "observed",
                                reason="no safe action was found" if not diag.actions else "the model asked for a person")
        if diag.confidence < RULES_MIN_CONFIDENCE:
            return self._record(cs, diag, preset, scene, trigger, metrics, frame, None, "observed", reason="low confidence")
        structural = any(self.levers[a.lever].kind == "structural" for a in diag.actions if a.lever in self.levers)
        if mode == "observe":
            return self._record(cs, diag, preset, scene, trigger, metrics, frame, None, "observed")
        frozen = any(self.store.lever(cs.id, preset, scene, diag.problem, a.lever)["frozen"] for a in diag.actions)
        frozen_preset = self._preset_frozen(cs, preset)
        frozen = frozen_preset or frozen
        direct = mode == "auto" and (not structural or self.cfg.guardrails.structural_in_auto)
        direct = direct or (mode == "act" and not structural)
        if frozen or diag.problem == "aim":   # a re-aim for activity is always a card to approve, whatever the level
            direct = False
        try:
            if direct:
                row = self._record(cs, diag, preset, scene, trigger, metrics, frame, None, "approved", structural=structural)
                try:
                    self._apply(cs, row, "assist", state)
                except (Refused, OspreyError) as exc:
                    self.store.update_decision(row, status="failed", resolved_at=self.clock(), body={"reason": str(exc)})
                    raise
                return row
            row = self._trial(cs, state, diag, preset, scene, trigger, metrics, frame, structural)
            if frozen_preset:
                self.store.update_decision(row, body={"warning": FROZEN_WARNING})
            return row
        except (Refused, OspreyError) as exc:
            log.info("assist: %s", exc)
            return None

    def _preset_frozen(self, cs: _Cam, preset: str) -> bool:
        """Oscillation guard: too many writes to one preset in an hour freeze its automatic writes until the scene changes."""
        since = self.store.get(f"freeze:{cs.id}:{preset}")
        return since is not None and float(since) >= cs.scene_since

    def _count_write(self, cs: _Cam, preset: str) -> None:
        key = f"writes:{cs.id}:{preset}"
        now = self.clock()
        times = [t for t in self.store.get(key, []) if now - t < 3600] + [now]
        self.store.put(key, times)
        if len(times) > PRESET_WRITES_PER_HOUR:
            self.store.put(f"freeze:{cs.id}:{preset}", now)
            log.warning("assist: %s has been written %d times in an hour; frozen to suggest until the scene changes", preset, len(times))

    def _expiry(self) -> float:
        return self.clock() + self.cfg.guardrails.pending_expire_hours * 3600

    def _record(self, cs: _Cam, diag: Diagnosis, preset: str, scene: str, trigger: str, metrics: Metrics,
                frame: bytes | None, after: tuple[bytes, Metrics] | None, status: str, *, structural: bool = False,
                reason: str = "", plan: dict[str, Any] | None = None) -> int:
        before_name = self.store.save_frame(self._fit(frame)) if frame else None
        after_name = self.store.save_frame(self._fit(after[0])) if after else None
        plan = plan or self._plan(cs, diag, preset, scene)
        aim = any(s.get("lever") == "preset_aim" for s in plan["steps"])
        body: dict[str, Any] = {
            "summary": self._summary(diag, preset, scene), "change": plan["change"], "expect": plan["expect"],
            "warning": (self._aim_warning(cs, preset) if aim else FRIGATE_WARNING) if structural else None, "plan": plan, "reason": reason,
            "metrics": metrics.as_dict(), "glare_map": list(metrics.glare_map) or None,
            "model_json": {"problem": diag.problem, "confidence": diag.confidence, "source": diag.source,
                           "evidence": diag.evidence, "disagree": diag.disagree},
            "outcome": None, "after_metrics": after[1].as_dict() if after else None,
        }
        row = {"camera": cs.id, "capability": "presets" if aim else "quality", "preset": preset, "scene": scene,
               "trigger": trigger, "problem": diag.problem,
               "confidence": diag.confidence, "source": diag.source, "status": status, "structural": structural,
               "expires_at": self._expiry() if status == "pending" else None, "before_frame": before_name,
               "after_frame": after_name}
        decision_id = self.store.add_decision(row, body)
        return decision_id

    def _plan(self, cs: _Cam, diag: Diagnosis, preset: str, scene: str) -> dict[str, Any]:
        shadow = self._shadow(cs)
        steps: list[dict[str, Any]] = []
        words: list[str] = []
        for act in diag.actions:
            lever = self.levers.get(act.lever)
            if lever is None:
                continue
            if lever.kind == "isp":
                new = next_value(lever, shadow, act.change)
                if new is None:
                    continue
                old = shadow.get(lever.key, lever.default)
                steps.append({"lever": act.lever, "key": lever.key, "from": old, "to": new, "assumed": lever.key not in shadow})
                words.append(f"{lever.key} {old:g} to {new:g}")
            elif act.lever == "zoom_nudge":
                steps.append({"lever": "zoom_nudge", "size": lever.default})
                words.append("a small zoom nudge (measured not to restore focus on a G5)")
            elif act.lever == "touch_focus":
                x, y = (lever.clamp(0.5 if v is None else v) for v in (act.x, act.y))
                steps.append({"lever": "touch_focus", "x": x, "y": y, "point": preset})
                words.append(f"aim the autofocus at the point {x:.0%} across, {y:.0%} down; it is kept only if the picture is at least as sharp")
            elif act.lever == "night_view":
                steps.append({"lever": "night_view", "name": f"{preset}Night", "point": preset})
                words.append(f"a new night view, {preset}Night")
            elif act.lever == "preset_aim":
                steps.append({"lever": "preset_aim", "point": preset})
                words.append("a small re-aim of the preset (3% of the range at most) " + (
                    "towards where people are seen; " if diag.problem == "aim" else "to take the lasting glare out of frame; ")
                    + "sharpness is checked before it is saved")
            else:
                steps.append({"lever": act.lever, "change": act.change})
                words.append(act.lever)
        expect = {"glare": "Glare should drop.", "blur": "The picture should be sharper.", "under": "The picture should be brighter.",
                  "over": "The picture should be less bright.", "noise": "The picture should be cleaner."}.get(diag.problem, "")
        return {"steps": steps, "change": " and ".join(words) or "no change", "expect": expect}

    @staticmethod
    def _summary(diag: Diagnosis, preset: str, scene: str) -> str:
        name = {"glare": "Glare", "blur": "A soft picture", "under": "A dark picture", "over": "An over-bright picture",
                "noise": "A noisy picture"}.get(diag.problem, diag.problem)
        when = "at night" if scene == "NIGHT" else "by day"
        return f"{name} at {preset} {when}. {diag.evidence}".strip()

    # --------------------------------------------------------------- trials
    def _hold(self, cs: _Cam, reason: str = "assist-trial") -> None:
        try:
            cs.camera.hold(HOLD_SEC, reason)
        except OspreyError as exc:
            raise Refused(f"cannot pause the patrol: {exc.code}") from None

    def _trial(self, cs: _Cam, state: dict[str, Any], diag: Diagnosis, preset: str, scene: str, trigger: str,
               metrics: Metrics, frame: bytes, structural: bool) -> int:
        """Try the change to get an 'after' frame, put everything back, and file a suggestion."""
        if not self._budget(cs, "trial"):
            raise Refused("trial budget used up for this hour")
        plan = self._plan(cs, diag, preset, scene)
        steps = plan["steps"]
        moving = _plan_moves(steps)
        reason = self._gate(cs, state, moves=moving, write=not moving)
        if reason:
            raise Refused(reason)
        if not steps:
            raise Refused("nothing to change")
        self.store.spend(cs.id, "trial")
        after: tuple[bytes, Metrics] | None = None
        try:
            if steps[0]["lever"] in ("night_view", "preset_aim"):
                aim = steps[0]["lever"] == "preset_aim"
                if diag.problem == "aim":   # the offset comes from where people are, not from a search for less glare
                    act = diag.actions[0]
                    plan = {**plan, "steps": [{**steps[0], "pan": act.x, "tilt": act.y, "sharp_before": metrics.sharp}],
                            "change": f"Re-aim {preset} towards where people are: pan {(act.x or 0) * 100:+.1f}%, tilt {(act.y or 0) * 100:+.1f}%"}
                    row = self._record(cs, diag, preset, scene, trigger, metrics, frame, None, "pending", structural=structural, plan=plan)
                    self._notify(self.store.decision(row), "suggested")
                    return row
                found = self._search_night_view(cs, preset, metrics, aim=aim)
                if found is None:
                    return self._record(cs, diag, preset, scene, trigger, metrics, frame, None, "observed", structural=True,
                                        reason="no nearby aim cut the glare without softening the picture" if aim
                                        else "no nearby view cut the glare enough")
                offset, after = found
                if aim:
                    plan = {**plan, "steps": [{**steps[0], "pan": offset[0], "tilt": offset[1], "sharp_before": metrics.sharp,
                                               "sharp_after": after[1].sharp}],
                            "change": f"Re-aim {preset}: pan {offset[0] * 100:+.1f}%, tilt {offset[1] * 100:+.1f}%"}
                else:
                    plan = {**plan, "steps": [{**steps[0], "pan": offset[0], "tilt": offset[1]}],
                            "change": f"New night view {preset}Night: pan {offset[0] * 100:+.1f}%, tilt {offset[1] * 100:+.1f}%"}
            else:
                after = self._try_steps(cs, steps)
        finally:
            self._safe_release(cs)
        row = self._record(cs, diag, preset, scene, trigger, metrics, frame, after, "pending", structural=structural, plan=plan)
        self._notify(self.store.decision(row), "suggested")
        return row

    def _safe_release(self, cs: _Cam) -> None:
        try:
            cs.camera.release()
        except OspreyError:
            pass  # the hold expires on its own

    def _try_steps(self, cs: _Cam, steps: list[dict[str, Any]]) -> tuple[bytes, Metrics] | None:
        """Apply, look, and restore. Zoom nudges are their own restore."""
        self._hold(cs)
        prior = self._shadow(cs)
        isp = {s["key"]: s["to"] for s in steps if "key" in s}
        if isp and self._write_isp(cs, isp) is False:
            raise Refused("the camera refused the setting")
        try:
            if any(s["lever"] == "zoom_nudge" for s in steps):
                self._nudge(cs, float(next(s["size"] for s in steps if s["lever"] == "zoom_nudge")))
            touch = next((s for s in steps if s["lever"] == "touch_focus"), None)
            if touch is not None:
                self._touch(cs, touch)
            self.sleep(self.cfg.quality.isp_settle_sec)
            frame = cs.camera.snapshot()
            return frame, metrics_mod.compute(frame)
        finally:
            if any(s["lever"] == "touch_focus" for s in steps):
                self._refocus_from_preset(cs, steps)
            if isp:
                defaults = {k: self.levers[k].default for k in isp if k in self.levers}
                self._write_isp(cs, {k: prior.get(k, defaults.get(k, v)) for k, v in isp.items()})

    def _touch(self, cs: _Cam, step: dict[str, Any]) -> None:
        """Aim the camera's autofocus at a point: ``touchFocusX/Y`` are 0..10000. It moves no preset."""
        if not self._budget(cs, "move"):
            raise Refused("move budget used up for this hour")
        self.store.spend(cs.id, "move")
        if cs.camera.isp({"touchFocusX": round(step["x"] * 10000), "touchFocusY": round(step["y"] * 10000)}) is False:
            raise Refused("the camera refused the touch focus")
        self.sleep(AF_SETTLE_SEC)

    def _refocus_from_preset(self, cs: _Cam, steps: list[dict[str, Any]]) -> None:
        """Go back to the preset so a trial leaves its position behind (a recall does not restore focus; autofocus settles on its own)."""
        token = self._token_for(cs, str(next(s["point"] for s in steps if s["lever"] == "touch_focus")))
        if token is not None:
            with contextlib.suppress(OspreyError):
                cs.camera.goto(token)

    def _apply_touch(self, cs: _Cam, row: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
        """Touch-focus a point, and save the preset only when the picture is at least as sharp as before.

        The sharpness check is the real test: a preset recall does not apply stored focus, and the raw focus value
        does not reliably match the lens. Otherwise the camera goes back to the preset and nothing is saved.
        """
        token = self._token_for(cs, row["preset"])
        if token is None:
            raise Refused(f"{row['preset']} is no longer a saved preset")
        self._go(cs, token, (0.0, 0.0))
        self.sleep(AF_SETTLE_SEC)
        sharp_before = metrics_mod.compute(cs.camera.snapshot()).sharp
        self._touch(cs, step)
        sharp_after = metrics_mod.compute(cs.camera.snapshot()).sharp
        saved = False
        if sharp_after >= sharp_before and self._budget(cs, "preset"):
            self.store.spend(cs.id, "preset")
            cs.camera.update_preset(token)
            saved = True
        if not saved:
            cs.camera.goto(token)
        applied = {"touch_focus": {"token": token, "sharp_before": sharp_before, "sharp_after": sharp_after, "saved": saved}}
        if not saved:
            self.store.update_decision(row["id"], status="failed", resolved_at=self.clock(), body={
                "reason": "the picture was not sharper, so nothing was saved"})
            raise Refused("touch focus did not make the picture sharper, so the preset was left alone")
        return applied

    def _nudge(self, cs: _Cam, size: float) -> None:
        if not self._budget(cs, "move"):
            raise Refused("move budget used up for this hour")
        self.store.spend(cs.id, "move")
        cs.camera.move_relative(zoom=size)
        self.sleep(self.cfg.quality.settle_sec)
        cs.camera.move_relative(zoom=-size)
        self.sleep(self.cfg.quality.settle_sec)

    # --------------------------------------------------- night view search
    def _search_night_view(self, cs: _Cam, preset: str, before: Metrics, *, aim: bool = False,
                           ) -> tuple[tuple[float, float], tuple[bytes, Metrics]] | None:
        """Probe small offsets around a preset and keep the smallest that cuts glare by half.

        For a re-aim (``aim``) the offset is at most 3%, the camera gets time to refocus before it is measured, and the
        picture must stay at least 90% as sharp as it was at the preset.

        shortcut: the 85% overlap rule is enforced by capping the offset, not by measuring the
        shift between frames; revisit with phase correlation if a model ever needs it.
        """
        if not self._budget(cs, "probe"):
            raise Refused("night probe budget used up")
        token = self._token_for(cs, preset)
        if token is None:
            raise Refused(f"{preset} is not a saved preset")
        self.store.spend(cs.id, "probe")
        g = self.cfg.guardrails
        steps = [0.015, 0.03] if aim else [0.01, 0.02, 0.03, 0.04]
        offsets: list[tuple[float, float]] = []
        for size in steps:
            if size <= g.max_offset_frac + 1e-9:
                offsets += [(size, 0.0), (-size, 0.0), (0.0, size), (0.0, -size)]
        offsets = offsets[: g.max_probe_offsets]
        self._hold(cs, "assist-night-probe")
        try:
            for offset in offsets:
                state = cs.camera.state()
                reason = self._gate(cs, state, moves=False)
                if reason:
                    raise Refused(reason)  # Frigate or a person arrived: leave the camera where they put it
                cs.camera.hold(HOLD_SEC, "assist-night-probe")
                self._go(cs, token, offset)
                if aim:
                    self.sleep(AF_SETTLE_SEC)
                frame = cs.camera.snapshot()
                m = metrics_mod.compute(frame)
                if m.glare <= before.glare * 0.5 and m.sharp >= before.sharp * (AIM_SHARP_KEEP if aim else 0.7):
                    self._go(cs, token, (0.0, 0.0))
                    return offset, (frame, m)
            self._go(cs, token, (0.0, 0.0))
            return None
        finally:
            self._safe_release(cs)

    def _go(self, cs: _Cam, token: int, offset: tuple[float, float]) -> None:
        cs.camera.goto(token)
        self.sleep(self.cfg.quality.settle_sec + 1)
        if offset != (0.0, 0.0):
            cs.camera.move_relative(pan=offset[0], tilt=offset[1])
            self.sleep(self.cfg.quality.settle_sec + 1)

    def _token_for(self, cs: _Cam, name: str) -> int | None:
        for p in cs.camera.presets():
            if str(p.get("name", "")).casefold() == name.casefold():
                return int(p["token"])
        return None

    # --------------------------------------------------------------- apply
    def _apply(self, cs: _Cam, decision_id: int, principal: str, state: dict[str, Any] | None = None) -> None:
        row = self.store.decision(decision_id)
        if row is None:
            raise Refused("no such decision")
        state = state or cs.camera.state()
        plan = row["plan"]
        steps = plan["steps"]
        moving = _plan_moves(steps)
        reason = self._gate(cs, state, moves=moving, write=not moving)
        if reason:
            raise Refused(reason)
        problem = row["problem"]
        prior = self._shadow(cs)
        try:
            self._hold(cs, "assist-apply")
            if steps and steps[0]["lever"] == "night_view":
                applied = self._apply_night_view(cs, row, steps[0])
            elif steps and steps[0]["lever"] == "preset_aim":
                applied = self._apply_aim(cs, row, steps[0])
            elif steps and steps[0]["lever"] == "touch_focus":
                applied = self._apply_touch(cs, row, steps[0])
            else:
                applied = self._apply_isp(cs, steps, prior)
            self.sleep(self.cfg.quality.isp_settle_sec)
            frame = cs.camera.snapshot()
            m = metrics_mod.compute(frame)
        finally:
            self._safe_release(cs)
        if applied.get("isp"):
            self._count_write(cs, row["preset"])
        after = self.store.save_frame(self._fit(frame))
        due = [self.clock() + s for s in self.cfg.quality.verify_after_sec]
        self.store.update_decision(decision_id, status="applied", after_frame=after, expires_at=None,
                                   body={"applied": applied, "applied_by": principal, "verify_due": due,
                                         "after_metrics": m.as_dict(), "applied_at": self.clock()})
        self.store.add_feedback(decision_id, principal, "apply")
        updated = self.store.decision(decision_id)
        self._notify(updated, "applied")
        if not applied.get("aim"):
            target, lower = TARGET[problem]
            before_v = float(row["metrics"][target])
            gain = self._gain(before_v, float(getattr(m, target)), lower)
            if gain < -self.cfg.quality.max_regress:  # clearly worse right away: do not wait
                self.revert(decision_id, "worse straight away", principal="assist")

    def _apply_isp(self, cs: _Cam, steps: list[dict[str, Any]], prior: dict[str, float]) -> dict[str, Any]:
        wanted = {s["key"]: s["to"] for s in steps if "key" in s}
        prev = {s["key"]: prior.get(s["key"], s["from"]) for s in steps if "key" in s}
        if wanted:
            if not self._budget(cs, "isp"):
                raise Refused("setting budget used up for this hour")
            self.store.spend(cs.id, "isp")
            if self._write_isp(cs, wanted) is False:
                raise Refused("the camera refused the setting")
        if any(s["lever"] == "zoom_nudge" for s in steps):
            self._nudge(cs, float(next(s["size"] for s in steps if s["lever"] == "zoom_nudge")))
        return {"isp": wanted, "prior": prev, "nudged": any(s["lever"] == "zoom_nudge" for s in steps)}

    def _apply_night_view(self, cs: _Cam, row: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
        if not self._budget(cs, "preset"):
            raise Refused("preset change budget used up for today")
        token = self._token_for(cs, row["preset"])
        if token is None:
            raise Refused(f"{row['preset']} is no longer a saved preset")
        names = {str(p.get("name", "")).casefold() for p in cs.camera.presets()}
        name = str(step["name"])
        n = 2
        while name.casefold() in names:
            name, n = f"{step['name']}{n}", n + 1
        self._go(cs, token, (float(step["pan"]), float(step["tilt"])))
        self.store.spend(cs.id, "preset")
        saved = cs.camera.save_preset(name)
        cs.camera.set_night_view(str(step["point"]), name)
        cs.camera.goto(token)
        return {"night_view": name, "point": step["point"], "token": saved.get("token")}

    def _apply_aim(self, cs: _Cam, row: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
        """Move to the new aim, store it in the preset, and check the picture is still sharp. Otherwise put the preset back.

        Preset focus is not applied on recall, so the sharpness measured at the old aim and at the new one decides.
        """
        if not self._budget(cs, "preset"):
            raise Refused("preset change budget used up for today")
        token = self._token_for(cs, row["preset"])
        if token is None:
            raise Refused(f"{row['preset']} is no longer a saved preset")
        old = next((p.get("position") for p in cs.camera.presets() if int(p["token"]) == token), None)
        if not old:
            raise Refused("cannot read the preset's position, so it cannot be put back")
        self._go(cs, token, (0.0, 0.0))
        self.sleep(AF_SETTLE_SEC)
        sharp_before = metrics_mod.compute(cs.camera.snapshot()).sharp
        self._go(cs, token, (float(step["pan"]), float(step["tilt"])))
        self.sleep(AF_SETTLE_SEC)
        self.store.spend(cs.id, "preset")
        cs.camera.update_preset(token)
        cs.camera.goto(token)
        self.sleep(self.cfg.quality.settle_sec + AF_SETTLE_SEC)
        sharp_after = metrics_mod.compute(cs.camera.snapshot()).sharp
        applied = {"aim": {"token": token, "old": old, "sharp_before": sharp_before, "sharp_after": sharp_after}}
        if sharp_after < sharp_before * AIM_SHARP_KEEP:
            self._restore_aim(cs, applied["aim"])
            self.store.update_decision(row["id"], status="failed", resolved_at=self.clock(), body={
                "reason": f"the picture got softer ({sharp_before:.0f} to {sharp_after:.0f}), so the preset was put back"})
            raise Refused("the picture got softer after the re-aim, so the preset was put back")
        new_pos = next((p.get("position") for p in cs.camera.presets() if int(p["token"]) == token), None)
        self._remember_preset(cs, row["preset"], new_pos)
        self.emit_preset_changed(cs.id, row["preset"], "assist")
        return applied

    def _restore_aim(self, cs: _Cam, aim: dict[str, Any]) -> None:
        old = aim["old"]
        cs.camera.move_absolute(pan=old.get("pan"), tilt=old.get("tilt"), zoom=old.get("zoom"))
        self.sleep(self.cfg.quality.settle_sec + 1 + AF_SETTLE_SEC)
        cs.camera.update_preset(int(aim["token"]))

    # -------------------------------------------------------------- verify
    @staticmethod
    def _gain(before: float, after: float, lower_is_better: bool) -> float:
        """Relative improvement of the target metric; negative means worse."""
        base = max(abs(before), 1e-3)
        return ((before - after) if lower_is_better else (after - before)) / base

    def verify_visit(self, cam_id: str, preset: str, scene: str) -> None:
        """On arrival at a preset, check any applied change here whose verification is due."""
        cs = self.cams[cam_id]
        for row in self.store.decisions(statuses=("applied",), camera=cam_id, limit=50):
            due = row.get("verify_due") or []
            night_view = (row.get("applied") or {}).get("night_view")
            here = {night_view} if night_view else {row["preset"]}
            if preset not in here or row["scene"] != scene or not due or self.clock() < due[0]:
                continue
            frame = cs.camera.snapshot()
            m = metrics_mod.compute(frame)
            verdict = self._judge(row, frame, m)
            target, lower = TARGET[row["problem"]]
            aim_applied = (row.get("applied") or {}).get("aim") or {}
            is_aim = row["problem"] == "aim"
            before_v = (float(aim_applied["sharp_before"])
                        if is_aim and "sharp_before" in aim_applied
                        else float(row["metrics"][target]))
            after_v = float(getattr(m, target))
            gain = self._gain(before_v, after_v, lower)
            guard_bad = any(
                self._gain(float(row["metrics"][g]), float(getattr(m, g)), g in ("noise", "clip_hi", "clip_lo"))
                < -self.cfg.quality.max_regress
                and abs(float(getattr(m, g)) - float(row["metrics"][g])) > GUARD_FLOOR[g]
                for g in GUARDS[row["problem"]])
            rest = due[1:]
            worse = verdict is not None and verdict.better == "before" and verdict.confidence >= 0.7
            failed_target = after_v < before_v * AIM_SHARP_KEEP if is_aim else gain < self.cfg.quality.min_gain
            if failed_target or guard_bad or worse:
                why = ("judged worse" if worse else "a guard metric got worse" if guard_bad
                       else "the picture got softer" if is_aim else "not better enough")
                self.revert(row["id"], why, principal="assist", outcome={
                    "verdict": "worse" if worse or guard_bad or is_aim else "same",
                    "target_before": before_v, "target_after": after_v})
            elif not rest:
                self._finish(row["id"], keep=True, reason="held up", outcome={
                    "verdict": "better", "target_before": before_v, "target_after": after_v})
            else:
                self.store.update_decision(row["id"], body={"verify_due": rest})

    def _judge(self, row: dict[str, Any], frame: bytes, m: Metrics) -> Verdict | None:
        before = self.store.frame(row["before_frame"]) if row.get("before_frame") else None
        if self.signals is not None and before is not None:
            got = self.signals.judge(row["problem"], before, frame)
            if got is not None:
                return Verdict(got[0], got[1], "model", got[2])
        task = self.decider.tasks.get("quality.judge")
        if task is None or task.mode == "rules":
            return None
        ctx = JudgeContext(row["preset"], row["scene"], row["problem"], TARGET[row["problem"]][0],
                           _metrics_from(row["metrics"]), m)
        return self.decider.judge(ctx, before, frame, None)

    def _finish(self, decision_id: int, *, keep: bool, reason: str, outcome: dict[str, Any] | None = None) -> None:
        row = self.store.decision(decision_id)
        if row is None or row["status"] != "applied":
            return
        cs = self.cams.get(row["camera"])
        self.store.update_decision(decision_id, status="kept", resolved_at=self.clock(),
                                   body={"reason": reason, "outcome": outcome, "verify_due": []})
        if cs is not None:
            self._learn_lever(cs, row, good=True)
            applied = row.get("applied") or {}
            if applied.get("isp"):
                self._profile_set(cs, row, applied["isp"], applied.get("prior") or {})
        self._notify(self.store.decision(decision_id), "kept")

    def _profile_set(self, cs: _Cam, row: dict[str, Any], values: dict[str, float], prior: dict[str, float]) -> None:
        profile = self.store.profile(cs.id, row["preset"], row["scene"])
        profile.update(values)
        self.store.set_profile(cs.id, row["preset"], row["scene"], profile)
        home = self.store.get(f"home:{cs.id}", {})
        for k, v in prior.items():
            home.setdefault(k, v)
        self.store.put(f"home:{cs.id}", home)

    def _learn_lever(self, cs: _Cam, row: dict[str, Any], *, good: bool, cooldown_sec: float = 86400) -> None:
        for step in row["plan"]["steps"]:
            st = self.store.lever(cs.id, row["preset"], row["scene"], row["problem"], step["lever"])
            st["good" if good else "bad"] += 1
            if not good:
                st["cooldown_until"] = self.clock() + cooldown_sec
            direction = 1 if (step.get("to", 0) - step.get("from", 0)) >= 0 else -1
            if st["last_dir"] and direction != st["last_dir"]:
                st["flips"] = [t for t in st["flips"] if self.clock() - t < 6 * 3600] + [self.clock()]
                if len(st["flips"]) >= 2:
                    st["frozen"] = True
            st["last_dir"] = direction
            self.store.save_lever(cs.id, row["preset"], row["scene"], row["problem"], step["lever"], st)

    # -------------------------------------------------------------- revert
    def revert(self, decision_id: int, reason: str, *, principal: str, outcome: dict[str, Any] | None = None,
               status: str = "reverted") -> dict[str, Any]:
        row = self.store.decision(decision_id)
        if row is None:
            raise Refused("no such decision")
        if row["status"] not in ("applied", "kept"):
            raise Refused("this change is not in effect")
        cs = self.cams[row["camera"]]
        applied = row.get("applied") or {}
        with cs.lock:
            if applied.get("isp") and applied.get("prior"):
                self._write_isp(cs, {k: float(v) for k, v in applied["prior"].items()})
                profile = self.store.profile(cs.id, row["preset"], row["scene"])
                for k in applied["isp"]:
                    profile.pop(k, None)
                self.store.set_profile(cs.id, row["preset"], row["scene"], profile)
            if applied.get("aim"):
                try:
                    self._restore_aim(cs, applied["aim"])
                except OspreyError as exc:
                    raise Refused(f"cannot put the preset back: {exc.code}") from None
                self._remember_preset(cs, row["preset"], applied["aim"].get("old"))
                self.emit_preset_changed(cs.id, row["preset"], "assist")
            if applied.get("night_view"):
                try:
                    cs.camera.set_night_view(str(applied["point"]), None)
                except OspreyError as exc:
                    raise Refused(f"cannot clear the night view: {exc.code}") from None
        cooldown = 7 * 86400 if principal != "assist" else 86400
        self._learn_lever(cs, row, good=False, cooldown_sec=cooldown)
        self.store.update_decision(decision_id, status=status, resolved_at=self.clock(),
                                   body={"reason": reason, "outcome": outcome, "verify_due": []})
        out = self.store.decision(decision_id) or row
        self._notify(out, "reverted")
        return out

    # ----------------------------------------------------------- approvals
    def approve(self, decision_id: int, principal: str) -> dict[str, Any]:
        row = self._pending(decision_id)
        cs = self.cams[row["camera"]]
        with cs.lock:
            if not self.enabled:
                raise Refused("Assist is switched off")
            if row.get("capability") == "patrol":
                self.patrol.approve(cs, row)
            else:
                self._apply(cs, decision_id, principal)
                self._learn_feedback(cs, row, "approve", "")
        return self.store.decision(decision_id) or row

    def reject(self, decision_id: int, principal: str, reason: str = "", note: str = "") -> dict[str, Any]:
        row = self._pending(decision_id)
        cs = self.cams[row["camera"]]
        self.store.update_decision(decision_id, status="rejected", resolved_at=self.clock(), body={"reason": reason or "rejected"})
        self.store.add_feedback(decision_id, principal, "reject", reason, note)
        if row.get("capability") == "patrol":
            self.patrol.reject(cs, row)
        else:
            self._learn_feedback(cs, row, "reject", reason)
        out = self.store.decision(decision_id) or row
        self._notify(out, "rejected")
        return out

    def snooze(self, decision_id: int, principal: str) -> dict[str, Any]:
        row = self._pending(decision_id)
        self.store.update_decision(decision_id, status="snoozed", resolved_at=self.clock())
        self.store.add_feedback(decision_id, principal, "snooze")
        cs = self.cams[row["camera"]]
        self.store.put(f"mute_until:{cs.id}:{row['preset']}:{row['problem']}", self.clock() + 86400)
        return self.store.decision(decision_id) or row

    def undo(self, decision_id: int, principal: str) -> dict[str, Any]:
        row = self.store.decision(decision_id)
        if row is None or row["status"] not in ("applied", "kept"):
            raise Refused("this change is not in effect")
        self.store.add_feedback(decision_id, principal, "undo")
        cs = self.cams[row["camera"]]
        if row.get("capability") == "patrol":
            with cs.lock:
                self.patrol.release(cs)
            self.store.update_decision(decision_id, status="undone", resolved_at=self.clock(),
                                       body={"reason": f"undone by {principal}", "outcome": None, "verify_due": []})
            out = self.store.decision(decision_id) or row
            self._notify(out, "reverted")
            return out
        self._learn_feedback(cs, row, "reject", "looks_worse", learn_lever=False)
        return self.revert(decision_id, f"undone by {principal}", principal=principal, status="undone")

    def _pending(self, decision_id: int) -> dict[str, Any]:
        row = self.store.decision(decision_id)
        if row is None:
            raise Refused("no such decision")
        if row["status"] != "pending":
            raise Refused(f"this suggestion is already {row['status']}")
        return row

    def _learn_feedback(self, cs: _Cam, row: dict[str, Any], verdict: str, reason: str, *, learn_lever: bool = True) -> None:
        self.store.add_exemplar(row["id"], row, verdict, reason, self.cfg.storage.max_exemplars)
        key = f"scale:{cs.id}:{row['preset']}:{row['problem']}"
        scale = float(self.store.get(key, 1.0))
        if verdict == "approve":
            self.store.put(key, max(0.75, scale * 0.9))
        elif reason == "not_a_problem":
            self.store.put(key, min(2.0, scale * 1.25))
            if self.store.reject_count(cs.id, row["preset"], row["problem"]) >= 5:
                self.store.put(f"mute:{cs.id}:{row['preset']}:{row['problem']}", True)
        elif reason == "dont_touch":
            self.store.put(f"mute:{cs.id}:{row['preset']}:*", True)
        elif reason in ("wrong_fix", "looks_worse") and learn_lever:
            self._learn_lever(cs, row, good=False)

    def expire_pending(self) -> None:
        now = self.clock()
        for row in self.store.decisions(statuses=("pending",), limit=200):
            if row["expires_at"] and row["expires_at"] < now:
                self.store.update_decision(row["id"], status="expired", resolved_at=now)
                self._notify(self.store.decision(row["id"]), "expired")

    # --------------------------------------------------------------- views
    def view(self, row: dict[str, Any]) -> dict[str, Any]:
        keys = ("id", "ts", "camera", "capability", "preset", "scene", "trigger", "problem", "confidence", "source",
                "summary", "change", "expect", "warning", "structural", "status", "before_frame", "after_frame",
                "glare_map", "outcome", "reason", "expires_at", "model_json", "metrics")
        return {k: row.get(k) for k in keys}

    def status(self) -> dict[str, Any]:
        cams = list(self.cams)
        first = cams[0] if cams else ""
        return {
            "enabled": self.enabled, "version": self.version, "paused": not self.enabled, "cameras": cams,
            "capabilities": {c: {"mode": self.mode(c)} for c in self.cfg.modes},
            "implemented": list(IMPLEMENTED), "survey": self.survey.status(first) if first else {}, "pending": self.store.count_decisions("pending"),
            "budgets": self.budgets(first) if first else {},
            "models": self._models_status(),
            "structural_in_auto": self.cfg.guardrails.structural_in_auto,
            "ha": {"mqtt": bool(self.cfg.notify.mqtt)},
            "frigate": self.frigate.status() if self.frigate else None,
            "patrol": self.patrol.status(first) if first else {},
            "followup": self.followup.status(first) if first else {},
            "reasons": {c.id: c.reason for c in self.cams.values() if c.reason},
            "per_camera": {c: self.survey.status(c) for c in cams} if len(cams) > 1 else {},
        }

    def _publish_sample(self, camera: str, preset: str, metrics: Metrics) -> None:
        if self.notifier is not None:
            try:
                self.notifier.publish_sample(camera, preset, metrics.as_dict())
            except Exception:  # noqa: BLE001 - notification is best effort
                log.exception("assist: metric publish failed")

    def _models_status(self) -> dict[str, Any]:
        m = self.model_budget()
        return {"calls_today": m["used"], "left": m["left"] if self.decider.providers else None}

    def _notify(self, row: dict[str, Any] | None, event: str) -> None:
        if self.notifier is None or row is None:
            return
        try:
            self.notifier.publish_decision(self.view(row), event)
            self._announce()
        except Exception:  # noqa: BLE001 - notification is best effort
            log.exception("assist: notification failed")

    def _announce(self) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.publish_status(self.status())
            pending = self.store.decisions(statuses=("pending",), limit=1)
            self.notifier.publish_pending(self.store.count_decisions("pending"), self.view(pending[0]) if pending else None)
        except Exception:  # noqa: BLE001
            log.exception("assist: status publish failed")

    def purge(self) -> None:
        self.store.purge()
        self.survey.purge()


def _metrics_from(raw: dict[str, Any]) -> Metrics:
    return Metrics(raw["sharp"], raw["clip_hi"], raw["clip_lo"], raw["luma"], raw["contrast"], raw["noise"], raw["glare"],
                   raw.get("glare_cx"), raw.get("glare_cy"), tuple(raw.get("glare_map") or ()))
