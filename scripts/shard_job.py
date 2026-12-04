#!/usr/bin/env python3
"""GitHub Actions shard job: 担当点だけ probe → 画像GET（並列）→ R2 保存。"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import httpx

from svr.core.types import (
    DensityConfig,
    ImageParams,
    LegGeometry,
    RouteGeometry,
    SamplePoint,
)

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out" / "ci"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
WORKERS = 8


def load_plan_cli():
    path = ROOT / "scripts" / "plan.py"
    spec = importlib.util.spec_from_file_location("svr_plan_cli", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def route_from_payload(payload: dict) -> RouteGeometry:
    legs = []
    for leg in payload["legs"]:
        legs.append(
            LegGeometry(
                points=tuple(tuple(p) for p in leg["points"]),
                distance_m=float(leg["distance_m"]),
                maneuver_points=tuple(tuple(p) for p in leg.get("maneuver_points", [])),
            )
        )
    return RouteGeometry(
        legs=tuple(legs),
        travel_mode=str(payload.get("travel_mode") or ""),
        total_distance_m=float(payload.get("total_distance_m") or 0.0),
        traffic_model=str(payload.get("traffic_model") or ""),
    )


def store_image(client: httpx.Client, store_url: str, token: str, run_id: str, item: dict) -> dict:
    payload = {
        "run": run_id,
        "kind": "image",
        "seq": item["seq"],
        "b64": item["b64"],
    }
    response = client.post(
        store_url,
        json=payload,
        headers={"X-Store-Token": token},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def main() -> int:
    samples_path = Path(os.environ.get("SAMPLES_JSON", str(OUT_DIR / "samples.json")))
    run_id = os.environ["RUN_ID"]
    store_url = os.environ["STORE_URL"]
    store_token = os.environ["STORE_TOKEN"]
    shard = int(os.environ["SHARD_INDEX"])
    shards = int(os.environ["SHARD_COUNT"])

    data = json.loads(samples_path.read_text(encoding="utf-8"))
    route = route_from_payload(data["route"])
    all_samples = [SamplePoint(**row) for row in data["samples"]]
    assigned = [s for s in all_samples if s.index % shards == shard]
    params = ImageParams(**data["image_params"])
    _density = DensityConfig(**data.get("density", {}))

    plan_cli = load_plan_cli()
    planner, _guard, source = plan_cli._wire(
        plan_cli.load_config(ROOT / "config.yaml"),
        out_dir=OUT_DIR,
        provider="google_web",
    )
    try:
        planner._route = route
        planner.probe_samples(assigned, params, probe_cache=False)
        planner.mark_duplicates(assigned)
        planner.attach_image_urls(assigned)
    finally:
        closer = getattr(source, "close", None)
        if callable(closer):
            closer()

    targets = [s for s in assigned if s.status == "ok" and s.image_url]
    print(f"shard={shard}/{shards} assigned={len(assigned)} ok={len(targets)}", flush=True)

    def fetch(item: SamplePoint) -> dict:
        row = {
            "seq": item.index,
            "pano_id": item.pano_id,
            "captured_date": item.captured_date,
            "lat": item.lat,
            "lng": item.lng,
            "heading_deg": item.heading_deg,
            "file": f"images/{item.index:04d}.jpg",
            "bytes": 0,
            "status": "failed",
            "error": None,
        }
        try:
            response = httpx.get(
                item.image_url, headers={"User-Agent": UA}, timeout=60
            )
            if response.status_code != 200:
                row["error"] = f"HTTP {response.status_code}"
                return row
            ctype = response.headers.get("content-type", "")
            if ctype and not ctype.lower().startswith("image/"):
                row["error"] = f"content-type: {ctype}"
                return row
            body = response.content
            if not body:
                row["error"] = "空 body"
                return row
            with httpx.Client() as client:
                stored = store_image(
                    client,
                    store_url,
                    store_token,
                    run_id,
                    {"seq": item.index, "b64": base64.b64encode(body).decode("ascii")},
                )
            row.update(
                bytes=len(body),
                status="saved",
                r2_key=stored["r2_key"],
                r2_url=stored["r2_url"],
            )
            return row
        except Exception as exc:  # noqa: BLE001
            row["error"] = f"{type(exc).__name__}: {exc}"
            return row

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        items = list(pool.map(fetch, targets))

    fragment = {
        "shard": shard,
        "shards": shards,
        "items": items,
        "holes": [
            {"seq": s.index, "reason": s.skip_reason}
            for s in assigned
            if s.status == "hole"
        ],
    }
    out = OUT_DIR / f"fragment-{shard}.json"
    out.write_text(json.dumps(fragment, ensure_ascii=False), encoding="utf-8")
    saved = sum(1 for row in items if row["status"] == "saved")
    print(f"shard={shard} saved={saved} failed={len(items) - saved}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
