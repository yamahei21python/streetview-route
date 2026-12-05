# テスト用ルート（M1–M3 で使う座標）

座標は OSM / Nominatim 実測（2026-12 時点）。**Street View の coverage は probe まで不明**（穴が何箇所出るか未知。だからこそ probe を先にやる）。

## 主テスト（M1 の live 1 回・M3 の撮像）
**谷中 銀の鈴 → 根津神社（WALK、約 1.2 km）**

| 点 | 名称 | 座標 | 根拠 |
|---|---|---|---|
| 起点 | 谷中銀の鈴交差点（谷中銀座 西端 / 西日暮里 3 側） | `35.72766,139.76700` | OSM way "Yanaka Ginza" (Nishi-Nippori 3)。±30 m の近似 |
| 終点 | 根津神社（文京区根津 1-9） | `35.71997,139.76066` | OSM way amenity=place_of_worship "Nezu Shrine" |

使う理由: 住宅地と小店舗路が続くので WALK の polyline が出やすい。距離が短いので 1 回の撮像コストが小さい。谷中銀座・夕やけだんだん方面は画に良い。

`streetview_route/apps/cli/bench/verify_apis.py` の既定はこの 2 点。`streetview_route/apps/cli/plan.py` でも座標で渡せる（`--origin 35.72766,139.76700`）。**住所で渡すと computeRoutes が geocode する**（別の Geocoding API は叩かない。応答の `geocodingResults` に `placeId` が返る）。

## 穴（coverage 欠け）検証の候補 — **未検証。probe で測るまで断定しない**
1. 浅草寺五重塔 → 吾妻橋 → 隅田川テラス（川沿いのテラスは pano が遠い/off になり得る）
2. 隅田川テラス 親水公園部、荒川河川敷、首都高側道（open area / source=outdoor の境界）
3. 靖国通り or 青山通り（**DRIVE の heading 検証**用。広い歩道と車線の進行方向が一致しているか）

M1 の probe で「穴 0」なら別の候補を足す（穴処理の実データが無いと interval 適応が検証できない）。

## 経由地（`via`）検証の 1 本（M1 の live 1 回に足す。追加の課金は無い）
`streetview_route/apps/cli/plan.py --origin 35.72766,139.76700 --waypoint 35.72765,139.76686 --destination 35.71997,139.76066`
（**谷中銀座の東端**（OSM way "Yanaka Ginza", Nishi-Nippori 3-chome, `35.72765,139.76686`）を 1 個挟む。**同一リクエスト内で検査できるので課金は 1 回のまま**。起点とは約 160 m 東）
見るもの: `legs` が **1 本のまま**か（stopover になると 2 本に分裂する）、`via: true` が `WALK` で受理されるか。拒否されたら stopover を前提に planner の leg 扱いを決め直す（`docs/CONTRACT-R3.md` C）。
※ 夕やけだんだん（谷中展望台）は OSM/Nominatim で座標を取れなかった。**推測で座標を書かない**。上記は実測済み way の端点だけを使う。

## 距離と枚数の関係（既定値の実際）
- 1.2 km / interval 100 m → 基準 12 点 + maneuver 点。目標 20 枚には間隔を詰める方向に動く（`min_interval_m` 40 m まで）
- 0.9 km なら 9 点 + maneuver。いずれも目標 20 枚で頭打ち（`max_images` 100 には届かない）
- 見積枚数が目標に届かない場合は `warnings` に出る（黙って少ないままにしない）
