# 追補 R6（画像ソースの抽象化と無料モード。公式 docs + 実測で確定した）

ユーザー要望: 「同じことを無料の（ブラウザ自動化のような）無料のやつでもできるモードを作っておいて」。
結論を先に: **やる。実行単位で `--provider` を切り替える。** 無料の実ソースは **Mapillary**（無料・API あり・**谷中にカバーがあることをブラウザで実測**）。Playwright などのブラウザ自動化は**画像のデータ源にはしない**（preview と UI テストに使う）。

出典（2026-12-03 に読んだ）:
- `https://mapillary.com/developer/api-documentation` — 認証・endpoints・fields・**rate limits**・embed
- `https://help.mapillary.com/hc/en-us/articles/360020754199-Pricing` — 「Meta は Mapillary プラットフォームとデータのアクセスを**課金しない**」
- `https://help.mapillary.com/hc/en-us/articles/115001770409-CC-BY-SA-license-for-open-data` と `https://www.mapillary.com/terms` — 画像は **CC-BY-SA 4.0**
- 実測: Playwright で `https://www.mapillary.com/app/?lat=35.72766&lng=139.767&z=17` を開き、**谷中銀座・谷中三丁目周辺に sequences（緑の線）が密集**していることを確認（画像: `out/probe/mapillary-yanaka*.png`）

## A. Mapillary API の确定した事实

- **課金: 無い。** 必要なのは **client access token**（無料。`https://mapillary.com/dashboard/developers` で作成）。root: `https://graph.mapillary.com`（entity/search）、`https://tiles.mapillary.com`（vector tiles）
- **Image radius search**（2026-04-02 追加）: `GET /images?lat=&lng=&radius=&limit=&fields=…`。radius 既定 50 m・**上限 50 m**。limit 既定 1・上限 100。「best」は 近さ + 新しさ + 360° 写真の組合せで決まる。`lat/lng` は `bbox`/`tile`/`s2`/`image_ids`/`sequence_ids` と**同時に使えない**
- **bbox search**: `GET /images?bbox=left,bottom,right,top`（`minLon,minLat,maxLon,maxLat`）。**bbox は 0.01 平方度より小さいこと**。私たちの 1.2 km テストルートの bbox（約 0.008°×0.009° ≒ 7.2e-5 平方度）は余裕で収まる → **1 plans 1 request で全 sample を�える**（Google 版の per-point metadata probe より安い）
- fields（必要なもの）: `id`, `geometry` / `computed_geometry`, `captured_at`（ms）, `compass_angle` / `computed_compass_angle`, `is_pano`, `camera_type`（`equirectangular` 等）, `width`, `height`, `thumb_256_url`…`thumb_2048_url`, `thumb_original_url`, `creator.username`, `sequence`, `quality_score`, `on_foot`
- **rate limits**: entity API 60,000/min、**search 10,000/min**、tiles 50,000/day（app 単位）。超限は `Application request limit reached`（code 4, `is_transient: true`）→ 再試行可能。私たちの用途（1 plan 1 search）は桁で安全
- 画像は **panorama 全体（equirect 等）か thumbnail**。Google の `heading` / `fov` / `radius` に相当する**切り出しパラメータは API に無い**。進行方向への向け方は **表示側**（embed / MapillaryJS、または equirect の水平クロップ）で決める
- **Embed（key 不要・保存無し・attribution は Mapillary 側）**: `https://www.mapillary.com/embed?image_key=<id>&style=photo|split|classic`。iframe で 640×480 等をそのまま出せる
- 帰属: tiles の tilejson は `"attribution": "© Mapillary"`。画像は CC-BY-SA → **作者（`creator.username`）と CC-BY-SA 4.0 の明示が必要**。derived（クロップ等）を作れば share-alike で同じライセンス表示になる
- 保存: 画像ファイルを持つこと自体は問題無い（CC-BY-SA は再配布を許す。表示を守れば）**Google 版のような規約違反の自己申告は要らない**

## B. 無料モードの実現方法としての「ブラウザ自動化」。正直な評価

| 案 | 実現可能 | 代价・风险 | 判定 |
|---|---|---|---|
| Playwright で **Mapillary のページ/embed** を開いてスクショ | できる | 課金 0。ただし UI  chrome（検索箱・ボタン）が写り、**クロップは attribution をaltering** 側へ押す。HTML 依存で壊れやすい | △（preview 専用） |
| Playwright で **Google Maps** の Street View を自動操作してスクショ | 見た目はできる | Google の規約は **自動アクセス/スクレイピング** を認めていない。画像は Google Maps Content なので **caching・attribution 規制はそのまま残る**（消えるのは課金だけ）。座標→pano を指定する URL は文書化された契約が無い（`api=1&map_action=pano` は Maps URLs API＝key 要）。canvas 描画・同意画面で壊れる | ✗（データ源にしない） |
| **Mapillary API**（radius/bbox search + thumbnail URL） | できる | 無料。client token 1 個。rate limit は桁で安全。CC-BY-SA の帰属表示だけ実装する | ◎（本実装） |
| **Mapillary embed iframe** を自有ページに埋める | できる | key 無し・画像保存無し・attribution は Google 透かしと同種の内蔵表示。ただし**アーカイブは残らない** | ○（M2 の free 表示） |

**結論**: 無料モードは「ブラウザ自動化」ではなく **Mapillary provider** として実装する。Playwright は (1) M2 の UI を実際に開く E2E テスト、(2) coverage の目視検査 に使う。Google Maps の自動化は **preview 専用**（`docs/DESIGN.md` の open 項目に残す）。

## C. 実装仕様 U-imgprov（R6）。これは変更してよいもの

**C1. provider 抽象**（新規 `streetview_route/providers/`）
- `base.py`: `ImageSource` Protocol（`provider_id: str`、`license_id: str`、`attribution_for(hit) -> str`、`plan_probes(route, points) -> list[PanoHit | None]`、`image_ref(point, hit, heading_deg) -> ImageRef`、`pricing_view() -> dict`）。失敗は `streetview_route/{domain,planning,infra}/errors.py` の既存語彙（`ProviderError` を追加して `RouteError`/`ImageError` とは区別する）
- `google_static.py`: 既存 `streetview_route/providers/streetview_client.py` を **そのまま**後ろに回す（挙動・URL・課金语义を変えない）。`attribution_for` は `"Google Maps"`（`docs/CONTRACT-R5.md`）
- `mapillary.py`: token は環境変数 `SVR_MAPILLARY_TOKEN`（**暗黙のフォールバックを作らない**）。`plan_probes` は **route bbox を 1 回**叩いて (`fields=id,computed_geometry,compass_angle,captured_at,is_pano,camera_type,width,height,thumb_1024_url,creator`) → ローカルで各 sample に最近傍一致。**距離が `providers.mapillary.max_match_m`（既定 50）を超えたら穴**。bbox が 0.01 平方度を超える場合は **分割して merge**（分割数は config の `providers.mapillary.max_bbox_splits`、既定 4。超でたら `ProviderError`）
- `image_ref` は `thumb_1024_url`（クロップしない）+ `display_url`（embed）+ `compass_angle` を保持。**画像 bytes を取得しない経路を許す**（保存しないモード）

**C2. 実行単位の切替**（ユーザー選択どおり: 1 回の plan/run は 1 provider）
- `config.yaml` に `provider: "google_static"` と `providers.google_static.*` / `providers.mapillary.*`（`max_match_m`、`min_quality_score`（既定 null = 使わない）、`prefer_pano: true`）
- `streetview_route/apps/cli/plan.py` に `--provider {google_static,mapillary}`（既定は config）。token 無しで mapillary を選んだら **exit 2**（1 行、既存の key 無しと同じ語彙）。不正値は exit 2
- 混在（地点ごとにフォールバック）は **しない**。`streetview_route/{domain,planning,infra}/store.py` の `plan_cache_key` に `provider_id` を含める（別 provider は別 cache。pano_id を key に入れない規則はそのまま）

**C3. 見積と帰属は provider から**
- `estimate.py` の `attribution` / `attribution_note` は **ハードコードをやめて provider から取る**。mapillary は `"© Mapillary <creator.username> (CC-BY-SA-4.0)"` の形（sample ごとに作者が違うため、JSON の `samples[].attribution` に入れる）
- mapillary の `pricing_view()` は `unit_usd` を **実測された 0** として出し、金額の `unknown` を増やさない。ただし `rate_limits`（search 10,000/min 等）と「Mapillary は課金無し」の 1 行を `note` に書く。**料金が 0 でも「無料上限」の話は Google 側にだけある**（free_month_caps は provider ごとに付ける。mapillary は caps 無し）
- 画像の枚数制御・穴適応（間隔半減、`min_interval_m`）は **provider 非依存のまま**（`streetview_route/{domain,planning,infra}/planner.py` のロジックを変えない）

**C4. test**
- mapillary fixture（search 応答 shape）で: 最近傍一致、`max_match_m` 超は穴、`is_pano=false` だけの候補は `prefer_pano` で後回し、bbox 分割、token 無しは exit 2、`--provider` 不正値 exit 2、provider 違いで plan cache key が変わる（2 providers で compute 回数が混ざらない）、`samples[].attribution` に作者と CC-BY-SA が出る
- **google 経路の既存 test は 1 つも書き換えない**（198 passed が緑のまま）

## D. これはやらない（R6 の範囲外）
- KartaView / Panoramax / Mapilio の実装（`ImageSource` を差し替えられる位置を残すだけでよい）
- Google Maps のスクレイピングをデータ源にすること（規約）
- equirect のクロップ（derivative 化してライセンス表示が増える。M2 で viewer 側に寄せる）
- `streetview_route/apps/cli/bench/verify_apis.py` の mapillary 検査（M3）
