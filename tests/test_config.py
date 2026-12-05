"""svr/config.py の検証。実 config.yaml が読めること + 欠落・型違い・禁止値・null 保持。"""
from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from streetview_route.config import (
    budget_limits_from_config,
    density_from_config,
    image_params_from_config,
    load_config,
    pricing_from_config,
    route_from_config,
)
from streetview_route.domain.errors import ConfigError
from streetview_route.domain.types import DensityConfig, ImageParams

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_CONFIG = REPO_ROOT / "config.yaml"


def _base_cfg() -> dict:
    return {
        "route": {
            "travel_mode_default": "WALK",
            "traffic_model": "TRAFFIC_FREE",
            "max_waypoints": 5,
        },
        "density": {
            "interval_m": 100,
            "target_images": 20,
            "min_interval_m": 40,
            "max_images": 100,
            "hole_retry_rounds": 2,
            "curvature_adapt": False,
        },
        "streetview": {
            "size": "640x640",
            "fov": 90,
            "pitch": 0,
            "radius_m": 50,
            "source": "outdoor",
            "heading": "route",
            "return_error_code": True,
        },
        "budget": {
            "images_per_day": 1000,
            "images_per_month": 1000,
            "state_path": "budget_state.json",
        },
        "pricing": {
            "currency": "USD",
            "static_street_view_unit_usd": None,
            "compute_routes_unit_usd": None,
            "map_load_unit_usd": None,
            "streetview_metadata_unit_usd": 0,
            "free_month_caps": {
                "static_street_view": 10000,
                "compute_routes": 10000,
                "map_load": 10000,
            },
        },
    }


def _write(tmp_path: Path, cfg: dict) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------- 実 config


def test_real_config_is_readable() -> None:
    cfg = load_config(REAL_CONFIG)
    assert isinstance(cfg, dict)
    assert {"route", "density", "streetview", "budget", "pricing"} <= set(cfg)


def test_real_config_density() -> None:
    density = density_from_config(load_config(REAL_CONFIG))
    assert density == DensityConfig(
        interval_m=100.0,
        target_images=20,
        min_interval_m=40.0,
        max_images=1000,
        hole_retry_rounds=2,
        curvature_adapt=True,
    )


def test_settings_load_config_matches_config_module(tmp_path: Path) -> None:
    from streetview_route.settings import Settings

    path = tmp_path / "config.yaml"
    path.write_text(
        "route:\n"
        "  travel_mode_default: WALK\n"
        "  traffic_model: NOPE\n"
        "  max_waypoints: 5\n",
        encoding="utf-8",
    )
    settings = Settings.load(root=tmp_path, config_path=path)
    with pytest.raises(ConfigError):
        settings.load_config()


def test_real_config_image_params() -> None:
    params = image_params_from_config(load_config(REAL_CONFIG))
    assert isinstance(params, ImageParams)
    assert params.size == "640x640"
    assert params.fov == 90
    assert params.pitch == 0
    assert params.radius_m == 50
    assert params.source == "outdoor"
    assert params.return_error_code is True


def test_real_config_pricing() -> None:
    pricing = pricing_from_config(load_config(REAL_CONFIG))
    assert pricing["currency"] == "USD"
    assert pricing["static_street_view_unit_usd"] == pytest.approx(0.007)
    assert pricing["compute_routes_unit_usd"] == pytest.approx(0.005)
    assert pricing["map_load_unit_usd"] == pytest.approx(0.007)
    # 実測された 0 であって null ではない
    assert pricing["streetview_metadata_unit_usd"] == 0.0
    assert pricing["streetview_metadata_unit_usd"] is not None
    assert pricing["free_month_caps"] == {
        "static_street_view": 10000,
        "compute_routes": 10000,
        "map_load": 10000,
    }


def test_real_config_budget() -> None:
    limits = budget_limits_from_config(load_config(REAL_CONFIG))
    assert limits == {
        "images_per_day": 1000,
        "images_per_month": 1000,
        "state_path": "budget_state.json",
    }


def test_real_config_route() -> None:
    route = route_from_config(load_config(REAL_CONFIG))
    assert route == {
        "travel_mode_default": "WALK",
        "traffic_model": "TRAFFIC_FREE",
        "max_waypoints": 5,
    }


def test_load_config_accepts_str_path() -> None:
    cfg = load_config(str(REAL_CONFIG))
    assert "density" in cfg


# ---------------------------------------------------------------- 欠落


def test_missing_file_raises_with_path(tmp_path: Path) -> None:
    missing = tmp_path / "nope.yaml"
    with pytest.raises(ConfigError) as excinfo:
        load_config(missing)
    assert str(missing) in str(excinfo.value)


def test_missing_section_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["density"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        density_from_config(load_config(path))
    assert "density" in str(excinfo.value)


def test_missing_density_key_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["density"]["interval_m"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        density_from_config(load_config(path))
    assert "density.interval_m" in str(excinfo.value)


def test_missing_pricing_key_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["pricing"]["compute_routes_unit_usd"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        pricing_from_config(load_config(path))
    assert "pricing.compute_routes_unit_usd" in str(excinfo.value)


def test_missing_free_month_caps_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["pricing"]["free_month_caps"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        pricing_from_config(load_config(path))
    assert "pricing.free_month_caps" in str(excinfo.value)


def test_missing_free_cap_key_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["pricing"]["free_month_caps"]["compute_routes"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        pricing_from_config(load_config(path))
    assert "pricing.free_month_caps.compute_routes" in str(excinfo.value)


def test_missing_currency_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["pricing"]["currency"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        pricing_from_config(load_config(path))
    assert "pricing.currency" in str(excinfo.value)


def test_free_cap_null_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["pricing"]["free_month_caps"]["map_load"] = None
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        pricing_from_config(load_config(path))
    assert "pricing.free_month_caps.map_load" in str(excinfo.value)


def test_missing_budget_key_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["budget"]["state_path"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        budget_limits_from_config(load_config(path))
    assert "budget.state_path" in str(excinfo.value)


def test_missing_image_key_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["streetview"]["radius_m"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        image_params_from_config(load_config(path))
    assert "streetview.radius_m" in str(excinfo.value)


def test_missing_route_key_names_it(tmp_path: Path) -> None:
    cfg = _base_cfg()
    del cfg["route"]["max_waypoints"]
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "route.max_waypoints" in str(excinfo.value)


def test_top_level_not_mapping(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_broken_yaml_raises_config_error(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("density: [\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


# ---------------------------------------------------------------- 型違い


def test_string_for_number_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["density"]["interval_m"] = "100"
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        density_from_config(load_config(path))
    assert "density.interval_m" in str(excinfo.value)


def test_string_for_int_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["density"]["target_images"] = "20"
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        density_from_config(load_config(path))
    assert "density.target_images" in str(excinfo.value)


def test_bool_for_int_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["density"]["max_images"] = True
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        density_from_config(load_config(path))
    assert "density.max_images" in str(excinfo.value)


def test_float_not_integer_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["density"]["hole_retry_rounds"] = 1.5
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        density_from_config(load_config(path))
    assert "density.hole_retry_rounds" in str(excinfo.value)


def test_string_for_text_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["streetview"]["size"] = 640
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        image_params_from_config(load_config(path))
    assert "streetview.size" in str(excinfo.value)


def test_non_bool_return_error_code_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["streetview"]["return_error_code"] = "true"
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        image_params_from_config(load_config(path))
    assert "streetview.return_error_code" in str(excinfo.value)


def test_section_not_mapping_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["density"] = "100m"
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError):
        density_from_config(load_config(path))


# ---------------------------------------------------------------- 禁止値


def test_bad_travel_mode_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["route"]["travel_mode_default"] = "BIKE"
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "route.travel_mode_default" in str(excinfo.value)


def test_bad_traffic_model_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["route"]["traffic_model"] = "PESSIMISTIC"
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        route_from_config(cfg)
    assert "route.traffic_model" in str(excinfo.value)


def test_drive_and_best_guess_accepted(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["route"]["travel_mode_default"] = "DRIVE"
    cfg["route"]["traffic_model"] = "BEST_GUESS"
    path = _write(tmp_path, cfg)
    route = route_from_config(load_config(path))
    assert route["travel_mode_default"] == "DRIVE"
    assert route["traffic_model"] == "BEST_GUESS"


def test_travel_mode_lowercase_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["route"]["travel_mode_default"] = "walk"
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError):
        load_config(path)


# ---------------------------------------------------------------- pricing の null 保持


def test_pricing_null_stays_none_after_load(tmp_path: Path) -> None:
    cfg = _base_cfg()
    path = _write(tmp_path, cfg)
    loaded = load_config(path)
    assert loaded["pricing"]["static_street_view_unit_usd"] is None
    assert pricing_from_config(loaded)["static_street_view_unit_usd"] is None


def test_pricing_number_becomes_float(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["pricing"]["static_street_view_unit_usd"] = 0.007
    cfg["pricing"]["compute_routes_unit_usd"] = 5
    path = _write(tmp_path, cfg)
    pricing = pricing_from_config(load_config(path))
    assert pricing["static_street_view_unit_usd"] == pytest.approx(0.007)
    assert isinstance(pricing["static_street_view_unit_usd"], float)
    assert pricing["compute_routes_unit_usd"] == 5.0
    assert pricing["map_load_unit_usd"] is None


def test_pricing_partial_null_preserved(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["pricing"]["static_street_view_unit_usd"] = 0.007
    path = _write(tmp_path, cfg)
    pricing = pricing_from_config(load_config(path))
    assert pricing == {
        "currency": "USD",
        "static_street_view_unit_usd": 0.007,
        "compute_routes_unit_usd": None,
        "map_load_unit_usd": None,
        "streetview_metadata_unit_usd": 0.0,
        "free_month_caps": {
            "static_street_view": 10000,
            "compute_routes": 10000,
            "map_load": 10000,
        },
    }


def test_pricing_string_rejected(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["pricing"]["static_street_view_unit_usd"] = "0.007"
    path = _write(tmp_path, cfg)
    with pytest.raises(ConfigError) as excinfo:
        pricing_from_config(load_config(path))
    assert "pricing.static_street_view_unit_usd" in str(excinfo.value)


# ---------------------------------------------------------------- 委譲事項


def test_max_waypoints_not_enforced(tmp_path: Path) -> None:
    # 経由地数の判定は client 側。ここでは max_waypoints の値自体を拒まない
    cfg = _base_cfg()
    cfg["route"]["max_waypoints"] = 0
    path = _write(tmp_path, cfg)
    route = route_from_config(load_config(path))
    assert route["max_waypoints"] == 0


def test_accessors_do_not_mutate_cfg(tmp_path: Path) -> None:
    cfg = _base_cfg()
    path = _write(tmp_path, cfg)
    loaded = load_config(path)
    before = copy.deepcopy(loaded)
    density_from_config(loaded)
    image_params_from_config(loaded)
    pricing_from_config(loaded)
    budget_limits_from_config(loaded)
    route_from_config(loaded)
    assert loaded == before


def test_budget_state_path_honors_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from streetview_route.infra.paths import budget_state_path

    monkeypatch.setenv("SVR_BUDGET_STATE", str(tmp_path / "state.json"))
    assert budget_state_path("ignored.json") == tmp_path / "state.json"

    monkeypatch.delenv("SVR_BUDGET_STATE")
    resolved = budget_state_path("budget_state.json")
    assert resolved.name == "budget_state.json"
    assert resolved.is_absolute()


def test_cache_root_uses_out_dir(tmp_path: Path) -> None:
    from streetview_route.infra.paths import cache_root

    cfg = {"cache": {"backend_local": "out/.cache"}}
    assert cache_root(cfg, tmp_path) == tmp_path / ".cache"
    assert cache_root(cfg, None).name == ".cache"
