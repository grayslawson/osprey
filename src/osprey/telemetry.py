"""Privacy-first, opt-in telemetry and sanitized bug reporting for Osprey.

Remote transmission is OFF by default. It activates only when the operator
explicitly enables it via environment variables (``OSPREY_TELEMETRY=1`` and
``OSPREY_TELEMETRY_ENDPOINT=https://...``), ``telemetry.json`` in the state
directory, or the ``telemetry`` object in ``osprey.json``.

Uses only the Python standard library. Payloads never include IP addresses,
MAC addresses, hostnames, camera names, presets, credentials, local variables,
or absolute user filesystem paths.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import platform
import re
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Final

from .version import get_version

log = logging.getLogger("osprey.telemetry")

APP_NAME: Final = "osprey"
SCHEMA_VERSION: Final = 1
STATE_FILENAME: Final = "telemetry.json"
ENV_ENABLED: Final = "OSPREY_TELEMETRY"
ENV_ENDPOINT: Final = "OSPREY_TELEMETRY_ENDPOINT"

TIMEOUT_SEC: Final = 3.0
HEARTBEAT_INTERVAL_SEC: Final = 86400.0
HEARTBEAT_RETRY_INITIAL_SEC: Final = 30.0
HEARTBEAT_RETRY_MAX_SEC: Final = 3600.0
FINGERPRINT_COOLDOWN_SEC: Final = 3600.0
MAX_CRASHES_PER_DAY: Final = 20
MAX_TRACEBACK_FRAMES: Final = 20
MAX_MESSAGE_BYTES: Final = 1024
MAX_PAYLOAD_BYTES: Final = 16384

_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSY: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})

# Redaction patterns (applied in order: URL creds -> auth -> secrets -> MAC -> IPv6 -> IPv4 -> paths).
_URI_CREDS_RE: Final = re.compile(r"(?i)(://)[^/\s:@]+:[^@\s]*@")
_URI_USER_RE: Final = re.compile(r"(?i)(://)[^/\s:@]+@")
_AUTH_HEADER_RE: Final = re.compile(
    r"(?i)\b(authorization)(\s*[:=]\s*)([\"']?)(?:(bearer|basic)\s+([^\"'\s,;}\]]+)|(digest)\s+[^;\r\n}]+)(\3)"
)
_STANDALONE_AUTH_RE: Final = re.compile(
    r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}"
)
_DIGEST_RE: Final = re.compile(
    r"(?i)\b(digest)\s+"
    r"(?:(?:username|realm|nonce|uri|response|qop|nc|cnonce)\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)\s*,?\s*)+"
)
_SECRET_KV_RE: Final = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|"
    r"auth(?:orization)?|cookie|credential(?:s)?)\b"
    r"(\s*[:=]\s*)(?:\"([^\"]*)\"|'([^']*)'|([^\s,;}\]]+))"
)
_MAC_RE: Final = re.compile(
    r"(?i)(?<![0-9a-f])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![0-9a-f])"
    r"|(?<![0-9a-f])[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}(?![0-9a-f])"
)
_IPV6_BRACKETED_RE: Final = re.compile(r"\[([0-9A-Fa-f:]+(?:%[A-Za-z0-9_.-]+)?)\]")
_IPV6_BARE_RE: Final = re.compile(
    r"(?<![A-Za-z0-9_.:/-])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7})"
    r"(?:%[A-Za-z0-9_.-]+)?(?![A-Za-z0-9_.:-])"
)
_IPV4_RE: Final = re.compile(r"(?<![0-9.])((?:\d{1,3}\.){3}\d{1,3})(?![0-9.])")
_WIN_PATH_RE: Final = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)}\]]+")
_UNIX_PATH_RE: Final = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:home|Users|root|var|opt|etc|tmp|nix|usr|srv|run|app|data|config|mnt|media|proc|sys|lib|lib64|bin|sbin)(?:/[^\s\"'<>|;,)}\]]*)?"
)

_PACKAGE_MARKERS: Final[tuple[str, ...]] = (
    "/src/osprey/",
    "/osprey/",
    "/src/raptor_optics/",
    "/raptor_optics/",
    "/src/raptor_vision/",
    "/raptor_vision/",
    "/src/kestrel/",
    "/kestrel/",
    "/src/unifiwire/",
    "/unifiwire/",
    "/site-packages/",
    "/dist-packages/",
)


def _utc_now_iso(ts: float | None = None) -> str:
    value = time.time() if ts is None else ts
    return datetime.fromtimestamp(value, tz=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _extract_relative_path(raw: str) -> str:
    """Turn a filesystem path into a safe package-relative path or bare basename."""
    normalized = raw.replace("\\", "/")
    lower = normalized.lower()
    for marker in _PACKAGE_MARKERS:
        idx = lower.rfind(marker)
        if idx != -1:
            if marker.startswith("/src/"):
                return normalized[idx + len("/src/"):]
            if marker in ("/site-packages/", "/dist-packages/"):
                return normalized[idx + len(marker):]
            return normalized[idx + 1:]
    py_lib = re.search(r"/lib/python\d+\.\d+/(.+)$", normalized)
    if py_lib:
        return f"stdlib/{py_lib.group(1)}"
    stripped = normalized.rstrip("/")
    name = stripped.rsplit("/", 1)[-1] if "/" in stripped else stripped
    return f"[path]/{name}" if name else "[path]"


def sanitize_frame_path(filename: str) -> str:
    """Return a non-identifying path for a traceback frame."""
    if not filename:
        return "<unknown>"
    if filename.startswith("<") and filename.endswith(">"):
        return filename
    normalized = filename.replace("\\", "/")
    lower = normalized.lower()
    for marker in _PACKAGE_MARKERS:
        idx = lower.rfind(marker)
        if idx != -1:
            if marker.startswith("/src/"):
                return normalized[idx + len("/src/"):]
            if marker in ("/site-packages/", "/dist-packages/"):
                return normalized[idx + len(marker):]
            return normalized[idx + 1:]
    py_lib = re.search(r"/lib/python\d+\.\d+/(.+)$", normalized)
    if py_lib:
        return f"stdlib/{py_lib.group(1)}"
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        return normalized.rsplit("/", 1)[-1] or "<unknown>"
    return normalized


def _redact_ipv6_bracketed(match: re.Match[str]) -> str:
    candidate = match.group(1).split("%", 1)[0]
    try:
        ipaddress.IPv6Address(candidate)
    except ValueError:
        return match.group(0)
    return "[[ip]]"


def _redact_ipv6_bare(match: re.Match[str]) -> str:
    candidate = match.group(1)
    if "::" not in candidate and candidate.count(":") < 3:
        return match.group(0)
    if candidate.startswith("::") and len(candidate) == 2:
        return match.group(0)
    try:
        ipaddress.IPv6Address(candidate)
    except ValueError:
        return match.group(0)
    return "[ip]"


def _redact_ipv4(match: re.Match[str]) -> str:
    candidate = match.group(1)
    try:
        ipaddress.IPv4Address(candidate)
    except ValueError:
        return match.group(0)
    return "[ip]"


def _redact_secret_kv(match: re.Match[str]) -> str:
    key, sep, dbl, sgl, _bare = match.groups()
    if dbl is not None:
        return f'{key}{sep}"[redacted]"'
    if sgl is not None:
        return f"{key}{sep}'[redacted]'"
    return f"{key}{sep}[redacted]"


def _redact_auth_header(match: re.Match[str]) -> str:
    key, sep, quote, scheme, _tok, digest, _end = match.groups()
    label = f"{scheme or digest} " if (scheme or digest) else ""
    return f"{key}{sep}{quote}{label}[redacted]{quote}"


def sanitize_text(text: str, max_bytes: int = MAX_MESSAGE_BYTES) -> str:
    """Strip credentials, tokens, MACs, IPs, and absolute user filesystem paths."""
    if not text:
        return ""
    safe = _URI_CREDS_RE.sub(r"\1[redacted]@", text)
    safe = _URI_USER_RE.sub(r"\1[redacted]@", safe)
    safe = _AUTH_HEADER_RE.sub(_redact_auth_header, safe)
    safe = _DIGEST_RE.sub(lambda m: f"{m.group(1)} [redacted]", safe)
    safe = _STANDALONE_AUTH_RE.sub(lambda m: f"{m.group(1)} [redacted]", safe)
    safe = _SECRET_KV_RE.sub(_redact_secret_kv, safe)
    safe = _MAC_RE.sub("[mac]", safe)
    safe = _IPV6_BRACKETED_RE.sub(_redact_ipv6_bracketed, safe)
    safe = _IPV6_BARE_RE.sub(_redact_ipv6_bare, safe)
    safe = _IPV4_RE.sub(_redact_ipv4, safe)
    safe = _WIN_PATH_RE.sub(lambda m: _extract_relative_path(m.group(0)), safe)
    safe = _UNIX_PATH_RE.sub(lambda m: _extract_relative_path(m.group(0)), safe)
    encoded = safe.encode("utf-8", "replace")[:max_bytes]
    return encoded.decode("utf-8", "ignore")


def sanitize_traceback(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
    *,
    max_frames: int = MAX_TRACEBACK_FRAMES,
) -> tuple[list[dict[str, object]], str]:
    """Extract sanitized relative frames (no source lines, no locals) and a stable fingerprint."""
    frames: list[dict[str, object]] = []
    if exc_tb is not None:
        extracted = traceback.extract_tb(exc_tb)
        for frame in extracted[-max_frames:]:
            frames.append(
                {
                    "file": sanitize_frame_path(frame.filename),
                    "line": int(frame.lineno or 0),
                    "func": sanitize_text(frame.name, max_bytes=128),
                }
            )
    sig_parts = [exc_type.__name__]
    sig_parts.extend(f"{fr['file']}:{fr['line']}:{fr['func']}" for fr in frames)
    fingerprint = hashlib.sha256("|".join(sig_parts).encode("utf-8")).hexdigest()
    return frames, fingerprint


def validate_endpoint(url: str) -> str:
    """Allow only ``https://`` URLs, plus ``http://`` on loopback for local testing."""
    if not isinstance(url, str):
        raise ValueError("telemetry endpoint must be a string URL")
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("telemetry endpoint must be a valid URL without whitespace")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise ValueError("telemetry endpoint must use https://")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("telemetry endpoint must not contain credentials")
    if parsed.fragment:
        raise ValueError("telemetry endpoint must not contain a URL fragment")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError("telemetry endpoint must include a host")
    if scheme == "http" and hostname not in _LOOPBACK_HOSTS:
        raise ValueError("non-loopback telemetry endpoints must use https://")
    return cleaned


def detect_install_method(module_file: str | None = None) -> str:
    """Best-effort, privacy-safe installation method classification."""
    if os.environ.get("SUPERVISOR_TOKEN") or os.path.isfile("/data/options.json"):
        return "ha_addon"
    if os.path.isfile("/.dockerenv") or os.path.isfile("/run/.containerenv"):
        return "docker"
    path = (module_file or __file__).replace("\\", "/")
    exe = (sys.executable or "").replace("\\", "/")
    if "/nix/store/" in path or "/nix/store/" in exe:
        return "nixos"
    if "site-packages" in path or "dist-packages" in path:
        return "wheel"
    return "source"


def camera_count_bucket(count: int) -> str:
    """Bucket camera count so exact household scale is not reported."""
    if count <= 0:
        return "0"
    if count == 1:
        return "1"
    if count <= 4:
        return "2-4"
    return "5+"


def detect_features(
    *,
    config_data: Mapping[str, Any] | None = None,
    state_dir: Path | None = None,
) -> dict[str, bool | str]:
    """Compute boolean feature flags and bucketed counts (never names, IPs, or IDs)."""
    cfg = config_data or {}
    assist_cfg = cfg.get("assist")
    mqtt_cfg = cfg.get("mqtt")
    sentry_cfg = cfg.get("sentry")
    ports_cfg = cfg.get("ports")
    cameras_cfg = cfg.get("cameras")
    camera_count = len(cameras_cfg) if isinstance(cameras_cfg, list) else 0

    privacy_zones = False
    if state_dir is not None:
        privacy_file = state_dir / "privacy.json"
        if privacy_file.is_file():
            with suppress(OSError, ValueError):
                raw = json.loads(privacy_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw_cams = raw.get("cameras")
                    cams = raw_cams if isinstance(raw_cams, dict) else raw
                    privacy_zones = any(bool(v) for v in cams.values() if isinstance(v, list))

    return {
        "assist": bool(isinstance(assist_cfg, dict) and assist_cfg.get("enabled", False)),
        "mqtt": bool(isinstance(mqtt_cfg, dict) and mqtt_cfg.get("enabled", False)),
        "sentry": bool(isinstance(sentry_cfg, dict) and sentry_cfg.get("enabled", False)),
        "privacy_zones": privacy_zones,
        "multi_camera": camera_count > 1,
        "onvif_read_only": bool(isinstance(ports_cfg, dict) and ports_cfg.get("onvif_read_only") is not None),
        "camera_count_bucket": camera_count_bucket(camera_count),
    }


def _new_install_id() -> str:
    return str(uuid.uuid4())


def _is_valid_uuid4(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value.lower()


def _parse_bool_env(value: str | None) -> bool | None:
    if value is None:
        return None
    norm = value.strip().lower()
    if not norm:
        return None
    if norm in _TRUTHY:
        return True
    if norm in _FALSY:
        return False
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"redirect refused ({code})",
            headers,
            fp,
        )


def _post_json(endpoint: str, payload: dict[str, Any], timeout: float = TIMEOUT_SEC) -> bool:
    """POST JSON payload once with no redirects and a short timeout. Never raises."""
    try:
        safe_url = validate_endpoint(endpoint)
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(body) > MAX_PAYLOAD_BYTES:
            log.debug("telemetry payload exceeded %d bytes; dropped", MAX_PAYLOAD_BYTES)
            return False
        req = urllib.request.Request(
            safe_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"{APP_NAME}/{get_version()}",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            if not (200 <= status < 300):
                log.debug("telemetry send returned HTTP %d", status)
                return False
            return True
    except Exception as exc:  # pragma: no cover - defensive boundary
        log.debug("telemetry send failed: %s", type(exc).__name__)
        return False


def _default_state_dict() -> dict[str, Any]:
    return {
        "install_id": _new_install_id(),
        "enabled": None,
        "endpoint": None,
        "last_heartbeat_at": None,
        "crash_reports_sent": 0,
        "crash_fingerprints": {},
        "crash_timestamps": [],
    }


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".telemetry-", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                with suppress(OSError):
                    os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
            if os.name != "nt":
                with suppress(OSError):
                    os.chmod(path, 0o600)
        except Exception:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise
        return True
    except OSError as exc:
        log.debug("could not persist telemetry state %s: %s", path, type(exc).__name__)
        return False


@dataclass(frozen=True)
class TelemetryStatus:
    enabled: bool
    endpoint: str | None
    install_id: str
    last_heartbeat_at: float | None
    crash_reports_sent: int
    source: str

    def as_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "endpoint": self.endpoint,
            "install_id": self.install_id,
            "last_heartbeat_at": _utc_now_iso(self.last_heartbeat_at) if self.last_heartbeat_at else None,
            "crash_reports_sent": self.crash_reports_sent,
            "source": self.source,
        }


class TelemetryClient:
    """Opt-in telemetry client backed by ``telemetry.json`` in the state directory."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        env: Mapping[str, str] | None = None,
        config_telemetry: Mapping[str, Any] | None = None,
        app: str = APP_NAME,
        version: str | None = None,
        poster: Callable[[str, dict[str, Any], float], bool] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / STATE_FILENAME
        self._env = os.environ if env is None else env
        self._config_telemetry = dict(config_telemetry) if isinstance(config_telemetry, Mapping) else {}
        self.app = app
        self._version = version
        self._poster = _post_json if poster is None else poster
        self._clock = clock
        self._lock = threading.Lock()
        self._hb_failing = False
        self._stop_event = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._state = self._load_state()
        self._enabled, self._endpoint, self._source = self._resolve_settings()

    @property
    def version(self) -> str:
        return self._version if self._version is not None else get_version()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def endpoint(self) -> str | None:
        return self._endpoint

    @property
    def install_id(self) -> str:
        with self._lock:
            return str(self._state["install_id"])

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return _default_state_dict()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _default_state_dict()
        if not isinstance(raw, dict):
            return _default_state_dict()
        state = _default_state_dict()
        if _is_valid_uuid4(raw.get("install_id")):
            state["install_id"] = str(raw["install_id"]).lower()
        if isinstance(raw.get("enabled"), bool):
            state["enabled"] = raw["enabled"]
        if isinstance(raw.get("endpoint"), str) and raw["endpoint"].strip():
            state["endpoint"] = raw["endpoint"].strip()
        last_hb = raw.get("last_heartbeat_at")
        if isinstance(last_hb, (int, float)) and not isinstance(last_hb, bool):
            state["last_heartbeat_at"] = float(last_hb)
        sent = raw.get("crash_reports_sent")
        if isinstance(sent, int) and not isinstance(sent, bool) and sent >= 0:
            state["crash_reports_sent"] = sent
        fps = raw.get("crash_fingerprints")
        if isinstance(fps, dict):
            state["crash_fingerprints"] = {
                str(k): float(v)
                for k, v in fps.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
        ts_list = raw.get("crash_timestamps")
        if isinstance(ts_list, list):
            state["crash_timestamps"] = [
                float(t) for t in ts_list if isinstance(t, (int, float)) and not isinstance(t, bool)
            ]
        return state

    def _save_state_locked(self) -> bool:
        return _atomic_write_json(self.state_path, self._state)

    def _resolve_settings(self) -> tuple[bool, str | None, str]:
        env_flag = _parse_bool_env(self._env.get(ENV_ENABLED))
        env_ep = (self._env.get(ENV_ENDPOINT) or "").strip() or None
        cfg_flag = self._config_telemetry.get("enabled") if isinstance(self._config_telemetry.get("enabled"), bool) else None
        cfg_ep_raw = self._config_telemetry.get("endpoint")
        cfg_ep = cfg_ep_raw.strip() if isinstance(cfg_ep_raw, str) and cfg_ep_raw.strip() else None
        state_flag = self._state.get("enabled") if isinstance(self._state.get("enabled"), bool) else None
        state_ep = self._state.get("endpoint") if isinstance(self._state.get("endpoint"), str) else None

        if env_flag is not None:
            enabled = env_flag
            source = "env"
        elif state_flag is not None:
            enabled = state_flag
            source = "state"
        elif cfg_flag is not None:
            enabled = cfg_flag
            source = "config"
        else:
            enabled = False
            source = "default"

        raw_ep = env_ep or state_ep or cfg_ep
        endpoint: str | None = None
        if raw_ep is not None:
            try:
                endpoint = validate_endpoint(raw_ep)
            except ValueError as exc:
                log.debug("invalid telemetry endpoint ignored: %s", exc)
                endpoint = None

        if not endpoint:
            enabled = False
        return enabled, endpoint, source

    def status(self) -> TelemetryStatus:
        with self._lock:
            last_hb = self._state.get("last_heartbeat_at")
            return TelemetryStatus(
                enabled=self._enabled,
                endpoint=self._endpoint,
                install_id=str(self._state["install_id"]),
                last_heartbeat_at=float(last_hb) if isinstance(last_hb, (int, float)) else None,
                crash_reports_sent=int(self._state.get("crash_reports_sent", 0)),
                source=self._source,
            )

    def ensure_persisted(self) -> None:
        """Persist state file (including random install_id) when opting in or resetting."""
        with self._lock:
            self._save_state_locked()

    def enable(self, endpoint: str) -> TelemetryStatus:
        safe_ep = validate_endpoint(endpoint)
        with self._lock:
            self._state["enabled"] = True
            self._state["endpoint"] = safe_ep
            if not _is_valid_uuid4(self._state.get("install_id")):
                self._state["install_id"] = _new_install_id()
            self._save_state_locked()
        self._enabled, self._endpoint, self._source = self._resolve_settings()
        return self.status()

    def disable(self) -> TelemetryStatus:
        with self._lock:
            self._state["enabled"] = False
            self._save_state_locked()
        self._enabled, self._endpoint, self._source = self._resolve_settings()
        return self.status()

    def reset_id(self) -> str:
        with self._lock:
            new_id = _new_install_id()
            self._state["install_id"] = new_id
            self._save_state_locked()
            return new_id

    def build_heartbeat(self, features: Mapping[str, bool | str] | None = None) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "event": "install_heartbeat",
            "app": self.app,
            "version": self.version,
            "install_id": self.install_id,
            "os": platform.system().lower() or "unknown",
            "arch": platform.machine().lower() or "unknown",
            "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "install_method": detect_install_method(),
            "features": dict(features or {}),
        }

    def build_crash_report(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> dict[str, Any]:
        frames, fingerprint = sanitize_traceback(exc_type, exc_value, exc_tb)
        return {
            "schema_version": SCHEMA_VERSION,
            "event": "crash_report",
            "app": self.app,
            "version": self.version,
            "install_id": self.install_id,
            "os": platform.system().lower() or "unknown",
            "arch": platform.machine().lower() or "unknown",
            "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "install_method": detect_install_method(),
            "fingerprint": fingerprint,
            "exception_type": exc_type.__name__,
            "message": sanitize_text(str(exc_value)),
            "frames": frames,
            "occurred_at": _utc_now_iso(self._clock()),
        }

    def should_send_heartbeat(self, now: float | None = None) -> bool:
        if not self._enabled or not self._endpoint:
            return False
        current = self._clock() if now is None else now
        with self._lock:
            last = self._state.get("last_heartbeat_at")
            if isinstance(last, (int, float)) and current - float(last) < HEARTBEAT_INTERVAL_SEC:
                return False
        return True

    def send_heartbeat(self, features: Mapping[str, bool | str] | None = None) -> bool:
        """Synchronously send a heartbeat if enabled and not sent within 24h."""
        now = self._clock()
        if not self.should_send_heartbeat(now) or not self._endpoint:
            return False
        payload = self.build_heartbeat(features)
        ok = self._poster(self._endpoint, payload, TIMEOUT_SEC)
        if ok:
            with self._lock:
                recovered = self._hb_failing
                self._hb_failing = False
                self._state["last_heartbeat_at"] = now
                self._save_state_locked()
            if recovered:
                log.info("telemetry heartbeat delivery recovered")
        else:
            with self._lock:
                first_failure = not self._hb_failing
                self._hb_failing = True
            if first_failure:
                log.warning("telemetry heartbeat delivery failed; will retry with backoff")
            else:
                log.debug("telemetry heartbeat retry failed")
        return ok

    def send_heartbeat_async(self, features: Mapping[str, bool | str] | None = None) -> threading.Thread | None:
        """Send a heartbeat on a daemon background thread if enabled and due."""
        if not self.should_send_heartbeat():
            return None
        thread = threading.Thread(
            target=self.send_heartbeat,
            args=(features,),
            name="osprey-telemetry-hb",
            daemon=True,
        )
        thread.start()
        return thread

    def start_heartbeat_loop(
        self,
        features: Mapping[str, bool | str] | None = None,
        *,
        initial_backoff: float = HEARTBEAT_RETRY_INITIAL_SEC,
        max_backoff: float = HEARTBEAT_RETRY_MAX_SEC,
    ) -> threading.Thread | None:
        """Start a daemon thread delivering heartbeats with retry backoff and 24h cadence."""
        if not self._enabled or not self._endpoint:
            return None
        snap_features = dict(features) if features is not None else None
        with self._lock:
            if self._hb_thread is not None and self._hb_thread.is_alive():
                return self._hb_thread
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._heartbeat_loop,
                args=(snap_features, initial_backoff, max_backoff),
                name="osprey-telemetry-hb",
                daemon=True,
            )
            self._hb_thread = thread
        thread.start()
        return thread

    def stop(self, timeout: float = 2.0) -> None:
        """Signal the background heartbeat loop to exit and join briefly."""
        self._stop_event.set()
        with self._lock:
            thread = self._hb_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _heartbeat_loop(
        self,
        features: Mapping[str, bool | str] | None,
        initial_backoff: float,
        max_backoff: float,
    ) -> None:
        backoff = max(0.0, initial_backoff)
        cap = max(backoff, max_backoff)
        while not self._stop_event.is_set():
            if not self._enabled or not self._endpoint:
                return
            now = self._clock()
            if self.should_send_heartbeat(now):
                if self.send_heartbeat(features):
                    backoff = max(0.0, initial_backoff)
                    wait_sec = min(HEARTBEAT_INTERVAL_SEC, cap)
                else:
                    wait_sec = backoff
                    backoff = min(cap, backoff * 2.0 if backoff > 0 else cap)
            else:
                with self._lock:
                    last = self._state.get("last_heartbeat_at")
                if isinstance(last, (int, float)):
                    wait_sec = max(1.0, (float(last) + HEARTBEAT_INTERVAL_SEC) - now)
                else:
                    wait_sec = HEARTBEAT_INTERVAL_SEC
                wait_sec = min(wait_sec, cap)
            if self._stop_event.wait(wait_sec):
                return

    def _allow_crash_report(self, fingerprint: str, now: float) -> bool:
        cutoff_day = now - HEARTBEAT_INTERVAL_SEC
        cutoff_fp = now - FINGERPRINT_COOLDOWN_SEC
        with self._lock:
            fps: dict[str, float] = {
                fp: ts for fp, ts in self._state.get("crash_fingerprints", {}).items() if ts > cutoff_fp
            }
            timestamps: list[float] = [ts for ts in self._state.get("crash_timestamps", []) if ts > cutoff_day]
            self._state["crash_fingerprints"] = fps
            self._state["crash_timestamps"] = timestamps
            if fingerprint in fps:
                return False
            if len(timestamps) >= MAX_CRASHES_PER_DAY:
                return False
            fps[fingerprint] = now
            timestamps.append(now)
            self._save_state_locked()
            return True

    def report_exception(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
        *,
        async_send: bool = False,
    ) -> bool:
        """Send a sanitized crash report if enabled and within deduplication/rate limits."""
        if not self._enabled or not self._endpoint:
            return False
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit, GeneratorExit)):
            return False
        payload = self.build_crash_report(exc_type, exc_value, exc_tb)
        now = self._clock()
        if not self._allow_crash_report(str(payload["fingerprint"]), now):
            return False
        endpoint = self._endpoint

        def _deliver() -> bool:
            ok = self._poster(endpoint, payload, TIMEOUT_SEC)
            if ok:
                with self._lock:
                    self._state["crash_reports_sent"] = int(self._state.get("crash_reports_sent", 0)) + 1
                    self._save_state_locked()
            return ok

        if async_send:
            thread = threading.Thread(target=_deliver, name="osprey-telemetry-crash", daemon=True)
            thread.start()
            return True
        return _deliver()

    def build_bug_report(
        self,
        exc: BaseException | None = None,
        *,
        features: Mapping[str, bool | str] | None = None,
        extra_info: Mapping[str, object] | None = None,
    ) -> dict[str, Any]:
        """Build an offline, pre-redacted JSON bundle safe to paste into a GitHub Issue."""
        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "event": "bug_report",
            "app": self.app,
            "version": self.version,
            "generated_at": _utc_now_iso(self._clock()),
            "os": platform.system().lower() or "unknown",
            "arch": platform.machine().lower() or "unknown",
            "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "install_method": detect_install_method(),
            "telemetry_enabled": self._enabled,
            "features": dict(features or {}),
        }
        if exc is not None:
            frames, fingerprint = sanitize_traceback(type(exc), exc, exc.__traceback__)
            report["crash"] = {
                "fingerprint": fingerprint,
                "exception_type": type(exc).__name__,
                "message": sanitize_text(str(exc)),
                "frames": frames,
            }
        if extra_info:
            sanitized_extra: dict[str, object] = {}
            for key, value in extra_info.items():
                safe_key = sanitize_text(str(key), max_bytes=64)
                if isinstance(value, (bool, int, float)) or value is None:
                    sanitized_extra[safe_key] = value
                else:
                    sanitized_extra[safe_key] = sanitize_text(str(value), max_bytes=256)
            report["environment"] = sanitized_extra
        return report


def install_excepthooks(client: TelemetryClient) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Wrap ``sys.excepthook`` and ``threading.excepthook``, chaining cleanly to prior hooks."""
    prev_sys_hook = sys.excepthook
    prev_thread_hook = threading.excepthook

    def _sys_hook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        with suppress(Exception):
            client.report_exception(exc_type, exc_value, exc_tb, async_send=False)
        prev_sys_hook(exc_type, exc_value, exc_tb)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        with suppress(Exception):
            if args.exc_type is not None and args.exc_value is not None:
                client.report_exception(args.exc_type, args.exc_value, args.exc_traceback, async_send=True)
        prev_thread_hook(args)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook
    return prev_sys_hook, prev_thread_hook
