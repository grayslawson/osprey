"""Survey on raptor-optics: whole-picture chat drawing with fallbacks, the rules floor, and the Frigate writer modes."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from osprey.assist import config as acfg
from osprey.assist import zoneset
from stub_models import HTTP_500, StubModels, chat_body
from test_survey import SRig


def _drawing(body: dict[str, Any]) -> Any:
    """What a drawing model says of any picture: sky on top, a door in the middle, driveway below."""
    if body["model"] == "bad":
        return {"error": "nope"}
    regions = [{"label": "sky", "polygon": [[0, 0], [1, 0], [1, 0.3], [0, 0.3]], "confidence": 0.9},
               {"label": "door", "polygon": [[0.4, 0.4], [0.6, 0.4], [0.6, 0.6], [0.4, 0.6]], "confidence": 0.8},
               {"label": "driveway", "polygon": [[0, 0.7], [1, 0.7], [1, 1], [0, 1]], "confidence": 0.9}]
    return chat_body({"regions": regions})


TASK = {"mode": "model", "provider": "stub", "model": "m", "send_frames": True, "min_confidence": 0.3}


def test_a_chat_model_draws_whole_pictures_and_the_map_carries_its_labels(tmp_path: Path) -> None:
    with StubModels(chat_reply=_drawing) as models:
        rig = SRig(tmp_path, models=models, chat=True, tasks={"survey.label": TASK})
        try:
            run = rig.run()
            smap = rig.svc.db.map(run["map"])
            assert smap is not None and smap["used_model"] and smap["model_calls"] >= 24
            labels = {r["label"] for r in smap["regions"]}
            assert {"sky", "door", "driveway"} <= labels
            door = next(r for r in smap["regions"] if r["label"] == "door")
            assert door["entry"] > 0.5                      # a drawn door says it is a way in
            assert all(len(r["json"]["messages"][1]["content"]) == 2 for r in models.requests)   # one text, one picture
        finally:
            rig.close()


def test_a_failing_model_falls_back_to_the_next_then_to_the_rules(tmp_path: Path) -> None:
    with StubModels(chat_reply=_drawing) as models:
        task = {**TASK, "model": "bad", "fallback": [{"model": "good"}]}
        rig = SRig(tmp_path, models=models, chat=True, tasks={"survey.label": task})
        try:
            smap = rig.svc.db.map(rig.run()["map"])
            assert smap is not None and "door" in {r["label"] for r in smap["regions"]}
            assert {r["json"]["model"] for r in models.requests} == {"bad", "good"}
        finally:
            rig.close()
    with StubModels(chat_reply=HTTP_500) as models:
        (tmp_path / "b").mkdir()
        rig = SRig(tmp_path / "b", models=models, chat=True, tasks={"survey.label": TASK})
        try:
            run = rig.run()
            assert run["status"] == "ready"                 # the survey still finishes, on the rules floor
            smap = rig.svc.db.map(run["map"])
            assert smap is not None and smap["regions"]
        finally:
            rig.close()


def test_the_vocabulary_keeps_the_old_order_so_stored_label_maps_still_read() -> None:
    from osprey.assist.survey_map import LABELS
    assert LABELS[:12] == ("door", "gate", "driveway", "path", "street", "yard", "fence_line", "sky", "wall_eaves",
                           "foliage", "glare_source", "other")
    assert "building" not in LABELS and {"sidewalk", "porch", "timestamp", "neighbour"} <= set(LABELS)


def test_the_task_keeps_ospreys_two_extra_keys() -> None:
    from osprey.assist.decide import parse_task
    t = parse_task("t", {"mode": "model", "provider": "p", "model": "m", "on_disagree": "model", "explain": True,
                         "fallback": [{"model": "n"}]})
    assert (t.on_disagree, t.explain, t.fallback) == ("model", True, (("n", None),))
    for bad in ({"on_disagree": "x"}, {"explain": 1}, {"nope": 1}):
        with pytest.raises(ValueError):
            parse_task("t", bad)


def test_a_labeller_with_no_model_names_what_the_rules_can(tmp_path: Path) -> None:
    from osprey.assist.survey_understand import label_frame
    from osprey.third_party.raptor_optics.types import Frame
    import io
    from PIL import Image
    img = io.BytesIO()
    Image.new("RGB", (320, 180), (90, 150, 230)).save(img, "JPEG")
    regions, calls = label_frame(None, Frame(img.getvalue(), 320, 180, "day", 0.0), "", (4, 3))
    assert calls == 0 and {r.label for r in regions} == {"sky"}  # the whole picture is blue and flat


# ---------------------------------------------------------------- the Frigate writer

class WritableFrigate:
    """Just enough of Frigate 0.18: version, config, raw config and PUT /api/config/set that merges zones."""

    def __init__(self) -> None:
        self.cfg: dict[str, Any] = {"cameras": {"ptz": {"zones": {}}}}
        self.puts: list[dict[str, Any]] = []
        self.schema: dict[str, Any] | None = None   # served at /api/config/schema.json when set, else 404
        self.toggles: list[tuple[str, str, str]] = []
        self._srv: ThreadingHTTPServer | None = None
        self.url = ""

    def __enter__(self) -> WritableFrigate:
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _send(self, body: bytes) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?")[0]
                if path == "/api/version":
                    self._send(b"0.18.3")
                elif path == "/api/config/raw":
                    self._send(json.dumps(json.dumps(stub.cfg, sort_keys=True)).encode())
                elif path == "/api/config":
                    self._send(json.dumps(stub.cfg).encode())
                elif path == "/api/config/schema.json" and stub.schema is not None:
                    self._send(json.dumps(stub.schema).encode())
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_PUT(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.startswith("/api/camera/"):   # PUT /api/camera/<cam>/set/zone/<zone> {"value": "ON"|"OFF"}
                    _, _, _, cam, _, feature, zone = self.path.split("/")
                    assert feature == "zone" and body["value"] in ("ON", "OFF")
                    stub.toggles.append((cam, zone, body["value"]))
                    stub.cfg["cameras"][cam]["zones"][zone]["enabled"] = body["value"] == "ON"
                    self._send(b'{"success":true}')
                    return
                stub.puts.append(body)
                for cam, section in body["config_data"]["cameras"].items():
                    zones = stub.cfg["cameras"][cam]["zones"]
                    for name, z in section.get("zones", {}).items():
                        if z is None:
                            zones.pop(name, None)
                        else:
                            zones[name] = z
                    masks = stub.cfg["cameras"][cam].setdefault("motion", {}).setdefault("mask", {})
                    for name, m in ((section.get("motion") or {}).get("mask") or {}).items():
                        if m is None:
                            masks.pop(name, None)
                        else:
                            masks[name] = m
                self._send(b"{}")

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self._srv.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        return self

    def __exit__(self, *exc: object) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()


@pytest.fixture
def frigate() -> Iterator[WritableFrigate]:
    with WritableFrigate() as f:
        yield f


def _survey(tmp: Path, models: StubModels, frigate_cfg: dict[str, Any]) -> SRig:
    return SRig(tmp, models=models, chat=True, tasks={"survey.label": TASK}, survey={"frigate": frigate_cfg})


def _frigate_proposal(rig: SRig, run: dict[str, Any]) -> dict[str, Any]:
    return next(p for p in rig.svc.db.proposals(map_id=run["map"]) if p["type"] == "frigate")


def test_the_default_writes_nothing_and_asks_for_no_copying(tmp_path: Path, frigate: WritableFrigate) -> None:
    with StubModels(chat_reply=_drawing) as models:
        rig = _survey(tmp_path, models, {"url": frigate.url, "camera": "ptz"})
        try:
            p = _frigate_proposal(rig, rig.run())
            assert p["writer"] == "off" and p["status"] == "written" and not frigate.puts
            assert rig.svc.apply_all("default", "t") is not None and not frigate.puts   # Apply all never touches Frigate
        finally:
            rig.close()


def test_osprey_writes_the_zones_only_after_the_console_accepts(tmp_path: Path, frigate: WritableFrigate) -> None:
    with StubModels(chat_reply=_drawing) as models:
        rig = _survey(tmp_path, models, {"url": frigate.url, "camera": "ptz", "writer": "osprey"})
        try:
            p = _frigate_proposal(rig, rig.run())
            assert p["status"] == "pending" and "rv_" in p["diff"] and not frigate.puts
            out = rig.svc.accept(p["id"], "console")
            assert out["applied"] == [p["id"]] and out["failed"] == {}
            names = set(frigate.cfg["cameras"]["ptz"]["zones"])
            assert names and all(n.startswith("rv_") for n in names)
            done = rig.svc.db.proposal(p["id"])
            assert done is not None and done["status"] == "applied" and Path(done["applied"]["backup"]).is_file()
        finally:
            rig.close()


def test_a_stale_frigate_config_fails_the_proposal_and_changes_nothing(tmp_path: Path, frigate: WritableFrigate) -> None:
    with StubModels(chat_reply=_drawing) as models:
        rig = _survey(tmp_path, models, {"url": frigate.url, "camera": "nowhere", "writer": "osprey"})
        try:
            p = _frigate_proposal(rig, rig.run())
            out = rig.svc.accept(p["id"], "console")
            assert out["applied"] == [] and "no such camera" in out["failed"][str(p["id"])] and not frigate.puts
            assert rig.svc.db.proposal(p["id"])["status"] == "failed"   # type: ignore[index]
        finally:
            rig.close()


def test_kestrel_mode_offers_the_zones_over_the_api_and_osprey_never_writes(tmp_path: Path, frigate: WritableFrigate) -> None:
    with StubModels(chat_reply=_drawing) as models:
        rig = _survey(tmp_path, models, {"url": frigate.url, "camera": "ptz", "writer": "kestrel"})
        try:
            p = _frigate_proposal(rig, rig.run())
            assert p["status"] == "offered" and p["suggestion"]["presets"]
            with pytest.raises(Exception, match="not waiting"):
                rig.svc.accept(p["id"], "console")
            assert not frigate.puts
        finally:
            rig.close()


def test_the_writer_setting_is_validated() -> None:
    with pytest.raises(ValueError):
        acfg.parse({"survey": {"frigate": {"url": "http://x", "writer": "both"}}})
    with pytest.raises(ValueError):
        acfg.parse({"survey": {"frigate": {"url": "http://x", "writer": "osprey"}}})      # needs the camera name
    assert acfg.parse({"survey": {"frigate": {"url": "http://x"}}}).survey.frigate.writer == "off"  # type: ignore[union-attr]


def test_the_vendored_library_says_which_release_it_is() -> None:
    import re
    version = (Path(__file__).resolve().parents[1] / "src" / "osprey" / "third_party" / "raptor_optics" / "VERSION").read_text().strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)


def test_zone_sets_follow_the_preset_the_camera_arrives_at(tmp_path: Path, frigate: WritableFrigate) -> None:
    with StubModels(chat_reply=_drawing) as models:
        rig = _survey(tmp_path, models, {"url": frigate.url, "camera": "ptz", "writer": "osprey"})
        try:
            p = _frigate_proposal(rig, rig.run())
            presets = list(p["suggestion"]["presets"])
            assert len(presets) >= 2
            rig.svc.accept(p["id"], "console")
            zones = frigate.cfg["cameras"]["ptz"]["zones"]

            def on(preset: str) -> set[str]:
                return {n for n, z in zones.items() if z.get("enabled", True)} & {
                    n for n in zones if n.startswith(f"rv_{zoneset.slug(preset)}_")}

            first, second = presets[0], presets[1]

            def arrive(preset: str) -> None:   # on_arrival without the thread: it stores the preset, then switches
                rig.svc.db.s.put("zones_at:ptz", preset)
                rig.svc.switch_zones("ptz")

            arrive(first)
            assert on(first) and not on(second)
            frigate.toggles.clear()
            arrive(first)
            assert not frigate.toggles                       # already right: nothing is sent
            arrive(second)
            assert on(second) and not on(first)
            zones[next(iter(on(second)))]["enabled"] = True
            for n in zones:                                  # a Frigate restart turns every zone back on
                zones[n]["enabled"] = True
            rig.svc.switch_zones("ptz")
            assert on(second) and not on(first)
            zones["mine"] = {"coordinates": "0,0,1,0,1,1", "enabled": True}   # a user's zone is never touched
            arrive(first)
            assert zones["mine"]["enabled"] is True
        finally:
            rig.close()


def test_arrival_events_switch_in_the_background(tmp_path: Path, frigate: WritableFrigate) -> None:
    with StubModels(chat_reply=_drawing) as models:
        rig = _survey(tmp_path, models, {"url": frigate.url, "camera": "ptz", "writer": "osprey"})
        try:
            p = _frigate_proposal(rig, rig.run())
            first = next(iter(p["suggestion"]["presets"]))
            rig.svc.accept(p["id"], "console")
            rig.svc.on_arrival({"camera": "default", "frigate_camera": "ptz", "preset": first})
            zones = frigate.cfg["cameras"]["ptz"]["zones"]

            def done() -> bool:
                return (any(z["enabled"] for n, z in zones.items() if n.startswith("rv_door_1_"))
                        and not any(z["enabled"] for n, z in zones.items() if n.startswith("rv_door_3_")))
            for _ in range(100):
                if done():
                    break
                time.sleep(0.05)
            assert done()
            rig.svc.on_arrival({"camera": "default", "preset": first})            # no Frigate name: falls back to the configured one
        finally:
            rig.close()


def test_the_set_is_asserted_again_after_a_frigate_restart_or_a_profile_change(tmp_path: Path, frigate: WritableFrigate) -> None:
    """Both wipe Frigate's runtime zone switch (every zone is on again); the housekeeping pass puts the current set back."""
    with StubModels(chat_reply=_drawing) as models:
        rig = _survey(tmp_path, models, {"url": frigate.url, "camera": "ptz", "writer": "osprey"})
        try:
            p = _frigate_proposal(rig, rig.run())
            first = next(iter(p["suggestion"]["presets"]))
            rig.svc.accept(p["id"], "console")
            rig.svc.db.s.put("zones_at:ptz", first)
            zones = frigate.cfg["cameras"]["ptz"]["zones"]
            for cause in ("restart", "profile change"):
                for z in zones.values():
                    z["enabled"] = True                      # what Frigate does on either
                rig.svc._last_zones["default"], rig.svc._last_heat["default"] = 0.0, rig.svc.e.clock()   # heat has its own pass
                rig.svc._maintain("default", rig.svc.e.clock())
                assert {n for n, z in zones.items() if z["enabled"]} == {n for n in zones if n.startswith("rv_door_1_")}, cause
        finally:
            rig.close()


def test_a_moved_preset_gets_new_zones_proposed(tmp_path: Path, frigate: WritableFrigate) -> None:
    with StubModels(chat_reply=_drawing) as models:
        rig = _survey(tmp_path, models, {"url": frigate.url, "camera": "ptz", "writer": "osprey"})
        try:
            p = _frigate_proposal(rig, rig.run())
            first = next(iter(p["suggestion"]["presets"]))
            rig.svc.accept(p["id"], "console")
            moved = {**p["suggestion"]["presets"][first]["position"]}
            moved["pan"] = max(-1.0, moved["pan"] - 0.3)
            pid = rig.svc.repropose_preset("default", first, moved)
            new = rig.svc.db.proposal(pid)  # type: ignore[arg-type]
            assert new is not None and new["status"] == "pending" and new["why"] == f"preset {first} changed"
            assert set(new["suggestion"]["presets"]) == set(p["suggestion"]["presets"])
        finally:
            rig.close()


def test_heat_can_come_from_kestrel() -> None:
    from osprey.assist.survey_frigate import heat_client
    cfg = acfg.parse({"survey": {"frigate": {"url": "http://f", "camera": "ptz", "heat_from": "kestrel", "heat_url": "http://k/"}}})
    fr = cfg.survey.frigate
    assert fr is not None and heat_client(fr).base == "http://k"
    with pytest.raises(ValueError):
        acfg.parse({"survey": {"frigate": {"url": "http://f", "heat_from": "kestrel"}}})


def test_geo_persists_across_restart_so_heat_refresh_and_status_keep_working(tmp_path: Path) -> None:
    from osprey.assist.decide import Decider
    from osprey.assist.engine import Engine
    from osprey.assist.providers import build_provider
    from osprey.assist.store import Store
    from survey_world import GEO, StubFrigate

    with StubFrigate() as frigate:
        rig = SRig(tmp_path, survey={"frigate": {"url": frigate.url, "camera": "ptz"}})
        try:
            rig.run()
            assert rig.svc.status("default")["calibrated"] is True
            state_dir = rig.cfg.state_dir
            raw_cfg = {
                "enabled": True,
                "storage": {"dir": str(state_dir)},
                "capabilities": {"survey": {"mode": "suggest"}, "quality": {"mode": "off"}, "presets": {"mode": "suggest"}},
                "survey": {"settle_sec": 1, "zoom_settle_sec": 1, "panorama_ppd": 4, "max_zoom_ins": 4,
                           "schedule": None, "frigate": {"url": frigate.url, "camera": "ptz"}},
            }
        finally:
            rig.store.close()

        # Simulate an Assist restart: new Store + Engine against the same state_dir, without running a new survey.
        try:
            cfg = acfg.parse(raw_cfg)
            store2 = Store(state_dir, clock=rig.clock)
            try:
                providers = {n: build_provider(n, p) for n, p in cfg.providers.items()}
                eng2 = Engine(cfg, store2, {"default": rig.world.client},
                              Decider(cfg.tasks, providers, store2.log_call), clock=rig.clock, sleep=rig.clock.sleep)
                assert eng2.survey._geo.get("default") is not None
                assert eng2.survey.status("default")["calibrated"] is True

                # Even if survey_geo kv was missing (legacy DB), it reconstructs from the stored map.
                store2._execute("DELETE FROM kv WHERE key='survey_geo:default'")
                eng2.survey._geo.clear()
                assert eng2.survey.status("default")["calibrated"] is True
                assert eng2.survey._geo.get("default") is not None

                now = rig.clock()
                pan, tilt = GEO.pan_of(-100), GEO.tilt_of(20)
                eng2.survey.db.log_position("default", pan, tilt, 0.0)
                rig.clock.now += 10
                frigate.events = [{"start_time": now + 5, "label": "car", "data": {"box": [0.4, 0.4, 0.2, 0.2]}}] * 15
                eng2.survey._maintain("default", rig.clock())

                assert eng2.survey.db.heat("default", 14, scaled=False)
                busy = [p for p in eng2.survey.db.proposals(camera="default") if p.get("region") == "heat"]
                assert busy and busy[0]["name"] == "Busy spot 1"
            finally:
                store2.close()
        finally:
            rig.world.close()


def test_maintain_tracks_timers_per_camera_without_starvation(tmp_path: Path) -> None:
    from osprey.assist.decide import Decider
    from osprey.assist.engine import Engine
    from osprey.assist.store import Store
    from assist_world import Clock
    from survey_world import GEO, PanoWorld, StubFrigate

    clock = Clock()
    with StubFrigate() as frigate:
        (tmp_path / "c1").mkdir()
        (tmp_path / "c2").mkdir()
        w1 = PanoWorld(tmp_path / "c1", clock, presets=True)
        w2 = PanoWorld(tmp_path / "c2", clock, presets=True)
        try:
            (tmp_path / "state").mkdir()
            cfg = acfg.parse({
                "enabled": True,
                "storage": {"dir": str(tmp_path / "state")},
                "capabilities": {"survey": {"mode": "act"}, "quality": {"mode": "off"}, "presets": {"mode": "suggest"}},
                "survey": {"schedule": None, "frigate": {"url": frigate.url, "camera": "ptz"}},
            })
            store = Store(cfg.state_dir, clock=clock)
            try:
                eng = Engine(cfg, store, {"north": w1.client, "south": w2.client},
                             Decider(cfg.tasks, {}, store.log_call), clock=clock, sleep=clock.sleep)
                for cam in ("north", "south"):
                    eng.survey._geo[cam] = GEO
                    eng.survey.db.log_position(cam, 0.0, 0.0, 0.0)
                    smap = eng.survey.db.add_map(1, cam, "day", {"geometry": GEO.as_dict(), "coverage": 1.0,
                                                                 "regions": [], "extent": [-180, -90, 180, 90]})
                    eng.survey.db.add_proposal(smap, cam, "route", {"dwell": {"BackPorch": 15.0}}, "pending")

                now = clock() + 10
                clock.now = now
                frigate.events = [{"start_time": now - 5, "label": "car", "data": {"box": [0.4, 0.4, 0.2, 0.2]}}] * 12

                eng.survey.housekeeping()

                for cam in ("north", "south"):
                    assert eng.survey._last_heat.get(cam) == now, cam
                    assert eng.survey._last_zones.get(cam) == now, cam
                    assert eng.survey._last_dwell.get(cam) == now, cam
                    assert eng.survey.db.heat(cam, 14, scaled=False), cam
            finally:
                store.close()
        finally:
            w1.close()
            w2.close()
