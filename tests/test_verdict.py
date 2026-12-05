"""通行可否判定のテスト。"""
from __future__ import annotations

from streetview_route.jobs.verdict import PRESETS, judge_route, judge_sample

TRUCK = PRESETS["2t"]


def test_wide_road_passes() -> None:
    result = judge_sample(6.0, None, vehicle=TRUCK)
    assert result["risk"] == "pass"
    assert result["side_margin_m"] == 4.06


def test_narrow_road_blocks() -> None:
    result = judge_sample(1.5, None, vehicle=TRUCK)
    assert result["risk"] == "blocked"
    assert "幅" in result["reasons"][0]


def test_tight_margin_is_caution() -> None:
    result = judge_sample(2.2, None, vehicle=TRUCK, margin_m=0.5)
    assert result["risk"] == "caution"


def test_height_blocks() -> None:
    result = judge_sample(6.0, 2.3, vehicle=TRUCK)
    assert result["risk"] == "blocked"


def test_unknown_height_with_wires_is_caution() -> None:
    result = judge_sample(6.0, None, vehicle=TRUCK, wires=True)
    assert result["risk"] == "caution"
    assert result["height_margin_m"] is None


def test_unknown_width() -> None:
    assert judge_sample(None, None, vehicle=TRUCK)["risk"] == "unknown"


def test_route_worst_and_counts() -> None:
    records = [
        {"seq": 0, "width": {"width_m": 6.0}, "overhead": {}},
        {"seq": 1, "width": {"width_m": 1.8}, "overhead": {}},
        {"seq": 2, "width": {"width_m": 2.4}, "overhead": {}},
    ]
    result = judge_route(records, TRUCK)
    assert result["risk"] == "blocked"
    assert result["counts"]["blocked"] == 1
    assert result["blocked"] == [1]
    assert result["narrowest_m"] == 1.8
