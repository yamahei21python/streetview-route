#!/usr/bin/env python3
"""3ルート × 5点 × 4方式の heading を比較し、コンタクトシートを artifact に出す。"""
from __future__ import annotations

import importlib.util
import json
import math
import os
import sys
from pathlib import Path

import httpx
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

from streetview_route.settings import find_project_root

ROOT = find_project_root()
from streetview_route.apps.cli.shard import (  # noqa: E402
    UA,
    choose_heading,
    route_forward_heading,
    yaw_url,
)

from streetview_route.settings import Settings

OUT = Settings.load().bench_dir()
ROUTES = [
    ("yanaka", 35.72766, 139.76700, 35.71997, 139.76066, []),
    ("asakusa", 35.71480, 139.79670, 35.71000, 139.80100, []),
    ("ginza", 35.67170, 139.76500, 35.67600, 139.77000, []),
    ("tama", 35.64100, 139.69900, 35.63700, 139.70400, []),
]
METHODS = ("R", "F", "S", "G", "L")


def load_plan_cli():
    from streetview_route.apps.cli import plan as plan_module

    return plan_module


def route_points(route):
    from streetview_route.domain.geo import GeoMathImpl

    geo = GeoMathImpl()
    points, cumulative = [], []
    for leg in route.legs:
        pts = [tuple(p) for p in leg.points]
        cum = geo.cumulative_distances(pts)
        offset = cumulative[-1] if cumulative else 0.0
        if points and points[-1] == pts[0]:
            pts, cum = pts[1:], cum[1:]
        points.extend(pts)
        cumulative.extend([offset + d for d in cum])
    return points, cumulative


def meta(client, key, lat, lng):
    response = client.get(
        "https://maps.googleapis.com/maps/api/streetview/metadata",
        params={"location": f"{lat},{lng}", "radius": 50, "key": key},
        timeout=20,
    ).json()
    loc = response.get("location") or {}
    return response.get("status"), response.get("pano_id"), loc.get("lat"), loc.get("lng")


def bearing(a, b):
    la1, lo1 = map(math.radians, a)
    la2, lo2 = map(math.radians, b)
    dlo = lo2 - lo1
    x = math.sin(dlo) * math.cos(la2)
    y = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return math.degrees(math.atan2(x, y)) % 360


def seq_heading(client, key, points, cumulative, sample, forward):
    geo_points, geo_cum = points, cumulative
    best = None
    for span in (20.0, 30.0, 15.0):
        d = min(max(sample.distance_m, 0.0), geo_cum[-1])
        a = max(0.0, d - span)
        b = min(geo_cum[-1], d + span)
        from streetview_route.domain.geo import GeoMathImpl

        geo = GeoMathImpl()
        pa, _ = geo.point_at_distance(geo_points, geo_cum, a)
        pb, _ = geo.point_at_distance(geo_points, geo_cum, b)
        _, _, la1, lo1 = meta(client, key, *pa)
        _, _, la2, lo2 = meta(client, key, *pb)
        if la1 and la2 and (la1, lo1) != (la2, lo2):
            best = bearing((la1, lo1), (la2, lo2))
            break
    return best if best is not None else forward


def link_heading(browser, lat, lng, forward):
    """photometa の pano リンクから、forward に最も近い接続方位を返す。"""
    page = browser.new_page()
    bodies = []
    page.on("response", lambda r: bodies.append(r.text()) if "/photometa/si/" in r.url else None)
    try:
        page.goto(
            f"https://maps.google.com/maps?layer=c&cbll={lat:.7f},{lng:.7f}&cbp=12,0,0,0",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        page.wait_for_timeout(5000)
    except Exception:
        page.close()
        return forward
    page.close()
    if not bodies:
        return forward
    try:
        raw = bodies[-1]
        data = json.loads(raw.split("\n", 1)[1] if raw.startswith(")]}'") else raw)
    except Exception:
        return forward
    links = []

    def walk(value):
        if isinstance(value, list):
            if (
                len(value) >= 3
                and isinstance(value[0], list)
                and len(value[0]) >= 2
                and value[0][0] == 2
                and isinstance(value[0][1], str)
            ):
                for item in value[2]:
                    if (
                        isinstance(item, list)
                        and len(item) >= 4
                        and item[:2] == [None, None]
                        and isinstance(item[2], (int, float))
                    ):
                        links.append((float(item[2]), float(item[3])))
                        break
            for item in value:
                walk(item)

    walk(data)
    best = None
    for plat, plng in links:
        dist = math.hypot((plat - lat) * 111320, (plng - lng) * 111320 * math.cos(math.radians(lat)))
        if not (2.0 <= dist <= 40.0):
            continue
        b = bearing((lat, lng), (plat, plng))
        delta = abs((b - forward + 180) % 360 - 180)
        if best is None or delta < best[0]:
            best = (delta, b)
    return best[1] if best else forward


def thumb(pano, yaw):
    return (
        f"https://streetviewpixels-pa.clients6.google.com/v1/thumbnail"
        f"?cb_client=maps_sv.tactile&panoid={pano}&w=640&h=640&yaw={int(round(yaw)) % 360}&pitch=0"
    )


def main() -> int:
    key = os.environ["SVR_SERVER_KEY"]
    gemini = os.environ["GEMINI_API_KEY"]
    os.environ["GEMINI_API_KEY"] = gemini
    plan_cli = load_plan_cli()
    cfg = plan_cli.load_config(Settings.load().config_path)
    OUT.mkdir(parents=True, exist_ok=True)
    summary = []

    with httpx.Client() as client, sync_playwright() as pw:
        browser = pw.chromium.launch()
        for name, olat, olng, dlat, dlng, ways in ROUTES:
            planner, _guard, source = plan_cli._wire(cfg, out_dir=OUT / name, provider="google_web")
            try:
                route, samples = planner.prepare(
                    plan_cli.parse_place(f"{olat},{olng}"),
                    plan_cli.parse_place(f"{dlat},{dlng}"),
                    [plan_cli.parse_place(f"{w[0]},{w[1]}") for w in ways],
                    "WALK",
                    plan_cli.build_density(cfg),
                    __import__("streetview_route.config", fromlist=["image_params_from_config"]).image_params_from_config(cfg),
                )
            finally:
                closer = getattr(source, "close", None)
                if callable(closer):
                    closer()
            points, cumulative = route_points(route)
            step = max(1, len(samples) // 5)
            test = samples[::step][:5]
            rows = []
            for sample in test:
                status, pano, plat, plng = meta(client, key, sample.lat, sample.lng)
                if status != "OK" or not pano:
                    continue
                sample.pano_id = pano
                sample.image_url = thumb(pano, sample.heading_deg)
                forward = route_forward_heading(route, sample)
                seq = seq_heading(client, key, points, cumulative, sample, forward)
                # Gemini は forward を使って選択
                choice = choose_heading(client, sample, forward)
                chosen, conf = choice.yaw, choice.score
                link = link_heading(browser, sample.lat, sample.lng, forward)
                headings = {
                    "R": sample.heading_deg,
                    "F": forward,
                    "S": seq,
                    "G": chosen,
                    "L": link,
                }
                rows.append((sample, headings, conf, pano))
            if not rows:
                continue
            sheet = Image.new("RGB", (5 * 320, len(METHODS) * 320), "black")
            draw = ImageDraw.Draw(sheet)
            for col, (sample, headings, conf, pano) in enumerate(rows):
                for row, method in enumerate(METHODS):
                    yaw = int(round(headings[method])) % 360
                    response = client.get(thumb(pano, yaw), headers={"User-Agent": UA}, timeout=30)
                    if response.status_code != 200:
                        continue
                    path = OUT / name / f"{sample.index}_{method}.jpg"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(response.content)
                    image = Image.open(path).convert("RGB").resize((320, 320))
                    sheet.paste(image, (col * 320, row * 320))
                    draw.text((col * 320 + 6, row * 320 + 6), f"{method} seq{sample.index} {yaw}°", fill="red")
            sheet.save(OUT / f"{name}.jpg")
            for sample, headings, conf, _pano in rows:
                summary.append({
                    "route": name,
                    "seq": sample.index,
                    "R": round(headings["R"], 1),
                    "F": round(headings["F"], 1),
                    "S": round(headings["S"], 1),
                    "G": round(headings["G"], 1),
                    "L": round(headings["L"], 1),
                    "gemini_conf": round(conf, 2),
                })
                print(name, sample.index, {k: round(v, 1) for k, v in headings.items()}, "conf", round(conf, 2), flush=True)
        browser.close()
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
