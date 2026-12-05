#!/usr/bin/env bash
# GCP 初期セットアップ（個人専用）。冪等な範囲で作る。
# 請求先が無い場合は課金系が通らないため、その場で停止して Console 手順を出す。
set -euo pipefail

PROJECT_ID="streetview-route"
DO_AUTH=0
DRY_RUN=0
# 金額は請求先アカウントの通貨基準。数字だけなら請求先通貨（JPY 請求先なら 5 = ¥5）。
BUDGET_AMOUNT=""

usage() {
  cat <<'EOF'
usage: gcp_setup.sh [PROJECT_ID] [--auth] [--dry-run] [--budget=AMOUNT]

  PROJECT_ID   既定: streetview-route
  --auth       gcloud auth login をこの場で実行する
  --dry-run    コマンドを表示するだけで実行しない
  --budget     月次予算の金額。請求先の通貨で指定する（JPY 請求先で 5 USD 相当狙いなら --budget=800）
                省略時は 5（= 請求先の通貨で 5）として、通貨の注意を表示する
EOF
}

# ===== 共通ヘルパ =====
# 変更系は run、参照系は capture。dry-run ではどちらも gcloud を呼ばない。
# 存在確認の describe だけは「無い」を正常として扱うため run/capture を使わない。
say() { printf '\n== %s ==\n' "$*"; }
dry_run() { [[ "$DRY_RUN" -eq 1 ]]; }

run() {
  local status
  if dry_run; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
    return 0
  fi
  if "$@"; then
    return 0
  else
    status=$?
    printf '失敗 (exit %d):' "$status" >&2
    printf ' %q' "$@" >&2
    printf '\n' >&2
    return "$status"
  fi
}

capture() {
  local output status
  if output="$("$@")"; then
    printf '%s' "$output"
    return 0
  else
    status=$?
    printf '失敗 (exit %d):' "$status" >&2
    printf ' %q' "$@" >&2
    printf '\n' >&2
    return "$status"
  fi
}

parse_args() {
  local arg
  for arg in "$@"; do
    case "$arg" in
      --auth) DO_AUTH=1 ;;
      --dry-run) DRY_RUN=1 ;;
      --budget=*) BUDGET_AMOUNT="${arg#--budget=}" ;;
      -h|--help) usage; exit 0 ;;
      -*) echo "unknown option: $arg" >&2; usage >&2; exit 2 ;;
      *) PROJECT_ID="$arg" ;;
    esac
  done
  if [[ -z "$BUDGET_AMOUNT" ]]; then
    BUDGET_AMOUNT="5"
  fi
}

# ===== 0. 認証 =====
require_auth() {
  local accounts
  if [[ "$DO_AUTH" -eq 1 ]]; then
    run gcloud auth login
  fi
  if dry_run; then
    return 0
  fi
  accounts="$(capture gcloud auth list --filter=status:ACTIVE --format='value(account)')"
  if [[ -z "$accounts" ]]; then
    cat >&2 <<'EOF'
未認証。次のどちらかを実行してから再実行する。
  gcloud auth login
  ./scripts/gcp_setup.sh --auth
EOF
    exit 1
  fi
}

# ===== 1. プロジェクト =====
ensure_project() {
  say "project: $PROJECT_ID"
  if ! dry_run && gcloud projects describe "$PROJECT_ID" >/dev/null 2>&1; then
    echo "既存プロジェクトを再利用"
  else
    run gcloud projects create "$PROJECT_ID" --name="streetview-route"
  fi
  run gcloud config set project "$PROJECT_ID"
}

# ===== 2. 請求先 =====
ensure_billing() {
  local account_line
  say "billing"
  BILLING_ACCOUNT=""
  if dry_run; then
    BILLING_ACCOUNT="<BILLING_ACCOUNT_ID>"
  else
    # name は "accounts/XXXX" 形式。--limit=1 でも先頭の非空行だけ使う。
    account_line="$(capture gcloud billing accounts list --filter=open=true --format='value(name)' --limit=1)"
    while IFS= read -r account_line; do
      if [[ -n "$account_line" ]]; then
        break
      fi
    done <<< "$account_line"
    BILLING_ACCOUNT="${account_line#accounts/}"
  fi

  if [[ -z "$BILLING_ACCOUNT" ]]; then
    cat >&2 <<'EOF'
請求先アカウントが無い。API 有効化も key 作成も通らないため停止。
人間が 1 回だけ Console で実施する:
  1. https://console.cloud.google.com/billing を開く
  2. 「請求先アカウントを作成」→ 国・通貨(JPY/USD)・支払い方法(カード)を登録
  3. 作成後の ACCOUNT_ID (例 01AB2C-3DEF4G-...) を控える
  4. 再実行: ./scripts/gcp_setup.sh <PROJECT_ID>
手順詳細: docs/gcp-setup.md
EOF
    exit 1
  fi

  run gcloud billing projects link "$PROJECT_ID" --billing-account="$BILLING_ACCOUNT"
}

# ===== 3. API 有効化 =====
enable_apis() {
  # 識別子は Console の API ライブラリ URL と同じ service 名（公式 docs と一致）。
  # Directions API (Legacy) の directions-backend.googleapis.com は有効化しない。
  say "enable APIs"
  run gcloud services enable \
    routes.googleapis.com \
    street-view-image-backend.googleapis.com \
    maps-backend.googleapis.com \
    apikeys.googleapis.com \
    --project="$PROJECT_ID"
}

# ===== 4. API key =====
create_key_if_missing() {
  local name="$1"
  shift
  local existing=""
  # -Fqx: displayName に空白があっても 1 行全体をリテラル比較。複数行は行単位で走査。
  if ! dry_run; then
    existing="$(capture gcloud services api-keys list --project="$PROJECT_ID" --format='value(displayName)')"
    if grep -Fqx -- "$name" <<< "$existing"; then
      echo "既存 key: $name"
      return 0
    fi
  fi
  run gcloud services api-keys create --project="$PROJECT_ID" --display-name="$name" "$@"
}

show_key_strings() {
  # value(displayName,name) はタブ区切り。IFS=$'\t' で displayName の空白を保持する。
  local listing disp name key_id key_str
  listing="$(capture gcloud services api-keys list --project="$PROJECT_ID" --format='value(displayName,name)')"
  while IFS=$'\t' read -r disp name || [[ -n "$disp" ]]; do
    if [[ -z "$name" ]]; then
      continue
    fi
    key_id="${name##*/}"
    key_str="$(capture gcloud services api-keys get-key-string "$key_id" --project="$PROJECT_ID" --format='value(keyString)' || true)"
    printf '%s\t%s\t%s\n' "$disp" "$key_id" "${key_str:-<取得失敗: Console で Show key>}"
  done <<< "$listing"
}

ensure_api_keys() {
  say "api keys"

  # サーバー専用。ブラウザに出さないので referrer 制限は付けず API 制限だけで縛る。
  create_key_if_missing svr-route-server \
    --api-target=service=routes.googleapis.com \
    --api-target=service=street-view-image-backend.googleapis.com

  # --allowed-referrers は正規表現のリスト。Console の URL ワイルドカードとは別書式。
  # localhost はポートを開発用固定 8000 に絞る（Q: UI は localhost:8000 で開く）。
  create_key_if_missing svr-route-browser \
    --api-target=service=maps-backend.googleapis.com \
    --allowed-referrers="https?://(localhost|127\.0\.0\.1)(:8000)?/.*,https://[^/]+\.vercel\.app/.*"

  if dry_run; then
    echo '[dry-run] gcloud services api-keys list + get-key-string（key 文字列の表示）'
  else
    say "key 文字列（.env に貼る）"
    show_key_strings
  fi
}

# ===== 5. 予算 =====
ensure_budget() {
  # 予算は「通知」であり上限で止める機能ではない。実停止は quota 側で行う。
  # --budget-amount は通貨省略時に請求先通貨。通貨付きは請求先と一致必須。
  say "budget: ${BUDGET_AMOUNT} (請求先の通貨)"
  # 予算は非致命: 通知専用の機能で、実停止は quota が担う。
  # 失敗で set -e により quota 案内と検証手順まで到達しなくなると困る。
  if ! run gcloud billing budgets create \
    --billing-account="$BILLING_ACCOUNT" \
    --display-name="svr-monthly-budget" \
    --budget-amount="$BUDGET_AMOUNT" \
    --calendar-period=month \
    --filter-projects="projects/$PROJECT_ID" \
    --threshold-rule=percent=0.5 \
    --threshold-rule=percent=0.9 \
    --threshold-rule=percent=1.0; then
    printf 'budget 作成をスキップ（setup は続行）。Console で手動: https://console.cloud.google.com/budgets\n' >&2
    return 0
  fi
  cat <<'EOF'
注意: 通貨は請求先アカウントに従う。5 USD 相当にしたいのに請求先が JPY なら --budget=800 のように円での数値で渡す。
EOF
}

# ===== 6. quota (Console 手動) =====
show_quota_manual() {
  # gcloud GA に日次 quota 変更コマンドが無いため、Console 手動を表示するだけ。
  say "quota (Console 手動)"
  cat <<EOF
次は Console で設定する (docs/gcp-setup.md「quota 設定」):
  https://console.cloud.google.com/apis/api/street-view-image-backend.googleapis.com/quotas?project=$PROJECT_ID
  https://console.cloud.google.com/apis/api/maps-backend.googleapis.com/quotas?project=$PROJECT_ID
  https://console.cloud.google.com/apis/api/routes.googleapis.com/quotas?project=$PROJECT_ID
  Street View Static=150/day, Maps JavaScript=100/day, Routes=50/day
EOF
}

# ===== 7. 最小検証 =====
show_verify() {
  # 上の「key 文字列」表の svr-route-server を 1 本使う（Routes も Street View も同じ key）。
  say "verify (手動で 1 回だけ実行)"
  cat <<EOF
export SVR_SERVER_KEY='<svr-route-server の key string>'

# 0) 課金されない確認だけなら metadata (無料)
curl -sS "https://maps.googleapis.com/maps/api/streetview/metadata?location=35.681236,139.767125&key=\$SVR_SERVER_KEY"

# 1) Routes 1 本 (課金あり・最小 field mask)
curl -sS -X POST "https://routes.googleapis.com/directions/v2:computeRoutes" \\
  -H "Content-Type: application/json" \\
  -H "X-Goog-Api-Key: \$SVR_SERVER_KEY" \\
  -H "X-Goog-FieldMask: routes.duration,routes.distanceMeters" \\
  -d '{"origin":{"location":{"latLng":{"latitude":35.681236,"longitude":139.767125}}},"destination":{"location":{"latLng":{"latitude":35.6895,"longitude":139.6917}}},"travelMode":"WALK"}'

# 2) 画像 1 枚
curl -sS -o /tmp/svr-check.jpg \\
  "https://maps.googleapis.com/maps/api/streetview?size=640x640&location=35.681236,139.767125&return_error_code=true&key=\$SVR_SERVER_KEY"

# 3) まとめて検査する場合 (未実装。docs 参照)
python -m streetview_route verify-apis --project $PROJECT_ID
EOF
}

main() {
  parse_args "$@"
  if dry_run; then
    printf '[dry-run] gcloud は実行せず、予定コマンドのみ表示する\n'
  fi
  require_auth
  ensure_project
  ensure_billing
  enable_apis
  ensure_api_keys
  ensure_budget
  show_quota_manual
  show_verify
}

main "$@"
