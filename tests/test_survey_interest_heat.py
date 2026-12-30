"""Unit tests for survey_interest and survey_heat (absorbed from raptor-optics)."""

from __future__ import annotations

from typing import Any

import pytest

from osprey.assist import survey_heat as heat
from osprey.assist.survey_interest import PRIOR, interest
from osprey.third_party.raptor_optics.labels import ALIASES, COLORS, CRITERIA, LABELS, UNKNOWN, canonical, check_labels


def ev(x: float, y: float, w: float = 0.1, h: float = 0.1, start: Any = 100.0) -> dict[str, Any]:
    return {"start_time": start, "data": {"box": [x, y, w, h]}}


def test_one_vocabulary_of_seventeen_labels() -> None:
    assert len(LABELS) == 17 and len(set(LABELS)) == 17
    assert set(CRITERIA) == set(LABELS) and set(COLORS) == {*LABELS, UNKNOWN}
    assert set(PRIOR) == {*(k for k in LABELS if k not in ALIASES), UNKNOWN}


def test_wall_eaves_is_an_alias_of_building() -> None:
    assert canonical("wall_eaves") == "building" and canonical("door") == "door"
    assert CRITERIA["wall_eaves"] == CRITERIA["building"]
    assert interest("wall_eaves", 0, None, False) == interest("building", 0, None, False)
    check_labels(["wall_eaves", "door"])
    with pytest.raises(ValueError):
        check_labels(["wall_eaves", "building"])


def test_interest_weights_and_absent_terms() -> None:
    assert interest("door", 1.0, 1.0, True) == 1.0
    assert interest("sky", 1.0, 1.0, False) == 0.0 + round(0.3 * 1.0 / 0.75, 4)  # prior 0, heat 1, no model: 0.3 / 0.75
    assert interest("driveway", 0, None, False) == 0.8
    assert interest("driveway", 0, 0.0, True) == round(0.45 * 0.8 / 1.0, 4)
    assert interest("lava", 0, None, False) == PRIOR["other"]


def test_event_center_and_points() -> None:
    assert heat.event_center(ev(0.2, 0.4)) == pytest.approx((0.25, 0.45))
    for bad in ({}, {"data": {"box": [1, 2]}}, {"data": {"box": [0.9, 0.9, 0.5, 0.5]}}, {"data": {"box": [True, 0, 0, 0]}},
                {"data": {"box": [float("nan"), 0, 0, 0]}}):
        assert heat.event_center(bad) is None
    pts = heat.event_points([ev(0, 0, start=5), ev(0, 0, start=50), ev(0, 0, start="x"), ev(2, 2)], after=10)
    assert pts == [(0.05, 0.05, 50.0)]


def test_heat_grid_scales_and_decays() -> None:
    pts = [(0.05, 0.05, 0.0), (0.05, 0.05, 0.0), (0.95, 0.95, 0.0)]
    g = heat.heat_grid(pts, 4, 2)
    assert g[0][0] == 1.0 and g[1][3] == 0.5 and heat.cell_heat(g, 0.9, 0.9) == 0.5 and heat.cell_heat(g, 1.0, 1.0) == 0.5
    old = heat.heat_grid([(0.1, 0.1, 0.0), (0.9, 0.9, 86400.0)], 2, 2, now=86400.0, half_life_days=1)
    assert old[1][1] == 1.0 and old[0][0] == 0.5
    assert heat.heat_grid([], 2, 2) == [[0.0, 0.0], [0.0, 0.0]]
    neg = heat.heat_grid([(-0.2, -0.5, 0.0)], 4, 2)
    assert neg[0][0] == 1.0 and sum(v for row in neg for v in row) == 1.0
    assert heat.cell_heat([], 0.5, 0.5) == 0.0
    assert heat.cell_heat([[]], 0.5, 0.5) == 0.0
    with pytest.raises(ValueError):
        heat.heat_grid([], 0, 1)


def test_heat_guards_non_finite_and_future_timestamps() -> None:
    pts = heat.event_points([ev(0, 0, start=float("nan")), ev(0, 0, start=float("inf")), ev(0, 0, start=10.0)])
    assert pts == [(0.05, 0.05, 10.0)]
    g = heat.heat_grid(
        [(float("nan"), 0.5, 0.0), (0.1, 0.1, 1e12), (0.9, 0.9, 0.0)],
        2, 2, now=100.0, half_life_days=1,
    )
    assert g[0][0] == 1.0 and 0.0 < g[1][1] <= 1.0
    assert heat.cell_heat(g, float("nan"), 0.5) == 0.0
    with pytest.raises(ValueError, match="half_life_days"):
        heat.heat_grid([], 2, 2, now=100.0, half_life_days=-1)
