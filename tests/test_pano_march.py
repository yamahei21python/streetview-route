"""パノラマ基準サンプリング（マーチ）のテスト。ネットワークなし。"""
from __future__ import annotations

from streetview_route.domain.types import ProbeResult
from streetview_route.planning.pano_march import MarchConfig, march

M_PER_DEG = 111_320.0


def lng_of(x: float) -> float:
    return x / M_PER_DEG


def point_at(d: float) -> tuple[float, float, float]:
    return (0.0, lng_of(d), 90.0)


def project(lat: float, lng: float) -> tuple[float, float]:
    return (0.0, lng * M_PER_DEG)


def grid_probe(spacing: float):
    def probe(lat: float, lng: float) -> ProbeResult:
        x = lng * M_PER_DEG
        nearest = round(x / spacing) * spacing
        return ProbeResult(
            found=True,
            pano_id=f"p{int(nearest)}",
            pano_lat=0.0,
            pano_lng=lng_of(nearest),
            captured_date="2024-01",
            raw_status="OK",
        )

    return probe


def test_march_spacing_and_no_duplicates() -> None:
    result = march(
        point_at=point_at,
        probe=grid_probe(12.0),
        project=project,
        config=MarchConfig(total_m=600.0, interval_m=50.0, target_images=10),
    )
    ok = [s for s in result.samples if s.status == "ok"]
    assert len(ok) == 10
    ids = [s.pano_id for s in ok]
    assert len(set(ids)) == len(ids)
    gaps = [ok[i + 1].along_m - ok[i].along_m for i in range(len(ok) - 1)]
    assert all(45.0 <= gap <= 60.0 for gap in gaps), gaps


def test_march_respects_sparse_panos() -> None:
    # pano が 40m 間隔。D=15 でも 40m 未満には詰まらない（重複しない）。
    result = march(
        point_at=point_at,
        probe=grid_probe(40.0),
        project=project,
        config=MarchConfig(total_m=400.0, interval_m=15.0, target_images=50),
    )
    ok = [s for s in result.samples if s.status == "ok"]
    gaps = [ok[i + 1].along_m - ok[i].along_m for i in range(len(ok) - 1)]
    assert all(gap >= 30.0 for gap in gaps), gaps
    assert len({s.pano_id for s in ok}) == len(ok)


def test_march_records_gap_and_continues() -> None:
    def probe(lat: float, lng: float) -> ProbeResult:
        x = lng * M_PER_DEG
        if 200.0 <= x <= 320.0:
            return ProbeResult(found=False, raw_status="ZERO_RESULTS")
        nearest = round(x / 10.0) * 10.0
        return ProbeResult(
            found=True, pano_id=f"p{int(nearest)}", pano_lat=0.0, pano_lng=lng_of(nearest)
        )

    result = march(
        point_at=point_at,
        probe=probe,
        project=project,
        config=MarchConfig(total_m=500.0, interval_m=40.0, target_images=50),
    )
    ok = [s for s in result.samples if s.status == "ok"]
    assert result.holes >= 1
    assert any(s.along_m > 320.0 for s in ok)  # 穴の先も続く
    assert sum(1 for s in result.samples if s.status == "hole") == 1


def test_march_skips_off_route_panos() -> None:
    def probe(lat: float, lng: float) -> ProbeResult:
        x = lng * M_PER_DEG
        nearest = round(x / 10.0) * 10.0
        # 並走道路: ルートから 60m 離れた pano
        return ProbeResult(
            found=True,
            pano_id=f"p{int(nearest)}",
            pano_lat=0.0,
            pano_lng=lng_of(nearest) + 60.0 / M_PER_DEG,
        )

    result = march(
        point_at=point_at,
        probe=probe,
        project=lambda lat, lng: (60.0, lng * M_PER_DEG),
        config=MarchConfig(total_m=200.0, interval_m=50.0, target_images=5, off_route_max_m=30.0),
    )
    assert [s for s in result.samples if s.status == "ok"] == []


def test_march_stops_at_target() -> None:
    result = march(
        point_at=point_at,
        probe=grid_probe(10.0),
        project=project,
        config=MarchConfig(total_m=600.0, interval_m=50.0, target_images=3),
    )
    assert result.stopped_by == "target"
    assert len([s for s in result.samples if s.status == "ok"]) == 3


def test_march_stops_at_max_steps() -> None:
    result = march(
        point_at=point_at,
        probe=grid_probe(1.0),
        project=project,
        config=MarchConfig(total_m=10_000.0, interval_m=1.0, target_images=0, max_steps=5),
    )
    assert result.stopped_by == "max_steps"
