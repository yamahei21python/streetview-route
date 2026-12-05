"""SIM 方式の幅測定: セグメンテーションマスク＋スキャンライン＋無効スライス除去。

- 走査線（BEV の行）ごとに、中心を含む路面区間を取る
- 車両に触れる区間は捨てる
- 周囲の中央値より極端に広い区間（交差点・開口）は捨てる
残った区間の中央値を幅とする。

注意: 実データ（Cityscapes 零ショット）では前方ビュー版・パノラマ多数決版とも
現行パイプラインを超えなかった。既定では未使用（docs/ROAD-WIDTH.md 参照）。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from streetview_route.domain.types import Point
from streetview_route.jobs.road_cv import Camera

VEHICLE_LABELS = ("car", "truck", "bus", "train", "motorcycle", "bicycle")

Z_NEAR_M = 8.0
Z_FAR_M = 18.0
X_LIMIT_M = 9.0
RES_M = 0.05
MAX_WIDTH_RATIO = 1.5  # 周囲中央値の何倍まで許すか
LOCAL_WINDOW_ROWS = 40  # ±2m


@dataclass
class BevMask:
    mask: np.ndarray
    xs: np.ndarray
    zs: np.ndarray


def warp_mask(cam: Camera, mask: np.ndarray, *, res_m: float = RES_M, x_limit_m: float = 12.0) -> BevMask:
    """透視画像のマスクを BEV に最近傍で写す。"""
    xs = np.arange(-x_limit_m, x_limit_m + 1e-9, res_m)
    zs = np.arange(25.0, 3.0 - 1e-9, -res_m)
    grid_x, grid_z = np.meshgrid(xs, zs)
    u = np.rint(cam.cx + cam.f * grid_x / grid_z).astype(np.int64)
    v = np.rint(cam.cy + cam.f * cam.camera_height_m / grid_z).astype(np.int64)
    ok = (u >= 0) & (u < cam.width) & (v >= 0) & (v < cam.height)
    out = np.zeros(grid_x.shape, dtype=bool)
    out[ok] = mask[v[ok], u[ok]]
    return BevMask(mask=out, xs=xs, zs=zs)


def _runs(row: np.ndarray) -> list[tuple[int, int]]:
    index = np.where(row)[0]
    if index.size == 0:
        return []
    runs: list[tuple[int, int]] = []
    start = prev = int(index[0])
    for value in index[1:]:
        value = int(value)
        if value != prev + 1:
            runs.append((start, prev))
            start = value
        prev = value
    runs.append((start, prev))
    return runs


def measure_bev(
    road: BevMask,
    vehicle: BevMask | None,
    *,
    z_near_m: float = Z_NEAR_M,
    z_far_m: float = Z_FAR_M,
    x_limit_m: float = X_LIMIT_M,
    max_width_ratio: float = MAX_WIDTH_RATIO,
    local_window_rows: int = LOCAL_WINDOW_ROWS,
) -> dict:
    """スキャンライン幅。無効スライスを除いた中央値を返す。"""
    xs = road.xs
    center = int(np.argmin(np.abs(xs)))
    rows = np.where((road.zs >= z_near_m) & (road.zs <= z_far_m))[0]

    widths: dict[int, float] = {}
    for row in rows:
        line = road.mask[row]
        if not line[center]:
            continue
        run = next(
            ((a, b) for a, b in _runs(line) if a <= center <= b),
            None,
        )
        if run is None:
            continue
        left, right = run
        if xs[left] <= -x_limit_m or xs[right] >= x_limit_m:
            continue
        if vehicle is not None:
            lo = max(0, left - 2)
            hi = min(len(xs), right + 3)
            if vehicle.mask[row, lo:hi].any():
                continue
        widths[row] = float(xs[right] - xs[left])

    if not widths:
        return {"width_m": None, "rows": 0, "coverage": 0.0, "confidence": 0.0}

    ordered = sorted(widths)
    kept: list[float] = []
    for row in ordered:
        local = [widths[q] for q in ordered if abs(q - row) <= local_window_rows]
        median = float(np.median(local)) if local else widths[row]
        if widths[row] <= max_width_ratio * max(median, 0.5):
            kept.append(widths[row])

    if not kept:
        return {"width_m": None, "rows": 0, "coverage": 0.0, "confidence": 0.0}

    arr = np.asarray(kept, dtype=np.float64)
    median = float(np.median(arr))
    mad = float(np.median(np.abs(arr - median)))
    coverage = len(kept) / max(1, len(rows))
    confidence = max(
        0.0, min(1.0, (1.0 - mad / max(0.5, median * 0.3)) * min(1.0, coverage * 1.2))
    )
    return {
        "width_m": round(median, 2),
        "mad_m": round(mad, 2),
        "rows": len(kept),
        "dropped": len(ordered) - len(kept),
        "coverage": round(coverage, 2),
        "confidence": round(confidence, 2),
        "method": "sim_scanline",
    }
