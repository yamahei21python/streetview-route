// GitHub Actions の実行状態（Basic Auth 内側）。
function json(payload, status) {
  return new Response(JSON.stringify(payload), {
    status: status || 200,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}

export async function onRequestGet(context) {
  const token = context.env.GITHUB_TOKEN;
  const repo = context.env.GITHUB_REPO;
  if (!token || !repo) return json({ detail: "GITHUB_TOKEN / GITHUB_REPO 未設定" }, 503);
  const id = new URL(context.request.url).searchParams.get("id");
  if (!id || !/^gh-[A-Za-z0-9._-]+$/.test(id)) return json({ detail: "id が不正" }, 400);

  const response = await fetch(
    `https://api.github.com/repos/${repo}/actions/runs?event=workflow_dispatch&per_page=50`,
    {
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "streetview-route",
      },
    }
  );
  if (!response.ok) return json({ detail: `GitHub API HTTP ${response.status}` }, 502);
  const data = await response.json();
  // 道幅(audit)と画像取得は同じ run_id を持つ。workflow 名で必ず絞る。
  const run = (data.workflow_runs || []).find(
    (row) =>
      typeof row.display_title === "string" &&
      row.display_title.includes(id) &&
      typeof row.path === "string" &&
      row.path.endsWith("google_web_probe.yml")
  );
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
