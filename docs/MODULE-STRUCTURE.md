# モジュール構造

2026-12-05 の再編。目的は「このリポジトリを部品として他の用途に使える」こと。
トップレベル名は `streetview_route` 固定。`svr` は**互換 shim**（段階移行中）。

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
| `svr/core/types.py` | `streetview_route/domain/types.py` |
| `svr/core/errors.py` | `streetview_route/domain/errors.py` |
| `svr/core/geo.py` | `streetview_route/domain/geo.py` |
| `svr/core/sampler.py` | `streetview_route/domain/sampler.py` |
| `svr/core/objective.py` | `streetview_route/domain/objective.py` |
| `svr/core/planner.py` | `streetview_route/planning/planner.py` |
| `svr/core/estimate.py` | `streetview_route/planning/estimate.py` |
| `svr/core/acquire.py` | `streetview_route/planning/acquire.py` |
| `svr/core/imagery/*.py` | `streetview_route/providers/*.py` |
| `svr/api/routes_client.py` | `streetview_route/providers/routes.py` |
| `svr/api/streetview_client.py` | `streetview_route/providers/streetview.py` |
| `svr/core/store.py` | `streetview_route/infra/store.py` |
| `svr/core/budget_guard.py` | `streetview_route/infra/budget.py` |
| `svr/core/r2.py` | `streetview_route/infra/r2.py` |
| `svr/core/env.py` | `streetview_route/infra/env.py` |
| `svr/config.py` | `streetview_route/config.py` |
| `scripts/plan.py` | `streetview_route/apps/cli/plan.py` |
| `scripts/samples_job.py` | `streetview_route/apps/cli/samples.py` |
| `scripts/shard_job.py` | `streetview_route/apps/cli/shard.py` |
| `scripts/merge_job.py` | `streetview_route/apps/cli/merge.py` |
| `scripts/fetch.py` | `streetview_route/apps/cli/fetch.py` |
| `app.py`（実体） | `streetview_route/apps/api.py` |

旧パスはすべて再輸出 shim。`scripts/*.py` も CLI を呼ぶだけのラッパ。

## 最終クリーンアップ（前方互換を切るとき）

1. `svr/` を削除（`tests` の import は新パス済み）
2. `scripts/{plan,fetch,samples_job,shard_job,merge_job}.py` を削除
3. root `app.py` を削除し、`vercel.json` の functions を
   `streetview_route/apps/api.py` に変更（Vercel の entrypoint 指定）
4. `pyproject` の `packages` から `svr*` を外す
5. ベンチ系 `scripts/{method_bench,heading_bench,compare_headings,verify_apis}.py` を
   `streetview_route/apps/cli/bench/` へ移動
6. docs の `scripts/...` 表記を新パスへ一括置換

## 境界のルール（今後の変更時）

- `time` / `os.environ` / `Path(...)` を **domain に書かない**
- 新しい画像 provider は `providers/base.ImageSource` を実装し、
  `providers/__init__.IMAGE_PROVIDERS` に名前を足す
- 新しい保存先は `infra/` に置き、`planning` からは Protocol 経由で使う
- CLI は「引数 → Settings → 組み立て → 実行」だけ。ロジックを書かない

## 既知の負債（意図的に今回は触らない）

| 重要度 | 箇所 | 内容 | いつ直すか |
|---|---|---|---|
| P1 | `providers/__init__.py` | 全 provider を eager import。provider 追加時に循環しやすい | provider を 3 つ以上増やすとき。遅延 import / registry 化 |
| P2 | `planning/planner.py` | `GoogleStaticSource`（具象）と `POLYLINE_QUALITY`（infra 定数）に依存 | composition root を作るとき。planner は Protocol だけ受ける |
| P2 | `planning/acquire.py` | `BudgetGuard`（infra 実装）を直接参照 | BudgetGuard を Protocol 化するとき |
| P3 | `providers/*` | `infra.env` に依存（env 解決を provider 内で行う） | Settings から key を注入するとき |

domain への I/O 混入は無し（AST 比較・import 検査済み）。
