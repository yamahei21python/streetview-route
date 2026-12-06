// Google Static Street View を取得して R2 に保存する（Basic Auth 内側）。
// 1 リクエスト最大 20 枚。subrequest 制限を超えないようクライアントが分割する。
//
// 画像条件（size/fov/pitch/return_error_code）は /api/plan が返す image_params を使う。
// ここで固定値を再定義すると、計画・見積・cache と実画像の条件がずれる。
import { VIEWER_RUN_RE } from "../_lib/github.js";

const MAX_ITEMS = 20;
const DEFAULT_IMAGE_PARAMS = {
  size: "640x640",
  fov: 90,
  pitch: 0,
  return_error_code: true,
};

function badRequest(message) {
  return new Response(JSON.stringify({ detail: message }), {
    status: 400,
    headers: { "Content-Type": "application/json" },
  });
}

function imageKey(run, seq) {
  return `runs/${run}/images/${String(seq).padStart(4, "0")}.jpg`;
}

function asInt(value, name, min, max) {
  if (value === undefined || value === null) return null;
  const number = Number(value);
  if (!Number.isInteger(number) || number < min || number > max) {
    throw new Error(`${name} が不正: ${value}`);
  }
  return number;
}

// 外から来た image_params を検証して、URL に使う値だけを返す。
// 不正なら例外。既定値は「キーが無い」ときだけ使う。
export function normalizeImageParams(raw) {
  if (raw === undefined || raw === null) {
    return { ...DEFAULT_IMAGE_PARAMS };
  }
  if (typeof raw !== "object") {
    throw new Error("image_params が object でない");
  }
  const size = raw.size === undefined ? DEFAULT_IMAGE_PARAMS.size : raw.size;
  if (typeof size !== "string" || !/^\d{2,4}x\d{2,4}$/.test(size)) {
    throw new Error(`image_params.size が不正: ${size}`);
  }
  const fov = asInt(raw.fov, "image_params.fov", 1, 120);
  const pitch = asInt(raw.pitch, "image_params.pitch", -90, 90);
  const returnErrorCode =
    raw.return_error_code === undefined
      ? DEFAULT_IMAGE_PARAMS.return_error_code
      : raw.return_error_code;
  if (typeof returnErrorCode !== "boolean") {
    throw new Error("image_params.return_error_code が真偽値でない");
  }
  return {
    size: size,
    fov: fov === null ? DEFAULT_IMAGE_PARAMS.fov : fov,
    pitch: pitch === null ? DEFAULT_IMAGE_PARAMS.pitch : pitch,
    return_error_code: returnErrorCode,
  };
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
  if (typeof run !== "string" || !VIEWER_RUN_RE.test(run)) {
    return badRequest("run が不正");
  }
  if (!Array.isArray(items) || items.length === 0 || items.length > MAX_ITEMS) {
    return badRequest(`items は 1..${MAX_ITEMS} 件`);
  }
  let imageParams;
  try {
    imageParams = normalizeImageParams(body.image_params);
  } catch (err) {
    return badRequest(String((err && err.message) || err));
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
        size: imageParams.size,
        pano: pano,
        heading: String(Number(item.heading_deg) || 0),
        fov: String(imageParams.fov),
        pitch: String(imageParams.pitch),
        return_error_code: imageParams.return_error_code ? "true" : "false",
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
