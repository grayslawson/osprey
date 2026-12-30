"""Unit tests for opt-in telemetry and sanitized bug reporting in Osprey."""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import TracebackType
from typing import Any

import pytest

from osprey import cli, telemetry


def _make_exception(msg: str) -> tuple[type[BaseException], BaseException, TracebackType | None]:
    try:
        raise RuntimeError(msg)
    except RuntimeError as exc:
        return type(exc), exc, exc.__traceback__


def test_disabled_by_default_zero_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_open(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network must not be called when telemetry is disabled")

    monkeypatch.setattr(urllib.request, "urlopen", fail_open)
    monkeypatch.setattr(urllib.request, "build_opener", fail_open)

    client = telemetry.TelemetryClient(tmp_path, env={})
    assert client.enabled is False
    assert client.endpoint is None
    assert client.should_send_heartbeat() is False
    assert client.send_heartbeat({"assist": True}) is False
    assert client.send_heartbeat_async({"assist": True}) is None
    exc_type, exc_val, exc_tb = _make_exception("boom")
    assert client.report_exception(exc_type, exc_val, exc_tb) is False


def test_validate_endpoint_rules() -> None:
    assert telemetry.validate_endpoint("https://telemetry.example.org/ingest") == "https://telemetry.example.org/ingest"
    assert telemetry.validate_endpoint("http://127.0.0.1:8080/ingest") == "http://127.0.0.1:8080/ingest"
    assert telemetry.validate_endpoint("http://localhost:9000/v1") == "http://localhost:9000/v1"
    assert telemetry.validate_endpoint("http://[::1]:9000/v1") == "http://[::1]:9000/v1"

    for bad in (
        "",
        "http://telemetry.example.org/ingest",
        "http://192.0.2.10/ingest",
        "ftp://telemetry.example.org/ingest",
        "https://user:pass@telemetry.example.org/ingest",
        "https://telemetry.example.org/ingest#frag",
        "https://telemetry.example.org/in gest",
        "https:///no-host",
    ):
        with pytest.raises(ValueError):
            telemetry.validate_endpoint(bad)


def test_no_redirect_handler_refuses_redirects() -> None:
    handler = telemetry._NoRedirectHandler()
    req = urllib.request.Request("https://telemetry.example.org/ingest")
    with pytest.raises(urllib.error.HTTPError, match="redirect refused"):
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.org/")


def test_post_json_failure_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    class BoomOpener:
        def open(self, req: Any, timeout: float = 0) -> Any:
            raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: BoomOpener())
    assert telemetry._post_json("https://telemetry.example.org/ingest", {"event": "test"}) is False


def test_heartbeat_schema_and_24h_rate_limit(tmp_path: Path) -> None:
    sent: list[tuple[str, dict[str, Any]]] = []
    now = [1_700_000_000.0]

    def fake_poster(url: str, payload: dict[str, Any], timeout: float) -> bool:
        assert timeout == telemetry.TIMEOUT_SEC
        sent.append((url, payload))
        return True

    client = telemetry.TelemetryClient(
        tmp_path,
        env={
            telemetry.ENV_ENABLED: "1",
            telemetry.ENV_ENDPOINT: "https://telemetry.example.org/ingest",
        },
        poster=fake_poster,
        clock=lambda: now[0],
    )
    assert client.enabled is True
    features: dict[str, bool | str] = {
        "assist": True,
        "mqtt": False,
        "sentry": True,
        "privacy_zones": True,
        "multi_camera": False,
        "onvif_read_only": False,
        "camera_count_bucket": "1",
    }
    assert client.send_heartbeat(features) is True
    assert len(sent) == 1
    url, payload = sent[0]
    assert url == "https://telemetry.example.org/ingest"
    assert set(payload) == {
        "schema_version",
        "event",
        "app",
        "version",
        "install_id",
        "os",
        "arch",
        "python",
        "install_method",
        "features",
    }
    assert payload["schema_version"] == 1
    assert payload["event"] == "install_heartbeat"
    assert payload["app"] == "osprey"
    assert payload["features"] == features
    assert uuid.UUID(payload["install_id"]).version == 4

    # Same day: rate-limited.
    now[0] += 3600.0
    assert client.send_heartbeat(features) is False
    assert len(sent) == 1

    # Persisted across restarts.
    reloaded = telemetry.TelemetryClient(
        tmp_path,
        env={
            telemetry.ENV_ENABLED: "1",
            telemetry.ENV_ENDPOINT: "https://telemetry.example.org/ingest",
        },
        poster=fake_poster,
        clock=lambda: now[0],
    )
    assert reloaded.install_id == payload["install_id"]
    assert reloaded.send_heartbeat(features) is False

    # After 24h: sends again.
    now[0] += telemetry.HEARTBEAT_INTERVAL_SEC
    assert reloaded.send_heartbeat(features) is True
    assert len(sent) == 2


def test_config_telemetry_fallback_and_env_override(tmp_path: Path) -> None:
    client_cfg = telemetry.TelemetryClient(
        tmp_path,
        env={},
        config_telemetry={"enabled": True, "endpoint": "https://cfg.example.org/in"},
    )
    assert client_cfg.enabled is True
    assert client_cfg.endpoint == "https://cfg.example.org/in"
    assert client_cfg.status().source == "config"

    client_env_off = telemetry.TelemetryClient(
        tmp_path,
        env={telemetry.ENV_ENABLED: "0"},
        config_telemetry={"enabled": True, "endpoint": "https://cfg.example.org/in"},
    )
    assert client_env_off.enabled is False
    assert client_env_off.status().source == "env"


def test_strict_pii_secret_and_path_redaction() -> None:
    raw = (
        "connect rtsp://admin:SuperSecret!@192.0.2.44:554/s0 failed for "
        "aa:bb:cc:dd:ee:ff / AA-BB-CC-DD-EE-FF / aabb.ccdd.eeff "
        "ipv6 [fe80::1%eth0] and 2001:db8::42 "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secret "
        "Authorization: Basic dXNlcjpwYXNz "
        "Digest username=\"admin\", response=\"deadbeef\" "
        "password=\"my pass\" api_key=sk-9999 token='tok-123' cookie=sid=xyz "
        "unix /home/alice/projects/osprey/src/osprey/controller.py "
        "other /Users/bob/.config/secret.json "
        r"win C:\Users\alice\osprey\src\osprey\main.py"
    )
    safe = telemetry.sanitize_text(raw)
    for leaked in (
        "SuperSecret!",
        "192.0.2.44",
        "aa:bb:cc:dd:ee:ff",
        "AA-BB-CC-DD-EE-FF",
        "aabb.ccdd.eeff",
        "fe80::1",
        "2001:db8::42",
        "eyJhbGciOiJIUzI1NiJ9",
        "dXNlcjpwYXNz",
        "deadbeef",
        "my pass",
        "sk-9999",
        "tok-123",
        "sid=xyz",
        "/home/alice",
        "/Users/bob",
        "C:\\Users\\alice",
    ):
        assert leaked not in safe, f"leaked {leaked!r} in {safe!r}"
    assert "osprey/controller.py" in safe
    assert "osprey/main.py" in safe
    assert "[path]/secret.json" in safe
    assert "[ip]" in safe
    assert "[mac]" in safe


def test_crash_report_omits_source_lines_and_locals(tmp_path: Path) -> None:
    secret_local_value = "TOP_SECRET_LOCAL_DO_NOT_SEND"
    assert secret_local_value  # stays in frame locals only
    exc_type, exc_val, exc_tb = _make_exception("camera at 192.0.2.15 failed")
    client = telemetry.TelemetryClient(tmp_path, env={})
    report = client.build_crash_report(exc_type, exc_val, exc_tb)
    serialized = json.dumps(report)
    assert secret_local_value not in serialized
    assert "192.0.2.15" not in serialized
    assert len(report["fingerprint"]) == 64
    assert report["frames"]
    for frame in report["frames"]:
        assert set(frame) == {"file", "line", "func"}


def test_crash_deduplication_and_daily_cap(tmp_path: Path) -> None:
    sent: list[dict[str, Any]] = []
    now = [1_700_000_000.0]

    def fake_poster(url: str, payload: dict[str, Any], timeout: float) -> bool:
        sent.append(payload)
        return True

    client = telemetry.TelemetryClient(
        tmp_path,
        env={
            telemetry.ENV_ENABLED: "1",
            telemetry.ENV_ENDPOINT: "https://telemetry.example.org/ingest",
        },
        poster=fake_poster,
        clock=lambda: now[0],
    )

    exc_type, exc_val, exc_tb = _make_exception("same error")
    assert client.report_exception(exc_type, exc_val, exc_tb) is True
    assert client.report_exception(exc_type, exc_val, exc_tb) is False  # same fp within 1h
    assert len(sent) == 1

    # After 1h cooldown, same fingerprint can be reported again.
    now[0] += telemetry.FINGERPRINT_COOLDOWN_SEC + 1.0
    assert client.report_exception(exc_type, exc_val, exc_tb) is True
    assert len(sent) == 2

    # Different exceptions until daily cap (20 total in 24h window).
    for i in range(25):
        custom = type(f"CustomError{i}", (Exception,), {})
        err = custom(f"boom {i}")
        client.report_exception(custom, err, None)
    assert len(sent) == telemetry.MAX_CRASHES_PER_DAY

    # Normal exits are ignored.
    assert client.report_exception(KeyboardInterrupt, KeyboardInterrupt(), None) is False
    assert client.report_exception(SystemExit, SystemExit(0), None) is False

    # After 24h, cap resets.
    now[0] += telemetry.HEARTBEAT_INTERVAL_SEC + 1.0
    err_after = ValueError("next day")
    assert client.report_exception(ValueError, err_after, None) is True


def test_install_excepthooks_chains_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prev_sys_calls: list[str] = []
    prev_thread_calls: list[str] = []
    posted: list[dict[str, Any]] = []

    def prev_sys(et: Any, ev: Any, tb: Any) -> None:
        prev_sys_calls.append(et.__name__)

    def prev_thread(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not None:
            prev_thread_calls.append(args.exc_type.__name__)

    monkeypatch.setattr(sys, "excepthook", prev_sys)
    monkeypatch.setattr(threading, "excepthook", prev_thread)

    def _record_post(url: str, payload: dict[str, Any], timeout: float) -> bool:
        posted.append(payload)
        return True

    client = telemetry.TelemetryClient(
        tmp_path,
        env={
            telemetry.ENV_ENABLED: "1",
            telemetry.ENV_ENDPOINT: "https://telemetry.example.org/ingest",
        },
        poster=_record_post,
    )
    telemetry.install_excepthooks(client)

    exc_type, exc_val, exc_tb = _make_exception("sys crash")
    sys.excepthook(exc_type, exc_val, exc_tb)
    assert prev_sys_calls == ["RuntimeError"]
    assert len(posted) == 1

    # Trigger threading hook via a real daemon thread with a different exception type.
    def worker() -> None:
        raise KeyError("thread crash")

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=2.0)
    assert prev_thread_calls == ["KeyError"]


def test_detect_features_and_buckets(tmp_path: Path) -> None:
    (tmp_path / "privacy.json").write_text(json.dumps({"AABBCCDDEEFF": [{"name": "bed", "preset": 1}]}))
    cfg = {
        "assist": {"enabled": True},
        "mqtt": {"enabled": True},
        "sentry": {"enabled": False},
        "ports": {"onvif_read_only": 8001},
        "cameras": [{"mac": "AABBCCDDEEFF"}, {"mac": "112233445566"}],
    }
    feats = telemetry.detect_features(config_data=cfg, state_dir=tmp_path)
    assert feats == {
        "assist": True,
        "mqtt": True,
        "sentry": False,
        "privacy_zones": True,
        "multi_camera": True,
        "onvif_read_only": True,
        "camera_count_bucket": "2-4",
    }
    assert telemetry.camera_count_bucket(0) == "0"
    assert telemetry.camera_count_bucket(1) == "1"
    assert telemetry.camera_count_bucket(5) == "5+"


def test_build_bug_report_offline_and_redacted(tmp_path: Path) -> None:
    client = telemetry.TelemetryClient(tmp_path, env={})
    _, exc, _ = _make_exception("failed connecting to rtsp://u:pw@192.0.2.5/live")
    report = client.build_bug_report(exc, features={"assist": False}, extra_info={"note": "/home/alice/x.json"})
    assert report["event"] == "bug_report"
    assert report["telemetry_enabled"] is False
    assert "install_id" not in report
    assert "endpoint" not in report
    text = json.dumps(report)
    assert "192.0.2.5" not in text
    assert "u:pw" not in text
    assert "/home/alice" not in text


def test_osprey_cli_telemetry_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = {"OSPREY_STATE_DIR": str(tmp_path)}
    assert cli.main(["telemetry", "status", "--json"], env=env) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["enabled"] is False
    first_id = st["install_id"]

    # Non-https rejected.
    assert cli.main(["telemetry", "enable", "--endpoint", "http://telemetry.example.org/in"], env=env) == 2
    assert "invalid telemetry endpoint" in capsys.readouterr().err

    # Enable, check status, preview, reset-id, disable.
    assert cli.main(["telemetry", "enable", "--endpoint", "https://telemetry.example.org/in"], env=env) == 0
    capsys.readouterr()

    assert cli.main(["telemetry", "status"], env=env) == 0
    out = capsys.readouterr().out
    assert "enabled" in out
    assert "https://telemetry.example.org/in" in out

    assert cli.main(["telemetry", "preview"], env=env) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["event"] == "install_heartbeat"
    assert preview["app"] == "osprey"

    assert cli.main(["telemetry", "reset-id"], env=env) == 0
    capsys.readouterr()
    assert cli.main(["telemetry", "status", "--json"], env=env) == 0
    assert json.loads(capsys.readouterr().out)["install_id"] != first_id

    assert cli.main(["telemetry", "disable"], env=env) == 0
    capsys.readouterr()
    assert cli.main(["telemetry", "status", "--json"], env=env) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False

    out_file = tmp_path / "bug.json"
    assert cli.main(["telemetry", "report", "--out", str(out_file)], env=env) == 0
    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["event"] == "bug_report"
    assert "install_id" not in report


def test_heartbeat_loop_noop_when_disabled(tmp_path: Path) -> None:
    called = False

    def poster(url: str, payload: dict[str, Any], timeout: float) -> bool:
        nonlocal called
        called = True
        return True

    client = telemetry.TelemetryClient(tmp_path, env={}, poster=poster)
    assert client.start_heartbeat_loop(initial_backoff=0.01, max_backoff=0.05) is None
    assert called is False
    client.stop()


def test_heartbeat_loop_retries_with_backoff_and_logs_warning_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    attempts = 0
    succeeded = threading.Event()
    now = [1_700_000_000.0]

    def flaky_poster(url: str, payload: dict[str, Any], timeout: float) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return False
        succeeded.set()
        return True

    client = telemetry.TelemetryClient(
        tmp_path,
        env={
            telemetry.ENV_ENABLED: "1",
            telemetry.ENV_ENDPOINT: "https://telemetry.example.org/ingest",
        },
        poster=flaky_poster,
        clock=lambda: now[0],
    )
    with caplog.at_level("WARNING", logger="osprey.telemetry"):
        thread = client.start_heartbeat_loop(
            features={"assist": True},
            initial_backoff=0.01,
            max_backoff=0.05,
        )
        assert thread is not None
        assert succeeded.wait(timeout=2.0), f"expected retry to succeed (attempts={attempts})"
        client.stop(timeout=2.0)

    assert attempts == 3
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, f"expected single rate-limited warning per outage, got {warnings}"
    assert client.status().last_heartbeat_at == now[0]
