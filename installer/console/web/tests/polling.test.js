import test from "node:test";
import assert from "node:assert/strict";
import { startPolling } from "../src/polling.js";
import { ApiError } from "../src/api.js";

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const callbacks = {
  onData() {}, onRecovered() {}, onTransientError() {}, onError() {},
};

test("one-time page initialization works without optional notification callbacks", async () => {
  const done = Promise.withResolvers();
  let calls = 0;
  const stop = startPolling({
    interval: 1,
    read: async () => {
      if (++calls === 1) throw new ApiError("HTTP 503", 503);
      return { default_cluster: "base-eks" };
    },
    onData: done.resolve,
    onError: done.reject,
    shouldContinue: () => false,
  });
  try {
    assert.deepEqual(await done.promise, { default_cluster: "base-eks" });
    assert.equal(calls, 2);
  } finally { stop(); }
});

test("503 retries replace the connection warning, and recovery removes it before displaying success", async () => {
  let calls = 0;
  const notices = new Map([["unrelated-action-error", "실제 실행 요청 오류"]]);
  const shown = [];
  const done = Promise.withResolvers();
  const stop = startPolling({
    interval: 1,
    read: async () => {
      if (++calls < 3) throw new ApiError("HTTP 503", 503);
      return { status: "succeeded", exit_code: 0 };
    },
    onTransientError: () => notices.set("job-connection", "다시 연결하는 중"),
    onRecovered: () => notices.delete("job-connection"),
    onData: (job) => {
      shown.push(job);
      assert.equal(notices.has("job-connection"), false);
      done.resolve();
    },
    onError: done.reject,
    shouldContinue: () => false,
  });
  try {
    await done.promise;
    await wait(15);
    assert.equal(calls, 3);
    assert.deepEqual(shown, [{ status: "succeeded", exit_code: 0 }]);
    assert.equal(notices.get("unrelated-action-error"), "실제 실행 요청 오류");
  } finally { stop(); }
});

test("a real failed job is preserved after the connection recovers", async () => {
  const done = Promise.withResolvers();
  let calls = 0;
  const stop = startPolling({
    ...callbacks, interval: 1,
    read: async () => {
      if (++calls === 1) throw new ApiError("HTTP 503", 503);
      return { status: "failed", exit_code: 1 };
    },
    onData: done.resolve,
    onError: done.reject,
    shouldContinue: () => false,
  });
  try {
    assert.deepEqual(await done.promise, { status: "failed", exit_code: 1 });
  } finally { stop(); }
});

test("authorization failures remain errors and are not retried as a connection outage", async () => {
  let calls = 0;
  let warnings = 0;
  let error;
  const stop = startPolling({
    ...callbacks, interval: 1,
    read: async () => { calls++; throw new ApiError("권한 없음", 403); },
    onTransientError: () => warnings++,
    onError: (value) => { error = value; },
  });
  await wait(15);
  stop();
  assert.equal(calls, 1);
  assert.equal(warnings, 0);
  assert.equal(error.status, 403);
});

test("leaving a page cancels retries and ignores an older page's in-flight response", async () => {
  const pending = Promise.withResolvers();
  let updates = 0;
  const stop = startPolling({
    ...callbacks,
    read: () => pending.promise,
    onRecovered: () => updates++,
    onData: () => updates++,
  });
  stop();
  pending.resolve({ status: "succeeded" });
  await wait(5);
  assert.equal(updates, 0);

  let calls = 0;
  let cancelRetry;
  cancelRetry = startPolling({
    ...callbacks, interval: 20,
    read: async () => { calls++; throw new ApiError("HTTP 503", 503); },
    onTransientError: () => queueMicrotask(cancelRetry),
  });
  await wait(60);
  assert.equal(calls, 1);
});
