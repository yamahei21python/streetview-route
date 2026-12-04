// Google Static Street View を取得して R2 に保存する（Basic Auth 内側）。
// 1 リクエスト最大 20 枚。subrequest 制限を超えないようクライアントが分割する。
const MAX_ITEMS = 20;
const SIZE = "640x640";
const FOV = "90";
const PITCH = "0";

function badRequest(message) {
  return new Response(JSON.stringify({ detail: message }), {
    status: 400,
    headers: { "Content-Type": "application/json" },
  });
}

function imageKey(run, seq) {
  return `runs/${run}/images/${String(seq).padStart(4, "0")}.jpg`;
}

export async function onRequestPost(context) {
  const key = context.env.SVR_SERVER_KEY;
  if (!key) {
    return new Response(JSON.stringify({ detail: "SVR_SERVER_KEY 未設定" }), {
      status: 503,
      headers: { "Content-Type": "application/json" },
    });
  }

  let body;
  try {
    body = await context.request.json();
  } catch (_err) {
    return badRequest("JSON が不正");
  }
  const run = body && body.run;
  const items = body && body.items;
  if (typeof run !== "string" || !/^[A-Za-z0-9._-]+$/.test(run)) {
    return badRequest("run が不正");
  }
  if (!Array.isArray(items) || items.length === 0 || items.length > MAX_ITEMS) {
    return badRequest(`items は 1..${MAX_ITEMS} 件`);
  }

  const results = [];
  const queue = items.slice();
  const worker = async function () {
    while (queue.length) {
      const item = queue.shift();
      const seq = Number(item && item.seq);
      const pano = item && item.pano_id;
      if (!Number.isInteger(seq) || seq < 0 || typeof pano !== "string" || !pano) {
        results.push({ seq: seq, status: "failed", error: "seq/pano_id が不正" });
        continue;
      }
      const params = new URLSearchParams({
        size: SIZE,
        pano: pano,
        heading: String(Number(item.heading_deg) || 0),
        fov: FOV,
        pitch: PITCH,
        return_error_code: "true",
        key: key,
      });
      try {
        const response = await fetch(
          "https://maps.googleapis.com/maps/api/streetview?" + params.toString()
        );
        if (response.status !== 200) {
          results.push({
            seq: seq,
            status: "failed",
            error: "HTTP " + response.status,
          });
          continue;
        }
        const buffer = await response.arrayBuffer();
        if (!buffer.byteLength) {
          results.push({ seq: seq, status: "failed", error: "空 body" });
          continue;
        }
        const r2Key = imageKey(run, seq);
        await context.env.BUCKET.put(r2Key, buffer, {
          httpMetadata: { contentType: "image/jpeg" },
        });
        results.push({
          seq: seq,
          status: "saved",
          bytes: buffer.byteLength,
          r2_key: r2Key,
          r2_url: "/r2/" + r2Key,
        });
      } catch (err) {
        results.push({
          seq: seq,
          status: "failed",
          error: String((err && err.message) || err),
        });
      }
    }
  };
  await Promise.all([worker(), worker(), worker(), worker(), worker()]);
  results.sort(function (a, b) {
    return a.seq - b.seq;
  });
  return new Response(JSON.stringify({ run: run, results: results }), {
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}
