"""Google Maps Web provider（無料モード。CONTRACT-R7）。

panoid はブラウザ（Playwright）でしか取れない。画像は key 無し HTTP で取れる。
だから実装は「ブラウザで panoid → HTTP で JPEG」。API key は参照しない。

ブラウザは注入できる（`browser=`）。テストは fake を差し込み、playwright を import しない。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Protocol, Sequence

import httpx

from streetview_route.infra.env import read_env
from streetview_route.domain.errors import ConfigError
from streetview_route.providers.base import ImageRef, PanoHit, ProviderError
from streetview_route.domain.types import Point, RouteGeometry, SamplePoint

PROVIDER_ID = "google_web"
LICENSE_ID = "google-maps-tos"
HOLE_LABEL = "Street View（google_web）"
ATTRIBUTION = "Google Maps"
PHOTO_ATTRIBUTION = "© Google"
PRICING_NOTE = (
    "google_web は API key 不使用・課金なし。画像は Google Maps Content（透かし込み）"
)
ATTRIBUTION_NOTE = (
    "google_web の画像は Google Maps Content。透かし（© Google）は消せない・"
    "トリミングで切れない。ページには「Google Maps」の表示を 1 行置く"
)

# R7 A1: panoid は location.href ではなく resource entries にしか出ないことがある。
MAPS_URL = "https://maps.google.com/maps?layer=c&cbll={lat:.7f},{lng:.7f}&cbp=12,0,0,0"
METADATA_URL = "https://maps.googleapis.com/maps/api/streetview/metadata"
TILE_HOST = "streetviewpixels-pa.clients6.google.com"
THUMB_URL = "https://streetviewpixels-pa.clients6.google.com/v1/thumbnail"
LH3_PREFIX = "https://lh3.googleusercontent.com/gpms-cs-s/"

# R7 A2: UA が無いと 403。key も cookie も要らない。
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)

# R7 A2: 実測 clamp。長辺 1024 上限、1:1 は 768 上限。
LIMIT_LONG_SIDE = 1024
LIMIT_SQUARE_SIDE = 768

JS_RESOURCE_NAMES = (
    "() => performance.getEntriesByType('resource').map((entry) => entry.name)"
)
PANOID_RE = re.compile(r"[?&]panoid=([A-Za-z0-9_-]+)")

PLAYWRIGHT_HINT = (
    "provider google_web には playwright が必要です"
    "（uv pip install --python .venv/bin/python playwright && "
    ".venv/bin/python -m playwright install chromium）"
)

POLL_INTERVAL_S = 0.1


class _Page(Protocol):
    def goto(self, url: str, **kwargs: Any) -> Any: ...

    def evaluate(self, expression: str) -> Any: ...

    def close(self) -> None: ...


class _Browser(Protocol):
    def new_page(self) -> _Page: ...

    def close(self) -> None: ...


def parse_image_size(text: str) -> tuple[int, int]:
    """`WxH` を parse して clamp 検証する。超過は ConfigError（暗黙の縮小をしない）。"""
    match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", text or "")
    if match is None:
        raise ConfigError(f"google_web: image_size {text!r} が WxH 形式でない")
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise ConfigError(f"google_web: image_size {text!r} が正の値でない")
    if not _size_allowed(width, height):
        raise ConfigError(
            f"google_web: image_size {width}×{height} は上限超過"
            f"（長辺 {LIMIT_LONG_SIDE}、1:1 は {LIMIT_SQUARE_SIDE}）"
        )
    return width, height


def _size_allowed(width: int, height: int) -> bool:
    if max(width, height) > LIMIT_LONG_SIDE:
        return False
    if width == height and width > LIMIT_SQUARE_SIDE:
        return False
    return True


def _extract(entries: Sequence[str]) -> tuple[str | None, str | None]:
    """resource entries から (panoid, lh3 template) を取り出す。"""
    panoid: str | None = None
    template: str | None = None
    for name in entries:
        if not isinstance(name, str):
            continue
        if panoid is None and TILE_HOST in name:
            match = PANOID_RE.search(name)
            if match is not None:
                panoid = match.group(1)
        elif template is None and name.startswith(LH3_PREFIX):
            template = name
    return panoid, template


class GoogleWebSource:
    """1 run = 1 provider。browser と page は run 内で使い回す。"""

    provider_id = PROVIDER_ID
    license_id = LICENSE_ID
    hole_label = HOLE_LABEL
    attribution_note = ATTRIBUTION_NOTE
    # A2: pano の位置は返らない。planner に「座標・距離の検証はできない」と伝える。
    reports_pano_position = False

    @property
    def probe_cache_tag(self) -> str:
        """probe cache の provider 識別子。

        metadata の有無で同じ点の ProbeResult の中身（座標・撮影日）が変わる。
        key 無しで保存した null を、key 有りの run が掴まないように分ける
        （key 自体は入れない。有無だけ）。run 中に env が変わっても tag は固定。
        """
        return self._probe_cache_tag

    def __init__(
        self,
        *,
        image_size: str,
        fov: int,
        pitch: int,
        settle_ms: int = 4000,
        probe_timeout_ms: int = 20000,
        blank_max_bytes: int = 4096,
        client: httpx.Client | None = None,
        browser: Any | None = None,
        key_env: str = "SVR_SERVER_KEY",
        metadata_enabled: bool = True,
        headless: bool = True,
        timeout_s: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._width, self._height = parse_image_size(image_size)
        self._fov = int(fov)
        self._pitch = int(pitch)
        self._settle_ms = max(0, int(settle_ms))
        self._probe_timeout_ms = int(probe_timeout_ms)
        self._blank_max_bytes = int(blank_max_bytes)
        self._client = client
        self._owns_client = client is None
        self._timeout_s = timeout_s
        self._browser = browser
        self._headless = bool(headless)
        self._page: _Page | None = None
        self._context: Any | None = None
        self._playwright: Any | None = None
        self._sleep = sleep
        self._clock = clock
        self._status: dict[tuple[float, float], str] = {}
        # R8 A6: metadata（無料 SKU）を併用して座標と撮影日を補う。key が無ければ skip。
        self._key_env = key_env
        self._metadata_enabled = bool(metadata_enabled)
        # key は生成時に確定（probe_cache_tag と同じ時点の値を使う。env 再読込しない）
        self._metadata_key = read_env(key_env) if self._metadata_enabled else None
        self._metadata_cache: dict[str, tuple[float | None, float | None, str | None, str | None]] = {}
        self._probe_cache_tag = (
            f"{PROVIDER_ID}:metadata={1 if self._metadata_key else 0}"
        )

    # ------------------------------------------------------------ 所有権

    def close(self) -> None:
        page, context, browser, playwright = (
            self._page,
            self._context,
            self._browser,
            self._playwright,
        )
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        if page is not None:
            try:
                page.close()
            except Exception:  # noqa: BLE001 - 後始末で例外を上に漏らさない
                pass
        if context is not None:
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:  # noqa: BLE001
                pass
        if self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001 - 後始末で例外を上に漏らさない
                pass
        self._client = None

    def __enter__(self) -> "GoogleWebSource":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self._timeout_s)
        return self._client

    # ------------------------------------------------------------ probe

    def plan_probes(
        self, route: RouteGeometry | None, points: Sequence[Point]
    ) -> list[PanoHit | None]:
        hits: list[PanoHit | None] = []
        for lat, lng in points:
            hits.append(self._probe_one(lat, lng))
        return hits

    def probe_status(self, lat: float, lng: float) -> str | None:
        return self._status.get(_key(lat, lng))

    def _probe_one(self, lat: float, lng: float) -> PanoHit | None:
        page = self._ensure_page()
        try:
            page.goto(
                MAPS_URL.format(lat=lat, lng=lng),
                wait_until="domcontentloaded",
                timeout=self._probe_timeout_ms,
            )
        except Exception as exc:  # noqa: BLE001 - 遷移失敗は黙って穴にしない
            raise ProviderError(
                f"google_web のページ遷移に失敗（{lat:.7f},{lng:.7f}）: {exc}"
            ) from exc
        entries = self._poll_entries(page)

        panoid, template = _extract(entries)
        if not panoid:
            self._status[_key(lat, lng)] = "panoid 無し"
            return None

        url = self._image_url(panoid, template, yaw=0.0)
        try:
            resp = self._http().get(url, headers={"User-Agent": USER_AGENT})
        except httpx.HTTPError as exc:
            raise ProviderError(f"google_web の画像へ到達できず: {exc}") from exc
        if resp.status_code in (400, 404):
            # その panoid では画像が返らない（リンク先の未読込 pano 等）。点の穴にする。
            self._status[_key(lat, lng)] = f"画像 HTTP {resp.status_code}"
            return None
        if resp.status_code != 200:
            raise ProviderError(
                f"google_web の画像が HTTP {resp.status_code}（UA 付きで再確認）",
                status_code=resp.status_code,
            )
        if len(resp.content) <= self._blank_max_bytes:
            # R7 A2: ユーザー投稿 pano の黒 stub（実測 1,760 B）。
            self._status[_key(lat, lng)] = "黒 stub（画像なし）"
            return None

        self._status[_key(lat, lng)] = "OK"
        pano_lat, pano_lng, captured_date, copyright_text = self._metadata(panoid)
        return PanoHit(
            pano_id=panoid,
            lat=pano_lat,
            lng=pano_lng,
            captured_date=captured_date,  # metadata が取れなければ None（推測しない）
            copyright=copyright_text,
            is_pano=True,
            raw_status="OK",
            thumb_url=template,
        )

    def _metadata(
        self, panoid: str
    ) -> tuple[float | None, float | None, str | None, str | None]:
        """Street View Static metadata（無料 SKU）で pano の座標と撮影日を補う。

        key が無ければ何もしない（画像取得は key 不要のまま）。ZERO_RESULTS 等は
        enrichment 無し（座標 None）。REQUEST_DENIED は設定異常なので ProviderError。
        """
        if not self._metadata_enabled:
            return (None, None, None, None)
        key = self._metadata_key
        if key is None:
            return (None, None, None, None)
        cached = self._metadata_cache.get(panoid)
        if cached is not None:
            return cached
        try:
            resp = self._http().get(
                METADATA_URL, params={"pano": panoid, "key": key}
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"google_web の metadata へ到達できず: {exc}") from exc
        if resp.status_code != 200:
            raise ProviderError(
                f"google_web の metadata が HTTP {resp.status_code}",
                status_code=resp.status_code,
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError("google_web の metadata が JSON でない") from exc
        if not isinstance(data, dict):
            raise ProviderError("google_web の metadata が object でない")
        status = data.get("status")
        if status in ("REQUEST_DENIED", "INVALID_REQUEST", "OVER_QUERY_LIMIT"):
            raise ProviderError(
                f"google_web の metadata が {status}", api_status=str(status)
            )
        if status != "OK":
            if status != "ZERO_RESULTS":
                # 未知 status を「pano 無し」に丸めない。cache もしない（次回やり直す）。
                raise ProviderError(
                    f"google_web の metadata が未知の status: {status!r}",
                    api_status=str(status),
                )
            result: tuple[float | None, float | None, str | None, str | None] = (
                None,
                None,
                None,
                None,
            )
            self._metadata_cache[panoid] = result
            return result
        location = data.get("location")
        lat = lng = None
        if isinstance(location, dict):
            lat = _as_float(location.get("lat"))
            lng = _as_float(location.get("lng"))
        date = data.get("date")
        copyright_text = data.get("copyright")
        result = (
            lat,
            lng,
            date if isinstance(date, str) else None,
            copyright_text if isinstance(copyright_text, str) else None,
        )
        self._metadata_cache[panoid] = result
        return result

    def _poll_entries(self, page: _Page) -> list[str]:
        deadline = self._clock() + self._settle_ms / 1000.0
        while True:
            try:
                entries = page.evaluate(JS_RESOURCE_NAMES)
            except Exception as exc:  # noqa: BLE001 - evaluate 失敗も ProviderError
                raise ProviderError(f"google_web の performance 取得に失敗: {exc}") from exc
            if not isinstance(entries, (list, tuple)):
                raise ProviderError(
                    "google_web の performance 応答が配列でない"
                    f"（{type(entries).__name__}）"
                )
            names = [name for name in entries if isinstance(name, str)]
            panoid, template = _extract(names)
            # panoid だけでは lh3 template を取り逃す。両方揃うまで待つ。
            if panoid is not None and template is not None:
                return names
            remaining = deadline - self._clock()
            if remaining <= 0:
                return names
            self._sleep(min(POLL_INTERVAL_S, remaining))

    # ------------------------------------------------------------ ブラウザ

    def _ensure_page(self) -> _Page:
        if self._page is not None:
            return self._page
        if self._browser is None:
            self._browser = self._launch()
        self._page = self._new_page(self._browser)
        return self._page

    def _new_page(self, browser: Any) -> _Page:
        # R7 A1 の実測条件（通常の Chrome UA・ja-JP）を再現しないと Google が
        # Street View を描画しない（headless 既定 UA では panoid が 1 つも出ない）。
        new_context = getattr(browser, "new_context", None)
        if callable(new_context):
            try:
                self._context = new_context(
                    user_agent=USER_AGENT,
                    locale="ja-JP",
                    viewport={"width": 1280, "height": 800},
                )
                return self._context.new_page()
            except Exception as exc:  # noqa: BLE001 - 起動失敗は環境異常
                self.close()
                raise ConfigError(
                    f"google_web のブラウザ context を作れない: {exc}"
                    "（.venv/bin/python -m playwright install chromium）"
                ) from exc
        try:
            return browser.new_page()
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise ConfigError(f"google_web の page を作れない: {exc}") from exc

    def _launch(self) -> Any:
        sync_playwright = _load_playwright()
        playwright = sync_playwright().start()
        try:
            browser = playwright.chromium.launch(headless=self._headless)
        except Exception as exc:  # noqa: BLE001
            try:
                playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            raise ConfigError(
                f"playwright の chromium を起動できない: {exc}"
                "（.venv/bin/python -m playwright install chromium）"
            ) from exc
        self._playwright = playwright
        return browser

    # ------------------------------------------------------------ 参照

    def image_ref(
        self, point: SamplePoint, hit: PanoHit | None, heading_deg: float
    ) -> ImageRef:
        if hit is None:
            if point.pano_id:
                # probe cache から復元した sample（lh3 template は cache に載らない）。
                # 画像は key 無しの streetviewpixels に落とす（黒 stub は probe で穴済み）。
                return ImageRef(
                    url=self._image_url(point.pano_id, None, yaw=heading_deg),
                    attribution=PHOTO_ATTRIBUTION,
                    provider_id=self.provider_id,
                )
            raise ProviderError("google_web: panoid が無い点の URL は作れない")
        return ImageRef(
            url=self._image_url(hit.pano_id, hit.thumb_url, yaw=heading_deg),
            attribution=PHOTO_ATTRIBUTION,
            provider_id=self.provider_id,
        )

    def _image_url(self, panoid: str, template: str | None, *, yaw: float) -> str:
        yaw_int = int(round(yaw)) % 360
        if template:
            match = re.search(r"=w\d+-h\d+", template)
            if match is not None:
                base = template[: match.start()]
            else:
                base = template.split("?", 1)[0]
            return (
                f"{base}=w{self._width}-h{self._height}-k-no"
                f"-pi{self._pitch}-ya{yaw_int}-ro0-fo{self._fov}"
            )
        params = (
            f"cb_client=maps_sv.tactile&panoid={panoid}"
            f"&w={self._width}&h={self._height}&yaw={yaw_int}&pitch={self._pitch}"
        )
        return f"{THUMB_URL}?{params}"

    def attribution_for(self, hit: PanoHit | None) -> str:
        return ATTRIBUTION

    def pricing_view(self) -> dict[str, Any]:
        # 実測された 0（null ではない）。無料上限は無い（API を使わない）。
        return {
            "unit_usd": {"image": 0.0},
            "free_month_caps": None,
            "note": PRICING_NOTE,
        }


def _load_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ConfigError(PLAYWRIGHT_HINT) from exc
    return sync_playwright


def _key(lat: float, lng: float) -> tuple[float, float]:
    return (round(lat, 7), round(lng, 7))


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)
