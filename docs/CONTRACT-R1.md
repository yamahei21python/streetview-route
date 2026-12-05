# 追補 R1（5 unit 統合後に確定した変更）

`docs/CONTRACT.md` と合わせて読むこと。CONTRACT の他部分は変更しない。

統合結果: 86 テスト通過。以下 3 点の統合上の穴を塞ぐ。

## R1-1 probe cache の名前整合
`streetview_route/{domain,planning,infra}/planner.py` の `PlanStore` Protocol と呼び出しが `get_probe` を要求している。
実装（`streetview_route/{domain,planning,infra}/store.py`）は `load_probe`。→ **planner 側を `load_probe` に寄せる**（store は変更しない）。

## R1-2 plan cache の配線（未配線だった）
`Planner.plan()` は `save_plan` / `load_plan` を一度も呼んでいない。DESIGN の「同一条件の再生成は再課金しない」が効いていない。

要求:
1. `plan()` 冒頭で `key = self._store.plan_cache_key(origin, destination, intermediates, travel_mode, density, image_params)`（store の既存メソッドの引数順に合わせる）
2. `cached = self._store.load_plan(key)` → hit なら **compute_route も probe も一切せずに** cached を返す（API 消費 0）
3. 生成後は `self._store.save_plan(key, result)`
4. cache hit の判定は plan の内容ではなく **入力**（地点・mode・traffic_model・密度・画像パラメータ）だけを使う。pano_id を key に含めない（CONTRACT 準拠）
5. 読み取り失敗は `StorageError` をそのまま上げる（黙って再生成しない）

## R1-3 dry-run は画像予算を消費しない
plan 生成中に `guard.record("image")` を呼ぶと、画像 1 枚も取得していないのに日次/月次予算が減る（dry-run の定義と矛盾）。

要求:
- `Planner` は `estimated_images` が確定した **後**に `guard.check_and_raise("image", estimated_images)` を 1 回だけ呼ぶ（超過なら `BudgetExceeded`。used/limit はそのまま）
- `guard.record("image", n)` は **実際に画像 HTTP を叩いた場所でのみ**呼ぶ。本 project では M3 の capture unit（未作成）だけが呼ぶ。planner は呼ばない
- `build_image_url` は URL を組み立てるだけ（課金は発生しない）。docstring に「この地点で課金は発生しない。課金は実際の取得時」と書く
- `tests/test_planner.py` の予算ケースを R1-3 の挙動に合わせる（plan 後に `guard.used("image")` が増えていないこと、`check_and_raise` が `estimated_images` 個ぶんの予約で落ちること）

## R1-4 統合テスト（新規 1 ファイル）
`tests/test_integration_local.py`

- 実 `streetview_route.domain.geo.GeoMathImpl`、実 `streetview_route.domain.sampler.build_samples`、実 `streetview_route.infra.budget.BudgetGuard`、実 `streetview_route.infra.store.PlanStore`（`tmp_path` の local backend）を使う
- `streetview_route.providers.routes.RoutesClientImpl` と `streetview_route.providers.streetview.StreetViewClientImpl` は `httpx.MockTransport` に合成 JSON を入れた状態（実ネットワーク禁止）
- 合成 JSON は fixture ファイルではなく test 内に置く（`computeRoutes` の応答 shape は `docs/CONTRACT.md` の FIELD_MASK 準拠。 polyline は test 内でエンコードして作る）
- 検証する流れ:
  1. `plan()` が `estimated_images > 0` の `PlanResult` を返す（`status == "ok"` に `image_url` が入る）
  2. 同一入力の 2 回目の `plan()` は **computeRoutes も metadata も 1 回も叩かない**（MockTransport の呼出回数で検証）→ cache hit
  3. 穴のある座標（`ZERO_RESULTS` を返す sample）で `status == "hole"` と `skip_reason` が残り、`rounds_used <= hole_retry_rounds`
  4. plan 前後で `guard.used("image")` が増えていない（R1-3）
  5. 画像取得を伴わないのに日次上限を超えそうになるケースで `BudgetExceeded`

既存テストを壊さないこと。planner 以外の unit のファイルは変更しない（store/geo/sampler/guard はそのまま）。
