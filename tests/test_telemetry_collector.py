"""Tests for Osprey's self-hosted telemetry collector, dashboard, triage CLI, and autofix workflow."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from osprey.telemetry import TelemetryClient

REPO_ROOT = Path(__file__).resolve().parent.parent
INGEST_PATH = REPO_ROOT / "deploy" / "telemetry" / "ingest_server.py"
DASHBOARD_PATH = REPO_ROOT / "deploy" / "telemetry" / "dashboard" / "server.py"
INDEX_HTML_PATH = REPO_ROOT / "deploy" / "telemetry" / "dashboard" / "index.html"
TRIAGE_PATH = REPO_ROOT / "scripts" / "triage-telemetry.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "daily-issue-autofix.yml"
NIX_MODULE_PATH = REPO_ROOT / "deploy" / "telemetry" / "vps-nixos-module.nix"
README_PATH = REPO_ROOT / "deploy" / "telemetry" / "README.md"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ingest_mod = _load_module("osprey_ingest_server_test", INGEST_PATH)
dashboard_mod = _load_module("osprey_dashboard_server_test", DASHBOARD_PATH)
triage_mod = _load_module("osprey_triage_telemetry_test", TRIAGE_PATH)


def _http_request(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), json.loads(raw) if raw else {}


def _start_server(server: Any) -> tuple[str, threading.Thread]:
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}", thread


def _heartbeat(
    *,
    app: str = "osprey",
    version: str = "0.10.0",
    install_id: str = "11111111-1111-4111-8111-111111111111",
    features: dict[str, Any] | None = None,
    received_at: str | None = None,
    internal: bool = False,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "schema_version": 1,
        "event": "install_heartbeat",
        "app": app,
        "version": version,
        "install_id": install_id,
        "os": "linux",
        "arch": "x86_64",
        "python": "3.13.2",
        "install_method": "docker",
        "features": features if features is not None else {"assist": True, "mqtt": False, "camera_count_bucket": "2-4"},
    }
    if received_at is not None:
        ev["received_at"] = received_at
        ev["received_date"] = received_at[:10]
    if internal:
        ev["internal"] = True
    return ev


def _crash(
    *,
    app: str = "osprey",
    version: str = "0.10.0",
    install_id: str = "11111111-1111-4111-8111-111111111111",
    fingerprint: str = "a" * 64,
    exc_type: str = "RuntimeError",
    message: str = "boom",
    received_at: str | None = None,
    frames: list[dict[str, Any]] | None = None,
    internal: bool = False,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "schema_version": 1,
        "event": "crash_report",
        "app": app,
        "version": version,
        "install_id": install_id,
        "os": "linux",
        "arch": "x86_64",
        "python": "3.13.2",
        "install_method": "docker",
        "fingerprint": fingerprint,
        "exc_type": exc_type,
        "message": message,
        "frames": frames if frames is not None else [{"file": "/home/alice/osprey/src/osprey/controller.py", "line": 42, "func": "step"}],
    }
    if received_at is not None:
        ev["received_at"] = received_at
        ev["received_date"] = received_at[:10]
    if internal:
        ev["internal"] = True
    return ev


def test_ingest_server_accepts_valid_events_and_discards_secrets(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    state = ingest_mod.CollectorState(
        tmp_path,
        max_rpm=20,
        latest_fetcher=lambda app, _url: {"app": app, "version": "0.10.0", "tag_name": "v0.10.0"},
        clock=lambda: fixed_now,
    )
    server = ingest_mod.create_server("127.0.0.1", 0, state)
    base_url, _ = _start_server(server)
    try:
        status, health = _http_request(f"{base_url}/health")
        assert status == 200
        assert health["ok"] is True
        assert health["service"] == "osprey-telemetry"

        # Compatibility with real TelemetryClient payloads (heartbeat + crash with exception_type)
        client = TelemetryClient(tmp_path / "client-state")
        hb_payload = client.build_heartbeat({"assist": True, "mqtt": True, "password": "secret-should-drop"})
        st_hb, res_hb = _http_request(
            f"{base_url}/v1/events",
            method="POST",
            body=json.dumps(hb_payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "SecretBrowser/9.9"},
        )
        assert st_hb == 202
        assert res_hb["ok"] is True

        try:
            raise ValueError("failed connecting to rtsp://admin:pw123@10.0.0.55/stream token=ghp_1234567890abcdef")
        except ValueError as exc:
            crash_payload = client.build_crash_report(type(exc), exc, exc.__traceback__)
        st_cr, _ = _http_request(
            f"{base_url}/v1/events",
            method="POST",
            body=json.dumps(crash_payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert st_cr == 202

        # Also accept explicit exc_type + user_feedback
        st_cr2, _ = _http_request(
            f"{base_url}/v1/events",
            method="POST",
            body=json.dumps(
                _crash(
                    app="raptor-vision",
                    message="email user@example.com failed at /home/bob/secret.cfg 192.168.1.99",
                )
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert st_cr2 == 202

        fb = {
            "schema_version": 1,
            "event": "user_feedback",
            "app": "kestrel",
            "version": "0.10.0",
            "install_id": "22222222-2222-4222-8222-222222222222",
            "os": "linux",
            "arch": "arm64",
            "python": "3.13.1",
            "install_method": "wheel",
            "title": "Need better zoom logs",
            "description": "See https://private.local/x?k=1 contact me@example.com",
        }
        st_fb, _ = _http_request(
            f"{base_url}/v1/events",
            method="POST",
            body=json.dumps(fb).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert st_fb == 202

        jsonl_path = tmp_path / "events-2026-06-15.jsonl"
        assert jsonl_path.is_file()
        raw_text = jsonl_path.read_text(encoding="utf-8")
        # Never persist client IP, User-Agent, tokens, emails, raw URLs, or passwords
        assert "127.0.0.1" not in raw_text
        assert "SecretBrowser" not in raw_text
        assert "secret-should-drop" not in raw_text
        assert "pw123" not in raw_text
        assert "ghp_1234567890abcdef" not in raw_text
        assert "user@example.com" not in raw_text
        assert "me@example.com" not in raw_text
        assert "192.168.1.99" not in raw_text
        assert "https://private.local" not in raw_text

        records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
        assert len(records) == 4
        assert "password" not in records[0]["features"]
        assert records[2]["frames"][0]["file"] == "osprey/controller.py"
    finally:
        server.shutdown()
        server.server_close()


def test_ingest_server_enforces_size_schema_and_rate_limits(tmp_path: Path) -> None:
    state = ingest_mod.CollectorState(tmp_path, max_rpm=3)
    server = ingest_mod.create_server("127.0.0.1", 0, state)
    base_url, _ = _start_server(server)
    try:
        oversized = b'{"x":"' + (b"a" * (16 * 1024 + 32)) + b'"}'
        st_big, _ = _http_request(
            f"{base_url}/v1/events",
            method="POST",
            body=oversized,
            headers={"Content-Type": "application/json"},
        )
        assert st_big == 413

        st_bad_json, _ = _http_request(
            f"{base_url}/v1/events",
            method="POST",
            body=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
        assert st_bad_json == 400

        bad_app = _heartbeat(app="unknown-app")
        st_bad_app, _ = _http_request(
            f"{base_url}/v1/events",
            method="POST",
            body=json.dumps(bad_app).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert st_bad_app == 400

        # 4th request in same minute must hit 429
        st_429, _ = _http_request(
            f"{base_url}/v1/events",
            method="POST",
            body=json.dumps(_heartbeat()).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert st_429 == 429
    finally:
        server.shutdown()
        server.server_close()


def test_ingest_latest_json_caches_and_counts_without_persisting_ips(tmp_path: Path) -> None:
    calls = 0

    def fake_fetch(app: str, _url: str | None) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"app": app, "repo": "grayslawson/osprey", "version": "0.10.0", "tag_name": "v0.10.0"}

    fixed_now = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)
    state = ingest_mod.CollectorState(
        tmp_path,
        max_rpm=20,
        trust_proxy=True,
        latest_fetcher=fake_fetch,
        clock=lambda: fixed_now,
    )
    server = ingest_mod.create_server("127.0.0.1", 0, state)
    base_url, _ = _start_server(server)
    try:
        st1, data1 = _http_request(
            f"{base_url}/v1/latest.json?app=osprey&v=0.9.9&os=linux",
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        st2, data2 = _http_request(
            f"{base_url}/v1/latest.json?app=osprey&v=0.9.9&os=linux",
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        st3, _ = _http_request(
            f"{base_url}/v1/latest.json?app=osprey&nocount=1",
            headers={"X-Forwarded-For": "203.0.113.20"},
        )
        assert st1 == st2 == st3 == 200
        assert data1["version"] == data2["version"] == "0.10.0"
        assert calls == 1  # cached

        counts_path = tmp_path / "update-checks-2026-06-15.json"
        raw = counts_path.read_text(encoding="utf-8")
        assert "203.0.113.10" not in raw
        assert "203.0.113.20" not in raw
        counts = json.loads(raw)
        assert counts["total_checks"] == 2
        assert counts["approx_unique_ips"] == 1
        assert counts["by_app"]["osprey"] == 2
        assert counts["by_version"]["0.9.9"] == 2
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_snapshot_and_http_endpoints(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    recent_iso = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    events = [
        _heartbeat(app="osprey", version="0.10.0", install_id="11111111-1111-4111-8111-111111111111", received_at=recent_iso),
        _heartbeat(app="raptor-vision", version="0.9.0", install_id="22222222-2222-4222-8222-222222222222", received_at=recent_iso),
        _heartbeat(app="osprey", version="0.10.0", install_id="99999999-9999-4999-8999-999999999999", received_at=recent_iso, internal=True),
        _crash(app="osprey", version="0.10.0", install_id="11111111-1111-4111-8111-111111111111", received_at=recent_iso),
    ]
    (tmp_path / "events-2026-06-15.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    (tmp_path / "update-checks-2026-06-15.json").write_text(
        json.dumps({"date": "2026-06-15", "total_checks": 5, "approx_unique_ips": 3, "by_app": {"osprey": 5}}),
        encoding="utf-8",
    )

    snap = dashboard_mod.build_dashboard_snapshot(events, window="30d", now=now)
    assert snap["kpis"]["unique_installs"] == 2
    assert snap["excluded_events"] == 1
    assert snap["kpis"]["heartbeats"] == 2
    assert snap["kpis"]["crashes"] == 1
    assert snap["by_version"][0]["version"] == "0.10.0"

    snap_osprey = dashboard_mod.build_dashboard_snapshot(events, window="30d", app_filter="osprey", now=now)
    assert snap_osprey["kpis"]["unique_installs"] == 1

    state = dashboard_mod.DashboardState(
        tmp_path,
        traffic_fetcher=lambda token="": {"available": True, "generated_at": "2026-06-15T12:00:00Z", "token_configured": bool(token), "repos": []},
    )
    server = dashboard_mod.create_server("127.0.0.1", 0, state)
    base_url, _ = _start_server(server)
    try:
        st_h, health = _http_request(f"{base_url}/health")
        assert st_h == 200 and health["ok"] is True

        st_s, api_snap = _http_request(f"{base_url}/api/snapshot?window=all")
        assert st_s == 200 and "kpis" in api_snap

        st_t, traffic = _http_request(f"{base_url}/api/traffic")
        assert st_t == 200 and traffic["available"] is True

        html_text = urllib.request.urlopen(f"{base_url}/", timeout=5.0).read().decode("utf-8")
        assert "#090d16" in html_text
        assert "#38bdf8" in html_text
        assert "#34d399" in html_text
        assert "#f59e0b" in html_text
        assert "Auto-Triage Problems" in html_text
    finally:
        server.shutdown()
        server.server_close()


def test_triage_planning_scrubbing_routing_and_dedup(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    old = (now - timedelta(hours=200)).isoformat().replace("+00:00", "Z")
    fp_osprey = "b" * 64
    fp_raptor = "c" * 64
    install_secret = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    events = [
        _crash(
            app="osprey",
            install_id=install_secret,
            fingerprint=fp_osprey,
            message="Connect failed https://cam.local/rtsp?pass=1 alice@example.com ghp_1234567890abcdef 10.1.2.3 /home/alice/cfg.json",
            received_at=recent,
        )
        for _ in range(3)
    ] + [
        _crash(app="raptor-vision", install_id=install_secret, fingerprint=fp_raptor, received_at=recent)
        for _ in range(3)
    ] + [
        # Below threshold (2 < 3)
        _crash(app="kestrel", fingerprint="d" * 64, received_at=recent),
        _crash(app="kestrel", fingerprint="d" * 64, received_at=recent),
        # Outside 168h rolling window
        _crash(app="kestrel", fingerprint="e" * 64, received_at=old),
        _crash(app="kestrel", fingerprint="e" * 64, received_at=old),
        _crash(app="kestrel", fingerprint="e" * 64, received_at=old),
    ]

    candidates = triage_mod.plan_triage_issues(events, now=now, window_hours=168, crash_min=3, min_installs=1)
    assert len(candidates) == 2
    repos = {c["app"]: c["repo"] for c in candidates}
    assert repos == {
        "osprey": "grayslawson/osprey",
        "raptor-vision": "grayslawson/raptor-vision",
    }

    body = triage_mod.render_issue_body(candidates[0], window_hours=168)
    assert install_secret not in body
    assert "https://cam.local" not in body
    assert "alice@example.com" not in body
    assert "ghp_1234567890abcdef" not in body
    assert "10.1.2.3" not in body
    assert "/home/alice" not in body
    assert "<!-- telemetry-fp: " in body

    # Verify dedup: existing open osprey issue is PATCHed; missing raptor-vision issue is POSTed.
    expected_osprey_fp = hashlib.sha256(f"osprey::{fp_osprey}".encode("utf-8")).hexdigest()
    requests_log: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_gh(method: str, url: str, _token: str, payload: Any) -> tuple[int, Any]:
        requests_log.append((method, url, payload))
        if method == "GET" and "/repos/grayslawson/osprey/issues?" in url:
            return 200, [
                {
                    "number": 42,
                    "state": "open",
                    "title": "[telemetry] osprey: old",
                    "html_url": "https://github.com/grayslawson/osprey/issues/42",
                    "body": f"counts\n\n<!-- telemetry-fp: {expected_osprey_fp} -->",
                }
            ]
        if method == "GET" and "/repos/grayslawson/raptor-vision/issues?" in url:
            return 200, []
        if method == "GET" and "/labels/telemetry-auto" in url:
            return 404, {}
        if method == "POST" and url.endswith("/labels"):
            return 201, {"name": "telemetry-auto"}
        if method == "PATCH" and "/issues/42" in url:
            return 200, {"number": 42}
        if method == "POST" and "/repos/grayslawson/raptor-vision/issues" in url:
            return 201, {
                "number": 7,
                "title": payload["title"],
                "html_url": "https://github.com/grayslawson/raptor-vision/issues/7",
            }
        return 404, {}

    state_file = tmp_path / "triage-state.json"
    result = triage_mod.sync_triage_issues(
        events=events,
        state_path=state_file,
        gh_token="fake-token",
        window_hours=168,
        crash_min=3,
        max_new_per_run=5,
        github_request=fake_gh,
        now=now,
    )
    assert result["ok"] is True
    assert result["last_run"]["updated"] == 1
    assert result["last_run"]["created"] == 1
    assert state_file.is_file()
    assert any(m == "PATCH" and "/osprey/issues/42" in u for m, u, _ in requests_log)
    assert any(m == "POST" and u.endswith("/raptor-vision/issues") for m, u, _ in requests_log)


def test_triage_fail_open_on_github_error_and_reopen_closed(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    closed_at = (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    fp = "f" * 64
    hashed = hashlib.sha256(f"osprey::{fp}".encode("utf-8")).hexdigest()
    events = [_crash(app="osprey", fingerprint=fp, received_at=recent) for _ in range(3)]

    def fake_err(_method: str, _url: str, _token: str, _payload: Any) -> tuple[int, Any]:
        return 500, {"message": "boom"}

    err_res = triage_mod.sync_triage_issues(
        events=events,
        state_path=tmp_path / "err-state.json",
        gh_token="tok",
        github_request=fake_err,
        now=now,
    )
    assert err_res["ok"] is False
    assert err_res["last_run"]["failed"] == 1

    def fake_reopen(method: str, url: str, _token: str, payload: Any) -> tuple[int, Any]:
        if method == "GET" and "/issues?" in url:
            return 200, [
                {
                    "number": 9,
                    "state": "closed",
                    "closed_at": closed_at,
                    "title": "[telemetry] osprey: boom",
                    "html_url": "https://github.com/grayslawson/osprey/issues/9",
                    "body": f"<!-- telemetry-fp: {hashed} -->",
                }
            ]
        if method == "PATCH" and "/issues/9" in url:
            assert payload["state"] == "open"
            return 200, {"number": 9}
        return 404, {}

    reopen_res = triage_mod.sync_triage_issues(
        events=events,
        state_path=tmp_path / "reopen-state.json",
        gh_token="tok",
        github_request=fake_reopen,
        now=now,
    )
    assert reopen_res["ok"] is True
    assert reopen_res["last_run"]["reopened"] == 1


def test_autofix_workflow_yaml_and_repo_policy() -> None:
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    # YAML parses unquoted `on:` as boolean True or string "on".
    triggers = data.get("on", data.get(True))
    assert isinstance(triggers, dict)
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers

    raw_wf = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "ANTHROPIC_API_KEY" in raw_wf
    assert "OPENAI_API_KEY" in raw_wf
    assert "GEMINI_API_KEY" in raw_wf
    assert "ruff check ." in raw_wf
    assert "pytest" in raw_wf
    assert "scripts/validate-repo.sh" in raw_wf
    assert "Fixes #" in raw_wf
    assert "gh pr merge --auto --squash" in raw_wf

    # Ensure none of our delivered files mention forbidden private environment names.
    forbidden = ("pd" + "-nixos", "pd" + "_nixos", "fin" + "ch")
    for p in (INGEST_PATH, DASHBOARD_PATH, INDEX_HTML_PATH, TRIAGE_PATH, WORKFLOW_PATH, NIX_MODULE_PATH, README_PATH):
        text = p.read_text(encoding="utf-8").lower()
        for token in forbidden:
            assert token not in text, f"forbidden token in {p}"
