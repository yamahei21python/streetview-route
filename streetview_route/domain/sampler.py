"""撮像点の決定的サンプリング。docs/CONTRACT.md の U-sampler 手順 1..8 を順序どおり実装する。

ここは純粋計算のみ。probe・予算・重複除去（pano）は planner の仕事。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from streetview_route.domain.types import (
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
# 頂点ちょうどのサンプルは「入り側」の区間方位を使う（出り側は壁を向きやすい）。
_HEADING_BACKOFF_M = 0.5
# maneuver の近傍に interval を置くと、パノラマ撮影間隔（約10〜15 m）より近くなり
# 同じ pano_id を2回選ぶ。実測で毎回1件出ていたため、この距離以内は置かない。
_MANEUVER_CLEAR_M = 20.0
# 枚数指定を優先するときの探索下限（m）。min_interval_m では打ち切らない。
_SEARCH_FLOOR_M = 0.5

# カーブ密度。局所の方位変化（前後 ±window の2区間）で間隔を縮める。
_CURVE_WINDOW_M = 12.0
_CURVE_MEDIUM_DEG = 20.0
_CURVE_SHARP_DEG = 45.0
_CURVE_MEDIUM_FACTOR = 0.5
_CURVE_SHARP_FACTOR = 1.0 / 3.0

@dataclass
class _Candidate:
    """整列・間引き前の中間点。heading は退化時の局所方位フォールバック。"""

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
    interval = _choose_interval(plans, density, geo)

    # 1/2. maneuver は必ず、残りは interval で leg 内補間。
    candidates: list[_Candidate] = []
    for plan in plans:
        for d in plan.maneuver_distances:
            p, h = geo.point_at_distance(plan.points, plan.cumulative, d)
            candidates.append(_Candidate(plan.offset_m + d, p, h, "maneuver"))
        for d in _leg_positions(plan, interval, geo, density.curvature_adapt):
            p, h = geo.point_at_distance(plan.points, plan.cumulative, d)
            candidates.append(_Candidate(plan.offset_m + d, p, h, "interval"))

    # 1. 同一地点は 1 回だけ（leg 境界の重複 maneuver を潰す）。
    candidates = _dedupe(candidates)

    # 5. max_images はハード上限。interval 点だけ均等間引き。
    candidates = _thin(candidates, density.max_images)

    # 6. 沿い距離順。
    candidates.sort(key=lambda c: (c.distance_m, 0 if c.kind == "maneuver" else 1))

    # 7/8. heading と index、status は pending のまま。
    route_points, route_cumulative = _concat_legs(plans)
    return _finalize(candidates, geo, route_points, route_cumulative)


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
        if len(points) < 2:
            # heading も沿い距離も決まらない。0 方位に化かさず明示的に拒否する。
            raise ValueError("leg.points must have >= 2 points to define a heading")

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
        if length_m <= _DIST_EPS_M:
            # 全頂点が同一。point_at_distance が 0 方位を返し、黙って嘘をつく。
            raise ValueError("leg length must be > 0; polyline is degenerate")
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


def _local_turn_deg(plan: _LegPlan, distance_m: float, geo: GeoMath) -> float:
    """distance_m の前後 ±window の方位変化（0..180）。"""
    half = _CURVE_WINDOW_M
    start = max(0.0, distance_m - half)
    end = min(plan.length_m, distance_m + half)
    if end - start <= 1.0:
        return 0.0
    mid = (start + end) / 2.0
    p0, _ = geo.point_at_distance(plan.points, plan.cumulative, start)
    p1, _ = geo.point_at_distance(plan.points, plan.cumulative, mid)
    p2, _ = geo.point_at_distance(plan.points, plan.cumulative, end)
    h1 = geo.bearing_deg(p0, p1)
    h2 = geo.bearing_deg(p1, p2)
    diff = (h2 - h1 + 180.0) % 360.0 - 180.0
    return abs(diff)


def _curve_factor(plan: _LegPlan, distance_m: float, geo: GeoMath) -> float:
    turn = _local_turn_deg(plan, distance_m, geo)
    if turn >= _CURVE_SHARP_DEG:
        return _CURVE_SHARP_FACTOR
    if turn >= _CURVE_MEDIUM_DEG:
        return _CURVE_MEDIUM_FACTOR
    return 1.0


def _leg_positions(
    plan: _LegPlan,
    interval: float,
    geo: GeoMath,
    curvature_adapt: bool = False,
) -> list[float]:
    """leg 内の interval 点（leg 終端は含めないので境界を跨がない）。

    `curvature_adapt` のとき、曲がりが強い地点ほど次の間隔を短くする。
    直線は interval のまま。maneuver の近傍は重複するので置かない。
    """
    positions: list[float] = []
    limit = plan.length_m - _DIST_EPS_M
    d = 0.0
    while True:
        step = interval
        if curvature_adapt:
            step = interval * _curve_factor(plan, d, geo)
        d += step
        if d >= limit:
            break
        if not _near_any(d, plan.maneuver_distances, _MANEUVER_CLEAR_M):
            positions.append(d)
    return positions


def _choose_interval(
    plans: list[_LegPlan], density: DensityConfig, geo: GeoMath
) -> float:
    """target_images を超えない最小の間隔を選ぶ（下限 min_interval_m）。

    `target_images == 0` は「間隔指定モード」: interval_m をそのまま使う。
    """
    hi = max([_SEARCH_FLOOR_M] + [p.length_m for p in plans])
    target = density.target_images
    n_maneuver = _unique_maneuver_count(plans)

    if target <= 0:
        # 間隔指定を優先。min_interval_m でも切り上げない。
        return min(max(density.interval_m, _SEARCH_FLOOR_M), hi)

    # 枚数指定を優先。min_interval_m は探索の下限にしない。
    lo = _SEARCH_FLOOR_M

    def total(interval: float) -> int:
        return n_maneuver + sum(
            len(_leg_positions(p, interval, geo, density.curvature_adapt))
            for p in plans
        )

    if total(lo) <= target:
        # 最小間隔でも目標に届かない（maneuver が少ない等）。これ以上は詰めない。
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


def _even_pick(items: list[_Candidate], keep: int) -> list[_Candidate]:
    """距離順のまま等間隔に keep 個選ぶ。keep=1 は中央。"""
    if keep <= 0:
        return []
    if keep == 1:
        return [items[len(items) // 2]]
    if keep >= len(items):
        return list(items)
    last = len(items) - 1
    idxs = sorted({round(i * last / (keep - 1)) for i in range(keep)})
    return [items[i] for i in idxs]


def _thin(candidates: list[_Candidate], max_images: int) -> list[_Candidate]:
    """max_images はハード上限。maneuver も超えるなら間引く。"""
    if len(candidates) <= max_images:
        return candidates

    maneuvers = [c for c in candidates if c.kind == "maneuver"]
    intervals = [c for c in candidates if c.kind == "interval"]
    if len(maneuvers) >= max_images:
        return _even_pick(maneuvers, max_images)
    keep = max_images - len(maneuvers)
    if keep >= len(intervals):
        return candidates
    return maneuvers + _even_pick(intervals, keep)


def _concat_legs(plans: list[_LegPlan]) -> tuple[list[Point], list[float]]:
    """leg を 1 本の polyline に連結する（leg 境界の重複頂点は 1 つに）。

    heading の中心差分を leg 境界で切らないため。累積距離は各 leg の
    `offset_m + cumulative` で作る（candidate の distance_m と同じ基準）。
    """
    points: list[Point] = []
    cumulative: list[float] = []
    for plan in plans:
        start = 0
        # 境界の連続重複（同じ頂点が 2 個以上）も全部落とす。
        while points and start < len(plan.points) and (
            _hypot_deg(points[-1], plan.points[start]) < _DIST_EPS_M
        ):
            start += 1
        for i in range(start, len(plan.points)):
            points.append(plan.points[i])
            cumulative.append(plan.offset_m + plan.cumulative[i])
    return points, cumulative


def _finalize(
    candidates: list[_Candidate],
    geo: GeoMath,
    route_points: list[Point],
    route_cumulative: list[float],
) -> list[SamplePoint]:
    samples: list[SamplePoint] = []
    total = route_cumulative[-1] if route_cumulative else 0.0
    for i, cand in enumerate(candidates):
        heading = _tangent_heading(cand, geo, route_points, route_cumulative, total)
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


def _tangent_heading(
    cand: _Candidate,
    geo: GeoMath,
    route_points: list[Point],
    route_cumulative: list[float],
    total: float,
) -> float:
    """その地点を含む polyline 区間の方位（局所接線）。

    前後 ±15m の中心差分は、急カーブで入りと出りを平均して建物側を向く。
    道路に沿わせるため、区間そのものの向きを使う。曲がり角では
    入り側/出り側のどちらかを向く（壁を向かない）。
    """
    if len(route_points) < 2 or total <= 0.0:
        return cand.heading_deg
    distance = min(max(cand.distance_m - _HEADING_BACKOFF_M, 0.0), total)
    try:
        _point, heading = geo.point_at_distance(
            route_points, route_cumulative, distance
        )
        return heading
    except ValueError:
        # 退化した polyline（全点同一など）。0 に化かさず候補の方位を使う。
        return cand.heading_deg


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
