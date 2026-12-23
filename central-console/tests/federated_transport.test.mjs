import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(new URL("../peer-web/src/api.js", import.meta.url), "utf8");
const { api, configureTransport, setSession, stream } = await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);

test("central transport isolates API paths and preserves root options and central CSRF", async () => {
  const calls = [];
  configureTransport({ prefix: "/api/central", api: async (path, options) => { calls.push({ path, options }); return { ok: true }; } });
  setSession({ csrf_token: "central-session-csrf" });
  const controller = new AbortController();
  assert.deepEqual(await api("/api/changes", { method: "POST", body: "{}", signal: controller.signal, headers: { "X-Test": "preserved", "X-CSRF-Token": "wrong" } }), { ok: true });
  assert.equal(calls[0].path, "/api/central/changes");
  assert.equal(calls[0].options.signal, controller.signal);
  assert.deepEqual(calls[0].options.headers, { "X-Test": "preserved", "X-CSRF-Token": "central-session-csrf", "Content-Type": "application/json" });
  for (const path of ["https://other.invalid/api/config", "//other.invalid/api/config", "/auth/login", "/api\\config",
    "/api/../config", "/api/%2e%2e/config", "/api/incidents/%2fconfig", "/api//config", "/api/config#fragment"]) {
    await assert.rejects(api(path));
  }
});

test("stream delegates the rewritten path and CSRF to the shared streaming transport", async () => {
  const calls = [];
  const event = () => {};
  configureTransport({ prefix: "/api/central", stream: async (...args) => calls.push(args) });
  setSession({ csrf_token: "stream-csrf" });
  await stream("/api/incidents/id/ask", event, { body: { question: "status" } });
  assert.equal(calls[0][0], "/api/central/incidents/id/ask");
  assert.equal(calls[0][1], event);
  assert.equal(calls[0][2].headers["X-CSRF-Token"], "stream-csrf");
});

test("standalone defaults retain cookie transport and reset delegated identity", async () => {
  configureTransport();
  const original = globalThis.fetch;
  try {
    let seen;
    globalThis.fetch = async (path, options) => { seen = { path, options }; return { ok: true, json: async () => ({ user: "local" }) }; };
    assert.deepEqual(await api("/api/session"), { user: "local" });
    assert.equal(seen.path, "/api/session");
    assert.equal(seen.options.credentials, "same-origin");
    assert.equal(seen.options.headers["X-CSRF-Token"], "");
  } finally { globalThis.fetch = original; }
});
