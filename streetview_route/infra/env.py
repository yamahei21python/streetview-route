"""env 読み取りの唯一の入口。API key をコードや config に埋めないため。"""
from __future__ import annotations

import os

from streetview_route.domain.errors import MissingKeyError

DEFAULT_SERVER_KEY_ENV = "SVR_SERVER_KEY"


def read_env(name: str) -> str | None:
    """未設定なら None。空文字・空白のみも未設定扱い（既定値で埋めない）。"""
    raw = os.environ.get(name)
    if raw is None:
        return None
    return raw if raw.strip() else None


def require_env(name: str) -> str:
    value = read_env(name)
    if value is None:
        raise MissingKeyError(f"環境変数 {name} が未設定")
    return value


def resolve_server_key(key: str | None = None, name: str = DEFAULT_SERVER_KEY_ENV) -> str:
    """明示指定を最優先（テスト・CLI 用）。既定は env だけを見る。"""
    if key is not None and key.strip():
        return key
    return require_env(name)
