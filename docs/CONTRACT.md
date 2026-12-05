# 実装契約（委任 units 共通）

先に `streetview_route/{domain,planning,infra}/types.py` と `streetview_route/{domain,planning,infra}/errors.py` を読むこと。**それらを変更しない**。

## 共通ルール
- Python 3.12。型注釈必須。`from __future__ import annotations`
- 使用可: stdlib + `httpx`（通信は client unit のみ）+ `pytest`。それ以外不得
- **テストでネットワーク禁止**。`httpx.MockTransport` or fake client を注入
- **失敗を数値に化かさない**（`None` を 0 にしない、例外で落とす）。暗黙フォールバック禁止
- 単価・枚数上限などの運用値を**コードにハードコードしない**。`config.yaml` から読むか、呼び出し側から引数で受ける
- 数値はメートル / 度 / 秒。距離の単位を関数名に書く（`distance_m`, `interval_m`）
- コメントは日本語で「なぜ」のみ。冗長な説明コメント不要
- **担当ファイル以外を作らない・変更しない**。共通ヘルパが要るなら自分のファイルに置く

## ファイル担当

| unit | 作るファイル |
|---|---|
| U-geo | `streetview_route/{domain,planning,infra}/geo.py`, `tests/test_geo.py` |
| U-sampler | `streetview_route/{domain,planning,infra}/sampler.py`, `tests/test_sampler.py` |
| U-clients | `streetview_route/providers/routes_client.py`, `streetview_route/providers/streetview_client.py`, `tests/test_clients.py` |
| U-guard | `streetview_route/{domain,planning,infra}/budget_guard.py`, `streetview_route/{domain,planning,infra}/store.py`, `tests/test_guard_store.py` |
| U-planner | `streetview_route/{domain,planning,infra}/planner.py`, `tests/test_planner.py` |

import 経路: `from svr.core.types import ...`, `from svr.core.errors import ...`, `from svr.core.geo import GeoMathImpl` 等。リポジトリ直下に package `svr/` がある前提（editable install 済、または `PYTHONPATH=.`）。

## U-geo: `streetview_route/{domain,planning,infra}/geo.py`
`class GeoMathImpl` として `types.GeoMath` のメソッドを実装。

- `decode_polyline(encoded) -> list[Point]`: Google の encoded polyline（`levels[0]` 形式、lat/lng 交互、`(value << 1) ^ -(value)` の zigzag、chunk = 5 bit、0x20 以上で継続）。`value & 1` で lng、`value >> 1` で lat。`/1e5`。不正文字列は `ValueError`
- `cumulative_distances(points) -> list[float]`: `len(points)` と同じ長さ。先頭 0.0
- `distance_m(a, b) -> float`: haversine（R = 6371008.8 m）
- `bearing_deg(a, b) -> float`: 0..360 の真北基準方位
- `point_at_distance(points, cumulative, distance_m) -> (Point, float)`: 補間点は線形（短距離なので平面補間可）。`distance_m` が範囲外なら端に clamp して、その端の heading を返す。**先頭 1 点のみで heading が決まらない場合**（points が 1 個）は `ValueError`

## U-sampler: `streetview_route/{domain,planning,infra}/sampler.py`
`def build_samples(route: RouteGeometry, density: DensityConfig, geo: GeoMath) -> list[SamplePoint]`

決定的アルゴリズム（順序を変えない）:
1. leg ごとに maneuver_points を必ず含める（`kind="maneuver"`）。同じ点は 1 回だけ（1e-6 度未満の距離は同一視）
2. 残りを `interval_m` で補間（`kind="interval"`）。leg 境界を跨がない（leg 内で距離を進む）
3. 枚数が `target_images` を超えるなら、間隔を**広げて**目標に寄せる（maneuver 点を除外して目標を達成しない）。`interval` は `min_interval_m` 以上
4. 枚数が目標未満で `min_interval_m` まで詰められる場合は、間隔を下げて目標に寄せる（下限割れしない）
5. `max_images` はハード上限。超えるなら interval 点のみ均等間引き（maneuver 点は落とさない）
6. 全点を沿い距離で整列し `index` を 0..n-1 で振る
7. `heading_deg` は route 進行方向: 連結 polyline の**その地点を含む区間の方位**（局所接線）。急カーブで壁を向かない。
   次サンプルへの弦は使わない（コーナーで道路をショートカットし、壁を向くため）。決められない退化時のみ、候補の局所区間方位に落とす
8. `status` はすべて `"pending"` のまま返す（穴判定は U-planner の仕事）

テスト: 合成 polyline（単純な直線・L 字・穴の出る長い leg）で、枚数制御・maneuver 保持・間隔上下限・整列・重複排除・heading を検証。

## U-clients: `streetview_route/providers/*`
- `routes_client.py`: `class RoutesClientImpl`。`POST https://routes.googleapis.com/directions/v2:computeRoutes`
  - header `X-Goog-Api-Key`, `X-Goog-FieldMask`, `Content-Type: application/json`
  - body: `origin` / `destination` は座標があれば `{"location":{"latLng":{"latitude":..,"longitude":..}}}`、無ければ `{"address":"..."}`（`Place` どちらか 1 つだけ使う。両方ある場合は latLng を優先）。`intermediates`（最大 5、超過は `ValueError`）、`travelMode`（`WALK`|`DRIVE`）、`DRIVE` のとき `drivingOptions: {"trafficModel": <TRAFFIC_FREE|BEST_GUESS>}`
  - FieldMask: `routes.legs.polyline.encodedPolyline`, `routes.legs.distanceMeters`, `routes.legs.steps.distanceMeters`, `routes.legs.steps.navigationPoints`, `routes.distanceMeters` — **M1 の実応答で確定する前提**なので、mask をモジュール定数 `FIELD_MASK` に集約し、応答に無いキーを要求して失敗したら `RouteError` にレスポンスの一部を含める
  - 応答 → `RouteGeometry`（`legs[].points` は U-geo で復号、`maneuver_points` は step 境界の点）。**フィールド名が見つからない場合 `RouteError`（黙って空にしない）**
  - 送信は注入可能な `httpx.Client`（デフォルト生成、テストでは `MockTransport` を渡す）
  - 429 / 5xx は `RouteError`（`retry_after_s` を持つ）
- `streetview_client.py`: `class StreetViewClientImpl`
  - `probe_image_availability(lat, lng, params)`: `GET https://maps.googleapis.com/maps/api/streetview/metadata?location=lat,lng&radius=<params.radius_m>&source=<params.source>` → `ProbeResult`。`status == "ZERO_RESULTS"` は `found=False`（例外にしない。これは正常な「無い」）。`status == "REQUEST_DENIED"` 等は `StreetViewError`
  - `build_image_url(sample, params)`: `GET https://maps.googleapis.com/maps/api/streetview` に `pano=<sample.pano_id>`（無ければ `location=lat,lng`）、`size`, `fov`, `pitch`, `radius`, `source`, `heading=<sample.heading_deg>`, `return_error_code=true`。**fetch しない。URL を返すだけ**
  - key は `SVR_SERVER_KEY` から読むが、**文字列リテラルに埋め込まない**（env 読み取り関数経由。無ければ `MissingKeyError`）

## U-guard: `streetview_route/{domain,planning,infra}/budget_guard.py`, `streetview_route/{domain,planning,infra}/store.py`
- `budget_guard.py`: `class BudgetGuard`。単位は**画像リクエスト 1 枚**。日次 / 月次の 2 層。`check_and_raise(kind="image")` → 上限超過なら `BudgetExceeded`（現在値と上限を含める）。`record(kind="image", n=1)`。状態は JSON ファイル（`budget_state.json`）。月跨ぎ・日跨ぎで自動リセット。スレッドセーフ（lock）。**メタデータ probe は計数しない**（無料のため）
- `store.py`: `class PlanStore`
  - cache key: `sha256(canonical_json({origin, intermediates, destination, travel_mode, traffic_model, density, image_params}))`。**pano_id は key に含めない**（公式に「pano ID は変わる。座標を保存しろ」。保存は可だが key にしない）
  - probe cache key: `sha256([round(lat,5), round(lng,5), params.radius_m, params.source])` → `ProbeResult`
  - `save_plan(result)` / `load_plan(key)`。backend は 2 種: ローカル（`out/.cache` の JSON）と本番（Vercel Blob の REST + `BLOB_READ_WRITE_TOKEN`）。**本番 backend の実装は `NotImplementedError("verify in M3")` でよいが、引数と例外の形は決める**
  - 読み取り失敗は `StorageError`（黙って None を返さない）

## U-planner: `streetview_route/{domain,planning,infra}/planner.py`
`class Planner:` `__init__(self, routes: RoutesClient, geo: GeoMath, guard: BudgetGuard, store: PlanStore, config: dict)`
- `def plan(self, origin, destination, intermediates, travel_mode, density, image_params, probe_cache: bool = True) -> PlanResult`
  1. `routes.compute_route(...)` → `RouteGeometry`
  2. `build_samples(...)`
  3. 各 sample に **無料 metadata probe**（store の probe cache を使う。同じ点は 1 回だけ）→ `pano_id`, `pano_lat/lng`, `captured_date`, `offset_m = geo.distance_m(sample, pano)`
  4. 穴定義: `found == False` または `offset_m > params.radius_m` → `status="hole"`, `skip_reason` に理由を書く
  5. 穴が 1 つ以上あり `rounds_used < density.hole_retry_rounds` なら、**穴のある leg だけ**間隔を半分（下限 `min_interval_m`）にしてその leg を再サンプルし、新しい点だけを probe。これを `hole_retry_rounds` まで。以降は穴を `status="hole"` のまま受け入れる
  6. `pano_id` 重複除去: 沿い距離で最初の 1 残を残し、他は `status="duplicate"`
  7. `estimated_images = 件数(status == "ok")`。**画像 fetch はしない**（URL 組み立ても `guard` を通した場合だけ: `build_image_url` を呼び `image_url` に載せる。ここで `guard.record("image")`）
  8. `warnings` に「穴が N 箇所」「目標枚数に到達せず間隔を X m にした」「max_images で間引いた」等を文章で入れる
- テスト: fake RoutesClient（合成 `RouteGeometry` を返す）と fake probe で、穴適応・重複除去・目標枚数・cache Hit・予算超過時の `BudgetExceeded` を検証。ネットワークなし。

## 実測で確定する前提（推測で固定しない）

- `computeRoutes` の FieldMask と応答フィールド名 → **M1 の実応答を `tests/fixtures/` に録画してそこから確定させる**。推測でコードを固めない
- pass-through 経由地の指定方法（Routes API の intermediates の扱い）
- Vercel Blob を Python から叩く方法
これらは U-clients / U-guard で「未確定」を明示した例外または定数として残す。

## 追補 R1（統合後に確定した変更）

`docs/CONTRACT-R1.md` を読むこと。R1 は次の 4 点を義務化する:
probe cache のメソッド名整合（`load_probe`）、plan cache の実配線（hit なら API 呼び出し 0）、dry-run で画像予算を消費しない（`check_and_raise` は予約、`record` は実取得時だけ）、実 unit を繋いだ統合テスト `tests/test_integration_local.py`。

