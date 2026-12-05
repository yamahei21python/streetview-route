// サーバー API の薄いクライアント（state / DOM を触らない）。
async function errorDetail(response) {
  let text = "";
  try {
    text = await response.text();
  } catch (_err) {
    text = "";
  }
  try {
    const data = JSON.parse(text);
    if (data && data.detail) {
      return typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    }
  } catch (_err) {
    /* JSON でない本文はそのまま使う */
  }
  return text || "HTTP " + response.status;
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(await errorDetail(response));
  try {
    return await response.json();
  } catch (_err) {
    return null;
  }
}

export function postPlan(body) {
  return postJson("/api/plan", body);
}

export function postRun(body) {
  return postJson("/api/run", body);
}

export function postAudit(run, items) {
  return postJson("/api/audit", { run: run, items: items });
}

export function postCancel(run) {
  return postJson("/api/cancel", { run: run });
}

export function postAcquire(body) {
  return postJson("/api/acquire", body);
}

export async function getRunStatus(id) {
  const response = await fetch("/api/run-status?id=" + encodeURIComponent(id));
  const data = await response.json().catch(function () {
    return null;
  });
  if (!response.ok) {
    throw new Error((data && data.detail) || "status HTTP " + response.status);
  }
  return data;
}

export async function getAudit(run) {
  try {
    const response = await fetch(
      "/r2/runs/" + encodeURIComponent(run) + "/road_audit.json",
      { cache: "no-store" }
    );
    if (!response.ok) return null;
    return await response.json();
  } catch (_err) {
    return null;
  }
}

export async function getManifest(run, retries, delayMs) {
  const attempts = retries == null ? 4 : retries;
  const delay = delayMs == null ? 2000 : delayMs;
  let last = null;
  for (let i = 0; i < attempts; i += 1) {
    last = await fetch("/r2/runs/" + encodeURIComponent(run) + "/manifest.json", {
      cache: "no-store",
    });
    if (last.ok) return last.json();
    if (last.status !== 404) break;
    await new Promise(function (resolve) {
      setTimeout(resolve, delay);
    });
  }
  throw new Error("manifest HTTP " + (last ? last.status : "?"));
}
