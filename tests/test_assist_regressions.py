"""Targeted regression tests for Assist and Survey fixes."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from osprey.assist import backup
from osprey.assist.client import OspreyError
from osprey.assist.config import parse as parse_assist
from osprey.assist.decide import Decider
from osprey.assist.engine import Engine
from osprey.assist.followup import Followup
from osprey.assist.frigate_events import FrigateEvent
from osprey.assist.notify import BrokerConfig, PahoAdapter
from osprey.assist.providers import build_provider
from osprey.assist.server import AssistServer
from osprey.assist.store import Store
from osprey.assist.survey_map import LABEL_DEG, LabelGrid
from osprey.assist.survey_store import SurveyStore
from osprey.assist.types import Metrics
from osprey.third_party.raptor_vision.types import Region
from stub_models import StubModels, chat_body
from test_assist_loop import Rig, goto
from test_assist_patrol import patrol_rig, seed
from test_survey import SRig, models  # noqa: F401 - pytest fixture

TOKEN = "test-regression-token"


# ------------------------------------------------------------------ 1. store/engine/backup

def test_kv_not_null_startup_repair_and_corrupt_json_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "assist.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO kv VALUES('null_key', NULL)")
    conn.execute("INSERT INTO kv VALUES('bad_json', '{broken')")
    conn.execute("INSERT INTO kv VALUES('ok_key', '42')")
    conn.commit()
    conn.close()

    store = Store(tmp_path)
    try:
        assert store._fetchone("SELECT value FROM kv WHERE key='null_key'") is None
        assert store.get("null_key", "fallback") == "fallback"
        assert store.get("bad_json", "fallback") == "fallback"
        assert store.get("ok_key") == 42
    finally:
        store.close()

    fresh = Store(tmp_path / "fresh")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            fresh._execute("INSERT INTO kv VALUES('k', NULL)")
    finally:
        fresh.close()


def test_engine_validates_kv_enabled_and_mode(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="suggest", world={"night": False, "glare": None})
    try:
        rig.store.put("enabled", "yes")
        assert rig.engine.enabled is rig.cfg.enabled
        rig.store.put("enabled", None)
        assert rig.engine.enabled is rig.cfg.enabled
        rig.store.put("mode:quality", "bogus")
        assert rig.engine.mode("quality") == "suggest"
        rig.store.put("mode:quality", 123)
        assert rig.engine.mode("quality") == "suggest"
    finally:
        rig.close()


def test_backup_rejects_null_kv_value(tmp_path: Path) -> None:
    store = Store(tmp_path)
    SurveyStore(store)
    try:
        doc = backup.export(store)
        doc["tables"]["kv"]["rows"] = [["enabled", None]]
        with pytest.raises(backup.BackupError):
            backup.restore(store, doc)
    finally:
        store.close()


# ------------------------------------------------------------------ 2. sqlite concurrency & cleanup

def test_store_no_raw_run_and_concurrent_add_heat(tmp_path: Path) -> None:
    store = Store(tmp_path, clock=lambda: 1000.0)
    survey = SurveyStore(store)
    try:
        assert not hasattr(store, "_run")
        errors: list[Exception] = []

        def worker() -> None:
            try:
                for _ in range(50):
                    survey.add_heat("cam", 1, 2, 1.0, 14.0)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        row = store._fetchone("SELECT weight FROM survey_heat WHERE camera='cam' AND bx=1 AND by=2")
        assert row is not None and row["weight"] == pytest.approx(200.0)
    finally:
        store.close()


def test_store_cleanup_tolerates_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(tmp_path)
    try:
        name = store.save_frame(b"jpeg")
        path = store.frame_path(name)
        assert path is not None
        empty_dir = store.frames_dir / "1999-01-01"
        empty_dir.mkdir()
        real_stat = Path.stat
        real_rmdir = Path.rmdir

        def flaky_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self == path:
                raise OSError("vanished")
            return real_stat(self, *args, **kwargs)

        def flaky_rmdir(self: Path) -> None:
            if self == empty_dir:
                raise OSError("busy")
            real_rmdir(self)

        monkeypatch.setattr(Path, "stat", flaky_stat)
        monkeypatch.setattr(Path, "rmdir", flaky_rmdir)
        out = store.cleanup(frames_days=14, followup_days=3, samples_days=90, decisions_days=365, max_frames_mb=100)
        assert out["frames"] == 0
    finally:
        store.close()


# ------------------------------------------------------------------ 3. survey_map edge tiles

def test_paint_regions_keeps_right_and_bottom_edge_tiles() -> None:
    grid = LabelGrid.blank(0.0, -20.0, 20.0, 0.0)
    full = Region(label="driveway", polygon=[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)], confidence=0.9, source="rules")
    # Exact right edge (az + fov/2 == 20.0) and bottom edge (el - fov/2 == -20.0)
    grid.paint_regions([full], az=15.0, el=-15.0, fov=(10.0, 10.0), projection="rectilinear", detail=False)
    assert grid.at(20.0 - LABEL_DEG / 2, -20.0 + LABEL_DEG / 2) == "driveway"
    # Slightly overhanging right/bottom edges
    grid2 = LabelGrid.blank(0.0, -20.0, 20.0, 0.0)
    grid2.paint_regions([full], az=18.0, el=-18.0, fov=(10.0, 10.0), projection="rectilinear", detail=False)
    assert grid2.at(20.0 - LABEL_DEG / 2, -20.0 + LABEL_DEG / 2) == "driveway"


# ------------------------------------------------------------------ 4. engine lifecycle

def test_undo_patrol_clears_dwell_and_skips_quality_artifacts(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "suggest")
    try:
        seed(rig)
        rig.engine.tick("default")
        card = rig.store.decisions(statuses=("pending",))[0]
        rig.engine.approve(card["id"], "console")
        assert rig.engine.patrol.status("default")["approved_until"]
        undone = rig.engine.undo(card["id"], "console")
        assert undone["status"] == "undone"
        assert rig.engine.patrol.status("default")["approved_until"] is None
        assert dict(rig.world.client.sentry().get("state", {}).get("dwell_override", {})) == {}
        assert rig.store.exemplars("default") == []
        assert rig.store.get("scale:default:(patrol):schedule") is None
    finally:
        rig.close()


def test_undo_quality_learns_lever_bad_only_once(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="suggest", world={"night": True, "glare": None}, quality={"levers": ["aeTargetPercent"]})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.glare = (0.5, 0.5, 0.15)
        did = None
        for _ in range(3):
            did = rig.engine.check("default", "manual")
            if did is not None:
                break
        assert did is not None
        row = rig.store.decision(did)
        assert row is not None
        step = row["plan"]["steps"][0]
        rig.engine.approve(did, "console")
        before_bad = rig.store.lever("default", row["preset"], row["scene"], row["problem"], step["lever"])["bad"]
        rig.engine.undo(did, "console")
        after_bad = rig.store.lever("default", row["preset"], row["scene"], row["problem"], step["lever"])["bad"]
        assert after_bad - before_bad == 1
    finally:
        rig.close()


def test_apply_aim_skips_stale_immediate_regress_check(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="suggest", world={"night": False, "glare": None},
              quality={"levers": ["preset_aim"]}, capabilities={"presets": {"mode": "suggest"}})
    try:
        goto(rig, "Gate")
        frame = rig.engine.cams["default"].camera.snapshot()
        m = Metrics(1000.0, 0.0, 0.0, 120.0, 50.0, 1.0, 0.0, None, None)
        plan = {"steps": [{"lever": "preset_aim", "point": "Gate", "pan": 0.01, "tilt": 0.0}], "change": "re-aim", "expect": ""}
        did = rig.store.add_decision(
            {"camera": "default", "capability": "presets", "preset": "Gate", "scene": "DAY",
             "trigger": "manual", "problem": "blur", "confidence": 0.9, "source": "compose",
             "status": "pending", "structural": True},
            {"summary": "s", "change": "c", "expect": "", "warning": None, "plan": plan, "reason": "",
             "metrics": m.as_dict(), "glare_map": None, "model_json": {}, "outcome": None, "after_metrics": None},
        )
        assert frame
        # Even though row["metrics"]["sharp"] (1000) is far higher than the snapshot sharpness,
        # _apply_aim already validated sharpness back-to-back, so _apply must not immediately revert it.
        rig.engine.approve(did, "console")
        row = rig.store.decision(did)
        assert row is not None and row["status"] == "applied"
    finally:
        rig.close()


def test_verify_visit_matches_only_night_view_when_present(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="suggest", world={"night": True, "glare": None})
    try:
        m = Metrics(50.0, 0.0, 0.0, 100.0, 40.0, 1.0, 0.5, None, None)
        did = rig.store.add_decision(
            {"camera": "default", "capability": "quality", "preset": "Gate", "scene": "NIGHT",
             "trigger": "manual", "problem": "glare", "confidence": 0.9, "source": "rules",
             "status": "applied", "structural": True},
            {"summary": "s", "change": "c", "expect": "", "warning": None, "plan": {"steps": []}, "reason": "",
             "metrics": m.as_dict(), "applied": {"night_view": "GateNight", "point": "Gate"},
             "verify_due": [rig.clock() - 10], "outcome": None, "after_metrics": None},
        )
        # Visiting the DAY preset ("Gate") must NOT verify the night_view decision.
        rig.engine.verify_visit("default", "Gate", "NIGHT")
        row = rig.store.decision(did)
        assert row is not None and row["status"] == "applied"
        # Visiting GateNight DOES verify it.
        rig.engine.verify_visit("default", "GateNight", "NIGHT")
        row = rig.store.decision(did)
        assert row is not None and row["status"] == "kept"
    finally:
        rig.close()


def test_reconcile_uses_applied_at_not_creation_ts(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="suggest", world={"night": False, "glare": None})
    try:
        now = rig.clock()
        did = rig.store.add_decision(
            {"camera": "default", "capability": "quality", "preset": "Gate", "scene": "DAY",
             "trigger": "manual", "problem": "glare", "confidence": 0.9, "source": "rules",
             "status": "applied", "structural": False},
            {"summary": "s", "change": "c", "expect": "", "warning": None, "plan": {"steps": []},
             "reason": "", "metrics": Metrics(50.0, 0.0, 0.0, 100.0, 40.0, 1.0, 0.1, None, None).as_dict(),
             "applied_at": now - 60},
        )
        # Backdate creation ts by 2 days while applied_at is only 60s ago.
        rig.store._execute("UPDATE decisions SET ts=? WHERE id=?", (now - 2 * 86400, did))
        rig.engine.reconcile()
        row = rig.store.decision(did)
        assert row is not None and row["status"] == "applied"
    finally:
        rig.close()


def test_aim_timestamps_only_persisted_after_propose_records_decision(tmp_path: Path) -> None:
    with StubModels(chat_reply=chat_body({"framing": "too_much_sky"})) as stub:
        rig = Rig(tmp_path, mode="suggest", world={"night": False, "glare": None},
                  quality={"levers": ["preset_aim"]},
                  capabilities={"presets": {"mode": "suggest"}},
                  providers={"stub": {"kind": "chat", "base_url": stub.url, "allow_frames": True,
                                      "max_calls_per_hour": 100, "max_calls_per_day": 1000}},
                  tasks={"presets.compose": {"mode": "model", "provider": "stub", "model": "m", "send_frames": True}})
        try:
            providers = {n: build_provider(n, p) for n, p in rig.cfg.providers.items()}
            rig.engine.decider = Decider(rig.cfg.tasks, providers, rig.store.log_call)
            goto(rig, "Gate")
            rig.warm()
            rig.store._execute("DELETE FROM decisions")
            rig.store.put("aim_compose_at:default:Gate", 0)
            rig.store.put("aim_activity_at:default:Gate", 0)
            # Pre-seed an open decision so check() skips calling _propose().
            rig.store.add_decision(
                {"camera": "default", "capability": "quality", "preset": "Gate", "scene": "DAY",
                 "trigger": "manual", "problem": "glare", "confidence": 0.9, "source": "rules",
                 "status": "pending", "structural": False},
                {"summary": "s", "change": "c", "expect": "", "warning": None, "plan": {"steps": []}, "reason": "",
                 "metrics": Metrics(50.0, 0.0, 0.0, 100.0, 40.0, 1.0, 0.1, None, None).as_dict()},
            )
            now = rig.clock()
            for i in range(35):
                rig.store.add_people_xy("default", "Gate", now - 4 * 86400 + i * 10000, f"p{i}", 0.9, 0.5)
            assert rig.engine.check("default", "arrival") is None
            assert float(rig.store.get("aim_activity_at:default:Gate", 0)) == 0.0
            assert float(rig.store.get("aim_compose_at:default:Gate", 0)) == 0.0
            # Now clear open decisions and let _propose() record it.
            rig.store._execute("DELETE FROM decisions")
            did = rig.engine.check("default", "arrival")
            assert did is not None
            assert float(rig.store.get("aim_activity_at:default:Gate", 0)) > 0.0
        finally:
            rig.close()


# ------------------------------------------------------------------ 5. survey_run

def test_survey_revert_keeps_applied_frigate_proposal_and_guards_legacy_rows(tmp_path: Path, models: StubModels) -> None:  # noqa: F811
    rig = SRig(tmp_path, models=models)
    try:
        run = rig.run()
        map_id = run["map"]
        # Add a legacy pre-0.9.0b6 frigate proposal (no "suggestion") and a current applied one.
        rig.svc.db.add_proposal(map_id, "default", "frigate", {"name": "legacy"}, "applied")
        fid = rig.svc.db.add_proposal(
            map_id, "default", "frigate",
            {"suggestion": {"map": "day", "presets": {"Gate": {"zones": {"z1": {}}}}}},
            "applied",
        )
        assert rig.svc.zone_names("default", "Gate") == ["z1"]
        rig.store.put("survey_last_apply:default", {"created": [], "route": False, "previous_tour": None})
        rig.svc.revert("default", "console")
        fprop = rig.svc.db.proposal(fid)
        assert fprop is not None and fprop["status"] == "applied"
        # Legacy-only check returns [] cleanly without KeyError.
        rig.svc.db.update_proposal(fid, "expired")
        assert rig.svc.zone_names("default", "Gate") == []
        assert rig.svc.repropose_preset("default", "Gate", {"pan": 0.0, "tilt": 0.0, "zoom": 0.0}) is None
    finally:
        rig.close()


def test_survey_on_arrival_no_thread_when_kestrel_owns_writes(tmp_path: Path, models: StubModels, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    rig = SRig(tmp_path, models=models, survey={"frigate": {"url": "http://127.0.0.1:1", "camera": "ptz", "writer": "kestrel"}})
    try:
        started: list[Any] = []
        real_thread = threading.Thread

        def spy_thread(*args: Any, **kwargs: Any) -> threading.Thread:
            if kwargs.get("name") == "zone-switch":
                started.append(kwargs)
            return real_thread(*args, **kwargs)

        monkeypatch.setattr("osprey.assist.survey_run.threading.Thread", spy_thread)
        rig.svc.on_arrival({"frigate_camera": "ptz", "preset": "Gate"})
        assert rig.store.get("zones_at:ptz") == "Gate"
        assert started == []
    finally:
        rig.close()


def test_survey_housekeeping_switches_shared_frigate_camera_once_per_pass(tmp_path: Path) -> None:
    from assist_world import Clock
    from survey_world import PanoWorld

    clock = Clock()
    (tmp_path / "c1").mkdir()
    (tmp_path / "c2").mkdir()
    (tmp_path / "state").mkdir()
    w1 = PanoWorld(tmp_path / "c1", clock, presets=True)
    w2 = PanoWorld(tmp_path / "c2", clock, presets=True)
    store = Store(tmp_path / "state", clock=clock)
    try:
        cfg = parse_assist({
            "enabled": True,
            "storage": {"dir": str(tmp_path / "state")},
            "capabilities": {"survey": {"mode": "suggest"}, "quality": {"mode": "off"}},
            "survey": {"schedule": None, "frigate": {"url": "http://127.0.0.1:1", "camera": "ptz", "writer": "osprey"}},
        })
        eng = Engine(cfg, store, {"north": w1.client, "south": w2.client},
                     Decider(cfg.tasks, {}, store.log_call), clock=clock, sleep=clock.sleep)
        calls: list[str] = []
        def fake_switch(camera: str, sug: dict[str, Any] | None = None) -> dict[str, bool]:
            calls.append(camera)
            return {}

        eng.survey.switch_zones = fake_switch  # type: ignore[method-assign]
        eng.survey.housekeeping()
        assert calls == ["ptz"]
    finally:
        store.close()
        w1.close()
        w2.close()


# ------------------------------------------------------------------ 6. followup & patrol

def test_followup_does_not_spend_budget_when_hold_fails(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="off", world={"night": False, "glare": None},
              capabilities={"followup": {"mode": "act", "labels": ["car"]}, "patrol": {"mode": "off"}, "quality": {"mode": "off"}},
              frigate={"camera_map": {"default": "ptz"}, "detect_size": {"ptz": [1280, 720]}})
    try:
        goto(rig, "Gate")
        cs = rig.engine.cams["default"]
        released: list[bool] = []
        cs.camera.hold = lambda *_a, **_kw: (_ for _ in ()).throw(OspreyError(409, "busy", "busy"))  # type: ignore[method-assign]
        cs.camera.release = lambda: released.append(True)  # type: ignore[method-assign]
        ev = FrigateEvent("e1", "ptz", "new", "car", 0.9, (900, 100, 940, 160), True, 1.0, None, rig.clock())
        rig.engine.followup.on_event(ev)
        rig.clock.now += 5
        rig.engine.tick("default")
        assert rig.store.spent("default", "followup", 3600) == 0
        assert rig.store.spent("default", "move", 3600) == 0
        assert released == []
    finally:
        rig.close()


def test_followup_and_patrol_concurrent_access(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "observe")
    try:
        fu = Followup(rig.engine)
        errors: list[Exception] = []

        def feed_events() -> None:
            try:
                for i in range(60):
                    ev = FrigateEvent(f"e{i}", "ptz", "new", "person", 0.9, (900, 100, 940, 160), True, 1.0, None, rig.clock())
                    fu.on_event(ev)
                    rig.engine.patrol.on_event(ev)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def poll_status() -> None:
            try:
                for _ in range(60):
                    fu.status("default")
                    rig.engine.patrol.status("default")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1, t2 = threading.Thread(target=feed_events), threading.Thread(target=poll_status)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert not errors
    finally:
        rig.close()


# ------------------------------------------------------------------ 7. notify, server, privacy_offer

def test_paho_on_message_does_not_block_network_loop() -> None:
    adapter = PahoAdapter(BrokerConfig())
    entered = threading.Event()
    release = threading.Event()

    def slow_cb(_t: str, _p: bytes, _r: bool) -> None:
        entered.set()
        release.wait(2.0)

    adapter.subscribe("t", slow_cb)
    msg = SimpleNamespace(topic="t", payload=b"x", retain=False)
    # Must return immediately even though slow_cb blocks on release.
    adapter._on_message(None, None, msg)
    assert entered.wait(2.0)
    release.set()


def test_server_404_missing_map_files_409_osprey_error_and_exemplars_camera(tmp_path: Path, models: StubModels) -> None:  # noqa: F811
    rig = SRig(tmp_path, models=models)
    tok = tmp_path / "tok"
    tok.write_text(TOKEN)
    srv = AssistServer(("127.0.0.1", 0), rig.engine, str(tok))
    srv.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def req(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, bytes]:
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(
            base + path, data=data, method=method,
            headers={"Authorization": f"Bearer {TOKEN}", **({"Content-Type": "application/json"} if data else {})},
        )
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    try:
        # Unknown camera on /exemplars -> 409
        assert req("GET", "/exemplars?camera=nope")[0] == 409
        # Missing panorama/overlay files -> 404 (not 200 empty bytes)
        smap_id = rig.svc.db.add_map(99, "default", "day", {"geometry": {}, "coverage": 1.0, "regions": [], "extent": [-180, -90, 180, 90]})
        assert smap_id > 0
        assert req("GET", "/survey/panorama.jpg?kind=day")[0] == 404
        assert req("GET", "/survey/overlay.png?kind=day")[0] == 404
        # OspreyError inside _decision() -> 409
        did = rig.store.add_decision(
            {"camera": "default", "capability": "quality", "preset": "Gate", "scene": "DAY",
             "trigger": "manual", "problem": "glare", "confidence": 0.9, "source": "rules",
             "status": "pending", "structural": False},
            {"summary": "s", "change": "c", "expect": "", "warning": None, "plan": {"steps": []}, "reason": "",
             "metrics": Metrics(50.0, 0.0, 0.0, 100.0, 40.0, 1.0, 0.1, None, None).as_dict()},
        )
        orig_approve = rig.engine.approve
        try:
            rig.engine.approve = lambda *_a, **_kw: (_ for _ in ()).throw(OspreyError(502, "camera_down", "down"))  # type: ignore[method-assign]
            assert req("POST", f"/decisions/{did}/approve", {})[0] == 409
        finally:
            rig.engine.approve = orig_approve  # type: ignore[method-assign]
    finally:
        srv.shutdown()
        srv.server_close()
        rig.close()


def test_privacy_offer_does_not_reannounce_unchanged_pending(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="off", world={"night": False, "glare": None},
              capabilities={"survey": {"mode": "suggest"}},
              survey={"frigate": {"url": "http://127.0.0.1:1", "camera": "ptz", "writer": "osprey"}})
    try:
        zone = {"name": "Window", "preset": 1, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.2}
        rig.engine.cams["default"].camera.privacy = lambda: {"zones": [zone]}  # type: ignore[method-assign]
        announced: list[int] = []
        rig.engine._announce = lambda: announced.append(1)  # type: ignore[method-assign]
        rig.engine.privacy.sync("default")
        assert len(announced) == 1
        rig.engine.privacy.sync("default")
        assert len(announced) == 1
    finally:
        rig.close()
