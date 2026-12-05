#!/usr/bin/env python3
"""verify_apis.py — raw httpx による GCP API 診断床。

`svr` を import しない（svr が壊れていても通る）。stdlib + httpx のみ。
1 回の実行で「key / 有効化 / 請求先 / quota」を切り分ける。

検査順（無料 → 課金。この順を変えない。最初の失敗で停止）:
  1. Street View Static metadata      : 無課金。status と pano を見る
  2. Routes computeRoutes (v2)        : 課金 1 SKU。FieldMask は最小
  3. Street View Static 画像 1 枚      : --with-image のときだけ。return_error_code=true

終了コード:
  0 全通過
  2 key・認証（SVR_SERVER_KEY 無し / API_KEY_INVALID / referrer 制限 / key の API 制限）
  3 API 未有効化・請求先（API_DISABLED / has not been used / billing）
  4 429（RESOURCE_EXHAUSTED / OVER_QUERY_LIMIT）
  5 想定外の応答 shape（JSON でない・キー欠落・JPEG でない・到達不可）

key は env `SVR_SERVER_KEY` のみ。無ければ暗黙フォールバックせず exit 2。
key 文字列は stdout に出さない（last 4 文字だけ。ログに残りうる前提）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass

import httpx

METADATA_URL = "https://maps.googleapis.com/maps/api/streetview/metadata"
IMAGE_URL = "https://maps.googleapis.com/maps/api/streetview"
ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
FIELD_MASK = "routes.distanceMeters,routes.legs.distanceMeters"

# 既定ルート: 谷中 銀の鈴 → 根津神社（WALK）。座標は公園/神社の代表点。
# OSM 実測値。ルート test 用（谷中銀の鈴 → 根津神社 約 1.2 km 徒歩）。
DEFAULT_ORIGIN = (35.72766, 139.76700)  # 谷中銀の鈴（谷中銀座 西端・西日暮里 3 側の交差点、±30 m 近似）
DEFAULT_DESTINATION = (35.71997, 139.76066)  # 根津神社（文京区根津 1-9）
DEFAULT_ORIGIN_NAME = "谷中 銀の鈴"
DEFAULT_DESTINATION_NAME = "根津神社"

SERVICE_STREETVIEW = "street-view-image-backend.googleapis.com"
SERVICE_ROUTES = "routes.googleapis.com"

EXIT_OK = 0
EXIT_KEY = 2
EXIT_API = 3
EXIT_QUOTA = 4
EXIT_SHAPE = 5

TIMEOUT_S = 20.0
BODY_PREVIEW = 300


# ---------------------------------------------------------------- 表示 helper


def mask(key: str) -> str:
    """key は last 4 文字だけ出す。短すぎる場合は出さない。"""
    if len(key) < 8:
        return "...(8 文字未満につき非表示)"
    return "..." + key[-4:]


def redact(text: str, key: str) -> str:
    """応答本文に万一 key が混ざっても伏せる。"""
    if not text:
        return ""
    if key and key in text:
        return text.replace(key, mask(key))
    return text


def body_preview(resp: httpx.Response | None, key: str, body_text: str | None = None) -> str:
    raw = body_text if body_text is not None else (resp.text if resp is not None else "")
    flat = redact(raw, key).replace("\n", " ").replace("\r", " ").strip()
    if not flat:
        return "(本文なし)"
    if len(flat) > BODY_PREVIEW:
        return flat[:BODY_PREVIEW] + "…"
    return flat


def print_key_steps(project: str) -> None:
    print("key の取り出し方（手動。key 文字列はここに出さない）:")
    print(f"  gcloud services api-keys list --project={project} --format='value(displayName,name)'")
    print(
        f"  gcloud services api-keys get-key-string <NAME末尾のKEY_ID> "
        f"--project={project} --format='value(keyString)'"
    )
    print(f"  # 上の keyString を export SVR_SERVER_KEY='...' に入れる（Routes と Street View は 1 本）")


# ---------------------------------------------------------------- 失敗の語彙


@dataclass(frozen=True)
class Diagnosis:
    code: int
    vocabulary: str
    action: str


def diagnose(text: str, http_status: int | None, service: str, project: str | None) -> Diagnosis | None:
    """応答本文の文字列照合 → 語彙 + 対処 1 行（docs/gcp-setup.md §5 と同じ語）。

    順序に意味がある: API 未有効化 → 請求先 → key の API 制限 → 429 → key 不正 → referrer → 汎用拒否。
    """
    t = (text or "").lower()
    p = project or "<PROJECT>"

    if "has not been used" in t or "service_disabled" in t or "api_disabled" in t:
        return Diagnosis(
            EXIT_API,
            "API_DISABLED / SERVICE_DISABLED / 403 ... has not been used",
            f"gcloud services enable {service} --project={p}。有効化直後は 1〜5 分待つ",
        )

    if "billing" in t:
        return Diagnosis(
            EXIT_API,
            "BILLING_NOT_ENABLED / 403 ... billing",
            f"gcloud billing projects link {p} --billing-account=<ID>、Console の「お支払い」で状態確認",
        )

    if "not enabled for the key" in t or "api_key_service_blocked" in t:
        return Diagnosis(
            EXIT_KEY,
            "PERMISSION_DENIED + This API is not enabled for the key",
            "Console の key 編集で API 制限を追加（svr-route-server に Routes / Street View Static）",
        )

    if "resource_exhausted" in t or http_status == 429:
        return Diagnosis(
            EXIT_QUOTA,
            "429 RESOURCE_EXHAUSTED",
            "翌日まで待つ（日次 quota）。QPS 超過なら間隔を空ける",
        )

    if "api_key_invalid" in t or "api key not valid" in t:
        return Diagnosis(
            EXIT_KEY,
            "PERMISSION_DENIED + API_KEY_INVALID",
            f"gcloud services api-keys list --project={p} --format='value(displayName,name)' で対応確認",
        )

    if "referer" in t or "referrer" in t:
        return Diagnosis(
            EXIT_KEY,
            "PERMISSION_DENIED + referer / Requests from referer ... are blocked",
            "Console の HTTP リファラーに §3 の URL 形式を 1 行ずつ追加（gcloud 側は正規表現なので混同しない）",
        )

    if "request_denied" in t:
        return Diagnosis(
            EXIT_KEY,
            "REQUEST_DENIED",
            f"key の API 制限と参照元を確認: gcloud services api-keys list --project={p}",
        )

    if "invalid_argument" in t or "minimum required" in t or http_status == 400:
        return Diagnosis(
            EXIT_SHAPE,
            "400 INVALID_ARGUMENT + Routes",
            "latLng.latitude / longitude の数値型を確認し、X-Goog-FieldMask が付いていることを確認",
        )

    return None


def emit_failure(
    *,
    http_status: int | None,
    body: str,
    service: str,
    project: str | None,
    fallback_action: str,
) -> int:
    d = diagnose(body, http_status, service, project)
    if d is None:
        d = Diagnosis(EXIT_SHAPE, "想定外の応答 shape", fallback_action)
    if http_status is not None:
        print(f"       失敗: http {http_status}")
    print(f"       語彙: {d.vocabulary}")
    print(f"       対処: {d.action}")
    print(f"       応答: {body}")
    return d.code


def emit_transport_error(exc: httpx.HTTPError, *, note: str) -> int:
    # 例外文字列には URL（key 入り）が含まれうるので type 名だけ出す。
    print(f"       失敗: 到達不可 ({type(exc).__name__})")
    print("       語彙: 接続不可（DNS / プロキシ / タイムアウト）")
    print(f"       対処: {note}")
    return EXIT_SHAPE


# ---------------------------------------------------------------- 地点パース


def parse_lat_lng(text: str) -> tuple[float, float]:
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"地点の形式が不正: {text!r}（'lat,lng' のみ）")
    try:
        lat = float(parts[0])
        lng = float(parts[1])
    except ValueError:
        raise ValueError(f"地点の形式が不正: {text!r}（'lat,lng' のみ）") from None
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"緯度が範囲外: {lat}（-90..90）")
    if not (-180.0 <= lng <= 180.0):
        raise ValueError(f"経度が範囲外: {lng}（-180..180）")
    return lat, lng


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="verify_apis.py",
        description="GCP API（Street View Static / Routes）を raw httpx で 1 回だけ叩いて切り分ける。svr を import しない。",
    )
    parser.add_argument("--project", default=None, metavar="ID", help="表示用。key 取得手順を出す")
    parser.add_argument(
        "--with-image",
        action="store_true",
        help="付けたときだけ画像 1 枚（既定は画像 0 = 課金は computeRoutes 1 回のみ）",
    )
    parser.add_argument(
        "--origin",
        default=None,
        metavar="LAT,LNG",
        help=(
            f"既定: {DEFAULT_ORIGIN_NAME} {DEFAULT_ORIGIN[0]:.5f},{DEFAULT_ORIGIN[1]:.5f}"
            "（OSM 実測。谷中銀の鈴→根津神社 約 1.2 km 徒歩）"
        ),
    )
    parser.add_argument(
        "--destination",
        default=None,
        metavar="LAT,LNG",
        help=f"既定: {DEFAULT_DESTINATION_NAME} {DEFAULT_DESTINATION[0]:.5f},{DEFAULT_DESTINATION[1]:.5f}（OSM 実測）",
    )
    args = parser.parse_args(argv)
    try:
        args.origin_ll = parse_lat_lng(args.origin) if args.origin else DEFAULT_ORIGIN
        args.destination_ll = parse_lat_lng(args.destination) if args.destination else DEFAULT_DESTINATION
    except ValueError as exc:
        parser.error(str(exc))
    args.origin_label = f"--origin {args.origin}" if args.origin else f"{DEFAULT_ORIGIN_NAME}（既定）"
    args.destination_label = (
        f"--destination {args.destination}" if args.destination else f"{DEFAULT_DESTINATION_NAME}（既定）"
    )
    return args


# ---------------------------------------------------------------- 検査 1: metadata


def step_metadata(client: httpx.Client, key: str, lat: float, lng: float, project: str | None) -> int:
    print(f"[1/3] Street View metadata（無課金）  {lat:.5f},{lng:.5f}")
    params = {"location": f"{lat:.6f},{lng:.6f}", "key": key}
    try:
        resp = client.get(METADATA_URL, params=params)
    except httpx.HTTPError as exc:
        return emit_transport_error(exc, note="ネットワーク/DNS/プロキシを確認（この検査は課金 0）")

    text = redact(resp.text, key)
    try:
        data = json.loads(text)
    except ValueError:
        data = None

    status = data.get("status") if isinstance(data, dict) else None

    if resp.status_code == 200 and status == "OK":
        pano = data.get("pano") or "-"
        print(f"        OK  status=OK pano={pano}")
        return EXIT_OK

    if status == "ZERO_RESULTS" or status == "NOT_FOUND":
        print(f"       失敗: http {resp.status_code} status={status}")
        print("       語彙: パノラマ無し（ZERO_RESULTS / NOT_FOUND）")
        print(
            "       対処: この座標にパノラマが無い → metadata で status != OK を除外"
            "（§5「Street View が灰色画像」）。--origin を最寄りのパノラマ座標に変えて再実行"
        )
        print(f"       応答: {body_preview(resp, key, text)}")
        return EXIT_SHAPE

    if status == "OVER_DAILY_LIMIT":
        print(f"       失敗: http {resp.status_code} status={status}")
        print("       語彙: BILLING_NOT_ENABLED / 403 ... billing")
        print(
            f"       対処: gcloud billing projects link {project or '<PROJECT>'} --billing-account=<ID>、"
            "Console の「お支払い」で状態確認"
        )
        print(f"       応答: {body_preview(resp, key, text)}")
        return EXIT_API

    if status == "OVER_QUERY_LIMIT":
        print(f"       失敗: http {resp.status_code} status={status}")
        print("       語彙: 429 RESOURCE_EXHAUSTED")
        print("       対処: 翌日まで待つ（日次 quota）。QPS 超過なら間隔を空ける")
        print(f"       応答: {body_preview(resp, key, text)}")
        return EXIT_QUOTA

    return emit_failure(
        http_status=resp.status_code,
        body=body_preview(resp, key, text),
        service=SERVICE_STREETVIEW,
        project=project,
        fallback_action="metadata の status が OK でない。応答本文を保存して確認（key は出さない）",
    )


# ---------------------------------------------------------------- 検査 2: routes


def step_routes(
    client: httpx.Client,
    key: str,
    origin: tuple[float, float],
    destination: tuple[float, float],
    origin_label: str,
    destination_label: str,
    project: str | None,
) -> int:
    o_lat, o_lng = origin
    d_lat, d_lng = destination
    print(f"[2/3] computeRoutes（課金 SKU 1 回）  {origin_label} -> {destination_label}  WALK")
    payload = {
        "origin": {"location": {"latLng": {"latitude": o_lat, "longitude": o_lng}}},
        "destination": {"location": {"latLng": {"latitude": d_lat, "longitude": d_lng}}},
        "travelMode": "WALK",
    }
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": FIELD_MASK,
    }
    try:
        resp = client.post(ROUTES_URL, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        return emit_transport_error(exc, note="routes.googleapis.com へ到達できない。ネットワーク/VPC を確認")

    text = redact(resp.text, key)

    if resp.status_code != 200:
        return emit_failure(
            http_status=resp.status_code,
            body=body_preview(resp, key, text),
            service=SERVICE_ROUTES,
            project=project,
            fallback_action="応答本文に §5 の語彙が無い。X-Goog-FieldMask と travelMode を確認",
        )

    try:
        data = json.loads(text)
    except ValueError:
        return emit_failure(
            http_status=resp.status_code,
            body=body_preview(resp, key, text),
            service=SERVICE_ROUTES,
            project=project,
            fallback_action="200 だが JSON でない。応答本文を保存して確認",
        )

    routes = data.get("routes") if isinstance(data, dict) else None
    if not isinstance(routes, list) or not routes:
        return emit_failure(
            http_status=resp.status_code,
            body=body_preview(resp, key, text),
            service=SERVICE_ROUTES,
            project=project,
            fallback_action="200 だが routes が空/欠落（shape 想定外）。origin/destination と FieldMask を確認",
        )

    route0 = routes[0] if isinstance(routes[0], dict) else {}
    distance = route0.get("distanceMeters")
    if not isinstance(distance, int):
        return emit_failure(
            http_status=resp.status_code,
            body=body_preview(resp, key, text),
            service=SERVICE_ROUTES,
            project=project,
            fallback_action="routes[0].distanceMeters が数値でない。FieldMask は "
            + FIELD_MASK
            + " を送っている",
        )

    legs = route0.get("legs")
    leg_count = len(legs) if isinstance(legs, list) else 0
    leg_sum = None
    if isinstance(legs, list):
        vals = [leg.get("distanceMeters") for leg in legs if isinstance(leg, dict)]
        if vals and all(isinstance(v, int) for v in vals):
            leg_sum = sum(vals)

    print(f"        OK  distanceMeters={distance} m  legs={leg_count}")
    if leg_sum is not None:
        print(f"        legs 合計 distanceMeters={leg_sum} m")
    return EXIT_OK


# ---------------------------------------------------------------- 検査 3: image


def step_image(client: httpx.Client, key: str, lat: float, lng: float, project: str | None) -> int:
    print(f"[3/3] Street View 画像 1 枚（課金 SKU 1 回）  {lat:.5f},{lng:.5f}  return_error_code=true")
    params = {
        "size": "640x640",
        "location": f"{lat:.6f},{lng:.6f}",
        "return_error_code": "true",
        "key": key,
    }
    try:
        resp = client.get(IMAGE_URL, params=params)
    except httpx.HTTPError as exc:
        return emit_transport_error(exc, note="画像ホストへ到達できない。ネットワーク/プロキシを確認")

    content = resp.content or b""
    content_type = resp.headers.get("content-type", "-")
    is_jpeg = len(content) >= 2 and content[0:2] == b"\xff\xd8"

    if resp.status_code == 200 and is_jpeg:
        print(f"        OK  JPEG {len(content)} bytes  content-type={content_type}")
        return EXIT_OK

    if resp.status_code == 200 and not is_jpeg:
        print(f"       失敗: http 200 だが JPEG でない {len(content)} bytes  content-type={content_type}")
        print("       語彙: 想定外の応答 shape（JPEG マジックバイトなし）")
        print("       対処: 応答本文（HTML/JSON）を保存して確認。size/location の形式を確認")
        print(f"       応答: {body_preview(resp, key, resp.text)}")
        return EXIT_SHAPE

    text = redact(resp.text, key)
    return emit_failure(
        http_status=resp.status_code,
        body=body_preview(resp, key, text),
        service=SERVICE_STREETVIEW,
        project=project,
        fallback_action="return_error_code=true の本文を確認。§5 の語彙に無い応答",
    )


# ---------------------------------------------------------------- main


def run(args: argparse.Namespace) -> int:
    key = (os.environ.get("SVR_SERVER_KEY") or "").strip()
    if not key:
        print("key が無い: 環境変数 SVR_SERVER_KEY が未設定（暗黙のフォールバックはしない）")
        if args.project:
            print_key_steps(args.project)
        return EXIT_KEY

    print(
        f"verify_apis: key={mask(key)} (len={len(key)})  project={args.project or '-'}  "
        f"with_image={'yes' if args.with_image else 'no'}"
    )

    origin = args.origin_ll
    destination = args.destination_ll

    with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False) as client:
        code = step_metadata(client, key, origin[0], origin[1], args.project)
        if code != EXIT_OK:
            return code

        code = step_routes(
            client,
            key,
            origin,
            destination,
            args.origin_label,
            args.destination_label,
            args.project,
        )
        if code != EXIT_OK:
            return code

        if args.with_image:
            code = step_image(client, key, origin[0], origin[1], args.project)
            if code != EXIT_OK:
                return code
        else:
            print("[3/3] 画像: skip（--with-image 無し → 画像 0 枚 = 課金 0）")

    if args.project:
        print_key_steps(args.project)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    code = run(args)
    if code == EXIT_OK:
        print("結果: 全通過 (exit 0)")
    else:
        print(f"結果: 失敗 (exit {code})")
    print("課金注意: 2 は 1 回の課金 SKU。1 と（--with-image 無しの）画像は課金 0")
    return code


if __name__ == "__main__":
    sys.exit(main())
