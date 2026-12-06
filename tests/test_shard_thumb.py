"""一覧用サムネイル（取得画像の縮小）。無くても取得は止めない。"""
from __future__ import annotations

import base64
import io

from PIL import Image

from streetview_route.apps.cli.shard import thumb_b64


def _jpeg(width: int = 640, height: int = 480) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (120, 140, 160)).save(buffer, format="JPEG")
    return buffer.getvalue()


def test_thumb_b64_shrinks_to_320() -> None:
    data = base64.b64decode(thumb_b64(_jpeg()))
    image = Image.open(io.BytesIO(data))
    assert image.format == "JPEG"
    assert max(image.size) <= 320


def test_thumb_b64_returns_none_on_broken_image() -> None:
    assert thumb_b64(b"not an image") is None
