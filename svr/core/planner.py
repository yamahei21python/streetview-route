"""撮像計画。CONTRACT の U-planner 手順 1..8 を順序どおり実行する。

画像 fetch はしない。無料 metadata probe だけで可否を決め、URL は
URL 組み立て（課金なし）で済ませる。予算は「予約」だけを行う:
`guard.check_and_raise("image", estimated_images)` を 1 回。
`guard.record("image", n)` は実取得側（M3 capture unit）だけが呼ぶ。

plan cache（`plan_cache_key` / `load_plan` / `save_plan`）は入力だけで引く。
hit したら computeRoutes も probe も 1 回も叩かない。
`probe_cache=False` は plan cache も含めて読み書きしない（cache 無効の検証用）。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Protocol

from svr.core.errors import ConfigError
from svr.core.types import (
    DensityConfig,
    GeoMath,
    ImageParams,
    LegGeometry,
    Place,
    PlanResult,
    ProbeResult,
    RouteGeometry,
    RoutesClient,
    SamplePoint,
)

_EPS_M = 1e-3  # 同じ撮像点とみなす沿い距離差（mm オーダー）
_CACHE_DECIMALS = 5  # probe cache は 5 桁丸め座標で同一視する

SampleBuilder = Callable[[RouteGeometry, DensityConfig, GeoMath], list[SamplePoint]]


class BudgetGuard(Protocol):
    """画像リクエスト 1 枚単位の予算。probe は計数しない（無料）。

    `check_and_raise` は予約（使用量を増やさない）、`record` は実取得後の加算。
    planner は前者だけを呼ぶ。
    """

    def check_and_raise(self, kind: str = "image", n: int = 1) -> None: ...

    def record(self, kind: str = "image", n: int = 1) -> None: ...


class PlanStore(Protocol):
    """probe cache と計画保存。key 計算は store 側の責務。"""

    def load_probe(
        self, lat: float, lng: float, params: ImageParams
    ) -> ProbeResult | None: ...

    def save_probe(
        self, lat: float, lng: float, params: ImageParams, result: ProbeResult
    ) -> None: ...

    def plan_cache_key(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        traffic_model: str,
        density: DensityConfig,
        image_params: ImageParams,
    ) -> str: ...

    def save_plan(self, key: str, result: PlanResult) -> None: ...

    def load_plan(self, key: str) -> PlanResult | None: ...


def _default_sample_builder(
    route: RouteGeometry, density: DensityConfig, geo: GeoMath
) -> list[SamplePoint]:
    # 循環 import を避けるため呼び出し時にだけ sampler を解決する
    from svr.core.sampler import build_samples

    return build_samples(route, density, geo)


def _probe_key(lat: float, lng: float, params: ImageParams) -> tuple[float, float, int, str]:
    return (
        round(lat, _CACHE_DECIMALS),
        round(lng, _CACHE_DECIMALS),
        params.radius_m,
        params.source,
    )


class Planner:
    def __init__(
        self,
        routes: RoutesClient,
        geo: GeoMath,
        guard: BudgetGuard,
        store: PlanStore,
        config: dict,
        *,
        sample_builder: SampleBuilder | None = None,
    ) -> None:
        self._routes = routes
        self._geo = geo
        self._guard = guard
        self._store = store
        self._config = config
        self._sample_builder: SampleBuilder = sample_builder or _default_sample_builder

    # ---------------------------------------------------------------- 公開

    def plan(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        density: DensityConfig,
        image_params: ImageParams,
        probe_cache: bool = True,
    ) -> PlanResult:
        traffic_model = self._section("route").get("traffic_model")
        if not traffic_model:
            raise ConfigError("config.route.traffic_model が無い")

        # 0. plan cache。入力だけで引き、hit なら routes / probe を 1 回も叩かない。
        key: str | None = None
        if probe_cache:
            key = self._store.plan_cache_key(
                origin,
                destination,
                intermediates,
                travel_mode,
                traffic_model,
                density,
                image_params,
            )
            # 読み取り失敗は StorageError のまま上げる（黙って再生成しない）
            cached = self._store.load_plan(key)
            if cached is not None:
                return cached

        result = self._build_plan(
            origin,
            destination,
            intermediates,
            travel_mode,
            traffic_model,
            density,
            image_params,
            probe_cache=probe_cache,
        )

        # 生成後だけ保存。BudgetExceeded では保存しない（次回やり直せる）
        if key is not None:
            self._store.save_plan(key, result)
        return result

    def _build_plan(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        traffic_model: str,
        density: DensityConfig,
        image_params: ImageParams,
        *,
        probe_cache: bool,
    ) -> PlanResult:
        # 1. ルート取得
        route = self._routes.compute_route(
            origin, destination, intermediates, travel_mode, traffic_model
        )

        # 2. 初期サンプル
        samples = list(self._sample_builder(route, density, self._geo))
        self._normalize(samples)

        leg_ranges = self._leg_ranges(route)

        # 3. 無料 metadata probe（store cache + 同一計画内 memo）
        memo: dict[tuple[float, float, int, str], ProbeResult] = {}
        self._probe_new(samples, image_params, memo, probe_cache)

        # 5. 穴適応。穴のある leg だけ間隔を詰めて新しい点を probe する
        rounds_used = 0
        interval = density.interval_m
        covered = 0
        while True:
            holes = [s for s in samples if s.status == "hole"]
            if not holes:
                break
            if rounds_used >= density.hole_retry_rounds:
                break
            next_interval = max(density.min_interval_m, interval / 2.0)
            if next_interval >= interval - _EPS_M:
                # これ以上詰められない。無限ループにしない
                break
            interval = next_interval
            rounds_used += 1
            for leg_index in self._legs_with_holes(holes, leg_ranges):
                leg = route.legs[leg_index]
                start, end = leg_ranges[leg_index]
                new_points = self._resample_leg(
                    leg=leg,
                    leg_start=start,
                    leg_end=end,
                    interval=interval,
                    density=density,
                    image_params=image_params,
                    memo=memo,
                    probe_cache=probe_cache,
                    existing=samples,
                )
                samples.extend(new_points)
            self._normalize(samples)
            covered += self._drop_covered_holes(samples, image_params.radius_m)

        # 6. pano_id 重複除去（沿い距離で最初の 1 個を残す）
        duplicates = self._mark_duplicates(samples)

        # 7. 枚数見積り。ok だけが画像取得対象
        estimated = sum(1 for s in samples if s.status == "ok")
        holes = [s for s in samples if s.status == "hole"]
        warnings = self._build_warnings(
            holes=holes,
            duplicates=duplicates,
            interval=interval,
            density=density,
            rounds_used=rounds_used,
            estimated=estimated,
            covered=covered,
        )

        # 予算は「予約」1 回だけ。使用量は増やさない（dry-run）。
        if estimated > 0:
            self._guard.check_and_raise("image", estimated)

        self._attach_image_urls(samples, image_params)

        return PlanResult(
            route=route,
            samples=samples,
            density=density,
            rounds_used=rounds_used,
            estimated_images=estimated,
            dropped=len(samples) - estimated,
            warnings=warnings,
        )

    def _attach_image_urls(
        self, samples: Sequence[SamplePoint], params: ImageParams
    ) -> None:
        """ok 点に URL を載せる。**この地点で課金は発生しない**。

        `build_image_url` は文字列を組むだけ。課金は実際の取得時（M3 の
        capture unit）に起き、そこで `guard.record("image", n)` が呼ばれる。
        planner は record を呼ばない（dry-run で予算を減らさない）。
        """
        for sample in samples:
            if sample.status != "ok":
                continue
            sample.image_url = self._routes.build_image_url(sample, params)

    # ---------------------------------------------------------------- 設定

    def _section(self, name: str) -> dict:
        value = self._config.get(name)
        if not isinstance(value, dict):
            raise ConfigError(f"config.{name} が無いか dict でない")
        return value

    # ---------------------------------------------------------------- 幾何

    def _leg_ranges(self, route: RouteGeometry) -> list[tuple[float, float]]:
        ranges: list[tuple[float, float]] = []
        start = 0.0
        for leg in route.legs:
            cumulative = self._geo.cumulative_distances(leg.points)
            if not cumulative:
                raise ValueError("leg の points が空。距離を決められない")
            length = cumulative[-1]
            ranges.append((start, start + length))
            start += length
        return ranges

    def _legs_with_holes(
        self, holes: Sequence[SamplePoint], leg_ranges: Sequence[tuple[float, float]]
    ) -> list[int]:
        found: set[int] = set()
        for hole in holes:
            for index, (start, end) in enumerate(leg_ranges):
                if start - _EPS_M <= hole.distance_m <= end + _EPS_M:
                    found.add(index)
                    break
        return sorted(found)

    def _normalize(self, samples: list[SamplePoint]) -> None:
        samples.sort(key=lambda s: s.distance_m)
        for index, sample in enumerate(samples):
            sample.index = index

    # ---------------------------------------------------------------- probe

    def _probe_new(
        self,
        samples: Sequence[SamplePoint],
        params: ImageParams,
        memo: dict[tuple[float, float, int, str], ProbeResult],
        probe_cache: bool,
    ) -> None:
        for sample in samples:
            if sample.status != "pending":
                continue
            result = self._probe(sample.lat, sample.lng, params, memo, probe_cache)
            self._apply(sample, result, params)

    def _probe(
        self,
        lat: float,
        lng: float,
        params: ImageParams,
        memo: dict[tuple[float, float, int, str], ProbeResult],
        probe_cache: bool,
    ) -> ProbeResult:
        key = _probe_key(lat, lng, params)
        cached = memo.get(key)
        if cached is not None:
            return cached
        stored: ProbeResult | None = None
        if probe_cache:
            stored = self._store.load_probe(lat, lng, params)
        result = stored
        if result is None:
            result = self._routes.probe_image_availability(lat, lng, params)
            if probe_cache:
                self._store.save_probe(lat, lng, params, result)
        memo[key] = result
        return result

    def _apply(self, sample: SamplePoint, result: ProbeResult, params: ImageParams) -> None:
        sample.pano_id = result.pano_id
        sample.pano_lat = result.pano_lat
        sample.pano_lng = result.pano_lng
        sample.captured_date = result.captured_date

        if not result.found:
            sample.status = "hole"
            sample.offset_m = None
            sample.skip_reason = (
                "Street View のパノラマが見つからない"
                f"（metadata status={result.raw_status or 'found=False'}）"
            )
            return

        if result.pano_lat is None or result.pano_lng is None:
            sample.status = "hole"
            sample.offset_m = None
            sample.skip_reason = "パノラマ座標が無く撮像点との隔たりを確認できない"
            return

        offset = self._geo.distance_m(
            (sample.lat, sample.lng), (result.pano_lat, result.pano_lng)
        )
        sample.offset_m = offset
        if offset > params.radius_m:
            sample.status = "hole"
            sample.skip_reason = (
                f"パノラマ位置が撮像点から {offset:.1f} m 離れている"
                f"（上限 {params.radius_m} m を超過）"
            )
            return

        sample.status = "ok"
        sample.skip_reason = None

    # ---------------------------------------------------------------- 再サンプル

    def _resample_leg(
        self,
        *,
        leg: LegGeometry,
        leg_start: float,
        leg_end: float,
        interval: float,
        density: DensityConfig,
        image_params: ImageParams,
        memo: dict[tuple[float, float, int, str], ProbeResult],
        probe_cache: bool,
        existing: Sequence[SamplePoint],
    ) -> list[SamplePoint]:
        cumulative = self._geo.cumulative_distances(leg.points)
        if not cumulative:
            raise ValueError("leg の points が空。再サンプルできない")
        sub_route = RouteGeometry(
            legs=(leg,),
            travel_mode="",  # 幾何だけ使うので探索条件は不要
            total_distance_m=cumulative[-1],
            traffic_model="",
        )
        sub_density = replace(density, interval_m=interval)
        proposed = self._sample_builder(sub_route, sub_density, self._geo)

        existing_distances = [s.distance_m for s in existing]
        fresh: list[SamplePoint] = []
        for point in proposed:
            global_distance = point.distance_m + leg_start
            if global_distance > leg_end + _EPS_M:
                continue
            if any(abs(global_distance - d) <= _EPS_M for d in existing_distances):
                continue
            point.distance_m = global_distance
            point.status = "pending"
            point.skip_reason = None
            fresh.append(point)

        self._probe_new(fresh, image_params, memo, probe_cache)
        return fresh

    # ---------------------------------------------------------------- 穴の補完

    def _drop_covered_holes(self, samples: list[SamplePoint], radius_m: float) -> int:
        """再サンプル後に、近傍の ok 点でカバーできた穴を落とす。

        パノラマ自体が無い座標は残る。ここで消すのは
        「半径内に別の ok 撮像点がある」= そのパノラマで代替できる穴だけ。
        """
        ok_distances = [s.distance_m for s in samples if s.status == "ok"]
        if not ok_distances:
            return 0
        survivors: list[SamplePoint] = []
        covered = 0
        for sample in samples:
            if sample.status != "hole":
                survivors.append(sample)
                continue
            near = any(abs(d - sample.distance_m) <= radius_m for d in ok_distances)
            if near:
                covered += 1
                continue
            survivors.append(sample)
        if covered:
            samples[:] = survivors
        return covered

    # ---------------------------------------------------------------- 重複
    def _mark_duplicates(self, samples: Sequence[SamplePoint]) -> list[SamplePoint]:
        seen: dict[str, SamplePoint] = {}
        duplicates: list[SamplePoint] = []
        for sample in samples:
            if sample.status != "ok" or not sample.pano_id:
                continue
            first = seen.get(sample.pano_id)
            if first is None:
                seen[sample.pano_id] = sample
                continue
            sample.status = "duplicate"
            sample.skip_reason = (
                f"同じパノラマ {sample.pano_id} が {first.distance_m:.1f} m 地点で既に使われている"
            )
            duplicates.append(sample)
        return duplicates

    # ---------------------------------------------------------------- 警告

    def _build_warnings(
        self,
        *,
        holes: Sequence[SamplePoint],
        duplicates: Sequence[SamplePoint],
        interval: float,
        density: DensityConfig,
        rounds_used: int,
        estimated: int,
        covered: int,
    ) -> list[str]:
        warnings: list[str] = []
        if holes:
            warnings.append(
                f"穴が {len(holes)} 箇所残った"
                f"（間隔を {density.interval_m:.0f} m から {interval:.0f} m まで詰めて {rounds_used} 回再確認した）"
            )
        if interval < density.interval_m - _EPS_M and estimated < density.target_images:
            warnings.append(f"目標枚数に到達せず間隔を {interval:.0f} m にした")
        if covered:
            warnings.append(f"穴 {covered} 箇所は近傍の ok 撮影点で補完した")
        if duplicates:
            warnings.append(f"同じパノラマの重複が {len(duplicates)} 件あった")
        return warnings
