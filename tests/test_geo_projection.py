"""線分距離・ポリライン投影のテスト（domain.geo）。"""
from __future__ import annotations

import math

import pytest

from streetview_route.domain.geo import (
    point_segment_distance_m,
    project_on_polyline,
)

M_PER_DEG = 111_320.0


def test_point_on_segment_is_zero() -> None:
    a = (0.0, 0.0)
    b = (0.0, 0.002)
    assert point_segment_distance_m((0.0, 0.001), a, b) == pytest.approx(0.0, abs=0.01)


def test_perpendicular_distance() -> None:
    a = (0.0, 0.0)
    b = (0.0, 0.002)
    d = point_segment_distance_m((0.001, 0.001), a, b)
    assert d == pytest.approx(111.3, rel=0.01)


def test_projection_returns_along_distance() -> None:
    points = [(0.0, 0.0), (0.0, 0.003)]
    distance, along = project_on_polyline((0.0, 0.0015), points)
    assert distance == pytest.approx(0.0, abs=0.05)
    assert along == pytest.approx(0.0015 * M_PER_DEG, rel=0.01)


def test_projection_clamps_outside_segment() -> None:
    points = [(0.0, 0.0), (0.0, 0.001)]
    distance, along = project_on_polyline((0.0, 0.002), points)
    assert along == pytest.approx(0.001 * M_PER_DEG, rel=0.01)
    assert distance == pytest.approx(0.001 * M_PER_DEG, rel=0.01)


def test_origin_lat_scales_longitude_distance() -> None:
    """経度方向の距離は基準緯度で変わる（緯度方向は変わらない）。"""
    points = [(0.0, 0.0), (0.0, 0.001)]
    d1, _ = project_on_polyline((0.0, 0.0012), points, origin_lat=0.0)
    d2, _ = project_on_polyline((0.0, 0.0012), points, origin_lat=45.0)
    assert d1 > d2
    assert math.isclose(d1, 0.0002 * 111_320, rel_tol=0.05)
