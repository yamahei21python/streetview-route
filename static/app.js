/* M2 UI。ビルド無しの vanilla JS。
 * 地図は「地図を開く」を押したときだけ Maps JS を読み込む（自動ロード禁止）。
 * 画像は取得しない。API が返す plan / estimate を描画するだけ。
 */
"use strict";

const state = {
  mapKey: null,
  maxWaypoints: 5,
  map: null,
  mapsLoading: false,
  points: [], // {lat, lng}
  pointMarkers: [],
  sampleMarkers: new Map(), // seq -> marker
  polyline: null,
  plan: null,
  estimate: null,
  excluded: new Set(),
  estimateRequestId: 0,
};

const el = {
  loadMap: document.getElementById("load-map"),
  mapPlaceholder: document.getElementById("map-placeholder"),
  mapKeyNote: document.getElementById("map-key-note"),
  messages: document.getElementById("messages"),
  mode: document.getElementById("mode"),
  target: document.getElementById("target-images"),
  interval: document.getElementById("interval-m"),
  provider: document.getElementById("provider"),
  plan: document.getElementById("plan"),
  undo: document.getElementById("undo"),
  reset: document.getElementById("reset"),
  points: document.getElementById("points"),
  estimateKv: document.getElementById("estimate-kv"),
  warnings: document.getElementById("warnings"),
  estimateNote: document.getElementById("estimate-note"),
  samples: document.getElementById("samples"),
};

const PROVIDER_LABELS = {
  google_static: "Google Static（$0.007/枚）",
  google_web: "Google Web（無料・ブラウザ）",
  mapillary: "Mapillary（無料）",
};

function message(text, kind) {
  el.messages.textContent = text || "";
  el.messages.className = kind === "error" ? "error" : "info";
}

function num(value, unit) {
  if (value === null || value === undefined) return "不明";
  const n = Number(value);
  if (!Number.isFinite(n)) return "不明";
  const text = Number.isInteger(n) ? String(n) : n.toFixed(1);
  return unit ? text + unit : text;
}

function money(value) {
  if (value === null || value === undefined) return "単価不明";
  return "$" + Number(value).toFixed(4);
}

async function getJson(url) {
  const response = await fetch(url, { headers: { Accept: "application/json" } });
  let data = null;
  try {
    data = await response.json();
  } catch (_err) {
    data = null;
  }
  if (!response.ok) {
    const detail = data && data.detail ? data.detail : "HTTP " + response.status;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body),
  });
  let data = null;
  try {
    data = await response.json();
  } catch (_err) {
    data = null;
  }
  if (!response.ok) {
    const detail = data && data.detail ? data.detail : "HTTP " + response.status;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

/* ------------------------------------------------------------ 地点選択 */

function roleFor(index) {
  if (index === 0) return "開始";
  if (index === state.points.length - 1) return "終点";
  return "経由" + index;
}

function refreshPointUi() {
  el.points.innerHTML = "";
  state.points.forEach(function (point, index) {
    const li = document.createElement("li");
    const role = document.createElement("span");
    role.className = "role";
    role.textContent = roleFor(index);
    li.appendChild(role);
    li.appendChild(
      document.createTextNode(
        Number(point.lat).toFixed(6) + ", " + Number(point.lng).toFixed(6)
      )
    );
    el.points.appendChild(li);
  });
  const limit = state.maxWaypoints + 2;
  el.plan.disabled = state.points.length < 2;
  el.undo.disabled = state.points.length === 0;
  if (state.points.length >= limit) {
    message("地点は最大 " + limit + " 点（経由 " + state.maxWaypoints + "）。", "info");
  }
}

function drawPointMarkers() {
  state.pointMarkers.forEach(function (marker) {
    marker.setMap(null);
  });
  state.pointMarkers = [];
  if (!state.map) return;
  state.points.forEach(function (point, index) {
    const marker = new google.maps.Marker({
      position: { lat: point.lat, lng: point.lng },
      map: state.map,
      label: String(index + 1),
      title: roleFor(index),
    });
    state.pointMarkers.push(marker);
  });
}

function onMapClick(event) {
  const limit = state.maxWaypoints + 2;
  if (state.points.length >= limit) {
    message("地点は最大 " + limit + " 点（経由 " + state.maxWaypoints + "）。", "info");
    return;
  }
  state.points.push({ lat: event.latLng.lat(), lng: event.latLng.lng() });
  drawPointMarkers();
  refreshPointUi();
  message("地点を追加: " + state.points.length + " 点目", "info");
}

/* ------------------------------------------------------------ Map 初期化 */

function loadMapsScript() {
  return new Promise(function (resolve, reject) {
    if (window.google && window.google.maps) {
      resolve();
      return;
    }
    window.__svrInitMap = function () {
      resolve();
    };
    const script = document.createElement("script");
    script.src =
      "https://maps.googleapis.com/maps/api/js?key=" +
      encodeURIComponent(state.mapKey) +
      "&callback=__svrInitMap&loading=async&language=ja&region=JP";
    script.async = true;
    script.onerror = function () {
      reject(new Error("Maps JavaScript API を読み込めない（key/referrer 制限を確認）"));
    };
    document.head.appendChild(script);
  });
}

async function openMap() {
  if (!state.mapKey) {
    message("SVR_BROWSER_KEY 未設定（地図のみ無効）", "error");
    return;
  }
  if (state.mapsLoading) return;
  state.mapsLoading = true;
  el.loadMap.disabled = true;
  message("地図を読み込み中…（Map Load が 1 回発生）", "info");
  try {
    await loadMapsScript();
    state.map = new google.maps.Map(document.getElementById("map"), {
      center: { lat: 35.7126, lng: 139.7668 },
      zoom: 13,
      mapTypeControl: false,
      streetViewControl: false,
      fullscreenControl: false,
    });
    state.map.addListener("click", onMapClick);
    el.mapPlaceholder.style.display = "none";
    drawPointMarkers();
    message("地図を開いた。開始 → 経由地 → 終点 の順にクリック。", "info");
  } catch (err) {
    el.loadMap.disabled = false;
    message(err.message || String(err), "error");
  } finally {
    state.mapsLoading = false;
  }
}

/* ------------------------------------------------------------ 描画 */

function sampleColor(status, excluded) {
  if (excluded) return "#80868b";
  if (status === "ok") return "#137333";
  if (status === "hole") return "#c5221f";
  if (status === "duplicate") return "#80868b";
  return "#5e5e5e";
}

function clearPlanLayers() {
  if (state.polyline) {
    state.polyline.setMap(null);
    state.polyline = null;
  }
  state.sampleMarkers.forEach(function (marker) {
    marker.setMap(null);
  });
  state.sampleMarkers.clear();
}

function drawPlan(plan) {
  if (!state.map) return;
  clearPlanLayers();
  const path = [];
  const bounds = new google.maps.LatLngBounds();
  (plan.route.legs || []).forEach(function (leg) {
    (leg.points || []).forEach(function (pair) {
      const latlng = { lat: pair[0], lng: pair[1] };
      path.push(latlng);
      bounds.extend(latlng);
    });
  });
  if (path.length > 1) {
    state.polyline = new google.maps.Polyline({
      path: path,
      map: state.map,
      strokeColor: "#1a73e8",
      strokeOpacity: 0.9,
      strokeWeight: 5,
    });
    state.map.fitBounds(bounds, 40);
  }
  (plan.samples || []).forEach(function (sample) {
    const excluded = state.excluded.has(sample.seq);
    const marker = new google.maps.Marker({
      position: { lat: sample.lat, lng: sample.lng },
      map: state.map,
      title:
        "seq=" +
        sample.seq +
        " " +
        (excluded ? "excluded" : sample.status) +
        " " +
        sample.distance_m.toFixed(0) +
        "m",
      icon: {
        path: google.maps.SymbolPath.CIRCLE,
        scale: sample.kind === "maneuver" ? 5 : 4,
        fillColor: sampleColor(sample.status, excluded),
        fillOpacity: 0.95,
        strokeColor: "#ffffff",
        strokeWeight: 1,
      },
    });
    state.sampleMarkers.set(sample.seq, marker);
  });
}

function updateSampleMarkers() {
  state.sampleMarkers.forEach(function (marker, seq) {
    const sample = state.plan
      ? state.plan.samples.find(function (item) {
          return item.seq === seq;
        })
      : null;
    if (!sample) return;
    const excluded = state.excluded.has(seq);
    marker.setOptions({
      icon: {
        path: google.maps.SymbolPath.CIRCLE,
        scale: sample.kind === "maneuver" ? 5 : 4,
        fillColor: sampleColor(sample.status, excluded),
        fillOpacity: excluded ? 0.45 : 0.95,
        strokeColor: "#ffffff",
        strokeWeight: 1,
      },
    });
    marker.setTitle(
      "seq=" +
        seq +
        " " +
        (excluded ? "excluded" : sample.status) +
        " " +
        sample.distance_m.toFixed(0) +
        "m"
    );
  });
}

function renderEstimate(estimate) {
  const route = estimate.route || {};
  const plan = estimate.plan || {};
  const cost = estimate.cost_estimate_usd || {};
  const planCost = cost.this_plan_usd || {};
  const budget = estimate.budget || {};
  const holes = estimate.holes || [];
  const counts = plan.counts_by_status || {};

  const rows = [
    ["ルート", (route.travel_mode || "不明") + " / " + (route.traffic_model || "不明")],
    ["距離", num(route.total_distance_m, " m")],
    ["画像", money(planCost.image)],
    ["ルート", money(planCost.route_call)],
    ["合計", money(planCost.total)],
    ["枚数（取得対象）", num(plan.estimated_images, " 枚")],
    ["全サンプル", num((estimate.samples || []).length, " 点")],
    ["穴", num(holes.length, " 箇所")],
    ["内訳", "ok=" + (counts.ok || 0) + " / hole=" + (counts.hole || 0) + " / duplicate=" + (counts.duplicate || 0) + " / excluded=" + (counts.excluded || 0)],
    ["予算残（日）", num(budget.remaining_day, " 枚")],
    ["予算残（月）", num(budget.remaining_month, " 枚")],
    ["帰属", estimate.attribution || "Google Maps"],
  ];

  el.estimateKv.innerHTML = "";
  rows.forEach(function (pair) {
    const dt = document.createElement("dt");
    dt.textContent = pair[0];
    const dd = document.createElement("dd");
    dd.textContent = pair[1];
    el.estimateKv.appendChild(dt);
    el.estimateKv.appendChild(dd);
  });

  el.warnings.innerHTML = "";
  const warnings = estimate.warnings || [];
  if (warnings.length) {
    const box = document.createElement("div");
    box.className = "warn";
    box.textContent = "警告 " + warnings.length + " 件";
    const ul = document.createElement("ul");
    warnings.slice(0, 6).forEach(function (warning) {
      const li = document.createElement("li");
      li.textContent = String(warning);
      ul.appendChild(li);
    });
    if (warnings.length > 6) {
      const li = document.createElement("li");
      li.textContent = "ほか " + (warnings.length - 6) + " 件";
      ul.appendChild(li);
    }
    box.appendChild(ul);
    el.warnings.appendChild(box);
  }

  const unknown = cost.unknown || [];
  el.estimateNote.textContent =
    "取得前の見積。画像は取得していない。" +
    (unknown.length ? " 単価不明: " + unknown.join(", ") + "（0 円ではない）。" : "") +
    (estimate.note ? " " + estimate.note : "");
}

function renderSamples() {
  el.samples.innerHTML = "";
  const plan = state.plan;
  if (!plan) return;
  const counts = state.estimate && state.estimate.plan
    ? state.estimate.plan.counts_by_status
    : {};

  (plan.samples || []).forEach(function (sample) {
    const excluded = state.excluded.has(sample.seq);
    const status = excluded ? "excluded" : sample.status;
    const row = document.createElement("div");
    row.className = "sample-row";

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = sample.status === "ok" && !excluded;
    checkbox.disabled = sample.status !== "ok";
    checkbox.setAttribute("aria-label", "seq " + sample.seq + " を取得対象にする");
    if (sample.status === "ok") {
      checkbox.addEventListener("change", function () {
        if (checkbox.checked) {
          state.excluded.delete(sample.seq);
        } else {
          state.excluded.add(sample.seq);
        }
        renderSamples();
        updateSampleMarkers();
        recalcEstimate();
      });
    }

    const seq = document.createElement("div");
    seq.textContent = "#" + sample.seq;

    const body = document.createElement("div");
    const statusSpan = document.createElement("span");
    statusSpan.className = "status " + status;
    statusSpan.textContent = status;
    body.appendChild(statusSpan);
    body.appendChild(
      document.createTextNode(
        "  " +
          Number(sample.distance_m).toFixed(0) +
          " m  " +
          (sample.captured_date ? sample.captured_date + " " : "")
      )
    );
    if (sample.skip_reason || (counts && counts[status] !== undefined && status === "hole")) {
      const reason = document.createElement("div");
      reason.className = "reason";
      reason.textContent = sample.skip_reason || "";
      body.appendChild(reason);
    }

    row.appendChild(checkbox);
    row.appendChild(seq);
    row.appendChild(body);
    el.samples.appendChild(row);
  });
}

/* ------------------------------------------------------------ API */

function planRequestBody() {
  const middle = state.points.slice(1, -1);
  const body = {
    origin: { lat: state.points[0].lat, lng: state.points[0].lng },
    destination: {
      lat: state.points[state.points.length - 1].lat,
      lng: state.points[state.points.length - 1].lng,
    },
    waypoints: middle.map(function (point) {
      return { lat: point.lat, lng: point.lng };
    }),
    mode: el.mode.value,
    provider: el.provider.value,
  };
  const target = parseInt(el.target.value, 10);
  if (Number.isFinite(target) && target > 0) body.target_images = target;
  const interval = parseFloat(el.interval.value);
  if (Number.isFinite(interval) && interval > 0) body.interval_m = interval;
  return body;
}

async function runPlan() {
  if (state.points.length < 2) {
    message("開始と終点をクリックで指定する（2 点以上）。", "error");
    return;
  }
  const button = el.plan;
  button.disabled = true;
  message("計画中…（computeRoutes 1 回。画像は取得しない）", "info");
  try {
    const data = await postJson("/api/plan", planRequestBody());
    state.plan = data.plan;
    state.estimate = data.estimate;
    state.excluded = new Set();
    drawPlan(state.plan);
    renderSamples();
    renderEstimate(state.estimate);
    message(
      "計画済み。撮像点 " +
        (state.plan.samples || []).length +
        " / 取得対象 " +
        data.estimate.plan.estimated_images +
        " 枚（画像取得なし）",
      "info"
    );
  } catch (err) {
    message(err.message || String(err), "error");
  } finally {
    button.disabled = state.points.length < 2;
  }
}

async function recalcEstimate() {
  if (!state.plan) return;
  const requestId = ++state.estimateRequestId;
  const body = {
    plan: state.plan,
    excluded_seqs: Array.from(state.excluded).sort(function (a, b) {
      return a - b;
    }),
    provider: el.provider.value,
  };
  try {
    const data = await postJson("/api/estimate", body);
    if (requestId !== state.estimateRequestId) return;
    state.estimate = data.estimate;
    renderEstimate(state.estimate);
    message(
      "見積を再計算: 取得対象 " + data.estimate.plan.estimated_images + " 枚",
      "info"
    );
  } catch (err) {
    if (requestId !== state.estimateRequestId) return;
    message(err.message || String(err), "error");
  }
}

/* ------------------------------------------------------------ 初期化 */

async function init() {
  try {
    const cfg = await getJson("/api/map-config");
    state.mapKey = cfg.map_key;
    state.maxWaypoints = Number(cfg.max_waypoints) || 0;
    const defaults = cfg.defaults || {};
    if (defaults.mode) el.mode.value = defaults.mode;
    if (defaults.target_images !== undefined) el.target.value = defaults.target_images;
    if (defaults.interval_m !== undefined) el.interval.value = defaults.interval_m;

    el.provider.innerHTML = "";
    (cfg.providers || []).forEach(function (provider) {
      const option = document.createElement("option");
      option.value = provider;
      option.textContent = PROVIDER_LABELS[provider] || provider;
      el.provider.appendChild(option);
    });
    if (defaults.provider) el.provider.value = defaults.provider;

    if (state.mapKey) {
      el.mapKeyNote.textContent = "";
    } else {
      el.loadMap.disabled = true;
      el.mapKeyNote.textContent = "SVR_BROWSER_KEY 未設定（地図のみ無効）";
    }
    refreshPointUi();
  } catch (err) {
    message("設定を読めない: " + (err.message || String(err)), "error");
  }
}

el.loadMap.addEventListener("click", openMap);
el.plan.addEventListener("click", runPlan);
el.undo.addEventListener("click", function () {
  state.points.pop();
  drawPointMarkers();
  refreshPointUi();
});
el.reset.addEventListener("click", function () {
  state.points = [];
  state.plan = null;
  state.estimate = null;
  state.excluded = new Set();
  drawPointMarkers();
  clearPlanLayers();
  el.samples.innerHTML = "";
  el.estimateKv.innerHTML = "";
  el.warnings.innerHTML = "";
  refreshPointUi();
  message("地点をクリアした。", "info");
});
el.provider.addEventListener("change", function () {
  if (state.plan) recalcEstimate();
});

init();
