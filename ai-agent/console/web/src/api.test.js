import { test, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";
import { api, stream } from "./api.js";
import { consoleEntry } from "./console-entry.js";

const original = { fetch: globalThis.fetch, sessionStorage: globalThis.sessionStorage, location: globalThis.location };
let requests, redirects;

beforeEach(() => {
  requests = [];
  redirects = [];
  globalThis.sessionStorage = { getItem: () => "local-console-token" };
  globalThis.location = { assign: (url) => redirects.push(url) };
  globalThis.fetch = async (path, opts) => {
    requests.push({ path, opts });
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };
});
afterEach(() => { Object.assign(globalThis, original); });

test("central request keeps CSRF header and uses the common session", async () => {
  await api("/api/central/changes", { method: "POST", body: '{"reason":"test"}', headers: { "X-CSRF-Token": "central-session-csrf" } });
  const { path, opts } = requests[0];
  assert.equal(path, "/api/central/changes");
  assert.equal(opts.credentials, "same-origin");
  assert.equal(opts.headers.get("X-CSRF-Token"), "central-session-csrf");
  assert.equal(opts.headers.get("X-Console-Token"), "local-console-token");
  assert.equal(opts.headers.get("Content-Type"), "application/json");
  assert.equal(opts.body, '{"reason":"test"}');
});

test("installer object body is serialized once", async () => {
  await api("/api/installer/validate", { body: { cluster_name: "demo-eks", amp: true } });
  assert.equal(requests[0].opts.method, "POST");
  assert.deepEqual(JSON.parse(requests[0].opts.body), { cluster_name: "demo-eks", amp: true });
});

test("central error object retains the message, code, and status", async () => {
  globalThis.fetch = async () => new Response(JSON.stringify({ error: { message: "변경 권한이 없습니다", code: "forbidden" } }), { status: 403 });
  await assert.rejects(api("/api/central/changes"), (error) =>
    error.message === "변경 권한이 없습니다" && error.code === "forbidden" && error.status === 403 && !error.retryable);
});

test("gateway top-level error codes are preserved for module availability and write restrictions", async () => {
  for (const [code, status] of [["module_unavailable", 503], ["installer_forbidden", 403]]) {
    globalThis.fetch = async () => new Response(JSON.stringify({ error: "요청한 기능을 사용할 수 없습니다", code }), { status });
    await assert.rejects(api("/api/installer/overview"), (error) =>
      error.message === "요청한 기능을 사용할 수 없습니다" && error.code === code && error.status === status);
  }
});

test("temporary installer and network errors remain retryable for recovery polling", async () => {
  globalThis.fetch = async () => new Response("Unavailable", { status: 503 });
  await assert.rejects(api("/api/installer/jobs"), (error) => error.status === 503 && error.retryable);
  globalThis.fetch = async () => { throw new TypeError("network error"); };
  await assert.rejects(api("/api/installer/jobs"), (error) => error.status === 0 && error.retryable);
});

test("Cognito session expiry in any module uses the common login endpoint", async () => {
  globalThis.fetch = async () => new Response('{"error":"login_required"}', { status: 401 });
  await assert.rejects(api("/api/installer/overview"), (error) => error.code === "login_required" && error.status === 401);
  assert.deepEqual(redirects, ["/auth/login"]);
});

test("API adapter cannot send the local console token to another origin", async () => {
  await assert.rejects(api("https://example.invalid/api/config"), (error) => error.code === "invalid_api_path");
  await assert.rejects(api("//example.invalid/api/config"), (error) => error.code === "invalid_api_path");
  assert.equal(requests.length, 0);
});

test("AI stream keeps POST payload, shared auth, and incremental events", async () => {
  const encoder = new TextEncoder();
  globalThis.fetch = async (path, opts) => {
    requests.push({ path, opts });
    return new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('event: progress\ndata: {"stage":"조사'));
        controller.enqueue(encoder.encode('"}\n\nevent: result\ndata: {"ok":true}\n\n'));
        controller.close();
      },
    }), { status: 200 });
  };
  const events = [];
  await stream("/api/incident/INC-20261117T023456Z-abcdef12/ask", (event, data) => events.push({ event, data }), { body: { question: "현재 근거를 알려 줘" } });
  assert.deepEqual(events, [{ event: "progress", data: { stage: "조사" } }, { event: "result", data: { ok: true } }]);
  assert.equal(requests[0].opts.headers.get("Accept"), "text/event-stream");
  assert.equal(requests[0].opts.headers.get("X-Console-Token"), "local-console-token");
  assert.deepEqual(JSON.parse(requests[0].opts.body), { question: "현재 근거를 알려 줘" });
});

test("abort stays an abort so leaving a screen does not report a connection failure", async () => {
  globalThis.fetch = async () => { throw new DOMException("aborted", "AbortError"); };
  await assert.rejects(api("/api/incidents"), { name: "AbortError" });
});

test("unified bootstrap opens home; every other entry opens the investigation list", () => {
  assert.deepEqual(consoleEntry("#token=test-token&page=home"), { token: "test-token", route: "#/home" });
  assert.equal(consoleEntry("#token=test-token").route, "#/investigations");
  assert.equal(consoleEntry("#token=test-token&page=lab").route, "#/investigations");
  assert.equal(consoleEntry("#token=test-token&page=constructor").route, "#/investigations");
});
