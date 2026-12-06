#!/usr/bin/env python3
"""GitHub Actions: 既存 run の道幅を後追い計算し、R2 に road_audit.json を置く。

入力（env）:
  AUDIT_RUN    run id（gh-...）
  AUDIT_ITEMS  [{"seq","pano_id","heading_deg","lat","lng"}, ...]
  STORE_URL / STORE_TOKEN  R2 書き込み API
画像は pano_id からサムネイルを直接取り直す（R2 読み出し不要）。
"""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

from streetview_route.jobs.pano_view import render
from streetview_route.providers.pano_tiles import fetch_equirect

from streetview_route.jobs import road_params, road_vlm
from streetview_route.jobs.road_batch import run_batch
from streetview_route.jobs.road_pipeline import PipelineOptions

THUMB_URL = "https://streetviewpixels-pa.clients6.google.com/v1/thumbnail"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"必須環境変数 {name} が未設定")
    return value


def thumbnail_url(pano_id: str, heading_deg: float) -> str:
    yaw = int(round(heading_deg)) % 360
    return (
        f"{THUMB_URL}?cb_client=maps_sv.tactile&panoid={pano_id}"
        f"&w=640&h=640&yaw={yaw}&pitch=0"
    )


def render_forward(
    client: httpx.Client,
    pano_id: str,
    heading_deg: float,
    cache_dir: Path,
) -> bytes | None:
    """サムネイルが 400 の pano を、タイル stitch から前方視点で描き直す。"""
    try:
        equirect = fetch_equirect(client, pano_id, zoom=3, cache_dir=cache_dir)
    except Exception as exc:  # noqa: BLE001 - フォールバック失敗はスキップ
        print(f"render fallback failed {pano_id}: {exc}", file=sys.stderr)
        return None
    image = render(
        equirect, yaw_deg=float(heading_deg), pitch_deg=0.0, fov_deg=90.0, size=640
    )
    buffer = io.BytesIO()
    Image.fromarray(np.asarray(image)).save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def download_images(
    client: httpx.Client, items: list[dict], images_dir: Path, cache_dir: Path
) -> list[dict]:
    images_dir.mkdir(parents=True, exist_ok=True)
    kept: list[dict] = []
    for item in items:
        response = client.get(
            thumbnail_url(str(item["pano_id"]), float(item.get("heading_deg") or 0)),
            headers={"User-Agent": USER_AGENT},
            timeout=30.0,
        )
        content = response.content
        if response.status_code != 200 or len(content) < 4096:
            print(
                f"thumbnail seq={item.get('seq')} HTTP {response.status_code}; タイルから再描画",
                file=sys.stderr,
            )
            content = render_forward(
                client, str(item["pano_id"]), float(item.get("heading_deg") or 0), cache_dir
            ) or b""
        if len(content) < 4096:
            print(f"skip seq={item.get('seq')}", file=sys.stderr)
            continue
        name = f"{int(item['seq']):04d}.jpg"
        (images_dir / name).write_bytes(content)
        kept.append({**item, "file": f"images/{name}"})
    return kept


def main() -> int:
    run_id = _required_env("AUDIT_RUN")
    items = json.loads(_required_env("AUDIT_ITEMS"))
    store_url = _required_env("STORE_URL")
    store_token = _required_env("STORE_TOKEN")
    work = Path(os.environ.get("AUDIT_DIR", ".ci/audit"))
    images_dir = work / "images"
    manifest_path = work / "manifest.json"
    out_dir = work / "cv"

    with httpx.Client() as client:
        kept = download_images(client, items, images_dir, work / "panos")
    if not kept:
        print("画像を取得できず", file=sys.stderr)
        return 1

    manifest = {
        "version": 1,
        "provider": "google_web",
        "items": kept,
        "route": {"legs": []},
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    params = road_params.load("config.yaml")
    with httpx.Client() as vlm_client, httpx.Client() as pano_client:
        run_batch(
            manifest_path=manifest_path,
            images_dir=images_dir,
            out_dir=out_dir,
            options=PipelineOptions(
                use_pano=True,
                camera_height_m=params.camera_height_m,
                fov_deg=params.fov_deg,
                narrow_bias=params.narrow_bias_m,
                narrow_bias_below_m=params.narrow_bias_below_m,
                bias_spread_ratio=params.bias_spread_ratio,
                pano_zoom=params.pano_zoom,
                pano_fov=params.pano_fov,
                osm_max_distance_m=params.osm_max_distance_m,
                image_workers=params.image_workers,
                llm_concurrency=params.llm_concurrency,
                llm_min_interval_s=params.llm_min_interval_s,
                tile_concurrency=params.tile_concurrency,
            ),
            vlm_client=vlm_client if road_vlm.available() else None,
            pano_client=pano_client,
            use_osm=False,
            write_overlay=False,
        )

    audit = json.loads((out_dir / "road_cv.json").read_text(encoding="utf-8"))
    audit["run"] = run_id
    with httpx.Client() as client:
        response = client.post(
            store_url,
            json={"run": run_id, "kind": "audit", "audit": audit},
            headers={"X-Store-Token": store_token},
            timeout=60,
        )
        response.raise_for_status()
        print("audit uploaded", response.json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
