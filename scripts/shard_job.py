#!/usr/bin/env python3
"""GitHub Actions shard job: 担当点だけ probe → 画像GET（並列）→ R2 保存。"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import httpx

try:
    import numpy as np
    from PIL import Image
    import io
except ImportError:  # pragma: no cover - free extra 未導入のローカル用
    np = None
    Image = None

from svr.core.geo import GeoMathImpl
from svr.core.types import (
    DensityConfig,
    ImageParams,
    LegGeometry,
    RouteGeometry,
    SamplePoint,
)

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out" / "ci"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
WORKERS = 8
# 道路らしさ: 下中央の低エッジ・低彩度 + 上中央の明るさ。
SCORE_CROP = (0.25, 0.55, 0.75, 0.95)  # left, top, right, bottom


def load_plan_cli():
    path = ROOT / "scripts" / "plan.py"
    spec = importlib.util.spec_from_file_location("svr_plan_cli", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def route_from_payload(payload: dict) -> RouteGeometry:
    legs = []
    for leg in payload["legs"]:
        legs.append(
            LegGeometry(
                points=tuple(tuple(p) for p in leg["points"]),
                distance_m=float(leg["distance_m"]),
                maneuver_points=tuple(tuple(p) for p in leg.get("maneuver_points", [])),
            )
        )
    return RouteGeometry(
        legs=tuple(legs),
        travel_mode=str(payload.get("travel_mode") or ""),
        total_distance_m=float(payload.get("total_distance_m") or 0.0),
        traffic_model=str(payload.get("traffic_model") or ""),
    )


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


def link_headings(
    client: httpx.Client,
    session: str | None,
    key: str,
    pano: str,
) -> list[tuple[int, str]]:
    """Map Tiles API の links（道路接続）を heading 付きで返す。"""
    if not session:
        return []
    try:
        response = client.get(
            "https://tile.googleapis.com/v1/streetview/metadata",
            params={"session": session, "key": key, "panoId": pano},
            timeout=30,
        )
        if response.status_code != 200:
            return []
        links = response.json().get("links") or []
    except Exception:
        return []
    out: list[tuple[int, str]] = []
    for link in links:
        try:
            yaw = int(round(float(link["heading"]))) % 360
        except (KeyError, TypeError, ValueError):
            continue
        out.append((yaw, str(link.get("panoId") or "")))
    return list(dict.fromkeys(out))


def gemini_road_probability(client: httpx.Client, image_url: str) -> float | None:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    try:
        response = client.get(image_url, headers={"User-Agent": UA}, timeout=30)
        if response.status_code != 200:
            return None
        data = base64.b64encode(response.content).decode("ascii")
    except Exception:
        return None
    body = {
        "model": "gemini-decision-1",
        "input": [
            {"type": "text", "text": "Street View candidate."},
            {
                "type": "image",
                "data": data,
                "mime_type": "image/jpeg",
                "resolution": "low",
            },
        ],
        "questions": {
            "road": {
                "type": "noul",
                "instructions": (
                    "Does this image face straight down a road, with the roadway "
                    "centered ahead? False for walls, buildings, hedges, or side views."
                ),
            }
        },
    }
    try:
        response = httpx.post(
            "https://generativelanguage.googleapis.com/v1beta/decisions",
            headers={"x-goog-api-key": key, "content-type": "application/json"},
            json=body,
            timeout=60,
        )
        if response.status_code != 200:
            return None
        return float(response.json()["answers"]["road"]["noul"])
    except Exception:
        return None


def choose_link_heading(
    client: httpx.Client,
    sample: SamplePoint,
    links: list[tuple[int, str]],
    forward: float,
) -> tuple[int, float]:
    """リンク候補の画像を Gemini noul で採点し、道路らしい向きを選ぶ。"""
    scored: list[tuple[int, float]] = []
    for yaw, _pano in links:
        probability = gemini_road_probability(client, yaw_url(sample.image_url or "", yaw, size=256))
        if probability is not None:
            scored.append((yaw, probability))
    if not scored:
        return min(
            links,
            key=lambda item: abs((item[0] - forward + 180) % 360 - 180),
        )[0], 1.0
    max_p = max(p for _yaw, p in scored)
    eligible = [(yaw, p) for yaw, p in scored if p >= max_p - 1e-6]
    # 最高確率が同点なら forward に近い方。
    best_yaw, best_p = min(
        eligible,
        key=lambda item: abs((item[0] - forward + 180) % 360 - 180),
    )
    return best_yaw, best_p


def route_forward_heading(route: RouteGeometry, sample: SamplePoint, ahead: float = 30.0) -> float:
    """サンプル地点から 30m 先への方位（交差点でも進行方向を向く）。"""
    geo = GeoMathImpl()
    points: list[tuple[float, float]] = []
    cumulative: list[float] = []
    for leg in route.legs:
        pts = [tuple(p) for p in leg.points]
        cum = geo.cumulative_distances(pts)
        offset = cumulative[-1] if cumulative else 0.0
        if points and points[-1] == pts[0]:
            pts = pts[1:]
            cum = cum[1:]
        points.extend(pts)
        cumulative.extend([offset + d for d in cum])
    if len(points) < 2:
        return sample.heading_deg
    distance = min(max(sample.distance_m, 0.0), cumulative[-1])
    target = min(distance + ahead, cumulative[-1])
    try:
        next_point, _ = geo.point_at_distance(points, cumulative, target)
        if next_point == (sample.lat, sample.lng):
            return sample.heading_deg
        return geo.bearing_deg((sample.lat, sample.lng), next_point)
    except ValueError:
        return sample.heading_deg


def yaw_url(url: str, yaw: int, size: int | None = None) -> str:
    import re

    yaw = int(round(yaw)) % 360
    if size is not None:
        url = re.sub(r"-w\d+-h\d+", f"-w{size}-h{size}", url, count=1)
        url = re.sub(r"w=\d+", f"w={size}", url, count=1)
        url = re.sub(r"h=\d+", f"h={size}", url, count=1)
    if "-ya" in url:
        return re.sub(r"-ya\d+", f"-ya{yaw}", url, count=1)
    if "yaw=" in url:
        return re.sub(r"yaw=\d+", f"yaw={yaw}", url, count=1)
    return url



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
            headers={"User-Agent": UA},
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
    sky = sky_ratio(content)
    return sky is None or sky < INDOOR_SKY_MAX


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


def road_score(content: bytes) -> float | None:
    """道路らしさ。低いほど道路（下中央が滑らか・低彩度、上中央が明るい）。"""
    if np is None or Image is None:
        return None
    try:
        image = Image.open(io.BytesIO(content)).convert("RGB").resize((256, 256))
    except Exception:
        return None
    arr = np.asarray(image).astype(np.float32) / 255.0
    h, w, _ = arr.shape
    left, top, right, bottom = SCORE_CROP
    crop = arr[int(h * top) : int(h * bottom), int(w * left) : int(w * right)]
    gray = crop.mean(axis=2)
    gx = np.abs(np.diff(gray, axis=1)).mean()
    gy = np.abs(np.diff(gray, axis=0)).mean()
    sat = (crop.max(axis=2) - crop.min(axis=2)).mean()
    upper = arr[: int(h * 0.25), int(w * left) : int(w * right)].mean()
    return float(-(gx + gy) * 100.0 - sat * 20.0 + upper * 5.0)


def gemini_choice(
    client: httpx.Client, sample: SamplePoint, candidates: list[int], forward: float
) -> tuple[int, float] | None:
    """Gemini Decisions API で「道路の先」を選ぶ。失敗時 None。"""
    key = os.environ.get("GEMINI_API_KEY")
    if not key or not sample.image_url:
        return None
    inputs = [
        {
            "type": "text",
            "text": (
                "Candidate Street View images. The route proceeds toward bearing "
                f"{forward:.0f} degrees (compass). Choose the image facing forward "
                "along the route toward that direction, following the road ahead. "
                "Avoid walls, buildings, hedges, and side streets.\n"
            ),
        }
    ]
    loaded: list[int] = []
    for yaw in candidates:
        try:
            response = client.get(
                yaw_url(sample.image_url, yaw, size=256),
                headers={"User-Agent": UA},
                timeout=30,
            )
            if response.status_code != 200:
                continue
            data = base64.b64encode(response.content).decode("ascii")
        except Exception:
            continue
        loaded.append(yaw)
        inputs.append({"type": "text", "text": f"Candidate yaw_{yaw}:\n"})
        inputs.append(
            {
                "type": "image",
                "data": data,
                "mime_type": "image/jpeg",
                "resolution": "low",
            }
        )
    if len(loaded) < 2:
        return None
    criteria = {f"yaw_{yaw}": "Faces straight down the roadway." for yaw in loaded}
    body = {
        "model": "gemini-decision-1",
        "input": inputs,
        "questions": {
            "road": {
                "type": "choice",
                "instructions": (
                    "Which candidate image is facing straight down the street "
                    "with the roadway centered ahead?"
                ),
                "criteria": criteria,
            }
        },
    }
    try:
        response = httpx.post(
            "https://generativelanguage.googleapis.com/v1beta/decisions",
            headers={"x-goog-api-key": key, "content-type": "application/json"},
            json=body,
            timeout=90,
        )
        if response.status_code != 200:
            print(f"gemini http {response.status_code}: {response.text[:160]}", flush=True)
            return None
        answer = response.json()["answers"]["road"]
        probabilities = answer.get("probabilities") or {}
        scored = [(yaw, float(probabilities.get(f"yaw_{yaw}", 0.0))) for yaw in loaded]
        if not scored:
            return None
        max_p = max(p for _yaw, p in scored)
        if max_p <= 0.0:
            return None
        # 道路候補のうち、進行方向（forward）に最も近いものを選ぶ。
        # 壁を避けるため、最大確率の 50% 以上だけを候補に残す。
        eligible = [(yaw, p) for yaw, p in scored if p >= max_p * 0.5]
        best_yaw, best_conf = min(
            eligible,
            key=lambda item: abs((item[0] - forward + 180) % 360 - 180),
        )
        return best_yaw, best_conf
    except Exception as exc:  # noqa: BLE001
        print(f"gemini error: {type(exc).__name__}: {exc}", flush=True)
        return None


def choose_heading(
    client: httpx.Client, sample: SamplePoint, forward: float | None = None
) -> tuple[int, float]:
    """道路向きを返す。Gemini 優先、失敗時は画像ヒューリスティック。"""
    base = int(round(sample.heading_deg)) % 360
    forward = int(round(forward if forward is not None else base)) % 360
    if not sample.image_url:
        return forward, 0.0
    # 道路は 90° 以上ずれることがあるため、45° 刻みで全球を探索。
    candidates = list(dict.fromkeys([forward] + list(range(0, 360, 45))))
    gemini = gemini_choice(client, sample, candidates, forward)
    if gemini is not None:
        yaw, confidence = gemini
        # 低確信なら進行方向（forward）に戻す。ヒューリスティックは壁を拾うことがある。
        return (yaw, confidence) if confidence >= 0.20 else (forward, confidence)
    if np is None or Image is None:
        return base, 0.0
    best_yaw, best_score = forward, float("inf")
    for yaw in candidates:
        try:
            response = client.get(
                yaw_url(sample.image_url, yaw, size=256),
                headers={"User-Agent": UA},
                timeout=30,
            )
            if response.status_code != 200:
                continue
            score = road_score(response.content[:400_000])
        except Exception:
            continue
        if score is not None and score < best_score:
            best_yaw, best_score = yaw, score
    return best_yaw, best_score


def store_image(client: httpx.Client, store_url: str, token: str, run_id: str, item: dict) -> dict:
    payload = {
        "run": run_id,
        "kind": "image",
        "seq": item["seq"],
        "b64": item["b64"],
    }
    response = client.post(
        store_url,
        json=payload,
        headers={"X-Store-Token": token},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def main() -> int:
    samples_path = Path(os.environ.get("SAMPLES_JSON", str(OUT_DIR / "samples.json")))
    run_id = os.environ["RUN_ID"]
    store_url = os.environ["STORE_URL"]
    store_token = os.environ["STORE_TOKEN"]
    shard = int(os.environ["SHARD_INDEX"])
    shards = int(os.environ["SHARD_COUNT"])

    data = json.loads(samples_path.read_text(encoding="utf-8"))
    route = route_from_payload(data["route"])
    all_samples = [SamplePoint(**row) for row in data["samples"]]
    assigned = [s for s in all_samples if s.index % shards == shard]
    params = ImageParams(**data["image_params"])
    _density = DensityConfig(**data.get("density", {}))

    tile_session = create_tile_session(httpx.Client(), os.environ["SVR_SERVER_KEY"])

    plan_cli = load_plan_cli()
    planner, _guard, source = plan_cli._wire(
        plan_cli.load_config(ROOT / "config.yaml"),
        out_dir=OUT_DIR,
        provider="google_web",
    )
    try:
        planner._route = route
        planner.probe_samples(assigned, params, probe_cache=False)
        with httpx.Client() as fix_client:
            fixed = repair_samples(
                assigned,
                route,
                GeoMathImpl(),
                fix_client,
                tile_session,
                os.environ["SVR_SERVER_KEY"],
                reject_indoor=route.travel_mode == "DRIVE",
            )
        if fixed:
            print(f"shard={shard}/{shards} repaired={fixed}", flush=True)
        planner.mark_duplicates(assigned)
        planner.attach_image_urls(assigned)
    finally:
        closer = getattr(source, "close", None)
        if callable(closer):
            closer()

    targets = [s for s in assigned if s.status == "ok" and s.image_url]
    print(f"shard={shard}/{shards} assigned={len(assigned)} ok={len(targets)}", flush=True)

    def fetch(item: SamplePoint) -> dict:
        client = httpx.Client()
        try:
            forward = route_forward_heading(route, item)
            links = link_headings(
                client,
                tile_session,
                os.environ["SVR_SERVER_KEY"],
                item.pano_id or "",
            )
            if links:
                chosen, score = choose_link_heading(client, item, links, forward)
            else:
                chosen, score = choose_heading(client, item, forward)
            if chosen != int(round(item.heading_deg)) % 360:
                print(
                    f"heading seq={item.index} {item.heading_deg:.1f} -> {chosen}"
                    f" forward={forward:.0f} source={'link' if links else 'gemini'}"
                    f" score={score:.1f}",
                    flush=True,
                )
                item.heading_deg = float(chosen)
                item.image_url = yaw_url(item.image_url, chosen)
        finally:
            client.close()
        row = {
            "seq": item.index,
            "pano_id": item.pano_id,
            "captured_date": item.captured_date,
            "lat": item.lat,
            "lng": item.lng,
            "heading_deg": item.heading_deg,
            "file": f"images/{item.index:04d}.jpg",
            "bytes": 0,
            "status": "failed",
            "error": None,
        }
        try:
            response = httpx.get(
                item.image_url, headers={"User-Agent": UA}, timeout=60
            )
            if response.status_code != 200:
                row["error"] = f"HTTP {response.status_code}"
                return row
            ctype = response.headers.get("content-type", "")
            if ctype and not ctype.lower().startswith("image/"):
                row["error"] = f"content-type: {ctype}"
                return row
            body = response.content
            if not body:
                row["error"] = "空 body"
                return row
            with httpx.Client() as store_client:
                stored = store_image(
                    store_client,
                    store_url,
                    store_token,
                    run_id,
                    {"seq": item.index, "b64": base64.b64encode(body).decode("ascii")},
                )
            row.update(
                bytes=len(body),
                status="saved",
                r2_key=stored["r2_key"],
                r2_url=stored["r2_url"],
            )
            return row
        except Exception as exc:  # noqa: BLE001
            row["error"] = f"{type(exc).__name__}: {exc}"
            return row

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        items = list(pool.map(fetch, targets))

    fragment = {
        "shard": shard,
        "shards": shards,
        "items": items,
        "holes": [
            {"seq": s.index, "reason": s.skip_reason}
            for s in assigned
            if s.status == "hole"
        ],
    }
    out = OUT_DIR / f"fragment-{shard}.json"
    out.write_text(json.dumps(fragment, ensure_ascii=False), encoding="utf-8")
    saved = sum(1 for row in items if row["status"] == "saved")
    print(f"shard={shard} saved={saved} failed={len(items) - saved}", flush=True)
    for row in items:
        if row["status"] != "saved":
            print(
                f"shard={shard} fail seq={row['seq']} pano={row['pano_id']}"
                f" error={row['error']}",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
