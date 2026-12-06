// 取得済み manifest を R2 に書き、latest を更新する（Basic Auth 内側）。
import { VIEWER_RUN_RE } from "../_lib/github.js";
export async function onRequestPost(context) {
  let body;
  try {
    body = await context.request.json();
  } catch (_err) {
    return new Response(JSON.stringify({ detail: "JSON が不正" }), {
      status: 400,
      headers: { "Content-Type": "application/json" },
    });
  }
  const run = body && body.run;
  const manifest = body && body.manifest;
  if (typeof run !== "string" || !VIEWER_RUN_RE.test(run)) {
    return new Response(JSON.stringify({ detail: "run が不正" }), {
      status: 400,
      headers: { "Content-Type": "application/json" },
    });
  }
  if (!manifest || typeof manifest !== "object") {
    return new Response(JSON.stringify({ detail: "manifest が不正" }), {
      status: 400,
      headers: { "Content-Type": "application/json" },
    });
  }

  const manifestUrl = `/r2/runs/${run}/manifest.json`;
  const latestUrl = "/r2/latest/manifest.json";
  manifest.manifest_url = manifestUrl;
  manifest.storage = {
    backend: "r2",
    bucket: "svr-route",
    run: run,
  };
  const text = JSON.stringify(manifest, null, 2) + "\n";
  await context.env.BUCKET.put(`runs/${run}/manifest.json`, text, {
    httpMetadata: { contentType: "application/json" },
  });
  await context.env.BUCKET.put("latest/manifest.json", text, {
    httpMetadata: { contentType: "application/json" },
  });
  return new Response(
    JSON.stringify({ manifest_url: manifestUrl, latest_url: latestUrl }),
    { headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } }
  );
}
