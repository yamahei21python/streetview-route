"""BEV/画像幾何で共有する小さな値オブジェクトと窓処理。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

MODEL_COLOR_DISTANCE_MAX = 26.0
MODEL_BRIDGE_PX = 8


@dataclass(frozen=True)
class Camera:
    """透視投影カメラ。pitch=0 前提。"""

    width: int = 640
    height: int = 640
    fov_deg: float = 90.0
    camera_height_m: float = 2.5

    @property
    def f(self) -> float:
        return (self.width / 2.0) / math.tan(math.radians(self.fov_deg) / 2.0)

    @property
    def cx(self) -> float:
        return (self.width - 1) / 2.0

    @property
    def cy(self) -> float:
        return (self.height - 1) / 2.0


def max1d(values: np.ndarray, radius: int = 1) -> np.ndarray:
    if radius <= 0 or values.size == 0:
        return values.astype(np.float32)
    padded = np.pad(values.astype(np.float32), radius, mode="edge")
    stacked = np.stack(
        [padded[offset : offset + values.size] for offset in range(2 * radius + 1)]
    )
    return stacked.max(axis=0)


def max1d_vec(values: np.ndarray, radius: int = 1) -> np.ndarray:
    if radius <= 0 or values.size == 0:
        return values.astype(np.float32)
    padded = np.pad(values.astype(np.float32), ((0, 0), (radius, radius)), mode="edge")
    stacked = np.stack(
        [padded[:, offset : offset + values.shape[1]] for offset in range(2 * radius + 1)]
    )
    return stacked.max(axis=0)


def min1d(values: np.ndarray, size: int = 9) -> np.ndarray:
    pad = size // 2
    padded = np.pad(values.astype(np.float32), ((0, 0), (pad, pad)), mode="edge")
    stacked = np.stack(
        [padded[:, offset : offset + values.shape[1]] for offset in range(size)]
    )
    return stacked.min(axis=0)


def local_std(gray: np.ndarray, radius: int = 2) -> np.ndarray:
    pad = np.pad(gray.astype(np.float32), radius, mode="edge")
    window = np.lib.stride_tricks.sliding_window_view(pad, (2 * radius + 1,) * 2)
    return window.std(axis=(-1, -2))


def expand_row(
    row: np.ndarray,
    model: np.ndarray,
    *,
    threshold: float = MODEL_COLOR_DISTANCE_MAX,
    bridge_px: int = MODEL_BRIDGE_PX,
) -> tuple[int, int] | None:
    length = len(row)
    center = length // 2
    distance = np.abs(row.astype(np.float32) - model).max(axis=1)
    close = distance < threshold
    if not close[center]:
        near = np.where(close[max(0, center - 6) : center + 7])[0]
        if near.size == 0:
            return None
        center = max(0, center - 6) + int(near[near.size // 2])

    def walk(direction: int) -> int:
        index = center
        while True:
            limit = min(length, index + bridge_px + 1) if direction > 0 else index - bridge_px
            window = (
                range(index + 1, limit)
                if direction > 0
                else range(index - 1, max(-1, limit), -1)
            )
            for nxt in window:
                if close[nxt]:
                    index = nxt
                    break
            else:
                return index

    return walk(-1), walk(1)


def runs(mask_row: np.ndarray, *, max_gap: int = 2) -> list[tuple[int, int]]:
    """True の連続区間。max_gap までの穴は詰める（既定 2px）。"""
    idx = np.where(mask_row)[0]
    if idx.size == 0:
        return []
    result: list[tuple[int, int]] = []
    start = prev = int(idx[0])
    for value in idx[1:]:
        value = int(value)
        if value - prev <= max_gap + 1:
            prev = value
            continue
        result.append((start, prev))
        start = prev = value
    result.append((start, prev))
    return result
