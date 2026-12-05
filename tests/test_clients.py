"""U-clients のテスト。全て httpx.MockTransport。実ネットワーク禁止。"""
from __future__ import annotations

import json
from typing import Any, Sequence
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from streetview_route.providers.routes import FIELD_MASK, RoutesClientImpl
from streetview_route.providers.streetview import STREETVIEW_IMAGE_URL, StreetViewClientImpl
from streetview_route.domain.errors import MissingKeyError, RouteError, StreetViewError
from streetview_route.domain.types import ImageParams, Place, Point, RouteGeometry, SamplePoint


class FakeGeo:
    """decode_polyline だけ差し替える。client は復号を持たず geo 注入で受ける（契約）。"""

    def __init__(self, table: dict[str, list[Point]], *, broken: Sequence[str] = ()) -> None:
        self.table = table
        self.broken = set(broken)
        self.calls: list[str] = []

    def decode_polyline(self, encoded: str) -> list[Point]:
        self.calls.append(encoded)
        if encoded in self.broken:
            raise ValueError(f"fake: 不正な polyline {encoded!r}")
        if encoded not in self.table:
            raise ValueError(f"fake: 未知の polyline {encoded!r}")
        return [(float(p[0]), float(p[1])) for p in self.table[encoded]]


def _client(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=handler)


def _routes_payload() -> dict[str, Any]:
    """CONTRACT-R3 B2 の mask が要求する範囲だけを持つ新 shape（step polyline は無い）。"""
    return {
        "routes": [
            {
                "distanceMeters": 250,
                "legs": [
                    {
                        "distanceMeters": 250,
                        "polyline": {"encodedPolyline": "LEG_A"},
                        "startLocation": {"latLng": {"latitude": 35.0, "longitude": 139.0}},
                        "endLocation": {"latLng": {"latitude": 35.002, "longitude": 139.002}},
                        "steps": [
                            {
                                "distanceMeters": 100,
                                "startLocation": {
                                    "latLng": {"latitude": 35.0, "longitude": 139.0}
                                },
                                "endLocation": {
                                    "latLng": {"latitude": 35.002, "longitude": 139.002}
                                },
                                "navigationInstruction": {"maneuver": "DEPART"},
                            },
                            {
                                "distanceMeters": 150,
                                "startLocation": {
                                    "latLng": {"latitude": 35.002, "longitude": 139.002}
                                },
                                "navigationInstruction": {"maneuver": "TURN_LEFT"},
                            },
                        ],
                    }
                ],
            }
        ]
    }


def _geo() -> FakeGeo:
    return FakeGeo({"LEG_A": [(35.0, 139.0), (35.002, 139.002)]})


# B1 が送ってよい 6 キー。これ以外は proto3 JSON の未知フィールドとして拒否されうる。
ALLOWED_BODY_KEYS = {
    "origin",
    "destination",
    "intermediates",
    "travelMode",
    "polylineQuality",
    "trafficModel",
    "routingPreference",
}


# ---------------------------------------------------------------- routes


def test_compute_route_builds_route_geometry() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_routes_payload())

    origin = Place(label="起点", lat=35.0, lng=139.0, address="無視される住所")
    destination = Place(label="終点", address="東京駅")
    intermediates = [Place(label="経由1", lat=35.001, lng=139.001)]

    with _client(httpx.MockTransport(handler)) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        result = routes.compute_route(origin, destination, intermediates, "DRIVE", "BEST_GUESS")

    assert isinstance(result, RouteGeometry)
    assert result.travel_mode == "DRIVE"
    assert result.traffic_model == "BEST_GUESS"
    assert result.total_distance_m == 250.0
    assert len(result.legs) == 1
    leg = result.legs[0]
    assert leg.points == ((35.0, 139.0), (35.002, 139.002))
    assert leg.distance_m == 250.0
    # step 境界は startLocation から作る（step polyline は mask に無い）
    assert leg.maneuver_points == ((35.0, 139.0), (35.002, 139.002))

    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == "https://routes.googleapis.com/directions/v2:computeRoutes"
    assert request.headers["X-Goog-Api-Key"] == "test-key"
    assert request.headers["X-Goog-FieldMask"] == FIELD_MASK
    assert request.headers["Content-Type"] == "application/json"

    # B2 の 9 名と完全一致（増減は CONTRACT-R3 の改訂時だけ）
    assert FIELD_MASK.split(",") == [
        "routes.distanceMeters",
        "routes.legs.distanceMeters",
        "routes.legs.polyline.encodedPolyline",
        "routes.legs.startLocation",
        "routes.legs.endLocation",
        "routes.legs.steps.distanceMeters",
        "routes.legs.steps.startLocation",
        "routes.legs.steps.endLocation",
        "routes.legs.steps.navigationInstruction.maneuver",
    ]
    assert "routes.legs.steps.navigationPoints" not in FIELD_MASK

    body = json.loads(request.content)
    # 未知フィールドを送らない（B1 の 6 キーの部分集合）。drivingOptions は v2 に存在しない
    assert set(body) <= ALLOWED_BODY_KEYS
    assert "drivingOptions" not in body
    assert body["origin"] == {"location": {"latLng": {"latitude": 35.0, "longitude": 139.0}}}
    assert body["destination"] == {"address": "東京駅"}
    assert body["intermediates"] == [
        {
            "location": {"latLng": {"latitude": 35.001, "longitude": 139.001}},
            "via": True,  # pass-through。legs を N+1 本に分裂させない
        }
    ]
    assert body["travelMode"] == "DRIVE"
    assert body["polylineQuality"] == "HIGH_QUALITY"
    # BEST_GUESS は TRAFFIC_AWARE_OPTIMAL とセットでしか受け付けられない
    assert body["routingPreference"] == "TRAFFIC_AWARE_OPTIMAL"
    assert body["trafficModel"] == "BEST_GUESS"


def test_compute_route_drive_traffic_free_sends_no_traffic_model() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_routes_payload())

    with _client(httpx.MockTransport(handler)) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        routes.compute_route(
            Place(label="a", lat=35.0, lng=139.0),
            Place(label="b", lat=35.01, lng=139.01),
            [],
            "DRIVE",
            "TRAFFIC_FREE",
        )

    body = bodies[0]
    # TRAFFIC_FREE は Routes API の値ではない。TRAFFIC_UNAWARE 既定で送らない
    assert "trafficModel" not in body
    assert "routingPreference" not in body


def test_leg_end_is_added_as_final_maneuver() -> None:
    payload = _routes_payload()
    # 最後の step は start だけ。leg.endLocation を終点として足す
    payload["routes"][0]["legs"][0]["endLocation"] = {
        "latLng": {"latitude": 35.0020004, "longitude": 139.0020004}
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with _client(httpx.MockTransport(handler)) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        result = routes.compute_route(
            Place(label="a", lat=35.0, lng=139.0),
            Place(label="b", lat=35.002, lng=139.002),
            [],
            "WALK",
            "TRAFFIC_FREE",
        )

    assert result.legs[0].maneuver_points[-1] == (35.0020004, 139.0020004)


def test_far_leg_end_is_not_added_as_maneuver() -> None:
    payload = _routes_payload()
    payload["routes"][0]["legs"][0]["endLocation"] = {
        "latLng": {"latitude": 35.5, "longitude": 139.5}
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with _client(httpx.MockTransport(handler)) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        result = routes.compute_route(
            Place(label="a", lat=35.0, lng=139.0),
            Place(label="b", lat=35.002, lng=139.002),
            [],
            "WALK",
            "TRAFFIC_FREE",
        )

    assert result.legs[0].maneuver_points == ((35.0, 139.0), (35.002, 139.002))


def test_compute_route_walk_has_no_traffic_model() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_routes_payload())

    with _client(httpx.MockTransport(handler)) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        result = routes.compute_route(
            Place(label="a", lat=35.0, lng=139.0),
            Place(label="b", lat=35.01, lng=139.01),
            [],
            "WALK",
            "TRAFFIC_FREE",
        )

    body = bodies[0]
    assert set(body) <= ALLOWED_BODY_KEYS
    assert "drivingOptions" not in body
    assert "trafficModel" not in body  # WALK では trafficModel を受け付けない
    assert "intermediates" not in body
    assert "via" not in body  # intermediates が無いとき via も付けない
    assert body["polylineQuality"] == "HIGH_QUALITY"
    assert result.travel_mode == "WALK"
    assert result.traffic_model == "TRAFFIC_FREE"


def test_compute_route_uses_injected_max_intermediates() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=_routes_payload())

    with _client(httpx.MockTransport(handler)) as client:
        routes = RoutesClientImpl(
            _geo(), client=client, key="test-key", max_intermediates=1
        )
        with pytest.raises(ValueError) as excinfo:
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                [
                    Place(label="c1", lat=35.001, lng=139.001),
                    Place(label="c2", lat=35.002, lng=139.002),
                ],
                "WALK",
                "TRAFFIC_FREE",
            )
    assert "最大 1 件" in str(excinfo.value)
    assert called is False


def test_compute_route_rejects_six_intermediates_without_request() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=_routes_payload())

    intermediates = [Place(label=f"m{i}", lat=35.0 + i / 1000, lng=139.0) for i in range(6)]
    with _client(httpx.MockTransport(handler)) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        with pytest.raises(ValueError):
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                intermediates,
                "DRIVE",
                "BEST_GUESS",
            )

    assert called is False


def test_compute_route_rejects_unknown_travel_mode() -> None:
    with _client(httpx.MockTransport(lambda r: httpx.Response(200, json={}))) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        with pytest.raises(ValueError):
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                [],
                "BICYCLE",
                "BEST_GUESS",
            )


def test_compute_route_429_raises_route_error_with_retry_after() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "7"},
            json={
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "quota exceeded for computeRoutes",
                }
            },
        )

    with _client(httpx.MockTransport(handler)) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        with pytest.raises(RouteError) as excinfo:
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                [],
                "DRIVE",
                "BEST_GUESS",
            )

    err = excinfo.value
    assert err.status_code == 429
    assert err.retry_after_s == 7.0
    assert err.detail is not None and "quota exceeded" in err.detail


def test_compute_route_500_raises_route_error() -> None:
    with _client(httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        with pytest.raises(RouteError) as excinfo:
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                [],
                "DRIVE",
                "BEST_GUESS",
            )

    assert excinfo.value.status_code == 500
    assert excinfo.value.retry_after_s is None


def test_compute_route_missing_legs_key_raises_route_error() -> None:
    payload = {"routes": [{"distanceMeters": 1}]}

    with _client(httpx.MockTransport(lambda r: httpx.Response(200, json=payload))) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        with pytest.raises(RouteError) as excinfo:
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                [],
                "DRIVE",
                "BEST_GUESS",
            )

    assert excinfo.value.detail is not None and "distanceMeters" in excinfo.value.detail


def test_compute_route_missing_distance_key_raises_route_error() -> None:
    payload = {
        "routes": [
            {
                "legs": [
                    {
                        "distanceMeters": 1,
                        "polyline": {"encodedPolyline": "LEG_A"},
                        "steps": [
                            {
                                "startLocation": {
                                    "latLng": {"latitude": 35.0, "longitude": 139.0}
                                }
                            }
                        ],
                    }
                ]
            }
        ]
    }

    with _client(httpx.MockTransport(lambda r: httpx.Response(200, json=payload))) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        with pytest.raises(RouteError) as excinfo:
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                [],
                "DRIVE",
                "BEST_GUESS",
            )

    # ルート全体の distanceMeters は欠落を許容しない（欠落を distance 0 に化かさない）
    assert "distanceMeters" in str(excinfo.value)


def test_compute_route_broken_polyline_raises_route_error() -> None:
    payload = _routes_payload()
    payload["routes"][0]["legs"][0]["polyline"]["encodedPolyline"] = "BROKEN"
    geo = FakeGeo({}, broken=["BROKEN"])

    with _client(httpx.MockTransport(lambda r: httpx.Response(200, json=payload))) as client:
        routes = RoutesClientImpl(geo, client=client, key="test-key")
        with pytest.raises(RouteError):
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                [],
                "DRIVE",
                "BEST_GUESS",
            )


def test_compute_route_tolerates_missing_step_distance_and_start() -> None:
    # A5: steps[].distanceMeters / startLocation は mask に書いても応答から省略されうる
    payload = {
        "routes": [
            {
                "distanceMeters": 250,
                "legs": [
                    {
                        "distanceMeters": 250,
                        "polyline": {"encodedPolyline": "LEG_A"},
                        "steps": [
                            {"navigationInstruction": {"maneuver": "DEPART"}},
                            {"navigationInstruction": {"maneuver": "TURN_LEFT"}},
                        ],
                    }
                ],
            }
        ]
    }

    with _client(httpx.MockTransport(lambda r: httpx.Response(200, json=payload))) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        result = routes.compute_route(
            Place(label="a", lat=35.0, lng=139.0),
            Place(label="b", lat=35.01, lng=139.01),
            [],
            "WALK",
            "TRAFFIC_FREE",
        )

    assert result.total_distance_m == 250.0
    assert result.legs[0].points == ((35.0, 139.0), (35.002, 139.002))
    # 逆算しない: 取れない境界点は None（ここでは空 tuple）
    assert result.legs[0].maneuver_points == ()


def test_compute_route_empty_steps_raises_route_error() -> None:
    payload = {
        "routes": [
            {
                "distanceMeters": 250,
                "legs": [
                    {
                        "distanceMeters": 250,
                        "polyline": {"encodedPolyline": "LEG_A"},
                        "steps": [],
                    }
                ],
            }
        ]
    }

    with _client(httpx.MockTransport(lambda r: httpx.Response(200, json=payload))) as client:
        routes = RoutesClientImpl(_geo(), client=client, key="test-key")
        with pytest.raises(RouteError):
            routes.compute_route(
                Place(label="a", lat=35.0, lng=139.0),
                Place(label="b", lat=35.01, lng=139.01),
                [],
                "WALK",
                "TRAFFIC_FREE",
            )


# ---------------------------------------------------------------- streetview metadata


def _streetview(handler: httpx.MockTransport) -> tuple[StreetViewClientImpl, httpx.Client]:
    http = httpx.Client(transport=handler)
    return StreetViewClientImpl(client=http), http


def test_probe_zero_results_is_normal_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "test-key")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "ZERO_RESULTS"})

    sv, http = _streetview(httpx.MockTransport(handler))
    with http:
        probe = sv.probe_image_availability(35.0, 139.0, ImageParams())

    assert probe.found is False
    assert probe.pano_id is None
    assert probe.raw_status == "ZERO_RESULTS"

    assert len(seen) == 1
    parts = urlsplit(str(seen[0].url))
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == (
        "https://maps.googleapis.com/maps/api/streetview/metadata"
    )
    qs = parse_qs(parts.query)
    assert qs["location"] == ["35,139"]
    assert qs["radius"] == ["50"]
    assert qs["source"] == ["outdoor"]
    assert qs["key"] == ["test-key"]


def test_probe_ok_returns_pano(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "test-key")
    payload = {
        "status": "OK",
        "pano_id": "PANO_ABC",
        "location": {"lat": 35.0001, "lng": 139.0002},
        "date": "2023-05",
        "copyright": "© 2023 Google",
    }

    sv, http = _streetview(httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    with http:
        probe = sv.probe_image_availability(35.0, 139.0, ImageParams())

    assert probe.found is True
    assert probe.pano_id == "PANO_ABC"
    assert probe.pano_lat == pytest.approx(35.0001)
    assert probe.pano_lng == pytest.approx(139.0002)
    assert probe.captured_date == "2023-05"
    assert probe.copyright == "© 2023 Google"
    assert probe.raw_status == "OK"


def test_probe_request_denied_raises_streetview_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "test-key")
    payload = {"status": "REQUEST_DENIED", "error_message": "The Google Maps API server rejected"}

    sv, http = _streetview(httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    with http:
        with pytest.raises(StreetViewError) as excinfo:
            sv.probe_image_availability(35.0, 139.0, ImageParams())

    assert excinfo.value.api_status == "REQUEST_DENIED"


def test_probe_ok_without_pano_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "test-key")
    payload = {"status": "OK", "location": {"lat": 35.0, "lng": 139.0}}

    sv, http = _streetview(httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    with http:
        with pytest.raises(StreetViewError):
            sv.probe_image_availability(35.0, 139.0, ImageParams())


# ---------------------------------------------------------------- image URL


def test_build_image_url_uses_pano_and_official_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "test-key")
    sample = SamplePoint(
        index=0,
        distance_m=0.0,
        lat=35.0,
        lng=139.0,
        heading_deg=90.0,
        kind="interval",
        pano_id="PANO123",
    )

    sv = StreetViewClientImpl()
    url = sv.build_image_url(sample, ImageParams())

    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == STREETVIEW_IMAGE_URL
    qs = parse_qs(parts.query)
    assert qs["pano"] == ["PANO123"]
    assert "location" not in qs
    assert qs["size"] == ["640x640"]
    assert qs["fov"] == ["90"]
    assert qs["pitch"] == ["0"]
    assert qs["radius"] == ["50"]
    assert qs["source"] == ["outdoor"]
    assert qs["heading"] == ["90"]
    assert qs["return_error_code"] == ["true"]
    assert qs["key"] == ["test-key"]


def test_build_image_url_falls_back_to_location_and_omits_error_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "test-key")
    sample = SamplePoint(
        index=1,
        distance_m=100.0,
        lat=35.1,
        lng=139.2,
        heading_deg=182.5,
        kind="maneuver",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("build_image_url は fetch してはならない")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        sv = StreetViewClientImpl(client=http)
        url = sv.build_image_url(sample, ImageParams(return_error_code=False))

    qs = parse_qs(urlsplit(url).query)
    assert qs["location"] == ["35.1,139.2"]
    assert "pano" not in qs
    assert qs["heading"] == ["182.5"]
    assert "return_error_code" not in qs
    assert qs["key"] == ["test-key"]


def test_build_image_url_without_env_key_raises_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    sample = SamplePoint(
        index=0,
        distance_m=0.0,
        lat=35.0,
        lng=139.0,
        heading_deg=0.0,
        kind="interval",
        pano_id="PANO123",
    )

    with pytest.raises(MissingKeyError):
        StreetViewClientImpl().build_image_url(sample, ImageParams())


def test_probe_without_env_key_raises_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    with pytest.raises(MissingKeyError):
        StreetViewClientImpl().probe_image_availability(35.0, 139.0, ImageParams())


def test_build_image_url_rejects_non_int_fov(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "test-key")
    sample = SamplePoint(
        index=0,
        distance_m=0.0,
        lat=35.0,
        lng=139.0,
        heading_deg=0.0,
        kind="interval",
        pano_id="PANO123",
    )
    params = ImageParams()
    object.__setattr__(params, "fov", 90.5)  # frozen dataclass を型違反に壊す

    with pytest.raises(ValueError):
        StreetViewClientImpl().build_image_url(sample, params)
