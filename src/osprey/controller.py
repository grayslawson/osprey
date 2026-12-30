"""The camera-facing control channel.

The camera dials us. We accept TLS, complete the WebSocket upgrade, and answer
its hello — that reply is what unblocks adoption. Afterwards we drive the
ack-gated settings suite and keep pinging, because a controller that never pings
is judged dead and the camera resets the channel.

Two sockets arrive on the same path. The management channel negotiates
`secure_transfer`; the PTZ channel negotiates `ptz1` and is only opened after we
ask for it.
"""

from __future__ import annotations

import logging
import math
import queue
import re
import selectors
import socket
import ssl
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Final

from . import adoption
from . import arbitration
from . import events
from . import media
from . import ptz
from . import snapshots
from .presets import MAX_PRESETS_PER_CAMERA, PresetStore, is_home
from unifiwire import ws
from unifiwire import envelope
from unifiwire.envelope import CAMERA, HELLO, PARAM_AGREEMENT, TIME_SYNC, Envelope, Ids, decode
from .model import Camera, Codec, Position, Preset

CONTROL_PORT: Final = 7442
READ_SIZE: Final = 65536
SELECT_TIMEOUT_SEC: Final = 0.5
CONTROL_SUBPROTOCOLS: Final = frozenset({"secure_transfer", ptz.PTZ_SUBPROTOCOL})

# The camera opens its dedicated ptz1 socket only in answer to EnablePtzControl,
# and it does not reliably re-dial after a drop — a stale socket from a previous
# controller leaves it silent and every ONVIF move refused. A missing socket is
# re-armed with a bounded, backing-off Disable/Enable pair.
PTZ_RECOVERY_CALLBACK_TIMEOUT_SEC: Final = 15.0
PTZ_RECOVERY_INITIAL_BACKOFF_SEC: Final = 2.0
PTZ_RECOVERY_MAX_BACKOFF_SEC: Final = 30.0
PTZ_RECOVERY_MAX_ATTEMPTS: Final = 5
# Pause briefly between DisablePtzControl and EnablePtzControl so the camera
# tears down its previous ptz1 WebSocket client before starting a new handshake.
PTZ_RECOVERY_DISABLE_SETTLE_SEC: Final = 0.2
# An exhausted recovery is not permanent: a camera that rebooted or recovered
# its network gets another bounded sequence after this long.
PTZ_RECOVERY_REARM_SEC: Final = 300.0
# Each further exhaustion doubles the re-arm wait up to this ceiling; a motor
# reply (camera healthy again) resets it.
PTZ_RECOVERY_REARM_MAX_SEC: Final = 3600.0
# A reboot is the last resort for a wedged PTZ daemon (video may still work):
# at most this many requests per rolling hour per camera.
REBOOT_MAX_PER_HOUR: Final = 2
REBOOT_WINDOW_SEC: Final = 3600.0
REBOOT_COOLDOWN_SEC: Final = 60.0
# How long a preset write waits for the camera's acknowledgement. The G5's
# reply shape for `Preset` config is not fully characterised, so a missing ack
# is logged but not treated as a refusal; an explicit error reply is.
PRESET_ACK_TIMEOUT_SEC: Final = 2.0
CONTINUOUS_MOVE_MAX_SEC: Final = 10.0
PTZ_RTT_SAMPLES: Final = 64
PTZ_TRANSITION_HISTORY: Final = 32

log = logging.getLogger("osprey.control")


def _percentile_ms(samples: list[float], pct: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0] * 1000.0, 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    val = ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo)
    return round(val * 1000.0, 2)


@dataclass
class ContinuousMove:
    """An active ONVIF ContinuousMove step chain until Stop or deadline."""

    delta: Position
    speed: int
    deadline: float


@dataclass(frozen=True)
class PtzWatchdog:
    """Liveness bounds for the ptz1 channel.

    The camera's websocket can stay ESTABLISHED, pings and all, while its PTZ
    process has stopped answering. Socket liveness therefore proves nothing:
    only a motor-state push or a GetCurrentPosition reply does. The ptz1 socket
    is recycled, so the bounded Disable/Enable recovery re-establishes it, when
    both `max_unanswered` position requests have gone unanswered and the
    oldest has been silent for `min_silence_sec` (a camera mid-move or booting
    answers late, and probes arrive every couple of seconds), or the oldest
    unanswered request is `reply_timeout_sec` old (silence alone). The first
    path is skipped while video is flowing; the silence path never is.
    """

    reply_timeout_sec: float = 30.0
    max_unanswered: int = 3
    min_silence_sec: float = 10.0
    # While state is UNKNOWN (motor timeout, fresh channel) or a request is
    # outstanding, re-ask at most this often.
    probe_interval_sec: float = 2.0
    # A healthy idle channel is still probed this often so a silent failure is
    # noticed before the next move needs it. 0 disables idle probing.
    idle_probe_sec: float = 60.0

    def __post_init__(self) -> None:
        if not 0.5 <= self.reply_timeout_sec <= 300:
            raise ValueError("ptz watchdog reply timeout must be 0.5..300 s")
        if not 0 <= self.min_silence_sec <= 300:
            raise ValueError("ptz watchdog min silence must be 0..300 s")
        if not 1 <= self.max_unanswered <= 20:
            raise ValueError("ptz watchdog max_unanswered must be 1..20")
        if not 0.1 <= self.probe_interval_sec <= 60:
            raise ValueError("ptz watchdog probe interval must be 0.1..60 s")
        if not (self.idle_probe_sec == 0 or 5 <= self.idle_probe_sec <= 3600):
            raise ValueError("ptz watchdog idle probe must be 0 or 5..3600 s")


def normalise_mac(value: str) -> str:
    mac = re.sub(r"[:-]", "", value).upper()
    if re.fullmatch(r"[0-9A-F]{12}", mac) is None:
        raise ValueError(f"invalid camera MAC: {value!r}")
    return mac

Handler = Callable[["Session", Envelope], None]


@dataclass
class PtzRecovery:
    """One bounded callback-recovery sequence for a camera."""

    attempts: int = 0
    waiting_for_callback: bool = False
    callback_deadline: float = 0.0
    next_attempt_at: float = 0.0
    pending_enable_at: float | None = None
    exhausted: bool = False
    exhausted_at: float = 0.0
    rearm_sec: float = PTZ_RECOVERY_REARM_SEC


@dataclass
class Session:
    """One camera connection and the state it carries."""

    sock: socket.socket
    upgrade: ws.Upgrade
    camera: Camera
    ids: Ids = field(default_factory=Ids)
    reader: ws.FrameReader = field(default_factory=ws.FrameReader)
    sequence: adoption.Sequence | None = None
    last_ping: float = 0.0
    ack_deadline: float = 0.0
    ptz_ready: bool = False
    # Set when the peer sent a CLOSE frame or a write failed mid-frame; the read
    # loop then drops the session through the normal _drop() path.
    closing: bool = False
    broken: bool = False
    # PTZ liveness: monotonic time of the oldest unanswered position request,
    # how many are outstanding, and when we last asked.
    position_requested_at: float = 0.0
    unanswered_polls: int = 0
    last_probe_at: float = 0.0
    _pending_positions: dict[int, float] = field(default_factory=dict, repr=False)
    # Set by the controller: every message in and out, for when the question is
    # "what did we actually send it?".
    traffic: Callable[[str, Envelope], None] | None = None
    move_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _write_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def is_ptz_channel(self) -> bool:
        return self.upgrade.subprotocol == ptz.PTZ_SUBPROTOCOL

    def send(self, message: Envelope) -> None:
        with self._write_lock:
            self._send_unlocked(message)

    def _send_unlocked(self, message: Envelope) -> None:
        log.debug("-> %s id=%s", message.function_name, message.message_id)
        if self.traffic is not None:
            self.traffic("out", message)
        self._write_frame(message.to_json(), ws.Opcode.BINARY)

    def _write_frame(self, payload: bytes, opcode: ws.Opcode) -> None:
        """Write one whole frame; any failure poisons the stream.

        A timeout or error part-way through `sendall` leaves a partial frame
        on the wire, after which nothing we send can be parsed. Mark the session
        broken and shut the socket down so the read loop drops it and recovery
        starts, instead of writing more bytes into a desynchronised stream.
        """
        if self.broken:
            raise OSError("session stream is broken")
        try:
            ws.send(self.sock, payload, opcode)
        except OSError:
            self.broken = True
            shutdown = getattr(self.sock, "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            raise

    def ping(self) -> None:
        with self._write_lock:
            self._write_frame(b"", ws.Opcode.PING)

    def close_frame(self) -> None:
        """Send a best-effort WebSocket CLOSE frame before tearing down the socket."""
        with self._write_lock:
            if self.broken or self.closing:
                return
            self.closing = True
            try:
                ws.send(self.sock, b"", ws.Opcode.CLOSE)
            except OSError:
                self.broken = True

    def pong(self, payload: bytes) -> None:
        with self._write_lock:
            self._write_frame(payload, ws.Opcode.PONG)

    def request_position(
        self, now: float | None = None, coalesce_sec: float = 0.0
    ) -> Envelope | None:
        """Ask for the motor pose and count it as outstanding until answered.

        With `coalesce_sec`, a request made while another is still outstanding
        and younger than that is folded into it (returns None). On-demand
        GetStatus refreshes use this: Frigate polls several times a second while
        tracking, and counting each poll would let a merely slow camera trip the
        watchdog's unanswered-request bound.
        """
        at = time.monotonic() if now is None else now
        with self._write_lock:
            if (
                coalesce_sec > 0
                and self.unanswered_polls > 0
                and at - self.last_probe_at < coalesce_sec
            ):
                return None
            message = envelope.request(ptz.GET_POSITION, ptz.get_position(), self.ids)
            self._send_unlocked(message)
            if self.unanswered_polls == 0:
                self.position_requested_at = at
            self.unanswered_polls += 1
            self.last_probe_at = at
            if len(self._pending_positions) >= PTZ_RTT_SAMPLES:
                oldest_id = next(iter(self._pending_positions))
                self._pending_positions.pop(oldest_id, None)
            self._pending_positions[message.message_id] = at
            return message

    def take_position_rtt(self, reply_to: int, now: float | None = None) -> float | None:
        """Consume the send timestamp for a GetCurrentPosition reply and return RTT (s)."""
        at = time.monotonic() if now is None else now
        with self._write_lock:
            sent_at = self._pending_positions.pop(reply_to, None)
            if sent_at is None:
                return None
            return max(0.0, at - sent_at)

    def note_motor_reply(self) -> None:
        with self._write_lock:
            self.unanswered_polls = 0
            self.position_requested_at = 0.0

    def reply(self, source: Envelope, payload: dict[str, Any]) -> None:
        with self._write_lock:
            self._send_unlocked(adoption.build_reply(source, payload, self.ids))

    def request(self, name: str, payload: dict[str, Any]) -> Envelope:
        with self._write_lock:
            message = envelope.request(name, payload, self.ids)
            self._send_unlocked(message)
            return message

    def request_many(self, name: str, payloads: list[dict[str, Any]]) -> list[Envelope]:
        """Write one logical command's frames without another writer interleaving."""
        messages: list[Envelope] = []
        with self._write_lock:
            for payload in payloads:
                message = envelope.request(name, payload, self.ids)
                self._send_unlocked(message)
                messages.append(message)
        return messages



# Pushed by the camera when its day/night (IR-cut) state changes: {"scene": "DAY"|"NIGHT"}.
SCENE_STATUS: Final = "EventIspSceneStatus"


class Controller:
    """Accepts camera connections and runs the protocol over them."""

    def __init__(
        self,
        cert: Path,
        ingest_host: str,
        control_port: int = CONTROL_PORT,
        ingest_port: int = 7550,
        tracks: list[str] | None = None,
        track_codecs: dict[str, Codec] | None = None,
        name: str = "osprey",
        hub: media.Hub | None = None,
        images: snapshots.Store | None = None,
        expected_camera_ip: str | None = None,
        expected_camera_mac: str | None = None,
        configured_cameras: dict[str, dict[str, object]] | None = None,
        bind_host: str = "0.0.0.0",
        preset_store: PresetStore | None = None,
        isp_baseline: dict[str, Any] | None = None,
        auto_home: bool = True,
        watchdog: PtzWatchdog | None = None,
        preset_ack_timeout: float = PRESET_ACK_TIMEOUT_SEC,
        arbiter: arbitration.Arbiter | None = None,
        learned_peers: set[str] | None = None,
    ) -> None:
        self.cert = cert
        self.arbiter = arbiter or arbitration.Arbiter()
        self.ingest_host = ingest_host
        self.control_port = control_port
        self.ingest_port = ingest_port
        self.tracks = tracks or ["video1"]
        self.track_codecs = track_codecs or {}
        self.name = name
        self.hub = hub
        self.images = images
        self.expected_camera_ip = expected_camera_ip
        self.expected_camera_mac = (
            normalise_mac(expected_camera_mac) if expected_camera_mac else None
        )
        self.bind_host = bind_host
        # Shared with the ingest and snapshot servers: an accepted camera's IP joins it.
        self.learned_peers = learned_peers
        self.configured_cameras = configured_cameras or {}
        self.cameras: dict[str, Camera] = {}
        self._sessions: dict[socket.socket, Session] = {}
        self._sessions_lock = threading.Lock()
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._ready: queue.Queue[Session] = queue.Queue()
        # A recovery is owned per camera, never by each timer tick or socket.
        self._ptz_recovery: dict[str, PtzRecovery] = {}
        self.preset_store = preset_store
        self.auto_home = auto_home
        self.watchdog = watchdog or PtzWatchdog()
        self.preset_ack_timeout = preset_ack_timeout
        self.isp_baseline = dict(isp_baseline or {})
        self._presets_lock = threading.Lock()
        self._auto_home_checked: set[str] = set()
        self._presets_synced: set[str] = set()
        # Consecutive watchdog recycles without a motor reply, per camera. They
        # count towards the recovery attempt budget so a camera that re-dials
        # but never answers is backed off rather than recycled every 5 s.
        self._watchdog_strikes: dict[str, int] = {}
        self._watchdog_recycles: dict[str, int] = {}
        self._ptz_rtt: dict[str, deque[float]] = {}
        self._ptz_transitions: dict[str, deque[dict[str, object]]] = {}
        self._ptz_last_state: dict[str, str] = {}
        self._ptz_telemetry_lock = threading.Lock()
        # Reboot throttle: request times (monotonic) in the rolling window, the
        # next re-arm wait, and lifetime counters for /metrics.
        self._reboot_times: dict[str, list[float]] = {}
        self._reboot_lock = threading.Lock()
        self._rearm_sec: dict[str, float] = {}
        self.reboot_requests_total = 0
        self.reboot_suppressed_total = 0
        self._recover_requests: queue.Queue[str] = queue.Queue()
        self._acks: dict[int, tuple[threading.Event, list[Envelope]]] = {}
        self._acks_lock = threading.Lock()
        self._continuous_moves: dict[str, ContinuousMove] = {}
        # When an autotracker last drove this camera. The sentry patrol reads
        # it to stand down while Frigate is tracking; a patrol's own moves are
        # tagged PATROL and are deliberately not counted here.
        self._auto_activity: dict[str, float] = {}
        self._auto_activity_lock = threading.Lock()
        self._selector: selectors.BaseSelector | None = None
        self.on_adopted: Callable[[Camera], None] | None = None
        self.on_motion: Callable[[Camera], None] | None = None
        self.on_detection: Callable[[Camera, events.Detection], None] | None = None
        self.on_traffic: Callable[[str, Envelope], None] | None = None

    # ------------------------------------------------------------------ lifecycle

    def stop(self) -> None:
        self._stop.set()

    def serve_forever(self) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(self.cert))
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.bind_host, self.control_port))
            listener.listen(8)
        except Exception:
            listener.close()
            raise
        self._listener = listener
        log.info("control channel listening on :%d", self.control_port)

        sel = selectors.DefaultSelector()
        sel.register(listener, selectors.EVENT_READ)
        self._selector = sel
        try:
            while not self._stop.is_set():
                for key, _ in sel.select(timeout=SELECT_TIMEOUT_SEC):
                    if key.fileobj is listener:
                        self._spawn_accept(listener, context)
                    else:
                        assert isinstance(key.fileobj, socket.socket)
                        self._readable(key.fileobj, sel)
                self._drain_ready(sel)
                self._tick(sel)
        finally:
            self._close_sessions(sel)
            sel.close()
            listener.close()

    def _close_sessions(self, sel: selectors.BaseSelector) -> None:
        """Cleanly close open camera sessions on controller shutdown."""
        with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            if not session.is_ptz_channel and session.camera.is_ptz:
                try:
                    session.request(ptz.DISABLE_PTZ, ptz.disable())
                except (OSError, ssl.SSLError):
                    pass
            session.close_frame()
            try:
                sel.unregister(session.sock)
            except (KeyError, ValueError):
                pass
            try:
                session.sock.close()
            except OSError:
                pass

    def _spawn_accept(self, listener: socket.socket, context: ssl.SSLContext) -> None:
        try:
            raw, peer = listener.accept()
        except OSError:  # pragma: no cover - listener closing
            return
        # Each connection is upgraded on its own thread so a burst cannot starve
        # the one carrying the hello. The thread hands the ready session back to
        # the single read loop, which keeps dispatch single-threaded as the
        # Session state machine assumes.
        threading.Thread(
            target=self._handshake, args=(raw, peer, context), daemon=True
        ).start()

    def _handshake(
        self, raw: socket.socket, peer: tuple[str, int], context: ssl.SSLContext
    ) -> None:
        sock: socket.socket | None = None
        request = b""
        try:
            sock = context.wrap_socket(raw, server_side=True)
            sock.settimeout(10.0)
            while b"\r\n\r\n" not in request:
                chunk = sock.recv(READ_SIZE)
                if not chunk:
                    raise ws.ProtocolError("incomplete websocket upgrade")
                request += chunk
                header_end = request.find(b"\r\n\r\n")
                if (header_end < 0 and len(request) > 64 * 1024) or header_end > 64 * 1024:
                    raise ws.ProtocolError("websocket upgrade headers exceeded limit")
            upgrade = ws.parse_upgrade(request)
            if upgrade.path != ws.CONTROL_PATH:
                raise ws.ProtocolError("unexpected websocket path")
            if upgrade.subprotocol not in CONTROL_SUBPROTOCOLS:
                raise ws.ProtocolError("unsupported camera websocket subprotocol")
            try:
                camera_mac = normalise_mac(upgrade.camera_mac)
            except ValueError as exc:
                raise ws.ProtocolError("camera-mac header is required and must be a MAC") from exc
            if (
                self.expected_camera_ip is not None
                and peer[0] != self.expected_camera_ip
            ):
                raise ws.ProtocolError(f"unexpected camera source IP {peer[0]}")
            if (
                self.expected_camera_mac is not None
                and camera_mac != self.expected_camera_mac
            ):
                raise ws.ProtocolError(f"unexpected camera MAC {camera_mac}")
            sock.sendall(ws.handshake_response(upgrade))
            # Selector-driven reads must never block indefinitely on TLS.
            sock.settimeout(0.5)
        except (ssl.SSLError, OSError, ws.ProtocolError) as exc:
            if request:
                log.warning(
                    "rejected connection from %s: %s — first bytes: %s | %s",
                    peer[0], exc, request[:48].hex(" "),
                    "".join(chr(b) if 32 <= b < 127 else "." for b in request[:48]),
                )
            else:
                log.warning("rejected connection from %s: %s", peer[0], exc)
            # wrap_socket detaches `raw`, so close `sock` once wrapping succeeded.
            target = sock if sock is not None else raw
            try:
                target.close()
            except OSError:
                pass
            return

        mac = camera_mac
        if self.configured_cameras and mac not in self.configured_cameras:
            log.warning("rejected unregistered camera: mac=%s model=%s", mac, upgrade.camera_model)
            sock.close()
            return
        if self.learned_peers is not None and peer[0] not in self.learned_peers:
            log.info("adopted camera %s at %s: media and snapshot uploads now accepted from it", mac, peer[0])
            self.learned_peers.add(peer[0])
        camera = self._camera_for(mac)
        registration = self.configured_cameras.get(mac)
        if registration is not None:
            camera.name = str(registration.get("name", camera.name or mac))
        camera.model = upgrade.camera_model or camera.model
        camera.firmware = upgrade.camera_firmware or camera.firmware
        if not camera.tracks:
            camera.tracks = adoption.track_defaults()
        adoption.set_track_codecs(camera, self._codecs_for(mac))

        session = Session(sock=sock, upgrade=upgrade, camera=camera, traffic=self.on_traffic)
        log.info(
            "%s channel up: mac=%s model=%s adopted=%s",
            upgrade.subprotocol or "?", mac, camera.model, upgrade.already_adopted,
        )
        if session.is_ptz_channel:
            session.ptz_ready = True
            session.camera.motion.open_channel()
            self._record_ptz_transition(mac, session.camera.motion.status, "channel_open")
            # A replacement PTZ socket invalidates any pending move from the
            # old one, and a first socket has not told us where the head is.
            # Query immediately: ONVIF leaves UNKNOWN only after this channel
            # has supplied truthful state, and the watchdog counts the request.
            try:
                session.request_position()
                self._sync_presets(session)
            except (OSError, ssl.SSLError) as exc:
                log.warning("PTZ channel write failed on open: %s", exc)
        self._ready.put(session)

    def _codecs_for(self, mac: str) -> dict[str, Codec]:
        """The codec map for one camera.

        The top-level ``tracks`` map applies to every camera. A camera may
        override it with its own ``tracks`` object; the override is merged
        over the top-level map, per track, so a camera only has to name the
        tracks that differ.
        """
        registration = self.configured_cameras.get(mac)
        if registration is None:
            return self.track_codecs
        override = registration.get("tracks")
        if not isinstance(override, dict) or not override:
            return self.track_codecs
        return {**self.track_codecs, **adoption.codec_map(override)}

    def _camera_for(self, mac: str) -> Camera:
        """The model for a connecting camera, restoring persisted presets once."""
        camera = self.cameras.get(mac)
        if camera is not None:
            return camera
        camera = Camera(mac=mac)
        if self.preset_store is not None:
            # Restore the slot table this controller wrote before it
            # restarted; the camera keeps the slots but cannot list them.
            camera.presets = self.preset_store.load(mac)
            if camera.presets:
                log.info("restored %d preset(s) for %s", len(camera.presets), mac)
        return self.cameras.setdefault(mac, camera)

    def _drain_ready(self, sel: selectors.BaseSelector) -> None:
        """Register sessions the accept threads finished upgrading."""
        while True:
            try:
                session = self._ready.get_nowait()
            except queue.Empty:
                return
            stale: list[Session] = []
            with self._sessions_lock:
                for old_sock, existing in list(self._sessions.items()):
                    if (
                        old_sock is not session.sock
                        and existing.camera.mac == session.camera.mac
                        and existing.is_ptz_channel == session.is_ptz_channel
                    ):
                        self._sessions.pop(old_sock, None)
                        stale.append(existing)
                self._sessions[session.sock] = session
            for old in stale:
                old.close_frame()
                try:
                    sel.unregister(old.sock)
                except (KeyError, ValueError):
                    pass
                try:
                    old.sock.close()
                except OSError:  # pragma: no cover - already closed
                    pass
                log.info(
                    "replaced stale %s session for mac=%s",
                    old.upgrade.subprotocol or "?",
                    old.camera.mac,
                )
            try:
                sel.register(session.sock, selectors.EVENT_READ)
            except (OSError, ValueError) as exc:
                log.warning("cannot register %s session for mac=%s: %s",
                            session.upgrade.subprotocol or "?", session.camera.mac, exc)
                self._drop(session.sock, sel)

    def _drop(
        self,
        sock: socket.socket,
        sel: selectors.BaseSelector | None = None,
        reason: str = "PTZ channel unavailable",
    ) -> None:
        sel = sel if sel is not None else self._selector
        recovery_control: Session | None = None
        with self._sessions_lock:
            session = self._sessions.pop(sock, None)
            if session is not None and session.is_ptz_channel:
                self._continuous_moves.pop(session.camera.mac, None)
                has_replacement = any(
                    candidate.camera.mac == session.camera.mac and candidate.is_ptz_channel
                    for candidate in self._sessions.values()
                )
                if not has_replacement:
                    session.camera.motion.disconnect(reason)
                    self._record_ptz_transition(session.camera.mac, "UNKNOWN", reason)
                    recovery_control = next(
                        (
                            candidate
                            for candidate in self._sessions.values()
                            if candidate.camera.mac == session.camera.mac
                            and not candidate.is_ptz_channel
                        ),
                        None,
                    )
        if session is not None:
            session.close_frame()
            log.info("%s channel closed", session.upgrade.subprotocol or "?")
        if recovery_control is not None:
            self._request_ptz_recovery(recovery_control, time.monotonic())
        if sel is not None:
            try:
                sel.unregister(sock)
            except (KeyError, ValueError):
                pass
        try:
            sock.close()
        except OSError:  # pragma: no cover - already closed
            pass

    # -------------------------------------------------------------------- reading

    def _readable(self, sock: socket.socket, sel: selectors.BaseSelector) -> None:
        with self._sessions_lock:
            session = self._sessions.get(sock)
        if session is None:
            self._drop(sock, sel)
            return
        try:
            chunk = sock.recv(READ_SIZE)
        except TimeoutError:
            return
        except (OSError, ssl.SSLError):
            chunk = b""
        if not chunk:
            self._drop(sock, sel)
            return
        try:
            frames = session.reader.feed(chunk)
        except ws.ProtocolError as exc:
            log.warning("dropping camera %s after WebSocket protocol error: %s", session.camera.mac, exc)
            self._drop(sock, sel)
            return
        for frame in frames:
            if session.closing or session.broken:
                break
            try:
                self._on_frame(session, frame)
            except (OSError, ssl.SSLError) as exc:
                log.warning("dropping camera %s after write error: %s", session.camera.mac, exc)
                session.broken = True
                break
        if session.closing or session.broken:
            self._drop(sock, sel)

    def _on_frame(self, session: Session, frame: ws.Frame) -> None:
        if frame.opcode is ws.Opcode.CLOSE:
            # Never close the socket here: a closed-but-registered fd lets the
            # kernel hand the same number to the next accepted socket, and
            # sel.register() then raises and kills the control loop. The read
            # loop drops it through _drop(), which also starts PTZ recovery.
            session.closing = True
            return
        if frame.opcode is ws.Opcode.PING:
            try:
                session.pong(frame.payload)
            except (OSError, ssl.SSLError):
                pass  # broken is set; the read loop drops the session
            return
        if frame.opcode is ws.Opcode.PONG:
            return
        try:
            message = decode(frame.payload)
        except Exception as exc:  # a malformed frame must not kill the session
            log.debug("undecodable frame: %s", exc)
            return
        if message.sender != CAMERA:
            return
        log.debug("<- %s id=%s reply_to=%s",
                  message.function_name, message.message_id, message.in_response_to)
        if self.on_traffic is not None:
            self.on_traffic("in", message)
        self._dispatch(session, message)

    def _dispatch(self, session: Session, message: Envelope) -> None:
        name = message.function_name
        if message.is_reply:
            self._resolve_ack(message)
        if name == SCENE_STATUS:
            scene = message.payload.get("scene")
            camera = self.cameras.get(session.camera.mac)
            if camera is not None and isinstance(scene, str):
                camera.scene = scene.upper()
                log.info("camera scene: %s mac=%s", camera.scene, camera.mac)
                if self.on_motion is not None:  # publishes the new scene to MQTT
                    self.on_motion(camera)

        if name == TIME_SYNC:
            # Answer EVERY timeSync, reply or not. The camera and controller
            # ping-pong timeSync — each message carries inResponseTo referencing
            # the other's last — until the camera's clock converges, and only then
            # does the camera send its hello. Answering just the first (treating
            # the rest as "replies" to ignore) stalls the exchange, and the camera
            # never introduces itself. The real controller never sends a hello of
            # its own; it waits for the camera's.
            session.reply(message, adoption.time_sync_reply(int(time.time() * 1000)))
            return

        if name == HELLO:
            # Either the camera opened with a hello, or it is answering the one we
            # sent to take it over. Both carry the features we need.
            self._on_hello(session, message)
            return

        if name in (ptz.EVENT_MOTOR_STATE, ptz.GET_POSITION):
            if name == ptz.GET_POSITION and message.in_response_to:
                rtt = session.take_position_rtt(message.in_response_to)
                if rtt is not None:
                    self._record_ptz_rtt(session.camera.mac, rtt)
            parsed = ptz.parse_motor_state(message.payload)
            if parsed is not None:
                position, activity = parsed
                motion = session.camera.motion
                prev_status = motion.status
                was_unknown = prev_status == "UNKNOWN"
                motion.update(
                    position,
                    activity,
                    confirmed=name == ptz.GET_POSITION,
                    ignore_activity=bool(message.payload.get("ignoreActivity")),
                )
                session.note_motor_reply()
                self._rearm_sec.pop(session.camera.mac, None)
                if motion.status != prev_status:
                    self._record_ptz_transition(
                        session.camera.mac, motion.status, "motor_reply"
                    )
                if self._watchdog_strikes.pop(session.camera.mac, 0) or was_unknown:
                    log.warning("PTZ motor state fresh again: mac=%s", session.camera.mac)
                if name == ptz.GET_POSITION and session.is_ptz_channel:
                    self._maybe_auto_home(session)
                if session.is_ptz_channel and motion.settled:
                    self._advance_continuous(session)
                if self.on_motion is not None:
                    self.on_motion(session.camera)
            if name == ptz.EVENT_MOTOR_STATE:
                return

        if name in events.DETECTION_VERBS:
            for detection in events.parse(name, message.payload):
                log.debug("detection %s active=%s", detection.kind, detection.active)
                if self.on_detection is not None:
                    self.on_detection(session.camera, detection)
            return

        if name == PARAM_AGREEMENT and message.is_reply and message.payload.get("features"):
            # Its answer carries the same `features` block the hello would have,
            # which is where the motor bounds come from. Only when it actually
            # carries one: a bare acknowledgement must not erase what we know.
            adoption.apply_hello(session.camera, message.payload)
            log.info(
                "features from paramAgreement: ptz=%s pan=%s..%s",
                session.camera.is_ptz,
                session.camera.pan_range.minimum,
                session.camera.pan_range.maximum,
            )

        if message.is_reply and session.sequence is not None:
            if session.sequence.on_reply(message):
                self._advance(session)
            return

    def _on_hello(self, session: Session, message: Envelope) -> None:
        """Reply first — that is the gate — then agree parameters and settle in."""
        if session.sequence is not None:
            return  # already under way; a second hello is not a second adoption
        adoption.apply_hello(session.camera, message.payload)
        if not message.is_reply:
            # Only answer a hello the camera started. Replying to its answer to
            # ours would be an endless exchange of pleasantries.
            session.reply(message, adoption.hello_reply(self.name))
        session.request(PARAM_AGREEMENT, adoption.param_agreement())
        session.sequence = adoption.Sequence(
            steps=adoption.suite(
                session.camera, self.ingest_host, self.ingest_port, self.tracks
            ),
            ids=session.ids,
        )
        self._advance(session)

    def _advance(self, session: Session) -> None:
        sequence = session.sequence
        if sequence is None:
            return
        message = sequence.next_message()
        if message is not None:
            session.send(message)
            session.ack_deadline = time.monotonic() + adoption.ACK_TIMEOUT_SEC
            return
        if sequence.done:
            # A camera process loses its dedicated ptz1 socket when it restarts.
            # Re-issue the callback URL after every completed management-channel
            # setup, not only on first adoption, so it can recreate that socket.
            if session.camera.is_ptz:
                self._enable_ptz(session)
                self._wait_for_ptz_callback(session.camera.mac, time.monotonic())
                self._apply_isp_baseline(session.camera.mac)
            if not session.camera.adopted:
                session.camera.adopted = True
                log.info("adopted %s", session.camera.mac)
                if self.on_adopted is not None:
                    self.on_adopted(session.camera)

    def _ptz_url(self) -> str:
        """Our management URL, which the camera dials back on for its PTZ socket.

        The port has to be in the URL whenever we are not on the default one, or
        the camera dials 7442 — which on a host already running a controller is
        somebody else's socket.
        """
        authority = self.ingest_host
        if self.control_port != CONTROL_PORT:
            authority = f"{self.ingest_host}:{self.control_port}"
        return f"wss://{authority}{ws.CONTROL_PATH}"

    def _enable_ptz(self, session: Session) -> None:
        """Hand the camera our own URL; it dials back on the ptz1 subprotocol."""
        session.request(ptz.ENABLE_PTZ, ptz.enable(self._ptz_url()))

    def _wait_for_ptz_callback(self, mac: str, now: float) -> None:
        """Record the bounded wait after an EnablePtzControl command."""
        recovery = self._ptz_recovery.get(mac)
        if recovery is None:
            recovery = PtzRecovery()
            self._ptz_recovery[mac] = recovery
        if recovery.waiting_for_callback or recovery.exhausted:
            return
        recovery.waiting_for_callback = True
        recovery.callback_deadline = now + PTZ_RECOVERY_CALLBACK_TIMEOUT_SEC
        log.info("PTZ recovery waiting for callback: mac=%s", mac)

    def _request_ptz_recovery(self, session: Session, now: float) -> None:
        """Start the one recovery owner after a live ptz1 socket disappears."""
        mac = session.camera.mac
        recovery = self._ptz_recovery.get(mac)
        if recovery is not None and (recovery.waiting_for_callback or recovery.exhausted):
            return
        self._ptz_recovery[mac] = PtzRecovery(next_attempt_at=now)
        log.warning("PTZ channel unavailable: mac=%s; recovery requested", mac)

    def _recover_ptz(self, now: float) -> None:
        """Drive bounded Disable/Enable recovery through management sockets only."""
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        controls = {
            session.camera.mac: session
            for session in sessions
            if not session.is_ptz_channel
        }
        restored = {session.camera.mac for session in sessions if session.is_ptz_channel}

        for mac, recovery in list(self._ptz_recovery.items()):
            if mac in restored:
                log.warning("PTZ channel restored: mac=%s", mac)
                camera = self.cameras.get(mac)
                self._record_ptz_transition(
                    mac, camera.motion.status if camera is not None else "UNKNOWN", "channel_restored"
                )
                del self._ptz_recovery[mac]
                continue
            session = controls.get(mac)
            if session is None:
                # PTZ recovery is meaningful only while its management channel is
                # live; a new management setup will enable it again.
                del self._ptz_recovery[mac]
                continue
            if recovery.exhausted:
                if now < recovery.exhausted_at + recovery.rearm_sec:  # same float sum as callers compute
                    continue
                log.warning(
                    "PTZ recovery re-armed after %.0fs: mac=%s", recovery.rearm_sec, mac
                )
                self._watchdog_strikes.pop(mac, None)
                recovery.exhausted = False
                recovery.attempts = 0
                recovery.next_attempt_at = now
                self._record_ptz_transition(mac, "REARMED", "recovery_rearmed")
            if recovery.waiting_for_callback:
                if now < recovery.callback_deadline:
                    continue
                recovery.waiting_for_callback = False
                backoff = min(
                    PTZ_RECOVERY_INITIAL_BACKOFF_SEC * (2 ** recovery.attempts),
                    PTZ_RECOVERY_MAX_BACKOFF_SEC,
                )
                recovery.next_attempt_at = now + backoff
                log.warning(
                    "PTZ recovery callback timed out: mac=%s; retry in %.1fs",
                    mac,
                    backoff,
                )
                continue
            if recovery.pending_enable_at is not None:
                if now < recovery.pending_enable_at:
                    continue
                recovery.pending_enable_at = None
                try:
                    session.request(ptz.ENABLE_PTZ, ptz.enable(self._ptz_url()))
                except (OSError, ssl.SSLError):
                    recovery.next_attempt_at = now + PTZ_RECOVERY_INITIAL_BACKOFF_SEC
                    continue
                self._wait_for_ptz_callback(mac, now)
                continue
            if now < recovery.next_attempt_at:
                continue
            if recovery.attempts >= PTZ_RECOVERY_MAX_ATTEMPTS:
                recovery.exhausted = True
                recovery.exhausted_at = now
                recovery.rearm_sec = self._rearm_sec.get(mac, PTZ_RECOVERY_REARM_SEC)
                self._rearm_sec[mac] = min(recovery.rearm_sec * 2, PTZ_RECOVERY_REARM_MAX_SEC)
                self._record_ptz_transition(mac, "EXHAUSTED", "recovery_exhausted")
                log.error(
                    "PTZ recovery timed out: mac=%s after %d attempts; "
                    "retrying in %.0fs (or use Recover PTZ)",
                    mac,
                    recovery.attempts,
                    recovery.rearm_sec,
                )
                self._maybe_reboot(session, mac, now)
                continue
            recovery.attempts += 1
            self._record_ptz_transition(mac, "RECOVERING", f"recovery_attempt_{recovery.attempts}")
            log.warning(
                "PTZ recovery requested: mac=%s attempt=%d/%d",
                mac,
                recovery.attempts,
                PTZ_RECOVERY_MAX_ATTEMPTS,
            )
            try:
                session.request(ptz.DISABLE_PTZ, ptz.disable())
            except (OSError, ssl.SSLError):
                # The control socket will be dropped by the read loop; do not
                # spin a second recovery owner while that happens.
                recovery.next_attempt_at = now + PTZ_RECOVERY_INITIAL_BACKOFF_SEC
                continue
            if PTZ_RECOVERY_DISABLE_SETTLE_SEC > 0:
                recovery.pending_enable_at = now + PTZ_RECOVERY_DISABLE_SETTLE_SEC
                continue
            try:
                session.request(ptz.ENABLE_PTZ, ptz.enable(self._ptz_url()))
            except (OSError, ssl.SSLError):
                recovery.next_attempt_at = now + PTZ_RECOVERY_INITIAL_BACKOFF_SEC
                continue
            self._wait_for_ptz_callback(mac, now)

    def _maybe_reboot(self, session: Session, mac: str, now: float) -> None:
        """Ask the camera to reboot unless the hourly cap is reached."""
        with self._reboot_lock:
            recent = [t for t in self._reboot_times.get(mac, []) if now - t < REBOOT_WINDOW_SEC]
            self._reboot_times[mac] = recent
            if len(recent) >= REBOOT_MAX_PER_HOUR:
                self.reboot_suppressed_total += 1
                log.warning(
                    "camera reboot skipped: mac=%s: already requested %d reboot(s) in the last hour (cap %d)",
                    mac, len(recent), REBOOT_MAX_PER_HOUR,
                )
                return
            self._reboot_times[mac].append(now)
            self.reboot_requests_total += 1
        log.error("requesting camera reboot: mac=%s", mac)
        try:
            session.request(ptz.REBOOT, ptz.reboot())
        except (OSError, ssl.SSLError):
            pass

    def reboot_camera(self, mac: str) -> tuple[bool, str, int]:
        """Operator request: ask the camera to reboot over its management socket."""
        session = self._control_session(mac)
        if session is None:
            return False, "disconnected", 0
        with self._reboot_lock:
            now = time.monotonic()
            recent = [t for t in self._reboot_times.get(mac, []) if now - t < REBOOT_WINDOW_SEC]
            self._reboot_times[mac] = recent
            if recent and now - recent[-1] < REBOOT_COOLDOWN_SEC:
                retry_after = max(1, math.ceil(REBOOT_COOLDOWN_SEC - (now - recent[-1])))
                self.reboot_suppressed_total += 1
                log.warning(
                    "camera reboot skipped: mac=%s: cooldown active (%d s remaining)",
                    mac, retry_after,
                )
                return False, "throttled", retry_after
            if len(recent) >= REBOOT_MAX_PER_HOUR:
                retry_after = max(1, math.ceil(REBOOT_WINDOW_SEC - (now - recent[0])))
                self.reboot_suppressed_total += 1
                log.warning(
                    "camera reboot skipped: mac=%s: already requested %d reboot(s) in the last hour (cap %d)",
                    mac, len(recent), REBOOT_MAX_PER_HOUR,
                )
                return False, "throttled", retry_after
            self._continuous_moves.pop(mac, None)
            self._ptz_recovery.pop(mac, None)
            self._watchdog_strikes.pop(mac, None)
            self._rearm_sec.pop(mac, None)
            try:
                session.request(ptz.REBOOT, ptz.reboot())
            except (OSError, ssl.SSLError) as exc:
                log.warning("camera reboot write failed: mac=%s: %s", mac, exc)
                return False, "write_error", 0
            self._reboot_times[mac].append(now)
            self.reboot_requests_total += 1
        log.warning("operator requested camera reboot: mac=%s", mac)
        return True, "ok", 0

    # --------------------------------------------------------------------- timers

    def _tick(self, sel: selectors.BaseSelector | None = None) -> None:
        now = time.monotonic()
        with self._sessions_lock:
            current = list(self._sessions.values())
        for session in current:
            if session.broken or session.closing:
                self._drop(session.sock, sel)
                continue
            if session.last_ping == 0.0 or now - session.last_ping >= adoption.PING_INTERVAL_SEC:
                try:
                    session.ping()
                except (OSError, ssl.SSLError):
                    continue
                session.last_ping = now
            sequence = session.sequence
            if (
                sequence is not None
                and sequence.waiting_for is not None
                and session.ack_deadline
                and now > session.ack_deadline
            ):
                log.debug("no ack for id=%s, stepping past", sequence.waiting_for)
                sequence.on_timeout()
                self._advance(session)
        self._drain_recover_requests(now, sel)
        self._watch_ptz(now, sel)
        # Re-read the clock: a drop above schedules recovery at "now".
        self._recover_ptz(time.monotonic())

    # ------------------------------------------------------------------- watchdog

    def _watch_ptz(self, now: float, sel: selectors.BaseSelector | None = None) -> None:
        """Probe and, when it has stopped answering, recycle each ptz1 socket."""
        config = self.watchdog
        with self._sessions_lock:
            ptz_sessions = [s for s in self._sessions.values() if s.is_ptz_channel]
        for session in ptz_sessions:
            if session.broken or session.closing:
                continue
            motion = session.camera.motion
            outstanding = session.unanswered_polls
            silent_for = now - session.position_requested_at if outstanding else 0.0
            if outstanding > 0 and (
                silent_for >= config.reply_timeout_sec
                or (
                    outstanding >= config.max_unanswered
                    and silent_for >= config.min_silence_sec
                    and not self._video_flowing()
                )
            ):
                self._recycle_ptz(
                    session,
                    now,
                    sel,
                    f"no motor reply for {silent_for:.1f}s "
                    f"after {outstanding} position request(s)",
                )
                continue
            since_probe = now - session.last_probe_at
            age = motion.last_reply_age(now)
            due = (
                (outstanding > 0 or motion.needs_poll)
                and since_probe >= config.probe_interval_sec
            ) or (
                config.idle_probe_sec > 0
                and since_probe >= config.idle_probe_sec
                and (age is None or age >= config.idle_probe_sec)
            )
            if not due:
                continue
            try:
                session.request_position(now)
            except (OSError, ssl.SSLError) as exc:
                log.warning("PTZ position probe failed: mac=%s: %s", session.camera.mac, exc)

    def _video_flowing(self) -> bool:
        """True while any track is live (a frame within media.STALE_AFTER)."""
        return self.hub is not None and self.hub.any_live()

    def _recycle_ptz(
        self,
        session: Session,
        now: float,
        sel: selectors.BaseSelector | None,
        why: str,
    ) -> None:
        """Close a ptz1 socket that has stopped answering and back off its recovery."""
        mac = session.camera.mac
        strikes = self._watchdog_strikes.get(mac, 0) + 1
        self._watchdog_strikes[mac] = strikes
        self._watchdog_recycles[mac] = self._watchdog_recycles.get(mac, 0) + 1
        log.error(
            "PTZ watchdog: mac=%s %s; recycling ptz1 channel (strike %d/%d)",
            mac, why, strikes, PTZ_RECOVERY_MAX_ATTEMPTS,
        )
        self._drop(session.sock, sel, reason="PTZ not responding; recovering channel")
        recovery = self._ptz_recovery.get(mac)
        if recovery is not None and strikes > 1 and not recovery.waiting_for_callback:
            # The camera re-dialled last time but still never answered. Spend
            # the shared attempt budget and wait, rather than a tight loop.
            recovery.attempts = max(recovery.attempts, strikes - 1)
            recovery.next_attempt_at = now + min(
                PTZ_RECOVERY_INITIAL_BACKOFF_SEC * (2 ** (strikes - 1)),
                PTZ_RECOVERY_MAX_BACKOFF_SEC,
            )

    def recover_ptz(self, mac: str) -> bool:
        """Operator request: recycle the PTZ channel now (thread-safe).

        Returns False when there is no live management channel to recover
        through. The work happens on the control loop's next tick.
        """
        if self._control_session(mac) is None:
            return False
        log.warning("PTZ recovery requested by operator: mac=%s", mac)
        self._recover_requests.put(mac)
        return True

    def _drain_recover_requests(
        self, now: float, sel: selectors.BaseSelector | None = None
    ) -> None:
        while True:
            try:
                mac = self._recover_requests.get_nowait()
            except queue.Empty:
                return
            # A manual request starts a fresh budget, even after give-up.
            self._watchdog_strikes.pop(mac, None)
            self._ptz_recovery.pop(mac, None)
            ptz_session = self._ptz_session(mac)
            if ptz_session is not None:
                self._watchdog_recycles[mac] = self._watchdog_recycles.get(mac, 0) + 1
                self._drop(ptz_session.sock, sel, reason="operator requested PTZ recovery")
                if mac in self._ptz_recovery:
                    continue
            control = self._control_session(mac)
            if control is not None:
                self._request_ptz_recovery(control, now)

    def _record_ptz_rtt(self, mac: str, rtt_sec: float) -> None:
        with self._ptz_telemetry_lock:
            buf = self._ptz_rtt.get(mac)
            if buf is None:
                buf = deque(maxlen=PTZ_RTT_SAMPLES)
                self._ptz_rtt[mac] = buf
            buf.append(max(0.0, rtt_sec))

    def _record_ptz_transition(
        self, mac: str, to_state: str, reason: str, now: float | None = None
    ) -> None:
        with self._ptz_telemetry_lock:
            prev = self._ptz_last_state.get(mac)
            if prev == to_state and reason == "state_change":
                return
            self._ptz_last_state[mac] = to_state
            buf = self._ptz_transitions.get(mac)
            if buf is None:
                buf = deque(maxlen=PTZ_TRANSITION_HISTORY)
                self._ptz_transitions[mac] = buf
            buf.append({
                "at": round(time.time() if now is None else now, 3),
                "from": prev,
                "to": to_state,
                "reason": reason,
            })

    def ptz_health(self, mac: str, now: float | None = None) -> dict[str, object]:
        """Machine-readable PTZ liveness for /healthz and the operator console."""
        at = time.monotonic() if now is None else now
        camera = self.cameras.get(mac)
        if camera is None:
            return {"ptz": False, "healthy": False, "state": "UNKNOWN", "error": "no camera"}
        session = self._ptz_session(mac)
        motion = camera.motion
        state = motion.status
        recovery = self._ptz_recovery.get(mac)
        age = motion.last_reply_age(at)
        with self._presets_lock:
            preset_count = len(camera.presets)
            has_home = any(is_home(p.name) for p in camera.presets.values())
        with self._ptz_telemetry_lock:
            rtt_samples = list(self._ptz_rtt.get(mac, ()))
            transitions = list(self._ptz_transitions.get(mac, ()))
        return {
            "ptz": camera.is_ptz,
            "channel": "up" if session is not None else "down",
            "state": state,
            "error": motion.error,
            "healthy": session is not None and state != "UNKNOWN",
            "last_motor_reply_age_sec": round(age, 1) if age is not None else None,
            "unanswered_position_requests": session.unanswered_polls if session else 0,
            "motion_timeouts": motion.timeouts,
            "watchdog_recycles": self._watchdog_recycles.get(mac, 0),
            "position_rtt_ms": {
                "count": len(rtt_samples),
                "p50": _percentile_ms(rtt_samples, 50.0),
                "p95": _percentile_ms(rtt_samples, 95.0),
            },
            "state_transitions": transitions,
            "recovery": {
                "active": recovery is not None,
                "attempts": recovery.attempts if recovery else 0,
                "max_attempts": PTZ_RECOVERY_MAX_ATTEMPTS,
                "waiting_for_callback": recovery.waiting_for_callback if recovery else False,
                "exhausted": recovery.exhausted if recovery else False,
            },
            "presets": preset_count,
            "home_preset": has_home,
        }


    # ----------------------------------------------------------------------- moves

    def _admit(self, mac: str) -> tuple[bool, bool]:
        """Arbitrate one command from the current ``arbitration.source``."""
        kind = arbitration.source.get()
        allowed, supersede = self.arbiter.admit(mac, kind)
        if not allowed:
            log.debug("dropped %s PTZ command for %s during manual hold", kind, mac)
        return allowed, supersede

    def _note_auto_activity(self, mac: str) -> None:
        with self._auto_activity_lock:
            self._auto_activity[mac] = time.monotonic()

    def auto_active(self, mac: str, within_sec: float) -> bool:
        """True when an autotracking command reached this camera recently.

        There is no "I am tracking now" signal from Frigate; the traffic is the
        signal. While its ONVIF autotracker follows an object it keeps issuing
        PTZ moves, so a fresh autotracking command means the camera is being
        driven by a machine rather than by a patrol.
        """
        if within_sec <= 0:
            return False
        with self._auto_activity_lock:
            last = self._auto_activity.get(mac)
        if last is None:
            return False
        return (time.monotonic() - last) < within_sec

    def auto_age(self, mac: str) -> float | None:
        """Seconds since an autotracking command reached this camera; None if never."""
        with self._auto_activity_lock:
            last = self._auto_activity.get(mac)
        return None if last is None else max(0.0, time.monotonic() - last)

    def move(self, mac: str, position: Any, speed: int = ptz.DEFAULT_SPEED) -> bool:
        """Point the head somewhere. Returns False if no PTZ channel is up."""
        session = self._ptz_session(mac)
        if session is None:
            return False
        allowed, supersede = self._admit(mac)
        if not allowed:
            # Report success: a fault would make an autotracker log errors or back
            # off. Assist is told the truth, so it does not record a move that never went out.
            return arbitration.source.get() != arbitration.ASSIST
        with session.move_lock:
            self._continuous_moves.pop(mac, None)
            if not session.camera.motion.begin(position, supersede=supersede):
                return False
            try:
                session.request_many(ptz.PRESET, ptz.move_to(position, speed))
            except (OSError, ssl.SSLError):
                session.camera.motion.cancel()
                return False
            if arbitration.source.get() == arbitration.AUTO:
                self._note_auto_activity(mac)
            return True

    def move_continuous(
        self,
        mac: str,
        target: Position,
        delta: Position,
        speed: int = ptz.DEFAULT_SPEED,
    ) -> bool:
        """Start or update a chained continuous move in small FOV steps."""
        session = self._ptz_session(mac)
        if session is None:
            return False
        if not self._admit(mac)[0]:
            return True
        with session.move_lock:
            if delta.pan == 0 and delta.tilt == 0 and delta.zoom == 0:
                self._continuous_moves.pop(mac, None)
                return True
            if not session.camera.motion.begin(
                target, continuous=True, supersede=True
            ):
                return False
            if session.camera.motion.activity != 0:
                self._continuous_moves[mac] = ContinuousMove(
                    delta=delta,
                    speed=speed,
                    deadline=time.monotonic() + CONTINUOUS_MOVE_MAX_SEC,
                )
            else:
                self._continuous_moves.pop(mac, None)
            try:
                session.request_many(ptz.PRESET, ptz.move_to(target, speed))
            except (OSError, ssl.SSLError):
                self._continuous_moves.pop(mac, None)
                session.camera.motion.cancel()
                return False
            if arbitration.source.get() == arbitration.AUTO:
                self._note_auto_activity(mac)
            return True

    def _advance_continuous(self, session: Session) -> None:
        """Chain the next step while a ContinuousMove remains active."""
        mac = session.camera.mac
        with session.move_lock:
            chain = self._continuous_moves.get(mac)
            if chain is None:
                return
            if time.monotonic() >= chain.deadline:
                self._continuous_moves.pop(mac, None)
                return
            camera = session.camera
            current = camera.motion.position
            next_target = Position(
                pan=camera.pan_range.clamp(current.pan + chain.delta.pan),
                tilt=camera.tilt_range.clamp(current.tilt + chain.delta.tilt),
                zoom=camera.zoom_range.clamp(current.zoom + chain.delta.zoom),
                focus=current.focus,
            )
            if next_target.same_view_as(current):
                self._continuous_moves.pop(mac, None)
                return
            if not camera.motion.begin(
                next_target, continuous=True, supersede=True
            ):
                self._continuous_moves.pop(mac, None)
                return
            try:
                session.request_many(ptz.PRESET, ptz.move_to(next_target, chain.speed))
            except (OSError, ssl.SSLError):
                self._continuous_moves.pop(mac, None)
                camera.motion.cancel()

    def stop_motion(self, mac: str, pan_tilt: bool = True, zoom: bool = True) -> bool:
        """Halt an in-flight move by re-targeting the head at its reported pose.

        For a chained ContinuousMove, Stop ends the step chain and lets the
        small in-flight step finish naturally so the motor never reverses back
        toward an earlier pose. For a non-continuous move, the controller
        refreshes GetCurrentPosition first (when the selector loop is running)
        and re-targets the head at its latest pose.
        """
        session = self._ptz_session(mac)
        if session is None:
            return False
        motion = session.camera.motion
        if not motion.available:
            return False
        if not self._admit(mac)[0]:
            return True  # an autotracker's Stop must not halt the operator's move
        if (
            motion.activity != 0
            and not motion.is_continuous
            and self._selector is not None
        ):
            self._request_acked(
                session, ptz.GET_POSITION, ptz.get_position(), timeout=0.2
            )
        with session.move_lock:
            chain = self._continuous_moves.get(mac)
            if chain is not None:
                new_delta = Position(
                    pan=0 if pan_tilt else chain.delta.pan,
                    tilt=0 if pan_tilt else chain.delta.tilt,
                    zoom=0 if zoom else chain.delta.zoom,
                    focus=0,
                )
                if new_delta.pan == 0 and new_delta.tilt == 0 and new_delta.zoom == 0:
                    self._continuous_moves.pop(mac, None)
                else:
                    chain.delta = new_delta
            if motion.is_continuous:
                return True
            was_moving = motion.activity != 0
            hold = motion.halt(pan_tilt, zoom)
            if hold is None:
                return False
            if not was_moving:
                return True
            try:
                session.request_many(ptz.PRESET, ptz.move_to(hold))
                session.request(ptz.GET_POSITION, ptz.get_position())
            except (OSError, ssl.SSLError):
                return False
            return True

    def goto_preset(self, mac: str, index: int, speed: int = ptz.DEFAULT_SPEED,
                    strict: bool = False) -> bool:
        """Point the head at a stored preset.

        A command dropped by arbitration normally reports success, because a
        fault would make an autotracker log errors or back off. A patrol needs
        the truth instead: it must not consume a tour point for a move that
        never went out, so it asks for ``strict``.
        """
        session = self._ptz_session(mac)
        if session is None:
            return False
        preset = session.camera.presets.get(index)
        target = preset.position if preset is not None else None
        allowed, supersede = self._admit(mac)
        if not allowed:
            return not strict and arbitration.source.get() != arbitration.ASSIST
        with session.move_lock:
            self._continuous_moves.pop(mac, None)
            if not session.camera.motion.begin(target, supersede=supersede):
                return False
            try:
                session.request(ptz.PRESET, ptz.go(index, speed))
            except (OSError, ssl.SSLError):
                session.camera.motion.cancel()
                return False
            if (
                arbitration.source.get() == arbitration.AUTO
                and not (preset is not None and is_home(preset.name))
            ):
                self._note_auto_activity(mac)
            return True

    def _apply_isp_baseline(self, mac: str) -> None:
        """Re-assert the configured ISP baseline on every (re)connect, off the control thread."""
        if not self.isp_baseline:
            return

        def run() -> None:
            acked = self.change_isp(mac, self.isp_baseline)
            log.info("ISP baseline %s applied: acked=%s mac=%s", sorted(self.isp_baseline), acked, mac)

        threading.Thread(target=run, name="isp-baseline", daemon=True).start()

    def change_isp(self, mac: str, settings: dict[str, Any]) -> bool | None:
        """Send ChangeIspSettings on the control channel (True ack, False refused, None silent)."""
        session = self._control_session(mac)
        if session is None:
            return False
        return self._request_acked(session, adoption.CHANGE_ISP, settings, timeout=3.0)

    @staticmethod
    def _free_slot(camera: Camera) -> int | None:
        """The lowest slot that is neither in use nor the scratch slot."""
        for slot in range(0, 256):
            if slot != ptz.SCRATCH_INDEX and slot not in camera.presets:
                return slot
        return None

    def set_preset(self, mac: str, name: str, index: int | None = None) -> int | None:
        """Store the current position in a preset slot the camera keeps.

        Returns the slot only once the write has gone out and has not been
        refused by the camera; the table is then persisted.
        """
        session = self._ptz_session(mac)
        camera = self.cameras.get(mac)
        if session is None or camera is None:
            return None
        with self._presets_lock:
            if index is not None and index != ptz.SCRATCH_INDEX and 0 <= index <= 255:
                slot: int | None = index
            else:
                # The scratch slot is overwritten by every arbitrary move, and
                # `slot + 1` could silently replace another named position.
                slot = self._free_slot(camera)
            if slot is None or (
                slot not in camera.presets and len(camera.presets) >= MAX_PRESETS_PER_CAMERA
            ):
                log.warning("preset table full: mac=%s", mac)
                return None
            preset = Preset(index=slot, name=name, position=camera.motion.position)
        acked = self._request_acked(session, ptz.PRESET, ptz.configure(preset))
        if acked is False:
            log.warning("camera refused preset %r in slot %d: mac=%s", name, slot, mac)
            return None
        if acked is None:
            log.warning(
                "preset %r slot %d not acknowledged within %.1fs; keeping it: mac=%s",
                name, slot, self.preset_ack_timeout, mac,
            )
        with self._presets_lock:
            camera.presets[slot] = preset
            self._persist_presets(camera)
        return slot

    def restore_presets(self, mac: str, presets: list[Preset]) -> str | None:
        """Write a set of presets to the camera, then record them. None on success, else why not.

        If the camera refuses one, the slots already written go back to what they held and our
        table is left alone, so a failed restore changes nothing we remember.
        """
        session = self._ptz_session(mac)
        camera = self.cameras.get(mac)
        if session is None or camera is None:
            return "the camera's PTZ channel is not connected"
        with self._presets_lock:
            previous = dict(camera.presets)
        if len(previous.keys() | {p.index for p in presets}) > MAX_PRESETS_PER_CAMERA:
            return "the restore would exceed the preset table size"
        written: list[int] = []
        for preset in presets:
            if self._request_acked(session, ptz.PRESET, ptz.configure(preset)) is False:
                for slot in written:
                    if slot in previous:
                        self._request_acked(session, ptz.PRESET, ptz.configure(previous[slot]))
                return f"the camera refused preset {preset.name!r} in slot {preset.index}"
            written.append(preset.index)
        with self._presets_lock:
            camera.presets.update({p.index: p for p in presets})
            self._persist_presets(camera)
        return None

    def remove_preset(self, mac: str, index: int) -> bool:
        """Forget a preset.

        There is no measured delete action on this verb, so the slot is dropped
        from our own table and left to be overwritten rather than pretending to
        erase it on the camera.
        """
        camera = self.cameras.get(mac)
        if camera is None:
            return False
        with self._presets_lock:
            if index not in camera.presets:
                return False
            del camera.presets[index]
            self._persist_presets(camera)
        return True

    def _persist_presets(self, camera: Camera) -> None:
        if self.preset_store is not None:
            self.preset_store.save(camera.mac, dict(camera.presets))

    def _request_acked(
        self,
        session: Session,
        name: str,
        payload: dict[str, Any],
        timeout: float | None = None,
    ) -> bool | None:
        """Send one request and wait briefly for its reply.

        True: acknowledged. False: refused, or the write failed. None: no reply
        within `preset_ack_timeout`. Never call this from the control loop
        thread, which is the one that would deliver the reply.
        """
        wait_timeout = self.preset_ack_timeout if timeout is None else timeout
        event = threading.Event()
        replies: list[Envelope] = []
        try:
            # Hold the ack table while sending so a reply that races the
            # registration still finds its waiter.
            with self._acks_lock:
                message = session.request(name, payload)
                self._acks[message.message_id] = (event, replies)
        except (OSError, ssl.SSLError):
            return False
        try:
            if not event.wait(wait_timeout):
                return None
        finally:
            with self._acks_lock:
                self._acks.pop(message.message_id, None)
        reply = replies[0].payload if replies else {}
        status = reply.get("status")
        refused = (
            bool(reply.get("error"))
            or reply.get("success") is False
            or (isinstance(status, str) and status.lower() in ("error", "fail", "failed"))
        )
        return not refused

    def _resolve_ack(self, message: Envelope) -> None:
        with self._acks_lock:
            waiter = self._acks.get(message.in_response_to)
        if waiter is not None:
            waiter[1].append(message)
            waiter[0].set()

    def _sync_presets(self, session: Session) -> None:
        """Re-assert restored presets on the camera once per process.

        Writing a slot does not move the head, and makes the advertised table
        true even if the camera lost its own copy (factory reset, replacement).
        """
        camera = session.camera
        if camera.mac in self._presets_synced:
            return
        with self._presets_lock:
            stored = [camera.presets[i] for i in sorted(camera.presets)]
        self._presets_synced.add(camera.mac)
        if stored:
            session.request_many(ptz.PRESET, [ptz.configure(p) for p in stored])

    def _maybe_auto_home(self, session: Session) -> None:
        """Save the first confirmed idle pose as `home` when none exists.

        Frigate's autotracking `return_preset` is usually `home`; with no such
        preset it fails every return. This never moves the camera: it records
        where the head already is, once, and only when enabled and no preset of
        that name exists. Operators replace it with "Save current view as home".
        """
        camera = session.camera
        if not self.auto_home or camera.mac in self._auto_home_checked or not camera.is_ptz:
            return
        if camera.motion.status != "IDLE":
            return
        self._auto_home_checked.add(camera.mac)
        with self._presets_lock:
            if any(is_home(p.name) for p in camera.presets.values()):
                return
            slot = self._free_slot(camera)
            if slot is None:
                return
            preset = Preset(index=slot, name="home", position=camera.motion.position)
            try:
                session.request(ptz.PRESET, ptz.configure(preset))
            except (OSError, ssl.SSLError):
                self._auto_home_checked.discard(camera.mac)
                return
            camera.presets[slot] = preset
            self._persist_presets(camera)
        log.warning(
            "no 'home' preset: saved the current position as home (slot %d) for %s; "
            "set ptz.auto_home=false to disable, or save a new home in the console",
            slot, camera.mac,
        )

    def poll_position(self, mac: str) -> bool:
        session = self._ptz_session(mac)
        if session is None:
            return False
        try:
            session.request_position(coalesce_sec=self.watchdog.probe_interval_sec)
        except (OSError, ssl.SSLError):
            return False
        return True

    def is_connected(self, mac: str) -> bool:
        """Whether the camera's management socket is up."""
        return self._control_session(mac) is not None

    def _control_session(self, mac: str) -> Session | None:
        """The management socket for a camera — where settings changes go (not PTZ)."""
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            if session.camera.mac == mac and not session.is_ptz_channel:
                return session
        return None

    def set_codec(self, mac: str, token: str, codec: Codec) -> bool:
        """Re-arm one channel with a new codec, live, via a fresh ChangeVideoSettings.

        The same path adoption uses. The choice is remembered (`track_codecs`) so a
        camera that reconnects comes back up on the codec last asked for.
        """
        session = self._control_session(mac)
        camera = self.cameras.get(mac)
        if session is None or camera is None or camera.track(token) is None:
            return False
        adoption.set_track_codecs(camera, {token: codec})
        self.track_codecs[token] = codec
        if token not in self.tracks:
            self.tracks.append(token)
        payload = adoption.video_settings(camera, self.ingest_host, self.ingest_port, [token])
        try:
            session.request(adoption.CHANGE_VIDEO, payload)
        except (OSError, ssl.SSLError) as exc:
            log.warning("codec change write failed for %s: %s", token, exc)
            return False
        log.info("re-armed %s as %s", token, codec.value)
        return True

    def snapshot(self, mac: str, timeout: float = 10.0) -> bytes | None:
        """Ask for a snapshot and wait for the camera to upload it to us.

        We do not fetch anything: the camera POSTs to the one-time URL we mint.
        """
        if self.images is None:
            return None
        session = self._session_for(mac)
        if session is None:
            return None
        token, url = self.images.mint(mac)
        try:
            session.request(adoption.GET_REQUEST, adoption.snapshot_request(url))
        except (OSError, ssl.SSLError):
            self.images.cancel(token)
            return None
        return self.images.wait(token, timeout=timeout)

    def _session_for(self, mac: str) -> Session | None:
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            if session.camera.mac == mac and not session.is_ptz_channel:
                return session
        return None

    def _ptz_session(self, mac: str) -> Session | None:
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            if session.camera.mac == mac and session.is_ptz_channel:
                return session
        return None
