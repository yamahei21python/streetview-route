"""Street View Static API クライアント。

- metadata: 無料 probe。画像 SKU を消費しない。
- build_image_url: URL を組むだけ。**ここで fetch しない**（fetch は呼び出し側が guard を通してから）。
"""
from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import urlencode

import httpx

from streetview_route.infra.env import DEFAULT_SERVER_KEY_ENV, resolve_server_key
from streetview_route.domain.errors import StreetViewError
from streetview_route.domain.types import ImageParams, ProbeResult, SamplePoint

STREETVIEW_IMAGE_URL = "https://maps.googleapis.com/maps/api/streetview"
STREETVIEW_METADATA_URL = "https://maps.googleapis.com/maps/api/streetview/metadata"

STATUS_OK = "OK"
STATUS_ZERO_RESULTS = "ZERO_RESULTS"


def _snippet(obj: Any, limit: int = 600) -> str:
    text = obj if isinstance(obj, str) else repr(obj)
    return text[:limit]


def _num_param(value: float, name: str) -> str:
    """数値を URL 用に。丸めはしない（精度を黙って落とさない）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} は数値: {value!r}")
    text = repr(float(value))
    if text.endswith(".0"):
        text = text[:-2]
    return text


def _int_param(value: int, name: str) -> str:
    """int 以外を黙って切り捨てない。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} は int: {value!r}")
    return str(value)


def _latlng_param(lat: float, lng: float) -> str:
    return f"{_num_param(lat, 'lat')},{_num_param(lng, 'lng')}"


class StreetViewClientImpl:
    """httpx.Client は注入可能。既定は自前生成し、自前生成のときだけ close する。"""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        key: str | None = None,
        key_env: str = DEFAULT_SERVER_KEY_ENV,
        timeout_s: float = 30.0,
    ) -> None:
        self._client = client
        self._owns_client = client is None
        self._key = key
        self._key_env = key_env
        self._timeout_s = timeout_s

    # ------------------------------------------------------------ 所有権

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
        self._client = None

    def __enter__(self) -> StreetViewClientImpl:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _http(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        if not self._owns_client:
            raise StreetViewError("注入された httpx.Client は既に閉じられている")
        self._client = httpx.Client(timeout=self._timeout_s)
        return self._client

    def _api_key(self) -> str:
        return resolve_server_key(self._key, self._key_env)

    # ------------------------------------------------------------ metadata probe

    def probe_image_availability(self, lat: float, lng: float, params: ImageParams) -> ProbeResult:
        query: list[tuple[str, str]] = [
            ("location", _latlng_param(lat, lng)),
            ("radius", _int_param(params.radius_m, "radius_m")),
            ("source", params.source),
            ("key", self._api_key()),
        ]
        try:
            resp = self._http().get(STREETVIEW_METADATA_URL, params=query)
        except httpx.HTTPError as exc:
            raise StreetViewError(f"streetview/metadata へ到達できず: {exc}") from exc

        if resp.status_code != 200:
            raise StreetViewError(
                f"streetview/metadata HTTP {resp.status_code}",
                status_code=resp.status_code,
                api_status=None,
            )

        payload = self._json_object(resp, "streetview/metadata")
        status = payload.get("status")
        if not isinstance(status, str) or not status:
            raise StreetViewError(
                "streetview/metadata 応答に status が無い",
                status_code=resp.status_code,
                api_status=None,
            )

        # ZERO_RESULTS は「その地点に無い」という正常な答え。例外にしない。
        if status == STATUS_ZERO_RESULTS:
            return ProbeResult(found=False, raw_status=status)

        if status != STATUS_OK:
            raise StreetViewError(
                f"streetview/metadata status={status}",
                status_code=resp.status_code,
                api_status=status,
            )

        pano_id = payload.get("pano_id")
        if not isinstance(pano_id, str) or not pano_id:
            raise StreetViewError(
                "streetview/metadata status=OK なのに pano_id が無い",
                status_code=resp.status_code,
                api_status=status,
            )
        location = payload.get("location")
        if not isinstance(location, dict):
            raise StreetViewError(
                "streetview/metadata status=OK なのに location が無い",
                status_code=resp.status_code,
                api_status=status,
            )
        pano_lat = self._location_num(location, "lat", status)
        pano_lng = self._location_num(location, "lng", status)

        date = payload.get("date")
        copyright_ = payload.get("copyright")
        # date / copyright は無いことがある（公式仕様上 optional）。欠落を失敗にしない。
        return ProbeResult(
            found=True,
            pano_id=pano_id,
            pano_lat=pano_lat,
            pano_lng=pano_lng,
            captured_date=date if isinstance(date, str) and date else None,
            copyright=copyright_ if isinstance(copyright_, str) and copyright_ else None,
            raw_status=status,
        )

    # ------------------------------------------------------------ image URL

    def build_image_url(self, sample: SamplePoint, params: ImageParams) -> str:
        """URL 文字列だけ返す。ネットワークにも guard にも触らない。"""
        query: list[tuple[str, str]] = []
        if sample.pano_id:
            query.append(("pano", sample.pano_id))
        else:
            query.append(("location", _latlng_param(sample.lat, sample.lng)))
        query.extend(
            [
                ("size", params.size),
                ("fov", _int_param(params.fov, "fov")),
                ("pitch", _int_param(params.pitch, "pitch")),
                ("radius", _int_param(params.radius_m, "radius_m")),
                ("source", params.source),
                ("heading", _num_param(sample.heading_deg, "heading_deg")),
            ]
        )
        if params.return_error_code:
            query.append(("return_error_code", "true"))
        query.append(("key", self._api_key()))
        return f"{STREETVIEW_IMAGE_URL}?{_querystring(query)}"

    # ------------------------------------------------------------ 内部

    @staticmethod
    def _json_object(resp: httpx.Response, what: str) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError as exc:
            raise StreetViewError(
                f"{what} 応答が JSON でない: {_snippet(resp.text, 200)}",
                status_code=resp.status_code,
            ) from exc
        if not isinstance(data, dict):
            raise StreetViewError(
                f"{what} 応答が object でない: {_snippet(data, 200)}",
                status_code=resp.status_code,
            )
        return data

    @staticmethod
    def _location_num(location: dict[str, Any], key: str, api_status: str) -> float:
        value = location.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise StreetViewError(
                f"streetview/metadata location.{key} が数値でない: {value!r}",
                api_status=api_status,
            )
        return float(value)


def _querystring(pairs: Iterable[tuple[str, str]]) -> str:
    # カンマは公式ドキュメントの表記どおり残す（location=lat,lng）。
    return urlencode(list(pairs), safe=",")
