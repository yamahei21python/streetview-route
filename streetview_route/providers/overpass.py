"""Overpass API（OSM）から道路の属性を取る。無料・キー不要。

画像推定の弱点（幅のスケール・路肩の混同）を、道路種別とタグで補うための材料。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import httpx

from streetview_route.domain.geo import point_segment_distance_m

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
UA = "SVR-road-audit/0.1 (personal use)"
EARTH_RADIUS_M = 6371008.8

# lanes 不明のときの「車道全体」の既定幅（m）。1 車線分ではない。
_CLASS_WIDTH_M = {
    "motorway": 7.0,
    "trunk": 7.0,
    "primary": 6.5,
    "secondary": 6.0,
    "tertiary": 5.5,
    "unclassified": 4.5,
    "residential": 4.5,
    "living_street": 4.0,
    "service": 3.5,
    "track": 2.5,
    "pedestrian": 3.0,
    "footway": 1.5,
    "path": 1.5,
    "cycleway": 1.5,
}

# 1 車線あたりの幅（m）。lanes が分かる場合だけ使う。
_LANE_WIDTH_M = {
    "motorway": 3.5,
    "trunk": 3.25,
    "primary": 3.25,
    "secondary": 3.0,
    "tertiary": 2.75,
    "unclassified": 2.75,
    "residential": 2.75,
    "living_street": 2.5,
    "service": 2.5,
    "track": 2.0,
    "pedestrian": 2.5,
    "footway": 1.5,
    "path": 1.5,
    "cycleway": 1.5,
}

_NO_VEHICLE = {"footway", "path", "cycleway", "pedestrian", "steps", "bridleway"}


@dataclass
class RoadWay:
    osm_id: int
    tags: dict[str, str] = field(default_factory=dict)
    points: list[tuple[float, float]] = field(default_factory=list)

    @property
    def highway(self) -> str:
        return self.tags.get("highway", "")

    @property
    def name(self) -> str:
        return self.tags.get("name", "")


def _meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    """2点間の測地線距離。単一点の距離計算用。"""
    lat1, lng1 = math.radians(a[0]), math.radians(a[1])
    lat2, lng2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, max(0.0, h))))


def _segment_m(p, a, b) -> float:
    """点 p と線分 ab の距離（m）。

    線分への射影が必要なため、短い道路区間では局所平面近似を使う。
    ``_meters`` の測地線計算とは用途が異なるため統合しない。
    """
    lat0 = math.radians(p[0])
    mx = math.cos(lat0) * math.pi / 180 * EARTH_RADIUS_M
    my = math.pi / 180 * EARTH_RADIUS_M

    px, py = p[1] * mx, p[0] * my
    ax, ay = a[1] * mx, a[0] * my
    bx, by = b[1] * mx, b[0] * my
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def way_distance_m(point, way: RoadWay) -> float:
    if not way.points:
        return math.inf
    if len(way.points) == 1:
        return _meters(point, way.points[0])
    return min(
        _segment_m(point, way.points[i], way.points[i + 1])
        for i in range(len(way.points) - 1)
    )


def nearest_way(
    ways: list[RoadWay], point, *, max_distance_m: float = 30.0
) -> tuple[RoadWay | None, float]:
    best: tuple[RoadWay | None, float] = (None, math.inf)
    for way in ways:
        distance = way_distance_m(point, way)
        if distance < best[1]:
            best = (way, distance)
    if best[1] > max_distance_m:
        return None, best[1]
    return best


def route_bbox(points, *, pad_m: float = 60.0) -> tuple[float, float, float, float]:
    """(south, west, north, east)。"""
    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    dlat = pad_m / 111_320.0
    lng_scale = max(1e-6, math.cos(math.radians(sum(lats) / len(lats))))
    dlng = pad_m / (111_320.0 * lng_scale)
    return (min(lats) - dlat, min(lngs) - dlng, max(lats) + dlat, max(lngs) + dlng)


def fetch_ways(
    client: httpx.Client,
    bbox: tuple[float, float, float, float],
    *,
    timeout_s: float = 90.0,
) -> list[RoadWay]:
    south, west, north, east = bbox
    query = (
        "[out:json][timeout:60];"
        f'way["highway"]({south:.6f},{west:.6f},{north:.6f},{east:.6f});'
        "out tags geom;"
    )
    response = client.post(
        OVERPASS_URL,
        data={"data": query},
        headers={"User-Agent": UA},
        timeout=timeout_s,
    )
    response.raise_for_status()
    payload = response.json()
    ways: list[RoadWay] = []
    for element in payload.get("elements", []):
        geometry = element.get("geometry") or []
        points = [
            (float(node["lat"]), float(node["lon"]))
            for node in geometry
            if "lat" in node and "lon" in node
        ]
        if not points:
            continue
        ways.append(
            RoadWay(
                osm_id=int(element.get("id", 0)),
                tags=dict(element.get("tags") or {}),
                points=points,
            )
        )
    return ways


def road_prior(tags: dict[str, str]) -> dict:
    """タグから車道幅の概算と規制をまとめる。数値タグが最優先。"""
    highway = tags.get("highway", "")
    lanes = _int_tag(tags.get("lanes"))
    width_tag = _float_tag(tags.get("width"))
    lane_width = _LANE_WIDTH_M.get(highway, 2.75)
    if width_tag is not None:
        expected = width_tag
        basis = "width_tag"
    elif lanes:
        expected = lanes * lane_width
        basis = "lanes"
    else:
        expected = _CLASS_WIDTH_M.get(highway, 4.5)
        basis = "class"
    no_vehicle = highway in _NO_VEHICLE or tags.get("motor_vehicle") == "no"
    if tags.get("access") in ("private", "no"):
        no_vehicle = True
    return {
        "highway": highway,
        "lanes": lanes,
        "width_tag_m": width_tag,
        "expected_width_m": round(expected, 2),
        "basis": basis,
        "maxheight_m": _float_tag(tags.get("maxheight")),
        "maxwidth_m": _float_tag(tags.get("maxwidth")),
        "maxweight_t": _float_tag(tags.get("maxweight")),
        "oneway": tags.get("oneway") in ("yes", "true", "1"),
        "bridge": tags.get("bridge") not in (None, "no"),
        "tunnel": tags.get("tunnel") not in (None, "no"),
        "barrier": tags.get("barrier"),
        "access": tags.get("access"),
        "motor_vehicle": tags.get("motor_vehicle"),
        "no_vehicle": no_vehicle,
        "name": tags.get("name", ""),
    }


def _float_tag(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip().lower().replace("m", "").replace("t", "").strip()
    try:
        return float(text)
    except ValueError:
        return None


def _int_tag(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(float(value.strip()))
    except ValueError:
        return None
