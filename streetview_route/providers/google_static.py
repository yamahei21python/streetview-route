"""Google Static Street View を既存クライアントの後ろに回すだけの provider。

URL・params・課金の予約/記録语义は `streetview_route/providers/streetview.py` のまま変えない。
ここは `probe_image_availability` / `build_image_url` を呼ぶだけ（duck typing）。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Protocol, Sequence

from streetview_route.providers.base import ImageRef, PanoHit
from streetview_route.domain.types import ImageParams, Point, ProbeResult, RouteGeometry, SamplePoint

GOOGLE_ATTRIBUTION = "Google Maps"


class _GoogleStreetViewClient(Protocol):
    def probe_image_availability(
        self, lat: float, lng: float, params: ImageParams
    ) -> ProbeResult: ...

    def build_image_url(self, sample: SamplePoint, params: ImageParams) -> str: ...


class GoogleStaticSource:
    """`StreetViewClientImpl`（または互換 fake）を包む。"""

    provider_id = "google_static"
    license_id = "Google-Maps-Platform-Terms"
    hole_label = "Street View"
    attribution_note = "Street View 画像を表示するときは「Google Maps」の帰属表示が必須"

    def __init__(
        self, client: _GoogleStreetViewClient, *, params: ImageParams | None = None
    ) -> None:
        self._client = client
        self._params = params or ImageParams()
        self._status: dict[tuple[float, float], str] = {}

    # ------------------------------------------------------------ probe

    def plan_probes(
        self, route: RouteGeometry | None, points: Sequence[Point]
    ) -> list[PanoHit | None]:
        hits: list[PanoHit | None] = []
        for lat, lng in points:
            result = self._client.probe_image_availability(lat, lng, self._params)
            self._status[_key(lat, lng)] = result.raw_status
            if not result.found:
                hits.append(None)
                continue
            hits.append(
                PanoHit(
                    pano_id=result.pano_id or "",
                    lat=result.pano_lat,
                    lng=result.pano_lng,
                    captured_date=result.captured_date,
                    copyright=result.copyright,
                    raw_status=result.raw_status or "OK",
                )
            )
        return hits

    def probe_status(self, lat: float, lng: float) -> str | None:
        """最後の probe の raw_status（穴の理由に使う。ZERO_RESULTS を消さない）。"""
        return self._status.get(_key(lat, lng))

    # ------------------------------------------------------------ 参照

    def image_ref(
        self, point: SamplePoint, hit: PanoHit | None, heading_deg: float
    ) -> ImageRef:
        sample = replace(point, heading_deg=heading_deg)
        if hit is not None and hit.pano_id:
            sample = replace(sample, pano_id=hit.pano_id)
        url = self._client.build_image_url(sample, self._params)
        return ImageRef(
            url=url,
            attribution=GOOGLE_ATTRIBUTION,
            provider_id=self.provider_id,
        )

    def attribution_for(self, hit: PanoHit | None) -> str:
        return GOOGLE_ATTRIBUTION

    def pricing_view(self) -> dict[str, Any]:
        # 単価は config.pricing が正（ここで上書きしない）。
        return {}


def _key(lat: float, lng: float) -> tuple[float, float]:
    return (round(lat, 7), round(lng, 7))
