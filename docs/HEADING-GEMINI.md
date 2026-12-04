# 道路向き heading（Gemini Decisions）

## 1. 結論

Google Street View の撮像画像が壁・生垣を向く問題を、
**Gemini Decisions API で候補 yaw から「道路の先」を選ぶ**方式で改善した。

- 基本 heading: ルート polyline の区間方位（頂点は 0.5m 手前の入り側）
- 候補: 基本 heading + 45° 刻み 8 方向
- Gemini に 9 枚（256px, low resolution）を渡し、`choice` で道路向きを選ぶ
- 確率が最大の 50% 以上の候補から、**基本 heading に最も近い yaw** を採用
- confidence < 0.35 は基本 heading にフォールバック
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
`scripts/shard_job.py` が読む。無ければ従来の画像ヒューリスティック。

## 5. 実測（4 ルート）

`scripts/heading_bench.py`:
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

- `scripts/shard_job.py`: `gemini_choice()` / `choose_heading()`
- `scripts/heading_bench.py`: 複数ルートの検証用
- `pyproject.toml`: `free` extra に `pillow` / `numpy`（フォールバック用）
- `docs/DENSITY.md`: 密度・heading の全体
