"""U-estimate のテスト。ネットワークなし。合成 PlanResult だけ使う。"""
from __future__ import annotations

from pathlib import Path

import pytest

from streetview_route.config import load_config, pricing_from_config
from streetview_route.planning.estimate import (
    ATTRIBUTION,
    FREE_NOTE,
    IMAGE_PRICE_KEY,
    MAP_LOAD_PRICE_KEY,
    NOTE,
    ROUTE_PRICE_KEY,
    build_estimate,
    render_summary,
)
from streetview_route.domain.types import (
    DensityConfig,
    LegGeometry,
    PlanResult,
    RouteGeometry,
    SamplePoint,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_CONFIG = REPO_ROOT / "config.yaml"

TOP_KEYS = {
    "route",
    "plan",
    "samples",
    "holes",
    "dropped",
    "cost_estimate_usd",
    "budget",
    "warnings",
    "attribution",
    "attribution_note",
    "note",
}
SAMPLE_KEYS = {
    "seq",
    "distance_m",
    "lat",
    "lng",
    "heading_deg",
    "kind",
    "status",
    "pano_id",
    "captured_date",
    "offset_m",
    "skip_reason",
    "image_url",
}
DENSITY = DensityConfig(
    interval_m=100.0, target_images=20, min_interval_m=40.0, max_images=100, hole_retry_rounds=2
)


def _spot(
    index: int,
    distance_m: float,
    status: str,
    *,
    pano_id: str | None = None,
    skip_reason: str | None = None,
    offset_m: float | None = None,
    kind: str = "interval",
) -> SamplePoint:
    return SamplePoint(
        index=index,
        distance_m=distance_m,
        lat=35.0 + distance_m / 111_320.0,
        lng=139.0,
        heading_deg=90.0,
        kind=kind,
        pano_id=pano_id,
        pano_lat=35.0 + distance_m / 111_320.0,
        pano_lng=139.0,
        offset_m=offset_m,
        captured_date="2024-05" if status == "ok" else None,
        image_url=f"https://example.invalid/streetview?pano={pano_id}" if status == "ok" else None,
        status=status,
        skip_reason=skip_reason,
    )


def make_result(*, dropped: int = 6) -> PlanResult:
    """穴 2 / 重複 1 / failed 1 / max_images 間引き 2 の計画。"""
    samples = [
        _spot(0, 0.0, "ok", pano_id="pano-a", offset_m=1.0, kind="maneuver"),
        _spot(1, 100.0, "ok", pano_id="pano-b", offset_m=2.0),
        _spot(2, 200.0, "hole", skip_reason="Street View のパノラマが見つからない"),
        _spot(
            3,
            300.0,
            "duplicate",
            pano_id="pano-a",
            skip_reason="同じパノラマ pano-a が 0.0 m 地点で既に使われている",
        ),
        _spot(
            4,
            400.0,
            "hole",
            skip_reason="パノラマ位置が撮像点から 61.0 m 離れている（上限 50 m を超過）",
        ),
        _spot(
            5,
            500.0,
            "failed",
            skip_reason="metadata 応答が想定外",
        ),
        _spot(6, 600.0, "ok", pano_id="pano-c", offset_m=3.0),
        _spot(7, 700.0, "ok", pano_id="pano-d", offset_m=4.0),
        _spot(8, 800.0, "ok", pano_id="pano-e", offset_m=5.0),
    ]
    leg = LegGeometry(
        points=((35.0, 139.0), (35.00719, 139.0)),
        distance_m=800.0,
        maneuver_points=((35.0, 139.0),),
    )
    route = RouteGeometry(
        legs=(leg, leg),
        travel_mode="WALK",
        total_distance_m=1600.0,
        traffic_model="TRAFFIC_FREE",
    )
    ok_count = sum(1 for s in samples if s.status == "ok")
    return PlanResult(
        route=route,
        samples=samples,
        density=DENSITY,
        rounds_used=1,
        estimated_images=ok_count,
        dropped=dropped,
        warnings=["穴が 2 箇所残った"],
    )


# ---------------------------------------------------------------- キー網羅


def test_top_level_keys_fixed() -> None:
    estimate = build_estimate(make_result(), {})
    assert set(estimate) == TOP_KEYS


def test_section_keys_fixed() -> None:
    estimate = build_estimate(make_result(), {})
    assert set(estimate["route"]) == {
        "travel_mode",
        "traffic_model",
        "total_distance_m",
        "leg_count",
    }
    assert set(estimate["plan"]) == {
        "estimated_images",
        "counts_by_status",
        "rounds_used",
        "interval_m_used",
    }
    assert set(estimate["dropped"]) == {"duplicate", "hole", "by_max_images"}
    assert set(estimate["cost_estimate_usd"]) == {
        "unit_usd",
        "this_plan_usd",
        "free_month_caps",
        "unknown",
        "note",
    }
    assert set(estimate["budget"]) == {
        "images_per_day",
        "images_per_month",
        "used_day",
        "used_month",
        "remaining_day",
        "remaining_month",
    }


def test_sample_and_hole_keys_fixed() -> None:
    estimate = build_estimate(make_result(), {})
    assert len(estimate["samples"]) == 9
    for row in estimate["samples"]:
        assert set(row) == SAMPLE_KEYS
    for hole in estimate["holes"]:
        assert set(hole) == {"seq", "distance_m", "reason"}


def test_route_section_values() -> None:
    estimate = build_estimate(make_result(), {})
    route = estimate["route"]
    assert route["travel_mode"] == "WALK"
    assert route["traffic_model"] == "TRAFFIC_FREE"
    assert route["total_distance_m"] == 1600.0
    assert route["leg_count"] == 2


# ---------------------------------------------------------------- 数え上げ


def test_counts_match_samples() -> None:
    result = make_result()
    estimate = build_estimate(result, {})
    counts = estimate["plan"]["counts_by_status"]
    assert counts["ok"] == 5
    assert counts["hole"] == 2
    assert counts["duplicate"] == 1
    assert counts["failed"] == 1
    assert counts["pending"] == 0
    assert sum(counts.values()) == len(result.samples)


def test_estimated_images_equals_ok_count() -> None:
    result = make_result()
    estimate = build_estimate(result, {})
    ok = sum(1 for s in result.samples if s.status == "ok")
    assert estimate["plan"]["estimated_images"] == ok
    assert estimate["plan"]["estimated_images"] == estimate["plan"]["counts_by_status"]["ok"]


def test_holes_only_status_hole() -> None:
    estimate = build_estimate(make_result(), {})
    holes = estimate["holes"]
    assert [h["seq"] for h in holes] == [2, 4]
    assert holes[0]["distance_m"] == 200.0
    assert "パノラマが見つからない" in holes[0]["reason"]
    assert estimate["dropped"]["hole"] == len(holes)


def test_dropped_reason_counts_with_max_images_residual() -> None:
    estimate = build_estimate(make_result(dropped=6), {})
    dropped = estimate["dropped"]
    assert dropped["duplicate"] == 1
    assert dropped["hole"] == 2
    # 6 - (1 + 2 + 1 failed) = 2 が max_images 間引き分
    assert dropped["by_max_images"] == 2


def test_dropped_zero_is_allowed() -> None:
    result = make_result(dropped=4)
    estimate = build_estimate(result, {})
    assert estimate["dropped"]["by_max_images"] == 0


def test_dropped_inconsistent_raises() -> None:
    with pytest.raises(ValueError):
        build_estimate(make_result(dropped=2), {})


def test_estimated_images_mismatch_raises() -> None:
    result = make_result()
    result.estimated_images = result.estimated_images + 1
    with pytest.raises(ValueError):
        build_estimate(result, {})


# ---------------------------------------------------------------- 単価

CAPS = {"static_street_view": 10000, "compute_routes": 10000, "map_load": 10000}
PRICING = {
    IMAGE_PRICE_KEY: 0.007,
    ROUTE_PRICE_KEY: 0.005,
    MAP_LOAD_PRICE_KEY: 0.007,
    "free_month_caps": CAPS,
    "currency": "USD",
}


def test_unit_prices_missing_marks_unknown() -> None:
    estimate = build_estimate(make_result(), {IMAGE_PRICE_KEY: None, ROUTE_PRICE_KEY: None})
    cost = estimate["cost_estimate_usd"]
    assert cost["unit_usd"]["image"] is None
    assert cost["unit_usd"]["route_call"] is None
    assert cost["this_plan_usd"]["image"] is None
    assert cost["this_plan_usd"]["route_call"] is None
    assert cost["this_plan_usd"]["total"] is None
    assert set(cost["unknown"]) == {IMAGE_PRICE_KEY, ROUTE_PRICE_KEY, MAP_LOAD_PRICE_KEY}
    # 0.0 で埋めていないこと
    assert 0.0 not in (
        cost["this_plan_usd"]["image"],
        cost["this_plan_usd"]["route_call"],
        cost["this_plan_usd"]["total"],
    )


def test_partial_price_keeps_known_amount_and_flags_unknown() -> None:
    estimate = build_estimate(make_result(), {ROUTE_PRICE_KEY: 0.005})
    cost = estimate["cost_estimate_usd"]
    assert cost["this_plan_usd"]["route_call"] == pytest.approx(0.005)
    assert cost["this_plan_usd"]["image"] is None
    assert cost["this_plan_usd"]["total"] is None
    assert cost["unknown"] == [IMAGE_PRICE_KEY, MAP_LOAD_PRICE_KEY]


def test_unit_prices_present_computes_amounts() -> None:
    estimate = build_estimate(make_result(), PRICING)
    cost = estimate["cost_estimate_usd"]
    assert cost["unit_usd"] == {
        "image": 0.007,
        "route_call": 0.005,
        "map_load": 0.007,
    }
    assert cost["this_plan_usd"]["image"] == pytest.approx(5 * 0.007)
    assert cost["this_plan_usd"]["route_call"] == pytest.approx(0.005)
    assert cost["this_plan_usd"]["total"] == pytest.approx(5 * 0.007 + 0.005)
    assert cost["unknown"] == []


def test_image_cost_scales_with_estimated_images() -> None:
    pricing = {IMAGE_PRICE_KEY: 0.01, ROUTE_PRICE_KEY: 0.0}
    estimate = build_estimate(make_result(), pricing)
    cost = estimate["cost_estimate_usd"]
    assert cost["this_plan_usd"]["image"] == pytest.approx(
        estimate["plan"]["estimated_images"] * 0.01
    )


def test_bad_price_type_raises() -> None:
    with pytest.raises(ValueError):
        build_estimate(make_result(), {IMAGE_PRICE_KEY: "0.007"})


# ---------------------------------------------------------------- 無料上限

def test_free_caps_copied_from_pricing() -> None:
    cost = build_estimate(make_result(), PRICING)["cost_estimate_usd"]
    assert cost["free_month_caps"] == CAPS


def test_free_caps_absent_stays_none_without_zero_fill() -> None:
    cost = build_estimate(make_result(), {})["cost_estimate_usd"]
    assert cost["free_month_caps"] == {
        "static_street_view": None,
        "compute_routes": None,
        "map_load": None,
    }
    assert "within_free_cap" not in cost


def test_within_free_cap_true_when_usage_plus_plan_fits() -> None:
    cost = build_estimate(
        make_result(), PRICING, usage={"image": 10, "route_call": 3}
    )["cost_estimate_usd"]
    assert cost["within_free_cap"] == {"image": True, "route_call": True}


def test_within_free_cap_false_when_over_10000() -> None:
    cost = build_estimate(
        make_result(), PRICING, usage={"image": 9996, "route_call": 0}
    )["cost_estimate_usd"]
    # 9996 + 5 = 10001 > 10000
    assert cost["within_free_cap"]["image"] is False
    assert cost["within_free_cap"]["route_call"] is True


def test_within_free_cap_boundary_is_inclusive() -> None:
    cost = build_estimate(
        make_result(), PRICING, usage={"image": 9995, "route_call": 9999}
    )["cost_estimate_usd"]
    # 9995 + 5 = 10000 と 9999 + 1 = 10000 はどちらも上限内
    assert cost["within_free_cap"] == {"image": True, "route_call": True}

    over = build_estimate(
        make_result(), PRICING, usage={"image": 9995, "route_call": 10000}
    )["cost_estimate_usd"]
    assert over["within_free_cap"]["route_call"] is False


def test_within_free_cap_uses_route_calls_not_constant() -> None:
    cost = build_estimate(
        make_result(), PRICING, usage={"image": 0, "route_call": 0}, route_calls=0
    )["cost_estimate_usd"]
    assert cost["this_plan_usd"]["route_call"] == 0.0
    assert cost["within_free_cap"]["route_call"] is True


def test_within_free_cap_absent_when_usage_missing() -> None:
    cost = build_estimate(make_result(), PRICING)["cost_estimate_usd"]
    assert "within_free_cap" not in cost
    assert cost["note"] == FREE_NOTE
    assert "全プロジェクト合算" in cost["note"]


def test_within_free_cap_skips_unknown_count() -> None:
    # usage に image が無ければ image の判定は出さない（0 と仮定しない）
    cost = build_estimate(
        make_result(), PRICING, usage={"route_call": 0}
    )["cost_estimate_usd"]
    assert cost["within_free_cap"] == {"route_call": True}


def test_free_caps_non_mapping_raises() -> None:
    with pytest.raises(ValueError):
        build_estimate(make_result(), {"free_month_caps": [10000]})


def test_negative_usage_raises() -> None:
    with pytest.raises(ValueError):
        build_estimate(make_result(), PRICING, usage={"image": -1})


def test_bool_usage_raises() -> None:
    with pytest.raises(ValueError):
        build_estimate(make_result(), PRICING, usage={"image": True})


def test_negative_route_calls_raises() -> None:
    with pytest.raises(ValueError):
        build_estimate(make_result(), PRICING, route_calls=-1)


def test_real_config_pricing_feeds_estimate() -> None:
    pricing = pricing_from_config(load_config(REAL_CONFIG))
    cost = build_estimate(
        make_result(), pricing, usage={"image": 0, "route_call": 0}
    )["cost_estimate_usd"]
    assert cost["unit_usd"] == {"image": 0.007, "route_call": 0.005, "map_load": 0.007}
    assert cost["free_month_caps"] == CAPS
    assert cost["within_free_cap"] == {"image": True, "route_call": True}
    assert cost["unknown"] == []
    assert cost["this_plan_usd"]["total"] == pytest.approx(0.04)


# ---------------------------------------------------------------- 予算


def test_budget_from_caller_dict() -> None:
    budget = {
        "images_per_day": 120,
        "images_per_month": 600,
        "used_day": 7,
        "used_month": 40,
        "remaining_day": 113,
        "remaining_month": 560,
    }
    section = build_estimate(make_result(), {}, budget)["budget"]
    assert section["images_per_day"] == 120
    assert section["images_per_month"] == 600
    assert section["used_day"] == 7
    assert section["used_month"] == 40
    assert section["remaining_day"] == 113
    assert section["remaining_month"] == 560


def test_budget_partial_dict_keeps_none() -> None:
    # 不足キーは 0 で埋めない。残りも計算しない（guard の値をそのまま載せるだけ）
    section = build_estimate(make_result(), {}, {"images_per_day": 120, "used_day": 7})["budget"]
    assert section["images_per_day"] == 120
    assert section["used_day"] == 7
    assert section["images_per_month"] is None
    assert section["used_month"] is None
    assert section["remaining_day"] is None
    assert section["remaining_month"] is None


def test_budget_absent_stays_none() -> None:
    budget = build_estimate(make_result(), {})["budget"]
    assert budget["images_per_day"] is None
    assert budget["images_per_month"] is None
    assert budget["remaining_day"] is None
    assert budget["remaining_month"] is None


def test_pricing_budget_subsection_is_ignored() -> None:
    # 設計変更: 予算は pricing から読まない
    pricing = {"budget": {"images_per_day": 999, "used_day": 1}}
    section = build_estimate(make_result(), pricing)["budget"]
    assert section["images_per_day"] is None
    assert section["used_day"] is None


# ---------------------------------------------------------------- warnings


def test_warnings_copied() -> None:
    estimate = build_estimate(make_result(), {})
    assert estimate["warnings"] == ["穴が 2 箇所残った"]


def test_warnings_empty_when_none() -> None:
    result = make_result()
    result.warnings = []
    assert build_estimate(result, {})["warnings"] == []


# ---------------------------------------------------------------- 帰属・注記


def test_attribution_and_note() -> None:
    estimate = build_estimate(make_result(), {})
    assert estimate["attribution"] == ATTRIBUTION == "Google Maps"
    assert "表示" in estimate["attribution_note"]
    assert estimate["note"] == NOTE
    assert "取得していない" in estimate["note"]


def test_image_url_present_on_ok_samples_only() -> None:
    estimate = build_estimate(make_result(), {})
    for row in estimate["samples"]:
        if row["status"] == "ok":
            assert row["image_url"]
        else:
            assert row["image_url"] is None


# ---------------------------------------------------------------- 要約


def test_render_summary_shows_counts_and_unknown_price() -> None:
    estimate = build_estimate(make_result(), {})
    text = render_summary(estimate)
    assert "穴: 2 箇所" in text
    assert "単価不明" in text
    assert "取得対象" in text
    assert "WALK" in text
    assert "間隔: 100 m 基準" in text
    assert "Google Maps" in text


def test_render_summary_shows_amounts_when_prices_known() -> None:
    text = render_summary(build_estimate(make_result(), PRICING))
    assert "$0.0350" in text
    assert "$0.0050" in text
    assert "$0.0400" in text
    assert "単価不明" not in text


def test_render_summary_shows_list_price_and_free_cap_within() -> None:
    text = render_summary(
        build_estimate(make_result(), PRICING, usage={"image": 0, "route_call": 0})
    )
    assert "list price 相当: $0.0400" in text
    assert "無料上限 10,000/月" in text
    assert "累計で内" in text


def test_render_summary_shows_outside_free_cap() -> None:
    text = render_summary(
        build_estimate(make_result(), PRICING, usage={"image": 9999, "route_call": 0})
    )
    assert "累計で外" in text


def test_render_summary_shows_unknown_when_usage_missing() -> None:
    text = render_summary(build_estimate(make_result(), PRICING))
    assert "累計不明" in text


def test_render_summary_shows_warnings() -> None:
    text = render_summary(build_estimate(make_result(), {}))
    assert "警告: 1 件" in text
    assert "穴が 2 箇所残った" in text


def test_render_summary_single_screen() -> None:
    text = render_summary(build_estimate(make_result(), {}))
    assert len(text.splitlines()) <= 20
