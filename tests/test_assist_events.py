"""Assist's outward events (preset arrival and change) and the Frigate block of the config."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from osprey.assist import config as acfg
from test_assist_loop import Rig, goto
from osprey.assist.server import AssistServer

OFFSET = {"enabled": True, "storage": {"dir": "x"}}


def test_a_preset_arrival_is_announced_once_with_a_sequence_number(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="observe", world={"night": False, "glare": None})
    try:
        seen: list[dict[str, Any]] = []
        rig.engine.on_arrival(seen.append)
        goto(rig, "Gate")
        rig.engine.tick("default")
        rig.clock.now += 5
        rig.engine.tick("default")
        assert len(seen) == 1 and seen[0]["preset"] in ("Gate", "(free)")
        first = seen[0]
        assert first["seq"] == 1 and first["camera"] == "default" and first["scene"] == "DAY"
        rig.engine.emit_preset_changed("default", "Gate", "operator")
        assert rig.engine.last_events["default"]["changed"]["seq"] == 2
        assert rig.engine.last_events["default"]["arrival"]["seq"] == 1
    finally:
        rig.close()


def test_a_failing_subscriber_does_not_stop_the_engine(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="observe")
    try:
        def boom(event: dict[str, Any]) -> None:
            raise RuntimeError("subscriber bug")

        rig.engine.on_preset_changed(boom)
        got: list[dict[str, Any]] = []
        rig.engine.on_preset_changed(got.append)
        rig.engine.emit_preset_changed("default", "Gate", "assist")
        assert got and got[0]["reason"] == "assist"
    finally:
        rig.close()


def test_events_reach_mqtt_and_the_arrival_route(tmp_path: Path) -> None:
    from osprey.assist.notify import Callbacks, Notifier, NotifyConfig
    from test_assist_notify import FakeAdapter

    rig = Rig(tmp_path, mode="observe")
    try:
        adapter = FakeAdapter()
        cb = Callbacks(lambda *a: None, lambda v: None, lambda c, m: None, lambda: None, lambda: None)
        notifier = Notifier(NotifyConfig(device="cam1"), adapter, cb, lambda n: None)
        notifier.start()
        rig.engine.notifier = notifier
        rig.engine.emit_preset_changed("default", "Gate", "operator")
        topics = [t for t, _, retain in adapter.pubs if not retain]
        assert "osprey/cam1/assist/default/preset_changed" in topics
        token = tmp_path / "tok"
        token.write_text("t" * 40)
        server = AssistServer(("127.0.0.1", 0), rig.engine, str(token))
        server.start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/arrival",
                                         headers={"Authorization": "Bearer " + "t" * 40})
            body = json.load(urllib.request.urlopen(req))  # noqa: S310
        finally:
            server.shutdown()
            server.server_close()
        assert body["cameras"]["default"]["changed"]["preset"] == "Gate"
    finally:
        rig.close()


def test_the_frigate_block_needs_a_camera_map_and_keeps_its_own_login() -> None:
    cfg = acfg.parse({**OFFSET, "notify": {"broker": {"host": "10.0.0.5", "username": "assist"}},
                      "frigate": {"camera_map": {"default": "ptz"}, "mqtt": {"username": "osprey_events",
                                                                              "password_file": "/run/pw"}}})
    f = cfg.frigate
    assert f and f.broker.host == "10.0.0.5" and f.broker.username == "osprey_events" and f.topic_prefix == "frigate"
    assert acfg.parse(OFFSET).frigate is None
    for bad in ({}, {"camera_map": {"other": "x"}}, {"camera_map": {"default": "a/b"}},
                {"camera_map": {"default": "p"}, "mqtt": {"topic_prefix": "fr/#"}},
                {"camera_map": {"default": "p"}, "detect_size": {"p": [0, 5]}}, {"camera_map": {"default": "p"}, "x": 1}):
        with pytest.raises(ValueError):
            acfg.parse({**OFFSET, "frigate": bad})


def test_reaim_and_operator_preset_edits_emit_changed_and_repropose_zones(tmp_path: Path) -> None:
    from test_assist_loop import aim_rig, aim_suggestion
    from test_survey import SRig

    # 1. Successful re-aim emits preset_changed ("assist"); failed re-aim does not.
    (tmp_path / "aim").mkdir()
    rig = aim_rig(tmp_path / "aim")
    try:
        seen: list[dict[str, Any]] = []
        rig.engine.on_preset_changed(seen.append)
        found = aim_suggestion(rig)
        assert found is not None
        rig.engine.approve(found, "console")
        assert len(seen) == 1 and seen[0]["preset"] == "Gate" and seen[0]["reason"] == "assist"
        seq_after_aim = rig.engine.last_events["default"]["changed"]["seq"]
        assert seq_after_aim == 1
        # Next tick after Assist edited the preset must not double-emit as an operator edit.
        rig.engine.tick("default")
        rig.engine.tick("default")
        assert len(seen) == 1
    finally:
        rig.close()

    (tmp_path / "soft").mkdir()
    rig_soft = aim_rig(tmp_path / "soft")
    try:
        seen_soft: list[dict[str, Any]] = []
        rig_soft.engine.on_preset_changed(seen_soft.append)
        found = aim_suggestion(rig_soft)
        assert found is not None
        before = rig_soft.cam.presets[2].position
        rig_soft.world.soften = lambda: rig_soft.cam.presets[2].position != before
        from osprey.assist.engine import Refused
        with pytest.raises(Refused):
            rig_soft.engine.approve(found, "console")
        assert seen_soft == []
    finally:
        rig_soft.close()

    # 2. Operator preset edits detected in tick() increment /arrival changed seq and trigger repropose_preset.
    (tmp_path / "op").mkdir()
    srig = SRig(tmp_path / "op", presets=True,
                survey={"frigate": {"url": "http://127.0.0.1:1", "camera": "ptz", "writer": "kestrel"}})
    try:
        srig.run()
        fprop = next(p for p in srig.svc.db.proposals(camera="default") if p["type"] == "frigate")
        first = next(iter(fprop["suggestion"]["presets"]))
        token = next(p["token"] for p in srig.world.client.presets() if p["name"] == first)
        srig.engine.tick("default")  # baseline snapshot of presets
        assert "changed" not in srig.engine.last_events.get("default", {})

        srig.world.client.move_absolute(pan=-0.25, tilt=0.1, zoom=0.2)
        srig.world.client.update_preset(token)
        srig.engine.tick("default")

        ev = srig.engine.last_events["default"]["changed"]
        assert ev["preset"] == first and ev["reason"] == "operator" and ev["seq"] == 1
        srig.engine.tick("default")  # unchanged on next tick -> no duplicate event
        assert srig.engine.last_events["default"]["changed"]["seq"] == 1

        token_file = tmp_path / "tok"
        token_file.write_text("t" * 40)
        server = AssistServer(("127.0.0.1", 0), srig.engine, str(token_file))
        server.start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/arrival",
                                         headers={"Authorization": "Bearer " + "t" * 40})
            arrival = json.load(urllib.request.urlopen(req))  # noqa: S310
        finally:
            server.shutdown()
            server.server_close()
        assert arrival["cameras"]["default"]["changed"]["seq"] == 1

        newest_fprop = [p for p in srig.svc.db.proposals(camera="default") if p["type"] == "frigate"][-1]
        assert newest_fprop["id"] != fprop["id"] and newest_fprop["why"] == f"preset {first} changed"
    finally:
        srig.close()
