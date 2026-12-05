// GitHub Actions 連携の共通部品。status / body / detail の文字列は各 handler が持つ。
export const RUN_RE = /^gh-[A-Za-z0-9._-]+$/;
export const DEFAULT_REF = "main";

export function json(payload, status) {
  return new Response(JSON.stringify(payload), {
    status: status || 200,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}

export function githubHeaders(token) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
    "User-Agent": "streetview-route",
  };
}

export async function dispatchWorkflow(token, repo, workflow, inputs, ref) {
  return fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`,
    {
      method: "POST",
      headers: githubHeaders(token),
      body: JSON.stringify({ ref: ref || DEFAULT_REF, inputs }),
    }
  );
}

export async function listRuns(token, repo, perPage) {
  return fetch(
    `https://api.github.com/repos/${repo}/actions/runs?event=workflow_dispatch&per_page=${perPage || 50}`,
    { headers: githubHeaders(token) }
  );
}

export async function cancelRun(token, repo, runId) {
  return fetch(`https://api.github.com/repos/${repo}/actions/runs/${runId}/cancel`, {
    method: "POST",
    headers: githubHeaders(token),
  });
}

export function findRunsByTitle(data, runId, workflowPath) {
  return (data.workflow_runs || []).filter(
    (row) =>
      typeof row.display_title === "string" &&
      row.display_title.includes(runId) &&
      (!workflowPath ||
        (typeof row.path === "string" && row.path.endsWith(workflowPath)))
  );
}
