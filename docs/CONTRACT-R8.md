# 追補 R8（`google_web` の実装で確定した事实。実測 2026-12-04）

R7 の実装中に実ブラウザで測った。R7 の A1/A2 は概ね正しいが、**ブラウザの UA とコンテキスト**が
抜けていた。ここが違うと panoid が 1 つも取れない。

## A. 追加の実測事实

### A1. headless の既定 UA では Street View が描画されない
- `browser.new_page()`（Playwright 既定 UA = HeadlessChrome）で `layer=c&cbll=...` を開くと
  `www.google.com/maps/@...` に飛ぶが、`performance` に `streetviewpixels` が **0 件**。
  `location.href` の `!6s` は `panoid` が**空**の thumbnail URL になる。
- `new_context(user_agent=<Chrome/143 UA>, locale="ja-JP", viewport=1280x800)` にすると
  同 URL で `streetviewpixels` **19 件**、`href` に `!1s<panoid>`、画像 200（69,440 B）。
- したがって `google_web` は **必ず context に UA/locale/viewport を渡す**。page を直接作らない。

### A2. 黒 stub の再現
- `35.7252,139.76902`（ユーザー投稿 pano `CIHM0ogKEICAgID476v8Sg`）で
  streetviewpixels が **1,760 B** の黒画像 → 穴。R7 のしきい値 4096 で検出できる。
- この run では `lh3.googleusercontent.com/gpms-cs-s/...` は performance に出なかった
  （lh3 優先は「出たときだけ」の最適化。無くても streetviewpixels で足りる）。

### A3. 画像 400/404 は点の穴（provider 全体の失敗にしない）
- リンク先の未読込 pano などで thumbnail が **400** を返すことがある（再現あり）。
- 400/404 = その点の穴。401/403/5xx = `ProviderError`（UA・設定の異常として exit 3）。
- 403 は UA 無し・不正 panoid で出る（R7 A2 のとおり）。UA を付けて 403 なら設定異常。

### A4. 速度
- 1 点あたり **約 6.5 s**（goto + settle poll + 画像 1 枚）。
- 18 点（谷中 銀の鈴 → 根津神社）で **1 分 57 秒**、Routes 1 回（$0.005）、画像 $0。

### A5. panoid が取れないことが散発する（Google 側のゆらぎ）
- 同じ点・同じコードで `streetviewpixels` が 0 件になることがある（再実行で成功）。
- 18 点の run では 1 点だけ「panoid 無し」になった。
- 対策は既存の穴適応（`hole_retry_rounds`）に任せる。probe 内で無限に粘らない
  （Google への連打を増やさない）。

### A6. panoid を metadata に渡せば座標と撮影日が取れる（無料 SKU）
- `GET https://maps.googleapis.com/maps/api/streetview/metadata?pano=<ID>&key=<KEY>` が
  `status=OK`, `location.lat/lng`, `date`, `copyright` を返す（実測 2026-12-04）。
- metadata は **Unlimited free**（`streetview_metadata_unit_usd: 0`）。課金は増えない。
- ただし key が要る（Routes で既に必須）。**画像 URL は従来どおり key 無し**。
- ユーザー投稿 pano（黒 stub になった `CIHM0ogKEICAgID476v8Sg`）は `ZERO_RESULTS`。
  その場合は座標・日付 None のまま（推測しない）。
- 実装: `google_web` が panoid 取得後に metadata を 1 回だけ引き（panoid 単位で cache）、
  `PanoHit.lat/lng/captured_date/copyright` を埋める。`REQUEST_DENIED` は `ProviderError`。
- planner は **座標があるときだけ** radius 検証を行う（provider 単位のフラグではなく hit 単位）。
  座標 None の hit は offset null で ok のまま。
- metadata の status は `OK` / `ZERO_RESULTS` 以外を **ProviderError**（未知 status を
  「pano 無し」に丸めない・cache しない）。
- probe cache の識別子は `google_web:metadata={0|1}`（key の有無だけ。key 自体は入れない）。
  key 無しで保存した座標 null を key 有りの run が掴まないようにする。
- 実測（谷中→根津 19 点, `--no-probe-cache`）: ok=15 の **全点**で `captured_date` と
  `offset_m` が埋まった。offset 最大 40.3 m（< radius 50）。撮影年は 2017〜2023 が混在。
  radius 起因の穴は 0。穴は panoid 無し 1・画像 400 2 のみ。

### A7. heading は「次点への弦」をやめて中心差分にした（2026-12-04）
- 旧: `heading = bearing(自分, 次の撮像点)`。100 m 間隔だとコーナーで弦が道路を
  ショートカットし、yaw が建物側を向く（半径 50 m で約 57°、20 m で 90°+）。
- 新: leg を 1 本の polyline に連結し、**前後 ±15 m の2点を結ぶ方位**。
  直線では道路軸と一致、コーナーでは入り/出りの中間（90° の曲がりなら 45°）。
- leg 境界の重複頂点は 1 つに潰す（境界で ±15 m が切れないように）。
- 退化（全点同一・距離 0）時だけ、候補の局所区間方位にフォールバック。
- 間隔そのものは変えない（100 m 基準 / 穴埋め 40 m）。変えたのは向きだけ。

## B. R7 との差分（実装が正）
1. **key 非依存は「画像取得」だけ**。ルート形状の `computeRoutes` は `SVR_SERVER_KEY` が必須。
   完全無料ではない（route 1 回 $0.005）。CLI は key 無しで exit 2（テストで固定）。
2. poll は **panoid と lh3 template の両方**が揃うまで続ける（片方で抜けると template を逃す）。
3. `image_ref` は probe cache 経由で `hit=None` でも `point.pano_id` から URL を復元する
   （lh3 template は cache に載らないので streetviewpixels に落ちる）。
4. `source.close()` を CLI の `finally` で必ず呼ぶ（Chromium/page のリーク防止）。
5. `planner` の距離検証は **hit 単位**。座標がある hit だけ radius を検証し、
   無い hit（metadata ZERO_RESULTS）は offset null で通す。
   `reports_pano_position=False` は「座標が無くても穴にしない」の意味に限定。

### A8. `google_static` の画像 GET（2026-12-04 実測）
- 保存済み pano（google_web の run の 1 点）に対し、Static API を 1 回だけ GET。
- `size=640x640`、Chrome UA、`key=SVR_SERVER_KEY`。
- 応答: **200 / image/jpeg / 113,414 B**。課金は 1 枚分（$0.007）。
- 画像 URL は key を含む。UI 応答では key を落とす（`app.py _redact_url`）。
  取得はサーバ側（`fetch.py`）だけが行う。

## C. これはやらない（R7 C と同じ）
- HTML parse で panoid を取る / 内部 RPC / 透かし除去 / 透かしから撮影日を読む。

### A9. heading を中心差分から「区間方位」へ変更（2026-12-05）
- A7 の ±15m 中心差分は、急カーブで入りと出りを平均し、**建物側（壁）を向く**ことがあった。
- 変更: サンプルが含まれる polyline 区間の方位（`point_at_distance` が返す heading）を使う。
- 直線は道路軸と一致。曲がり角は入り側/出り側のどちらかを向き、壁を向かない。
- `seq % N` の shard 化後も同じ。画像取得後に heading が原因の壁向きを実測で確認した。
