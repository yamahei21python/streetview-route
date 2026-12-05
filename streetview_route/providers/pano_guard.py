"""pano の健全性（駅構内・地下の除外と近傍 pano への補修）。

Google の `source=outdoor` は駅ホームの pano を弾けない。車で撮るのに電車内の
画像が混ざるのを防ぐ。GHA の shard と、ローカルの fetch の両方が使う。
"""
from __future__ import annotations

import base64
import os

import httpx

try:
    import numpy as np
    from PIL import Image
    import io
except ImportError:  # pragma: no cover - 無料 extra 未導入のローカル用
    np = None
    Image = None

from streetview_route.domain.geo import GeoMathImpl
from streetview_route.domain.types import RouteGeometry, SamplePoint

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------- pano の健全性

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


def tile_metadata(
    client: httpx.Client,
    session: str | None,
    key: str,
    *,
    pano: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
) -> dict | None:
    if not session:
        return None
    params: dict[str, object] = {"session": session, "key": key}
    if pano:
        params["panoId"] = pano
    elif lat is not None and lng is not None:
        params["lat"] = lat
        params["lng"] = lng
    else:
        return None
    try:
        response = client.get(
            "https://tile.googleapis.com/v1/streetview/metadata",
            params=params,
            timeout=30,
        )
        if response.status_code != 200:
            return None
        return response.json()
    except Exception:
        return None


def create_tile_session(client: httpx.Client, key: str) -> str | None:
    try:
        response = client.post(
            "https://tile.googleapis.com/v1/createSession",
            params={"key": key},
            json={"mapType": "streetview", "language": "ja", "region": "JP"},
            timeout=30,
        )
        if response.status_code == 200:
            return response.json().get("session")
    except Exception:
        return None
    return None


def pano_admin_types(meta: dict | None) -> set[str]:
    if not meta:
        return set()
    return {
        str(kind)
        for component in meta.get("addressComponents") or []
        for kind in component.get("types") or []
    }


def pano_thumb(client: httpx.Client, pano: str, *, size: int = 256, yaw: int = 0) -> bytes | None:
    try:
        response = client.get(
            "https://streetviewpixels-pa.clients6.google.com/v1/thumbnail",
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
        if response.status_code != 200:
            return None
        return response.content
    except Exception:
        return None


def sky_ratio(content: bytes | None) -> float | None:
    """画像上部の「空」の割合。屋内・地下はほぼ 0、路上は 0.4〜0.7。"""
    if not content or np is None or Image is None:
        return None
    try:
        image = Image.open(io.BytesIO(content)).convert("RGB")
        array = np.asarray(image, dtype=np.float32) / 255.0
    except Exception:
        return None
    top = array[: max(1, int(array.shape[0] * 0.35))]
    brightest = top.max(axis=2)
    chroma = top.max(axis=2) - top.min(axis=2)
    bright = top.mean(axis=2)
    return float(((bright > 0.6) & (chroma < 0.28)).mean())


# 駅の addressComponents だけでは路上 pano も該当する（実測: 千駄木駅前の道路）。
# 空が写っていないときだけ「駅構内・地下」と判定する。
INDOOR_SKY_MAX = 0.10


def gemini_indoor_probability(client: httpx.Client, content: bytes | None) -> float | None:
    """画像が屋内（駅構内・地下・建物内）かどうかの確率。"""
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
        response = httpx.post(
            "https://generativelanguage.googleapis.com/v1beta/decisions",
            headers={"x-goog-api-key": gemini_key, "content-type": "application/json"},
            json=body,
            timeout=60,
        )
        if response.status_code != 200:
            return None
        return float(response.json()["answers"]["indoor"]["noul"])
    except Exception:
        return None


def is_indoor_pano(
    client: httpx.Client, session: str | None, key: str, pano: str
) -> bool:
    """駅施設の type が付く pano だけ、画像で屋内かどうかを確かめる。

    駅前の路上 pano にも subway_station が付く（実測）ため、type だけで捨てない。
    駅構内は天井が明るく「空」に見えることがあるので、空の割合では判定しない
    （実測: ホームの白い天井で sky=0.64）。Gemini が使えなければ保守的に屋内扱い。
    """
    meta = tile_metadata(client, session, key, pano=pano)
    if not (pano_admin_types(meta) & INDOOR_TYPES):
        return False
    content = pano_thumb(client, pano, size=512)
    probability = gemini_indoor_probability(client, content)
    if probability is not None:
        return probability >= 0.5
    # Gemini が無い / 失敗したときは保守的に屋内扱い。
    # 空の割合では区別できない（実測: 駅ホームの白い天井 sky=0.64、
    # 駅前の道路 sky=0.48）。駅前の道路を1枚落とす方が、電車内の画像よりまし。
    return True


def static_pano(client: httpx.Client, key: str, lat: float, lng: float) -> dict | None:
    """無料の Street View metadata で最寄り pano を引く（google_web 失敗時の保険）。"""
    try:
        response = client.get(
            "https://maps.googleapis.com/maps/api/streetview/metadata",
            params={
                "location": f"{lat:.7f},{lng:.7f}",
                "radius": 50,
                "source": "outdoor",
                "key": key,
            },
            timeout=30,
        )
        if response.status_code != 200:
            return None
        data = response.json()
        if data.get("status") != "OK" or not data.get("pano_id"):
            return None
        location = data.get("location") or {}
        return {
            "pano": str(data["pano_id"]),
            "lat": location.get("lat"),
            "lng": location.get("lng"),
            "date": data.get("date"),
        }
    except Exception:
        return None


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

    def candidates() -> list[tuple[float, float]]:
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
        # CAoS... のユーザー投稿 pano は thumbnail が HTTP 400 を返す（実測）。
        # 画像が取れない pano を選ぶと、その点だけ失敗するので必ず確かめる。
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
) -> int:
    """穴（と車のときは駅構内 pano）を、近傍 pano で置き換える。

    google_web の probe は駅ホームの pano を返すことがあり、車でそのまま取得すると
    電車内の写真になる。車のときだけ屋内を探し直す（徒歩は屋内もあり得る）。
    """
    fixed = 0
    for item in samples:
        if item.status == "ok" and item.pano_id:
            if not reject_indoor:
                continue
            if not is_indoor_pano(client, session, key, item.pano_id):
                continue
            reason = "駅構内の pano のため除外"
        elif item.status == "hole":
            reason = "google_web で pano が見つからない"
        else:
            continue
        found = outdoor_pano_near(
            client, session, key, route, geo, item, reject_indoor=reject_indoor
        )
        if found is None:
            if item.status == "ok":
                item.status = "hole"
                item.skip_reason = reason
                item.image_url = None
            continue
        pano, shift = found
        item.status = "ok"
        item.pano_id = pano["pano"]
        item.pano_lat = pano.get("lat")
        item.pano_lng = pano.get("lng")
        item.captured_date = pano.get("date")
        where = f"ルート沿い {shift:.0f} m" if shift else "同じ地点"
        item.skip_reason = reason + f"（{where}の pano で代替）"
        fixed += 1
    return fixed


