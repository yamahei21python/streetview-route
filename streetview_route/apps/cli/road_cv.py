"""road-cv: 取得済み画像から道路幅・頭上障害物を推定する CLI。

実体は jobs/road_batch。ここは引数・表示・クライアントの後始末だけ。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx

from streetview_route.jobs import road_vlm
from streetview_route.jobs.road_batch import run_batch
from streetview_route.jobs.road_pipeline import NARROW_BIAS_M, PipelineOptions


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

    use_vlm = road_vlm.available() and not args.no_vlm
    vlm_client = httpx.Client() if use_vlm else None
    pano_client = httpx.Client() if args.pano else None

    def print_row(row: dict) -> None:
        print(
            f"{row['seq']:>4} {str(row['geom']):>6} {str(row['nadir']):>6} "
            f"{row['vlm']:>14} {str(row['fused']):>6} {str(row['unc']):>5} "
            f"{(row['conf'] or 0):>5.2f} {str(row['clr']):>6} "
            f"{'yes' if row['wire'] else '-':>4}"
        )

    print(
        f"{'seq':>4} {'geom':>6} {'nadir':>6} {'vlm':>14} {'fused':>6} {'±':>5} "
        f"{'conf':>5} {'clr':>6} {'wire':>4}"
    )
    try:
        result = run_batch(
            manifest_path=Path(args.manifest),
            images_dir=Path(args.images),
            out_dir=Path(args.out),
            options=PipelineOptions(
                use_lines=not args.no_lines,
                camera_height_m=args.camera_height,
                fov_deg=args.fov,
                narrow_bias=args.narrow_bias,
                pano_zoom=args.pano_zoom,
                pano_fov=args.pano_fov,
                use_pano=args.pano,
            ),
            vlm_client=vlm_client,
            pano_client=pano_client,
            use_osm=not args.no_osm,
            limit=args.limit,
            write_overlay=not args.no_overlay,
            on_item=print_row,
        )
    finally:
        if vlm_client is not None:
            vlm_client.close()
        if pano_client is not None:
            pano_client.close()

    if result.get("osm_error"):
        print(f"OSM: {result['osm_error']}。画像結果だけ保存する", file=sys.stderr)
    merged = result.get("merged")
    summary = result.get("summary")
    if merged:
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

    print(f"\nwrote {Path(args.out) / 'road_cv.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
