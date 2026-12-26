"""Self-tuning presets: the presets.compose probe, the weekly heat suggestion, and the Frigate-zone note on a re-aim."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from osprey.assist import config as acfg
from osprey.assist.decide import Decider
from osprey.assist.providers import build_provider
from stub_models import StubModels, chat_body
from test_assist_loop import Rig, goto
from test_survey import SRig, models  # noqa: F401  (models is a fixture)

WEEK = 7 * 86400


def compose_rig(tmp: Path, stub: StubModels, **over: Any) -> Rig:
    rig = Rig(tmp, mode="suggest", world={"night": False, "glare": None}, quality={"levers": ["preset_aim"]},
              capabilities={"presets": {"mode": over.pop("presets", "suggest")}},
              providers={"stub": {"kind": "chat", "base_url": stub.url, "allow_frames": True,
                                  "max_calls_per_hour": 100, "max_calls_per_day": 1000}},
              tasks={"presets.compose": {"mode": "model", "provider": "stub", "model": "m", "send_frames": True}}, **over)
    providers = {n: build_provider(n, p) for n, p in rig.cfg.providers.items()}
    rig.engine.decider = Decider(rig.cfg.tasks, providers, rig.store.log_call)
    goto(rig, "Gate")
    rig.warm()
    rig.store._execute("DELETE FROM decisions")          # warming asked the model once and may have filed a card: start clean
    rig.store.put("aim_compose_at:default:Gate", 0)
    return rig


def test_the_compose_task_needs_pictures_and_is_off_by_default() -> None:
    import pytest
    assert acfg.parse({}).tasks["presets.compose"].mode == "rules"
    with pytest.raises(ValueError, match="send_frames"):
        acfg.parse({"tasks": {"presets.compose": {"mode": "model", "provider": "p", "model": "m"}},
                    "providers": {"p": {"kind": "chat", "base_url": "http://x", "allow_frames": True}}})


def test_a_badly_framed_view_becomes_a_small_reaim_card_once_a_week(tmp_path: Path) -> None:
    with StubModels(chat_reply=chat_body({"framing": "too_much_sky"})) as stub:
        rig = compose_rig(tmp_path, stub)
        try:
            before = rig.cam.presets[2].position
            found = next(i for i in [rig.engine.check("default", "arrival") for _ in range(2)] if i)
            row = rig.store.decision(found)
            assert row is not None and row["status"] == "pending" and row["capability"] == "presets"
            step = row["plan"]["steps"][0]
            assert step["lever"] == "preset_aim" and step["pan"] == 0 and -0.03 <= step["tilt"] < 0   # down, capped
            assert rig.cam.presets[2].position == before                                              # nothing moved yet
            assert row["model_json"]["source"] == "compose"
            asked = len(stub.requests)
            rig.store._execute("DELETE FROM decisions")
            rig.clock.now += 3 * 86400
            assert rig.engine._compose_aim(rig.engine.cams["default"], "Gate", b"x") is None          # asked this week already
            assert len(stub.requests) == asked
        finally:
            rig.close()


def test_a_well_framed_view_or_self_tuning_off_asks_nothing_more(tmp_path: Path) -> None:
    with StubModels(chat_reply=chat_body({"framing": "ok"})) as stub:
        rig = compose_rig(tmp_path, stub)
        try:
            assert [rig.engine.check("default", "arrival") for _ in range(2)] == [None, None]
            assert stub.requests                                                                      # it did ask
        finally:
            rig.close()
    with StubModels(chat_reply=chat_body({"framing": "too_much_sky"})) as stub:
        (tmp_path / "off").mkdir()
        rig = compose_rig(tmp_path / "off", stub, presets="off")
        try:
            assert [rig.engine.check("default", "arrival") for _ in range(2)] == [None, None]
            assert not stub.requests
        finally:
            rig.close()


def hot_survey(rig: SRig) -> None:
    rig.run()


def test_where_frigate_keeps_seeing_things_and_no_preset_looks_a_pending_suggestion_is_made(tmp_path: Path, models: StubModels) -> None:  # noqa: F811
    rig = SRig(tmp_path, models=models, survey={"frigate": {"url": "http://127.0.0.1:1", "camera": "front"}})
    try:
        rig.run()
        svc, now = rig.svc, rig.clock()
        cam = rig.engine.cams["default"]
        svc.db.add_heat("default", 8, -4, 40, 14)                              # the driveway: Survey already suggests a preset there
        assert svc.propose_from_heat("default", now) is None
        svc.db.add_heat("default", -10, 2, 40, 14)                             # a spot nobody looks at
        pid = svc.propose_from_heat("default", now)
        p = svc.db.proposal(pid or 0)
        assert p is not None and p["status"] == "pending" and p["type"] == "preset" and p["action"] == "create"
        assert p["name"] == "Busy spot 1" and "Frigate saw" in p["reason"]
        assert svc.propose_from_heat("default", now + 3600) is None            # one a week
        assert svc.propose_from_heat("default", now + 8 * 86400) is None       # and that spot is now covered by the suggestion
        assert not any(q["name"] == "Busy spot 1" for q in cam.camera.presets())   # approval only: nothing saved
        rig.engine.set_mode("presets", "off")
        svc.db.add_heat("default", -20, 4, 40, 14)
        assert svc.propose_from_heat("default", now + 2 * WEEK) is None
    finally:
        rig.close()


def test_a_reaim_card_names_the_frigate_zones_that_will_sit_off(tmp_path: Path, models: StubModels) -> None:  # noqa: F811
    rig = SRig(tmp_path, models=models)
    try:
        run = rig.run()
        cs = rig.engine.cams["default"]
        assert rig.engine._aim_warning(cs, "Gate").startswith("Frigate zones and masks")      # generic when none are known
        sug = {"map": "day", "presets": {"Gate": {"zones": {"gate_area": {}, "path": {}}}}}
        rig.svc.db.add_proposal(run["map"], "default", "frigate", {"suggestion": sug}, "applied")
        assert rig.svc.zone_names("default", "gate") == ["gate_area", "path"]
        note = rig.engine._aim_warning(cs, "Gate")
        assert "2 zone(s)" in note and "gate_area" in note and "new zones" in note
        assert rig.svc.zone_names("default", "Yard") == []
    finally:
        rig.close()
