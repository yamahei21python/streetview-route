"""M2 ローカル UI + M3 閲覧 UI。FastAPI が static / viewer / api を同一プロセスで出す。

課金方針:
- `/api/plan` は`apps/cli/plan.py` の配線をそのまま使う（computeRoutes 1 回 + 無料 metadata）。
- 画像は取得しない。`estimate` は取得前の計画 URL と枚数だけ。
- `/viewer` は保存済み manifest を読むだけ（Google 課金なし。地図は OSM）。
- `SVR_SERVER_KEY` はブラウザへ返さない。`/api/map-config` が返すのは
  `SVR_BROWSER_KEY` のみ（未設定なら null）。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator

from streetview_route.config import (
    PROVIDERS,
    budget_limits_from_config,
    image_params_from_config,
    load_config,
    pricing_from_config,
    provider_from_config,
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
from streetview_route.planning.estimate import FREE_CAPS_KEY, IMAGE_PRICE_KEY, build_estimate
from streetview_route.providers.base import ProviderError
from streetview_route.domain.types import DensityConfig, LegGeometry, Place, PlanResult, RouteGeometry, SamplePoint

from streetview_route.settings import Settings as RuntimeSettings, find_project_root

REPO_ROOT = find_project_root()
RUNTIME = RuntimeSettings.load()
DEFAULT_CONFIG = RUNTIME.config_path
DEFAULT_STATIC = REPO_ROOT / "static"
DEFAULT_VIEWER = REPO_ROOT / "viewer"
DEFAULT_OUT = RUNTIME.out_root / "ui"
DEFAULT_RUNS_ROOT = RUNTIME.out_root

PROVIDER_LITERAL = Literal["google_static", "mapillary", "google_web"]

logger = logging.getLogger("streetview_route.api")

# provider の帰属表示（既存 provider 実装と同じ文字列。画像は表示しないが estimate に載せる）
PROVIDER_ATTRIBUTION: dict[str, str] = {
    "google_static": "Google Maps",
    "google_web": "Google Maps",
    "mapillary": "© Mapillary (CC-BY-SA-4.0)",
}
PROVIDER_ATTRIBUTION_NOTE: dict[str, str | None] = {
    "google_static": "Street View 画像を表示するときは「Google Maps」の帰属表示が必須",
    "google_web": "Street View 画像を表示するときは「Google Maps」の帰属表示が必須",
    "mapillary": "Mapillary の画像は CC-BY-SA-4.0。表示時は「© Mapillary <作者> (CC-BY-SA-4.0)」",
}


@dataclass(frozen=True)
class Settings:
    config_path: Path = DEFAULT_CONFIG
    static_dir: Path = DEFAULT_STATIC
    viewer_dir: Path = DEFAULT_VIEWER
    out_dir: Path = DEFAULT_OUT
    runs_root: Path = DEFAULT_RUNS_ROOT


@dataclass
class PlanOutcome:
    """plan 実行結果。route_calls は実際に computeRoutes を叩いた回数（cache hit は 0）。"""

    result: PlanResult
    route_calls: int


PlanRunner = Callable[[dict, str, "PlanRequest", Path], PlanOutcome]
BudgetFactory = Callable[[dict, Path], Any]


# ---------------------------------------------------------------- plan.py 再利用


@lru_cache(maxsize=1)
def _plan_cli() -> Any:
    """CLI の plan モジュール（配線を 1 箇所に保つ）。"""
    from streetview_route.apps.cli import plan as module

    return module


# ---------------------------------------------------------------- 入力モデル


class PlaceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lat: float | None = None
    lng: float | None = None
    address: str | None = None

    @model_validator(mode="after")
    def _validate_place(self) -> "PlaceIn":
        has_lat = self.lat is not None
        has_lng = self.lng is not None
        if has_lat != has_lng:
            raise ValueError("lat と lng は両方指定する")
        if has_lat:
            assert self.lat is not None and self.lng is not None
            if not (-90.0 <= self.lat <= 90.0):
                raise ValueError("緯度は ±90 の範囲")
            if not (-180.0 <= self.lng <= 180.0):
                raise ValueError("経度は ±180 の範囲")
        if self.address is not None and not self.address.strip():
            raise ValueError("address が空")
        if not has_lat and self.address is None:
            raise ValueError("座標(lat,lng)か address のどちらかが必要")
        return self


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    origin: PlaceIn
    destination: PlaceIn
    # 上限は config.route.max_waypoints が正。ここでは固定値を置かない
    # （モデルとクライアントで受理範囲がずれるのを防ぐ）。
    waypoints: list[PlaceIn] = Field(default_factory=list)
    mode: Literal["WALK", "DRIVE"] | None = None
    provider: PROVIDER_LITERAL | None = None
    target_images: int | None = Field(default=None, ge=1)
    interval_m: float | None = Field(default=None, gt=0)
    density_mode: Literal["count", "interval"] = "count"


class EstimateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: dict[str, Any]
    excluded_seqs: list[int] = Field(default_factory=list)
    provider: PROVIDER_LITERAL


# ---------------------------------------------------------------- 変換


def _place(payload: PlaceIn) -> Place:
    if payload.lat is not None and payload.lng is not None:
        label = f"{payload.lat:.6f},{payload.lng:.6f}"
        return Place(label=label, lat=payload.lat, lng=payload.lng)
    assert payload.address is not None
    address = payload.address.strip()
    return Place(label=address, address=address)


def _redact_url(url: str | None) -> str | None:
    """画像 URL から `key` クエリを落とす（SVR_SERVER_KEY をブラウザに出さない）。

    google_static の `image_url` は `key=<server key>` を含む。UI は画像を取得
    しないので、返却時に落としても支障はない（取得はサーバ側の fetch.py）。
    """
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = [
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name.lower() not in ("key", "api_key", "access_token", "token")
    ]
    query = urlencode(pairs, doseq=True)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _redact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """`image_url` を再帰的に redact する（将来キーが増えても漏らさない）。"""

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: (
                    _redact_url(item)
                    if key == "image_url" and isinstance(item, str)
                    else walk(item)
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return walk(payload)


def _sample_row(sample: SamplePoint) -> dict[str, Any]:
    """plan 応答の 1 点。`SamplePoint.index` は API では `seq` と呼ぶ。"""
    row = asdict(sample)
    row["seq"] = row.pop("index")
    return row


def _plan_payload(result: PlanResult) -> dict[str, Any]:
    """UI が polyline と sample 点を描ける形。store の encode と同じ構造。"""
    route = result.route
    return {
        "route": {
            "travel_mode": route.travel_mode,
            "traffic_model": route.traffic_model,
            "total_distance_m": route.total_distance_m,
            "leg_count": len(route.legs),
            "legs": [
                {
                    "points": [[lat, lng] for lat, lng in leg.points],
                    "distance_m": leg.distance_m,
                    "maneuver_points": [[lat, lng] for lat, lng in leg.maneuver_points],
                }
                for leg in route.legs
            ],
        },
        "samples": [_sample_row(sample) for sample in result.samples],
        "density": asdict(result.density),
        "rounds_used": result.rounds_used,
        "estimated_images": result.estimated_images,
        "dropped": result.dropped,
        "warnings": [str(w) for w in result.warnings],
    }


def _bad_plan(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=f"plan の形式が不正: {message}")


def _plan_from_payload(payload: Any) -> PlanResult:
    if not isinstance(payload, dict):
        raise _bad_plan("object でない")
    try:
        route_raw = payload["route"]
        legs = tuple(
            LegGeometry(
                points=tuple((float(p[0]), float(p[1])) for p in leg["points"]),
                distance_m=float(leg["distance_m"]),
                maneuver_points=tuple(
                    (float(p[0]), float(p[1])) for p in leg.get("maneuver_points", [])
                ),
            )
            for leg in route_raw["legs"]
        )
        route = RouteGeometry(
            legs=legs,
            travel_mode=str(route_raw["travel_mode"]),
            total_distance_m=float(route_raw["total_distance_m"]),
            traffic_model=str(route_raw["traffic_model"]),
        )
        samples = []
        for sample in payload["samples"]:
            row = dict(sample)
            if "index" not in row and "seq" in row:
                row["index"] = row.pop("seq")
            samples.append(SamplePoint(**row))
        density = DensityConfig(**payload["density"])
        result = PlanResult(
            route=route,
            samples=samples,
            density=density,
            rounds_used=int(payload["rounds_used"]),
            estimated_images=int(payload["estimated_images"]),
            dropped=int(payload["dropped"]),
            warnings=[str(w) for w in payload.get("warnings", [])],
        )
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise _bad_plan(str(exc)) from exc
    return result


def _pricing_for_provider(cfg: dict, provider: str) -> tuple[dict[str, Any], str | None]:
    """provider の実測単価を config に重ねる。0 は実測値（null ではない）。"""
    pricing: dict[str, Any] = dict(pricing_from_config(cfg))
    note: str | None = None
    if provider == "google_web":
        from streetview_route.providers.google_web import PRICING_NOTE

        pricing[IMAGE_PRICE_KEY] = 0.0
        pricing.pop(FREE_CAPS_KEY, None)
        note = PRICING_NOTE
    elif provider == "mapillary":
        from streetview_route.providers.mapillary import PRICING_NOTE

        pricing[IMAGE_PRICE_KEY] = 0.0
        pricing.pop(FREE_CAPS_KEY, None)
        note = PRICING_NOTE
    return pricing, note


def _available_providers() -> list[str]:
    allowed = read_env("SVR_ALLOWED_PROVIDERS")
    if allowed is None:
        return list(PROVIDERS)
    return [item.strip() for item in allowed.split(",") if item.strip()]


def _budget_payload(cfg: dict, guard: Any) -> dict[str, int]:
    limits = budget_limits_from_config(cfg)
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


def _estimate(
    cfg: dict,
    provider: str,
    result: PlanResult,
    *,
    route_calls: int,
    budget_factory: BudgetFactory,
    out_dir: Path,
) -> dict[str, Any]:
    pricing, cost_note = _pricing_for_provider(cfg, provider)
    guard = budget_factory(cfg, out_dir)
    usage = {"image": guard.used("image")[0]}
    return build_estimate(
        result,
        pricing,
        _budget_payload(cfg, guard),
        usage=usage,
        route_calls=route_calls,
        attribution=PROVIDER_ATTRIBUTION.get(provider),
        attribution_note=PROVIDER_ATTRIBUTION_NOTE.get(provider),
        cost_note=cost_note,
    )


def default_budget_factory(cfg: dict, out_dir: Path) -> BudgetGuard:
    """予算の台帳は 1 つ。run ディレクトリ基準にすると上限が毎回 0 から始まる。

    `out_dir` は受け取るが台帳の置き場には使わない（CLI / UI で同じ台帳を共有）。
    """
    limits = budget_limits_from_config(cfg)
    override = read_env("SVR_BUDGET_STATE")
    if override is not None:
        path = Path(override)
    else:
        raw = Path(limits["state_path"])
        path = raw if raw.is_absolute() else REPO_ROOT / raw
    return BudgetGuard(
        path,
        daily_limit=limits["images_per_day"],
        monthly_limit=limits["images_per_month"],
    )


def default_plan_runner(
    cfg: dict, provider: str, body: PlanRequest, out_dir: Path
) -> PlanOutcome:
    """既存 plan.py の配線を呼ぶ。画像 fetch はしない。"""
    plan_cli = _plan_cli()
    route_cfg = route_from_config(cfg)
    mode = body.mode or route_cfg["travel_mode_default"]
    density = plan_cli.build_density(
        cfg,
        interval_m=body.interval_m,
        target_images=body.target_images,
    )
    if body.density_mode == "interval":
        # 間隔指定: target を無効化し、interval_m をそのまま使う。
        density = replace(density, target_images=0)
    params = image_params_from_config(cfg)
    counter = plan_cli.RouteCallCounter()
    planner, _guard, source = plan_cli._wire(
        cfg,
        out_dir=out_dir,
        route_counter=counter,
        provider=provider,
    )
    try:
        result = planner.plan(
            _place(body.origin),
            _place(body.destination),
            [_place(point) for point in body.waypoints],
            mode,
            density,
            params,
            probe_cache=True,
        )
        plan_cli._ensure_zero_warning(result)
        return PlanOutcome(result=result, route_calls=counter.calls)
    finally:
        closer = getattr(source, "close", None)
        if callable(closer):
            closer()


# ---------------------------------------------------------------- 検証エラー日本語化


def _ja_validation_message(error: dict[str, Any]) -> str:
    kind = error.get("type", "")
    context = error.get("ctx") or {}
    if kind == "missing":
        return "必須"
    if kind == "extra_forbidden":
        return "未知のフィールド"
    if kind == "literal_error":
        return f"値が不正（許容: {context.get('expected', '')}）"
    if kind in ("greater_than", "greater_than_equal"):
        return f"{context.get('ge', context.get('gt', ''))} 以上"
    if kind in ("less_than", "less_than_equal"):
        return f"{context.get('le', context.get('lt', ''))} 以下"
    if kind == "too_long":
        return f"要素が多すぎる（最大 {context.get('max_length', '')}）"
    if kind == "string_too_short":
        return "空文字"
    if kind == "float_type":
        return "数値でない"
    if kind == "int_type":
        return "整数でない"
    if kind == "value_error":
        return str(context.get("error", "値が不正"))
    return str(error.get("msg", "値が不正"))


def _validation_detail(exc: RequestValidationError) -> str:
    messages: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", ()) if part != "body")
        message = _ja_validation_message(error)
        messages.append(f"{loc}: {message}" if loc else message)
    return "入力が不正: " + "; ".join(messages)


# ---------------------------------------------------------------- ルート定義


def _handle_plan_error(exc: Exception) -> HTTPException:
    if isinstance(exc, MissingKeyError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, ConfigError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, BudgetExceeded):
        return HTTPException(status_code=409, detail=f"画像予算を超える: {exc}")
    if isinstance(exc, RouteError):
        # 上流 API のメッセージを捨てない（"HTTP 502" だけでは原因が分からない）
        detail = str(exc)
        if exc.detail:
            detail = f"{detail}: {exc.detail[:300]}"
        return HTTPException(status_code=502, detail=detail)
    if isinstance(exc, (StreetViewError, ProviderError)):
        return HTTPException(status_code=502, detail=str(exc))
    if isinstance(exc, StorageError):
        return HTTPException(status_code=500, detail=str(exc))
    # 想定外は利用者に型名・内部メッセージを返さない。原因はサーバーログに残す。
    logger.error("plan failed unexpectedly", exc_info=exc)
    return HTTPException(
        status_code=500,
        detail="内部エラー。サーバーログの traceback を確認する",
    )


# ---------------------------------------------------------------- viewer（M3）

IMAGE_NAME = "{seq:04d}.jpg"


def _resolve_run(runs_root: Path, token: str) -> Path:
    """`run` は runs_root 配下の相対パスだけ許可する（外への読み出し禁止）。"""
    if not token or Path(token).is_absolute():
        raise HTTPException(status_code=400, detail="run の指定が不正")
    root = runs_root.resolve()
    base = (root / token).resolve()
    if not base.is_relative_to(root):
        raise HTTPException(status_code=400, detail="run が runs_root の外を指す")
    if not (base / "manifest.json").is_file():
        raise HTTPException(status_code=404, detail=f"manifest.json が無い: {token}")
    return base


def _latest_run(runs_root: Path) -> Path | None:
    root = runs_root.resolve()
    if not root.is_dir():
        return None
    found = list(root.rglob("manifest.json"))
    if not found:
        return None
    latest = max(found, key=lambda p: p.stat().st_mtime)
    return latest.parent


def _run_token(runs_root: Path, base: Path) -> str:
    return base.resolve().relative_to(runs_root.resolve()).as_posix()


def _load_manifest(base: Path) -> dict[str, Any]:
    path = base / "manifest.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"manifest を読めない: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail=f"manifest が壊れている: {exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=500, detail="manifest の形式が不正")
    return payload


def create_app(
    settings: Settings | None = None,
    *,
    plan_runner: PlanRunner | None = None,
    budget_factory: BudgetFactory | None = None,
    require_api_token: bool = False,
) -> FastAPI:
    app = FastAPI(title="streetview-route M2", docs_url=None, redoc_url=None)
    app.state.settings = settings or Settings()
    app.state.plan_runner = plan_runner or default_plan_runner
    app.state.budget_factory = budget_factory or default_budget_factory

    @app.exception_handler(RequestValidationError)
    async def validation_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": _validation_detail(exc)})

    @app.get("/")
    def index(request: Request) -> FileResponse:
        path = request.app.state.settings.static_dir / "index.html"
        if not path.is_file():
            raise HTTPException(status_code=500, detail=f"static/index.html が無い: {path}")
        return FileResponse(path, media_type="text/html; charset=utf-8")

    @app.get("/api/map-config")
    def map_config(request: Request) -> dict[str, Any]:
        try:
            cfg = load_config(request.app.state.settings.config_path)
        except ConfigError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        route_cfg = route_from_config(cfg)
        return {
            # ブラウザ key だけ。SVR_SERVER_KEY は絶対に返さない
            "map_key": read_env("SVR_BROWSER_KEY"),
            "max_waypoints": route_cfg["max_waypoints"],
            "defaults": {
                "mode": route_cfg["travel_mode_default"],
                "target_images": cfg["density"]["target_images"],
                "interval_m": cfg["density"]["interval_m"],
                "provider": provider_from_config(cfg),
            },
            "providers": _available_providers(),
        }

    @app.post("/api/plan")
    def plan(body: PlanRequest, request: Request) -> dict[str, Any]:
        state = request.app.state
        try:
            cfg = load_config(state.settings.config_path)
        except ConfigError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if read_env("SVR_SERVER_KEY") is None:
            raise HTTPException(status_code=503, detail="SVR_SERVER_KEY 未設定")

        route_cfg = route_from_config(cfg)
        max_waypoints = route_cfg["max_waypoints"]
        if len(body.waypoints) > max_waypoints:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"経由地が多すぎる: {len(body.waypoints)} 件 > 上限 {max_waypoints} 件"
                ),
            )
        provider = body.provider or provider_from_config(cfg)
        if provider not in PROVIDERS:
            raise HTTPException(status_code=400, detail=f"provider が不正: {provider}")
        allowed = read_env("SVR_ALLOWED_PROVIDERS")
        if allowed is not None:
            allowed_list = [item.strip() for item in allowed.split(",") if item.strip()]
            if provider not in allowed_list:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"このデプロイでは provider={provider} を使えない"
                        f"（許可: {', '.join(allowed_list)}）"
                    ),
                )
        try:
            outcome = state.plan_runner(cfg, provider, body, state.settings.out_dir)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - 例外は種類別に HTTP へ写す
            raise _handle_plan_error(exc) from exc

        try:
            estimate = _estimate(
                cfg,
                provider,
                outcome.result,
                route_calls=outcome.route_calls,
                budget_factory=state.budget_factory,
                out_dir=state.settings.out_dir,
            )
        except Exception as exc:  # noqa: BLE001 - 予算・保存の失敗も HTTP に写す
            raise _handle_plan_error(exc) from exc
        return {
            "plan": _redact_payload(_plan_payload(outcome.result)),
            "estimate": _redact_payload(estimate),
            # 実取得（Pages Functions / acquire.js）が同じ条件で URL を組めるように返す。
            # ここを返さないと JS 側が size/fov/pitch を二重定義することになる。
            "image_params": asdict(image_params_from_config(cfg)),
        }

    @app.post("/api/estimate")
    def estimate(body: EstimateRequest, request: Request) -> dict[str, Any]:
        state = request.app.state
        try:
            cfg = load_config(state.settings.config_path)
        except ConfigError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        provider = body.provider
        if provider not in PROVIDERS:
            raise HTTPException(status_code=400, detail=f"provider が不正: {provider}")

        result = _plan_from_payload(body.plan)
        excluded = set(body.excluded_seqs)
        removed = 0
        for sample in result.samples:
            if sample.index in excluded and sample.status == "ok":
                sample.status = "excluded"
                sample.skip_reason = f"UI で除外（seq={sample.index}）"
                sample.image_url = None
                removed += 1

        result.estimated_images = sum(
            1 for sample in result.samples if sample.status == "ok"
        )
        result.dropped = len(result.samples) - result.estimated_images
        result.warnings = [str(w) for w in result.warnings]
        if removed:
            result.warnings.append(
                f"UI で {removed} 点を除外した（推定枚数に反映済み）"
            )
        if result.estimated_images == 0 and not any(
            "撮像対象 0" in warning for warning in result.warnings
        ):
            plan_cli = _plan_cli()
            result.warnings.append(plan_cli.ZERO_WARNING)

        # ルートは既に 1 回取得済み。ここでは再取得しない。
        estimate_payload = _estimate(
            cfg,
            provider,
            result,
            route_calls=1,
            budget_factory=state.budget_factory,
            out_dir=state.settings.out_dir,
        )
        return {"estimate": _redact_payload(estimate_payload)}

    @app.get("/api/manifest")
    def manifest(request: Request, run: str | None = None) -> dict[str, Any]:
        settings = request.app.state.settings
        runs_root = settings.runs_root
        if run is not None:
            base = _resolve_run(runs_root, run)
        else:
            base = _latest_run(runs_root)
            if base is None:
                raise HTTPException(status_code=404, detail="撮影結果（manifest.json）が無い")
        return {
            "run": _run_token(runs_root, base),
            "manifest": _load_manifest(base),
        }

    @app.get("/api/image")
    def image(request: Request, run: str, seq: int) -> FileResponse:
        if seq < 0:
            raise HTTPException(status_code=400, detail="seq が不正")
        settings = request.app.state.settings
        base = _resolve_run(settings.runs_root, run)
        path = (base / "images" / IMAGE_NAME.format(seq=seq)).resolve()
        if not path.is_relative_to(base.resolve()) or not path.is_file():
            raise HTTPException(status_code=404, detail=f"画像が無い: {run} seq={seq}")
        return FileResponse(path, media_type="image/jpeg")

    app.mount(
        "/static",
        StaticFiles(directory=str(app.state.settings.static_dir)),
        name="static",
    )
    app.mount(
        "/viewer",
        StaticFiles(directory=str(app.state.settings.viewer_dir), html=True),
        name="viewer",
    )

    if require_api_token:

        @app.middleware("http")
        async def require_api_token_middleware(request: Request, call_next):
            if request.url.path.startswith("/api/"):
                token = read_env("SVR_API_TOKEN")
                if token is None:
                    return JSONResponse(
                        status_code=503,
                        content={"detail": "SVR_API_TOKEN 未設定"},
                    )
                if request.headers.get("x-api-token") != token:
                    return JSONResponse(
                        status_code=401, content={"detail": "unauthorized"}
                    )
            return await call_next(request)

    return app


_ON_VERCEL = bool(os.environ.get("VERCEL"))
# Vercel は FS が読み取り専用。書き込みは /tmp だけ。
# API は X-API-Token 必須（Pages Function が付ける）。
app = create_app(
    Settings(out_dir=Path("/tmp/svr"), runs_root=Path("/tmp/svr"))
    if _ON_VERCEL
    else None,
    require_api_token=_ON_VERCEL,
)
