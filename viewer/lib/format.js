// 表示用の純関数（DOM に触らない）。
export function num(value, unit) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  return (Number.isInteger(n) ? String(n) : n.toFixed(1)) + (unit || "");
}

export function formatDuration(seconds) {
  const total = Math.max(0, Math.round(seconds));
  const min = Math.floor(total / 60);
  const sec = total % 60;
  return min + ":" + String(sec).padStart(2, "0");
}

export function estimateGitHubSeconds(okCount, shards) {
  // 実測: probe 6.5s/点、セットアップ約60s、plan/merge 約30s、画像GET/保存 約15s
  const perShard = Math.ceil(okCount / Math.max(1, shards)) * 6.5;
  return 60 + 20 + perShard + 15 + 15;
}

export function parsePlace(value) {
  const raw = String(value || "").trim();
  if (!raw) return null;
  const match = raw.match(/^(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)$/);
  if (match) {
    return { lat: Number(match[1]), lng: Number(match[2]) };
  }
  return { address: raw };
}
