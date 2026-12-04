# M2 ローカル UI（dry-run 見積）

FastAPI 1 プロセスが `static/index.html` と `/api/*` を出す。ビルド工程なし。
地図は **「地図を開く」を押したときだけ** Maps JavaScript API を読み込む。
画像は取得しない（dry-run）。課金は computeRoutes 1 回と Map Load のみ。

## 1. 起動

```bash
cd streetview-route
.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000
# → http://127.0.0.1:8000/
```

env:

| 変数 | 用途 | ブラウザへ出るか |
|---|---|---|
| `SVR_SERVER_KEY` | Routes API / Street View Static API / metadata | **出さない** |
| `SVR_BROWSER_KEY` | Maps JavaScript API（referrer 制限） | `map_key` として出る |

`.env` は自動で読まない。シェルで読み込む:

```bash
set -a; . ./.env; set +a
```

`SVR_SERVER_KEY` 未設定でも `/` と `/api/map-config` は動く。
`/api/plan` は 503「SVR_SERVER_KEY 未設定」。`/api/estimate` は key 不要（ローカル再計算のみ）。

## 2. 画面操作

1. 「地図を開く」→ 初めて Maps JS をロード（**1 回 = Map Load 1 回**）。
   自動ロードはしない。`SVR_BROWSER_KEY` 未設定なら
   「SVR_BROWSER_KEY 未設定（地図のみ無効）」を表示し、ボタンを無効化。
2. 地図をクリックして地点を設定。順序は **開始 → 経由地 → 終点**。
   最後にクリックした点が終点、間の点が経由地。最大 5 経由（合計 7 点）。
   「1 点戻す」「地点をクリア」で修正。
3. モード（WALK / DRIVE）、目標枚数、間隔 (m)、provider を選ぶ。
4. 「計画（dry-run）」→ `POST /api/plan`。
   polyline と sample 点（ok / hole / duplicate）を地図に描画。
5. sample 点のチェックを外す → `POST /api/estimate`。
   推定枚数・画像コストが減る。除外した点は `excluded` として理由付きで残る。
6. 見積パネルで 画像 / ルート / 合計、枚数、穴数、警告、予算残を確認。
   単価が `null` の項目は「単価不明」と表示する（0 円と混ぜない）。

UI は「取得前・画像取得なし」を常時表示する。

## 3. API 仕様

### GET `/`

`static/index.html`（`text/html`）。

### GET `/static/*`

`static/` 配下。`app.js` など。

### GET `/api/map-config`

```json
{
  "map_key": "BROWSER_KEY_OR_NULL",
  "max_waypoints": 5,
  "defaults": {
    "mode": "WALK",
    "target_images": 20,
    "interval_m": 100,
    "provider": "google_static"
  },
  "providers": ["google_static", "mapillary", "google_web"]
}
```

- `map_key` は env `SVR_BROWSER_KEY`。未設定なら `null`。
- **`SVR_SERVER_KEY` は返さない**（テストで固定）。

### POST `/api/plan`

request:

```json
{
  "origin": {"lat": 35.72766, "lng": 139.76700},
  "destination": {"address": "東京都文京区根津 1-28-9"},
  "waypoints": [{"lat": 35.7252, "lng": 139.76902}],
  "mode": "WALK",
  "provider": "google_static",
  "target_images": 20,
  "interval_m": 100
}
```

- `origin` / `destination` / `waypoints[]` は `{lat,lng}` か `{address}` のどちらか。
- `waypoints` は最大 5。`mode` は `WALK|DRIVE`。
- `provider` は `google_static|google_web|mapillary`（既定は config）。
- `target_images` は 1 以上、`interval_m` は正の値。
- 入力不正は 422（日本語 message）。経由地超過は 400。
- `SVR_SERVER_KEY` 未設定は 503。

response:

```json
{
  "plan": {
    "route": {
      "travel_mode": "WALK",
      "traffic_model": "TRAFFIC_FREE",
      "total_distance_m": 900.0,
      "leg_count": 1,
      "legs": [
        {
          "points": [[35.72766, 139.767], [35.726, 139.768]],
          "distance_m": 900.0,
          "maneuver_points": [[35.72766, 139.767]]
        }
      ]
    },
    "samples": [
      {
        "index": 0,
        "distance_m": 0.0,
        "lat": 35.72766,
        "lng": 139.767,
        "heading_deg": 90.0,
        "kind": "maneuver",
        "pano_id": "...",
        "captured_date": "2024-05",
        "offset_m": 3.2,
        "status": "ok",
        "skip_reason": null,
        "image_url": "https://maps.googleapis.com/maps/api/streetview?..."
      }
    ],
    "density": {"interval_m": 100, "target_images": 20, "min_interval_m": 40, "max_images": 100, "hole_retry_rounds": 2},
    "rounds_used": 0,
    "estimated_images": 18,
    "dropped": 1,
    "warnings": []
  },
  "estimate": {
    "route": {"travel_mode": "WALK", "traffic_model": "TRAFFIC_FREE", "total_distance_m": 900.0, "leg_count": 1},
    "plan": {"estimated_images": 18, "counts_by_status": {"ok": 18, "hole": 1}, "rounds_used": 0, "interval_m_used": 100},
    "samples": [],
    "holes": [{"seq": 7, "distance_m": 420.0, "reason": "Street View のパノラマが見つからない"}],
    "dropped": {"duplicate": 0, "hole": 1, "by_max_images": 0},
    "cost_estimate_usd": {
      "unit_usd": {"image": 0.007, "route_call": 0.005, "map_load": 0.007},
      "this_plan_usd": {"image": 0.126, "route_call": 0.005, "total": 0.131},
      "free_month_caps": {"static_street_view": 10000, "compute_routes": 10000, "map_load": 10000},
      "unknown": [],
      "note": "..."
    },
    "budget": {"images_per_day": 1000, "images_per_month": 1000, "used_day": 0, "used_month": 0, "remaining_day": 120, "remaining_month": 600},
    "warnings": [],
    "attribution": "Google Maps",
    "attribution_note": "...",
    "note": "これは取得前の計画 URL。取得していないため課金は発生しない"
  }
}
```

`plan.samples[].image_url` は **計画 URL**。fetch しないので課金されない。
`route_calls` は `estimate.cost_estimate_usd.this_plan_usd.route_call` に反映。
plan cache が効いた場合は 0 円になる（既存 CLI と同じ）。

### POST `/api/estimate`

request:

```json
{
  "plan": { "...": "POST /api/plan の plan をそのまま" },
  "excluded_seqs": [3, 7],
  "provider": "google_static"
}
```

response:

```json
{"estimate": {"...": "build_estimate の再計算結果"}}
```

- 除外対象は `status == "ok"` の sample のみ。hole / duplicate を指定しても無視。
- 除外した sample は `status="excluded"`、`skip_reason="UI で除外（seq=N）"`。
- `estimated_images` は残った ok の件数。`dropped.excluded` に件数。
- `route_calls` は **1 固定**（ルートは既に 1 回取得済み。再取得しない）。
- `plan` の形が不正なら 400「plan の形式が不正」。
- 画像 0 枚なら「撮像対象 0」警告を出す（未設定と混ぜない）。

## 4. dry-run の意味

- computeRoutes は 1 回だけ。metadata probe は無料（Unlimited free）。
- 画像エンドポイントは **呼ばない**。`image_url` は文字列を組み立てるだけ。
- したがって見積の画像コストは「取得したら幾らになるか」であり、まだ請求されない。
- `budget.used_*` は実取得の累計。dry-run では増えない（予約もしない）。
- 予算の台帳はリポジトリ直下の `budget_state.json` 1 つ（CLI `plan.py` / `fetch.py` /
  UI で共有）。run ディレクトリ基準にすると実行ごとに上限が 0 に戻るため。

## 5. 除外と見積の関係

- チェックを外した点は `estimated_images` から減り、画像コストが減る。
- 距離あたりの撮像予算（その区間で必要な枚数）が下がる、という意味で距離予算にも反映。
- ルート形状・全長・穴の位置は変わらない（再サンプリングはしない）。
- 再サンプリング（間隔を詰める）はサーバ側 planner の穴適応で行う。UI の除外は
  「この点は要らない」という最終判断であり、planner を再実行しない。

## 6. 地図ロードの課金注意

- Map Load は **「地図を開く」1 クリック = 1 回**。ページ表示だけでは 0。
- 自動ロード・先読み・複数 map インスタンスを作らない。
- 再読み込み（F5）すると Maps JS が再度ロードされ、Map Load が増える。
- `map_load_unit_usd` は `config.yaml` の実測値。見積はこの単価を使う。
- Maps JS が描画する attribution / ロゴは CSS で隠さない。ページには
  `<span translate="no">Google Maps</span>` を 1 行だけ置く（画像は未取得）。
- Street View 画像を将来表示するときも、画像内の `Google` / `©` は加工・トリミングしない
  （`docs/CONTRACT-R5.md`）。

## 7. テスト

`tests/test_app.py`:

- `/` が HTML、`Google Maps` と `translate="no"` を含む。
- `/api/map-config` が browser key を返し、**server key を含まない**。
- `/api/plan` の入力検証（destination 欠落・mode 不正・緯度範囲外・経由地 6 件）。
- `/api/plan` 成功時に plan / estimate が返る。
- `SVR_SERVER_KEY` 未設定で 503。
- `/api/estimate` の除外反映（ok のみ対象・枚数・コスト・警告）。
- plan_runner は fake。実 Planner / 実ネットワーク / Google API を叩かない。

```bash
.venv/bin/python -m pytest -q
```
