"""streetview-route: ルート沿いの Street View 撮像計画・取得ライブラリ。

公開 API はここに集約する。外部コードは `svr.*` ではなくこのパッケージを使う。
"""
from __future__ import annotations

__version__ = "0.2.0"

from streetview_route.domain.types import (
    DensityConfig,
    GeoMath,
    ImageParams,
    LegGeometry,
    Place,
    PlanResult,
    Point,
    ProbeResult,
    RouteGeometry,
    RoutesClient,
    SamplePoint,
)
from streetview_route.domain.errors import (
    BudgetExceeded,
    ConfigError,
    MissingKeyError,
    RouteError,
    StorageError,
    SvrError,
)
from streetview_route.domain.geo import GeoMathImpl
from streetview_route.domain.sampler import build_samples
from streetview_route.planning.planner import Planner

__all__ = [
    "__version__",
    "BudgetExceeded",
    "ConfigError",
    "DensityConfig",
    "GeoMath",
    "GeoMathImpl",
    "ImageParams",
    "LegGeometry",
    "MissingKeyError",
    "Place",
    "PlanResult",
    "Planner",
    "Point",
    "ProbeResult",
    "RouteError",
    "RouteGeometry",
    "RoutesClient",
    "SamplePoint",
    "StorageError",
    "SvrError",
    "build_samples",
]
