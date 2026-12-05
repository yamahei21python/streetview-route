"""U-planner のテスト。ネットワークなし。全依存は fake。"""
from __future__ import annotations

import math
from dataclasses import replace

import pytest

from streetview_route.domain.errors import BudgetExceeded, ConfigError, StorageError
from streetview_route.providers.base import ImageRef, PanoHit, ProviderError
from streetview_route.planning.planner import Planner
from streetview_route.providers.google_static import GoogleStaticSource
from streetview_route.domain.types import (
    DensityConfig,
    ImageParams,
    LegGeometry,
    Place,
    PlanResult,
    ProbeResult,
    RouteGeometry,
    SamplePoint,
)

M_PER_DEG = 111_320.0


def lng_of(x_m: float) -> float:
    return x_m / M_PER_DEG


def x_of(lng: float) -> float:
    return lng * M_PER_DEG


def pt(x_m: float) -> tuple[float, float]:
    return (0.0, lng_of(x_m))


def make_route(total_m: float = 600.0) -> RouteGeometry:
    leg = LegGeometry(points=(pt(0.0), pt(total_m)), distance_m=total_m, maneuver_points=(pt(0.0),))
    return RouteGeometry(
        legs=(leg,), travel_mode="WALK", total_distance_m=total_m, traffic_model="TRAFFIC_FREE"
    )


class FakeGeo:
    def decode_polyline(self, encoded: str) -> list[tuple[float, float]]:
        raise NotImplementedError

    def cumulative_distances(self, points):
        out = [0.0]
        for a, b in zip(points, points[1:]):
            out.append(out[-1] + self.distance_m(a, b))
        return out

    def distance_m(self, a, b) -> float:
        return math.hypot((a[0] - b[0]) * M_PER_DEG, (a[1] - b[1]) * M_PER_DEG)

    def bearing_deg(self, a, b) -> float:
        return 90.0

    def point_at_distance(self, points, cumulative, distance_m):
        if len(points) == 1:
            raise ValueError("1 点では heading が決まらない")
        d = max(cumulative[0], min(distance_m, cumulative[-1]))
        for i in range(len(cumulative) - 1):
            if cumulative[i] <= d <= cumulative[i + 1]:
                span = cumulative[i + 1] - cumulative[i]
                t = 0.0 if span == 0 else (d - cumulative[i]) / span
                lat = points[i][0] + (points[i + 1][0] - points[i][0]) * t
                lng = points[i][1] + (points[i + 1][1] - points[i][1]) * t
                return (lat, lng), 90.0
        return points[-1], 90.0


class FakeRoutes:
    def __init__(self, route: RouteGeometry, probe) -> None:
        self.route = route
        self._probe = probe
        self.probe_calls: list[tuple[float, float]] = []
        self.build_calls: list[str] = []
        self.compute_calls: list[dict] = []

    def compute_route(self, origin, destination, intermediates, travel_mode, traffic_model):
        self.compute_calls.append(
            {
                "origin": origin,
                "destination": destination,
                "intermediates": list(intermediates),
                "travel_mode": travel_mode,
                "traffic_model": traffic_model,
            }
        )
        return self.route

    def probe_image_availability(self, lat, lng, params: ImageParams) -> ProbeResult:
        self.probe_calls.append((round(lat, 7), round(lng, 7)))
        return self._probe(lat, lng)

    def build_image_url(self, sample: SamplePoint, params: ImageParams) -> str:
        self.build_calls.append(sample.pano_id or "")
        return f"https://example.test/{sample.pano_id}"


class FakeGuard:
    """R1-3: check_and_raise は予約（used を増やさない）。record は実取得時だけ。"""

    def __init__(self, limit: int | None = None) -> None:
        self.limit = limit
        self.used = 0
        self.records: list[tuple[str, int]] = []
        self.checks: list[tuple[str, int]] = []

    def check_and_raise(self, kind: str = "image", n: int = 1) -> None:
        self.checks.append((kind, n))
        if self.limit is not None and self.used + n > self.limit:
            raise BudgetExceeded(
                "予算超過", kind=kind, used=self.used, limit=self.limit, window="day"
            )

    def record(self, kind: str = "image", n: int = 1) -> None:
        self.used += n
        self.records.append((kind, n))


class FakeStore:
    def __init__(self) -> None:
        self.probes: dict[tuple, ProbeResult] = {}
        self.plans: dict[str, PlanResult] = {}
        self.get_calls = 0
        self.save_calls = 0
        self.plan_loads = 0
        self.plan_saves = 0

    @staticmethod
    def _key(lat: float, lng: float, params: ImageParams, provider_id: str = "google_static") -> tuple:
        return (provider_id, round(lat, 5), round(lng, 5), params.radius_m, params.source)

    def load_probe(self, lat, lng, params, *, provider_id="google_static"):
        self.get_calls += 1
        return self.probes.get(self._key(lat, lng, params, provider_id))

    def save_probe(self, lat, lng, params, result, *, provider_id="google_static"):
        self.save_calls += 1
        self.probes[self._key(lat, lng, params, provider_id)] = result

    @staticmethod
    def plan_cache_key(
        origin,
        destination,
        intermediates,
        travel_mode,
        traffic_model,
        density,
        image_params,
        polyline_quality="HIGH_QUALITY",
        *,
        provider_id="google_static",
    ) -> str:
        # 実 store と同じ「入力だけ」で決める（pano_id・traffic_model は入れない）
        return repr(
            (
                origin,
                destination,
                tuple(intermediates),
                travel_mode,
                polyline_quality,
                provider_id,
                density,
                image_params,
            )
        )

    def save_plan(self, key, result):
        self.plan_saves += 1
        self.plans[key] = result

    def load_plan(self, key):
        self.plan_loads += 1
        return self.plans.get(key)


class BrokenPlanStore(FakeStore):
    """plan 読み取りだけ失敗する store。黙って再生成しないことの検証用。"""

    def load_plan(self, key):
        self.plan_loads += 1
        raise StorageError("plan cache を読めない")


def fake_samples(route: RouteGeometry, density: DensityConfig, geo: FakeGeo) -> list[SamplePoint]:
    """leg ごとに interval_m 間隔で点を作る（0 は maneuver）。"""
    out: list[SamplePoint] = []
    offset = 0.0
    for leg in route.legs:
        cumulative = geo.cumulative_distances(leg.points)
        length = cumulative[-1]
        distances = [0.0]
        d = density.interval_m
        while d < length - 1e-9:
            distances.append(d)
            d += density.interval_m
        for local in distances:
            (lat, lng), heading = geo.point_at_distance(leg.points, cumulative, local)
            out.append(
                SamplePoint(
                    index=-1,
                    distance_m=offset + local,
                    lat=lat,
                    lng=lng,
                    heading_deg=heading,
                    kind="maneuver" if local == 0.0 else "interval",
                )
            )
        offset += length
    out.sort(key=lambda s: s.distance_m)
    for i, s in enumerate(out):
        s.index = i
    return out


def half_offset_samples(
    route: RouteGeometry, density: DensityConfig, geo: FakeGeo
) -> list[SamplePoint]:
    """interval の半分だけずらした格子。間隔を詰めると前の点を踏まない。"""
    out: list[SamplePoint] = []
    offset = 0.0
    for leg in route.legs:
        cumulative = geo.cumulative_distances(leg.points)
        length = cumulative[-1]
        distances = [0.0]
        d = density.interval_m / 2.0
        while d < length - 1e-9:
            distances.append(d)
            d += density.interval_m
        for local in distances:
            (lat, lng), heading = geo.point_at_distance(leg.points, cumulative, local)
            out.append(
                SamplePoint(
                    index=-1,
                    distance_m=offset + local,
                    lat=lat,
                    lng=lng,
                    heading_deg=heading,
                    kind="maneuver" if local == 0.0 else "interval",
                )
            )
        offset += length
    out.sort(key=lambda s: s.distance_m)
    for i, s in enumerate(out):
        s.index = i
    return out


PARAMS = ImageParams()
DENSITY = DensityConfig(
    interval_m=100.0,
    target_images=6,
    min_interval_m=40.0,
    max_images=100,
    hole_retry_rounds=2,
)
CONFIG = {"route": {"traffic_model": "TRAFFIC_FREE"}}
ORIGIN = Place(label="A", lat=0.0, lng=0.0)
DEST = Place(label="B", lat=0.0, lng=1.0)


def probe_window(lat: float, lng: float) -> ProbeResult:
    """50 m 直近だけ欠測する細い穴。格子をずらすと当たらない。"""
    x = x_of(lng)
    if 45.0 <= x <= 55.0:
        return ProbeResult(found=False, raw_status="ZERO_RESULTS")
    nearest = round(x / 5.0) * 5.0
    return ProbeResult(
        found=True,
        pano_id=f"w{int(nearest)}",
        pano_lat=lat,
        pano_lng=lng_of(nearest),
        captured_date="2024-01",
        raw_status="OK",
    )


def probe_all_found(lat: float, lng: float) -> ProbeResult:
    nearest = round(x_of(lng) / 5.0) * 5.0
    return ProbeResult(
        found=True,
        pano_id=f"p{int(nearest)}",
        pano_lat=lat,
        pano_lng=lng_of(nearest),
        captured_date="2024-01",
        raw_status="OK",
    )


def probe_none(lat: float, lng: float) -> ProbeResult:
    return ProbeResult(found=False, raw_status="ZERO_RESULTS")


def probe_shared(lat: float, lng: float) -> ProbeResult:
    return ProbeResult(
        found=True, pano_id="shared", pano_lat=lat, pano_lng=lng, raw_status="OK"
    )


def probe_far(lat: float, lng: float) -> ProbeResult:
    return ProbeResult(
        found=True,
        pano_id=f"far{round(x_of(lng))}",
        pano_lat=lat,
        pano_lng=lng_of(x_of(lng) + 80.0),
        captured_date="2024-01",
        raw_status="OK",
    )


def build(
    probe,
    *,
    guard=None,
    store=None,
    route=None,
    sample_builder=fake_samples,
    config=None,
    image_source=None,
):
    routes = FakeRoutes(route or make_route(), probe)
    guard = guard or FakeGuard()
    store = store or FakeStore()
    planner = Planner(
        routes=routes,
        geo=FakeGeo(),
        guard=guard,
        store=store,
        config=config or CONFIG,
        sample_builder=sample_builder,
        image_source=image_source or GoogleStaticSource(routes),
    )
    return planner, routes, guard, store


# ---------------------------------------------------------------- 基本


def test_estimated_images_matches_target() -> None:
    planner, routes, guard, _ = build(probe_all_found)
    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    assert isinstance(result, PlanResult)
    assert len(result.samples) == 6
    assert result.estimated_images == 6
    assert result.estimated_images == DENSITY.target_images
    assert result.dropped == 0
    assert result.rounds_used == 0
    assert [s.index for s in result.samples] == list(range(6))
    assert all(s.status == "ok" for s in result.samples)
    assert all(s.image_url and s.image_url.startswith("https://example.test/") for s in result.samples)
    # R1-3: plan は予約だけ。record は実取得側の仕事
    assert guard.checks == [("image", 6)]
    assert guard.used == 0
    assert guard.records == []
    assert len(routes.build_calls) == 6
    assert routes.compute_calls[0]["traffic_model"] == "TRAFFIC_FREE"


def test_pano_id_duplicates_are_marked() -> None:
    planner, _, guard, _ = build(probe_shared)
    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    ok = [s for s in result.samples if s.status == "ok"]
    dup = [s for s in result.samples if s.status == "duplicate"]
    assert len(ok) == 1
    assert len(dup) == 5
    assert result.estimated_images == 1
    assert all(s.skip_reason for s in dup)
    assert all("shared" in (s.skip_reason or "") for s in dup)
    # 重複は取得対象外。予約は ok の 1 枚ぶんだけ
    assert guard.checks == [("image", 1)]
    assert guard.used == 0


def test_hole_by_offset_has_reason() -> None:
    planner, _, _, _ = build(probe_far)
    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    assert result.samples
    assert all(s.status == "hole" for s in result.samples)
    assert all(s.skip_reason and "離れている" in s.skip_reason for s in result.samples)
    assert result.estimated_images == 0


# ---------------------------------------------------------------- 穴適応


def test_hole_is_covered_by_one_retry() -> None:
    planner, routes, _, _ = build(probe_window, sample_builder=half_offset_samples)
    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    assert result.rounds_used == 1
    assert result.rounds_used <= DENSITY.hole_retry_rounds
    assert not [s for s in result.samples if s.status == "hole"]
    assert result.estimated_images == len(result.samples)
    assert any("穴が" in w for w in result.warnings) is False

    # 穴の両側に新しい ok 点が足されている
    ok_x = sorted(x_of(s.lng) for s in result.samples if s.status == "ok")
    assert any(25.0 <= x <= 45.0 for x in ok_x)
    assert any(55.0 <= x <= 75.0 for x in ok_x)

    # 新しい点だけを probe（既出座標を二度撃たない）
    assert len(routes.probe_calls) == len(set(routes.probe_calls))


def test_hole_retry_resamples_in_interval_mode() -> None:
    seen: list[DensityConfig] = []

    def builder(route, density, geo):
        seen.append(density)
        return half_offset_samples(route, density, geo)

    planner, _, _, _ = build(probe_window, sample_builder=builder)
    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    assert result.rounds_used == 1
    retry = seen[1]
    # 枚数指定のままだと sampler が interval を再計算して半減が効かない
    assert retry.target_images == 0
    assert retry.interval_m < DENSITY.interval_m


def test_hole_retry_is_capped_and_keeps_reasons() -> None:
    planner, routes, _, _ = build(probe_none)
    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    assert result.rounds_used == DENSITY.hole_retry_rounds
    assert all(s.status == "hole" for s in result.samples)
    assert all(s.skip_reason for s in result.samples)
    assert result.estimated_images == 0
    assert any("穴が" in w for w in result.warnings)
    assert len(routes.probe_calls) == len(set(routes.probe_calls))
    # 間隔が下限を割らない
    assert len(result.samples) > 6


def test_hole_without_pano_is_filled_by_nearby_pano() -> None:
    # 100 m 地点だけ ZERO_RESULTS。ルート沿い ±20 m にパノラマがあるので代替できる。
    def probe_gap(lat: float, lng: float) -> ProbeResult:
        x = x_of(lng)
        if 90.0 <= x <= 110.0:
            return ProbeResult(found=False, raw_status="ZERO_RESULTS")
        nearest = round(x / 5.0) * 5.0
        return ProbeResult(
            found=True,
            pano_id=f"g{int(nearest)}",
            pano_lat=lat,
            pano_lng=lng_of(nearest),
            captured_date="2024-01",
            raw_status="OK",
        )

    density = replace(DENSITY, hole_retry_rounds=0)
    planner, _, _, _ = build(probe_gap)
    result = planner.plan(ORIGIN, DEST, [], "WALK", density, PARAMS)

    assert not [s for s in result.samples if s.status == "hole"]
    filled = [s for s in result.samples if "代替" in (s.skip_reason or "")]
    assert len(filled) == 1
    assert filled[0].status == "ok"
    assert filled[0].pano_id
    assert filled[0].lat == pytest.approx(0.0)
    assert any("補完した" in w for w in result.warnings)


def test_hole_fallback_respects_max_offset() -> None:
    # パノラマが常に 80 m 離れている＝位置超過の穴。代替対象外なので穴のまま。
    planner, _, _, _ = build(probe_far)
    result = planner.plan(ORIGIN, DEST, [], "WALK", replace(DENSITY, hole_retry_rounds=0), PARAMS)

    assert all(s.status == "hole" for s in result.samples)


def test_rounds_never_exceed_limit() -> None:
    density = DensityConfig(
        interval_m=100.0,
        target_images=6,
        min_interval_m=10.0,
        max_images=100,
        hole_retry_rounds=1,
    )
    planner, _, _, _ = build(probe_none)
    result = planner.plan(ORIGIN, DEST, [], "WALK", density, PARAMS)
    assert result.rounds_used == 1


# ---------------------------------------------------------------- probe cache


def test_probe_cache_hit_across_plans() -> None:
    store = FakeStore()
    planner, routes, _, _ = build(probe_all_found, store=store)
    planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    first_calls = len(routes.probe_calls)
    assert first_calls == 6
    assert store.save_calls == 6
    assert store.plan_saves == 1

    planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    assert len(routes.probe_calls) == first_calls  # 2 回目は cache だけで済む
    assert store.get_calls > 0
    assert store.plan_loads >= 2


def test_probe_cache_can_be_disabled() -> None:
    store = FakeStore()
    planner, routes, _, _ = build(probe_all_found, store=store)
    planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS, probe_cache=False)
    calls_after_first = len(routes.probe_calls)
    planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS, probe_cache=False)
    assert len(routes.probe_calls) == calls_after_first * 2
    assert store.save_calls == 0
    assert store.plan_loads == 0
    assert store.plan_saves == 0


# ---------------------------------------------------------------- plan cache


def test_plan_cache_hit_skips_route_and_probe() -> None:
    store = FakeStore()
    planner, routes, _, _ = build(probe_all_found, store=store)

    first = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    assert len(routes.compute_calls) == 1
    probe_calls = len(routes.probe_calls)

    second = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    assert len(routes.compute_calls) == 1  # computeRoutes を撃たない
    assert len(routes.probe_calls) == probe_calls  # metadata も撃たない
    assert second.estimated_images == first.estimated_images
    assert [s.image_url for s in second.samples] == [s.image_url for s in first.samples]
    assert store.plan_saves == 1


def test_plan_cache_key_changes_with_density() -> None:
    store = FakeStore()
    planner, routes, _, _ = build(probe_all_found, store=store)
    planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    other = DensityConfig(
        interval_m=80.0,
        target_images=4,
        min_interval_m=40.0,
        max_images=100,
        hole_retry_rounds=2,
    )
    planner.plan(ORIGIN, DEST, [], "WALK", other, PARAMS)
    assert len(routes.compute_calls) == 2  # 別条件は cache miss
    assert store.plan_saves == 2


def test_plan_cache_shared_between_traffic_models() -> None:
    # B3: trafficModel は duration にだけ効く。key を分けると同じ route で 2 回課金になる
    store = FakeStore()
    planner_free, routes_free, _, _ = build(probe_all_found, store=store)
    first = planner_free.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    assert len(routes_free.compute_calls) == 1

    best_guess = {"route": {"traffic_model": "BEST_GUESS"}}
    planner_best, routes_best, _, _ = build(probe_all_found, store=store, config=best_guess)
    second = planner_best.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    assert routes_best.compute_calls == []  # 2 回目は plan cache だけで済む
    assert len(routes_best.probe_calls) == 0
    assert second.estimated_images == first.estimated_images


def test_walk_warns_traffic_model_has_no_effect() -> None:
    planner, _, _, _ = build(probe_all_found)
    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    warnings = [w for w in result.warnings if "trafficModel は効かない" in w]
    assert len(warnings) == 1
    assert "polyline は変わらない" in warnings[0]
    assert "TRAFFIC_FREE" in warnings[0]


def test_drive_has_no_traffic_model_warning() -> None:
    planner, _, _, _ = build(probe_all_found)
    result = planner.plan(ORIGIN, DEST, [], "DRIVE", DENSITY, PARAMS)

    assert not [w for w in result.warnings if "trafficModel は効かない" in w]


def test_plan_read_failure_propagates() -> None:
    store = BrokenPlanStore()
    planner, routes, _, _ = build(probe_all_found, store=store)
    with pytest.raises(StorageError):
        planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    # 黙って再生成しない
    assert routes.compute_calls == []
    assert routes.probe_calls == []
    assert store.plan_saves == 0


# ---------------------------------------------------------------- 予算


def test_budget_exceeded_propagates() -> None:
    guard = FakeGuard(limit=3)
    planner, _, _, _ = build(probe_all_found, guard=guard)
    with pytest.raises(BudgetExceeded) as excinfo:
        planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    # 予約で落ちる。estimated 6 枚ぶんを一度に要求する
    assert guard.checks == [("image", 6)]
    assert excinfo.value.limit == 3
    assert excinfo.value.used == 0
    assert guard.used == 0
    assert guard.records == []


def test_budget_exceeded_does_not_save_plan() -> None:
    store = FakeStore()
    planner, _, _, _ = build(probe_all_found, guard=FakeGuard(limit=0), store=store)
    with pytest.raises(BudgetExceeded):
        planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    assert store.plan_saves == 0
    assert store.plans == {}


def test_missing_traffic_model_raises_config_error() -> None:
    routes = FakeRoutes(make_route(), probe_all_found)
    planner = Planner(
        routes=routes,
        geo=FakeGeo(),
        guard=FakeGuard(),
        store=FakeStore(),
        config={},
        sample_builder=fake_samples,
    )
    with pytest.raises(ConfigError):
        planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)


# ---------------------------------------------------------------- provider の位置


class GoogleWebLikeSource:
    """google_web と同じ契約: pano 座標は metadata から来る（無いこともある）。"""

    provider_id = "google_web"
    license_id = "google-maps-tos"
    reports_pano_position = False

    def __init__(self, hit: PanoHit | None) -> None:
        self.hit = hit
        self.refs = 0
        self._calls = 0
        self.hits_seen: list[PanoHit | None] = []

    def plan_probes(self, route, points):
        if self.hit is None:
            return [None for _ in points]
        # 同じ panoid を返すと duplicate で落ちる。呼び出しごとに別 pano にする。
        hits = []
        for _point in points:
            hits.append(replace(self.hit, pano_id=f"{self.hit.pano_id}-{self._calls}"))
            self._calls += 1
        return hits

    def image_ref(self, point, hit, heading_deg):
        self.refs += 1
        self.hits_seen.append(hit)
        pano_id = hit.pano_id if hit is not None else point.pano_id
        return ImageRef(
            url=f"https://example.test/{pano_id}", provider_id=self.provider_id
        )

    def attribution_for(self, hit):
        return "Google Maps"

    def pricing_view(self):
        return {}


def test_metadata_position_enables_radius_check() -> None:
    # metadata が 80 m 先の pano を返した → radius 50 m を超えるので穴。
    hit = PanoHit(pano_id="p0", lat=0.0, lng=lng_of(80.0), captured_date="2022-10")
    planner, _, _, _ = build(probe_all_found, image_source=GoogleWebLikeSource(hit))

    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    first = result.samples[0]
    holes = [s for s in result.samples if s.status == "hole"]
    assert holes
    assert all("離れている" in (s.skip_reason or "") for s in holes)
    assert any(s.status == "ok" for s in result.samples)
    assert first.offset_m is not None


def test_missing_metadata_position_skips_radius_check() -> None:
    hit = PanoHit(pano_id="p0", lat=None, lng=None, captured_date=None)
    planner, _, _, _ = build(probe_all_found, image_source=GoogleWebLikeSource(hit))

    result = planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    assert result.samples
    assert all(s.status == "ok" for s in result.samples)
    assert all(s.offset_m is None for s in result.samples)
    assert all(s.captured_date is None for s in result.samples)


def test_probe_cache_hit_rebuilds_url_without_live_hit() -> None:
    # 2 run 目は別 Planner（_hits が空）。cache から pano_id を復元して URL を作る。
    store = FakeStore()
    first_src = GoogleWebLikeSource(PanoHit(pano_id="p", lat=None, lng=None))
    planner1, _, _, _ = build(probe_all_found, image_source=first_src, store=store)
    first = planner1.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    assert [s for s in first.samples if s.status == "ok"]
    # plan cache を外す（probe cache だけ効いた状態を作る）
    store.plans.clear()

    second_src = GoogleWebLikeSource(None)
    planner2, _, _, _ = build(probe_all_found, image_source=second_src, store=store)
    second = planner2.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)

    assert second_src.refs > 0
    assert all(hit is None for hit in second_src.hits_seen)
    ok = [s for s in second.samples if s.status == "ok"]
    assert ok
    assert all(s.pano_id for s in ok)
    assert all(s.image_url.endswith(f"/{s.pano_id}") for s in ok)


class BadProbeSource(GoogleWebLikeSource):
    def __init__(self, hits: list[PanoHit]) -> None:
        super().__init__(None)
        self._bad_hits = hits

    def plan_probes(self, route, points):
        return list(self._bad_hits)


@pytest.mark.parametrize("count", [0, 2])
def test_probe_count_mismatch_is_provider_error(count: int) -> None:
    hits = [PanoHit(pano_id=f"p{i}", lat=None, lng=None) for i in range(count)]
    store = FakeStore()
    planner, _, _, _ = build(
        probe_all_found, image_source=BadProbeSource(hits), store=store
    )

    with pytest.raises(ProviderError):
        planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)
    assert store.save_calls == 0  # 契約違反の応答を cache しない


def probe_grid12(lat: float, lng: float) -> ProbeResult:
    nearest = round(x_of(lng) / 12.0) * 12.0
    return ProbeResult(
        found=True,
        pano_id=f"p{int(nearest)}",
        pano_lat=lat,
        pano_lng=lng_of(nearest),
        captured_date="2024-01",
        raw_status="OK",
    )


def test_pano_sampling_snaps_and_has_no_duplicates() -> None:
    planner, _routes, _guard, _store = build(
        probe_grid12,
        config={"route": {"traffic_model": "TRAFFIC_FREE", "sampling": "pano"}},
    )
    result = planner.plan(
        ORIGIN,
        DEST,
        [],
        "WALK",
        DensityConfig(interval_m=50.0, target_images=10, max_images=50),
        ImageParams(radius_m=50),
        probe_cache=False,
    )
    ok = [s for s in result.samples if s.status == "ok"]
    assert 8 <= len(ok) <= 12
    assert len({s.pano_id for s in ok}) == len(ok)
    assert all(s.offset_m == 0.0 for s in ok)
    gaps = [ok[i + 1].distance_m - ok[i].distance_m for i in range(len(ok) - 1)]
    assert all(45.0 <= gap <= 60.0 for gap in gaps), gaps
