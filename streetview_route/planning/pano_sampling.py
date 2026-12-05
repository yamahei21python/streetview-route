"""マーチ結果を SamplePoint へ変換する（planner から分離）。"""
from __future__ import annotations

from typing import Callable, Sequence

from streetview_route.domain.types import (
    DensityConfig,
    ImageParams,
    ProbeResult,
    SamplePoint,
)
from streetview_route.planning.pano_march import MarchConfig, march


def sample_panos(
    *,
    total_m: float,
    point_at: Callable[[float], tuple[float, float, float]],
    probe: Callable[[float, float], ProbeResult],
    project: Callable[[float, float], tuple[float, float]],
    density: DensityConfig,
    image_params: ImageParams,
) -> tuple[list[SamplePoint], int]:
    """ルートに沿って pano を採用し、SamplePoint 列と穴の数を返す。"""
    target = density.target_images
    if target <= 0 and density.interval_m > 0:
        target = int(total_m // max(1.0, density.interval_m)) + 1
    capped = int(density.max_images if target > density.max_images else target)
    # 枚数指定なら target から間隔を決める（interval_m は target と無関係な入力値）。
    interval = 0.0 if density.target_images > 0 else density.interval_m

    walked = march(
        point_at=point_at,
        probe=probe,
        project=project,
        config=MarchConfig(
            total_m=total_m,
            interval_m=interval,
            target_images=capped,
            radius_m=image_params.radius_m,
        ),
    )
    samples: list[SamplePoint] = []
    for index, item in enumerate(walked.samples):
        if item.status != "ok":
            continue
        samples.append(
            SamplePoint(
                index=index,
                distance_m=item.along_m,
                lat=item.lat,
                lng=item.lng,
                heading_deg=item.heading_deg,
                kind="interval",
                pano_id=item.pano_id,
                pano_lat=item.pano_lat,
                pano_lng=item.pano_lng,
                offset_m=0.0,
                captured_date=item.captured_date,
                status="ok",
            )
        )
    return samples, walked.holes
