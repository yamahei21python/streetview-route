// GitHub Actions の workflow_dispatch を起動する（Basic Auth 内側）。
import { dispatchWorkflow, json } from "../_lib/github.js";
const PROBE_WORKFLOW = "google_web_probe.yml";
const AUDIT_WORKFLOW = "road_audit.yml";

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

  const withAudit = Boolean(job && job.with_audit);
  const samples = Array.isArray(job && job.samples) ? job.samples : [];
  const auditItems = samples
    .filter(function (sample) {
      return sample && sample.pano_id;
    })
    .map(function (sample) {
      return {
        seq: Number(sample.seq),
        pano_id: String(sample.pano_id),
        heading_deg: Number(sample.heading_deg || 0),
        lat: Number(sample.lat),
        lng: Number(sample.lng),
      };
    });

  const response = await dispatchWorkflow(token, repo, PROBE_WORKFLOW, {
    run_id: runId,
    job: JSON.stringify(job),
    shards: JSON.stringify(shards),
    shard_count: String(shardCount),
  });
  if (response.status !== 204) {
    const text = await response.text();
    return json(
      { detail: `GitHub dispatch 失敗: HTTP ${response.status}: ${text.slice(0, 300)}` },
      502
    );
  }
  // 画像と並列に道幅も回す（pano_id は見積時点で確定している）。
  let auditStarted = false;
  if (withAudit && auditItems.length) {
    const auditResponse = await dispatchWorkflow(token, repo, AUDIT_WORKFLOW, {
      run_id: runId,
      items: JSON.stringify(auditItems),
    });
    auditStarted = auditResponse.status === 204;
    if (!auditStarted) {
      console.error("audit dispatch failed", auditResponse.status, await auditResponse.text());
    }
  }

  return json({
    run_id: runId,
    audit_started: auditStarted,
    run_url: `https://github.com/${repo}/actions/workflows/${PROBE_WORKFLOW}`,
  });
}
