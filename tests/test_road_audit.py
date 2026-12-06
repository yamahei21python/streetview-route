"""OSM 側の純粋関数と、画像幅との突き合わせのテスト。"""
from __future__ import annotations

from streetview_route.jobs.road_audit import merge_sample, summarize
from streetview_route.jobs.road_cv import width_class
from streetview_route.providers.overpass import (
    RoadWay,
    nearest_way,
    road_prior,
    route_bbox,
    way_distance_m,
)


def _line(way_id: int, lat: float, tags: dict) -> RoadWay:
    return RoadWay(
        osm_id=way_id,
        tags=tags,
        points=[(lat, 139.300), (lat, 139.301)],
    )


def test_road_prior_prefers_tags_over_class() -> None:
    tagged = road_prior({"highway": "tertiary", "width": "7.5"})
    assert tagged["expected_width_m"] == 7.5
    assert tagged["basis"] == "width_tag"

    lanes = road_prior({"highway": "tertiary", "lanes": "2"})
    assert lanes["expected_width_m"] == 5.5
    assert lanes["basis"] == "lanes"

    by_class = road_prior({"highway": "residential"})
    assert by_class["expected_width_m"] == 4.5
    assert by_class["basis"] == "class"


def test_road_prior_detects_no_vehicle() -> None:
    assert road_prior({"highway": "footway"})["no_vehicle"] is True
    assert road_prior({"highway": "residential", "access": "private"})["no_vehicle"] is True
    assert road_prior({"highway": "residential"})["no_vehicle"] is False


def test_nearest_way_and_distance() -> None:
    near = _line(1, 35.70000, {"highway": "residential"})
    far = _line(2, 35.70040, {"highway": "secondary"})
    way, distance = nearest_way([far, near], (35.70000, 139.3005))
    assert way is not None and way.osm_id == 1
    assert distance < 2.0
    assert way_distance_m((35.70100, 139.3005), near) > 100

    way, distance = nearest_way([far], (35.70001, 139.3005), max_distance_m=30)
    assert way is None
    assert distance > 30


def test_route_bbox_pads() -> None:
    south, west, north, east = route_bbox([(35.70, 139.30), (35.71, 139.31)])
    assert south < 35.70 and north > 35.71
    assert west < 139.30 and east > 139.31


def test_width_class_thresholds() -> None:
    assert width_class(3.0) == "narrow"
    assert width_class(4.5) == "one_lane"
    assert width_class(6.0) == "two_lane"
    assert width_class(9.0) == "wide"
    assert width_class(13.0) == "very_wide"
    assert width_class(None) == "unknown"


def test_merge_flags_wide_image_and_uses_safe_width() -> None:
    ways = [_line(1, 35.70000, {"highway": "residential"})]
    item = {"seq": 0, "lat": 35.70000, "lng": 139.3005}
    image = {
        "width": {"width_m": 9.0, "confidence": 0.8, "method": "combined"},
        "overhead": {"min_clearance_m": None, "wires": {"present": True}},
    }
    record = merge_sample(item, image, ways)
    assert record["risk"] == "caution"
    assert any("広い" in flag for flag in record["flags"])
    assert any("電線" in flag for flag in record["flags"])
    # 画像が信頼できるなら OSM 概算との小さい方（安全側）
    assert record["width_for_verdict_m"] == 4.5


def test_merge_marks_no_vehicle_blocked() -> None:
    ways = [_line(1, 35.70000, {"highway": "footway"})]
    item = {"seq": 1, "lat": 35.70000, "lng": 139.3005}
    record = merge_sample(item, None, ways)
    assert record["risk"] == "blocked"
    assert record["osm"]["no_vehicle"] is True


def test_summary_counts() -> None:
    ways = [_line(1, 35.70000, {"highway": "residential"})]
    items = [
        {"seq": 0, "lat": 35.70000, "lng": 139.3005},
        {"seq": 1, "lat": 35.70020, "lng": 139.3005},
    ]
    images = {
        0: {"width": {"width_m": 5.0, "confidence": 0.9}, "overhead": {}},
        1: {"width": {"width_m": None, "confidence": 0.0}, "overhead": {}},
    }
    from streetview_route.jobs.road_audit import merge_all

    summary = summarize(merge_all(items, images, ways))
    assert summary["count"] == 2
    assert summary["narrowest_m"] == 4.5
