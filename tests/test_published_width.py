"""公表幅員（N13）との突合のテスト。"""
from __future__ import annotations

import json
from pathlib import Path

from streetview_route.jobs.published_width import (
    PublishedRoad,
    compare,
    load_n13,
    nearest_road,
    width_to_class,
)


def test_width_to_class() -> None:
    assert width_to_class(2.5) == 1
    assert width_to_class(3.0) == 2
    assert width_to_class(5.5) == 3
    assert width_to_class(13.0) == 4
    assert width_to_class(20.0) == 5
    assert width_to_class(None) == 6


def test_load_n13_and_nearest(tmp_path: Path) -> None:
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"N13_002": "1", "N13_006": 3},
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[139.300, 35.700], [139.301, 35.700]],
                },
            },
            {
                "type": "Feature",
                "properties": {"N13_002": "1", "N13_006": 2},
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[139.300, 35.701], [139.301, 35.701]],
                },
            },
        ],
    }
    path = tmp_path / "n13.geojson"
    path.write_text(json.dumps(payload), encoding="utf-8")
    roads = load_n13(path)
    assert len(roads) == 2
    road, distance = nearest_road(roads, (35.700001, 139.3005))
    assert road is not None and road.width_class == 3
    assert distance < 2.0

    road, distance = nearest_road(roads, (35.7005, 139.3005), max_distance_m=5)
    assert road is None


def test_compare_counts_confusion() -> None:
    roads = [
        PublishedRoad(width_class=3, road_type="1", points=[(35.700, 139.300), (35.700, 139.301)])
    ]
    records = [
        {"seq": 0, "lat": 35.7000, "lng": 139.3005, "width_m": 6.2},
        {"seq": 1, "lat": 35.7000, "lng": 139.3006, "width_m": 2.8},
    ]
    result = compare(records, roads)
    assert result["scored"] == 2
    assert result["class_match"] == 1
    assert result["within_one_class"] == 1  # 2.8m は class1 で 3 から 2 段ずれる
    assert result["confusion"] == {"3->1": 1, "3->3": 1}


def test_compare_skips_unknown_width_class() -> None:
    roads = [
        PublishedRoad(width_class=6, road_type="1", points=[(35.700, 139.300), (35.700, 139.301)])
    ]
    result = compare([{"seq": 0, "lat": 35.7000, "lng": 139.3005, "width_m": 6.0}], roads)
    assert result["scored"] == 0
    assert result["pairs"][0]["published_class"] == 6
