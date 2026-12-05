#!/usr/bin/env python3
"""GitHub Actions merge job: shard fragments を統合し manifest/latest を公開。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import httpx

from streetview_route.settings import Settings, find_project_root

ROOT = find_project_root()
SETTINGS = Settings.load()
OUT_DIR = SETTINGS.ci_dir()


def main() -> int:
    run_id = os.environ["RUN_ID"]
    store_url = os.environ["STORE_URL"]
    store_token = os.environ["STORE_TOKEN"]
    samples_path = Path(os.environ.get("SAMPLES_JSON", str(OUT_DIR / "samples.json")))
    fragments_dir = Path(os.environ.get("FRAGMENTS_DIR", str(OUT_DIR)))

    data = json.loads(samples_path.read_text(encoding="utf-8"))
    route = data["route"]

    items: list[dict] = []
    holes: list[dict] = []
    for path in sorted(fragments_dir.glob("fragment-*.json")):
        fragment = json.loads(path.read_text(encoding="utf-8"))
        items.extend(fragment.get("items") or [])
        holes.extend(fragment.get("holes") or [])

    items.sort(key=lambda row: row.get("seq", 0))
    seen: set[str] = set()
    unique: list[dict] = []
    for row in items:
        if row.get("status") != "saved":
            continue
        pano = row.get("pano_id")
        key = pano or f"{row.get('lat')!r},{row.get('lng')!r}"
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)

    manifest = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": "google_web",
        "license": "google-maps-tos",
        "attribution": "Google Maps",
        "route": route,
        "items": unique,
    }
    response = httpx.post(
        store_url,
        json={"run": run_id, "kind": "manifest", "manifest": manifest},
        headers={"X-Store-Token": store_token},
        timeout=60,
    )
    response.raise_for_status()
    print("PUBLISHED", response.json().get("manifest_url"), flush=True)
    print(
        f"RESULT images={len(unique)} holes={len(holes)} shards={len(list(fragments_dir.glob('fragment-*.json')))}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
