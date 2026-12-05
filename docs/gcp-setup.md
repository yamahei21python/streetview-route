# GCP セットアップ手順（streetview-route）

対象: 個人専用 / 月 5 USD 上限 / API は Routes・Street View Static・Maps JavaScript の 3 つだけ。

## 0. 前提

- `gcloud` = `/opt/homebrew/bin/gcloud`
- 認証済みアカウント 0 件の状態から始める
- 実行ファイル化（スクリプトは chmod しない。各自 1 回だけ）:

```bash
chmod +x scripts/gcp_setup.sh
./scripts/gcp_setup.sh --dry-run              # まず表示だけ（gcloud を一切呼ばない）
./scripts/gcp_setup.sh --auth                 # 認証 + 本実行
./scripts/gcp_setup.sh streetview-route --budget=800   # 請求先が JPY の場合の例（= 約 5 USD）
```

- `--dry-run` は `gcloud` を実行せず、変更コマンドと key 文字列表示の予定だけを出す。認証チェックもスキップ
- `--budget` は請求先アカウントの通貨基準で解釈。JPY 請求先で `--budget=5` は ¥5。5 USD 相当にしたいなら円換算値（例: `--budget=800`）を渡す
- 本実行後、key の **key string** を `displayName<TAB>key id<TAB>key string` の表で表示する（`.env` に貼るのはこれだけ。displayName に空白があってもタブ区切りで保持）

## 1. 人間が 1 回だけやる操作（これ以外は自動）

| # | 操作 | コマンド / 画面 | 備考 |
|---|---|---|---|
| 1 | Google アカウント認証 | `gcloud auth login`（または `./scripts/gcp_setup.sh --auth`） | ブラウザが開く。`--auth` 省略時は未認証なら即停止し、このコマンドを案内する。以降は ADC 不要（サーバーは API key 方式） |
| 2 | 請求先アカウント作成 | https://console.cloud.google.com/billing →「請求先アカウントを作成」 | カード登録必須。無いと API 有効化が通らない。スクリプトはここで停止する |
| 3 | リンクする請求先の確認 | Console →「お支払い」 | スクリプトは open な先頭アカウントを自動リンク。複数ある場合は事前に意図するものだけ open にしておく |
| 4 | **quota（日次上限）設定** | Console → API →「割り当て」 | gcloud GA に変更コマンドが無いため手動（§4）。スクリプトは画面 URL を表示するだけ |
| 5 | 本番ドメインの referrer 追加 | Console → API とサービス → 認証情報 → `svr-route-browser` を編集 | localhost:8000 と `*.vercel.app` はスクリプトが正規表現で設定済み。デプロイ後にドメインが決まったら追加（§7） |

境界: 認証（`--auth` 指定時）/ project 作成 / 請求先リンク / API 有効化 / key 2 本 / 月予算はスクリプトが自動実行。quota と本番ドメイン追加は人間が行う。

## 2. スクリプトがやること（順序）

段別関数（`require_auth` → `ensure_project` → `ensure_billing` → `enable_apis` → `ensure_api_keys` → `ensure_budget` → `show_quota_manual` → `show_verify`）で実行。変更系は `run`、参照系は `capture` を通し、`--dry-run` では `gcloud` を呼ばない。

1. 認証確認（`--auth` 指定時は `gcloud auth login`、省略時は ACTIVE アカウント確認）
2. `gcloud projects create streetview-route`（既存なら再利用）→ `gcloud config set project`
3. 請求先確認 → 無ければ停止（Console 手順を表示）→ open な先頭アカウントをリンク
4. API 有効化: `routes.googleapis.com` / `street-view-image-backend.googleapis.com` / `maps-backend.googleapis.com` / `apikeys.googleapis.com`
5. key 2 本作成（制限込み、既存ならスキップ）→ 本実行なら `displayName<TAB>key id<TAB>key string` を表示（`--dry-run` では表示予定だけ）
6. 月予算 + 50/90/100% 通知。`--budget` 省略時は 5（請求先通貨）。通貨の注意を表示
7. quota は Console 手動である旨と 3 画面の URL を表示（実行しない）
8. 最小検証コマンドを表示

失敗時は `失敗 (exit N): <実行コマンド>` を stderr に出す。`gcloud projects describe` だけは「未作成」を正常として扱うため失敗出力を出さない。

API 識別子の対応（確認済み）:

| 表示名 | service 名 |
|---|---|
| Routes API | `routes.googleapis.com` |
| Street View Static API | `street-view-image-backend.googleapis.com` |
| Maps JavaScript API | `maps-backend.googleapis.com` |
| API Keys API | `apikeys.googleapis.com` |

Directions API (Legacy) は `directions-backend.googleapis.com`。**有効化しない**。

## 3. key 2 本の制限（コピー&ペースト用）

### svr-route-server（サーバー専用・ブラウザに出さない）

| 項目 | 値 |
|---|---|
| アプリケーションの制限 | なし（IP 制限も付けない。Vercel の egress IP は不定） |
| API の制限 | Routes API / Street View Static API の 2 つだけ |
| 保存場所 | 環境変数 `SVR_SERVER_KEY`（ローカル `.env` / Vercel の Environment Variable。Routes と Street View で同じ 1 本） |
| 禁止 | HTML/JS への埋め込み、公開変数への露出 |

### svr-route-browser（Maps JavaScript API 専用）

| 項目 | 値 |
|---|---|
| アプリケーションの制限 | HTTP リファラー |
| API の制限 | Maps JavaScript API のみ |
| 保存場所 | 環境変数 `SVR_BROWSER_KEY` → サーバーが `/api/config` 経由で HTML に渡す |

リファラーの値（**Console 画面に打ち込む形** = URL ワイルドカード）:

```
http://localhost:8000/*
http://127.0.0.1:8000/*
https://*.vercel.app/*
https://<本番ドメイン>/*   （デプロイ後に追加）
```

スクリプトが `--allowed-referrers` に渡す値（`--allowed-referrers` は**正規表現のリスト**。Console が受け付ける URL ワイルドカードとは書式が違う。gcloud 側はカンマ区切りで 1 回にまとめて渡す）:

```
https?://(localhost|127\.0\.0\.1)(:8000)?/.*
https://[^/]+\.vercel\.app/.*
```

注意: Maps JavaScript API は「API の制限」で Maps JavaScript API だけを許可する。Routes / Street View Static をこの key に足さない。

## 4. quota 設定（Console 手動）

各 API の「割り当て」画面で 1 日あたりの上限を下げる。

| API | 画面 | 上限 |
|---|---|---|
| Street View Static | `console.cloud.google.com/apis/api/street-view-image-backend.googleapis.com/quotas` | 150 / day |
| Maps JavaScript API | `console.cloud.google.com/apis/api/maps-backend.googleapis.com/quotas` | 100 / day（Map loads） |
| Routes API | `console.cloud.google.com/apis/api/routes.googleapis.com/quotas` | 50 / day（Essentials） |

- 画面は「割り当て」タブ → 対象の quota 行 → チェック → 「割り当てを編集」→ 上限値 → 保存。
- 反映に数分かかる。反映前は上限が効かず、429 にならず課金だけ進むことがある。設定直後は反映を待つ。
- **予算（budget）は通知のみで課金を止めない。** 実停止はこの quota だけ。

## 5. よくある失敗の見方

| 症状 | 原因 | 対処 |
|---|---|---|
| `BILLING_NOT_ENABLED` / `403 ... billing` | プロジェクトに請求先が無い、またはリンク失敗 | `gcloud billing projects link <PROJECT> --billing-account=<ID>`、Console の「お支払い」で状態確認 |
| `API_DISABLED` / `SERVICE_DISABLED` / `403 ... has not been used` | 対象 API が未有効 | `gcloud services enable <service> --project=<PROJECT>`。有効化直後は 1〜5 分待つ |
| `PERMISSION_DENIED` + `API_KEY_INVALID` | key 文字列の取り違え（browser key をサーバーで使用 等） | `gcloud services api-keys list --project=<PROJECT> --format='value(displayName,name)'` で対応確認 |
| `PERMISSION_DENIED` + `referer` / `Requests from referer ... are blocked` | referrer 制限の不一致 | Console の HTTP リファラーに §3 の URL 形式を 1 行ずつ追加。gcloud 側は正規表現なので混同しない（`http://localhost:8000/*` と `https?://localhost(:8000)?/.*` は別物） |
| `PERMISSION_DENIED` + `This API is not enabled for the key` | key の API 制限に該当 API が無い | Console の key 編集で API 制限を追加 |
| `PERMISSION_DENIED` + `routes.googleapis.com` だが key 制限は正しい | `X-Goog-FieldMask` 欠落、または Routes 未有効 | FieldMask を付ける。`gcloud services list --enabled` で確認 |
| `429 RESOURCE_EXHAUSTED` | 日次 quota 超過 or 短時間の QPS 超過 | 翌日まで待つ（日次）。QPS なら間隔を空ける |
| `400 INVALID_ARGUMENT` + Routes | `travelMode`/座標の型違い、`location` 構造の誤り | `latLng.latitude` / `longitude` の数値型を確認 |
| Street View が灰色画像 | その座標にパノラマが無い（課金は発生） | 先に `metadata` を叩き `status != OK` を除外 |

コスト防御の原則: 本番経路でも `metadata`（無料）で存在確認 → 画像取得、の順にする。dry-run 運用はこれ。

## 6. 有効化後に最初に実行する最小検証（コスト最小）

順番厳守。1 は無料、2 と 3 は 1 リクエストずつだけ。

```bash
export PROJECT=streetview-route
# スクリプトが最後に出す表を使う。手動でやる場合のみ下記
gcloud services api-keys list --project="$PROJECT" --format='value(displayName,name)'
# 例: name が projects/xxx/locations/global/keys/abc123 なら末尾の abc123 を使う
gcloud services api-keys get-key-string abc123 --project="$PROJECT" --format='value(keyString)'
export SVR_SERVER_KEY='<svr-route-server の key string>'   # Routes も Street View もこれ 1 本
export SVR_BROWSER_KEY='<svr-route-browser の key string>' # 地図 UI をブラウザで開く時のみ必要
```

```bash
# 1) metadata のみ（無料・課金ゼロ）
curl -sS "https://maps.googleapis.com/maps/api/streetview/metadata?location=35.681236,139.767125&key=$SVR_SERVER_KEY"
# 期待: {"status":"OK", ...}

# 2) ルート 1 本（東京駅 → 新宿駅 / WALK）
curl -sS -X POST "https://routes.googleapis.com/directions/v2:computeRoutes" \
  -H "Content-Type: application/json" \
  -H "X-Goog-Api-Key: $SVR_SERVER_KEY" \
  -H "X-Goog-FieldMask: routes.duration,routes.distanceMeters" \
  -d '{"origin":{"location":{"latLng":{"latitude":35.681236,"longitude":139.767125}}},"destination":{"location":{"latLng":{"latitude":35.6895,"longitude":139.6917}}},"travelMode":"WALK"}'
# 期待: routes[0].distanceMeters が返る

# 3) 画像 1 枚
curl -sS -o /tmp/svr-check.jpg \
  "https://maps.googleapis.com/maps/api/streetview?size=640x640&location=35.681236,139.767125&return_error_code=true&key=$SVR_SERVER_KEY"
file /tmp/svr-check.jpg   # JPEG なら OK
```

まとめ検査（`streetview_route/apps/cli/bench/verify_apis.py` は未作成。作った後の想定インターフェース）:

```bash
python streetview_route/apps/cli/bench/verify_apis.py --project streetview-route
# 期待する検査項目:
#   metadata 200 + status=OK
#   computeRoutes 1 本 + distanceMeters 取得
#   streetview 画像 1 枚が JPEG
#   maps-backend は key 制限の存在確認のみ（画像ロードはブラウザで手動）
```

## 7. 残る手動操作と、確認済みの事実

スクリプト内コメントも同じ前提。`gcloud` の実 `--help` / 公式 docs と突き合わせて**確認済み**のもの:

| 項目 | 根拠 |
|---|---|
| `gcloud services enable` / `services api-keys create` / `api-keys update` / `api-keys list` / `api-keys get-key-string` / `billing projects link` / `billing budgets create` / `billing accounts list` / `billing accounts describe` の存在 | `gcloud <cmd> --help` が NAME を返す（core 成分導入済、577.0.0） |
| service 名 4 つ | 公式 docs の gcloud 例と同一（§2 の表） |
| `--api-target=service=<service>` | `api-keys create --help` の FLAGS |
| `--allowed-referrers` | `api-keys create/update --help` に「**正規表現**のリスト」と明記 → 正規表現で渡す（§3） |
| `api-keys update` に `--append` は無い | `gcloud services api-keys update --help`（577.0.0）に `--allowed-referrers` はあるが `--append` は無い。更新時は全リストを渡す |
| `--filter-projects=projects/{project_id}` | `billing budgets create --help`: 「projects/{project_id} 形式」。プロジェクト番号は不要 |
| `--calendar-period=month` | 列挙値に `month` あり（`--calendar-period-unspecified` / quarter / year も可） |
| `--budget-amount` | 「通貨を省略 then 請求先の通貨を使う」。通貨を付けるなら請求先の通貨と一致必須 → **円建て請求先に 5 を渡すと ¥5**。だから `--budget` は数値だけ受け、注意を表示する |
| quota は Console 手動 | gcloud GA に日次 quota 変更コマンドが無い。スクリプトは URL 表示のみ（§4） |

| 残る手動 | 理由 | 場所 |
|---|---|---|
| quota（日次上限）3 件 | gcloud GA に Maps API の quota 上限を変えるコマンドが無い | §4 の 3 画面 |
| 請求先アカウント作成（カード登録） | 人間のみ | Console（スクリプトは未検出時に停止） |
| 本番ドメインの referrer 追加 | デプロイ後に値が決まる | Console、または `gcloud services api-keys update KEY_ID --allowed-referrers=<正規表現の全リスト>`（`--append` は使わない） |

## 8. やらないこと

- Directions API (Legacy) の有効化（`directions-backend.googleapis.com`）
- サーバー key の referrer 制限（Vercel では意味が無い。API 制限 + サーバー側のみで守る）
- budget を課金ストッパーとして信用すること
- `--dry-run` 無しの初回実行（請求先が無い環境では途中停止するが、意図確認のため）
