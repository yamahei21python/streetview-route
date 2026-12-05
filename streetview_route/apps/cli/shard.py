#!/usr/bin/env python3
"""GitHub Actions shard job: 担当点だけ probe → 画像GET（並列）→ R2 保存。

heading 決定は `streetview_route.jobs.heading` に分離。失敗は fragment に残す。
"""
from __future__ import annotations

import base64
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from streetview_route.domain.geo import GeoMathImpl
from streetview_route.jobs.heading import (
    UA,
    GeminiError,
    HeadingError,
    HeadingChoice,
    LinkHeadingError,
    choose_heading,
    choose_link_heading,
    link_headings,
    route_forward_heading,
    yaw_url,
)
from streetview_route.providers.pano_guard import (
    PanoGuardError,
    create_tile_session,
    repair_samples,
)
from streetview_route.domain.types import (
    DensityConfig,
    ImageParams,
    LegGeometry,
    RouteGeometry,
    SamplePoint,
)

from streetview_route.settings import Settings, find_project_root

# bench / 既存スクリプトが shard から import している名前を保つ。
__all__ = [
    "UA",
    "choose_heading",
    "choose_link_heading",
    "link_headings",
    "route_forward_heading",
    "yaw_url",
]

ROOT = find_project_root()
SETTINGS = Settings.load()
OUT_DIR = SETTINGS.ci_dir()
WORKERS = 8


def load_plan_cli():
    """CLI の plan モジュール。"""
    from streetview_route.apps.cli import plan as module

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


def _decide_heading(
    client: httpx.Client,
    item: SamplePoint,
    route: RouteGeometry,
    tile_session: str,
    key: str,
) -> tuple[HeadingChoice, float]:
    """links → Gemini → ヒューリスティックの順。失敗理由は choice.error に残す。"""
    errors: list[str] = []
    try:
        forward = route_forward_heading(route, item)
    except HeadingError as exc:
        forward = item.heading_deg
        errors.append(f"forward: {exc}")
    links: list[tuple[int, str]] = []
    try:
        links = link_headings(client, tile_session, key, item.pano_id or "")
    except LinkHeadingError as exc:
        errors.append(f"links: {exc}")
    if links:
        choice = choose_link_heading(client, item, links, forward)
        source = "link"
    else:
        choice = choose_heading(client, item, forward)
        source = choice.source
    error = "; ".join(filter(None, [*errors, choice.error])) or None
    return HeadingChoice(choice.yaw, choice.score, source, error), forward


def main() -> int:
    samples_path = Path(os.environ.get("SAMPLES_JSON", str(OUT_DIR / "samples.json")))
    run_id = os.environ["RUN_ID"]
    store_url = os.environ["STORE_URL"]
    store_token = os.environ["STORE_TOKEN"]
    shard = int(os.environ["SHARD_INDEX"])
    shards = int(os.environ["SHARD_COUNT"])
    server_key = os.environ["SVR_SERVER_KEY"]

    data = json.loads(samples_path.read_text(encoding="utf-8"))
    route = route_from_payload(data["route"])
    all_samples = [SamplePoint(**row) for row in data["samples"]]
    assigned = [s for s in all_samples if s.index % shards == shard]
    params = ImageParams(**data["image_params"])
    _density = DensityConfig(**data.get("density", {}))

    plan_cli = load_plan_cli()
    planner, _guard, source = plan_cli._wire(
        plan_cli.load_config(SETTINGS.config_path),
        out_dir=OUT_DIR,
        provider="google_web",
    )
    guard_errors: list[str] = []
    try:
        planner.reset_for_route(route)
        planner.probe_samples(assigned, params, probe_cache=False)
        with httpx.Client() as fix_client:
            # Tile session が取れないのは異常。黙って屋内判定を無効化しない。
            tile_session = create_tile_session(fix_client, server_key)
            report = repair_samples(
                assigned,
                route,
                GeoMathImpl(),
                fix_client,
                tile_session,
                server_key,
                reject_indoor=route.travel_mode == "DRIVE",
            )
        guard_errors.extend(report.errors)
        if report.fixed:
            print(f"shard={shard}/{shards} repaired={report.fixed}", flush=True)
        for error in report.errors:
            print(f"shard={shard}/{shards} guard_error: {error}", flush=True)
        planner.mark_duplicates(assigned)
        planner.attach_image_urls(assigned)
    finally:
        closer = getattr(source, "close", None)
        if callable(closer):
            closer()

    targets = [s for s in assigned if s.status == "ok" and s.image_url]
    print(f"shard={shard}/{shards} assigned={len(assigned)} ok={len(targets)}", flush=True)

    def fetch(item: SamplePoint) -> dict:
        client = httpx.Client()
        try:
            choice, forward = _decide_heading(client, item, route, tile_session, server_key)
            if choice.yaw != int(round(item.heading_deg)) % 360:
                print(
                    f"heading seq={item.index} {item.heading_deg:.1f} -> {choice.yaw}"
                    f" forward={forward:.0f} source={choice.source}"
                    f" score={choice.score:.1f}",
                    flush=True,
                )
                item.heading_deg = float(choice.yaw)
                item.image_url = yaw_url(item.image_url, choice.yaw)
        finally:
            client.close()
        row = {
            "seq": item.index,
            "pano_id": item.pano_id,
            "captured_date": item.captured_date,
            "lat": item.lat,
            "lng": item.lng,
            "heading_deg": item.heading_deg,
            "heading_source": choice.source,
            "heading_error": choice.error,
            "file": f"images/{item.index:04d}.jpg",
            "bytes": 0,
            "status": "failed",
            "error": None,
        }
        try:
            response = httpx.get(
                item.image_url, headers={"User-Agent": UA}, timeout=60
            )
        except httpx.HTTPError as exc:
            row["error"] = f"画像取得に失敗: {type(exc).__name__}: {exc}"
            return row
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
        try:
            with httpx.Client() as store_client:
                stored = store_image(
                    store_client,
                    store_url,
                    store_token,
                    run_id,
                    {"seq": item.index, "b64": base64.b64encode(body).decode("ascii")},
                )
        except (httpx.HTTPError, KeyError) as exc:
            row["error"] = f"R2 保存に失敗: {type(exc).__name__}: {exc}"
            return row
        row.update(
            bytes=len(body),
            status="saved",
            r2_key=stored["r2_key"],
            r2_url=stored["r2_url"],
        )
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
        "guard_errors": guard_errors,
    }
    out = OUT_DIR / f"fragment-{shard}.json"
    out.write_text(json.dumps(fragment, ensure_ascii=False), encoding="utf-8")
    saved = sum(1 for row in items if row["status"] == "saved")
    print(f"shard={shard} saved={saved} failed={len(items) - saved}", flush=True)
    for row in items:
        if row["status"] != "saved":
            print(
                f"shard={shard} fail seq={row['seq']} pano={row['pano_id']}"
                f" error={row['error']}",
                flush=True,
            )
        if row.get("heading_error"):
            print(
                f"shard={shard} heading_warn seq={row['seq']}"
                f" source={row['heading_source']} error={row['heading_error'][:200]}",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
