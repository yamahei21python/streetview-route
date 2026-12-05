#!/usr/bin/env python3
"""plan.py — 撮像計画 CLI（parse → wire → run → print）。"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

# スクリプト単体実行時にリポジトリルートを path に通す（変更・削除禁止）

import httpx

from streetview_route.config import (
    PROVIDERS,
    budget_limits_from_config,
    density_from_config,
    image_params_from_config,
    load_config,
    pricing_from_config,
    provider_from_config,
    providers_from_config,
    route_from_config,
)
from streetview_route.infra.budget import BudgetGuard
from streetview_route.infra.env import read_env
from streetview_route.domain.errors import (
    BudgetExceeded,
    ConfigError,
    MissingKeyError,
    RouteError,
    StorageError,
    StreetViewError,
)
from streetview_route.planning.estimate import (
    FREE_CAPS_KEY,
    IMAGE_PRICE_KEY,
    build_estimate,
    render_summary,
)
from streetview_route.domain.geo import GeoMathImpl
from streetview_route.providers.base import ImageSource, ProviderError
from streetview_route.planning.planner import Planner
from streetview_route.infra.store import PlanStore
from streetview_route.domain.urls import strip_key
from streetview_route.domain.types import (
    DensityConfig,
    ImageParams,
    Place,
    PlanResult,
    ProbeResult,
    RouteGeometry,
    RoutesClient,
    SamplePoint,
)

from streetview_route.settings import Settings, find_project_root

if TYPE_CHECKING:
    from streetview_route.providers.streetview import StreetViewClientImpl

REPO_ROOT = find_project_root()
SETTINGS = Settings.load()
DEFAULT_CONFIG = SETTINGS.config_path
DEFAULT_OUT_ROOT = SETTINGS.out_root

TRAVEL_MODES: tuple[str, ...] = ("WALK", "DRIVE")
TIMEOUT_S = 30.0
SLUG_LIMIT = 40
SLUG_FALLBACK = "route"

_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_LAT_ABS_MAX = 90.0
_LNG_ABS_MAX = 180.0

ZERO_WARNING = "撮像対象 0: 画像取得対象の撮像点が無い（穴・重複で全て落ちた）"

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_USAGE = 2
EXIT_API = 3
EXIT_BUDGET = 4
EXIT_STORAGE = 5


class UsageError(Exception):
    """引数・地点文字列の誤り（usage を出さず 1 行で終了するため）。"""


class RouteCallCounter:
    """computeRoutes を実際に叩いた回数を数える委譲ラッパ。

    plan cache hit なら 0 のまま。見積の route_call は「呼んだ回数」であって
    「計画 1 件につき 1」ではない。
    """

    def __init__(self) -> None:
        self.calls = 0
        self._inner: RoutesClient | None = None

    def attach(self, inner: RoutesClient) -> "RouteCallCounter":
        self._inner = inner
        return self

    def _target(self) -> RoutesClient:
        if self._inner is None:
            raise RuntimeError("RouteCallCounter が attach されていない")
        return self._inner

    def compute_route(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        traffic_model: str,
    ) -> RouteGeometry:
        self.calls += 1
        return self._target().compute_route(
            origin, destination, intermediates, travel_mode, traffic_model
        )

    def probe_image_availability(
        self, lat: float, lng: float, params: ImageParams
    ) -> ProbeResult:
        return self._target().probe_image_availability(lat, lng, params)

    def build_image_url(self, sample: SamplePoint, params: ImageParams) -> str:
        return self._target().build_image_url(sample, params)


def parse_place(text: str) -> Place:
    raw = text
    trimmed = text.strip()
    if not trimmed:
        raise UsageError("地点が空")

    parts = [part.strip() for part in trimmed.split(",")]
    numeric = [_NUMBER_RE.match(part) is not None for part in parts]

    if len(parts) == 2 and numeric[0] and numeric[1]:
        lat = float(parts[0])
        lng = float(parts[1])
        if not (-_LAT_ABS_MAX <= lat <= _LAT_ABS_MAX) or not (
            -_LNG_ABS_MAX <= lng <= _LNG_ABS_MAX
        ):
            raise UsageError(
                f"地点の形式が不正: {raw}（緯度は ±90、経度は ±180 の範囲）"
            )
        return Place(label=trimmed, lat=lat, lng=lng)

    if sum(numeric) >= 2 or (len(parts) == 2 and (not parts[0] or not parts[1]) and any(numeric)):
        raise UsageError(f"地点の形式が不正: {raw}")

    return Place(label=trimmed, address=trimmed)


def _positive(value: float, name: str) -> float:
    number = float(value)
    if number <= 0:
        raise UsageError(f"{name} は正の値が要る: {value!r}")
    return number


def _positive_int(value: int, name: str) -> int:
    if int(value) < 1:
        raise UsageError(f"{name} は 1 以上が要る: {value!r}")
    return int(value)


def build_density(
    cfg: dict,
    *,
    interval_m: float | None = None,
    target_images: int | None = None,
    min_interval_m: float | None = None,
    max_images: int | None = None,
) -> DensityConfig:
    base = density_from_config(cfg)
    updates: dict[str, float | int] = {}
    if interval_m is not None:
        updates["interval_m"] = _positive(interval_m, "--interval")
    if target_images is not None:
        updates["target_images"] = _positive_int(target_images, "--target")
    if min_interval_m is not None:
        updates["min_interval_m"] = _positive(min_interval_m, "--min-interval")
    if max_images is not None:
        updates["max_images"] = _positive_int(max_images, "--max-images")
    return replace(base, **updates) if updates else base


def _cache_root(cfg: dict, out_dir: str | Path | None) -> Path:
    section = cfg.get("cache")
    if not isinstance(section, dict) or "backend_local" not in section:
        raise ConfigError("config.yaml に cache.backend_local が無い")
    raw = section["backend_local"]
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"config.yaml の cache.backend_local が文字列でない: {raw!r}")
    if out_dir is None:
        path = Path(raw)
        return path if path.is_absolute() else SETTINGS.root / path
    return Path(out_dir) / ".cache"


def _cache_backend(cfg: dict) -> str:
    """本番（`SVR_ENV=production|prod`）だけ Blob。ローカルは JSON。

    `cache.backend_prod` を読むが、環境変数が本番でなければ使わない
    （ローカルで誤って Blob へ書き、token 要求で plan が落ちるのを防ぐ）。
    """
    section = cfg.get("cache")
    if not isinstance(section, dict):
        raise ConfigError("config.yaml に cache 節が無い")
    backend = "local"
    if read_env("SVR_ENV") in ("production", "prod"):
        raw = section.get("backend_prod", "vercel_blob")
        if not isinstance(raw, str) or raw.strip() not in ("local", "vercel_blob"):
            raise ConfigError(f"config.yaml の cache.backend_prod が不正: {raw!r}")
        backend = raw.strip()
    return backend


def _state_path(raw: str) -> Path:
    """予算の台帳は 1 つ。相対パスはリポジトリルート基準。

    `SVR_BUDGET_STATE` があればそれを優先（Vercel の /tmp など書き込み可能な場所）。
    run ディレクトリ（timestamp 付き）基準にすると実行ごとに台帳が増え、
    日/月の上限が毎回 0 から始まる（黙って課金が通る）。
    """
    override = read_env("SVR_BUDGET_STATE")
    if override is not None:
        return Path(override)
    path = Path(raw)
    return path if path.is_absolute() else SETTINGS.root / path


def _wire(
    cfg: dict,
    *,
    transport: httpx.BaseTransport | None = None,
    out_dir: str | Path | None = None,
    route_counter: RouteCallCounter | None = None,
    provider: str | None = None,
    image_source: ImageSource | None = None,
) -> tuple[Planner, BudgetGuard, ImageSource]:
    # 重い具象 provider は composition root の配線時だけ解決する。
    from streetview_route.providers.routes import RoutesClientImpl
    from streetview_route.providers.streetview import StreetViewClientImpl

    geo = GeoMathImpl()
    providers = providers_from_config(cfg)
    image_params = image_params_from_config(cfg)
    selected = provider if provider is not None else provider_from_config(cfg)
    client = httpx.Client(transport=transport) if transport is not None else None
    key_env = providers["google_static"]["key_env"]
    max_waypoints = route_from_config(cfg)["max_waypoints"]
    streetview = StreetViewClientImpl(client=client, key_env=key_env, timeout_s=TIMEOUT_S)
    routes: RoutesClient = RoutesClientImpl(
        geo,
        client=client,
        key_env=key_env,
        timeout_s=TIMEOUT_S,
        streetview=streetview,
        max_intermediates=max_waypoints,
    )
    if route_counter is not None:
        routes = route_counter.attach(routes)
    if image_source is None:
        image_source = _build_source(
            cfg,
            providers,
            selected,
            client=client,
            streetview=streetview,
            image_params=image_params,
            out_dir=out_dir,
        )
    limits = budget_limits_from_config(cfg)
    guard = BudgetGuard(
        _state_path(limits["state_path"]),
        daily_limit=limits["images_per_day"],
        monthly_limit=limits["images_per_month"],
    )
    backend = _cache_backend(cfg)
    if backend == "vercel_blob":
        store = PlanStore(backend="vercel_blob")
    else:
        store = PlanStore(_cache_root(cfg, out_dir), backend="local")
    planner = Planner(routes, geo, guard, store, cfg, image_source=image_source)
    return planner, guard, image_source


def _build_source(
    cfg: dict,
    providers: dict,
    provider: str,
    *,
    client: httpx.Client | None,
    streetview: StreetViewClientImpl,
    image_params: ImageParams,
    out_dir: str | Path | None,
) -> ImageSource:
    if provider == "mapillary":
        # 具象 provider は使うときだけ import（P1: eager import を避ける）
        from streetview_route.providers.mapillary import MapillarySource

        settings = providers["mapillary"]
        index_path = _cache_root(cfg, out_dir) / "mapillary_attributions.json"
        # token は SVR_MAPILLARY_TOKEN だけ。無ければここで MissingKeyError（exit 2）
        return MapillarySource(
            client=client,
            max_match_m=settings["max_match_m"],
            min_quality_score=settings["min_quality_score"],
            prefer_pano=settings["prefer_pano"],
            max_bbox_splits=settings["max_bbox_splits"],
            attribution_index_path=index_path,
        )
    if provider == "google_web":
        from streetview_route.providers.google_web import GoogleWebSource

        settings = providers["google_web"]
        # key は参照しない。image_size の clamp 超過は ConfigError（exit 2）。
        return GoogleWebSource(
            client=client,
            image_size=image_params.size,
            fov=image_params.fov,
            pitch=image_params.pitch,
            settle_ms=settings["settle_ms"],
            probe_timeout_ms=settings["probe_timeout_ms"],
            blank_max_bytes=settings["blank_max_bytes"],
            # metadata（無料 SKU）で pano 座標・撮影日を補う。key は google_static と共通。
            key_env=providers["google_static"]["key_env"],
        )
    from streetview_route.providers.google_static import GoogleStaticSource

    return GoogleStaticSource(streetview, params=image_params)


def _select_provider(cfg: dict, override: str | None) -> str:
    configured = provider_from_config(cfg)
    chosen = configured if override is None else override
    if chosen not in PROVIDERS:
        raise UsageError(f"--provider は {'|'.join(PROVIDERS)}: {chosen!r}")
    return chosen


def _provider_pricing(pricing: dict, source: ImageSource) -> dict:
    """provider の pricing_view を config の単価に重ねる（0 を実測値として出す）。

    `free_month_caps` が None の provider（mapillary）は caps を落とす。
    """
    view = source.pricing_view() or {}
    unit = view.get("unit_usd")
    adjusted = pricing
    if isinstance(unit, dict) and unit.get("image") is not None:
        adjusted = dict(adjusted)
        adjusted[IMAGE_PRICE_KEY] = float(unit["image"])
    if "free_month_caps" in view and view["free_month_caps"] is None:
        adjusted = dict(adjusted)
        adjusted.pop(FREE_CAPS_KEY, None)
    return adjusted


def build_planner(
    cfg: dict,
    *,
    transport: httpx.BaseTransport | None = None,
    out_dir: str | Path | None = None,
) -> Planner:
    planner, _guard, _source = _wire(cfg, transport=transport, out_dir=out_dir)
    return planner


def slugify(*texts: str) -> str:
    joined = "-".join(text for text in texts if text)
    ascii_text = (
        unicodedata.normalize("NFKD", joined).encode("ascii", "ignore").decode("ascii")
    )
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", ascii_text).strip("-").lower()
    return cleaned[:SLUG_LIMIT].strip("-") or SLUG_FALLBACK


def default_out_path(
    origin: Place, destination: Place, *, now: datetime | None = None
) -> Path:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return DEFAULT_OUT_ROOT / slugify(origin.label, destination.label) / stamp / "plan.json"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise StorageError(f"plan.json を書けない: {path}: {exc}") from exc


def _write_route_geojson(out_path: Path, result: PlanResult) -> None:
    """閲覧用の正確なルート形状（GeoJSON）。plan.json のスキーマは変えない。

    map 用の別ファイル。無くても fetch/viewer は撮影点で代替できる。
    """
    coordinates = [
        [[lng, lat] for lat, lng in leg.points] for leg in result.route.legs
    ]
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "travel_mode": result.route.travel_mode,
                    "total_distance_m": result.route.total_distance_m,
                },
                "geometry": {"type": "MultiLineString", "coordinates": coordinates},
            }
        ],
    }
    path = out_path.with_suffix(".geojson")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise StorageError(f"route.geojson を書けない: {path}: {exc}") from exc


def _budget_section(guard: BudgetGuard, limits: dict) -> dict[str, int]:
    month_used, day_used = guard.used("image")
    month_rest, day_rest = guard.remaining("image")
    return {
        "images_per_day": limits["images_per_day"],
        "images_per_month": limits["images_per_month"],
        "used_day": day_used,
        "used_month": month_used,
        "remaining_day": day_rest,
        "remaining_month": month_rest,
    }


def _ensure_zero_warning(result: PlanResult) -> None:
    if result.estimated_images == 0 and not any("撮像対象 0" in str(w) for w in result.warnings):
        result.warnings.append(ZERO_WARNING)


def _run(
    args: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None,
    out_dir: str | Path | None,
    image_source: ImageSource | None = None,
) -> int:
    cfg = load_config(args.config)
    route_cfg = route_from_config(cfg)
    provider = _select_provider(cfg, args.provider)

    mode = args.mode if args.mode is not None else route_cfg["travel_mode_default"]
    if mode not in TRAVEL_MODES:
        raise UsageError(f"--mode は {'|'.join(TRAVEL_MODES)}: {mode!r}")

    origin = parse_place(args.origin)
    destination = parse_place(args.destination)
    waypoints = [parse_place(text) for text in (args.waypoint or [])]
    max_waypoints = route_cfg["max_waypoints"]
    if len(waypoints) > max_waypoints:
        raise UsageError(
            f"経由地が多すぎる: {len(waypoints)} 件 > 上限 {max_waypoints} 件"
            "（config.route.max_waypoints）"
        )

    density = build_density(
        cfg,
        interval_m=args.interval,
        target_images=args.target,
        min_interval_m=args.min_interval,
        max_images=args.max_images,
    )
    if args.density_mode == "interval":
        density = replace(density, target_images=0)
    image_params = image_params_from_config(cfg)
    pricing = pricing_from_config(cfg)
    limits = budget_limits_from_config(cfg)

    counter = RouteCallCounter()
    planner, guard, source = _wire(
        cfg,
        transport=transport,
        out_dir=out_dir,
        route_counter=counter,
        provider=provider,
        image_source=image_source,
    )
    try:
        result = planner.plan(
            origin,
            destination,
            waypoints,
            mode,
            density,
            image_params,
            probe_cache=not args.no_probe_cache,
        )

        _ensure_zero_warning(result)
        # usage は累計のみ。画像は今回取得していないので本次分を足さない（予約と実取得を混ぜない）
        usage = {"image": guard.used("image")[0], "route_call": counter.calls}
        pricing = _provider_pricing(pricing, source)
        view = source.pricing_view() or {}
        estimate = build_estimate(
            result,
            pricing,
            _budget_section(guard, limits),
            usage=usage,
            route_calls=counter.calls,
            attribution=source.attribution_for(None),
            attribution_note=getattr(source, "attribution_note", None),
            attribution_for_sample=getattr(source, "attribution_for_sample", None),
            cost_note=view.get("note"),
        )

        out_path = Path(args.out) if args.out else default_out_path(origin, destination)
        # fetch.py が manifest に正しい provider を書けるよう、計画時の provider を残す
        estimate["provider"] = provider
        # plan.json はローカルに残る。server key を平文で置かない（fetch が付け直す）。
        for row in estimate.get("samples") or []:
            row["image_url"] = strip_key(row.get("image_url"))
        _write_json(out_path, estimate)
        _write_route_geojson(out_path, result)
    finally:
        # google_web はブラウザと page を持つ。CLI 終了時に必ず閉じる。
        closer = getattr(source, "close", None)
        if callable(closer):
            closer()

    print(render_summary(estimate))
    print(f"plan.json: {out_path}", file=sys.stderr)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plan.py",
        description="撮像計画を作り plan.json に書く（画像は取得しない・課金なし）",
    )
    parser.add_argument(
        "--config", default=str(DEFAULT_CONFIG), metavar="PATH", help="config.yaml"
    )
    parser.add_argument(
        "--origin", required=True, metavar="PLACE", help='住所 or "lat,lng"'
    )
    parser.add_argument(
        "--destination", required=True, metavar="PLACE", help='住所 or "lat,lng"'
    )
    parser.add_argument(
        "--waypoint",
        action="append",
        default=[],
        metavar="PLACE",
        help='経由地（住所 or "lat,lng"）',
    )
    parser.add_argument(
        "--mode", default=None, metavar="WALK|DRIVE", help="WALK | DRIVE"
    )
    parser.add_argument("--interval", type=float, default=None, metavar="M")
    parser.add_argument("--target", type=int, default=None, metavar="N")
    parser.add_argument(
        "--density-mode",
        choices=("count", "interval"),
        default="count",
        help="count=枚数指定 / interval=間隔指定（target を無効化）",
    )
    parser.add_argument("--min-interval", type=float, default=None, metavar="M")
    parser.add_argument("--max-images", type=int, default=None, metavar="N")
    parser.add_argument("--no-probe-cache", action="store_true")
    parser.add_argument(
        "--provider",
        default=None,
        metavar="google_static|mapillary|google_web",
        help="画像 provider（既定は config の provider。1 run 1 provider）",
    )
    parser.add_argument("--out", default=None, metavar="PATH")
    return parser


def _fail(code: int, message: str) -> int:
    print(f"plan.py: {message}", file=sys.stderr)
    return code


def main(
    argv: list[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    out_dir: str | Path | None = None,
    image_source: ImageSource | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(
            args, transport=transport, out_dir=out_dir, image_source=image_source
        )
    except UsageError as exc:
        return _fail(EXIT_USAGE, str(exc))
    except (ConfigError, MissingKeyError) as exc:
        return _fail(EXIT_USAGE, str(exc))
    except RouteError as exc:
        message = str(exc)
        if exc.retry_after_s is not None:
            message += f"（{exc.retry_after_s:g} 秒待て）"
        return _fail(EXIT_API, message)
    except StreetViewError as exc:
        return _fail(EXIT_API, str(exc))
    except ProviderError as exc:
        suffix = "（rate limit。再試行しない）" if exc.is_transient else ""
        return _fail(EXIT_API, f"{exc}{suffix}")
    except BudgetExceeded as exc:
        return _fail(
            EXIT_BUDGET,
            f"画像予算を超える: kind={exc.kind} used={exc.used} "
            f"limit={exc.limit} window={exc.window}（{exc}）",
        )
    except StorageError as exc:
        return _fail(EXIT_STORAGE, str(exc))
    except Exception as exc:  # noqa: BLE001
        return _fail(EXIT_UNEXPECTED, f"想定外のエラー: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
