// GitHub Actions の workflow_dispatch を起動する（Basic Auth 内側）。
function json(payload, status) {
  return new Response(JSON.stringify(payload), {
    status: status || 200,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}

export async function onRequestPost(context) {
  const token = context.env.GITHUB_TOKEN;
  const repo = context.env.GITHUB_REPO;
  if (!token || !repo) return json({ detail: "GITHUB_TOKEN / GITHUB_REPO 未設定" }, 503);

  let job;
  try {
    job = await context.request.json();
  } catch (_err) {
    return json({ detail: "JSON が不正" }, 400);
  }

  const requested = Number(job && job.shard_count);
  const shardCount = Number.isInteger(requested) ? Math.min(Math.max(requested, 1), 8) : 1;
  const shards = Array.from({ length: shardCount }, (_, index) => index);

  const stamp = new Date()
    .toISOString()
    .replace(/[-:]/g, "")
    .replace(/\.\d+Z$/, "Z");
  const runId = "gh-" + stamp;

  const response = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/google_web_probe.yml/dispatches`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "svr-route-gallery",
      },
      body: JSON.stringify({
        ref: "main",
        inputs: {
          run_id: runId,
          job: JSON.stringify(job),
          shards: JSON.stringify(shards),
          shard_count: String(shardCount),
        },
      }),
    }
  );
  if (response.status !== 204) {
    const text = await response.text();
    return json(
      { detail: `GitHub dispatch 失敗: HTTP ${response.status}: ${text.slice(0, 300)}` },
      502
    );
  }
  return json({
    run_id: runId,
    run_url: `https://github.com/${repo}/actions/workflows/google_web_probe.yml`,
  });
}
