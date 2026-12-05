"""共通データ契約。委任 units はこのファイルと docs/CONTRACT.md だけを見て書く。

意図: 別々に書いたコードを later 壊さずに繋ぐため、境界の型を先に固定する。
実装は持たせない（データと Protocols だけ）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, Sequence

Point = tuple[float, float]  # (lat, lng)

# ---------------------------------------------------------------- 入力


@dataclass(frozen=True)
class Place:
    """開始・終点・経由地。UI 由来（座標）とテキスト入力由来を両方扱う。"""

    label: str
    lat: float | None = None
    lng: float | None = None
    address: str | None = None

    @property
    def has_coords(self) -> bool:
        return self.lat is not None and self.lng is not None


# ---------------------------------------------------------------- ルート形状


@dataclass(frozen=True)
class LegGeometry:
    points: tuple[Point, ...]  # 復号済み polyline。道路中心に沿う
    distance_m: float
    maneuver_points: tuple[Point, ...]  # step 境界。必ず撮る点


@dataclass(frozen=True)
class RouteGeometry:
    legs: tuple[LegGeometry, ...]
    travel_mode: str  # WALK | DRIVE
    total_distance_m: float
    traffic_model: str  # TRAFFIC_FREE | BEST_GUESS


# ---------------------------------------------------------------- 撮像計画


@dataclass(frozen=True)
class DensityConfig:
    interval_m: float = 100.0
    target_images: int = 20
    min_interval_m: float = 40.0
    max_images: int = 100
    hole_retry_rounds: int = 2
    # カーブで間隔を詰める（直線は粗いまま）。False は従来の等間隔。
    curvature_adapt: bool = False


@dataclass(frozen=True)
class ImageParams:
    """Street View Static API の公式パラメータのみ。scale は存在しないので持たない。"""

    size: str = "640x640"
    fov: int = 90
    pitch: int = 0
    radius_m: int = 50
    source: str = "outdoor"
    return_error_code: bool = True


@dataclass
class SamplePoint:
    index: int  # 沿い距離順
    distance_m: float
    lat: float
    lng: float
    heading_deg: float  # route 進行方向。0=北, 90=東
    kind: str  # "maneuver" | "interval"

    pano_id: str | None = None
    pano_lat: float | None = None
    pano_lng: float | None = None
    offset_m: float | None = None  # sample 点と実 pano 位置の隔たり
    captured_date: str | None = None  # metadata の date（読み取りのみ。指定は不可）
    image_url: str | None = None

    status: str = "pending"  # pending | ok | hole | duplicate | failed
    skip_reason: str | None = None


@dataclass(frozen=True)
class ProbeResult:
    found: bool
    pano_id: str | None = None
    pano_lat: float | None = None
    pano_lng: float | None = None
    captured_date: str | None = None
    copyright: str | None = None
    raw_status: str = ""


@dataclass
class PlanResult:
    route: RouteGeometry
    samples: list[SamplePoint]
    density: DensityConfig
    rounds_used: int
    estimated_images: int
    dropped: int
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 契約（実装は units 側）


class GeoMath(Protocol):
    """pure 計算。ネットワークも API も触らない。"""

    def decode_polyline(self, encoded: str) -> list[Point]: ...

    def cumulative_distances(self, points: Sequence[Point]) -> list[float]: ...

    def bearing_deg(self, a: Point, b: Point) -> float: ...

    def distance_m(self, a: Point, b: Point) -> float: ...

    def point_at_distance(
        self, points: Sequence[Point], cumulative: Sequence[float], distance_m: float
    ) -> tuple[Point, float]:
        """(lat, lng, heading_deg)。境界外は端に clamp。"""
        ...


class RoutesClient(Protocol):
    def compute_route(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        traffic_model: str,
    ) -> RouteGeometry: ...

    def probe_image_availability(self, lat: float, lng: float, params: ImageParams) -> ProbeResult:
        """無料 metadata。画像 SKU を消費しない。"""
        ...

    def build_image_url(self, sample: SamplePoint, params: ImageParams) -> str:
        """URL を組み立てるだけ。ここで fetch しない。"""
        ...


# Routes API に常時送る値。plan cache key と実リクエストで同じ定数を使う。
POLYLINE_QUALITY = "HIGH_QUALITY"
