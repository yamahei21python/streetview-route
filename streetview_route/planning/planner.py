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
import copy
from dataclasses import replace
from typing import Protocol

from streetview_route.domain.errors import ConfigError
from streetview_route.domain.objective import ObjectiveWeights, score_samples
from streetview_route.planning.pano_march import MarchConfig, march
from streetview_route.planning.session import PlanningSession
from streetview_route.providers.base import ImageSource, PanoHit, ProviderError
from streetview_route.domain.types import (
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
    POLYLINE_QUALITY,
)

_EPS_M = 1e-3  # 同じ撮像点とみなす沿い距離差（mm オーダー）
# パノラマが無い撮像点を、ルート沿いの近傍点のパノラマで埋める探索。
_FALLBACK_STEP_M = 20.0
_FALLBACK_MAX_M = 100.0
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
        self, lat: float, lng: float, params: ImageParams, *, provider_id: str = "google_static"
    ) -> ProbeResult | None: ...

    def save_probe(
        self,
        lat: float,
        lng: float,
        params: ImageParams,
        result: ProbeResult,
        *,
        provider_id: str = "google_static",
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
        polyline_quality: str = POLYLINE_QUALITY,
        *,
        provider_id: str = "google_static",
    ) -> str: ...

    def save_plan(self, key: str, result: PlanResult) -> None: ...

    def load_plan(self, key: str) -> PlanResult | None: ...


def _default_sample_builder(
    route: RouteGeometry, density: DensityConfig, geo: GeoMath
) -> list[SamplePoint]:
    # 循環 import を避けるため呼び出し時にだけ sampler を解決する
    from streetview_route.domain.sampler import build_samples

    return build_samples(route, density, geo)


def _probe_key(lat: float, lng: float, params: ImageParams) -> tuple[float, float, int, str]:
    return (
        round(lat, _CACHE_DECIMALS),
        round(lng, _CACHE_DECIMALS),
        params.radius_m,
        params.source,
    )


def _probe_key_source(lat: float, lng: float) -> tuple[float, float]:
    """provider の hit を sample に戻すためのキー（params 非依存）。"""
    return (round(lat, 7), round(lng, 7))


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
        image_source: ImageSource | None = None,
    ) -> None:
        self._routes = routes
        self._geo = geo
        self._guard = guard
        self._store = store
        self._config = config
        self._sample_builder: SampleBuilder = sample_builder or _default_sample_builder
        # provider は composition root（apps/cli/plan.py 等）が必ず注入する。
        self._image_source = image_source
        # 注入された provider をそのまま使う。plan() で未注入を検出する。
        self._source: ImageSource | None = image_source
        self._route: RouteGeometry | None = None
        self._hits: dict[tuple[float, float], PanoHit | None] = {}
        # pano 基準サンプリングでは sample 座標が pano 実座標になるため、座標キーでは
        # hit を引けない。pano_id でも引けるようにする。
        self._hits_by_pano: dict[str, PanoHit] = {}
        self._budget_capped: tuple[int, int] | None = None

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

        # F: 予算残を上限に組み込む（interval 指定でも max_images は守る）。
        original_max = density.max_images
        density = self._cap_density(density)
        self._budget_capped = (
            (original_max, density.max_images)
            if density.max_images != original_max
            else None
        )

        if self._image_source is None:
            raise ConfigError(
                "image_source が未設定。provider の生成は composition root が行う"
            )
        # 1 run 1 provider。
        self._source = self._image_source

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
                POLYLINE_QUALITY,
                # metadata の有無で中身（captured_date/座標）が変わるため、
                # plan cache も probe cache と同じ tag で分ける。
                provider_id=self._probe_cache_provider_id(),
            )
            # 読み取り失敗は StorageError のまま上げる（黙って再生成しない）
            cached = self._store.load_plan(key)
            if cached is not None:
                return cached

        result = self._run_plan(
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

    def _run_plan(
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
        """段階を明示して plan を作る（ルート→サンプル→probe→穴→仕上げ）。

        各段は PlanningSession を受け取り、状態の持ち越しを 1 箇所に閉じ込める。
        """
        session = self._start_session(
            origin,
            destination,
            intermediates,
            travel_mode,
            traffic_model,
            density,
            image_params,
            probe_cache,
        )
        self._probe_session(session, probe_cache)
        self._recover_session(session, probe_cache)
        return self._finish_session(session, travel_mode, traffic_model)

    def _start_session(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        traffic_model: str,
        density: DensityConfig,
        image_params: ImageParams,
        probe_cache: bool,
    ) -> PlanningSession:
        """ルート取得と初期サンプル。pano 基準なら probe まで済ませる。"""
        route = self._routes.compute_route(
            origin, destination, intermediates, travel_mode, traffic_model
        )
        self.reset_for_route(route)
        mode = str(self._section("route").get("sampling") or "fixed")
        if mode == "pano":
            samples, holes = self._pano_march(route, density, image_params, probe_cache)
            if holes and samples:
                samples.append(
                    SamplePoint(
                        index=len(samples),
                        distance_m=samples[-1].distance_m,
                        lat=samples[-1].lat,
                        lng=samples[-1].lng,
                        heading_deg=samples[-1].heading_deg,
                        kind="interval",
                        status="hole",
                        skip_reason=f"パノラマが無い区間 {holes} 箇所",
                    )
                )
            self._normalize(samples)
            return PlanningSession(
                route=route,
                density=density,
                image_params=image_params,
                samples=samples,
                probed=True,
            )
        samples = list(self._sample_builder(route, density, self._geo))
        self._normalize(samples)
        return PlanningSession(
            route=route,
            density=density,
            image_params=image_params,
            samples=samples,
        )

    def _pano_march(
        self,
        route: RouteGeometry,
        density: DensityConfig,
        image_params: ImageParams,
        probe_cache: bool,
    ) -> tuple[list[SamplePoint], int]:
        """パノラマの実位置を辿り、間隔 D で採用する。"""
        points = [point for leg in route.legs for point in leg.points]
        if len(points) < 2:
            return [], 0
        cumulative = self._geo.cumulative_distances(points)
        total = float(cumulative[-1])
        if total <= 0:
            return [], 0

        def point_at(distance_m: float) -> tuple[float, float, float]:
            point, heading = self._geo.point_at_distance(points, cumulative, distance_m)
            return float(point[0]), float(point[1]), float(heading)

        def project(lat: float, lng: float) -> tuple[float, float]:
            return self._project_on_route(points, cumulative, lat, lng)

        memo: dict[tuple[float, float, int, str], ProbeResult] = {}

        def probe(lat: float, lng: float) -> ProbeResult:
            return self._probe(lat, lng, image_params, memo, probe_cache)

        target = density.target_images
        if target <= 0 and density.interval_m > 0:
            target = int(total // max(1.0, density.interval_m)) + 1
        # 枚数指定なら target から間隔を決める（interval_m は入力値で target と無関係）。
        interval = 0.0 if density.target_images > 0 else density.interval_m
        walked = march(
            point_at=point_at,
            probe=probe,
            project=project,
            config=MarchConfig(
                total_m=total,
                interval_m=interval,
                target_images=int(density.max_images if target > density.max_images else target),
                radius_m=image_params.radius_m,
            ),
        )
        samples: list[SamplePoint] = []
        for index, item in enumerate(walked.samples):
            if item.status != "ok":
                continue
            samples.append(
                SamplePoint(
                    index=index,
                    distance_m=item.along_m,
                    lat=item.lat,
                    lng=item.lng,
                    heading_deg=item.heading_deg,
                    kind="interval",
                    pano_id=item.pano_id,
                    pano_lat=item.pano_lat,
                    pano_lng=item.pano_lng,
                    offset_m=0.0,
                    captured_date=item.captured_date,
                    status="ok",
                )
            )
        return samples, walked.holes

    def _project_on_route(
        self,
        points: Sequence[tuple[float, float]],
        cumulative: Sequence[float],
        lat: float,
        lng: float,
    ) -> tuple[float, float]:
        """(ルートからの距離, 沿い距離)。局所平面近似で線分に投影する。"""
        import math

        lat0 = math.radians(points[0][0])
        mx = math.cos(lat0) * math.pi / 180 * 6371008.8
        my = math.pi / 180 * 6371008.8
        px, py = lng * mx, lat * my
        best_distance = math.inf
        best_along = 0.0
        for i in range(len(points) - 1):
            ax, ay = points[i][1] * mx, points[i][0] * my
            bx, by = points[i + 1][1] * mx, points[i + 1][0] * my
            dx, dy = bx - ax, by - ay
            length2 = dx * dx + dy * dy
            if length2 <= 1e-9:
                distance = math.hypot(px - ax, py - ay)
                t = 0.0
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
                distance = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if distance < best_distance:
                best_distance = distance
                best_along = cumulative[i] + t * (cumulative[i + 1] - cumulative[i])
        return best_distance, best_along

    def _probe_session(self, session: PlanningSession, probe_cache: bool) -> None:
        """無料 metadata probe（store cache + 同一計画内 memo）。"""
        if session.probed:
            return
        self._probe_new(session.samples, session.image_params, session.memo, probe_cache)

    def _recover_session(self, session: PlanningSession, probe_cache: bool) -> None:
        """穴の再サンプルと近傍 pano による補完。pano 基準では不要。"""
        if session.probed:
            return
        leg_ranges = self._leg_ranges(session.route)
        session.samples, session.interval_m, session.covered, session.rounds_used = (
            self._recover_holes(
                session.samples,
                route=session.route,
                leg_ranges=leg_ranges,
                density=session.density,
                image_params=session.image_params,
                memo=session.memo,
                probe_cache=probe_cache,
            )
        )
        session.filled = self._fallback_holes(
            session.samples,
            session.image_params,
            session.memo,
            probe_cache,
        )

    def _finish_session(
        self,
        session: PlanningSession,
        travel_mode: str,
        traffic_model: str,
    ) -> PlanResult:
        """重複除去・警告・予算予約・画像 URL。"""
        duplicates = self._mark_duplicates(session.samples)
        estimated = session.estimated_images
        warnings = self._build_warnings(
            holes=session.holes,
            duplicates=duplicates,
            interval=session.interval_m,
            density=session.density,
            rounds_used=session.rounds_used,
            estimated=estimated,
            covered=session.covered,
        )
        if self._budget_capped is not None and (
            # 枚数指定なら、目標枚数に届く上限は黙ってよい（実際に制限されない）
            session.density.target_images == 0
            or self._budget_capped[1] < session.density.target_images
        ):
            before, after = self._budget_capped
            warnings.append(
                f"予算残により撮像上限を {before} 枚から {after} 枚に制限した"
            )
        if session.filled:
            warnings.append(
                f"パノラマが無い穴 {session.filled} 箇所を近傍のパノラマで補完した"
            )
        if travel_mode != "DRIVE":
            # B3: WALK では trafficModel を送らないが、要求値は警告に残す。
            warnings.append(
                f"{travel_mode} では trafficModel は効かない。polyline は変わらない"
                f"（要求値 {traffic_model}）"
            )

        # 予算は「予約」1 回だけ。使用量は増やさない（dry-run）。
        if estimated > 0:
            self._guard.check_and_raise("image", estimated)

        self._attach_image_urls(session.samples)

        return PlanResult(
            route=session.route,
            samples=session.samples,
            density=session.density,
            rounds_used=session.rounds_used,
            estimated_images=estimated,
            dropped=len(session.samples) - estimated,
            warnings=warnings,
        )

    def reset_for_route(self, route: RouteGeometry) -> None:
        """shard 用: ルートを差し替え、前回の probe 結果を持ち越さない。

        内部状態 `_route` / `_hits` を外から直接書き換えると、同一 instance の
        使い回しで前の run の pano が混ざる。ここだけを入口にする。
        """
        self._route = route
        self._hits = {}
        self._hits_by_pano = {}

    def prepare(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        density: DensityConfig,
        image_params: ImageParams,
    ) -> tuple[RouteGeometry, list[SamplePoint]]:
        """ルート取得 + サンプル生成だけ（probe しない）。shard の plan job 用。"""
        traffic_model = self._section("route").get("traffic_model")
        if not traffic_model:
            raise ConfigError("config.route.traffic_model が無い")
        route = self._routes.compute_route(
            origin, destination, intermediates, travel_mode, traffic_model
        )
        self._route = route
        self._hits = {}
        self._hits_by_pano = {}
        samples = list(self._sample_builder(route, density, self._geo))
        self._normalize(samples)
        return route, samples

    def probe_samples(
        self,
        samples: Sequence[SamplePoint],
        image_params: ImageParams,
        probe_cache: bool = False,
    ) -> None:
        """渡された点だけ probe する（shard 用）。"""
        self._probe_new(samples, image_params, {}, probe_cache)

    def attach_image_urls(self, samples: Sequence[SamplePoint]) -> None:
        self._attach_image_urls(samples)

    def mark_duplicates(self, samples: Sequence[SamplePoint]) -> int:
        return self._mark_duplicates(samples)

    def _attach_image_urls(self, samples: Sequence[SamplePoint]) -> None:
        """ok 点に URL を載せる。**この地点で課金は発生しない**。

        provider の `image_ref` は文字列（Mapillary は embed URL も）を組むだけ。
        課金は実際の取得時（M3 の capture unit）に起き、そこで
        `guard.record("image", n)` が呼ばれる。planner は record を呼ばない。
        """
        for sample in samples:
            if sample.status != "ok":
                continue
            hit = self._hits.get(_probe_key_source(sample.lat, sample.lng))
            if hit is None and sample.pano_id:
                hit = self._hits_by_pano.get(sample.pano_id)
            if hit is not None and sample.pano_id and hit.pano_id != sample.pano_id:
                # probe 後に pano を差し替えた場合（駅構内 pano の除外など）は
                # probe 結果ではなく sample 側の pano を使う。
                hit = None
            ref = self._source.image_ref(sample, hit, sample.heading_deg)
            sample.image_url = ref.url

    # ---------------------------------------------------------------- 設定

    def _section(self, name: str) -> dict:
        value = self._config.get(name)
        if not isinstance(value, dict):
            raise ConfigError(f"config.{name} が無いか dict でない")
        return value

    def _cap_density(self, density: DensityConfig) -> DensityConfig:
        """予算残と max_images の小さい方で上限を切る（F の制約）。"""
        remaining = getattr(self._guard, "remaining", None)
        if not callable(remaining):
            return density
        month_rest, day_rest = remaining("image")
        # remaining() は (month_rest, day_rest)。厳しい方を使う。
        cap = min(density.max_images, month_rest, day_rest)
        if cap >= density.max_images:
            return density
        return replace(density, max_images=max(cap, 0))

    def _image_price_usd(self) -> float:
        pricing = self._config.get("pricing")
        if not isinstance(pricing, dict):
            return 0.0
        value = pricing.get("static_street_view_unit_usd")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        return max(float(value), 0.0)

    def _score(self, samples: Sequence[SamplePoint]) -> float:
        """重複・穴を判定したコピーで目的関数を評価する（元を汚さない）。"""
        rows = copy.deepcopy(list(samples))
        self._mark_duplicates(rows)
        return score_samples(
            rows,
            image_price_usd=self._image_price_usd(),
            weights=ObjectiveWeights.from_config(self._config),
        )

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
            stored = self._store.load_probe(
                lat, lng, params, provider_id=self._probe_cache_provider_id()
            )
        result = stored
        if result is None:
            result = self._probe_via_source(lat, lng)
            if probe_cache:
                self._store.save_probe(
                    lat,
                    lng,
                    params,
                    result,
                    provider_id=self._probe_cache_provider_id(),
                )
        memo[key] = result
        return result

    def _probe_cache_provider_id(self) -> str:
        """probe cache の識別子。provider が自己申告する tag を優先する。

        google_web は metadata の有無で結果の中身が変わるため、
        provider_id ではなく tag（key 有無を含む）で cache を分ける。
        """
        tag = getattr(self._source, "probe_cache_tag", None)
        if isinstance(tag, str) and tag:
            return tag
        return self._source.provider_id

    def _probe_via_source(self, lat: float, lng: float) -> ProbeResult:
        """provider 抽象へ probe を委譲する。判定ロジックはここでは変えない。"""
        hits = self._source.plan_probes(self._route, [(lat, lng)])
        if len(hits) != 1:
            # 1 点頼んで 0 件/複数件は provider の契約違反。穴にも cache にもしない。
            raise ProviderError(
                f"{self._source.provider_id}: probe の応答が 1 点分でない"
                f"（{len(hits)} 件）"
            )
        hit = hits[0]
        self._hits[_probe_key_source(lat, lng)] = hit
        if hit is not None and hit.pano_id:
            self._hits_by_pano[hit.pano_id] = hit
        if hit is None:
            raw_status = "found=False"
            status_lookup = getattr(self._source, "probe_status", None)
            if callable(status_lookup):
                raw_status = status_lookup(lat, lng) or raw_status
            return ProbeResult(found=False, raw_status=raw_status)
        return ProbeResult(
            found=True,
            pano_id=hit.pano_id or None,
            pano_lat=hit.lat,
            pano_lng=hit.lng,
            captured_date=hit.captured_date,
            copyright=hit.copyright,
            raw_status=hit.raw_status or "OK",
        )

    def _apply(self, sample: SamplePoint, result: ProbeResult, params: ImageParams) -> None:
        sample.pano_id = result.pano_id
        sample.pano_lat = result.pano_lat
        sample.pano_lng = result.pano_lng
        sample.captured_date = result.captured_date

        if not result.found:
            sample.status = "hole"
            sample.offset_m = None
            label = getattr(self._source, "hole_label", "Street View")
            sample.skip_reason = (
                f"{label} のパノラマが見つからない"
                f"（metadata status={result.raw_status or 'found=False'}）"
            )
            return

        if result.pano_lat is not None and result.pano_lng is not None:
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
        elif getattr(self._source, "reports_pano_position", True):
            sample.status = "hole"
            sample.offset_m = None
            sample.skip_reason = "パノラマ座標が無く撮像点との隔たりを確認できない"
            return
        else:
            # google_web で metadata が ZERO_RESULTS の pano（座標不明）。距離は検証しない。
            sample.offset_m = None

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
        # 穴を詰めるときは「この間隔で置く」を優先する。target_images を残すと
        # sampler が枚数合わせで interval を再計算し、半減が効かない。
        sub_density = replace(density, interval_m=interval, target_images=0)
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

    def _recover_holes(
        self,
        samples: list[SamplePoint],
        *,
        route: RouteGeometry,
        leg_ranges: Sequence[tuple[float, float]],
        density: DensityConfig,
        image_params: ImageParams,
        memo: dict[tuple[float, float, int, str], ProbeResult],
        probe_cache: bool,
    ) -> tuple[list[SamplePoint], float, int, int]:
        """穴のある leg だけ間隔を詰める。目的関数が悪化したら採用しない。

        返り値は (samples, 最終 interval, 近傍点で補完した穴数, 再試行回数)。
        """
        rounds_used = 0
        interval = density.interval_m
        covered = 0
        best_score = self._score(samples)
        while True:
            holes = [s for s in samples if s.status == "hole"]
            if not holes:
                break
            if rounds_used >= density.hole_retry_rounds:
                break
            # 指定を優先するため、再試行も min_interval_m で止めない。
            next_interval = max(0.5, interval / 2.0)
            if next_interval >= interval - _EPS_M:
                break
            before = copy.deepcopy(samples)
            covered_before = covered
            interval = next_interval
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
            new_score = self._score(samples)
            if new_score > best_score + 1e-12:
                # 詰めても総合で良くならない。元に戻して止める。
                samples = before
                covered = covered_before
                break
            best_score = new_score
            rounds_used += 1
        return samples, interval, covered, rounds_used

    def _fallback_holes(
        self,
        samples: Sequence[SamplePoint],
        params: ImageParams,
        memo: dict[tuple[float, float, int, str], ProbeResult],
        probe_cache: bool,
    ) -> int:
        """パノラマが見つからない穴を、ルート沿いの近傍点のパノラマで埋める。

        - 対象は「metadata が ZERO_RESULTS」の穴だけ。位置が離れすぎる穴（offset 超過）は
          パノラマ自体は存在するので対象外。
        - ルートに沿って ±20, 40, ... m と探し、最初に見つかった未使用 pano を使う。
        - 撮像点の座標・heading は変えない。offset_m と skip_reason に代替元を残す。
        """
        holes = [
            s
            for s in samples
            if s.status == "hole" and "見つからない" in (s.skip_reason or "")
        ]
        if not holes or self._route is None:
            return 0

        legs = list(self._route.legs)
        ranges = self._leg_ranges(self._route)
        used = {s.pano_id for s in samples if s.status == "ok" and s.pano_id}
        max_offset = params.radius_m * 2.0
        filled = 0
        steps = int(_FALLBACK_MAX_M // _FALLBACK_STEP_M)
        for hole in holes:
            leg_index = None
            for index, (start, end) in enumerate(ranges):
                if start - _EPS_M <= hole.distance_m <= end + _EPS_M:
                    leg_index = index
                    break
            if leg_index is None:
                continue
            leg = legs[leg_index]
            cumulative = self._geo.cumulative_distances(leg.points)
            length = cumulative[-1]
            local = hole.distance_m - ranges[leg_index][0]
            found: tuple[ProbeResult, float] | None = None
            for step in range(1, steps + 1):
                for sign in (-1.0, 1.0):
                    d = local + sign * step * _FALLBACK_STEP_M
                    if d < 0.0 or d > length:
                        continue
                    (lat, lng), _heading = self._geo.point_at_distance(
                        leg.points, cumulative, d
                    )
                    result = self._probe(lat, lng, params, memo, probe_cache)
                    if not result.found or not result.pano_id or result.pano_id in used:
                        continue
                    if result.pano_lat is None or result.pano_lng is None:
                        continue
                    offset = self._geo.distance_m(
                        (hole.lat, hole.lng), (result.pano_lat, result.pano_lng)
                    )
                    if offset > max_offset:
                        continue
                    found = (result, abs(d - local))
                    break
                if found is not None:
                    break
            if found is None:
                continue
            result, shift = found
            hole.status = "ok"
            hole.pano_id = result.pano_id
            hole.pano_lat = result.pano_lat
            hole.pano_lng = result.pano_lng
            hole.captured_date = result.captured_date
            hole.offset_m = None
            if result.pano_lat is not None and result.pano_lng is not None:
                hole.offset_m = self._geo.distance_m(
                    (hole.lat, hole.lng), (result.pano_lat, result.pano_lng)
                )
            hole.skip_reason = f"パノラマが無いためルート沿い {shift:.0f} m のパノラマで代替"
            used.add(result.pano_id)
            filled += 1
        return filled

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
