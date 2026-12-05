#!/usr/bin/env python3
"""GitHub Actions 用: 計画 → google_web 取得 → Pages/R2 へ保存。

環境変数:
- JOB_JSON: {origin, destination, waypoints, mode, density_mode, target_images, interval_m}
- RUN_ID: gh-...（R2 の run 名。サイトと共有）
- STORE_URL: https://.../api/store
- STORE_TOKEN: Pages の STORE_TOKEN と同値
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from streetview_route.settings import Settings, find_project_root

ROOT = find_project_root()
SETTINGS = Settings.load()
RUN_DIR = SETTINGS.ci_dir()
PLAN = RUN_DIR / "plan.json"


def place(value: dict) -> str:
    if "lat" in value and "lng" in value:
        return f"{float(value['lat'])},{float(value['lng'])}"
    address = str(value.get("address") or "").strip()
    if not address:
        raise SystemExit("地点が空")
    return address


def run(cmd: list[str]) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=ROOT, check=True)


def main() -> int:
    job = json.loads(os.environ["JOB_JSON"])
    run_id = os.environ["RUN_ID"]
    store_url = os.environ["STORE_URL"]
    store_token = os.environ["STORE_TOKEN"]

    RUN_DIR.mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable,
        "-m",
        "streetview_route",
        "plan",
        "--config",
        str(ROOT / "config.yaml"),
        "--origin",
        place(job["origin"]),
        "--destination",
        place(job["destination"]),
        "--provider",
        "google_web",
        "--density-mode",
        str(job.get("density_mode") or "count"),
        "--out",
        str(PLAN),
    ]
    if job.get("mode"):
        argv += ["--mode", str(job["mode"])]
    for waypoint in job.get("waypoints") or []:
        argv += ["--waypoint", place(waypoint)]
    if str(job.get("density_mode") or "count") == "interval":
        argv += ["--interval", str(float(job.get("interval_m") or 100))]
    else:
        argv += ["--target", str(int(job.get("target_images") or 20))]
    run(argv)

    run(
        [
            sys.executable,
            "-m",
            "streetview_route",
            "fetch",
            "--plan",
            str(PLAN),
            "--out",
            str(RUN_DIR),
        ]
    )

    manifest = json.loads((RUN_DIR / "manifest.json").read_text(encoding="utf-8"))
    rows = [
        item
        for item in manifest.get("items", [])
        if item.get("status") in ("saved", "skipped") and item.get("bytes", 0) > 0
    ]

    def upload(item: dict) -> dict:
        path = RUN_DIR / item["file"]
        payload = {
            "run": run_id,
            "kind": "image",
            "seq": item["seq"],
            "b64": base64.b64encode(path.read_bytes()).decode("ascii"),
        }
        response = httpx.post(
            store_url,
            json=payload,
            headers={"X-Store-Token": store_token},
            timeout=60,
        )
        response.raise_for_status()
        return response.json()

    uploaded = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for result in pool.map(upload, rows):
            uploaded.append(result)
            print(f"stored seq={result['seq']} bytes={result['bytes']}", flush=True)

    by_seq = {row["seq"]: row for row in uploaded}
    items = []
    for item in rows:
        result = by_seq.get(item["seq"])
        if not result:
            continue
        item = dict(item)
        item["r2_key"] = result["r2_key"]
        item["r2_url"] = result["r2_url"]
        items.append(item)

    manifest["items"] = items
    manifest["provider"] = "google_web"
    manifest["license"] = "google-maps-tos"
    manifest["attribution"] = "Google Maps"
    response = httpx.post(
        store_url,
        json={"run": run_id, "kind": "manifest", "manifest": manifest},
        headers={"X-Store-Token": store_token},
        timeout=60,
    )
    response.raise_for_status()
    print("PUBLISHED", response.json().get("manifest_url"), flush=True)
    print(f"RESULT images={len(items)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
