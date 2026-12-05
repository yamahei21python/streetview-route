"""Vercel / uvicorn の入口。実体は `streetview_route.apps.api`。

Vercel の Python ランタイムは root の `app.py`（または `index.py`）を探すため、
このファイルだけはプラットフォーム要件として残す。
"""
from __future__ import annotations

from streetview_route.apps.api import app

__all__ = ["app"]
