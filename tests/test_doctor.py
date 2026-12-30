"""Contract tests for the read-only Osprey doctor command."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests_support import doctor_fixture_environment


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "osprey-doctor.sh"
DOCTOR = SCRIPT


@pytest.fixture(autouse=True, params=["script", "python"])
def _implementation(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory,
                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Every contract test runs against the shell launcher and against `osprey doctor` (spec 002 T006)."""
    if request.param == "python":
        wrapper = tmp_path_factory.mktemp("doctor-py") / "osprey-doctor"
        paths = os.pathsep.join([str(ROOT / "src"), str(ROOT / "pyunifiwire" / "src")])
        wrapper.write_text(f'#!/bin/sh\nPYTHONPATH={paths} exec {sys.executable} -m osprey doctor "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        monkeypatch.setitem(globals(), "DOCTOR", wrapper)
        if request.node.name.startswith("test_launcher_without_the_controller"):
            pytest.skip("only the shell launcher ships without the controller")


def _fake_runtime(tmp_path: Path, *, curl_ok: bool = True) -> dict[str, str]:
    """Provide deterministic host tools while retaining the real Python binary."""

    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "docker").write_text("#!/bin/sh\n[ \"$1 $2\" = 'compose version' ]\n", encoding="utf-8")
    (tools / "ip").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "ss").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    curl_status = "exit 0" if curl_ok else "exit 1"
    (tools / "curl").write_text(f"#!/bin/sh\n{curl_status}\n", encoding="utf-8")
    for tool in tools.iterdir():
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    current_path = os.environ.get("PATH", "")
    return {"PATH": f"{tools}:{current_path}"}


def _config(path: Path) -> None:
    path.write_text(json.dumps({"host": "192.0.2.10"}) + "\n", encoding="utf-8")


def _run(tmp_path: Path, *args: str, curl_ok: bool = True) -> subprocess.CompletedProcess[str]:
    config = tmp_path / "osprey.json"
    _config(config)
    environment = os.environ.copy()
    environment.update(doctor_fixture_environment(tmp_path, curl_ok=curl_ok))
    return subprocess.run(
        [str(DOCTOR), "--config", str(config), *args],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


def test_healthy_doctor_reports_callback_and_frigate(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        "--host",
        "192.0.2.10",
        "--camera",
        "192.0.2.20",
        "--callback",
        "http://192.0.2.10:8000/health",
        "--frigate",
        "http://frigate.example.test:5000",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK      callback URL responded" in result.stdout
    assert "OK      Frigate API responded" in result.stdout


def test_unreachable_callback_is_a_required_error(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        "--host",
        "192.0.2.10",
        "--callback",
        "http://192.0.2.10:8000/health",
        curl_ok=False,
    )

    assert result.returncode == 1
    assert "ERROR   callback URL did not respond" in result.stdout


def test_invalid_host_and_callback_url_report_independent_errors(tmp_path: Path) -> None:
    result = _run(tmp_path, "--host", "0.0.0.0", "--callback", "ftp://invalid")

    assert result.returncode == 1
    assert "ERROR   --host must be a concrete LAN address" in result.stdout
    assert "ERROR   callback URL must start with http:// or https://" in result.stdout


def test_invalid_config_and_port_are_reported_without_short_circuiting(tmp_path: Path) -> None:
    config = tmp_path / "invalid.json"
    config.write_text("not-json\n", encoding="utf-8")
    environment = os.environ.copy()
    environment.update(_fake_runtime(tmp_path))
    result = subprocess.run(
        [str(DOCTOR), "--host", "192.0.2.10", "--config", str(config), "--ports", "bad"],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 1
    assert "ERROR   configuration is invalid" in result.stdout
    assert "ERROR   invalid port in --ports: bad" in result.stdout


def test_unreachable_frigate_is_a_warning_when_other_checks_pass(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        "--host",
        "192.0.2.10",
        "--frigate",
        "http://frigate.example.test:5000",
        curl_ok=False,
    )

    assert result.returncode == 0
    assert "WARNING Frigate API did not respond" in result.stdout


def test_missing_container_runtime_is_only_a_warning(tmp_path: Path) -> None:
    config = tmp_path / "osprey.json"
    _config(config)
    environment = os.environ.copy()
    environment.update(doctor_fixture_environment(tmp_path))
    tools = Path(environment["PATH"].split(":", 1)[0])
    for name in ("docker", "podman"):
        (tools / name).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    result = subprocess.run(
        [str(DOCTOR), "--host", "192.0.2.10", "--config", str(config)],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )

    # Native installs (wheel, NixOS, Proxmox) and the container itself have no compose.
    assert result.returncode == 0, result.stdout
    assert "WARNING neither Docker Compose nor Podman Compose is available" in result.stdout


def test_launcher_without_the_controller_warns_instead_of_failing(tmp_path: Path) -> None:
    # Homebrew and Chocolatey install the launcher scripts without the controller.
    launcher = tmp_path / "bin" / "osprey-doctor.sh"
    launcher.parent.mkdir()
    launcher.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    launcher.chmod(0o755)
    config = tmp_path / "osprey.json"
    _config(config)
    environment = os.environ.copy()
    environment.update(doctor_fixture_environment(tmp_path))
    result = subprocess.run(
        [str(launcher), "--host", "192.0.2.10", "--config", str(config)],
        cwd=tmp_path, env=environment, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "WARNING configuration not validated" in result.stdout
    assert "ERROR" not in result.stdout


def test_route_and_http_checks_work_without_ip_or_curl(tmp_path: Path) -> None:
    # The release image has python3 but neither ip nor curl.
    import http.server
    import shutil
    import threading

    tools = tmp_path / "bare"
    tools.mkdir()
    for name in ("sh", "python3", "awk", "sed", "tr", "grep", "cat", "dirname", "id", "cut", "head"):
        found = shutil.which(name)
        if found:
            (tools / name).symlink_to(found)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        result = subprocess.run(
            ["sh", str(DOCTOR), "--host", "192.0.2.10", "--camera", "127.0.0.1",
             "--callback", f"http://127.0.0.1:{server.server_port}/", "--config", str(tmp_path / "none.json")],
            cwd=tmp_path, env={"PATH": str(tools)}, text=True, capture_output=True, check=False,
        )
    finally:
        server.shutdown()
    assert "OK      camera has a kernel route: 127.0.0.1" in result.stdout, result.stdout + result.stderr
    assert "OK      callback URL responded" in result.stdout, result.stdout + result.stderr


def test_invalid_scheme_never_probes_and_frigate_trailing_slash_is_stripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from osprey import doctor

    probed: list[str] = []

    def fake_http_ok(url: str) -> bool:
        probed.append(url)
        return True

    monkeypatch.setattr(doctor, "_http_ok", fake_http_ok)
    config = tmp_path / "osprey.json"
    _config(config)
    code = doctor.run(
        ["--host", "192.0.2.10", "--config", str(config),
         "--callback", "ftp://invalid", "--frigate", "http://frigate.example.test:5000/"],
        env={},
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "ftp://invalid" not in probed
    assert probed == ["http://frigate.example.test:5000/api/version"]
    assert "OK      Frigate API responded: http://frigate.example.test:5000" in out


def test_onvif_read_only_uses_parsed_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from osprey import doctor

    config = tmp_path / "osprey.json"
    config.write_text(json.dumps({"host": "192.0.2.10", "ports": {"onvif_read_only": None}, "name": '"onvif_read_only": 8001'}))
    doctor.run(["--host", "192.0.2.10", "--config", str(config)], env={})
    out = capsys.readouterr().out
    assert "read-only ONVIF persona is on" not in out

    config.write_text(json.dumps({"host": "192.0.2.10", "ports": {"onvif_read_only": 8001}}))
    doctor.run(["--host", "192.0.2.10", "--config", str(config)], env={})
    out = capsys.readouterr().out
    assert "read-only ONVIF persona is on" in out


def test_doctor_validates_cameras_mqtt_and_port_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import shutil
    from osprey import doctor

    monkeypatch.setattr(shutil, "which", lambda name: "ss" if name == "ss" else None)
    monkeypatch.setattr(doctor, "_listening", lambda _port: False)
    config = tmp_path / "osprey.json"
    config.write_text(json.dumps({"host": "192.0.2.10", "cameras": [{"mac": "bad"}]}))
    code = doctor.run(["--host", "192.0.2.10", "--config", str(config), "--ports", "7442, 70000"], env={})
    out = capsys.readouterr().out
    assert code == 1
    assert "ERROR   configuration is invalid" in out
    assert "OK      TCP port 7442 is available" in out
    assert "ERROR   invalid port in --ports: 70000" in out


def test_doctor_json_loopback_state_dir_and_cert_expiry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import datetime
    from osprey import doctor

    config = tmp_path / "osprey.json"
    _config(config)
    state = tmp_path / "state"
    state.mkdir()

    valid_cert = state / "valid.pem"
    soon_cert = state / "soon.pem"
    expired_cert = state / "expired.pem"
    for p in (valid_cert, soon_cert, expired_cert):
        p.write_text("-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n", encoding="utf-8")

    now = datetime.datetime.now(datetime.timezone.utc)
    expiries = {
        valid_cert: now + datetime.timedelta(days=90),
        soon_cert: now + datetime.timedelta(days=10),
        expired_cert: now - datetime.timedelta(days=1),
    }
    monkeypatch.setattr(doctor, "_cert_not_after", lambda p: expiries[Path(p)])

    code = doctor.run(
        ["--host", "127.0.0.1", "--config", str(config), "--state-dir", str(state),
         "--cert", str(valid_cert), "--json"],
        env={},
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0 and payload["ok"] is True and payload["errors"] == 0
    messages = [c["message"] for c in payload["checks"]]
    assert any("loopback" in m for m in messages)
    assert any("state directory is writable" in m for m in messages)
    assert any("TLS certificate is valid until" in m for m in messages)

    code = doctor.run(
        ["--host", "::1", "--config", str(config), "--cert", str(soon_cert), "--json"],
        env={},
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0 and payload["warnings"] >= 2
    assert any("expires in" in c["message"] for c in payload["checks"] if c["status"] == "warning")

    code = doctor.run(
        ["--host", "localhost", "--config", str(config), "--cert", str(expired_cert), "--json"],
        env={},
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["ok"] is False and payload["errors"] >= 1
    assert any("has expired" in c["message"] for c in payload["checks"] if c["status"] == "error")

    not_a_dir = tmp_path / "file-not-dir"
    not_a_dir.write_text("x", encoding="utf-8")
    code = doctor.run(
        ["--host", "192.0.2.10", "--config", str(config), "--state-dir", str(not_a_dir), "--json"],
        env={},
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and any("not a directory" in c["message"] for c in payload["checks"])
