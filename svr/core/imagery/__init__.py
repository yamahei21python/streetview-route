"""画像 provider 抽象（CONTRACT-R6 C1）。"""
from __future__ import annotations

from svr.core.imagery.base import (
    MAPILLARY_EMBED_URL,
    ImageRef,
    ImageSource,
    PanoHit,
    ProviderError,
)
from svr.core.imagery.google_static import GoogleStaticSource
from svr.core.imagery.google_web import GoogleWebSource
from svr.core.imagery.mapillary import MapillarySource

__all__ = [
    "MAPILLARY_EMBED_URL",
    "GoogleStaticSource",
    "GoogleWebSource",
    "ImageRef",
    "ImageSource",
    "MapillarySource",
    "PanoHit",
    "ProviderError",
]
