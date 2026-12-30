"""The Home Assistant app builds Assist's config from its options, the Supervisor's broker and the user's file."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from osprey.assist import config as acfg

_path = Path(__file__).resolve().parents[1] / "homeassistant" / "addon" / "osprey" / "assist-config.py"
_spec = importlib.util.spec_from_file_location("assist_config_script", _path)
assert _spec and _spec.loader
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


@pytest.fixture(autouse=True)
def _no_user_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(script, "USER_FILE", tmp_path / "none.json")
    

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


def test_the_offered_broker_is_used_and_the_password_stays_in_its_file(tmp_path: Path) -> None:
    state = tmp_path / "assist"
    state.mkdir()
    (state / "mqtt.json").write_text(json.dumps({"host": "core-mosquitto", "port": 1884, "username": "addon", "ssl": False}))
    (state / "mqtt-password").write_text("s3cret")
    config = _run(tmp_path)
    broker = config["notify"]["broker"]
    assert broker["host"] == "core-mosquitto" and broker["port"] == 1884 and broker["username"] == "addon"
    assert broker["password_file"] == str(state / "mqtt-password") and "s3cret" not in json.dumps(config)
    assert acfg.parse(config).notify.broker.host == "core-mosquitto"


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


def test_invalid_onvif_port_and_bad_argv_fail_cleanly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({"onvif_port": 70000}))
    assert script.main([str(opts), str(tmp_path / "a"), str(tmp_path / "o")]) == 1
    assert "onvif_port must be between 1 and 65535" in capsys.readouterr().err
    assert script.main([str(opts)]) == 2
    assert "usage:" in capsys.readouterr().err
