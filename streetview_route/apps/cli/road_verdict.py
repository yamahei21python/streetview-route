"""road-verdict: 推定結果に車両寸法を当てて通行可否を出す。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from streetview_route.jobs.verdict import PRESETS, Vehicle, judge_route


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="road-verdict")
    parser.add_argument("--results", nargs="+", required=True, help="road_cv.json（複数可）")
    parser.add_argument("--vehicle", default="2t", choices=sorted(PRESETS))
    parser.add_argument("--width", type=float, default=None)
    parser.add_argument("--height", type=float, default=None)
    parser.add_argument("--margin", type=float, default=0.5)
    args = parser.parse_args(argv)

    presets = PRESETS[args.vehicle]
    vehicle = Vehicle(
        presets.name,
        args.width if args.width is not None else presets.width_m,
        args.height if args.height is not None else presets.height_m,
        presets.length_m,
        presets.turn_radius_m,
    )

    records: list[dict] = []
    for path in args.results:
        payload = _load(Path(path))
        run = Path(path).parent.name
        for item in payload.get("items") or []:
            records.append({**item, "seq_label": f"{run}:{item.get('seq')}"})

    result = judge_route(records, vehicle, margin_m=args.margin)
    print(f"vehicle {vehicle.name} 幅{vehicle.width_m}m 高{vehicle.height_m}m / 余裕{args.margin}m")
    print(f"判定 {result['risk']}  内訳 {result['counts']}  最小幅 {result['narrowest_m']}m")
    if result["blocked"]:
        print("通行不可:", result["blocked"])
    if result["caution"]:
        print("要確認  :", result["caution"])
    print(f"{'seq':>4} {'width':>6} {'risk':>8} reasons")
    for item in result["items"]:
        print(
            f"{str(item['seq']):>4} {str(item['width_m']):>6} {item['risk']:>8} "
            f"{' / '.join(item['reasons'])}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
