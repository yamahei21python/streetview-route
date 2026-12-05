// 画面の単一状態。DOM に触らない。
export const state = {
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
