"""目的関数（F）の単体テスト。"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from streetview_route.domain.objective import ObjectiveWeights, score_samples


@dataclass
class Row:
    status: str


def rows(ok: int, hole: int = 0, duplicate: int = 0) -> list[Row]:
    return [Row("ok")] * ok + [Row("hole")] * hole + [Row("duplicate")] * duplicate


def test_score_prefers_fewer_holes() -> None:
    weights = ObjectiveWeights()
    good = score_samples(rows(10, 0), image_price_usd=0.007, weights=weights)
    bad = score_samples(rows(10, 5), image_price_usd=0.007, weights=weights)
    assert good < bad


def test_score_penalizes_cost_and_duplicates() -> None:
    weights = ObjectiveWeights()
    cheap = score_samples(rows(5), image_price_usd=0.007, weights=weights)
    expensive = score_samples(rows(20), image_price_usd=0.007, weights=weights)
    assert cheap < expensive

    clean = score_samples(rows(10, 0), image_price_usd=0.0, weights=weights)
    dup = score_samples(rows(10, 0, 5), image_price_usd=0.0, weights=weights)
    assert clean < dup


def test_weights_from_config_and_invalid_values() -> None:
    weights = ObjectiveWeights.from_config(
        {"planner": {"objective": {"cost_usd": 2, "duplicate": 0.1}}}
    )
    assert weights.cost_usd == pytest.approx(2.0)
    assert weights.duplicate == pytest.approx(0.1)
    assert weights.hole == pytest.approx(1.0)

    # 不正値は既定へ（bool も数値として扱わない）
    weights = ObjectiveWeights.from_config(
        {"planner": {"objective": {"cost_usd": True, "hole": "x"}}}
    )
    assert weights.cost_usd == pytest.approx(1.0)
    assert weights.hole == pytest.approx(1.0)


def test_empty_is_zero() -> None:
    assert score_samples([], image_price_usd=0.007, weights=ObjectiveWeights()) == 0.0
