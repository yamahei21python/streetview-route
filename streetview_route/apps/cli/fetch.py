#!/usr/bin/env python3
"""fetch.py — plan.json から画像を取得して保存する CLI（M3）。

- `--plan` の plan.json に載っている `image_url` だけを使う。URL を作り直さない
  （無い場合は exit 2。勝手に再計画しない）。
- **1 枚失敗しても exit 0**。失敗は manifest.json に `failed` として残す（再開可能）。
- **予算超過は exit 2**（保存済みの分は manifest に残る）。
- `--upload-blob` を付けたときだけ Vercel Blob に上げる（既定はローカルのみ）。
- 実通信テストはしない。`transport` を注入できる（テストは MockTransport のみ）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import httpx

from streetview_route.config import (
    budget_limits_from_config,
    image_params_from_config,
    load_config,
    provider_from_config,
)
from streetview_route.planning.acquire import (
    MANIFEST_NAME,
    AcquisitionResult,
    PlanFileError,
    acquire,
    load_plan_json,
)
from streetview_route.infra.budget import BudgetGuard
from streetview_route.infra.env import read_env
from streetview_route.domain.errors import ConfigError, StorageError
from streetview_route.infra.r2 import R2Uploader, r2_from_config
from streetview_route.providers.google_static import GOOGLE_ATTRIBUTION
from streetview_route.providers.google_web import (
    ATTRIBUTION as GOOGLE_WEB_ATTRIBUTION,
    LICENSE_ID as GOOGLE_WEB_LICENSE,
    PROVIDER_ID as GOOGLE_WEB_PROVIDER,
)
from streetview_route.infra.store import BLOB_TOKEN_ENV, upload_blob
from streetview_route.domain.geo import GeoMathImpl
from streetview_route.domain.types import LegGeometry, RouteGeometry
from streetview_route.providers.pano_guard import (
    PanoGuardError,
    create_tile_session,
    repair_samples,
)
from streetview_route.providers.streetview import StreetViewClientImpl

from streetview_route.infra.paths import budget_state_path
from streetview_route.settings import Settings, find_project_root

REPO_ROOT = find_project_root()
SETTINGS = Settings.load()
DEFAULT_CONFIG = SETTINGS.config_path

PROVIDERS: tuple[str, ...] = ("google_static", "google_web", "mapillary")
EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_USAGE = 2
EXIT_STORAGE = 5


class UsageError(Exception):
    """引数・入力の誤り（1 行で終了）。"""


class _ManifestSource:
    """manifest の provider/license/attribution だけを供給する軽量 source。

    取得には `sample.image_url` しか使わないので、ここで provider を起動しない
    （google_web のブラウザ・metadata key 参照・再計画を一切起こさない）。
    """

    def __init__(self, provider: str) -> None:
        if provider == "google_web":
            self.provider_id = GOOGLE_WEB_PROVIDER
            self.license_id = GOOGLE_WEB_LICENSE
            self._attribution = GOOGLE_WEB_ATTRIBUTION
        elif provider == "google_static":
            self.provider_id = "google_static"
            self.license_id = "Google-Maps-Platform-Terms"
            self._attribution = GOOGLE_ATTRIBUTION
        elif provider == "mapillary":
            from streetview_route.providers.mapillary import LICENSE_ID as MAPILLARY_LICENSE

            self.provider_id = "mapillary"
            self.license_id = MAPILLARY_LICENSE
            self._attribution = "© Mapillary (CC-BY-SA-4.0)"
        else:
            raise UsageError(f"--provider は {'|'.join(PROVIDERS)}: {provider!r}")

    def attribution_for(self, hit: object | None) -> str:
        return self._attribution


def _state_path(raw: str) -> Path:
    """予算の台帳は 1 つ。plan.py と同じ解決を使う。"""
    return budget_state_path(raw)


def _select_provider(cfg: dict, override: str | None) -> str:
    chosen = override if override is not None else provider_from_config(cfg)
    if chosen not in PROVIDERS:
        raise UsageError(
            f"fetch の --provider は {'|'.join(PROVIDERS)}: {chosen!r}"
        )
    return chosen


def _budget_guard(cfg: dict, state_path: Path | None = None) -> BudgetGuard:
    limits = budget_limits_from_config(cfg)
    return BudgetGuard(
        state_path if state_path is not None else _state_path(limits["state_path"]),
        daily_limit=limits["images_per_day"],
        monthly_limit=limits["images_per_month"],
    )


def _blob_prefix(dest: Path) -> str:
    """Blob のパス先頭。同名 run ディレクトリでも衝突しないよう絶対パスの短い hash を付ける。"""
    base = dest.name or "run"
    digest = hashlib.sha256(str(dest.resolve()).encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}"


def _write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise StorageError(f"manifest を書けない: {path}: {exc}") from exc


def _run_name(dest: Path) -> str:
    """R2 の key に使う run 名。out 配下なら相対パス、外ならディレクトリ名。"""
    root = SETTINGS.out_root.resolve()
    try:
        return dest.resolve().relative_to(root).as_posix()
    except ValueError:
        return dest.name or "run"


def _upload_r2(
    dest: Path,
    cfg: dict,
    result: AcquisitionResult,
) -> str:
    """画像と manifest を R2 に PUT し、manifest に URL を足して再 PUT する。

    key は `runs/<run>/images/<seq>.jpg`。上書きは同じ key なので冪等。
    manifest の URL は key から決まるため、自分の URL を 1 回目から含められる。
    """
    uploader = R2Uploader(r2_from_config(cfg))
    run = _run_name(dest)

    uploaded: dict[int, str] = {}
    for item in result.items:
        if item.status not in ("saved", "skipped") or item.bytes <= 0:
            continue
        path = dest / item.file
        key = uploader.key(run, item.file)
        uploaded[item.seq] = uploader.put(key, path, "image/jpeg")

    manifest_path = dest / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise StorageError(f"manifest を読めない: {manifest_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise StorageError(f"manifest が壊れている: {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise StorageError(f"manifest の形式が不正: {manifest_path}")

    manifest_url = uploader.url(uploader.key(run, MANIFEST_NAME))
    manifest["storage"] = {
        "backend": "r2",
        "bucket": uploader.settings.bucket,
        "public_base": uploader.settings.public_base,
        "run": run,
    }
    manifest["manifest_url"] = manifest_url
    for row in manifest.get("items", []):
        if not isinstance(row, dict):
            continue
        key = row.get("r2_key")
        url = uploaded.get(row.get("seq"))
        if url is not None:
            row["r2_url"] = url
            row["r2_key"] = uploader.key(run, row.get("file") or "")

    body = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _write_text_atomic(manifest_path, body)
    uploader.put(
        uploader.key(run, MANIFEST_NAME),
        manifest_path,
        "application/json",
    )
    # 最新 run への固定ポインタ。viewer の既定 URL。run ごとに上書きする。
    latest_key = f"latest/{MANIFEST_NAME}"
    uploader.put(latest_key, manifest_path, "application/json")
    return uploader.url(latest_key)


def _upload(
    http: httpx.Client,
    dest: Path,
    result: AcquisitionResult,
    *,
    timeout: float,
) -> str:
    """画像と manifest を Vercel Blob に上げ、manifest に blob_url を追記する。

    パス規則: `<run ディレクトリ名>/<manifest の file>`（例:
    `yanaka-20261204T000000Z/images/0001.jpg`）。run ディレクトリ名で衝突を避ける。
    """
    token = read_env(BLOB_TOKEN_ENV)
    if token is None:
        raise ConfigError(
            f"--upload-blob には {BLOB_TOKEN_ENV} が要る（token を 0 件扱いにしない）"
        )
    prefix = _blob_prefix(dest)
    urls: dict[int, str] = {}
    for item in result.items:
        if item.status not in ("saved", "skipped") or item.bytes <= 0:
            continue
        file_path = dest / item.file
        if not file_path.is_file():
            # manifest は「保存済み」と言っているのに実体が無い。黙って飛ばすと
            # 欠損が見えないので止める（次の resume で取り直す）。
            raise StorageError(
                f"manifest が {item.file} を saved としているが実体が無い: {file_path}"
            )
        urls[item.seq] = upload_blob(
            http,
            f"{prefix}/{item.file}",
            file_path.read_bytes(),
            content_type="image/jpeg",
            token=token,
            timeout=timeout,
        )

    manifest_path = dest / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise StorageError(f"manifest を読めない: {manifest_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise StorageError(f"manifest が壊れている: {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise StorageError(f"manifest の形式が不正: {manifest_path}")
    manifest["blob_prefix"] = prefix
    for row in manifest.get("items", []):
        if not isinstance(row, dict):
            continue
        url = urls.get(row.get("seq"))
        if url is not None:
            row["blob_url"] = url

    manifest_url = upload_blob(
        http,
        f"{prefix}/{MANIFEST_NAME}",
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
        content_type="application/json",
        token=token,
        timeout=timeout,
    )
    # Blob 上の manifest にも自分の URL を入れる（ローカルと中身を一致させる）。
    # 2 回目の PUT は同じパスを上書きする。
    manifest["blob_manifest_url"] = manifest_url
    body = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _write_text_atomic(manifest_path, body)
    try:
        upload_blob(
            http,
            f"{prefix}/{MANIFEST_NAME}",
            body.encode("utf-8"),
            content_type="application/json",
            token=token,
            timeout=timeout,
        )
    except StorageError:
        # 2 回目が失敗したら、Blob 上の manifest（1 回目）と一致するよう
        # ローカルから自己 URL を消す。
        manifest.pop("blob_manifest_url", None)
        _write_text_atomic(
            manifest_path,
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        raise
    return manifest_url


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fetch.py",
        description=(
            "plan.json の image_url から画像を取得して保存する"
            "（1 枚失敗は exit 0 で manifest に残す。予算超過は exit 2）"
        ),
    )
    parser.add_argument("--plan", required=True, metavar="PATH", help="plan.json")
    parser.add_argument(
        "--out", default=None, metavar="DIR", help="出力先（既定: plan.json の隣）"
    )
    parser.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="既存ファイル（サイズ > 0）を skip する（既定: 有効）",
    )
    parser.add_argument(
        "--provider",
        default=None,
        choices=PROVIDERS,
        help="manifest に記録する provider（既定: config の provider）",
    )
    parser.add_argument(
        "--upload-blob",
        action="store_true",
        help="保存後に Vercel Blob へアップロードする（既定: しない）",
    )
    parser.add_argument(
        "--upload-r2",
        action="store_true",
        help="保存後に Cloudflare R2 へアップロードする（wrangler CLI。既定: しない）",
    )
    parser.add_argument(
        "--config", default=str(DEFAULT_CONFIG), metavar="PATH", help="config.yaml"
    )
    parser.add_argument("--timeout", type=float, default=30.0, metavar="S")
    return parser


def _route_from_geojson(path: Path) -> RouteGeometry | None:
    """plan.py が書いた `plan.geojson` を読む（無ければ None）。

    plan.json は契約上スキーマを変えないので、形状だけ別ファイルにする。
    """
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    features = payload.get("features") if isinstance(payload, dict) else None
    if not isinstance(features, list) or not features:
        return None
    geometry = features[0].get("geometry") if isinstance(features[0], dict) else None
    if not isinstance(geometry, dict):
        return None
    kind = geometry.get("type")
    coords = geometry.get("coordinates")
    if kind == "LineString" and isinstance(coords, list):
        groups = [coords]
    elif kind == "MultiLineString" and isinstance(coords, list):
        groups = coords
    else:
        return None

    legs: list[LegGeometry] = []
    for group in groups:
        if not isinstance(group, list):
            continue
        try:
            points = tuple((float(p[1]), float(p[0])) for p in group)
        except (IndexError, TypeError, ValueError):
            continue
        if len(points) < 2:
            continue
        legs.append(LegGeometry(points=points, distance_m=0.0, maneuver_points=()))
    if not legs:
        return None
    properties = features[0].get("properties") or {}
    return RouteGeometry(
        legs=tuple(legs),
        travel_mode=str(properties.get("travel_mode") or ""),
        total_distance_m=float(properties.get("total_distance_m") or 0.0),
        traffic_model="",
    )


def _repair_if_needed(
    plan,
    cfg: dict,
    provider: str,
    client: httpx.Client,
    transport: httpx.BaseTransport | None,
) -> None:
    """サーバ側の Google Static 取得でも、駅構内 pano を近傍の屋外 pano に差し替える。

    - Google Static のみ（google_web は shard 側で同じ処理をする）
    - 車モードのみ（徒歩は屋内もあり得る）
    - transport 注入時（テスト）はネットワークに出ないので何もしない
    """
    if provider != "google_static":
        return
    if transport is not None:
        return
    if str(read_env("SVR_PANO_GUARD") or "1") == "0":
        return
    if (plan.route.travel_mode or "").upper() != "DRIVE":
        return
    key = read_env("SVR_SERVER_KEY")
    if not key:
        return
    try:
        session = create_tile_session(client, key)
    except PanoGuardError as exc:
        # 屋内判定だけが使えない。取得は続け、無効化したことを明示する。
        print(f"fetch.py: pano guard を無効化（{exc.describe()}）", file=sys.stderr)
        return
    report = repair_samples(
        plan.samples,
        plan.route,
        GeoMathImpl(),
        client,
        session,
        key,
        reject_indoor=True,
    )
    for error in report.errors:
        print(f"fetch.py: pano guard 失敗 {error}", file=sys.stderr)
    if not report.fixed:
        return
    params = image_params_from_config(cfg)
    streetview = StreetViewClientImpl(client=client, key=key)
    for sample in plan.samples:
        if sample.status == "ok":
            sample.image_url = streetview.build_image_url(sample, params)
    print(f"fetch.py: 駅構内 pano / 穴 {report.fixed} 件を補修した", file=sys.stderr)


def _run(
    args: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None,
    budget_state: Path | None,
) -> int:
    plan_path = Path(args.plan)
    if not plan_path.is_file():
        raise UsageError(f"plan.json が見つからない: {plan_path}")

    plan, payload = load_plan_json(plan_path)
    route = _route_from_geojson(plan_path.with_suffix(".geojson"))
    if route is not None:
        plan.route = route
    out_dir = Path(args.out) if args.out else plan_path.resolve().parent

    cfg = load_config(args.config)
    # plan.json に記録された provider を優先（無ければ config）。manifest の
    # provider が実取得元と食い違わないようにする。
    recorded = payload.get("provider") if isinstance(payload, dict) else None
    if (
        args.provider is not None
        and isinstance(recorded, str)
        and args.provider != recorded
    ):
        raise UsageError(
            f"--provider {args.provider} が plan.json の provider {recorded} と違う。"
            "plan.json を取り直すか、--provider を外す"
        )
    override = args.provider or (recorded if isinstance(recorded, str) else None)
    provider = _select_provider(cfg, override)
    source = _ManifestSource(provider)
    guard = _budget_guard(cfg, budget_state)

    if args.upload_blob and args.upload_r2:
        raise UsageError("--upload-blob と --upload-r2 は同時に使えない")

    client = (
        httpx.Client(transport=transport) if transport is not None else httpx.Client()
    )
    try:
        _repair_if_needed(plan, cfg, provider, client, transport)
        result = acquire(
            plan,
            source,
            client,
            out_dir,
            guard,
            resume=bool(args.resume),
            timeout=args.timeout,
        )
        manifest_url: str | None = None
        if args.upload_blob:
            manifest_url = _upload(
                client, out_dir, result, timeout=args.timeout
            )
        elif args.upload_r2:
            manifest_url = _upload_r2(out_dir, cfg, result)
    finally:
        client.close()

    print(
        f"取得: 保存 {result.saved} / skip {result.skipped} / 失敗 {result.failed}"
        f"（対象 {len(result.items)} 枚）"
    )
    print(f"manifest: {result.manifest_path}")
    if manifest_url is not None:
        print(f"公開 manifest: {manifest_url}")
    if result.budget_exceeded:
        print(
            "fetch.py: 予算超過で停止した。残りは manifest の failed を確認して再実行する",
            file=sys.stderr,
        )
        return EXIT_USAGE
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    budget_state: Path | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args, transport=transport, budget_state=budget_state)
    except (UsageError, ConfigError, PlanFileError) as exc:
        print(f"fetch.py: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except StorageError as exc:
        print(f"fetch.py: {exc}", file=sys.stderr)
        return EXIT_STORAGE
    except Exception as exc:  # noqa: BLE001
        print(
            f"fetch.py: 想定外のエラー: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return EXIT_UNEXPECTED


if __name__ == "__main__":
    raise SystemExit(main())
