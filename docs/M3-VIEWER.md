# M3 計画 UI（地図 + 見積）

> 画像スライドショーは削除した。現在は計画専用（地図 + 見積）。画像はローカルで取得する。

`viewer/` の静的 3 ファイル。ビルド不要。Google の課金は無い（地図は OSM タイル）。

## 1. 起動

```bash
# 撮影済み run がある状態で
.venv/bin/python -m uvicorn app:app --port 8000
# → http://127.0.0.1:8000/viewer/
```

- 引数なし: `out/**/manifest.json` のうち **更新が最新** の run を自動で読む。
- `?run=<runs_root からの相対>`: run を指定（例 `35-72766-.../20261204T131821Z`）。
- 既定: `viewer/config.json` の `/r2/latest/manifest.json`（Pages の Basic Auth 内側）。
- `?manifest=<URL>`: manifest を直接読む（ローカルでは `/api/manifest` にフォールバック）。
  画像は `items[].r2_url` → `items[].blob_url` の順で使う。
  R2 は `--upload-r2` 済みの run。

## 2. API（ローカル閲覧用）

| メソッド | パス | 返すもの |
|---|---|---|
| GET | `/viewer/` | `viewer/index.html`（`/viewer` は 307 で `/viewer/`） |
| GET | `/viewer/*` | viewer の JS/CSS |
| GET | `/api/manifest?run=` | `{run, manifest}`。run 省略時は最新 |
| GET | `/api/image?run=&seq=` | `images/{seq:04d}.jpg` |

- `run` は `settings.runs_root`（既定 `out/`）配下の相対パスのみ。
  絶対パス・`..`・外を指すパスは 400。
- `seq` は 0 以上。無い画像は 404。
- manifest が壊れている・読めない場合は 500（空扱いにしない）。

## 3. 画面

- スライドショー: ←/→、再生/停止（2.5 秒）。`Space` でも再生切替。
- 表示: seq / 位置 / 撮影日 / heading / pano_id。
- 地図: Leaflet + OSM。`manifest.route.legs` を polyline で描く。
  route が無い旧 manifest は撮影点を順に結ぶ（近似）。
- 現在画像の位置に赤丸。地図は現在点へ pan。
- 失敗点（`failed`）と実体なしはスライドから除外。
- `manifest.attribution` を表示。Leaflet の attribution は隠さない。

## 4. 画像の出どころ

- ローカル: `/api/image`（manifest の `file` を seq から引く）。
- Blob: `items[].blob_url`。manifest 自体も Blob の公開 URL を渡す。
- 画像の加工・トリミングはしない（`docs/CONTRACT-R5.md`）。

## 5. テスト

`tests/test_app.py`:
- `/viewer/` と `/viewer/app.js` が返る。
- manifest が無いとき 404。
- ローカル run の manifest / 画像が返る。
- `run=../outside`・絶対パスは 400（読み出し範囲外を拒否）。
