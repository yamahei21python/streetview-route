# 追補 R3（computeRoutes の実 API 仕様で確定した事実と、それによる修正）

出典（2026-12-03 に公式 docs を読んで確認）:
- `reference/rest/v2/TopLevel/computeRoutes`（Request body / Route / RouteLeg / RouteLegStep / Polyline / NavigationInstruction の表）
- `guides/choose_fields`（field mask の組み立て）
- `guides/intermed_waypoints` と `guides/pass-through`（stopover vs `via`）

`CONTRACT.md` / `CONTRACT-R1.md` / `CONTRACT-R2.md` に勝る部分だけを上書きする。

## A. 事実（確定。推測ではない）

1. **`drivingOptions` は Routes API v2 のリクエストに存在しない**。v2 の表にあるのは `routeModifiers` とトップレベルの `trafficModel` だけ。`drivingOptions` は Directions API Legacy の語。→ 今の `routes_client._build_body` は **不正フィールドを送っている**（proto3 JSON は未知のフィールドで失敗しうる）。
2. **`trafficModel` は duration（時間）にだけ効く**。polyline・distance は変わらない。しかも `routingPreference=TRAFFIC_AWARE_OPTIMAL` かつ `travelMode=DRIVE` のときだけ指定可。`WALK` では使えない。
3. **`intermediates[].via: true`** を付けると pass-through（停車しない）になり、**legs は 1 本のまま**。`via` を付けないと stopover で **legs が N+1 本** に分裂する。上限 25 個、**11 個以上は高い課金レート**（うちは `max_waypoints: 5` なので低帯域）。
4. **step の maneuver は `navigationInstruction.maneuver`**（列挙: `DEPART`/`TURN_LEFT`/`RAME_LEFT`… ではなく `RAMP_LEFT` 等）。`navigationPoints` というフィールドは **存在しない**（今の FIELD_MASK に入っている → 無効な mask）。
5. `steps[].distanceMeters` は「ある状況では値を持たない」と公式に明記。`startLocation`/`endLocation` も proto3 の既定値なら **応答から省略されうる**（公式: 「既定値のフィールドは mask に書いてあっても省略されることがある」）。→ 欠落を致命的エラーにしない。
6. `polylineQuality` の既定は `OVERVIEW`（**少数点**）。`HIGH_QUALITY` を明示すると「より精密」。40〜100 m 間隔で道路上の点を求める用途では `OVERVIEW` は粗い。
7. `legs[].polyline` は leg 全体の polyline、`routes[].polyline` は全 leg の結合。**leg 単位で取っている現状は正しい**（legs が 1 本なら同じ）。
8. `intermediates` を指定すると `computeAlternativeRoutes` は効かない（代替 route は返らない）。
9. 住所で waypoints を渡すと応答の `geocodingResults` に `placeId` が返る（`latLng`・placeID の地点は省略される）。住所解決を別 API に投げる必要はない（現状の設計どおりで正しい）。

## B. それで決める（実装の指示）

**B1. request body（`_build_body`）**
- `drivingOptions` を **削除**。`trafficModel` は **トップレベル** に置き、**`travel_mode == "DRIVE"` のときだけ**送る（WALK では送らない＝API 上の制約どおり）。
- `polylineQuality: "HIGH_QUALITY"` を常に送る（コメントに理由: 40〜100 m サンプリングは OVERVIEW では粗い）。
- 経由地は **`via: true`（pass-through）を既定**にする。理由は 1 行: 「legs が分裂せず 1 本の path として扱える。ユーザーの『経由地』は通過点であり停車点ではない」。`via` を付けないと legs が N+1 本になり穴検出・間隔制御の単位が崩れる。
  - 上書き用の設定キーは **作らない**（今は via のみ）。stopover が必要になったら M2 で決める。
  - `intermediates` の `via: true` は `intermediates` が無いときは絶対に付けない。
- 未知フィールドを増やさない（上の 4 つ以外送らない: origin / destination / intermediates / travelMode / polylineQuality / trafficModel）。

**B2. FIELD_MASK（`FIELD_MASK_FIELDS`）**
正しい名前の集合に直す。**これが最終**（live 1 回で 400 を出さないための確定値）:
```
routes.distanceMeters
routes.legs.distanceMeters
routes.legs.polyline.encodedPolyline
routes.legs.startLocation
routes.legs.endLocation
routes.legs.steps.distanceMeters
routes.legs.steps.startLocation
routes.legs.steps.endLocation
routes.legs.steps.navigationInstruction.maneuver
```
- 旧 mask の `routes.legs.steps.navigationPoints` は **削除**（存在しない）。
- `navigationInstruction.maneuver` は「maneuver 点を人の説明に使うため」ではなく、**step が実在することの確認**として取る（無くても致命傷にしない）。
- mask に書いても応答から欠けうるフィールド（A5）: `steps[].distanceMeters` / `steps[].startLocation` / `steps[].endLocation` / `legs[].startLocation` / `legs[].endLocation` → **欠落は例外にしない**。`steps` が 1 つも無い leg は例外にする（歩行で step が 0 は異常）。

**B3. `plan_cache_key` から `traffic_model` を外す（`streetview_route/{domain,planning,infra}/store.py`）**
A2 が事実なら、`TRAFFIC_FREE` と `BEST_GUESS` で polyline も distance も変わらないのに、cache key が分かれて **同じ route で 2 回課金**する。key に含めるもの: origin / intermediates（`via` の値も含む）/ destination / travel_mode / **polylineQuality** / density / image_params。
- `RouteGeometry.traffic_model`（要求値の記録）はそのまま残す。ただし **`Planner` は `travel_mode != "DRIVE"` に traffic_model が要求されたら `warnings` に 1 行**（「WALK では trafficModel は効かない。polyline は変わらない」）を追記する。黙って無視しない。

**B4. test への反映**
- 合成 fixture の polyline・steps を新 shape に寄せる（`navigationInstruction.maneuver` を持つ step、`via: true` の intermediates）。
- 「未知フィールドを送らない」ことの検査: 送られた body のキー集合が B1 の 6 個の部分集合であることを assert。
- 「WALK で trafficModel を送らない」「DRIVE ではトップレベルに送る」を検査。
- plan cache: `TRAFFIC_FREE` と `BEST_GUESS` で **同じ key**（＝2 回目は HTTP 0 回）になること。
- `steps[].distanceMeters` が欠けた応答で落ちないこと（A5 の回帰）。

## C. M1 の live 1 回で追加で確認すること（1 回の computeRoutes で済むもの）
- `geocodingResults` が住所指定で返るか（返るなら `placeId` を plan.json に保存する意味がある。M1 の fixture に含める）。
- `via: true` が `WALK` で受け入れられるか（拒否されたら stopover に切り替え、その場合の legs 分裂を planner がどう扱うかを決める）。
- `intermediates` 付きのリクエストが低帯域（11 個未満）で請求されるか（応答のどちらかの字段で確認できなければ billing レポートで見る）。

## D. これはやらない（範囲の外）
- `routingPreference` は送らない（`DRIVE` 以外の travelMode で送ると失敗する。polyline の決定性には `polylineQuality` と `trafficModel` の有無しか効かない）。
- `computeAlternativeRoutes`・`optimizeWaypointOrder`・`requestedReferenceRoutes` は使わない（経由地と同時には使えない／目的が違う）。
- `departureTime` は送らない（送ると「その時刻の route」になり cache が壊れる）。
