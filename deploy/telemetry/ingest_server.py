#!/usr/bin/env python3
"""Zero-dependency privacy-first telemetry collector for Osprey, raptor-optics, and kestrel.

Security and privacy invariants:
- Binds to 127.0.0.1:8096 by default (intended to sit behind Traefik/Caddy TLS).
- Enforces a 16 KiB body cap (HTTP 413) and strict allow-list schema validation (HTTP 400).
- Applies an in-memory per-IP rate limit (default 60 req/min) and immediately discards the
  IP address. IP addresses, User-Agent strings, and HTTP headers are never logged or written
  to disk.
- Appends validated records to daily-rotated UTC JSONL files: events-YYYY-MM-DD.jsonl.
- Serves GET /v1/latest.json with an in-memory cached GitHub release lookup and counts
  anonymous daily update checks in RAM using a random 32-byte daily salt rotated and wiped
  at UTC midnight. Only aggregate counts are persisted to update-checks-YYYY-MM-DD.json.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final

MAX_BODY_BYTES: Final = 16 * 1024
SCHEMA_VERSION: Final = 1
SERVICE_NAME: Final = "osprey-telemetry"

ALLOWED_EVENTS: Final[frozenset[str]] = frozenset(
    {"install_heartbeat", "crash_report", "user_feedback"}
)
ALLOWED_APPS: Final[frozenset[str]] = frozenset(
    {"osprey", "raptor-optics", "raptor-vision", "kestrel"}
)
APP_REPOS: Final[dict[str, str]] = {
    "osprey": "grayslawson/osprey",
    "raptor-optics": "grayslawson/raptor-optics",
    "raptor-vision": "grayslawson/raptor-vision",
    "kestrel": "grayslawson/kestrel",
}
ALLOWED_FEEDBACK_KINDS: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_-]{2,24}$")
INSTALL_ID_RE: Final = re.compile(r"^[a-fA-F0-9-]{8,64}$")
FINGERPRINT_RE: Final = re.compile(r"^[a-fA-F0-9]{8,64}$")
VERSION_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,47}$")
SAFE_TOKEN_RE: Final = re.compile(r"^[A-Za-z0-9._-]{1,32}$")

FORBIDDEN_KEY_RE: Final = re.compile(
    r"^(?:password|passwd|secret|token|authorization|auth|cookie|set[-_]?cookie|"
    r"credential|credentials|api[_-]?key|access[_-]?key|client[_-]?secret|"
    r"email|account[_-]?name|character[_-]?name|username|user[_-]?agent|"
    r"ip|ip[_-]?address|client[_-]?ip|remote[_-]?addr|hostname|host|"
    r"mac|mac[_-]?address|camera[_-]?name|camera[_-]?ip|rtsp[_-]?url|"
    r"filepath|file[_-]?path|custom[_-]?path|data[_-]?path|presets|"
    r"onvif[_-]?password|local[_-]?vars|locals|env)$",
    re.IGNORECASE,
)

# Redaction patterns for free-text fields (messages, feedback, titles).
_URL_RE: Final = re.compile(r"(?i)\b(?:https?|rtsps?|wss?|ftp)://[^\s\"'<>|;,)}\]]+")
_URI_CREDS_RE: Final = re.compile(r"(?i)(://)[^/\s:@]+(?::[^/\s@]*)?@")
_EMAIL_RE: Final = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_GH_TOKEN_RE: Final = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{16,})\b")
_OPENAI_KEY_RE: Final = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_AUTH_KV_RE: Final = re.compile(
    r"(?i)\b(?:bearer|basic|digest)\s+[A-Za-z0-9._~+/=:-]{6,}"
)
_SECRET_KV_RE: Final = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|"
    r"cookie|authorization|credential(?:s)?)\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)
_HEX_TOKEN_RE: Final = re.compile(r"\b[a-fA-F0-9]{32,}\b")
_MAC_RE: Final = re.compile(
    r"(?i)(?<![0-9a-f])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![0-9a-f])"
    r"|(?<![0-9a-f])[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}(?![0-9a-f])"
)
_IPV6_BRACKETED_RE: Final = re.compile(r"\[([0-9A-Fa-f:]+(?:%[A-Za-z0-9_.-]+)?)\]")
_IPV6_BARE_RE: Final = re.compile(
    r"(?<![A-Za-z0-9_.:/-])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7})(?:%[A-Za-z0-9_.-]+)?(?![A-Za-z0-9_.:-])"
)
_IPV4_RE: Final = re.compile(r"(?<![0-9.])((?:\d{1,3}\.){3}\d{1,3})(?![0-9.])")
_WIN_PATH_RE: Final = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)}\]]+")
_UNIX_PATH_RE: Final = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:home|Users|root|var|opt|etc|tmp|nix|usr|srv|run|app|data|config|mnt|media|proc|sys|lib|lib64|bin|sbin)(?:/[^\s\"'<>|;,)}\]]*)?"
)
_CTRL_CHARS_RE: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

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


def utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def utc_iso(dt: datetime | None = None) -> str:
    current = utc_now() if dt is None else dt.astimezone(timezone.utc)
    return current.isoformat(timespec="seconds").replace("+00:00", "Z")


def _extract_relative_path(raw: str) -> str:
    normalized = raw.replace("\\", "/")
    lower = normalized.lower()
    for marker in _PACKAGE_MARKERS:
        idx = lower.rfind(marker)
        if idx != -1:
            if marker.startswith("/src/"):
                return normalized[idx + len("/src/") :]
            if marker in ("/site-packages/", "/dist-packages/"):
                return normalized[idx + len(marker) :]
            return normalized[idx + 1 :]
    py_idx = normalized.rfind("/lib/python")
    if py_idx != -1:
        rest = normalized[py_idx + len("/lib/python") :]
        ver, sep, tail = rest.partition("/")
        if sep and tail and "." in ver and all(part.isdigit() for part in ver.split(".", 1)):
            return f"stdlib/{tail}"
    name = normalized.rstrip("/").rsplit("/", 1)[-1]
    return f"[path]/{name}" if name else "[path]"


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
    if candidate == "::":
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


def scrub_text(raw: Any, max_len: int = 1024, *, strip_urls: bool = True) -> str:
    """Scrub credentials, tokens, emails, IPs, MACs, URLs, and absolute paths."""
    if not isinstance(raw, str):
        return ""
    safe = _URI_CREDS_RE.sub(r"\1[redacted]@", raw)
    if strip_urls:
        safe = _URL_RE.sub("[url]", safe)
    safe = _EMAIL_RE.sub("[redacted-email]", safe)
    safe = _GH_TOKEN_RE.sub("[redacted-token]", safe)
    safe = _OPENAI_KEY_RE.sub("[redacted-token]", safe)
    safe = _SECRET_KV_RE.sub(r"\1=[redacted]", safe)
    safe = _AUTH_KV_RE.sub("[redacted-auth]", safe)
    safe = _HEX_TOKEN_RE.sub("[redacted-hex]", safe)
    safe = _MAC_RE.sub("[mac]", safe)
    safe = _IPV6_BRACKETED_RE.sub(_redact_ipv6_bracketed, safe)
    safe = _IPV6_BARE_RE.sub(_redact_ipv6_bare, safe)
    safe = _IPV4_RE.sub(_redact_ipv4, safe)
    safe = _WIN_PATH_RE.sub(lambda m: _extract_relative_path(m.group(0)), safe)
    safe = _UNIX_PATH_RE.sub(lambda m: _extract_relative_path(m.group(0)), safe)
    safe = _CTRL_CHARS_RE.sub("", safe).strip()
    return safe[:max_len]


def scrub_frame_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "<unknown>"
    cleaned = raw.strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        return cleaned[:128]
    normalized = cleaned.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        return _extract_relative_path(normalized)[:256]
    return scrub_text(normalized, max_len=256)


def strip_forbidden_keys(value: Any, depth: int = 0) -> Any:
    """Recursively drop sensitive keys and bound nesting depth."""
    if depth > 6:
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return scrub_text(value, max_len=256)
    if isinstance(value, list):
        return [strip_forbidden_keys(item, depth + 1) for item in value[:40]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str) or len(k) > 64:
                continue
            if k in ("__proto__", "constructor", "prototype"):
                continue
            if FORBIDDEN_KEY_RE.match(k):
                continue
            out[k] = strip_forbidden_keys(v, depth + 1)
            if len(out) >= 64:
                break
        return out
    return None


def _clean_token(value: Any, default: str = "unknown") -> str:
    if not isinstance(value, str):
        return default
    cleaned = value.strip()
    if not cleaned:
        return default
    if SAFE_TOKEN_RE.match(cleaned):
        return cleaned
    return default


def validate_event(
    raw: Any,
    *,
    now: datetime | None = None,
) -> tuple[bool, dict[str, Any] | str]:
    """Validate and normalize an incoming telemetry event against the strict allow-list."""
    if not isinstance(raw, dict):
        return False, "Body must be a JSON object"

    schema_ver = raw.get("schema_version", SCHEMA_VERSION)
    if schema_ver != SCHEMA_VERSION or isinstance(schema_ver, bool):
        return False, f"Unsupported schema_version (expected {SCHEMA_VERSION})"

    event = raw.get("event")
    if not isinstance(event, str) or event not in ALLOWED_EVENTS:
        return False, "Unsupported event type"

    app = raw.get("app")
    if not isinstance(app, str) or app not in ALLOWED_APPS:
        return False, "Unsupported app"

    version = raw.get("version")
    if not isinstance(version, str) or not VERSION_RE.match(version.strip()):
        return False, "Invalid version"
    clean_version = version.strip()

    install_id = raw.get("install_id")
    if not isinstance(install_id, str) or not INSTALL_ID_RE.match(install_id.strip()):
        return False, "Invalid install_id"
    clean_install_id = install_id.strip().lower()

    ts = utc_now() if now is None else now.astimezone(timezone.utc)
    received_date = ts.strftime("%Y-%m-%d")

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "event": event,
        "app": app,
        "version": clean_version,
        "install_id": clean_install_id,
        "os": _clean_token(raw.get("os")).lower(),
        "arch": _clean_token(raw.get("arch")).lower(),
        "python": _clean_token(raw.get("python")),
        "install_method": _clean_token(raw.get("install_method")).lower(),
        "received_date": received_date,
        "received_at": utc_iso(ts),
    }

    if raw.get("internal") is True:
        record["internal"] = True

    if event == "install_heartbeat":
        features_raw = raw.get("features")
        if features_raw is None:
            record["features"] = {}
        elif isinstance(features_raw, dict):
            features_clean: dict[str, bool | int | float | str | None] = {}
            for k, v in features_raw.items():
                if not isinstance(k, str) or not SAFE_TOKEN_RE.match(k):
                    continue
                if FORBIDDEN_KEY_RE.match(k):
                    continue
                if isinstance(v, (bool, int, float)) or v is None:
                    features_clean[k] = v
                elif isinstance(v, str):
                    features_clean[k] = scrub_text(v, max_len=64)
                if len(features_clean) >= 64:
                    break
            record["features"] = features_clean
        else:
            return False, "features must be an object"

    elif event == "crash_report":
        fp = raw.get("fingerprint")
        if not isinstance(fp, str) or not FINGERPRINT_RE.match(fp.strip()):
            return False, "Invalid crash fingerprint"
        exc_type = raw.get("exc_type")
        if not isinstance(exc_type, str) or not exc_type.strip():
            exc_type = raw.get("exception_type")
        if not isinstance(exc_type, str) or not exc_type.strip():
            return False, "Missing exc_type"
        clean_exc = scrub_text(exc_type, max_len=128)
        if not clean_exc:
            return False, "Invalid exc_type"

        frames_raw = raw.get("frames")
        frames_clean: list[dict[str, Any]] = []
        if frames_raw is not None:
            if not isinstance(frames_raw, list):
                return False, "frames must be a list"
            for fr in frames_raw[-40:]:
                if not isinstance(fr, dict):
                    continue
                line_val = fr.get("line", 0)
                if isinstance(line_val, bool) or not isinstance(line_val, int) or line_val < 0:
                    line_val = 0
                frames_clean.append(
                    {
                        "file": scrub_frame_path(fr.get("file")),
                        "line": line_val,
                        "func": scrub_text(fr.get("func", ""), max_len=128),
                    }
                )

        record["fingerprint"] = fp.strip().lower()
        record["exc_type"] = clean_exc
        record["message"] = scrub_text(raw.get("message", ""), max_len=1024)
        record["frames"] = frames_clean
        occurred = raw.get("occurred_at")
        if isinstance(occurred, str) and len(occurred) <= 40:
            record["occurred_at"] = scrub_text(occurred, max_len=40)

    elif event == "user_feedback":
        kind_raw = raw.get("feedback_kind", raw.get("kind", "bug"))
        kind = str(kind_raw).strip().lower() if isinstance(kind_raw, str) else "bug"
        clean_kind = kind if ALLOWED_FEEDBACK_KINDS.match(kind) else "bug"
        title = scrub_text(raw.get("title", ""), max_len=200)
        description = scrub_text(raw.get("description", ""), max_len=4000)
        if not title and not description:
            return False, "user_feedback requires title or description"
        record["feedback_kind"] = clean_kind
        record["title"] = title or "Untitled feedback"
        record["description"] = description
        if isinstance(raw.get("component"), str) and raw["component"].strip():
            record["component"] = scrub_text(raw["component"], max_len=80)
        if isinstance(raw.get("repro_summary"), str) and raw["repro_summary"].strip():
            record["repro_summary"] = scrub_text(raw["repro_summary"], max_len=1000)

    return True, record


class InMemoryRateLimiter:
    """Thread-safe sliding-window per-IP rate limiter. IPs remain strictly in RAM."""

    def __init__(self, max_per_minute: int = 60, window_sec: float = 60.0) -> None:
        self.max_per_minute = max(1, int(max_per_minute))
        self.window_sec = float(window_sec)
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}
        self._last_gc = time.monotonic()

    def allow(self, key: str, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else now_mono
        cutoff = now - self.window_sec
        with self._lock:
            if now - self._last_gc >= 60.0:
                stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                for k in stale:
                    del self._buckets[k]
                self._last_gc = now
            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_per_minute:
                return False
            dq.append(now)
            return True


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_gh_token(env: Mapping[str, str] | None = None) -> str:
    """Read token from OSPREY_GH_TOKEN, OSPREY_GH_TOKEN_FILE, or systemd gh-token credential."""
    source = os.environ if env is None else env
    direct = (source.get("OSPREY_GH_TOKEN") or "").strip()
    if direct:
        return direct
    file_path = (source.get("OSPREY_GH_TOKEN_FILE") or "").strip()
    if not file_path:
        cred_dir = (source.get("CREDENTIALS_DIRECTORY") or "").strip()
        if cred_dir:
            file_path = str(Path(cred_dir) / "gh-token")
    if not file_path:
        return ""
    try:
        return Path(file_path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def default_fetch_latest_release(app: str, url: str | None = None) -> dict[str, Any]:
    """Fetch latest GitHub release metadata for an app (stdlib urllib only)."""
    repo = APP_REPOS.get(app, APP_REPOS["osprey"])
    target = url or f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        target,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "osprey-telemetry-collector",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid release response")
    tag = str(data.get("tag_name") or "").strip()
    version = tag.lstrip("v") if tag else "0.0.0"
    return {
        "app": app,
        "repo": repo,
        "version": version,
        "tag_name": tag or f"v{version}",
        "html_url": str(data.get("html_url") or f"https://github.com/{repo}/releases"),
        "published_at": data.get("published_at") if isinstance(data.get("published_at"), str) else None,
        "prerelease": bool(data.get("prerelease", False)),
    }


def forward_feedback_to_github(
    record: Mapping[str, Any],
    *,
    gh_token: str,
    gh_repo: str | None = None,
    opener: Callable[..., Any] | None = None,
) -> bool:
    """Open a PII-scrubbed GitHub issue labelled user-feedback. Never raises."""
    if not gh_token:
        return False
    app = str(record.get("app") or "osprey")
    repo = gh_repo or APP_REPOS.get(app, APP_REPOS["osprey"])
    kind = scrub_text(str(record.get("feedback_kind") or "bug"), max_len=24) or "bug"
    title = scrub_text(str(record.get("title") or "Untitled feedback"), max_len=120) or "Untitled feedback"
    desc = scrub_text(str(record.get("description") or ""), max_len=2000)
    component = scrub_text(str(record.get("component") or ""), max_len=80)
    repro = scrub_text(str(record.get("repro_summary") or ""), max_len=500)

    lines = [
        f"Submitted via opt-in `{app}` user feedback (scrubbed, no install_id or IP retained).",
        "",
        f"- **App:** `{app}`",
        f"- **Kind:** `{kind}`",
        f"- **Version:** `{scrub_text(str(record.get('version') or 'unknown'), max_len=48)}`",
        f"- **OS/Arch:** `{scrub_text(str(record.get('os') or 'unknown'), max_len=32)}` / `{scrub_text(str(record.get('arch') or 'unknown'), max_len=32)}`",
    ]
    if component:
        lines.append(f"- **Component:** `{component}`")
    lines.extend(["", "### Description", desc or "_(no description provided)_"])
    if repro:
        lines.extend(["", "### Repro Summary", repro])

    body = json.dumps(
        {
            "title": f"[user-feedback/{kind}] {title}",
            "body": "\n".join(lines),
            "labels": ["user-feedback"],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues",
        data=body,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {gh_token}",
            "Content-Type": "application/json",
            "User-Agent": "osprey-telemetry-collector",
        },
        method="POST",
    )
    open_fn = urllib.request.urlopen if opener is None else opener
    try:
        with open_fn(req, timeout=5.0) as resp:
            status = int(getattr(resp, "status", 200))
            if 200 <= status < 300:
                return True
            sys.stderr.write(f"[{SERVICE_NAME}] GitHub feedback forwarding failed: HTTP {status}\n")
            return False
    except urllib.error.HTTPError as exc:
        sys.stderr.write(f"[{SERVICE_NAME}] GitHub feedback forwarding failed: HTTP {exc.code}\n")
        return False
    except Exception:
        sys.stderr.write(f"[{SERVICE_NAME}] GitHub feedback forwarding failed\n")
        return False


class UpdateCheckTracker:
    """Tracks anonymous daily update checks in RAM with a daily random 32-byte salt."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self._lock = threading.Lock()
        self._date: str = ""
        self._salt: bytes = b""
        self._seen_hashes: set[bytes] = set()
        self._total_checks = 0
        self._by_app: dict[str, int] = {}
        self._by_version: dict[str, int] = {}
        self._by_os: dict[str, int] = {}

    def _rotate_if_needed(self, date_str: str) -> None:
        if self._date == date_str:
            return
        self._date = date_str
        # Wipe previous day's salt and seen hashes completely at UTC midnight.
        self._salt = secrets.token_bytes(32)
        self._seen_hashes = set()
        self._total_checks = 0
        self._by_app = {}
        self._by_version = {}
        self._by_os = {}
        existing_path = self.data_dir / f"update-checks-{date_str}.json"
        if existing_path.is_file():
            try:
                loaded = json.loads(existing_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._total_checks = int(loaded.get("total_checks", 0))
                    if isinstance(loaded.get("by_app"), dict):
                        self._by_app = {str(k): int(v) for k, v in loaded["by_app"].items() if isinstance(v, int)}
                    if isinstance(loaded.get("by_version"), dict):
                        self._by_version = {str(k): int(v) for k, v in loaded["by_version"].items() if isinstance(v, int)}
                    if isinstance(loaded.get("by_os"), dict):
                        self._by_os = {str(k): int(v) for k, v in loaded["by_os"].items() if isinstance(v, int)}
            except Exception:
                pass

    def record(
        self,
        *,
        client_ip: str,
        app: str,
        client_version: str = "",
        client_os: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = utc_now() if now is None else now.astimezone(timezone.utc)
        date_str = ts.strftime("%Y-%m-%d")
        with self._lock:
            self._rotate_if_needed(date_str)
            self._total_checks += 1
            digest = hmac.new(self._salt, client_ip.encode("utf-8"), hashlib.sha256).digest()
            self._seen_hashes.add(digest)
            if app in ALLOWED_APPS:
                self._by_app[app] = self._by_app.get(app, 0) + 1
            if client_version and VERSION_RE.match(client_version) and len(self._by_version) < 50:
                self._by_version[client_version] = self._by_version.get(client_version, 0) + 1
            clean_os = _clean_token(client_os, default="").lower()
            if clean_os and len(self._by_os) < 20:
                self._by_os[clean_os] = self._by_os.get(clean_os, 0) + 1
            snapshot: dict[str, Any] = {
                "date": date_str,
                "total_checks": self._total_checks,
                "approx_unique_ips": len(self._seen_hashes),
                "by_app": dict(sorted(self._by_app.items())),
                "by_version": dict(sorted(self._by_version.items())),
                "by_os": dict(sorted(self._by_os.items())),
            }
            _atomic_write_json(self.data_dir / f"update-checks-{date_str}.json", snapshot)
            return snapshot


class CollectorState:
    """Shared state backing the ingest HTTP server."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        max_rpm: int = 60,
        trust_proxy: bool = False,
        latest_cache_sec: float = 900.0,
        latest_url: str | None = None,
        latest_fetcher: Callable[[str, str | None], dict[str, Any]] | None = None,
        gh_token: str = "",
        gh_repo: str | None = None,
        gh_max_per_hour: int = 5,
        feedback_sender: Callable[..., bool] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.rate_limiter = InMemoryRateLimiter(max_per_minute=max_rpm)
        self.feedback_limiter = InMemoryRateLimiter(max_per_minute=max(1, gh_max_per_hour), window_sec=3600.0)
        self.trust_proxy = trust_proxy
        self.latest_cache_sec = max(1.0, float(latest_cache_sec))
        self.latest_url = latest_url
        self.latest_fetcher = default_fetch_latest_release if latest_fetcher is None else latest_fetcher
        self.gh_token = gh_token
        self.gh_repo = gh_repo
        self.feedback_sender = forward_feedback_to_github if feedback_sender is None else feedback_sender
        self.clock = clock
        self.update_tracker = UpdateCheckTracker(self.data_dir)
        self._write_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._latest_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def append_event(self, record: Mapping[str, Any]) -> Path:
        date_str = str(record["received_date"])
        target = self.data_dir / f"events-{date_str}.jsonl"
        line = json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"
        with self._write_lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
        return target

    def get_latest(self, app: str) -> dict[str, Any]:
        target_app = app if app in ALLOWED_APPS else "osprey"
        now_mono = time.monotonic()
        with self._cache_lock:
            cached = self._latest_cache.get(target_app)
            if cached is not None and (now_mono - cached[0]) < self.latest_cache_sec:
                return dict(cached[1])
        try:
            fresh = self.latest_fetcher(target_app, self.latest_url)
            fresh["fetched_at"] = utc_iso(self.clock())
            with self._cache_lock:
                self._latest_cache[target_app] = (now_mono, fresh)
            return dict(fresh)
        except Exception:
            with self._cache_lock:
                stale = self._latest_cache.get(target_app)
                if stale is not None:
                    out = dict(stale[1])
                    out["stale"] = True
                    return out
            repo = APP_REPOS.get(target_app, APP_REPOS["osprey"])
            return {
                "app": target_app,
                "repo": repo,
                "version": "unknown",
                "tag_name": "",
                "html_url": f"https://github.com/{repo}/releases",
                "published_at": None,
                "prerelease": False,
                "unavailable": True,
            }


def _client_ip_for_ratelimit(handler: BaseHTTPRequestHandler, trust_proxy: bool) -> str:
    """Return client IP solely for RAM rate-limiting / daily-salted dedup. Never persisted."""
    if trust_proxy:
        xff = handler.headers.get("X-Forwarded-For", "")
        if xff:
            first = xff.split(",", 1)[0].strip()
            if first:
                return first
    addr = handler.client_address
    return str(addr[0]) if addr else "unknown"


def make_handler(state: CollectorState) -> type[BaseHTTPRequestHandler]:
    class TelemetryHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = SERVICE_NAME

        def log_message(self, format: str, *args: Any) -> None:
            # Never log client IPs, headers, or payload contents.
            return

        def _send_json(
            self,
            status: int,
            payload: Mapping[str, Any],
            *,
            cache_control: str = "no-store",
            head_only: bool = False,
        ) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self.wfile.write(body)

        def _read_body_capped(self) -> tuple[bytes | None, int | None]:
            cl_raw = self.headers.get("Content-Length")
            if cl_raw is not None:
                try:
                    content_length = int(cl_raw.strip())
                except ValueError:
                    return None, 400
                if content_length < 0:
                    return None, 400
                if content_length > MAX_BODY_BYTES:
                    return None, 413
                data = self.rfile.read(content_length)
                if len(data) > MAX_BODY_BYTES:
                    return None, 413
                return data, None

            # Reject unbounded chunked bodies cleanly if no Content-Length is supplied.
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                buf = bytearray()
                while True:
                    line = self.rfile.readline(256)
                    if not line:
                        return None, 400
                    size_str = line.split(b";", 1)[0].strip()
                    try:
                        chunk_size = int(size_str, 16)
                    except ValueError:
                        return None, 400
                    if chunk_size == 0:
                        self.rfile.readline(256)
                        break
                    if len(buf) + chunk_size > MAX_BODY_BYTES:
                        return None, 413
                    chunk = self.rfile.read(chunk_size)
                    buf.extend(chunk)
                    self.rfile.read(2)  # trailing CRLF
                return bytes(buf), None
            return b"", None

        def do_HEAD(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/health":
                self._send_json(
                    200,
                    {"ok": True, "service": SERVICE_NAME, "schema_version": SCHEMA_VERSION},
                    head_only=True,
                )
                return
            if parsed.path == "/v1/latest.json":
                params = urllib.parse.parse_qs(parsed.query)
                app = (params.get("app", ["osprey"])[0] or "osprey").strip().lower()
                if app not in ALLOWED_APPS:
                    self._send_json(400, {"ok": False, "error": "Unsupported app"}, head_only=True)
                    return
                latest = state.get_latest(app)
                self._send_json(200, latest, cache_control="public, max-age=300", head_only=True)
                return
            self._send_json(404, {"ok": False, "error": "Not found"}, head_only=True)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/health":
                self._send_json(
                    200,
                    {"ok": True, "service": SERVICE_NAME, "schema_version": SCHEMA_VERSION},
                )
                return
            if parsed.path == "/v1/latest.json":
                client_ip = _client_ip_for_ratelimit(self, state.trust_proxy)
                if not state.rate_limiter.allow(client_ip):
                    del client_ip
                    self._send_json(429, {"ok": False, "error": "Rate limit exceeded"})
                    return
                params = urllib.parse.parse_qs(parsed.query)
                app = (params.get("app", ["osprey"])[0] or "osprey").strip().lower()
                if app not in ALLOWED_APPS:
                    del client_ip
                    self._send_json(400, {"ok": False, "error": "Unsupported app"})
                    return
                nocount = (params.get("nocount", ["0"])[0] or "0").strip().lower() in ("1", "true", "yes")
                if not nocount:
                    client_version = (params.get("v", [""])[0] or "").strip()
                    client_os = (params.get("os", [""])[0] or "").strip()
                    state.update_tracker.record(
                        client_ip=client_ip,
                        app=app,
                        client_version=client_version,
                        client_os=client_os,
                        now=state.clock(),
                    )
                # Explicitly drop IP reference before returning.
                del client_ip
                latest = state.get_latest(app)
                self._send_json(200, latest, cache_control="public, max-age=300")
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/v1/events":
                self._send_json(404, {"ok": False, "error": "Not found"})
                return

            client_ip = _client_ip_for_ratelimit(self, state.trust_proxy)
            if not state.rate_limiter.allow(client_ip):
                del client_ip
                self._send_json(429, {"ok": False, "error": "Rate limit exceeded"})
                return

            body_bytes, err_status = self._read_body_capped()
            if err_status is not None or body_bytes is None:
                del client_ip
                msg = "Payload too large (max 16 KiB)" if err_status == 413 else "Invalid request body"
                self._send_json(err_status or 400, {"ok": False, "error": msg})
                return

            try:
                raw_obj = json.loads(body_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                del client_ip
                self._send_json(400, {"ok": False, "error": "Malformed JSON"})
                return

            ok, result = validate_event(raw_obj, now=state.clock())
            if not ok or not isinstance(result, dict):
                del client_ip
                self._send_json(400, {"ok": False, "error": str(result)})
                return

            state.append_event(result)

            if result["event"] == "user_feedback" and state.gh_token:
                if state.feedback_limiter.allow(client_ip):
                    record_copy = dict(result)
                    threading.Thread(
                        target=state.feedback_sender,
                        kwargs={
                            "record": record_copy,
                            "gh_token": state.gh_token,
                            "gh_repo": state.gh_repo,
                        },
                        daemon=True,
                    ).start()
            # Discard IP immediately after in-memory rate-limit check.
            del client_ip

            self._send_json(
                202,
                {
                    "ok": True,
                    "event": result["event"],
                    "received_date": result["received_date"],
                },
            )

    return TelemetryHandler


def create_server(host: str, port: int, state: CollectorState) -> ThreadingHTTPServer:
    handler_cls = make_handler(state)
    return ThreadingHTTPServer((host, port), handler_cls)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Osprey self-hosted telemetry ingest collector")
    parser.add_argument("--host", default=os.environ.get("OSPREY_TELEMETRY_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("OSPREY_TELEMETRY_PORT", "8096")))
    parser.add_argument("--data-dir", default=os.environ.get("OSPREY_TELEMETRY_DIR", "./telemetry-data"))
    parser.add_argument("--rpm", type=int, default=int(os.environ.get("OSPREY_TELEMETRY_RPM", "60")))
    parser.add_argument(
        "--trust-proxy",
        action="store_true",
        default=os.environ.get("OSPREY_TRUST_PROXY", "0").strip() in ("1", "true", "yes"),
    )
    parser.add_argument(
        "--latest-cache-sec",
        type=float,
        default=float(os.environ.get("OSPREY_LATEST_CACHE_SEC", "900")),
    )
    parser.add_argument("--latest-url", default=os.environ.get("OSPREY_LATEST_URL") or None)
    parser.add_argument("--gh-repo", default=os.environ.get("OSPREY_GH_REPO") or None)
    parser.add_argument(
        "--gh-max-per-hour",
        type=int,
        default=int(os.environ.get("OSPREY_GH_MAX_PER_HOUR", "5")),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    state = CollectorState(
        args.data_dir,
        max_rpm=args.rpm,
        trust_proxy=args.trust_proxy,
        latest_cache_sec=args.latest_cache_sec,
        latest_url=args.latest_url,
        gh_token=read_gh_token(),
        gh_repo=args.gh_repo,
        gh_max_per_hour=args.gh_max_per_hour,
    )
    server = create_server(args.host, args.port, state)
    sys.stderr.write(
        f"[{SERVICE_NAME}] listening on http://{args.host}:{args.port} (data_dir={state.data_dir})\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
