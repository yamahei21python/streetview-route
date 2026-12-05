"""N13（国土数値情報 道路）から「狭い道が連続する区間」を選び、テストルートを作る。

幅員区分 1(<3m) / 2(3-5.5m) のリンクを繋ぎ、最大の連結成分の直径（最遠点対）を
テスト区間の候補にする。道路の接続は端点距離で近似する（N13 は位相を持たない）。
"""
from __future__ import annotations

import argparse
import heapq
import json
import math
import zipfile
from collections import defaultdict
from pathlib import Path

EARTH_RADIUS_M = 6371008.8


def load_features(path: Path) -> list[dict]:
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            name = next(
                (n for n in archive.namelist() if n.lower().endswith(".geojson")), None
            )
            if name is None:
                raise SystemExit("zip 内に GeoJSON が無い")
            with archive.open(name) as handle:
                return json.load(handle)["features"]
    return json.loads(path.read_text(encoding="utf-8"))["features"]


def meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lng1 = math.radians(a[0]), math.radians(a[1])
    lat2, lng2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, max(0.0, h))))


def _key(point: tuple[float, float]) -> tuple[float, float]:
    return (round(point[0], 5), round(point[1], 5))


def build_graph(features: list[dict], classes: set[int], bbox: tuple[float, float, float, float]):
    south, west, north, east = bbox
    graph: dict[tuple[float, float], list[tuple[tuple[float, float], float]]] = defaultdict(list)
    coords: dict[tuple[float, float], tuple[float, float]] = {}
    kept = 0
    for feature in features:
        props = feature.get("properties") or {}
        try:
            width_class = int(props.get("N13_006"))
        except (TypeError, ValueError):
            continue
        if width_class not in classes:
            continue
        geometry = feature.get("geometry") or {}
        lines = []
        if geometry.get("type") == "LineString":
            lines = [geometry.get("coordinates") or []]
        elif geometry.get("type") == "MultiLineString":
            lines = list(geometry.get("coordinates") or [])
        for line in lines:
            points = [(float(node[1]), float(node[0])) for node in line if len(node) >= 2]
            if len(points) < 2:
                continue
            inside = any(south <= lat <= north and west <= lng <= east for lat, lng in points)
            if not inside:
                continue
            for a, b in zip(points, points[1:]):
                ka, kb = _key(a), _key(b)
                coords[ka] = a
                coords[kb] = b
                weight = meters(a, b)
                if weight <= 0:
                    continue
                graph[ka].append((kb, weight))
                graph[kb].append((ka, weight))
            kept += 1
    return graph, coords, kept


def components(graph) -> list[list]:
    seen: set = set()
    result = []
    for node in graph:
        if node in seen:
            continue
        stack = [node]
        seen.add(node)
        group = []
        while stack:
            current = stack.pop()
            group.append(current)
            for neighbour, _ in graph[current]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        result.append(group)
    return result


def dijkstra(graph, source):
    dist = {source: 0.0}
    previous: dict = {}
    queue = [(0.0, source)]
    while queue:
        current_dist, node = heapq.heappop(queue)
        if current_dist > dist.get(node, math.inf):
            continue
        for neighbour, weight in graph[node]:
            candidate = current_dist + weight
            if candidate < dist.get(neighbour, math.inf):
                dist[neighbour] = candidate
                previous[neighbour] = node
                heapq.heappush(queue, (candidate, neighbour))
    return dist, previous


def farthest(graph, source):
    dist, previous = dijkstra(graph, source)
    if not dist:
        return None, 0.0, previous
    node = max(dist, key=dist.get)
    return node, dist[node], previous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="n13-narrow-route")
    parser.add_argument("--geojson", required=True)
    parser.add_argument("--south", type=float, default=35.900)
    parser.add_argument("--west", type=float, default=139.280)
    parser.add_argument("--north", type=float, default=36.020)
    parser.add_argument("--east", type=float, default=139.400)
    parser.add_argument("--classes", default="1,2")
    parser.add_argument("--waypoints", type=int, default=5)
    parser.add_argument("--target-km", type=float, default=3.0, help="切り出す区間長")
    parser.add_argument("--center-ratio", type=float, default=0.5, help="直径上の位置 0..1")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    classes = {int(value) for value in args.classes.split(",") if value.strip()}
    features = load_features(Path(args.geojson))
    bbox = (args.south, args.west, args.north, args.east)
    graph, coords, kept = build_graph(features, classes, bbox)
    print(f"features {len(features)} / narrow links {kept} / nodes {len(graph)}")
    if not graph:
        print("対象区間なし")
        return 1

    groups = sorted(components(graph), key=len, reverse=True)
    print("components", [(len(group), round(sum(
        w for node in group for _, w in graph[node]
    ) / 2 / 1000, 1)) for group in groups[:5]])

    main_group = groups[0]
    start = main_group[0]
    far, length, _ = farthest(graph, start)
    if far is None:
        return 1
    far2, diameter, previous = farthest(graph, far)
    print(f"diameter {diameter / 1000:.2f} km  {far[0]:.5f},{far[1]:.5f} -> {far2[0]:.5f},{far2[1]:.5f}")

    path = [far2]
    while path[-1] != far:
        path.append(previous[path[-1]])
    path.reverse()

    # 直径が長すぎるので、中央から target_km を切り出す。
    cumulative = [0.0]
    for a, b in zip(path, path[1:]):
        cumulative.append(cumulative[-1] + meters(coords[a], coords[b]))
    total = cumulative[-1]
    target = min(args.target_km * 1000.0, total)
    mid = total * min(0.95, max(0.05, args.center_ratio))
    start_index = 0
    while start_index + 1 < len(cumulative) and cumulative[start_index + 1] < mid - target / 2:
        start_index += 1
    end_index = start_index
    while end_index + 1 < len(cumulative) and cumulative[end_index + 1] < cumulative[start_index] + target:
        end_index += 1
    segment = path[start_index : end_index + 1]
    print(f"segment {cumulative[end_index] - cumulative[start_index]:.2f} km / {len(segment)} nodes")

    step = max(1, len(segment) // (args.waypoints + 1))
    waypoints = [
        {"lat": coords[node][0], "lng": coords[node][1]}
        for node in segment[step::step][: args.waypoints]
    ]
    payload = {
        "origin": {"lat": coords[segment[0]][0], "lng": coords[segment[0]][1]},
        "destination": {"lat": coords[segment[-1]][0], "lng": coords[segment[-1]][1]},
        "waypoints": waypoints,
        "diameter_km": round(diameter / 1000, 2),
        "segment_km": round((cumulative[end_index] - cumulative[start_index]) / 1000, 2),
        "nodes": len(segment),
        "classes": sorted(classes),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=1))
    if args.out:
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
