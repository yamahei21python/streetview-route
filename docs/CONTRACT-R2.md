# 追補 R2（M1 CLI と見積 JSON の仕様）

`docs/CONTRACT.md` と `docs/CONTRACT-R1.md` が先。それらを変えていない前提で、M1 の残り 2 unit だけを定義する。

## 確定した前提（R1 までで実在するもの）
- `streetview_route/{domain,planning,infra}/planner.py` の `Planner.plan(...)` は `PlanResult` を返す。**画像を取得しない**（`image_url` は URL 文字列だけ。課金は実取得時）
- `streetview_route/{domain,planning,infra}/budget_guard.py` の `BudgetGuard`（`check_and_raise(kind, n)` / `record(kind, n)` / `used` / `remaining`）
- `streetview_route/{domain,planning,infra}/store.py` の `PlanStore`（local backend: `<root>/plans|probes/<key>.json`）
- `streetview_route/providers/routes_client.py` の `RoutesClientImpl(geo=...)`、`streetview_route/providers/streetview_client.py` の `StreetViewClientImpl`、`streetview_route/{domain,planning,infra}/env.py` の `require_env`
- `streetview_route/{domain,planning,infra}/geo.py` の `GeoMathImpl`
- config は `config.yaml` に集約（コードにハードコードしない）。`pricing.*` は `null` 可 → 見積では「単価不明」として出す（0 円として化かない）

## U-config: `streetview_route/config.py` + `tests/test_config.py`
```python
def load_config(path: str | Path) -> dict      # YAML を読む。無ければ ConfigError（路径を含む）
def density_from_config(cfg: dict) -> DensityConfig
def image_params_from_config(cfg: dict) -> ImageParams
def pricing_from_config(cfg: dict) -> dict      # None を 0.0 に変換しない
def budget_limits_from_config(cfg: dict) -> dict  # images_per_day / images_per_month / state_path
```
- 既定値を作らない: 要求キーが無ければ `ConfigError("config.yaml に density.interval_m が無い")` のように**キー名を書く**
- 型検証: 数値キーに文字列が来たら `ConfigError`。`travel_mode` は `WALK|DRIVE` 以外拒绝。`traffic_model` は `TRAFFIC_FREE|BEST_GUESS` 以外拒绝
- `max_waypoints` を超える経由地はここで弾かない（client 側の `ValueError` に任せる）
- test: 実 `config.yaml`（リポジトリにある本物）が読めること。欠落・型違い・禁止値の拒否。`null` が `None` のまま残ること

## U-estimate: `streetview_route/{domain,planning,infra}/estimate.py` + `tests/test_estimate.py`
```python
def build_estimate(result: PlanResult, pricing: dict) -> dict
def render_summary(estimate: dict) -> str        # 人間が読む日本語 1 画面
```
`build_estimate` の出力キー（この名前で固定）:
```
route:        travel_mode, traffic_model, total_distance_m, leg_count
plan:         estimated_images, counts_by_status, rounds_used, interval_m_used
samples:      [{seq, distance_m, lat, lng, heading_deg, kind, status, pano_id,
               captured_date, offset_m, skip_reason, image_url}]
holes:        [{seq, distance_m, reason}]        # status=="hole" のものだけ
dropped:      {duplicate, hole, by_max_images}   # 理由別の件数（無いのは 0 でよい = 件数なので）
cost_estimate_usd: {"image": .., "route_call": .., "total": ..} | {"unknown": ["static_street_view_unit_usd", ...]}
budget:      {images_per_day, images_per_month, used_day, used_month, remaining_day, remaining_month}
attribution: "Google Maps"                       # 表示必須である旨を JSON にも残す
```
- **単価が `None` のものは金額を出さない**。`cost_estimate_usd = {"unknown": [キー名...]}` にする。0.0 で埋めない
- `image_url` を JSON に含める（M3 で Blob に保存する前の planned URL。ここで取得しない＝課金しない、という注記キー `"note"` を入れる）
- `render_summary` は枚数・穴数・間隔・推定コスト（不明なら「単価不明」）・budget 残りを 1 画面で出す。表組みは簡潔に
- test: 合成 `PlanResult`（穴あり・重複あり・max_images で間引きあり）からキーが揃っていること、単価 `None` で `unknown` になること、件数と `estimated_images` が一致すること

## U-cli: `streetview_route/apps/cli/plan.py`（新規 CLI）
引数（`argparse`）:
```
--config PATH          既定: リポジトリの config.yaml
--origin   住所 or "lat,lng"
--destination 同上
--waypoint 住所 or "lat,lng"   （最大 max_waypoints 個。順は保持）
--mode     WALK|DRIVE          既定は config.route.travel_mode_default
--interval / --target / --min-interval / --max-images   config 値を上書きする
--no-probe-cache
--out PATH             既定: out/<slug>/<timestamp>/plan.json
```
- 住所文字列は `Place(address=...)`、`"lat,lng"` は `Place(lat=..,lng=..)`。**住所の解決は Routes API に委譲**（Geocode API を別に叩かない）
- 座標パース失敗は即終了（`usage` を出さない。`plan.py: 地点の形式が不正: <文字列}` のような 1 行）
- 実行は 1 回: `RoutesClientImpl` + `StreetViewClientImpl` + `GeoMathImpl` + `BudgetGuard` + `PlanStore`（backend は `cache.backend_local`）を組んで `Planner.plan(...)`
- `build_estimate` の dict を `--out` に書き、`render_summary` を stdout に出す。**key は env 経由**（`SVR_SERVER_KEY`。無ければ `MissingKeyError` の旨 1 行で終了）
- **画像を取得しない**。`estimated_images` が 0 の場合は exit 0 だが、`warnings` に「撮像対象 0」を残す
- CLI は `svr` のロジックをここに書かない（parse → wire → run → print だけ）

## U-verify: `streetview_route/apps/cli/bench/verify_apis.py`（ ops スクリプト。`svr` を import しない）
`svr` が壊れていて通る診断床としての raw `httpx` 実装。1 回でkey/有効化/課金可否を切り分ける。
```
--project ID        表示用（key 取得手順を出す）
--with-image        付けたときだけ画像 1 枚（既定は画像 0 = 課金は computeRoutes 1 回のみ）
--origin/--destination  既定は谷中 銀の鈴→根津神社の座標（WALK）
```
検査順（**この順を変えない**。無料から課金へ）:
1. `GET /maps/api/streetview/metadata`（無課金）→ `status` と `pano` を表示
2. `POST routes.googleapis.com/directions/v2:computeRoutes`、`X-Goog-FieldMask: routes.distanceMeters,routes.legs.distanceMeters`（最小）→ 距離を表示
3. `--with-image` のとき `GET /maps/api/streetview?...&return_error_code=true` → JPEG バイト数
- 失敗時の見方を表示する（`API_DISABLED` / `BILLING_NOT_ENABLED` / `API_KEY_INVALID` / referrer blocked / 429 → 対処 1 行）。実装は `docs/gcp-setup.md` §5 の表と同じ語を使う
- 終了コード: 0 全通過 / 2 key・認証 / 3 API 未有効化・請求先 / 4 429 / 5 想定外の応答 shape
- 課金の注意を最後に出す: 「2 は 1 回の課金 SKU。1 と（--with-image を付けなければ）画像は 0」

## 担当の分割（ここを厳守）
| unit | 作るファイル |
|---|---|
| U-config | `streetview_route/config.py`, `tests/test_config.py` |
| U-estimate | `streetview_route/{domain,planning,infra}/estimate.py`, `tests/test_estimate.py` |
| U-verify | `streetview_route/apps/cli/bench/verify_apis.py` |
| U-cli | `streetview_route/apps/cli/plan.py` |

U-cli は U-config / U-estimate の出力名に依存する。**先に U-config・U-estimate・U-verify が着地してから U-cli を作る**（上の表の順で直列）。
