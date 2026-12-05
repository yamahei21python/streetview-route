"""画像ソース抽象（CONTRACT-R6 C1）。

`svr/core/types.py` は**変更しない**。ここに新しい型（`PanoHit` / `ImageRef` /
`ProviderError`）を置き、既存の `RouteError` / `StreetViewError` とは区別する。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, Sequence, runtime_checkable

from streetview_route.domain.types import Point, RouteGeometry, SamplePoint

# Mapillary の embed は key 不要・保存無し。表示専用 URL。
MAPILLARY_EMBED_URL = "https://www.mapillary.com/embed?image_key={image_id}&style=photo"


class ProviderError(Exception):
    """画像 provider の失敗。既存の RouteError / ImageError 系とは別物。

    rate limit（Mapillary code 4, `is_transient: true`）もここに落とす。
    再試行はしない（transport と同じ扱い）。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        api_status: str | None = None,
        is_transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.api_status = api_status
        self.is_transient = is_transient


@dataclass(frozen=True)
class PanoHit:
    """1 撮像点に対する provider の一致結果。`None`（不在）は穴。"""

    pano_id: str
    lat: float | None = None
    lng: float | None = None
    captured_date: str | None = None
    copyright: str | None = None
    raw_status: str = "OK"
    is_pano: bool = False
    quality_score: float | None = None
    creator: str | None = None
    compass_angle: float | None = None
    thumb_url: str | None = None
    display_url: str | None = None


@dataclass(frozen=True)
class ImageRef:
    """取得前の参照。bytes を fetch しない経路を許す（保存しないモード）。"""

    url: str
    display_url: str | None = None
    compass_angle: float | None = None
    attribution: str | None = None
    provider_id: str = ""


@runtime_checkable
class ImageSource(Protocol):
    """1 run = 1 provider。混在フォールバックはしない。"""

    provider_id: str
    license_id: str

    def plan_probes(
        self, route: RouteGeometry | None, points: Sequence[Point]
    ) -> list[PanoHit | None]: ...

    def image_ref(
        self, point: SamplePoint, hit: PanoHit | None, heading_deg: float
    ) -> ImageRef: ...

    def attribution_for(self, hit: PanoHit | None) -> str: ...

    def pricing_view(self) -> dict[str, Any]: ...
