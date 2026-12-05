"""pano_guard の失敗分類。握り潰さず、種類が分かることを固定する。"""
from __future__ import annotations

import httpx
import pytest

from streetview_route.domain.types import LegGeometry, RouteGeometry, SamplePoint
from streetview_route.providers import pano_guard as pg


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_create_tile_session_raises_on_http_error() -> None:
    with _client(lambda request: httpx.Response(500, json={"error": "boom"})) as client:
        with pytest.raises(pg.TileSessionError) as excinfo:
            pg.create_tile_session(client, "key")
    assert excinfo.value.status_code == 500


def test_create_tile_session_raises_on_missing_session() -> None:
    with _client(lambda request: httpx.Response(200, json={"expiry": 1})) as client:
        with pytest.raises(pg.TileSessionError):
            pg.create_tile_session(client, "key")


def test_tile_metadata_requires_session() -> None:
    with _client(lambda request: httpx.Response(200, json={})) as client:
        with pytest.raises(pg.TileMetadataError):
            pg.tile_metadata(client, None, "key", pano="x")


def test_tile_metadata_raises_on_http_error() -> None:
    with _client(lambda request: httpx.Response(503, text="down")) as client:
        with pytest.raises(pg.TileMetadataError):
            pg.tile_metadata(client, "session", "key", pano="x")


def test_pano_thumb_returns_none_only_for_missing_image() -> None:
    with _client(lambda request: httpx.Response(400, text="no image")) as client:
        assert pg.pano_thumb(client, "CAoS-x") is None
    with _client(lambda request: httpx.Response(500, text="oops")) as client:
        with pytest.raises(pg.ThumbnailError):
            pg.pano_thumb(client, "x")


def test_static_pano_zero_results_is_none_and_http_error_raises() -> None:
    with _client(
        lambda request: httpx.Response(200, json={"status": "ZERO_RESULTS"})
    ) as client:
        assert pg.static_pano(client, "key", 35.0, 139.0) is None
    with _client(lambda request: httpx.Response(500, text="down")) as client:
        with pytest.raises(pg.StaticMetadataError):
            pg.static_pano(client, "key", 35.0, 139.0)


def test_gemini_indoor_raises_on_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    with _client(
        lambda request: httpx.Response(429, json={"error": {"message": "quota"}})
    ) as client:
        with pytest.raises(pg.IndoorCheckError):
            pg.gemini_indoor_probability(client, b"jpeg")


def _route() -> RouteGeometry:
    leg = LegGeometry(points=((0.0, 0.0), (0.0, 0.001)), distance_m=111.0, maneuver_points=((0.0, 0.0),))
    return RouteGeometry(
        legs=(leg,), travel_mode="DRIVE", total_distance_m=111.0, traffic_model="TRAFFIC_FREE"
    )


def test_repair_samples_reports_errors_and_continues() -> None:
    sample = SamplePoint(
        index=0,
        distance_m=0.0,
        lat=0.0,
        lng=0.0,
        heading_deg=0.0,
        kind="maneuver",
        status="hole",
        skip_reason="google_web で pano が見つからない",
    )
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, text="down")

    with _client(handler) as client:
        report = pg.repair_samples(
            [sample],
            _route(),
            __import__("streetview_route.domain.geo", fromlist=["GeoMathImpl"]).GeoMathImpl(),
            client,
            "session",
            "key",
            reject_indoor=True,
        )
    assert report.fixed == 0
    assert report.errors and "seq=0" in report.errors[0]
    assert calls["n"] >= 1
    # 穴のまま理由も保持する
    assert sample.status == "hole"
    assert "見つからない" in (sample.skip_reason or "")
