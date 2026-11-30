"""touch_focus (off by default) and the re-aim never save a lower focus than the preset already has."""

from __future__ import annotations

from pathlib import Path

import pytest

from osprey.assist.engine import Refused
from osprey.assist.patrol import _Track
from test_assist_loop import Rig, goto

GATE = 2   # the preset's token in the simulated camera; its stored focus is 50


def blur_rig(tmp: Path, mode: str, delta: int | None) -> Rig:
    rig = Rig(tmp, mode=mode, world={"night": False, "glare": None}, quality={"levers": ["touch_focus"]})
    rig.world.touch_delta = delta
    goto(rig, "Gate")
    rig.warm()
    rig.world.defocus = True
    return rig


def blur_decision(rig: Rig) -> int:
    return next(i for i in [rig.engine.check("default", "arrival") for _ in range(3)] if i)


def test_touch_focus_is_off_unless_listed() -> None:
    from osprey.assist.config import Quality
    assert "touch_focus" not in Quality().levers


def test_a_trial_leaves_the_preset_and_its_focus_alone(tmp_path: Path) -> None:
    rig = blur_rig(tmp_path, "suggest", delta=+10)
    try:
        row = rig.store.decision(blur_decision(rig))
        assert row is not None and row["status"] == "pending" and row["plan"]["steps"][0]["lever"] == "touch_focus"
        assert rig.cam.presets[GATE].position.focus == 50
        assert rig.cam.motion.position.focus == 50        # the trial went back to the preset
        assert {"touchFocusX": 5000, "touchFocusY": 5000} in rig.world.isp_log
    finally:
        rig.close()


def test_an_approved_touch_focus_that_raises_the_focus_is_saved(tmp_path: Path) -> None:
    rig = blur_rig(tmp_path, "suggest", delta=+10)
    try:
        found = blur_decision(rig)
        rig.world.defocus = True
        rig.engine.approve(found, "console")
        assert rig.cam.presets[GATE].position.focus == 60
        assert (rig.store.decision(found) or {})["status"] == "applied"
    finally:
        rig.close()


def test_a_touch_focus_that_would_lower_the_focus_is_never_saved(tmp_path: Path) -> None:
    rig = blur_rig(tmp_path, "suggest", delta=-10)
    try:
        found = blur_decision(rig)
        rig.world.defocus = True
        with pytest.raises(Refused, match="left alone"):
            rig.engine.approve(found, "console")
        assert rig.cam.presets[GATE].position.focus == 50
        assert rig.cam.motion.position.focus == 50
        assert (rig.store.decision(found) or {})["status"] == "failed"
    finally:
        rig.close()


def test_a_reaim_whose_focus_would_be_lower_is_not_saved(tmp_path: Path) -> None:
    from test_assist_loop import aim_rig, aim_suggestion
    rig = aim_rig(tmp_path)
    try:
        found = aim_suggestion(rig)
        assert found is not None
        before = rig.cam.presets[GATE].position
        rig.world.focus_drift = -5   # the autofocus settles lower at the new aim
        with pytest.raises(Refused, match="left alone"):
            rig.engine.approve(found, "console")
        assert rig.cam.presets[GATE].position == before
    finally:
        rig.close()


def people_rig(tmp: Path, mode: str = "suggest") -> Rig:
    rig = Rig(tmp, mode="suggest", world={"night": False, "glare": None}, capabilities={"presets": {"mode": mode}, "patrol": {"mode": "observe"}},
              frigate={"camera_map": {"default": "ptz"}, "detect_size": {"ptz": [1000, 500]}})
    goto(rig, "Gate")
    rig.warm()
    return rig


def see_people(rig: Rig, n: int = 40, cx: float = 0.85, cy: float = 0.5, days: float = 5) -> None:
    from osprey.assist.frigate_events import FrigateEvent
    track = rig.engine.patrol.tracks.setdefault("default", _Track())
    for i in range(n):
        rig.clock.now += days * 86400 / n
        track.at, track.at_ts = ("Gate", "DAY"), rig.clock()
        box = (cx * 1000 - 20, cy * 500 - 40, cx * 1000 + 20, cy * 500 + 40)
        rig.engine.on_person(FrigateEvent(f"p{i}", "ptz", "new", "person", 0.9, box, False, rig.clock(), None, rig.clock()))


def test_people_seen_off_centre_for_days_propose_a_small_reaim_that_waits_for_approval(tmp_path: Path) -> None:
    rig = people_rig(tmp_path)
    try:
        see_people(rig)
        found = rig.engine.check("default", "arrival")
        row = rig.store.decision(found) if found else None
        assert row is not None and row["status"] == "pending" and row["problem"] == "aim" and row["capability"] == "presets"
        step = row["plan"]["steps"][0]
        assert step["lever"] == "preset_aim" and 0 < step["pan"] <= 0.03 and abs(step["tilt"]) < 0.001
        assert "people" in row["plan"]["change"]
        assert rig.cam.presets[GATE].position.pan == 24000          # nothing is written before approval
        assert rig.engine.check("default", "arrival") is None       # one a week
    finally:
        rig.close()


def test_a_centred_crowd_or_too_few_sightings_propose_nothing(tmp_path: Path) -> None:
    rig = people_rig(tmp_path)
    try:
        see_people(rig, cx=0.52)
        assert rig.engine.check("default", "arrival") is None
    finally:
        rig.close()
    (tmp_path / "b").mkdir()
    rig = people_rig(tmp_path / "b")
    try:
        see_people(rig, n=10)
        assert rig.engine.check("default", "arrival") is None
    finally:
        rig.close()


def test_the_activity_reaim_never_saves_a_lower_focus(tmp_path: Path) -> None:
    rig = people_rig(tmp_path)
    try:
        see_people(rig)
        found = rig.engine.check("default", "arrival")
        assert found is not None
        rig.world.focus_drift = -5
        with pytest.raises(Refused, match="left alone"):
            rig.engine.approve(found, "console")
        assert rig.cam.presets[GATE].position.focus == 50
    finally:
        rig.close()


def test_with_self_tuning_presets_off_people_are_not_even_remembered(tmp_path: Path) -> None:
    rig = people_rig(tmp_path, mode="off")
    try:
        see_people(rig, n=5)
        assert rig.store.people_xy("default", "Gate", 0) == []
    finally:
        rig.close()
