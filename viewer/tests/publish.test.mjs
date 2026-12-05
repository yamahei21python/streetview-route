import assert from "node:assert/strict";
import { test } from "node:test";

import { publishWithRetry } from "../lib/publish.js";

test("成功なら null", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    return { ok: true, status: 200 };
  };
  const error = await publishWithRetry({
    fetchImpl,
    url: "/api/publish",
    body: "{}",
  });
  assert.equal(error, null);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].init.method, "POST");
});

test("失敗したら再試行し、理由を返す", async () => {
  let calls = 0;
  const fetchImpl = async () => {
    calls += 1;
    return { ok: false, status: 503 };
  };
  const error = await publishWithRetry({
    fetchImpl,
    url: "/api/publish",
    body: "{}",
    attempts: 2,
  });
  assert.equal(calls, 2);
  assert.match(error, /503/);
});

test("例外はメッセージとして返す（握り潰さない）", async () => {
  const fetchImpl = async () => {
    throw new Error("offline");
  };
  const error = await publishWithRetry({
    fetchImpl,
    url: "/api/publish",
    body: "{}",
  });
  assert.equal(error, "offline");
});
