"""viewer のブラウザ統合テスト（Playwright + ローカル静的サーバ）。

- 実ブラウザで module 化した app.js が動くこと
- plan → 撮像点/距離の最小表示
- acquire が plan の image_params を送ること
- publish 失敗を「成功」と表示しないこと

Playwright / ブラウザが無い環境では skip（CI では install する）。
"""
from __future__ import annotations

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

VIEWER = Path(__file__).resolve().parents[1] / "viewer"

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

PLAN_PAYLOAD = {
    "plan": {
        "route": {
            "travel_mode": "DRIVE",
            "traffic_model": "TRAFFIC_FREE",
            "total_distance_m": 2381.0,
            "legs": [{"points": [[35.734, 139.752], [35.7195, 139.763]], "distance_m": 2381.0}],
        },
        "samples": [
            {
                "seq": 0,
                "lat": 35.734,
                "lng": 139.752,
                "heading_deg": 193.0,
                "kind": "maneuver",
                "status": "ok",
                "pano_id": "pano-0",
                "captured_date": "2024-01",
            }
        ],
        "estimated_images": 1,
        "dropped": 0,
        "warnings": [],
        "density": {"interval_m": 100.0, "target_images": 1},
    },
    "estimate": {
        "plan": {"counts_by_status": {"ok": 1, "hole": 0, "duplicate": 0}},
        "holes": [],
        "warnings": [],
    },
    "image_params": {
        "size": "640x640",
        "fov": 90,
        "pitch": 0,
        "radius_m": 50,
        "source": "outdoor",
        "return_error_code": True,
    },
}


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D401 - 出力を汚さない
        return


@pytest.fixture(scope="module")
def viewer_url():
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(_QuietHandler, directory=str(VIEWER))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def browser():
    try:
        with sync_playwright() as playwright:
            launched = playwright.chromium.launch()
            try:
                yield launched
            finally:
                launched.close()
    except Exception as exc:  # noqa: BLE001 - ブラウザ未導入は skip
        pytest.skip(f"Chromium を起動できない: {exc}")


def _new_page(browser, url: str):
    page = browser.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    # CDN（Leaflet / JSZip）はテストに不要。落としても planning UI は動く。
    page.route("https://unpkg.com/**", lambda route: route.abort())
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    page.route(
        "**/api/plan",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(PLAN_PAYLOAD),
        ),
    )
    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    return page, errors


def _plan(page) -> None:
    page.fill("#origin", "35.734009,139.752016")
    page.fill("#destination", "35.719521,139.763002")
    page.click("#plan")
    page.wait_for_selector("#plan-result:not([hidden])", timeout=15000)


def test_plan_shows_minimal_result(browser, viewer_url: str) -> None:
    page, errors = _new_page(browser, viewer_url)
    try:
        _plan(page)
        text = page.inner_text("#plan-result")
        assert "撮像点" in text
        assert "2381" in text
        # 正常時（穴・重複なし）は内訳を出さない
        assert "内訳" not in text
        assert errors == []
    finally:
        page.close()


def test_acquire_sends_image_params_and_reports_publish_failure(
    browser, viewer_url: str
) -> None:
    page, errors = _new_page(browser, viewer_url)
    sent: dict = {}
    publish_calls = {"n": 0}

    def acquire(route):
        sent.update(json.loads(route.request.post_data))
        items = sent.get("items") or []
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "run": sent.get("run"),
                    "results": [
                        {
                            "seq": item["seq"],
                            "status": "saved",
                            "bytes": 10,
                            "r2_key": f"runs/x/images/{item['seq']:04d}.jpg",
                            "r2_url": "/r2/x.jpg",
                        }
                        for item in items
                    ],
                }
            ),
        )

    def publish(route):
        publish_calls["n"] += 1
        route.fulfill(
            status=503,
            content_type="application/json",
            body='{"detail":"r2 down"}',
        )

    page.route("**/api/acquire", acquire)
    page.route("**/api/publish", publish)
    page.on("dialog", lambda dialog: dialog.accept())
    try:
        _plan(page)
        page.evaluate("document.getElementById('acquire-box').hidden = false")
        # Google Static は既定で非表示。テストでは出してから押す。
        page.evaluate("document.querySelector('.acquire-static').hidden = false")
        page.click("#acquire")
        page.wait_for_function(
            "() => document.getElementById('acquire-status').textContent.includes('manifest 保存失敗')",
            timeout=15000,
        )
        assert sent.get("image_params", {}).get("fov") == 90
        assert sent.get("items") and sent["items"][0]["pano_id"] == "pano-0"
        assert publish_calls["n"] == 2  # 1 回再試行してから失敗表示
        assert errors == []
    finally:
        page.close()


MANIFEST = {
    "items": [
        {"seq": 0, "status": "saved", "r2_key": "runs/r/images/0000.jpg"},
        {"seq": 1, "status": "saved", "r2_key": "runs/r/images/0001.jpg"},
        {
            "seq": 2,
            "status": "saved",
            "r2_key": "runs/r/images/0002.jpg",
            "heading_check": "low",
            "heading_score": 0.24,
        },
        {"seq": 3, "status": "saved", "r2_key": "runs/r/images/0003.jpg"},
    ]
}

AUDIT = {
    "items": [
        {"seq": 0, "width": {"width_m": 9.2, "confidence": 0.8}},
        {"seq": 1, "width": {"width_m": 3.2, "confidence": 0.7}},
        {"seq": 2, "width": {"width_m": 1.8, "confidence": 0.6}},
    ]
}


def test_width_badges_and_summary(browser, viewer_url: str) -> None:
    page = browser.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("https://unpkg.com/**", lambda route: route.abort())
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    page.route(
        "**/r2/runs/*/manifest.json",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(MANIFEST)
        ),
    )
    page.route(
        "**/r2/runs/*/road_audit.json",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(AUDIT)
        ),
    )
    try:
        page.goto(viewer_url + "?run=gh-test", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_selector("#acquire-results .acquire-card", timeout=15000)
        page.wait_for_timeout(500)
        labels = page.locator(".width-label").all_inner_texts()
        assert labels == ["9.2m", "3.2m", "1.8m", "—"]
        assert page.locator(".width-warn").count() == 2  # 3.2 と 1.8
        # 向きの検証に落ちた画像は「向き要確認」を出す
        assert page.locator(".heading-warn").count() == 1
        summary = page.inner_text("#acquire-width-summary")
        assert "1.8〜9.2m" in summary
        assert "要目視確認" in summary
        assert not page.is_disabled("#download-zip")  # 4枚すべて揃っている
        assert errors == []
    finally:
        page.close()
