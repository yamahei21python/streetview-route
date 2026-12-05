"""Mapillary Graph API provider（無料・CC-BY-SA 4.0）。

- token は環境変数 `SVR_MAPILLARY_TOKEN`。**暗黙のフォールバックを作らない**。
- `plan_probes` は route bbox を 1 回 search する（bbox 0.01 平方度超は分割 merge）。
- 画像 bytes は fetch しない。`thumb_1024_url` と embed URL を返すだけ。
- rate limit（code 4, `is_transient: true`）は `ProviderError`。再試行しない。
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

import httpx

from streetview_route.infra.env import require_env
from streetview_route.providers.base import (
    MAPILLARY_EMBED_URL,
    ImageRef,
    PanoHit,
    ProviderError,
)
from streetview_route.domain.types import Point, RouteGeometry, SamplePoint

GRAPH_IMAGES_URL = "https://graph.mapillary.com/images"

# 仕様（CONTRACT-R6 A）で必要な fields のみ。
FIELDS = (
    "id,computed_geometry,compass_angle,captured_at,is_pano,"
    "camera_type,width,height,thumb_1024_url,creator"
)

TOKEN_ENV = "SVR_MAPILLARY_TOKEN"
BBOX_AREA_LIMIT_DEG2 = 0.01
RATE_LIMIT_MESSAGE = "Application request limit reached"

LICENSE_ID = "CC-BY-SA-4.0"
PRICING_NOTE = "Mapillary は課金無し。search 10,000/min, entity 60,000/min"
ATTRIBUTION_NOTE = "Mapillary の画像は CC-BY-SA-4.0。表示時は「© Mapillary <作者> (CC-BY-SA-4.0)」を出す"
EARTH_RADIUS_M = 6_371_008.8


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _date_from_ms(value: Any) -> str | None:
    millis = _as_float(value)
    if millis is None:
        return None
    try:
        stamp = datetime.fromtimestamp(millis / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return stamp.strftime("%Y-%m")


def _bbox_of(route: RouteGeometry) -> tuple[float, float, float, float] | None:
    points: list[Point] = []
    for leg in route.legs:
        points.extend(leg.points)
    if not points:
        return None
    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    return (min(lats), min(lngs), max(lats), max(lngs))


def split_bbox(
    bbox: tuple[float, float, float, float],
    *,
    max_splits: int,
    area_limit: float = BBOX_AREA_LIMIT_DEG2,
) -> list[tuple[float, float, float, float]]:
    """0.01 平方度を超える bbox を等分 grid にする。分割数超過は ProviderError。"""
    min_lat, min_lng, max_lat, max_lng = bbox
    area = (max_lat - min_lat) * (max_lng - min_lng)
    if area <= area_limit:
        return [bbox]
    n = max(1, math.ceil(math.sqrt(area / area_limit) - 1e-9))
    total = n * n
    if total > max_splits:
        raise ProviderError(
            f"Mapillary bbox が広すぎる: {area:.6f} 平方度 > {area_limit}。"
            f"分割 {total} 件 > max_bbox_splits={max_splits}"
        )
    lat_step = (max_lat - min_lat) / n
    lng_step = (max_lng - min_lng) / n
    boxes: list[tuple[float, float, float, float]] = []
    for i in range(n):
        for j in range(n):
            boxes.append(
                (
                    min_lat + lat_step * i,
                    min_lng + lng_step * j,
                    min_lat + lat_step * (i + 1),
                    min_lng + lng_step * (j + 1),
                )
            )
    return boxes


class MapillarySource:
    provider_id = "mapillary"
    license_id = LICENSE_ID
    hole_label = "Mapillary 画像"
    attribution_note = ATTRIBUTION_NOTE

    def __init__(
        self,
        *,
        token: str | None = None,
        client: httpx.Client | None = None,
        max_match_m: float = 50.0,
        min_quality_score: float | None = None,
        prefer_pano: bool = True,
        max_bbox_splits: int = 4,
        timeout_s: float = 30.0,
        attribution_index_path: str | Path | None = None,
    ) -> None:
        self._token = token if token is not None and token.strip() else require_env(TOKEN_ENV)
        self._client = client
        self._owns_client = client is None
        self._timeout_s = timeout_s
        self._max_match_m = float(max_match_m)
        self._min_quality_score = (
            None if min_quality_score is None else float(min_quality_score)
        )
        self._prefer_pano = bool(prefer_pano)
        self._max_bbox_splits = int(max_bbox_splits)
        # bbox 1 回だけ search するためのメモ（同じ run 内で再 fetch しない）
        self._cache: dict[tuple[float, float, float, float], list[PanoHit]] = {}
        self._index_path = Path(attribution_index_path) if attribution_index_path else None
        self._creator_by_id: dict[str, str] = {}
        self._load_index()

    # ------------------------------------------------------------ 所有権

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
        self._client = None

    def __enter__(self) -> "MapillarySource":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self._timeout_s)
        return self._client

    # ------------------------------------------------------------ probe

    def plan_probes(
        self, route: RouteGeometry | None, points: Sequence[Point]
    ) -> list[PanoHit | None]:
        if route is None:
            raise ProviderError("mapillary の plan_probes には route（bbox 用）が要る")
        hits = self._candidates_for(route)
        return [self._nearest(lat, lng, hits) for lat, lng in points]

    def _candidates_for(self, route: RouteGeometry) -> list[PanoHit]:
        bbox = _bbox_of(route)
        if bbox is None:
            raise ProviderError("route に点が無く bbox を決められない")
        boxes = split_bbox(bbox, max_splits=self._max_bbox_splits)
        merged: list[PanoHit] = []
        for box in boxes:
            merged.extend(self._search(box))
        return merged

    def _search(self, bbox: tuple[float, float, float, float]) -> list[PanoHit]:
        cached = self._cache.get(bbox)
        if cached is not None:
            return cached
        min_lat, min_lng, max_lat, max_lng = bbox
        params = {
            "bbox": f"{min_lng:.7f},{min_lat:.7f},{max_lng:.7f},{max_lat:.7f}",
            "fields": FIELDS,
            "access_token": self._token,
        }
        try:
            resp = self._http().get(GRAPH_IMAGES_URL, params=params)
        except httpx.HTTPError as exc:
            raise ProviderError(f"mapillary /images へ到達できず: {exc}") from exc

        payload = self._payload(resp)
        items = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise ProviderError(
                f"mapillary /images 応答の data が配列でない: {payload!r}",
                status_code=resp.status_code,
            )
        hits = [self._parse_item(item, resp.status_code) for item in items]
        self._cache[bbox] = hits
        self._remember(hits)
        return hits

    def _payload(self, resp: httpx.Response) -> Any:
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError(
                f"mapillary /images 応答が JSON でない: {resp.text[:200]}",
                status_code=resp.status_code,
            ) from exc
        error = data.get("error") if isinstance(data, dict) else None
        if resp.status_code != 200 or isinstance(error, dict):
            message = ""
            code = None
            if isinstance(error, dict):
                message = str(error.get("message") or "")
                code = error.get("code")
            if not message and isinstance(data, dict):
                message = str(data.get("error_message") or "")
            if code == 4 or RATE_LIMIT_MESSAGE in message:
                raise ProviderError(
                    f"mapillary rate limit: {message or RATE_LIMIT_MESSAGE}",
                    status_code=resp.status_code,
                    api_status="RATE_LIMIT",
                    is_transient=True,
                )
            raise ProviderError(
                f"mapillary /images HTTP {resp.status_code}: {message or resp.text[:200]}",
                status_code=resp.status_code,
            )
        return data

    def _parse_item(self, item: Any, status_code: int) -> PanoHit:
        if not isinstance(item, dict):
            raise ProviderError(
                f"mapillary の image item が object でない: {item!r}",
                status_code=status_code,
            )
        image_id = item.get("id")
        if not isinstance(image_id, str) or not image_id:
            raise ProviderError("mapillary の image item に id が無い", status_code=status_code)
        geometry = item.get("computed_geometry") or item.get("geometry")
        lat: float | None = None
        lng: float | None = None
        if isinstance(geometry, dict):
            coords = geometry.get("coordinates")
            if isinstance(coords, list) and len(coords) >= 2:
                lng = _as_float(coords[0])
                lat = _as_float(coords[1])
        creator = item.get("creator")
        username = creator.get("username") if isinstance(creator, dict) else None
        creator_name = username if isinstance(username, str) and username else None
        is_pano = item.get("is_pano") is True
        thumb = item.get("thumb_1024_url")
        thumb_url = thumb if isinstance(thumb, str) and thumb else None
        return PanoHit(
            pano_id=image_id,
            lat=lat,
            lng=lng,
            captured_date=_date_from_ms(item.get("captured_at")),
            raw_status="OK",
            is_pano=is_pano,
            quality_score=_as_float(item.get("quality_score")),
            creator=creator_name,
            compass_angle=_as_float(item.get("compass_angle")),
            thumb_url=thumb_url,
            display_url=MAPILLARY_EMBED_URL.format(image_id=image_id),
        )

    # ------------------------------------------------------------ 最近傍

    def _nearest(self, lat: float, lng: float, candidates: Sequence[PanoHit]) -> PanoHit | None:
        pool = [hit for hit in candidates if hit.lat is not None and hit.lng is not None]
        if self._prefer_pano and any(hit.is_pano for hit in pool):
            pool = [hit for hit in pool if hit.is_pano]
        if self._min_quality_score is not None:
            pool = [
                hit
                for hit in pool
                if hit.quality_score is not None
                and hit.quality_score >= self._min_quality_score
            ]
        if not pool:
            return None
        best = min(
            pool,
            key=lambda hit: _haversine_m(lat, lng, float(hit.lat), float(hit.lng)),
        )
        distance = _haversine_m(lat, lng, float(best.lat), float(best.lng))
        if distance > self._max_match_m:
            return None
        return best

    # ------------------------------------------------------------ 参照

    def image_ref(
        self, point: SamplePoint, hit: PanoHit | None, heading_deg: float
    ) -> ImageRef:
        if hit is None and point.pano_id:
            # probe cache から復元した sample（同じ run で bbox を叩いていない）。
            # thumb URL は不明なので embed 表示だけを返す。
            display = MAPILLARY_EMBED_URL.format(image_id=point.pano_id)
            return ImageRef(
                url=display,
                display_url=display,
                compass_angle=None,
                attribution=self.attribution_for_sample(point),
                provider_id=self.provider_id,
            )
        if hit is None:
            raise ProviderError(
                f"mapillary の image_ref に hit が無い（seq={point.index}）"
            )
        url = hit.thumb_url or hit.display_url or ""
        return ImageRef(
            url=url,
            display_url=hit.display_url
            or MAPILLARY_EMBED_URL.format(image_id=hit.pano_id),
            compass_angle=hit.compass_angle,
            attribution=self.attribution_for(hit),
            provider_id=self.provider_id,
        )

    def attribution_for(self, hit: PanoHit | None) -> str:
        creator = hit.creator if hit is not None else None
        if creator:
            return f"© Mapillary {creator} ({LICENSE_ID})"
        return f"© Mapillary ({LICENSE_ID})"

    def pricing_view(self) -> dict[str, Any]:
        return {
            "unit_usd": {"image": 0.0},
            "free_month_caps": None,
            "note": PRICING_NOTE,
        }

    # ------------------------------------------------------------ 帰属 index

    def attribution_for_sample(self, sample: SamplePoint) -> str:
        """plan cache hit でも作者を出せるように pano_id → creator を引く。"""
        creator = self._creator_by_id.get(sample.pano_id or "")
        if creator:
            return f"© Mapillary {creator} ({LICENSE_ID})"
        return f"© Mapillary ({LICENSE_ID})"

    def _remember(self, hits: Iterable[PanoHit]) -> None:
        changed = False
        for hit in hits:
            if hit.creator and self._creator_by_id.get(hit.pano_id) != hit.creator:
                self._creator_by_id[hit.pano_id] = hit.creator
                changed = True
        if changed:
            self._save_index()

    def _load_index(self) -> None:
        if self._index_path is None or not self._index_path.is_file():
            return
        try:
            raw = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            self._creator_by_id = {
                str(key): str(value) for key, value in raw.items() if isinstance(value, str)
            }

    def _save_index(self) -> None:
        if self._index_path is None:
            return
        try:
            self._index_path.parent.mkdir(parents=True, exist_ok=True)
            self._index_path.write_text(
                json.dumps(self._creator_by_id, ensure_ascii=False, sort_keys=True),
                encoding="utf-8",
            )
        except OSError:
            # 帰属 index は表示用の best effort。plan 自体は止めない
            return
