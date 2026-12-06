"""運用値（config.yaml の road 節）のテスト。"""
from __future__ import annotations

from pathlib import Path

from streetview_route.jobs.road_params import DEFAULTS, from_config, load


def test_defaults_when_absent() -> None:
    assert from_config(None) == DEFAULTS
    assert from_config({}) == DEFAULTS
    assert from_config({"road": "bad"}) == DEFAULTS


def test_reads_values() -> None:
    params = from_config(
        {"road": {"camera_height_m": 2.2, "narrow_bias_m": 1.2, "pano_zoom": 4}}
    )
    assert params.camera_height_m == 2.2
    assert params.narrow_bias_m == 1.2
    assert params.pano_zoom == 4
    assert params.fov_deg == DEFAULTS.fov_deg


def test_reads_all_calibration_values() -> None:
    params = from_config(
        {
            "road": {
                "narrow_bias_below_m": 7.0,
                "bias_spread_ratio": 1.8,
                "osm_max_distance_m": 42.0,
            }
        }
    )
    assert params.narrow_bias_below_m == 7.0
    assert params.bias_spread_ratio == 1.8
    assert params.osm_max_distance_m == 42.0


def test_invalid_values_fall_back() -> None:
    params = from_config(
        {"road": {"camera_height_m": -1, "fov_deg": "x", "bias_spread_ratio": 0.5}}
    )
    assert params.camera_height_m == DEFAULTS.camera_height_m
    assert params.fov_deg == DEFAULTS.fov_deg
    assert params.bias_spread_ratio == DEFAULTS.bias_spread_ratio


def test_load_missing_file_is_defaults(tmp_path: Path) -> None:
    assert load(tmp_path / "nope.yaml") == DEFAULTS
    assert load(None) == DEFAULTS
