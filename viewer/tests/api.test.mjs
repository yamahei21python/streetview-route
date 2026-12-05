import assert from "node:assert/strict";
import test from "node:test";

import { getAudit, postPlan } from "../lib/api.js";

function stubFetch(handler) {
  const original = globalThis.fetch;
  globalThis.fetch = handler;
  return function restore() {
    globalThis.fetch = original;
  };
}

test("postPlan returns parsed json", async () => {
  const restore = stubFetch(async function () {
    return new Response(JSON.stringify({ plan: 1 }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  });
  try {
    const data = await postPlan({ origin: {} });
    assert.deepEqual(data, { plan: 1 });
  } finally {
    restore();
  }
});

test("postPlan surfaces detail on error", async () => {
  const restore = stubFetch(async function () {
    return new Response(JSON.stringify({ detail: "住所が不正" }), {
      status: 400,
      headers: { "content-type": "application/json" },
    });
  });
  try {
    await assert.rejects(postPlan({}), /住所が不正/);
  } finally {
    restore();
  }
});

test("getAudit returns null on 404", async () => {
  const restore = stubFetch(async function () {
    return new Response("not found", { status: 404 });
  });
  try {
    assert.equal(await getAudit("gh-x"), null);
  } finally {
    restore();
  }
});
