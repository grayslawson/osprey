"""Privacy zones: validation, which zones cover the picture now, redaction and the API."""

from __future__ import annotations

import shutil
import subprocess
from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest

from osprey import onvif
from osprey import privacy
from osprey.model import Position, Preset
from test_webapi import Client, make

HAS_FFMPEG = shutil.which("ffmpeg") is not None


def zone(preset: int = 1, **over: Any) -> dict[str, Any]:
    return {"name": "window", "preset": preset, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4, **over}


@pytest.mark.parametrize("bad", [
    "nope", [zone(preset=9)], [zone(x=-0.1)], [zone(w=0.01)], [zone(x=0.9, w=0.5)], [zone(name="")],
    [zone(x="1")], [zone(x=float("nan"))], [{"name": "a"}], [zone(), zone()] * 9, [zone(preset=True)],
])
def test_a_bad_zone_list_is_refused(bad: Any) -> None:
    with pytest.raises(privacy.PrivacyError):
        privacy.parse(bad, {1})


def test_the_store_round_trips_and_survives_a_broken_file(tmp_path: Path) -> None:
    store = privacy.PrivacyStore(tmp_path / "p.json")
    zones = privacy.parse([zone()], {1})
    store.save("AA", zones)
    assert store.load("AA") == zones and store.load("BB") == []
    (tmp_path / "p.json").write_text("{not json")
    assert store.load("AA") == []


def _camera() -> Any:
    service, recorder = make()
    camera = recorder.camera
    assert camera is not None
    camera.presets[1] = Preset(1, "gate", camera.motion.position)
    camera.presets[2] = Preset(2, "yard", Position(1000, 9000, 100, 0))
    return service, recorder, camera


def test_a_zone_covers_the_picture_only_at_its_own_preset() -> None:
    _, _, camera = _camera()
    zones = privacy.parse([zone(1), zone(2, name="shed")], {1, 2})
    assert [z.name for z in privacy.current(camera, zones)[0]] == ["window"]
    assert privacy.current(camera, zones)[1] is False


def test_the_picture_is_withheld_while_the_head_moves_and_zones_exist() -> None:
    _, _, camera = _camera()
    zones = privacy.parse([zone(1)], {1})
    camera.motion.begin(Position(1000, 9000, 100, 0))
    assert privacy.current(camera, zones) == ([], True)
    assert privacy.current(camera, []) == ([], False)  # no zones, no withholding


def test_the_filter_names_every_zone_and_the_whole_picture_when_withheld() -> None:
    zones = privacy.parse([zone(1)], {1})
    assert privacy.video_filter(zones, False).startswith("drawbox=x=iw*0.1:y=ih*0.2:w=iw*0.3:h=ih*0.4")
    assert "w=iw:h=ih" in privacy.video_filter([], True)
    assert privacy.key(zones, False) != privacy.key([], True) != privacy.key([], False)


def test_redaction_fails_closed_without_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("ffmpeg")
    monkeypatch.setattr(subprocess, "run", missing)
    assert privacy.redact_jpeg(b"\xff\xd8x", privacy.parse([zone()], {1})) is None
    assert privacy.redact_jpeg(b"\xff\xd8x", []) == b"\xff\xd8x"  # nothing to hide


@pytest.mark.skipif(not HAS_FFMPEG, reason="needs ffmpeg")
def test_redaction_blacks_out_the_zone_and_nothing_else(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg") or ""
    white = subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "color=white:size=200x100", "-frames:v", "1",
                            "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"], capture_output=True, check=True).stdout
    out = privacy.redact_jpeg(white, privacy.parse([zone(x=0.0, y=0.0, w=0.5, h=1.0)], {1}))
    assert out is not None
    raw = subprocess.run([ffmpeg, "-loglevel", "error", "-i", "pipe:0", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
                         input=out, capture_output=True, check=True).stdout
    assert raw[10] < 30 and raw[190] > 220  # left half black, right half still white


@pytest.fixture
def served(tmp_path: Path) -> Any:
    service, recorder, camera = _camera()
    server = onvif.OnvifServer(service, port=0)
    server.web.privacy_store = privacy.PrivacyStore(tmp_path / "privacy.json")
    server.start()
    try:
        yield server, camera, tmp_path
    finally:
        server.stop()


def test_the_api_saves_zones_and_says_what_it_does_not_cover(served: Any) -> None:
    server, _camera_, tmp = served
    client = Client(server)
    client.session()
    status, body = client.json("GET", "/api/v1/cameras/default/privacy")
    assert status == HTTPStatus.OK and body["camera_side"]["supported"] is False and body["at_preset"] == 1
    assert "Frigate still receives" in body["covers"]
    status, body = client.json("PUT", "/api/v1/cameras/default/privacy", {"zones": [zone()]})
    assert (status == HTTPStatus.OK and body["zones"][0]["name"] == "window") or (not HAS_FFMPEG and status == HTTPStatus.CONFLICT)
    if HAS_FFMPEG:
        assert privacy.PrivacyStore(tmp / "privacy.json").load("AABBCCDDEEFF")[0].preset == 1


def test_the_api_refuses_zones_off_a_saved_preset_and_reports_it(served: Any) -> None:
    server, *_ = served
    client = Client(server)
    client.session()
    status, body = client.json("PUT", "/api/v1/cameras/default/privacy", {"zones": [zone(preset=9)]})
    assert status == HTTPStatus.BAD_REQUEST and "saved preset" in body["error"]["message"]


def test_a_snapshot_is_withheld_when_it_cannot_be_hidden(served: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    server, camera, _ = served
    server.web._zones[camera.mac] = privacy.parse([zone()], {1})
    monkeypatch.setattr(privacy, "redact_jpeg", lambda *_a, **_k: None)
    status, body = Client(server).json("GET", "/api/v1/cameras/default/snapshot.jpg")
    assert status == HTTPStatus.SERVICE_UNAVAILABLE and body["error"]["code"] == "privacy"


def test_a_snapshot_is_redacted_when_a_zone_covers_the_view(served: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    server, camera, _ = served
    server.web._zones[camera.mac] = privacy.parse([zone()], {1})
    monkeypatch.setattr(privacy, "redact_jpeg", lambda image, zones, withhold=False: b"\xff\xd8hidden" if zones else image)
    status, _, data = Client(server).request("GET", "/api/v1/cameras/default/snapshot.jpg")
    assert status == HTTPStatus.OK and data == b"\xff\xd8hidden"


def test_live_webcodecs_is_refused_while_zones_exist(served: Any) -> None:
    server, camera, _ = served
    server.web._zones[camera.mac] = privacy.parse([zone()], {1})
    server.services.backend.video_stream = lambda _t: object()
    status, body = Client(server).json("GET", "/api/v1/cameras/default/live")
    assert status == HTTPStatus.CONFLICT and "privacy" in body["error"]["message"]


def test_privacy_store_load_ignores_non_finite_and_out_of_bounds(tmp_path: Path) -> None:
    import json

    path = tmp_path / "privacy.json"
    path.write_text(json.dumps({"version": 1, "cameras": {"AABBCCDDEEFF": [
        {"name": "nan", "preset": 1, "x": float("nan"), "y": 0.0, "w": 0.2, "h": 0.2},
        {"name": "oob", "preset": 1, "x": 0.9, "y": 0.0, "w": 0.5, "h": 0.2},
        zone(),
    ]}}), encoding="utf-8")
    loaded = privacy.PrivacyStore(path).load("AABBCCDDEEFF")
    assert [z.name for z in loaded] == ["window"]


def test_privacy_store_refuses_to_overwrite_corrupt_json(tmp_path: Path) -> None:
    path = tmp_path / "privacy.json"
    path.write_text("{corrupt", encoding="utf-8")
    store = privacy.PrivacyStore(path)
    with pytest.raises(OSError, match="corrupt"):
        store.save("AA", privacy.parse([zone()], {1}))
    assert path.read_text(encoding="utf-8") == "{corrupt"

    # Empty file can still be initialized cleanly.
    empty = tmp_path / "empty.json"
    empty.write_text("  \n", encoding="utf-8")
    privacy.PrivacyStore(empty).save("AA", privacy.parse([zone()], {1}))
    assert len(privacy.PrivacyStore(empty).load("AA")) == 1
