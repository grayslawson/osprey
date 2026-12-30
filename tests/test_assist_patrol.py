"""Smart patrol: the bandit maths, and the loop against a simulated camera and patrol."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest

from osprey.assist.engine import Refused
from osprey.assist.frigate_events import FrigateEvent
from osprey.assist.patrol import allocate, posterior, thompson
from test_assist_loop import Rig

HOUR = 3600.0


def test_allocation_keeps_the_total_the_floor_and_the_limit() -> None:
    base = {"a": 60.0, "b": 60.0, "c": 60.0}
    out = allocate(base, {"a": 0.8, "b": 0.1, "c": 0.1}, min_dwell=10, max_change=0.5)
    assert abs(sum(out.values()) - 180) < 0.5
    assert out["a"] <= 90.01 and out["b"] >= 30 - 0.01 and out["c"] >= 30 - 0.01
    assert out["a"] > out["b"]
    loose = allocate(base, {"a": 0.98, "b": 0.01, "c": 0.01}, min_dwell=10, max_change=0.9)
    assert min(loose.values()) >= 10 and abs(sum(loose.values()) - 180) < 0.5
    assert allocate(base, {"a": 1 / 3, "b": 1 / 3, "c": 1 / 3}, 10, 0.5) == {"a": 60.0, "b": 60.0, "c": 60.0}


def test_a_busy_point_earns_a_higher_rate_and_old_evidence_fades() -> None:
    now = 100 * 86400.0
    visits = [("gate", now - 3600, now - 1800), ("yard", now - 3600, now - 1800)]
    new = posterior(["gate", "yard"], [(now - 2000, "gate", 1.0)] * 10, visits, now, 14)
    assert new["gate"][0] / new["gate"][1] > 3 * new["yard"][0] / new["yard"][1]
    old = posterior(["gate", "yard"], [(now - 90 * 86400, "gate", 1.0)] * 10, visits, now, 14)
    assert old["gate"][0] / old["gate"][1] < 0.1 * new["gate"][0] / new["gate"][1]
    empty = posterior(["gate", "yard"], [], [], now, 14)
    assert empty["gate"] == empty["yard"]


def test_thompson_sampling_leans_to_the_busy_point_but_keeps_trying_the_other() -> None:
    post = {"gate": (6.0, 3.0), "yard": (3.0, 3.0)}
    rng = random.Random(7)
    wins = sum(thompson(post, rng)["gate"] > 0.5 for _ in range(400))
    assert 240 < wins < 396


def patrol_rig(tmp_path: Path, mode: str, **world: Any) -> Rig:
    rig = Rig(tmp_path, mode="off", world={"night": False, "glare": None, **world},
              capabilities={"patrol": {"mode": mode}, "quality": {"mode": "off"}},
              frigate={"camera_map": {"default": "ptz"}})
    # 1_800_000_000 is 08:00:00 UTC (exact 4-hour block boundary), so offset 45 min
    # into the block so seeded history (now - 1800..now - 120) stays in the same block in any TZ.
    rig.clock.now += 2700
    rig.engine.patrol.rng = random.Random(3)
    return rig


def seed(rig: Rig, busy: str = "Gate", quiet: str = "BackPorch") -> None:
    now = rig.clock()
    for i in range(30):
        rig.engine.store.add_activity("default", now - 120 - i, f"e{i}", "person", 0.9, busy, "DAY", 1.0)
    for point in (busy, quiet):
        rig.engine.store.add_visit("default", point, "DAY", now - 1800, now - 120)




def sentry_override(rig: Rig) -> dict[str, float]:
    return dict(rig.world.client.sentry().get("state", {}).get("dwell_override", {}))


def test_act_shifts_dwell_to_the_busy_point_and_keeps_the_cycle_length(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "act")
    try:
        seed(rig)
        rig.engine.tick("default")
        dwell = sentry_override(rig)
        assert dwell and dwell["gate"] > dwell["backporch"]
        assert abs(sum(dwell.values()) - 2 * HOUR) < 5
        assert rig.engine.patrol.status("default")["log"][-1]["outcome"] == "applied"
    finally:
        rig.close()


def test_observe_logs_what_it_would_do_and_changes_nothing(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "observe")
    try:
        seed(rig)
        rig.engine.tick("default")
        assert sentry_override(rig) == {}
        entry = rig.engine.patrol.status("default")["log"][-1]
        assert entry["outcome"] == "observed" and entry["dwell"]["Gate"] > entry["dwell"]["BackPorch"]
        assert rig.engine.store.count_decisions("pending") == 0
    finally:
        rig.close()


def test_suggest_makes_one_card_a_day_and_approving_it_applies_the_schedule(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "suggest")
    try:
        seed(rig)
        rig.engine.tick("default")
        assert sentry_override(rig) == {}
        cards = rig.engine.store.decisions(statuses=("pending",))
        assert len(cards) == 1 and cards[0]["capability"] == "patrol"
        rig.clock.now += 2 * HOUR + 1
        rig.engine.tick("default")
        assert rig.engine.store.count_decisions("pending") == 1          # not another card within a day
        rig.engine.approve(cards[0]["id"], "console")
        assert sentry_override(rig)["gate"] > sentry_override(rig)["backporch"]
        assert (rig.engine.store.decision(cards[0]["id"]) or {})["status"] == "applied"
        assert rig.engine.patrol.status("default")["approved_until"]
    finally:
        rig.close()


def test_rejecting_the_card_changes_nothing(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "suggest")
    try:
        seed(rig)
        rig.engine.tick("default")
        card = rig.engine.store.decisions(statuses=("pending",))[0]
        rig.engine.reject(card["id"], "console", "not_a_problem")
        assert sentry_override(rig) == {} and (rig.engine.store.decision(card["id"]) or {})["status"] == "rejected"
        with pytest.raises(Refused):
            rig.engine.approve(card["id"], "console")
    finally:
        rig.close()


def test_rejecting_the_card_keeps_the_shortened_points_at_their_configured_dwell(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "suggest")
    try:
        seed(rig)
        rig.engine.tick("default")
        card = rig.engine.store.decisions(statuses=("pending",))[0]
        cut = {p for p, d in card["plan"]["dwell"].items() if d < card["plan"]["base"][p]}
        assert cut == {"BackPorch"}
        rig.engine.reject(card["id"], "console", "not_a_problem")
        assert set(rig.engine.patrol.status("default")["keep"]["points"]) == cut
        base = card["plan"]["base"]["BackPorch"]
        rig.engine.patrol.rng = random.Random(3)                                    # the draw that made the card
        assert rig.engine.patrol.plan("default", card["plan"]["base"], "DAY")["dwell"]["BackPorch"] >= base   # no cut while the floor holds
        rig.clock.now += 8 * 86400                                                 # a week on, the floor has lapsed
        rig.engine.patrol.rng = random.Random(3)
        rig.engine.store.add_activity("default", rig.clock() - 60, "x1", "person", 0.9, "Gate", "DAY", 1.0)
        assert rig.engine.patrol.plan("default", card["plan"]["base"], "DAY")["dwell"]["BackPorch"] < base
    finally:
        rig.close()


def test_the_keep_floor_in_allocate_never_exceeds_the_configured_dwell() -> None:
    base = {"a": 60.0, "b": 60.0}
    out = allocate(base, {"a": 0.9, "b": 0.1}, 10, 0.5, keep={"b": 500.0})
    assert out["b"] == 60.0 and abs(sum(out.values()) - 120) < 0.2


def test_events_are_counted_once_and_only_while_parked_and_clear_of_frigate(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "observe")
    try:
        eng = rig.engine
        real = rig.world.client.sentry
        rig.world.client.sentry = lambda: (lambda d: {**d, "state": {**d["state"], "enabled": True, "point": "Gate",  # type: ignore[method-assign]
                                                                     "state": "moving"}})(real())
        eng.tick("default")
        parked = eng.patrol.tracks["default"].at[0]
        assert parked == "Gate"

        def ev(eid: str, label: str = "person", score: float = 0.9, kind: str = "new") -> FrigateEvent:
            return FrigateEvent(eid, "ptz", kind, label, score, None, False, 1.0, None, rig.clock())

        eng.patrol.on_event(ev("a"))
        eng.patrol.on_event(ev("a", kind="update"))        # the same event again
        eng.patrol.on_event(ev("b", label="bird"))         # a label with no weight
        eng.patrol.on_event(ev("c", score=0.1))            # too unsure
        rows = eng.store.activity("default", 0)
        assert [(r["event_id"], r["point"]) for r in rows] == [("a", parked)]
        rig.world.signals = {"auto_active_age_sec": 2.0}   # Frigate is tracking: not at a point
        eng.tick("default")
        eng.patrol.on_event(ev("d"))
        assert eng.store.activity("default", 0)[-1]["point"] == "none"
    finally:
        rig.close()


def test_the_kill_switch_ends_the_override(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "act")
    try:
        seed(rig)
        rig.engine.tick("default")
        assert sentry_override(rig)
        rig.engine.set_enabled(False)
        assert sentry_override(rig) == {}
    finally:
        rig.close()


def test_the_patrol_block_is_checked() -> None:
    from osprey.assist import config as acfg

    cfg = acfg.parse({"capabilities": {"patrol": {"labels": {"person": 2}, "min_dwell_sec": 5,
                                                  "min_suggest_events": 10, "min_suggest_dwell_min": 15.0}}})
    assert cfg.modes["patrol"] == "observe" and cfg.patrol.labels == {"person": 2.0} and cfg.patrol.min_dwell_sec == 5
    assert cfg.patrol.min_suggest_events == 10 and cfg.patrol.min_suggest_dwell_min == 15.0
    assert acfg.parse({}).modes["followup"] == "off"
    bad_blocks: list[dict[str, Any]] = [{"labels": {}}, {"labels": {"person": 0}}, {"max_change_per_cycle": 1},
                                        {"min_suggest_events": -1}, {"min_suggest_dwell_min": -1}, {"nope": 1}]
    for bad in bad_blocks:
        with pytest.raises(ValueError):
            acfg.parse({"capabilities": {"patrol": bad}})


def test_suggest_waits_for_minimum_evidence_before_creating_a_card(tmp_path: Path) -> None:
    rig = patrol_rig(tmp_path, "suggest")
    try:
        # Cold start: zero events and zero dwell -> no daily card, no cooldown consumed.
        rig.engine.tick("default")
        assert rig.engine.store.count_decisions("pending") == 0
        assert not rig.engine.store.get("patrol_suggested_at:default")

        # Only visits (no events) -> still suppressed.
        now = rig.clock()
        for point in ("Gate", "BackPorch"):
            rig.engine.store.add_visit("default", point, "DAY", now - 1800, now - 120)
        rig.engine.patrol.tracks["default"].last_plan = 0.0
        rig.engine.tick("default")
        assert rig.engine.store.count_decisions("pending") == 0

        # Few events below threshold -> still suppressed.
        for i in range(3):
            rig.engine.store.add_activity("default", now - 60 - i, f"small{i}", "person", 0.9, "Gate", "DAY", 1.0)
        rig.engine.patrol.tracks["default"].last_plan = 0.0
        rig.engine.tick("default")
        assert rig.engine.store.count_decisions("pending") == 0

        # Once enough events and dwell accumulate, the suggestion card is emitted immediately.
        seed(rig)
        rig.engine.patrol.tracks["default"].last_plan = 0.0
        rig.engine.tick("default")
        assert rig.engine.store.count_decisions("pending") == 1
    finally:
        rig.close()
