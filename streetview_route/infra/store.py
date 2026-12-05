"""plan / probe のキャッシュ。

- plan cache key は CONTRACT の canonical JSON から作る。**pano_id は key に含めない**
  （公式に pano ID は変わるので、保存はしても同一性の根拠にしない）。
- probe cache key は座標 5 桁丸め + radius + source。
- 読み取り失敗は `StorageError`。cache miss だけが `None`。
- 本番 backend（Vercel Blob）は REST で実装（M3）。転送は httpx を注入できる。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from typing import Any, Mapping, Protocol, Sequence

import httpx

from streetview_route.infra.env import read_env
from streetview_route.domain.errors import ConfigError, StorageError
from streetview_route.domain.types import (
    DensityConfig,
    ImageParams,
    LegGeometry,
    Place,
    PlanResult,
    ProbeResult,
    RouteGeometry,
    SamplePoint,
)

PAYLOAD_VERSION = 1
_KEY_RE = re.compile(r"^[0-9a-f]{64}$")

# Vercel Blob REST（実通信はテストしない。呼び出し形だけ固定）
BLOB_TOKEN_ENV = "BLOB_READ_WRITE_TOKEN"
BLOB_API_BASE = "https://blob.vercel-storage.com"
BLOB_API_VERSION = "7"
BLOB_KEY_PREFIX = "svr"

# request に送る polylineQuality（routes_client.POLYLINE_QUALITY と同じ値）。
# key には「送る値」を入れる。片方だけ変えると cache が別物になるので必ず揃える。
POLYLINE_QUALITY = "HIGH_QUALITY"

# サンプラの挙動を変えたら上げる。同じ入力でも古い計画（重複だらけ等）を返さないため。
PLAN_CACHE_VERSION = 3


# ---------------------------------------------------------------- canonical key


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _place_payload(place: Place) -> dict[str, Any]:
    # label は表示用でルート結果に影響しないため key から外す
    return {"lat": place.lat, "lng": place.lng, "address": place.address}


def _round_coord(value: float) -> float:
    rounded = round(value, 5)
    return 0.0 if rounded == 0 else rounded


def _sha256_hex(payload: object) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- backend


class _Backend(Protocol):
    def read(self, key: str, kind: str) -> bytes | None: ...

    def write(self, key: str, kind: str, payload: bytes) -> str | None: ...


class LocalJsonBackend:
    """`out/.cache` 配下に plan / probe を 1 key 1 JSON で置く。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def path_for(self, kind: str, key: str) -> Path:
        _assert_key(key)
        if kind not in ("plan", "probe"):
            raise ValueError(f"未定義の kind: {kind!r}")
        return self.root / f"{kind}s" / f"{key}.json"

    def read(self, key: str, kind: str) -> bytes | None:
        path = self.path_for(kind, key)
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise StorageError(f"cache を読めない: {path}: {e}") from e

    def write(self, key: str, kind: str, payload: bytes) -> None:
        path = self.path_for(kind, key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(payload)
            tmp.replace(path)
        except OSError as e:
            raise StorageError(f"cache を書けない: {path}: {e}") from e


class VercelBlobBackend:
    """Vercel Blob REST backend。

    - 書き込み: `PUT https://blob.vercel-storage.com/<path>`
      `Authorization: Bearer <token>` / `x-api-version` / `x-content-type` /
      `x-add-random-suffix: 0`。応答 JSON の `url` を返す。
    - 読み込み: list API（prefix）で URL を引き、その URL を GET する。
      404 は cache miss（None）、その他は `StorageError`。
    - token は引数 → `BLOB_READ_WRITE_TOKEN` の順。無ければ `ConfigError`
      （0 件扱いに化かさない）。
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        client: httpx.Client | None = None,
        timeout: float = 30.0,
        prefix: str = BLOB_KEY_PREFIX,
    ) -> None:
        resolved = token or read_env(BLOB_TOKEN_ENV)
        if not resolved:
            raise ConfigError(
                "vercel_blob backend には BLOB_READ_WRITE_TOKEN が要る"
            )
        self._token = resolved
        self._client = client
        self._owns_client = client is None
        self._timeout = float(timeout)
        self._prefix = prefix.strip("/")
        self._urls: dict[tuple[str, str], str] = {}

    # ------------------------------------------------ パス

    def blob_path(self, key: str, kind: str) -> str:
        _assert_key(key)
        if kind not in ("plan", "probe"):
            raise ValueError(f"未定義の kind: {kind!r}")
        return f"{self._prefix}/{kind}s/{key}.json"

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self._timeout)
        return self._client

    # ------------------------------------------------ read / write

    def read(self, key: str, kind: str) -> bytes | None:
        path = self.blob_path(key, kind)
        url = self._urls.get((kind, key)) or self._find_url(path)
        if url is None:
            return None
        try:
            response = self._http().get(url, timeout=self._timeout)
        except httpx.HTTPError as exc:
            raise StorageError(f"blob を読めない: {url}: {exc}") from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise StorageError(
                f"blob の取得が HTTP {response.status_code}: {url}"
            )
        return response.content

    def write(self, key: str, kind: str, payload: bytes) -> str:
        path = self.blob_path(key, kind)
        url = upload_blob(
            self._http(),
            path,
            payload,
            content_type="application/json",
            token=self._token,
            timeout=self._timeout,
        )
        self._urls[(kind, key)] = url
        return url

    # ------------------------------------------------ list

    def _find_url(self, path: str) -> str | None:
        headers = {
            "authorization": f"Bearer {self._token}",
            "x-api-version": BLOB_API_VERSION,
        }
        try:
            response = self._http().get(
                BLOB_API_BASE,
                params={"prefix": path, "limit": 1},
                headers=headers,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise StorageError(f"blob の一覧を取れない: {path}: {exc}") from exc
        if response.status_code != 200:
            raise StorageError(
                f"blob の一覧が HTTP {response.status_code}: {path}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise StorageError("blob の一覧が JSON でない") from exc
        blobs = data.get("blobs") if isinstance(data, dict) else None
        if not isinstance(blobs, list):
            raise StorageError("blob の一覧に blobs が無い")
        for blob in blobs:
            if not isinstance(blob, dict):
                continue
            if blob.get("pathname") != path:
                continue
            url = blob.get("url")
            if isinstance(url, str) and url:
                return url
        return None


def upload_blob(
    http: httpx.Client,
    path: str,
    payload: bytes,
    *,
    content_type: str,
    token: str | None = None,
    timeout: float = 30.0,
) -> str:
    """任意の bytes を `path` に PUT し、応答 JSON の `url` を返す。

    画像・manifest のアップロードにも使う（backend の key 規則とは無関係）。
    """
    resolved = token or read_env(BLOB_TOKEN_ENV)
    if not resolved:
        raise ConfigError(f"blob upload には {BLOB_TOKEN_ENV} が要る")
    name = path.lstrip("/")
    if not name:
        raise ValueError("blob の path が空")
    url = f"{BLOB_API_BASE}/{name}"
    headers = {
        "authorization": f"Bearer {resolved}",
        "x-api-version": BLOB_API_VERSION,
        "x-content-type": content_type,
        "x-add-random-suffix": "0",
        # 既存 path への PUT（manifest の 2 回目・再アップロード）は既定で
        # 409 になる。上書きを明示する。
        "x-allow-overwrite": "1",
    }
    try:
        response = http.put(
            url, content=payload, headers=headers, timeout=timeout
        )
    except httpx.HTTPError as exc:
        raise StorageError(f"blob に書けない: {url}: {exc}") from exc
    if response.status_code not in (200, 201):
        raise StorageError(
            f"blob の書き込みが HTTP {response.status_code}: {url}"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise StorageError("blob の応答が JSON でない") from exc
    if not isinstance(data, dict):
        raise StorageError("blob の応答が object でない")
    uploaded = data.get("url")
    if not isinstance(uploaded, str) or not uploaded:
        raise StorageError("blob の応答に url が無い")
    return uploaded


def _assert_key(key: str) -> None:
    if not isinstance(key, str) or not _KEY_RE.match(key):
        raise ValueError(f"cache key は sha256 hex 64 文字: {key!r}")


# ---------------------------------------------------------------- encode


def _strip_key(url: str | None) -> str | None:
    """保存用 URL から API key を落とす。

    plan cache / Vercel Blob に server key を残さない。画像取得時は
    呼び出し側が（ローカルの plan.json などから）改めて key を付ける。
    """
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "key"]
    if len(pairs) == len(parse_qsl(parts.query, keep_blank_values=True)):
        return url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs, safe=","), parts.fragment))


def _encode_plan(result: PlanResult) -> dict[str, Any]:
    route = result.route
    return {
        "v": PAYLOAD_VERSION,
        "kind": "plan",
        "data": {
            "route": {
                "legs": [
                    {
                        "points": [[lat, lng] for lat, lng in leg.points],
                        "distance_m": leg.distance_m,
                        "maneuver_points": [[lat, lng] for lat, lng in leg.maneuver_points],
                    }
                    for leg in route.legs
                ],
                "travel_mode": route.travel_mode,
                "total_distance_m": route.total_distance_m,
                "traffic_model": route.traffic_model,
            },
            "samples": [
                {**asdict(s), "image_url": _strip_key(s.image_url)}
                for s in result.samples
            ],
            "density": asdict(result.density),
            "rounds_used": result.rounds_used,
            "estimated_images": result.estimated_images,
            "dropped": result.dropped,
            "warnings": list(result.warnings),
        },
    }


def _decode_plan(data: Mapping[str, Any]) -> PlanResult:
    try:
        route_raw = data["route"]
        legs = tuple(
            LegGeometry(
                points=tuple((float(p[0]), float(p[1])) for p in leg["points"]),
                distance_m=float(leg["distance_m"]),
                maneuver_points=tuple(
                    (float(p[0]), float(p[1])) for p in leg["maneuver_points"]
                ),
            )
            for leg in route_raw["legs"]
        )
        route = RouteGeometry(
            legs=legs,
            travel_mode=str(route_raw["travel_mode"]),
            total_distance_m=float(route_raw["total_distance_m"]),
            traffic_model=str(route_raw["traffic_model"]),
        )
        samples = [SamplePoint(**s) for s in data["samples"]]
        density = DensityConfig(**data["density"])
        return PlanResult(
            route=route,
            samples=samples,
            density=density,
            rounds_used=int(data["rounds_used"]),
            estimated_images=int(data["estimated_images"]),
            dropped=int(data["dropped"]),
            warnings=[str(w) for w in data.get("warnings", [])],
        )
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise StorageError(f"plan payload が壊れている: {e}") from e


def _encode_probe(result: ProbeResult) -> dict[str, Any]:
    return {"v": PAYLOAD_VERSION, "kind": "probe", "data": asdict(result)}


def _decode_probe(data: Mapping[str, Any]) -> ProbeResult:
    try:
        found = data["found"]
        if not isinstance(found, bool):
            raise TypeError("found が bool でない")
        return ProbeResult(
            found=found,
            pano_id=data.get("pano_id"),
            pano_lat=data.get("pano_lat"),
            pano_lng=data.get("pano_lng"),
            captured_date=data.get("captured_date"),
            copyright=data.get("copyright"),
            raw_status=str(data.get("raw_status", "")),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise StorageError(f"probe payload が壊れている: {e}") from e


# ---------------------------------------------------------------- store


class PlanStore:
    """plan / probe の読み書き。失敗は例外、miss だけ None。"""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        backend: str = "local",
        blob_token: str | None = None,
        blob_client: httpx.Client | None = None,
        probe_cache_enabled: bool = True,
    ) -> None:
        self.backend_name = backend
        self.probe_cache_enabled = probe_cache_enabled
        if backend == "local":
            if root is None:
                raise ConfigError("local backend には root（out/.cache）が要る")
            self._backend: _Backend = LocalJsonBackend(root)
        elif backend == "vercel_blob":
            self._backend = VercelBlobBackend(blob_token, client=blob_client)
        else:
            raise ValueError(f"未知の backend: {backend!r}")

    # ------------------------------------------------ key

    @staticmethod
    def plan_cache_key(
        origin: Place,
        destination: Place,
        intermediates: Sequence[Place],
        travel_mode: str,
        traffic_model: str,
        density: DensityConfig,
        image_params: ImageParams,
        polyline_quality: str = POLYLINE_QUALITY,
        *,
        provider_id: str = "google_static",
    ) -> str:
        """入力だけで key を決める（pano_id は含めない）。

        traffic_model は **key に含めない**。trafficModel は duration にだけ効き、
        polyline も distance も変わらない。key を分けると、同じ route を取り直して
        2 回課金になる（TRAFFIC_FREE / BEST_GUESS は同一 key）。要求値の記録は
        RouteGeometry.traffic_model に残る。

        provider_id は **含める**（R6 C2）。別 provider は別 cache。1 run = 1 provider
        で、pano_id を key に入れない規則はそのまま。
        """
        payload = {
            "origin": _place_payload(origin),
            # via は request の pass-through 指定。値も key の一部にする。
            "intermediates": [{**_place_payload(p), "via": True} for p in intermediates],
            "destination": _place_payload(destination),
            "travel_mode": travel_mode,
            "polyline_quality": polyline_quality,
            "provider_id": provider_id,
            "density": asdict(density),
            "image_params": asdict(image_params),
            "plan_cache_version": PLAN_CACHE_VERSION,
        }
        return _sha256_hex(payload)

    @staticmethod
    def probe_cache_key(
        lat: float, lng: float, params: ImageParams, *, provider_id: str = "google_static"
    ) -> str:
        return _sha256_hex(
            [
                provider_id,
                _round_coord(lat),
                _round_coord(lng),
                params.radius_m,
                params.source,
            ]
        )

    # ------------------------------------------------ パス（local のみ）

    def plan_path(self, key: str) -> Path:
        _assert_key(key)
        backend = self._local_backend()
        return backend.path_for("plan", key)

    def probe_path(self, key: str) -> Path:
        _assert_key(key)
        backend = self._local_backend()
        return backend.path_for("probe", key)

    def _local_backend(self) -> LocalJsonBackend:
        if not isinstance(self._backend, LocalJsonBackend):
            raise ConfigError(
                "plan_path / probe_path は local backend 専用"
                f"（現在: {self.backend_name}）"
            )
        return self._backend

    # ------------------------------------------------ plan

    def save_plan(self, key: str, result: PlanResult) -> None:
        """key は呼び出し側が `plan_cache_key()` で作って渡す（PlanResult は入力を保持しないため）。"""
        _assert_key(key)
        payload = json.dumps(
            _encode_plan(result), ensure_ascii=False, sort_keys=True, indent=2
        ).encode("utf-8")
        self._backend.write(key, "plan", payload)

    def load_plan(self, key: str) -> PlanResult | None:
        _assert_key(key)
        raw = self._backend.read(key, "plan")
        if raw is None:
            return None
        data = self._parse_payload(raw, "plan")
        return _decode_plan(data)

    # ------------------------------------------------ probe

    def save_probe(
        self,
        lat: float,
        lng: float,
        params: ImageParams,
        result: ProbeResult,
        *,
        provider_id: str = "google_static",
    ) -> None:
        if not self.probe_cache_enabled:
            return
        key = self.probe_cache_key(lat, lng, params, provider_id=provider_id)
        payload = json.dumps(
            _encode_probe(result), ensure_ascii=False, sort_keys=True, indent=2
        ).encode("utf-8")
        self._backend.write(key, "probe", payload)

    def load_probe(
        self,
        lat: float,
        lng: float,
        params: ImageParams,
        *,
        provider_id: str = "google_static",
    ) -> ProbeResult | None:
        if not self.probe_cache_enabled:
            return None
        key = self.probe_cache_key(lat, lng, params, provider_id=provider_id)
        raw = self._backend.read(key, "probe")
        if raw is None:
            return None
        data = self._parse_payload(raw, "probe")
        return _decode_probe(data)

    # ------------------------------------------------ 内部

    @staticmethod
    def _parse_payload(raw: bytes, expected_kind: str) -> Mapping[str, Any]:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            raise StorageError(f"cache が UTF-8 でない: {e}") from e
        try:
            outer = json.loads(text)
        except json.JSONDecodeError as e:
            raise StorageError(f"cache の JSON が壊れている: {e}") from e
        if not isinstance(outer, dict):
            raise StorageError("cache payload が object でない")
        if outer.get("v") != PAYLOAD_VERSION:
            raise StorageError(f"cache payload の version が不一致: {outer.get('v')!r}")
        if outer.get("kind") != expected_kind:
            raise StorageError(
                f"cache payload の kind が不一致: {outer.get('kind')!r} != {expected_kind!r}"
            )
        data = outer.get("data")
        if not isinstance(data, dict):
            raise StorageError("cache payload の data が object でない")
        return data
