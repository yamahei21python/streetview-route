"""パノラマ基準のサンプリング（マーチ方式）。

固定間隔で点を置いて最寄りを割り当てるのではなく、
「採用した pano の実位置」から次の目標距離を測る。これで
- 重複しない（1 pano = 1枚）
- 位置が pano 実座標（offset 0）
- 間隔 D が採用済み同士で保証される

probe / 投影 / ルート上の点はコールバックで受ける（純粋・テスト可能）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from streetview_route.domain.types import ProbeResult


@dataclass(frozen=True)
class MarchConfig:
    total_m: float
    interval_m: float
    target_images: int
    radius_m: float = 50.0
    off_route_max_m: float = 30.0
    min_step_m: float = 10.0  # 同じ pano のとき次を探す刻み
    gap_step_m: float = 30.0  # パノラマが無いときの刻み
    max_steps: int = 20000


@dataclass
class MarchSample:
    along_m: float
    lat: float
    lng: float
    heading_deg: float
    status: str = "ok"  # ok | hole
    pano_id: str | None = None
    pano_lat: float | None = None
    pano_lng: float | None = None
    captured_date: str | None = None
    skip_reason: str | None = None


@dataclass
class MarchResult:
    samples: list[MarchSample] = field(default_factory=list)
    holes: int = 0
    probes: int = 0
    stopped_by: str = ""  # target | end | max_steps


def march(
    *,
    point_at: Callable[[float], tuple[float, float, float]],
    probe: Callable[[float, float], ProbeResult],
    project: Callable[[float, float], tuple[float, float]],
    config: MarchConfig,
) -> MarchResult:
    """ルートに沿って pano を拾い、D 間隔で採用する。

    point_at(d) -> (lat, lng, heading)
    probe(lat, lng) -> ProbeResult
    project(lat, lng) -> (ルートからの距離, 沿い距離)
    """
    result = MarchResult()
    if config.total_m <= 0:
        result.stopped_by = "end"
        return result

    target = config.target_images if config.target_images > 0 else 0
    interval = config.interval_m if config.interval_m > 0 else 0.0
    if interval <= 0 and target > 0:
        interval = config.total_m / target
    if interval <= 0:
        interval = 100.0

    position = 0.0
    last_pano: str | None = None
    in_gap = False
    steps = 0

    while position <= config.total_m:
        steps += 1
        if steps > config.max_steps:
            result.stopped_by = "max_steps"
            break
        if target and len([s for s in result.samples if s.status == "ok"]) >= target:
            result.stopped_by = "target"
            break

        lat, lng, heading = point_at(min(position, config.total_m))
        hit = probe(lat, lng)
        result.probes += 1

        if not hit.found or hit.pano_id is None:
            if not in_gap:
                result.holes += 1
                result.samples.append(
                    MarchSample(
                        along_m=round(position, 1),
                        lat=lat,
                        lng=lng,
                        heading_deg=heading,
                        status="hole",
                        skip_reason="パノラマが見つからない",
                    )
                )
                in_gap = True
            position += config.gap_step_m
            continue
        in_gap = False

        if hit.pano_lat is None or hit.pano_lng is None:
            position += config.gap_step_m
            continue

        distance_to_route, along = project(hit.pano_lat, hit.pano_lng)
        if distance_to_route > config.off_route_max_m:
            # 並走道路・側道の pano を拾った。次へ進む。
            position += config.gap_step_m
            continue

        if hit.pano_id == last_pano:
            # 同じ pano しか無い区間。次を探す。
            position = max(position + config.min_step_m, along + config.min_step_m)
            continue

        result.samples.append(
            MarchSample(
                along_m=round(along, 1),
                lat=hit.pano_lat,
                lng=hit.pano_lng,
                heading_deg=heading,
                status="ok",
                pano_id=hit.pano_id,
                pano_lat=hit.pano_lat,
                pano_lng=hit.pano_lng,
                captured_date=hit.captured_date,
            )
        )
        last_pano = hit.pano_id
        position = along + interval

    if not result.stopped_by:
        result.stopped_by = "end"
    return result
