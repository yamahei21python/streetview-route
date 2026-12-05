// GitHub Actions からの成果物保存（X-Store-Token 必須。Basic Auth は middleware がバイパス）。
function json(payload, status) {
  return new Response(JSON.stringify(payload), {
    status: status || 200,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}

export async function onRequestPost(context) {
  const expected = context.env.STORE_TOKEN;
  const got = context.request.headers.get("x-store-token") || "";
  if (!expected || got !== expected) return json({ detail: "unauthorized" }, 401);

  let body;
  try {
    body = await context.request.json();
  } catch (_err) {
    return json({ detail: "JSON が不正" }, 400);
  }
  const run = body && body.run;
  if (typeof run !== "string" || !/^gh-[A-Za-z0-9._-]+$/.test(run)) {
    return json({ detail: "run が不正" }, 400);
  }

  if (body.kind === "image") {
    const seq = Number(body.seq);
    if (!Number.isInteger(seq) || seq < 0 || typeof body.b64 !== "string") {
      return json({ detail: "seq/b64 が不正" }, 400);
    }
    let bytes;
    try {
      const binary = atob(body.b64);
      bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    } catch (_err) {
      return json({ detail: "b64 が不正" }, 400);
    }
    const key = `runs/${run}/images/${String(seq).padStart(4, "0")}.jpg`;
    await context.env.BUCKET.put(key, bytes, {
      httpMetadata: { contentType: "image/jpeg" },
    });
    return json({
      seq: seq,
      status: "saved",
      bytes: bytes.byteLength,
      r2_key: key,
      r2_url: "/r2/" + key,
    });
  }

  if (body.kind === "manifest" && body.manifest && typeof body.manifest === "object") {
    const manifest = body.manifest;
    manifest.manifest_url = `/r2/runs/${run}/manifest.json`;
    manifest.storage = { backend: "r2", bucket: "svr-route", run: run };
    const text = JSON.stringify(manifest, null, 2) + "\n";
    await context.env.BUCKET.put(`runs/${run}/manifest.json`, text, {
      httpMetadata: { contentType: "application/json" },
    });
    await context.env.BUCKET.put("latest/manifest.json", text, {
      httpMetadata: { contentType: "application/json" },
    });
    return json({
      manifest_url: manifest.manifest_url,
      latest_url: "/r2/latest/manifest.json",
    });
  }

  if (body.kind === "audit" && body.audit && typeof body.audit === "object") {
    const text = JSON.stringify(body.audit) + "\n";
    await context.env.BUCKET.put(`runs/${run}/road_audit.json`, text, {
      httpMetadata: { contentType: "application/json" },
    });
    return json({ audit_url: `/r2/runs/${run}/road_audit.json` });
  }

  return json({ detail: "kind が不正" }, 400);
}
