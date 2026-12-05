"""画像・ルート provider 層。

provider は名前で選ぶ（1 run = 1 provider）。Google Static は metadata のみで
URL を組み、google_web は key 無しで取得、Mapillary は保存可・CC-BY-SA。
"""
from streetview_route.providers.base import (
    MAPILLARY_EMBED_URL,
    ImageRef,
    ImageSource,
    PanoHit,
    ProviderError,
)
from streetview_route.providers.google_static import GoogleStaticSource
from streetview_route.providers.google_web import GoogleWebSource
from streetview_route.providers.mapillary import MapillarySource
from streetview_route.providers.routes import RoutesClientImpl
from streetview_route.providers.streetview import StreetViewClientImpl

IMAGE_PROVIDERS = ("google_static", "google_web", "mapillary")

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
