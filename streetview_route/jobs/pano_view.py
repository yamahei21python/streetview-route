"""equirect（2:1）パノラマから任意の透視画像を描く。

pitch=+90 が真下（nadir）。サムネ API の 90° 固定を回避するための自前描画。
"""
from __future__ import annotations

import math

import numpy as np

from streetview_route.providers.pano_tiles import fov_px


def render(
    equirect: np.ndarray,
    *,
    yaw_deg: float = 0.0,
    pitch_deg: float = 0.0,
    fov_deg: float = 90.0,
    size: int = 640,
) -> np.ndarray:
    """透視投影 (size, size, 3) を返す。pitch>0 は下向き。"""
    height, width = equirect.shape[:2]
    focal = fov_px(size, fov_deg)
    u, v = np.meshgrid(np.arange(size), np.arange(size))
    dx = (u - (size - 1) / 2.0) / focal
    dy = -(v - (size - 1) / 2.0) / focal
    dz = np.ones_like(dx)
    norm = np.sqrt(dx * dx + dy * dy + dz * dz)
    dx, dy, dz = dx / norm, dy / norm, dz / norm

    pitch = math.radians(pitch_deg)
    cos_p, sin_p = math.cos(pitch), math.sin(pitch)
    y1 = dy * cos_p - dz * sin_p
    z1 = dy * sin_p + dz * cos_p

    yaw = math.radians(yaw_deg)
    cos_y, sin_y = math.cos(yaw), math.sin(yaw)
    x2 = dx * cos_y + z1 * sin_y
    z2 = -dx * sin_y + z1 * cos_y

    lon = np.arctan2(x2, z2)
    lat = np.arcsin(np.clip(y1, -1.0, 1.0))
    px = np.rint((lon / (2 * math.pi) + 0.5) * width).astype(np.int64) % width
    py = np.rint((0.5 - lat / math.pi) * height).astype(np.int64).clip(0, height - 1)
    return equirect[py, px]
