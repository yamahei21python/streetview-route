"""R6 C2/C4: provider 切替（1 run 1 provider）のテスト。

Token 無し・不正値は exit 2、provider 違いは別 cache、plan は混ざらない。
HTTP は MockTransport のみ（実ネットワーク禁止）。
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import httpx
import pytest

from streetview_route.config import (
    load_config,
    provider_from_config,
    providers_from_config,
)
from streetview_route.providers.base import ImageRef, PanoHit
from streetview_route.planning.planner import Planner
from streetview_route.infra.store import PlanStore
from streetview_route.domain.types import (
    DensityConfig,
    ImageParams,
    LegGeometry,
    Place,
    ProbeResult,
    RouteGeometry,
    SamplePoint,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PLAN_PATH = REPO_ROOT / "scripts" / "plan.py"
CONFIG_PATH = REPO_ROOT / "config.yaml"

_spec = importlib.util.spec_from_file_location("plan_cli_provider", PLAN_PATH)
assert _spec is not None and _spec.loader is not None
plan_cli = importlib.util.module_from_spec(_spec)
sys.modules["plan_cli_provider"] = plan_cli
_spec.loader.exec_module(plan_cli)

API_KEY = "test-key"
MAPILLARY_TOKEN = "test-mapillary-token"
ORIGIN = "35.70000,139.70000"
DEST = "35.70000,139.70500"

START = (35.7, 139.7)
MID = (35.7, 139.7025)
END = (35.7, 139.705)


# ---------------------------------------------------------------- 合成 JSON


def _encode_value(value: int) -> str:
    v = ~(value << 1) if value < 0 else (value << 1)
    chunks: list[str] = []
    while v >= 0x20:
        chunks.append(chr((0x20 | (v & 0x1F)) + 63))
        v >>= 5
    chunks.append(chr(v + 63))
    return "".join(chunks)


def encode_polyline(points: list[tuple[float, float]]) -> str:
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
    return {
        "routes": [
            {
                "distanceMeters": 452,
                "legs": [
                    {
                        "distanceMeters": 452,
                        "polyline": {"encodedPolyline": encode_polyline([START, MID, END])},
                        "steps": [
                            {
                                "distanceMeters": 226,
                                "startLocation": {"latLng": {"latitude": START[0], "longitude": START[1]}},
                                "endLocation": {"latLng": {"latitude": MID[0], "longitude": MID[1]}},
                                "navigationInstruction": {"maneuver": "DEPART"},
                            },
                            {
                                "distanceMeters": 226,
                                "startLocation": {"latLng": {"latitude": MID[0], "longitude": MID[1]}},
                                "endLocation": {"latLng": {"latitude": END[0], "longitude": END[1]}},
                                "navigationInstruction": {"maneuver": "TURN_LEFT"},
                            },
                        ],
                    }
                ],
            }
        ]
    }


def _mapillary_images() -> list[dict]:
    items: list[dict] = []
    for index in range(13):
        lng = 139.699 + 0.0005 * index
        items.append(
            {
                "id": f"map-{index}",
                "computed_geometry": {"type": "Point", "coordinates": [lng, 35.7]},
                "compass_angle": 90.0,
                "captured_at": 1_700_000_000_000,
                "is_pano": True,
                "camera_type": "equirectangular",
                "width": 2048,
                "height": 1024,
                "thumb_1024_url": f"https://thumb.example/{index}.jpg",
                "creator": {"username": "carol"},
            }
        )
    return items


class FakeApis:
    """Google Routes + Mapillary Graph。呼ばれた URL を全部残す。"""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.urls.append(url)
        if "directions/v2:computeRoutes" in url:
            return httpx.Response(200, json=_routes_payload())
        if url.startswith("https://graph.mapillary.com/images"):
            return httpx.Response(200, json={"data": _mapillary_images()})
        if "streetview/metadata" in url:
            location = request.url.params.get("location", "")
            lat_text, lng_text = location.split(",")
            lat = float(lat_text)
            lng = float(lng_text)
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "pano_id": f"pano-{lat:.5f}-{lng:.5f}",
                    "location": {"lat": lat, "lng": lng},
                    "date": "2024-05",
                },
            )
        raise AssertionError(f"想定外の HTTP 要求: {url}")

    def routes_calls(self) -> int:
        return sum(1 for url in self.urls if "directions/v2:computeRoutes" in url)

    def mapillary_calls(self) -> int:
        return sum(1 for url in self.urls if "graph.mapillary.com/images" in url)


def _run(
    fake: FakeApis, tmp_path: Path, extra: list[str] | None = None
) -> tuple[int, Path]:
    out = tmp_path / "plan.json"
    argv = [
        "--config",
        str(CONFIG_PATH),
        "--origin",
        ORIGIN,
        "--destination",
        DEST,
        "--out",
        str(out),
    ]
    if extra:
        argv.extend(extra)
    code = plan_cli.main(argv, transport=fake.transport(), out_dir=tmp_path)
    return code, out


# ---------------------------------------------------------------- config


def test_config_default_provider_is_google_static() -> None:
    cfg = load_config(CONFIG_PATH)
    assert provider_from_config(cfg) == "google_static"
    providers = providers_from_config(cfg)
    assert providers["google_static"]["key_env"] == "SVR_SERVER_KEY"
    assert providers["mapillary"]["max_match_m"] == 50
    assert providers["mapillary"]["min_quality_score"] is None
    assert providers["mapillary"]["prefer_pano"] is True
    assert providers["mapillary"]["max_bbox_splits"] == 4


def test_config_provider_is_required() -> None:
    from streetview_route.domain.errors import ConfigError

    with pytest.raises(ConfigError) as excinfo:
        provider_from_config({"route": {}})
    assert "provider" in str(excinfo.value)


def test_providers_config_requires_keys() -> None:
    from streetview_route.domain.errors import ConfigError

    cfg = load_config(CONFIG_PATH)
    broken = json.loads(json.dumps(cfg))
    del broken["providers"]["mapillary"]["max_bbox_splits"]
    with pytest.raises(ConfigError):
        providers_from_config(broken)


# ---------------------------------------------------------------- plan cache key


def test_plan_cache_key_changes_with_provider(tmp_path: Path) -> None:
    store = PlanStore(tmp_path / "cache")
    density = DensityConfig()
    params = ImageParams()
    origin = Place(label="A", lat=35.7, lng=139.7)
    dest = Place(label="B", lat=35.7, lng=139.705)
    google = store.plan_cache_key(origin, dest, [], "WALK", "TRAFFIC_FREE", density, params)
    explicit_google = store.plan_cache_key(
        origin,
        dest,
        [],
        "WALK",
        "TRAFFIC_FREE",
        density,
        params,
        provider_id="google_static",
    )
    mapillary = store.plan_cache_key(
        origin,
        dest,
        [],
        "WALK",
        "TRAFFIC_FREE",
        density,
        params,
        provider_id="mapillary",
    )
    assert google == explicit_google
    assert mapillary != google


def test_probe_cache_key_changes_with_provider(tmp_path: Path) -> None:
    a = PlanStore.probe_cache_key(35.7, 139.7, ImageParams(), provider_id="google_static")
    b = PlanStore.probe_cache_key(35.7, 139.7, ImageParams(), provider_id="mapillary")
    assert a != b


# ---------------------------------------------------------------- CLI 切替


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", API_KEY)
    monkeypatch.setenv("SVR_MAPILLARY_TOKEN", MAPILLARY_TOKEN)


def test_mapillary_without_token_exits_2_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", API_KEY)
    monkeypatch.delenv("SVR_MAPILLARY_TOKEN", raising=False)
    fake = FakeApis()
    code, out = _run(fake, tmp_path, ["--provider", "mapillary"])
    assert code == 2
    assert not out.exists()
    captured = capsys.readouterr()
    assert "SVR_MAPILLARY_TOKEN" in captured.err
    assert "Traceback" not in captured.err
    assert len(captured.err.strip().splitlines()) == 1
    assert fake.urls == []  # 通信前に落ちる


def test_invalid_provider_exits_2(
    tmp_path: Path, env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeApis()
    code, out = _run(fake, tmp_path, ["--provider", "kartaview"])
    assert code == 2
    assert not out.exists()
    captured = capsys.readouterr()
    assert "--provider" in captured.err
    assert fake.urls == []


def test_mapillary_plan_writes_attribution_and_zero_price(
    tmp_path: Path, env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeApis()
    code, out = _run(fake, tmp_path, ["--provider", "mapillary"])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))

    assert payload["plan"]["estimated_images"] > 0
    for sample in payload["samples"]:
        assert sample["attribution"] == "© Mapillary carol (CC-BY-SA-4.0)"
        if sample["status"] == "ok":
            assert sample["image_url"].startswith("https://thumb.example/")

    assert payload["attribution"].startswith("© Mapillary")
    assert "CC-BY-SA-4.0" in payload["attribution_note"]

    cost = payload["cost_estimate_usd"]
    assert cost["unit_usd"]["image"] == 0.0
    assert cost["unknown"] == []
    assert cost["this_plan_usd"]["image"] == 0.0
    assert cost["free_month_caps"] == {
        "static_street_view": None,
        "compute_routes": None,
        "map_load": None,
    }
    assert "Mapillary は課金無し" in cost["note"]

    # 1 plan 1 search。画像 bytes は取らない
    assert fake.routes_calls() == 1
    assert fake.mapillary_calls() == 1
    assert not [url for url in fake.urls if "/maps/api/streetview" in url]
    assert not [url for url in fake.urls if "thumb.example" in url]

    captured = capsys.readouterr()
    assert "Mapillary" in captured.out


def test_google_provider_is_unchanged_when_explicit(
    tmp_path: Path, env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    # mapillary token があっても google_static なら metadata 経路（混在しない）
    fake = FakeApis()
    code, out = _run(fake, tmp_path, ["--provider", "google_static"])
    assert code == 0
    assert fake.mapillary_calls() == 0
    assert [url for url in fake.urls if "streetview/metadata" in url]
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["attribution"] == "Google Maps"
    assert all("attribution" not in sample for sample in payload["samples"])


# ---------------------------------------------------------------- planner 混在禁止


M_PER_DEG = 111_320.0


class FakeGeo:
    def cumulative_distances(self, points):
        out = [0.0]
        for a, b in zip(points, points[1:]):
            out.append(out[-1] + self.distance_m(a, b))
        return out

    def distance_m(self, a, b) -> float:
        return math.hypot((a[0] - b[0]) * M_PER_DEG, (a[1] - b[1]) * M_PER_DEG)

    def bearing_deg(self, a, b) -> float:
        return 90.0

    def decode_polyline(self, encoded: str):
        raise NotImplementedError

    def point_at_distance(self, points, cumulative, distance_m):
        return points[0], 90.0


class FakeRoutes:
    def __init__(self) -> None:
        self.compute_calls = 0

    def compute_route(self, origin, destination, intermediates, travel_mode, traffic_model):
        self.compute_calls += 1
        leg = LegGeometry(points=(START, END), distance_m=452.0, maneuver_points=(START,))
        return RouteGeometry(
            legs=(leg,), travel_mode=travel_mode, total_distance_m=452.0,
            traffic_model=traffic_model,
        )

    def probe_image_availability(self, lat, lng, params):
        raise AssertionError("provider 経由で呼ばれるべきではない")

    def build_image_url(self, sample, params):
        raise AssertionError("provider 経由で呼ばれるべきではない")


class FakeGuard:
    def check_and_raise(self, kind="image", n=1) -> None:
        return None

    def record(self, kind="image", n=1) -> None:
        return None


class CountingSource:
    license_id = "test"

    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.probe_points: list[tuple[float, float]] = []

    def plan_probes(self, route, points):
        hits = []
        for lat, lng in points:
            self.probe_points.append((lat, lng))
            hits.append(PanoHit(pano_id=f"{self.provider_id}-{lat}-{lng}", lat=lat, lng=lng))
        return hits

    def image_ref(self, point, hit, heading_deg):
        return ImageRef(url=f"https://example.test/{point.pano_id}")

    def attribution_for(self, hit):
        return self.provider_id

    def pricing_view(self):
        return {}


def _two_samples(route, density, geo):
    return [
        SamplePoint(index=0, distance_m=0.0, lat=START[0], lng=START[1], heading_deg=90.0, kind="maneuver"),
        SamplePoint(index=1, distance_m=100.0, lat=START[0], lng=139.701, heading_deg=90.0, kind="interval"),
    ]


def test_plans_do_not_mix_providers(tmp_path: Path) -> None:
    store = PlanStore(tmp_path / "cache")
    routes = FakeRoutes()
    density = DensityConfig(interval_m=100.0, target_images=2, min_interval_m=40.0)
    params = ImageParams()
    origin = Place(label="A", lat=START[0], lng=START[1])
    dest = Place(label="B", lat=END[0], lng=END[1])
    config = {"route": {"traffic_model": "TRAFFIC_FREE"}}

    google = CountingSource("google_static")
    mapillary = CountingSource("mapillary")
    planner_google = Planner(
        routes, FakeGeo(), FakeGuard(), store, config,
        sample_builder=_two_samples, image_source=google,
    )
    planner_map = Planner(
        routes, FakeGeo(), FakeGuard(), store, config,
        sample_builder=_two_samples, image_source=mapillary,
    )

    first = planner_google.plan(origin, dest, [], "WALK", density, params)
    second = planner_map.plan(origin, dest, [], "WALK", density, params)

    assert routes.compute_calls == 2  # 別 provider = 別 cache。compute を共有しない
    assert len(google.probe_points) == 2
    assert len(mapillary.probe_points) == 2  # probe cache も混ざらない
    assert first.estimated_images == 2
    assert second.estimated_images == 2
    assert all("google_static" in (s.image_url or "") for s in first.samples)
    assert all("mapillary" in (s.image_url or "") for s in second.samples)

    # 同じ provider の再実行だけが cache hit
    planner_google.plan(origin, dest, [], "WALK", density, params)
    assert routes.compute_calls == 2
    assert len(google.probe_points) == 2
