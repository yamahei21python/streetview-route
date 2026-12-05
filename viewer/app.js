/* ルート計画 UI（Pages / ローカル FastAPI 共通）。
 * 画像は表示しない。計画の見積と形状だけ。
 * 地図クリックで開始・経由地・終点を指定できる。
 */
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
  run: null,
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
  acquireStatus: document.getElementById("acquire-status"),
  acquireResults: document.getElementById("acquire-results"),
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

function handleMapPick(event) {
  if (!state.pickTarget) return;
  const value = pointValue(event.latlng);
  const target = state.pickTarget;
  if (target.kind === "origin") {
    el.origin.value = value;
  } else if (target.kind === "destination") {
    el.destination.value = value;
  } else if (target.kind === "waypoint" && target.input) {
    target.input.value = value;
  }
  clearPick();
  renderPickedPoints();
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

function effectiveInterval(plan) {
  const distances = (plan.samples || [])
    .filter(function (s) {
      return s.kind === "interval";
    })
    .map(function (s) {
      return Number(s.distance_m);
    })
    .sort(function (a, b) {
      return a - b;
    });
  if (distances.length < 2) return null;
  const gaps = [];
  for (let i = 1; i < distances.length; i += 1) {
    const gap = distances[i] - distances[i - 1];
    if (gap > 0) gaps.push(gap);
  }
  if (!gaps.length) return null;
  gaps.sort(function (a, b) {
    return a - b;
  });
  return gaps[Math.floor(gaps.length / 2)];
}

// ---------------------------------------------------------------- 計画

function renderPlanResult(plan, estimate) {
  const route = plan.route || {};
  const counts = (estimate.plan && estimate.plan.counts_by_status) || {};
  const cost = (estimate.cost_estimate_usd || {}).this_plan_usd || {};
  const holes = estimate.holes || [];
  const effective = effectiveInterval(plan);
  const requested =
    currentDensityMode() === "count" ? Number(el.targetImages.value) : null;
  const rows = [
    ["実効間隔", effective === null ? "-" : num(effective, " m")],
    ["要求枚数", requested === null ? "間隔指定" : num(requested, " 枚")],
    ["撮像点（重複除く）", num(plan.estimated_images, " 枚")],
    ["全サンプル", num((plan.samples || []).length, " 点")],
    ["距離", num(route.total_distance_m, " m")],
    ["画像", "$" + Number(cost.image || 0).toFixed(4)],
    ["ルート", "$" + Number(cost.route_call || 0).toFixed(4)],
    ["合計", "$" + Number(cost.total || 0).toFixed(4)],
    [
      "内訳",
      "ok=" +
        (counts.ok || 0) +
        " / hole=" +
        (counts.hole || 0) +
        " / duplicate=" +
        (counts.duplicate || 0),
    ],
    ["穴", num(holes.length, " 箇所")],
  ];

  el.planResult.innerHTML = "";
  const dl = document.createElement("dl");
  rows.forEach(function (pair) {
    const dt = document.createElement("dt");
    dt.textContent = pair[0];
    const dd = document.createElement("dd");
    dd.textContent = pair[1];
    dl.appendChild(dt);
    dl.appendChild(dd);
  });
  el.planResult.appendChild(dl);

  const warnings = (estimate.warnings || []).slice();
  if (requested !== null && plan.estimated_images < requested) {
    warnings.unshift(
      "要求 " +
        requested +
        " 枚に対し " +
        plan.estimated_images +
        " 枚（重複 " +
        (counts.duplicate || 0) +
        " / 予算上限・pano 密度）"
    );
  }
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
  el.downloadZip.hidden = true;
  const ok = (plan.samples || []).filter(function (s) {
    return s.status === "ok";
  });
  const unit = Number(
    ((estimate.cost_estimate_usd || {}).unit_usd || {}).image || 0.007
  );
  const acquireCost = ok.length * unit;
  el.acquireStatus.textContent =
    ok.length +
    " 枚 / 約 $" +
    acquireCost.toFixed(3) +
    "（$" +
    unit.toFixed(3) +
    "/枚）";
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
  samples.forEach(function (sample, position) {
    const color =
      sample.status === "ok"
        ? "#188038"
        : sample.status === "hole"
        ? "#d93025"
        : "#9aa0a6";
    const label = String(sample.seq).padStart(4, "0");
    const isEdge = position === 0 || position === samples.length - 1;
    L.circleMarker([sample.lat, sample.lng], {
      radius: 5,
      color: color,
      fillColor: color,
      fillOpacity: 0.85,
    })
      .bindTooltip(label + " / " + sample.status, {
        permanent: isEdge,
        direction: "top",
      })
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
    el.acquireResults.appendChild(card);
  });
  el.downloadZip.hidden = state.acquired.length === 0;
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
  const unit = Number(
    ((state.lastEstimate.cost_estimate_usd || {}).unit_usd || {}).image || 0.007
  );
  const totalCost = ok.length * unit;
  if (
    !window.confirm(
      ok.length +
        " 枚を取得する（約 $" +
        totalCost.toFixed(3) +
        "）。\nGoogle Static API の実課金が発生する。"
    )
  ) {
    return;
  }

  state.run = newRunId();
  state.acquired = [];
  el.acquire.disabled = true;
  el.acquireResults.innerHTML = "";
  el.downloadZip.hidden = true;

  const chunkSize = 20;
  let done = 0;
  let failed = 0;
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
    try {
      await fetch("/api/publish", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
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
        }),
      });
    } catch (_err) {
      // manifest が書けなくても画像は R2 にある。状態表示だけ続ける。
    }
  }

  el.acquire.disabled = false;
  el.acquireStatus.textContent =
    "完了 " +
    state.acquired.length +
    " 枚 / 失敗 " +
    failed +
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

async function acquireViaGithub() {
  const plan = state.lastPlan;
  if (!plan) return;
  if (!window.confirm("GitHub Actions で google_web 取得を実行する（computeRoutes $0.005 / 画像は無料）。規約リスクあり。")) {
    return;
  }
  el.acquire.disabled = true;
  el.acquireGh.disabled = true;
  el.acquireStatus.textContent = "GitHub Actions を起動中…";

  const okCount = (plan.samples || []).filter(function (s) {
    return s.status === "ok";
  }).length;
  const body = planRequestBody();
  body.shard_count = okCount > 8 ? 4 : 1;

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
    return;
  }

  state.run = start.run_id;
  state.acquired = [];
  state.ghStartedAt = Date.now();
  state.ghEstimateSec = estimateGitHubSeconds(okCount, body.shard_count || 1);
  el.acquireResults.innerHTML = "";
  el.downloadZip.hidden = true;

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
    const elapsed = Math.max(0, (Date.now() - state.ghStartedAt) / 1000);
    const remaining = Math.max(0, state.ghEstimateSec - elapsed);
    const timing =
      status.status === "completed"
        ? ""
        : remaining > 0
        ? " ・ 残り約 " + formatDuration(remaining)
        : " ・ まもなく完了";
    el.acquireStatus.textContent =
      "GitHub: " +
      status.status +
      (status.conclusion ? " / " + status.conclusion : "") +
      timing;
    if (status.status === "completed") {
      if (status.conclusion !== "success") {
        el.acquireStatus.textContent =
          "GitHub Actions 失敗（" + (status.html_url || "ログを確認") + "）";
        el.acquire.disabled = false;
        el.acquireGh.disabled = false;
        return;
      }
      try {
        const manifestResponse = await fetch(
          "/r2/runs/" + encodeURIComponent(state.run) + "/manifest.json"
        );
        if (!manifestResponse.ok) throw new Error("manifest HTTP " + manifestResponse.status);
        const manifest = await manifestResponse.json();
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
            };
          });
        renderAcquired();
        el.acquireStatus.textContent =
          "GitHub 完了 " + state.acquired.length + " 枚（" + state.run + "）";
      } catch (err) {
        el.acquireStatus.textContent = "結果取得失敗: " + String(err.message || err);
      }
      el.acquire.disabled = false;
      el.acquireGh.disabled = false;
      return;
    }
  }
  el.acquireStatus.textContent = "タイムアウト（" + state.run + "）";
  el.acquire.disabled = false;
  el.acquireGh.disabled = false;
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
    renderPlanResult(data.plan, data.estimate);
    drawPlan(data.plan);
  } catch (err) {
    el.planError.textContent = String(err.message || err);
    el.planError.hidden = false;
  } finally {
    el.planButton.disabled = false;
    el.planButton.textContent = "計画（見積）";
  }
}

// ---------------------------------------------------------------- events

el.addWaypoint.addEventListener("click", function () {
  addWaypointRow("");
});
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
el.downloadZip.addEventListener("click", downloadZip);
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
