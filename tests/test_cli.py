"""The ``osprey`` dispatcher: subcommands, state directory and credential resolution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from osprey import cli


def test_state_directory_precedence_and_config_default(tmp_path: Path) -> None:
    env = {"STATE_DIRECTORY": f"{tmp_path}/a:{tmp_path}/b"}
    cli.prepare_environment(env)
    assert env["OSPREY_STATE_DIR"] == f"{tmp_path}/a"
    assert env["OSPREY_CONFIG_FILE"] == f"{tmp_path}/a/osprey.json"
    env = {"STATE_DIRECTORY": "/x", "OSPREY_STATE_DIR": str(tmp_path), "OSPREY_CONFIG_FILE": "/explicit.json"}
    cli.prepare_environment(env)
    assert env["OSPREY_STATE_DIR"] == str(tmp_path) and env["OSPREY_CONFIG_FILE"] == "/explicit.json"


def test_a_legacy_config_beside_the_state_directory_is_kept(tmp_path: Path) -> None:
    (tmp_path / "cuckoo.json").write_text("{}")
    env = {"OSPREY_STATE_DIR": str(tmp_path)}
    cli.prepare_environment(env)
    assert env["OSPREY_CONFIG_FILE"] == str(tmp_path / "cuckoo.json")


def test_credentials_fill_only_unset_file_variables(tmp_path: Path) -> None:
    (tmp_path / "admin-password").write_text("x")
    (tmp_path / "rtsp-password").write_text("x")
    env = {"CREDENTIALS_DIRECTORY": str(tmp_path), "OSPREY_RTSP_PASSWORD_FILE": "/mine"}
    cli.prepare_environment(env)
    assert env["OSPREY_ADMIN_PASSWORD_FILE"] == str(tmp_path / "admin-password")
    assert env["OSPREY_RTSP_PASSWORD_FILE"] == "/mine"
    assert "OSPREY_ONVIF_PASSWORD_FILE" not in env


def test_run_gets_the_state_certificate_unless_one_is_named(tmp_path: Path) -> None:
    env = {"OSPREY_STATE_DIR": str(tmp_path)}
    assert cli._with_state_cert(["--verbose"], env) == ["--cert", str(tmp_path / "osprey.pem"), "--verbose"]
    (tmp_path / "cuckoo.pem").write_text("old")
    assert cli._with_state_cert([], env)[1] == str(tmp_path / "cuckoo.pem")
    assert cli._with_state_cert(["--cert", "/c.pem"], env) == ["--cert", "/c.pem"]
    assert cli._with_state_cert(["--cert=/c.pem"], env) == ["--cert=/c.pem"]
    assert cli._with_state_cert(["-v"], {}) == ["-v"]


def test_config_validate_accepts_a_good_file_and_names_the_bad_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"host": "192.0.2.10"}))
    assert cli.main(["config", "validate", "--config", str(good)], env={}) == 0
    assert "is valid" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"host": "192.0.2.10", "ports": {"control": 99999}}))
    assert cli.main(["config", "validate", "--config", str(bad)], env={}) == 2
    assert "invalid config" in capsys.readouterr().err
    bad.write_text("{not json")
    assert cli.main(["config", "validate", "--config", str(bad)], env={}) == 2
    assert cli.main(["config", "validate", "--config", str(tmp_path / "missing.json")], env={}) == 2


def test_config_validate_reads_the_state_directory_default(tmp_path: Path) -> None:
    (tmp_path / "osprey.json").write_text(json.dumps({"host": "192.0.2.10"}))
    assert cli.main(["config", "validate"], env={"OSPREY_STATE_DIR": str(tmp_path)}) == 0


def test_version_and_unknown_commands(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["version"], env={}) == 0
    assert capsys.readouterr().out.strip()
    assert cli.main(["frobnicate"], env={}) == 2
    assert "unknown command" in capsys.readouterr().err
    assert cli.main(["--help"], env={}) == 0
    assert "config" in capsys.readouterr().out


def test_every_documented_command_resolves() -> None:
    for name in ("run", "setup", "doctor", "healthcheck", "version", "config", "manage", "adopt",
                 "custody", "cert", "probe", "protect-guard", "assist"):
        assert name in cli.COMMANDS


def test_cert_ensure_then_show_never_prints_the_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pem = tmp_path / "osprey.pem"
    assert cli.cert_command(["show", "--cert", str(pem)], env={}) == 1
    assert cli.cert_command(["ensure", "--cert", str(pem)], env={}) == 0
    out = capsys.readouterr().out
    assert "ingerprint=" in out and "PRIVATE KEY" not in out
    assert cli.cert_command(["show", "--cert", str(pem)], env={}) == 0


def test_main_dispatches_flags_to_the_controller(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    from osprey import main as controller

    def fake(argv: list[str] | None = None) -> int:
        seen.append(list(argv or []))
        return 0

    monkeypatch.setattr(controller, "main", fake)
    assert cli.main(["--verbose"], env={}) == 0
    assert cli.main(["setup"], env={}) == 0
    assert seen == [["--verbose"], ["--setup"]]
