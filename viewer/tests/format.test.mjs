import assert from "node:assert/strict";
import test from "node:test";

import { estimateGitHubSeconds, formatDuration, num } from "../lib/format.js";

test("num keeps integers and formats decimals", () => {
  assert.equal(num(20), "20");
  assert.equal(num(20, " 枚"), "20 枚");
  assert.equal(num(2381.4, " m"), "2381.4 m");
  assert.equal(num(undefined), "-");
});

test("formatDuration is m:ss", () => {
  assert.equal(formatDuration(92), "1:32");
  assert.equal(formatDuration(0), "0:00");
  assert.equal(formatDuration(-5), "0:00");
});

test("estimateGitHubSeconds scales with shards", () => {
  const one = estimateGitHubSeconds(20, 1);
  const four = estimateGitHubSeconds(20, 4);
  assert.ok(one > four);
  assert.ok(four > 0);
});
