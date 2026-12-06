"""heading（画像の向き）決定。shard と bench が共有する。

失敗を握り潰さない:
- Map Tiles / Gemini の通信・HTTP・JSON 失敗は例外で知らせる。
- 呼び出し側は「リンク失敗 → Gemini のみ」「Gemini 失敗 → 画像ヒューリスティック」
  と段階的に落とし、どの段で落ちたかを `HeadingChoice.error` に残す。
"""
from __future__ import annotations

import base64
import io
import os

import httpx

try:
    import numpy as np
    from PIL import Image
except ImportError:  # pragma: no cover - free extra 未導入のローカル用
    np = None
    Image = None

from streetview_route.domain.geo import GeoMathImpl
from streetview_route.domain.types import RouteGeometry, SamplePoint

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)

# 道路らしさ: 下中央の低エッジ・低彩度 + 上中央の明るさ。
SCORE_CROP = (0.25, 0.55, 0.75, 0.95)  # left, top, right, bottom
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
TILE_METADATA_URL = "https://tile.googleapis.com/v1/streetview/metadata"

# Gemini の確信がこれ未満なら進行方向へ戻す（ヒューリスティックは壁を拾う）。
MIN_CHOICE_CONFIDENCE = 0.20
# 取得後に「道路を向いている」と認める確率。下回れば撮り直す。
REAIM_MIN_PROBABILITY = 0.5
REAIM_MAX_CANDIDATES = 5


class HeadingError(RuntimeError):
    """heading 決定の失敗。原因の種類は message に残す。"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LinkHeadingError(HeadingError):
    """Map Tiles の links が取れない。"""


class GeminiError(HeadingError):
    """Gemini Decisions API が失敗した。"""


class HeadingChoice:
    """heading の決定結果。error は「どの段で失敗したか」を残す。"""

    __slots__ = ("yaw", "score", "source", "error")

    def __init__(self, yaw: int, score: float, source: str, error: str | None = None) -> None:
        self.yaw = yaw
        self.score = score
        self.source = source
        self.error = error


# この角度以内のリンクだけ「道なり」として採用する。外れたら路線の方位を使う
# （パノラマは 360 度なので、リンクが側道しか無くても前方は描ける）。
FORWARD_SNAP_DEG = 45.0
# これ以上なら道路を向いているとみなす（Gemini の確率）。
ROAD_MIN_PROBABILITY = 0.5


# ---------------------------------------------------------------- links


def link_headings(
    client: httpx.Client,
    session: str | None,
    key: str,
    pano: str,
) -> list[tuple[int, str]]:
    """Map Tiles API の links（道路接続）を heading 付きで返す。

    transport/HTTP/JSON の失敗は LinkHeadingError。空リストは「リンクが無い pano」。
    """
    if not session:
        raise LinkHeadingError("Tile session が無い")
    try:
        response = client.get(
            TILE_METADATA_URL,
            params={"session": session, "key": key, "panoId": pano},
            timeout=30,
        )
    except httpx.HTTPError as exc:
        raise LinkHeadingError(f"links へ到達できず（pano={pano}）: {exc}") from exc
    if response.status_code != 200:
        raise LinkHeadingError(
            f"links が HTTP {response.status_code}（pano={pano}）",
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise LinkHeadingError(f"links 応答が JSON でない（pano={pano}）") from exc
    if not isinstance(payload, dict):
        raise LinkHeadingError(f"links 応答が object でない（pano={pano}）")
    links = payload.get("links") or []
    if not isinstance(links, list):
        raise LinkHeadingError(f"links が配列でない（pano={pano}）")
    out: list[tuple[int, str]] = []
    for link in links:
        try:
            yaw = int(round(float(link["heading"]))) % 360
        except (KeyError, TypeError, ValueError):
            continue
        out.append((yaw, str(link.get("panoId") or "")))
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------- Gemini


def _gemini_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY")


def _gemini_answer(client: httpx.Client, body: dict, question: str) -> dict:
    key = _gemini_key()
    if not key:
        raise GeminiError("GEMINI_API_KEY が無い")
    try:
        response = client.post(
            GEMINI_URL,
            headers={"x-goog-api-key": key, "content-type": "application/json"},
            json=body,
            timeout=90,
        )
    except httpx.HTTPError as exc:
        raise GeminiError(f"Gemini へ到達できず: {exc}") from exc
    if response.status_code != 200:
        raise GeminiError(
            f"Gemini が HTTP {response.status_code}: {response.text[:160]}",
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise GeminiError("Gemini 応答が JSON でない") from exc
    try:
        answer = payload["answers"][question]
    except (KeyError, TypeError) as exc:
        raise GeminiError(f"Gemini 応答に answers.{question} が無い") from exc
    if not isinstance(answer, dict):
        raise GeminiError(f"Gemini の answers.{question} が object でない")
    return answer


def road_probability_bytes(client: httpx.Client, content: bytes) -> float:
    """取得済み画像が「道路を向いている」確率。失敗は GeminiError。"""
    if not _gemini_key():
        raise GeminiError("GEMINI_API_KEY が無い")
    data = base64.b64encode(content).decode("ascii")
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
    answer = _gemini_answer(client, body, "road")
    try:
        return float(answer["noul"])
    except (KeyError, TypeError, ValueError) as exc:
        raise GeminiError("Gemini 応答に road.noul が無い") from exc


def gemini_road_probability(client: httpx.Client, image_url: str) -> float:
    """1 枚の画像が「道路を向いている」確率。失敗は GeminiError。"""
    try:
        response = client.get(image_url, headers={"User-Agent": UA}, timeout=30)
    except httpx.HTTPError as exc:
        raise GeminiError(f"候補画像を取得できない: {exc}") from exc
    if response.status_code != 200:
        raise GeminiError(f"候補画像が HTTP {response.status_code}")
    return road_probability_bytes(client, response.content)


def gemini_choice(
    client: httpx.Client, sample: SamplePoint, candidates: list[int], forward: float
) -> tuple[int, float]:
    """Gemini Decisions API で「道路の先」を選ぶ。失敗は GeminiError。"""
    if not sample.image_url:
        raise GeminiError("候補画像の URL が無い")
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
        except httpx.HTTPError as exc:
            raise GeminiError(f"候補画像を取得できない（yaw={yaw}）: {exc}") from exc
        if response.status_code != 200:
            continue
        loaded.append(yaw)
        inputs.append({"type": "text", "text": f"Candidate yaw_{yaw}:\n"})
        inputs.append(
            {
                "type": "image",
                "data": base64.b64encode(response.content).decode("ascii"),
                "mime_type": "image/jpeg",
                "resolution": "low",
            }
        )
    if len(loaded) < 2:
        raise GeminiError(f"候補画像が 2 枚未満（{len(loaded)}）")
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
    answer = _gemini_answer(client, body, "road")
    probabilities = answer.get("probabilities") or {}
    if not isinstance(probabilities, dict):
        raise GeminiError("Gemini の probabilities が object でない")
    scored = [(yaw, float(probabilities.get(f"yaw_{yaw}", 0.0))) for yaw in loaded]
    max_p = max(p for _yaw, p in scored)
    if max_p <= 0.0:
        raise GeminiError("Gemini が全候補に 0 を返した")
    # 壁を避けるため最大確率の 50% 以上だけを残し、forward に近い方を使う。
    eligible = [(yaw, p) for yaw, p in scored if p >= max_p * 0.5]
    return min(eligible, key=lambda item: abs((item[0] - forward + 180) % 360 - 180))


# ---------------------------------------------------------------- heuristic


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


def road_score(content: bytes) -> float | None:
    """道路らしさ。低いほど道路（下中央が滑らか・低彩度、上中央が明るい）。"""
    if np is None or Image is None:
        return None
    try:
        image = Image.open(io.BytesIO(content)).convert("RGB").resize((256, 256))
    except Exception as exc:  # noqa: BLE001 - デコード失敗は画像の異常
        raise HeadingError(f"画像をデコードできない: {exc}") from exc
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


def route_forward_heading(
    route: RouteGeometry, sample: SamplePoint, ahead: float = 30.0
) -> float:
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
    except ValueError as exc:
        raise HeadingError(f"ルート上の点を取れない: {exc}") from exc
    if next_point == (sample.lat, sample.lng):
        return sample.heading_deg
    return geo.bearing_deg((sample.lat, sample.lng), next_point)


# ---------------------------------------------------------------- 統合


def choose_link_heading(
    client: httpx.Client,
    sample: SamplePoint,
    links: list[tuple[int, str]],
    forward: float,
) -> HeadingChoice:
    """リンク候補の画像を Gemini で採点し、道路らしい向きを選ぶ。

    Gemini が使えなければ forward に最も近いリンク（決定論的）へ落とし、
    その理由を error に残す。
    """
    scored: list[tuple[int, float]] = []
    errors: list[str] = []
    for yaw, _pano in links:
        try:
            probability = gemini_road_probability(
                client, yaw_url(sample.image_url or "", yaw, size=256)
            )
        except GeminiError as exc:
            errors.append(str(exc))
            continue
        scored.append((yaw, probability))
    def gap_of(yaw: int) -> float:
        return abs((yaw - forward + 180) % 360 - 180)

    if not scored:
        closest = min(links, key=lambda item: gap_of(item[0]))[0]
        if gap_of(closest) <= FORWARD_SNAP_DEG:
            return HeadingChoice(closest, 1.0, "link", "; ".join(errors) or "Gemini 無効")
        return HeadingChoice(
            int(round(forward)) % 360, 1.0, "route", "; ".join(errors) or "リンクが前方に無い"
        )
    # 前方 45 度以内のリンクだけを候補にする。直進路では前後どちらも「道路」に見え、
    # 交差点では側道リンクしか無いことがある。その場合は路線の方位をそのまま使う。
    forward_side = [item for item in scored if gap_of(item[0]) <= FORWARD_SNAP_DEG]
    road_like = [item for item in forward_side if item[1] >= ROAD_MIN_PROBABILITY]
    pool = road_like or forward_side
    if not pool:
        return HeadingChoice(
            int(round(forward)) % 360, 1.0, "route", "; ".join(errors) or "前方にリンクが無い"
        )
    best_yaw, best_p = min(pool, key=lambda item: gap_of(item[0]))
    return HeadingChoice(best_yaw, best_p, "link", "; ".join(errors) or None)


def choose_heading(
    client: httpx.Client, sample: SamplePoint, forward: float | None = None
) -> HeadingChoice:
    """道路向きを返す。Gemini → 画像ヒューリスティック → forward の順。"""
    base = int(round(sample.heading_deg)) % 360
    forward = int(round(forward if forward is not None else base)) % 360
    if not sample.image_url:
        return HeadingChoice(forward, 0.0, "forward", "画像 URL が無い")
    candidates = list(dict.fromkeys([forward] + list(range(0, 360, 45))))
    try:
        yaw, confidence = gemini_choice(client, sample, candidates, forward)
        if confidence >= MIN_CHOICE_CONFIDENCE:
            return HeadingChoice(yaw, confidence, "gemini")
        return HeadingChoice(forward, confidence, "forward", "Gemini の確信が低い")
    except GeminiError as exc:
        gemini_error = str(exc)
    if np is None or Image is None:
        return HeadingChoice(base, 0.0, "forward", f"{gemini_error}; 画像判定が無効")
    best_yaw, best_score = forward, float("inf")
    heuristic_errors: list[str] = []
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
        except (httpx.HTTPError, HeadingError) as exc:
            heuristic_errors.append(f"yaw={yaw}: {exc}")
            continue
        if score is not None and score < best_score:
            best_yaw, best_score = yaw, score
    if best_score == float("inf"):
        error = "; ".join([gemini_error, *heuristic_errors])
        return HeadingChoice(forward, 0.0, "forward", error)
    error = "; ".join([gemini_error, *heuristic_errors]) or None
    return HeadingChoice(best_yaw, best_score, "heuristic", error)


# ---------------------------------------------------------------- 撮り直し


def reaim_candidates(
    primary_yaw: int,
    link_yaws: Sequence[int],
    forward: float,
    *,
    limit: int = REAIM_MAX_CANDIDATES,
) -> list[int]:
    """壁を向いた画像の撮り直し候補。リンクと前後±45/90/135 を forward 順に。"""
    pool = [int(round(yaw)) % 360 for yaw in link_yaws]
    for delta in (45, -45, 90, -90, 135, -135):
        pool.append(int(round(forward + delta)) % 360)
    primary = int(round(primary_yaw)) % 360
    unique = [yaw for yaw in dict.fromkeys(pool) if yaw != primary]
    unique.sort(key=lambda yaw: abs((yaw - forward + 180) % 360 - 180))
    return unique[: max(0, limit)]


def check_heading(suspect: bool, final_score: float | None) -> str:
    """取得画像の向きの信頼度。suspect は route フォールバック等の疑わしい経路。"""
    if not suspect:
        return "ok"
    if final_score is None:
        return "unverified"
    return "ok" if final_score >= REAIM_MIN_PROBABILITY else "low"


def choose_reaim(
    primary_yaw: int,
    primary_score: float,
    scored: Sequence[tuple[int, float]],
    *,
    min_probability: float = REAIM_MIN_PROBABILITY,
) -> int:
    """候補のうち最初に閾値を超えた yaw。無ければ最良、改善なしなら primary。"""
    primary = int(round(primary_yaw)) % 360
    if primary_score >= min_probability:
        return primary
    best_yaw, best_score = primary, primary_score
    for yaw, score in scored:
        yaw = int(round(yaw)) % 360
        if yaw == primary:
            continue
        if score >= min_probability:
            return yaw
        if score > best_score:
            best_yaw, best_score = yaw, score
    return best_yaw
