"""ドメイン層: 外部 I/O を持たない型・幾何・サンプリング・目的関数。"""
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
    SamplePoint,
)

__all__ = [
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
    "Point",
    "ProbeResult",
    "RouteError",
    "RouteGeometry",
    "SamplePoint",
    "StorageError",
    "SvrError",
    "build_samples",
]
