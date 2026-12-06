"""manifest を一括処理する（CLI と GHA 監査が共用）。

- 画像ごとに road_pipeline.analyze_item
- overlay / BEV の書き出し（任意）
- OSM との突合（任意）
- road_cv.json の書き出し
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import httpx
import numpy as np
from PIL import Image, UnidentifiedImageError

from streetview_route.jobs import road_vlm
from streetview_route.jobs.road_audit import merge_all, summarize
from streetview_route.jobs.road_cv import Camera
from streetview_route.jobs.road_overlay import render_overlay
from streetview_route.jobs.road_pipeline import PipelineOptions, analyze_item
from streetview_route.providers import pano_tiles
from streetview_route.providers.overpass import RoadWay, fetch_ways, route_bbox

Progress = Callable[[dict], None]


def load_manifest(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def image_path(images_dir: Path, item: dict) -> Path:
    name = Path(item.get("file") or f"images/{item.get('seq', 0):04d}.jpg").name
    return images_dir / name


def load_osm_ways(out_dir: Path, manifest: dict) -> list[RoadWay]:
    cache = out_dir / "overpass_ways.json"
    if cache.is_file():
        payload = json.loads(cache.read_text(encoding="utf-8"))
        return [
            RoadWay(
                osm_id=int(item["osm_id"]),
                tags=dict(item.get("tags") or {}),
                points=[(float(point[0]), float(point[1])) for point in item["points"]],
            )
            for item in payload
        ]
    points = [
        (float(point[0]), float(point[1]))
        for leg in manifest.get("route", {}).get("legs", [])
        for point in leg.get("points", [])
    ]
    with httpx.Client() as client:
        ways = fetch_ways(client, route_bbox(points))
    cache.write_text(
        json.dumps(
            [
                {"osm_id": way.osm_id, "tags": way.tags, "points": way.points}
                for way in ways
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return ways


def _row(record: dict) -> dict:
    width = record["width"]
    overhead = record["overhead"]
    vlm_class = (width.get("vlm") or {}).get("width_class", "-")
    nadir = width.get("nadir") or {}
    return {
        "seq": record["seq"],
        "geom": record.get("_geometry_width"),
        "nadir": nadir.get("width_m", "-"),
        "vlm": road_vlm.CLASS_LABEL.get(vlm_class, vlm_class),
        "fused": width.get("width_m"),
        "unc": width.get("uncertainty_m"),
        "conf": width.get("confidence"),
        "clr": overhead.get("min_clearance_m"),
        "wire": bool(overhead.get("wires", {}).get("present")),
    }


def run_batch(
    *,
    manifest_path: Path,
    images_dir: Path,
    out_dir: Path,
    options: PipelineOptions,
    vlm_client: httpx.Client | None = None,
    pano_client: httpx.Client | None = None,
    use_osm: bool = True,
    limit: int = 0,
    write_overlay: bool = True,
    on_item: Progress | None = None,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(manifest_path)
    items = manifest.get("items") or []
    if limit:
        items = items[:limit]
    pano_cache = out_dir / "panos"

    # レート制限（BAN 回避）。画像並列の前に全体の上限を決める。
    road_vlm.configure_rate_limit(
        concurrency=options.llm_concurrency,
        min_interval_s=options.llm_min_interval_s,
    )
    pano_tiles.configure_tile_concurrency(options.tile_concurrency)

    cam: Camera | None = None
    for item in items:
        probe = image_path(images_dir, item)
        if not probe.is_file():
            continue
        try:
            with Image.open(probe) as image:
                first = np.asarray(image.convert("RGB"))
        except (UnidentifiedImageError, OSError):
            continue
        cam = Camera(
            width=first.shape[1],
            height=first.shape[0],
            fov_deg=options.fov_deg,
            camera_height_m=options.camera_height_m,
        )
        break

    report_lock = threading.Lock()

    def process(item: dict) -> dict:
        path = image_path(images_dir, item)
        if not path.is_file():
            return {"seq": item.get("seq"), "error": f"missing {path}"}
        try:
            with Image.open(path) as image:
                rgb = np.asarray(image.convert("RGB"))
        except (UnidentifiedImageError, OSError):
            return {"seq": item.get("seq"), "error": "画像を読めない"}
        if cam is None:
            return {"seq": item.get("seq"), "error": "カメラ寸法を決められない"}
        record = analyze_item(
            cam,
            rgb,
            item,
            image_path=path,
            options=options,
            vlm_client=vlm_client,
            pano_client=pano_client,
            pano_cache=pano_cache,
        )
        bev = record.pop("_bev", None)
        geometry_width = record.pop("_geometry_width", None)
        record["_geometry_width"] = geometry_width
        seq = record["seq"]
        if write_overlay and bev is not None:
            render_overlay(rgb, cam, record).save(out_dir / f"{seq:04d}.overlay.jpg")
            Image.fromarray(bev.rgb).save(out_dir / f"{seq:04d}.bev.png")
        if on_item is not None:
            with report_lock:
                on_item(_row(record))
        record.pop("_geometry_width", None)
        return record

    workers = max(1, int(options.image_workers))
    if workers > 1 and len(items) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            records = list(pool.map(process, items))
    else:
        records = [process(item) for item in items]

    merged = None
    summary = None
    if use_osm:
        try:
            ways = load_osm_ways(out_dir, manifest)
        except Exception as exc:  # noqa: BLE001 - OSM が落ちても画像結果は残す
            ways = []
            records_error = str(exc)
        else:
            records_error = None
        if ways:
            merged = merge_all(
                items,
                {int(r["seq"]): r for r in records if "seq" in r},
                ways,
                max_distance_m=options.osm_max_distance_m,
            )
            summary = summarize(merged)
    else:
        records_error = None

    payload = {
        "camera": (
            {
                "width": cam.width,
                "height": cam.height,
                "fov_deg": cam.fov_deg,
                "camera_height_m": cam.camera_height_m,
            }
            if cam
            else None
        ),
        "manifest": str(manifest_path),
        "items": merged if merged is not None else records,
        "summary": summary,
    }
    (out_dir / "road_cv.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "payload": payload,
        "records": records,
        "merged": merged,
        "summary": summary,
        "osm_error": records_error,
    }
