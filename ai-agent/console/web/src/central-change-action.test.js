import test from "node:test";
import assert from "node:assert/strict";
import { performChangeAction, RECOVERED_NOTICE, STILL_RUNNING, UNCONFIRMED } from "../../../../central-console/peer-web/src/changeAction.js";

const httpError = status => Object.assign(new Error(`HTTP ${status}`), { status });
const noSleep = async () => {};

test("returns the server change when the action responds", async () => {
  const calls = [];
  const api = async (path, opts) => { calls.push([path, opts?.method]); return { change: { id: "a", status: "approved" } }; };
  const out = await performChangeAction(api, "a", "approve", "r", { sleep: noSleep });
  assert.deepEqual(out, { change: { id: "a", status: "approved" }, notice: "" });
  assert.deepEqual(calls, [["/api/changes/a/approve", "POST"]]);
});

test("a server-side refusal is shown as is and is not re-read", async () => {
  let reads = 0;
  const api = async (path) => { if (path.endsWith("/deploy")) throw httpError(409); reads++; return { change: {} }; };
  await assert.rejects(performChangeAction(api, "a", "deploy", "r", { sleep: noSleep }), /HTTP 409/);
  assert.equal(reads, 0);
});

test("a deploy that outlives the gateway is followed until the server finishes", async () => {
  const states = [{ live_status: "deploying" }, { live_status: "deploying" }, { live_status: "published_pending", deploy_result: { status: "published_pending" } }];
  const api = async (path) => { if (path.endsWith("/deploy")) throw httpError(504); return { change: states.shift() }; };
  const out = await performChangeAction(api, "a", "deploy", "r", { sleep: noSleep, intervalMs: 1, maxWaitMs: 10 });
  assert.equal(out.change.live_status, "published_pending");
  assert.equal(out.notice, RECOVERED_NOTICE);
});

test("a network failure without a status is also re-read", async () => {
  const api = async (path) => { if (path.endsWith("/apply")) throw new TypeError("Failed to fetch"); return { change: { status: "saved_local" } }; };
  const out = await performChangeAction(api, "a", "apply", "r", { sleep: noSleep });
  assert.equal(out.change.status, "saved_local");
});

test("a deploy still running at the limit is not reported as a failure verdict", async () => {
  const api = async (path) => { if (path.endsWith("/deploy")) throw httpError(504); return { change: { live_status: "deploying" } }; };
  await assert.rejects(performChangeAction(api, "a", "deploy", "r", { sleep: noSleep, intervalMs: 5, maxWaitMs: 10 }), err => err.message === STILL_RUNNING && err.status === 504);
});

test("a dropped connection from the shell transport (status 0) is re-read", async () => {
  let reads = 0;
  const dropped = Object.assign(new Error("콘솔과의 연결이 끊겼습니다."), { status: 0 });
  const previous = { id: "a", status: "draft", approved_at: null };
  const api = async (path) => { if (path.endsWith("/approve")) throw dropped; reads++; return { change: { ...previous, status: "approved", approved_at: "t1" } }; };
  const out = await performChangeAction(api, "a", "approve", "r", { sleep: noSleep, previous });
  assert.equal(reads, 1);
  assert.equal(out.change.approved_at, "t1");
  assert.equal(out.notice, RECOVERED_NOTICE);
});

test("an unchanged change after a gateway error is not shown as success and keeps the first reason", async () => {
  const cases = [
    ["approve", { status: "draft", approved_at: null }],
    ["apply", { status: "approved", approved_at: "t1", applied_at: null }],
    ["deploy", { status: "saved_local", live_status: "not_applied", deploy_started_at: null }],
  ];
  for (const [action, previous] of cases) {
    let reads = 0;
    const api = async (path) => { if (path.endsWith("/" + action)) throw httpError(502); reads++; return { change: { ...previous } }; };
    await assert.rejects(performChangeAction(api, "a", action, "r", { sleep: noSleep, intervalMs: 1, confirmWaitMs: 3, previous }),
      err => err.message.startsWith(UNCONFIRMED) && err.message.includes("HTTP 502") && err.status === 502);
    assert.ok(reads >= 1, action);
  }
});

test("a repeated deploy is judged by a new start time, not by an older result", async () => {
  const previous = { status: "saved_local", live_status: "failed", deploy_started_at: "t1", deploy_finished_at: "t2", deploy_result: { status: "failed" } };
  const unchanged = async (path) => { if (path.endsWith("/deploy")) throw httpError(504); return { change: { ...previous } }; };
  await assert.rejects(performChangeAction(unchanged, "a", "deploy", "r", { sleep: noSleep, intervalMs: 1, confirmWaitMs: 2, previous }), err => err.message.startsWith(UNCONFIRMED));
  const states = [{ ...previous, live_status: "deploying", deploy_started_at: "t3", deploy_finished_at: null, deploy_result: null },
                  { ...previous, live_status: "published_pending", deploy_started_at: "t3", deploy_finished_at: "t4", deploy_result: { status: "published_pending" } }];
  const rerun = async (path) => { if (path.endsWith("/deploy")) throw httpError(504); return { change: states.shift() }; };
  const out = await performChangeAction(rerun, "a", "deploy", "r", { sleep: noSleep, intervalMs: 1, maxWaitMs: 10, previous });
  assert.equal(out.change.deploy_finished_at, "t4");
});

test("a rollback without a response is reported as unconfirmed without guessing from the original change", async () => {
  let reads = 0;
  const api = async (path) => { if (path.endsWith("/rollback")) throw httpError(504); reads++; return { change: {} }; };
  await assert.rejects(performChangeAction(api, "a", "rollback", "r", { sleep: noSleep }), err => err.message.startsWith(UNCONFIRMED));
  assert.equal(reads, 0);
});

test("a server-decided apply outcome after a gateway error is shown at once", async () => {
  const previous = { status: "approved", approved_at: "t1", applied_at: null };
  let reads = 0;
  const api = async (path) => { if (path.endsWith("/apply")) throw httpError(504); reads++; return { change: { ...previous, status: "recovery_required" } }; };
  const out = await performChangeAction(api, "a", "apply", "r", { sleep: noSleep, intervalMs: 1, confirmWaitMs: 50, previous });
  assert.equal(out.change.status, "recovery_required");
  assert.equal(reads, 1);
});

test("an apply still in progress is followed until the server settles it", async () => {
  const previous = { status: "approved", approved_at: "t1", applied_at: null };
  const states = [{ ...previous, status: "applying" }, { ...previous, status: "applying" }, { ...previous, status: "saved_local", applied_at: "t2" }];
  const api = async (path) => { if (path.endsWith("/apply")) throw httpError(504); return { change: states.shift() }; };
  const out = await performChangeAction(api, "a", "apply", "r", { sleep: noSleep, intervalMs: 1, confirmWaitMs: 1, maxWaitMs: 10, previous });
  assert.equal(out.change.status, "saved_local");
});

test("a deploy seen running is not forgotten when a later read fails", async () => {
  const previous = { status: "saved_local", live_status: "not_applied", deploy_started_at: null };
  const reads = [{ ...previous, live_status: "deploying", deploy_started_at: "t3" }];
  const api = async (path) => {
    if (path.endsWith("/deploy")) throw httpError(504);
    const next = reads.shift(); if (!next) throw httpError(503); return { change: next };
  };
  await assert.rejects(performChangeAction(api, "a", "deploy", "r", { sleep: noSleep, intervalMs: 1, maxWaitMs: 3, confirmWaitMs: 1, previous }),
    err => err.message === STILL_RUNNING && err.change.live_status === "deploying");
});

test("an unconfirmed outcome carries the last read change so the screen is refreshed", async () => {
  const previous = { status: "draft", approved_at: null, reason: "old" };
  const api = async (path) => { if (path.endsWith("/approve")) throw httpError(502); return { change: { ...previous, reason: "server" } }; };
  await assert.rejects(performChangeAction(api, "a", "approve", "r", { sleep: noSleep, intervalMs: 1, confirmWaitMs: 1, previous }),
    err => err.message.startsWith(UNCONFIRMED) && err.change.reason === "server");
});
