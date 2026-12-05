"""Google Routes API (v2:computeRoutes) クライアント。

FieldMask は CONTRACT-R3 B2 の 9 名（実 docs 確認済み）。**変えるのは FIELD_MASK と _parse の 1 箇所だけ**。
応答のキーが無いときは黙って空にせず RouteError（欠落を「ルート 0 本」に化かさない）。
例外は B2 が「欠落を許容」と決めた 5 フィールドだけ（None 扱い）。
"""
from __future__ import annotations

import json
from typing import Any, Sequence

import httpx

from streetview_route.providers.streetview import StreetViewClientImpl
from streetview_route.infra.env import DEFAULT_SERVER_KEY_ENV, resolve_server_key
from streetview_route.domain.errors import RouteError
from streetview_route.domain.types import (
    GeoMath,
    ImageParams,
    LegGeometry,
    Place,
    Point,
    ProbeResult,
    RouteGeometry,
    SamplePoint,
)

COMPUTE_ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"

MAX_INTERMEDIATES = 5
TRAVEL_MODES: tuple[str, ...] = ("WALK", "DRIVE")
TRAFFIC_MODELS: tuple[str, ...] = ("TRAFFIC_FREE", "BEST_GUESS")

# 既定 OVERVIEW は少数点。40〜100 m 間隔で道路上の点を求める用途には粗いので常に明示する。
# store.plan_cache_key の polyline_quality と同じ値（request に送る値が key に入る）。
POLYLINE_QUALITY = "HIGH_QUALITY"
# leg.endLocation を終端 maneuver として採用する許容（polyline 終端との差・度）
_END_MATCH_DEG = 5e-5  # 約 5 m

# CONTRACT-R3 B2 の最終 mask（9 名）。live 1 回で 400 を出さないための確定値。
# 各行は「何を確かめる字段か」。
FIELD_MASK_FIELDS: tuple[str, ...] = (
    "routes.distanceMeters",  # ルート全体の距離（見積サマリ）
    "routes.legs.distanceMeters",  # leg 単位の距離（leg 分裂の検出）
    "routes.legs.polyline.encodedPolyline",  # 道路中心に沿う点列（撮像点の母線）
    "routes.legs.startLocation",  # leg 開始点（欠落は許容）
    "routes.legs.endLocation",  # leg 終了点（欠落は許容）
    "routes.legs.steps.distanceMeters",  # step 長（欠落は許容）
    "routes.legs.steps.startLocation",  # step 境界＝maneuver 点（欠落は許容）
    "routes.legs.steps.endLocation",  # step 終了点（欠落は許容）
    "routes.legs.steps.navigationInstruction.maneuver",  # step が実在することの確認（無くても致命傷にしない）
)
FIELD_MASK = ",".join(FIELD_MASK_FIELDS)


def _close_deg(a: Point, b: Point, tolerance: float) -> bool:
    return abs(a[0] - b[0]) <= tolerance and abs(a[1] - b[1]) <= tolerance


def _snippet(obj: Any, limit: int = 600) -> str:
    if isinstance(obj, str):
        return obj[:limit]
    try:
        text = json.dumps(obj, ensure_ascii=False)
    except (TypeError, ValueError):
        text = repr(obj)
    return text[:limit]


def _field(obj: Any, key: str, where: str) -> Any:
    if not isinstance(obj, dict):
        raise RouteError(
            f"{where} が object でない（{type(obj).__name__}）",
            detail=_snippet(obj),
        )
    if key not in obj:
        raise RouteError(f"{where} に {key} が無い", detail=_snippet(obj))
    return obj[key]


def _as_float(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RouteError(f"{where} が数値でない: {value!r}")
    return float(value)


def _number_field(obj: Any, key: str, where: str) -> float:
    return _as_float(_field(obj, key, where), f"{where}.{key}")


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return float(raw.strip())
    except ValueError:
        # HTTP-date 形式は推測で数値化しない（数値を作らない）
        return None


def _error_detail(resp: httpx.Response) -> str:
    text = resp.text
    try:
        data = resp.json()
    except ValueError:
        return _snippet(text)
    message = ""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            message = str(err.get("message") or err.get("status") or "")
    return _snippet(f"{message} | {text}" if message else text)


class RoutesClientImpl:
    """compute_route の実装。geo は注入（client は polyline を自前復号しない）。"""

    def __init__(
        self,
        geo: GeoMath,
        *,
        client: httpx.Client | None = None,
        key: str | None = None,
        key_env: str = DEFAULT_SERVER_KEY_ENV,
        timeout_s: float = 30.0,
        streetview: StreetViewClientImpl | None = None,
        max_intermediates: int = MAX_INTERMEDIATES,
    ) -> None:
        if max_intermediates <= 0:
            raise ValueError(f"max_intermediates は正の整数: {max_intermediates!r}")
        self._geo = geo
        self._client = client
        self._owns_client = client is None
        self._key = key
        self._key_env = key_env
        self._timeout_s = timeout_s
        self._streetview = streetview
        self._max_intermediates = max_intermediates

    # ------------------------------------------------------------ 所有権

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
        self._client = None

    def __enter__(self) -> RoutesClientImpl:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _http(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        if not self._owns_client:
            raise RouteError("注入された httpx.Client は既に閉じられている")
        self._client = httpx.Client(timeout=self._timeout_s)
        return self._client

    def _api_key(self) -> str:
        return resolve_server_key(self._key, self._key_env)

    # ------------------------------------------------------------ computeRoutes

    def compute_route(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        traffic_model: str,
    ) -> RouteGeometry:
        # 入力の誤りは通信前に落とす（課金・レートを無駄にしない）
        if travel_mode not in TRAVEL_MODES:
            raise ValueError(f"travel_mode は {TRAVEL_MODES} のいずれか: {travel_mode!r}")
        if traffic_model not in TRAFFIC_MODELS:
            raise ValueError(f"traffic_model は {TRAFFIC_MODELS} のいずれか: {traffic_model!r}")
        if len(intermediates) > self._max_intermediates:
            raise ValueError(
                f"intermediates は最大 {self._max_intermediates} 件。"
                f"{len(intermediates)} 件指定された"
            )

        body = self._build_body(origin, destination, intermediates, travel_mode, traffic_model)
        headers = {
            "X-Goog-Api-Key": self._api_key(),
            "X-Goog-FieldMask": FIELD_MASK,
            "Content-Type": "application/json",
        }
        try:
            resp = self._http().post(COMPUTE_ROUTES_URL, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise RouteError(f"computeRoutes へ到達できず: {exc}") from exc

        if resp.status_code != 200:
            raise RouteError(
                f"computeRoutes HTTP {resp.status_code}",
                status_code=resp.status_code,
                detail=_error_detail(resp),
                retry_after_s=_retry_after(resp),
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise RouteError(
                "computeRoutes 応答が JSON でない",
                status_code=resp.status_code,
                detail=_snippet(resp.text),
            ) from exc

        return self._parse(payload, travel_mode=travel_mode, traffic_model=traffic_model)

    # RoutesClient Protocol は probe / build も要求する。実装は streetview 側に 1 つだけ置く。
    def probe_image_availability(self, lat: float, lng: float, params: ImageParams) -> ProbeResult:
        return self._streetview_client().probe_image_availability(lat, lng, params)

    def build_image_url(self, sample: SamplePoint, params: ImageParams) -> str:
        return self._streetview_client().build_image_url(sample, params)

    def _streetview_client(self) -> StreetViewClientImpl:
        """StreetView client は composition root が注入する。

        ここで自前生成すると HTTP client・key・timeout が二重管理になる。
        """
        if self._streetview is None:
            raise RouteError(
                "StreetView client が未注入。composition root（_wire）で配線する"
            )
        return self._streetview

    # ------------------------------------------------------------ request body

    @staticmethod
    def _location(place: Place) -> dict[str, Any]:
        # 座標があれば latLng。両方ある場合も latLng を優先（契約）。
        if place.has_coords:
            return {"location": {"latLng": {"latitude": place.lat, "longitude": place.lng}}}
        if place.address:
            return {"address": place.address}
        raise ValueError(f"place {place.label!r} に座標も address も無い")

    def _build_body(
        self,
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        traffic_model: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "origin": self._location(origin),
            "destination": self._location(destination),
            "travelMode": travel_mode,
            # 未知フィールドは API が拒否する（proto3 JSON）。B1 の 6 キー以外は送らない。
            # 既定 OVERVIEW は少数点なので、40〜100 m サンプリング用に HIGH_QUALITY を常時送る。
            "polylineQuality": POLYLINE_QUALITY,
        }
        if intermediates:
            # via=true は pass-through。付けないと stopover で legs が N+1 本に分裂し、
            # 穴検出・間隔制御の単位が崩れる。intermediates が無いときは絶対に付けない。
            body["intermediates"] = [
                {**self._location(p), "via": True} for p in intermediates
            ]
        if travel_mode == "DRIVE" and traffic_model == "BEST_GUESS":
            # trafficModel は routingPreference=TRAFFIC_AWARE_OPTIMAL のときだけ受け付けられる。
            # （素で trafficModel を送ると 400 INVALID_ARGUMENT）
            # TRAFFIC_FREE は送らない: 既定 TRAFFIC_UNAWARE は交通情報を使わず polyline が
            # 決定的になるので、cache key と実際の応答が一致する。
            body["routingPreference"] = "TRAFFIC_AWARE_OPTIMAL"
            body["trafficModel"] = "BEST_GUESS"
        return body

    # ------------------------------------------------------------ response

    def _parse(self, payload: Any, *, travel_mode: str, traffic_model: str) -> RouteGeometry:
        routes = _field(payload, "routes", "computeRoutes 応答")
        if not isinstance(routes, list) or not routes:
            raise RouteError("computeRoutes 応答の routes が空", detail=_snippet(payload))
        route = routes[0]
        total_distance_m = _number_field(route, "distanceMeters", "routes[0]")
        legs_raw = _field(route, "legs", "routes[0]")
        if not isinstance(legs_raw, list) or not legs_raw:
            raise RouteError("computeRoutes 応答の routes[0].legs が空", detail=_snippet(route))
        legs = tuple(self._parse_leg(leg, i) for i, leg in enumerate(legs_raw))
        return RouteGeometry(
            legs=legs,
            travel_mode=travel_mode,
            total_distance_m=total_distance_m,
            # WALK では trafficModel を送らないが、要求値は要求値として残す（勝手に書き換えない）
            traffic_model=traffic_model,
        )

    def _parse_leg(self, leg: Any, index: int) -> LegGeometry:
        where = f"routes[0].legs[{index}]"
        distance_m = _number_field(leg, "distanceMeters", where)

        polyline = _field(leg, "polyline", where)
        encoded = _field(polyline, "encodedPolyline", f"{where}.polyline")
        if not isinstance(encoded, str) or not encoded:
            raise RouteError(f"{where}.polyline.encodedPolyline が空", detail=_snippet(leg))
        try:
            points: tuple[Point, ...] = tuple(
                (float(p[0]), float(p[1])) for p in self._geo.decode_polyline(encoded)
            )
        except (ValueError, TypeError, IndexError) as exc:
            raise RouteError(
                f"{where} の polyline を復号できない: {exc}", detail=_snippet(encoded)
            ) from exc
        if not points:
            raise RouteError(f"{where} の polyline が 0 点", detail=_snippet(encoded))

        steps = _field(leg, "steps", where)
        if not isinstance(steps, list) or not steps:
            # B2: step が 1 つも無い leg は異常（歩行で 0 は無い）
            raise RouteError(f"{where}.steps が空", detail=_snippet(leg))
        # B2: steps[].startLocation の欠落は許容。取れた境界点だけ maneuver にする。
        maneuver_points = tuple(
            point
            for j, step in enumerate(steps)
            if (point := self._step_start(step, f"{where}.steps[{j}]")) is not None
        )
        # 終点も必ず撮る。steps は startLocation しか持たないため、最後の step の
        # 終点（= leg の endLocation）を maneuver に足す。欠落は許容。
        end = self._leg_end(leg, where)
        if (
            end is not None
            and (not maneuver_points or end != maneuver_points[-1])
            # 復号 polyline の終端と大きくずれる endLocation は採用しない
            # （sampler は maneuver が polyline 頂点上にある前提）
            and _close_deg(end, points[-1], _END_MATCH_DEG)
        ):
            maneuver_points = maneuver_points + (end,)
        return LegGeometry(points=points, distance_m=distance_m, maneuver_points=maneuver_points)

    def _leg_end(self, leg: Any, where: str) -> Point | None:
        """leg の endLocation（= 目的地）を返す。欠落は None。"""
        end = leg.get("endLocation") if isinstance(leg, dict) else None
        if not isinstance(end, dict):
            return None
        latlng = end.get("latLng")
        if not isinstance(latlng, dict):
            return None
        if "latitude" not in latlng or "longitude" not in latlng:
            return None
        return (
            _as_float(latlng["latitude"], f"{where}.endLocation.latLng.latitude"),
            _as_float(latlng["longitude"], f"{where}.endLocation.latLng.longitude"),
        )

    def _step_start(self, step: Any, where: str) -> Point | None:
        if not isinstance(step, dict):
            raise RouteError(f"{where} が object でない", detail=_snippet(step))
        # startLocation は既定値なら応答から省略されうる（A5）。無ければ None（例外にしない）。
        start = step.get("startLocation")
        if isinstance(start, dict):
            latlng = start.get("latLng")
            if isinstance(latlng, dict) and "latitude" in latlng and "longitude" in latlng:
                return (
                    _as_float(latlng["latitude"], f"{where}.startLocation.latLng.latitude"),
                    _as_float(latlng["longitude"], f"{where}.startLocation.latLng.longitude"),
                )
        # mask には入れていないが、実装が step polyline を返す場合は先頭点を使う
        polyline = step.get("polyline")
        if isinstance(polyline, dict):
            encoded = polyline.get("encodedPolyline")
            if isinstance(encoded, str) and encoded:
                decoded = self._geo.decode_polyline(encoded)
                if decoded:
                    return (float(decoded[0][0]), float(decoded[0][1]))
        # 境界点が取れなくても leg 自体は使える（step の存在は確認済み）
        return None
