"""bev_geometry の共有ユーティリティ（runs / max1d / expand_row）の直接テスト。"""
from __future__ import annotations

import numpy as np
import pytest

from streetview_route.jobs.bev_geometry import Camera, expand_row, max1d, runs


def test_camera_focal_and_center() -> None:
    cam = Camera(width=640, height=640, fov_deg=90.0)
    assert cam.f == pytest.approx(320.0)
    assert cam.cx == pytest.approx(319.5)
    assert cam.cy == pytest.approx(319.5)


def test_runs_empty_and_contiguous() -> None:
    assert runs(np.zeros(5, dtype=bool)) == []
    mask = np.array([0, 1, 1, 0, 1], dtype=bool)
    # max_gap=0 は連続区間のみ
    assert runs(mask, max_gap=0) == [(1, 2), (4, 4)]
    # 既定 (max_gap=2) は 2px 以内の穴を詰める（後方互換）
    assert runs(mask) == [(1, 4)]


def test_runs_gap_threshold() -> None:
    mask = np.array([1, 0, 1], dtype=bool)
    assert runs(mask, max_gap=0) == [(0, 0), (2, 2)]
    assert runs(mask, max_gap=1) == [(0, 2)]


def test_max1d_window_max() -> None:
    values = np.array([1, 3, 2, 0], dtype=np.float32)
    assert np.allclose(max1d(values, 1), [3, 3, 3, 2])
    out = max1d(values, 0)
    assert out.dtype == np.float32
    assert np.allclose(out, values)


def test_expand_row_walks_to_close_region() -> None:
    row = np.zeros((9, 3), dtype=np.uint8)
    row[2:7] = 100
    model = np.array([100, 100, 100], dtype=np.float32)
    assert expand_row(row, model) == (2, 6)


def test_expand_row_bridges_small_gap_only() -> None:
    row = np.zeros((13, 3), dtype=np.uint8)
    row[2:11] = 100
    row[8:10] = 0  # 2px の穴（細い白線相当）
    model = np.array([100, 100, 100], dtype=np.float32)
    # 既定 bridge_px=8 なら穴を跨いで右端 10 まで伸びる
    assert expand_row(row, model) == (2, 10)
    # bridge_px=2 なら穴の手前 7 で止まる
    assert expand_row(row, model, bridge_px=2) == (2, 7)


def test_expand_row_none_when_model_absent() -> None:
    row = np.zeros((9, 3), dtype=np.uint8)
    model = np.array([100, 100, 100], dtype=np.float32)
    assert expand_row(row, model) is None
