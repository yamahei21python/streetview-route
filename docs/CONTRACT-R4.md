# 追補 R4（価格の実数。公式価格表で確定した）

出典: `https://developers.google.com/maps/billing-and-pricing/pricing` を **2026-12-03 に読んで確認**。価格は USD。表は「1000 イベントあたりのコスト（CPM）」、左端は **毎月無料の上限（Free Usage Cap）**。無料上限を越えた分だけ段階課金。

## A. 確定した価格（うちは Essentials だけを使う）

| 使うもの | SKU 名 / ID | カテゴリ | **毎月の無料上限** | 上限超過後の CPM (USD) | 1 件あたり |
|---|---|---|---|---|---|
| 画像 1 枚（Static Street View） | `Static Street View` / `9BD0-A2EE-44C3` | Essentials | **10,000** | 7.00（10 万まで）→ 5.60 → 4.20 → 2.10 → 0.53 | **$0.007** |
| probe（metadata） | `Street View Metadata` / `3168-48A9-5C8C` | Essentials | **Unlimited** | — | **$0（無料で固定）** |
| computeRoutes 1 回 | `Routes: Compute Routes Essentials` / `9EFF-679A-9B16` | Essentials | **10,000** | 5.00 → 4.00 → 3.00 → 1.50 → 0.38 | **$0.005** |
| 地図 1 表示（Maps JS load） | `Dynamic Maps` / `FAF4-3B2D-51B2` | Essentials | **10,000** | 7.00 → 5.60 → 4.20 → 2.10 → 0.53 | **$0.007** |

使わないもの（Price 表に名前だけある）: `Dynamic Street View`（Pro, $14/1k）、`Routes: Compute Routes Pro`（$10/1k。Advanced 相当の字段を追加するとこっちに載る可能性がある — ただしうちは Essentials 扱いの字段だけ）、Directions（Legacy。使わない）。

## B. それで変わる設計の結論

1. **無料上限が私たちの想定より 16 倍大きい。** 想定の最大利用（画像 600 枚/月 + route 数十回 + 地図 load 数百回）は**すべて無料上限の内側**。価格表上、**月 $0** になる。→ 「1 枚 $0.007 だから月 $4」のような見積は **無料上限を無視した過大見積**で、実際は 0 円に近い。
2. ただし無料上限は **課金アカウントにリンクされた全プロジェクトの合計**で集計される（公式: 「顧客の課金アカウントにリンクされた全プロジェクトの_usage_を集計する」）。他の GMP プロジェクトが既に 10,000 を消費していたら、うちは最初から課金側に入る。**アカウント内の他の消費はプログラムからは見えない** → 見積は「list price」と「無料上限」の両方を出し、断定しない。
3. `Street View Metadata` は **Unlimited free**。設計どおり（probe を無料扱い・count しない）で正しい。料金の話は metadata に限っては永久に無い。
4. 課金の実際の止め方は **quota（Console の 1 日あたり上限）** のまま。`budget` は通知のみ。無料上限が大きい今、**暴走を防ぐ実体は quota**（提案値: SV 150/日・Maps JS 100/日・Routes 50/日）。→ `config.yaml` の `budget.images_per_month: 600` は「料金を守る」より「自分の用途の上限」として残す（自由裁量の上限。価格とは無関係）。
5. **サブスクリプション（Essentials $275/月・10 万 call 同梱）は使わない。** 個人用途では pay-as-you-go の無料上限で足りる。契約は追加料金の元になる。
6. 請求は JPY で来る可能性が高い（請求先アカウントの通貨）。**単価は USD で持つ**。JPY 換算はしない（為替をコードに焼き込まない）。見積表示には「USD list price・請求は請求先通貨」を 1 行書く。

## C. 実装の指示（U-config / U-estimate の追補）

**C1. `config.yaml` の `pricing` を実数で埋める**（null をやめる。出典と日付をコメントに残す）:
```yaml
pricing:
  # 出典: https://developers.google.com/maps/billing-and-pricing/pricing（2026-12-03 確認）。USD list price。請求は請求先通貨
  currency: USD
  static_street_view_unit_usd: 0.007   # Static Street View 9BD0-A2EE-44C3（Essentials）
  compute_routes_unit_usd: 0.005       # Routes: Compute Routes Essentials 9EFF-679A-9B16
  map_load_unit_usd: 0.007             # Dynamic Maps FAF4-3B2D-51B2（Maps JS load）
  streetview_metadata_unit_usd: 0      # Street View Metadata 3168-48A9-5C8C は Unlimited free
  free_month_caps:                     # 課金アカウントの全プロジェクト合算で集計される
    static_street_view: 10000
    compute_routes: 10000
    map_load: 10000
```
- `streetview_route/config.py` は上のキーを追加で要求する（**既定値を作らない**方針は維持。`free_month_caps` が無い今は ConfigError）。
- `null` を 0 にしない方針はそのまま（`streetview_metadata_unit_usd: 0` は**実測された 0**であって null ではない）。

**C2. `streetview_route/{domain,planning,infra}/estimate.py` の `cost_estimate_usd` を 2 视图にする**（断定しない）:
```
cost_estimate_usd: {
  "unit_usd": {image, route_call, map_load},          # list price
  "this_plan_usd": {image, route_call, total},        # 今回の計画が list price でいくら相当か
  "free_month_caps": {static_street_view, compute_routes, map_load},
  "within_free_cap": {image: bool, route_call: bool}, # 累計使用量（guard の used）+ 今回分で 10,000 に収まるか
  "note": "無料上限は課金アカウントの全プロジェクト合算。他の消費はここでは見えない。請求は請求先通貨"
}
```
- 単価が `None` の場合の `{"unknown": [...]}` 経路は**残す**（価格キーが消える未来を消さない）。
- `render_summary` は「list price 相当 $X（無料上限 N/月。累計 used までで内/外）」を 1 行で出す。「単価不明」の表示も残す。

**C3. test**: 実 `config.yaml` が新しい pricing を読む、`free_month_caps` 欠落で ConfigError、`within_free_cap` が used+今回分で bool になる（10,000 超で False）、単価 None で unknown 経路が壊れないこと。

## D. これはやらない
- JPY 換算（レートを書かない）。
- サブスクリプション契約の提案（個人用途では不要と判断）。
- billing レポートの読み取り（Cloud Billing API を叩いて他プロジェクトの消費を見るのは M4 以降。今は「見えない」と正直に書く）。
