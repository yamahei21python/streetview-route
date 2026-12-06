"""Street View のパノラマタイルを取得して equirect（2:1）に stitch する。

サムネ API は fov を無視し 90° 固定で切り出す。タイルを自前で繋げば
任意の yaw/pitch/fov で描画でき、真下（nadir）も使える。
"""
from __future__ import annotations

import io
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

TILE_URL = "https://streetviewpixels-pa.googleapis.com/v1/tile"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
TILE_SIZE_PX = 512
MIN_ZOOM = 0
MAX_ZOOM = 5
DEFAULT_WORKERS = 8
TILE_TIMEOUT_S = 30.0
JPEG_QUALITY = 92
TILE_MAX_RETRIES = 2  # 失敗タイルの再試行回数（初回の他に最大 2 回）
_tile_semaphore = threading.BoundedSemaphore(DEFAULT_WORKERS)


def configure_tile_concurrency(concurrency: int) -> None:
    """画像をまたいだタイル取得の総同時実行数を制限する（Google対策）。"""
    global _tile_semaphore
    _tile_semaphore = threading.BoundedSemaphore(max(1, int(concurrency)))


def tile_grid(zoom: int) -> tuple[int, int]:
    """(columns, rows)。Street View タイルは zoom ごとに 2^z × 2^(z-1)。"""
    if zoom < MIN_ZOOM or zoom > MAX_ZOOM:
        raise ValueError(f"zoom は {MIN_ZOOM}..{MAX_ZOOM}: {zoom}")
    return (1 << zoom, max(1, 1 << (zoom - 1)))


def _tile_url(pano_id: str, x: int, y: int, zoom: int) -> str:
    return (
        f"{TILE_URL}?cb_client=maps_sv.tactile&panoid={pano_id}"
        f"&x={x}&y={y}&zoom={zoom}"
    )


def _tile_is_blank(image: Image.Image) -> bool:
    """欠損タイルは一様な黒。黒埋めタイルを成功として扱わない。"""
    return int(np.asarray(image).max()) == 0


def _fetch_tile_once(
    client: httpx.Client, pano_id: str, x: int, y: int, zoom: int
) -> Image.Image:
    with _tile_semaphore:
        response = client.get(
            _tile_url(pano_id, x, y, zoom),
            headers={"User-Agent": USER_AGENT},
            timeout=TILE_TIMEOUT_S,
        )
    response.raise_for_status()
    image = Image.open(io.BytesIO(response.content)).convert("RGB")
    if image.size != (TILE_SIZE_PX, TILE_SIZE_PX):
        raise ValueError(f"tile {x},{y} zoom={zoom} のサイズが不正: {image.size}")
    if _tile_is_blank(image):
        raise ValueError(f"tile {x},{y} zoom={zoom} が欠損（一様な黒）")
    return image


def _fetch_tile(client: httpx.Client, pano_id: str, x: int, y: int, zoom: int) -> Image.Image:
    """1 タイルを取得。失敗（通信・サイズ不正・黒タイル）は最大 2 回再試行。"""
    last: Exception | None = None
    for _ in range(TILE_MAX_RETRIES + 1):
        try:
            return _fetch_tile_once(client, pano_id, x, y, zoom)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            last = exc
    assert last is not None  # ループは必ず 1 回以上走る
    raise last


def fetch_equirect(
    client: httpx.Client,
    pano_id: str,
    *,
    zoom: int = 3,
    workers: int = DEFAULT_WORKERS,
    cache_dir: Path | None = None,
) -> np.ndarray:
    """パノラマを取得して (H, W, 3) uint8 の equirect を返す。

    1枚でもタイル取得/サイズ検証に失敗したら例外。部分成功の欠損タイルを
    黒埋めで混ぜると幅測定が静かに壊れるため、欠損は許さない。
    失敗タイルは最大 2 回再試行し、一様な黒（欠損）も失敗として扱う。
    寸法が期待値と違うキャッシュは無視して再取得する。
    httpx.Client はスレッド安全ではないが、読取専用GETを短命プールで並列化。
    キャッシュは完全な canvas を作ってから1回だけ保存する。
    """
    columns, rows = tile_grid(zoom)
    expected_size = (columns * TILE_SIZE_PX, rows * TILE_SIZE_PX)
    if cache_dir is not None:
        cache = cache_dir / f"{pano_id}_z{zoom}.jpg"
        if cache.is_file():
            cached = Image.open(cache).convert("RGB")
            if cached.size == expected_size:
                return np.asarray(cached)
            # 寸法不一致（別 zoom の混入・破損）は無視して再取得する。
    else:
        cache = None

    canvas = Image.new("RGB", expected_size)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            (x, y): pool.submit(_fetch_tile, client, pano_id, x, y, zoom)
            for x in range(columns)
            for y in range(rows)
        }
        for (x, y), future in futures.items():
            canvas.paste(future.result(), (x * TILE_SIZE_PX, y * TILE_SIZE_PX))

    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(cache, quality=JPEG_QUALITY)
    return np.asarray(canvas)


def equirect_size(zoom: int) -> tuple[int, int]:
    columns, rows = tile_grid(zoom)
    return columns * TILE_SIZE_PX, rows * TILE_SIZE_PX


def fov_px(size: int, fov_deg: float) -> float:
    return (size / 2.0) / math.tan(math.radians(fov_deg) / 2.0)
