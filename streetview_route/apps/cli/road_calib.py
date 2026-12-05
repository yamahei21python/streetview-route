"""road-calib: こちらの幅推定を、公表されている幅員区分と突き合わせる。

入力:
  --geojson  N13（国土数値情報 道路）の GeoJSON。.zip でもよい
  --results  road-cv が書いた road_cv.json
"""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

from streetview_route.jobs.published_width import (
    WIDTH_CLASS_LABEL,
    compare,
    load_n13,
)


def _load_geojson(path: Path, *, bbox=None) -> list:
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            members = [name for name in archive.namelist() if name.lower().endswith(".geojson")]
            if not members:
                raise SystemExit(f"zip 内に GeoJSON が無い: {path}")
            with archive.open(members[0]) as handle:
                temp = path.with_suffix(".tmp_geojson")
                temp.write_bytes(handle.read())
        try:
            return load_n13(temp, bbox=bbox)
        finally:
            temp.unlink(missing_ok=True)
    return load_n13(path, bbox=bbox)


def _records(payload: dict) -> list[dict]:
    items = payload.get("items") or []
    records = []
    for item in items:
        estimate = item.get("width_m")
        if estimate is None and isinstance(item.get("width"), dict):
            estimate = item["width"].get("width_m")
        if estimate is None:
            estimate = item.get("image_width_m")
        records.append(
            {
                "seq": item.get("seq"),
                "lat": item.get("lat"),
                "lng": item.get("lng"),
                "width_m": estimate,
            }
        )
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="road-calib")
    parser.add_argument("--geojson", required=True, help="N13 GeoJSON（.zip 可）")
    parser.add_argument("--results", required=True, help="road_cv.json")
    parser.add_argument("--out", default="", help="比較 JSON の出力先")
    parser.add_argument("--max-distance", type=float, default=20.0)
    parser.add_argument("--classes", default="", help="評価する幅員区分（例 1,2）")
    args = parser.parse_args(argv)

    payload = json.loads(Path(args.results).read_text(encoding="utf-8"))
    records = _records(payload)
    points = [
        (float(r["lat"]), float(r["lng"]))
        for r in records
        if r.get("lat") is not None and r.get("lng") is not None
    ]
    bbox = None
    path_obj = Path(args.geojson)
    if points:
        pad = 0.01
        bbox = (
            min(p[0] for p in points) - pad,
            min(p[1] for p in points) - pad,
            max(p[0] for p in points) + pad,
            max(p[1] for p in points) + pad,
        )
    roads = _load_geojson(path_obj, bbox=bbox)
    only = {int(v) for v in args.classes.split(",") if v.strip()} or None
    result = compare(
        records, roads, max_distance_m=args.max_distance, only_classes=only
    )

    print(f"{'seq':>4} {'est_m':>6} {'est_class':>14} {'published':>12} {'dist':>5} ok")
    for pair in result["pairs"]:
        print(
            f"{pair.get('seq'):>4} {str(pair.get('estimate_m')):>6} "
            f"{pair.get('estimate_class_label', '-'):>14} "
            f"{pair.get('published_label', '-'):>12} "
            f"{str(pair.get('distance_m')):>5} "
            f"{'o' if pair.get('class_match') else ('x' if pair.get('class_match') is False else '-')}"
        )
    if result["scored"]:
        print(
            f"\nclass match {result['class_match']}/{result['scored']} "
            f"({result['class_match_rate']}) / within ±1 "
            f"{result['within_one_class']}/{result['scored']} ({result['within_one_rate']})"
        )
        print("confusion:", result["confusion"])
    else:
        labels = {
            pair.get("published_class"): 0 for pair in result["pairs"]
        }
        print("公表幅員が「不明」か、道路が見つからない。内訳:", labels)

    if args.out:
        Path(args.out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
