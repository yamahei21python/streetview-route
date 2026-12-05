"""URL の key クエリ操作（純粋関数）。

Street View Static の URL は `key=` を含む。保存・表示・共有するときは落とし、
実際に取得する直前にだけ付け直す。domain なので I/O は持たない。
"""
from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

GOOGLE_STREETVIEW_HOST = "maps.googleapis.com"


def _split(url: str):
    return urlsplit(url)


def is_google_streetview_url(url: str) -> bool:
    parts = _split(url)
    return parts.netloc == GOOGLE_STREETVIEW_HOST and "/streetview" in parts.path


def strip_key(url: str | None) -> str | None:
    """`key` クエリを落とす。他のクエリは順序も保つ。"""
    if not url:
        return url
    parts = _split(url)
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if k != "key"]
    if len(kept) == len(pairs):
        return url
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(kept, safe=","), parts.fragment)
    )


def add_key(url: str | None, key: str | None) -> str | None:
    """Google Street View URL にだけ `key` を足す。既にあれば置き換える。"""
    if not url or not key or not is_google_streetview_url(url):
        return url
    parts = _split(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "key"]
    pairs.append(("key", key))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(pairs, safe=","), parts.fragment)
    )
