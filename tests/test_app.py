"""M2 UI (`app.py`) のテスト。

TestClient のみ。実 Planner・実ネットワーク・Google API は叩かない
（plan_runner を fake に差し替える）。画像 0 枚・課金 0。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from streetview_route.apps import api as app_module
from streetview_route.domain.types import (
    DensityConfig,
    LegGeometry,
    PlanResult,
    RouteGeometry,
    SamplePoint,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "config.yaml"
STATIC_DIR = REPO_ROOT / "static"


def make_result() -> PlanResult:
    route = RouteGeometry(
        legs=(
            LegGeometry(
                points=((35.7000, 139.7000), (35.7000, 139.7025), (35.7000, 139.7050)),
                distance_m=452.0,
                maneuver_points=((35.7000, 139.7000), (35.7000, 139.7050)),
            ),
        ),
        travel_mode="WALK",
        total_distance_m=452.0,
        traffic_model="TRAFFIC_FREE",
    )
    density = DensityConfig(
        interval_m=100.0,
        target_images=20,
        min_interval_m=40.0,
        max_images=100,
        hole_retry_rounds=2,
    )
    samples = [
        SamplePoint(
            index=0,
            distance_m=0.0,
            lat=35.7000,
            lng=139.7000,
            heading_deg=90.0,
            kind="maneuver",
            pano_id="pano-0",
            captured_date="2024-05",
            status="ok",
            image_url="https://maps.googleapis.com/maps/api/streetview?pano=pano-0",
        ),
        SamplePoint(
            index=1,
            distance_m=150.0,
            lat=35.7000,
            lng=139.7015,
            heading_deg=90.0,
            kind="interval",
            pano_id="pano-1",
            captured_date="2023-11",
            offset_m=2.0,
            status="ok",
            image_url="https://maps.googleapis.com/maps/api/streetview?pano=pano-1",
        ),
        SamplePoint(
            index=2,
            distance_m=250.0,
            lat=35.7000,
            lng=139.7025,
            heading_deg=90.0,
            kind="interval",
            status="hole",
            skip_reason="Street View のパノラマが見つからない（metadata status=ZERO_RESULTS）",
        ),
        SamplePoint(
            index=3,
            distance_m=350.0,
            lat=35.7000,
            lng=139.7035,
            heading_deg=90.0,
            kind="interval",
            pano_id="pano-3",
            captured_date="2022-08",
            status="ok",
            image_url="https://maps.googleapis.com/maps/api/streetview?pano=pano-3",
        ),
        SamplePoint(
            index=4,
            distance_m=452.0,
            lat=35.7000,
            lng=139.7050,
            heading_deg=90.0,
            kind="maneuver",
            pano_id="pano-0",
            status="duplicate",
            skip_reason="同じパノラマ pano-0 が 0.0 m 地点で既に使われている",
        ),
    ]
    return PlanResult(
        route=route,
        samples=samples,
        density=density,
        rounds_used=0,
        estimated_images=3,
        dropped=2,
        warnings=[],
    )


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.result = make_result()

    def __call__(self, cfg: dict, provider: str, body, out_dir: Path):
        self.calls.append((provider, body.model_dump()))
        return app_module.PlanOutcome(result=self.result, route_calls=1)


@pytest.fixture
def client(tmp_path: Path) -> tuple[TestClient, FakeRunner]:
    settings = app_module.Settings(
        config_path=CONFIG_PATH,
        static_dir=STATIC_DIR,
        out_dir=tmp_path,
        runs_root=tmp_path,
    )
    runner = FakeRunner()

    def budget_factory(cfg: dict, out_dir: Path):
        limits = app_module.budget_limits_from_config(cfg)
        return app_module.BudgetGuard(
            tmp_path / "budget_state.json",
            daily_limit=limits["images_per_day"],
            monthly_limit=limits["images_per_month"],
        )

    application = app_module.create_app(
        settings, plan_runner=runner, budget_factory=budget_factory
    )
    return TestClient(application), runner


def _plan_body() -> dict:
    return {
        "origin": {"lat": 35.7000, "lng": 139.7000},
        "destination": {"lat": 35.7000, "lng": 139.7050},
        "waypoints": [{"lat": 35.7000, "lng": 139.7025}],
        "mode": "WALK",
        "provider": "google_static",
        "target_images": 20,
        "interval_m": 100,
    }


# ---------------------------------------------------------------- static / config


def test_index_is_html(client) -> None:
    test_client, _runner = client
    response = test_client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    body = response.text
    assert "Google Maps" in body
    assert 'translate="no"' in body


def test_static_js_is_served(client) -> None:
    test_client, _runner = client
    response = test_client.get("/static/app.js")
    assert response.status_code == 200
    assert "地図を開く" in response.text or "loadMapsScript" in response.text


def test_map_config_never_returns_server_key(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_BROWSER_KEY", "browser-key-123")
    monkeypatch.setenv("SVR_SERVER_KEY", "server-secret-999")
    test_client, _runner = client

    response = test_client.get("/api/map-config")
    assert response.status_code == 200
    payload = response.json()
    assert payload["map_key"] == "browser-key-123"
    assert payload["max_waypoints"] == 5
    assert payload["defaults"]["mode"] in ("WALK", "DRIVE")
    assert "google_static" in payload["providers"]

    assert "server-secret-999" not in response.text
    assert "SVR_SERVER_KEY" not in response.text


def test_map_config_without_browser_key(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SVR_BROWSER_KEY", raising=False)
    test_client, _runner = client
    payload = test_client.get("/api/map-config").json()
    assert payload["map_key"] is None


# ---------------------------------------------------------------- /api/plan


def test_plan_returns_plan_and_estimate(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, runner = client

    response = test_client.post("/api/plan", json=_plan_body())
    assert response.status_code == 200
    payload = response.json()
    # image_params は実取得（acquire.js）が同じ条件で URL を組むために返す
    assert set(payload) == {"plan", "estimate", "image_params"}

    assert payload["image_params"]["size"] == "640x640"
    assert payload["image_params"]["fov"] == 90
    plan = payload["plan"]
    assert plan["route"]["legs"][0]["points"][0] == [35.7, 139.7]
    assert plan["estimated_images"] == 3
    assert len(plan["samples"]) == 5
    assert plan["samples"][0]["seq"] == 0

    estimate = payload["estimate"]
    assert estimate["plan"]["estimated_images"] == 3
    assert estimate["cost_estimate_usd"]["this_plan_usd"]["route_call"] == pytest.approx(0.005)
    assert estimate["cost_estimate_usd"]["this_plan_usd"]["image"] == pytest.approx(0.021)
    assert estimate["cost_estimate_usd"]["this_plan_usd"]["total"] == pytest.approx(0.026)
    assert estimate["attribution"] == "Google Maps"
    assert estimate["note"].startswith("これは取得前の計画 URL")
    assert len(runner.calls) == 1


def test_plan_missing_server_key_returns_503(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    test_client, runner = client
    response = test_client.post("/api/plan", json=_plan_body())
    assert response.status_code == 503
    assert response.json()["detail"] == "SVR_SERVER_KEY 未設定"
    assert runner.calls == []


def test_plan_rejects_missing_destination(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, runner = client
    body = _plan_body()
    body.pop("destination")
    response = test_client.post("/api/plan", json=body)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "入力が不正" in detail
    assert "destination" in detail
    assert runner.calls == []


def test_plan_rejects_invalid_mode_and_coords(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, _runner = client

    body = _plan_body()
    body["mode"] = "FLY"
    response = test_client.post("/api/plan", json=body)
    assert response.status_code == 422
    assert "値が不正" in response.json()["detail"]

    body = _plan_body()
    body["origin"] = {"lat": 999, "lng": 139.7}
    response = test_client.post("/api/plan", json=body)
    assert response.status_code == 422
    assert "緯度" in response.json()["detail"]


def test_plan_unexpected_error_is_500_without_internals(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, runner = client

    def boom(*_args, **_kwargs):
        raise RuntimeError("secret-internal-detail")

    application = test_client.app
    application.state.plan_runner = boom

    response = test_client.post("/api/plan", json=_plan_body())
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "secret-internal-detail" not in detail
    assert "RuntimeError" not in detail


def test_plan_rejects_too_many_waypoints(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, runner = client
    body = _plan_body()
    body["waypoints"] = [{"lat": 35.7, "lng": 139.7 + i / 1000} for i in range(6)]
    response = test_client.post("/api/plan", json=body)
    # 上限は config.route.max_waypoints。固定の Pydantic max_length では判定しない。
    assert response.status_code == 400
    assert "多すぎる" in response.json()["detail"]
    assert runner.calls == []


# ---------------------------------------------------------------- /api/estimate


def test_estimate_reflects_exclusions(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, _runner = client
    planned = test_client.post("/api/plan", json=_plan_body()).json()

    response = test_client.post(
        "/api/estimate",
        json={
            "plan": planned["plan"],
            "excluded_seqs": [1],
            "provider": "google_static",
        },
    )
    assert response.status_code == 200
    estimate = response.json()["estimate"]
    assert estimate["plan"]["estimated_images"] == 2
    assert estimate["plan"]["counts_by_status"]["excluded"] == 1
    assert estimate["dropped"]["excluded"] == 1
    assert estimate["cost_estimate_usd"]["this_plan_usd"]["image"] == pytest.approx(0.014)
    # ルートは既に 1 回取得済み。再取得しない
    assert estimate["cost_estimate_usd"]["this_plan_usd"]["route_call"] == pytest.approx(0.005)
    assert any("除外" in warning for warning in estimate["warnings"])
    excluded_row = next(row for row in estimate["samples"] if row["seq"] == 1)
    assert excluded_row["status"] == "excluded"
    assert "UI で除外" in excluded_row["skip_reason"]


def test_estimate_only_excludes_ok_samples(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, _runner = client
    planned = test_client.post("/api/plan", json=_plan_body()).json()

    response = test_client.post(
        "/api/estimate",
        json={
            "plan": planned["plan"],
            "excluded_seqs": [2, 4],  # hole と duplicate は対象外
            "provider": "google_static",
        },
    )
    assert response.status_code == 200
    estimate = response.json()["estimate"]
    assert estimate["plan"]["estimated_images"] == 3
    assert "excluded" not in estimate["plan"]["counts_by_status"]
    assert "excluded" not in estimate["dropped"]


def test_estimate_without_server_key_works(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    test_client, _runner = client
    body = {"plan": {"broken": True}, "excluded_seqs": [], "provider": "google_static"}
    response = test_client.post("/api/estimate", json=body)
    # key ではなく plan の形式エラー（estimate は課金 API を呼ばない）
    assert response.status_code == 400
    assert "plan の形式が不正" in response.json()["detail"]


def test_estimate_rejects_unknown_provider(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, _runner = client
    planned = test_client.post("/api/plan", json=_plan_body()).json()
    response = test_client.post(
        "/api/estimate",
        json={
            "plan": planned["plan"],
            "excluded_seqs": [],
            "provider": "bogus",
        },
    )
    assert response.status_code == 422
    assert "値が不正" in response.json()["detail"]


def test_estimate_all_excluded_has_zero_warning(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, _runner = client
    planned = test_client.post("/api/plan", json=_plan_body()).json()
    response = test_client.post(
        "/api/estimate",
        json={
            "plan": planned["plan"],
            "excluded_seqs": [0, 1, 3],
            "provider": "google_static",
        },
    )
    assert response.status_code == 200
    estimate = response.json()["estimate"]
    assert estimate["plan"]["estimated_images"] == 0
    assert any("撮像対象 0" in warning for warning in estimate["warnings"])
    assert estimate["cost_estimate_usd"]["this_plan_usd"]["image"] == pytest.approx(0.0)


def test_plan_response_has_no_server_key(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-secret-999")
    test_client, _runner = client
    response = test_client.post("/api/plan", json=_plan_body())
    assert response.status_code == 200
    assert "server-secret-999" not in response.text
    json.dumps(response.json(), ensure_ascii=False)  # JSON として壊れていない


def test_plan_redacts_server_key_from_image_url(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    # google_static の image_url は key=<server key> を含む。UI は画像を取得しない
    # ので、応答前に落とす（ブラウザへ server key を出さない）。
    monkeypatch.setenv("SVR_SERVER_KEY", "server-secret-999")
    test_client, runner = client
    runner.result.samples[0].image_url = (
        "https://maps.googleapis.com/maps/api/streetview?pano=pano-0&key=server-secret-999"
    )

    response = test_client.post("/api/plan", json=_plan_body())

    assert response.status_code == 200
    assert "server-secret-999" not in response.text
    first = response.json()["plan"]["samples"][0]
    assert "key=" not in first["image_url"]
    assert first["image_url"].endswith("pano=pano-0")


# ---------------------------------------------------------------- viewer（M3）


def _write_run(root: Path, name: str = "run-1") -> Path:
    run = root / name
    (run / "images").mkdir(parents=True, exist_ok=True)
    (run / "images" / "0000.jpg").write_bytes(b"jpeg")
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "provider": "google_web",
                "license": "google-maps-tos",
                "attribution": "Google Maps",
                "route": {
                    "travel_mode": "WALK",
                    "total_distance_m": 100.0,
                    "legs": [{"distance_m": 100.0, "points": [[35.7, 139.7], [35.701, 139.701]]}],
                },
                "items": [
                    {
                        "seq": 0,
                        "status": "saved",
                        "bytes": 4,
                        "lat": 35.7,
                        "lng": 139.7,
                        "heading_deg": 90.0,
                        "captured_date": "2024-05",
                        "pano_id": "pano-0",
                        "file": "images/0000.jpg",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return run


def test_viewer_is_served(client) -> None:
    test_client, _runner = client
    response = test_client.get("/viewer/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "./app.js" in response.text
    assert "./style.css" in response.text

    js = test_client.get("/viewer/app.js")
    assert js.status_code == 200
    assert "submitPlan" in js.text

    css = test_client.get("/viewer/style.css")
    assert css.status_code == 200


def test_manifest_404_when_empty(client) -> None:
    test_client, _runner = client
    assert test_client.get("/api/manifest").status_code == 404


def test_manifest_and_image_local_run(client, tmp_path: Path) -> None:
    _write_run(tmp_path)
    test_client, _runner = client

    payload = test_client.get("/api/manifest").json()
    assert payload["run"] == "run-1"
    assert payload["manifest"]["provider"] == "google_web"
    assert payload["manifest"]["route"]["legs"][0]["points"][0] == [35.7, 139.7]

    image = test_client.get("/api/image", params={"run": payload["run"], "seq": 0})
    assert image.status_code == 200
    assert image.content == b"jpeg"
    assert test_client.get("/api/image", params={"run": payload["run"], "seq": 9}).status_code == 404


def test_manifest_and_image_reject_traversal(client, tmp_path: Path) -> None:
    _write_run(tmp_path)
    outside = tmp_path.parent / "outside"
    (outside / "images").mkdir(parents=True, exist_ok=True)
    (outside / "manifest.json").write_text("{}", encoding="utf-8")
    test_client, _runner = client

    assert test_client.get("/api/manifest", params={"run": "../outside"}).status_code == 400
    assert test_client.get("/api/manifest", params={"run": "/etc"}).status_code == 400
    assert (
        test_client.get("/api/image", params={"run": "../outside", "seq": 0}).status_code
        == 400
    )


def test_viewer_js_is_syntactically_valid() -> None:
    # ブロックコメント内の `*/` でコメントが早期終了した事故の再発防止。
    node = shutil.which("node")
    if node is None:
        pytest.skip("node が無い")
    result = subprocess.run(
        [node, "--check", str(REPO_ROOT / "viewer" / "app.js")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_pages_functions_are_syntactically_valid() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node が無い")
    for name in ("_middleware.js", "r2/[[path]].js", "api/plan.js", "api/acquire.js", "api/publish.js", "api/store.js", "api/run.js", "api/run-status.js"):
        path = REPO_ROOT / "viewer" / "functions" / name
        with path.open(encoding="utf-8") as handle:
            result = subprocess.run(
                [node, "--input-type=module", "--check"],
                stdin=handle,
                capture_output=True,
                text=True,
            )
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_api_token_middleware_guards_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_API_TOKEN", "secret-token")
    application = app_module.create_app(
        app_module.Settings(
            config_path=CONFIG_PATH,
            static_dir=STATIC_DIR,
            out_dir=tmp_path,
            runs_root=tmp_path,
        ),
        require_api_token=True,
    )
    test_client = TestClient(application)

    assert test_client.get("/api/map-config").status_code == 401
    ok = test_client.get("/api/map-config", headers={"x-api-token": "secret-token"})
    assert ok.status_code == 200


def test_plan_interval_mode_is_passed_to_runner(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    test_client, runner = client
    body = _plan_body()
    body["density_mode"] = "interval"
    body["target_images"] = 20
    body["interval_m"] = 100

    response = test_client.post("/api/plan", json=body)

    assert response.status_code == 200
    assert runner.calls[0][1]["density_mode"] == "interval"
