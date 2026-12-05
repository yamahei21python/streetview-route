# M4 公開計画 API（Vercel）+ Pages プロキシ

公開サイト（Pages）からルート計画（見積）を出せるようにした。画像は取得しない。

## 1. 構成

```
ブラウザ
  → https://streetview-route.pages.dev/        （Basic Auth）
     /api/plan  Pages Function                  （API_BASE / API_TOKEN を付与）
       → https://streetview-route.vercel.app/api/plan （FastAPI / Vercel）
          - X-API-Token 必須
          - provider は google_static のみ
          - computeRoutes 1 回 + 無料 metadata
```

- 画像取得は従来どおりローカル `streetview_route/apps/cli/fetch.py`。
- 公開 API は **計画と見積だけ**。`google_web` は Vercel で動かない（Chromium 不可）。
- Vercel の FS は読み取り専用。cache・予算台帳は `/tmp/svr`（インスタンス毎）。

## 2. Vercel

- Project: `streetview-route`
- URL: https://streetview-route.vercel.app
- Entrypoint: ルートの `app.py`（FastAPI を Vercel が自動検出）
- Environment（Production）:

| 変数 | 用途 |
|---|---|
| `SVR_SERVER_KEY` | Routes / Street View Static / metadata。ブラウザへ出さない |
| `SVR_API_TOKEN` | Pages Function が付ける共有トークン。無い/違うと 401 |
| `SVR_ALLOWED_PROVIDERS` | `google_static` のみ |
| `SVR_BUDGET_STATE` | `/tmp/svr/budget_state.json` |

- `vercel.json`: `app.py` の `maxDuration=60`。
- `.vercelignore`: `out/ .venv/ tests/ docs/` などを除外。

デプロイ:

```bash
vercel deploy --prod

注意: `streetview-route.vercel.app` は手動 alias。デプロイ後に alias が古いままだと
Pages だけ旧コードを見る（`vercel alias ls` で確認し、必要なら
`vercel alias set <deployment-url> streetview-route.vercel.app`）。
```

## 3. Pages

- `viewer/functions/api/plan.js` が同一オリジンの `/api/plan` を受ける。
- Pages secrets:
  - `API_BASE` = `https://streetview-route.vercel.app`
  - `API_TOKEN` = Vercel の `SVR_API_TOKEN` と同じ値
- Basic Auth（`VIEWER_PASSWORD`）は既存のまま。`/api/plan` にも掛かる。

変更時:

```bash
cd viewer
wrangler pages deploy . --project-name streetview-route --branch main
```

## 4. 計画 UI

- 住所入力: 「開始」「終点」に住所 or `緯度,経度`。
- 地図選択:
  - 「開始を地図で指定」→ 地図クリック
  - 「経由地を地図で指定」→ 行を追加してクリック（最大 5）
  - 「終点を地図で指定」→ 地図クリック
  - 指定済みの点は色付きマーカー（開始=緑 / 経由=青 / 終点=赤）。
- 地図クリックは `lat,lng` を 6 桁で入力欄へ書く（あとから編集可）。
- 「計画（見積）」で `/api/plan` → 結果と計画ルートを地図に描画。
- 地図は OSM。Google の Map Load 課金は無い。

## 5. 画像取得（Web / GitHub Actions matrix）

公開サイトの「GitHub Actions で取得」は、plan → shard → merge の 3 段。

```
plan job      computeRoutes 1回 + サンプル生成（probe しない）
  ↓ artfact samples.json
shard job x N 担当点だけ probe → 画像GET 8並列 → /api/store で R2
  ↓ fragments
merge job     pano 重複を統合 → manifest/latest を R2 へ
```

- 8 点以下は 1 shard、それ以上は 4 shard（サイトが自動）。
- shard は `seq % N`。probe の壁時間を 1/N に。
- 画像GET と R2 保存は各 shard 内で **8 並列**。
- public repo は Actions 分数無制限。private は shard 数だけ消費。
- セットアップ（pip + Playwright）が shard ごとに約 1〜3 分かかる。
- 50 点未満は 1 shard の方が速い。

## 6. 画像取得（直接 / Google Static）

計画後に「画像を取得」ボタンが出る（Pages のみ）。

- `POST /api/acquire`（Pages Function）: 1 回 20 枚まで
  - `SVR_SERVER_KEY` は Pages secret（ブラウザへ出さない）
  - Google Static Street View を取得 → R2 に PUT
  - 20 枚ずつクライアントが分割（Workers の subrequest 制限対策）
- `POST /api/publish`: manifest を R2 に書き、`latest` を更新
- 取得結果はサムネイル + 個別 DL + ZIP（JSZip をブラウザで生成）
- 課金: `$0.007/枚`。取得前に確認ダイアログで合計を表示。
- 上限: 1 回 500 枚（UI）。それ以上は分割して実行。
- 失敗は枚数だけ表示（現状、個別理由は UI に出さない）。

## 7. API

`POST /api/plan`

```json
{
  "origin": {"address": "東京都台東区..."} ,
  "destination": {"lat": 35.71997, "lng": 139.76066},
  "waypoints": [{"address": "..."}],
  "mode": "WALK",
  "provider": "google_static",
  "density_mode": "count",
  "target_images": 20,
  "interval_m": 100
}
```

- 地点は `{lat,lng}` か `{address}`。
- `density_mode`: `count`（枚数指定）or `interval`（間隔指定）。
  `interval` のとき `target_images` は無視。詳細は `docs/DENSITY.md`。
- 経由地は最大 5。
- 返り値: `{plan, estimate}`。`plan.route.legs` に形状、`estimate` に見積。
- 画像 URL は含むが取得はしない。

## 8. セキュリティ

- Vercel API は `X-API-Token` が無いと 401。token は Pages の secret のみ。
- ブラウザから Vercel を直接叩けない（token 不明）。
- Pages は Basic Auth。ユーザー名は任意、パスワードは `VIEWER_PASSWORD`。
- `SVR_SERVER_KEY` は Vercel の環境変数のみ。レスポンスの `image_url` からは
  `key` を除去済み（`app.py _redact_url`）。

## 9. 課金・上限

- 1 計画 = computeRoutes 1 回（$0.005）。metadata は無料。画像 0。
- 同じ入力は Vercel の `/tmp` cache が効けば 0 円（インスタンス生存中だけ）。
- Google Console の quota を推奨:
  - Routes: 50/day
  - Street View Static: 150/day
  - Maps JS: 100/day
- 公開 Basic Auth を知っている人だけが計画できる。共有パスワードなので注意。

## 10. 実測（2026-12-04）

- Vercel 直接:
  - token 無し `/api/map-config` → 401
  - token 有り → 200、`providers=["google_static"]`
  - `POST /api/plan` 谷中 1.313km → 200、14 枚、route $0.005、5.1s
  - `provider=google_web` → 400（許可外）
- Pages プロキシ:
  - Basic Auth 無し → 401
  - 有り → 200（計画 JSON）
- ブラウザ（Pages）:
  - 住所/座標を入れて「計画（見積）」→ 19 枚、穴 0、地図に plan 21 layer
  - 地図クリックで開始/終点を設定 → 入力欄に座標、マーカー 2 個
  - 短区間 148m / 4 枚で「画像を取得」→ 4 枚保存、サムネイル 4、ZIP ダウンロード成功
  - JS エラー 0

## 11. 既知の制約

- Vercel の `/tmp` はインスタンス毎。予算台帳・cache は永続しない。
- 本番では `google_static` のみ。`google_web` はローカル専用。
- 画像取得は Web（Pages Function + R2）とローカル CLI の両方。
- Web 取得は google_static のみ。`google_web` はローカル専用。
- Web 取得の予算ガードは無い（Basic Auth + 確認 + 500 枚上限）。GCP quota で守る。
EOF
