// 実行中/待機中の GitHub Actions を中止する（画像取得と audit の両方）。
function json(payload, status) {
  return new Response(JSON.stringify(payload), {
    status: status || 200,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}

const RUN_RE = /^gh-[A-Za-z0-9._-]+$/;

export async function onRequestPost(context) {
  const token = context.env.GITHUB_TOKEN;
  const repo = context.env.GITHUB_REPO;
  if (!token || !repo) return json({ detail: "GITHUB_TOKEN / GITHUB_REPO 未設定" }, 503);

  let body;
  try {
    body = await context.request.json();
  } catch (_err) {
    return json({ detail: "JSON が不正" }, 400);
  }
  const run = body && body.run;
  if (typeof run !== "string" || !RUN_RE.test(run)) {
    return json({ detail: "run が不正" }, 400);
  }

  const headers = {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
    "User-Agent": "streetview-route",
  };
  const listResponse = await fetch(
    `https://api.github.com/repos/${repo}/actions/runs?event=workflow_dispatch&per_page=50`,
    { headers }
  );
  if (!listResponse.ok) {
    return json({ detail: `GitHub API HTTP ${listResponse.status}` }, 502);
  }
  const data = await listResponse.json();
  const targets = (data.workflow_runs || []).filter(
    (row) =>
      typeof row.display_title === "string" &&
      row.display_title.includes(run) &&
      (row.status === "in_progress" || row.status === "queued" || row.status === "waiting")
  );

  const cancelled = [];
  const failed = [];
  for (const row of targets) {
    const response = await fetch(
      `https://api.github.com/repos/${repo}/actions/runs/${row.id}/cancel`,
      { method: "POST", headers }
    );
    if (response.status === 202 || response.status === 204 || response.ok) {
      cancelled.push(row.id);
    } else {
      failed.push({ id: row.id, status: response.status });
    }
  }
  return json({ run_id: run, cancelled, failed });
}
