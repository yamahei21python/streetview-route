"""pano の健全性（駅構内・地下の除外と近傍 pano への補修）。

Google の `source=outdoor` は駅ホームの pano を弾けない。車で撮るのに電車内の
画像が混ざるのを防ぐ。GHA の shard と、ローカルの fetch の両方が使う。

失敗は握り潰さない。通信・HTTP・JSON・画像デコードを `PanoGuardError` 系で
区別し、呼び出し側が「無効化」「中断」「記録して続行」を選ぶ。
"""
from __future__ import annotations

import base64
import io
import os
from dataclasses import dataclass, field

import httpx

from streetview_route.domain.geo import GeoMathImpl
from streetview_route.domain.types import RouteGeometry, SamplePoint

try:
    import numpy as np
    from PIL import Image
except ImportError:  # pragma: no cover - 無料 extra 未導入のローカル用
    np = None
    Image = None


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)

TILE_METADATA_URL = "https://tile.googleapis.com/v1/streetview/metadata"
TILE_SESSION_URL = "https://tile.googleapis.com/v1/createSession"
THUMBNAIL_URL = "https://streetviewpixels-pa.clients6.google.com/v1/thumbnail"
STATIC_METADATA_URL = "https://maps.googleapis.com/maps/api/streetview/metadata"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"

# 駅構内・地下の pano は addressComponents に鉄道駅の type が付く。
# Google の source=outdoor では弾けない（実測: 千駄木駅ホームが OK で返る）。
# transit_station / bus_station はバス停前の路上 pano にも付くので使わない
# （実測: 千駄木二丁目 = バス停前の道路が transit_station になった）。
INDOOR_TYPES = {
    "subway_station",
    "train_station",
    "light_rail_station",
    "railway_station",
}
FALLBACK_STEP_M = 20.0
FALLBACK_MAX_M = 100.0
INDOOR_PROBABILITY = 0.5


class PanoGuardError(RuntimeError):
    """pano 健全性チェックの失敗。握り潰さず、呼び出し側が扱いを決める。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail

    def describe(self) -> str:
        if self.detail:
            return f"{self}: {self.detail[:200]}"
        return str(self)


class TileSessionError(PanoGuardError):
    """Map Tiles の session が取れない。"""


class TileMetadataError(PanoGuardError):
    """Map Tiles の metadata が取れない/壊れている。"""


class ThumbnailError(PanoGuardError):
    """panorama thumbnail が取れない/画像でない。"""


class StaticMetadataError(PanoGuardError):
    """Street View Static metadata が取れない/壊れている。"""


class IndoorCheckError(PanoGuardError):
    """屋内判定（Gemini）が失敗した。"""


@dataclass
class RepairReport:
    """補修結果。失敗は黙殺せず呼び出し側（fragment/ログ）へ返す。"""

    fixed: int = 0
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 取得


def _json_object(response: httpx.Response, what: str, error: type[PanoGuardError]) -> dict:
    try:
        data = response.json()
    except ValueError as exc:
        raise error(
            f"{what} が JSON でない",
            status_code=response.status_code,
            detail=response.text,
        ) from exc
    if not isinstance(data, dict):
        raise error(
            f"{what} が object でない",
            status_code=response.status_code,
            detail=str(data),
        )
    return data


def create_tile_session(client: httpx.Client, key: str) -> str:
    """Map Tiles の session を取る。取れなければ TileSessionError。"""
    try:
        response = client.post(
            TILE_SESSION_URL,
            params={"key": key},
            json={"mapType": "streetview", "language": "ja", "region": "JP"},
            timeout=30,
        )
    except httpx.HTTPError as exc:
        raise TileSessionError(f"createSession へ到達できず: {exc}") from exc
    if response.status_code != 200:
        raise TileSessionError(
            "createSession が失敗",
            status_code=response.status_code,
            detail=response.text,
        )
    payload = _json_object(response, "createSession 応答", TileSessionError)
    session = payload.get("session")
    if not isinstance(session, str) or not session:
        raise TileSessionError("createSession 応答に session が無い", detail=str(payload))
    return session


def tile_metadata(
    client: httpx.Client,
    session: str | None,
    key: str,
    *,
    pano: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
) -> dict:
    """Map Tiles の metadata。session が無いのも異常として上げる。"""
    if not session:
        raise TileMetadataError("Tile session が無い（createSession を先に呼ぶ）")
    params: dict[str, object] = {"session": session, "key": key}
    if pano:
        params["panoId"] = pano
    elif lat is not None and lng is not None:
        params["lat"] = lat
        params["lng"] = lng
    else:
        raise TileMetadataError("panoId も lat/lng も無い")
    try:
        response = client.get(TILE_METADATA_URL, params=params, timeout=30)
    except httpx.HTTPError as exc:
        raise TileMetadataError(f"metadata へ到達できず: {exc}") from exc
    if response.status_code != 200:
        raise TileMetadataError(
            "metadata が失敗",
            status_code=response.status_code,
            detail=response.text,
        )
    return _json_object(response, "metadata 応答", TileMetadataError)


def pano_admin_types(meta: dict | None) -> set[str]:
    if not meta:
        return set()
    return {
        str(kind)
        for component in meta.get("addressComponents") or []
        for kind in component.get("types") or []
    }


def pano_thumb(
    client: httpx.Client, pano: str, *, size: int = 256, yaw: int = 0
) -> bytes | None:
    """thumbnail を返す。400/404 は「この pano に画像が無い」なので None。

    それ以外の失敗は ThumbnailError（通信障害を「pano 無し」に化かさない）。
    """
    try:
        response = client.get(
            THUMBNAIL_URL,
            params={
                "cb_client": "maps_sv.tactile",
                "panoid": pano,
                "w": size,
                "h": size,
                "yaw": yaw,
                "pitch": 0,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=30,
        )
    except httpx.HTTPError as exc:
        raise ThumbnailError(f"thumbnail へ到達できず（pano={pano}）: {exc}") from exc
    if response.status_code in (400, 404):
        # CAoS... のユーザー投稿 pano は 400 を返す（実測）。
        return None
    if response.status_code != 200:
        raise ThumbnailError(
            "thumbnail が失敗",
            status_code=response.status_code,
            detail=f"pano={pano}",
        )
    return response.content


def sky_ratio(content: bytes | None) -> float | None:
    """画像上部の「空」の割合。屋内・地下はほぼ 0、路上は 0.4〜0.7。

    Pillow/numpy が無い場合だけ None（機能無効）。画像破損は画像エラーとして上げる。
    """
    if not content:
        return None
    if np is None or Image is None:
        return None
    try:
        image = Image.open(io.BytesIO(content)).convert("RGB")
        array = np.asarray(image, dtype=np.float32) / 255.0
    except Exception as exc:  # noqa: BLE001 - デコード失敗は画像の異常
        raise ThumbnailError(f"thumbnail をデコードできない: {exc}") from exc
    top = array[: max(1, int(array.shape[0] * 0.35))]
    chroma = top.max(axis=2) - top.min(axis=2)
    bright = top.mean(axis=2)
    return float(((bright > 0.6) & (chroma < 0.28)).mean())


def gemini_indoor_probability(
    client: httpx.Client, content: bytes | None
) -> float | None:
    """屋内確率。GEMINI_API_KEY が無いときだけ None（機能無効）。失敗は例外。"""
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if not gemini_key or not content:
        return None
    body = {
        "model": "gemini-decision-1",
        "input": [
            {"type": "text", "text": "Street View panorama thumbnail."},
            {
                "type": "image",
                "data": base64.b64encode(content).decode("ascii"),
                "mime_type": "image/jpeg",
                "resolution": "low",
            },
        ],
        "questions": {
            "indoor": {
                "type": "noul",
                "instructions": (
                    "Is this photo taken indoors (inside a station, building, "
                    "tunnel or underground)? False if it is an outdoor street."
                ),
            }
        },
    }
    try:
        response = client.post(
            GEMINI_URL,
            headers={"x-goog-api-key": gemini_key, "content-type": "application/json"},
            json=body,
            timeout=60,
        )
    except httpx.HTTPError as exc:
        raise IndoorCheckError(f"Gemini へ到達できず: {exc}") from exc
    if response.status_code != 200:
        raise IndoorCheckError(
            "Gemini が失敗",
            status_code=response.status_code,
            detail=response.text,
        )
    payload = _json_object(response, "Gemini 応答", IndoorCheckError)
    try:
        return float(payload["answers"]["indoor"]["noul"])
    except (KeyError, TypeError, ValueError) as exc:
        raise IndoorCheckError("Gemini 応答に indoor.noul が無い", detail=str(payload)) from exc


def is_indoor_pano(
    client: httpx.Client, session: str | None, key: str, pano: str
) -> bool:
    """駅施設の type が付く pano だけ、画像で屋内かどうかを確かめる。

    駅前の路上 pano にも subway_station が付く（実測）ため、type だけで捨てない。
    駅構内は天井が明るく「空」に見えるので、空の割合では判定しない
    （実測: ホームの白い天井で sky=0.64）。Gemini 未設定時の既定は「屋内扱い」。
    """
    meta = tile_metadata(client, session, key, pano=pano)
    if not (pano_admin_types(meta) & INDOOR_TYPES):
        return False
    content = pano_thumb(client, pano, size=512)
    probability = gemini_indoor_probability(client, content)
    if probability is not None:
        return probability >= INDOOR_PROBABILITY
    return True


def static_pano(
    client: httpx.Client, key: str, lat: float, lng: float
) -> dict | None:
    """無料の Street View metadata で最寄り pano を引く。

    ZERO_RESULTS（その地点に無い）は None。通信・HTTP・JSON の失敗は例外。
    """
    try:
        response = client.get(
            STATIC_METADATA_URL,
            params={
                "location": f"{lat:.7f},{lng:.7f}",
                "radius": 50,
                "source": "outdoor",
                "key": key,
            },
            timeout=30,
        )
    except httpx.HTTPError as exc:
        raise StaticMetadataError(f"Street View metadata へ到達できず: {exc}") from exc
    if response.status_code != 200:
        raise StaticMetadataError(
            "Street View metadata が失敗",
            status_code=response.status_code,
            detail=response.text,
        )
    data = _json_object(response, "Street View metadata 応答", StaticMetadataError)
    status = data.get("status")
    if status == "ZERO_RESULTS":
        return None
    if status != "OK" or not data.get("pano_id"):
        raise StaticMetadataError(
            "Street View metadata が OK でない",
            detail=str(data),
        )
    location = data.get("location")
    if not isinstance(location, dict):
        raise StaticMetadataError("metadata に location が無い", detail=str(data))
    return {
        "pano": str(data["pano_id"]),
        "lat": location.get("lat"),
        "lng": location.get("lng"),
        "date": data.get("date"),
    }


def outdoor_pano_near(
    client: httpx.Client,
    session: str | None,
    key: str,
    route: RouteGeometry,
    geo: GeoMathImpl,
    sample: SamplePoint,
    *,
    reject_indoor: bool = True,
) -> tuple[dict, float] | None:
    """撮像点→ルート沿い ±20..100 m の順に pano を探す。

    返り値は (pano 情報, 撮像点からの沿い距離差)。
    reject_indoor=True（車）のときだけ駅構内 pano を捨てる。徒歩は屋内も通る。
    """
    legs = list(route.legs)
    ranges: list[tuple[float, float]] = []
    start = 0.0
    for leg in legs:
        cumulative = geo.cumulative_distances(leg.points)
        ranges.append((start, start + cumulative[-1]))
        start += cumulative[-1]

    def candidates() -> list[tuple[float, float, float]]:
        out = [(sample.lat, sample.lng, 0.0)]
        for index, (leg_start, leg_end) in enumerate(ranges):
            if not (leg_start - 1e-6 <= sample.distance_m <= leg_end + 1e-6):
                continue
            cumulative = geo.cumulative_distances(legs[index].points)
            length = cumulative[-1]
            local = sample.distance_m - leg_start
            steps = int(FALLBACK_MAX_M // FALLBACK_STEP_M)
            for step in range(1, steps + 1):
                for sign in (-1.0, 1.0):
                    d = local + sign * step * FALLBACK_STEP_M
                    if d < 0.0 or d > length:
                        continue
                    (lat, lng), _heading = geo.point_at_distance(
                        legs[index].points, cumulative, d
                    )
                    out.append((lat, lng, abs(d - local)))
            break
        return out

    for lat, lng, shift in candidates():
        pano = static_pano(client, key, lat, lng)
        if not pano:
            continue
        # 画像が取れない pano（CAoS 等）を選ぶと、その点だけ失敗する。
        if pano_thumb(client, pano["pano"], size=64) is None:
            continue
        if reject_indoor and is_indoor_pano(client, session, key, pano["pano"]):
            continue
        return pano, shift
    return None


def repair_samples(
    samples: list[SamplePoint],
    route: RouteGeometry,
    geo: GeoMathImpl,
    client: httpx.Client,
    session: str | None,
    key: str,
    *,
    reject_indoor: bool,
) -> RepairReport:
    """穴（と車のときは駅構内 pano）を、近傍 pano で置き換える。

    1 点の失敗で全体を止めない。失敗は `RepairReport.errors` に残す。
    """
    report = RepairReport()
    for item in samples:
        if item.status == "ok" and item.pano_id:
            if not reject_indoor:
                continue
            reason_check = "駅構内の pano のため除外"
        elif item.status == "hole":
            reason_check = "google_web で pano が見つからない"
        else:
            continue
        try:
            if item.status == "ok" and not is_indoor_pano(
                client, session, key, item.pano_id or ""
            ):
                continue
            found = outdoor_pano_near(
                client, session, key, route, geo, item, reject_indoor=reject_indoor
            )
        except PanoGuardError as exc:
            report.errors.append(f"seq={item.index}: {exc.describe()}")
            continue
        if found is None:
            if item.status == "ok":
                item.status = "hole"
                item.skip_reason = reason_check
                item.image_url = None
            continue
        pano, shift = found
        item.status = "ok"
        item.pano_id = pano["pano"]
        item.pano_lat = pano.get("lat")
        item.pano_lng = pano.get("lng")
        item.captured_date = pano.get("date")
        where = f"ルート沿い {shift:.0f} m" if shift else "同じ地点"
        item.skip_reason = reason_check + f"（{where}の pano で代替）"
        report.fixed += 1
    return report
