#!/usr/bin/env python3
"""plan.py — 撮像計画 CLI（parse → wire → run → print だけ）。

画像は取得しない。`plan.json` に「取得前の計画 URL」を書くだけ（課金なし。
課金は M3 の実取得時）。ロジックは `svr` 側にあり、ここは組み立てと表示に専念する。

key は env `SVR_SERVER_KEY` のみ（dotenv は使わない。`set -a; . ./.env` で流す）。

終了コード:
  0 生成成功（estimated_images == 0 でも成功。ただし warnings に理由を残す）
  1 想定外
  2 config / key / 引数（地点形式・経由地数・上書き値）
  3 Routes / Street View の API エラー
  4 画像予算の超過（予約時点）
  5 cache / 出力の読み書き失敗
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

# `python scripts/plan.py` をそのまま叩けるように。PYTHONPATH を外側に要求しない
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from svr.api.routes_client import RoutesClientImpl
from svr.api.streetview_client import StreetViewClientImpl
from svr.config import (
    budget_limits_from_config,
    density_from_config,
    image_params_from_config,
    load_config,
    pricing_from_config,
    route_from_config,
)
from svr.core.budget_guard import BudgetGuard
from svr.core.env import DEFAULT_SERVER_KEY_ENV
from svr.core.errors import (
    BudgetExceeded,
    ConfigError,
    MissingKeyError,
    RouteError,
    StorageError,
    StreetViewError,
)
from svr.core.estimate import build_estimate, render_summary
from svr.core.geo import GeoMathImpl
from svr.core.planner import Planner
from svr.core.store import PlanStore
from svr.core.types import DensityConfig, Place, PlanResult

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config.yaml"
DEFAULT_OUT_ROOT = REPO_ROOT / "out"

TRAVEL_MODES: tuple[str, ...] = ("WALK", "DRIVE")
TIMEOUT_S = 30.0
SLUG_LIMIT = 40
SLUG_FALLBACK = "route"

# 座標の数値トークン。指数表記は受けない（"1e3,2e3" は住所として Routes に投げる）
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
    """引数・地点文字列の誤り。usage は出さず 1 行だけ出す。"""


# ---------------------------------------------------------------- 地点 parse


def parse_place(text: str) -> Place:
    """`"lat,lng"` は座標、それ以外は住所として扱う。座標の解決は Routes API に任せる。

    座標を意図した文字列（両側とも数値トークン / 片側だけ空）が壊れているときだけ
    ここで落とす。数字を含む住所を誤って座標扱いしないため、判定は「両側とも数値」に限る。
    """
    raw = text
    trimmed = text.strip()
    if not trimmed:
        raise UsageError("地点が空")

    parts = [part.strip() for part in trimmed.split(",")]
    numeric = [_NUMBER_RE.match(part) is not None for part in parts]

    if len(parts) != 2:
        # 3 個以上の数値トークンは座標の書き間違い。住所に "1,2,3" は無い
        if sum(numeric) >= 2:
            raise UsageError(f"地点の形式が不正: {raw}")
        return Place(label=trimmed, address=trimmed)

    left, right = parts
    if numeric[0] and numeric[1]:
        lat = float(left)
        lng = float(right)
        if not (-_LAT_ABS_MAX <= lat <= _LAT_ABS_MAX) or not (
            -_LNG_ABS_MAX <= lng <= _LNG_ABS_MAX
        ):
            raise UsageError(
                f"地点の形式が不正: {raw}（緯度は ±90、経度は ±180 の範囲）"
            )
        return Place(label=trimmed, lat=lat, lng=lng)

    if left and not right and numeric[0]:
        raise UsageError(f"地点の形式が不正: {raw}（経度が無い）")
    if right and not left and numeric[1]:
        raise UsageError(f"地点の形式が不正: {raw}（緯度が無い）")

    return Place(label=trimmed, address=trimmed)


# ---------------------------------------------------------------- 上書き値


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
    """config の density を base に、CLI 指定だけを上書きする（未指定は config のまま）。"""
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
    if not updates:
        return base
    return replace(base, **updates)


# ---------------------------------------------------------------- 配線


def _cache_root(cfg: dict, out_dir: str | Path | None) -> Path:
    section = cfg.get("cache")
    if not isinstance(section, dict) or "backend_local" not in section:
        raise ConfigError("config.yaml に cache.backend_local が無い")
    raw = section["backend_local"]
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"config.yaml の cache.backend_local が文字列でない: {raw!r}")
    if out_dir is None:
        path = Path(raw)
        return path if path.is_absolute() else REPO_ROOT / path
    # テスト・別 dir 実行で repo の out/ を汚さないため、相対 cache は out_dir 配下へ寄せる
    return Path(out_dir) / ".cache"


def _state_path(raw: str, out_dir: str | Path | None) -> Path:
    path = Path(raw)
    if out_dir is None:
        return path if path.is_absolute() else REPO_ROOT / path
    return Path(out_dir) / path.name


def _wire(
    cfg: dict,
    *,
    transport: httpx.BaseTransport | None = None,
    out_dir: str | Path | None = None,
) -> tuple[Planner, BudgetGuard]:
    """実装を組む。HTTP は transport 有りなら注入（テストは実ネットワークに出ない）。"""
    geo = GeoMathImpl()
    client = httpx.Client(transport=transport) if transport is not None else None

    streetview = StreetViewClientImpl(
        client=client, key_env=DEFAULT_SERVER_KEY_ENV, timeout_s=TIMEOUT_S
    )
    # streetview を渡さないと RoutesClientImpl.probe_image_availability が動かない
    routes = RoutesClientImpl(
        geo,
        client=client,
        key_env=DEFAULT_SERVER_KEY_ENV,
        timeout_s=TIMEOUT_S,
        streetview=streetview,
    )

    limits = budget_limits_from_config(cfg)
    guard = BudgetGuard(
        _state_path(limits["state_path"], out_dir),
        daily_limit=limits["images_per_day"],
        monthly_limit=limits["images_per_month"],
    )
    store = PlanStore(_cache_root(cfg, out_dir), backend="local")
    planner = Planner(routes, geo, guard, store, cfg)
    return planner, guard


def build_planner(
    cfg: dict,
    *,
    transport: httpx.BaseTransport | None = None,
    out_dir: str | Path | None = None,
) -> Planner:
    """CLI とテストの唯一の差し込み口。transport は httpx.MockTransport を想定。"""
    planner, _guard = _wire(cfg, transport=transport, out_dir=out_dir)
    return planner


# ---------------------------------------------------------------- 出力


def slugify(*texts: str) -> str:
    """地点名から ASCII slug。非英数は '-' に潰し、先頭 40 字。空なら route。"""
    joined = "-".join(text for text in texts if text)
    ascii_text = (
        unicodedata.normalize("NFKD", joined).encode("ascii", "ignore").decode("ascii")
    )
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", ascii_text).strip("-").lower()
    if not cleaned:
        return SLUG_FALLBACK
    return cleaned[:SLUG_LIMIT].strip("-") or SLUG_FALLBACK


def default_out_path(
    origin: Place, destination: Place, *, now: datetime | None = None
) -> Path:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    slug = slugify(origin.label, destination.label)
    return DEFAULT_OUT_ROOT / slug / stamp / "plan.json"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise StorageError(f"plan.json を書けない: {path}: {exc}") from exc


def _budget_section(guard: BudgetGuard, limits: dict) -> dict[str, int]:
    # used / remaining は (month, day) の順。取り違えると表示が静かに入れ替わる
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
    """0 枚を「成功」として黙って返さない。理由が warnings に無ければ CLI が足す。"""
    if result.estimated_images != 0:
        return
    if any("撮像対象 0" in str(warning) for warning in result.warnings):
        return
    result.warnings.append(ZERO_WARNING)


# ---------------------------------------------------------------- 実行


def _run(
    args: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None,
    out_dir: str | Path | None,
) -> int:
    cfg = load_config(args.config)
    route_cfg = route_from_config(cfg)

    mode = args.mode if args.mode is not None else route_cfg["travel_mode_default"]
    if mode not in TRAVEL_MODES:
        raise UsageError(f"--mode は {'|'.join(TRAVEL_MODES)}: {mode!r}")

    origin = parse_place(args.origin)
    destination = parse_place(args.destination)
    waypoints = [parse_place(text) for text in (args.waypoint or [])]
    max_waypoints = route_cfg["max_waypoints"]
    if len(waypoints) > max_waypoints:
        # client の ValueError に任せず CLI で弾く（課金・レートを使う前に落とす）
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
    image_params = image_params_from_config(cfg)
    pricing = pricing_from_config(cfg)
    limits = budget_limits_from_config(cfg)

    planner, guard = _wire(cfg, transport=transport, out_dir=out_dir)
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
    estimate = build_estimate(result, pricing, _budget_section(guard, limits))

    out_path = Path(args.out) if args.out else default_out_path(origin, destination)
    _write_json(out_path, estimate)

    print(render_summary(estimate))
    print(f"plan.json: {out_path}", file=sys.stderr)
    return EXIT_OK


# ---------------------------------------------------------------- CLI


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
        help='経由地（住所 or "lat,lng"）。順を保持し、最大 max_waypoints 個',
    )
    parser.add_argument(
        "--mode", default=None, metavar="WALK|DRIVE", help="既定は config.route.travel_mode_default"
    )
    parser.add_argument(
        "--interval", type=float, default=None, metavar="M", help="density.interval_m を上書き"
    )
    parser.add_argument(
        "--target", type=int, default=None, metavar="N", help="density.target_images を上書き"
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=None,
        metavar="M",
        help="density.min_interval_m を上書き",
    )
    parser.add_argument(
        "--max-images",
        type=int,
        default=None,
        metavar="N",
        help="density.max_images を上書き",
    )
    parser.add_argument(
        "--no-probe-cache", action="store_true", help="plan / probe の cache を使わない"
    )
    parser.add_argument(
        "--out", default=None, metavar="PATH", help="既定: out/<slug>/<timestamp>/plan.json"
    )
    return parser


def _fail(code: int, message: str) -> int:
    print(f"plan.py: {message}", file=sys.stderr)
    return code


def main(
    argv: list[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    out_dir: str | Path | None = None,
) -> int:
    """traceback は見せない。例外はここで 1 行 + 終了コードに畳む。"""
    args = build_parser().parse_args(argv)
    try:
        return _run(args, transport=transport, out_dir=out_dir)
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
    except BudgetExceeded as exc:
        return _fail(
            EXIT_BUDGET,
            f"画像予算を超える: kind={exc.kind} used={exc.used} "
            f"limit={exc.limit} window={exc.window}（{exc}）",
        )
    except StorageError as exc:
        return _fail(EXIT_STORAGE, str(exc))
    except Exception as exc:  # noqa: BLE001 - 想定外も 1 行に畳む（traceback を見せない）
        return _fail(EXIT_UNEXPECTED, f"想定外のエラー: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
