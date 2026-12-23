import test from "node:test";
import assert from "node:assert/strict";
import { api, ApiError } from "../src/api.js";

test("temporary HTTP and network errors retain retryability, while writes are never replayed automatically", async (t) => {
  const storage = new Map();
  t.mock.method(globalThis, "fetch", async (path) => {
    if (path === "/console-session") return Response.json({ mode: "cloudfront", token: "test-token" });
    return new Response("", { status: 503 });
  });
  globalThis.sessionStorage = { setItem: (k, v) => storage.set(k, v), getItem: (k) => storage.get(k) };
  t.after(() => { delete globalThis.sessionStorage; });
  await assert.rejects(api("/api/jobs/demo"), (error) => error instanceof ApiError && error.status === 503 && error.retryable);

  let writes = 0;
  globalThis.fetch.mock.mockImplementation(async (_path, options) => {
    assert.equal(options.method, "POST");
    writes++;
    return new Response("", { status: 503 });
  });
  await assert.rejects(api("/api/jobs/demo/cancel", { body: {} }), { status: 503 });
  assert.equal(writes, 1);

  globalThis.fetch.mock.mockImplementation(async () => { throw new TypeError("Failed to fetch"); });
  await assert.rejects(api("/api/jobs/demo"), (error) => error.retryable && error.status === 0);

  globalThis.fetch.mock.mockImplementation(async () => new Response("", { status: 401 }));
  await assert.rejects(api("/api/jobs/demo"), (error) => !error.retryable && error.status === 401);
});
