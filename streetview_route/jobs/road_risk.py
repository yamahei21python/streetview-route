"""通行可否の語彙を1系統に統一する。

従来は監査（ok/review）と判定（pass/caution）で別語彙だった。監査側を
canonical に合わせ、旧値は読み替える。
"""
from __future__ import annotations

from typing import Literal

Risk = Literal["pass", "caution", "blocked", "unknown"]

# 悪い順。unknown は caution より軽い（判断材料がないだけ）。
RISK_ORDER: dict[str, int] = {"pass": 0, "unknown": 1, "caution": 2, "blocked": 3}

# 旧監査語彙 → canonical
_LEGACY_AUDIT = {"ok": "pass", "review": "caution"}


def normalize_risk(value: str) -> str:
    """旧語彙（ok/review）を canonical に読み替える。未知値は unknown。"""
    mapped = _LEGACY_AUDIT.get(value, value)
    return mapped if mapped in RISK_ORDER else "unknown"
