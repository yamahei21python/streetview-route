import test from "node:test";
import assert from "node:assert/strict";
import { RUN_RE, VIEWER_RUN_RE } from "../functions/_lib/github.js";

test("RUN_RE は gh- のみ", () => {
  assert.equal(RUN_RE.test("gh-20261205T061108Z"), true);
  assert.equal(RUN_RE.test("web-20261205T061108Z"), false);
  assert.equal(RUN_RE.test("evil../x"), false);
});

test("VIEWER_RUN_RE は gh-/web- を受ける", () => {
  assert.equal(VIEWER_RUN_RE.test("gh-20261205T061108Z"), true);
  assert.equal(VIEWER_RUN_RE.test("web-20261205T061108Z"), true);
  assert.equal(VIEWER_RUN_RE.test("20261205T061108Z"), false);
  assert.equal(VIEWER_RUN_RE.test("gh-../etc"), false);
});
