# streetview-route 設計サマリ

決定済み合意（グリル完了）。実装前に最終確認を取る文書。

## 1. 目的
個人専用。地図 UI で開始・終点・経由地（最大 5）を選ぶと、その道のりの Street View 画像を順に取得して、時系列で眺める。

- 利用者: 一人。外部公開はしない前提（URL は password 保護）
- 画像の利用: 私的閲覧のみ
- 実行数: 1 回 1 ルート（同一条件の再生成は cache / 保存済み Blob で再課金しない）

## 2. 技術構成（確定）

| 要素 | 決定 |
|---|---|
| ルート計算 | Routes API `computeRoutes`（Directions API Legacy は使わない） |
| 画像 | Street View Static API（画像 = 課金、metadata = 無課金） |
| 地図 UI | Maps JavaScript API（ブラウザ）＋ 地図は明示ボタンで初期化 |
| バックエンド | FastAPI 単一プロセス（`app.py` が static HTML と `/api/*` を両方出す） |
| 実行 | ローカル `127.0.0.1`（`0.0.0.0` バインドはフラグ）＋ 最終的に Vercel |
| Vercel | ネイティブ Python ランタイム。**Python 3.12 に pin**（Vercel 既定 3.12、ローカル 3.15 は使わない） |
| 画像の保存 | **Vercel Blob に上げて Web から見る**（1GB 内。公開 URL に写真が出ることは了解済み） |
| repo | GitHub private（`yamahei21python`）＋ Vercel Git 連携。**preview deployments は閉じる** |
| UI | `static/index.html` + vanilla JS（ビルド工程なし）。日本語 UI |
| CLI | `plan` サブコマンドのみ（dry-run・画像 0・無課金） |

## 3. ファイル構成（2026-12-03 時点で実在 + 予定）

```
streetview-route/                     git repo (main)。out/ と .env は管理外
  pyproject.toml                      Python 3.12 pin。[tool.pytest] testpaths=tests
  requirements.txt                    Vercel ネイティブ Python ランタイム用
  config.yaml                         密度・画像パラメータ・上限・予算・cache。単価は null のまま（実測後に注入）
  .env.example                        SVR_SERVER_KEY / SVR_BROWSER_KEY / BLOB_READ_WRITE_TOKEN / SVR_PUBLIC_ORIGIN
  scripts/
    gcp_setup.sh                      完成。project/請求先/API 有効化/key 2 本(referrer 込み)/予算。quota は Console 案内
    test_runner.sh                    uv + Python 3.12 venv で全 test（156+ 件）
    verify_apis.py                    完成。raw httpx（svr を import しない診断床）。exit 0/2/3/4/5
    plan.py                           委任中（M1 CLI: dry-run 見積 JSON）
  svr/
    config.py                         完成。既定値を作らない。null を 0 にしない。禁止値拒绝
    core/ types.py errors.py geo.py sampler.py budget_guard.py store.py planner.py estimate.py   完成
    api/ routes_client.py streetview_client.py env.py                                          完成
  static/index.html, app.py, vercel.json     未作成（M2/M4）
  tests/  test_geo test_sampler test_clients test_guard_store test_planner test_integration_local
          test_config test_estimate test_plan_cli
  docs/   DESIGN.md CONTRACT.md CONTRACT-R1.md CONTRACT-R2.md TEST-ROUTES.md gcp-setup.md
  out/    作業出力（git 外）
```

契約文書の読み順: `CONTRACT.md` → `CONTRACT-R1.md`（統合で確定した変更）→ `CONTRACT-R2.md`（CLI・見積 JSON）。

## 4. API 呼び出し仕様

### 4.1 computeRoutes
```
POST https://routes.googleapis.com/directions/v2:computeRoutes
X-Goog-Api-Key: <SVR_SERVER_KEY>
X-Goog-FieldMask: <必要な最小のみ>
```
body:
- `origin` / `destination`: `{location:{latLng}}`（UI クリック由来）または `{address:"..."}`（テキスト入力由来）
- `intermediates`: 経由地（最大 5）。pass-through 扱い
- `travelMode`: `WALK` または `DRIVE`
- `drivingOptions.trafficModel`: **`TRAFFIC_FREE` 既定**（polyline を決定的にして cache を当てる）。UI で `BEST_GUESS` に切替可

必要なフィールド（polyline・leg 距離・step の境界点）は **M1 の実応答で確定**する。FieldMask の名前を推測で固定しない。

### 4.2 Street View metadata（無課金・クォータ消費なし）
```
GET maps.googleapis.com/maps/api/streetview/metadata
    ?location=<lat>,<lng>&radius=50&source=outdoor&key=<server>
```
使う: `pano`、`location.latLng`（sample 点からの距離）、`photo_data.date`（撮影日）、`copyright`、`status`
→ **メタデータで測れるのは「撮影日」だけ。リクエスト側で年を指定する手段は無い**（常に最新）

### 4.3 Street View image（課金）
```
GET maps.googleapis.com/maps/api/streetview
    ?pano=<pano_id>&size=640x640&heading=<route 進行方向>&fov=90&pitch=0
    &radius=50&source=outdoor&return_error_code=true&key=<server>
```
- `return_error_code=true` 必須（無いと「no imagery」のグレー画像が課金込みで返る）
- `scale` は Street View Static API の公式パラメータに無い → 使わない
- 規約: **画像のキャッシュ・保存は原則禁止。例外は panorama ID のみ（無期限保存可）**。Vercel Blob に PNG を置くのは規約違反を自認した私的アーカイブ（了解済み）。pano ID と座標は正しく保存し、pano が消えたら座標から再検索する

### 4.4 Maps JavaScript API（ブラウザ）
- browser key（referrer 制限: `localhost:*`, `*.vercel.app`, 本番ドメイン）
- **地図は「地図を開く」ボタンで初期化**（自動ロードしない＝Map Load 消費を自分の明示操作分だけに絞る）
- sample 点はマーカー、選択地点は開始/経由/終点の 3 種。プレビュー polyline はバックエンド応答から描く（Directions service は legacy なので使わない）
- **アトリビューション必須**: Google Maps ロゴ（16–19dp）またはテキスト `Google Maps`（`translate="no"`、画像と同じ視覚コンテナ内）

## 5. 取得アルゴリズム（ユーザー要望「枚数は動的に調整」）

1. polyline 復号 → 沿い距離の累積配列
2. 基準点: 各 leg の maneuver / step 境界点を必ず含める
3. 補間: 初期間隔 **100m**。目標枚数 **20**（UI で変更可）
4. 穴検出: 各 sample 点で metadata を取り、pano 無し / 距離が遠い点を穴として記録
5. 穴適応: 穴が 1 本以上あれば **その区間だけ間隔を寄げる。最小 40m。リトライ上限 2 回**
6. 除外: `pano_id` 重複除去、沿い距離で整列、skipped は理由付きで `meta.json` に残す
7. 見積確定 → 承認 → **画像取得（ここで初めて課金）**

UI（M2）: dry-run の結果（点が地図にプロットされた状態）で **点を個別に on/off できる**。除外は距離予算に反映される。

## 6. コスト見積の式

```
cost = N_image × unit_price(Static Street View)      # メタデータは 0
     + 1 × unit_price(computeRoutes)
     + N_map_open × unit_price(Map Load)
```
- `unit_price` は **コードにハードコードしない**。`scripts/verify_apis.py` が Console 側の実測情報を出すので、それを `config.yaml` に書く（実測値の注入）
- 上限: 枚数 100 / ルート。ローカル budget_guard: 画像 1 日 120（Console quota 150 の下方値）、月 600
- dry-run は画像 0。M1 の課金は computeRoutes 1 回のみ

## 7. Milestone

| | 内容 | 完了条件 | 課金 |
|---|---|---|---|
| **M1** | plan のみ（Routes API → sample 生成 → 穴適応 → 見積 JSON）。画像 0 | pytest 通過。谷中 銀の鈴→根津神社（WALK 约 0.9km）で computeRoutes 1 回、metadata だけで pano 有無・距離・穴数を実測し JSON に出す。skipped 理由が読める | **1 回のみ** |
| **M2** | ローカル UI（地図選択・経由地追加・mode切替・点の on/off・dry-run 見積・目標枚数） | 目標 20 枚の見積が UI に出て、点の除外が見積に反映される | Map Load 数 + metadata 0 |
| **M3** | 撮像 + Blob + `index.html`（スライドショー主、GeoJSON + Leaflet/OSM でルート形状。Google 課金なし） | 谷中ルートで撮像完了、Blob 経由で Web から時系列で見られる、resume が効く | 画像 N 枚 |
| **M4** | GitHub private + Vercel deploy、key 2 本（server/browser）、referrer 制限、Deployment Protection password、preview 閉じる、月予算 5 USD、日次 quota（SV 150 / Maps JS 100 / Routes 50） | 本番 URL が password 付きで動き、地図はボタンでのみ開く | 同上 |

Phase 2（今やらない）: Autocomplete 検索入力、左右 2 枚、過去画像（Tiles API 系統）、KML/GPX、route 保存・一覧・再開、複数ルート、ジョブ管理。

## 8. 設定（`config.yaml` の実際の内容）

> 実際のファイル。`svr/config.py` はここに無いキーを要求したら `ConfigError`（既定値を作らない）。`svr/core/estimate.py` は `pricing.*` が null のものを金額として出さない

```yaml
# 運用値はここに寄せる。コードにハードコードしない
route:
  travel_mode_default: WALK
  # 既定は TRAFFIC_FREE: polyline を決定的にして cache を当てる
  traffic_model: TRAFFIC_FREE
  max_waypoints: 5

density:
  interval_m: 100
  target_images: 20
  min_interval_m: 40
  max_images: 100
  hole_retry_rounds: 2

streetview:
  size: 640x640
  fov: 90
  pitch: 0
  radius_m: 50
  source: outdoor
  heading: route
  return_error_code: true
  # scale は Street View Static API に存在しない（持たない）

budget:
  images_per_day: 120
  images_per_month: 600
  state_path: budget_state.json

pricing:
  # 実測してから埋める。null のままなら見積に「単価不明」と出す
  static_street_view_unit_usd: null
  compute_routes_unit_usd: null
  map_load_unit_usd: null

cache:
  backend_local: out/.cache
  backend_prod: vercel_blob
  probe_cache: true

server:
  host: 127.0.0.1
  port: 8000
```

cache key に使う字段（`svr/core/store.py` の `plan_cache_key`）: origin / intermediates / destination / travel_mode / traffic_model / density / image_params。**pano_id は含めない**（公式に「pano ID は変わる。座標を保存しろ」）。

## 9. 未確定として明示している点（正直な残り）

開いているもの（実測が必要）:
1. computeRoutes の FieldMask / レスポンスの正確なフィールド名 → **M1 の live 1 回の応答を `tests/fixtures/` に録画して確定**（`svr/api/routes_client.py` は `FIELD_MASK_FIELDS` を定数にし、欠落キーは `RouteError` で落とす作り。推測で空にしない）
2. pass-through 経由地の指定方法（intermediates の stop-over / pass-through の挙動）→ M1 の実応答で確認
3. Vercel Blob を Python から叩く方法（`svr/core/store.py` の `VercelBlobBackend` は `NotImplementedError("verify in M3")` のまま）→ M3 冒頭で検証
4. 谷中ルートの実際の Street View coverage（穴が何箇所出るか未知）→ probe で測る
5. Static Street View の単価の実数 → Console pricing で実測して `config.yaml` の `pricing.*` に入れる（**null の間は見積に「単価不明」と出る**。0 円として化かない）

解決済みのもの（誤りだったものを訂正）:
- ~~`gcp_setup.sh` の gcloud コマンド確度~~ → `--help` と公式 docs で確認済（`docs/gcp-setup.md` §7）。残る人手は quota 設定と本番ドメインの referrer 追加だけ
- service 名は `routes.googleapis.com` / `street-view-image-backend.googleapis.com` / `maps-backend.googleapis.com` / `apikeys.googleapis.com`（Street View Static の service 名は `street-view-static-...` ではない）
- `--allowed-referrers` は**正規表現**のリスト（Console 画面の URL ワイルドカード `http://localhost:8000/*` とは別書式）。docs に両方を併記
- 予算金額は**請求先アカウントの通貨**。JPY 請求先で `--budget-amount=5` は ¥5。`--budget` で数值を渡す設計にした

## 10. テスト方針（Q33 決定）

- 純ロジック（polyline 復号・沿い距離・bearing・sampler・穴適応・重複除去・見積）は合成 polyline の unit test
- 穴適応の 1 本だけ、実 metadata 応答の録画（fixture）で回帰
- 実ルートスモーク 2 本: 谷中 銀の鈴→根津神社（主）、coverage の悪い区間（穴検証）
- 実行: `bash scripts/test_runner.sh`（uv + Python 3.12 venv。`PYTHONPATH=.` で import。テストで実ネットワークを使わない）

## 11. 実装状態（2026-12-03）

| 部分 | 状態 |
|---|---|
| `svr/core/` types・errors・geo・sampler・budget_guard・store・planner・estimate | 実装 + test 済 |
| `svr/api/` routes_client・streetview_client・env | 実装 + test 済（`httpx.MockTransport` のみ。実 API 未接続） |
| `svr/config.py` | 実装 + test 済（本物の `config.yaml` が読める） |
| `scripts/gcp_setup.sh` / `docs/gcp-setup.md` | 完成（`--dry-run` で gcloud 実行ゼロを確認） |
| `scripts/verify_apis.py` | 完成。key 無しで exit 2 まで確認。**実 API 検査は未実施**（key が無い） |
| `scripts/plan.py` | 委任中 |
| FastAPI / static / Vercel / Blob backend | 未着手（M2〜M4） |

テスト: 156 件 passed（U-cli 追加で増える）。

### M1 を閉じるために必要なのは 3 つだけ
1. `gcloud auth login` → `./scripts/gcp_setup.sh --auth`（**あなた操作**。請求先のカード登録が無いと途中で止まる）
2. `SVR_SERVER_KEY` を `.env` に入れて `verify_apis.py`（metadata 0 円 → computeRoutes 1 回）を通して、応答を `tests/fixtures/computeRoutes_walk_yanaka.json` に録画 → FieldMask とフィールド名の確定
3. `plan.py` を同じルートで回して見積 JSON（枚数・穴・skipped 理由・推定コスト）を出す

