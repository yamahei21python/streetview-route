"""plan / probe のキャッシュ。

- plan cache key は CONTRACT の canonical JSON から作る。**pano_id は key に含めない**
  （公式に pano ID は変わるので、保存はしても同一性の根拠にしない）。
- probe cache key は座標 5 桁丸め + radius + source。
- 読み取り失敗は `StorageError`。cache miss だけが `None`。
- 本番 backend（Vercel Blob）は実測 M3 まで `NotImplementedError`。引数と例外の形だけ固定。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from svr.core.errors import ConfigError, StorageError
from svr.core.types import (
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

    def write(self, key: str, kind: str, payload: bytes) -> None: ...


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
    """本番 backend。REST の叩き方は M3 の実測で確定するまで未実装。"""

    def __init__(self, token: str | None) -> None:
        if not token:
            raise ConfigError("vercel_blob backend には BLOB_READ_WRITE_TOKEN が要る")
        self._token = token

    def read(self, key: str, kind: str) -> bytes | None:
        raise NotImplementedError("verify in M3")

    def write(self, key: str, kind: str, payload: bytes) -> None:
        raise NotImplementedError("verify in M3")


def _assert_key(key: str) -> None:
    if not isinstance(key, str) or not _KEY_RE.match(key):
        raise ValueError(f"cache key は sha256 hex 64 文字: {key!r}")


# ---------------------------------------------------------------- encode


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
            "samples": [asdict(s) for s in result.samples],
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
        probe_cache_enabled: bool = True,
    ) -> None:
        self.backend_name = backend
        self.probe_cache_enabled = probe_cache_enabled
        if backend == "local":
            if root is None:
                raise ConfigError("local backend には root（out/.cache）が要る")
            self._backend: _Backend = LocalJsonBackend(root)
        elif backend == "vercel_blob":
            self._backend = VercelBlobBackend(blob_token)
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
    ) -> str:
        payload = {
            "origin": _place_payload(origin),
            "intermediates": [_place_payload(p) for p in intermediates],
            "destination": _place_payload(destination),
            "travel_mode": travel_mode,
            "traffic_model": traffic_model,
            "density": asdict(density),
            "image_params": asdict(image_params),
        }
        return _sha256_hex(payload)

    @staticmethod
    def probe_cache_key(lat: float, lng: float, params: ImageParams) -> str:
        return _sha256_hex(
            [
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
            raise NotImplementedError("verify in M3")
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
        self, lat: float, lng: float, params: ImageParams, result: ProbeResult
    ) -> None:
        if not self.probe_cache_enabled:
            return
        key = self.probe_cache_key(lat, lng, params)
        payload = json.dumps(
            _encode_probe(result), ensure_ascii=False, sort_keys=True, indent=2
        ).encode("utf-8")
        self._backend.write(key, "probe", payload)

    def load_probe(
        self, lat: float, lng: float, params: ImageParams
    ) -> ProbeResult | None:
        if not self.probe_cache_enabled:
            return None
        key = self.probe_cache_key(lat, lng, params)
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
