"""画像・ルート provider 層。

重い依存（Playwright / Pillow / Mapillary）を import しないよう、具象 provider は
**遅延 import** する。名前で選ぶのは `IMAGE_PROVIDERS` / `load_provider_class`。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from streetview_route.providers.base import (
    MAPILLARY_EMBED_URL,
    ImageRef,
    ImageSource,
    PanoHit,
    ProviderError,
)

if TYPE_CHECKING:  # pragma: no cover - 型チェック専用
    from streetview_route.providers.google_static import GoogleStaticSource
    from streetview_route.providers.google_web import GoogleWebSource
    from streetview_route.providers.mapillary import MapillarySource
    from streetview_route.providers.routes import RoutesClientImpl
    from streetview_route.providers.streetview import StreetViewClientImpl

IMAGE_PROVIDERS: tuple[str, ...] = ("google_static", "google_web", "mapillary")

# 名前 → 実装モジュール。import は呼ばれたときだけ。
_PROVIDER_MODULES: dict[str, str] = {
    "GoogleStaticSource": "streetview_route.providers.google_static",
    "GoogleWebSource": "streetview_route.providers.google_web",
    "MapillarySource": "streetview_route.providers.mapillary",
    "RoutesClientImpl": "streetview_route.providers.routes",
    "StreetViewClientImpl": "streetview_route.providers.streetview",
}

__all__ = [
    "IMAGE_PROVIDERS",
    "MAPILLARY_EMBED_URL",
    "GoogleStaticSource",
    "GoogleWebSource",
    "ImageRef",
    "ImageSource",
    "MapillarySource",
    "PanoHit",
    "ProviderError",
    "RoutesClientImpl",
    "StreetViewClientImpl",
]


def __getattr__(name: str):
    module_path = _PROVIDER_MODULES.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module_path), name)
    globals()[name] = value  # 2 回目以降は通常の属性として解決
    return value


def __dir__() -> list[str]:
    return sorted(__all__)
