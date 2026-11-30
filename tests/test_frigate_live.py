"""Opt-in: Osprey's Frigate write paths against a REAL, disposable Frigate 0.18 (never a live one).

    OSPREY_TEST_FRIGATE=http://127.0.0.1:5000 python -m pytest tests/test_frigate_live.py

The Frigate needs tests/frigate_ci/config.yml (camera ``cam`` tracking person and car, user zone ``porch_locked``). The CI job
``frigate-live`` starts one. Skipped unless OSPREY_TEST_FRIGATE is set.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from osprey.assist.zoneset import switch, zone_id
from osprey.third_party.raptor_vision.frigate import Change, FrigateClient, Writer, WriteRefused

URL = os.environ.get("OSPREY_TEST_FRIGATE")
CAM = "cam"
pytestmark = pytest.mark.skipif(not URL, reason="set OSPREY_TEST_FRIGATE to a disposable Frigate 0.18 (tests/frigate_ci/config.yml)")
SQUARE = ((0.1, 0.1), (0.5, 0.1), (0.5, 0.5), (0.1, 0.5))


def test_zone_plan_apply_modify_rollback(tmp_path: Path) -> None:
    assert URL
    c = FrigateClient(URL)
    w = Writer(c, allow_write=True, settle=20)
    before = c.config()["cameras"][CAM]["zones"]
    res = w.apply(w.plan([Change("zone", CAM, "rv_live", SQUARE, objects=("person",))]), backup_dir=tmp_path)
    assert "rv_live" in c.config()["cameras"][CAM]["zones"] and Path(res.backup_path).read_text()
    with pytest.raises(WriteRefused, match="locked"):
        w.plan([Change("zone", CAM, "porch_locked", SQUARE, allow_foreign=True)])
    res2 = w.apply(w.plan([Change("zone", CAM, "rv_live", SQUARE, objects=("car",))]), backup_dir=tmp_path)
    assert c.config()["cameras"][CAM]["zones"]["rv_live"]["objects"] == ["car"]
    assert w.rollback(res2.handle) and w.rollback(res.handle)
    assert c.config()["cameras"][CAM]["zones"] == before


def test_masks_need_approval_and_roll_back(tmp_path: Path) -> None:
    assert URL
    c = FrigateClient(URL)
    w = Writer(c, allow_write=True, settle=20)
    cam = c.config()["cameras"][CAM]
    before = (dict(cam["motion"].get("mask") or {}), dict(cam["objects"].get("mask") or {}))
    plan = w.plan([Change("motion_mask", CAM, "rv_stamp", SQUARE), Change("object_mask", CAM, "rv_sky", SQUARE, privacy=True)])
    with pytest.raises(WriteRefused, match="approval"):
        w.apply(plan, backup_dir=tmp_path)
    res = w.apply(plan, approved_by="test", backup_dir=tmp_path)
    cam = c.config()["cameras"][CAM]
    assert "rv_stamp" in cam["motion"]["mask"] and "rv_sky" in cam["objects"]["mask"]
    assert w.rollback(res.handle)
    cam = c.config()["cameras"][CAM]
    assert (dict(cam["motion"].get("mask") or {}), dict(cam["objects"].get("mask") or {})) == before


def test_preset_zone_sets_switch_at_runtime(tmp_path: Path) -> None:
    assert URL
    c = FrigateClient(URL)
    w = Writer(c, allow_write=True, settle=20)
    a, b = zone_id("Front Door", "door"), zone_id("Driveway", "drive")
    sets = {"Front Door": [a], "Driveway": [b]}
    before = c.config()["cameras"][CAM]["zones"]
    res = w.apply(w.plan([Change("zone", CAM, a, SQUARE, objects=("person",)), Change("zone", CAM, b, SQUARE, objects=("car",))]),
                  backup_dir=tmp_path)
    try:
        def on() -> dict[str, bool]:
            return {z: v.get("enabled", True) for z, v in c.config()["cameras"][CAM]["zones"].items() if z in (a, b)}

        switch(w, CAM, sets, "Front Door")
        assert on() == {a: True, b: False}
        switch(w, CAM, sets, "Driveway")
        assert on() == {a: False, b: True}
        assert switch(w, CAM, sets, "Driveway") == {}  # already right: nothing sent
        switch(w, CAM, sets, None)  # a preset with no set: every set off
        assert on() == {a: False, b: False}
    finally:
        assert w.rollback(res.handle)
    assert c.config()["cameras"][CAM]["zones"] == before
