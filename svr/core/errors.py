"""共通例外。失敗を数値に化かさないための型。"""
from __future__ import annotations


class SvrError(Exception):
    """全エラーの基底。"""


class MissingKeyError(SvrError):
    """API key が env に無い。フォールバックしない。"""


class RouteError(SvrError):
    def __init__(self, message: str, *, status_code: int | None = None, detail: str | None = None, retry_after_s: float | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
        self.retry_after_s = retry_after_s


class StreetViewError(SvrError):
    def __init__(self, message: str, *, status_code: int | None = None, api_status: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.api_status = api_status


class BudgetExceeded(SvrError):
    def __init__(self, message: str, *, kind: str, used: int, limit: int, window: str):
        super().__init__(message)
        self.kind = kind
        self.used = used
        self.limit = limit
        self.window = window


class StorageError(SvrError):
    """読み書き失敗を None にしない。"""


class ConfigError(SvrError):
    """設定が無い・不正。黙って既定値にしない。"""
