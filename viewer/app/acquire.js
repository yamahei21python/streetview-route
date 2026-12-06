// 画像取得（GHA / Static）、道幅監査、ZIP、実行状態のポーリング。
import { publishWithRetry } from "../lib/publish.js";
import { estimateGitHubSeconds, formatDuration } from "../lib/format.js";
import { auditMapFrom } from "../lib/audit.js";
import {
  getAudit,
  getManifest,
  getRunStatus,
  postAcquire,
  postAudit,
  postCancel,
  postRun,
} from "../lib/api.js";
import { el } from "./dom.js";
import { ACQUIRE_ENABLED } from "./env.js";
import { state } from "./state.js";
import { planRequestBody, currentDensityMode, waypointValues } from "./plan.js";
import {
  renderAcquired,
  updatePlanAvailability,
  updateWidthSummary,
} from "./render.js";

let auditTimer = null;
let cancelling = false;
let pendingCancel = false;
let cancelTimer = null;
let cancelSending = false;

function stopCancelTimer() {
  if (cancelTimer) {
    clearInterval(cancelTimer);
    cancelTimer = null;
  }
}

function showCancel(on) {
  if (!on) {
    cancelling = false;
    pendingCancel = false;
    cancelSending = false;
    stopCancelTimer();
  }
  el.acquireGh.hidden = Boolean(on);
  el.acquireCancel.hidden = !on;
  el.acquireCancel.disabled = false;
}

async function sendCancel() {
  if (!state.run) return false;
  try {
    const res = await postCancel(state.run);
    return Boolean(res && Array.isArray(res.cancelled) && res.cancelled.length);
  } catch (err) {
    console.error("cancel request failed:", err);
    return false;
  }
}

// run_id が GitHub 側に現れるまで時間差がある。cancelled が返るまで数秒おきに再送する。
function beginCancelRetries() {
  stopCancelTimer();
  let attempts = 0;
  const tick = async function () {
    if (!state.busy || cancelSending) {
      if (!state.busy) stopCancelTimer();
      return;
    }
    cancelSending = true;
    const ok = await sendCancel();
    cancelSending = false;
    if (ok || !state.busy) {
      stopCancelTimer();
      if (ok) el.acquireStatus.textContent = "中止を受け付けました（停止待ち）";
      return;
    }
    attempts += 1;
    if (attempts >= 20) {
      stopCancelTimer();
      cancelling = false;
      el.acquireCancel.disabled = false;
      el.acquireStatus.textContent =
        "中止要求が通りませんでした（GitHub 側で実行中でない可能性）";
    }
  };
  tick();
  cancelTimer = setInterval(tick, 3000);
}

export function newRunId() {
  const stamp = new Date()
    .toISOString()
    .replace(/[-:]/g, "")
    .replace(/\..+$/, "Z");
  return "web-" + stamp;
}

export function sampleBySeq(plan, seq) {
  return (plan.samples || []).find(function (s) {
    return s.seq === seq;
  });
}

export async function loadAudit(run) {
  const payload = await getAudit(run);
  return payload ? auditMapFrom(payload) : null;
}

export async function loadRun(run, note) {
  const targetRun = run;
  const changed = state.run !== targetRun;
  state.run = targetRun;
  if (changed) {
    state.audit = null;
    state.auditStarted = false;
    state.acquireComplete = false;
    if (auditTimer) {
      clearInterval(auditTimer);
      auditTimer = null;
      if (el.auditAuto) el.auditAuto.disabled = false;
    }
  }
  // 道幅の取得を待たずに画像を出す（体感を優先）。
  const auditPromise = loadAudit(targetRun);
  const manifest = await getManifest(targetRun);
  if (state.run !== targetRun) return;
  state.acquired = (manifest.items || [])
    .filter(function (item) {
      return item.status === "saved" && item.r2_key;
    })
    .map(function (item) {
      return {
        seq: item.seq,
        bytes: item.bytes,
        r2_key: item.r2_key,
        r2_url: item.r2_url,
        thumb_url: item.thumb_url || null,
        heading_check: item.heading_check || null,
        heading_score: item.heading_score,
        pano_id: item.pano_id,
        heading_deg: item.heading_deg,
        lat: item.lat,
        lng: item.lng,
      };
    });
  const manifestTotal = (manifest.items || []).length;
  state.acquireComplete =
    state.acquired.length > 0 && state.acquired.length === manifestTotal;
  el.acquireBox.hidden = false;
  renderAcquired();
  el.acquireStatus.textContent = "";
  state.audit = await auditPromise;
  if (state.run !== targetRun) return;
  if (state.audit) {
    renderAcquired();
    updateWidthSummary();
  }
  if (state.auditStarted && auditWanted() && !state.audit) {
    pollAudit(targetRun);
  } else if (!state.auditStarted) {
    startAuditIfNeeded();
  }
}

export function auditWanted() {
  return !!(el.auditAuto && el.auditAuto.classList.contains("on"));
}

export function setAuditOn(on) {
  el.auditAuto.classList.toggle("on", Boolean(on));
  el.auditAuto.setAttribute("aria-pressed", on ? "true" : "false");
}

export function startAuditIfNeeded() {
  if (!state.run || !state.acquired.length) return;
  if (state.audit || state.auditStarted) return;
  if (!auditWanted()) return;
  acquireAudit();
}

export function pollAudit(run) {
  if (auditTimer) clearInterval(auditTimer);
  const started = Date.now();
  if (el.auditAuto) el.auditAuto.disabled = true;
  el.acquireStatus.textContent = "道幅を計算中（数分）…";
  auditTimer = setInterval(async function () {
    if (state.run !== run) {
      clearInterval(auditTimer);
      auditTimer = null;
      if (el.auditAuto) el.auditAuto.disabled = false;
      return;
    }
    if (Date.now() - started > 20 * 60 * 1000) {
      clearInterval(auditTimer);
      auditTimer = null;
      if (el.auditAuto) el.auditAuto.disabled = false;
      el.acquireStatus.textContent = "道幅の計算がタイムアウト（画像は表示済み）";
      return;
    }
    const audit = await loadAudit(run);
    if (!audit || state.run !== run) return;
    clearInterval(auditTimer);
    auditTimer = null;
    state.audit = audit;
    renderAcquired();
    updateWidthSummary();
    if (el.auditAuto) el.auditAuto.disabled = false;
    el.acquireStatus.textContent =
      "道幅を反映（" + Object.keys(audit).length + " 枚） ・ 舵切りは目視確認";
  }, 10000);
}

export async function acquireAudit() {
  if (!state.run || !state.acquired.length) {
    el.acquireStatus.textContent = "先に画像を取得してください";
    return;
  }
  const items = state.acquired
    .filter(function (item) {
      return item.pano_id;
    })
    .map(function (item) {
      return {
        seq: item.seq,
        pano_id: item.pano_id,
        heading_deg: item.heading_deg || 0,
        lat: item.lat,
        lng: item.lng,
      };
    });
  if (!items.length) {
    el.acquireStatus.textContent = "pano_id が無く道幅を計算できません";
    return;
  }
  state.auditStarted = true;
  try {
    await postAudit(state.run, items);
    pollAudit(state.run);
  } catch (err) {
    state.auditStarted = false;
    el.acquireStatus.textContent = "道幅の計算を開始できません: " + String(err.message || err);
  }
}

export async function publishManifest(plan, items) {
  // manifest が書けないと、画像は R2 にあっても一覧に出ない。黙って成功にしない。
  const body = JSON.stringify({
    run: state.run,
    manifest: {
      version: 1,
      generated_at: new Date().toISOString(),
      provider: "google_static",
      license: "Google-Maps-Platform-Terms",
      attribution: "Google Maps",
      route: plan.route,
      items: items,
    },
  });
  return publishWithRetry({
    fetchImpl: fetch,
    url: "/api/publish",
    body: body,
  });
}

export async function acquireImages() {
  const plan = state.lastPlan;
  if (!plan) return;
  const ok = (plan.samples || []).filter(function (s) {
    return s.status === "ok";
  });
  if (!ok.length) return;
  if (ok.length > 500) {
    el.acquireStatus.textContent = "一度に取得できるのは 500 枚まで";
    return;
  }
  if (!window.confirm(ok.length + " 枚を取得する。")) {
    return;
  }

  state.run = newRunId();
  state.acquired = [];
  el.acquire.disabled = true;
  el.acquireResults.innerHTML = "";
  el.downloadZip.disabled = true;

  const chunkSize = 20;
  let done = 0;
  let failed = 0;
  let publishFailed = false;
  for (let i = 0; i < ok.length; i += chunkSize) {
    const chunk = ok.slice(i, i + chunkSize);
    el.acquireStatus.textContent =
      "取得中 " + done + " / " + ok.length + "（失敗 " + failed + "）";
    try {
      const data = await postAcquire({
        run: state.run,
        image_params: state.imageParams,
        items: chunk.map(function (s) {
          return {
            seq: s.seq,
            pano_id: s.pano_id,
            heading_deg: s.heading_deg,
          };
        }),
      });
      (data.results || []).forEach(function (row) {
        if (row.status === "saved") {
          state.acquired.push(row);
          done += 1;
        } else {
          failed += 1;
        }
      });
    } catch (err) {
      failed += chunk.length;
      el.acquireStatus.textContent = "取得エラー: " + String(err.message || err);
    }
    renderAcquired();
  }

  if (state.acquired.length) {
    const items = state.acquired.map(function (row) {
      const sample = sampleBySeq(plan, row.seq) || {};
      return {
        seq: row.seq,
        pano_id: sample.pano_id || null,
        captured_date: sample.captured_date || null,
        lat: sample.lat,
        lng: sample.lng,
        heading_deg: sample.heading_deg,
        file: "images/" + String(row.seq).padStart(4, "0") + ".jpg",
        bytes: row.bytes,
        status: "saved",
        error: null,
        r2_key: row.r2_key,
        r2_url: row.r2_url,
      };
    });
    const publishError = await publishManifest(plan, items);
    if (publishError) {
      publishFailed = true;
      console.error("manifest publish failed:", publishError);
    }
  }

  el.acquire.disabled = false;
  el.acquireStatus.textContent =
    "完了 " +
    state.acquired.length +
    " 枚 / 失敗 " +
    failed +
    (publishFailed
      ? " / manifest 保存失敗（一覧に反映されない。再取得で復旧）"
      : "") +
    "（" +
    state.run +
    "）";
  renderAcquired();
}

let zipLoader = null;

// ZIP は滅多に使わない。初回クリックまで読み込まない（初期表示を遅らせない）。
function loadZipLibrary() {
  if (window.JSZip) return Promise.resolve(true);
  if (!zipLoader) {
    zipLoader = new Promise(function (resolve) {
      const script = document.createElement("script");
      script.src =
        "https://cdnjs.cloudflare.com/ajax/libs/jszip/3.10.1/jszip.min.js";
      script.onload = function () {
        resolve(Boolean(window.JSZip));
      };
      script.onerror = function () {
        zipLoader = null;
        resolve(false);
      };
      document.head.appendChild(script);
    });
  }
  return zipLoader;
}

export async function downloadZip() {
  if (!(await loadZipLibrary())) {
    el.acquireStatus.textContent = "ZIP ライブラリを読み込めない";
    return;
  }
  if (!state.acquired.length) return;
  const zip = new JSZip();
  let done = 0;
  for (const item of state.acquired) {
    const name = String(item.seq).padStart(4, "0") + ".jpg";
    try {
      const response = await fetch("/r2/" + item.r2_key);
      if (!response.ok) continue;
      zip.file(name, await response.blob());
    } catch (_err) {
      continue;
    }
    done += 1;
    el.acquireStatus.textContent = "ZIP 作成中 " + done + " / " + state.acquired.length;
  }
  const blob = await zip.generateAsync({ type: "blob" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = (state.run || "images") + ".zip";
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
  el.acquireStatus.textContent = "ZIP ダウンロード完了（" + done + " 枚）";
}

export function renderAcquireCountdown() {
  if (!state.ghStartedAt || cancelling) return;
  const elapsed = Math.max(0, (Date.now() - state.ghStartedAt) / 1000);
  const remaining = Math.max(0, state.ghEstimateSec - elapsed);
  const timing =
    remaining > 0 ? " ・ 残り約 " + formatDuration(remaining) : " ・ まもなく完了";
  el.acquireStatus.textContent = "起動中" + timing;
}

export async function acquireViaGithub() {
  const plan = state.lastPlan;
  if (!plan) return;
  if (!window.confirm("ストリートビューのパノラマ画像を取得します。")) {
    return;
  }
  cancelling = false;
  pendingCancel = false;
  el.acquire.disabled = true;
  el.acquireGh.disabled = true;
  state.busy = true;
  updatePlanAvailability();
  showCancel(true);
  el.acquireStatus.textContent = "GitHub Actions を起動中…";

  const okCount = (plan.samples || []).filter(function (s) {
    return s.status === "ok";
  }).length;
  const body = planRequestBody();
  body.shard_count = okCount > 8 ? 4 : 1;
  body.with_audit = auditWanted();
  if (body.with_audit) {
    body.samples = (plan.samples || [])
      .filter(function (sample) {
        return sample.pano_id;
      })
      .map(function (sample) {
        return {
          seq: sample.seq,
          pano_id: sample.pano_id,
          heading_deg: sample.heading_deg,
          lat: sample.lat,
          lng: sample.lng,
        };
      });
  }

  let start;
  try {
    start = await postRun(body);
  } catch (err) {
    el.acquireStatus.textContent = "起動失敗: " + String(err.message || err);
    el.acquire.disabled = false;
    el.acquireGh.disabled = false;
    state.busy = false;
    showCancel(false);
    updatePlanAvailability();
    return;
  }

  state.run = start.run_id;
  if (pendingCancel) {
    // 起動応答を待つ間に中止が押された。run_id が決まった時点で送る。
    pendingCancel = false;
    beginCancelRetries();
  }
  state.auditStarted = Boolean(start.audit_started);
  state.acquired = [];
  state.ghStartedAt = Date.now();
  state.ghEstimateSec = estimateGitHubSeconds(okCount, body.shard_count || 1);
  el.acquireResults.innerHTML = "";
  el.downloadZip.disabled = true;

  const ticker = setInterval(renderAcquireCountdown, 1000);
  renderAcquireCountdown();
  const deadline = Date.now() + 20 * 60 * 1000;
  while (Date.now() < deadline) {
    await new Promise(function (resolve) {
      setTimeout(resolve, 5000);
    });
    let status;
    try {
      status = await getRunStatus(state.run);
    } catch (err) {
      el.acquireStatus.textContent = "状態取得失敗: " + String(err.message || err);
      continue;
    }
    if (status.created_at) {
      const created = Date.parse(status.created_at);
      if (Number.isFinite(created) && created < state.ghStartedAt) {
        state.ghStartedAt = created;
      }
    }
    if (status.status !== "completed") renderAcquireCountdown();
    if (status.status === "completed") {
      clearInterval(ticker);
      if (status.conclusion !== "success") {
        el.acquireStatus.textContent =
          status.conclusion === "cancelled"
            ? "中止しました"
            : "GitHub Actions 失敗（" + (status.html_url || "ログを確認") + "）";
        el.acquire.disabled = false;
        el.acquireGh.disabled = false;
        state.busy = false;
        showCancel(false);
        updatePlanAvailability();
        return;
      }
      try {
        await loadRun(state.run, "GitHub 完了");
      } catch (err) {
        el.acquireStatus.textContent = "結果取得失敗: " + String(err.message || err);
      }
      el.acquire.disabled = false;
      el.acquireGh.disabled = false;
      state.busy = false;
      showCancel(false);
      updatePlanAvailability();
      return;
    }
  }
  clearInterval(ticker);
  el.acquireStatus.textContent = "タイムアウト（" + state.run + "）";
  el.acquire.disabled = false;
  el.acquireGh.disabled = false;
  state.busy = false;
  showCancel(false);
  updatePlanAvailability();
}

export function cancelAcquire() {
  if ((!state.busy && !state.run) || cancelling || pendingCancel) return;
  cancelling = true;
  pendingCancel = true;
  el.acquireCancel.disabled = true;
  el.acquireStatus.textContent = "中止しています…";
  if (!state.run) {
    // まだ起動応答が返っていない。run_id が決まったら acquireViaGithub 側で送る。
    return;
  }
  pendingCancel = false;
  beginCancelRetries();
}
