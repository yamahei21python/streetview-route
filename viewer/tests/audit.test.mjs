import assert from "node:assert/strict";
import test from "node:test";

import {
  WIDTH_CAUTION_M,
  auditMapFrom,
  summaryText,
  widthSummary,
} from "../lib/audit.js";

const payload = {
  items: [
    { seq: 0, width: { width_m: 9.2, confidence: 0.8 } },
    { seq: 1, width: { width_m: 3.2, confidence: 0.7, raw_width_m: 5.0 } },
    { seq: 2, width: { width_m: null } },
  ],
};

test("auditMapFrom skips missing widths", () => {
  const map = auditMapFrom(payload);
  assert.deepEqual(Object.keys(map), ["0", "1"]);
  assert.equal(map["1"].raw_m, 5.0);
});

test("widthSummary counts narrow", () => {
  const summary = widthSummary(auditMapFrom(payload), WIDTH_CAUTION_M);
  assert.equal(summary.count, 2);
  assert.equal(summary.min, 3.2);
  assert.equal(summary.max, 9.2);
  assert.equal(summary.narrow, 1);
});

test("summaryText mentions caution only when needed", () => {
  const summary = widthSummary({ a: { width_m: 9 } }, WIDTH_CAUTION_M);
  assert.equal(summaryText(summary), "推定幅 9.0〜9.0m");
  const warn = widthSummary({ a: { width_m: 3 } }, WIDTH_CAUTION_M);
  assert.ok(summaryText(warn).includes("要目視確認"));
});
