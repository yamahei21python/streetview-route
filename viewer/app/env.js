// 実行環境の判定。Pages Functions（R2 binding + server key）があるのは pages.dev だけ。
export const ACQUIRE_ENABLED = /(^|\.)pages\.dev$/.test(window.location.hostname);
