"""Subject follow-up: zoom in on a small still subject, take a frame, go back; and every reason not to."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from osprey.assist.config import FrigateIngest
from osprey.assist.followup import centre_offset, zoom_step
from osprey.assist.frigate_events import FrigateEvent, FrigateEvents
from osprey.assist.signals import Signal
from test_assist_loop import Rig, goto
from test_assist_notify import FakeAdapter

SIZE = (1280, 720)


def followup_rig(tmp_path: Path, mode: str = "act", **follow: Any) -> Rig:
    rig = Rig(tmp_path, mode="off", world={"night": False, "glare": None},
              capabilities={"followup": {"mode": mode, "labels": ["person", "car", "package"], **follow}, "patrol": {"mode": "off"}, "quality": {"mode": "off"}},
              frigate={"camera_map": {"default": "ptz"}, "detect_size": {"ptz": list(SIZE)}})
    goto(rig, "Gate")
    return rig


def ev(rig: Rig, eid: str = "e1", box: tuple[float, float, float, float] = (900, 100, 940, 160), label: str = "car",
       stationary: bool = True, kind: str = "new", score: float = 0.9) -> FrigateEvent:
    return FrigateEvent(eid, "ptz", kind, label, score, box, stationary, 1.0, None, rig.clock())


def run(rig: Rig, *events: FrigateEvent, wait: float = 5) -> list[dict[str, Any]]:
    for e in events:
        rig.engine.followup.on_event(e)
    rig.clock.now += wait
    rig.engine.tick("default")
    return list(rig.engine.store.get("followup_log:default", []))


def test_the_geometry() -> None:
    assert centre_offset(0.5, 0.5) == (0.0, 0.0)
    assert centre_offset(1.0, 0.0) == (1.0, 1.0)          # right and up
    assert zoom_step(0.25, 0.25, 0.3, 0.6) == 0.0          # already big enough
    small, tiny = zoom_step(0.02, 0.25, 0.3, 0.6), zoom_step(0.001, 0.25, 0.3, 0.6)
    assert 0 < small < tiny <= 0.3
    assert zoom_step(0.0001, 0.25, 0.9, 0.5) == 0.5       # capped


def test_it_zooms_in_takes_a_frame_and_goes_back(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path)
    try:
        home = rig.world.camera.motion.position
        log = run(rig, ev(rig))
        assert log and log[-1]["outcome"] == "done" and log[-1]["preset"] == "Gate" and log[-1]["zoom"] > 0
        assert log[-1]["frame"].count("f_") == 1                 # kept as a follow-up frame, with its short retention
        assert rig.world.moves, "the camera was sent to the subject"
        assert rig.world.camera.motion.position == home           # and came back to the preset
        assert rig.engine.store.spent("default", "followup", 3600) == 1 and rig.engine.store.spent("default", "move", 3600) == 2
        assert run(rig, ev(rig))[-1]["event"] == "e1" and len(rig.engine.store.get("followup_log:default")) == 1   # once per event
    finally:
        rig.close()


def test_observe_only_logs(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path, "observe")
    try:
        log = run(rig, ev(rig))
        assert log[-1]["outcome"] == "would follow up" and not rig.world.moves
    finally:
        rig.close()


def test_big_fast_unsure_or_young_subjects_are_left_alone(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path)
    try:
        assert run(rig, ev(rig, "big", box=(400, 100, 900, 600))) == []
        assert run(rig, ev(rig, "unsure", score=0.3)) == []
        assert run(rig, ev(rig, "bird", label="bird")) == []
        young = ev(rig, "young")
        assert run(rig, young, wait=1) == []                                   # Frigate has not had its few seconds yet
        rig.engine.followup.cands.clear()
        fast = ev(rig, "fast", stationary=False)
        rig.engine.followup.on_event(fast)
        rig.engine.followup.on_event(FrigateEvent("fast", "ptz", "update", "car", 0.9, (1100, 100, 1140, 160), False, 1.0, None,
                                                  rig.clock() + 1))
        rig.clock.now += 5
        rig.engine.tick("default")
        assert not rig.world.moves
    finally:
        rig.close()


def slow_subject(rig: Rig, walker: bool) -> list[dict[str, Any]]:
    feed = FrigateEvents(rig.cfg.frigate or FrigateIngest(), FakeAdapter(), clock=rig.clock)
    feed.start()
    rig.engine.frigate = feed
    first = ev(rig, "slow", stationary=False)
    rig.engine.followup.on_event(first)
    second = FrigateEvent("slow", "ptz", "update", "car", 0.9, (900, 101, 940, 161), False, 1.0, None, rig.clock() + 2)
    rig.engine.followup.on_event(second)
    assert rig.engine.followup.cands["slow"].speed < rig.cfg.followup.slow_frac_per_sec
    rig.clock.now += 5
    now = rig.clock()
    feed._open["slow"] = FrigateEvent("slow", "ptz", "update", "car", 0.9, None, False, 1.0, None, now)
    if walker:
        feed._open["walker"] = FrigateEvent("walker", "ptz", "update", "person", 0.9, None, False, 1.0, None, now)
    rig.engine.followup.cands["slow"].event = FrigateEvent("slow", "ptz", "update", "car", 0.9, second.box, False, 1.0, None, now)
    rig.engine.tick("default")
    return list(rig.engine.store.get("followup_log:default", []))


def test_a_slow_subject_is_followed_though_its_own_event_is_open(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path)
    try:
        assert slow_subject(rig, walker=False)[-1]["outcome"] == "done"
    finally:
        rig.close()


def test_another_moving_event_keeps_it_still(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path)
    try:
        assert slow_subject(rig, walker=True)[-1]["outcome"] == "skipped: a Frigate event is in progress"
        assert not rig.world.moves
    finally:
        rig.close()


def test_it_waits_for_frigate_autotracker_and_its_hold(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path)
    try:
        feed = FrigateEvents(rig.cfg.frigate or FrigateIngest(), FakeAdapter(), clock=rig.clock)
        feed.start()
        rig.engine.frigate = feed
        topic = "frigate/ptz/ptz_autotracker/active"
        feed.adapter.subs[topic](topic, b"ON", False)  # type: ignore[union-attr]
        log = run(rig, ev(rig, "p", label="person"))
        assert log[-1]["outcome"].startswith("skipped: Frigate's autotracker") and not rig.world.moves
    finally:
        rig.close()


def test_it_gives_up_without_returning_when_frigate_takes_the_camera(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path)
    try:
        home = rig.world.camera.motion.position
        clock = rig.clock

        def sleep(seconds: float) -> None:
            clock.sleep(seconds)
            rig.world.signals = {"auto_active_age_sec": 1.0}      # Frigate starts tracking during the settle

        rig.engine.sleep = sleep
        log = run(rig, ev(rig))
        assert log[-1]["outcome"].startswith("abandoned") and "tracking" in log[-1]["outcome"]
        assert rig.world.camera.motion.position != home           # left for Frigate's return_preset
        assert "frame" not in log[-1]
    finally:
        rig.close()


def test_the_budget_limits_follow_ups(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path, per_hour=1)
    try:
        assert run(rig, ev(rig, "a"))[-1]["outcome"] == "done"
        rig.clock.now += 60
        log = run(rig, ev(rig, "b"))
        assert log[-1]["event"] == "b" and log[-1]["outcome"] == "skipped: budget"
    finally:
        rig.close()


def test_a_graded_frame_teaches_the_zoom_and_the_size_limit(tmp_path: Path) -> None:
    rig = followup_rig(tmp_path)
    try:
        grade = {"p": 0.2}
        rig.engine.signals = SimpleNamespace(usable=lambda frame: Signal(grade["p"] >= 0.5, grade["p"], "m", 0.5, 0.5))  # type: ignore[assignment]
        run(rig, ev(rig, "a"))
        rig.engine.followup.drain()
        store = rig.engine.store
        assert store.get("fu_zoom:default:Gate:car") > rig.cfg.followup.zoom and store.get("fu_frac:car") < 1.0
        grade["p"] = 0.9
        rig.clock.now += 7200
        run(rig, ev(rig, "b"))
        rig.engine.followup.drain()
        assert store.get("fu_frac:car") > 0.9 * 1.0 - 1e-9
        assert rig.engine.store.get("followup_log:default")[-1]["usable"] == 0.9
    finally:
        rig.engine.followup.close()
        rig.close()


def test_grading_runs_async_without_holding_camera_lock_and_decodes_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from PIL import Image

    rig = followup_rig(tmp_path)
    try:
        entered = threading.Event()
        release = threading.Event()
        open_calls = [0]
        real_open = Image.open

        def counting_open(*args: Any, **kwargs: Any) -> Any:
            open_calls[0] += 1
            return real_open(*args, **kwargs)

        def slow_usable(_frame: bytes) -> Signal:
            entered.set()
            assert release.wait(5.0)
            return Signal(True, 0.85, "m", 0.5, 0.8)

        monkeypatch.setattr(Image, "open", counting_open)
        rig.engine.signals = SimpleNamespace(usable=slow_usable)  # type: ignore[assignment]
        log = run(rig, ev(rig, "async1"))
        # tick() returned immediately with the frame saved, before slow_usable finished.
        assert log and log[-1]["outcome"] == "done" and "frame" in log[-1] and "usable" not in log[-1]
        assert entered.wait(2.0)
        # Camera lock is NOT held while grading runs in the background.
        cs = rig.engine.cams["default"]
        assert cs.lock.acquire(blocking=False)
        cs.lock.release()
        assert open_calls[0] == 1
        release.set()
        rig.engine.followup.drain()
        assert rig.engine.store.get("followup_log:default")[-1]["usable"] == 0.85
        # After close(), subsequent submissions are ignored cleanly.
        rig.engine.followup.close()
        rig.engine.followup._submit_grade("default", "ignored", "car", "Gate", b"jpg")
    finally:
        rig.engine.followup.close()
        rig.close()


# ------------------- end to end: a real broker, the replay harness, the simulated camera (opt in: OSPREY_TEST_MQTT=host:port)

import os  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402


@pytest.mark.skipif(not os.environ.get("OSPREY_TEST_MQTT"), reason="set OSPREY_TEST_MQTT=host:port to run against a broker")
def test_end_to_end_through_a_broker(tmp_path: Path) -> None:
    import json

    import paho.mqtt.client as mqtt

    from osprey.assist.notify import BrokerConfig
    from harness.frigate_mqtt import replay

    host, port = os.environ["OSPREY_TEST_MQTT"].rsplit(":", 1)
    rig = followup_rig(tmp_path, min_event_age_sec=0.5)
    try:
        assert rig.cfg.frigate
        cfg = FrigateIngest(BrokerConfig(host, int(port)), "frige2e", rig.cfg.frigate.camera_map, rig.cfg.frigate.detect_size)
        feed = FrigateEvents(cfg, clock=rig.clock)   # the rig's simulated clock, so event times and Assist's agree
        rig.engine.frigate = feed
        feed.listen(rig.engine.followup.on_event)
        feed.start()
        pub = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)  # type: ignore[attr-defined]
        pub.connect(host, int(port))
        pub.loop_start()

        def event(kind: str) -> dict[str, Any]:
            return {"type": kind, "after": {"id": "e2e", "camera": "ptz", "label": "car", "top_score": 0.9,
                                            "box": [900, 100, 940, 160], "stationary": True, "start_time": 1.0}}

        script = [json.dumps({"at": 0, "topic": "ptz/ptz_autotracker/active", "payload": "ON"}),
                  json.dumps({"at": 0.1, "topic": "events", "payload": event("new")})]
        replay(pub, script, "frige2e")
        for _ in range(50):
            if feed.busy("ptz", 120):
                break
            time.sleep(0.1)
        rig.clock.now += 1
        for _ in range(30):                      # let the "new" event arrive; the camera must stay still while Frigate tracks
            if feed.status()["open_events"]:
                break
            time.sleep(0.1)
        rig.engine.tick("default")
        assert not rig.world.moves
        replay(pub, [json.dumps({"at": 0, "topic": "ptz/ptz_autotracker/active", "payload": "OFF"})], "frige2e")
        time.sleep(0.5)
        rig.clock.now += 130                      # past the tracking hold; keep the event alive
        replay(pub, [json.dumps({"at": 0, "topic": "events", "payload": event("update")})], "frige2e")
        time.sleep(0.5)
        assert "e2e" in rig.engine.followup.cands
        rig.engine.followup.cands["e2e"].first = rig.clock() - 10
        rig.engine.tick("default")
        log = rig.engine.store.get("followup_log:default", [])
        assert log and log[-1]["outcome"] == "done" and rig.world.moves
        pub.loop_stop()
    finally:
        feed.stop()
        rig.close()


def test_followup_labels_default_to_person_only() -> None:
    from osprey.assist.config import FollowupConfig
    assert FollowupConfig().labels == ("person",)
