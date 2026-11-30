"""The Home Assistant app builds Assist's config from its options, the Supervisor's broker and the user's file."""

from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

import assist.config as acfg

_path = Path(__file__).resolve().parents[2] / "homeassistant" / "addon" / "osprey" / "assist-config.py"
_spec = importlib.util.spec_from_file_location("assist_config_script", _path)
assert _spec and _spec.loader
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def _supervisor(reply: dict[str, Any], seen: list[str]) -> HTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(f"{self.path} {self.headers.get('Authorization')}")
            body = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture(autouse=True)
def _no_user_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(script, "USER_FILE", tmp_path / "none.json")
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)


def _run(tmp_path: Path, options: dict[str, Any] | None = None) -> dict[str, Any]:
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps(options or {"onvif_port": 8123}))
    assert script.main([str(opts), str(tmp_path / "assist"), str(tmp_path / "osprey")]) == 0
    config: dict[str, Any] = json.loads((tmp_path / "assist" / "osprey-assist.json").read_text())
    return config


def test_defaults_point_at_this_apps_osprey_and_pass_assists_own_validation(tmp_path: Path) -> None:
    config = _run(tmp_path)
    assert config["osprey"] == {"url": "http://127.0.0.1:8123", "token_file": str(tmp_path / "osprey" / "assist-token")}
    assert config["notify"] == {"mqtt": False}  # no broker offered
    cfg = acfg.parse(config)
    assert cfg.enabled and cfg.osprey.url == "http://127.0.0.1:8123" and cfg.state_dir == tmp_path / "assist" / "data"


def test_the_supervisors_broker_is_used_with_its_password_in_a_private_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    server = _supervisor({"result": "ok", "data": {"host": "core-mosquitto", "port": 1884, "username": "addon", "password": "s3cret", "ssl": False}}, seen)
    monkeypatch.setattr(script, "SUPERVISOR", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "tok")
    config = _run(tmp_path)
    assert seen == ["/services/mqtt Bearer tok"]
    broker = config["notify"]["broker"]
    assert broker["host"] == "core-mosquitto" and broker["port"] == 1884 and broker["username"] == "addon"
    assert "s3cret" not in json.dumps(config)
    secret = Path(broker["password_file"])
    assert secret.read_text() == "s3cret" and secret.stat().st_mode & 0o777 == 0o600
    assert acfg.parse(config).notify.broker.host == "core-mosquitto"
    server.shutdown()


def test_the_users_file_wins_key_by_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user = tmp_path / "user.json"
    user.write_text(json.dumps({"osprey": {"cameras": ["north"]}, "notify": {"device": "garage"}, "listen": {"port": 8091}}))
    monkeypatch.setattr(script, "USER_FILE", user)
    config = _run(tmp_path)
    assert config["osprey"]["cameras"] == ["north"] and config["osprey"]["url"] == "http://127.0.0.1:8123"
    assert config["notify"] == {"mqtt": False, "device": "garage"} and config["listen"]["port"] == 8091


def test_a_broken_user_file_stops_assist_but_says_why(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    user = tmp_path / "user.json"
    user.write_text("[1]")
    monkeypatch.setattr(script, "USER_FILE", user)
    opts = tmp_path / "options.json"
    opts.write_text("{}")
    assert script.main([str(opts), str(tmp_path / "a"), str(tmp_path / "o")]) == 1
    assert "must hold a JSON object" in capsys.readouterr().err
    user.write_text("{nope")
    assert script.main([str(opts), str(tmp_path / "a"), str(tmp_path / "o")]) == 1
