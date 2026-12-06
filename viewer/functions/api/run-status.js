// GitHub Actions の実行状態（Basic Auth 内側）。
import { RUN_RE, findRunsByTitle, json, listRuns } from "../_lib/github.js";
const PROBE_WORKFLOW = "google_web_probe.yml";

export async function onRequestGet(context) {
  const token = context.env.GITHUB_TOKEN;
  const repo = context.env.GITHUB_REPO;
  if (!token || !repo) return json({ detail: "GITHUB_TOKEN / GITHUB_REPO 未設定" }, 503);
  const id = new URL(context.request.url).searchParams.get("id");
  if (!id || !RUN_RE.test(id)) return json({ detail: "id が不正" }, 400);

  const response = await listRuns(token, repo, 50);
  if (!response.ok) return json({ detail: `GitHub API HTTP ${response.status}` }, 502);
  const data = await response.json();
  // 道幅(audit)と画像取得は同じ run_id を持つ。workflow 名で必ず絞る。
  const run = findRunsByTitle(data, id, PROBE_WORKFLOW)[0];
  if (!run) return json({ status: "queued", conclusion: null, run_id: id });
  return json({
    run_id: id,
    status: run.status,
    conclusion: run.conclusion,
    github_run_id: run.id,
    html_url: run.html_url,
    created_at: run.created_at,
  });
}
