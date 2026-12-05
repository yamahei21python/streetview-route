// Pages Functions の image_params 検証。node --test で実行する。
import assert from "node:assert/strict";
import { test } from "node:test";

import { normalizeImageParams } from "../functions/api/acquire.js";

test("plan が返した値をそのまま使う", () => {
  const params = normalizeImageParams({
    size: "640x640",
    fov: 90,
    pitch: 0,
    return_error_code: true,
  });
  assert.deepEqual(params, {
    size: "640x640",
    fov: 90,
    pitch: 0,
    return_error_code: true,
  });
});

test("未指定なら既定値（旧クライアント互換）", () => {
  assert.deepEqual(normalizeImageParams(undefined), {
    size: "640x640",
    fov: 90,
    pitch: 0,
    return_error_code: true,
  });
});

test("size が不正なら拒否", () => {
  assert.throws(() => normalizeImageParams({ size: "640" }), /size/);
});

test("fov が範囲外なら拒否", () => {
  assert.throws(() => normalizeImageParams({ fov: 0 }), /fov/);
  assert.throws(() => normalizeImageParams({ fov: 200 }), /fov/);
});

test("pitch が範囲外なら拒否", () => {
  assert.throws(() => normalizeImageParams({ pitch: -91 }), /pitch/);
});

test("return_error_code が真偽値でなければ拒否", () => {
  assert.throws(() => normalizeImageParams({ return_error_code: "yes" }), /真偽値/);
});
