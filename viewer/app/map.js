// Leaflet 地図（表示・クリック指定）。ルート計算はしない。
import { el } from "./dom.js";
import { state } from "./state.js";
import { renderPickedPoints, updatePlanAvailability } from "./render.js";

export function initMap() {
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

export function drawPlan(plan) {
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

export function pointValue(latlng) {
  return latlng.lat.toFixed(6) + "," + latlng.lng.toFixed(6);
}

export function clearPick() {
  state.pickTarget = null;
  if (state.pickButton) state.pickButton.classList.remove("active");
  state.pickButton = null;
  if (state.map) state.map.getContainer().classList.remove("picking");
  el.pickHint.textContent = "";
}

export function armPick(target, button) {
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

export function setPickedValue(input, value) {
  input.value = value;
  // 直接代入では input イベントが飛ばず、計画ボタンの有効化が走らない。
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

export function handleMapPick(event) {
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
