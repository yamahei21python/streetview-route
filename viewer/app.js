/* ルート計画 UI（Pages / ローカル FastAPI 共通）。
 * 画像は表示しない。計画の見積と形状だけ。
 * 地図クリックで開始・経由地・終点を指定できる。
 */
import { publishWithRetry } from "./lib/publish.js";
import { estimateGitHubSeconds, formatDuration, num, parsePlace } from "./lib/format.js";
import {
  WIDTH_CAUTION_M,
  auditMapFrom,
  summaryText,
  widthSummary,
} from "./lib/audit.js";
import {
  getAudit,
  getManifest,
  getRunStatus,
  postAcquire,
  postAudit,
  postCancel,
  postPlan,
  postRun,
} from "./lib/api.js";
import { el } from "./app/dom.js";
import {
  addWaypointRow,
  renderAcquired,
  renderPickedPoints,
  renderPlanResult,
  updatePlanAvailability,
  updateWidthSummary,
} from "./app/render.js";
import { armPick, initMap } from "./app/map.js";
import {
  currentDensityMode,
  planRequestBody,
  submitPlan,
  syncDensityInputs,
  waypointValues,
} from "./app/plan.js";
import {
  acquireAudit,
  acquireImages,
  acquireViaGithub,
  auditWanted,
  cancelAcquire,
  downloadZip,
  loadRun,
  setAuditOn,
  startAuditIfNeeded,
} from "./app/acquire.js";
import { state } from "./app/state.js";

"use strict";









// ---------------------------------------------------------------- 地図















// ---------------------------------------------------------------- 経由地





// ---------------------------------------------------------------- 指定方法





// ---------------------------------------------------------------- 計画














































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
