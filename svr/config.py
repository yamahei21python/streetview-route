"""config.yaml の読み込みと検証。

方針: 既定値を作らない。要求キーが無ければキー名を挙げて ConfigError。
失敗を数値に化かさない（pricing の null は None のまま返す）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from svr.core.errors import ConfigError
from svr.core.types import DensityConfig, ImageParams

TRAVEL_MODES: tuple[str, ...] = ("WALK", "DRIVE")
TRAFFIC_MODELS: tuple[str, ...] = ("TRAFFIC_FREE", "BEST_GUESS")

PRICING_KEYS: tuple[str, ...] = (
    "static_street_view_unit_usd",
    "compute_routes_unit_usd",
    "map_load_unit_usd",
)


# ---------------------------------------------------------------- 検証ヘルパ


def _section(cfg: dict, name: str) -> dict:
    if not isinstance(cfg, dict):
        raise ConfigError("config の最上位が mapping でない")
    if name not in cfg:
        raise ConfigError(f"config.yaml に {name} が無い")
    value = cfg[name]
    if not isinstance(value, dict):
        raise ConfigError(f"config.yaml の {name} が mapping でない: {value!r}")
    return value


def _require(section: dict, section_name: str, key: str) -> Any:
    if key not in section:
        raise ConfigError(f"config.yaml に {section_name}.{key} が無い")
    return section[key]


def _number(value: Any, path: str) -> float:
    # bool は int の派生なので先に弾く（True を 1.0 にしない）
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"config.yaml の {path} が数値でない: {value!r}")
    return float(value)


def _integer(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"config.yaml の {path} が整数でない: {value!r}")
    if isinstance(value, float):
        if not value.is_integer():
            raise ConfigError(f"config.yaml の {path} が整数でない: {value!r}")
        return int(value)
    return value


def _text(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"config.yaml の {path} が文字列でない: {value!r}")
    return value


def _boolean(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"config.yaml の {path} が真偽値でない: {value!r}")
    return value


def _enum(value: Any, path: str, allowed: tuple[str, ...]) -> str:
    text = _text(value, path)
    if text not in allowed:
        raise ConfigError(
            f"config.yaml の {path} が不正: {text!r}（許容: {'|'.join(allowed)}）"
        )
    return text


# ---------------------------------------------------------------- 公開関数


def load_config(path: str | Path) -> dict:
    """YAML を読んで dict を返す。ファイルが無ければ ConfigError（路径を含む）。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise ConfigError(f"config が見つからない: {file_path}")
    try:
        raw = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"config を読めない: {file_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"config の YAML が不正: {file_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"config の最上位が mapping でない: {file_path}")

    cfg: dict = dict(raw)
    # route 節があるなら禁止値は読み込み時点で落とす（無ければ accessor 側で検出）
    if "route" in cfg:
        route_from_config(cfg)
    return cfg


def route_from_config(cfg: dict) -> dict:
    """route.* を検証して返す。max_waypoints 超過の判定はここではしない（client 側）。"""
    section = _section(cfg, "route")
    return {
        "travel_mode_default": _enum(
            _require(section, "route", "travel_mode_default"),
            "route.travel_mode_default",
            TRAVEL_MODES,
        ),
        "traffic_model": _enum(
            _require(section, "route", "traffic_model"),
            "route.traffic_model",
            TRAFFIC_MODELS,
        ),
        "max_waypoints": _integer(
            _require(section, "route", "max_waypoints"), "route.max_waypoints"
        ),
    }


def density_from_config(cfg: dict) -> DensityConfig:
    section = _section(cfg, "density")
    return DensityConfig(
        interval_m=_number(_require(section, "density", "interval_m"), "density.interval_m"),
        target_images=_integer(
            _require(section, "density", "target_images"), "density.target_images"
        ),
        min_interval_m=_number(
            _require(section, "density", "min_interval_m"), "density.min_interval_m"
        ),
        max_images=_integer(_require(section, "density", "max_images"), "density.max_images"),
        hole_retry_rounds=_integer(
            _require(section, "density", "hole_retry_rounds"), "density.hole_retry_rounds"
        ),
    )


def image_params_from_config(cfg: dict) -> ImageParams:
    # config の streetview.heading は撮像点の進行方向を使うため ImageParams には持たない
    section = _section(cfg, "streetview")
    return ImageParams(
        size=_text(_require(section, "streetview", "size"), "streetview.size"),
        fov=_integer(_require(section, "streetview", "fov"), "streetview.fov"),
        pitch=_integer(_require(section, "streetview", "pitch"), "streetview.pitch"),
        radius_m=_integer(
            _require(section, "streetview", "radius_m"), "streetview.radius_m"
        ),
        source=_text(_require(section, "streetview", "source"), "streetview.source"),
        return_error_code=_boolean(
            _require(section, "streetview", "return_error_code"),
            "streetview.return_error_code",
        ),
    )


def pricing_from_config(cfg: dict) -> dict:
    """単価を返す。null は None のまま（0.0 に化かさない）。"""
    section = _section(cfg, "pricing")
    pricing: dict[str, float | None] = {}
    for key in PRICING_KEYS:
        value = _require(section, "pricing", key)
        path = f"pricing.{key}"
        pricing[key] = None if value is None else _number(value, path)
    return pricing


def budget_limits_from_config(cfg: dict) -> dict:
    section = _section(cfg, "budget")
    return {
        "images_per_day": _integer(
            _require(section, "budget", "images_per_day"), "budget.images_per_day"
        ),
        "images_per_month": _integer(
            _require(section, "budget", "images_per_month"), "budget.images_per_month"
        ),
        "state_path": _text(
            _require(section, "budget", "state_path"), "budget.state_path"
        ),
    }
