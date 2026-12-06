"""真下（nadir）画像から道路幅を測る。

nadir では地面が光軸に垂直なので、画素→距離が線形（X = u差 * h / f）。
地平線・yaw・勾配の誤差が式から消える。
"""
from __future__ import annotations

import math

import numpy as np

from streetview_route.jobs.pano_view import render
from streetview_route.jobs.bev_geometry import expand_row
from streetview_route.jobs.road_types import WidthResult
from streetview_route.providers.pano_tiles import fov_px

ROAD_MODEL_HALF_PX = 20
COLOR_DISTANCE_MAX = 28.0
# nadir は 1px ≈ 2cm。中央線（15cm＋ブラー）を跨ぐには 20px ほど要る。
# 1車線は中央線が無いので狭く（路肩を越えない）、2車線は中央線を跨ぐため広く。
NADIR_BRIDGE_PX = 20
NADIR_BRIDGE_ONE_LANE_PX = 8


def bridge_for_lanes(lanes: str | None) -> int:
    """LLM の車線数から橋渡し幅を選ぶ。1車線は中央線が無い。"""
    return NADIR_BRIDGE_ONE_LANE_PX if lanes == "one" else NADIR_BRIDGE_PX
MIN_COVERAGE = 0.35
ROW_RANGE_START_RATIO = 0.2
ROW_RANGE_END_RATIO = 0.8
MIN_ROWS_FOR_FIT = 20
RESIDUAL_BASE_PX = 4.0
RESIDUAL_WIDTH_RATIO = 0.25
LOW_COVERAGE_CONF_SCALE = 0.5
MIN_NADIR_CONFIDENCE = 0.30
NADIR_WEIGHT_SCALE = 0.75
GEOMETRY_WEIGHT_SCALE = 0.5
GEOMETRY_MIN_WEIGHT = 0.10
UNCERTAINTY_MIN_RATIO = 0.15
# mad_px は回転探索時代の幅ばらつき名残。現在は残差pxの近似として 6/100 を乗じる。
MAD_UNCERTAINTY_SCALE = 6.0 / 100.0
NADIR_CONF_BLEND = 0.5


def _boundaries(
    image: np.ndarray, *, bridge_px: int = NADIR_BRIDGE_PX
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """各行で路面区間を取り、(行, 左x, 右x) を返す。"""
    size = image.shape[0]
    center = size // 2
    patch = image[
        center - ROAD_MODEL_HALF_PX : center + ROAD_MODEL_HALF_PX,
        center - ROAD_MODEL_HALF_PX : center + ROAD_MODEL_HALF_PX,
    ].reshape(-1, 3)
    model = np.median(patch.astype(np.float32), axis=0)
    rows: list[int] = []
    lefts: list[float] = []
    rights: list[float] = []
    row_start = int(size * ROW_RANGE_START_RATIO)
    row_end = int(size * ROW_RANGE_END_RATIO)
    for row in range(row_start, row_end):
        span = expand_row(
            image[row], model, threshold=COLOR_DISTANCE_MAX, bridge_px=bridge_px
        )
        if span is None:
            continue
        left, right = span
        if left <= 1 or right >= size - 2:
            continue
        rows.append(row)
        lefts.append(float(left))
        rights.append(float(right))
    return (
        np.asarray(rows, dtype=np.float64),
        np.asarray(lefts, dtype=np.float64),
        np.asarray(rights, dtype=np.float64),
    )


def _fit_parallel(rows: np.ndarray, lefts: np.ndarray, rights: np.ndarray) -> dict[str, float | int]:
    """左右の境界を共通傾きの直線で近似し、直線間の垂直距離を返す。

    回転探索は「斜めの帯」も幅一定に見えるため誤る。直線フィットで法線距離を出す。
    """
    count = rows.size
    # 未知数 (a, b_left, b_right)。行ごとに 2 式。
    design = np.zeros((count * 2, 3))
    target = np.zeros(count * 2)
    design[0::2, 0] = rows
    design[0::2, 1] = 1.0
    target[0::2] = lefts
    design[1::2, 0] = rows
    design[1::2, 2] = 1.0
    target[1::2] = rights
    solution, *_ = np.linalg.lstsq(design, target, rcond=None)
    slope, b_left, b_right = (float(value) for value in solution)
    residual = design @ solution - target
    width_px = abs(b_right - b_left) / math.sqrt(1.0 + slope * slope)
    return {
        "slope": slope,
        "width_px": width_px,
        "residual_px": float(np.std(residual)),
        "rows": int(count),
    }


def measure_image(
    image: np.ndarray,
    *,
    camera_height_m: float = 2.5,
    fov_deg: float = 140.0,
    bridge_px: int = NADIR_BRIDGE_PX,
) -> dict[str, float | int | str | None]:
    """nadir 画像の道路幅。左右境界を平行線で近似して法線距離を測る。"""
    size = image.shape[0]
    rows, lefts, rights = _boundaries(image, bridge_px=bridge_px)
    if rows.size < MIN_ROWS_FOR_FIT:
        return {"width_m": None, "confidence": 0.0, "note": "nadir で路面区間を取れず"}

    fit = _fit_parallel(rows, lefts, rights)
    focal = fov_px(size, fov_deg)
    width_m = float(fit["width_px"]) * camera_height_m / focal
    sample_span = size * (ROW_RANGE_END_RATIO - ROW_RANGE_START_RATIO)
    coverage = float(rows.size) / sample_span
    # 残差が幅に対して大きい推定は信用しない。
    consistency = max(
        0.0,
        1.0
        - float(fit["residual_px"])
        / max(RESIDUAL_BASE_PX, float(fit["width_px"]) * RESIDUAL_WIDTH_RATIO),
    )
    confidence = max(0.0, min(1.0, coverage * consistency))
    if coverage < MIN_COVERAGE:
        confidence *= LOW_COVERAGE_CONF_SCALE
    return {
        "width_m": round(width_m, 2),
        "width_px": round(float(fit["width_px"]), 1),
        "road_angle_deg": round(math.degrees(math.atan(float(fit["slope"]))), 1),
        "residual_px": round(float(fit["residual_px"]), 1),
        "coverage": round(coverage, 2),
        "rows": int(fit["rows"]),
        "confidence": round(confidence, 2),
        "focal_px": round(focal, 1),
    }


def measure_equirect(
    equirect: np.ndarray,
    *,
    camera_height_m: float = 2.5,
    fov_deg: float = 120.0,
    size: int = 640,
    bridge_px: int = NADIR_BRIDGE_PX,
) -> dict[str, float | int | str | None]:
    """equirect から真下視点を描画して幅測定。"""
    image = render(equirect, yaw_deg=0.0, pitch_deg=90.0, fov_deg=fov_deg, size=size)
    return measure_image(
        image, camera_height_m=camera_height_m, fov_deg=fov_deg, bridge_px=bridge_px
    )


def merge_nadir(width: WidthResult, nadir: dict) -> WidthResult:
    """nadir の幅を前方推定に混ぜる。nadir の方が構造的に信頼できる。"""
    value = nadir.get("width_m")
    if not value:
        return {**width, "nadir": nadir}
    nadir_conf = float(nadir.get("confidence") or 0.0)
    geometry = width.get("width_m")
    if nadir_conf < MIN_NADIR_CONFIDENCE or not geometry:
        return {**width, "nadir": nadir}
    weight_nadir = NADIR_WEIGHT_SCALE * nadir_conf
    weight_geometry = max(GEOMETRY_MIN_WEIGHT, float(width.get("confidence") or 0.0)) * GEOMETRY_WEIGHT_SCALE
    fused = (float(value) * weight_nadir + float(geometry) * weight_geometry) / (
        weight_nadir + weight_geometry
    )
    # mad_px は回転探索時代の幅ばらつき名残。現在は残差pxの近似として扱う。
    uncertainty = max(
        UNCERTAINTY_MIN_RATIO * fused,
        MAD_UNCERTAINTY_SCALE * float(nadir.get("residual_px") or 0.0),
    )
    return {
        **width,
        "nadir": nadir,
        "geometry_width_m": geometry,
        "width_m": round(fused, 2),
        "uncertainty_m": round(uncertainty, 2),
        "confidence": round(
            max(
                0.0,
                min(
                    1.0,
                    NADIR_CONF_BLEND * nadir_conf
                    + (1.0 - NADIR_CONF_BLEND) * float(width.get("confidence") or 0.0),
                ),
            ),
            2,
        ),
        "method": "nadir+forward",
    }
