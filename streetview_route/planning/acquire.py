"""画像取得（fetch → 保存 → resume → manifest）。M3 の capture unit。

`PlanResult` の `status == "ok"` だけを対象にする。画像 URL は plan 時に
組み立て済み（`sample.image_url`）。ここでは URL を組み直さない。

課金単位は「200 で保存した枚数」だけ。resume の skip では `record` を呼ばない。
1 枚の失敗で全体を止めない（manifest に failed として残し、再実行で再開できる）。
予算超過は `BudgetGuard.check_and_raise` が上げる。取得を止め、manifest を書いて
`AcquisitionResult.budget_exceeded=True` で返す（例外は投げない）。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

import httpx

from streetview_route.domain.errors import BudgetExceeded, StorageError
from streetview_route.providers.base import ImageSource
from streetview_route.domain.urls import add_key
from streetview_route.infra.env import read_env
from streetview_route.domain.types import (
    DensityConfig,
    LegGeometry,
    PlanResult,
    RouteGeometry,
    SamplePoint,
)

MANIFEST_VERSION = 1
MANIFEST_NAME = "manifest.json"
IMAGES_DIR = "images"

# google_web と同じ通常 Chrome UA。UA 無しは 403 になる（CONTRACT-R8 A1）。
_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)

ITEM_SAVED = "saved"
ITEM_SKIPPED = "skipped"
ITEM_FAILED = "failed"

ProgressCallback = Callable[["AcquisitionItem", int, int], None]


class PlanFileError(ValueError):
    """plan.json を取得に使えない（再計画はしない。呼び出し側が exit 2）。"""


@dataclass(frozen=True)
class AcquisitionItem:
    seq: int
    pano_id: str | None
    captured_date: str | None
    lat: float
    lng: float
    heading_deg: float
    file: str
    bytes: int
    status: str
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "pano_id": self.pano_id,
            "captured_date": self.captured_date,
            "lat": self.lat,
            "lng": self.lng,
            "heading_deg": self.heading_deg,
            "file": self.file,
            "bytes": self.bytes,
            "status": self.status,
            "error": self.error,
        }


@dataclass(frozen=True)
class AcquisitionResult:
    saved: int
    skipped: int
    failed: int
    items: list[AcquisitionItem]
    manifest_path: Path
    budget_exceeded: bool = False

    @property
    def ok(self) -> int:
        return self.saved + self.skipped


# ---------------------------------------------------------------- 取得


class ImageBudget(Protocol):
    """取得時の予算。実装は infra.budget.BudgetGuard（planning からは見ない）。"""

    def check_and_raise(self, kind: str = "image", n: int = 1) -> None: ...

    def record(self, kind: str = "image", n: int = 1) -> None: ...

    def record_with_limit(self, kind: str = "image", n: int = 1) -> None: ...


def acquire(
    plan: PlanResult,
    source: ImageSource,
    http: httpx.Client,
    dest: str | Path,
    guard: ImageBudget,
    *,
    resume: bool = True,
    timeout: float = 30.0,
    on_progress: ProgressCallback | None = None,
) -> AcquisitionResult:
    """ok 点を順に取得し、`dest/images/{seq:04d}.jpg` と manifest を書く。

    - `resume=True`: 既存ファイル（サイズ > 0）は再取得しない。課金もしない。
    - 200 以外 / 空 body / transport 例外は `failed`。全体は止めない。
    - `guard.record("image", 1)` は保存できた枚数だけ。
    - 予算超過は取得を止め、manifest を書いて `budget_exceeded=True` を返す。
    """
    destination = Path(dest)
    images_dir = destination / IMAGES_DIR
    try:
        images_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageError(f"画像ディレクトリを作れない: {images_dir}: {exc}") from exc

    targets: list[SamplePoint] = [s for s in plan.samples if s.status == "ok"]
    targets.sort(key=lambda s: s.index)
    total = len(targets)

    items: list[AcquisitionItem] = []
    saved = skipped = failed = 0
    budget_exceeded = False
    previous = _load_previous(destination)

    try:
        for done, sample in enumerate(targets, start=1):
            relative = f"{IMAGES_DIR}/{sample.index:04d}.jpg"
            path = destination / relative
            size = _existing_size(path)
            had_file = path.exists()

            if resume and size > 0 and _resume_matches(previous.get(sample.index), sample, size):
                item = _item(sample, relative, size, ITEM_SKIPPED, None)
                skipped += 1
                items.append(item)
                if on_progress is not None:
                    on_progress(item, done, total)
                continue

            try:
                guard.check_and_raise("image", 1)
            except BudgetExceeded as exc:
                budget_exceeded = True
                # 予算超過で止まった分と、以降の未取得分を全部 failed として残す
                # （manifest を見れば「何が残っているか」が分かる）。
                for rest_index, rest in enumerate(targets[done - 1 :], start=done):
                    rest_relative = f"{IMAGES_DIR}/{rest.index:04d}.jpg"
                    rest_item = _item(
                        rest, rest_relative, 0, ITEM_FAILED, f"予算超過: {exc}"
                    )
                    failed += 1
                    items.append(rest_item)
                    if on_progress is not None:
                        on_progress(rest_item, rest_index, total)
                break

            body, error = _fetch(http, sample.image_url, timeout)
            if body is None:
                item = _item(sample, relative, 0, ITEM_FAILED, error)
                failed += 1
                items.append(item)
                if on_progress is not None:
                    on_progress(item, done, total)
                continue

            try:
                _write_atomic(path, body)
            except OSError as exc:
                item = _item(
                    sample, relative, 0, ITEM_FAILED, f"保存に失敗: {type(exc).__name__}: {exc}"
                )
                failed += 1
                items.append(item)
                if on_progress is not None:
                    on_progress(item, done, total)
                continue

            try:
                guard.record_with_limit("image", 1)
            except BudgetExceeded as exc:
                # 同時実行で先に使い切られた。ただし画像は既に取っており課金済み。
                # 実費は必ず計上し、ここから先だけ止める（保存も残す）。
                guard.record("image", 1)
                budget_exceeded = True
                item = _item(sample, relative, len(body), ITEM_SAVED, None)
                saved += 1
                items.append(item)
                if on_progress is not None:
                    on_progress(item, done, total)
                for rest_index, rest in enumerate(targets[done:], start=done + 1):
                    rest_relative = f"{IMAGES_DIR}/{rest.index:04d}.jpg"
                    rest_item = _item(
                        rest, rest_relative, 0, ITEM_FAILED, f"予算超過: {exc}"
                    )
                    failed += 1
                    items.append(rest_item)
                    if on_progress is not None:
                        on_progress(rest_item, rest_index, total)
                break
            except StorageError as exc:
                # 台帳に書けない。画像を消すと実費も成果物も消えるので残し、
                # ここで止める（manifest には failed として残す）。
                item = _item(
                    sample, relative, len(body), ITEM_FAILED, f"課金記録に失敗: {exc}"
                )
                failed += 1
                items.append(item)
                raise
            except Exception as exc:  # noqa: BLE001 - 記録できないなら保存も無かったことにする
                # 画像だけ残すと、次回 resume が「取得済み」と誤判定して課金記録が
                # 永久に欠ける。今回新規に作ったファイルだけ取り消す
                # （--no-resume の上書き元は消さない）。
                if not had_file:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                item = _item(
                    sample, relative, 0, ITEM_FAILED, f"課金記録に失敗: {type(exc).__name__}: {exc}"
                )
                failed += 1
                items.append(item)
                if on_progress is not None:
                    on_progress(item, done, total)
                continue

            item = _item(sample, relative, len(body), ITEM_SAVED, None)
            saved += 1
            items.append(item)
            if on_progress is not None:
                on_progress(item, done, total)
    finally:
        manifest_path = _write_manifest(destination, source, items, plan.route)

    return AcquisitionResult(
        saved=saved,
        skipped=skipped,
        failed=failed,
        items=items,
        manifest_path=manifest_path,
        budget_exceeded=budget_exceeded,
    )


def _item(
    sample: SamplePoint,
    relative: str,
    size: int,
    status: str,
    error: str | None,
) -> AcquisitionItem:
    return AcquisitionItem(
        seq=sample.index,
        pano_id=sample.pano_id,
        captured_date=sample.captured_date,
        lat=sample.lat,
        lng=sample.lng,
        heading_deg=sample.heading_deg,
        file=relative,
        bytes=size,
        status=status,
        error=error,
    )


def _existing_size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
    except OSError:
        return 0
    return 0


def _load_previous(dest: Path) -> dict[int, dict[str, Any]]:
    """既存 manifest を seq -> row で読む。読めなければ空（再取得寄りに倒す）。"""
    path = dest / MANIFEST_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    rows = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("seq"), int):
            out[int(row["seq"])] = row
    return out


def _resume_matches(
    row: Mapping[str, Any] | None, sample: SamplePoint, size: int
) -> bool:
    """既存ファイルを「同じ画像」とみなせるか。

    非ゼロサイズだけでは別画像・壊れた画像を取得済み扱いにする。manifest が
    あれば pano_id と bytes を照合する。manifest が無い（旧版）場合はサイズだけ。
    """
    if row is None:
        return True
    if row.get("status") not in (ITEM_SAVED, ITEM_SKIPPED):
        return False
    recorded_bytes = row.get("bytes")
    if not isinstance(recorded_bytes, int) or recorded_bytes <= 0:
        return False
    if recorded_bytes != size:
        return False
    recorded_pano = row.get("pano_id")
    if (recorded_pano or None) != (sample.pano_id or None):
        return False
    return True


def _fetch(
    http: httpx.Client, url: str | None, timeout: float
) -> tuple[bytes | None, str | None]:
    if not url:
        return None, "image_url が無い"
    # plan.json は key を保存しない。取得の直前にだけ server key を付ける。
    url = add_key(url, read_env("SVR_SERVER_KEY"))
    try:
        response = http.get(url, headers={"User-Agent": _DEFAULT_UA}, timeout=timeout)
    except httpx.HTTPError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}"
    content_type = response.headers.get("content-type", "")
    if content_type and not content_type.lower().startswith("image/"):
        # Google は 200 でも HTML（同意画面・エラー）を返すことがある。
        # 画像でない body を保存すると、穴を 1 枚の JPEG として数えてしまう。
        return None, f"content-type が画像でない: {content_type}"
    body = response.content
    if not body:
        return None, "空 body"
    return body, None


def _write_atomic(path: Path, payload: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


# ---------------------------------------------------------------- manifest


def _route_payload(route: RouteGeometry | None) -> dict[str, Any]:
    """閲覧用のルート形状。leg を 1 本にまとめず、そのまま残す。"""
    if route is None:
        return {"legs": []}
    return {
        "travel_mode": route.travel_mode,
        "total_distance_m": route.total_distance_m,
        "legs": [
            {
                "distance_m": leg.distance_m,
                "points": [[lat, lng] for lat, lng in leg.points],
            }
            for leg in route.legs
        ],
    }


def _write_manifest(
    dest: Path,
    source: ImageSource,
    items: Sequence[AcquisitionItem],
    route: RouteGeometry | None = None,
) -> Path:
    attribution = None
    attribution_for = getattr(source, "attribution_for", None)
    if callable(attribution_for):
        attribution = attribution_for(None)
    payload = {
        "version": MANIFEST_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": getattr(source, "provider_id", ""),
        "license": getattr(source, "license_id", ""),
        "attribution": attribution,
        "route": _route_payload(route),
        "items": [item.to_dict() for item in items],
    }
    path = dest / MANIFEST_NAME
    try:
        dest.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError as exc:
        raise StorageError(f"manifest を書けない: {path}: {exc}") from exc
    return path


# ---------------------------------------------------------------- plan.json 読み込み


def load_plan_json(path: str | Path) -> tuple[PlanResult, dict[str, Any]]:
    """`apps/cli/plan.py` の計画 JSON を `PlanResult` に戻す（image_url 込み）。

    ok 点に `image_url` が無ければ `PlanFileError`。勝手に URL を組み直さない
    （provider の再計画・再課金を避ける）。
    """
    plan_path = Path(path)
    try:
        raw = plan_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PlanFileError(f"plan.json を読めない: {plan_path}: {exc}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlanFileError(f"plan.json の JSON が壊れている: {exc}") from exc
    if not isinstance(payload, dict):
        raise PlanFileError("plan.json の最上位が object でない")
    return plan_from_estimate(payload), payload


def _legs_from_route(section: Mapping[str, Any]) -> tuple[LegGeometry, ...]:
    raw_legs = section.get("legs")
    if not isinstance(raw_legs, list):
        return ()
    legs: list[LegGeometry] = []
    for leg in raw_legs:
        if not isinstance(leg, Mapping):
            continue
        points_raw = leg.get("points")
        if not isinstance(points_raw, list):
            continue
        try:
            points = tuple((float(p[0]), float(p[1])) for p in points_raw)
        except (IndexError, TypeError, ValueError):
            continue
        if len(points) < 2:
            continue
        try:
            distance = float(leg.get("distance_m") or 0.0)
        except (TypeError, ValueError):
            distance = 0.0
        legs.append(LegGeometry(points=points, distance_m=distance, maneuver_points=()))
    return tuple(legs)


def plan_from_estimate(payload: Mapping[str, Any]) -> PlanResult:
    rows = payload.get("samples")
    if not isinstance(rows, list) or not rows:
        raise PlanFileError("plan.json に samples が無い（plan.py を先に実行する）")

    samples: list[SamplePoint] = []
    for position, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise PlanFileError(f"samples[{position}] が object でない")
        sample = _sample_from_row(row, position)
        if sample.status == "ok" and not sample.image_url:
            raise PlanFileError(
                f"seq={sample.index} の ok 点に image_url が無い。"
                "URL を推測せず、plan.py を再実行して plan.json を作り直す"
            )
        samples.append(sample)

    plan_section = payload.get("plan")
    if not isinstance(plan_section, Mapping):
        plan_section = {}
    route_section = payload.get("route")
    if not isinstance(route_section, Mapping):
        route_section = {}

    interval = plan_section.get("interval_m_used")
    try:
        interval_m = float(interval) if interval is not None else 100.0
    except (TypeError, ValueError) as exc:
        raise PlanFileError(f"plan.interval_m_used が数値でない: {interval!r}") from exc

    density = DensityConfig(interval_m=interval_m)
    estimated = sum(1 for s in samples if s.status == "ok")
    return PlanResult(
        route=RouteGeometry(
            legs=_legs_from_route(route_section),
            travel_mode=str(route_section.get("travel_mode") or ""),
            total_distance_m=float(route_section.get("total_distance_m") or 0.0),
            traffic_model=str(route_section.get("traffic_model") or ""),
        ),
        samples=samples,
        density=density,
        rounds_used=int(plan_section.get("rounds_used") or 0),
        estimated_images=estimated,
        dropped=max(len(samples) - estimated, 0),
        warnings=[str(w) for w in payload.get("warnings", [])],
    )


def _sample_from_row(row: Mapping[str, Any], position: int) -> SamplePoint:
    try:
        index = int(row["seq"]) if row.get("seq") is not None else position
        return SamplePoint(
            index=index,
            distance_m=float(row["distance_m"]),
            lat=float(row["lat"]),
            lng=float(row["lng"]),
            heading_deg=float(row["heading_deg"]),
            kind=str(row.get("kind") or "interval"),
            pano_id=_opt_str(row.get("pano_id")),
            pano_lat=_opt_float(row.get("pano_lat")),
            pano_lng=_opt_float(row.get("pano_lng")),
            offset_m=_opt_float(row.get("offset_m")),
            captured_date=_opt_str(row.get("captured_date")),
            image_url=_opt_str(row.get("image_url")),
            status=str(row.get("status") or "pending"),
            skip_reason=_opt_str(row.get("skip_reason")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PlanFileError(f"samples[{position}] が壊れている: {exc}") from exc


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return str(value)
    return value


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None
