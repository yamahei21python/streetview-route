# M3 画像取得（acquire）と Vercel Blob

実装: `streetview_route/{domain,planning,infra}/acquire.py`、`streetview_route/apps/cli/fetch.py`、`streetview_route/{domain,planning,infra}/store.py`（Blob backend）。
実通信テストはしない（httpx MockTransport のみ）。

## 1. 取得単位

- 対象: `plan.samples` の `status == "ok"` だけ。hole / duplicate / pending は触らない。
- URL: `sample.image_url`（plan 時に組み立て済み）をそのまま GET。作り直さない。
- 保存: `dest/images/{seq:04d}.jpg`（seq は `SamplePoint.index`）。
- UA: google_web と同じ通常 Chrome UA を送る（UA 無しは 403）。
- 非 200、空 body、`content-type` が `image/` 以外、transport 例外 = `failed`。
  1 枚失敗でも残りを続ける（Google は 200 で HTML の同意画面を返すことがある）。
- 途中失敗後、同じ `--plan` で再実行すれば manifest が上書きされ、失敗分だけ再取得。

## 2. resume 判定

- `resume=True`（既定）: `dest/images/{seq:04d}.jpg` が存在し、サイズ > 0、かつ
  既存 `manifest.json` の `pano_id` と `bytes` が一致するときだけ skip。
  manifest が無い（旧版）場合はサイズだけ。不一致は別画像・壊れた画像とみなして再取得。
- skip は課金しない（`guard.record` を呼ばない）。
- サイズ 0 のファイルは未取得扱いで再取得する。
- `--no-resume`: 常に取り直す（既存ファイルは上書き）。

## 3. 課金記録の単位

- `guard.check_and_raise("image", 1)` を各 fetch の直前に 1 回（早期失敗用）。
- 実際の加算は `guard.record_with_limit("image", 1)`（上限確認と加算を排他で行う）。
  保存できた枚数だけ。同時実行で先に使い切られていれば保存を取り消して `failed`。
- 404 / 500 / 空 body / 通信失敗 / skip は記録しない。
- 予算超過: 取得を止め、超過分と以降を manifest に `failed`（error=`予算超過: ...`）で残す。
  CLI は exit 2。保存済みは残る（resume 可能）。

manifest の `bytes` は保存した実サイズ。skip は既存ファイルのサイズ。

## 4. 失敗時の扱い

- CLI `streetview_route/apps/cli/fetch.py`: **1 枚失敗は exit 0**。失敗は `manifest.json` の `items[].status="failed"` と
  `error` に残す。件数は標準出力に出す（「0 件保存で成功」にしない）。
- exit code:
  - 0: 取得完了（一部 failed を含む）
  - 2: 引数不正 / plan.json 不備（ok 点に image_url が無い）/ 予算超過
  - 5: storage（manifest・ファイル書き込み）失敗
  - 1: 想定外
- plan.json の ok 点に `image_url` が無い場合は **再計画しない**（exit 2）。
  plan.py を再実行して plan.json を作り直す。
- manifest の provider は plan.json の `provider` を優先（無ければ config、`--provider` で上書き）。

## 5. manifest.json

`dest/manifest.json`。`manifest_version = 1`。

```json
{
  "version": 1,
  "generated_at": "2026-12-04T00:00:00+00:00",
  "provider": "google_static",
  "license": "Google-Maps-Platform-Terms",
  "attribution": "Google Maps",
  "route": {
    "travel_mode": "WALK",
    "total_distance_m": 1313.0,
    "legs": [
      {"distance_m": 1313.0, "points": [[35.72766, 139.767], [35.7276, 139.7669]]}
    ]
  },
  "items": [
    {
      "seq": 0,
      "pano_id": "…",
      "captured_date": "2024-05",
      "lat": 35.7,
      "lng": 139.7,
      "heading_deg": 45.0,
      "file": "images/0000.jpg",
      "bytes": 69340,
      "status": "saved",
      "error": null
    }
  ]
}
```

- `status`: `saved` | `skipped` | `failed`（manifest は ok 点のみ。hole は含めない）。
- `generated_at` は UTC ISO。`pano_id` は保存する（座標・撮影日も残す）。
- `route` は plan.py が同じディレクトリに書く `plan.geojson` から復元する
  （plan.json のスキーマは変えない）。無ければ空 legs。
- `--upload-blob` 時は `items[].blob_url`、`blob_prefix`、`blob_manifest_url` が追加される。
- Blob のパスは `<run 名>-<絶対パス hash 8桁>/…`（同名ディレクトリでも衝突しない）。
- manifest は atomic 書き込み。Blob 上の manifest にも `blob_manifest_url` を入れる
  （自分自身の URL を含めるため 2 回 PUT する）。

## 6. 保存先 backend

公開保存の推奨は R2（`docs/M3-R2.md`）。以下は Vercel Blob の実装仕様。

`streetview_route/{domain,planning,infra}/store.py`。token は `BLOB_READ_WRITE_TOKEN`（`read_env` 経由）。
無ければ `ConfigError`（0 件扱いにしない）。

### キャッシュ（plan / probe）

- パス: `svr/plans/{sha256}.json`、`svr/probes/{sha256}.json`
- 書き込み: `PUT https://blob.vercel-storage.com/<path>`
  - `Authorization: Bearer <token>`
  - `x-api-version: 7`
  - `x-content-type: application/json`
  - `x-add-random-suffix: 0`
  - `x-allow-overwrite: 1`（既存 path への PUT。manifest の 2 回目に必須）
- 応答 JSON の `url` を返す（`write` の戻り値）。
- 読み込み: list API（`GET https://blob.vercel-storage.com?prefix=<path>`）で URL を引き、
  その URL を GET。404 は cache miss（None）、その他は `StorageError`。
- 同一プロセス内では write 時の `url` を記憶し、list を省く。

### 画像 / manifest（`--upload-blob`）

- パス: `<run ディレクトリ名>/images/0001.jpg`、`<run ディレクトリ名>/manifest.json`。
  run ディレクトリ名 = `--out`（既定は plan.json の親）のディレクトリ名。
- `upload_blob()` を共通利用。content-type は画像 `image/jpeg`、manifest `application/json`。
- token が無ければ exit 2（何も上げない）。

## 7. テスト

`tests/test_acquire.py`:
- 成功 / 404 / 500 / 空 body / transport 例外
- resume（skip・課金なし・0 バイト再取得）/ `--no-resume`
- 課金記録（保存枚数のみ）/ 予算超過（exit 2・残りを failed）
- manifest の中身（version・generated_at・items）
- plan.json 復元（image_url 欠落は PlanFileError）
- Blob: PUT のヘッダ・パス・戻り値、list 経由 read、404/miss、500、token、PlanStore 往復
- fetch CLI: 成功 / 一部失敗 exit 0 / image_url 欠落 exit 2 / 予算 exit 2 / resume

## 7. 実測（2026-12-04）

- run: `out/35-72766-139-76700-35-71997-139-76066/20261204T131821Z/`
- plan: google_web / 16 ok / hole 1 / duplicate 1。route 1.313 km。
- fetch: 保存 16（初回 15 + 再計画後 1）/ skip 15 / 失敗 0。
- 画像: 合計 1.7 MB。`captured_date` は 2017-10〜2023-09。offset 最大 6.3 m。
- `manifest.route` は `plan.geojson`（172 頂点）から復元。
- google_static は同じ pano で 1 枚だけ実測: 200 / image/jpeg / 113,414 B。
- 画像の公開保存は Cloudflare R2 で実測済み（`docs/M3-R2.md`）。
  16 枚 + manifest を PUT、公開 manifest 200 / 画像 200。
- Vercel Blob 実 upload は未実施。理由: `BLOB_READ_WRITE_TOKEN` 未設定、かつ Vercel が
  「Cannot create another store when usage threshold limit is reached (400)」を返す。
  HTTP 経路・ヘッダ・戻り値は MockTransport で検証済み。
