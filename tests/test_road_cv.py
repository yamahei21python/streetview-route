"""road_cv の幾何テスト。合成画像で既知の幅・クリアランスを復元できるか。"""
from __future__ import annotations

import math

import numpy as np
import pytest

from streetview_route.jobs.road_cv import (
    Camera,
    analyze,
    clearance_m,
    estimate_width,
    pixel_to_ground,
    to_bev,
)

CAM = Camera(width=640, height=640, fov_deg=90.0, camera_height_m=2.4)


def render(
    width_m: float,
    *,
    bridge: tuple[float, float, float, float] | None = None,
    edge_lines: bool = True,
    cam: Camera = CAM,
) -> np.ndarray:
    """道路（と任意の頭上構造物）を透視投影で描く。地面は逆射影で塗る。"""
    height, width = cam.height, cam.width
    v, u = np.mgrid[0:height, 0:width]
    x_dir = (u - cam.cx) / cam.f
    y_dir = -(v - cam.cy) / cam.f  # 上向き正、z=1 基準
    with np.errstate(divide="ignore", invalid="ignore"):
        z_ground = np.where(y_dir < 0, cam.camera_height_m / (-y_dir), np.inf)
    x_ground = x_dir * z_ground

    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:] = (96, 120, 72)  # 路外（緑）
    on_road = (y_dir < 0) & (np.abs(x_ground) <= width_m / 2)
    image[on_road] = (105, 105, 108)
    if edge_lines:
        line = on_road & (np.abs(np.abs(x_ground) - width_m / 2) < 0.06)
        image[line] = (235, 235, 235)
    image[y_dir >= 0] = (150, 180, 210)  # 空

    if bridge is not None:
        z_plane, clearance, half, thick = bridge
        y_at = cam.camera_height_m + z_plane * y_dir
        x_at = z_plane * x_dir
        face = (
            (y_at >= clearance)
            & (y_at <= clearance + thick)
            & (np.abs(x_at) <= half)
        )
        posts = (np.abs(np.abs(x_at) - half) < 0.12) & (y_at >= 0) & (y_at < clearance)
        image[face] = (70, 70, 74)
        image[posts] = (70, 70, 74)
    return image


def test_pixel_ground_roundtrip() -> None:
    x, z = pixel_to_ground(CAM, [100.0, 320.0], [420.0, 500.0])
    u, v = CAM.cx + CAM.f * x / z, CAM.cy + CAM.f * CAM.camera_height_m / z
    np.testing.assert_allclose(u, [100.0, 320.0], atol=1e-6)
    np.testing.assert_allclose(v, [420.0, 500.0], atol=1e-6)


def test_clearance_formula_exact() -> None:
    # 12m 先、クリアランス 3.6m の橋。下面と接地の画素行から逆算する。
    z, clearance, h = 12.0, 3.6, CAM.camera_height_m
    v_bottom = CAM.cy + CAM.f * (h - clearance) / z
    v_ground = CAM.cy + CAM.f * h / z
    assert clearance_m(CAM, v_bottom, v_ground) == pytest.approx(clearance, abs=1e-6)


@pytest.mark.parametrize("width_m", [4.0, 6.5, 3.2])
def test_width_from_synthetic_road(width_m: float) -> None:
    result = estimate_width(to_bev(CAM, render(width_m)))
    assert result["width_m"] is not None, result
    assert result["width_m"] == pytest.approx(width_m, abs=0.35)


def test_width_without_edge_lines() -> None:
    result = estimate_width(to_bev(CAM, render(5.0, edge_lines=False)))
    assert result["width_m"] is not None, result
    assert result["width_m"] == pytest.approx(5.0, abs=0.4)


def test_bridge_clearance_detected() -> None:
    image = render(5.0, bridge=(12.0, 3.6, 2.5, 0.6))
    result = analyze(CAM, image)
    structures = result["overhead"]["structures"]
    assert structures, result["overhead"]
    best = min(
        (s["clearance_m"] for s in structures if s["clearance_m"] is not None),
        default=None,
    )
    assert best == pytest.approx(3.6, abs=0.6)


def test_open_road_has_no_structure() -> None:
    image = render(5.0)
    result = analyze(CAM, image)
    assert result["overhead"]["structures"] == []


def test_model_width_recovers_road() -> None:
    from streetview_route.jobs.road_cv import _model_width, to_bev

    bev = to_bev(CAM, render(6.0))
    rows = np.where((bev.zs >= 8) & (bev.zs <= 18))[0]
    result = _model_width(bev, bev.xs, rows, x_limit_m=9.0)
    assert result["width_m"] is not None
    assert result["width_m"] == pytest.approx(6.0, abs=0.6)


def test_aggregate_width_median_lines_mask() -> None:
    from streetview_route.jobs.road_cv import _aggregate_width

    available = [
        ("surface", {"width_m": 5.0, "mad_m": 0.1, "confidence": 0.8, "rows": 2}),
        ("model", {"width_m": 7.0, "mad_m": 0.1, "confidence": 0.8, "rows": 2}),
        ("edge_lines", {"width_m": 9.0, "mad_m": 0.1, "confidence": 0.8, "rows": 2}),
    ]
    assert _aggregate_width(available)["width_m"] == 7.0
    assert _aggregate_width(available, prefer="lines")["width_m"] == 9.0
    assert _aggregate_width(available, prefer="mask")["width_m"] == 6.0  # model/surface の中央値
    # 代表方式は選択方式に一致する
    assert _aggregate_width(available)["method"] == "model"
    assert _aggregate_width(available, prefer="lines")["method"] == "edge_lines"


def test_aggregate_width_returns_current_keys() -> None:
    from streetview_route.jobs.road_cv import _aggregate_width

    available = [
        ("model", {"width_m": 6.0, "mad_m": 0.2, "confidence": 0.9, "rows": 3}),
    ]
    assert set(_aggregate_width(available)) == {
        "width_m",
        "uncertainty_m",
        "width_class",
        "mad_m",
        "rows",
        "confidence",
        "method",
        "spread_m",
    }
