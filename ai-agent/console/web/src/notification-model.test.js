import test from "node:test";
import assert from "node:assert/strict";
import { addNotification, discardTransientNotices, notificationId, visibleNotifications } from "./notification-model.js";

const incident = "#/incident/INC-20261117T010000Z-01234567";
const apps = "#/installer/apps";
function notice(module, route, key, { keyed = false, type = "error" } = {}) {
  return { id: notificationId(module, key), module, route: keyed ? null : route,
    keyed, type, content: `${module || "shell"} request failed` };
}
const ids = (items, module, route) => visibleNotifications(items, module, route).map((item) => item.id);

test("AI request failure stays on its original screen and does not mark another module failed", () => {
  const error = notice("agent", incident, "sse-error");
  const items = addNotification([], error);
  assert.deepEqual(ids(items, "agent", incident), [error.id]);
  assert.deepEqual(ids(items, "installer", apps), []);
  assert.deepEqual(ids(items, "central", "#/central/health"), []);
  assert.deepEqual(ids(items, "agent", "#/fleet"), []);
  // The error has not been swallowed: returning to the failed screen shows it.
  assert.deepEqual(ids(items, "agent", incident), [error.id]);
});

test("late previous-module rejection cannot evict current errors or ongoing installation notices", () => {
  const current = notice("installer", apps, "app-error");
  const job = notice("installer", null, "job-123-connection", { keyed: true, type: "warning" });
  let items = addNotification(addNotification([], current), job);
  for (let i = 0; i < 8; i++) {
    items = addNotification(items, notice("agent", incident, `late-sse-${i}`));
  }
  assert.deepEqual(ids(items, "installer", apps), [current.id, job.id]);
  assert.equal(ids(items, "agent", incident).length, 5);
  assert.deepEqual(ids(items, "installer", "#/installer/jobs/123"), [job.id]);
});

test("keyed module state survives its own request-error limit and replaces only its own key", () => {
  const job = notice("installer", null, "connection", { keyed: true });
  const other = notice("agent", null, "connection", { keyed: true });
  let items = addNotification(addNotification([], job), other);
  for (let i = 0; i < 8; i++) items = addNotification(items, notice("installer", apps, `request-${i}`));
  items = addNotification(items, { ...job, content: "reconnecting", type: "warning" });
  assert.equal(items.filter((item) => item.id === job.id).length, 1);
  assert.equal(items.find((item) => item.id === job.id).content, "reconnecting");
  assert.ok(items.some((item) => item.id === other.id));
  assert.equal(notificationId("installer", job.id), job.id);
  assert.notEqual(notificationId("installer", other.id), other.id);
});

test("shell connection failure remains visible across all modules without leaking internal metadata", () => {
  const error = notice(null, null, "workspace-connection", { keyed: true });
  const items = addNotification([], error);
  for (const module of ["home", "agent", "installer", "central"]) {
    const visible = visibleNotifications(items, module, "#/any");
    assert.deepEqual(visible.map((item) => item.id), [error.id]);
    assert.equal(visible[0].content, error.content);
    assert.equal(Object.hasOwn(visible[0], "module"), false);
    assert.equal(Object.hasOwn(visible[0], "route"), false);
    assert.equal(Object.hasOwn(visible[0], "keyed"), false);
  }
});

test("repeated unkeyed notice is kept once within its page without collapsing other pages or types", () => {
  const initial = { ...notice("agent", incident, "first", { type: "info" }), content: "Saved" };
  const repeated = { ...notice("agent", incident, "second", { type: "info" }), content: "Saved" };
  const otherPage = { ...notice("agent", "#/agent/other", "third", { type: "info" }), content: "Saved" };
  const error = { ...notice("agent", incident, "fourth"), content: "Saved" };
  const items = [initial, repeated, otherPage, error].reduce(addNotification, []);
  assert.deepEqual(ids(items, "agent", incident), [initial.id, error.id]);
  assert.deepEqual(ids(items, "agent", "#/agent/other"), [otherPage.id]);
});

test("leaving a screen removes only success and information notices, never errors or ongoing state", () => {
  const success = notice("agent", incident, "done", { type: "success" });
  const info = notice("installer", apps, "tip", { type: "info" });
  const error = notice("agent", incident, "failed");
  const connection = notice(null, null, "workspace-connection", { keyed: true });
  const job = notice("installer", null, "job-123", { keyed: true, type: "warning" });
  const items = [success, info, error, connection, job].reduce(addNotification, []);
  const remaining = discardTransientNotices(items, "installer", apps);
  assert.deepEqual(remaining.map((item) => item.id), [info.id, error.id, connection.id, job.id]);
  assert.deepEqual(discardTransientNotices(remaining, "agent", incident).map((item) => item.id),
    [error.id, connection.id, job.id]);
  assert.deepEqual(ids(remaining, "agent", incident), [error.id, connection.id]);
});
