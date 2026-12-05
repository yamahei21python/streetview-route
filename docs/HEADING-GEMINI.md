# 道路向き heading（Gemini Decisions）

## 1. 結論

Google Street View の撮像画像が壁・生垣を向く問題を、
**Gemini Decisions API で候補 yaw から「道路の先」を選ぶ**方式で改善した。

- 基本 heading: ルート polyline の区間方位（頂点は 0.5m 手前の入り側）
- 候補: 基本 heading + 45° 刻み 8 方向
- Gemini に 9 枚（256px, low resolution）を渡し、`choice` で道路向きを選ぶ
- 確率が最大の 50% 以上の候補から、**基本 heading に最も近い yaw** を採用
- confidence < 0.20 は基本 heading にフォールバック
- Gemini 失敗時は画像ヒューリスティック → 基本 heading

## 2. なぜこの選び方か

- 自由に選ばせると、交差点で**側道**を選ぶことがある
- 進行方向に近い道路候補を優先することで、前向きを保つ
- 壁・建物は Gemini の choice で除外される（実測: 生垣の yaw は 0.04、道路は 0.6）

## 3. 料金・制限

- モデル: `gemini-decision-1`（v1beta）
- 入力: 画像 + テキスト、出力 0 トークン
- 無料枠: 200 RPM / 50,000 TPM / 10,000 RPD（2026-11 時点）
- 有料: $0.10 / 1M input tokens
- 1 点あたり 9 枚 × low ≒ 2〜3k tokens
- 19 点 × 4 shard でも無料枠内（TPM に注意）

## 4. 設定

GitHub Actions の secret:
```
GEMINI_API_KEY
```
`streetview_route/apps/cli/shard.py` が読む。無ければ従来の画像ヒューリスティック。

## 5. 実測（4 ルート）

`streetview_route/apps/cli/bench/heading.py`:
```
谷中 / 浅草 / 銀座 / 多摩
14 サンプル（取得可能な点）
変更 3 / 14
confidence 中央値 0.43
```
- 基本 heading が既に道路向きの点は変更しない
- 交差点・曲がりでだけ yaw を修正
- 一部の pano は keyless thumbnail が 400 で評価不能 → 基本 heading にフォールバック

## 6. 重要な注意

- **Street View 画像の解析は Google 規約違反**
  - 画像を Gemini に渡す行為も解析に該当し得る
  - 保存・DL・再配布も禁止
- **Gemini 無料枠は入力が Google 製品改善に使われる**
- 合法に AI 判定まで行うなら **Mapillary（CC-BY-SA）** を使う
- この実装は個人利用・自己責任の範囲

## 7. 実装

- `streetview_route/apps/cli/shard.py`: `gemini_choice()` / `choose_heading()`
- `streetview_route/apps/cli/bench/heading.py`: 複数ルートの検証用
- `pyproject.toml`: `free` extra に `pillow` / `numpy`（フォールバック用）
- `docs/DENSITY.md`: 密度・heading の全体

## 8. 方式比較（GitHub Actions・無料枠）

4ルート × 5点で 4 方式を比較（`streetview_route/apps/cli/bench/method.py`）。

| 方式 | 内容 | 結果 |
|---|---|---|
| R | ルート区間方位 | 交差点・曲がり角で壁を向く |
| F | 30m 先への方位 | R より改善。ただし建物の裏を指すことがある |
| S | 前後 pano 位置の差 | 多くの点で道路。pano が飛ぶ点で不安定 |
| G | Gemini + F プロンプト | **最も安定**。銀座の R/F/S 壁ケースも道路に修正 |

- G の confidence 中央値 0.98
- 残る失敗: 大きな交差点の角（pano の道路とルート方位が一致しない）
- その場合の最終手段は pano リンクグラフ（`getLinks()`）または手動上書き

実行: `heading-methods` workflow（public repo は無料）。画像・Gemini は無料、computeRoutes のみ 1 ルート $0.005。

## 9. 正式なリンクグラフ（Map Tiles API）

ネット調査で判明: **Map Tiles API の Street View metadata が `links`（接続 pano と heading）を返す**。
スクレイピング不要・公式 API。これが最良。

### 取得
1. `POST https://tile.googleapis.com/v1/createSession`（mapType=streetview）
2. `GET https://tile.googleapis.com/v1/streetview/metadata?session=...&panoId=...`
3. 応答:
```json
"links": [
  {"panoId": "...", "heading": 87.19, "text": ""},
  {"panoId": "...", "heading": 230.20, "text": ""}
]
```
4. `forward`（ルート30m先方位）に最も近い link.heading を採用

### 実測（問題だった seq10/11/12）
| seq | forward | links | 採用 | 画像 |
|---|---|---|---|---|
| 10 | 103° | 74 / 303 | **74°** | 道路 |
| 11 | 39° | 8 / 151 | **8°** | 道路 |
| 12 | 153° | 87 / 230 | **87°** | 交差点・道路 |

- 以前の 153°（壁）を 87°（道路）に修正
- GHA 19枚 run `gh-20261204T230222Z` で全点リンク取得
- GHA public 無料。Map Tiles API は 100,000 リクエスト/月無料

### 設定
- GCP `tile.googleapis.com` を有効化
- `svr-route-server` key の API 制限に `tile.googleapis.com` を追加
- GHA secret は既存 `SVR_SERVER_KEY` のみ

### 優先順位（実装）
1. **Map Tiles links**（公式・決定論的）
2. Gemini Decisions（link が無い pano）
3. 画像ヒューリスティック
4. ルート区間方位

これで seq12 の壁問題も解消。

## 10. Map Tiles API の料金（重要）

公式 SKU 詳細:
- **Session Token と Street View Metadata リクエストは課金されない**
- 100,000/月の無料枠は **Street View Tiles / Thumbnails / PanoIDs** の課金イベント用
- Metadata は日次 quota にも影響しない（レート上限 6,000/分のみ）

したがって今回のリンク取得（createSession + metadata）は **実費 $0・月間上限なし**。
100,000 の無料枠は消費していない。

Maps Demo Key は Map Tiles API 非対応のため使えない。
請求先アカウントと `tile.googleapis.com` の有効化だけ必要。

## 11. リンク候補の画像採点（2026-12-05）

リンクを「forward に最も近い」だけで選ぶと、T字路で逆側のリンクを選ぶことがあった。

- 例: seq4 forward113° → link73°（壁）。実際の道路は link220°。
- 例: seq16 forward234° → link258°（壁）。実際の道路は link41°。

修正:
1. Map Tiles links を全候補にする（通常2本）
2. 各リンクの画像を Gemini `noul`（道路か？）で採点
3. 最高確率を採用（同点は forward に近い方）

実測: seq4 220°、seq16 41° に修正。GHA run `gh-20261204T233117Z` 成功。
