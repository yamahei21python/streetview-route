"""Gemini Decision 1 に「車道はどこまでか」を判定させ、幾何推定と融合する。

古典的手法の失敗は「路肩・枯草・壁を路面と誤認」すること。LLM は意味判断ができる。
LLM は粗い（級）が、幾何は精密で曖昧。级で幾何の候補を選ばせるのが狙い。
"""
from __future__ import annotations

import base64
import copy
import json
import os
import threading
import time
from typing import Any

import httpx

from streetview_route.jobs.road_types import WidthResult

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL = "gemini-decision-1"
DEFAULT_TIMEOUT_S = 90.0
LLM_MAX_RETRIES = 3

# BAN 回避: 同時実行と最小間隔を明示的に制限する（プロセス内）。
_llm_semaphore = threading.BoundedSemaphore(2)
_interval_lock = threading.Lock()
_last_call_at = 0.0
_min_interval_s = 0.6


def configure_rate_limit(*, concurrency: int = 2, min_interval_s: float = 0.6) -> None:
    """監査の並列度に合わせて LLM のレート制限を設定する。"""
    global _llm_semaphore, _min_interval_s
    _llm_semaphore = threading.BoundedSemaphore(max(1, int(concurrency)))
    _min_interval_s = max(0.0, float(min_interval_s))


def _wait_turn() -> None:
    global _last_call_at
    with _interval_lock:
        wait = _last_call_at + _min_interval_s - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call_at = time.monotonic()

# 車道幅の級（m）。路肩は含めない。
CLASS_RANGE: dict[str, tuple[float, float]] = {
    "under_3_5": (2.2, 3.5),
    "3_5_5_5": (3.5, 5.5),
    "5_5_8": (5.5, 8.0),
    "8_12": (8.0, 12.0),
    "over_12": (12.0, 16.0),
}

# 融合パラメータ
OUTLIER_SIGMA = 2.0
OUTLIER_GEOMETRY_CONF_SCALE = 0.5
GEOMETRY_WEIGHT_MIN = 0.15
LLM_WEIGHT_MIN = 0.15
LLM_WEIGHT_SCALE = 0.8
UNCERTAINTY_MIN_RATIO = 0.15
SPREAD_CONF_DIVISOR = 3.0
VLM_ONLY_CONF_SCALE = 0.4

CLASS_LABEL = {
    "under_3_5": "狭(〜3.5)",
    "3_5_5_5": "1車線(3.5-5.5)",
    "5_5_8": "2車線(5.5-8)",
    "8_12": "広(8-12)",
    "over_12": "超広(12〜)",
}

_QUESTIONS = {
    "width_class": {
        "type": "choice",
        "instructions": (
            "Judge the width of the DRIVEABLE CARRIAGEWAY edge to edge, excluding "
            "shoulders, sidewalks, gravel, fields and parking areas. Judge the WHOLE "
            "carriageway in both directions, not only the lane the camera is in. "
            "The camera is {camera_height_m} m above the road and the image spans "
            "{fov_deg} degrees horizontally. Japan: one lane is about 3.0-3.5 m."
        ),
        "criteria": {
            "under_3_5": "Narrower than one lane; a single car barely fits; no centre line.",
            "3_5_5_5": "One lane wide; single car only; no centre line or it is one-way.",
            "5_5_8": "Two lanes, one each way, with a centre line; typical local road.",
            "8_12": "Two lanes plus wide shoulders, a turn lane, or extra width.",
            "over_12": "Three or more lanes, or a wide arterial road.",
        },
    },
    "lanes": {
        "type": "choice",
        "instructions": "How many marked traffic lanes are visible on the carriageway?",
        "criteria": {
            "one": "One lane in total, or a one-way single lane.",
            "two": "Two lanes, one in each direction.",
            "three": "Three lanes.",
            "four_plus": "Four or more lanes.",
            "unknown": "Lane count cannot be judged.",
        },
    },
    "edge_lines": {
        "type": "noul",
        "instructions": (
            "Are solid white edge lines painted on BOTH sides of the carriageway, "
            "marking where the driveable road ends?"
        ),
    },
    "road_visible": {
        "type": "noul",
        "instructions": (
            "Is the road surface ahead clearly visible for at least 10 metres, so that "
            "its left and right boundaries can be traced?"
        ),
    },
    "overhead": {
        "type": "choice",
        "instructions": (
            "What overhead object crosses above the carriageway ahead? Look for wires, "
            "bridges, sign gantries, gates or arches, and low tree branches."
        ),
        "criteria": {
            "none": "Nothing crosses above the road.",
            "wires": "Overhead power or utility wires only.",
            "bridge": "A bridge, overpass or tunnel portal.",
            "gate": "A gate, arch, height barrier or sign gantry.",
            "trees": "Tree branches overhang the road.",
        },
    },
    "clearance": {
        "type": "choice",
        "instructions": (
            "Estimate the vertical clearance under the lowest overhead object above "
            "the carriageway, using the road width and lane markings as scale."
        ),
        "criteria": {
            "over_4_5": "4.5 m or more, or nothing overhead.",
            "3_0_4_5": "Between 3.0 and 4.5 m.",
            "2_3_3_0": "Between 2.3 and 3.0 m.",
            "under_2_3": "Under 2.3 m.",
            "cannot_tell": "No reliable scale reference, or no overhead object visible.",
        },
    },
    "scene": {
        "type": "choice",
        "instructions": (
            "What kind of place is the road area ahead? Judge the near roadway, "
            "not the distant background."
        ),
        "criteria": {
            "uniform": "A plain road section with no junction, parking area or wide opening.",
            "intersection": "A junction or crossing where the paved area widens.",
            "opening": "A parking area, driveway or wide opening beside the road.",
            "cannot_tell": "Not enough view to judge.",
        },
    },
    "edge_marking": {
        "type": "choice",
        "instructions": (
            "What marks the edge of the driveable carriageway on its sides?"
        ),
        "criteria": {
            "both_lines": "Solid white edge lines on both sides.",
            "one_line": "An edge line on one side only.",
            "no_lines": "No edge lines; the road ends at vegetation, gravel or a wall.",
            "curb": "Curbs or gutters mark the edge.",
            "cannot_tell": "Cannot judge.",
        },
    },
    "parked": {
        "type": "noul",
        "instructions": (
            "Are parked vehicles, cones or other objects narrowing the usable width of "
            "the carriageway ahead?"
        ),
    },
}


class VlmError(Exception):
    """LLM 判定の失敗。呼び出し側は幾何推定だけに戻す。"""


def available() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY"))


def ask_road(
    client: httpx.Client,
    image: bytes,
    *,
    camera_height_m: float = 2.5,
    fov_deg: float = 90.0,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Gemini Decision 1 に道路画像を投げ、正規化済み判定を返す。"""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise VlmError("GEMINI_API_KEY が無い")
    questions = copy.deepcopy(_QUESTIONS)
    questions["width_class"]["instructions"] = questions["width_class"][
        "instructions"
    ].format(camera_height_m=camera_height_m, fov_deg=fov_deg)
    body: dict[str, Any] = {
        "model": MODEL,
        "input": [
            {
                "type": "text",
                "text": "Street View image of a road in Japan. Camera is mounted on a car.",
            },
            {
                "type": "image",
                "data": base64.b64encode(image).decode("ascii"),
                "mime_type": "image/jpeg",
                "resolution": "high",
            },
        ],
        "questions": questions,
    }
    response = None
    for attempt in range(LLM_MAX_RETRIES):
        try:
            with _llm_semaphore:
                _wait_turn()
                response = client.post(
                    GEMINI_URL,
                    headers={"x-goog-api-key": key, "content-type": "application/json"},
                    json=body,
                    timeout=timeout_s,
                )
        except httpx.HTTPError as exc:
            if attempt + 1 >= LLM_MAX_RETRIES:
                raise VlmError(f"Gemini へ到達できず: {exc}") from exc
            time.sleep(2**attempt)
            continue
        if response.status_code != 429:
            break
        retry_after = float(response.headers.get("retry-after") or 0.0)
        time.sleep(min(30.0, retry_after or float(2**attempt)))
    assert response is not None
    if response.status_code != 200:
        raise VlmError(f"Gemini が HTTP {response.status_code}: {response.text[:160]}")
    try:
        payload = response.json()
    except json.JSONDecodeError as exc:
        raise VlmError("Gemini 応答が JSON でない") from exc
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        raise VlmError("Gemini 応答に answers が無い")
    return parse_answers(answers)


def _choice(answers: dict, key: str) -> tuple[str, dict, float]:
    item = answers.get(key)
    if not isinstance(item, dict) or "choice" not in item:
        raise VlmError(f"answers.{key}.choice が無い")
    probs = item.get("probabilities") or {}
    return str(item["choice"]), dict(probs), float(item.get("confidence") or 0.0)


def _prob(answers: dict, key: str) -> tuple[bool, float]:
    item = answers.get(key)
    if not isinstance(item, dict) or "noul" not in item:
        raise VlmError(f"answers.{key}.noul が無い")
    return float(item["noul"]) >= 0.5, float(item["noul"])


def _choice_optional(answers: dict, key: str, default: str) -> str:
    item = answers.get(key)
    if not isinstance(item, dict) or "choice" not in item:
        return default
    return str(item["choice"])


def scene_rules(vlm: dict) -> dict:
    """シーン分類から「補正するか」「どの測り方を優先するか」を決める。

    交差点・開口は 8-18m の中央値が広い区間に引っ張られるので補正する。
    一様な道路は補正しない（N13校正で raw の方が正確）。
    """
    scene = vlm.get("scene")
    edge = vlm.get("edge_marking")
    bias = scene in (None, "intersection", "opening")
    if edge == "both_lines":
        prefer = "lines"
    elif edge in ("no_lines", "curb"):
        prefer = "mask"
    else:
        prefer = "median"
    return {"bias": bias, "prefer": prefer}


def parse_answers(answers: dict) -> dict:
    """Decisions の応答を、融合で使う形に正規化する。"""
    width_class, width_probs, width_conf = _choice(answers, "width_class")
    lanes, _, lanes_conf = _choice(answers, "lanes")
    overhead, _, overhead_conf = _choice(answers, "overhead")
    clearance, _, clearance_conf = _choice(answers, "clearance")
    edge_lines, _ = _prob(answers, "edge_lines")
    road_visible, visible_prob = _prob(answers, "road_visible")
    parked, parked_prob = _prob(answers, "parked")
    scene = _choice_optional(answers, "scene", "cannot_tell")
    edge_marking = _choice_optional(answers, "edge_marking", "cannot_tell")
    return {
        "width_class": width_class,
        "width_probabilities": width_probs,
        "lanes": lanes,
        "overhead": overhead,
        "clearance_class": clearance,
        "edge_lines": edge_lines,
        "road_visible": road_visible,
        "parked": parked,
        "parked_probability": round(parked_prob, 2),
        "scene": scene,
        "edge_marking": edge_marking,
        "confidence": round(min(width_conf, lanes_conf, overhead_conf, clearance_conf), 2),
    }


def _expected_width(vlm: dict) -> tuple[float, float]:
    """級の確率分布から幅の期待値と標準偏差を出す。"""
    probs = vlm.get("width_probabilities") or {}
    total = 0.0
    mean = 0.0
    values: list[tuple[float, float]] = []
    for name, probability in probs.items():
        if name not in CLASS_RANGE:
            continue
        low, high = CLASS_RANGE[name]
        centre = (low + high) / 2.0
        try:
            weight = float(probability)
        except (TypeError, ValueError):
            continue
        if weight <= 0:
            continue
        values.append((centre, weight))
        mean += centre * weight
        total += weight
    if total <= 0:
        name = vlm.get("width_class")
        if name in CLASS_RANGE:
            low, high = CLASS_RANGE[name]
            return (low + high) / 2.0, (high - low) / 2.0
        return 0.0, 0.0
    mean /= total
    variance = sum(weight * (centre - mean) ** 2 for centre, weight in values) / total
    return mean, float(variance ** 0.5)


def fuse(width: dict, vlm: dict) -> WidthResult:
    """LLM の幅分布と幾何推定を、信頼度で重み付けして混ぜる。

    幾何は級の外へ飛ぶことがある（路肩の混同）。LLM は粗いが意味判断ができる。
    硬く丸めず、両者の信頼度で加重平均する。
    """
    llm_mean, llm_std = _expected_width(vlm)
    llm_conf = float(vlm.get("confidence") or 0.0)
    geometry = width.get("width_m")
    geometry_conf = float(width.get("confidence") or 0.0)

    result = {**width, "vlm": vlm}
    if llm_mean <= 0.0:
        return result

    if geometry is None:
        return {
            **result,
            "width_m": round(llm_mean, 2),
            "uncertainty_m": round(max(llm_std, UNCERTAINTY_MIN_RATIO * llm_mean), 2),
            "width_class": f"vlm:{vlm.get('width_class')}",
            "confidence": round(VLM_ONLY_CONF_SCALE * llm_conf, 2),
            "method": "vlm_only",
        }

    # 幾何が LLM 分布の外側（2σ 超）なら幾何を割り引く。
    if llm_std > 0 and abs(float(geometry) - llm_mean) > OUTLIER_SIGMA * llm_std:
        geometry_conf *= OUTLIER_GEOMETRY_CONF_SCALE
    weight_geometry = max(GEOMETRY_WEIGHT_MIN, min(1.0, geometry_conf))
    weight_llm = max(LLM_WEIGHT_MIN, min(1.0, llm_conf)) * LLM_WEIGHT_SCALE
    total_weight = weight_geometry + weight_llm
    fused = (float(geometry) * weight_geometry + llm_mean * weight_llm) / total_weight
    uncertainty = max(
        UNCERTAINTY_MIN_RATIO * fused,
        llm_std * (weight_llm / total_weight),
        float(width.get("uncertainty_m") or 0.0) * (weight_geometry / total_weight),
    )
    confidence = max(0.0, min(1.0, 1.0 - uncertainty / max(1.0, fused)))
    # 3系統（前方幾何・nadir・LLM）が食い違うほど自信を落とす。
    nadir = width.get("nadir") or {}
    nadir_width = nadir.get("width_m")
    if nadir_width:
        values = [float(geometry), float(nadir_width), llm_mean]
        spread = max(values) - min(values)
        confidence /= 1.0 + spread / SPREAD_CONF_DIVISOR
    return {
        **result,
        "geometry_width_m": geometry,
        "geometry_uncertainty_m": width.get("uncertainty_m"),
        "llm_width_m": round(llm_mean, 2),
        "llm_spread_m": round(llm_std, 2),
        "width_m": round(fused, 2),
        "uncertainty_m": round(uncertainty, 2),
        "width_class": f"vlm:{vlm.get('width_class')}",
        "confidence": round(confidence, 2),
        "method": "vlm_blend",
    }
