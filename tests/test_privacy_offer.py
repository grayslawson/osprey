"""Console privacy zones offered to Frigate as privacy masks: through Kestrel, or through Osprey's own writer. Always asked first."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from osprey import privacy
from osprey.assist import config as acfg
from osprey.assist.privacy_offer import PrivacyRefused, coordinates, mask_name, zone_id
from test_assist_loop import Rig
from test_survey_raptor import WritableFrigate


class StubKestrel:
    def __init__(self, status: int = 202) -> None:
        self.posts: list[dict[str, Any]] = []
        self.auth: list[str] = []
        self.status = status
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                outer.posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                outer.auth.append(self.headers.get("Authorization", ""))
                self.send_response(outer.status)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def kestrel() -> Iterator[StubKestrel]:
    k = StubKestrel()
    yield k
    k.close()


@pytest.fixture
def frigate() -> Iterator[WritableFrigate]:
    with WritableFrigate() as f:
        yield f


def zones(rig: Rig, *items: tuple[str, int, float]) -> None:
    rig.world.server.web._zones[rig.cam.mac] = [privacy.Zone(n, p, x, 0.1, 0.2, 0.2) for n, p, x in items]


def rig_with(tmp: Path, frigate_cfg: dict[str, Any]) -> Rig:
    return Rig(tmp, mode="off", world={"night": False, "glare": None}, survey={"frigate": frigate_cfg, "schedule": None})


def test_ids_are_stable_until_the_zone_moves() -> None:
    z = {"name": "Neighbour window", "preset": 2, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2}
    assert zone_id(z) == zone_id(dict(z)) and zone_id(z) != zone_id({**z, "x": 0.2})
    assert coordinates(z) == "0.1000,0.1000,0.3000,0.1000,0.3000,0.3000,0.1000,0.3000"
    assert mask_name(zone_id(z)).startswith("rv_osprey_p2_neighbour_window_")


def test_no_writer_means_no_offer(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="off")
    try:
        assert rig.engine.privacy.mode() == "off"
        with pytest.raises(PrivacyRefused):
            rig.engine.privacy.sync("default")
    finally:
        rig.close()


def test_a_kestrel_offer_is_posted_with_the_token_and_retracted_when_the_zone_goes(tmp_path: Path, kestrel: StubKestrel) -> None:
    (tmp_path / "tok").write_text("secret\n")
    rig = rig_with(tmp_path, {"url": "http://127.0.0.1:1", "camera": "ptz", "offer_url": kestrel.url, "offer_token_file": str(tmp_path / "tok")})
    try:
        zones(rig, ("Window", 1, 0.1), ("Gate side", 2, 0.5))
        assert rig.engine.privacy.mode() == "kestrel"
        rig.engine.privacy.sync("default")
        assert kestrel.auth == ["Bearer secret"] * 2
        by = {b["preset"]: b for b in kestrel.posts}
        assert set(by) == {"BackPorch", "Gate"} and by["Gate"]["camera"] == "ptz"
        (z,) = by["Gate"]["zones"]
        assert set(z) == {"id", "name", "coordinates"} and z["name"] == "Gate side"
        kestrel.posts.clear()
        rig.engine.privacy.sync("default")
        assert kestrel.posts == []                                    # nothing new: nothing sent
        zones(rig, ("Gate side", 2, 0.5))                             # the window is deleted in the console
        rig.engine.privacy.sync("default")
        (retract,) = kestrel.posts
        assert retract["camera"] == "ptz" and len(retract["retract"]) == 1 and "zones" not in retract
        assert rig.engine.privacy.status("default")["offered"] == [zone_id({**by["Gate"]["zones"][0], "preset": 2, "x": 0.5, "y": 0.1,
                                                                            "w": 0.2, "h": 0.2})]
    finally:
        rig.close()


def test_a_kestrel_that_is_down_is_retried_and_the_offer_is_not_lost(tmp_path: Path, kestrel: StubKestrel) -> None:
    (tmp_path / "tok").write_text("secret")
    rig = rig_with(tmp_path, {"url": "http://127.0.0.1:1", "camera": "ptz", "offer_url": kestrel.url, "offer_token_file": str(tmp_path / "tok")})
    try:
        zones(rig, ("Window", 1, 0.1))
        kestrel.status = 502
        with pytest.raises(PrivacyRefused, match="502"):
            rig.engine.privacy.sync("default")
        assert rig.engine.privacy.status("default")["offered"] == []
        kestrel.status = 202
        rig.engine.privacy.sync("default")
        assert len(rig.engine.privacy.status("default")["offered"]) == 1
    finally:
        rig.close()


def test_osprey_as_writer_asks_in_the_console_and_only_then_writes(tmp_path: Path, frigate: WritableFrigate) -> None:
    rig = rig_with(tmp_path, {"url": frigate.url, "camera": "ptz", "writer": "osprey"})
    try:
        zones(rig, ("Window", 1, 0.1))
        out = rig.engine.privacy.sync("default")
        assert out["pending"]["summary"].startswith("Mask 1 privacy zone") and not frigate.puts
        assert "moving camera" in out["warning"]
        rig.engine.privacy.accept("default", "console")
        (mask,) = frigate.cfg["cameras"]["ptz"]["motion"]["mask"]
        assert mask.startswith("rv_osprey_") and rig.engine.privacy.pending("default") is None
        # deleting the zone offers the retraction, and only the approval removes the mask
        zones(rig)
        out = rig.engine.privacy.sync("default")
        assert out["pending"]["summary"] == "Unmask 1 deleted one(s)"
        assert len(out["pending"]["remove"]) == 1 and mask in frigate.cfg["cameras"]["ptz"]["motion"]["mask"]
        rig.engine.privacy.accept("default", "console")
        assert frigate.cfg["cameras"]["ptz"]["motion"]["mask"] == {}
    finally:
        rig.close()


def test_declining_is_remembered_until_the_zone_changes(tmp_path: Path, frigate: WritableFrigate) -> None:
    rig = rig_with(tmp_path, {"url": frigate.url, "camera": "ptz", "writer": "osprey"})
    try:
        zones(rig, ("Window", 1, 0.1))
        rig.engine.privacy.sync("default")
        rig.engine.privacy.reject("default")
        assert rig.engine.privacy.sync("default")["pending"] is None
        zones(rig, ("Window", 1, 0.3))                                # moved: a new zone, asked again
        assert rig.engine.privacy.sync("default")["pending"] is not None
        assert not frigate.puts
    finally:
        rig.close()


def test_kestrel_mode_needs_its_token_file_and_camera() -> None:
    with pytest.raises(ValueError, match="offer_token_file"):
        acfg.parse({"survey": {"frigate": {"url": "http://f", "offer_url": "http://k"}}})


def test_the_console_may_reach_the_privacy_routes_and_assist_may_read_the_zones() -> None:
    from osprey import assist_scope
    for method, path in (("GET", "/privacy"), ("POST", "/privacy/sync"), ("POST", "/privacy/accept"), ("POST", "/privacy/reject")):
        assert assist_scope.proxy_allowed(method, path)
    assert assist_scope.route_scope("GET", "/cameras/default/privacy") == assist_scope.SCOPE_QUALITY
    assert assist_scope.route_scope("PUT", "/cameras/default/privacy") is None      # Assist never edits the zones


def test_the_writer_checks_frigates_schema_when_it_can_and_goes_without_when_it_cannot(frigate: WritableFrigate) -> None:
    from osprey.assist.frigate_writer import make_writer
    from osprey.third_party.raptor_vision.frigate import FrigateClient

    pytest.importorskip("jsonschema")
    assert make_writer(FrigateClient(frigate.url, None)).validate_schema is False   # 404: no schema, no error
    frigate.schema = {"type": "object", "$defs": {}}
    assert make_writer(FrigateClient(frigate.url, None)).validate_schema is True


def test_the_writer_skips_the_schema_check_without_jsonschema(frigate: WritableFrigate, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    from osprey.assist.frigate_writer import make_writer
    from osprey.third_party.raptor_vision.frigate import FrigateClient

    frigate.schema = {"type": "object"}
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda n, *a: None if n == "jsonschema" else real(n, *a))
    assert make_writer(FrigateClient(frigate.url, None)).validate_schema is False
