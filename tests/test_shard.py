"""shard の heading 決定。失敗理由を捨てずに choice.error へ残す。"""
from __future__ import annotations

import pytest

from streetview_route.apps.cli import shard
from streetview_route.domain.types import LegGeometry, RouteGeometry, SamplePoint
from streetview_route.jobs.heading import HeadingChoice


def _route() -> RouteGeometry:
    leg = LegGeometry(points=((0.0, 0.0), (0.0, 0.01)), distance_m=1113.0, maneuver_points=((0.0, 0.0),))
    return RouteGeometry(
        legs=(leg,), travel_mode="WALK", total_distance_m=1113.0, traffic_model="TRAFFIC_FREE"
    )


def _sample() -> SamplePoint:
    return SamplePoint(
        index=0,
        distance_m=100.0,
        lat=0.0,
        lng=0.001,
        heading_deg=90.0,
        kind="interval",
        image_url="https://example.test/thumb?yaw=0",
        pano_id="pano",
        status="ok",
    )


def test_decide_heading_ignores_links_without_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        shard, "choose_heading", lambda *a, **k: HeadingChoice(90, 0.0, "forward")
    )
    choice, forward, _links = shard._decide_heading(None, _sample(), _route(), None, "key")
    # session が無ければ links は LinkHeadingError。理由が残る。
    assert choice.error and "session" in choice.error.lower()
    assert forward == pytest.approx(90.0, abs=1.0)


def test_decide_heading_records_link_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def bad_links(*_args, **_kwargs):
        raise shard.LinkHeadingError("links が HTTP 500")

    monkeypatch.setattr(shard, "link_headings", bad_links)
    monkeypatch.setattr(
        shard, "choose_heading", lambda *a, **k: HeadingChoice(200, 0.8, "gemini")
    )
    choice, forward, _links = shard._decide_heading(None, _sample(), _route(), "sess", "key")
    assert choice.yaw == 200
    assert choice.source == "gemini"
    assert choice.error and "links" in choice.error
    assert forward == pytest.approx(90.0, abs=1.0)


def test_decide_heading_uses_links_when_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shard, "link_headings", lambda *a, **k: [(74, "a"), (220, "b")])
    monkeypatch.setattr(
        shard,
        "choose_link_heading",
        lambda client, sample, links, forward: HeadingChoice(220, 0.9, "link"),
    )
    choice, _forward, _links = shard._decide_heading(None, _sample(), _route(), "sess", "key")
    assert choice.yaw == 220
    assert choice.source == "link"
    assert choice.error is None


def test_decide_heading_reports_route_source_on_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shard, "link_headings", lambda *a, **k: [(160, "a"), (340, "b")])
    monkeypatch.setattr(
        shard,
        "choose_link_heading",
        lambda *a, **k: HeadingChoice(79, 1.0, "route", "前方にリンクが無い"),
    )
    choice, _forward, links = shard._decide_heading(None, _sample(), _route(), "sess", "key")
    # links はあるが yaw は路線方位。source を link と偽らない。
    assert choice.source == "route"
    assert links == [(160, "a"), (340, "b")]
