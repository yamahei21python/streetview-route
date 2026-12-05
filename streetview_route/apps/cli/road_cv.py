"""road-cv: 取得済み画像から道路幅・頭上障害物を推定する CLI。

manifest.json の items を読み、画像 → 解析 → OSM と突き合わせ → overlay/JSON。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx
import numpy as np
from PIL import Image, ImageDraw, UnidentifiedImageError

from streetview_route.jobs import road_nadir, road_vlm
from streetview_route.jobs.road_audit import merge_all, summarize
from streetview_route.jobs.road_cv import (
    Camera,
    analyze,
    ground_to_pixel,
)
from streetview_route.providers.overpass import RoadWay, fetch_ways, route_bbox
from streetview_route.providers.pano_tiles import fetch_equirect

# 狭い道は白線が無く、側溝・路肩まで拾って約1.8m過大になる。
# N13 校正（狭道3本・41点）: 補正なし 級一致34% → 1.8m補正で 76%、±1級 98%、MAE 1.16m。
# 広い道は外側線で止まるので補正しない（class 3 は 8/8 一致）。
NARROW_BIAS_M = 1.8
NARROW_BIAS_BELOW_M = 6.0
# 幅のばらつき（p90/p10）がこれ以上なら、交差点など広い区間の混入とみなして補正する。
BIAS_SPREAD_RATIO = 1.4

def _spread_ratio(width: dict) -> float | None:
    """8-18m の幅の p90/p10。交差点で広い区間が混じるほど大きい。"""
    samples = width.get("samples") or []
    if len(samples) < 10:
        return None
    values = np.asarray([item["width_m"] for item in samples], dtype=np.float64)
    low = max(float(np.percentile(values, 10)), 0.1)
    return float(np.percentile(values, 90)) / low


CLASS_LABEL = {
    "narrow": "狭(〜3.5)",
    "one_lane": "1車線(3.5-5.5)",
    "two_lane": "2車線(5.5-8)",
    "wide": "広(8-12)",
    "very_wide": "超広(12〜)",
    "unknown": "不明",
}


def _load_manifest(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _image_path(images_dir: Path, item: dict) -> Path:
    name = Path(item.get("file") or f"images/{item['seq']:04d}.jpg").name
    return images_dir / name


def _overlay(rgb: np.ndarray, cam: Camera, result: dict) -> Image.Image:
    image = Image.fromarray(rgb)
    draw = ImageDraw.Draw(image)
    width = result["width"]
    overhead = result["overhead"]

    for sample in width.get("samples", []):
        z = sample["z_m"]
        for x in (sample["left_m"], sample["right_m"]):
            u, v = ground_to_pixel(cam, x, z)
            if 0 <= u < cam.width and 0 <= v < cam.height:
                draw.ellipse([u - 2, v - 2, u + 2, v + 2], outline=(0, 255, 90), width=1)

    for band in overhead["structures"]:
        draw.rectangle(
            [band["left_u"], band["top_v"], band["right_u"], band["bottom_v"]],
            outline=(255, 40, 40),
            width=2,
        )
        if band.get("ground_v"):
            for column in (band["left_u"], band["right_u"]):
                draw.line(
                    [(column, band["bottom_v"]), (column, band["ground_v"])],
                    fill=(255, 40, 40),
                    width=1,
                )
        label = (
            f"clearance {band['clearance_m']:.2f} m"
            if band.get("clearance_m") is not None
            else "structure? clearance unknown"
        )
        draw.text((band["left_u"], max(0, band["top_v"] - 12)), label, fill=(255, 40, 40))

    for band in overhead["unresolved"]:
        draw.rectangle(
            [band["left_u"], band["top_v"], band["right_u"], band["bottom_v"]],
            outline=(255, 190, 0),
            width=1,
        )

    lines = [
        f"width {width['width_m']} +/- {width.get('uncertainty_m', 0)} m  "
        f"[{width.get('width_class')}] {width.get('method')}"
        if width.get("width_m") is not None
        else "width: not measurable",
        f"min clearance {overhead['min_clearance_m']} m"
        if overhead.get("min_clearance_m") is not None
        else "min clearance: unknown",
        "wires: yes" if overhead.get("wires", {}).get("present") else "wires: no",
        f"h_cam {cam.camera_height_m:.2f} m / fov {cam.fov_deg:.0f}",
    ]
    for index, text in enumerate(lines):
        draw.text((6, 6 + index * 14), text, fill=(0, 255, 255))
    return image


def _osm_ways(out_dir: Path, manifest: dict) -> list[RoadWay]:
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="road-cv")
    parser.add_argument("--manifest", required=True, help="manifest.json")
    parser.add_argument("--images", required=True, help="画像ディレクトリ")
    parser.add_argument("--out", required=True, help="出力ディレクトリ")
    parser.add_argument("--camera-height", type=float, default=2.5)
    parser.add_argument("--fov", type=float, default=90.0)
    parser.add_argument("--limit", type=int, default=0, help="先頭 N 枚だけ")
    parser.add_argument("--no-overlay", action="store_true")
    parser.add_argument("--no-lines", action="store_true", help="白線方式を使わない")
    parser.add_argument("--no-osm", action="store_true", help="Overpass を使わない")
    parser.add_argument("--no-vlm", action="store_true", help="Gemini 判定を使わない")
    parser.add_argument(
        "--narrow-bias",
        type=float,
        default=NARROW_BIAS_M,
        help="6m未満から引く補正量（0で無効）",
    )
    parser.add_argument("--pano", action="store_true", help="パノラマを stitch し nadir 幅も測る")
    parser.add_argument("--pano-zoom", type=int, default=3)
    parser.add_argument("--pano-fov", type=float, default=140.0)
    args = parser.parse_args(argv)

    manifest_path = Path(args.manifest)
    images_dir = Path(args.images)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = _load_manifest(manifest_path)
    items = manifest.get("items") or []
    if args.limit:
        items = items[: args.limit]

    use_vlm = road_vlm.available() and not args.no_vlm
    vlm_client = httpx.Client() if use_vlm else None
    pano_client = httpx.Client() if args.pano else None
    pano_cache = out_dir / "panos"
    cam: Camera | None = None
    records: list[dict] = []
    print(
        f"{'seq':>4} {'geom':>6} {'nadir':>6} {'vlm':>14} {'fused':>6} {'±':>5} "
        f"{'conf':>5} {'clr':>6} {'wire':>4}"
    )
    for item in items:
        path = _image_path(images_dir, item)
        if not path.is_file():
            records.append({"seq": item.get("seq"), "error": f"missing {path}"})
            continue
        rgb = np.asarray(Image.open(path).convert("RGB"))
        if cam is None:
            cam = Camera(
                width=rgb.shape[1],
                height=rgb.shape[0],
                fov_deg=args.fov,
                camera_height_m=args.camera_height,
            )
        result = analyze(cam, rgb, use_lines=not args.no_lines)
        # LLM を先に呼び、車線数で nadir の橋渡し幅を決める（1車線は中央線が無い）。
        vlm: dict | None = None
        if vlm_client is not None:
            try:
                vlm = road_vlm.ask_road(vlm_client, path.read_bytes())
            except road_vlm.VlmError as exc:
                result["vlm_error"] = str(exc)
        if pano_client is not None and item.get("pano_id"):
            try:
                equirect = fetch_equirect(
                    pano_client,
                    str(item["pano_id"]),
                    zoom=args.pano_zoom,
                    cache_dir=pano_cache,
                )
                nadir = road_nadir.measure_equirect(
                    equirect,
                    camera_height_m=args.camera_height,
                    fov_deg=args.pano_fov,
                    bridge_px=road_nadir.bridge_for_lanes((vlm or {}).get("lanes")),
                )
                result["width"] = road_nadir.merge_nadir(result["width"], nadir)
            except (httpx.HTTPError, ValueError, OSError, RuntimeError, UnidentifiedImageError) as exc:
                # パノラマ失敗でも前方推定は残す。想定外バグは握り潰さない。
                result["pano_error"] = str(exc)
        geometry_width = result["width"].get("geometry_width_m")
        if geometry_width is None:
            geometry_width = result["width"].get("width_m")
        if vlm is not None:
            result["width"] = road_vlm.fuse(result["width"], vlm)
        raw_width = result["width"].get("width_m")
        rules = road_vlm.scene_rules(vlm or {})
        result["width"]["scene_rules"] = rules
        spread = _spread_ratio(result["width"])
        result["width"]["spread_ratio"] = round(spread, 2) if spread is not None else None
        # ばらつきが小さい（一様な道路）なら補正しない。交差点の混入時だけ引く。
        need_bias = spread is None or spread > BIAS_SPREAD_RATIO
        if (
            args.narrow_bias > 0
            and need_bias
            and raw_width is not None
            and raw_width < NARROW_BIAS_BELOW_M
        ):
            corrected = max(0.5, float(raw_width) - args.narrow_bias)
            result["width"]["raw_width_m"] = raw_width
            result["width"]["width_m"] = round(corrected, 2)
            result["width"]["bias_correction_m"] = round(raw_width - corrected, 2)
        bev = result["bev"]
        seq = int(item.get("seq", len(records)))
        record = {
            "seq": seq,
            "lat": item.get("lat"),
            "lng": item.get("lng"),
            "heading_deg": item.get("heading_deg"),
            "file": path.name,
            **{key: value for key, value in result.items() if key != "bev"},
        }
        records.append(record)
        if not args.no_overlay:
            _overlay(rgb, cam, result).save(out_dir / f"{seq:04d}.overlay.jpg")
            Image.fromarray(bev.rgb).save(out_dir / f"{seq:04d}.bev.png")
        width = result["width"]
        overhead = result["overhead"]
        vlm_class = (width.get("vlm") or {}).get("width_class", "-")
        nadir = width.get("nadir") or {}
        print(
            f"{seq:>4} {str(geometry_width):>6} {str(nadir.get('width_m', '-')):>6} "
            f"{road_vlm.CLASS_LABEL.get(vlm_class, vlm_class):>14} "
            f"{str(width['width_m']):>6} {str(width.get('uncertainty_m')):>5} "
            f"{width['confidence']:>5.2f} "
            f"{str(overhead['min_clearance_m']):>6} "
            f"{'yes' if overhead.get('wires', {}).get('present') else '-':>4}"
        )

    if vlm_client is not None:
        vlm_client.close()
    if pano_client is not None:
        pano_client.close()

    merged = None
    summary = None
    if not args.no_osm:
        try:
            ways = _osm_ways(out_dir, manifest)
        except httpx.HTTPError as exc:
            print(f"OSM: 通信失敗（{exc}）。画像結果だけ保存する", file=sys.stderr)
            ways = []
        except json.JSONDecodeError as exc:
            print(f"OSM: キャッシュJSON不正（{exc}）。画像結果だけ保存する", file=sys.stderr)
            ways = []
        except (OSError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            print(f"OSM: データ処理失敗（{exc}）。画像結果だけ保存する", file=sys.stderr)
            ways = []
        if ways:
            merged = merge_all(items, {int(r["seq"]): r for r in records if "seq" in r}, ways)
            summary = summarize(merged)
            print()
            print(f"{'seq':>4} {'OSM class':>12} {'expected':>8} {'img':>6} {'risk':>8} flags")
            for record in merged:
                osm = record.get("osm") or {}
                print(
                    f"{record['seq']:>4} {osm.get('highway', '-'):>12} "
                    f"{str(osm.get('expected_width_m', '-')):>8} "
                    f"{str(record.get('image_width_m')):>6} "
                    f"{record['risk']:>8} {' / '.join(record['flags'])}"
                )
            print(f"\nrisk {summary['risk_counts']} / review {summary['review_seqs']}")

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
    print(f"\nwrote {out_dir / 'road_cv.json'}")
    return 0
if __name__ == "__main__":
    sys.exit(main())
