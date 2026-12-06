"""道路解析の運用値。config.yaml の `road` 節を読み、無ければ既定値。

算法の画素閾値はここに入れない（コード資産）。ここは運用で変える値だけ。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from streetview_route.config import load_config


@dataclass(frozen=True)
class RoadParams:
    camera_height_m: float = 2.5
    fov_deg: float = 90.0
    narrow_bias_m: float = 1.8
    narrow_bias_below_m: float = 6.0
    bias_spread_ratio: float = 1.4
    pano_zoom: int = 3
    pano_fov: float = 140.0
    osm_max_distance_m: float = 30.0
    image_workers: int = 1  # スレッド並列は GIL で逆効果（実測 2倍遅い）
    llm_concurrency: int = 2
    llm_min_interval_s: float = 0.0
    tile_concurrency: int = 8


DEFAULTS = RoadParams()


def _number(value, default: float, *, minimum: float | None = None) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if minimum is not None and number < minimum:
        return default
    return number


def from_config(config: dict | None) -> RoadParams:
    section = (config or {}).get("road")
    if not isinstance(section, dict):
        return DEFAULTS
    return RoadParams(
        camera_height_m=_number(
            section.get("camera_height_m"), DEFAULTS.camera_height_m, minimum=1.0
        ),
        fov_deg=_number(section.get("fov_deg"), DEFAULTS.fov_deg, minimum=10.0),
        narrow_bias_m=_number(
            section.get("narrow_bias_m"), DEFAULTS.narrow_bias_m, minimum=0.0
        ),
        narrow_bias_below_m=_number(
            section.get("narrow_bias_below_m"),
            DEFAULTS.narrow_bias_below_m,
            minimum=0.0,
        ),
        bias_spread_ratio=_number(
            section.get("bias_spread_ratio"), DEFAULTS.bias_spread_ratio, minimum=1.0
        ),
        pano_zoom=int(
            _number(section.get("pano_zoom"), DEFAULTS.pano_zoom, minimum=0.0)
        ),
        pano_fov=_number(section.get("pano_fov"), DEFAULTS.pano_fov, minimum=10.0),
        osm_max_distance_m=_number(
            section.get("osm_max_distance_m"), DEFAULTS.osm_max_distance_m, minimum=1.0
        ),
        image_workers=int(
            _number(section.get("image_workers"), DEFAULTS.image_workers, minimum=1.0)
        ),
        llm_concurrency=int(
            _number(section.get("llm_concurrency"), DEFAULTS.llm_concurrency, minimum=1.0)
        ),
        llm_min_interval_s=_number(
            section.get("llm_min_interval_s"), DEFAULTS.llm_min_interval_s, minimum=0.0
        ),
        tile_concurrency=int(
            _number(section.get("tile_concurrency"), DEFAULTS.tile_concurrency, minimum=1.0)
        ),
    )


def load(path: str | Path | None) -> RoadParams:
    """config を読む。None か存在しないパスなら既定値。"""
    if path is None:
        return DEFAULTS
    file_path = Path(path)
    if not file_path.is_file():
        return DEFAULTS
    return from_config(load_config(file_path))
