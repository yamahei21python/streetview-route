# 追補 R7（無料モードの実装 = `google_web` provider。ユーザーの選択どおり Playwright で Google Maps を使う）

ユーザー決定（2026-12-03）: 「Playwright で Google Maps の SV を自動操作」を無料モードにする。→ **provider id `google_web`**。R6 の mapillary は 2 番目の無料 provider としてそのまま残す（抽象があるので追加は 1 モジュール）。

結論を先に: **panoid の解決には本当にブラウザが必要**（HTTP だけでは取れない。実測 0/14）。**画像の取得にはブラウザ不要**（key 無し・cookie 無し、UA ヘッダだけで 200）。だから実装は「ブラウザで panoid → HTTP で JPEG」。

## A. 実測した事实（2026-12-03、この数字が仕様の根拠）

### A1. panoid 解決（ブラウザ必須）
- 開く URL: `https://maps.google.com/maps?layer=c&cbll=<lat>,<lng>&cbp=12,<heading>,0,0`
- panoid は **`location.href` には現れないことがある**（2/3 件で `?layer=c&cbll=…` のまま）。**必ず `performance.getEntriesByType('resource')`** の `https://streetviewpixels-pa.clients6.google.com/v1/tile?cb_client=maps_sv.tactile&panoid=<ID>&…` から取る。**3/3 成功**
- 取得 panoid（谷中テストルートの実 sample 点）: `0EKfpaCwCO74FmTNUDwFzw`（35.72541,139.76665）、`AIszl21zXZv5mITgOcGM4w`（35.7222787,139.764）、`CIHM0ogKEICAgID476v8Sg`（35.7252,139.76902）
- 取得できないもの: `location.href` の `data=!3m7!1e1!3m5!1s<ID>` は rewrite されたときだけ。`!6s<lh3 URL>` と `!7i16384!8i8192`（pano の最大寸）も同じときだけ見える
- **HTTP だけ（curl、ブラウザ UA 付き、redirect 追従）では 0/14 件**。HTML は 211 KB の shell で `streetviewpixels` への preconnect しか含まない（`out/../maps_body.html` に保存）。panoid・`!1s`・`panoid=` は 0 件。→ **スクレイピングでは解決できない。ブラウザの JS 実行が必須**
- cbp の heading は URL に保存されない（`90t` 等になる）。→ **heading は probe では使わない**（A2 の `yaw` で決める）
- latency（playwright MCP 往復込み）: **1 点 7〜11 s**。resource を poll して出た時点で抜ける（1〜3 s で出る）

### A2. 画像取得（key 無し・ブラウザ不要）
```
GET https://streetviewpixels-pa.clients6.google.com/v1/thumbnail
    ?cb_client=maps_sv.tactile&panoid=<ID>&w=<W>&h=<H>&yaw=<DEG>&pitch=<DEG>
    -H "User-Agent: Mozilla/5.0 (… Chrome/143 …)"
```
- **key 不要・cookie 不要**。UA 付きで 200 image/jpeg（`w=640&h=640` → 640×640、69,644 B）。**UA が無いと 403 `PERMISSION_DENIED` "The caller does not have permission"**。不正 panoid も 403
- `yaw` は効く（同じ size で yaw を変えると bytes が変わる。画像は依頼方向の遠近投影クロップ。顔は既にぼかし済み）
- **サイズの実測 clamp**（`sips` で実寸を確認）:
  | 要求 | 実寸 |
  |---|---|
  | 640×640 | 640×640 |
  | 900×600 | 900×600 |
  | 1000×500 | 1000×500 |
  | 1280×720 | **1024×576** |
  | 1600×400 | **1024×256** |
  | 640×1024 | **480×768** |
  | 800×800 / 900×900 / 1200×1200 | **768×768** |
  | 1024×1024 / 4096×4096 | **768×768** |
  → **長辺 1024 上限。同寸（1:1）は 768 上限**
- **`fov` は無視される**（`w=1024&h=1024` の fov 30 / 90 / 無しは bytes 同一）。クロップは w と h の比だけで決まる
- **透かし**: 実画像 `out/probe/free_a.jpg` に **"© 2021 Google" が焼き込み**（中央下と右上）。→ **消えるのは課金だけ**（ユーザーの読みどおり）。`docs/CONTRACT-R5.md` の透かし policy がそのまま適用される
- **黒 stub という失敗モード**: ユーザー投稿系の pano（`lh3.googleusercontent.com/gpms-cs-s/…` を持つ `CIHM0ogKEICAgID476v8Sg`）では streetviewpixels の thumbnail が **640×640 の完全な黒、1,760 B** を返す（`out/probe/free_b.jpg`）。実画像 69,644 B と 40 倍差 → **しきい値で検出できる**
- 同じ pano の **lh3 側は実画像**：`https://lh3.googleusercontent.com/gpms-cs-s/<token>=w1024-h768-k-no-pi0-ya12-ro0-fo100` → 200、254,525 B、1024×768。`-w-`/`-h-`/`-fo`（fov!）/`-ya`/`-pi` を**書き換え可能**。→ **lh3 template 优先、streetviewpixels は fallback**
- **captured_date は取れない**（key 無しに metadata endpoint が無い。透かしに年が出るが読まない）。→ `samples[].captured_date` は **null**
- **pano の位置を返さない**（panoid と画像だけ）。→ `search_radius_m` に相当する距離が**検証できない**（距離起因の穴を作れない）

## B. provider `google_web` の仕様（実装指示 U-free）

- `streetview_route/providers/google_web.py` に `ImageSource` 実装（`provider_id = "google_web"`、`license_id = "google-maps-tos"`、`attribution_for() = "Google Maps"`）
- **probe（1 run につき browser 1 個・page 1 個）**：`playwright.sync_api`（chromium、`--headless` の可否は A1 の追加実測で確定）。各 sample 点で A1 の URL に goto → `performance` entries を poll（`providers.google_web.settle_ms` まで、100 ms 刻み）→ `panoid` を取る。**panoid が無ければ `None`＝穴**（既存の穴適応に乗る）。**page は使い回す**（点ごとに launch しない）。`providers.google_web.probe_timeout_ms`（既定 20000）
- **画像**：`lh3` template が手元にあればそれを優先（`=w<W>-h<H>-k-no-pi<pitch>-ya<yaw>-ro0-fo<fov>` を組み立て）。無ければ A2 の streetviewpixels（UA ヘッダ必須、key 参照しない）
- **黒 stub 検出**：返した bytes が `providers.google_web.blank_max_bytes`（既定 **4096**。実測 黒 1,760 / 実画像 69,644）以下なら **画像なし＝穴**
- **サイズ**：`output.image_size` は A2 の clamp 内でなければならない。**超えていたら plan 時に exit 2**（1 行。暗黙の縮小をしない）：`google_web: image_size <W>×<H> は上限超過（長辺 1024、1:1 は 768）`
- **`captured_date` は null**（推測値を作らない）。`captured_copy_date` の key は既存のまま、値 null
- **距離**：`search_radius_m` は **google_web では使わない**（使えない）。`providers.google_web` に radius 相当のキーを作らない。穴は「panoid が無い」「黒 stub」の 2 種類
- **見積**：`pricing_view()` は `unit_usd` を **実測された 0**、`free_month_caps` は無し、`note` は 1 行「google_web は API key 不使用・課金なし。画像は Google Maps Content（透かし込み）」。**`estimate` の既存キーは変えない**
- **cache**：`plan_cache_key`/`probe_cache_key` は provider を含む実装が済んでいる（R6）。**panoid cache は `probe_cache_key` の方にだけ入れる**（`plan_cache_key` に panoid を入れない規則は変えない）
- **CLI**：`--provider {google_static,mapillary,google_web}`。既定は config の `provider`。`google_web` は key を要求しない（**要求しないことを test で固定**）。依存が無い（playwright 未インストール）なら **exit 2・1 行**：`plan.py: provider google_web には playwright が必要です（uv pip install --python .venv/bin/python playwright && .venv/bin/python -m playwright install chromium）`
- **依存**：`pyproject.toml` の `[project.optional-dependencies]` に **`free = ["playwright>=1.48"]` を追加**。`[project].dependencies` には**入れない**（本番 API の依存を増やさない）。`test_runner.sh` は触らない（test は fake の browser を注入し、playwright を import しない）
- **test**：新規 `tests/test_imagery_google_web.py`。browser は fake（`goto` と `performance` 応答を差し替え）。見るもの: panoid 抽出、panoid 無し→穴、黒 stub→穴、lh3 template 優先、UA ヘッダが付く、key を参照しない、size 上限超過で exit 2、`captured_date` null、`--provider google_web` の import 失敗時 exit 2。**既存 test（224 passed）の assertion は 1 つも変えない**

## C. これはやらない
- Google の HTML body を parse して panoid を取る（A1 で 0/14。不安定）
- Maps JS の内部 RPC（`reveal1pb` 等）を直接叩く（文書化された契約が無い）
- 透かしのトリミング（R5 の policy と矛盾する）
- `captured_date` を透かしから読む（画像 OCR で値を作らない）
