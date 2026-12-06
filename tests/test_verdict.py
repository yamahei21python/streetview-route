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


def test_width_equal_to_vehicle_is_caution_boundary() -> None:
    """幅 == 車幅 は「通れるが余裕0」。blocked ではなく caution。"""
    result = judge_sample(TRUCK.width_m, None, vehicle=TRUCK)
    assert result["risk"] == "caution"
    assert result["side_margin_m"] == 0.0


def test_margin_exactly_threshold_is_pass() -> None:
    result = judge_sample(TRUCK.width_m + 0.5, None, vehicle=TRUCK, margin_m=0.5)
    assert result["risk"] == "pass"


def test_height_equal_is_caution_boundary() -> None:
    result = judge_sample(6.0, TRUCK.height_m, vehicle=TRUCK, margin_m=0.5)
    assert result["risk"] == "caution"


def test_route_with_unknown_is_not_pass() -> None:
    """幅が測れない区間を含むルートを「通行可」にしない。"""
    result = judge_route(
        [{"seq": 0, "width": {"width_m": None}, "overhead": {}}], TRUCK
    )
    assert result["risk"] == "unknown"


def test_route_unknown_plus_pass_is_unknown() -> None:
    result = judge_route(
        [
            {"seq": 0, "width": {"width_m": 6.0}, "overhead": {}},
            {"seq": 1, "width": {"width_m": None}, "overhead": {}},
        ],
        TRUCK,
    )
    assert result["risk"] == "unknown"


def test_route_caution_beats_unknown() -> None:
    result = judge_route(
        [
            {"seq": 0, "width": {"width_m": 2.2}, "overhead": {}},
            {"seq": 1, "width": {"width_m": None}, "overhead": {}},
        ],
        TRUCK,
    )
    assert result["risk"] == "caution"


def test_merged_schema_is_judged() -> None:
    # OSM 有効時（merged）は width がフラットなキーになる。unknown にしない。
    record = {"seq_label": "run:0", "image_width_m": 1.5, "wires": False}
    result = judge_route([record], TRUCK)
    assert result["risk"] == "blocked"
    assert result["items"][0]["width_m"] == 1.5
