"""R6 C1/C4: Mapillary provider のテスト。ネットワークなし（MockTransport）。"""
from __future__ import annotations

import httpx
import pytest

from streetview_route.domain.errors import MissingKeyError
from streetview_route.providers.base import ProviderError
from streetview_route.providers.mapillary import MapillarySource, split_bbox
from streetview_route.domain.types import LegGeometry, RouteGeometry, SamplePoint

TOKEN = "test-mapillary-token"


def make_route(
    start: tuple[float, float] = (35.7, 139.7),
    end: tuple[float, float] = (35.7, 139.705),
) -> RouteGeometry:
    leg = LegGeometry(points=(start, end), distance_m=450.0, maneuver_points=(start,))
    return RouteGeometry(
        legs=(leg,), travel_mode="WALK", total_distance_m=450.0, traffic_model="TRAFFIC_FREE"
    )


def image(
    image_id: str,
    lat: float,
    lng: float,
    *,
    is_pano: bool = True,
    quality: float | None = 0.8,
    creator: str = "alice",
    compass: float = 90.0,
    captured_at: int = 1_700_000_000_000,
) -> dict:
    item = {
        "id": image_id,
        "computed_geometry": {"type": "Point", "coordinates": [lng, lat]},
        "compass_angle": compass,
        "captured_at": captured_at,
        "is_pano": is_pano,
        "camera_type": "equirectangular",
        "width": 2048,
        "height": 1024,
        "thumb_1024_url": f"https://thumb.example/{image_id}.jpg",
        "creator": {"username": creator},
    }
    if quality is not None:
        item["quality_score"] = quality
    return item


class GraphFake:
    def __init__(self, items: list[dict], *, status: int = 200) -> None:
        self.items = items
        self.status = status
        self.urls: list[str] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        if self.status != 200:
            return httpx.Response(
                self.status,
                json={
                    "error": {
                        "message": "Application request limit reached",
                        "code": 4,
                        "is_transient": True,
                    }
                },
            )
        return httpx.Response(200, json={"data": self.items})


def make_source(fake: GraphFake | None = None, **kwargs) -> MapillarySource:
    fake = fake or GraphFake([])
    client = httpx.Client(transport=fake.transport())
    args = {
        "token": TOKEN,
        "client": client,
        "max_match_m": 50.0,
        "min_quality_score": None,
        "prefer_pano": True,
        "max_bbox_splits": 4,
    }
    args.update(kwargs)
    return MapillarySource(**args)


# ---------------------------------------------------------------- 最近傍


def test_nearest_match_within_max_distance() -> None:
    fake = GraphFake(
        [
            image("near", 35.7002, 139.7002),
            image("far", 35.7002, 139.7048),
        ]
    )
    source = make_source(fake)
    hits = source.plan_probes(make_route(), [(35.7, 139.7), (35.7, 139.705)])
    assert hits[0] is not None and hits[0].pano_id == "near"
    assert hits[1] is not None and hits[1].pano_id == "far"
    # 1 bbox = 1 search（point 数ぶん叩かない）
    assert len(fake.urls) == 1


def test_nearest_match_beyond_max_match_m_is_hole() -> None:
    fake = GraphFake([image("only", 35.71, 139.71)])
    source = make_source(fake, max_match_m=50.0)
    hits = source.plan_probes(make_route(), [(35.7, 139.7)])
    assert hits == [None]


def test_prefer_pano_defers_non_pano() -> None:
    fake = GraphFake(
        [
            image("flat", 35.7001, 139.7001, is_pano=False),
            image("pano", 35.7003, 139.7003, is_pano=True),
        ]
    )
    source = make_source(fake, prefer_pano=True)
    hits = source.plan_probes(make_route(), [(35.7, 139.7)])
    assert hits[0] is not None and hits[0].pano_id == "pano"
    assert hits[0].is_pano is True


def test_prefer_pano_false_takes_nearest_any() -> None:
    fake = GraphFake(
        [
            image("flat", 35.7001, 139.7001, is_pano=False),
            image("pano", 35.7003, 139.7003, is_pano=True),
        ]
    )
    source = make_source(fake, prefer_pano=False)
    hits = source.plan_probes(make_route(), [(35.7, 139.7)])
    assert hits[0] is not None and hits[0].pano_id == "flat"


def test_min_quality_score_filters_candidates() -> None:
    fake = GraphFake(
        [
            image("low", 35.7001, 139.7001, quality=0.2),
            image("high", 35.7002, 139.7002, quality=0.9),
        ]
    )
    source = make_source(fake, min_quality_score=0.5)
    hits = source.plan_probes(make_route(), [(35.7, 139.7)])
    assert hits[0] is not None and hits[0].pano_id == "high"


def test_min_quality_score_null_does_not_filter() -> None:
    fake = GraphFake([image("low", 35.7001, 139.7001, quality=0.2)])
    source = make_source(fake, min_quality_score=None)
    hits = source.plan_probes(make_route(), [(35.7, 139.7)])
    assert hits[0] is not None and hits[0].pano_id == "low"


# ---------------------------------------------------------------- bbox と URL


def test_search_url_shape() -> None:
    fake = GraphFake([image("a", 35.7, 139.7)])
    source = make_source(fake)
    source.plan_probes(make_route(), [(35.7, 139.7)])
    url = fake.urls[0]
    assert url.startswith("https://graph.mapillary.com/images?")
    assert "bbox=" in url
    assert "fields=id%2Ccomputed_geometry" in url
    assert "access_token=" in url


def test_bbox_is_single_request_for_12km_route() -> None:
    fake = GraphFake([image("a", 35.7, 139.7)])
    source = make_source(fake)
    source.plan_probes(make_route(), [(35.7, 139.7)])
    assert len(fake.urls) == 1


def test_bbox_split_merges_results() -> None:
    # 緯度・経度とも 0.3 度 → 0.09 平方度 > 0.01。3x3=9 分割だが max=9 で許可
    fake = GraphFake(
        [
            image("a", 35.0, 139.0),
            image("b", 35.2999, 139.2999),
        ]
    )
    source = make_source(fake, max_bbox_splits=9)
    route = make_route((35.0, 139.0), (35.3, 139.3))
    hits = source.plan_probes(route, [(35.0, 139.0), (35.3, 139.3)])
    assert len(fake.urls) == 9
    assert hits[0] is not None and hits[0].pano_id == "a"
    assert hits[1] is not None and hits[1].pano_id == "b"


def test_bbox_split_over_limit_raises_provider_error() -> None:
    source = make_source(max_bbox_splits=4)
    route = make_route((35.0, 139.0), (35.3, 139.3))
    with pytest.raises(ProviderError) as excinfo:
        source.plan_probes(route, [(35.0, 139.0)])
    assert "max_bbox_splits" in str(excinfo.value)


def test_split_bbox_returns_input_when_small() -> None:
    bbox = (35.7, 139.7, 35.705, 139.705)
    assert split_bbox(bbox, max_splits=4) == [bbox]


# ---------------------------------------------------------------- token / 失敗


def test_missing_token_raises_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SVR_MAPILLARY_TOKEN", raising=False)
    with pytest.raises(MissingKeyError) as excinfo:
        MapillarySource()
    assert "SVR_MAPILLARY_TOKEN" in str(excinfo.value)


def test_rate_limit_is_provider_error_without_retry() -> None:
    fake = GraphFake([], status=429)
    source = make_source(fake)
    with pytest.raises(ProviderError) as excinfo:
        source.plan_probes(make_route(), [(35.7, 139.7)])
    assert excinfo.value.is_transient is True
    assert len(fake.urls) == 1  # 再試行しない


# ---------------------------------------------------------------- image_ref / 帰属


def test_image_ref_carries_thumb_display_and_compass() -> None:
    fake = GraphFake([image("img-1", 35.7, 139.7, compass=123.0)])
    source = make_source(fake)
    hit = source.plan_probes(make_route(), [(35.7, 139.7)])[0]
    assert hit is not None
    sample = SamplePoint(
        index=0, distance_m=0.0, lat=35.7, lng=139.7, heading_deg=90.0, kind="maneuver"
    )
    ref = source.image_ref(sample, hit, 90.0)
    assert ref.url == "https://thumb.example/img-1.jpg"
    assert ref.display_url == "https://www.mapillary.com/embed?image_key=img-1&style=photo"
    assert ref.compass_angle == 123.0
    assert ref.attribution == "© Mapillary alice (CC-BY-SA-4.0)"


def test_attribution_includes_creator_and_license() -> None:
    fake = GraphFake([image("img-1", 35.7, 139.7, creator="bob")])
    source = make_source(fake)
    hit = source.plan_probes(make_route(), [(35.7, 139.7)])[0]
    assert hit is not None
    assert source.attribution_for(hit) == "© Mapillary bob (CC-BY-SA-4.0)"
    assert source.license_id == "CC-BY-SA-4.0"


def test_pricing_view_is_measured_zero_with_rate_limits() -> None:
    view = make_source().pricing_view()
    assert view["unit_usd"]["image"] == 0.0
    assert view["free_month_caps"] is None
    assert "Mapillary は課金無し" in view["note"]
    assert "10,000/min" in view["note"]
