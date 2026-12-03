"""撮像点の決定的サンプリング。docs/CONTRACT.md の U-sampler 手順 1..8 を順序どおり実装する。

ここは純粋計算のみ。probe・予算・重複除去（pano）は planner の仕事。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from svr.core.types import (
    DensityConfig,
    GeoMath,
    LegGeometry,
    Point,
    RouteGeometry,
    SamplePoint,
)

# 同一視のしきい値。単位は度。
_DEDUPE_DEG = 1e-6
# maneuver 点を polyline 頂点へ対応付ける許容。step 境界は頂点上にある前提。
_MANEUVER_MATCH_DEG = 1e-4

_DIST_EPS_M = 1e-9
_BISECT_ITERS = 64


@dataclass
class _Candidate:
    """整列・間引き前の中間点。heading は最後の 1 点のフォールバック用。"""

    distance_m: float
    point: Point
    heading_deg: float
    kind: str


@dataclass
class _LegPlan:
    leg: LegGeometry
    points: tuple[Point, ...]
    cumulative: list[float]
    length_m: float
    offset_m: float
    maneuver_distances: list[float]


def build_samples(route: RouteGeometry, density: DensityConfig, geo: GeoMath) -> list[SamplePoint]:
    """ルート形状から撮像点を決定的に作る。順序は CONTRACT の 1..8。"""
    _validate(density)
    plans = _prepare(route, geo)
    if not plans:
        return []

    # 3/4. target_images に寄せる間隔を [min_interval_m, 最大 leg 長] から選ぶ。
    interval = _choose_interval(plans, density)

    # 1/2. maneuver は必ず、残りは interval で leg 内補間。
    candidates: list[_Candidate] = []
    for plan in plans:
        for d in plan.maneuver_distances:
            p, h = geo.point_at_distance(plan.points, plan.cumulative, d)
            candidates.append(_Candidate(plan.offset_m + d, p, h, "maneuver"))
        for d in _leg_positions(plan, interval):
            p, h = geo.point_at_distance(plan.points, plan.cumulative, d)
            candidates.append(_Candidate(plan.offset_m + d, p, h, "interval"))

    # 1. 同一地点は 1 回だけ（leg 境界の重複 maneuver を潰す）。
    candidates = _dedupe(candidates)

    # 5. max_images はハード上限。interval 点だけ均等間引き。
    candidates = _thin(candidates, density.max_images)

    # 6. 沿い距離順。
    candidates.sort(key=lambda c: (c.distance_m, 0 if c.kind == "maneuver" else 1))

    # 7/8. heading と index、status は pending のまま。
    return _finalize(candidates, geo)


# ------------------------------------------------------------------ 入力検証


def _validate(density: DensityConfig) -> None:
    if density.interval_m <= 0:
        raise ValueError(f"density.interval_m must be > 0 (got {density.interval_m})")
    if density.min_interval_m <= 0:
        raise ValueError(f"density.min_interval_m must be > 0 (got {density.min_interval_m})")
    if density.target_images < 0:
        raise ValueError(f"density.target_images must be >= 0 (got {density.target_images})")
    if density.max_images < 0:
        raise ValueError(f"density.max_images must be >= 0 (got {density.max_images})")


# ------------------------------------------------------------------ leg 準備


def _prepare(route: RouteGeometry, geo: GeoMath) -> list[_LegPlan]:
    plans: list[_LegPlan] = []
    offset = 0.0
    for leg in route.legs:
        points = tuple(leg.points)
        if not points:
            raise ValueError("leg.points is empty; geometry is invalid")

        cumulative = [float(x) for x in geo.cumulative_distances(points)]
        if len(cumulative) != len(points):
            raise ValueError(
                f"cumulative_distances length mismatch: {len(cumulative)} != {len(points)}"
            )
        for prev, cur in zip(cumulative, cumulative[1:]):
            if cur < prev:
                raise ValueError("cumulative_distances must be non-decreasing")

        lengths = [_match_vertex_distance(mp, points, cumulative) for mp in leg.maneuver_points]
        maneuver_distances = _unique_sorted(lengths, _DIST_EPS_M)

        length_m = cumulative[-1]
        plans.append(
            _LegPlan(
                leg=leg,
                points=points,
                cumulative=cumulative,
                length_m=length_m,
                offset_m=offset,
                maneuver_distances=maneuver_distances,
            )
        )
        offset += length_m
    return plans


def _match_vertex_distance(point: Point, points: tuple[Point, ...], cumulative: list[float]) -> float:
    """maneuver 点を polyline 頂点に一致させる。頂点に無ければ黙って動かさず落とす。"""
    best = min(range(len(points)), key=lambda i: _hypot_deg(points[i], point))
    if _hypot_deg(points[best], point) > _MANEUVER_MATCH_DEG:
        raise ValueError(f"maneuver point {point} is not on the leg polyline")
    return cumulative[best]


# ------------------------------------------------------------------ 間隔


def _leg_positions(plan: _LegPlan, interval: float) -> list[float]:
    """leg 内の interval 点（leg 終端は含めないので境界を跨がない）。"""
    positions: list[float] = []
    limit = plan.length_m - _DIST_EPS_M
    k = 1
    while True:
        d = interval * k
        if d >= limit:
            break
        if not _near_any(d, plan.maneuver_distances, _DIST_EPS_M):
            positions.append(d)
        k += 1
    return positions


def _choose_interval(plans: list[_LegPlan], density: DensityConfig) -> float:
    """target_images を超えない最小の間隔を選ぶ（下限 min_interval_m）。"""
    lo = density.min_interval_m
    hi = max([lo] + [p.length_m for p in plans])
    target = density.target_images
    n_maneuver = _unique_maneuver_count(plans)

    def total(interval: float) -> int:
        return n_maneuver + sum(len(_leg_positions(p, interval)) for p in plans)

    if total(lo) <= target:
        # 目標未満: 下限まで詰めて目標に寄せる（下限割れしない）。
        return lo
    if total(hi) <= target:
        # 目標超過: 下限超で目標を満たす最小間隔まで広げる。
        a, b = lo, hi
        for _ in range(_BISECT_ITERS):
            mid = (a + b) / 2.0
            if total(mid) <= target:
                b = mid
            else:
                a = mid
        return b
    # maneuver だけで目標超過。これ以上は広げられないので最大間隔を返す。
    return hi


def _unique_maneuver_count(plans: list[_LegPlan]) -> int:
    uniq: list[Point] = []
    for plan in plans:
        for mp in plan.leg.maneuver_points:
            if not _near_any_point(mp, uniq):
                uniq.append(mp)
    return len(uniq)


# ------------------------------------------------------------------ 後処理


def _dedupe(candidates: list[_Candidate]) -> list[_Candidate]:
    ordered = sorted(candidates, key=lambda c: (c.distance_m, 0 if c.kind == "maneuver" else 1))
    kept: list[_Candidate] = []
    for cand in ordered:
        if kept and _hypot_deg(kept[-1].point, cand.point) < _DEDUPE_DEG:
            # 同一地点は maneuver を優先（interval を間引く）。
            if kept[-1].kind == "interval" and cand.kind == "maneuver":
                kept[-1] = cand
            continue
        kept.append(cand)
    return kept


def _thin(candidates: list[_Candidate], max_images: int) -> list[_Candidate]:
    if len(candidates) <= max_images:
        return candidates

    maneuvers = [c for c in candidates if c.kind == "maneuver"]
    intervals = [c for c in candidates if c.kind == "interval"]
    keep = max(0, max_images - len(maneuvers))
    if keep >= len(intervals):
        return candidates
    if keep == 0:
        selected: list[_Candidate] = []
    elif keep == 1:
        selected = [intervals[len(intervals) // 2]]
    else:
        last = len(intervals) - 1
        idxs = sorted({round(i * last / (keep - 1)) for i in range(keep)})
        selected = [intervals[i] for i in idxs]
    return maneuvers + selected


def _finalize(candidates: list[_Candidate], geo: GeoMath) -> list[SamplePoint]:
    samples: list[SamplePoint] = []
    n = len(candidates)
    for i, cand in enumerate(candidates):
        if n == 1:
            heading = cand.heading_deg
        elif i < n - 1:
            heading = geo.bearing_deg(cand.point, candidates[i + 1].point)
        else:
            heading = geo.bearing_deg(candidates[i - 1].point, cand.point)
        samples.append(
            SamplePoint(
                index=i,
                distance_m=cand.distance_m,
                lat=cand.point[0],
                lng=cand.point[1],
                heading_deg=heading,
                kind=cand.kind,
            )
        )
    return samples


# ------------------------------------------------------------------ 小さな数学


def _hypot_deg(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _near_any(value: float, values: list[float], eps: float) -> bool:
    return any(abs(value - v) < eps for v in values)


def _near_any_point(point: Point, points: list[Point]) -> bool:
    return any(_hypot_deg(point, p) < _DEDUPE_DEG for p in points)


def _unique_sorted(values: list[float], eps: float) -> list[float]:
    out: list[float] = []
    for v in sorted(values):
        if not out or abs(v - out[-1]) >= eps:
            out.append(v)
    return out
