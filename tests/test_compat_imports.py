"""互換 shim の検証。

`svr.*` と `scripts/*.py` は段階移行のための入口。消す前に、ここが通ることを
確認する（最終クリーンアップでこのファイルごと削除する）。
"""
from __future__ import annotations


def test_svr_shims_reexport_same_objects() -> None:
    import streetview_route
    from svr.core import planner as shim_planner
    from svr.core import types as shim_types
    from svr.core.imagery import GoogleStaticSource as ShimStatic
    from svr.api import routes_client as shim_routes

    from streetview_route.domain import types as real_types
    from streetview_route.planning import planner as real_planner
    from streetview_route.providers import routes as real_routes
    from streetview_route.providers import GoogleStaticSource as RealStatic

    assert shim_planner.Planner is real_planner.Planner
    assert shim_types.SamplePoint is real_types.SamplePoint
    assert shim_routes.RoutesClientImpl is real_routes.RoutesClientImpl
    assert ShimStatic is RealStatic
    assert streetview_route.Planner is real_planner.Planner


def test_cli_module_is_importable_without_network() -> None:
    from streetview_route.apps.cli import plan

    assert callable(plan.main)
    assert plan.parse_place("35.0,139.0").lat == 35.0
