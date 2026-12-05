"""Map Tiles の links を辿ってパノラマを列挙する（並列 BFS）。

1 pano = 1 リクエスト。10km で 500〜1000 件。8 並列なら 0.3s/件 → 40 秒程度。
ルート外の pano は should_keep で除外できる（座標は取得後に分かるため、
除外してもリクエストは消費する）。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable

import httpx

from streetview_route.providers.pano_guard import TileMetadataError, tile_metadata

DEFAULT_WORKERS = 8
DEFAULT_MAX_PANOS = 2000


def _fetch(
    client: httpx.Client, session: str, key: str, pano: str
) -> dict | None:
    try:
        return tile_metadata(client, session, key, pano=pano)
    except TileMetadataError:
        return None


def walk_panos(
    client: httpx.Client,
    session: str,
    key: str,
    start: str,
    *,
    max_panos: int = DEFAULT_MAX_PANOS,
    workers: int = DEFAULT_WORKERS,
    should_keep: Callable[[dict], bool] | None = None,
) -> list[dict]:
    """start から links を幅優先で辿り、metadata のリストを返す。"""
    if not start:
        return []
    seen: set[str] = {start}
    frontier: list[str] = [start]
    out: list[dict] = []

    while frontier and len(out) < max_panos:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            metas = list(
                pool.map(lambda pano: _fetch(client, session, key, pano), frontier)
            )
        next_frontier: list[str] = []
        for pano, meta in zip(frontier, metas):
            if not meta:
                continue
            if should_keep is None or should_keep(meta):
                out.append(meta)
                if len(out) >= max_panos:
                    break
            for link in meta.get("links") or []:
                target = link.get("panoId") if isinstance(link, dict) else None
                if target and target not in seen:
                    seen.add(target)
                    next_frontier.append(target)
        frontier = next_frontier

    return out
