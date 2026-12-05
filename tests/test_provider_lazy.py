"""providers/__init__ は具象 provider を eager import しない（P1）。"""
from __future__ import annotations

import subprocess
import sys


def test_provider_modules_are_not_imported_eagerly() -> None:
    code = (
        "import sys, streetview_route.providers as p; "
        "loaded=[m for m in sys.modules if m.startswith('streetview_route.providers.')]; "
        "print(','.join(sorted(loaded)))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.strip()

    loaded = set(filter(None, out.split(",")))
    assert "streetview_route.providers.google_web" not in loaded
    assert "streetview_route.providers.mapillary" not in loaded
    assert "streetview_route.providers.google_static" not in loaded


def test_provider_lazy_attribute_returns_class() -> None:
    import streetview_route.providers as providers

    assert providers.GoogleStaticSource.__name__ == "GoogleStaticSource"
    assert providers.IMAGE_PROVIDERS == ("google_static", "google_web", "mapillary")
