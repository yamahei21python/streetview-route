"""OSM の道路属性と画像推定を突き合わせて、撮像点ごとの道路プロファイルを作る。

判定はまだしない（トラック寸法は後段）。ここでは「材料」と「食い違い」を出す。
"""
from __future__ import annotations

from typing import Iterable, Sequence

from streetview_route.jobs.road_risk import normalize_risk
from streetview_route.providers.overpass import RoadWay, nearest_way, road_prior

# 画像幅が OSM の概算からこれ以上ずれたら「要確認」にする。
WIDE_RATIO = 1.5
NARROW_RATIO = 0.6


def merge_sample(
    item: dict,
    image: dict | None,
    ways: Sequence[RoadWay],
    *,
    max_distance_m: float = 30.0,
) -> dict:
    point = (float(item["lat"]), float(item["lng"]))
    way, distance = nearest_way(list(ways), point, max_distance_m=max_distance_m)
    osm = road_prior(way.tags) if way is not None else None
    width = (image or {}).get("width") or {}
    overhead = (image or {}).get("overhead") or {}
    wires = overhead.get("wires") or {}

    image_width = width.get("width_m")
    confidence = float(width.get("confidence") or 0.0)
    expected = (osm or {}).get("expected_width_m")
    flags: list[str] = []

    ratio = None
    if image_width and expected:
        ratio = float(image_width) / float(expected)
        if ratio > WIDE_RATIO:
            flags.append("画像幅がOSM概算より広い")
        elif ratio < NARROW_RATIO:
            flags.append("画像幅がOSM概算より狭い")
    if osm and osm.get("no_vehicle"):
        flags.append("車両進入不可タグ")
    if osm and osm.get("maxheight_m") is not None:
        flags.append(f"高さ制限 {osm['maxheight_m']} m")
    if osm and osm.get("maxwidth_m") is not None:
        flags.append(f"幅制限 {osm['maxwidth_m']} m")
    if wires.get("present"):
        flags.append("電線あり（高さ不明）")
    if osm and (osm.get("bridge") or osm.get("tunnel")):
        flags.append("橋/トンネル")

    # 判定用の代表値。画像が信頼できるときだけ画像を採る（安全側は min）。
    trusted = confidence >= 0.5 and image_width is not None
    if trusted and expected:
        width_for_verdict = min(float(image_width), float(expected))
    elif trusted:
        width_for_verdict = float(image_width)
    else:
        width_for_verdict = expected

    clearance_candidates = [
        value
        for value in (
            overhead.get("min_clearance_m"),
            (osm or {}).get("maxheight_m"),
        )
        if value is not None
    ]
    clearance_for_verdict = min(clearance_candidates) if clearance_candidates else None

    if osm and osm.get("no_vehicle"):
        risk = "blocked"
    elif not trusted and osm is None:
        risk = "unknown"
    elif flags:
        risk = "caution"
    else:
        risk = "pass"

    return {
        "seq": item.get("seq"),
        "lat": item.get("lat"),
        "lng": item.get("lng"),
        "heading_deg": item.get("heading_deg"),
        "osm": (
            {
                **osm,
                "osm_id": way.osm_id if way is not None else None,
                "distance_m": round(distance, 1),
            }
            if osm
            else None
        ),
        "image_width_m": image_width,
        "image_width_confidence": round(confidence, 2),
        "image_width_method": width.get("method"),
        "image_width_spread_m": width.get("spread_m"),
        "overhead_clearance_m": overhead.get("min_clearance_m"),
        "wires": bool(wires.get("present")),
        "width_ratio": round(ratio, 2) if ratio is not None else None,
        "width_for_verdict_m": (
            round(width_for_verdict, 2) if width_for_verdict is not None else None
        ),
        "clearance_for_verdict_m": (
            round(clearance_for_verdict, 2) if clearance_for_verdict is not None else None
        ),
        "risk": risk,
        "flags": flags,
    }


def merge_all(
    items: Iterable[dict],
    images: dict[int, dict],
    ways: Sequence[RoadWay],
    *,
    max_distance_m: float = 30.0,
) -> list[dict]:
    return [
        merge_sample(
            item,
            images.get(int(item.get("seq", -1))),
            ways,
            max_distance_m=max_distance_m,
        )
        for item in items
    ]


def summarize(records: Sequence[dict]) -> dict:
    counts: dict[str, int] = {}
    for record in records:
        counts[record["risk"]] = counts.get(record["risk"], 0) + 1
    widths = [
        record["width_for_verdict_m"]
        for record in records
        if record.get("width_for_verdict_m") is not None
    ]
    return {
        "count": len(records),
        "risk_counts": counts,
        "narrowest_m": min(widths) if widths else None,
        "widest_m": max(widths) if widths else None,
        "review_seqs": [
            record["seq"]
            for record in records
            if normalize_risk(record["risk"]) in ("caution", "blocked")
        ],
    }
