"""路面セグメンテーション（Cityscapes 学習モデル）。任意機能。

モデルは遅延ロード。未導入・取得失敗は `SegmentationError` にして、
呼び出し側は従来の色モデルへフォールバックする。
"""
from __future__ import annotations

import os
from typing import Any

import numpy as np

DEFAULT_MODEL = "nvidia/segformer-b0-finetuned-cityscapes-1024-1024"
CACHE: dict[str, tuple[Any, Any]] = {}


class SegmentationError(Exception):
    """セグメンテーションを利用できない。"""


def _model_id() -> str:
    return os.environ.get("SVR_SEG_MODEL", DEFAULT_MODEL)


def _load() -> tuple[Any, Any]:
    model_id = _model_id()
    if model_id in CACHE:
        return CACHE[model_id]
    try:
        import torch  # noqa: F401
        from transformers import AutoImageProcessor, AutoModelForSemanticSegmentation
    except ImportError as exc:  # pragma: no cover - 環境依存
        raise SegmentationError(
            "torch / transformers が無い（uv pip install torch transformers）"
        ) from exc
    try:
        processor = AutoImageProcessor.from_pretrained(model_id)
        model = AutoModelForSemanticSegmentation.from_pretrained(model_id)
    except Exception as exc:  # noqa: BLE001 - HF 取得失敗は分類できない
        raise SegmentationError(f"モデルを取得できない {model_id}: {exc}") from exc
    model.eval()
    CACHE[model_id] = (processor, model)
    return processor, model


def available() -> bool:
    try:
        import torch  # noqa: F401
        import transformers  # noqa: F401
    except ImportError:
        return False
    return True


def road_probability(rgb: np.ndarray) -> np.ndarray:
    """RGB (H,W,3) -> 路面確率 (H,W) float32。"""
    import torch
    import torch.nn.functional as functional

    processor, model = _load()
    inputs = processor(images=rgb, return_tensors="pt")
    with torch.no_grad():
        logits = model(**inputs).logits
    upsampled = functional.interpolate(
        logits, size=rgb.shape[:2], mode="bilinear", align_corners=False
    )
    probabilities = upsampled.softmax(dim=1)[0]
    road_id = next(
        (
            int(index)
            for index, label in model.config.id2label.items()
            if str(label).lower() in ("road", "road surface")
        ),
        0,
    )
    return probabilities[road_id].cpu().numpy()


def road_mask(rgb: np.ndarray, *, threshold: float = 0.5) -> np.ndarray:
    """路面の bool マスク。"""
    return road_probability(rgb) >= threshold
