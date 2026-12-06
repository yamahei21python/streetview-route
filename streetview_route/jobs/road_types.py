"""道路解析ジョブが受け渡す辞書の型（TypedDict）。

実行時は普通の dict のまま。型注釈と補完のためだけに使う。
方式（model/surface/lines/vlm/nadir）で埋まるキーが変わるので total=False。
"""
from __future__ import annotations

from typing import Any, TypedDict


class WidthResult(TypedDict, total=False):
    """幅推定の結果。"""

    width_m: float | None
    uncertainty_m: float | None
    mad_m: float | None
    confidence: float
    method: str
    surface_m: float | None
    model_m: float | None
    lines_m: float | None
    spread_m: float
    width_class: str
    samples: list[dict[str, Any]]
    rows: int | None
    wider_than_range: bool
    note: str
    nadir: dict[str, Any]
    geometry_width_m: float | None
    geometry_uncertainty_m: float | None
    llm_width_m: float
    llm_spread_m: float
    vlm: dict[str, Any]
    scene_rules: dict[str, Any]
    spread_ratio: float | None
    raw_width_m: float | None
    bias_correction_m: float


class OverheadResult(TypedDict, total=False):
    """頭上構造物・電線の検出結果。"""

    structures: list[dict[str, Any]]
    unresolved: list[dict[str, Any]]
    min_clearance_m: float | None
    obstacle_present: bool
    wires: dict[str, Any]
    note: str


class SampleRecord(TypedDict, total=False):
    """1枚分（または1地点）の解析レコード。

    基本キーは seq/lat/lng/heading_deg/file/width/overhead。失敗理由などは任意。
    解析途中（`road_cv.analyze`）と保存レコード（`road_pipeline.analyze_item`）の両方を表すため total=False。
    """

    seq: int
    lat: float | None
    lng: float | None
    heading_deg: float | None
    file: str
    width: WidthResult
    overhead: OverheadResult
    camera: dict[str, Any]
    bev: Any
    error: str
    vlm_error: str
    pano_error: str
    _bev: Any
    _geometry_width: float | None


class VerdictItem(TypedDict, total=False):
    """1地点の通行判定。seq/width_m は経路判定で付く。"""

    seq: int | str | None
    risk: str
    side_margin_m: float | None
    height_margin_m: float | None
    reasons: list[str]
    width_m: float | None


class VerdictRoute(TypedDict):
    """経路全体の判定。"""

    vehicle: str
    risk: str
    counts: dict[str, int]
    blocked: list[int | str | None]
    caution: list[int | str | None]
    narrowest_m: float | None
    items: list[VerdictItem]
