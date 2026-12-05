"""U-sampler のテスト。ネットワーク・実 geo には触れず、平面近似の fake を注入する。"""
from __future__ import annotations

import math

import pytest

from streetview_route.domain.sampler import build_samples
from streetview_route.domain.types import DensityConfig, LegGeometry, RouteGeometry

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


def test_target_images_wins_over_min_interval():
    # 枚数指定を優先する。300m / 20 枚 = 15m まで詰める（min_interval=40 でも）。
    route = straight_route(0.002695)  # ~300 m
    cfg = density(interval_m=100.0, target_images=20, min_interval_m=40.0, max_images=1000)
    samples = build_samples(route, cfg, GEO)

    assert len(samples) <= cfg.target_images
    assert all(s.kind == "interval" for s in samples)
    for gap in gaps(samples):
        assert 14.0 <= gap <= 15.0


def test_target_images_can_go_below_min_interval():
    route = straight_route(0.009)  # ~1000 m
    cfg = density(interval_m=100.0, target_images=200, min_interval_m=40.0, max_images=1000)
    samples = build_samples(route, cfg, GEO)
    assert len(samples) <= 200
    assert min(gaps(samples)) < cfg.min_interval_m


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


def test_heading_uses_local_segment_not_corner_bisector():
    # 前後 ±15m の平均だとコーナーで壁を向く。区間の向きを使う。
    samples = build_samples(l_shape_route(), density(), GEO)
    assert len(samples) >= 3

    corner = (0.0, 0.005)
    for s in samples:
        if (s.lat, s.lng) == corner:
            # コーナーは入り側（東 90°）を向く。45° の壁向きにしない。
            assert s.heading_deg == pytest.approx(90.0, abs=1e-6)
        elif s.lat == 0.0 and s.lng < corner[1]:
            # leg1 は東向き。弦と違い、コーナー手前でも 90° のまま。
            assert s.heading_deg == pytest.approx(90.0, abs=1e-6)
        elif s.lng == corner[1] and s.lat > corner[0]:
            # leg2 は北向き。
            assert s.heading_deg == pytest.approx(0.0, abs=1e-6)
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


# ------------------------------------------------------------------ 急カーブ（ヘアピン）


def hairpin_route(radius_m=20.0, straight_m=50.0, arc_step_deg=10.0):
    """北進 → 半径 radius の半円（時計回り）→ 南進 の U 字。"""
    pts_m = [(0.0, 0.0), (0.0, straight_m / 2), (0.0, straight_m)]
    cx, cy = radius_m, straight_m
    phi = 180.0
    while phi > 1e-9:
        phi -= arc_step_deg
        pts_m.append(
            (cx + radius_m * math.cos(math.radians(phi)),
             cy + radius_m * math.sin(math.radians(phi)))
        )
    pts_m += [(cx + radius_m, straight_m / 2), (cx + radius_m, 0.0)]
    points = [(y / M_PER_DEG, x / M_PER_DEG) for x, y in pts_m]
    return make_route([make_leg(points, [points[0], points[-1]])])


def hairpin_local_tangent(distance_m, radius_m=20.0, straight_m=50.0):
    """経路の弧長位置における理論方位（北=0, 東=90, 南=180）。"""
    arc_len = math.pi * radius_m
    if distance_m <= straight_m:
        return 0.0
    if distance_m >= straight_m + arc_len:
        return 180.0
    return math.degrees((distance_m - straight_m) / radius_m)


def test_heading_follows_tight_u_turn_local_tangent():
    radius, straight = 20.0, 50.0
    route = hairpin_route(radius, straight)
    cfg = density(interval_m=10.0, target_images=1000, min_interval_m=10.0, max_images=1000)
    samples = build_samples(route, cfg, GEO)

    arc_len = math.pi * radius
    arc_start, arc_end = straight, straight + arc_len
    # ±15m の中心差分が両側とも弧内に収まる点だけを評価する。
    inner = [s for s in samples if arc_start + 15.0 < s.distance_m < arc_end - 15.0]
    assert len(inner) >= 3

    for s in inner:
        expected = hairpin_local_tangent(s.distance_m, radius, straight)
        # polyline の区間方位は 10° 刻み。理論接線との差は最大 5° 程度。
        assert s.heading_deg == pytest.approx(expected, abs=6.0)

    # 曲がり中央（理論 90°）付近のサンプル。局所接線に ±2° で一致。
    mid = min(samples, key=lambda s: abs(s.distance_m - (arc_start + arc_len / 2.0)))
    assert abs(mid.distance_m - (arc_start + arc_len / 2.0)) <= 10.0
    assert mid.heading_deg == pytest.approx(
        hairpin_local_tangent(mid.distance_m, radius, straight), abs=6.0
    )

    # 弧の中盤で前後方向に単調に回る（右旋回なので増加）。
    headings = [s.heading_deg for s in inner]
    assert all(b >= a for a, b in zip(headings, headings[1:]))
    assert headings[-1] > headings[0]


def test_old_chord_heading_differs_widely_on_hairpin():
    # 旧方式 = 次サンプルへの弦。急カーブでは弦が大きくショートカットする。
    route = hairpin_route(20.0, 50.0)
    cfg = density(interval_m=40.0, target_images=4, min_interval_m=40.0, max_images=1000)
    samples = build_samples(route, cfg, GEO)
    assert len(samples) >= 3

    max_diff = 0.0
    for a, b in zip(samples, samples[1:]):
        old = GEO.bearing_deg((a.lat, a.lng), (b.lat, b.lng))
        diff = abs((old - a.heading_deg + 180.0) % 360.0 - 180.0)
        max_diff = max(max_diff, diff)

    assert max_diff > 30.0


# ------------------------------------------------------------------ 退化・境界


def test_short_straight_heading_clamps_at_ends():
    # 全長 < 2×15m でも落ちない。両端は clamp され、同じ 90° になる。
    route = straight_route(0.0001)  # 約 11 m
    cfg = density(interval_m=5.0, target_images=10, min_interval_m=1.0)
    samples = build_samples(route, cfg, GEO)

    assert len(samples) >= 2
    assert all(s.heading_deg == pytest.approx(90.0, abs=1e-6) for s in samples)


def test_single_point_leg_is_rejected():
    leg = make_leg([(0.0, 0.0)], [(0.0, 0.0)])

    with pytest.raises(ValueError, match=">= 2"):
        build_samples(make_route([leg]), density(), GEO)


def test_zero_length_leg_is_rejected():
    leg = make_leg([(0.0, 0.0), (0.0, 0.0)], [(0.0, 0.0)])

    with pytest.raises(ValueError, match="degenerate"):
        build_samples(make_route([leg]), density(), GEO)


def test_duplicate_boundary_vertices_keep_corner_heading():
    # leg 境界に同じ頂点が 2 個ずつあっても、連結は 1 点に潰れて入り側 90° のまま。
    leg1 = make_leg([(0.0, 0.0), (0.0, 0.005), (0.0, 0.005)], [(0.0, 0.0), (0.0, 0.005)])
    leg2 = make_leg([(0.0, 0.005), (0.0, 0.005), (0.005, 0.005)], [(0.0, 0.005), (0.005, 0.005)])

    samples = build_samples(make_route([leg1, leg2]), density(), GEO)

    corner = [s for s in samples if (s.lat, s.lng) == (0.0, 0.005)]
    assert corner
    assert all(s.heading_deg == pytest.approx(90.0, abs=1e-6) for s in corner)


# ------------------------------------------------------------------ 間隔指定 / カーブ


def test_interval_mode_ignores_target_images() -> None:
    route = straight_route(0.009)  # 約 1000 m
    samples = build_samples(
        route,
        density(interval_m=100.0, target_images=0, min_interval_m=40.0),
        GEO,
    )
    gaps_m = [round(g, 1) for g in gaps(samples)]
    assert gaps_m, "点が無い"
    assert max(gaps_m) <= 100.5
    assert min(gaps_m) >= 99.5


def test_curvature_adapt_densifies_only_the_corner() -> None:
    route = l_shape_route()  # 556 m 直進 + 556 m 直進（90°）
    samples = build_samples(
        route,
        density(
            interval_m=100.0,
            target_images=0,
            min_interval_m=10.0,
            curvature_adapt=True,
        ),
        GEO,
    )
    corner_m = route.legs[0].distance_m
    near_corner = [
        b.distance_m - a.distance_m
        for a, b in zip(samples, samples[1:])
        if abs(((a.distance_m + b.distance_m) / 2.0) - corner_m) <= 40.0
    ]
    far_from_corner = [
        b.distance_m - a.distance_m
        for a, b in zip(samples, samples[1:])
        if (a.distance_m + b.distance_m) / 2.0 < corner_m - 200.0
    ]
    assert near_corner, "コーナー付近に点が無い"
    assert far_from_corner, "直線部に点が無い"
    assert min(near_corner) < min(far_from_corner) - 20.0


def test_thin_keeps_hard_cap_even_with_many_maneuvers() -> None:
    from streetview_route.domain.sampler import _Candidate, _thin

    candidates = [
        _Candidate(distance_m=float(i * 10), point=(0.0, 0.0), heading_deg=0.0, kind="maneuver")
        for i in range(5)
    ]
    thinned = _thin(candidates, 3)
    assert len(thinned) == 3
    assert [c.distance_m for c in thinned] == [0.0, 20.0, 40.0]
