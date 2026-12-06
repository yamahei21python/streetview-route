"""推定した幅・頭上クリアランスから、車両が通れるかを判定する。

幅は N13 校正で ±1.2m（狭道）。断定せず、余裕を見て 3 値で返す。
舵切り（最小回転半径）は未評価。交差点形状が必要なので別途。
"""
from __future__ import annotations

from dataclasses import dataclass

from streetview_route.jobs.road_types import VerdictItem, VerdictRoute

DEFAULT_MARGIN_M = 0.5


@dataclass(frozen=True)
class Vehicle:
    name: str
    width_m: float
    height_m: float
    length_m: float
    turn_radius_m: float


PRESETS: dict[str, Vehicle] = {
    "kei": Vehicle("軽貨物", 1.70, 2.00, 3.40, 4.40),
    "2t": Vehicle("2tトラック", 1.94, 2.60, 4.70, 5.30),
    "4t": Vehicle("4tトラック", 2.29, 3.10, 7.00, 7.20),
    "large": Vehicle("大型", 2.49, 3.80, 12.00, 10.00),
}

# unknown は「測れていない」。pass と同じ扱いにすると「通行可」と誤表示するので
# pass より上、caution より下に置く。
from streetview_route.jobs.road_risk import RISK_ORDER  # noqa: E402


def judge_sample(
    width_m: float | None,
    clearance_m: float | None,
    *,
    vehicle: Vehicle,
    margin_m: float = DEFAULT_MARGIN_M,
    wires: bool = False,
) -> VerdictItem:
    reasons: list[str] = []
    if width_m is None:
        return {"risk": "unknown", "side_margin_m": None, "height_margin_m": None, "reasons": ["幅が不明"]}

    side_margin = float(width_m) - vehicle.width_m
    if side_margin < 0:
        risk = "blocked"
        reasons.append(f"幅 {width_m}m < 車幅 {vehicle.width_m}m")
    elif side_margin < margin_m:
        risk = "caution"
        reasons.append(f"片側余裕 {side_margin:.2f}m（< {margin_m}m）")
    else:
        risk = "pass"

    height_margin = None
    if clearance_m is not None:
        height_margin = float(clearance_m) - vehicle.height_m
        if height_margin < 0:
            risk = "blocked"
            reasons.append(f"頭上 {clearance_m}m < 車高 {vehicle.height_m}m")
        elif height_margin < margin_m:
            risk = "caution"
            reasons.append(f"頭上余裕 {height_margin:.2f}m（< {margin_m}m）")
    elif wires:
        if risk == "pass":
            risk = "caution"
        reasons.append("頭上に電線。高さ不明")

    return {
        "risk": risk,
        "side_margin_m": round(side_margin, 2),
        "height_margin_m": round(height_margin, 2) if height_margin is not None else None,
        "reasons": reasons,
    }


def judge_route(records: list[dict], vehicle: Vehicle, *, margin_m: float = DEFAULT_MARGIN_M) -> VerdictRoute:
    judged: list[dict] = []
    for record in records:
        width = record.get("width") or {}
        overhead = record.get("overhead") or {}
        # merged スキーマ（OSM有効時）はフラットなキーで保存される。
        width_value = width.get("width_m")
        if width_value is None:
            width_value = record.get("image_width_m")
        if width_value is None:
            width_value = record.get("width_for_verdict_m")
        if width_value is None:
            width_value = record.get("width_m")
        clearance = overhead.get("min_clearance_m")
        if clearance is None:
            clearance = record.get("overhead_clearance_m")
        if clearance is None:
            clearance = record.get("clearance_for_verdict_m")
        wires = bool((overhead.get("wires") or {}).get("present")) or bool(
            record.get("wires")
        )
        result = judge_sample(
            width_value,
            clearance,
            vehicle=vehicle,
            margin_m=margin_m,
            wires=wires,
        )
        judged.append(
            {
                "seq": record.get("seq_label", record.get("seq")),
                **result,
                "width_m": width_value,
            }
        )

    worst = "pass"
    for item in judged:
        if RISK_ORDER[item["risk"]] > RISK_ORDER[worst]:
            worst = item["risk"]
    counts: dict[str, int] = {}
    for item in judged:
        counts[item["risk"]] = counts.get(item["risk"], 0) + 1
    return {
        "vehicle": vehicle.name,
        "risk": worst,
        "counts": counts,
        "blocked": [item["seq"] for item in judged if item["risk"] == "blocked"],
        "caution": [item["seq"] for item in judged if item["risk"] == "caution"],
        "narrowest_m": min(
            (item["width_m"] for item in judged if item["width_m"] is not None), default=None
        ),
        "items": judged,
    }
