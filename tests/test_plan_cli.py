"""U-cli: `scripts/plan.py` のテスト。

`scripts` は package ではないので spec から読む。HTTP は httpx.MockTransport のみ
（実ネットワーク禁止）。画像エンドポイントへの fetch が起きないことを URL 集合で検証する。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

from svr.api.routes_client import RoutesClientImpl
from svr.config import load_config
from svr.core.errors import ConfigError

REPO_ROOT = Path(__file__).resolve().parents[1]
PLAN_PATH = REPO_ROOT / "scripts" / "plan.py"
CONFIG_PATH = REPO_ROOT / "config.yaml"

_spec = importlib.util.spec_from_file_location("plan_cli", PLAN_PATH)
assert _spec is not None and _spec.loader is not None
plan_cli = importlib.util.module_from_spec(_spec)
sys.modules["plan_cli"] = plan_cli
_spec.loader.exec_module(plan_cli)

API_KEY = "test-key"
ORIGIN = "35.70000,139.70000"
DEST = "35.70000,139.70500"  # 赤道付近の緯度 35.7 で経度 0.005 度 ≒ 452 m

START = (35.70000, 139.70000)
MID = (35.70000, 139.70250)
END = (35.70000, 139.70500)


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
                                "startLocation": {
                                    "latLng": {
                                        "latitude": START[0],
                                        "longitude": START[1],
                                    }
                                },
                                "endLocation": {
                                    "latLng": {"latitude": MID[0], "longitude": MID[1]}
                                },
                                "navigationInstruction": {"maneuver": "DEPART"},
                            },
                            {
                                "distanceMeters": 226,
                                "startLocation": {
                                    "latLng": {"latitude": MID[0], "longitude": MID[1]}
                                },
                                "endLocation": {
                                    "latLng": {"latitude": END[0], "longitude": END[1]}
                                },
                                "navigationInstruction": {"maneuver": "TURN_LEFT"},
                            },
                        ],
                    }
                ],
            }
        ]
    }


class FakeApis:
    """MockTransport の応答。呼ばれた URL を全部残す（画像 fetch の検出用）。"""

    def __init__(self, *, always_missing: bool = False) -> None:
        self.urls: list[str] = []
        self.always_missing = always_missing

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.urls.append(url)
        if "streetview/metadata" in url:
            return self._metadata(request)
        if "directions/v2:computeRoutes" in url:
            return httpx.Response(200, json=_routes_payload())
        raise AssertionError(f"想定外の HTTP 要求（画像 fetch を含む）: {url}")

    def _metadata(self, request: httpx.Request) -> httpx.Response:
        if self.always_missing:
            return httpx.Response(200, json={"status": "ZERO_RESULTS"})
        location = request.url.params.get("location")
        assert location is not None, "metadata に location が無い"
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

    # ------------------------------------------------------------ 検証 helper

    def metadata_calls(self) -> int:
        return sum(1 for url in self.urls if "streetview/metadata" in url)

    def routes_calls(self) -> int:
        return sum(1 for url in self.urls if "directions/v2:computeRoutes" in url)

    def image_fetches(self) -> list[str]:
        # 画像エンドポイントは ".../streetview?" 形式。metadata は ".../streetview/metadata?"
        return [
            url
            for url in self.urls
            if "/maps/api/streetview?" in url and "metadata" not in url
        ]


# ---------------------------------------------------------------- fixture


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("SVR_SERVER_KEY", API_KEY)
    return API_KEY


@pytest.fixture(autouse=True)
def _isolated_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """予算の実台帳（repo 直下）をテストで汚さない・読まない。"""
    monkeypatch.setattr(
        plan_cli, "_state_path", lambda raw: tmp_path / "budget_state.json"
    )


def _run(fake: FakeApis, tmp_path: Path, extra: list[str] | None = None) -> tuple[int, Path]:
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


# ---------------------------------------------------------------- 地点 parse


def test_parse_coordinate_string() -> None:
    place = plan_cli.parse_place("35.72766, 139.76700")
    assert place.has_coords
    assert place.lat == pytest.approx(35.72766)
    assert place.lng == pytest.approx(139.76700)
    assert place.address is None


def test_parse_address_string() -> None:
    place = plan_cli.parse_place("東京都文京区根津 1-28-9")
    assert not place.has_coords
    assert place.address == "東京都文京区根津 1-28-9"
    assert place.label == "東京都文京区根津 1-28-9"


def test_parse_address_with_comma_is_not_coords() -> None:
    place = plan_cli.parse_place("Nezu 1-28-9, Bunkyo City")
    assert not place.has_coords
    assert place.address == "Nezu 1-28-9, Bunkyo City"


def test_parse_invalid_coordinate_exits_2_without_usage(
    tmp_path: Path, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code = plan_cli.main(
        ["--config", str(CONFIG_PATH), "--origin", "35.7,", "--destination", DEST],
        transport=FakeApis().transport(),
        out_dir=tmp_path,
    )
    assert code == 2
    captured = capsys.readouterr()
    assert "地点の形式が不正" in captured.err
    assert "usage" not in captured.err.lower()

    # 範囲外の座標も同じ扱い
    code = plan_cli.main(
        ["--config", str(CONFIG_PATH), "--origin", "999,999", "--destination", DEST],
        transport=FakeApis().transport(),
        out_dir=tmp_path,
    )
    assert code == 2


def test_waypoint_over_max_waypoints_exits_2(tmp_path: Path, key: str) -> None:
    cfg = load_config(CONFIG_PATH)
    limit = cfg["route"]["max_waypoints"]
    extra: list[str] = []
    for index in range(limit + 1):
        extra.extend(["--waypoint", f"waypoint-{index}"])
    code, out = _run(FakeApis(), tmp_path, extra)
    assert code == 2
    assert not out.exists()


# ---------------------------------------------------------------- parse_place 経由の CLI


def test_interval_override_is_reflected_in_density(
    tmp_path: Path, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _run(FakeApis(), tmp_path, ["--interval", "250"])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["plan"]["interval_m_used"] == pytest.approx(250.0)

    code, out = _run(FakeApis(), tmp_path / "base", [])
    assert code == 0
    config_interval = load_config(CONFIG_PATH)["density"]["interval_m"]
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["plan"]["interval_m_used"] == pytest.approx(float(config_interval))


# ---------------------------------------------------------------- 配線


def test_build_planner_wires_streetview_into_routes(tmp_path: Path) -> None:
    cfg = load_config(CONFIG_PATH)
    planner = plan_cli.build_planner(
        cfg, transport=FakeApis().transport(), out_dir=tmp_path
    )
    assert isinstance(planner._routes, RoutesClientImpl)
    # planner は routes.probe_image_availability を呼ぶ。streetview 委譲が無いと probe が落ちる
    assert getattr(planner._routes, "_streetview", None) is not None


# ---------------------------------------------------------------- 実行


def test_main_writes_plan_json_and_summary(
    tmp_path: Path, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeApis()
    code, out = _run(fake, tmp_path)

    assert code == 0
    assert out.is_file()
    payload = json.loads(out.read_text(encoding="utf-8"))

    assert payload["plan"]["estimated_images"] > 0
    for section in ("plan", "samples", "warnings", "holes", "dropped", "budget", "route"):
        assert section in payload
    assert len(payload["samples"]) > 0
    assert payload["plan"]["estimated_images"] == sum(
        1 for sample in payload["samples"] if sample["status"] == "ok"
    )
    cost = payload["cost_estimate_usd"]
    assert cost["unit_usd"]["image"] == pytest.approx(0.007)
    assert cost["unknown"] == []
    assert cost["free_month_caps"]["static_street_view"] == 10000
    assert cost["this_plan_usd"]["route_call"] == pytest.approx(0.005)
    assert cost["within_free_cap"] == {"image": True, "route_call": True}
    # 画像は取得していない: 実使用量は増えない（予約と実取得を混ぜない）
    assert payload["budget"]["used_month"] == 0
    assert payload["attribution"] == "Google Maps"
    # fetch.py が manifest の provider を決められるよう、計画時の provider を残す
    assert payload["provider"] == "google_static"

    captured = capsys.readouterr()
    assert "=== 撮像計画の見積" in captured.out
    assert "撮像点" in captured.out
    assert "無料上限 10,000/月" in captured.out
    assert "累計で内" in captured.out

    # 画像は取得しない: 呼ばれたのは computeRoutes と metadata のみ
    assert fake.routes_calls() == 1
    assert fake.metadata_calls() == len(payload["samples"])
    assert fake.image_fetches() == []


def test_plan_cache_hit_counts_zero_route_calls(
    tmp_path: Path, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeApis()
    code, out = _run(fake, tmp_path)
    assert code == 0
    first = json.loads(out.read_text(encoding="utf-8"))
    assert first["cost_estimate_usd"]["this_plan_usd"]["route_call"] == pytest.approx(0.005)
    metadata_after_first = fake.metadata_calls()

    # 同じ out_dir（= 同じ plan cache）でもう一度。computeRoutes は増えない
    code, out = _run(fake, tmp_path)
    assert code == 0
    second = json.loads(out.read_text(encoding="utf-8"))
    assert fake.routes_calls() == 1
    assert fake.metadata_calls() == metadata_after_first
    cost = second["cost_estimate_usd"]
    assert cost["this_plan_usd"]["route_call"] == 0.0
    assert cost["within_free_cap"]["route_call"] is True


def test_no_image_url_is_fetched(
    tmp_path: Path, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeApis()
    code, out = _run(fake, tmp_path)
    assert code == 0

    payload = json.loads(out.read_text(encoding="utf-8"))
    image_urls = [
        sample["image_url"] for sample in payload["samples"] if sample["image_url"]
    ]
    assert image_urls, "ok 点には計画 URL が載る"
    for url in image_urls:
        assert url.startswith("https://maps.googleapis.com/maps/api/streetview?")
        assert url not in fake.urls

    # 呼出集合は 2 種のみ（画像エンドポイントが混ざらない）
    kinds = {
        "metadata" if "streetview/metadata" in url else "routes"
        for url in fake.urls
    }
    assert kinds == {"metadata", "routes"}
    assert fake.image_fetches() == []


def test_missing_key_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    code, out = _run(FakeApis(), tmp_path)
    assert code == 2
    assert not out.exists()
    captured = capsys.readouterr()
    assert "SVR_SERVER_KEY" in captured.err
    assert "Traceback" not in captured.err


def test_zero_estimated_images_exits_0_with_warning(
    tmp_path: Path, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeApis(always_missing=True)
    code, out = _run(fake, tmp_path)

    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["plan"]["estimated_images"] == 0
    assert any("撮像対象 0" in warning for warning in payload["warnings"])
    captured = capsys.readouterr()
    assert "撮像計画の見積" in captured.out


def test_route_geojson_is_written_beside_plan(tmp_path: Path, key: str) -> None:
    # plan.json のスキーマは変えず、閲覧用の形状だけ別ファイルに出す。
    code, out = _run(FakeApis(), tmp_path)
    assert code == 0

    geojson = out.with_suffix(".geojson")
    assert geojson.is_file()
    payload = json.loads(geojson.read_text(encoding="utf-8"))
    geometry = payload["features"][0]["geometry"]
    assert geometry["type"] == "MultiLineString"
    assert len(geometry["coordinates"]) >= 1
    assert len(geometry["coordinates"][0]) >= 2


def test_cache_backend_is_local_outside_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(CONFIG_PATH)
    monkeypatch.delenv("SVR_ENV", raising=False)
    assert plan_cli._cache_backend(cfg) == "local"

    monkeypatch.setenv("SVR_ENV", "production")
    assert plan_cli._cache_backend(cfg) == "vercel_blob"


def test_production_cache_without_blob_token_fails_clearly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(CONFIG_PATH)
    monkeypatch.setenv("SVR_ENV", "production")
    monkeypatch.delenv("BLOB_READ_WRITE_TOKEN", raising=False)
    with pytest.raises(ConfigError):
        plan_cli._wire(cfg)
