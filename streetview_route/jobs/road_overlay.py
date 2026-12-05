"""解析結果を画像に焼き込む（Pillow のみ。IO はしない）。"""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw

from streetview_route.jobs.road_cv import Camera, ground_to_pixel


def render_overlay(rgb: np.ndarray, cam: Camera, result: dict) -> Image.Image:
    image = Image.fromarray(rgb)
    draw = ImageDraw.Draw(image)
    width = result["width"]
    overhead = result["overhead"]

    for sample in width.get("samples", []):
        z = sample["z_m"]
        for x in (sample["left_m"], sample["right_m"]):
            u, v = ground_to_pixel(cam, x, z)
            if 0 <= u < cam.width and 0 <= v < cam.height:
                draw.ellipse([u - 2, v - 2, u + 2, v + 2], outline=(0, 255, 90), width=1)

    for band in overhead["structures"]:
        draw.rectangle(
            [band["left_u"], band["top_v"], band["right_u"], band["bottom_v"]],
            outline=(255, 40, 40),
            width=2,
        )
        if band.get("ground_v"):
            for column in (band["left_u"], band["right_u"]):
                draw.line(
                    [(column, band["bottom_v"]), (column, band["ground_v"])],
                    fill=(255, 40, 40),
                    width=1,
                )
        label = (
            f"clearance {band['clearance_m']:.2f} m"
            if band.get("clearance_m") is not None
            else "structure? clearance unknown"
        )
        draw.text((band["left_u"], max(0, band["top_v"] - 12)), label, fill=(255, 40, 40))

    for band in overhead["unresolved"]:
        draw.rectangle(
            [band["left_u"], band["top_v"], band["right_u"], band["bottom_v"]],
            outline=(255, 190, 0),
            width=1,
        )

    lines = [
        f"width {width['width_m']} +/- {width.get('uncertainty_m', 0)} m  "
        f"[{width.get('width_class')}] {width.get('method')}"
        if width.get("width_m") is not None
        else "width: not measurable",
        f"min clearance {overhead['min_clearance_m']} m"
        if overhead.get("min_clearance_m") is not None
        else "min clearance: unknown",
        "wires: yes" if overhead.get("wires", {}).get("present") else "wires: no",
        f"h_cam {cam.camera_height_m:.2f} m / fov {cam.fov_deg:.0f}",
    ]
    for index, text in enumerate(lines):
        draw.text((6, 6 + index * 14), text, fill=(0, 255, 255))
    return image
