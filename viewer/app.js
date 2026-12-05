/* ルート計画 UI（Pages / ローカル FastAPI 共通）。
 * 画像は表示しない。計画の見積と形状だけ。
 * 地図クリックで開始・経由地・終点を指定できる。
 */
import { publishWithRetry } from "./lib/publish.js";

"use strict";

// 画像取得は Pages Functions（R2 binding + server key）がある環境だけ。
const ACQUIRE_ENABLED = /(^|\.)pages\.dev$/.test(window.location.hostname);

const state = {
  map: null,
  planLayer: null,
  pickLayer: null,
  pickTarget: null,
  pickButton: null,
  lastPlan: null,
  lastEstimate: null,
  imageParams: null,
  run: null,
  audit: null,
  auditStarted: false,
  acquireComplete: false,
  busy: false,
  acquired: [],
  ghStartedAt: null,
  ghEstimateSec: null,
};

const el = {
  origin: document.getElementById("origin"),
  destination: document.getElementById("destination"),
  mode: document.getElementById("mode"),
  targetImages: document.getElementById("target-images"),
  intervalM: document.getElementById("interval-m"),
  waypointRows: document.getElementById("waypoint-rows"),
  addWaypoint: document.getElementById("add-waypoint"),
  planButton: document.getElementById("plan"),
  planError: document.getElementById("plan-error"),
  planResult: document.getElementById("plan-result"),
  pickOrigin: document.getElementById("pick-origin"),
  pickWaypoint: document.getElementById("pick-waypoint"),
  pickDestination: document.getElementById("pick-destination"),
  pickHint: document.getElementById("pick-hint"),
  densityMode: Array.from(document.querySelectorAll('input[name="density-mode"]')),
  acquireBox: document.getElementById("acquire-box"),
  acquire: document.getElementById("acquire"),
  acquireGh: document.getElementById("acquire-gh"),
  auditAuto: document.getElementById("audit-auto"),
  acquireStatus: document.getElementById("acquire-status"),
  acquireCancel: document.getElementById("acquire-cancel"),
  acquireResults: document.getElementById("acquire-results"),
  acquireWidthSummary: document.getElementById("acquire-width-summary"),
  downloadZip: document.getElementById("download-zip"),
};

function num(value, unit) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  return (Number.isInteger(n) ? String(n) : n.toFixed(1)) + (unit || "");
}

function parsePlace(value) {
  const raw = String(value || "").trim();
  if (!raw) return null;
  const match = raw.match(/^(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)$/);
  if (match) {
    return { lat: Number(match[1]), lng: Number(match[2]) };
  }
  return { address: raw };
}

// ---------------------------------------------------------------- 地図

function initMap() {
  if (!window.L) {
    el.pickHint.textContent = "地図ライブラリを読み込めなかった（オフライン？）";
    return;
  }
  state.map = L.map(document.getElementById("map"), { scrollWheelZoom: true });
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution:
      '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(state.map);
  state.map.setView([35.72, 139.764], 14);
  state.planLayer = L.layerGroup().addTo(state.map);
  state.pickLayer = L.layerGroup().addTo(state.map);
  state.map.on("click", handleMapPick);
  renderPickedPoints();
}

function pointValue(latlng) {
  return latlng.lat.toFixed(6) + "," + latlng.lng.toFixed(6);
}

function renderPickedPoints() {
  if (!window.L || !state.pickLayer) return;
  state.pickLayer.clearLayers();

  function add(input, color, label) {
    const place = parsePlace(input && input.value);
    if (!place || place.lat === undefined) return;
    L.circleMarker([place.lat, place.lng], {
      radius: 6,
      color: color,
      fillColor: color,
      fillOpacity: 0.9,
    })
      .bindTooltip(label)
      .addTo(state.pickLayer);
  }

  add(el.origin, "#188038", "0000");
  add(el.destination, "#d93025", "終点");
  Array.from(el.waypointRows.querySelectorAll("input")).forEach(function (input, i) {
    add(input, "#1a73e8", "経由 " + (i + 1));
  });
}

function clearPick() {
  state.pickTarget = null;
  if (state.pickButton) state.pickButton.classList.remove("active");
  state.pickButton = null;
  if (state.map) state.map.getContainer().classList.remove("picking");
  el.pickHint.textContent = "";
}

function armPick(target, button) {
  if (!state.map) {
    el.pickHint.textContent = "地図がまだ使えない（読み込み待ち/オフライン）";
    return;
  }
  clearPick();
  state.pickTarget = target;
  state.pickButton = button;
  button.classList.add("active");
  state.map.getContainer().classList.add("picking");
  el.pickHint.textContent = "地図をクリックして指定";
}

function setPickedValue(input, value) {
  input.value = value;
  // 直接代入では input イベントが飛ばず、計画ボタンの有効化が走らない。
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function handleMapPick(event) {
  if (!state.pickTarget) return;
  const value = pointValue(event.latlng);
  const target = state.pickTarget;
  if (target.kind === "origin") {
    setPickedValue(el.origin, value);
  } else if (target.kind === "destination") {
    setPickedValue(el.destination, value);
  } else if (target.kind === "waypoint" && target.input) {
    setPickedValue(target.input, value);
  }
  clearPick();
  renderPickedPoints();
  updatePlanAvailability();
}

// ---------------------------------------------------------------- 経由地

function addWaypointRow(value) {
  if (el.waypointRows.children.length >= 5) return;
  const row = document.createElement("div");
  row.className = "waypoint-row";
  const input = document.createElement("input");
  input.type = "text";
  input.placeholder = "経由地（住所 or 緯度,経度）";
  input.value = value || "";
  input.addEventListener("input", renderPickedPoints);
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "ghost";
  remove.textContent = "削除";
  remove.addEventListener("click", function () {
    row.remove();
    renderPickedPoints();
  });
  row.appendChild(input);
  row.appendChild(remove);
  el.waypointRows.appendChild(row);
}

function waypointValues() {
  return Array.from(el.waypointRows.querySelectorAll("input"))
    .map(function (input) {
      return parsePlace(input.value);
    })
    .filter(Boolean);
}

// ---------------------------------------------------------------- 指定方法

function currentDensityMode() {
  const checked = el.densityMode.find(function (input) {
    return input.checked;
  });
  return checked ? checked.value : "count";
}

function syncDensityInputs() {
  const countMode = currentDensityMode() === "count";
  el.targetImages.disabled = !countMode;
  el.intervalM.disabled = countMode;
}

// ---------------------------------------------------------------- 計画

function renderPlanResult(plan, estimate) {
  const route = plan.route || {};
  const counts = (estimate.plan && estimate.plan.counts_by_status) || {};
  const holes = estimate.holes || [];
  const failed = counts.failed || 0;
  const rows = [];
  // 正常時は内訳を出さない。穴・重複・失敗があるときだけ理由を見せる。
  if ((counts.hole || 0) > 0 || (counts.duplicate || 0) > 0 || failed > 0) {
    rows.push([
      "内訳",
      "ok=" +
        (counts.ok || 0) +
        " / hole=" +
        (counts.hole || 0) +
        " / duplicate=" +
        (counts.duplicate || 0),
    ]);
  }
  if (holes.length > 0) {
    rows.push(["穴", num(holes.length, " 箇所")]);
  }

  el.planResult.innerHTML = "";
  const summary = document.createElement("p");
  summary.className = "plan-summary";
  summary.textContent =
    "撮像点 " +
    num(plan.estimated_images, " 枚") +
    " ・ 距離 " +
    num(route.total_distance_m, " m");
  el.planResult.appendChild(summary);
  const dl = document.createElement("dl");
  rows.forEach(function (pair) {
    const dt = document.createElement("dt");
    dt.textContent = pair[0];
    const dd = document.createElement("dd");
    dd.textContent = pair[1];
    dl.appendChild(dt);
    dl.appendChild(dd);
  });
  if (rows.length) el.planResult.appendChild(dl);

  // 内部制約の露出と常時出る定型文は捨てる。人間に見せる意味がある警告だけ残す。
  const warnings = (estimate.warnings || []).filter(function (warning) {
    const text = String(warning);
    return (
      !/trafficModel/.test(text) &&
      !/予算残/.test(text) &&
      !/同じパノラマの重複/.test(text)
    );
  });
  if (warnings.length) {
    const ul = document.createElement("ul");
    warnings.slice(0, 6).forEach(function (warning) {
      const li = document.createElement("li");
      li.textContent = String(warning);
      ul.appendChild(li);
    });
    el.planResult.appendChild(ul);
  }
  el.planResult.hidden = false;

  state.lastPlan = plan;
  state.lastEstimate = estimate;
  state.acquired = [];
  el.acquireResults.innerHTML = "";
  el.downloadZip.disabled = true;
  const ok = (plan.samples || []).filter(function (s) {
    return s.status === "ok";
  });
  el.acquireStatus.textContent = ok.length + " 枚";
  el.acquireBox.hidden = !ACQUIRE_ENABLED || ok.length === 0;
  el.acquire.disabled = false;
  el.acquireGh.disabled = false;
}

function drawPlan(plan) {
  if (!window.L || !state.map || !state.planLayer) return;
  state.planLayer.clearLayers();
  // 計画後は撮像点ラベル（0000...）に統一する。ピンの「開始/終点」は消す。
  if (state.pickLayer) state.pickLayer.clearLayers();

  const legs = (plan.route && plan.route.legs) || [];
  let latlngs = [];
  legs.forEach(function (leg) {
    (leg.points || []).forEach(function (p) {
      if (Array.isArray(p) && p.length >= 2) latlngs.push([p[0], p[1]]);
    });
  });
  if (latlngs.length >= 2) {
    L.polyline(latlngs, { color: "#f9ab00", weight: 4, dashArray: "6 4" }).addTo(
      state.planLayer
    );
  }

  const samples = (plan.samples || []).filter(function (sample) {
    return sample.lat !== null && sample.lng !== null;
  });
  samples.forEach(function (sample) {
    const color =
      sample.status === "ok"
        ? "#188038"
        : sample.status === "hole"
        ? "#d93025"
        : "#9aa0a6";
    const label = String(sample.seq).padStart(4, "0");
    L.circleMarker([sample.lat, sample.lng], {
      radius: 5,
      color: color,
      fillColor: color,
      fillOpacity: 0.85,
    })
      .bindTooltip(label + " / " + sample.status, { direction: "top" })
      .addTo(state.planLayer);
  });

  if (latlngs.length) {
    state.map.fitBounds(L.latLngBounds(latlngs), { padding: [20, 20] });
  }
}

function newRunId() {
  const stamp = new Date()
    .toISOString()
    .replace(/[-:]/g, "")
    .replace(/\..+$/, "Z");
  return "web-" + stamp;
}

function sampleBySeq(plan, seq) {
  return (plan.samples || []).find(function (s) {
    return s.seq === seq;
  });
}

const WIDTH_CAUTION_M = 4.0; // 2t(1.94m)+余裕。これ未満は目視確認。

async function loadAudit(run) {
  try {
    const response = await fetch(
      "/r2/runs/" + encodeURIComponent(run) + "/road_audit.json",
      { cache: "no-store" }
    );
    if (!response.ok) return null;
    const payload = await response.json();
    const map = {};
    (payload.items || []).forEach(function (item) {
      const width = item.width || {};
      if (width.width_m == null) return;
      map[item.seq] = {
        width_m: Number(width.width_m),
        raw_m: width.raw_width_m == null ? null : Number(width.raw_width_m),
        confidence: width.confidence == null ? null : Number(width.confidence),
      };
    });
    return map;
  } catch (err) {
    return null;
  }
}

function widthRow(audit) {
  const row = document.createElement("div");
  row.className = "width-row";
  const label = document.createElement("span");
  label.className = "width-label";
  label.textContent = audit.width_m.toFixed(1) + "m";
  label.title = "推定幅（狭道は ±1.2m）";
  row.appendChild(label);
  if (audit.width_m < WIDTH_CAUTION_M) {
    const warn = document.createElement("span");
    warn.className = "width-warn";
    warn.textContent = "要目視";
    row.appendChild(warn);
  }
  return row;
}

function updatePlanAvailability() {
  const ready =
    el.origin.value.trim().length > 0 && el.destination.value.trim().length > 0;
  if (!el.planButton.textContent.includes("計画中")) {
    el.planButton.disabled = !ready || state.busy;
  }
}

function updateWidthSummary() {
  const box = el.acquireWidthSummary;
  if (!box) return;
  if (!state.audit) {
    box.hidden = true;
    box.textContent = "";
    return;
  }
  const values = Object.keys(state.audit).map(function (key) {
    return state.audit[key].width_m;
  });
  if (!values.length) {
    box.hidden = true;
    return;
  }
  const narrow = values.filter(function (value) {
    return value < WIDTH_CAUTION_M;
  }).length;
  const min = Math.min.apply(null, values);
  box.hidden = false;
  box.className = narrow ? "width-summary warn" : "width-summary";
  box.textContent =
    "推定幅 " +
    min.toFixed(1) +
    "〜" +
    Math.max.apply(null, values).toFixed(1) +
    "m" +
    (narrow ? " ・ 4.0m 未満 " + narrow + " 枚（要目視確認）" : "");
}

function renderAcquired() {
  el.acquireResults.innerHTML = "";
  state.acquired.forEach(function (item) {
    const card = document.createElement("div");
    card.className = "acquire-card";
    const img = document.createElement("img");
    img.src = "/r2/" + item.r2_key;
    img.alt = "seq=" + item.seq;
    img.loading = "lazy";
    card.appendChild(img);
    const name = String(item.seq).padStart(4, "0") + ".jpg";
    const link = document.createElement("a");
    link.href = "/r2/" + item.r2_key + "?download=1";
    link.download = name;
    link.textContent = "DL " + name;
    card.appendChild(link);
    const audit = state.audit && state.audit[item.seq];
    if (audit) {
      card.appendChild(widthRow(audit));
      card.dataset.width = String(audit.width_m);
    } else if (state.audit) {
      const row = document.createElement("div");
      row.className = "width-row";
      const missing = document.createElement("span");
      missing.className = "width-label muted";
      missing.textContent = "—";
      missing.title = "道幅を計算できませんでした（パノラマ取得失敗など）";
      row.appendChild(missing);
      card.appendChild(row);
    }
    el.acquireResults.appendChild(card);
  });
  el.downloadZip.disabled = !state.acquireComplete;
  el.downloadZip.title = state.acquireComplete
    ? "全画像をZIPでまとめて保存"
    : "全画像がそろうと使える";
}

async function loadRun(run, note) {
  let manifestResponse = null;
  for (let attempt = 0; attempt < 4; attempt += 1) {
    manifestResponse = await fetch(
      "/r2/runs/" + encodeURIComponent(run) + "/manifest.json",
      { cache: "no-store" }
    );
    if (manifestResponse.ok) break;
    if (manifestResponse.status !== 404) break;
    await new Promise(function (resolve) {
      setTimeout(resolve, 2000);
    });
  }
  if (!manifestResponse || !manifestResponse.ok) {
    throw new Error("manifest HTTP " + (manifestResponse ? manifestResponse.status : "?"));
  }
  const manifest = await manifestResponse.json();
  state.run = run;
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
        pano_id: item.pano_id,
        heading_deg: item.heading_deg,
        lat: item.lat,
        lng: item.lng,
      };
    });
  state.audit = await loadAudit(run);
  const manifestTotal = (manifest.items || []).length;
  state.acquireComplete =
    state.acquired.length > 0 && state.acquired.length === manifestTotal;
  el.acquireBox.hidden = false;
  renderAcquired();
  updateWidthSummary();
  state.auditStarted = false;
  el.acquireStatus.textContent = "";
  if (state.auditStarted && auditWanted() && !state.audit) {
    pollAudit(state.run);
  } else {
    startAuditIfNeeded();
  }
}

let auditTimer = null;

function auditWanted() {
  return !!(el.auditAuto && el.auditAuto.classList.contains("on"));
}

function setAuditOn(on) {
  el.auditAuto.classList.toggle("on", Boolean(on));
  el.auditAuto.setAttribute("aria-pressed", on ? "true" : "false");
}

function startAuditIfNeeded() {
  if (!state.run || !state.acquired.length) return;
  if (state.audit || state.auditStarted) return;
  if (!auditWanted()) return;
  acquireAudit();
}

function pollAudit(run) {
  if (auditTimer) clearInterval(auditTimer);
  const started = Date.now();
  if (el.auditAuto) el.auditAuto.disabled = true;
  el.acquireStatus.textContent = "道幅を計算中（数分）…";
  auditTimer = setInterval(async function () {
    if (Date.now() - started > 20 * 60 * 1000) {
      clearInterval(auditTimer);
      auditTimer = null;
      if (el.auditAuto) el.auditAuto.disabled = false;
      el.acquireStatus.textContent = "道幅の計算がタイムアウト（画像は表示済み）";
      return;
    }
    const audit = await loadAudit(run);
    if (!audit) return;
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

async function acquireAudit() {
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
    const response = await fetch("/api/audit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ run: state.run, items: items }),
    });
    if (!response.ok) {
      const text = await response.text();
      throw new Error("HTTP " + response.status + ": " + text.slice(0, 120));
    }
    pollAudit(state.run);
  } catch (err) {
    state.auditStarted = false;
    el.acquireStatus.textContent = "道幅の計算を開始できません: " + String(err.message || err);
  }
}

async function publishManifest(plan, items) {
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

async function acquireImages() {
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
      const response = await fetch("/api/acquire", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          run: state.run,
          image_params: state.imageParams,
          items: chunk.map(function (s) {
            return {
              seq: s.seq,
              pano_id: s.pano_id,
              heading_deg: s.heading_deg,
            };
          }),
        }),
      });
      const data = await response.json().catch(function () {
        return null;
      });
      if (!response.ok) {
        throw new Error((data && data.detail) || "HTTP " + response.status);
      }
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

async function downloadZip() {
  if (!window.JSZip) {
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

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(seconds));
  const min = Math.floor(total / 60);
  const sec = total % 60;
  return min + ":" + String(sec).padStart(2, "0");
}

function estimateGitHubSeconds(okCount, shards) {
  // 実測: probe 6.5s/点、セットアップ約60s、plan/merge 約30s、画像GET/保存 約15s
  const perShard = Math.ceil(okCount / shards) * 6.5;
  return 60 + 20 + perShard + 15 + 15;
}

function planRequestBody() {
  return {
    origin: parsePlace(el.origin.value),
    destination: parsePlace(el.destination.value),
    waypoints: waypointValues(),
    mode: el.mode.value,
    provider: "google_static",
    density_mode: currentDensityMode(),
    target_images: Number(el.targetImages.value) || 20,
    interval_m: Number(el.intervalM.value) || 100,
  };
}

function renderAcquireCountdown() {
  if (!state.ghStartedAt) return;
  const elapsed = Math.max(0, (Date.now() - state.ghStartedAt) / 1000);
  const remaining = Math.max(0, state.ghEstimateSec - elapsed);
  const timing =
    remaining > 0 ? " ・ 残り約 " + formatDuration(remaining) : " ・ まもなく完了";
  el.acquireStatus.textContent = "起動中" + timing;
}

async function acquireViaGithub() {
  const plan = state.lastPlan;
  if (!plan) return;
  if (!window.confirm("GitHub Actions で google_web 取得を実行する。規約リスクあり。")) {
    return;
  }
  el.acquire.disabled = true;
  el.acquireGh.disabled = true;
  state.busy = true;
  updatePlanAvailability();
  el.acquireCancel.hidden = false;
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
    const response = await fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    start = await response.json().catch(function () {
      return null;
    });
    if (!response.ok) {
      throw new Error((start && start.detail) || "HTTP " + response.status);
    }
  } catch (err) {
    el.acquireStatus.textContent = "起動失敗: " + String(err.message || err);
    el.acquire.disabled = false;
    el.acquireGh.disabled = false;
    state.busy = false;
    el.acquireCancel.hidden = true;
    updatePlanAvailability();
    return;
  }

  state.run = start.run_id;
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
      const response = await fetch(
        "/api/run-status?id=" + encodeURIComponent(state.run)
      );
      status = await response.json();
      if (!response.ok) throw new Error(status.detail || "status HTTP " + response.status);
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
        el.acquireCancel.hidden = true;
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
      el.acquireCancel.hidden = true;
      updatePlanAvailability();
      return;
    }
  }
  clearInterval(ticker);
  el.acquireStatus.textContent = "タイムアウト（" + state.run + "）";
  el.acquire.disabled = false;
  el.acquireGh.disabled = false;
  state.busy = false;
  el.acquireCancel.hidden = true;
  updatePlanAvailability();
}

async function cancelAcquire() {
  if (!state.run) return;
  el.acquireCancel.disabled = true;
  el.acquireStatus.textContent = "中止しています…";
  try {
    const response = await fetch("/api/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ run: state.run }),
    });
    if (!response.ok) {
      const text = await response.text();
      throw new Error("HTTP " + response.status + ": " + text.slice(0, 120));
    }
    // queued 中はキャンセルが無視されることがある。開始後に一度だけ再送する。
    setTimeout(function () {
      if (!state.busy) return;
      fetch("/api/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run: state.run }),
      }).catch(function () {});
    }, 8000);
  } catch (err) {
    el.acquireStatus.textContent = "中止できません: " + String(err.message || err);
  } finally {
    el.acquireCancel.disabled = false;
  }
}

async function submitPlan() {
  el.planError.hidden = true;
  el.planResult.hidden = true;

  const origin = parsePlace(el.origin.value);
  const destination = parsePlace(el.destination.value);
  if (!origin || !destination) {
    el.planError.textContent = "開始と終点を入れてください（住所 or 緯度,経度）";
    el.planError.hidden = false;
    return;
  }

  const body = {
    origin: origin,
    destination: destination,
    waypoints: waypointValues(),
    mode: el.mode.value,
    provider: "google_static",
    density_mode: currentDensityMode(),
    target_images: Number(el.targetImages.value) || 20,
    interval_m: Number(el.intervalM.value) || 100,
  };

  el.planButton.disabled = true;
  el.planButton.textContent = "計画中…";
  try {
    const response = await fetch("/api/plan", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body),
    });
    const data = await response.json().catch(function () {
      return null;
    });
    if (!response.ok) {
      const detail = (data && data.detail) || "HTTP " + response.status;
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    state.imageParams = data.image_params || null;
    renderPlanResult(data.plan, data.estimate);
    drawPlan(data.plan);
  } catch (err) {
    el.planError.textContent = String(err.message || err);
    el.planError.hidden = false;
  } finally {
    el.planButton.textContent = "計画";
    updatePlanAvailability();
  }
}

// ---------------------------------------------------------------- events

el.addWaypoint.addEventListener("click", function () {
  addWaypointRow("");
});
el.origin.addEventListener("input", updatePlanAvailability);
el.destination.addEventListener("input", updatePlanAvailability);
updatePlanAvailability();
el.planButton.addEventListener("click", submitPlan);
el.origin.addEventListener("input", renderPickedPoints);
el.destination.addEventListener("input", renderPickedPoints);
el.densityMode.forEach(function (input) {
  input.addEventListener("change", syncDensityInputs);
});
syncDensityInputs();

el.pickOrigin.addEventListener("click", function () {
  armPick({ kind: "origin" }, el.pickOrigin);
});
el.pickDestination.addEventListener("click", function () {
  armPick({ kind: "destination" }, el.pickDestination);
});
el.acquire.addEventListener("click", acquireImages);
el.acquireGh.addEventListener("click", acquireViaGithub);
el.auditAuto.addEventListener("click", function () {
  const next = !auditWanted();
  setAuditOn(next);
  localStorage.setItem("auditAuto", next ? "1" : "0");
  if (next) startAuditIfNeeded();
});
el.downloadZip.addEventListener("click", downloadZip);
el.acquireCancel.addEventListener("click", cancelAcquire);
el.pickWaypoint.addEventListener("click", function () {
  if (el.waypointRows.children.length >= 5) {
    el.pickHint.textContent = "経由地は最大 5 件";
    return;
  }
  addWaypointRow("");
  const row = el.waypointRows.lastElementChild;
  const input = row && row.querySelector("input");
  if (input) armPick({ kind: "waypoint", input: input }, el.pickWaypoint);
});

initMap();

// 選択状態を復元（既定オン）
const savedAudit = localStorage.getItem("auditAuto");
setAuditOn(savedAudit === null ? true : savedAudit === "1");

// 既存の取得結果を開く（?run=gh-...）。道幅の audit も一緒に読む。
const initialRun = new URLSearchParams(location.search).get("run");
if (initialRun) {
  loadRun(initialRun, "既存の取得結果").catch(function (err) {
    el.acquireStatus.textContent = "結果取得失敗: " + String(err.message || err);
  });
}
