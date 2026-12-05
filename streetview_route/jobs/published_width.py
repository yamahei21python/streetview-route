"""国土数値情報「道路データ」(N13) の幅員区分と、こちらの推定値を突き合わせる。

幅員区分（N13_006）:
  1: 3m未満 / 2: 3-5.5m / 3: 5.5-13m / 4: 13-19.5m / 5: 19.5m以上 / 6: 不明
出典: 国土数値情報（道路）2024年度版（CC BY 4.0）
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

EARTH_RADIUS_M = 6371008.8

WIDTH_CLASS_RANGE: dict[int, tuple[float, float] | None] = {
    1: (0.0, 3.0),
    2: (3.0, 5.5),
    3: (5.5, 13.0),
    4: (13.0, 19.5),
    5: (19.5, 30.0),
    6: None,
}
WIDTH_CLASS_LABEL = {
    1: "3m未満",
    2: "3-5.5m",
    3: "5.5-13m",
    4: "13-19.5m",
    5: "19.5m以上",
    6: "不明",
}


@dataclass
class PublishedRoad:
    width_class: int
    road_type: str
    points: list[tuple[float, float]] = field(default_factory=list)

    @property
    def midpoint_m(self) -> float | None:
        span = WIDTH_CLASS_RANGE.get(self.width_class)
        if span is None:
            return None
        low, high = span
        return (low + min(high, 16.0)) / 2.0


def load_n13(
    path: Path, *, bbox: tuple[float, float, float, float] | None = None
) -> list[PublishedRoad]:
    """N13 の GeoJSON を読む。properties の N13_006 が幅員区分。

    bbox=(south, west, north, east) を渡すと、範囲外のリンクを捨てて高速化する。
    """
    payload = json.loads(path.read_text(encoding="utf-8"))
    roads: list[PublishedRoad] = []
    for feature in payload.get("features", []):
        properties = feature.get("properties") or {}
        raw_class = properties.get("N13_006")
        try:
            width_class = int(raw_class)
        except (TypeError, ValueError):
            continue
        geometry = feature.get("geometry") or {}
        if bbox is not None:
            south, west, north, east = bbox
            raw = geometry.get("coordinates") or []
            first = None
            if geometry.get("type") == "LineString" and raw:
                first = raw[0]
            elif geometry.get("type") == "MultiLineString" and raw and raw[0]:
                first = raw[0][0]
            if not first or not (
                south <= float(first[1]) <= north and west <= float(first[0]) <= east
            ):
                continue
        geometry_type = geometry.get("type")
        coordinates = geometry.get("coordinates") or []
        lines: list[list] = []
        if geometry_type == "LineString":
            lines = [coordinates]
        elif geometry_type == "MultiLineString":
            lines = list(coordinates)
        for line in lines:
            points = [
                (float(node[1]), float(node[0]))
                for node in line
                if isinstance(node, (list, tuple)) and len(node) >= 2
            ]
            if len(points) >= 2:
                roads.append(
                    PublishedRoad(
                        width_class=width_class,
                        road_type=str(properties.get("N13_002") or ""),
                        points=points,
                    )
                )
    return roads


def _meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lng1 = math.radians(a[0]), math.radians(a[1])
    lat2, lng2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, max(0.0, h))))


def _segment_m(point, a, b) -> float:
    lat0 = math.radians(point[0])
    mx = math.cos(lat0) * math.pi / 180 * EARTH_RADIUS_M
    my = math.pi / 180 * EARTH_RADIUS_M
    px, py = point[1] * mx, point[0] * my
    ax, ay = a[1] * mx, a[0] * my
    bx, by = b[1] * mx, b[0] * my
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def way_distance_m(point, road: PublishedRoad) -> float:
    if len(road.points) < 2:
        return math.inf
    return min(
        _segment_m(point, road.points[i], road.points[i + 1])
        for i in range(len(road.points) - 1)
    )


def nearest_road(
    roads: list[PublishedRoad], point, *, max_distance_m: float = 20.0
) -> tuple[PublishedRoad | None, float]:
    best: tuple[PublishedRoad | None, float] = (None, math.inf)
    for road in roads:
        distance = way_distance_m(point, road)
        if distance < best[1]:
            best = (road, distance)
    if best[1] > max_distance_m:
        return None, best[1]
    return best


def width_to_class(width_m: float | None) -> int:
    if width_m is None:
        return 6
    for code, span in WIDTH_CLASS_RANGE.items():
        if span is None:
            continue
        low, high = span
        if low <= width_m < high:
            return code
    return 5 if width_m >= 19.5 else 6


def compare(
    records: list[dict],
    roads: list[PublishedRoad],
    *,
    max_distance_m: float = 20.0,
    only_classes: set[int] | None = None,
) -> dict:
    """撮像点ごとに、こちらの幅と公表幅員区分を並べる。"""
    pairs: list[dict] = []
    confusion: dict[tuple[int, int], int] = {}
    for record in records:
        seq = record.get("seq")
        lat = record.get("lat")
        lng = record.get("lng")
        if lat is None or lng is None:
            continue
        road, distance = nearest_road(
            roads, (float(lat), float(lng)), max_distance_m=max_distance_m
        )
        if road is None:
            pairs.append({"seq": seq, "published_class": None, "distance_m": round(distance, 1)})
            continue
        if only_classes is not None and road.width_class not in only_classes:
            pairs.append(
                {
                    "seq": seq,
                    "published_class": road.width_class,
                    "published_label": WIDTH_CLASS_LABEL.get(road.width_class),
                    "estimate_m": record.get("width_m"),
                    "distance_m": round(distance, 1),
                    "excluded": True,
                }
            )
            continue
        estimate = record.get("width_m")
        estimated_class = width_to_class(estimate)
        published = road.width_class
        if published == 6:
            pairs.append(
                {
                    "seq": seq,
                    "published_class": 6,
                    "published_label": WIDTH_CLASS_LABEL[6],
                    "estimate_m": estimate,
                    "distance_m": round(distance, 1),
                }
            )
            continue
        pairs.append(
            {
                "seq": seq,
                "published_class": published,
                "published_label": WIDTH_CLASS_LABEL[published],
                "estimate_m": estimate,
                "estimate_class": estimated_class,
                "estimate_class_label": WIDTH_CLASS_LABEL[estimated_class],
                "distance_m": round(distance, 1),
                "class_match": estimated_class == published,
                "class_gap": abs(estimated_class - published),
            }
        )
        confusion[(published, estimated_class)] = confusion.get((published, estimated_class), 0) + 1

    scored = [pair for pair in pairs if pair.get("class_match") is not None]
    matches = sum(1 for pair in scored if pair["class_match"])
    within_one = sum(1 for pair in scored if pair["class_gap"] <= 1)
    return {
        "pairs": pairs,
        "scored": len(scored),
        "class_match": matches,
        "class_match_rate": round(matches / len(scored), 3) if scored else None,
        "within_one_class": within_one,
        "within_one_rate": round(within_one / len(scored), 3) if scored else None,
        "confusion": {f"{p}->{e}": count for (p, e), count in sorted(confusion.items())},
    }
