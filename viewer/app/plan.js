// 計画（見積）の入力組み立てと送信。
import { el } from "./dom.js";
import { state } from "./state.js";
import { parsePlace } from "../lib/format.js";
import { postPlan } from "../lib/api.js";
import {
  renderPlanResult,
  updatePlanAvailability,
} from "./render.js";
import { drawPlan } from "./map.js";

export function currentDensityMode() {
  const checked = el.densityMode.find(function (input) {
    return input.checked;
  });
  return checked ? checked.value : "count";
}

export function syncDensityInputs() {
  const countMode = currentDensityMode() === "count";
  el.targetImages.disabled = !countMode;
  el.intervalM.disabled = countMode;
}

export function waypointValues() {
  return Array.from(el.waypointRows.querySelectorAll("input"))
    .map(function (input) {
      return parsePlace(input.value);
    })
    .filter(Boolean);
}

export function planRequestBody() {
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

export async function submitPlan() {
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
    const data = await postPlan(body);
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
