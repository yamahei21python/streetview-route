"""pano_tiles のキャッシュ検証・タイルリトライのテスト。ネットワークなし。"""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from streetview_route.providers import pano_tiles as pt

ZOOM = 3
TILE_RGB = (10, 20, 30)


def _tile_image(color: tuple[int, int, int] = TILE_RGB) -> Image.Image:
    return Image.new("RGB", (pt.TILE_SIZE_PX, pt.TILE_SIZE_PX), color)


def _jpeg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    _tile_image(color).save(buf, format="JPEG")
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def raise_for_status(self) -> None:
        pass


class _FakeClient:
    """get するたびに用意したバイト列を順に返す。"""

    def __init__(self, contents: list[bytes]) -> None:
        self._contents = list(contents)
        self.calls = 0

    def get(self, *_args, **_kwargs) -> _FakeResponse:
        self.calls += 1
        return _FakeResponse(self._contents.pop(0))


def test_cache_wrong_size_is_ignored_and_refetched(tmp_path: Path, monkeypatch) -> None:
    columns, rows = pt.tile_grid(ZOOM)
    width, height = pt.equirect_size(ZOOM)
    cache = tmp_path / f"PANO_z{ZOOM}.jpg"
    Image.new("RGB", (4, 4), (123, 45, 67)).save(cache)  # 寸法不一致のキャッシュ

    calls = {"n": 0}

    def fake_fetch(client, pano_id, x, y, zoom):
        calls["n"] += 1
        return _tile_image()

    monkeypatch.setattr(pt, "_fetch_tile", fake_fetch)
    out = pt.fetch_equirect(object(), "PANO", zoom=ZOOM, workers=1, cache_dir=tmp_path)

    assert calls["n"] == columns * rows  # 再取得された
    assert out.shape == (height, width, 3)


def test_cache_valid_size_is_reused(tmp_path: Path, monkeypatch) -> None:
    width, height = pt.equirect_size(ZOOM)
    cache = tmp_path / f"PANO_z{ZOOM}.jpg"
    Image.new("RGB", (width, height), TILE_RGB).save(cache)

    def boom(*_args, **_kwargs):
        raise AssertionError("キャッシュが使われるべき")

    monkeypatch.setattr(pt, "_fetch_tile", boom)
    out = pt.fetch_equirect(object(), "PANO", zoom=ZOOM, workers=1, cache_dir=tmp_path)
    assert out.shape == (height, width, 3)


def test_blank_tile_is_retried() -> None:
    # 1枚目は欠損（一様な黒）、2枚目は正常。リトライで成功する。
    client = _FakeClient([_jpeg((0, 0, 0)), _jpeg(TILE_RGB)])
    image = pt._fetch_tile(client, "P", 0, 0, 0)
    assert client.calls == 2
    assert max(image.getpixel((0, 0))) > 0  # 黒ではない


def test_retry_exhausted_raises() -> None:
    client = _FakeClient([_jpeg((0, 0, 0))] * (pt.TILE_MAX_RETRIES + 1))
    with pytest.raises(ValueError):
        pt._fetch_tile(client, "P", 0, 0, 0)
    assert client.calls == pt.TILE_MAX_RETRIES + 1
