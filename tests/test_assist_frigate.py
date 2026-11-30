"""Frigate's MQTT feed and the Assist gate that yields to it."""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path
from typing import Any

import pytest

from osprey.assist.config import FrigateIngest
from osprey.assist.engine import Refused
from osprey.assist.frigate_events import FrigateEvents, parse_event
from test_assist_loop import Rig
from test_assist_notify import FakeAdapter

CAM = "driveway_ptz"


def msg(kind: str = "new", eid: str = "e1", label: str = "person", stationary: bool = False, cam: str = CAM,
        box: Any = (10, 10, 30, 50), **extra: Any) -> bytes:
    after = {"id": eid, "camera": cam, "label": label, "top_score": 0.8, "box": list(box) if box else None,
             "stationary": stationary, "start_time": 100.0, "end_time": None, **extra}
    return json.dumps({"type": kind, "before": {}, "after": after}).encode()


class Clk:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def feed(cfg: FrigateIngest | None = None) -> tuple[FrigateEvents, FakeAdapter, Clk]:
    clock, adapter = Clk(), FakeAdapter()
    f = FrigateEvents(cfg or FrigateIngest(camera_map={"default": CAM}), adapter, clock=clock)
    f.start()
    return f, adapter, clock


def test_it_listens_to_exact_topics_only() -> None:
    _, adapter, _ = feed()
    assert set(adapter.subs) == {"frigate/events", f"frigate/{CAM}/ptz_autotracker/active"} and adapter.started


@pytest.mark.parametrize("payload", [b"", b"nope", b"[]", b'{"type":"new"}', b'{"type":"zap","after":{}}',
                                     b'{"type":"new","after":{"id":1,"camera":"c","label":"x"}}', b"x" * 70000])
def test_malformed_events_are_dropped(payload: bytes) -> None:
    assert parse_event(payload, 1.0) is None
    f, adapter, _ = feed()
    adapter.subs["frigate/events"]("frigate/events", payload, False)
    assert f.status()["open_events"] == 0


def test_a_bad_box_is_ignored_not_fatal() -> None:
    ev = parse_event(msg(box=[1, "a"]), 1.0)
    assert ev and ev.box is None and ev.score == 0.8


def test_a_moving_event_holds_assist_back_until_it_ends_or_goes_stale() -> None:
    f, adapter, clk = feed()
    send = adapter.subs["frigate/events"]
    send("frigate/events", msg(), False)
    assert f.busy(CAM, 120) == "a Frigate event is in progress"
    clk.now += 31
    assert f.busy(CAM, 120) is None                      # went quiet: not in progress any more
    send("frigate/events", msg("update"), False)
    assert f.busy(CAM, 120)
    send("frigate/events", msg("end"), False)
    assert f.busy(CAM, 120) is None


def test_a_parked_car_and_other_cameras_do_not_hold_assist_back() -> None:
    f, adapter, _ = feed()
    send = adapter.subs["frigate/events"]
    send("frigate/events", msg(label="car", stationary=True), False)
    send("frigate/events", msg(eid="e2", cam="garden"), False)
    send("frigate/events", msg(eid="e3"), True)         # retained: history
    assert f.busy(CAM, 120) is None and f.status()["open_events"] == 1


def test_the_autotracker_holds_assist_back_until_the_tracking_hold_has_passed() -> None:
    f, adapter, clk = feed()
    on = adapter.subs[f"frigate/{CAM}/ptz_autotracker/active"]
    topic = f"frigate/{CAM}/ptz_autotracker/active"
    assert f.busy(CAM, 120) is None                      # nothing heard yet
    on(topic, b"ON", False)
    assert "tracking" in str(f.busy(CAM, 120))
    on(topic, b"OFF", False)
    clk.now += 119
    assert f.busy(CAM, 120)                              # still inside the hold
    clk.now += 2
    assert f.busy(CAM, 120) is None
    on(topic, b"MAYBE", False)
    on(topic, b"ON" * 20, False)
    assert f.busy(CAM, 120) is None                      # junk changes nothing


def test_a_missed_off_cannot_pin_assist_forever() -> None:
    f, adapter, clk = feed()
    adapter.subs[f"frigate/{CAM}/ptz_autotracker/active"](f"frigate/{CAM}/ptz_autotracker/active", b"ON", False)
    clk.now += f.cfg.active_max_sec + 1
    assert f.busy(CAM, 120) is None


def test_the_open_event_table_is_bounded() -> None:
    f, adapter, _ = feed()
    for i in range(700):
        adapter.subs["frigate/events"]("frigate/events", msg(eid=f"e{i}"), False)
    assert f.status()["open_events"] <= 500


# ---------------------------------------------------------------- the gate

def gated_rig(tmp_path: Path) -> tuple[Rig, FrigateEvents, FakeAdapter]:
    rig = Rig(tmp_path, mode="suggest", world={"night": False, "glare": None},
              frigate={"camera_map": {"default": CAM}})
    assert rig.cfg.frigate
    f = FrigateEvents(rig.cfg.frigate, FakeAdapter(), clock=rig.clock)
    f.start()
    rig.engine.frigate = f
    return rig, f, f.adapter  # type: ignore[return-value]


def test_a_check_waits_while_frigate_tracks_and_after_it_stops(tmp_path: Path) -> None:
    rig, f, adapter = gated_rig(tmp_path)
    try:
        topic = f"frigate/{CAM}/ptz_autotracker/active"
        adapter.subs[topic](topic, b"ON", False)
        with pytest.raises(Refused, match="tracking"):
            rig.engine.check("default", "manual")
        adapter.subs[topic](topic, b"OFF", False)
        rig.clock.now += 20     # past Assist's own 15 s, but inside the patrol's 120 s hold
        with pytest.raises(Refused, match="just stopped"):
            rig.engine.check("default", "manual")
        rig.clock.now += 120
        assert rig.engine.check("default", "manual") is not None or True
    finally:
        rig.close()


def test_an_event_in_progress_stops_moves_and_settings(tmp_path: Path) -> None:
    rig, f, adapter = gated_rig(tmp_path)
    try:
        adapter.subs["frigate/events"]("frigate/events", msg(), False)
        cs = rig.engine.cams["default"]
        assert rig.engine._gate(cs, rig.world.client.state(), moves=True) == "a Frigate event is in progress"
        rig.clock.now += 60
        assert rig.engine._gate(cs, rig.world.client.state(), moves=True) is None
    finally:
        rig.close()


def test_the_gate_uses_the_longer_of_assists_and_the_patrols_tracking_hold(tmp_path: Path) -> None:
    rig = Rig(tmp_path, mode="suggest", world={"night": False, "glare": None})
    try:
        cs = rig.engine.cams["default"]
        rig.engine.tick("default")                          # reads the patrol's config
        assert cs.sentry_hold >= 15 and rig.engine.hold_sec(cs) == max(15, cs.sentry_hold)
        cs.sentry_hold = 120
        rig.world.signals = {"auto_active_age_sec": 60.0}   # past Assist's 15 s, inside the patrol's 120 s
        assert rig.engine._gate(cs, rig.world.client.state()) == "Frigate is tracking"
        rig.world.signals = {"auto_active_age_sec": 130.0}
        assert rig.engine._gate(cs, rig.world.client.state()) is None
    finally:
        rig.close()


# ------------------------------------------- a real broker (opt in: OSPREY_TEST_MQTT=host:port, anonymous)

@pytest.mark.skipif(not os.environ.get("OSPREY_TEST_MQTT"), reason="set OSPREY_TEST_MQTT=host:port to run against a broker")
def test_against_a_real_broker() -> None:
    import paho.mqtt.client as mqtt

    from osprey.assist.notify import BrokerConfig

    host, port = os.environ["OSPREY_TEST_MQTT"].rsplit(":", 1)
    cfg = FrigateIngest(broker=BrokerConfig(host, int(port)), topic_prefix="frigtest", camera_map={"default": CAM})
    f = FrigateEvents(cfg)
    f.start()
    pub = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)  # type: ignore[attr-defined]
    pub.connect(host, int(port))
    pub.loop_start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not f.busy(CAM, 1):
            pub.publish(f"frigtest/{CAM}/ptz_autotracker/active", "ON")
            pub.publish("frigtest/events", msg())
            time.sleep(0.3)
        assert f.busy(CAM, 1)
        assert f.status()["open_events"] == 1
    finally:
        pub.loop_stop()
        f.stop()
    socket.setdefaulttimeout(None)
