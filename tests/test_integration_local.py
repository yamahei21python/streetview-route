"""R1-4: 実 unit を繋いだ局所統合テスト。

実物: GeoMathImpl / sampler.build_samples / BudgetGuard / PlanStore(tmp_path)。
HTTP は httpx.MockTransport のみ（実ネットワーク禁止）。合成 JSON はこのテスト内。
"""
from __future__ import annotations

import httpx
import pytest

from streetview_route.providers.routes import RoutesClientImpl
from streetview_route.providers.google_static import GoogleStaticSource
from streetview_route.providers.streetview import StreetViewClientImpl
from streetview_route.infra.budget import BudgetGuard
from streetview_route.domain.errors import BudgetExceeded
from streetview_route.domain.geo import GeoMathImpl
from streetview_route.planning.planner import Planner
from streetview_route.infra.store import PlanStore
from streetview_route.domain.types import DensityConfig, ImageParams, Place

API_KEY = "test-key"
CONFIG = {"route": {"traffic_model": "TRAFFIC_FREE"}}

START = (0.0, 0.0)
MID = (0.0, 0.0025)
END = (0.0, 0.005)  # 赤道沿い 0.005 度 ≒ 556 m

DENSITY = DensityConfig(
    interval_m=100.0,
    target_images=6,
    min_interval_m=40.0,
    max_images=100,
    hole_retry_rounds=2,
)
PARAMS = ImageParams()
ORIGIN = Place(label="A", lat=START[0], lng=START[1])
DEST = Place(label="B", lat=END[0], lng=END[1])


# ---------------------------------------------------------------- polyline


def _encode_value(value: int) -> str:
    v = ~(value << 1) if value < 0 else (value << 1)
    chunks: list[str] = []
    while v >= 0x20:
        chunks.append(chr((0x20 | (v & 0x1F)) + 63))
        v >>= 5
    chunks.append(chr(v + 63))
    return "".join(chunks)


def encode_polyline(points: list[tuple[float, float]]) -> str:
    """docs/CONTRACT の encodedPolyline を test 内で作る（fixture は使わない）。"""
    out: list[str] = []
    prev_lat = 0
    prev_lng = 0
    for lat, lng in points:
        ilat = round(lat * 1e5)
        ilng = round(lng * 1e5)
        out.append(_encode_value(ilat - prev_lat))
        out.append(_encode_value(ilng - prev_lng))
        prev_lat, prev_lng = ilat, ilng
    return "".join(out)


def _routes_payload() -> dict:
    """CONTRACT-R3 B2 の mask が要求する範囲の新 shape（step polyline は無い）。"""
    return {
        "routes": [
            {
                "distanceMeters": 556,
                "legs": [
                    {
                        "distanceMeters": 556,
                        "polyline": {
                            "encodedPolyline": encode_polyline([START, MID, END])
                        },
                        "startLocation": {
                            "latLng": {"latitude": START[0], "longitude": START[1]}
                        },
                        "endLocation": {
                            "latLng": {"latitude": END[0], "longitude": END[1]}
                        },
                        "steps": [
                            {
                                "distanceMeters": 278,
                                "startLocation": {
                                    "latLng": {
                                        "latitude": START[0],
                                        "longitude": START[1],
                                    }
                                },
                                "endLocation": {
                                    "latLng": {
                                        "latitude": MID[0],
                                        "longitude": MID[1],
                                    }
                                },
                                "navigationInstruction": {"maneuver": "DEPART"},
                            },
                            {
                                "distanceMeters": 278,
                                "startLocation": {
                                    "latLng": {
                                        "latitude": MID[0],
                                        "longitude": MID[1],
                                    }
                                },
                                "endLocation": {
                                    "latLng": {
                                        "latitude": END[0],
                                        "longitude": END[1],
                                    }
                                },
                                "navigationInstruction": {"maneuver": "TURN_LEFT"},
                            },
                        ],
                    }
                ],
            }
        ]
    }


# ---------------------------------------------------------------- harness


class Harness:
    """実 unit + MockTransport。HTTP 呼び出し回数は self.calls で数える。"""

    def __init__(
        self,
        root,
        *,
        daily_limit: int = 100,
        monthly_limit: int = 1000,
        hole_band: tuple[float, float] | None = None,
        traffic_model: str = "TRAFFIC_FREE",
    ) -> None:
        self.calls = {"routes": 0, "metadata": 0}
        self.hole_band = hole_band
        self.traffic_model = traffic_model
        self.config = {"route": {"traffic_model": traffic_model}}
        client = httpx.Client(transport=httpx.MockTransport(self._handle))
        self.geo = GeoMathImpl()
        self.guard = BudgetGuard(
            root / "budget_state.json",
            daily_limit=daily_limit,
            monthly_limit=monthly_limit,
        )
        self.store = PlanStore(root / "cache")
        streetview = StreetViewClientImpl(client=client, key=API_KEY)
        self.routes = RoutesClientImpl(
            self.geo, client=client, key=API_KEY, streetview=streetview
        )
        self.planner = Planner(
            routes=self.routes,
            geo=self.geo,
            guard=self.guard,
            store=self.store,
            config=self.config,
            image_source=GoogleStaticSource(streetview),
        )

    # -------------------------------------------------------- MockTransport

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "streetview/metadata" in url:
            self.calls["metadata"] += 1
            return self._metadata(request)
        if "directions/v2:computeRoutes" in url:
            self.calls["routes"] += 1
            return httpx.Response(200, json=_routes_payload())
        raise AssertionError(f"想定外の HTTP 要求: {url}")

    def _metadata(self, request: httpx.Request) -> httpx.Response:
        location = request.url.params.get("location")
        assert location is not None, "metadata に location が無い"
        lat_text, lng_text = location.split(",")
        lat = float(lat_text)
        lng = float(lng_text)

        if self.hole_band is not None and self.hole_band[0] <= lng <= self.hole_band[1]:
            return httpx.Response(200, json={"status": "ZERO_RESULTS"})

        return httpx.Response(
            200,
            json={
                "status": "OK",
                "pano_id": f"pano-{lat:.5f}-{lng:.5f}",
                "location": {"lat": lat, "lng": lng},
                "date": "2024-05",
            },
        )


def _plan(harness: Harness):
    return harness.planner.plan(ORIGIN, DEST, [], "WALK", DENSITY, PARAMS)


# ---------------------------------------------------------------- tests


def test_plan_with_real_units_yields_ok_and_urls(tmp_path) -> None:
    harness = Harness(tmp_path)
    result = _plan(harness)

    assert result.route.travel_mode == "WALK"
    assert len(result.route.legs[0].points) == 3  # 実 polyline 復号
    assert result.route.total_distance_m == pytest.approx(556.0)
    assert abs(result.route.legs[0].distance_m - 556.0) < 2.0

    assert result.estimated_images > 0
    ok = [s for s in result.samples if s.status == "ok"]
    assert len(ok) == result.estimated_images
    assert all(s.image_url for s in ok)
    assert all(
        s.image_url.startswith("https://maps.googleapis.com/maps/api/streetview?")
        for s in ok
    )
    assert all(s.pano_id for s in ok)

    # computeRoutes 1 回 + sample 数ぶんの無料 metadata
    assert harness.calls["routes"] == 1
    assert harness.calls["metadata"] == len(result.samples)


def _strip_key(url: str | None) -> str | None:
    if not url:
        return url
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "key"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), parts.fragment))


def test_second_plan_is_cache_hit_with_no_http(tmp_path) -> None:
    harness = Harness(tmp_path)
    first = _plan(harness)
    routes_calls = harness.calls["routes"]
    metadata_calls = harness.calls["metadata"]
    assert routes_calls == 1
    assert metadata_calls > 0

    key = harness.store.plan_cache_key(
        ORIGIN,
        DEST,
        [],
        "WALK",
        CONFIG["route"]["traffic_model"],
        DENSITY,
        PARAMS,
    )
    assert harness.store.load_plan(key) is not None
    assert harness.store.plan_path(key).exists()

    second = _plan(harness)

    # cache hit: 読出回数が増えない（computeRoutes も metadata も 0）
    assert harness.calls["routes"] == routes_calls
    assert harness.calls["metadata"] == metadata_calls
    assert second.estimated_images == first.estimated_images
    # cache には key= を残さない（server key を Blob に書かない）
    assert all("key=" not in (s.image_url or "") for s in second.samples)
    assert [s.image_url for s in second.samples] == [
        _strip_key(s.image_url) for s in first.samples
    ]


def test_traffic_model_does_not_split_plan_cache(tmp_path) -> None:
    # A2/B3: TRAFFIC_FREE と BEST_GUESS は同じ polyline。key を分けると 2 回課金になる
    free = Harness(tmp_path, traffic_model="TRAFFIC_FREE")
    first = _plan(free)
    assert free.calls["routes"] == 1
    assert free.calls["metadata"] > 0

    key_free = free.store.plan_cache_key(
        ORIGIN, DEST, [], "WALK", "TRAFFIC_FREE", DENSITY, PARAMS
    )
    key_best = free.store.plan_cache_key(
        ORIGIN, DEST, [], "WALK", "BEST_GUESS", DENSITY, PARAMS
    )
    assert key_free == key_best

    best = Harness(tmp_path, traffic_model="BEST_GUESS")
    second = _plan(best)

    # 2 回目は plan cache hit: computeRoutes も metadata も HTTP 0 回
    assert best.calls["routes"] == 0
    assert best.calls["metadata"] == 0
    assert second.estimated_images == first.estimated_images
    # cache には key= を残さない（server key を Blob に書かない）
    assert all("key=" not in (s.image_url or "") for s in second.samples)
    assert [s.image_url for s in second.samples] == [
        _strip_key(s.image_url) for s in first.samples
    ]


def test_walk_plan_warns_traffic_model_is_ignored(tmp_path) -> None:
    harness = Harness(tmp_path)
    result = _plan(harness)

    assert any(
        "trafficModel は効かない" in warning and "polyline は変わらない" in warning
        for warning in result.warnings
    )


def test_hole_keeps_reason_and_round_cap(tmp_path) -> None:
    harness = Harness(tmp_path, hole_band=(0.0018, 0.0028))
    result = _plan(harness)

    holes = [s for s in result.samples if s.status == "hole"]
    # 近傍のパノラマで代替できた点は ok になる。残った穴だけ理由を検査する。
    assert all(s.skip_reason for s in holes)
    assert all("ZERO_RESULTS" in (s.skip_reason or "") for s in holes)
    assert result.rounds_used <= DENSITY.hole_retry_rounds
    filled = [s for s in result.samples if "代替" in (s.skip_reason or "")]
    assert any("穴が" in w for w in result.warnings) or any(
        "補完した" in w for w in result.warnings
    )
    assert result.estimated_images == sum(1 for s in result.samples if s.status == "ok")


def test_plan_does_not_consume_image_budget(tmp_path) -> None:
    harness = Harness(tmp_path)
    before = harness.guard.used("image")

    result = _plan(harness)

    assert result.estimated_images > 0
    assert harness.guard.used("image") == before  # dry-run は予算を減らさない


def test_budget_limit_caps_images_instead_of_failing(tmp_path) -> None:
    probe = Harness(tmp_path / "probe")
    estimate = _plan(probe).estimated_images
    assert estimate > 1

    # F: 予算残を上限に組み込む。上限を超える枚数は計画しない（エラーにしない）。
    limit = estimate - 1
    limited = Harness(tmp_path / "limited", daily_limit=limit)
    result = _plan(limited)

    assert result.estimated_images <= limit
    assert any("予算残により撮像上限" in warning for warning in result.warnings)
    assert limited.guard.used("image") == (0, 0)  # dry-run は減らさない

