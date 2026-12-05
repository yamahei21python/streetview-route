# M3 公開（Cloudflare Pages + Basic Auth）

## 1. 構成

```
Cloudflare Pages: svr-route-gallery
  index.html / app.js / style.css / config.json
  functions/_middleware.js        Basic Auth（全リクエスト）
  functions/r2/[[path]].js        R2 を same-origin で返す
Cloudflare R2: svr-route（private。r2.dev は無効）
  runs/<run>/images/*.jpg
  runs/<run>/manifest.json
  latest/manifest.json
```

- 画像は R2。Pages は 5 ファイルだけなので 20,000 ファイル制限と無関係。
- ブラウザは `https://svr-route-gallery.pages.dev/` だけ見る。
- manifest も画像も `/r2/*` 経由。Basic Auth の内側。
- `latest/manifest.json` は `fetch.py --upload-r2` のたびに上書き。
  **新しい run を追加しても Pages の再デプロイは不要**。

## 2. URL とパスワード

- URL: https://svr-route-gallery.pages.dev/
- Basic Auth:
  - ユーザー名: 任意（`svr` など）
  - パスワード: Cloudflare の secret `VIEWER_PASSWORD`（値はリポジトリに置かない）
- 未認証は 401。`/r2/*` も 401。

## 3. 初回デプロイ（済）

```bash
cd viewer
wrangler pages project create svr-route-gallery --production-branch main
printf 'NEW_PASSWORD\n' | wrangler pages secret put VIEWER_PASSWORD --project-name svr-route-gallery
wrangler pages deploy . --project-name svr-route-gallery --branch main
```

- `viewer/wrangler.toml` に R2 binding（`BUCKET` → `svr-route`）を書く。
- 秘密はコードに置かない。`viewer/functions/_middleware.js` は `env.VIEWER_PASSWORD` を読む。

## 4. パスワード変更

```bash
cd viewer
printf 'new-password\n' | wrangler pages secret put VIEWER_PASSWORD --project-name svr-route-gallery
wrangler pages deploy . --project-name svr-route-gallery --branch main
```

- secret の反映はデプロイ後に行う（キャッシュ回避のため再デプロイ）。
- 変更後はブラウザの Basic Auth キャッシュ（タブ再起動 or シークレットウィンドウ）を消す。

## 5. 計画（見積）API

- 公開サイトの「ルート計画」は `/api/plan` → Pages Function → Vercel に転送。
- Vercel の URL / token は Pages secret（`API_BASE` / `API_TOKEN`）。
- 詳細: `docs/M4-API.md`。

## 6. 画像取得（Web）

- 計画後に「画像を取得」→ `/api/acquire`（Pages Function）→ Google Static → R2。
- manifest は `/api/publish` が R2 に書き、`latest` を更新。
- サムネイル・個別 DL・ZIP は `/r2/*` 経由（Basic Auth 内側）。
- 課金は `$0.007/枚`。確認ダイアログあり。詳細は `docs/M4-API.md`。

## 7. viewer の表示先

- `viewer/config.json` が `/r2/latest/manifest.json` を指す。
- 明示指定: `https://svr-route-gallery.pages.dev/?manifest=/r2/runs/<run>/manifest.json`
- ローカル FastAPI では `/r2/*` が無いので、自動で `/api/manifest` にフォールバックする。

## 8. 更新フロー

```bash
# 1) 計画（必要なら）
.venv/bin/python streetview_route/apps/cli/plan.py ... --provider google_web

# 2) 取得 + R2
.venv/bin/python streetview_route/apps/cli/fetch.py --plan <run>/plan.json --upload-r2

# 3) ブラウザを再読み込み（latest が指す先が変わる）
```

viewer 自体を変えたときだけ再デプロイ:

```bash
cd viewer && wrangler pages deploy . --project-name svr-route-gallery --branch main
```

## 9. 注意

- Basic Auth は HTTPS 上の簡易認証。共有パスワードなので、漏れたら変更する。
- R2 の r2.dev は無効。直接 URL では読めない（401/404）。
- 画像の帰属（Google Maps）は viewer に表示する。加工・トリミングはしない。
- Cloudflare Access（メール OTP）に置き換えれば、より強い認証にできる。
