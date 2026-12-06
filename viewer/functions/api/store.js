// GitHub Actions からの成果物保存（X-Store-Token 必須。Basic Auth は middleware がバイパス）。
import { json } from "../_lib/http.js";
import { RUN_RE } from "../_lib/github.js";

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
  if (typeof run !== "string" || !RUN_RE.test(run)) {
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
    const name = String(seq).padStart(4, "0") + ".jpg";
    const key = `runs/${run}/images/${name}`;
    await context.env.BUCKET.put(key, bytes, {
      httpMetadata: { contentType: "image/jpeg" },
    });
    const saved = {
      seq: seq,
      status: "saved",
      bytes: bytes.byteLength,
      r2_key: key,
      r2_url: "/r2/" + key,
    };
    // 一覧用の小さい画像（任意）。無ければ view は原寸を使う。
    if (typeof body.thumb_b64 === "string" && body.thumb_b64) {
      let thumb;
      try {
        const binary = atob(body.thumb_b64);
        thumb = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i += 1) thumb[i] = binary.charCodeAt(i);
      } catch (_err) {
        return json({ detail: "thumb_b64 が不正" }, 400);
      }
      const thumbKey = `runs/${run}/thumbs/${name}`;
      await context.env.BUCKET.put(thumbKey, thumb, {
        httpMetadata: { contentType: "image/jpeg" },
      });
      saved.thumb_key = thumbKey;
      saved.thumb_url = "/r2/" + thumbKey;
    }
    return json(saved);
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
