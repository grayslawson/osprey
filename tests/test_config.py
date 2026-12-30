"""The JSON config loader, the defaults, and how CLI flags override a file."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from osprey import config
from osprey import controller
from osprey import discovery
from osprey import main
from osprey import media
from osprey import onvif
from osprey import rtsp
from osprey import setup_wizard
from osprey import snapshots
from osprey.model import Codec

# ------------------------------------------------------------------ the loader


def test_defaults_answer_everything() -> None:
    merged = config.merged({})
    assert merged["name"] == "osprey"
    assert merged["announce"] is True
    assert merged["ports"]["onvif"] == 8000
    assert merged["bind"] == "0.0.0.0"


def test_the_default_codec_is_h264_on_every_channel() -> None:
    assert config.DEFAULTS["tracks"] == {"video1": "h264", "video2": "h264", "video3": "h264"}


def test_default_ports_match_the_module_constants() -> None:
    """So the config baseline never drifts from what the servers actually bind."""
    ports = config.DEFAULTS["ports"]
    assert ports["control"] == controller.CONTROL_PORT
    assert ports["ingest"] == media.INGEST_PORT
    assert ports["snapshot"] == snapshots.SNAPSHOT_PORT
    assert ports["rtsp"] == rtsp.RTSP_PORT
    assert ports["onvif"] == onvif.ONVIF_PORT
    assert ports["discovery"] == discovery.WS_DISCOVERY_PORT


def test_a_file_overrides_one_port_and_leaves_the_rest() -> None:
    merged = config.merged({"ports": {"onvif": 9000}})
    assert merged["ports"]["onvif"] == 9000
    assert merged["ports"]["rtsp"] == 8554


def test_tracks_merge_per_channel() -> None:
    """A file naming one channel re-codecs only it — the others keep the default."""
    merged = config.merged({"tracks": {"video2": "h265"}})
    assert merged["tracks"] == {"video1": "h264", "video2": "h265", "video3": "h264"}


def test_deep_merge_replaces_scalars_and_lists_but_merges_dicts() -> None:
    out = config.deep_merge({"a": [1, 2], "b": {"x": 1}}, {"a": [3], "b": {"y": 2}})
    assert out == {"a": [3], "b": {"x": 1, "y": 2}}


def test_load_dict_rejects_a_non_object() -> None:
    with pytest.raises(ValueError):
        config.load_dict(b"[1, 2, 3]")


@pytest.mark.parametrize("raw", [b'{"ptz": {"reply_timeout_sec": NaN}}', b'{"x": Infinity}'])
def test_load_dict_rejects_non_standard_json_constants(raw: bytes) -> None:
    with pytest.raises(ValueError, match="non-standard JSON"):
        config.load_dict(raw)


def test_a_missing_file_is_an_empty_config() -> None:
    assert config.load("/no/such/path/osprey.json") == {}


# ------------------------------------------------------ CLI over file precedence


def _args(**over: object) -> argparse.Namespace:
    base: dict[str, object] = dict(
        config=None, host=None, control_port=None, ingest_port=None, snapshot_port=None,
        rtsp_port=None, onvif_port=None, discovery_port=None, cert=None, tracks=None,
        name=None, no_announce=False, dump=None, verbose=False,
    )
    base.update(over)
    return argparse.Namespace(**base)


def test_cli_flags_beat_the_file(tmp_path: Path) -> None:
    cfg = tmp_path / "osprey.json"
    cfg.write_text(json.dumps({"host": "1.1.1.1", "name": "fromfile", "tracks": {"video1": "h265"}}))
    opts = main.resolve_options(
        _args(config=str(cfg), name="fromcli", tracks="video1:h264,video2:h264")
    )
    assert opts.host == "1.1.1.1"  # only in the file — shows through
    assert opts.name == "fromcli"  # flag wins over the file
    assert opts.tracks == ("video1", "video2")  # --tracks replaces the file's set
    assert opts.track_codecs == {"video1": Codec.H264, "video2": Codec.H264}


def test_the_file_supplies_host_and_per_channel_codec(tmp_path: Path) -> None:
    cfg = tmp_path / "osprey.json"
    cfg.write_text(json.dumps({"host": "2.2.2.2", "tracks": {"video2": "h265"}}))
    opts = main.resolve_options(_args(config=str(cfg)))
    assert opts.host == "2.2.2.2"
    assert opts.track_codecs == {
        "video1": Codec.H264, "video2": Codec.H265, "video3": Codec.H264
    }


@pytest.fixture
def lan(monkeypatch: pytest.MonkeyPatch) -> str:
    """A detected LAN address, so no test depends on this machine's routes."""
    for name in ("OSPREY_SETUP", "OSPREY_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(setup_wizard, "detect_lan_ip", lambda: "192.0.2.10")
    return "192.0.2.10"


def test_no_host_anywhere_is_an_error_when_the_wizard_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lan: str,
) -> None:
    empty = tmp_path / "osprey.json"
    empty.write_text("{}")
    monkeypatch.setenv("OSPREY_SETUP", "0")
    with pytest.raises(SystemExit):
        main.resolve_options(_args(config=str(empty)))


def test_no_host_anywhere_opens_the_wizard_on_the_detected_address(tmp_path: Path, lan: str) -> None:
    options = main.resolve_options(_args(config=str(tmp_path / "osprey.json"), cert=tmp_path / "osprey.pem"))
    assert options.setup_mode is True
    assert options.host == lan


def test_a_given_host_on_a_new_state_directory_still_opens_the_wizard(tmp_path: Path, lan: str) -> None:
    options = main.resolve_options(
        _args(config=str(tmp_path / "osprey.json"), cert=tmp_path / "osprey.pem", host="192.0.2.99")
    )
    assert options.setup_mode is True
    assert options.host == "192.0.2.99"


def test_an_existing_install_never_opens_the_wizard_by_itself(tmp_path: Path, lan: str) -> None:
    """A host given by flag or env and a state directory in use: today's behaviour."""
    (tmp_path / "osprey.pem").write_text("cert")
    (tmp_path / "osprey.json").write_text("{}")
    options = main.resolve_options(
        _args(config=str(tmp_path / "osprey.json"), cert=tmp_path / "osprey.pem", host="192.0.2.99")
    )
    assert options.setup_mode is False
    assert options.host == "192.0.2.99"


def test_an_unfinished_wizard_reopens_after_a_restart(tmp_path: Path, lan: str) -> None:
    (tmp_path / "osprey.pem").write_text("cert")
    (tmp_path / setup_wizard.PENDING_MARKER).touch()
    options = main.resolve_options(
        _args(config=str(tmp_path / "osprey.json"), cert=tmp_path / "osprey.pem", host="192.0.2.99")
    )
    assert options.setup_mode is True


def test_a_configured_host_never_opens_the_wizard(tmp_path: Path, lan: str) -> None:
    cfg = tmp_path / "osprey.json"
    cfg.write_text(json.dumps({"host": "192.0.2.5"}))
    options = main.resolve_options(_args(config=str(cfg), cert=tmp_path / "osprey.pem", setup=True))
    assert options.setup_mode is False
    assert options.host == "192.0.2.5"


def test_setup_mode_allows_a_missing_host_and_config(tmp_path: Path, lan: str) -> None:
    options = main.resolve_options(
        _args(config=str(tmp_path / "osprey.json"), setup=True, bind="127.0.0.1")
    )
    assert options.setup_mode is True
    assert options.host == lan
    assert options.bind_host == "127.0.0.1"


def test_setup_mode_falls_back_to_loopback_without_a_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lan: str,
) -> None:
    monkeypatch.setattr(setup_wizard, "detect_lan_ip", lambda: None)
    options = main.resolve_options(
        _args(config=str(tmp_path / "osprey.json"), setup=True)
    )
    assert options.setup_mode is True
    assert options.host == "127.0.0.1"
    assert options.bind_host == "0.0.0.0"


def test_a_named_config_that_is_missing_is_an_error(tmp_path: Path) -> None:
    cert = tmp_path / "osprey.pem"
    cert.write_text("cert")  # an install in use, so the wizard does not open
    with pytest.raises(SystemExit):
        main.resolve_options(_args(config="/no/such/file.json", host="1.2.3.4", cert=cert))


def test_a_bare_track_name_defaults_to_h264() -> None:
    assert main.spec_to_tracks("video1,video2:h265") == {"video1": "h264", "video2": "h265"}

def test_camera_registry_normalises_mac_and_preserves_settings() -> None:
    cameras = config.validate_cameras([{"mac": "aa:bb:cc:dd:ee:ff", "name": "Driveway", "ip": "192.0.2.10"}])
    assert cameras == [{"mac": "AABBCCDDEEFF", "name": "Driveway", "ip": "192.0.2.10"}]


def test_camera_registry_keeps_the_per_camera_track_map() -> None:
    """The override has to survive parsing to reach the controller."""
    cameras = config.validate_cameras(
        [{"mac": "aa:bb:cc:dd:ee:ff", "name": "Driveway", "tracks": {"video2": "h265"}}]
    )
    assert cameras[0]["tracks"] == {"video2": "h265"}

@pytest.mark.parametrize("value", ["not-a-list", [{"name": "missing mac"}], [{"mac": "AA:AA:AA:AA:AA:AA"}, {"mac": "aaaaaaaaaaaa"}]])
def test_camera_registry_rejects_invalid_entries(value: object) -> None:
    with pytest.raises(ValueError):
        config.validate_cameras(value)


@pytest.mark.parametrize(
    "override",
    [
        {"tracks": {}},
        {"tracks": {"video1": "vp9"}},
        {"ports": {"control": 7442, "ingest": 7442}},
        {"bind": "not an address"},
        {"name": ""},
    ],
)
def test_runtime_validation_rejects_unsafe_or_incomplete_values(override: dict[str, object]) -> None:
    candidate = config.merged(override)
    if "tracks" in override and override["tracks"] == {}:
        candidate["tracks"] = {}
    with pytest.raises(ValueError):
        config.validate_runtime(candidate)


# ------------------------------------------------------------------------ ptz


def test_ptz_defaults_enable_auto_home_and_a_bounded_watchdog() -> None:
    ptz = config.validate_ptz(None)
    assert ptz["auto_home"] is True
    assert ptz["reply_timeout_sec"] == 30.0
    assert ptz["max_unanswered"] == 3
    watchdog = controller.PtzWatchdog(
        reply_timeout_sec=ptz["reply_timeout_sec"],
        min_silence_sec=ptz["min_silence_sec"],
        max_unanswered=ptz["max_unanswered"],
        probe_interval_sec=ptz["probe_interval_sec"],
        idle_probe_sec=ptz["idle_probe_sec"],
    )
    assert watchdog == controller.PtzWatchdog()


@pytest.mark.parametrize(
    "value",
    [
        "yes",
        {"auto_home": "true"},
        {"reply_timeout_sec": 0},
        {"reply_timeout_sec": True},
        {"max_unanswered": 2.5},
        {"idle_probe_sec": 1},
        {"presets_file": ""},
        {"unknown": 1},
    ],
)
def test_ptz_settings_are_validated(value: object) -> None:
    with pytest.raises(ValueError):
        config.validate_ptz(value)


def test_preset_file_defaults_next_to_the_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OSPREY_PRESETS_FILE", raising=False)
    options = main.Options(host="10.0.0.1", cert=tmp_path / "state" / "osprey.pem")
    assert main.preset_path(options) == tmp_path / "state" / "osprey-presets.json"
    options.ptz = {**options.ptz, "presets_file": str(tmp_path / "p.json")}
    assert main.preset_path(options) == tmp_path / "p.json"
    monkeypatch.setenv("OSPREY_PRESETS_FILE", str(tmp_path / "env.json"))
    assert main.preset_path(options) == tmp_path / "env.json"


# ------------------------------------------------------------- PTZ speed ceiling


def test_ptz_max_speed_defaults_to_the_protect_speed() -> None:
    assert config.merged({})["ptz"]["max_speed"] == 1000
    assert main.resolve_options(_args(host="3.3.3.3")).ptz_max_speed == 1000


@pytest.mark.parametrize("value", [1, 1000, 10000])
def test_ptz_max_speed_accepts_the_scale_bounds(value: int) -> None:
    config.validate_runtime(config.merged({"ptz": {"max_speed": value}}))


@pytest.mark.parametrize("value", [0, -1, 10001, 1.5, "fast", True, None])
def test_ptz_max_speed_rejects_out_of_range_or_non_integer(value: object) -> None:
    with pytest.raises(ValueError):
        config.validate_runtime(config.merged({"ptz": {"max_speed": value}}))


def test_ptz_section_must_be_an_object() -> None:
    with pytest.raises(ValueError):
        config.validate_runtime(config.merged({"ptz": "fast"}))


def test_ptz_max_speed_comes_from_the_file(tmp_path: Path) -> None:
    cfg = tmp_path / "osprey.json"
    cfg.write_text(json.dumps({"host": "4.4.4.4", "ptz": {"max_speed": 750}}))
    assert main.resolve_options(_args(config=str(cfg))).ptz_max_speed == 750


def test_ptz_max_speed_environment_overrides_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "osprey.json"
    cfg.write_text(json.dumps({"host": "4.4.4.4", "ptz": {"max_speed": 750}}))
    monkeypatch.setenv("OSPREY_PTZ_MAX_SPEED", "2000")
    assert main.resolve_options(_args(config=str(cfg))).ptz_max_speed == 2000


def test_ptz_max_speed_environment_must_be_an_integer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSPREY_PTZ_MAX_SPEED", "fast")
    with pytest.raises(SystemExit):
        main.resolve_options(_args(config=str(tmp_path / "missing.json"), host="4.4.4.4"))


def test_pre_rename_cuckoo_files_are_still_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An upgraded install keeps its cuckoo.json and, above all, its cuckoo.pem."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OSPREY_CONFIG_FILE", raising=False)
    (tmp_path / "cuckoo.json").write_text(json.dumps({"host": "3.3.3.3"}))
    (tmp_path / "cuckoo.pem").write_text("legacy")
    opts = main.resolve_options(_args(config=None))
    assert opts.host == "3.3.3.3"
    assert str(opts.cert) == "cuckoo.pem"
    # Once the new names exist they win.
    (tmp_path / "osprey.json").write_text(json.dumps({"host": "4.4.4.4"}))
    (tmp_path / "osprey.pem").write_text("new")
    opts = main.resolve_options(_args(config=None))
    assert opts.host == "4.4.4.4"
    assert str(opts.cert) == "osprey.pem"


def test_merged_results_never_alias_the_defaults() -> None:
    effective = config.merged({})
    effective["ports"]["onvif"] = 1
    effective["ptz"]["max_speed"] = 1
    assert config.DEFAULTS["ports"]["onvif"] != 1
    assert config.DEFAULTS["ptz"].get("max_speed") != 1


@pytest.mark.parametrize(
    "body",
    [
        "{not json",
        json.dumps({"host": "192.0.2.10", "mqtt": {"enabled": True, "host": "x", "port": "x"}}),
        json.dumps({"host": "192.0.2.10", "discovery": {"hello_interval": "soon"}}),
    ],
)
def test_a_bad_config_file_is_a_clean_error(tmp_path: Path, body: str) -> None:
    cfg = tmp_path / "osprey.json"
    cfg.write_text(body)
    with pytest.raises(SystemExit) as raised:
        main.resolve_options(_args(config=str(cfg)))
    assert "invalid" in str(raised.value)


def test_validate_runtime_rejects_onvif_mac_matching_a_camera() -> None:
    candidate = config.merged({
        "host": "192.0.2.10",
        "cameras": [{"mac": "AA:BB:CC:DD:EE:FF", "name": "Driveway"}],
        "onvif": {"identity": {"mac": "aa:bb:cc:dd:ee:ff"}},
    })
    with pytest.raises(ValueError, match="differ from every camera MAC"):
        config.validate_runtime(candidate)
