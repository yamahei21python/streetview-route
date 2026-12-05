"""互換 shim（非推奨）。実体は `streetview_route.providers.google_static`。新規コードは streetview_route 側を import する。"""
from streetview_route.providers.google_static import *  # noqa: F401,F403
