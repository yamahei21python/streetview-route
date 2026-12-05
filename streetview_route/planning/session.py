"""計画セッションの状態。Planner の plan() を段階ごとに分けるための器。

I/O を持たない。ルート・サンプル・probe の memo・再試行回数だけを持つ。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from streetview_route.domain.types import (
    DensityConfig,
    ImageParams,
    ProbeResult,
    RouteGeometry,
    SamplePoint,
)


@dataclass
class PlanningSession:
    route: RouteGeometry
    density: DensityConfig
    image_params: ImageParams
    samples: list[SamplePoint] = field(default_factory=list)
    memo: dict[tuple[float, float, int, str], ProbeResult] = field(default_factory=dict)
    interval_m: float = 0.0
    rounds_used: int = 0
    covered: int = 0
    filled: int = 0
    probed: bool = False

    @property
    def holes(self) -> list[SamplePoint]:
        return [s for s in self.samples if s.status == "hole"]

    @property
    def estimated_images(self) -> int:
        return sum(1 for s in self.samples if s.status == "ok")
