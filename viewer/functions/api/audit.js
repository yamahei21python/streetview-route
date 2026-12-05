// 道幅の後追い計算を GitHub Actions で起動する（Basic Auth 内側）。
import { RUN_RE, dispatchWorkflow, json } from "../_lib/github.js";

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
  const items = Array.isArray(body.items) ? body.items : [];
  if (!items.length) return json({ detail: "items が空" }, 400);
  if (items.length > 60) return json({ detail: "items が多すぎる" }, 400);

  const slim = items.map(function (item) {
    return {
      seq: Number(item.seq),
      pano_id: String(item.pano_id || ""),
      heading_deg: Number(item.heading_deg || 0),
      lat: Number(item.lat),
      lng: Number(item.lng),
    };
  });
  if (slim.some(function (item) { return !item.pano_id; })) {
    return json({ detail: "pano_id が無い item がある" }, 400);
  }

  const response = await dispatchWorkflow(token, repo, "road_audit.yml", {
    run_id: run,
    items: JSON.stringify(slim),
  });
  if (response.status !== 204) {
    const text = await response.text();
    return json(
      { detail: `GitHub dispatch 失敗: HTTP ${response.status}: ${text.slice(0, 300)}` },
      502
    );
  }
  return json({ ok: true, run_id: run });
}
