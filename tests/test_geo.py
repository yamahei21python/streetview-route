"""U-geo の検証。合成 polyline のみ、ネットワークなし。"""
from __future__ import annotations

import math

import pytest

from streetview_route.domain.geo import EARTH_RADIUS_M, GeoMathImpl
from streetview_route.domain.types import Point


# ---------------------------------------------------------------- 自前エンコーダ


def _encode_value(value: int) -> str:
    """zigzag + 5 bit chunk。"""
    v = ~(value << 1) if value < 0 else value << 1
    chunks: list[str] = []
    while v >= 0x20:
        chunks.append(chr((0x20 | (v & 0x1F)) + 63))
        v >>= 5
    chunks.append(chr(v + 63))
    return "".join(chunks)


def encode_polyline(points: list[Point]) -> str:
    out: list[str] = []
    prev_lat = 0
    prev_lng = 0
    for lat, lng in points:
        ilat = round(lat * 1e5)
        ilng = round(lng * 1e5)
        out.append(_encode_value(ilat - prev_lat))
        out.append(_encode_value(ilng - prev_lng))
        prev_lat = ilat
        prev_lng = ilng
    return "".join(out)


@pytest.fixture()
def geo() -> GeoMathImpl:
    return GeoMathImpl()


@pytest.fixture()
def straight() -> list[Point]:
    """緯度 0 の東西直線。約 1113 m。"""
    return [(0.0, 0.0), (0.0, 0.005), (0.0, 0.010)]


# ---------------------------------------------------------------- decode


def test_decode_known_google_sample(geo: GeoMathImpl) -> None:
    decoded = geo.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
    expected = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
    assert len(decoded) == len(expected)
    for got, want in zip(decoded, expected):
        assert got[0] == pytest.approx(want[0], abs=1e-9)
        assert got[1] == pytest.approx(want[1], abs=1e-9)


def test_decode_roundtrip_with_own_encoder(geo: GeoMathImpl) -> None:
    points: list[Point] = [
        (35.681236, 139.767125),
        (35.6815, 139.768),
        (35.6901, 139.7005),
        (34.965, 138.0),
        (-33.8688, 151.2093),
    ]
    decoded = geo.decode_polyline(encode_polyline(points))
    assert len(decoded) == len(points)
    for got, want in zip(decoded, points):
        assert got[0] == pytest.approx(want[0], abs=1e-5)
        assert got[1] == pytest.approx(want[1], abs=1e-5)


def test_decode_empty_is_empty(geo: GeoMathImpl) -> None:
    assert geo.decode_polyline("") == []


def test_decode_single_point(geo: GeoMathImpl) -> None:
    assert geo.decode_polyline(encode_polyline([(1.5, 2.5)])) == [(1.5, 2.5)]


@pytest.mark.parametrize("bad", ["!", "? ", "\x00\x00"])
def test_decode_invalid_raises_value_error(geo: GeoMathImpl, bad: str) -> None:
    with pytest.raises(ValueError):
        geo.decode_polyline(bad)


# ---------------------------------------------------------------- cumulative


def test_cumulative_starts_at_zero_length_matches(geo: GeoMathImpl, straight: list[Point]) -> None:
    cum = geo.cumulative_distances(straight)
    assert len(cum) == len(straight)
    assert cum[0] == 0.0
    assert cum[1] > 0.0
    assert cum[2] == pytest.approx(cum[1] * 2, rel=1e-6)


def test_cumulative_empty_and_single(geo: GeoMathImpl) -> None:
    assert geo.cumulative_distances([]) == []
    assert geo.cumulative_distances([(1.0, 2.0)]) == [0.0]


def test_cumulative_matches_sum_of_segments(geo: GeoMathImpl, straight: list[Point]) -> None:
    cum = geo.cumulative_distances(straight)
    total = geo.distance_m(straight[0], straight[1]) + geo.distance_m(straight[1], straight[2])
    assert cum[-1] == pytest.approx(total, rel=1e-12)


# ---------------------------------------------------------------- distance


def test_distance_one_degree_latitude(geo: GeoMathImpl) -> None:
    expected = math.pi / 180.0 * EARTH_RADIUS_M
    assert geo.distance_m((0.0, 0.0), (1.0, 0.0)) == pytest.approx(expected, rel=1e-9)


def test_distance_identical_is_zero(geo: GeoMathImpl) -> None:
    assert geo.distance_m((35.0, 139.0), (35.0, 139.0)) == 0.0


# ---------------------------------------------------------------- bearing


def test_bearing_cardinal_directions(geo: GeoMathImpl) -> None:
    assert geo.bearing_deg((0.0, 0.0), (0.0, 1.0)) == pytest.approx(90.0, abs=1e-9)
    assert geo.bearing_deg((1.0, 1.0), (0.0, 1.0)) == pytest.approx(180.0, abs=1e-9)
    assert geo.bearing_deg((0.0, 0.0), (0.0, -1.0)) == pytest.approx(270.0, abs=1e-9)
    assert geo.bearing_deg((0.0, 0.0), (1.0, 0.0)) == pytest.approx(0.0, abs=1e-9)


def test_bearing_normalized_range(geo: GeoMathImpl) -> None:
    for a, b in [((0.0, 0.0), (0.0, 1.0)), ((1.0, 1.0), (0.0, 1.0)), ((0.0, 0.0), (0.0, -1.0))]:
        deg = geo.bearing_deg(a, b)
        assert 0.0 <= deg < 360.0


def test_bearing_same_point_is_zero(geo: GeoMathImpl) -> None:
    assert geo.bearing_deg((1.0, 2.0), (1.0, 2.0)) == 0.0


# ---------------------------------------------------------------- point_at_distance


def test_point_at_distance_midpoint_heading_east(geo: GeoMathImpl, straight: list[Point]) -> None:
    cum = geo.cumulative_distances(straight)
    mid = cum[-1] / 2.0
    point, heading = geo.point_at_distance(straight, cum, mid)
    assert point[0] == pytest.approx(0.0, abs=1e-12)
    assert point[1] == pytest.approx(0.005, abs=1e-9)
    assert heading == pytest.approx(90.0, abs=1e-9)


def test_point_at_distance_quarter_within_first_segment(geo: GeoMathImpl, straight: list[Point]) -> None:
    cum = geo.cumulative_distances(straight)
    point, heading = geo.point_at_distance(straight, cum, cum[1] / 2.0)
    assert point[0] == pytest.approx(0.0, abs=1e-12)
    assert point[1] == pytest.approx(0.0025, abs=1e-9)
    assert heading == pytest.approx(90.0, abs=1e-9)


def test_point_at_distance_clamps_below_zero(geo: GeoMathImpl, straight: list[Point]) -> None:
    cum = geo.cumulative_distances(straight)
    point, heading = geo.point_at_distance(straight, cum, -500.0)
    assert point == straight[0]
    assert heading == pytest.approx(90.0, abs=1e-9)


def test_point_at_distance_clamps_above_total(geo: GeoMathImpl, straight: list[Point]) -> None:
    cum = geo.cumulative_distances(straight)
    point, heading = geo.point_at_distance(straight, cum, cum[-1] + 500.0)
    assert point == straight[-1]
    assert heading == pytest.approx(90.0, abs=1e-9)


def test_point_at_distance_exact_total(geo: GeoMathImpl, straight: list[Point]) -> None:
    cum = geo.cumulative_distances(straight)
    point, heading = geo.point_at_distance(straight, cum, cum[-1])
    assert point == straight[-1]
    assert heading == pytest.approx(90.0, abs=1e-9)


def test_point_at_distance_l_shape_heading_turns(geo: GeoMathImpl) -> None:
    # 東へ進み、途中で北へ曲がる
    points: list[Point] = [(0.0, 0.0), (0.0, 0.005), (0.005, 0.005)]
    cum = geo.cumulative_distances(points)

    _, heading_east = geo.point_at_distance(points, cum, cum[1] * 0.5)
    assert heading_east == pytest.approx(90.0, abs=1e-9)

    _, heading_north = geo.point_at_distance(points, cum, (cum[1] + cum[2]) / 2.0)
    assert heading_north == pytest.approx(0.0, abs=1e-9)


def test_point_at_distance_clamp_heading_uses_last_segment(geo: GeoMathImpl) -> None:
    points: list[Point] = [(0.0, 0.0), (0.0, 0.005), (0.005, 0.005)]
    cum = geo.cumulative_distances(points)
    _, heading = geo.point_at_distance(points, cum, cum[-1] + 10.0)
    assert heading == pytest.approx(0.0, abs=1e-9)


def test_point_at_distance_single_point_raises(geo: GeoMathImpl) -> None:
    with pytest.raises(ValueError):
        geo.point_at_distance([(1.0, 2.0)], [0.0], 0.0)


def test_point_at_distance_empty_raises(geo: GeoMathImpl) -> None:
    with pytest.raises(ValueError):
        geo.point_at_distance([], [], 0.0)


def test_point_at_distance_length_mismatch_raises(geo: GeoMathImpl, straight: list[Point]) -> None:
    with pytest.raises(ValueError):
        geo.point_at_distance(straight, [0.0], 0.0)


def test_point_at_distance_duplicate_points_do_not_crash(geo: GeoMathImpl) -> None:
    points: list[Point] = [(0.0, 0.0), (0.0, 0.0), (0.0, 0.005)]
    cum = geo.cumulative_distances(points)
    point, heading = geo.point_at_distance(points, cum, 0.0)
    assert point == (0.0, 0.0)
    assert heading == pytest.approx(90.0, abs=1e-9)
