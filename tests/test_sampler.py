"""U-sampler のテスト。ネットワーク・実 geo には触れず、平面近似の fake を注入する。"""
from __future__ import annotations

import math

import pytest

from svr.core.sampler import build_samples
from svr.core.types import DensityConfig, LegGeometry, RouteGeometry

M_PER_DEG = 111320.0


class FakeGeo:
    """平面近似の GeoMath。1 度 = 111320 m、lat/lng をそのまま平面座標として扱う。"""

    def decode_polyline(self, encoded: str):
        raise NotImplementedError("sampler does not decode")

    @staticmethod
    def _xy(p):
        return p[1] * M_PER_DEG, p[0] * M_PER_DEG  # (east, north)

    def distance_m(self, a, b) -> float:
        ax, ay = self._xy(a)
        bx, by = self._xy(b)
        return math.hypot(bx - ax, by - ay)

    def bearing_deg(self, a, b) -> float:
        ax, ay = self._xy(a)
        bx, by = self._xy(b)
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            raise ValueError("bearing undefined for identical points")
        return math.degrees(math.atan2(dx, dy)) % 360.0

    def cumulative_distances(self, points):
        cumulative = [0.0]
        for a, b in zip(points, points[1:]):
            cumulative.append(cumulative[-1] + self.distance_m(a, b))
        return cumulative

    def _segment_heading(self, points, i):
        for j in range(i, len(points) - 1):
            if self.distance_m(points[j], points[j + 1]) > 0:
                return self.bearing_deg(points[j], points[j + 1])
        raise ValueError("no nonzero segment")

    def point_at_distance(self, points, cumulative, distance_m):
        if len(points) == 1:
            raise ValueError("cannot determine heading from a single point")
        total = cumulative[-1]
        if distance_m <= 0:
            return points[0], self._segment_heading(points, 0)
        if distance_m >= total:
            for i in range(len(points) - 2, -1, -1):
                if self.distance_m(points[i], points[i + 1]) > 0:
                    return points[-1], self.bearing_deg(points[i], points[i + 1])
            raise ValueError("no nonzero segment")
        for i in range(len(points) - 1):
            span = cumulative[i + 1] - cumulative[i]
            if cumulative[i] <= distance_m <= cumulative[i + 1] and span > 0:
                ratio = (distance_m - cumulative[i]) / span
                lat = points[i][0] + (points[i + 1][0] - points[i][0]) * ratio
                lng = points[i][1] + (points[i + 1][1] - points[i][1]) * ratio
                return (lat, lng), self.bearing_deg(points[i], points[i + 1])
        raise ValueError("distance outside cumulative range")


GEO = FakeGeo()


def make_leg(points, maneuvers=()):
    cumulative = GEO.cumulative_distances([tuple(p) for p in points])
    return LegGeometry(
        points=tuple(tuple(p) for p in points),
        distance_m=cumulative[-1],
        maneuver_points=tuple(tuple(p) for p in maneuvers),
    )


def make_route(legs):
    return RouteGeometry(
        legs=tuple(legs),
        travel_mode="WALK",
        total_distance_m=sum(leg.distance_m for leg in legs),
        traffic_model="TRAFFIC_FREE",
    )


def l_shape_route():
    leg1 = make_leg([(0.0, 0.0), (0.0, 0.005)], [(0.0, 0.0), (0.0, 0.005)])
    leg2 = make_leg([(0.0, 0.005), (0.005, 0.005)], [(0.0, 0.005), (0.005, 0.005)])
    return make_route([leg1, leg2])


def straight_route(lng_end, maneuvers=()):
    return make_route([make_leg([(0.0, 0.0), (0.0, lng_end)], maneuvers)])


def density(**overrides):
    base = dict(interval_m=100.0, target_images=20, min_interval_m=40.0, max_images=100)
    base.update(overrides)
    return DensityConfig(**base)


def gaps(samples):
    return [b.distance_m - a.distance_m for a, b in zip(samples, samples[1:])]


def count_near(samples, point, tol=1e-6):
    return sum(1 for s in samples if math.hypot(s.lat - point[0], s.lng - point[1]) < tol)


# ------------------------------------------------------------------ maneuver


def test_maneuver_points_always_included_and_unique():
    samples = build_samples(l_shape_route(), density(), GEO)

    corner = (0.0, 0.005)
    assert count_near(samples, corner) == 1
    assert count_near(samples, (0.0, 0.0)) == 1
    assert count_near(samples, (0.005, 0.005)) == 1

    maneuvers = [s for s in samples if s.kind == "maneuver"]
    assert {(s.lat, s.lng) for s in maneuvers} == {(0.0, 0.0), corner, (0.005, 0.005)}


def test_no_duplicate_sample_positions():
    samples = build_samples(l_shape_route(), density(), GEO)
    for i, a in enumerate(samples):
        for b in samples[i + 1 :]:
            assert math.hypot(a.lat - b.lat, a.lng - b.lng) >= 1e-6


# ------------------------------------------------------------------ leg 境界


def test_interval_points_do_not_cross_leg_boundaries():
    samples = build_samples(l_shape_route(), density(), GEO)
    for s in samples:
        if s.kind != "interval":
            continue
        on_leg1 = abs(s.lat) < 1e-9
        on_leg2 = abs(s.lng - 0.005) < 1e-9
        assert on_leg1 or on_leg2
    # 角の点は maneuver だけで、interval は置かない
    assert not any(
        s.kind == "interval" and abs(s.lat) < 1e-9 and abs(s.lng - 0.005) < 1e-9
        for s in samples
    )


# ------------------------------------------------------------------ 枚数制御


def test_widens_interval_when_over_target():
    route = straight_route(0.045)  # ~5009 m
    cfg = density(interval_m=100.0, target_images=10, min_interval_m=40.0, max_images=1000)
    samples = build_samples(route, cfg, GEO)

    assert 0 < len(samples) <= cfg.target_images
    assert all(s.kind == "interval" for s in samples)
    # 目標に寄せるため要求間隔より広げられている
    assert min(gaps(samples)) >= cfg.interval_m


def test_tightens_interval_down_to_min_when_under_target():
    route = straight_route(0.002695)  # ~300 m
    cfg = density(interval_m=100.0, target_images=20, min_interval_m=40.0, max_images=100)
    samples = build_samples(route, cfg, GEO)

    assert len(samples) < cfg.target_images
    assert all(s.kind == "interval" for s in samples)
    for gap in gaps(samples):
        assert gap == pytest.approx(cfg.min_interval_m, abs=1e-6)


def test_interval_never_below_min_interval():
    route = straight_route(0.045)
    cfg = density(interval_m=10.0, target_images=1000, min_interval_m=40.0, max_images=10000)
    samples = build_samples(route, cfg, GEO)
    assert min(gaps(samples)) >= cfg.min_interval_m - 1e-6


# ------------------------------------------------------------------ max_images


def test_max_images_thins_intervals_evenly():
    route = straight_route(0.02695)  # ~3000 m
    cfg = density(interval_m=100.0, target_images=1000, min_interval_m=40.0, max_images=8)
    samples = build_samples(route, cfg, GEO)

    assert len(samples) == cfg.max_images
    assert all(s.kind == "interval" for s in samples)
    g = gaps(samples)
    assert all(300.0 < gap < 600.0 for gap in g)
    assert max(g) - min(g) < 100.0


def test_max_images_keeps_maneuvers():
    route = straight_route(0.02695, maneuvers=[(0.0, 0.0), (0.0, 0.02695)])
    cfg = density(interval_m=100.0, target_images=1000, min_interval_m=40.0, max_images=5)
    samples = build_samples(route, cfg, GEO)

    assert len(samples) == cfg.max_images
    assert count_near(samples, (0.0, 0.0)) == 1
    assert count_near(samples, (0.0, 0.02695)) == 1
    assert sum(1 for s in samples if s.kind == "maneuver") == 2


# ------------------------------------------------------------------ 整列・heading・status


def test_sorted_by_along_distance_and_indexed():
    samples = build_samples(l_shape_route(), density(), GEO)
    assert [s.index for s in samples] == list(range(len(samples)))
    distances = [s.distance_m for s in samples]
    assert distances == sorted(distances)
    for a, b in zip(samples, samples[1:]):
        assert b.distance_m >= a.distance_m


def test_heading_points_to_next_sample_and_last_uses_previous():
    samples = build_samples(l_shape_route(), density(), GEO)
    assert len(samples) >= 2
    for i, s in enumerate(samples):
        if i < len(samples) - 1:
            nxt = samples[i + 1]
            expected = GEO.bearing_deg((s.lat, s.lng), (nxt.lat, nxt.lng))
        else:
            prev = samples[i - 1]
            expected = GEO.bearing_deg((prev.lat, prev.lng), (s.lat, s.lng))
        assert s.heading_deg == pytest.approx(expected, abs=1e-6)
        assert 0.0 <= s.heading_deg < 360.0


def test_straight_east_heading_is_ninety():
    route = straight_route(0.02)
    samples = build_samples(route, density(interval_m=40.0, target_images=1000), GEO)
    assert samples
    for s in samples:
        assert s.heading_deg == pytest.approx(90.0, abs=1e-9)


def test_all_status_pending():
    samples = build_samples(l_shape_route(), density(), GEO)
    assert samples
    assert all(s.status == "pending" for s in samples)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
