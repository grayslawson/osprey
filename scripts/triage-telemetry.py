#!/usr/bin/env python3
"""Zero-dependency telemetry triage CLI and GitHub issue sync for Osprey.

Scans daily JSONL event files (events-YYYY-MM-DD.jsonl) over a rolling window
(default 168h / 7 days), aggregates crash fingerprints across osprey,
raptor-optics (and legacy raptor-vision), and kestrel, and optionally opens/updates deduplicated GitHub
issues labelled `telemetry-auto` with `<!-- telemetry-fp: <sha256> -->` markers.

Usage:
  python scripts/triage-telemetry.py --dir /var/lib/osprey-telemetry [--json]
  python scripts/triage-telemetry.py --dir /var/lib/osprey-telemetry --sync-github [--dry-run]
  cat events.jsonl | python scripts/triage-telemetry.py --window-hours 168 --json
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final

TRIAGE_LABEL: Final = "telemetry-auto"
DEFAULT_WINDOW_HOURS: Final = 168
DEFAULT_CRASH_MIN: Final = 3
DEFAULT_MAX_NEW_PER_RUN: Final = 5
DEFAULT_MIN_INSTALLS: Final = 1

APP_REPOS: Final[dict[str, str]] = {
    "osprey": "grayslawson/osprey",
    "raptor-optics": "grayslawson/raptor-optics",
    "raptor-vision": "grayslawson/raptor-vision",
    "kestrel": "grayslawson/kestrel",
}

EVENTS_FILE_RE: Final = re.compile(r"^events-\d{4}-\d{2}-\d{2}\.jsonl$")
MARKER_RE: Final = re.compile(r"<!--\s*telemetry-fp:\s*([a-f0-9]{64})\s*-->")

_URL_RE: Final = re.compile(r"(?i)\b(?:https?|rtsps?|wss?|ftp)://[^\s\"'<>|;,)}\]]+")
_EMAIL_RE: Final = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_GH_TOKEN_RE: Final = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{16,})\b")
_OPENAI_KEY_RE: Final = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_SECRET_KV_RE: Final = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|"
    r"cookie|authorization|credential(?:s)?)\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)
_AUTH_RE: Final = re.compile(r"(?i)\b(?:bearer|basic|digest)\s+[A-Za-z0-9._~+/=:-]{6,}")
_UUID_RE: Final = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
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
_CTRL_RE: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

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


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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
    py_lib = re.search(r"/lib/python\d+\.\d+/(.+)$", normalized)
    if py_lib:
        return f"stdlib/{py_lib.group(1)}"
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


def scrub_public_text(raw: Any, max_len: int = 200) -> str:
    """Scrub URLs, emails, tokens, UUIDs, IPs, MACs, and paths before public GitHub issues."""
    if not isinstance(raw, str):
        return ""
    safe = _URL_RE.sub("[url]", raw)
    safe = _EMAIL_RE.sub("[redacted-email]", safe)
    safe = _GH_TOKEN_RE.sub("[redacted-token]", safe)
    safe = _OPENAI_KEY_RE.sub("[redacted-token]", safe)
    safe = _SECRET_KV_RE.sub(r"\1=[redacted]", safe)
    safe = _AUTH_RE.sub("[redacted-auth]", safe)
    safe = _UUID_RE.sub("[redacted-id]", safe)
    safe = _HEX_TOKEN_RE.sub("[redacted-hex]", safe)
    safe = _MAC_RE.sub("[mac]", safe)
    safe = _IPV6_BRACKETED_RE.sub(_redact_ipv6_bracketed, safe)
    safe = _IPV6_BARE_RE.sub(_redact_ipv6_bare, safe)
    safe = _IPV4_RE.sub(_redact_ipv4, safe)
    safe = _WIN_PATH_RE.sub(lambda m: _extract_relative_path(m.group(0)), safe)
    safe = _UNIX_PATH_RE.sub(lambda m: _extract_relative_path(m.group(0)), safe)
    safe = _CTRL_RE.sub("", safe)
    safe = re.sub(r"\s+", " ", safe).strip()
    return safe[:max_len]


def scrub_frame_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "<unknown>"
    cleaned = raw.strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        return cleaned[:128]
    normalized = cleaned.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        return _extract_relative_path(normalized)[:200]
    return scrub_public_text(normalized, max_len=200)


def normalize_message_key(message: Any) -> str:
    scrubbed = scrub_public_text(message, max_len=300)
    return re.sub(r"\b\d+(?:\.\d+)?\b", "<n>", scrubbed)[:160]


def triage_fingerprint(app: str, raw_fingerprint: str) -> str:
    """Stable SHA-256 marker key scoped to app + crash fingerprint."""
    return hashlib.sha256(f"{app}::{raw_fingerprint.lower()}".encode("utf-8")).hexdigest()


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip().lower()


def read_gh_token(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    for key in ("OSPREY_GH_TOKEN", "OSPREY_GITHUB_TOKEN", "GITHUB_TOKEN"):
        val = (source.get(key) or "").strip()
        if val:
            return val
    for key in ("OSPREY_GH_TOKEN_FILE", "OSPREY_GITHUB_TOKEN_FILE"):
        p = (source.get(key) or "").strip()
        if p:
            try:
                return Path(p).read_text(encoding="utf-8").strip()
            except OSError:
                pass
    cred_dir = (source.get("CREDENTIALS_DIRECTORY") or "").strip()
    if cred_dir:
        try:
            return (Path(cred_dir) / "gh-token").read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return ""


def parse_jsonl_text(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def load_recent_events(data_dir: Path, *, window_hours: int = DEFAULT_WINDOW_HOURS, now: datetime | None = None) -> list[dict[str, Any]]:
    if not data_dir.is_dir():
        return []
    current = utc_now() if now is None else now.astimezone(timezone.utc)
    cutoff_day = (current - timedelta(hours=window_hours + 24)).strftime("%Y-%m-%d") if window_hours > 0 else ""
    events: list[dict[str, Any]] = []
    for path in sorted(data_dir.iterdir()):
        if not path.is_file() or not EVENTS_FILE_RE.match(path.name):
            continue
        day = path.name[len("events-") : len("events-") + 10]
        if cutoff_day and day < cutoff_day:
            continue
        try:
            events.extend(parse_jsonl_text(path.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return events


def plan_triage_issues(
    events: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    window_hours: int = DEFAULT_WINDOW_HOURS,
    crash_min: int = DEFAULT_CRASH_MIN,
    min_installs: int = DEFAULT_MIN_INSTALLS,
) -> list[dict[str, Any]]:
    """Aggregate crash reports in the rolling window and return threshold-crossing candidates."""
    current = utc_now() if now is None else now.astimezone(timezone.utc)
    cutoff = current - timedelta(hours=max(1, window_hours))
    future_limit = current + timedelta(minutes=5)
    min_count = max(1, crash_min)
    min_k = max(1, min_installs)

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for ev in events:
        if not isinstance(ev, Mapping) or ev.get("internal") is True:
            continue
        if ev.get("event") != "crash_report":
            continue
        app = str(ev.get("app") or "").strip().lower()
        if app not in APP_REPOS:
            continue
        ts = _parse_iso(ev.get("received_at") or ev.get("occurred_at"))
        if ts is not None and (ts < cutoff or ts > future_limit):
            continue
        raw_fp = str(ev.get("fingerprint") or "").strip().lower()
        if not raw_fp:
            continue
        exc_type = scrub_public_text(ev.get("exc_type") or ev.get("exception_type") or "Exception", max_len=128) or "Exception"
        raw_msg = str(ev.get("message") or "")
        scrubbed_msg = scrub_public_text(raw_msg, max_len=240)
        install_id = str(ev.get("install_id") or "")
        version = scrub_public_text(ev.get("version") or "unknown", max_len=48)
        ts_iso = utc_iso(ts) if ts is not None else utc_iso(current)

        g = groups.get((app, raw_fp))
        if g is None:
            fp_hash = triage_fingerprint(app, raw_fp)
            msg_summary = scrub_public_text(normalize_message_key(raw_msg), max_len=100)
            title = f"[telemetry] {app}: {exc_type}"
            if msg_summary:
                title = f"{title} — {msg_summary}"
            g = {
                "app": app,
                "repo": APP_REPOS[app],
                "raw_fingerprint": raw_fp,
                "fingerprint": fp_hash,
                "marker": f"<!-- telemetry-fp: {fp_hash} -->",
                "exc_type": exc_type,
                "message_sample": scrubbed_msg,
                "title": title[:200],
                "frames": [],
                "count": 0,
                "installs": set(),
                "versions": set(),
                "first_seen": ts_iso,
                "last_seen": ts_iso,
            }
            groups[(app, raw_fp)] = g

        g["count"] += 1
        if install_id:
            g["installs"].add(install_id)
        if version:
            g["versions"].add(version)
        if ts_iso < g["first_seen"]:
            g["first_seen"] = ts_iso
        if ts_iso >= g["last_seen"]:
            g["last_seen"] = ts_iso
            if scrubbed_msg:
                g["message_sample"] = scrubbed_msg
            raw_frames = ev.get("frames")
            if isinstance(raw_frames, list) and raw_frames:
                clean_frames: list[dict[str, Any]] = []
                for fr in raw_frames[-15:]:
                    if not isinstance(fr, dict):
                        continue
                    line_val = fr.get("line", 0)
                    if isinstance(line_val, bool) or not isinstance(line_val, int) or line_val < 0:
                        line_val = 0
                    clean_frames.append(
                        {
                            "file": scrub_frame_path(fr.get("file")),
                            "line": line_val,
                            "func": scrub_public_text(fr.get("func") or "", max_len=100),
                        }
                    )
                if clean_frames:
                    g["frames"] = clean_frames

    candidates: list[dict[str, Any]] = []
    for g in groups.values():
        install_count = len(g["installs"])
        if g["count"] >= min_count and install_count >= min_k:
            # Never emit install_id values downstream.
            candidates.append(
                {
                    "app": g["app"],
                    "repo": g["repo"],
                    "fingerprint": g["fingerprint"],
                    "marker": g["marker"],
                    "exc_type": g["exc_type"],
                    "message_sample": g["message_sample"],
                    "title": g["title"],
                    "frames": g["frames"],
                    "count": g["count"],
                    "install_count": install_count,
                    "versions": sorted(g["versions"]),
                    "first_seen": g["first_seen"],
                    "last_seen": g["last_seen"],
                }
            )
    candidates.sort(key=lambda c: (-int(c["count"]), str(c["app"]), str(c["fingerprint"])))
    return candidates


def render_issue_body(
    candidate: Mapping[str, Any],
    *,
    window_hours: int = DEFAULT_WINDOW_HOURS,
    dashboard_url: str = "",
) -> str:
    """Render a PII-scrubbed GitHub issue body (never includes install_id, IPs, URLs, or secrets)."""
    versions = ", ".join(f"`{scrub_public_text(v, max_len=48)}`" for v in candidate.get("versions", [])) or "unknown"
    lines = [
        "Automatically opened by Osprey telemetry triage. Counts are updated in place when this crash recurs. "
        "No `install_id`, IP addresses, raw URLs, credentials, or local filesystem paths are included.",
        "",
        f"- **App:** `{scrub_public_text(candidate.get('app'), max_len=32)}`",
        f"- **Exception:** `{scrub_public_text(candidate.get('exc_type'), max_len=128)}`",
        f"- **Occurrences (last {window_hours}h):** {int(candidate.get('count', 0))}",
        f"- **Affected installs:** {int(candidate.get('install_count', 0))}",
        f"- **Affected versions:** {versions}",
        f"- **First seen:** {scrub_public_text(candidate.get('first_seen'), max_len=40)}",
        f"- **Last seen:** {scrub_public_text(candidate.get('last_seen'), max_len=40)}",
    ]
    msg = scrub_public_text(candidate.get("message_sample") or "", max_len=240)
    if msg:
        lines.extend(["", "### Scrubbed Error Message", "", f"```\n{msg}\n```"])
    frames = candidate.get("frames") or []
    if frames:
        lines.extend(["", "### Traceback Frames (relative paths only)", "", "```text"])
        for fr in frames:
            if not isinstance(fr, Mapping):
                continue
            f_path = scrub_frame_path(fr.get("file"))
            f_line = int(fr.get("line", 0)) if isinstance(fr.get("line"), int) else 0
            f_func = scrub_public_text(fr.get("func") or "", max_len=100)
            lines.append(f"  {f_path}:{f_line} in {f_func}")
        lines.append("```")
    if dashboard_url and dashboard_url.startswith("https://"):
        lines.extend(["", f"Dashboard: {dashboard_url}"])
    lines.extend(["", str(candidate["marker"])])
    return "\n".join(lines)


def _atomic_write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _default_github_request(
    method: str,
    url: str,
    token: str,
    payload: Mapping[str, Any] | None = None,
) -> tuple[int, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "osprey-telemetry-triage",
    }
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8")
            return status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(body) if body else None
        except json.JSONDecodeError:
            parsed = None
        return exc.code, parsed


GitHubRequestFn = Callable[[str, str, str, Mapping[str, Any] | None], tuple[int, Any]]


def sync_triage_issues(
    *,
    events: Iterable[Mapping[str, Any]],
    state_path: Path | None = None,
    gh_token: str = "",
    window_hours: int = DEFAULT_WINDOW_HOURS,
    crash_min: int = DEFAULT_CRASH_MIN,
    min_installs: int = DEFAULT_MIN_INSTALLS,
    max_new_per_run: int = DEFAULT_MAX_NEW_PER_RUN,
    dashboard_url: str = "",
    dry_run: bool = False,
    github_request: GitHubRequestFn | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create/update/reopen deduplicated telemetry-auto issues across target repos."""
    current = utc_now() if now is None else now.astimezone(timezone.utc)
    candidates = plan_triage_issues(
        events,
        now=current,
        window_hours=window_hours,
        crash_min=crash_min,
        min_installs=min_installs,
    )
    last_run: dict[str, Any] = {
        "at": utc_iso(current),
        "window_hours": window_hours,
        "candidates": len(candidates),
        "created": 0,
        "updated": 0,
        "reopened": 0,
        "skipped_closed": 0,
        "capped": 0,
        "failed": 0,
        "error": None,
    }
    open_issues_state: list[dict[str, Any]] = []
    req_fn = _default_github_request if github_request is None else github_request

    def _save_state() -> None:
        if state_path is None:
            return
        state_obj = {
            "schema_version": 1,
            "updated_at": utc_iso(current),
            "window_hours": window_hours,
            "repos": list(APP_REPOS.values()),
            "open_issues": open_issues_state,
            "last_run": last_run,
        }
        try:
            _atomic_write_json(state_path, state_obj)
        except OSError as exc:
            sys.stderr.write(f"[triage] failed writing state file: {type(exc).__name__}\n")

    if dry_run:
        for cand in candidates:
            open_issues_state.append(
                {
                    "app": cand["app"],
                    "repo": cand["repo"],
                    "number": None,
                    "url": None,
                    "title": cand["title"],
                    "state": "planned",
                    "fingerprint": cand["fingerprint"],
                    "exc_type": cand["exc_type"],
                    "count": cand["count"],
                    "install_count": cand["install_count"],
                    "versions": cand["versions"],
                    "first_seen": cand["first_seen"],
                    "last_seen": cand["last_seen"],
                }
            )
        return {"ok": True, "dry_run": True, "open_issues": open_issues_state, "last_run": last_run}

    if not gh_token:
        last_run["error"] = "missing GitHub token"
        _save_state()
        return {"ok": False, "skipped": True, "open_issues": open_issues_state, "last_run": last_run}

    by_repo: dict[str, list[dict[str, Any]]] = {}
    for cand in candidates:
        by_repo.setdefault(str(cand["repo"]), []).append(cand)

    new_created_total = 0
    errors: list[str] = []

    for repo, repo_candidates in sorted(by_repo.items()):
        open_by_fp: dict[str, dict[str, Any]] = {}
        open_by_title: dict[str, dict[str, Any]] = {}
        closed_by_fp: dict[str, dict[str, Any]] = {}
        closed_by_title: dict[str, dict[str, Any]] = {}
        label_ready = False

        try:
            for page in range(1, 11):
                url = (
                    f"https://api.github.com/repos/{repo}/issues"
                    f"?state=all&labels={urllib.parse.quote(TRIAGE_LABEL)}&sort=updated&direction=desc&per_page=100&page={page}"
                )
                status, data = req_fn("GET", url, gh_token, None)
                if not (200 <= status < 300) or not isinstance(data, list):
                    raise RuntimeError(f"HTTP {status}")
                if not data:
                    break
                for issue in data:
                    if not isinstance(issue, dict) or issue.get("pull_request"):
                        continue
                    number = issue.get("number")
                    if not isinstance(number, int):
                        continue
                    body = str(issue.get("body") or "")
                    match = MARKER_RE.search(body)
                    fp = match.group(1) if match else None
                    title = str(issue.get("title") or "")
                    norm_title = normalize_title(title)
                    state_str = "closed" if str(issue.get("state") or "").lower() == "closed" else "open"
                    closed_at_dt = _parse_iso(issue.get("closed_at"))
                    item = {
                        "number": number,
                        "url": issue.get("html_url") if isinstance(issue.get("html_url"), str) else None,
                        "title": title,
                        "fingerprint": fp,
                        "closed_at": closed_at_dt,
                    }
                    if state_str == "closed":
                        if fp:
                            prev = closed_by_fp.get(fp)
                            if prev is None or (closed_at_dt and (not prev["closed_at"] or closed_at_dt > prev["closed_at"])):
                                closed_by_fp[fp] = item
                        if norm_title:
                            prev = closed_by_title.get(norm_title)
                            if prev is None or (closed_at_dt and (not prev["closed_at"] or closed_at_dt > prev["closed_at"])):
                                closed_by_title[norm_title] = item
                    else:
                        if fp and fp not in open_by_fp:
                            open_by_fp[fp] = item
                        if norm_title and norm_title not in open_by_title:
                            open_by_title[norm_title] = item
                if len(data) < 100:
                    break
        except Exception as exc:
            last_run["failed"] += 1
            msg = f"{repo} list issues failed: {exc}"
            errors.append(msg)
            sys.stderr.write(f"[triage] {msg}\n")
            continue

        def _ensure_label(target_repo: str = repo) -> None:
            nonlocal label_ready
            if label_ready:
                return
            st, _ = req_fn(
                "GET",
                f"https://api.github.com/repos/{target_repo}/labels/{urllib.parse.quote(TRIAGE_LABEL)}",
                gh_token,
                None,
            )
            if st == 404:
                req_fn(
                    "POST",
                    f"https://api.github.com/repos/{target_repo}/labels",
                    gh_token,
                    {
                        "name": TRIAGE_LABEL,
                        "color": "d93f0b",
                        "description": "Opened automatically by Osprey telemetry triage",
                    },
                )
            label_ready = True

        for cand in repo_candidates:
            body = render_issue_body(cand, window_hours=window_hours, dashboard_url=dashboard_url)
            title_key = normalize_title(str(cand["title"]))
            open_match = open_by_fp.get(cand["fingerprint"]) or open_by_title.get(title_key)

            if open_match is not None:
                num = open_match["number"]
                st, _ = req_fn(
                    "PATCH",
                    f"https://api.github.com/repos/{repo}/issues/{num}",
                    gh_token,
                    {"body": body},
                )
                if 200 <= st < 300:
                    last_run["updated"] += 1
                else:
                    last_run["failed"] += 1
                    sys.stderr.write(f"[triage] {repo}#{num} update failed: HTTP {st}\n")
                open_issues_state.append(
                    {
                        "app": cand["app"],
                        "repo": repo,
                        "number": num,
                        "url": open_match["url"],
                        "title": open_match["title"] or cand["title"],
                        "state": "open",
                        "fingerprint": cand["fingerprint"],
                        "exc_type": cand["exc_type"],
                        "count": cand["count"],
                        "install_count": cand["install_count"],
                        "versions": cand["versions"],
                        "first_seen": cand["first_seen"],
                        "last_seen": cand["last_seen"],
                    }
                )
                continue

            closed_match = closed_by_fp.get(cand["fingerprint"]) or closed_by_title.get(title_key)
            if closed_match is not None:
                last_seen_dt = _parse_iso(cand["last_seen"])
                closed_at_dt = closed_match["closed_at"]
                if last_seen_dt is None or closed_at_dt is None or last_seen_dt <= closed_at_dt:
                    last_run["skipped_closed"] += 1
                    continue
                num = closed_match["number"]
                st, _ = req_fn(
                    "PATCH",
                    f"https://api.github.com/repos/{repo}/issues/{num}",
                    gh_token,
                    {"state": "open", "body": body},
                )
                if 200 <= st < 300:
                    last_run["reopened"] += 1
                    open_issues_state.append(
                        {
                            "app": cand["app"],
                            "repo": repo,
                            "number": num,
                            "url": closed_match["url"],
                            "title": closed_match["title"] or cand["title"],
                            "state": "open",
                            "fingerprint": cand["fingerprint"],
                            "exc_type": cand["exc_type"],
                            "count": cand["count"],
                            "install_count": cand["install_count"],
                            "versions": cand["versions"],
                            "first_seen": cand["first_seen"],
                            "last_seen": cand["last_seen"],
                        }
                    )
                else:
                    last_run["failed"] += 1
                    sys.stderr.write(f"[triage] {repo}#{num} reopen failed: HTTP {st}\n")
                continue

            if new_created_total >= max(0, max_new_per_run):
                last_run["capped"] += 1
                continue

            _ensure_label()
            st, created_obj = req_fn(
                "POST",
                f"https://api.github.com/repos/{repo}/issues",
                gh_token,
                {
                    "title": str(cand["title"])[:200],
                    "body": body,
                    "labels": [TRIAGE_LABEL],
                },
            )
            if 200 <= st < 300 and isinstance(created_obj, dict):
                last_run["created"] += 1
                new_created_total += 1
                open_issues_state.append(
                    {
                        "app": cand["app"],
                        "repo": repo,
                        "number": created_obj.get("number"),
                        "url": created_obj.get("html_url"),
                        "title": created_obj.get("title") or cand["title"],
                        "state": "open",
                        "fingerprint": cand["fingerprint"],
                        "exc_type": cand["exc_type"],
                        "count": cand["count"],
                        "install_count": cand["install_count"],
                        "versions": cand["versions"],
                        "first_seen": cand["first_seen"],
                        "last_seen": cand["last_seen"],
                    }
                )
            else:
                last_run["failed"] += 1
                sys.stderr.write(f"[triage] {repo} create issue failed: HTTP {st}\n")

    if errors:
        last_run["error"] = "; ".join(errors)[:240]
    _save_state()
    return {
        "ok": last_run["failed"] == 0,
        "open_issues": open_issues_state,
        "last_run": last_run,
    }


def format_markdown(candidates: list[dict[str, Any]], *, window_hours: int) -> str:
    lines = [
        f"# Osprey Telemetry Triage (rolling {window_hours}h window)",
        "",
        f"- **Candidates above threshold:** {len(candidates)}",
    ]
    if not candidates:
        lines.append("- No recurring crash fingerprints crossed the threshold.")
        return "\n".join(lines) + "\n"
    lines.extend(["", "## Crash Candidates", ""])
    for cand in candidates:
        lines.append(
            f"- **{cand['app']}** (`{cand['repo']}`) — `{cand['exc_type']}` "
            f"({cand['count']}x across {cand['install_count']} install(s), "
            f"fp=`{cand['fingerprint'][:12]}`): {cand['message_sample'] or '(no message)'}"
        )
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Triage Osprey telemetry JSONL logs and sync GitHub issues")
    parser.add_argument("--dir", default=None, help="Directory containing events-YYYY-MM-DD.jsonl files")
    parser.add_argument(
        "--window-hours",
        type=int,
        default=int(os.environ.get("OSPREY_TRIAGE_WINDOW_HOURS", str(DEFAULT_WINDOW_HOURS))),
    )
    parser.add_argument(
        "--crash-min",
        type=int,
        default=int(os.environ.get("OSPREY_TRIAGE_CRASH_MIN", str(DEFAULT_CRASH_MIN))),
    )
    parser.add_argument(
        "--min-installs",
        type=int,
        default=int(os.environ.get("OSPREY_TRIAGE_MIN_INSTALLS", str(DEFAULT_MIN_INSTALLS))),
    )
    parser.add_argument(
        "--max-new",
        type=int,
        default=int(os.environ.get("OSPREY_TRIAGE_MAX_NEW_PER_RUN", str(DEFAULT_MAX_NEW_PER_RUN))),
    )
    parser.add_argument("--dashboard-url", default=os.environ.get("OSPREY_DASHBOARD_URL", ""))
    parser.add_argument("--state-file", default=None, help="Path to write triage-state.json")
    parser.add_argument("--json", action="store_true", help="Output JSON summary")
    parser.add_argument("--sync-github", action="store_true", help="Create/update telemetry-auto GitHub issues")
    parser.add_argument("--dry-run", action="store_true", help="Plan sync actions without calling GitHub")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dir:
        data_dir = Path(args.dir)
        events = load_recent_events(data_dir, window_hours=args.window_hours)
        state_path = Path(args.state_file) if args.state_file else (data_dir / "triage-state.json")
    else:
        events = parse_jsonl_text(sys.stdin.read())
        state_path = Path(args.state_file) if args.state_file else None

    if args.sync_github:
        result = sync_triage_issues(
            events=events,
            state_path=state_path,
            gh_token=read_gh_token(),
            window_hours=args.window_hours,
            crash_min=args.crash_min,
            min_installs=args.min_installs,
            max_new_per_run=args.max_new,
            dashboard_url=args.dashboard_url,
            dry_run=args.dry_run,
        )
        if args.json:
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
        else:
            lr = result["last_run"]
            sys.stdout.write(
                f"triage sync: candidates={lr['candidates']} created={lr['created']} "
                f"updated={lr['updated']} reopened={lr['reopened']} "
                f"skipped_closed={lr['skipped_closed']} capped={lr['capped']} failed={lr['failed']}\n"
            )
            if lr.get("error"):
                sys.stdout.write(f"note: {lr['error']}\n")
        return 0

    candidates = plan_triage_issues(
        events,
        window_hours=args.window_hours,
        crash_min=args.crash_min,
        min_installs=args.min_installs,
    )
    if args.json:
        sys.stdout.write(json.dumps({"window_hours": args.window_hours, "candidates": candidates}, indent=2) + "\n")
    else:
        sys.stdout.write(format_markdown(candidates, window_hours=args.window_hours))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
