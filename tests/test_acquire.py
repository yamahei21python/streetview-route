"""M3: 画像取得（acquire）と Vercel Blob backend のテスト。

HTTP は `httpx.MockTransport` のみ。実ネットワーク・実 API は使わない。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import yaml

from streetview_route.planning.acquire import (
    ITEM_FAILED,
    ITEM_SAVED,
    ITEM_SKIPPED,
    PlanFileError,
    acquire,
    load_plan_json,
    plan_from_estimate,
)
from streetview_route.infra.budget import BudgetGuard
from streetview_route.domain.errors import BudgetExceeded, ConfigError, StorageError
from streetview_route.infra.store import (
    BLOB_API_VERSION,
    VercelBlobBackend,
    PlanStore,
    upload_blob,
)
from streetview_route.domain.types import DensityConfig, PlanResult, RouteGeometry, SamplePoint

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "config.yaml"
FETCH_PATH = REPO_ROOT / "streetview_route" / "apps" / "cli" / "fetch.py"

_spec = importlib.util.spec_from_file_location("fetch_cli", FETCH_PATH)
assert _spec is not None and _spec.loader is not None
fetch_cli = importlib.util.module_from_spec(_spec)
sys.modules["fetch_cli"] = fetch_cli
_spec.loader.exec_module(fetch_cli)

IMAGE_HOST = "https://images.test"


# ---------------------------------------------------------------- fixture


_DEFAULT_URL: object = object()


def _sample(
    index: int,
    *,
    status: str = "ok",
    url: object = _DEFAULT_URL,
    pano_id: str | None = None,
) -> SamplePoint:
    image_url = f"{IMAGE_HOST}/{index}.jpg" if url is _DEFAULT_URL else url
    return SamplePoint(
        index=index,
        distance_m=index * 100.0,
        lat=35.7 + index * 0.001,
        lng=139.7 + index * 0.001,
        heading_deg=45.0,
        kind="interval",
        pano_id=pano_id if pano_id is not None else f"pano-{index}",
        captured_date="2024-05",
        image_url=image_url,  # type: ignore[arg-type]
        status=status,
    )


def _plan(samples: list[SamplePoint]) -> PlanResult:
    ok = sum(1 for s in samples if s.status == "ok")
    return PlanResult(
        route=RouteGeometry(
            legs=(), travel_mode="WALK", total_distance_m=500.0, traffic_model=""
        ),
        samples=samples,
        density=DensityConfig(),
        rounds_used=0,
        estimated_images=ok,
        dropped=len(samples) - ok,
    )


class _Source:
    provider_id = "google_static"
    license_id = "Google-Maps-Platform-Terms"

    def attribution_for(self, hit: object | None) -> str:
        return "Google Maps"


class _Images:
    """画像 URL ごとの応答を返し、呼ばれた request を残す。"""

    def __init__(self, responses: dict[str, httpx.Response | Exception]) -> None:
        self.responses = responses
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = str(request.url)
        response = self.responses.get(key)
        if response is None:
            return httpx.Response(404)
        if isinstance(response, Exception):
            raise response
        return response

    def count(self) -> int:
        return len(self.requests)


def _guard(tmp_path: Path, *, daily: int = 100, monthly: int = 100) -> BudgetGuard:
    return BudgetGuard(
        tmp_path / "budget_state.json", daily_limit=daily, monthly_limit=monthly
    )


def _manifest(dest: Path) -> dict:
    return json.loads((dest / "manifest.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 成功


def test_acquire_signs_google_url_at_fetch_time(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "server-key")
    url = "https://maps.googleapis.com/maps/api/streetview?pano=p&size=640x640&heading=10"
    plan = _plan([_sample(0, url=url)])
    images = _Images(
        {
            # key は付いた状態で飛ぶ（plan.json 側は keyless）
            url + "&key=server-key": httpx.Response(200, content=b"one"),
        }
    )

    acquire(
        plan,
        _Source(),
        httpx.Client(transport=images.transport()),
        tmp_path / "run",
        _guard(tmp_path),
    )

    assert len(images.requests) == 1
    assert images.requests[0].url.params["key"] == "server-key"


def test_acquire_saves_images_and_manifest(tmp_path: Path) -> None:
    plan = _plan([_sample(0), _sample(1)])
    images = _Images(
        {
            f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"one"),
            f"{IMAGE_HOST}/1.jpg": httpx.Response(200, content=b"two"),
        }
    )
    guard = _guard(tmp_path)
    dest = tmp_path / "run"

    result = acquire(
        plan,
        _Source(),
        httpx.Client(transport=images.transport()),
        dest,
        guard,
    )

    assert (result.saved, result.skipped, result.failed) == (2, 0, 0)
    assert result.budget_exceeded is False
    assert (dest / "images" / "0000.jpg").read_bytes() == b"one"
    assert (dest / "images" / "0001.jpg").read_bytes() == b"two"
    assert guard.used("image") == (2, 2)

    manifest = _manifest(dest)
    assert manifest["version"] == 1
    assert manifest["provider"] == "google_static"
    assert manifest["license"] == "Google-Maps-Platform-Terms"
    assert manifest["attribution"] == "Google Maps"
    parsed = datetime.fromisoformat(manifest["generated_at"])
    assert parsed.tzinfo is not None
    assert [item["status"] for item in manifest["items"]] == [ITEM_SAVED, ITEM_SAVED]
    first = manifest["items"][0]
    assert first["seq"] == 0
    assert first["pano_id"] == "pano-0"
    assert first["captured_date"] == "2024-05"
    assert first["file"] == "images/0000.jpg"
    assert first["bytes"] == 3
    assert first["error"] is None

    # UA は google_web と同じ通常 Chrome
    assert all(
        "Mozilla/5.0" in request.headers.get("user-agent", "")
        for request in images.requests
    )


def test_acquire_skips_non_ok_samples(tmp_path: Path) -> None:
    plan = _plan(
        [
            _sample(0),
            _sample(1, status="hole", url=None),
            _sample(2, status="duplicate"),
        ]
    )
    images = _Images({f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"x")})
    dest = tmp_path / "run"
    result = acquire(
        plan, _Source(), httpx.Client(transport=images.transport()), dest, _guard(tmp_path)
    )

    assert result.saved == 1
    assert images.count() == 1
    assert len(_manifest(dest)["items"]) == 1
    assert not (dest / "images" / "0001.jpg").exists()


# ---------------------------------------------------------------- 失敗


def test_acquire_records_http_failures_without_stopping(tmp_path: Path) -> None:
    plan = _plan([_sample(0), _sample(1), _sample(2), _sample(3)])
    images = _Images(
        {
            f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"ok"),
            f"{IMAGE_HOST}/1.jpg": httpx.Response(404),
            f"{IMAGE_HOST}/2.jpg": httpx.Response(500),
            f"{IMAGE_HOST}/3.jpg": httpx.Response(200, content=b""),
        }
    )
    dest = tmp_path / "run"
    guard = _guard(tmp_path)
    result = acquire(
        plan, _Source(), httpx.Client(transport=images.transport()), dest, guard
    )

    assert (result.saved, result.failed) == (1, 3)
    assert guard.used("image") == (1, 1)  # 保存できた 1 枚だけ課金記録
    items = _manifest(dest)["items"]
    assert [item["status"] for item in items] == [
        ITEM_SAVED,
        ITEM_FAILED,
        ITEM_FAILED,
        ITEM_FAILED,
    ]
    assert items[1]["error"] == "HTTP 404"
    assert items[2]["error"] == "HTTP 500"
    assert items[3]["error"] == "空 body"
    assert not (dest / "images" / "0001.jpg").exists()


def test_acquire_records_transport_error(tmp_path: Path) -> None:
    plan = _plan([_sample(0)])
    images = _Images(
        {f"{IMAGE_HOST}/0.jpg": httpx.ConnectError("boom")}
    )
    dest = tmp_path / "run"
    result = acquire(
        plan, _Source(), httpx.Client(transport=images.transport()), dest, _guard(tmp_path)
    )
    assert result.saved == 0
    assert result.failed == 1
    assert "ConnectError" in (_manifest(dest)["items"][0]["error"] or "")


def test_acquire_missing_image_url_fails_without_fetch(tmp_path: Path) -> None:
    plan = _plan([_sample(0, url=None), _sample(1)])
    images = _Images({f"{IMAGE_HOST}/1.jpg": httpx.Response(200, content=b"x")})
    dest = tmp_path / "run"
    result = acquire(
        plan, _Source(), httpx.Client(transport=images.transport()), dest, _guard(tmp_path)
    )
    assert result.failed == 1
    assert result.saved == 1
    assert images.count() == 1
    assert "image_url が無い" in (_manifest(dest)["items"][0]["error"] or "")


# ---------------------------------------------------------------- resume


def test_acquire_resume_skips_existing_and_does_not_bill(tmp_path: Path) -> None:
    plan = _plan([_sample(0), _sample(1)])
    responses = {
        f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"one"),
        f"{IMAGE_HOST}/1.jpg": httpx.Response(200, content=b"two"),
    }
    dest = tmp_path / "run"
    guard = _guard(tmp_path)

    first_images = _Images(responses)
    first = acquire(
        plan,
        _Source(),
        httpx.Client(transport=first_images.transport()),
        dest,
        guard,
    )
    assert first.saved == 2
    assert guard.used("image") == (2, 2)

    second_images = _Images({})
    second = acquire(
        plan,
        _Source(),
        httpx.Client(transport=second_images.transport()),
        dest,
        guard,
    )
    assert (second.saved, second.skipped, second.failed) == (0, 2, 0)
    assert second_images.count() == 0
    assert guard.used("image") == (2, 2)  # skip は課金しない
    assert [i["status"] for i in _manifest(dest)["items"]] == [
        ITEM_SKIPPED,
        ITEM_SKIPPED,
    ]
    assert _manifest(dest)["items"][0]["bytes"] == 3


def test_acquire_no_resume_refetches_even_if_file_exists(tmp_path: Path) -> None:
    plan = _plan([_sample(0)])
    dest = tmp_path / "run"
    (dest / "images").mkdir(parents=True)
    (dest / "images" / "0000.jpg").write_bytes(b"old")
    images = _Images({f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"new")})
    result = acquire(
        plan,
        _Source(),
        httpx.Client(transport=images.transport()),
        dest,
        _guard(tmp_path),
        resume=False,
    )
    assert result.saved == 1
    assert (dest / "images" / "0000.jpg").read_bytes() == b"new"


def test_acquire_zero_byte_file_is_refetched(tmp_path: Path) -> None:
    plan = _plan([_sample(0)])
    dest = tmp_path / "run"
    (dest / "images").mkdir(parents=True)
    (dest / "images" / "0000.jpg").write_bytes(b"")
    images = _Images({f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"new")})
    result = acquire(
        plan, _Source(), httpx.Client(transport=images.transport()), dest, _guard(tmp_path)
    )
    assert result.saved == 1
    assert images.count() == 1


# ---------------------------------------------------------------- 予算


def test_acquire_stops_on_budget_and_records_remaining(tmp_path: Path) -> None:
    plan = _plan([_sample(0), _sample(1), _sample(2)])
    images = _Images(
        {
            f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"a"),
            f"{IMAGE_HOST}/1.jpg": httpx.Response(200, content=b"b"),
        }
    )
    dest = tmp_path / "run"
    guard = _guard(tmp_path, daily=1)
    result = acquire(
        plan, _Source(), httpx.Client(transport=images.transport()), dest, guard
    )

    assert result.budget_exceeded is True
    assert (result.saved, result.failed) == (1, 2)
    assert images.count() == 1  # 上限に達したら fetch しない
    items = _manifest(dest)["items"]
    assert items[0]["status"] == ITEM_SAVED
    assert all("予算超過" in (item["error"] or "") for item in items[1:])
    assert len(items) == 3


# ---------------------------------------------------------------- plan.json


def test_plan_from_estimate_restores_image_urls() -> None:
    payload = {
        "plan": {"interval_m_used": 100.0, "rounds_used": 1},
        "route": {"travel_mode": "WALK", "total_distance_m": 900.0},
        "samples": [
            {
                "seq": 3,
                "distance_m": 300.0,
                "lat": 35.7,
                "lng": 139.7,
                "heading_deg": 10.0,
                "kind": "interval",
                "status": "ok",
                "pano_id": "p",
                "captured_date": "2023-01",
                "offset_m": 1.5,
                "skip_reason": None,
                "image_url": f"{IMAGE_HOST}/3.jpg",
            },
            {
                "seq": 4,
                "distance_m": 400.0,
                "lat": 35.701,
                "lng": 139.701,
                "heading_deg": 20.0,
                "kind": "interval",
                "status": "hole",
                "pano_id": None,
                "captured_date": None,
                "offset_m": None,
                "skip_reason": "無い",
                "image_url": None,
            },
        ],
        "warnings": ["w"],
    }
    plan = plan_from_estimate(payload)
    assert plan.estimated_images == 1
    assert plan.samples[0].image_url == f"{IMAGE_HOST}/3.jpg"
    assert plan.samples[0].index == 3
    assert plan.route.total_distance_m == 900.0


def test_plan_from_estimate_rejects_ok_without_url() -> None:
    payload = {
        "samples": [
            {
                "seq": 0,
                "distance_m": 0.0,
                "lat": 35.7,
                "lng": 139.7,
                "heading_deg": 0.0,
                "status": "ok",
                "image_url": None,
            }
        ]
    }
    with pytest.raises(PlanFileError):
        plan_from_estimate(payload)


def test_load_plan_json_missing_file(tmp_path: Path) -> None:
    with pytest.raises(PlanFileError):
        load_plan_json(tmp_path / "nope.json")


# ---------------------------------------------------------------- Blob backend


class _BlobServer:
    def __init__(self) -> None:
        self.puts: list[httpx.Request] = []
        self.lists: list[httpx.Request] = []
        self.gets: list[httpx.Request] = []
        self.data: dict[str, tuple[bytes, str]] = {}

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def cdn_url(self, path: str) -> str:
        return f"https://store.public.blob.vercel-storage.com/{path}"

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            self.puts.append(request)
            path = request.url.path.lstrip("/")
            url = self.cdn_url(path)
            self.data[path] = (request.content, url)
            return httpx.Response(200, json={"url": url})
        if request.url.host == "blob.vercel-storage.com":
            self.lists.append(request)
            prefix = request.url.params.get("prefix")
            blobs = [
                {"pathname": path, "url": url}
                for path, (_body, url) in self.data.items()
                if prefix is not None and path == prefix
            ]
            return httpx.Response(200, json={"blobs": blobs})
        self.gets.append(request)
        path = request.url.path.lstrip("/")
        item = self.data.get(path)
        if item is None:
            return httpx.Response(404)
        return httpx.Response(200, content=item[0])


def test_blob_write_headers_path_and_url() -> None:
    server = _BlobServer()
    client = httpx.Client(transport=server.transport())
    backend = VercelBlobBackend("secret", client=client)
    key = "a" * 64

    url = backend.write(key, "plan", b'{"x":1}')

    assert url == server.cdn_url(f"svr/plans/{key}.json")
    assert len(server.puts) == 1
    request = server.puts[0]
    assert request.url.path == f"/svr/plans/{key}.json"
    assert request.headers["authorization"] == "Bearer secret"
    assert request.headers["x-api-version"] == BLOB_API_VERSION
    assert request.headers["x-content-type"] == "application/json"
    assert request.headers["x-add-random-suffix"] == "0"
    assert request.headers["x-allow-overwrite"] == "1"
    assert request.content == b'{"x":1}'


def test_blob_read_uses_memory_url_then_list() -> None:
    server = _BlobServer()
    client = httpx.Client(transport=server.transport())
    key = "b" * 64
    backend = VercelBlobBackend("secret", client=client)
    backend.write(key, "probe", b"payload")

    assert backend.read(key, "probe") == b"payload"
    assert len(server.lists) == 0  # 同一 instance は memory の url を使う

    fresh = VercelBlobBackend("secret", client=client)
    assert fresh.read(key, "probe") == b"payload"
    assert len(server.lists) == 1
    assert server.lists[0].url.params.get("prefix") == f"svr/probes/{key}.json"
    assert server.lists[0].headers["authorization"] == "Bearer secret"


def test_blob_read_miss_returns_none() -> None:
    server = _BlobServer()
    client = httpx.Client(transport=server.transport())
    backend = VercelBlobBackend("secret", client=client)
    assert backend.read("c" * 64, "plan") is None


def test_blob_read_404_is_miss_and_other_status_raises() -> None:
    key = "d" * 64
    path = f"svr/plans/{key}.json"

    def not_found(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blob.vercel-storage.com":
            return httpx.Response(
                200,
                json={"blobs": [{"pathname": path, "url": server.cdn_url(path)}]},
            )
        return httpx.Response(404)

    server = _BlobServer()
    client = httpx.Client(transport=httpx.MockTransport(not_found))
    backend = VercelBlobBackend("secret", client=client)
    assert backend.read(key, "plan") is None

    def broken(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blob.vercel-storage.com":
            return httpx.Response(
                200,
                json={"blobs": [{"pathname": path, "url": server.cdn_url(path)}]},
            )
        return httpx.Response(500)

    backend = VercelBlobBackend(
        "secret", client=httpx.Client(transport=httpx.MockTransport(broken))
    )
    with pytest.raises(StorageError):
        backend.read(key, "plan")


def test_blob_write_failure_raises_storage_error() -> None:
    key = "e" * 64
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    )
    backend = VercelBlobBackend("secret", client=client)
    with pytest.raises(StorageError):
        backend.write(key, "plan", b"x")


def test_blob_write_without_url_in_response_raises() -> None:
    key = "f" * 64
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": True})
        )
    )
    backend = VercelBlobBackend("secret", client=client)
    with pytest.raises(StorageError):
        backend.write(key, "plan", b"x")


def test_blob_token_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLOB_READ_WRITE_TOKEN", "env-token")
    backend = VercelBlobBackend()
    assert backend._token == "env-token"

    monkeypatch.delenv("BLOB_READ_WRITE_TOKEN", raising=False)
    with pytest.raises(ConfigError):
        VercelBlobBackend()


def test_blob_backend_path_rules_and_validation() -> None:
    backend = VercelBlobBackend("secret")
    key = "a" * 64
    assert backend.blob_path(key, "plan") == f"svr/plans/{key}.json"
    assert backend.blob_path(key, "probe") == f"svr/probes/{key}.json"
    with pytest.raises(ValueError):
        backend.blob_path("../../etc/passwd", "plan")
    with pytest.raises(ValueError):
        backend.blob_path(key, "other")


def test_plan_store_roundtrip_over_blob_backend() -> None:
    server = _BlobServer()
    client = httpx.Client(transport=server.transport())
    store = PlanStore(backend="vercel_blob", blob_token="secret", blob_client=client)
    key = "a1" * 32
    plan = _plan([_sample(0), _sample(1, status="hole", url=None)])

    store.save_plan(key, plan)
    loaded = store.load_plan(key)

    assert loaded is not None
    assert loaded.estimated_images == plan.estimated_images
    assert loaded.samples[0].image_url == plan.samples[0].image_url
    assert len(server.puts) == 1


def test_upload_blob_requires_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BLOB_READ_WRITE_TOKEN", raising=False)
    with pytest.raises(ConfigError):
        upload_blob(
            httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
            "x/y.jpg",
            b"x",
            content_type="image/jpeg",
        )


# ---------------------------------------------------------------- fetch CLI


def _estimate_payload(urls: list[str | None], statuses: list[str] | None = None) -> dict:
    statuses = statuses or ["ok"] * len(urls)
    rows = []
    for index, (url, status) in enumerate(zip(urls, statuses)):
        rows.append(
            {
                "seq": index,
                "distance_m": index * 100.0,
                "lat": 35.7 + index * 0.001,
                "lng": 139.7 + index * 0.001,
                "heading_deg": 0.0,
                "kind": "interval",
                "status": status,
                "pano_id": f"pano-{index}",
                "captured_date": "2024-05",
                "offset_m": 1.0,
                "skip_reason": None,
                "image_url": url,
            }
        )
    return {
        "plan": {"estimated_images": sum(1 for s in statuses if s == "ok"), "rounds_used": 0},
        "route": {"travel_mode": "WALK", "total_distance_m": 500.0},
        "samples": rows,
        "warnings": [],
    }


def _write_plan(directory: Path, payload: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "plan.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _cli_images() -> _Images:
    return _Images(
        {
            f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"a"),
            f"{IMAGE_HOST}/1.jpg": httpx.Response(200, content=b"b"),
        }
    )


def test_fetch_cli_saves_and_writes_manifest(tmp_path: Path) -> None:
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg", f"{IMAGE_HOST}/1.jpg"])
    )
    images = _cli_images()
    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(CONFIG_PATH)],
        transport=images.transport(),
        budget_state=tmp_path / "budget_state.json",
    )
    assert code == 0
    assert (plan_path.parent / "images" / "0000.jpg").read_bytes() == b"a"
    manifest = _manifest(plan_path.parent)
    assert [item["status"] for item in manifest["items"]] == [
        ITEM_SAVED,
        ITEM_SAVED,
    ]
    assert manifest["provider"] == "google_static"


def test_fetch_cli_provider_google_web_manifest(tmp_path: Path) -> None:
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg"])
    )
    code = fetch_cli.main(
        [
            "--plan",
            str(plan_path),
            "--config",
            str(CONFIG_PATH),
            "--provider",
            "google_web",
        ],
        transport=_cli_images().transport(),
        budget_state=tmp_path / "budget_state.json",
    )
    assert code == 0
    manifest = _manifest(plan_path.parent)
    assert manifest["provider"] == "google_web"
    assert manifest["license"] == "google-maps-tos"


def test_fetch_cli_partial_failure_exits_0(tmp_path: Path) -> None:
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg", f"{IMAGE_HOST}/1.jpg"])
    )
    images = _Images(
        {
            f"{IMAGE_HOST}/0.jpg": httpx.Response(404),
            f"{IMAGE_HOST}/1.jpg": httpx.Response(200, content=b"b"),
        }
    )
    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(CONFIG_PATH)],
        transport=images.transport(),
        budget_state=tmp_path / "budget_state.json",
    )
    assert code == 0
    statuses = [item["status"] for item in _manifest(plan_path.parent)["items"]]
    assert statuses == [ITEM_FAILED, ITEM_SAVED]


def test_fetch_cli_missing_image_url_exits_2(tmp_path: Path) -> None:
    plan_path = _write_plan(tmp_path / "run", _estimate_payload([None]))
    images = _cli_images()
    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(CONFIG_PATH)],
        transport=images.transport(),
        budget_state=tmp_path / "budget_state.json",
    )
    assert code == 2
    assert images.count() == 0
    assert not (plan_path.parent / "manifest.json").exists()


def test_fetch_cli_budget_exceeded_exits_2(tmp_path: Path) -> None:
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg["budget"]["images_per_day"] = 1
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg", f"{IMAGE_HOST}/1.jpg"])
    )
    images = _cli_images()
    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(config_path)],
        transport=images.transport(),
        budget_state=tmp_path / "budget_state.json",
    )
    assert code == 2
    statuses = [item["status"] for item in _manifest(plan_path.parent)["items"]]
    assert statuses == [ITEM_SAVED, ITEM_FAILED]
    assert images.count() == 1


def test_fetch_cli_resume_skips_existing(tmp_path: Path) -> None:
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg", f"{IMAGE_HOST}/1.jpg"])
    )
    first = _cli_images()
    assert (
        fetch_cli.main(
            ["--plan", str(plan_path), "--config", str(CONFIG_PATH)],
            transport=first.transport(),
            budget_state=tmp_path / "budget_state.json",
        )
        == 0
    )

    second = _Images({})
    assert (
        fetch_cli.main(
            ["--plan", str(plan_path), "--config", str(CONFIG_PATH)],
            transport=second.transport(),
            budget_state=tmp_path / "budget_state.json",
        )
        == 0
    )
    assert second.count() == 0
    assert [item["status"] for item in _manifest(plan_path.parent)["items"]] == [
        ITEM_SKIPPED,
        ITEM_SKIPPED,
    ]


def test_non_image_content_type_is_failed(tmp_path: Path) -> None:
    # 200 でも HTML（同意画面など）は画像として保存しない。
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg"])
    )
    images = _Images(
        {
            f"{IMAGE_HOST}/0.jpg": httpx.Response(
                200, content=b"<html>consent</html>", headers={"content-type": "text/html"}
            )
        }
    )

    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(CONFIG_PATH)],
        transport=images.transport(),
        budget_state=tmp_path / "budget_state.json",
    )

    assert code == 0
    manifest = _manifest(plan_path.parent)
    assert manifest["items"][0]["status"] == ITEM_FAILED
    assert "content-type" in manifest["items"][0]["error"]
    assert not (plan_path.parent / "images" / "0000.jpg").exists()
    # 課金記録なし（state は init で作られるが、image の used は 0 のまま）
    from streetview_route.infra.budget import BudgetGuard

    guard = BudgetGuard(
        tmp_path / "budget_state.json", daily_limit=100, monthly_limit=1000
    )
    assert guard.used("image") == (0, 0)


def test_budget_state_is_repo_root_by_default() -> None:
    # run ディレクトリ基準にすると timestamp ごとに台帳が増える。repo 固定。
    assert fetch_cli._state_path("budget_state.json") == fetch_cli.REPO_ROOT / "budget_state.json"


def test_fetch_cli_uses_provider_recorded_in_plan(tmp_path: Path) -> None:
    # plan.json の provider を優先する（config 既定は google_static でも、
    # google_web で作った計画なら manifest も google_web）。
    payload = _estimate_payload([f"{IMAGE_HOST}/0.jpg"])
    payload["provider"] = "google_web"
    plan_path = _write_plan(tmp_path / "run", payload)

    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(CONFIG_PATH)],
        transport=_cli_images().transport(),
        budget_state=tmp_path / "budget_state.json",
    )

    assert code == 0
    assert _manifest(plan_path.parent)["provider"] == "google_web"


def test_acquire_resume_refetches_when_manifest_pano_differs(tmp_path: Path) -> None:
    # 非ゼロサイズだけを「取得済み」と信じると、別 pano の画像を再利用してしまう。
    dest = tmp_path / "run"
    (dest / "images").mkdir(parents=True)
    (dest / "images" / "0000.jpg").write_bytes(b"old")
    (dest / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "items": [
                    {"seq": 0, "pano_id": "pano-OLD", "bytes": 3, "status": "saved"}
                ],
            }
        ),
        encoding="utf-8",
    )
    plan = _plan([_sample(0, pano_id="pano-0")])
    images = _Images({f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"new")})

    result = acquire(
        plan, _Source(), httpx.Client(transport=images.transport()), dest, _guard(tmp_path)
    )

    assert result.saved == 1
    assert images.count() == 1
    assert (dest / "images" / "0000.jpg").read_bytes() == b"new"


def test_acquire_resume_refetches_when_manifest_bytes_differ(tmp_path: Path) -> None:
    dest = tmp_path / "run"
    (dest / "images").mkdir(parents=True)
    (dest / "images" / "0000.jpg").write_bytes(b"trunc")
    (dest / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "items": [
                    {"seq": 0, "pano_id": "pano-0", "bytes": 100, "status": "saved"}
                ],
            }
        ),
        encoding="utf-8",
    )
    plan = _plan([_sample(0)])
    images = _Images({f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"new")})

    result = acquire(
        plan, _Source(), httpx.Client(transport=images.transport()), dest, _guard(tmp_path)
    )

    assert result.saved == 1
    assert images.count() == 1


def test_acquire_record_storage_failure_stops_and_keeps_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 台帳に書けないとき、画像を消すと実費も成果物も消える。画像は残し、
    # manifest に failed を書いて止める（exit 5）。
    plan = _plan([_sample(0)])
    dest = tmp_path / "run"
    guard = _guard(tmp_path)

    def boom(kind: str = "image", n: int = 1) -> None:
        raise StorageError("disk full")

    monkeypatch.setattr(guard, "record_with_limit", boom)
    images = _Images({f"{IMAGE_HOST}/0.jpg": httpx.Response(200, content=b"new")})

    with pytest.raises(StorageError):
        acquire(
            plan, _Source(), httpx.Client(transport=images.transport()), dest, guard
        )

    assert (dest / "images" / "0000.jpg").read_bytes() == b"new"
    manifest = _manifest(dest)
    assert manifest["items"][0]["status"] == ITEM_FAILED
    assert "課金記録" in manifest["items"][0]["error"]


def test_upload_raises_when_saved_file_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # manifest は saved なのに実体が無い。黙って飛ばすと欠損が見えない。
    from streetview_route.planning.acquire import AcquisitionItem, AcquisitionResult

    monkeypatch.setenv("BLOB_READ_WRITE_TOKEN", "token")
    dest = tmp_path / "run"
    dest.mkdir()
    (dest / "manifest.json").write_text(
        json.dumps({"version": 1, "items": []}), encoding="utf-8"
    )
    item = AcquisitionItem(
        seq=0,
        pano_id="pano-0",
        captured_date=None,
        lat=0.0,
        lng=0.0,
        heading_deg=0.0,
        file="images/0000.jpg",
        bytes=10,
        status=ITEM_SAVED,
        error=None,
    )
    result = AcquisitionResult(
        saved=1,
        skipped=0,
        failed=0,
        items=[item],
        manifest_path=dest / "manifest.json",
    )
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))

    with pytest.raises(StorageError):
        fetch_cli._upload(client, dest, result, timeout=1.0)


def test_budget_second_guard_sees_first_guard_record(tmp_path: Path) -> None:
    # 別インスタンス（別プロセス相当）の加算を、古いメモリ状態で見落とさない。
    state = tmp_path / "budget_state.json"
    first = BudgetGuard(state, daily_limit=1, monthly_limit=10)
    second = BudgetGuard(state, daily_limit=1, monthly_limit=10)

    first.record_with_limit("image", 1)

    with pytest.raises(BudgetExceeded):
        second.record_with_limit("image", 1)
    with pytest.raises(BudgetExceeded):
        second.check_and_raise("image", 1)
    assert second.used("image") == (1, 1)


def test_fetch_cli_upload_blob_paths_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLOB_READ_WRITE_TOKEN", "token")
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg"])
    )
    server = _BlobServer()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blob.vercel-storage.com":
            return server._handle(request)
        return httpx.Response(200, content=b"img", headers={"content-type": "image/jpeg"})

    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(CONFIG_PATH), "--upload-blob"],
        transport=httpx.MockTransport(handler),
        budget_state=tmp_path / "budget_state.json",
    )

    assert code == 0
    prefixes = {request.url.path.split("/")[1] for request in server.puts}
    assert len(prefixes) == 1
    prefix = prefixes.pop()
    assert prefix.startswith("run-") and len(prefix) == len("run-") + 8

    manifest_puts = [
        r for r in server.puts if r.url.path.endswith("/manifest.json")
    ]
    # 自分自身の URL を入れるため manifest は 2 回 PUT する。
    assert len(manifest_puts) == 2
    body = json.loads(manifest_puts[-1].content)
    assert body["blob_manifest_url"].endswith("/manifest.json")
    assert body["items"][0]["blob_url"].endswith("/images/0000.jpg")


def test_fetch_reads_route_geojson_into_manifest(tmp_path: Path) -> None:
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg"])
    )
    plan_path.with_suffix(".geojson").write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"travel_mode": "WALK", "total_distance_m": 120.0},
                        "geometry": {
                            "type": "MultiLineString",
                            "coordinates": [
                                [[139.7, 35.7], [139.701, 35.701]],
                                [[139.701, 35.701], [139.702, 35.702]],
                            ],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(CONFIG_PATH)],
        transport=_cli_images().transport(),
        budget_state=tmp_path / "budget_state.json",
    )

    assert code == 0
    route = _manifest(plan_path.parent)["route"]
    assert route["travel_mode"] == "WALK"
    assert route["total_distance_m"] == 120.0
    assert len(route["legs"]) == 2
    assert route["legs"][0]["points"] == [[35.7, 139.7], [35.701, 139.701]]


def test_fetch_cli_upload_r2_writes_urls_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg", f"{IMAGE_HOST}/1.jpg"])
    )
    images = _Images(
        {
            f"{IMAGE_HOST}/0.jpg": httpx.Response(
                200, content=b"a", headers={"content-type": "image/jpeg"}
            ),
            f"{IMAGE_HOST}/1.jpg": httpx.Response(500),
        }
    )
    puts: list[tuple[str, str]] = []

    class FakeUploader:
        def __init__(self, settings) -> None:
            self.settings = settings

        def key(self, run: str, relative: str) -> str:
            return f"runs/{run}/{relative}"

        def url(self, key: str) -> str:
            return f"https://cdn.example/{key}"

        def put(self, key: str, path: Path, content_type: str) -> str:
            puts.append((key, content_type))
            return self.url(key)

    monkeypatch.setattr(fetch_cli, "R2Uploader", FakeUploader)

    code = fetch_cli.main(
        ["--plan", str(plan_path), "--config", str(CONFIG_PATH), "--upload-r2"],
        transport=images.transport(),
        budget_state=tmp_path / "budget_state.json",
    )

    assert code == 0
    manifest = _manifest(plan_path.parent)
    assert manifest["storage"]["backend"] == "r2"
    assert manifest["manifest_url"].endswith("/manifest.json")
    assert manifest["items"][0]["r2_url"].endswith("/images/0000.jpg")
    assert manifest["items"][0]["r2_key"].endswith("/images/0000.jpg")
    assert "r2_url" not in manifest["items"][1]
    assert [name for name, _ctype in puts] == [
        "runs/run/images/0000.jpg",
        "runs/run/manifest.json",
        "latest/manifest.json",
    ]


def test_fetch_cli_rejects_both_upload_flags(tmp_path: Path) -> None:
    plan_path = _write_plan(
        tmp_path / "run", _estimate_payload([f"{IMAGE_HOST}/0.jpg"])
    )
    code = fetch_cli.main(
        [
            "--plan",
            str(plan_path),
            "--config",
            str(CONFIG_PATH),
            "--upload-blob",
            "--upload-r2",
        ],
        transport=_cli_images().transport(),
        budget_state=tmp_path / "budget_state.json",
    )
    assert code == 2
