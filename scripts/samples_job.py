#!/usr/bin/env python3
"""互換エントリ（非推奨）。実体は `streetview_route.apps.cli.samples`。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from streetview_route.apps.cli.samples import main

if __name__ == "__main__":
    raise SystemExit(main())
