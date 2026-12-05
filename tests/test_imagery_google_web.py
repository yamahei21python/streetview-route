"""R7: google_web provider のテスト。playwright は import しない（fake browser）。

画像は httpx.MockTransport。実ネットワーク禁止。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from streetview_route.domain.errors import ConfigError
from streetview_route.providers.base import ProviderError
from streetview_route.providers.google_web import (
    ATTRIBUTION,
    PHOTO_ATTRIBUTION,
    THUMB_URL,
    GoogleWebSource,
    parse_image_size,
)
from streetview_route.domain.types import SamplePoint

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "config.yaml"
PLAN_PATH = REPO_ROOT / "scripts" / "plan.py"

PANOID = "0EKfpaCwCO74FmTNUDwFzw"
LH3_BASE = "https://lh3.googleusercontent.com/gpms-cs-s/TOKEN"
LH3 = f"{LH3_BASE}=w1024-h768-k-no-pi0-ya12-ro0-fo100"
TILE = (
    "https://streetviewpixels-pa.clients6.google.com/v1/tile"
    f"?cb_client=maps_sv.tactile&panoid={PANOID}&x=1&y=2"
)

_spec = importlib.util.spec_from_file_location("plan_cli_web", PLAN_PATH)
assert _spec is not None and _spec.loader is not None
plan_cli = importlib.util.module_from_spec(_spec)
sys.modules["plan_cli_web"] = plan_cli
_spec.loader.exec_module(plan_cli)


# ---------------------------------------------------------------- fakes


class FakePage:
    def __init__(
        self,
        entries: list[str] | None = None,
        *,
        panoid_factory: Any = None,
        goto_error: Exception | None = None,
        evaluate_error: Exception | None = None,
        staged: list[list[str]] | None = None,
    ) -> None:
        self._entries = entries or []
        self._panoid_factory = panoid_factory
        self._goto_error = goto_error
        self._evaluate_error = evaluate_error
        self._staged = staged
        self.goto_urls: list[str] = []
        self.evaluate_calls = 0
        self.closed = False

    def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_urls.append(url)
        if self._goto_error is not None:
            raise self._goto_error

    def evaluate(self, expression: str) -> list[str]:
        assert "performance" in expression
        self.evaluate_calls += 1
        if self._evaluate_error is not None:
            raise self._evaluate_error
        if self._staged is not None:
            index = min(self.evaluate_calls - 1, len(self._staged) - 1)
            return list(self._staged[index])
        if self._panoid_factory is None:
            return list(self._entries)
        panoid = self._panoid_factory(len(self.goto_urls))
        return [f"{THUMB_URL}?cb_client=maps_sv.tactile&panoid={panoid}"]

    def close(self) -> None:
        self.closed = True


class FakeContext:
    def __init__(
        self, page: FakePage, browser: "FakeBrowser", *, page_error: Exception | None = None
    ) -> None:
        self.page = page
        self.browser = browser
        self._page_error = page_error
        self.closed = False

    def new_page(self) -> FakePage:
        if self._page_error is not None:
            raise self._page_error
        self.browser.new_page_calls += 1
        return self.page

    def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(
        self,
        page: FakePage,
        *,
        context_error: Exception | None = None,
        page_error: Exception | None = None,
    ) -> None:
        self.page = page
        self.new_page_calls = 0
        self.closed = False
        self.context_kwargs: dict[str, Any] | None = None
        self.contexts: list[FakeContext] = []
        self._context_error = context_error
        self._page_error = page_error

    def new_context(self, **kwargs: Any) -> FakeContext:
        if self._context_error is not None:
            raise self._context_error
        self.context_kwargs = kwargs
        context = FakeContext(self.page, self, page_error=self._page_error)
        self.contexts.append(context)
        return context

    def new_page(self) -> FakePage:
        self.new_page_calls += 1
        return self.page

    def close(self) -> None:
        self.closed = True


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class ImageFake:
    def __init__(
        self,
        *,
        status: int = 200,
        size: int = 70_000,
        metadata: dict[str, Any] | None = None,
        metadata_status: int = 200,
    ) -> None:
        self.status = status
        self.size = size
        self.metadata = metadata if metadata is not None else {"status": "ZERO_RESULTS"}
        self.metadata_status = metadata_status
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if "streetview/metadata" in str(request.url):
            return httpx.Response(self.metadata_status, json=self.metadata)
        body = b"\xff\xd8" + b"x" * max(0, self.size - 2)
        return httpx.Response(
            self.status, content=body, headers={"content-type": "image/jpeg"}
        )

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]

    def image_urls(self) -> list[str]:
        return [u for u in self.urls() if "streetview/metadata" not in u]

    def metadata_urls(self) -> list[str]:
        return [u for u in self.urls() if "streetview/metadata" in u]


def make_source(
    image_fake: ImageFake,
    page: FakePage,
    *,
    image_size: str = "640x640",
    settle_ms: int = 0,
) -> GoogleWebSource:
    return GoogleWebSource(
        image_size=image_size,
        fov=90,
        pitch=0,
        settle_ms=settle_ms,
        browser=FakeBrowser(page),
        client=httpx.Client(transport=image_fake.transport()),
        sleep=lambda _seconds: None,
    )


# ---------------------------------------------------------------- probe


def test_probe_extracts_panoid_and_prefers_lh3() -> None:
    image_fake = ImageFake()
    page = FakePage([TILE, LH3])
    source = make_source(image_fake, page)

    hits = source.plan_probes(None, [(35.72766, 139.76700)])

    assert len(hits) == 1
    hit = hits[0]
    assert hit is not None
    assert hit.pano_id == PANOID
    assert hit.captured_date is None  # 推測しない
    assert hit.thumb_url == LH3
    assert source.probe_status(35.72766, 139.76700) == "OK"

    assert page.goto_urls == [
        "https://maps.google.com/maps?layer=c&cbll=35.7276600,139.7670000&cbp=12,0,0,0"
    ]
    assert image_fake.requests, "黒 stub 判定のため 1 回は画像を取る"
    url = image_fake.urls()[0]
    assert url == f"{LH3_BASE}=w640-h640-k-no-pi0-ya0-ro0-fo90"


def test_probe_sends_chrome_user_agent_and_no_key() -> None:
    image_fake = ImageFake()
    source = make_source(image_fake, FakePage([TILE]))

    source.plan_probes(None, [(35.7, 139.7)])

    request = image_fake.requests[0]
    assert request.headers["user-agent"].startswith("Mozilla/5.0")
    assert "Chrome/" in request.headers["user-agent"]
    assert "key=" not in str(request.url)
    assert "key" not in request.url.params


def test_no_panoid_is_hole() -> None:
    image_fake = ImageFake()
    page = FakePage(["https://example.com/unrelated.js"])
    source = make_source(image_fake, page)

    hits = source.plan_probes(None, [(35.7, 139.7)])

    assert hits == [None]
    assert source.probe_status(35.7, 139.7) == "panoid 無し"
    assert image_fake.requests == []


def test_goto_failure_is_provider_error() -> None:
    source = make_source(
        ImageFake(), FakePage([TILE], goto_error=RuntimeError("timeout"))
    )

    with pytest.raises(ProviderError, match="ページ遷移"):
        source.plan_probes(None, [(35.7, 139.7)])


def test_blank_stub_is_hole() -> None:
    image_fake = ImageFake(size=1_760)  # R7 A2 実測の黒 stub
    source = make_source(image_fake, FakePage([TILE]))

    hits = source.plan_probes(None, [(35.7, 139.7)])

    assert hits == [None]
    assert source.probe_status(35.7, 139.7) == "黒 stub（画像なし）"


def test_image_http_error_is_provider_error() -> None:
    image_fake = ImageFake(status=403, size=10)
    source = make_source(image_fake, FakePage([TILE]))

    with pytest.raises(ProviderError):
        source.plan_probes(None, [(35.7, 139.7)])


@pytest.mark.parametrize("status", [400, 404])
def test_image_bad_panoid_is_hole(status: int) -> None:
    source = make_source(ImageFake(status=status, size=10), FakePage([TILE]))

    hits = source.plan_probes(None, [(35.7, 139.7)])

    assert hits == [None]
    assert source.probe_status(35.7, 139.7) == f"画像 HTTP {status}"


def test_streetviewpixels_fallback_without_lh3() -> None:
    image_fake = ImageFake()
    source = make_source(image_fake, FakePage([TILE]))

    hits = source.plan_probes(None, [(35.7, 139.7)])

    assert hits[0] is not None
    assert hits[0].thumb_url is None
    url = image_fake.urls()[0]
    assert url.startswith(THUMB_URL + "?")
    assert f"panoid={PANOID}" in url
    assert "w=640" in url and "h=640" in url


def test_page_and_browser_are_reused_across_points() -> None:
    page = FakePage([TILE])
    browser = FakeBrowser(page)
    image_fake = ImageFake()
    source = GoogleWebSource(
        image_size="640x640",
        fov=90,
        pitch=0,
        settle_ms=0,
        browser=browser,
        client=httpx.Client(transport=image_fake.transport()),
        sleep=lambda _seconds: None,
    )

    source.plan_probes(None, [(35.7, 139.7), (35.7001, 139.7001)])

    assert browser.new_page_calls == 1
    assert len(page.goto_urls) == 2


def test_browser_context_uses_chrome_ua_locale_viewport() -> None:
    page = FakePage([TILE])
    browser = FakeBrowser(page)
    source = GoogleWebSource(
        image_size="640x640",
        fov=90,
        pitch=0,
        settle_ms=0,
        browser=browser,
        client=httpx.Client(transport=ImageFake().transport()),
        sleep=lambda _seconds: None,
    )

    source.plan_probes(None, [(35.7, 139.7)])

    assert browser.context_kwargs is not None
    ua = browser.context_kwargs["user_agent"]
    assert ua.startswith("Mozilla/5.0")
    assert "Chrome/" in ua
    assert browser.context_kwargs["locale"] == "ja-JP"
    assert browser.context_kwargs["viewport"] == {"width": 1280, "height": 800}


def test_poll_waits_for_late_lh3_template() -> None:
    # panoid が先着、lh3 template が後着。片方で抜けると template を逃す。
    page = FakePage(staged=[[TILE], [TILE, LH3]])
    clock = FakeClock()
    source = GoogleWebSource(
        image_size="640x640",
        fov=90,
        pitch=0,
        settle_ms=1000,
        browser=FakeBrowser(page),
        client=httpx.Client(transport=ImageFake().transport()),
        sleep=clock.sleep,
        clock=clock,
    )

    hits = source.plan_probes(None, [(35.7, 139.7)])

    assert page.evaluate_calls == 2
    assert hits[0] is not None
    assert hits[0].thumb_url == LH3


def test_evaluate_failure_is_provider_error() -> None:
    page = FakePage([TILE], evaluate_error=RuntimeError("page crashed"))
    source = make_source(ImageFake(), page)

    with pytest.raises(ProviderError, match="performance"):
        source.plan_probes(None, [(35.7, 139.7)])


def test_evaluate_non_list_is_provider_error() -> None:
    page = FakePage([TILE])
    page.evaluate = lambda _expr: "not-a-list"  # type: ignore[assignment]
    source = make_source(ImageFake(), page)

    with pytest.raises(ProviderError, match="配列でない"):
        source.plan_probes(None, [(35.7, 139.7)])


def test_context_creation_failure_is_config_error_and_closes_browser() -> None:
    page = FakePage([TILE])
    browser = FakeBrowser(page, context_error=RuntimeError("no context"))
    source = GoogleWebSource(
        image_size="640x640",
        fov=90,
        pitch=0,
        settle_ms=0,
        browser=browser,
        client=httpx.Client(transport=ImageFake().transport()),
        sleep=lambda _seconds: None,
    )

    with pytest.raises(ConfigError, match="context"):
        source.plan_probes(None, [(35.7, 139.7)])
    assert browser.closed is True


def test_launch_failure_stops_playwright(monkeypatch: pytest.MonkeyPatch) -> None:
    from streetview_route.providers import google_web as gw

    class FakePW:
        def __init__(self) -> None:
            self.chromium = self
            self.stopped = False

        def start(self) -> "FakePW":
            return self

        def launch(self, **kwargs: Any) -> None:
            raise RuntimeError("chromium not installed")

        def stop(self) -> None:
            self.stopped = True

    playwright = FakePW()
    monkeypatch.setattr(gw, "_load_playwright", lambda: lambda: playwright)

    source = gw.GoogleWebSource(image_size="640x640", fov=90, pitch=0, settle_ms=0)
    with pytest.raises(ConfigError, match="chromium"):
        source.plan_probes(None, [(35.7, 139.7)])
    assert playwright.stopped is True
    assert source._browser is None


@pytest.mark.parametrize("status", [401, 429, 500])
def test_other_image_http_errors_are_provider_error(status: int) -> None:
    source = make_source(ImageFake(status=status, size=10), FakePage([TILE]))

    with pytest.raises(ProviderError) as excinfo:
        source.plan_probes(None, [(35.7, 139.7)])
    assert excinfo.value.status_code == status


# ---------------------------------------------------------------- 参照


def _sample(heading: float = 0.0) -> SamplePoint:
    return SamplePoint(
        index=0,
        distance_m=0.0,
        lat=35.7,
        lng=139.7,
        heading_deg=heading,
        kind="interval",
    )


def test_image_ref_uses_lh3_template_with_heading_pitch_fov() -> None:
    source = make_source(ImageFake(), FakePage([TILE, LH3]))
    hit = source.plan_probes(None, [(35.7, 139.7)])[0]
    assert hit is not None

    ref = source.image_ref(_sample(), hit, 45.6)

    assert ref.url == f"{LH3_BASE}=w640-h640-k-no-pi0-ya46-ro0-fo90"
    assert ref.provider_id == "google_web"
    assert ref.attribution == PHOTO_ATTRIBUTION
    assert source.attribution_for(hit) == ATTRIBUTION


def test_image_ref_without_hit_raises() -> None:
    source = make_source(ImageFake(), FakePage([TILE]))
    with pytest.raises(ProviderError):
        source.image_ref(_sample(), None, 0.0)


def test_image_ref_recovers_from_probe_cache_without_hit() -> None:
    # probe cache から復元した sample は hit を持たない（lh3 template も無い）。
    source = make_source(ImageFake(), FakePage([TILE]))
    sample = SamplePoint(
        index=0,
        distance_m=0.0,
        lat=35.7,
        lng=139.7,
        heading_deg=90.0,
        kind="interval",
        pano_id=PANOID,
    )

    ref = source.image_ref(sample, None, sample.heading_deg)

    assert ref.url.startswith(THUMB_URL + "?")
    assert f"panoid={PANOID}" in ref.url
    assert "yaw=90" in ref.url
    assert "key=" not in ref.url


# ---------------------------------------------------------------- サイズ


@pytest.mark.parametrize("size", ["640x640", "900x600", "1000x500", "1024x576", "640x1024"])
def test_size_within_clamp(size: str) -> None:
    width, height = (int(part) for part in size.split("x"))
    assert parse_image_size(size) == (width, height)


@pytest.mark.parametrize("size", ["1024x1024", "800x800", "1280x720", "1600x400"])
def test_size_over_clamp_is_config_error(size: str) -> None:
    with pytest.raises(ConfigError, match="上限超過"):
        parse_image_size(size)


def test_size_over_clamp_blocks_source_construction() -> None:
    with pytest.raises(ConfigError, match="上限超過"):
        GoogleWebSource(image_size="1024x1024", fov=90, pitch=0, browser=FakeBrowser(FakePage()))


# ---------------------------------------------------------------- 価格


def test_pricing_view_is_zero_and_has_no_caps() -> None:
    source = make_source(ImageFake(), FakePage([TILE]))
    view = source.pricing_view()

    assert view["unit_usd"] == {"image": 0.0}
    assert view["free_month_caps"] is None
    assert "google_web" in view["note"]
    assert "課金なし" in view["note"]


# ---------------------------------------------------------------- CLI


def _encode_value(value: int) -> str:
    v = ~(value << 1) if value < 0 else (value << 1)
    chunks: list[str] = []
    while v >= 0x20:
        chunks.append(chr((0x20 | (v & 0x1F)) + 63))
        v >>= 5
    chunks.append(chr(v + 63))
    return "".join(chunks)


def encode_polyline(points: list[tuple[float, float]]) -> str:
    out: list[str] = []
    prev_lat = 0
    prev_lng = 0
    for lat, lng in points:
        ilat = round(lat * 1e5)
        ilng = round(lng * 1e5)
        out.append(_encode_value(ilat - prev_lat))
        out.append(_encode_value(ilng - prev_lng))
        prev_lat, prev_lng = ilat, ilng
    return "".join(out)


START = (35.70000, 139.70000)
MID = (35.70000, 139.70250)
END = (35.70000, 139.70500)


def _routes_payload() -> dict:
    return {
        "routes": [
            {
                "distanceMeters": 452,
                "legs": [
                    {
                        "distanceMeters": 452,
                        "polyline": {
                            "encodedPolyline": encode_polyline([START, MID, END])
                        },
                        "steps": [
                            {
                                "distanceMeters": 226,
                                "startLocation": {
                                    "latLng": {
                                        "latitude": START[0],
                                        "longitude": START[1],
                                    }
                                },
                                "polyline": {
                                    "encodedPolyline": encode_polyline([START, MID])
                                },
                            },
                            {
                                "distanceMeters": 226,
                                "startLocation": {
                                    "latLng": {
                                        "latitude": MID[0],
                                        "longitude": MID[1],
                                    }
                                },
                                "polyline": {
                                    "encodedPolyline": encode_polyline([MID, END])
                                },
                            },
                        ],
                    }
                ],
            }
        ]
    }


class RoutesFake:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.urls.append(url)
        if "directions/v2:computeRoutes" in url:
            return httpx.Response(200, json=_routes_payload())
        raise AssertionError(f"想定外の HTTP 要求: {url}")


def test_cli_google_web_image_urls_have_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ルート形状は Routes API（key 必須）。google_web が key を使うのはそこだけ。
    monkeypatch.setenv("SVR_SERVER_KEY", "route-only-key")
    routes = RoutesFake()
    image_fake = ImageFake()
    page = FakePage(panoid_factory=lambda n: f"PANO{n:04d}")
    source = GoogleWebSource(
        image_size="640x640",
        fov=90,
        pitch=0,
        settle_ms=0,
        browser=FakeBrowser(page),
        client=httpx.Client(transport=image_fake.transport()),
        sleep=lambda _seconds: None,
    )
    out = tmp_path / "plan.json"

    code = plan_cli.main(
        [
            "--config",
            str(CONFIG_PATH),
            "--origin",
            "35.70000,139.70000",
            "--destination",
            "35.70000,139.70500",
            "--provider",
            "google_web",
            "--out",
            str(out),
        ],
        transport=routes.transport(),
        out_dir=tmp_path,
        image_source=source,
    )

    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["cost_estimate_usd"]["unit_usd"]["image"] == 0.0
    assert payload["cost_estimate_usd"]["this_plan_usd"]["image"] == 0.0
    assert payload["attribution"] == "Google Maps"
    # 画像エンドポイントに key が 1 つも無い（key は Routes と metadata だけ）
    image_urls = image_fake.image_urls()
    assert image_urls
    assert all("key=" not in url for url in image_urls)
    # CLI 終了時にブラウザ/page を閉じる
    assert source._browser is None
    assert page.closed is True


def test_cli_google_web_still_needs_routes_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # R7 の「key を要求しない」は画像取得の話。ルート形状の computeRoutes は key 必須。
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    routes = RoutesFake()
    source = GoogleWebSource(
        image_size="640x640",
        fov=90,
        pitch=0,
        settle_ms=0,
        browser=FakeBrowser(FakePage([TILE])),
        client=httpx.Client(transport=ImageFake().transport()),
        sleep=lambda _seconds: None,
    )

    code = plan_cli.main(
        [
            "--config",
            str(CONFIG_PATH),
            "--origin",
            "35.70000,139.70000",
            "--destination",
            "35.70000,139.70500",
            "--provider",
            "google_web",
            "--out",
            str(tmp_path / "plan.json"),
        ],
        transport=routes.transport(),
        out_dir=tmp_path,
        image_source=source,
    )

    assert code == 2
    assert "SVR_SERVER_KEY" in capsys.readouterr().err


def test_source_probes_without_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    image_fake = ImageFake()
    source = make_source(image_fake, FakePage([TILE]))

    hits = source.plan_probes(None, [(35.7, 139.7)])

    assert hits[0] is not None
    assert "key" not in image_fake.requests[0].url.params


def test_cli_google_web_without_playwright_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "route-only-key")
    # playwright 未インストールを再現（from playwright.sync_api import ... が ImportError）
    monkeypatch.setitem(sys.modules, "playwright", None)
    routes = RoutesFake()
    out = tmp_path / "plan.json"

    code = plan_cli.main(
        [
            "--config",
            str(CONFIG_PATH),
            "--origin",
            "35.70000,139.70000",
            "--destination",
            "35.70000,139.70500",
            "--provider",
            "google_web",
            "--out",
            str(out),
        ],
        transport=routes.transport(),
        out_dir=tmp_path,
    )

    assert code == 2
    err = capsys.readouterr().err
    assert "playwright が必要です" in err
    assert not out.exists()


# ---------------------------------------------------------------- metadata（無料 SKU）


METADATA_OK = {
    "status": "OK",
    "location": {"lat": 35.7, "lng": 139.7},
    "date": "2022-10",
    "copyright": "© 2026 Google",
}


def test_metadata_enriches_coords_date_copyright(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "meta-key")
    image_fake = ImageFake(metadata=METADATA_OK)
    source = make_source(image_fake, FakePage([TILE]))

    hit = source.plan_probes(None, [(35.7, 139.7)])[0]

    assert hit is not None
    assert hit.lat == pytest.approx(35.7)
    assert hit.lng == pytest.approx(139.7)
    assert hit.captured_date == "2022-10"
    assert hit.copyright == "© 2026 Google"

    metadata_urls = image_fake.metadata_urls()
    assert len(metadata_urls) == 1
    assert f"pano={PANOID}" in metadata_urls[0]
    assert "key=meta-key" in metadata_urls[0]


def test_metadata_is_cached_per_panoid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "meta-key")
    image_fake = ImageFake(metadata=METADATA_OK)
    source = make_source(image_fake, FakePage([TILE]))

    source.plan_probes(None, [(35.7, 139.7), (35.7001, 139.7001)])

    assert len(image_fake.metadata_urls()) == 1


def test_metadata_zero_results_keeps_nulls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "meta-key")
    image_fake = ImageFake(metadata={"status": "ZERO_RESULTS"})
    source = make_source(image_fake, FakePage([TILE]))

    hit = source.plan_probes(None, [(35.7, 139.7)])[0]

    assert hit is not None
    assert hit.lat is None and hit.lng is None
    assert hit.captured_date is None
    assert len(image_fake.metadata_urls()) == 1


def test_metadata_request_denied_is_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "bad-key")
    image_fake = ImageFake(metadata={"status": "REQUEST_DENIED"})
    source = make_source(image_fake, FakePage([TILE]))

    with pytest.raises(ProviderError, match="REQUEST_DENIED"):
        source.plan_probes(None, [(35.7, 139.7)])


def test_metadata_skipped_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    image_fake = ImageFake(metadata=METADATA_OK)
    source = make_source(image_fake, FakePage([TILE]))

    hit = source.plan_probes(None, [(35.7, 139.7)])[0]

    assert hit is not None and hit.captured_date is None
    assert image_fake.metadata_urls() == []


def test_metadata_unknown_status_is_provider_error_and_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SVR_SERVER_KEY", "meta-key")
    image_fake = ImageFake(metadata={"status": "SOMETHING_NEW"})
    source = make_source(image_fake, FakePage([TILE]))

    for _ in range(2):
        with pytest.raises(ProviderError, match="未知の status"):
            source.plan_probes(None, [(35.7, 139.7)])
    # 異常を cache しない（2 回とも問い合わせる）
    assert len(image_fake.metadata_urls()) == 2


def test_probe_cache_tag_changes_with_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SVR_SERVER_KEY", raising=False)
    without = make_source(ImageFake(), FakePage([TILE]))
    monkeypatch.setenv("SVR_SERVER_KEY", "meta-key")
    with_key = make_source(ImageFake(), FakePage([TILE]))

    assert without.probe_cache_tag == "google_web:metadata=0"
    assert with_key.probe_cache_tag == "google_web:metadata=1"


def test_metadata_key_snapshot_not_reread(monkeypatch: pytest.MonkeyPatch) -> None:
    # probe_cache_tag と実際の key がブレないよう、key は生成時に固定する。
    monkeypatch.setenv("SVR_SERVER_KEY", "key-at-init")
    image_fake = ImageFake(metadata=METADATA_OK)
    source = make_source(image_fake, FakePage([TILE]))
    monkeypatch.setenv("SVR_SERVER_KEY", "key-after-init")

    source.plan_probes(None, [(35.7, 139.7)])

    assert "key=key-at-init" in image_fake.metadata_urls()[0]
