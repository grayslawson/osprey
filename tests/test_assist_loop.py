"""Assist against a simulated camera: the whole loop through the real Osprey web API."""

from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from osprey.assist import config as acfg
from osprey.assist.decide import Decider
from osprey.assist.engine import Engine, Refused, _metrics_from
from osprey.assist.store import Store
from assist_world import ISP_ALLOWED, Clock, World


def make_cfg(tmp: Path, **over: Any) -> acfg.AssistConfig:
    raw: dict[str, Any] = {"enabled": True, "storage": {"dir": str(tmp / "state")}, "capabilities": {"quality": {
        "mode": "suggest", "settle_sec": 1, "isp_settle_sec": 1, "verify_after_sec": [60, 600]}}}
    for key, value in over.items():
        if key == "quality":
            raw["capabilities"]["quality"].update(value)
        elif key == "capabilities":
            raw["capabilities"].update(value)
        else:
            raw[key] = value
    return acfg.parse(raw)


class Rig:
    def __init__(self, tmp: Path, *, mode: str = "suggest", world: dict[str, Any] | None = None, **over: Any) -> None:
        self.clock = Clock()
        self.world = World(tmp, self.clock, **(world or {}))
        self.cfg = make_cfg(tmp, **{**over, "quality": {"mode": mode, **over.get("quality", {})}})
        self.store = Store(self.cfg.state_dir, clock=self.clock)
        self.engine = Engine(self.cfg, self.store, {"default": self.world.client}, Decider(self.cfg.tasks, {}, self.store.log_call),
                             clock=self.clock, sleep=self.clock.sleep)
        self.cam = self.world.camera

    def warm(self, n: int = 10) -> None:
        """Learn a baseline from healthy samples of the current view."""
        glare, self.world.glare = self.world.glare, None
        exposure = self.world.exposure
        self.world.exposure = 1.0
        for _ in range(n):
            self.engine.check("default", "manual")
            self.clock.now += 700
        self.world.glare, self.world.exposure = glare, exposure

    def close(self) -> None:
        self.world.close()
        self.store.close()


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path)
    try:
        yield r
    finally:
        r.close()


def goto(rig: Any, name: str) -> None:
    rig.world._goto_name(name)


def quiet_window() -> str:
    """A quiet window that covers the whole day, whatever time zone the machine is in."""
    return "00:00-23:59"


def test_a_setting_change_goes_on_during_quiet_hours(tmp_path: Path) -> None:
    # quiet_hours stops moves; a plain setting change carries on
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None},
              guardrails={"quiet_hours": [quiet_window()], "quiet_isp": False})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.exposure = 1.5
        decision = next((i for i in [rig.engine.check("default", "arrival") for _ in range(3)] if i), None)
        assert decision is not None
        assert rig.world.isp["aeTargetPercent"] == 45
    finally:
        rig.close()


def test_quiet_isp_stops_a_setting_change_during_quiet_hours(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None},
              guardrails={"quiet_hours": [quiet_window()], "quiet_isp": True})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.exposure = 1.5
        [rig.engine.check("default", "arrival") for _ in range(3)]
        assert rig.world.isp["aeTargetPercent"] == 50  # the camera was left alone
        rows = rig.store.decisions(camera="default", limit=5)
        assert rows and all(row["status"] == "failed" for row in rows)
    finally:
        rig.close()


def test_stored_frames_are_no_wider_than_frame_store_px(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None},
              storage={"dir": str(tmp_path / "state"), "frame_store_px": 320})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.exposure = 1.5
        decision = next((i for i in [rig.engine.check("default", "arrival") for _ in range(3)] if i), None)
        assert decision is not None
        row = rig.store.decision(decision)
        assert row is not None
        names = [row.get("before_frame"), row.get("after_frame")]
        assert any(names)
        for name in names:
            if not name:
                continue
            data = rig.store.frame(name)
            assert data is not None
            with Image.open(io.BytesIO(data)) as img:
                assert img.width <= 320
    finally:
        rig.close()


def test_night_glare_becomes_a_night_view_suggestion(rig: Rig) -> None:
    goto(rig, "BackPorch")
    rig.warm()
    base = rig.cam.motion.position
    found = None
    for _ in range(2):  # the two-sample rule
        found = rig.engine.check("default", "arrival") or found
        rig.clock.now += 700
    assert found is not None
    row = rig.store.decision(found)
    assert row is not None
    assert row["status"] == "pending" and row["problem"] == "glare" and row["structural"]
    assert row["change"].startswith("New night view BackPorchNight")
    assert row["before_frame"] and row["after_frame"] and row["warning"]
    assert rig.cam.motion.position == base  # the head went back where it was
    assert rig.world.manager.hold_remaining(rig.cam.mac) == 0  # and the patrol hold was released
    assert "BackPorchNight" not in rig.world.preset_names()  # nothing is saved before approval
    after = rig.store.frame(row["after_frame"])
    assert after is not None and rig.store.frame(row["before_frame"]) is not None
    assert row["after_metrics"]["glare"] <= row["metrics"]["glare"] * 0.5


def test_approving_the_night_view_saves_the_preset_and_sets_the_patrol(rig: Rig) -> None:
    goto(rig, "BackPorch")
    rig.warm()
    ids = [rig.engine.check("default", "arrival") for _ in range(2)]
    decision = next(i for i in ids if i)
    out = rig.engine.approve(decision, "console")
    assert out["status"] == "applied"
    assert "BackPorchNight" in rig.world.preset_names()
    points = rig.world.manager.config(rig.cam.mac).points  # type: ignore[union-attr]
    assert {p.name: p.night_preset for p in points}["BackPorch"] == "BackPorchNight"
    # at night the patrol's night view is judged on its next visit
    goto(rig, "BackPorchNight")
    rig.clock.now += 120
    rig.engine.verify_visit("default", "BackPorchNight", "NIGHT")
    assert rig.store.decision(decision)["status"] == "applied"  # type: ignore[index]  # one more check is owed
    rig.clock.now += 700
    rig.engine.verify_visit("default", "BackPorchNight", "NIGHT")
    assert rig.store.decision(decision)["status"] == "kept"  # type: ignore[index]


def test_undoing_a_night_view_clears_the_patrol_setting(rig: Rig) -> None:
    goto(rig, "BackPorch")
    rig.warm()
    decision = next(i for i in [rig.engine.check("default", "arrival") for _ in range(2)] if i)
    rig.engine.approve(decision, "console")
    out = rig.engine.undo(decision, "console")
    assert out["status"] == "undone"
    points = rig.world.manager.config(rig.cam.mac).points  # type: ignore[union-attr]
    assert all(p.night_preset is None for p in points)


def test_a_rejection_teaches_and_five_mute(rig: Rig) -> None:
    goto(rig, "BackPorch")
    rig.warm()
    decision = next(i for i in [rig.engine.check("default", "arrival") for _ in range(2)] if i)
    rig.engine.reject(decision, "ha", "not_a_problem")
    assert float(rig.store.get("scale:default:BackPorch:glare")) > 1.0
    with pytest.raises(Refused):
        rig.engine.approve(decision, "console")  # it is not pending any more


def test_overexposure_in_act_mode_applies_then_keeps_with_a_profile(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.exposure = 1.5
        ids = [rig.engine.check("default", "arrival") for _ in range(3)]
        decision = next(i for i in ids if i)
        row = rig.store.decision(decision)
        assert row is not None and row["status"] == "applied" and row["problem"] in ("over", "glare")
        assert rig.world.isp["aeTargetPercent"] == 45
        rig.clock.now += 61
        rig.engine.verify_visit("default", "Gate", "DAY")
        rig.clock.now += 600
        rig.engine.verify_visit("default", "Gate", "DAY")
        assert rig.store.decision(decision)["status"] == "kept"  # type: ignore[index]
        assert rig.store.profile("default", "Gate", "DAY") == {"aeTargetPercent": 45}
        # arriving at another preset puts the setting back home; coming back re-applies it
        rig.engine._apply_profile(rig.engine.cams["default"], "BackPorch", "DAY")
        assert rig.world.isp["aeTargetPercent"] == 50
        rig.engine._apply_profile(rig.engine.cams["default"], "Gate", "DAY")
        assert rig.world.isp["aeTargetPercent"] == 45
    finally:
        rig.close()


def test_a_change_that_does_not_help_is_reverted_and_cooled_down(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.exposure = 1.5
        decision = next(i for i in [rig.engine.check("default", "arrival") for _ in range(3)] if i)
        rig.world.perverse = True  # now the fix makes things worse
        rig.clock.now += 61
        rig.engine.verify_visit("default", "Gate", "DAY")
        row = rig.store.decision(decision)
        assert row is not None and row["status"] == "reverted"
        assert rig.world.isp["aeTargetPercent"] == 50  # the prior value is back
        assert "aeTargetPercent" in rig.store.blocked_levers("default", "Gate", "DAY", row["problem"])
    finally:
        rig.close()


def test_blur_is_fixed_by_a_zoom_nudge_and_never_writes_isp(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.defocus = True
        decision = next(i for i in [rig.engine.check("default", "arrival") for _ in range(3)] if i)
        row = rig.store.decision(decision)
        assert row is not None and row["problem"] == "blur" and row["status"] == "applied"
        assert rig.world.defocus is False
        assert rig.world.isp_log == []
    finally:
        rig.close()


def test_frigate_and_people_always_win(rig: Rig) -> None:
    goto(rig, "BackPorch")
    rig.warm()
    before = len(rig.world.moves)
    held: list[dict[str, object]] = [{"auto_active_age_sec": 3.0}, {"manual_hold_remaining_sec": 12.0}]
    for signals in held:
        rig.world.signals = signals
        with pytest.raises(Refused):
            rig.engine.check("default", "manual")
        assert rig.engine.check("default", "arrival") is None
    assert len(rig.world.moves) == before and rig.world.isp_log == []
    rig.world.signals = {"auto_active_age_sec": 3600.0}  # an old track is not tracking
    assert any(rig.engine.check("default", "arrival") for _ in range(2))


def test_a_trial_uses_up_its_budget(tmp_path: Path) -> None:
    rig = Rig(tmp_path, world={"night": False, "glare": None}, guardrails={"trials_per_hour": 1})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.exposure = 1.5
        first = [rig.engine.check("default", "arrival") for _ in range(2)]
        assert any(first)
        assert rig.store.spent("default", "trial", 3600) == 1
        rig.clock.now += 400
        assert all(rig.engine.check("default", "arrival") is None for _ in range(3))
        assert rig.store.spent("default", "trial", 3600) == 1
    finally:
        rig.close()


def test_only_allowlisted_isp_keys_ever_reach_the_camera(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.exposure = 1.5
        for _ in range(4):
            rig.engine.check("default", "arrival")
            rig.clock.now += 400
        assert rig.world.isp_log
        assert all(set(write) <= ISP_ALLOWED for write in rig.world.isp_log)
    finally:
        rig.close()


def test_the_kill_switch_releases_and_restores(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None})
    try:
        goto(rig, "Gate")
        rig.warm()
        rig.world.exposure = 1.5
        decision = next(i for i in [rig.engine.check("default", "arrival") for _ in range(3)] if i)
        rig.clock.now += 61
        rig.engine.verify_visit("default", "Gate", "DAY")
        rig.clock.now += 600
        rig.engine.verify_visit("default", "Gate", "DAY")
        assert rig.world.isp["aeTargetPercent"] == 45 and rig.store.decision(decision)["status"] == "kept"  # type: ignore[index]
        rig.engine.set_enabled(False)
        assert rig.world.isp["aeTargetPercent"] == 50
        with pytest.raises(Refused):
            rig.engine.check("default", "manual")
        assert not rig.engine.enabled
    finally:
        rig.close()


def test_observe_mode_only_logs(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="observe")
    try:
        goto(rig, "BackPorch")
        rig.warm()
        decision = next(i for i in [rig.engine.check("default", "arrival") for _ in range(2)] if i)
        assert rig.store.decision(decision)["status"] == "observed"  # type: ignore[index]
        assert rig.world.isp_log == [] and "BackPorchNight" not in rig.world.preset_names()
    finally:
        rig.close()


def test_pending_suggestions_expire(rig: Rig) -> None:
    goto(rig, "BackPorch")
    rig.warm()
    decision = next(i for i in [rig.engine.check("default", "arrival") for _ in range(2)] if i)
    rig.clock.now += 73 * 3600
    rig.engine.expire_pending()
    assert rig.store.decision(decision)["status"] == "expired"  # type: ignore[index]


def test_the_loop_notices_the_patrol_arriving_and_checks_the_view(rig: Rig) -> None:
    """tick() sees the patrol's move counter change, waits for the camera to settle, then checks."""
    goto(rig, "BackPorch")
    rig.warm()
    patrol = rig.world.manager._runtimes[rig.cam.mac].patrol
    found = None
    for _ in range(3):
        patrol._index = 0  # the next move is BackPorch
        patrol._next_move_at = 0.0
        assert patrol.step()  # the patrol arrives
        rig.engine.tick("default")  # sees the new move, notes the arrival
        rig.clock.now += 2
        rig.engine.tick("default")  # settled: checks the view
        rig.clock.now += 400
        found = found or next(iter(rig.store.decisions(limit=1)), None)
    assert found is not None and found["trigger"] == "arrival" and found["problem"] == "glare"
    assert rig.store.profile("default", "BackPorch", "NIGHT") == {}  # nothing learned until something is kept


def test_main_opens_the_assist_door_only_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from osprey import main
    options = main.Options(host="192.0.2.10", cert=tmp_path / "osprey.pem")
    monkeypatch.delenv("OSPREY_ASSIST_TOKEN_FILE", raising=False)
    monkeypatch.delenv("OSPREY_ASSIST_SCOPES", raising=False)
    assert main.assist_link(options) is None
    enabled = main.Options(host="192.0.2.10", cert=tmp_path / "osprey.pem", assist={**options.assist, "enabled": True, "scopes": ["quality"]})
    link = main.assist_link(enabled)
    assert link is not None and link.scopes == frozenset({"quality"}) and len(link.token) >= 32
    assert (tmp_path / "assist-token").stat().st_mode & 0o777 == 0o600
    assert main.assist_link(enabled) == link  # the token survives a restart
    monkeypatch.setenv("OSPREY_ASSIST_TOKEN_FILE", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("OSPREY_ASSIST_SCOPES", "quality,presets")
    other = main.assist_link(options)
    assert other is not None and other.scopes == frozenset({"quality", "presets"}) and (tmp_path / "elsewhere").exists()


def test_the_oscillation_guard_freezes_a_preset_after_too_many_writes_and_thaws_on_a_scene_change(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="auto", world={"night": False, "glare": None})
    try:
        goto(rig, "Gate")
        rig.warm()
        cs = rig.engine.cams["default"]
        for _ in range(3):  # three automatic writes inside an hour
            rig.engine._count_write(cs, "Gate")
        assert not rig.engine._preset_frozen(cs, "Gate")
        rig.engine._count_write(cs, "Gate")  # the fourth freezes it
        assert rig.engine._preset_frozen(cs, "Gate") and not rig.engine._preset_frozen(cs, "BackPorch")
        rig.world.exposure = 1.5
        found = next((i for i in [rig.engine.check("default", "arrival") for _ in range(3)] if i), None)
        row = rig.store.decision(found) if found else None
        assert row is not None and row["status"] == "pending" and "stopped applying" in str(row["warning"])
        assert rig.world.isp["aeTargetPercent"] == 50  # nothing was written by itself
        cs.scene_since = rig.clock.now + 1  # the scene changed: the freeze is over
        assert not rig.engine._preset_frozen(cs, "Gate")
    finally:
        rig.close()


def test_a_second_flip_of_direction_freezes_the_lever(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="act", world={"night": False, "glare": None})
    try:
        cs = rig.engine.cams["default"]
        for good, change in ((True, 1), (True, -1), (True, 1)):
            row = {"preset": "Gate", "scene": "DAY", "problem": "under",
                   "plan": {"steps": [{"lever": "aeTargetPercent", "from": 50, "to": 50 + 5 * change}]}}
            rig.engine._learn_lever(cs, row, good=good)
            rig.clock.now += 60
        assert rig.store.lever("default", "Gate", "DAY", "under", "aeTargetPercent")["frozen"]
        assert "aeTargetPercent" in rig.store.blocked_levers("default", "Gate", "DAY", "under")
    finally:
        rig.close()


def test_a_verdict_becomes_an_exemplar_that_reaches_the_next_prompt_and_pins_survive(rig: Rig) -> None:
    goto(rig, "BackPorch")
    rig.warm()
    decision = next(i for i in [rig.engine.check("default", "arrival") for _ in range(2)] if i)
    rig.engine.reject(decision, "ha", "not_a_problem")
    [ex] = rig.store.exemplars("default")
    assert (ex["verdict"], ex["reason"], ex["problem"], ex["preset"]) == ("reject", "not_a_problem", "glare", "BackPorch")
    assert rig.store.exemplars_near("default", "Gate", ex["features"], 3)[0]["id"] == ex["id"]  # other presets still qualify
    cs = rig.engine.cams["default"]
    ctx = rig.engine._context(cs, "BackPorch", "NIGHT", _metrics_from(ex["features"]), {}, [], set())
    assert any(s.startswith("reject (not_a_problem): glare at BackPorch") for s in ctx.similar)
    assert rig.store.pin_exemplar(ex["id"], True, 1) and rig.store.exemplars("default")[0]["pinned"]
    for n in range(60):  # the cap drops the oldest unpinned ones, never the pinned one
        rig.store.add_exemplar(1000 + n, {**{k: ex[k] for k in ("camera", "preset", "scene", "problem", "change")},
                                           "metrics": ex["features"], "before_frame": None}, "approve", "", 5)
    kept = rig.store.exemplars("default")
    assert len(kept) == 5 and kept[0]["id"] == ex["id"] and kept[0]["pinned"]
    assert not rig.store.pin_exemplar(kept[1]["id"], True, 1)  # at most `limit` pinned


def test_the_preset_is_where_the_camera_points_not_the_patrols_last_stop(rig: Rig) -> None:
    pos = {"pan": 0.1, "tilt": 0.2, "zoom": 0.3}
    state = {"ptz": {"position": pos}, "presets": [{"name": "Gate", "position": pos}, {"name": "Yard", "position": {"pan": 0.9, "tilt": 0.9, "zoom": 0.9}}]}
    patrol_at_yard = {"state": {"point": "Yard"}}
    assert rig.engine._preset_name(state, patrol_at_yard) == "Gate"  # a manual goto left the patrol's point behind
    state["ptz"]["position"] = {"pan": -0.5, "tilt": -0.5, "zoom": 0.0}  # type: ignore[index]
    assert rig.engine._preset_name(state, patrol_at_yard) == "(free)"
    assert rig.engine._preset_name({"ptz": {"position": pos}}, patrol_at_yard) == "Yard"  # no preset list to compare with


def lasting_glare(rig: Rig, preset: str = "Gate", scene: str = "DAY") -> None:
    """A week of samples that all show the glare, as a view that has had it for days would."""
    for _ in range(30):
        rig.store.add_sample("default", preset, scene, "periodic", {"glare": 0.09, "sharp": 40.0})
        rig.clock.now += 4 * 3600


def aim_rig(tmp: Path, mode: str = "suggest", **over: Any) -> Rig:
    rig = Rig(tmp, mode="suggest", world={"night": False}, quality={"levers": ["preset_aim"]},
              capabilities={"presets": {"mode": mode}}, **over)
    goto(rig, "Gate")
    rig.warm()
    lasting_glare(rig)
    return rig


def aim_suggestion(rig: Rig) -> int | None:
    for _ in range(3):
        found = rig.engine.check("default", "arrival")
        rig.clock.now += 700
        if found:
            return found
    return None


def test_a_lasting_day_glare_suggests_a_small_reaim_and_leaves_the_preset_alone_until_approved(tmp_path: Path) -> None:
    rig = aim_rig(tmp_path)
    try:
        before = rig.cam.presets[2].position
        found = aim_suggestion(rig)
        row = rig.store.decision(found) if found else None
        assert row is not None and row["status"] == "pending" and row["capability"] == "presets" and row["structural"]
        step = row["plan"]["steps"][0]
        assert step["lever"] == "preset_aim" and abs(step["pan"]) <= 0.03 and abs(step["tilt"]) <= 0.03
        assert step["sharp_after"] >= 0.9 * step["sharp_before"] and "Frigate zones" in row["warning"]
        assert rig.cam.presets[2].position == before  # a suggestion changes nothing
        out = rig.engine.approve(found, "console")  # type: ignore[arg-type]
        assert out["status"] in ("applied", "kept") and rig.cam.presets[2].position != before
        assert rig.world.preset_names().count("Gate") == 1  # the same slot was saved over, no twin
        undone = rig.engine.undo(found, "console")  # type: ignore[arg-type]
        assert undone["status"] == "undone"
        assert abs(rig.cam.presets[2].position.pan - before.pan) < 5 and abs(rig.cam.presets[2].position.tilt - before.tilt) < 5
    finally:
        rig.close()


def test_no_reaim_without_lasting_glare_or_with_self_tuning_off(tmp_path: Path) -> None:
    rig = aim_rig(tmp_path, mode="off")
    try:
        found = aim_suggestion(rig)  # the glare is seen, but with self-tuning off nothing can be done about it
        assert found is not None and rig.store.decision(found)["status"] == "observed"  # type: ignore[index]
        rig.store._execute("DELETE FROM decisions")
        rig.engine.set_mode("presets", "suggest")
        rig.store._execute("DELETE FROM samples")  # a view with no history has no lasting glare
        found = aim_suggestion(rig)
        assert found is not None and rig.store.decision(found)["status"] == "observed"  # type: ignore[index]
        rig.store._execute("DELETE FROM decisions")
        lasting_glare(rig)
        found = aim_suggestion(rig)
        assert found is not None and rig.store.decision(found)["status"] == "pending"  # type: ignore[index]
    finally:
        rig.close()


def test_a_reaim_that_softens_the_picture_is_put_back(tmp_path: Path) -> None:
    rig = aim_rig(tmp_path)
    try:
        found = aim_suggestion(rig)
        assert found is not None
        before = rig.cam.presets[2].position
        row = rig.store.decision(found)
        rig.world.soften = lambda: rig.cam.presets[2].position != before  # soft once the preset has been saved over
        with pytest.raises(Refused):
            rig.engine.approve(found, "console")
        assert rig.store.decision(found)["status"] == "failed"  # type: ignore[index]
        assert abs(rig.cam.presets[2].position.pan - before.pan) < 5
        assert row is not None
    finally:
        rig.close()


def test_a_call_that_arrives_while_the_previous_one_is_still_leaving_the_lease_goes_through(rig: Rig) -> None:
    # The server replies, then leaves the lease. Assist's next move can land in between (seen as a CI-only 409
    # in the night-view undo test), so the lease must not turn it away.
    goto(rig, "BackPorch")
    with rig.world.manager.gate.lease("assist", rig.cam.mac):
        rig.cam.motion.update(rig.cam.motion.position, activity=0)
        rig.engine.cams["default"].camera.goto(1)


def test_arrival_skips_stale_snapshot_by_timestamp_and_duplicate_bytes(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="suggest", world={"night": False, "glare": None})
    try:
        goto(rig, "BackPorch")
        cs = rig.engine.cams["default"]
        orig_snapshot_with_meta = cs.camera.snapshot_with_meta  # type: ignore[attr-defined]

        # First arrival on BackPorch succeeds and records a sample.
        first_frame, _ = orig_snapshot_with_meta()
        cs.last_arrival_ts = rig.clock.now
        cs.camera.snapshot_with_meta = lambda: (first_frame, rig.clock.now + 1.0)  # type: ignore[attr-defined]
        rig.engine.check("default", "arrival")
        rows = rig.store._fetchall("SELECT preset FROM samples ORDER BY id")
        assert [r["preset"] for r in rows] == ["BackPorch"]

        # Move to Gate, but return a snapshot whose timestamp predates arrival.
        goto(rig, "Gate")
        rig.clock.now += 60
        cs.last_arrival_ts = rig.clock.now
        cs.camera.snapshot_with_meta = lambda: (b"\xff\xd8fresh-looking-but-old", rig.clock.now - 5.0)  # type: ignore[attr-defined]
        assert rig.engine.check("default", "arrival") is None
        rows = rig.store._fetchall("SELECT preset FROM samples ORDER BY id")
        assert [r["preset"] for r in rows] == ["BackPorch"]

        # Without a timestamp header, identical bytes from BackPorch are still skipped on Gate.
        cs.camera.snapshot_with_meta = lambda: (first_frame, None)  # type: ignore[attr-defined]
        assert rig.engine.check("default", "arrival") is None
        rows = rig.store._fetchall("SELECT preset FROM samples ORDER BY id")
        assert [r["preset"] for r in rows] == ["BackPorch"]

        # A genuinely fresh snapshot for Gate is scored and recorded.
        gate_frame, _ = orig_snapshot_with_meta()
        cs.camera.snapshot_with_meta = lambda: (gate_frame, rig.clock.now + 1.0)  # type: ignore[attr-defined]
        rig.engine.check("default", "arrival")
        rows = rig.store._fetchall("SELECT preset FROM samples ORDER BY id")
        assert [r["preset"] for r in rows] == ["BackPorch", "Gate"]
    finally:
        rig.close()
