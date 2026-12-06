"""戻り値の型注釈（TypedDict）が宣言され、解決できることのテスト。

TypedDict は実行時は dict のまま。ここでは注釈の存在と get_type_hints の解決だけ見る。
"""
from __future__ import annotations

import typing

from streetview_route.jobs import (
    road_cv,
    road_nadir,
    road_pipeline,
    road_types,
    road_vlm,
    verdict,
)


def test_width_result_keys() -> None:
    keys = {"width_m", "uncertainty_m", "mad_m", "confidence", "method", "surface_m", "model_m", "lines_m", "spread_m", "width_class", "samples"}
    assert keys <= set(road_types.WidthResult.__annotations__)


def test_overhead_result_keys() -> None:
    keys = {"structures", "unresolved", "min_clearance_m", "obstacle_present", "wires"}
    assert keys <= set(road_types.OverheadResult.__annotations__)


def test_sample_record_keys() -> None:
    keys = {"seq", "lat", "lng", "heading_deg", "file", "width", "overhead", "error", "vlm_error", "pano_error"}
    assert keys <= set(road_types.SampleRecord.__annotations__)


def test_verdict_item_keys() -> None:
    keys = {"seq", "risk", "side_margin_m", "height_margin_m", "reasons", "width_m"}
    assert keys <= set(road_types.VerdictItem.__annotations__)


def test_typed_dict_is_plain_dict() -> None:
    assert road_types.WidthResult(width_m=3.0) == {"width_m": 3.0}


def test_get_type_hints_resolves() -> None:
    expected = {
        road_cv.estimate_width: road_types.WidthResult,
        road_cv.analyze: road_types.SampleRecord,
        road_vlm.fuse: road_types.WidthResult,
        road_nadir.merge_nadir: road_types.WidthResult,
        verdict.judge_sample: road_types.VerdictItem,
        verdict.judge_route: road_types.VerdictRoute,
        road_pipeline.analyze_item: road_types.SampleRecord,
    }
    for func, wanted in expected.items():
        hints = typing.get_type_hints(func)
        assert hints["return"] is wanted
