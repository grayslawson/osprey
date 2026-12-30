"""Device model — the seam between the ONVIF front end and the camera controller.

Nothing here knows about SOAP or about wire message names. Both sides depend on
this and not on each other.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Final

log = logging.getLogger("osprey.motion")

PAN: Final = "pan"
TILT: Final = "tilt"
ZOOM: Final = "zoom"
FOCUS: Final = "focus"

AXES: Final[tuple[str, str, str, str]] = (PAN, TILT, ZOOM, FOCUS)
# Upper bound on one reservation. The G5 normally reports a terminal frame in
# well under ten seconds even for a full-travel pan; when it does not, the
# controller re-queries position rather than latching MOVING for a minute.
MOTION_EVENT_TIMEOUT_SEC: Final = 15.0
# How long an unflagged activity word at the requested pose may keep MoveStatus
# MOVING. Shorter than Frigate's 10 s autotracking wait, long enough to cover a
# genuine final settle of the motors.
AT_TARGET_ACTIVITY_GRACE_SEC: Final = 2.0
# The G5 reports the target pose after the motor controller rounds its stop
# point. Physical captures show pan can differ by four raw encoder steps and
# tilt by one while the camera is visibly settled at the requested view.
VIEW_SETTLE_TOLERANCE_STEPS: Final = 4


class Codec(Enum):
    H264 = "h264"
    H265 = "h265"
    MJPEG = "mjpg"
    AAC = "aac"
    OPUS = "opus"


@dataclass(frozen=True)
class AxisRange:
    """Motor travel for one axis, in raw motor units as the camera reports them."""

    minimum: int
    maximum: int
    invert: bool = False

    def clamp(self, value: int) -> int:
        return max(self.minimum, min(self.maximum, value))

    def to_normalised(self, value: int) -> float:
        """Map motor units onto ONVIF's -1.0..1.0."""
        span = self.maximum - self.minimum
        if span <= 0:
            return 0.0
        unit = (self.clamp(value) - self.minimum) / span
        out = unit * 2.0 - 1.0
        return -out if self.invert else out

    def from_normalised(self, value: float) -> int:
        if not math.isfinite(value):
            raise ValueError("normalised axis value must be finite")
        v = -value if self.invert else value
        unit = (max(-1.0, min(1.0, v)) + 1.0) / 2.0
        return self.clamp(round(self.minimum + unit * (self.maximum - self.minimum)))


@dataclass(frozen=True)
class Position:
    pan: int = 0
    tilt: int = 0
    zoom: int = 0
    focus: int = 0

    def as_dict(self) -> dict[str, int]:
        return {PAN: self.pan, TILT: self.tilt, ZOOM: self.zoom, FOCUS: self.focus}

    @staticmethod
    def _same_axis(actual: int, expected: int) -> bool:
        # Preserve exact semantics for small synthetic coordinates. G5 raw
        # motor coordinates are much larger except at the zero zoom stop.
        if max(abs(actual), abs(expected)) <= VIEW_SETTLE_TOLERANCE_STEPS:
            return actual == expected
        return abs(actual - expected) <= VIEW_SETTLE_TOLERANCE_STEPS

    def same_view_as(self, other: "Position") -> bool:
        """True when the driven axes reached the same physical view.

        Focus is deliberately excluded: the G5's autofocus hunts independently.
        The driven motors may stop a few encoder steps either side of a requested
        raw position, so use the measured G5 tolerance for pan/tilt/zoom only.
        """
        return all(
            self._same_axis(actual, expected)
            for actual, expected in zip(
                (self.pan, self.tilt, self.zoom),
                (other.pan, other.tilt, other.zoom),
                strict=True,
            )
        )


@dataclass(frozen=True)
class FieldOfView:
    """Measured lens and motor geometry for ONVIF FOV-relative movement."""

    pan_degrees: float
    tilt_degrees: float
    wide_horizontal_degrees: float
    wide_vertical_degrees: float
    tele_horizontal_degrees: float
    tele_vertical_degrees: float

    def at_zoom(self, zoom: float) -> tuple[float, float]:
        """Approximate current FOV by interpolating the measured lens endpoints."""
        factor = max(0.0, min(1.0, zoom))
        horizontal = self.wide_horizontal_degrees + factor * (
            self.tele_horizontal_degrees - self.wide_horizontal_degrees
        )
        vertical = self.wide_vertical_degrees + factor * (
            self.tele_vertical_degrees - self.wide_vertical_degrees
        )
        return horizontal, vertical


# Ubiquiti's published UVC G5 PTZ mechanical travel and wide/tele lens angles.
# The hexadecimal lens model is what the camera-facing protocol reports on some
# firmware versions. Other PTZ models must get their own measured calibration;
# silently applying this geometry would make TranslationSpaceFov untruthful.
G5_PTZ_FIELD_OF_VIEW: Final = FieldOfView(
    pan_degrees=350.0,
    tilt_degrees=100.0,
    wide_horizontal_degrees=99.7,
    wide_vertical_degrees=51.9,
    tele_horizontal_degrees=45.5,
    tele_vertical_degrees=25.4,
)
G5_PTZ_MODELS: Final[frozenset[str]] = frozenset({"uvc g5 ptz", "0xa59b"})
# Fully supported models: lower-cased model name as the camera reports it ->
# measured geometry. Adding a model is one entry here plus a hardware test; see
# docs/camera-models.md. Every other PTZ model runs as experimental.
SUPPORTED_MODELS: Final[dict[str, FieldOfView]] = {name: G5_PTZ_FIELD_OF_VIEW for name in G5_PTZ_MODELS}


@dataclass
class Preset:
    index: int
    name: str
    position: Position


@dataclass(frozen=True)
class VideoTrack:
    """One encoder track the camera can be told to push."""

    name: str
    stream_id: int
    source_id: int
    width: int
    height: int
    fps: int
    codec: Codec
    bitrate: int

    @property
    def is_video(self) -> bool:
        return self.codec in (Codec.H264, Codec.H265, Codec.MJPEG)


@dataclass
class Motion:
    """Latest known gimbal state.

    Position arrives two ways: polled, and pushed while the head is moving.
    Both write here; `settled` reflects the most recent push.

    Every exit from a reservation is bounded. A reservation ends on the
    camera's terminal frame, on a no-op target, on an at-target activity word
    that outlives `AT_TARGET_ACTIVITY_GRACE_SEC`, or on the reservation
    deadline. A deadline expiry does not invent a position: it reports UNKNOWN
    and raises `needs_poll` so the controller asks the camera, and the first
    fresh motor reply clears the error.
    """

    position: Position = field(default_factory=Position)
    activity: int = 0
    updated_at: float = 0.0
    available: bool = False
    _target: Position | None = field(default=None, init=False, repr=False)
    _start_position: Position | None = field(default=None, init=False, repr=False)
    _settled_position: Position | None = field(default=None, init=False, repr=False)
    _seen_activity: bool = field(default=False, init=False, repr=False)
    _deadline: float = field(default=0.0, init=False, repr=False)
    _at_target_since: float = field(default=0.0, init=False, repr=False)
    _error: str | None = field(default="PTZ channel unavailable", init=False, repr=False)
    _needs_poll: bool = field(default=False, init=False, repr=False)
    _pan_tilt_pending: bool = field(default=False, init=False, repr=False)
    _zoom_pending: bool = field(default=False, init=False, repr=False)
    _continuous: bool = field(default=False, init=False, repr=False)
    _connected_once: bool = field(default=False, init=False, repr=False)
    _last_reply_at: float = field(default=0.0, init=False, repr=False)
    _timeouts: int = field(default=0, init=False, repr=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )

    @property
    def settled(self) -> bool:
        with self._lock:
            self._expire_if_needed()
            return self.activity == 0

    @property
    def is_continuous(self) -> bool:
        """True while a ContinuousMove step is in flight."""
        with self._lock:
            self._expire_if_needed()
            return self.activity != 0 and self._continuous

    def step_origin(self) -> Position:
        """Base pose for a continuous step, chaining onto an in-flight step."""
        with self._lock:
            self._expire_if_needed()
            if self.activity != 0 and self._continuous and self._target is not None:
                return self._target
            return self.position

    @property
    def status(self) -> str:
        """The ONVIF state, including an honest UNKNOWN while PTZ is unavailable."""
        with self._lock:
            self._expire_if_needed()
            if not self.available or self._error is not None:
                return "UNKNOWN"
            return "MOVING" if self._pan_tilt_pending or self._zoom_pending else "IDLE"

    @property
    def error(self) -> str | None:
        with self._lock:
            self._expire_if_needed()
            return self._error

    @property
    def needs_poll(self) -> bool:
        """True while only a fresh position reply can make the state truthful."""
        with self._lock:
            self._expire_if_needed()
            return self.available and (self._needs_poll or self._error is not None)

    def last_reply_age(self, now: float | None = None) -> float | None:
        """Seconds since the last motor-state/position reply (monotonic)."""
        with self._lock:
            if self._last_reply_at <= 0.0:
                return None
            return max(0.0, (time.monotonic() if now is None else now) - self._last_reply_at)

    @property
    def timeouts(self) -> int:
        with self._lock:
            return self._timeouts

    def _release(self, settled_at: Position | None) -> None:
        self.activity = 0
        self._target = None
        self._continuous = False
        self._start_position = None
        self._settled_position = settled_at
        self._seen_activity = False
        self._deadline = 0.0
        self._at_target_since = 0.0
        self._pan_tilt_pending = False
        self._zoom_pending = False

    def _expire_if_needed(self) -> None:
        now = time.monotonic()
        if (
            self._target is not None
            and self._at_target_since > 0.0
            and now - self._at_target_since >= AT_TARGET_ACTIVITY_GRACE_SEC
        ):
            # The head has reported the requested pose for the whole grace
            # period while still flagging activity. Treat it as settled rather
            # than latching MOVING until the reservation deadline: Frigate's
            # autotracker gives up long before that.
            self._release(self.position)
            return
        if (
            self.activity != 0
            and self._deadline > 0.0
            and now >= self._deadline
        ):
            self._release(None)
            self._error = "motor state timeout"
            self._needs_poll = True
            self._timeouts += 1
            log.warning(
                "PTZ motor state timeout: no terminal motor event; querying position"
            )

    def connect(self) -> None:
        with self._lock:
            self.available = True
            self._error = None
            self._connected_once = True

    def open_channel(self) -> bool:
        """Open a PTZ socket and return whether it replaced an earlier socket."""
        with self._lock:
            reconnecting = self._connected_once
            self.available = True
            self._connected_once = True
            if reconnecting:
                self._release(None)
                self._error = "awaiting PTZ state"
                self._needs_poll = True
                self.updated_at = time.time()
            else:
                self._error = None
            return reconnecting

    def reconnect(self) -> None:
        """Discard an in-flight command when a new PTZ socket takes custody.

        A replacement socket cannot complete the old socket's command contract.
        Keep status UNKNOWN until the position request sent with the new channel
        produces a fresh motor-state reply.
        """
        with self._lock:
            self.available = True
            self._connected_once = True
            self._release(None)
            self._error = "awaiting PTZ state"
            self._needs_poll = True
            self.updated_at = time.time()

    def disconnect(self, reason: str = "PTZ channel unavailable") -> None:
        with self._lock:
            self.available = False
            self._release(None)
            self._error = reason
            self._needs_poll = False
            self.updated_at = time.time()

    def begin(
        self,
        target: Position | None,
        timeout: float = MOTION_EVENT_TIMEOUT_SEC,
        *,
        continuous: bool = False,
        supersede: bool = False,
    ) -> bool:
        """Atomically reserve one move; overlapping commands are rejected unless superseding."""
        with self._lock:
            self._expire_if_needed()
            if not self.available:
                return False
            if self.activity != 0 and not (supersede or self._continuous):
                return False
            was_moving = self.activity != 0
            prev_target = self._target
            self.activity = 1
            self._target = target
            self._continuous = continuous
            self._start_position = self.position
            self._seen_activity = False
            self._at_target_since = 0.0
            self._deadline = time.monotonic() + max(0.0, timeout)
            self._error = None
            self._needs_poll = False
            if target is None:
                # A previously stored camera preset does not expose its axes.
                self._pan_tilt_pending = True
                self._zoom_pending = True
            else:
                self._set_pending_axes(target, self.position)
                if (
                    was_moving
                    and prev_target is not None
                    and not self._pan_tilt_pending
                    and not self._zoom_pending
                ):
                    self._set_pending_axes(target, prev_target)
                if not self._pan_tilt_pending and not self._zoom_pending:
                    # A move to where the head already is has nothing to wait
                    # for. Holding the reservation would report IDLE while
                    # refusing every new move as "already moving" until the
                    # deadline. Any motor frames the camera still emits for it
                    # land at the settled pose and are treated as noise.
                    self._release(self.position)
            self.updated_at = time.time()
            return True

    def cancel(self) -> None:
        """Roll back a command that could not be written to the PTZ channel."""
        with self._lock:
            self._release(self.position)
            self._error = None
            self.updated_at = time.time()

    def halt(self, pan_tilt: bool = True, zoom: bool = True) -> Position | None:
        """Abandon the in-flight move on the chosen axes and return the pose to hold.

        The camera has no stop verb, so a stop is a new move to "here": the
        latest reported pose on every stopped axis, and the previous target on
        any axis that keeps moving. A preset move (unknown axes) can only be
        stopped as a whole. Returns None when the PTZ channel is unavailable.
        """
        with self._lock:
            self._expire_if_needed()
            if not self.available:
                return None
            here = self.position
            target = self._target
            self._continuous = False
            if target is None:
                pan_tilt = zoom = True
            hold = Position(
                pan=here.pan if pan_tilt or target is None else target.pan,
                tilt=here.tilt if pan_tilt or target is None else target.tilt,
                zoom=here.zoom if zoom or target is None else target.zoom,
                focus=here.focus,
            )
            still_moving = (not pan_tilt and self._pan_tilt_pending) or (
                not zoom and self._zoom_pending
            )
            if still_moving and self.activity != 0:
                self._target = hold
                self._set_pending_axes(hold, here)
            else:
                self.activity = 0
                self._target = None
                self._settled_position = here
                self._seen_activity = False
                self._deadline = 0.0
                self._error = None
                self._pan_tilt_pending = False
                self._zoom_pending = False
            self.updated_at = time.time()
            return hold

    def _set_pending_axes(self, target: Position, current: Position) -> None:
        self._pan_tilt_pending = not (
            Position._same_axis(target.pan, current.pan)
            and Position._same_axis(target.tilt, current.tilt)
        )
        self._zoom_pending = not Position._same_axis(target.zoom, current.zoom)

    def snapshot(self) -> tuple[Position, str, str, str | None]:
        with self._lock:
            self._expire_if_needed()
            if not self.available or self._error is not None:
                pan_tilt_state = "UNKNOWN"
                zoom_state = "UNKNOWN"
            else:
                pan_tilt_state = "MOVING" if self._pan_tilt_pending else "IDLE"
                zoom_state = "MOVING" if self._zoom_pending else "IDLE"
            return self.position, pan_tilt_state, zoom_state, self._error

    def update(
        self,
        position: Position,
        activity: int,
        confirmed: bool = False,
        ignore_activity: bool = False,
    ) -> None:
        with self._lock:
            now = time.monotonic()
            self._last_reply_at = now
            self._error = None
            self._needs_poll = False
            self.position = position
            if self._target is not None:
                self._set_pending_axes(self._target, position)
            # A zero-activity update for an older poll or superseded position must
            # not settle the command currently reserved by begin(). The camera's
            # terminal event carries the exact integer target we sent.
            reached_target = self._target is not None and position.same_view_as(self._target)
            if reached_target and (activity == 0 or confirmed or ignore_activity):
                # The G5 can emit ignoreActivity=true / activity=16 after it has
                # reached the requested motors.  Its explicit ignoreActivity flag
                # means the activity word is stale lens/controller noise; the
                # accompanying target pose may therefore settle this reservation.
                # A position-query reply (confirmed) is likewise a fresh reading
                # of a pose that matches the request.
                self._release(position)
            elif (
                self._target is not None
                and activity == 0
                and self._seen_activity
                and not confirmed
            ):
                # The head moved (we saw genuine activity away from the start
                # pose) and has now reported a terminal frame somewhere other
                # than the target: it stopped short, hit a limit, or rounded
                # further than VIEW_SETTLE_TOLERANCE_STEPS. That is still the
                # end of this move; waiting for a target it will never report
                # only produced a 60 s MOVING latch and then UNKNOWN.
                # Position-query replies (confirmed) carry no activity word, so
                # a mid-move poll must never be mistaken for this terminal frame.
                log.warning(
                    "PTZ move settled off target: pan=%d tilt=%d zoom=%d "
                    "(requested pan=%d tilt=%d zoom=%d)",
                    position.pan, position.tilt, position.zoom,
                    self._target.pan, self._target.tilt, self._target.zoom,
                )
                self._release(position)
            elif activity != 0:
                if self._target is None and (
                    ignore_activity
                    or (
                        self._settled_position is not None
                        and position.same_view_as(self._settled_position)
                    )
                ):
                    # The G5 emits ignoreActivity=true / activity=16 on terminal
                    # motor frames and repeats them after a target or halt has
                    # settled. They are lens noise, not a new reservation, and
                    # must not make the next move fail busy.
                    self.activity = 0
                    self._settled_position = position
                    self._pan_tilt_pending = False
                    self._zoom_pending = False
                    self.updated_at = time.time()
                    return
                if not (
                    self._start_position is not None
                    and self._target is not None
                    and position.same_view_as(self._start_position)
                ):
                    # Activity at the pose the move started from may be the
                    # previous move's trailing lens noise. Only motion away from
                    # the start pose proves this move is under way, which is
                    # what later lets an off-target terminal frame settle it.
                    self._seen_activity = True
                self.activity = activity
                if self._target is None:
                    self._pan_tilt_pending = True
                    self._zoom_pending = True
                elif reached_target:
                    # A real activity word at the target is contradictory but
                    # still authoritative for a moment unless the camera set
                    # ignoreActivity. Keep MoveStatus MOVING so Frigate polls
                    # instead of issuing a move begin() must reject as busy, but
                    # only for AT_TARGET_ACTIVITY_GRACE_SEC (see
                    # _expire_if_needed), not the whole reservation deadline.
                    self._pan_tilt_pending = True
                    self._zoom_pending = True
                    if self._at_target_since == 0.0:
                        self._at_target_since = now
                else:
                    self._at_target_since = 0.0
                if self._deadline == 0.0:
                    self._deadline = now + MOTION_EVENT_TIMEOUT_SEC
            elif self._target is None and self._seen_activity:
                self._release(position)
            self.updated_at = time.time()


@dataclass
class Camera:
    """Everything the front end may know about the adopted camera."""

    mac: str
    model: str = ""
    firmware: str = ""
    name: str = "osprey camera"
    adopted: bool = False
    pan_range: AxisRange = field(default_factory=lambda: AxisRange(0, 0))
    tilt_range: AxisRange = field(default_factory=lambda: AxisRange(0, 0))
    zoom_range: AxisRange = field(default_factory=lambda: AxisRange(0, 0))
    tracks: list[VideoTrack] = field(default_factory=list)
    presets: dict[int, Preset] = field(default_factory=dict)
    motion: Motion = field(default_factory=Motion)
    smart_detect: list[str] = field(default_factory=list)
    audio_codecs: list[Codec] = field(default_factory=list)
    # "DAY" / "NIGHT" from the camera's EventIspSceneStatus; None until it reports.
    scene: str | None = None

    @property
    def is_ptz(self) -> bool:
        return self.pan_range.maximum > self.pan_range.minimum

    @property
    def support(self) -> str:
        """``supported`` for measured models (the G5 PTZ), else ``experimental``.

        An experimental PTZ still adopts and streams, and moves within the ranges
        it reports in its hello, but FOV-relative moves and click-to-center are
        off until its geometry is measured. ``osprey probe`` gathers that data.
        """
        return "supported" if self.model.strip().casefold() in SUPPORTED_MODELS else "experimental"

    @property
    def field_of_view(self) -> FieldOfView | None:
        """Return geometry only for camera identities with a known calibration."""
        return SUPPORTED_MODELS.get(self.model.strip().casefold())

    def range_for(self, axis: str) -> AxisRange:
        if axis == PAN:
            return self.pan_range
        if axis == TILT:
            return self.tilt_range
        if axis == ZOOM:
            return self.zoom_range
        raise KeyError(axis)

    def track(self, name: str) -> VideoTrack | None:
        return next((t for t in self.tracks if t.name == name), None)

    def next_preset_index(self) -> int:
        return max(self.presets, default=-1) + 1
