"""SIM 方式（スキャンライン＋無効スライス除去）のテスト。"""
from __future__ import annotations

import numpy as np
import pytest

from streetview_route.experimental.road_sim import BevMask, measure_bev


def _bev(mask: np.ndarray):
    xs = np.arange(-12.0, 12.0 + 1e-9, 0.05)
    zs = np.arange(25.0, 3.0 - 1e-9, -0.05)
    return BevMask(mask=mask, xs=xs, zs=zs)


def _road_mask(width_m: float, widen_rows: tuple[int, int] | None = None, widen_m: float = 0.0):
    xs = np.arange(-12.0, 12.0 + 1e-9, 0.05)
    zs = np.arange(25.0, 3.0 - 1e-9, -0.05)
    mask = np.zeros((len(zs), len(xs)), dtype=bool)
    for row in range(len(zs)):
        half = width_m / 2
        if widen_rows and widen_rows[0] <= row <= widen_rows[1]:
            half = widen_m / 2
        mask[row, np.abs(xs) <= half] = True
    return _bev(mask)


def test_uniform_road_width() -> None:
    result = measure_bev(_road_mask(4.0), None)
    assert result["width_m"] == pytest.approx(4.0, abs=0.1)
    assert result["coverage"] > 0.9


def test_junction_widening_is_dropped() -> None:
    # 一部の行だけ 12m に広がる（交差点）。中央値は 4m のままになるはず。
    xs = np.arange(-12.0, 12.0 + 1e-9, 0.05)
    zs = np.arange(25.0, 3.0 - 1e-9, -0.05)
    mask = np.zeros((len(zs), len(xs)), dtype=bool)
    for row, z in enumerate(zs):
        half = 6.0 if 9.5 <= z <= 10.5 else 2.0
        mask[row, np.abs(xs) <= half] = True
    result = measure_bev(_bev(mask), None)
    assert result["width_m"] == pytest.approx(4.0, abs=0.1)
    assert result["dropped"] > 0


def test_vehicle_touching_slice_is_dropped() -> None:
    road = _road_mask(4.0)
    vehicle = _bev(np.zeros_like(road.mask))
    # 中央の行の右端に車両を置く
    rows = np.where((road.zs >= 10.0) & (road.zs <= 12.0))[0]
    xs = road.xs
    right = int(np.argmin(np.abs(xs - 1.0)))
    vehicle.mask[rows, right - 2 : right + 3] = True
    result = measure_bev(road, vehicle)
    assert result["width_m"] == pytest.approx(4.0, abs=0.1)
    # 車両に触れる行は測定対象から外れる（総行数より減る）
    assert result["rows"] < 200
