"""計画の目的関数（F）。小さいほど良い。

score = cost_usd * 画像枚数
      + w_dup * (duplicate / 全点)
      + w_hole * (hole / 全点)
      - w_cov * (ok / 全点)

制約（予算・最大枚数・最小間隔）は planner / sampler 側で満たす。
重複・穴は「撮れない・同じ pano」の割合。コストは ok 枚数だけ。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(frozen=True)
class ObjectiveWeights:
    cost_usd: float = 1.0
    duplicate: float = 0.5
    hole: float = 1.0
    coverage: float = 0.5

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "ObjectiveWeights":
        section = config.get("planner")
        if not isinstance(section, Mapping):
            return cls()
        objective = section.get("objective")
        if not isinstance(objective, Mapping):
            return cls()

        def num(key: str, default: float) -> float:
            value = objective.get(key, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return default
            return float(value)

        return cls(
            cost_usd=num("cost_usd", 1.0),
            duplicate=num("duplicate", 0.5),
            hole=num("hole", 1.0),
            coverage=num("coverage", 0.5),
        )


def score_samples(
    samples: Iterable[Any],
    *,
    image_price_usd: float,
    weights: ObjectiveWeights,
) -> float:
    rows = list(samples)
    total = len(rows)
    if total == 0:
        return 0.0
    ok = sum(1 for s in rows if getattr(s, "status", None) == "ok")
    duplicate = sum(1 for s in rows if getattr(s, "status", None) == "duplicate")
    hole = sum(1 for s in rows if getattr(s, "status", None) == "hole")
    return (
        image_price_usd * ok
        + weights.duplicate * (duplicate / total)
        + weights.hole * (hole / total)
        - weights.coverage * (ok / total)
    )
