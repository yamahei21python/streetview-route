"""1枚分の解析編成（解析 → LLM → nadir → 融合 → 補正）。IO を書かない。

CLI と GHA 監査の両方から呼ぶ。出力は record 辞書のみ（描画・保存は呼び出し側）。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np

from streetview_route.jobs import road_nadir, road_vlm
from streetview_route.jobs.road_cv import Camera, analyze
from streetview_route.jobs.road_types import SampleRecord
from streetview_route.providers.pano_tiles import fetch_equirect

# 狭い道は白線が無く、側溝・路肩まで拾って約1.8m過大になる。
# N13 校正（狭道3本・41点）: 補正なし 級一致34% → 1.8m補正で 76%、±1級 98%、MAE 1.16m。
NARROW_BIAS_M = 1.8
NARROW_BIAS_BELOW_M = 6.0
# 幅のばらつき（p90/p10）がこれ以上なら、交差点など広い区間の混入とみなして補正する。
BIAS_SPREAD_RATIO = 1.4


@dataclass
class PipelineOptions:
    use_lines: bool = True
    camera_height_m: float = 2.5
    fov_deg: float = 90.0
    narrow_bias: float = NARROW_BIAS_M
    narrow_bias_below_m: float = NARROW_BIAS_BELOW_M
    bias_spread_ratio: float = BIAS_SPREAD_RATIO
    pano_zoom: int = 3
    pano_fov: float = 140.0
    osm_max_distance_m: float = 30.0
    image_workers: int = 1  # スレッド並列は GIL で逆効果
    llm_concurrency: int = 2
    llm_min_interval_s: float = 0.0
    tile_concurrency: int = 8
    use_pano: bool = False


def spread_ratio(width: dict) -> float | None:
    """8-18m の幅の p90/p10。交差点で広い区間が混じるほど大きい。"""
    samples = width.get("samples") or []
    if len(samples) < 10:
        return None
    values = np.asarray([item["width_m"] for item in samples], dtype=np.float64)
    low = max(float(np.percentile(values, 10)), 0.1)
    return float(np.percentile(values, 90)) / low


def bias_needed(
    spread: float | None,
    *,
    spread_threshold: float,
    scene_bias: bool = False,
) -> bool:
    """幅のばらつき、または LLM の交差点/開口判定で補正する。"""
    return spread is None or spread > spread_threshold or scene_bias


def analyze_item(
    cam: Camera,
    rgb: np.ndarray,
    item: dict,
    *,
    image_path: Path,
    options: PipelineOptions,
    vlm_client: httpx.Client | None = None,
    pano_client: httpx.Client | None = None,
    pano_cache: Path | None = None,
) -> SampleRecord:
    """1枚分の record を返す。bev は含めない（描画用に `_bev` で返す）。"""
    # LLM を先に呼び、幅の集約方法と nadir の橋渡し幅を決める。
    vlm: dict | None = None
    vlm_error: str | None = None
    if vlm_client is not None:
        try:
            vlm = road_vlm.ask_road(
                vlm_client,
                image_path.read_bytes(),
                camera_height_m=options.camera_height_m,
                fov_deg=options.fov_deg,
            )
        except road_vlm.VlmError as exc:
            vlm_error = str(exc)
    rules = road_vlm.scene_rules(vlm or {})
    result = analyze(
        cam, rgb, use_lines=options.use_lines, prefer=rules["prefer"]
    )
    if vlm_error is not None:
        result["vlm_error"] = vlm_error
    bev = result.get("bev")

    if pano_client is not None and item.get("pano_id"):
        try:
            equirect = fetch_equirect(
                pano_client,
                str(item["pano_id"]),
                zoom=options.pano_zoom,
                cache_dir=pano_cache,
            )
            nadir = road_nadir.measure_equirect(
                equirect,
                camera_height_m=options.camera_height_m,
                fov_deg=options.pano_fov,
                bridge_px=road_nadir.bridge_for_lanes((vlm or {}).get("lanes")),
            )
            result["width"] = road_nadir.merge_nadir(result["width"], nadir)
        except (httpx.HTTPError, ValueError, OSError, RuntimeError) as exc:
            # パノラマ失敗でも前方推定は残す。
            result["pano_error"] = str(exc)

    geometry_width = result["width"].get("geometry_width_m")
    if geometry_width is None:
        geometry_width = result["width"].get("width_m")
    if vlm is not None:
        result["width"] = road_vlm.fuse(result["width"], vlm)

    raw_width = result["width"].get("width_m")
    result["width"]["scene_rules"] = rules
    spread = spread_ratio(result["width"])
    result["width"]["spread_ratio"] = round(spread, 2) if spread is not None else None
    # ばらつきが小さい（一様な道路）なら補正しない。交差点の混入時だけ引く。
    scene_bias = vlm is not None and bool(rules["bias"])
    need_bias = bias_needed(
        spread,
        spread_threshold=options.bias_spread_ratio,
        scene_bias=scene_bias,
    )
    if (
        options.narrow_bias > 0
        and need_bias
        and raw_width is not None
        and raw_width < options.narrow_bias_below_m
    ):
        corrected = max(0.5, float(raw_width) - options.narrow_bias)
        result["width"]["raw_width_m"] = raw_width
        result["width"]["width_m"] = round(corrected, 2)
        result["width"]["bias_correction_m"] = round(raw_width - corrected, 2)

    seq = int(item.get("seq", 0))
    record = {
        "seq": seq,
        "lat": item.get("lat"),
        "lng": item.get("lng"),
        "heading_deg": item.get("heading_deg"),
        "file": image_path.name,
        **{key: value for key, value in result.items() if key != "bev"},
    }
    if bev is not None:
        record["_bev"] = bev
    record["_geometry_width"] = geometry_width
    return record
