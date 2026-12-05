# 間隔・枚数の決め方（A / C / F）

## A. 指定方法の排他

- **枚数で指定**: `target_images` を上限に、間隔を二分探索。
- **間隔で指定**: `interval_m` を基準間隔として使う（`target_images=0`）。
- UI はラジオ。片方の入力だけ有効。
- 見積に **実効間隔**（interval 点の距離差の中央値）を表示。

### 計算
- 枚数指定: `total(interval) <= target` を満たす最小 interval。
  - `min_interval_m` では打ち切らない（指定を優先）
  - 上限 = 最長 leg 長
- 間隔指定: `interval_m` をそのまま使う（`min_interval_m` で切り上げない）
- `max_images` は 1000（config）。目標が 1000 を超える場合だけ切る。
- どちらも `max_images` と予算残でハードキャップ。

## B. 道路向き heading

Gemini Decisions で候補 yaw から道路向きを選ぶ。詳細は `docs/HEADING-GEMINI.md`。

## C. カーブで密度を変える

`density.curvature_adapt: true` のとき、局所の方位変化で次の間隔を縮める。

| 前後 ±12m の方位変化 | 間隔 |
|---|---|
| < 20° | `interval`（直線） |
| 20°〜45° | `interval × 1/2` |
| ≥ 45° | `interval × 1/3` |

- 交差点・急カーブだけ密になる。直線は粗いまま。
- maneuver 点は従来どおり必ず撮る。曲がり角に加え、**leg の終点（目的地）も maneuver として必ず撮る**。
- 枚数指定では、曲線で増える分も含めて二分探索する（目標を超えない）。

## F. 目的関数

```
score = cost_usd × ok枚数
      + 0.5 × duplicate率
      + 1.0 × hole率
      - 0.5 × ok率
```

- 小さいほど良い。
- 穴埋めの再試行は、**score が悪化するなら採用しない**（元に戻す）。
- 重みは `config.yaml`:

```yaml
planner:
  objective:
    cost_usd: 1.0
    duplicate: 0.5
    hole: 1.0
    coverage: 0.5
```

- 予算残 `guard.remaining("image")` と `max_images` の小さい方で上限を切る。
  切った場合は warnings に「予算残により撮像上限を N 枚に制限した」。

## 実測（谷中 1.326km）

| 指定 | 結果 | 実効間隔 |
|---|---|---|
| 間隔 100m | 28 枚（カーブで加算） | 100.0m |
| 枚数 200 | 79 枚（重複 25 / 内訳 104 点。予算 120） | 18.6m |

- 枚数 200 は `min_interval_m` では止めない。止めるのは
  `max_images=1000`・予算残・pano 密度。
- 予算 `images_per_day=1000` が効くと 120 枚で頭打ち（warnings に出る）。
- それでも 200 に届かない場合、**同じ pano が連続する**（重複）ため。
  実測は 104 点中 25 点が重複 → ユニーク 79 枚。pano の間隔は約 18m。
- 200 枚のユニークが必要なら、pano が 4m 間隔で存在する区間を選ぶしかない。
- 重複 3 件は pano が同じ点。`duplicate` として画像取得対象から外れる。

## 制約・未実装

- 目的関数は「再試行の採否」と「予算キャップ」に使う。候補間隔の全探索はしない。
- カバレッジは `ok率` の代理。実際の見える範囲（FOV/透かし）は見ていない。
- 局所再探索（穴の前後だけ詰める）は未実装。現状は穴のある leg 全体。
EOF
