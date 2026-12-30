#!/usr/bin/env python3
"""Zero-dependency Observatory Dashboard server for Osprey telemetry.

Serves the single-file Observatory UI (index.html) and read-only JSON/SSE endpoints
backed by daily JSONL logs, update-check aggregates, triage-state.json, and cached
GitHub release/traffic metrics.

Default bind: 127.0.0.1:8097
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final

SERVICE_NAME: Final = "osprey-telemetry-dashboard"
HTML_PATH: Final = Path(__file__).resolve().parent / "index.html"
EVENTS_FILE_RE: Final = re.compile(r"^events-\d{4}-\d{2}-\d{2}\.jsonl$")
UPDATE_CHECKS_FILE_RE: Final = re.compile(r"^update-checks-\d{4}-\d{2}-\d{2}\.json$")
ALLOWED_APPS: Final[tuple[str, ...]] = ("osprey", "raptor-optics", "raptor-vision", "kestrel")
APP_REPOS: Final[dict[str, str]] = {
    "osprey": "grayslawson/osprey",
    "raptor-optics": "grayslawson/raptor-optics",
    "raptor-vision": "grayslawson/raptor-vision",
    "kestrel": "grayslawson/kestrel",
}
_SEMVER_RE: Final = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:([a-z]+)(\d+)|-([0-9A-Za-z.-]+))?")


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


def parse_window_hours(window: str | None) -> int:
    if not window:
        return 30 * 24
    w = window.strip().lower()
    if w in ("all", "0"):
        return 0
    if w == "1h":
        return 1
    if w in ("24h", "1d"):
        return 24
    if w == "7d":
        return 7 * 24
    if w == "30d":
        return 30 * 24
    if w == "90d":
        return 90 * 24
    m = re.fullmatch(r"(\d+)d", w)
    if m:
        return int(m.group(1)) * 24
    return 30 * 24


def _semver_sort_key(version: str) -> tuple[int, int, int, int, int, str]:
    m = _SEMVER_RE.match(version.strip())
    if not m:
        return (-1, -1, -1, 0, 0, version)
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    is_final = 1 if (m.group(4) is None and m.group(6) is None) else 0
    pre_num = int(m.group(5)) if m.group(5) is not None else 0
    return (major, minor, patch, is_final, pre_num, version)


def _short_install_id(install_id: Any) -> str:
    if not isinstance(install_id, str) or not install_id:
        return "unknown"
    if len(install_id) <= 12:
        return install_id
    return f"{install_id[:6]}…{install_id[-4:]}"


def _parse_id_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip().lower() for part in re.split(r"[\s,]+", raw) if part.strip()]


def load_events_from_dir(data_dir: Path, *, max_days: int = 0, now: datetime | None = None) -> list[dict[str, Any]]:
    if not data_dir.is_dir():
        return []
    cutoff_day = ""
    if max_days > 0:
        current = utc_now() if now is None else now
        cutoff_day = (current - timedelta(days=max_days + 1)).strftime("%Y-%m-%d")
    events: list[dict[str, Any]] = []
    for path in sorted(data_dir.iterdir()):
        if not path.is_file() or not EVENTS_FILE_RE.match(path.name):
            continue
        day = path.name[len("events-") : len("events-") + 10]
        if cutoff_day and day < cutoff_day:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
    return events


def load_update_checks(data_dir: Path, *, window_hours: int = 30 * 24, now: datetime | None = None) -> dict[str, Any]:
    base: dict[str, Any] = {
        "total_checks": 0,
        "approx_unique_ips": 0,
        "by_app": {},
        "by_version": {},
        "by_os": {},
        "series": [],
    }
    if not data_dir.is_dir():
        return base
    cutoff_day = ""
    if window_hours > 0:
        current = utc_now() if now is None else now
        cutoff_day = (current - timedelta(hours=window_hours)).strftime("%Y-%m-%d")

    by_app: dict[str, int] = {}
    by_version: dict[str, int] = {}
    by_os: dict[str, int] = {}
    series: list[dict[str, Any]] = []
    total_checks = 0
    total_unique = 0

    for path in sorted(data_dir.iterdir()):
        if not path.is_file() or not UPDATE_CHECKS_FILE_RE.match(path.name):
            continue
        day = path.name[len("update-checks-") : len("update-checks-") + 10]
        if cutoff_day and day < cutoff_day:
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        checks = int(raw.get("total_checks", 0)) if isinstance(raw.get("total_checks"), int) else 0
        uniques = int(raw.get("approx_unique_ips", 0)) if isinstance(raw.get("approx_unique_ips"), int) else 0
        total_checks += checks
        total_unique += uniques
        for k, v in (raw.get("by_app") or {}).items():
            if isinstance(v, int):
                by_app[str(k)] = by_app.get(str(k), 0) + v
        for k, v in (raw.get("by_version") or {}).items():
            if isinstance(v, int):
                by_version[str(k)] = by_version.get(str(k), 0) + v
        for k, v in (raw.get("by_os") or {}).items():
            if isinstance(v, int):
                by_os[str(k)] = by_os.get(str(k), 0) + v
        series.append({"date": day, "total_checks": checks, "approx_unique_ips": uniques})

    return {
        "total_checks": total_checks,
        "approx_unique_ips": total_unique,
        "by_app": dict(sorted(by_app.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_version": dict(sorted(by_version.items(), key=lambda kv: _semver_sort_key(kv[0]), reverse=True)),
        "by_os": dict(sorted(by_os.items(), key=lambda kv: (-kv[1], kv[0]))),
        "series": series,
    }


def normalize_triage_state(raw: Any) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "available": False,
        "updated_at": None,
        "window_hours": None,
        "repos": list(APP_REPOS.values()),
        "open_issues": [],
        "last_run": None,
    }
    if not isinstance(raw, dict):
        return empty
    issues: list[dict[str, Any]] = []
    for item in (raw.get("open_issues") or [])[:100]:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        safe_url = url if isinstance(url, str) and url.startswith("https://github.com/") else None
        issues.append(
            {
                "app": str(item.get("app") or "osprey")[:32],
                "repo": str(item.get("repo") or "")[:80],
                "number": item.get("number") if isinstance(item.get("number"), int) else None,
                "url": safe_url,
                "title": str(item.get("title") or "")[:200],
                "state": str(item.get("state") or "open")[:16],
                "fingerprint": str(item.get("fingerprint") or "")[:80] or None,
                "exc_type": str(item.get("exc_type") or "")[:128] or None,
                "count": int(item.get("count", 0)) if isinstance(item.get("count"), int) else 0,
                "install_count": int(item.get("install_count", 0)) if isinstance(item.get("install_count"), int) else 0,
                "versions": [str(v)[:48] for v in (item.get("versions") or [])[:10]],
                "first_seen": item.get("first_seen") if isinstance(item.get("first_seen"), str) else None,
                "last_seen": item.get("last_seen") if isinstance(item.get("last_seen"), str) else None,
            }
        )
    lr_raw = raw.get("last_run")
    last_run: dict[str, Any] | None = None
    if isinstance(lr_raw, dict):
        last_run = {
            "at": lr_raw.get("at") if isinstance(lr_raw.get("at"), str) else None,
            "window_hours": lr_raw.get("window_hours") if isinstance(lr_raw.get("window_hours"), int) else None,
            "candidates": int(lr_raw.get("candidates", 0)) if isinstance(lr_raw.get("candidates"), int) else 0,
            "created": int(lr_raw.get("created", 0)) if isinstance(lr_raw.get("created"), int) else 0,
            "updated": int(lr_raw.get("updated", 0)) if isinstance(lr_raw.get("updated"), int) else 0,
            "reopened": int(lr_raw.get("reopened", 0)) if isinstance(lr_raw.get("reopened"), int) else 0,
            "skipped_closed": int(lr_raw.get("skipped_closed", 0)) if isinstance(lr_raw.get("skipped_closed"), int) else 0,
            "capped": int(lr_raw.get("capped", 0)) if isinstance(lr_raw.get("capped"), int) else 0,
            "failed": int(lr_raw.get("failed", 0)) if isinstance(lr_raw.get("failed"), int) else 0,
            "error": str(lr_raw.get("error"))[:240] if isinstance(lr_raw.get("error"), str) else None,
        }
    return {
        "available": True,
        "updated_at": raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None,
        "window_hours": raw.get("window_hours") if isinstance(raw.get("window_hours"), int) else None,
        "repos": [str(r)[:80] for r in (raw.get("repos") or list(APP_REPOS.values()))],
        "open_issues": issues,
        "last_run": last_run,
    }


def read_triage_state(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "triage-state.json"
    if not path.is_file():
        return normalize_triage_state(None)
    try:
        return normalize_triage_state(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return normalize_triage_state(None)


def _rank_counter(counts: Mapping[str, int], *, installs: Mapping[str, set[str]] | None = None) -> list[dict[str, Any]]:
    rows = []
    for key, count in counts.items():
        row: dict[str, Any] = {"name": key, "count": count}
        if installs is not None:
            row["installs"] = len(installs.get(key, set()))
        rows.append(row)
    rows.sort(key=lambda r: (-int(r["count"]), str(r["name"])))
    return rows


def build_dashboard_snapshot(
    events: Iterable[Mapping[str, Any]],
    *,
    window: str = "30d",
    app_filter: str = "all",
    include_self: bool = False,
    exclude_install_ids: Iterable[str] = (),
    update_checks: dict[str, Any] | None = None,
    triage_state: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Pure aggregation over validated telemetry events for the Observatory UI."""
    current = utc_now() if now is None else now.astimezone(timezone.utc)
    window_hours = parse_window_hours(window)
    cutoff = (current - timedelta(hours=window_hours)) if window_hours > 0 else None
    active_cutoff = current - timedelta(days=7)
    clean_app_filter = app_filter.strip().lower() if app_filter else "all"
    excluded_prefixes = tuple(p.strip().lower() for p in exclude_install_ids if p and p.strip())

    def _is_excluded(ev: Mapping[str, Any]) -> bool:
        if ev.get("internal") is True:
            return True
        iid = str(ev.get("install_id") or "").lower()
        return bool(iid and excluded_prefixes and any(iid == p or iid.startswith(p) for p in excluded_prefixes))

    all_events = list(events)
    all_events.sort(key=lambda e: str(e.get("received_at") or e.get("occurred_at") or ""), reverse=True)

    excluded_count = 0
    filtered: list[Mapping[str, Any]] = []
    active_installs_7d: set[str] = set()

    for ev in all_events:
        if not isinstance(ev, Mapping):
            continue
        app = str(ev.get("app") or "osprey")
        if clean_app_filter != "all" and app != clean_app_filter:
            continue
        ts = _parse_iso(ev.get("received_at") or ev.get("occurred_at"))
        in_window = cutoff is None or ts is None or ts >= cutoff
        if not include_self and _is_excluded(ev):
            if in_window:
                excluded_count += 1
            continue
        iid = str(ev.get("install_id") or "")
        if iid and ts is not None and ts >= active_cutoff:
            active_installs_7d.add(iid)
        if in_window:
            filtered.append(ev)

    unique_installs: set[str] = set()
    heartbeats = 0
    crashes = 0
    feedback_count = 0

    by_app_events: dict[str, int] = {}
    by_app_crashes: dict[str, int] = {}
    by_app_installs: dict[str, set[str]] = {}
    by_version: dict[str, dict[str, Any]] = {}
    by_os_counts: dict[str, int] = {}
    by_os_installs: dict[str, set[str]] = {}
    by_arch_counts: dict[str, int] = {}
    by_arch_installs: dict[str, set[str]] = {}
    by_python_counts: dict[str, int] = {}
    by_python_installs: dict[str, set[str]] = {}
    by_method_counts: dict[str, int] = {}
    by_method_installs: dict[str, set[str]] = {}

    # Feature adoption tracked per unique install using the latest heartbeat per install.
    latest_hb_by_install: dict[str, tuple[str, dict[str, Any]]] = {}
    crash_groups: dict[tuple[str, str], dict[str, Any]] = {}
    feedback_items: list[dict[str, Any]] = []
    by_day: dict[str, dict[str, Any]] = {}
    recent_events: list[dict[str, Any]] = []

    for ev in filtered:
        event_kind = str(ev.get("event") or "unknown")
        app = str(ev.get("app") or "osprey")
        version = str(ev.get("version") or "unknown")
        iid = str(ev.get("install_id") or "")
        os_name = str(ev.get("os") or "unknown")
        arch = str(ev.get("arch") or "unknown")
        py_ver = str(ev.get("python") or "unknown")
        method = str(ev.get("install_method") or "unknown")
        ts_str = str(ev.get("received_at") or ev.get("occurred_at") or "")
        day_key = str(ev.get("received_date") or (ts_str[:10] if len(ts_str) >= 10 else "unknown"))

        if iid:
            unique_installs.add(iid)

        by_app_events[app] = by_app_events.get(app, 0) + 1
        by_app_installs.setdefault(app, set())
        if iid:
            by_app_installs[app].add(iid)

        v_entry = by_version.setdefault(
            version,
            {
                "version": version,
                "events": 0,
                "heartbeats": 0,
                "crashes": 0,
                "installs": set(),
                "apps": set(),
                "last_seen": ts_str,
            },
        )
        v_entry["events"] += 1
        v_entry["apps"].add(app)
        if iid:
            v_entry["installs"].add(iid)
        if ts_str and (not v_entry["last_seen"] or ts_str > v_entry["last_seen"]):
            v_entry["last_seen"] = ts_str

        by_os_counts[os_name] = by_os_counts.get(os_name, 0) + 1
        by_arch_counts[arch] = by_arch_counts.get(arch, 0) + 1
        by_python_counts[py_ver] = by_python_counts.get(py_ver, 0) + 1
        by_method_counts[method] = by_method_counts.get(method, 0) + 1
        if iid:
            by_os_installs.setdefault(os_name, set()).add(iid)
            by_arch_installs.setdefault(arch, set()).add(iid)
            by_python_installs.setdefault(py_ver, set()).add(iid)
            by_method_installs.setdefault(method, set()).add(iid)

        if day_key != "unknown":
            day_row = by_day.setdefault(
                day_key,
                {
                    "date": day_key,
                    "total": 0,
                    "heartbeats": 0,
                    "crashes": 0,
                    "feedback": 0,
                    "installs": set(),
                },
            )
            day_row["total"] += 1
            if iid:
                day_row["installs"].add(iid)

        if event_kind == "install_heartbeat":
            heartbeats += 1
            v_entry["heartbeats"] += 1
            if day_key != "unknown":
                by_day[day_key]["heartbeats"] += 1
            feats = ev.get("features")
            if iid and isinstance(feats, dict):
                prev = latest_hb_by_install.get(iid)
                if prev is None or ts_str >= prev[0]:
                    latest_hb_by_install[iid] = (ts_str, feats)

        elif event_kind == "crash_report":
            crashes += 1
            v_entry["crashes"] += 1
            by_app_crashes[app] = by_app_crashes.get(app, 0) + 1
            if day_key != "unknown":
                by_day[day_key]["crashes"] += 1
            fp = str(ev.get("fingerprint") or "unknown").lower()
            exc_type = str(ev.get("exc_type") or ev.get("exception_type") or "Exception")
            msg = str(ev.get("message") or "")
            frames = ev.get("frames") if isinstance(ev.get("frames"), list) else []
            g = crash_groups.setdefault(
                (app, fp),
                {
                    "app": app,
                    "repo": APP_REPOS.get(app, APP_REPOS["osprey"]),
                    "fingerprint": fp,
                    "exc_type": exc_type,
                    "message_sample": msg[:300],
                    "frames": frames[:20],
                    "count": 0,
                    "installs": set(),
                    "versions": set(),
                    "first_seen": ts_str,
                    "last_seen": ts_str,
                },
            )
            g["count"] += 1
            if iid:
                g["installs"].add(iid)
            g["versions"].add(version)
            if ts_str:
                if not g["first_seen"] or ts_str < g["first_seen"]:
                    g["first_seen"] = ts_str
                if not g["last_seen"] or ts_str > g["last_seen"]:
                    g["last_seen"] = ts_str
                    if msg:
                        g["message_sample"] = msg[:300]
                    if frames:
                        g["frames"] = frames[:20]

        elif event_kind == "user_feedback":
            feedback_count += 1
            if day_key != "unknown":
                by_day[day_key]["feedback"] += 1
            if len(feedback_items) < 100:
                feedback_items.append(
                    {
                        "app": app,
                        "version": version,
                        "os": os_name,
                        "feedback_kind": str(ev.get("feedback_kind") or "bug"),
                        "title": str(ev.get("title") or "Untitled feedback")[:200],
                        "description": str(ev.get("description") or "")[:1000],
                        "component": str(ev.get("component") or "")[:80] or None,
                        "received_at": ts_str,
                    }
                )

        if len(recent_events) < 100:
            detail = ""
            if event_kind == "crash_report":
                detail = str(ev.get("exc_type") or ev.get("exception_type") or "")
            elif event_kind == "user_feedback":
                detail = str(ev.get("title") or "")[:120]
            elif event_kind == "install_heartbeat":
                feats = ev.get("features")
                if isinstance(feats, dict):
                    enabled = sorted(k for k, v in feats.items() if v is True)
                    detail = ", ".join(enabled[:5])
            recent_events.append(
                {
                    "received_at": ts_str,
                    "event": event_kind,
                    "app": app,
                    "version": version,
                    "os": os_name,
                    "arch": arch,
                    "install_method": method,
                    "install_short": _short_install_id(iid),
                    "detail": detail,
                }
            )

    # Aggregate feature flags and bucketed string values across unique installs.
    feature_bool_counts: dict[str, int] = {}
    camera_buckets: dict[str, int] = {}
    hb_install_total = len(latest_hb_by_install)
    for _ts, feats in latest_hb_by_install.values():
        for k, v in feats.items():
            if isinstance(v, bool):
                if k not in feature_bool_counts:
                    feature_bool_counts[k] = 0
                if v:
                    feature_bool_counts[k] += 1
            elif k == "camera_count_bucket" and isinstance(v, str) and v:
                camera_buckets[v] = camera_buckets.get(v, 0) + 1

    feature_rows = [
        {
            "name": name,
            "enabled_installs": count,
            "total_installs": hb_install_total,
            "pct": round((count / hb_install_total) * 100.0, 1) if hb_install_total > 0 else 0.0,
        }
        for name, count in sorted(feature_bool_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    version_rows = [
        {
            "version": v["version"],
            "events": v["events"],
            "heartbeats": v["heartbeats"],
            "crashes": v["crashes"],
            "installs": len(v["installs"]),
            "apps": sorted(v["apps"]),
            "last_seen": v["last_seen"],
        }
        for v in sorted(by_version.values(), key=lambda r: _semver_sort_key(r["version"]), reverse=True)
    ]

    app_rows = [
        {
            "app": app_name,
            "repo": APP_REPOS[app_name],
            "events": by_app_events.get(app_name, 0),
            "crashes": by_app_crashes.get(app_name, 0),
            "installs": len(by_app_installs.get(app_name, set())),
        }
        for app_name in ALLOWED_APPS
    ]

    crash_rows = [
        {
            "app": g["app"],
            "repo": g["repo"],
            "fingerprint": g["fingerprint"],
            "exc_type": g["exc_type"],
            "message_sample": g["message_sample"],
            "frames": g["frames"],
            "count": g["count"],
            "install_count": len(g["installs"]),
            "versions": sorted(g["versions"], key=_semver_sort_key, reverse=True),
            "first_seen": g["first_seen"],
            "last_seen": g["last_seen"],
        }
        for g in sorted(crash_groups.values(), key=lambda r: (-r["count"], r["app"], r["fingerprint"]))
    ]

    daily_series = [
        {
            "date": row["date"],
            "total": row["total"],
            "heartbeats": row["heartbeats"],
            "crashes": row["crashes"],
            "feedback": row["feedback"],
            "unique_installs": len(row["installs"]),
        }
        for row in sorted(by_day.values(), key=lambda r: r["date"])
    ]

    crash_rate_pct = round((crashes / (heartbeats + crashes)) * 100.0, 2) if (heartbeats + crashes) > 0 else 0.0

    return {
        "generated_at": utc_iso(current),
        "window": window,
        "app_filter": clean_app_filter,
        "include_self": include_self,
        "excluded_events": excluded_count,
        "kpis": {
            "total_events": len(filtered),
            "unique_installs": len(unique_installs),
            "active_installs_7d": len(active_installs_7d),
            "heartbeats": heartbeats,
            "crashes": crashes,
            "crash_fingerprints": len(crash_rows),
            "feedback_count": feedback_count,
            "crash_rate_pct": crash_rate_pct,
        },
        "by_app": app_rows,
        "by_version": version_rows,
        "by_os": _rank_counter(by_os_counts, installs=by_os_installs),
        "by_arch": _rank_counter(by_arch_counts, installs=by_arch_installs),
        "by_python": _rank_counter(by_python_counts, installs=by_python_installs),
        "by_install_method": _rank_counter(by_method_counts, installs=by_method_installs),
        "features": {
            "reporting_installs": hb_install_total,
            "flags": feature_rows,
            "camera_count_buckets": _rank_counter(camera_buckets),
        },
        "crashes": crash_rows[:100],
        "feedback": feedback_items,
        "daily_series": daily_series,
        "update_checks": update_checks or {
            "total_checks": 0,
            "approx_unique_ips": 0,
            "by_app": {},
            "by_version": {},
            "by_os": {},
            "series": [],
        },
        "triage": triage_state or normalize_triage_state(None),
        "recent_events": recent_events,
    }


def _read_gh_token(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    for key in ("OSPREY_GITHUB_TOKEN", "OSPREY_GH_TOKEN"):
        val = (source.get(key) or "").strip()
        if val:
            return val
    for key in ("OSPREY_GITHUB_TOKEN_FILE", "OSPREY_GH_TOKEN_FILE"):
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


def _gh_get_json(url: str, token: str = "") -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": SERVICE_NAME,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=6.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_github_traffic(
    *,
    token: str = "",
    getter: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Fetch public GitHub repo/release stats (plus 14-day traffic when token allows)."""
    fetch = _gh_get_json if getter is None else getter
    repos_out: list[dict[str, Any]] = []
    any_ok = False
    for app, repo in APP_REPOS.items():
        entry: dict[str, Any] = {
            "app": app,
            "repo": repo,
            "available": False,
            "stars": 0,
            "forks": 0,
            "open_issues": 0,
            "watchers": 0,
            "pushed_at": None,
            "latest_release": None,
            "total_release_downloads": 0,
            "releases_count": 0,
            "traffic": None,
            "error": None,
        }
        try:
            info = fetch(f"https://api.github.com/repos/{repo}", token)
            if isinstance(info, dict):
                entry["available"] = True
                any_ok = True
                entry["stars"] = int(info.get("stargazers_count", 0))
                entry["forks"] = int(info.get("forks_count", 0))
                entry["open_issues"] = int(info.get("open_issues_count", 0))
                entry["watchers"] = int(info.get("subscribers_count", 0))
                entry["pushed_at"] = info.get("pushed_at")
            releases = fetch(f"https://api.github.com/repos/{repo}/releases?per_page=30", token)
            if isinstance(releases, list):
                entry["releases_count"] = len(releases)
                dl_total = 0
                for rel in releases:
                    if not isinstance(rel, dict):
                        continue
                    rel_dl = sum(
                        int(a.get("download_count", 0))
                        for a in (rel.get("assets") or [])
                        if isinstance(a, dict)
                    )
                    dl_total += rel_dl
                    if entry["latest_release"] is None and not rel.get("draft"):
                        entry["latest_release"] = {
                            "tag_name": rel.get("tag_name"),
                            "published_at": rel.get("published_at"),
                            "downloads": rel_dl,
                            "html_url": rel.get("html_url"),
                        }
                entry["total_release_downloads"] = dl_total
            if token:
                traffic: dict[str, Any] = {}
                try:
                    views = fetch(f"https://api.github.com/repos/{repo}/traffic/views", token)
                    if isinstance(views, dict):
                        traffic["views"] = int(views.get("count", 0))
                        traffic["unique_views"] = int(views.get("uniques", 0))
                except Exception:
                    pass
                try:
                    clones = fetch(f"https://api.github.com/repos/{repo}/traffic/clones", token)
                    if isinstance(clones, dict):
                        traffic["clones"] = int(clones.get("count", 0))
                        traffic["unique_clones"] = int(clones.get("uniques", 0))
                except Exception:
                    pass
                try:
                    refs = fetch(f"https://api.github.com/repos/{repo}/traffic/popular/referrers", token)
                    if isinstance(refs, list):
                        traffic["referrers"] = [
                            {"referrer": str(r.get("referrer") or ""), "count": int(r.get("count", 0)), "uniques": int(r.get("uniques", 0))}
                            for r in refs[:8]
                            if isinstance(r, dict)
                        ]
                except Exception:
                    pass
                if traffic:
                    entry["traffic"] = traffic
        except urllib.error.HTTPError as exc:
            entry["error"] = f"HTTP {exc.code}"
        except Exception as exc:
            entry["error"] = type(exc).__name__
        repos_out.append(entry)

    return {
        "available": any_ok,
        "generated_at": utc_iso(),
        "token_configured": bool(token),
        "repos": repos_out,
    }


class DashboardState:
    def __init__(
        self,
        local_dir: Path | str,
        *,
        exclude_install_ids: Iterable[str] = (),
        traffic_cache_sec: float = 600.0,
        gh_token: str = "",
        traffic_fetcher: Callable[..., dict[str, Any]] | None = None,
        sse_interval_sec: float = 10.0,
    ) -> None:
        self.local_dir = Path(local_dir)
        self.exclude_install_ids = tuple(exclude_install_ids)
        self.traffic_cache_sec = max(1.0, float(traffic_cache_sec))
        self.gh_token = gh_token
        self.traffic_fetcher = fetch_github_traffic if traffic_fetcher is None else traffic_fetcher
        self.sse_interval_sec = max(1.0, float(sse_interval_sec))
        self._traffic_lock = threading.Lock()
        self._traffic_cache: tuple[float, dict[str, Any]] | None = None

    def snapshot(self, *, window: str = "30d", app_filter: str = "all", include_self: bool = False) -> dict[str, Any]:
        window_hours = parse_window_hours(window)
        max_days = (window_hours // 24 + 7) if window_hours > 0 else 0
        events = load_events_from_dir(self.local_dir, max_days=max_days)
        update_checks = load_update_checks(self.local_dir, window_hours=window_hours)
        triage = read_triage_state(self.local_dir)
        return build_dashboard_snapshot(
            events,
            window=window,
            app_filter=app_filter,
            include_self=include_self,
            exclude_install_ids=self.exclude_install_ids,
            update_checks=update_checks,
            triage_state=triage,
        )

    def traffic(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now_mono = time.monotonic()
        with self._traffic_lock:
            if not force_refresh and self._traffic_cache is not None:
                ts, cached = self._traffic_cache
                if (now_mono - ts) < self.traffic_cache_sec:
                    return dict(cached)
        fresh = self.traffic_fetcher(token=self.gh_token)
        with self._traffic_lock:
            self._traffic_cache = (now_mono, fresh)
        return dict(fresh)

    def data_signature(self) -> tuple[tuple[str, int, int], ...]:
        if not self.local_dir.is_dir():
            return ()
        sig: list[tuple[str, int, int]] = []
        for path in sorted(self.local_dir.iterdir()):
            if not path.is_file():
                continue
            if EVENTS_FILE_RE.match(path.name) or UPDATE_CHECKS_FILE_RE.match(path.name) or path.name == "triage-state.json":
                try:
                    st = path.stat()
                    sig.append((path.name, st.st_size, int(st.st_mtime_ns)))
                except OSError:
                    continue
        return tuple(sig)


def make_handler(state: DashboardState) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = SERVICE_NAME

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self) -> None:
            try:
                body = HTML_PATH.read_bytes()
            except OSError:
                self._send_json(500, {"ok": False, "error": "Dashboard HTML missing"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                "font-src 'self' https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self';",
            )
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _stream_sse(self, window: str, app_filter: str, include_self: bool) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            last_sig = None
            try:
                while True:
                    sig = state.data_signature()
                    if sig != last_sig:
                        snap = state.snapshot(window=window, app_filter=app_filter, include_self=include_self)
                        data = json.dumps(snap, separators=(",", ":"))
                        msg = f"event: snapshot\ndata: {data}\n\n".encode("utf-8")
                        self.wfile.write(msg)
                        self.wfile.flush()
                        last_sig = sig
                    else:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    time.sleep(state.sse_interval_sec)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            window = (params.get("window", ["30d"])[0] or "30d").strip().lower()
            app_filter = (params.get("app", ["all"])[0] or "all").strip().lower()
            if app_filter != "all" and app_filter not in ALLOWED_APPS:
                app_filter = "all"
            include_self = (params.get("include_self", ["0"])[0] or "0").strip().lower() in ("1", "true", "yes")

            if parsed.path in ("/", "/index.html"):
                self._send_html()
                return
            if parsed.path == "/health":
                self._send_json(200, {"ok": True, "service": SERVICE_NAME})
                return
            if parsed.path == "/api/snapshot":
                self._send_json(200, state.snapshot(window=window, app_filter=app_filter, include_self=include_self))
                return
            if parsed.path == "/api/triage":
                self._send_json(200, read_triage_state(state.local_dir))
                return
            if parsed.path == "/api/traffic":
                refresh = (params.get("refresh", ["0"])[0] or "0").strip().lower() in ("1", "true", "yes")
                self._send_json(200, state.traffic(force_refresh=refresh))
                return
            if parsed.path == "/api/events":
                self._stream_sse(window, app_filter, include_self)
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/traffic/refresh":
                self._send_json(200, state.traffic(force_refresh=True))
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

    return DashboardHandler


def create_server(host: str, port: int, state: DashboardState) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(state))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Osprey Telemetry Observatory Dashboard")
    parser.add_argument("--host", default=os.environ.get("OSPREY_DASHBOARD_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("OSPREY_DASHBOARD_PORT", "8097")))
    parser.add_argument(
        "--local-dir",
        default=os.environ.get("OSPREY_LOCAL_TELEMETRY_DIR")
        or os.environ.get("OSPREY_TELEMETRY_DIR")
        or "./telemetry-data",
    )
    parser.add_argument(
        "--exclude-install-ids",
        default=os.environ.get("OSPREY_DASHBOARD_EXCLUDE_INSTALL_IDS", ""),
    )
    parser.add_argument(
        "--traffic-cache-sec",
        type=float,
        default=float(os.environ.get("OSPREY_TRAFFIC_CACHE_SEC", "600")),
    )
    parser.add_argument(
        "--sse-interval-sec",
        type=float,
        default=float(os.environ.get("OSPREY_DASHBOARD_SSE_SEC", "10")),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    state = DashboardState(
        args.local_dir,
        exclude_install_ids=_parse_id_list(args.exclude_install_ids),
        traffic_cache_sec=args.traffic_cache_sec,
        gh_token=_read_gh_token(),
        sse_interval_sec=args.sse_interval_sec,
    )
    server = create_server(args.host, args.port, state)
    sys.stderr.write(
        f"[{SERVICE_NAME}] listening on http://{args.host}:{args.port} (local_dir={state.local_dir})\n"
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
