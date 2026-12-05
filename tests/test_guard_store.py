"""U-guard のテスト。ネットワークなし・一時ディレクトリのみ。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from streetview_route.infra.budget import BudgetGuard
from streetview_route.domain.errors import BudgetExceeded, ConfigError, StorageError
from streetview_route.infra.store import PlanStore
from streetview_route.domain.types import (
    DensityConfig,
    ImageParams,
    LegGeometry,
    Place,
    PlanResult,
    ProbeResult,
    RouteGeometry,
    SamplePoint,
)


# ---------------------------------------------------------------- helpers


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _guard(tmp_path: Path, *, clock=None, daily: int = 10, monthly: int = 100) -> BudgetGuard:
    return BudgetGuard(
        tmp_path / "budget_state.json",
        daily_limit=daily,
        monthly_limit=monthly,
        clock=clock,
    )


def _route() -> RouteGeometry:
    return RouteGeometry(
        legs=(
            LegGeometry(
                points=((35.0, 139.0), (35.001, 139.001)),
                distance_m=150.0,
                maneuver_points=((35.001, 139.001),),
            ),
        ),
        travel_mode="WALK",
        total_distance_m=150.0,
        traffic_model="TRAFFIC_FREE",
    )


def _plan(pano_id: str = "pano-A") -> PlanResult:
    return PlanResult(
        route=_route(),
        samples=[
            SamplePoint(
                index=0,
                distance_m=0.0,
                lat=35.0,
                lng=139.0,
                heading_deg=45.0,
                kind="maneuver",
                pano_id=pano_id,
                pano_lat=35.0,
                pano_lng=139.0,
                offset_m=1.5,
                captured_date="2024-05",
                image_url=None,
                status="ok",
                skip_reason=None,
            )
        ],
        density=DensityConfig(),
        rounds_used=0,
        estimated_images=1,
        dropped=0,
        warnings=["穴が 1 箇所"],
    )


# ---------------------------------------------------------------- budget guard


def test_daily_limit_raises(tmp_path: Path) -> None:
    guard = _guard(tmp_path, daily=2, monthly=100)
    guard.check_and_raise()
    guard.record()
    guard.check_and_raise()
    guard.record()

    with pytest.raises(BudgetExceeded) as excinfo:
        guard.check_and_raise()
    err = excinfo.value
    assert err.kind == "image"
    assert err.window == "day"
    assert err.used == 2
    assert err.limit == 2


def test_monthly_limit_raises(tmp_path: Path) -> None:
    guard = _guard(tmp_path, daily=10, monthly=2)
    guard.record()
    guard.record()

    with pytest.raises(BudgetExceeded) as excinfo:
        guard.check_and_raise()
    err = excinfo.value
    assert err.window == "month"
    assert err.used == 2
    assert err.limit == 2


def test_state_persists_across_instances(tmp_path: Path) -> None:
    first = _guard(tmp_path)
    first.record()
    first.record()
    assert first.used() == (2, 2)

    second = _guard(tmp_path)
    assert second.used() == (2, 2)
    assert second.remaining() == (98, 8)


def test_unknown_kind_rejected(tmp_path: Path) -> None:
    guard = _guard(tmp_path)
    with pytest.raises(ValueError):
        guard.check_and_raise("probe")


def test_day_rollover_resets_daily_only(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc))
    guard = _guard(tmp_path, clock=clock)
    guard.record()
    guard.record()
    assert guard.used() == (2, 2)

    clock.now = clock.now + timedelta(days=1)
    assert guard.used() == (2, 0)
    guard.record()
    assert guard.used() == (3, 1)


def test_month_rollover_resets_both(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 31, 10, 0, tzinfo=timezone.utc))
    guard = _guard(tmp_path, clock=clock)
    for _ in range(3):
        guard.record()
    assert guard.used() == (3, 3)

    clock.now = datetime(2026, 2, 1, 0, 5, tzinfo=timezone.utc)
    assert guard.used() == (0, 0)


def test_guard_state_file_is_json(tmp_path: Path) -> None:
    guard = _guard(tmp_path)
    guard.record()
    text = (tmp_path / "budget_state.json").read_text(encoding="utf-8")
    assert '"day_used": 1' in text
    assert '"month_used": 1' in text


# ---------------------------------------------------------------- plan store


def _store(tmp_path: Path) -> PlanStore:
    return PlanStore(tmp_path / ".cache")


def _places() -> tuple[Place, Place, list[Place]]:
    origin = Place(label="A", lat=35.0, lng=139.0)
    destination = Place(label="B", lat=35.01, lng=139.01)
    intermediates = [Place(label="M", lat=35.005, lng=139.005)]
    return origin, destination, intermediates


def _key(
    store: PlanStore,
    *,
    density: DensityConfig | None = None,
    params: ImageParams | None = None,
) -> str:
    origin, destination, intermediates = _places()
    return store.plan_cache_key(
        origin,
        destination,
        intermediates,
        "WALK",
        "TRAFFIC_FREE",
        density or DensityConfig(),
        params or ImageParams(),
    )


def test_plan_roundtrip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    key = _key(store)
    assert store.load_plan(key) is None

    plan = _plan()
    store.save_plan(key, plan)
    loaded = store.load_plan(key)
    assert loaded == plan


def test_plan_cache_drops_api_key_from_image_url(tmp_path: Path) -> None:
    store = _store(tmp_path)
    key = _key(store)
    plan = _plan()
    plan.samples[0].image_url = (
        "https://maps.googleapis.com/maps/api/streetview?pano=p&key=SECRET&heading=10"
    )

    store.save_plan(key, plan)
    loaded = store.load_plan(key)

    assert loaded is not None
    url = loaded.samples[0].image_url or ""
    assert "SECRET" not in url
    assert "key=" not in url
    assert "pano=p" in url and "heading=10" in url


def test_plan_key_ignores_pano_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    key = _key(store)

    store.save_plan(key, _plan("pano-A"))
    store.save_plan(key, _plan("pano-B"))
    loaded = store.load_plan(key)
    assert loaded is not None
    assert loaded.samples[0].pano_id == "pano-B"


def test_plan_key_changes_with_density_and_params(tmp_path: Path) -> None:
    store = _store(tmp_path)
    base = _key(store)
    assert base == _key(store)  # 同一入力は決定的
    assert base != _key(store, density=DensityConfig(interval_m=50.0))
    assert base != _key(store, params=ImageParams(radius_m=30))
    assert len(base) == 64


def test_plan_key_is_order_sensitive(tmp_path: Path) -> None:
    store = _store(tmp_path)
    origin, destination, intermediates = _places()
    reversed_key = store.plan_cache_key(
        destination,
        origin,
        intermediates,
        "WALK",
        "TRAFFIC_FREE",
        DensityConfig(),
        ImageParams(),
    )
    assert reversed_key != _key(store)


def test_plan_key_ignores_traffic_model(tmp_path: Path) -> None:
    # A2: trafficModel は duration にだけ効く。key を分けると同じ route で 2 回課金になる
    store = _store(tmp_path)
    origin, destination, intermediates = _places()

    def key(model: str) -> str:
        return store.plan_cache_key(
            origin,
            destination,
            intermediates,
            "DRIVE",
            model,
            DensityConfig(),
            ImageParams(),
        )

    assert key("TRAFFIC_FREE") == key("BEST_GUESS")


def test_plan_key_changes_with_polyline_quality(tmp_path: Path) -> None:
    store = _store(tmp_path)
    origin, destination, intermediates = _places()

    def key(quality: str) -> str:
        return store.plan_cache_key(
            origin,
            destination,
            intermediates,
            "WALK",
            "TRAFFIC_FREE",
            DensityConfig(),
            ImageParams(),
            quality,
        )

    assert key("HIGH_QUALITY") == _key(store)  # 既定は request に送る値
    assert key("HIGH_QUALITY") != key("OVERVIEW")


def test_plan_key_includes_intermediates(tmp_path: Path) -> None:
    # intermediates は via: true（pass-through）で送る。key にも via の値が入る
    store = _store(tmp_path)
    origin, destination, intermediates = _places()
    with_via = store.plan_cache_key(
        origin, destination, intermediates, "WALK", "TRAFFIC_FREE", DensityConfig(), ImageParams()
    )
    without = store.plan_cache_key(
        origin, destination, [], "WALK", "TRAFFIC_FREE", DensityConfig(), ImageParams()
    )
    assert with_via != without


def test_plan_read_failure_raises_storage_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    key = _key(store)
    path = store.plan_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(StorageError):
        store.load_plan(key)


def test_plan_payload_kind_mismatch_raises(tmp_path: Path) -> None:
    store = _store(tmp_path)
    key = _key(store)
    path = store.plan_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"v": 1, "kind": "probe", "data": {}}', encoding="utf-8")

    with pytest.raises(StorageError):
        store.load_plan(key)


# ---------------------------------------------------------------- probe store


def _probe() -> ProbeResult:
    return ProbeResult(
        found=True,
        pano_id="pano-X",
        pano_lat=35.68123,
        pano_lng=139.76712,
        captured_date="2023-08",
        copyright="(c) 2023",
        raw_status="OK",
    )


def test_probe_cache_hit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    params = ImageParams()
    assert store.load_probe(35.68123, 139.76712, params) is None

    store.save_probe(35.68123, 139.76712, params, _probe())
    assert store.load_probe(35.68123, 139.76712, params) == _probe()


def test_probe_key_rounds_to_five_decimals(tmp_path: Path) -> None:
    params = ImageParams()
    a = PlanStore.probe_cache_key(35.681234, 139.767121, params)
    b = PlanStore.probe_cache_key(35.681231, 139.767124, params)
    assert a == b
    assert a != PlanStore.probe_cache_key(35.681234, 139.767121, ImageParams(radius_m=30))
    assert a != PlanStore.probe_cache_key(35.681234, 139.767121, ImageParams(source="indoor"))


def test_probe_read_failure_raises_storage_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    params = ImageParams()
    key = PlanStore.probe_cache_key(35.0, 139.0, params)
    path = store.probe_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]", encoding="utf-8")

    with pytest.raises(StorageError):
        store.load_probe(35.0, 139.0, params)


def test_probe_cache_can_be_disabled(tmp_path: Path) -> None:
    store = PlanStore(tmp_path / ".cache", probe_cache_enabled=False)
    params = ImageParams()
    store.save_probe(35.0, 139.0, params, _probe())
    assert store.load_probe(35.0, 139.0, params) is None


# ---------------------------------------------------------------- backends


def test_local_backend_requires_root() -> None:
    with pytest.raises(ConfigError):
        PlanStore()


def test_blob_backend_requires_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BLOB_READ_WRITE_TOKEN", raising=False)
    with pytest.raises(ConfigError):
        PlanStore(backend="vercel_blob")

    # token 明示なら構築できる（転送は tests/test_acquire.py の MockTransport 側）
    store = PlanStore(backend="vercel_blob", blob_token="test-token")
    assert store.backend_name == "vercel_blob"


def test_bad_key_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        store.load_plan("../../etc/passwd")
