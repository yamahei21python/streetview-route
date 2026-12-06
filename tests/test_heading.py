"""heading 決定の失敗分類。リンク/Gemini の失敗を黙って捨てない。"""
from __future__ import annotations

import httpx
import pytest

from streetview_route.domain.types import SamplePoint
from streetview_route.jobs import heading as h


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _sample() -> SamplePoint:
    return SamplePoint(
        index=0,
        distance_m=0.0,
        lat=35.0,
        lng=139.0,
        heading_deg=90.0,
        kind="interval",
        image_url="https://example.test/thumb?yaw=0",
        pano_id="pano",
        status="ok",
    )


def test_link_headings_raises_on_http_error() -> None:
    with _client(lambda request: httpx.Response(502, text="bad")) as client:
        with pytest.raises(h.LinkHeadingError):
            h.link_headings(client, "session", "key", "pano")


def test_link_headings_raises_without_session() -> None:
    with _client(lambda request: httpx.Response(200, json={})) as client:
        with pytest.raises(h.LinkHeadingError):
            h.link_headings(client, None, "key", "pano")


def test_link_headings_returns_links() -> None:
    payload = {
        "links": [
            {"panoId": "a", "heading": 73.6},
            {"panoId": "b", "heading": 220.2},
        ]
    }
    with _client(lambda request: httpx.Response(200, json=payload)) as client:
        links = h.link_headings(client, "session", "key", "pano")
    assert links == [(74, "a"), (220, "b")]


def test_gemini_road_probability_raises_on_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def handler(request: httpx.Request) -> httpx.Response:
        if "decisions" in str(request.url):
            return httpx.Response(500, text="boom")
        return httpx.Response(200, content=b"jpeg")

    with _client(handler) as client:
        with pytest.raises(h.GeminiError):
            h.gemini_road_probability(client, "https://example.test/a.jpg")


def test_choose_link_heading_falls_back_to_forward_on_gemini_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def handler(request: httpx.Request) -> httpx.Response:
        if "decisions" in str(request.url):
            return httpx.Response(500, text="boom")
        return httpx.Response(200, content=b"jpeg")

    with _client(handler) as client:
        choice = h.choose_link_heading(
            client, _sample(), [(10, "a"), (200, "b")], forward=190
        )
    assert choice.source == "link"
    assert choice.yaw == 200
    assert choice.error and "Gemini" in choice.error


def test_choose_heading_records_error_when_everything_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with _client(handler) as client:
        choice = h.choose_heading(client, _sample(), forward=90)
    assert choice.source == "forward"
    assert choice.yaw == 90
    assert choice.error


def test_route_forward_heading_returns_bearing() -> None:
    # 東向きの直線。30m 先は東（90度）。
    from streetview_route.domain.types import LegGeometry, RouteGeometry

    leg = LegGeometry(
        points=((0.0, 0.0), (0.0, 0.01)), distance_m=1113.0, maneuver_points=((0.0, 0.0),)
    )
    route = RouteGeometry(
        legs=(leg,), travel_mode="WALK", total_distance_m=1113.0, traffic_model="TRAFFIC_FREE"
    )
    sample = SamplePoint(
        index=0, distance_m=100.0, lat=0.0, lng=0.001, heading_deg=90.0, kind="interval"
    )
    assert h.route_forward_heading(route, sample) == pytest.approx(90.0, abs=1.0)


def test_choose_link_heading_ignores_slightly_better_backward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直進路では前後どちらも道路に見える。確率の僅差で逆向きを選ばない。"""
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def fake(client, url):  # noqa: ANN001 - test double
        return 0.95 if "yaw=229" in url else 0.90

    monkeypatch.setattr(h, "gemini_road_probability", fake)
    with _client(lambda request: httpx.Response(200, content=b"jpeg")) as client:
        choice = h.choose_link_heading(
            client, _sample(), [(49, "fwd"), (229, "back")], forward=49
        )
    assert choice.yaw == 49


def test_choose_link_heading_ignores_side_street(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def fake(client, url):  # noqa: ANN001 - test double
        return 0.99 if "yaw=139" in url else 0.60

    monkeypatch.setattr(h, "gemini_road_probability", fake)
    with _client(lambda request: httpx.Response(200, content=b"jpeg")) as client:
        choice = h.choose_link_heading(
            client, _sample(), [(49, "fwd"), (139, "side")], forward=49
        )
    assert choice.yaw == 49


def test_choose_link_heading_uses_route_when_only_side_streets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """交差点で側道リンクしか無いときは路線の方位を使う。"""
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def fake(client, url):  # noqa: ANN001 - test double
        return 0.95

    monkeypatch.setattr(h, "gemini_road_probability", fake)
    with _client(lambda request: httpx.Response(200, content=b"jpeg")) as client:
        choice = h.choose_link_heading(
            client, _sample(), [(139, "a"), (319, "b")], forward=52
        )
    assert choice.source == "route"
    assert choice.yaw == 52


def test_reaim_candidates_ordered_by_forward_without_primary() -> None:
    candidates = h.reaim_candidates(79, [160, 340], 82)
    assert 79 not in candidates
    assert candidates[:2] == [127, 37]  # forward±45（forward 82）
    assert len(candidates) <= h.REAIM_MAX_CANDIDATES


def test_choose_reaim_keeps_primary_when_it_is_road() -> None:
    assert h.choose_reaim(79, 0.9, [(160, 0.95)]) == 79


def test_choose_reaim_takes_first_candidate_over_threshold() -> None:
    assert h.choose_reaim(79, 0.1, [(160, 0.2), (37, 0.7)]) == 37


def test_choose_reaim_takes_best_when_none_pass() -> None:
    assert h.choose_reaim(79, 0.3, [(160, 0.2), (37, 0.4)]) == 37


def test_choose_reaim_keeps_primary_without_improvement() -> None:
    assert h.choose_reaim(79, 0.3, [(160, 0.1)]) == 79


def test_check_heading_ok_when_not_suspect() -> None:
    assert h.check_heading(False, None) == "ok"


def test_check_heading_unverified_without_score() -> None:
    assert h.check_heading(True, None) == "unverified"


def test_check_heading_low_below_threshold() -> None:
    assert h.check_heading(True, h.REAIM_MIN_PROBABILITY - 0.1) == "low"


def test_check_heading_ok_at_threshold() -> None:
    assert h.check_heading(True, h.REAIM_MIN_PROBABILITY) == "ok"
