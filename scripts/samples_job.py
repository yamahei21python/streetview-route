#!/usr/bin/env python3
"""GitHub Actions plan job: ルート + 撮像点だけを作る（probe しない）。"""
from __future__ import annotations

import importlib.util
import json
import os
from dataclasses import asdict, replace
from pathlib import Path

from svr.config import image_params_from_config, load_config, route_from_config

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "out" / "ci" / "samples.json"


def load_plan_cli():
    path = ROOT / "scripts" / "plan.py"
    spec = importlib.util.spec_from_file_location("svr_plan_cli", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def place_text(value: dict) -> str:
    if "lat" in value and "lng" in value:
        return f"{float(value['lat'])},{float(value['lng'])}"
    address = str(value.get("address") or "").strip()
    if not address:
        raise SystemExit("地点が空")
    return address


def main() -> int:
    plan_cli = load_plan_cli()
    job = json.loads(os.environ["JOB_JSON"])
    cfg = load_config(ROOT / "config.yaml")
    density = plan_cli.build_density(
        cfg,
        interval_m=job.get("interval_m"),
        target_images=job.get("target_images"),
    )
    if str(job.get("density_mode") or "count") == "interval":
        density = replace(density, target_images=0)
    params = image_params_from_config(cfg)
    mode = job.get("mode") or route_from_config(cfg)["travel_mode_default"]

    planner, _guard, source = plan_cli._wire(
        cfg, out_dir=ROOT / "out" / "ci", provider="google_web"
    )
    try:
        route, samples = planner.prepare(
            plan_cli.parse_place(place_text(job["origin"])),
            plan_cli.parse_place(place_text(job["destination"])),
            [plan_cli.parse_place(place_text(p)) for p in job.get("waypoints") or []],
            mode,
            density,
            params,
        )
    finally:
        closer = getattr(source, "close", None)
        if callable(closer):
            closer()

    payload = {
        "provider": "google_web",
        "mode": mode,
        "route": {
            "travel_mode": route.travel_mode,
            "traffic_model": route.traffic_model,
            "total_distance_m": route.total_distance_m,
            "legs": [
                {
                    "distance_m": leg.distance_m,
                    "points": [[lat, lng] for lat, lng in leg.points],
                    "maneuver_points": [
                        [lat, lng] for lat, lng in leg.maneuver_points
                    ],
                }
                for leg in route.legs
            ],
        },
        "samples": [asdict(sample) for sample in samples],
        "density": asdict(density),
        "image_params": asdict(params),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"samples={len(samples)} route_m={route.total_distance_m:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
