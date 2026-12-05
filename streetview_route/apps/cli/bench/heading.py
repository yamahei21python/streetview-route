#!/usr/bin/env python3
"""複数ルートで Gemini の道路向き選択を試す開発用ベンチ（画像は保存しない）。

env:
  SVR_API_TOKEN   Vercel の API token
  GEMINI_API_KEY  Google AI Studio key
  SVR_API_BASE    既定 https://streetview-route.vercel.app
"""
from __future__ import annotations

import base64
import json
import os
import statistics
import sys

import httpx

ROUTES = [
    ("yanaka", 35.72766, 139.76700, 35.71997, 139.76066),
    ("asakusa", 35.71480, 139.79670, 35.71000, 139.80100),
    ("ginza", 35.67170, 139.76500, 35.67600, 139.77000),
    ("tama", 35.64100, 139.69900, 35.63700, 139.70400),
]
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"


def thumb_url(pano: str, yaw: int, size: int = 256) -> str:
    return (
        "https://streetviewpixels-pa.clients6.google.com/v1/thumbnail"
        f"?cb_client=maps_sv.tactile&panoid={pano}&w={size}&h={size}"
        f"&yaw={yaw}&pitch=0"
    )


def yaw_url(url: str, yaw: int, size: int = 256) -> str:
    import re

    url = re.sub(r"-w\d+-h\d+", f"-w{size}-h{size}", url, count=1)
    url = re.sub(r"w=\d+", f"w={size}", url, count=1)
    url = re.sub(r"h=\d+", f"h={size}", url, count=1)
    url = re.sub(r"-ya\d+", f"-ya{yaw}", url, count=1)
    url = re.sub(r"yaw=\d+", f"yaw={yaw}", url, count=1)
    return url


def gemini_pick(client: httpx.Client, key: str, pano: str, base: int) -> tuple[int, float] | None:
    candidates = list(dict.fromkeys([base] + list(range(0, 360, 45))))
    inputs = [{"type": "text", "text": "Candidate street views. Choose the image facing straight down the road.\n"}]
    loaded=[]
    for yaw in candidates:
        response = client.get(thumb_url(pano, yaw), headers={"User-Agent": UA}, timeout=30)
        if response.status_code != 200:
            continue
        loaded.append(yaw)
        inputs.append({"type": "text", "text": f"Candidate yaw_{yaw}:\n"})
        inputs.append({"type": "image", "data": base64.b64encode(response.content).decode(), "mime_type": "image/jpeg", "resolution": "low"})
    if len(loaded) < 2:
        return None
    body = {
        "model": "gemini-decision-1",
        "input": inputs,
        "questions": {"road": {"type": "choice", "instructions": "Which candidate is facing forward along the street with the roadway centered ahead? Do not choose a backward/side view.", "criteria": {f"yaw_{y}": "Faces straight down the roadway." for y in loaded}}},
    }
    response = client.post("https://generativelanguage.googleapis.com/v1beta/decisions", headers={"x-goog-api-key": key, "content-type": "application/json"}, json=body, timeout=90)
    if response.status_code != 200:
        print("gemini", response.status_code, response.text[:120], file=sys.stderr)
        return None
    answer = response.json()["answers"]["road"]
    probabilities = answer.get("probabilities") or {}
    scored = [(yaw, float(probabilities.get(f"yaw_{yaw}", 0.0))) for yaw in loaded]
    max_p = max((p for _y, p in scored), default=0.0)
    if max_p <= 0:
        return None
    eligible = [(y, p) for y, p in scored if p >= max_p * 0.5]
    yaw, conf = min(eligible, key=lambda item: abs((item[0] - base + 180) % 360 - 180))
    return yaw, conf


def main() -> int:
    api = os.environ["SVR_API_TOKEN"]
    key = os.environ["GEMINI_API_KEY"]
    base_url = os.environ.get("SVR_API_BASE", "https://streetview-route.vercel.app")
    all_conf = []
    changed = 0
    total = 0
    with httpx.Client(timeout=180) as client:
        for name, olat, olng, dlat, dlng in ROUTES:
            response = client.post(
                base_url + "/api/plan",
                headers={"x-api-token": api, "content-type": "application/json"},
                json={"origin": {"lat": olat, "lng": olng}, "destination": {"lat": dlat, "lng": dlng}, "mode": "WALK", "provider": "google_static", "density_mode": "count", "target_images": 12, "interval_m": 100},
            )
            if response.status_code != 200:
                print(name, "plan", response.status_code, file=sys.stderr)
                continue
            samples = [s for s in response.json()["plan"]["samples"] if s["status"] == "ok"]
            step = max(1, len(samples) // 5)
            picked = samples[::step][:5]
            print(f"\n[{name}] ok={len(samples)} test={len(picked)}", flush=True)
            for sample in picked:
                base = int(round(sample["heading_deg"])) % 360
                result = gemini_pick(client, key, sample["pano_id"], base)
                if result is None:
                    print(f"  seq={sample['seq']} base={base} -> FAIL", flush=True)
                    continue
                chosen, conf = result
                delta = (chosen - base + 180) % 360 - 180
                total += 1
                changed += 1 if chosen != base else 0
                all_conf.append(conf)
                print(f"  seq={sample['seq']} base={base} -> {chosen} ({delta:+d}°, conf={conf:.2f})", flush=True)
    if all_conf:
        print(f"\nSUMMARY changed={changed}/{total} median_conf={statistics.median(all_conf):.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
