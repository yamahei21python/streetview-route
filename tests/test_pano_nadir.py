"""パノラマ描画と nadir 幅測定のテスト（ネットワーク不要）。"""
from __future__ import annotations

import numpy as np
import pytest

from streetview_route.jobs.pano_view import render
from streetview_route.jobs.road_nadir import measure_image, merge_nadir
from streetview_route.providers.pano_tiles import fov_px, tile_grid


def test_tile_grid() -> None:
    assert tile_grid(1) == (2, 1)
    assert tile_grid(3) == (8, 4)


def test_render_nadir_samples_south_pole() -> None:
    equirect = np.zeros((256, 512, 3), dtype=np.uint8)
    equirect[:, :] = (0, 0, 255)
    equirect[-20:, :] = (255, 0, 0)  # 南極（真下）
    image = render(equirect, pitch_deg=90.0, fov_deg=120.0, size=128)
    centre = image[60:68, 60:68].reshape(-1, 3).mean(axis=0)
    assert centre[0] > 200 and centre[2] < 80


def test_measure_image_known_width() -> None:
    size = 640
    fov = 120.0
    band_px = 200.0
    image = np.zeros((size, size, 3), dtype=np.uint8)
    image[:, :] = (80, 120, 60)  # 植生
    left = int((size - band_px) / 2)
    image[:, left : left + int(band_px)] = (120, 120, 122)  # 路面
    result = measure_image(image, camera_height_m=2.5, fov_deg=fov)
    expected = band_px * 2.5 / fov_px(size, fov)
    assert result["width_m"] == pytest.approx(expected, rel=0.12)
    assert result["confidence"] > 0.5


def test_merge_nadir_prefers_nadir_when_confident() -> None:
    width = {"width_m": 10.0, "uncertainty_m": 3.0, "confidence": 0.2}
    nadir = {"width_m": 6.0, "confidence": 0.9, "mad_px": 5.0}
    merged = merge_nadir(width, nadir)
    assert merged["method"] == "nadir+forward"
    assert 6.0 <= merged["width_m"] < 10.0
    assert merged["geometry_width_m"] == 10.0


def test_merge_nadir_uses_residual_uncertainty() -> None:
    merged = merge_nadir(
        {"width_m": 10.0, "uncertainty_m": 0.1, "confidence": 0.2},
        {"width_m": 6.0, "confidence": 0.9, "residual_px": 8.0},
    )
    assert merged["uncertainty_m"] > 0.1


def test_merge_nadir_ignores_unreliable() -> None:
    width = {"width_m": 10.0, "confidence": 0.5}
    merged = merge_nadir(width, {"width_m": 3.0, "confidence": 0.1})
    assert merged["width_m"] == 10.0
