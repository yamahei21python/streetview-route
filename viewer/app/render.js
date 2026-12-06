// 描画（DOM の生成・更新）。計算はしない。
import { el } from "./dom.js";
import { ACQUIRE_ENABLED } from "./env.js";
import { state } from "./state.js";
import { num, parsePlace } from "../lib/format.js";
import {
  WIDTH_CAUTION_M,
  summaryText,
  widthSummary,
} from "../lib/audit.js";

export function renderPickedPoints() {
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

export function addWaypointRow(value) {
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

export function renderPlanResult(plan, estimate) {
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

export function widthRow(audit) {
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

export function updateWidthSummary() {
  const box = el.acquireWidthSummary;
  if (!box) return;
  if (!state.audit) {
    box.hidden = true;
    box.textContent = "";
    return;
  }
  const summary = widthSummary(state.audit, WIDTH_CAUTION_M);
  if (!summary) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  box.className = summary.narrow ? "width-summary warn" : "width-summary";
  box.textContent = summaryText(summary);
}

export function renderAcquired() {
  el.acquireResults.innerHTML = "";
  state.acquired.forEach(function (item) {
    const card = document.createElement("div");
    card.className = "acquire-card";
    const img = document.createElement("img");
    // サムネイルがあれば小さい画像を先に出す（原寸は DL リンクから）。
    img.src = item.thumb_url || "/r2/" + item.r2_key;
    img.alt = "seq=" + item.seq;
    img.loading = "lazy";
    img.decoding = "async";
    if (item.seq < 6) img.setAttribute("fetchpriority", "high");
    card.appendChild(img);
    const name = String(item.seq).padStart(4, "0") + ".jpg";
    const link = document.createElement("a");
    link.href = "/r2/" + item.r2_key + "?download=1";
    link.download = name;
    link.textContent = "DL " + name;
    card.appendChild(link);
    if (item.heading_check === "low" || item.heading_check === "unverified") {
      const warn = document.createElement("div");
      warn.className = "heading-warn";
      warn.textContent = "向き要確認";
      warn.title =
        item.heading_check === "unverified"
          ? "向きの検証ができていない（Gemini 無効など）。道路を向いているか目視で確認"
          : "向きを直しても道路と判定できなかった（スコア " +
            (item.heading_score == null ? "?" : item.heading_score) +
            "）。目視で確認";
      card.appendChild(warn);
    }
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

export function updatePlanAvailability() {
  const ready =
    el.origin.value.trim().length > 0 && el.destination.value.trim().length > 0;
  if (!el.planButton.textContent.includes("計画中")) {
    el.planButton.disabled = !ready || state.busy;
  }
}
