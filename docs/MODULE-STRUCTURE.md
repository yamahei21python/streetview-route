# モジュール構造

2026-12-05 の再編。目的は「このリポジトリを部品として他の用途に使える」こと。
トップレベル名は `streetview_route` 固定。旧 `svr/*` と `scripts/*` は削除済み。

## レイヤと依存方向

```
apps/       HTTP API / CLI        ← ここだけが「組み立て」を知る
  ↑
planning/   計画・見積・画像取得     ← domain と providers を使う
  ↑
providers/  Google / Mapillary / Routes の実装
  ↑
domain/     型・幾何・サンプリング・目的関数（I/O 無し）
infra/      保存・予算・R2・env（外部 I/O はここに閉じる）
```

- **domain は何も import しない**（標準ライブラリのみ）
- **infra は domain だけ**に依存
- **providers は domain と infra(env)** に依存
- **planning は domain + providers + infra** に依存
- **apps は全部を使ってよい**（依存される側は apps を知らない）

## ディレクトリ

```
streetview_route/
├── __init__.py          公開 API（Planner, build_samples, 型, 例外）
├── __main__.py          `python -m streetview_route <command>`
├── settings.py          Settings（root / config / out / budget / env の解決）
├── config.py            config.yaml の検証（既定値を作らない）
├── domain/
│   ├── types.py         Place, RouteGeometry, SamplePoint, DensityConfig ...
│   ├── geo.py           GeoMathImpl（haversine・polyline 距離・point_at_distance）
│   ├── sampler.py       撮像点サンプリング（maneuver + interval + 曲率適応）
│   ├── objective.py     目的関数（穴・重複・コストの重み）
│   └── errors.py        SvrError 系
├── planning/
│   ├── planner.py       plan()（probe・穴適応・pano 重複・警告）
│   ├── estimate.py      見積（JSON・人間向けサマリ）
│   └── acquire.py       画像取得・manifest・resume
├── providers/
│   ├── base.py          ImageSource / PanoHit / ImageRef / ProviderError
│   ├── google_static.py metadata のみ・URL 組み立て
│   ├── google_web.py    keyless 取得（Playwright + HTTP）
│   ├── mapillary.py     CC-BY-SA・保存可
│   ├── routes.py        computeRoutes
│   └── streetview.py    Street View metadata / Static URL
├── infra/
│   ├── store.py         plan/probe cache（local JSON / Vercel Blob）
│   ├── budget.py        画像取得の日/月上限
│   ├── r2.py            R2 アップロード
│   └── env.py           env 読み取り
├── apps/
│   ├── api.py           create_app(Settings) / FastAPI
│   └── cli/
│       ├── plan.py      plan.json を作る
│       ├── fetch.py     plan.json → 画像取得
│       ├── samples.py   GHA plan job
│       ├── shard.py     GHA shard job（probe・heading・保存）
│       └── merge.py     GHA merge job
└── jobs/                GHA から CLI を呼ぶ薄い入口（将来用）
```

## 入口

| 用途 | コマンド |
|---|---|
| ローカル計画 | `python -m streetview_route plan --origin ... --destination ...` |
| 画像取得 | `python -m streetview_route fetch --plan out/.../plan.json` |
| GHA plan | `python -m streetview_route samples`（env: `JOB_JSON`） |
| GHA shard | `python -m streetview_route shard`（env: `RUN_ID` 等） |
| GHA merge | `python -m streetview_route merge` |
| Vercel / uvicorn | `app:app`（root の `app.py` は `apps/api.py` を再輸出） |

設定の上書きは環境変数:

| 変数 | 既定 |
|---|---|
| `SVR_CONFIG` | `<root>/config.yaml` |
| `SVR_OUT` | `<root>/out` |
| `SVR_BUDGET_STATE` | `<root>/budget_state.json` |
| `SVR_ENV` | `local`（`production` で cache backend が Blob） |

## 移行対応表（旧 → 新）

| 旧 | 新 |
|---|---|
| `streetview_route/{domain,planning,infra}/types.py` | `streetview_route/domain/types.py` |
| `streetview_route/{domain,planning,infra}/errors.py` | `streetview_route/domain/errors.py` |
| `streetview_route/{domain,planning,infra}/geo.py` | `streetview_route/domain/geo.py` |
| `streetview_route/{domain,planning,infra}/sampler.py` | `streetview_route/domain/sampler.py` |
| `streetview_route/{domain,planning,infra}/objective.py` | `streetview_route/domain/objective.py` |
| `streetview_route/{domain,planning,infra}/planner.py` | `streetview_route/planning/planner.py` |
| `streetview_route/{domain,planning,infra}/estimate.py` | `streetview_route/planning/estimate.py` |
| `streetview_route/{domain,planning,infra}/acquire.py` | `streetview_route/planning/acquire.py` |
| `streetview_route/providers/*.py` | `streetview_route/providers/*.py` |
| `svr/api/routes_client.py` | `streetview_route/providers/routes.py` |
| `svr/api/streetview_client.py` | `streetview_route/providers/streetview.py` |
| `streetview_route/{domain,planning,infra}/store.py` | `streetview_route/infra/store.py` |
| `streetview_route/{domain,planning,infra}/budget_guard.py` | `streetview_route/infra/budget.py` |
| `streetview_route/{domain,planning,infra}/r2.py` | `streetview_route/infra/r2.py` |
| `streetview_route/{domain,planning,infra}/env.py` | `streetview_route/infra/env.py` |
| `streetview_route/config.py` | `streetview_route/config.py` |
| `streetview_route/apps/cli/plan.py` | `streetview_route/apps/cli/plan.py` |
| `streetview_route/apps/cli/samples.py` | `streetview_route/apps/cli/samples.py` |
| `streetview_route/apps/cli/shard.py` | `streetview_route/apps/cli/shard.py` |
| `streetview_route/apps/cli/merge.py` | `streetview_route/apps/cli/merge.py` |
| `streetview_route/apps/cli/fetch.py` | `streetview_route/apps/cli/fetch.py` |
| `app.py`（実体） | `streetview_route/apps/api.py` |

旧パスは削除済み（2026-12-05 クリーンアップ）。`scripts/` にはシェル（gcp_setup, test_runner）だけが残る。

## クリーンアップ完了記録（2026-12-05）

| 実施 | 内容 |
|---|---|
| 削除 | `svr/`（互換 shim 全廃） |
| 削除 | `scripts/{plan,fetch,samples_job,shard_job,merge_job}.py` |
| 移動 | ベンチ・診断 → `streetview_route/apps/cli/bench/` |
| 移動 | `scripts/actions_job.py` → `apps/cli/dev_actions.py`（subprocess を `python -m streetview_route` へ） |
| 変更 | GHA: `python -m streetview_route {samples,shard,merge,bench-method}` |
| 変更 | `pyproject` packages から `svr*` を除去 |
| 変更 | docs の旧パス表記を一括置換 |

`app.py`（root）だけは**残す**。Vercel Python ランタイムが root の `app.py` / `index.py` を
entrypoint として探すため（プラットフォーム要件）。中身は 1 行の再輸出のみ。

## 境界のルール（今後の変更時）

- `time` / `os.environ` / `Path(...)` を **domain に書かない**
- 新しい画像 provider は `providers/base.ImageSource` を実装し、
  `providers/__init__.IMAGE_PROVIDERS` に名前を足す
- 新しい保存先は `infra/` に置き、`planning` からは Protocol 経由で使う
- CLI は「引数 → Settings → 組み立て → 実行」だけ。ロジックを書かない

## 既知の負債

| 重要度 | 箇所 | 内容 | いつ直すか |
|---|---|---|---|
| P3 | `planning/acquire.py` | `infra.env` から取得時署名の key を読む | provider 側へ key を渡す設計にするとき |
| P3 | `providers/pano_guard.py` | Google Maps 固有の補修ロジック（屋内判定・近傍 pano） | Mapillary など他 provider でも同じ補修が要るとき一般化 |

2026-12-05 に解消:
- `providers/__init__` の eager import → 遅延 import（`__getattr__`）へ
- `planning/planner.py` の具象 `GoogleStaticSource` 依存 → composition root が注入
- `planning/acquire.py` の具象 `BudgetGuard` 依存 → `ImageBudget` Protocol
- `POLYLINE_QUALITY` を `domain/types.py` へ移動（planning は infra を見ない）
- ローカル Google Static 取得でも駅構内 pano を補修（`fetch` が `pano_guard` を使用）

## 道路幅・頭上・通行判定（road 系）

| 層 | モジュール | 責務 |
|---|---|---|
| domain | `domain/geo.py` | 距離・点-線分距離・ポリライン投影（基準緯度は引数） |
| planning | `planning/pano_march.py` | パノラマ基準サンプリング（純関数） |
| planning | `planning/pano_sampling.py` | マーチ結果 → `SamplePoint` 変換 |
| providers | `providers/pano_tiles.py` | パノラマタイル取得と equirect stitch |
| providers | `providers/overpass.py` | OSM 道路属性（種別・規制タグ） |
| jobs | `jobs/road_cv.py` | 画像解析（IPM・幅・頭上・電線） |
| jobs | `jobs/road_nadir.py` | 真下画像の幅測定 |
| jobs | `jobs/pano_view.py` | equirect → 透視描画 |
| jobs | `jobs/road_vlm.py` | Gemini Decision 1 判定と融合 |
| jobs | `jobs/road_pipeline.py` | 1枚の編成（解析→LLM→nadir→融合→補正）IO なし |
| jobs | `jobs/road_batch.py` | manifest 一括処理（CLI と GHA が共用） |
| jobs | `jobs/road_overlay.py` | overlay/BEV 描画 |
| jobs | `jobs/road_audit.py` | OSM と画像の突合 |
| jobs | `jobs/published_width.py` | 国土数値情報 N13 の幅員区分と比較 |
| jobs | `jobs/verdict.py` | 車両寸法による通行判定 |
| apps/cli | `road_cv.py` | 引数・表示のみ（処理は road_batch） |
| apps/cli | `road_calib.py` / `road_verdict.py` / `road_audit_run.py` | 校正・判定・GHA 監査 |

- カメラ高さの既定は **2.5m**（Street View 車載）。ここが唯一のスケール源
- 狭道の幅補正は 1.8m（6m 未満のみ、ばらつきが大きいとき）。N13 41点で校正
