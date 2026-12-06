"""LLM 判定の正規化と、幾何推定との融合のテスト（ネットワーク不要）。"""
from __future__ import annotations

import pytest

from streetview_route.jobs.road_cv import Bev, estimate_width
from streetview_route.jobs.road_vlm import _expected_width, ask_road, fuse, parse_answers


def _answers(**overrides):
    base = {
        "width_class": {
            "choice": "5_5_8",
            "probabilities": {"3_5_5_5": 0.2, "5_5_8": 0.7, "8_12": 0.1},
            "confidence": 0.7,
        },
        "lanes": {"choice": "two", "probabilities": {"two": 0.9}, "confidence": 0.9},
        "overhead": {"choice": "wires", "probabilities": {"wires": 0.8}, "confidence": 0.8},
        "clearance": {
            "choice": "over_4_5",
            "probabilities": {"over_4_5": 0.8},
            "confidence": 0.8,
        },
        "edge_lines": {"noul": 0.7, "confidence": 0.7},
        "road_visible": {"noul": 0.95, "confidence": 0.95},
        "parked": {"noul": 0.1, "confidence": 0.9},
    }
    base.update(overrides)
    return base


def test_parse_answers_normalizes() -> None:
    parsed = parse_answers(_answers())
    assert parsed["width_class"] == "5_5_8"
    assert parsed["lanes"] == "two"
    assert parsed["edge_lines"] is True
    assert parsed["road_visible"] is True
    assert parsed["parked"] is False
    assert parsed["confidence"] == pytest.approx(0.7)


def test_ask_road_uses_requested_camera_geometry(monkeypatch) -> None:
    class Response:
        status_code = 200
        text = ""

        def json(self):
            return {"answers": _answers()}

    class Client:
        def __init__(self):
            self.body = None

        def post(self, _url, **kwargs):
            self.body = kwargs["json"]
            return Response()

    client = Client()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    ask_road(client, b"image", camera_height_m=2.0, fov_deg=70.0)

    instructions = client.body["questions"]["width_class"]["instructions"]
    assert "2.0 m above the road" in instructions
    assert "70.0 degrees horizontally" in instructions


def test_expected_width_from_probabilities() -> None:
    mean, std = _expected_width({"width_class": "5_5_8", "width_probabilities": {}})
    assert mean == pytest.approx((5.5 + 8.0) / 2)
    assert std > 0

    mean, std = _expected_width(
        {
            "width_class": "5_5_8",
            "width_probabilities": {"5_5_8": 0.99, "8_12": 0.01},
        }
    )
    assert mean == pytest.approx(6.75, abs=0.1)
    assert std < 0.5


def test_fuse_blends_geometry_and_llm() -> None:
    geometry = {
        "width_m": 10.0,
        "uncertainty_m": 3.0,
        "confidence": 0.5,
        "spread_m": 4.0,
    }
    vlm = {
        "width_class": "5_5_8",
        "width_probabilities": {"5_5_8": 0.9, "8_12": 0.1},
        "confidence": 0.8,
    }
    fused = fuse(geometry, vlm)
    assert fused["method"] == "vlm_blend"
    assert 6.0 < fused["width_m"] < 10.0
    assert fused["geometry_width_m"] == 10.0


def test_fuse_uses_llm_when_geometry_missing() -> None:
    fused = fuse({"width_m": None, "confidence": 0.0}, {
        "width_class": "3_5_5_5",
        "width_probabilities": {"3_5_5_5": 0.8},
        "confidence": 0.6,
    })
    assert fused["method"] == "vlm_only"
    assert fused["width_m"] == pytest.approx(4.5, abs=0.1)


def test_fuse_returns_geometry_when_llm_has_no_class() -> None:
    geometry = {"width_m": 6.0, "confidence": 0.6}
    fused = fuse(geometry, {"width_class": None, "confidence": 0.0})
    assert fused["width_m"] == 6.0
    assert "method" not in fused or fused.get("method") != "vlm_blend"


def test_scene_rules_bias_and_preference() -> None:
    from streetview_route.jobs.road_vlm import scene_rules

    assert scene_rules({"scene": "uniform", "edge_marking": "both_lines"}) == {
        "bias": False,
        "prefer": "lines",
    }
    assert scene_rules({"scene": "intersection", "edge_marking": "no_lines"}) == {
        "bias": True,
        "prefer": "mask",
    }
    # LLM が無いときは現行どおり補正する
    assert scene_rules({})["bias"] is True


def test_estimate_width_prefer_selects_requested_method(monkeypatch) -> None:
    import streetview_route.jobs.road_cv as cv
    import numpy as np

    bev = Bev(np.zeros((2, 2, 3), dtype=np.uint8), np.array([-1.0, 1.0]), np.array([8.0, 18.0]))
    common = {"width_m": 6.0, "mad_m": 0.1, "confidence": 0.8, "rows": 2}
    monkeypatch.setattr(cv, "color_grad", lambda *_args, **_kwargs: np.ones((2, 2)))
    monkeypatch.setattr(cv, "road_like", lambda *_args, **_kwargs: np.ones((2, 2), dtype=bool))
    monkeypatch.setattr(cv, "paint_mask", lambda *_args, **_kwargs: np.zeros((2, 2), dtype=bool))
    monkeypatch.setattr(cv, "_surface_width", lambda *_args, **_kwargs: {**common, "width_m": 5.0, "wider_than_range": False})
    monkeypatch.setattr(cv, "_model_width", lambda *_args, **_kwargs: {**common, "width_m": 7.0, "wider_than_range": False})
    monkeypatch.setattr(cv, "_edge_lines", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cv, "_lines_width", lambda *_args, **_kwargs: {**common, "width_m": 9.0})

    assert estimate_width(bev, prefer="lines")["width_m"] == 9.0
    # mask は model/surface の中央値
    assert estimate_width(bev, prefer="mask")["width_m"] == 6.0
    assert estimate_width(bev, prefer="median")["width_m"] == 7.0


def test_bias_scene_is_or_with_spread() -> None:
    from streetview_route.jobs.road_pipeline import bias_needed

    assert bias_needed(1.1, spread_threshold=1.4, scene_bias=True)
    assert not bias_needed(1.1, spread_threshold=1.4, scene_bias=False)


def test_ask_road_retries_on_429(monkeypatch) -> None:
    import httpx

    import streetview_route.jobs.road_vlm as vlm

    calls = {"n": 0}

    class FakeResponse:
        def __init__(self, status, payload=None, headers=None):
            self.status_code = status
            self._payload = payload or {}
            self.headers = headers or {}
            self.text = ""

        def json(self):
            return self._payload

    class FakeClient:
        def post(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return FakeResponse(429, headers={"retry-after": "0"})
            return FakeResponse(200, payload={"answers": _answers()})

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    vlm.configure_rate_limit(concurrency=1, min_interval_s=0.0)
    result = vlm.ask_road(FakeClient(), b"image")
    assert calls["n"] == 2
    assert result["width_class"] == "5_5_8"
