import test from "node:test";
import assert from "node:assert/strict";
import { MODULES, moduleCapability, navigate, resolveRoute, watchHash } from "./shell-model.js";

test("all three modules have separate entry routes", () => {
  assert.deepEqual(MODULES.map((module) => resolveRoute(module.href).module), ["installer", "agent", "central"]);
  assert.equal(resolveRoute("").module, "home");
});

test("AI investigation deep links and targets keep their original routes; the lab route is gone", () => {
  const id = "INC-20261117T023456Z-abcdef12";
  assert.deepEqual(resolveRoute(`#/incident/${id}`), {
    module: "agent", page: "incident", id, hash: `#/incident/${id}`, activeHref: "#/investigations",
  });
  assert.equal(resolveRoute("#/fleet/production-postgresql").id, "production-postgresql");
  assert.equal(resolveRoute("#/lab").page, "unknown");
  assert.equal(resolveRoute("#/new").activeHref, "#/investigations");
});

test("installer deep links preserve the cluster query and select their module navigation", () => {
  for (const hash of ["#/installer/installations/demo-eks", "#/installer/jobs/job-123", "#/installer/apps?cluster=demo-eks"]) {
    const route = resolveRoute(hash);
    assert.equal(route.module, "installer");
    assert.equal(route.hash, hash);
    assert.match(route.activeHref, /^#\/installer\/(installations|jobs|apps)$/);
  }
  assert.equal(resolveRoute("#/installer/install").activeHref, "#/installer/wizard");
  // 애드온은 애드온마다 한 페이지: 메뉴의 하위 항목이 켜진다. EKS 선택(?cluster=)은 메뉴 표시에 넣지 않는다
  assert.deepEqual(resolveRoute("#/installer/addons"), { module: "installer", page: "addons", hash: "#/installer/addons", activeHref: "#/installer/addons" });
  assert.deepEqual(resolveRoute("#/installer/addons/auto-discovery"), { module: "installer", page: "addons", hash: "#/installer/addons/auto-discovery", activeHref: "#/installer/addons/auto-discovery" });
  assert.equal(resolveRoute("#/installer/addons/app-signals?cluster=lab-mon-eks").activeHref, "#/installer/addons/app-signals");
  assert.equal(resolveRoute("#/installer/addons?cluster=lab-mon-eks").activeHref, "#/installer/addons");
  assert.equal(resolveRoute("#/installer/addons/a/b").module, "unknown");
});

test("all central settings and operational screens belong to central, never the AI fallback", () => {
  for (const page of ["monitoring", "scope", "schedules", "daily-reporting", "sns", "assignments", "policies", "targets", "ai-thresholds"]) {
    assert.equal(resolveRoute(`#/central/settings/${page}`).module, "central");
  }
  for (const page of ["catalog", "reports", "history", "health"]) assert.equal(resolveRoute(`#/central/${page}`).module, "central");
  assert.equal(resolveRoute("#/central").hash, "#/central/settings/monitoring");
});

test("invalid routes do not silently render a different service", () => {
  for (const hash of ["#/installer/invalid", "#/installer/wizard/other", "#/central/settings/unknown", "#/incident/not-an-id", "#/not-found"]) {
    assert.equal(resolveRoute(hash).module, "unknown");
  }
});

test("missing AI infrastructure leaves configured installer and central usable", () => {
  const config = { modules: {
    agent: { enabled: true, ready: false, error: "AI service is not deployed" },
    installer: { enabled: true, can_write: false },
    central: { enabled: true, role: "viewer" },
  } };
  assert.equal(moduleCapability(config, "agent").ready, false);
  assert.equal(moduleCapability(config, "installer").ready, true);
  assert.equal(moduleCapability(config, "installer").can_write, false);
  assert.equal(moduleCapability(config, "central").role, "viewer");
});

test("legacy local config exposes only the original AI service", () => {
  assert.equal(moduleCapability({ mode: "local" }, "agent").ready, true);
  assert.equal(moduleCapability({ mode: "local" }, "installer").enabled, false);
  assert.equal(moduleCapability(null, "central").loading, true);
});

test("a central unsaved-edit guard can cancel cross-module navigation", () => {
  const target = new EventTarget();
  target.location = { hash: "#/central/settings/monitoring" };
  const guard = (event) => event.preventDefault();
  target.addEventListener("console-before-navigation", guard);
  assert.equal(navigate("#/installer/overview", target), false);
  assert.equal(target.location.hash, "#/central/settings/monitoring");
  target.removeEventListener("console-before-navigation", guard);
  assert.equal(navigate("#/fleet", target), true);
  assert.equal(target.location.hash, "#/fleet");
});

function browserTarget(hash = "#/central/settings/monitoring") {
  const target = new EventTarget();
  target.location = new URL(`http://localhost:8793/${hash}`);
  target.history = {
    state: { retained: true },
    replaceState(state, title, url) {
      assert.deepEqual(state, { retained: true });
      target.location = new URL(url, target.location);
    },
  };
  return target;
}

test("native hash navigation cancellation restores the URL and keeps the active editor mounted", () => {
  const target = browserTarget();
  const accepted = target.location.href;
  const changes = [];
  const stop = watchHash((hash) => changes.push(hash), target);
  target.addEventListener("console-before-navigation", (event) => event.preventDefault());
  for (const hash of ["#/home", "#/installer/overview", "#/central/settings/scope"]) {
    target.location.hash = hash; // 뒤로/앞으로 또는 주소 표시줄이 먼저 URL을 변경한 상태
    target.dispatchEvent(new Event("hashchange"));
    assert.equal(target.location.href, accepted);
    assert.deepEqual(changes, []);
  }
  stop();
});

test("approved menu navigation prompts once and later native navigation asks again", () => {
  const target = browserTarget();
  const changes = [];
  let prompts = 0;
  let allowed = true;
  target.addEventListener("console-before-navigation", (event) => {
    prompts += 1;
    if (!allowed) event.preventDefault();
  });
  const stop = watchHash((hash) => changes.push(hash), target);
  assert.equal(navigate("#/installer/overview", target), true);
  target.dispatchEvent(new Event("hashchange"));
  assert.equal(prompts, 1);
  assert.deepEqual(changes, ["#/installer/overview"]);
  allowed = false;
  target.location.hash = "#/central/settings/scope";
  target.dispatchEvent(new Event("hashchange"));
  assert.equal(prompts, 2);
  assert.equal(target.location.hash, "#/installer/overview");
  assert.deepEqual(changes, ["#/installer/overview"]);
  stop();
});

test("native confirmed navigation advances the accepted URL; same-route clicks and cleanup do not prompt", () => {
  const target = browserTarget();
  const changes = [];
  let prompts = 0;
  target.addEventListener("console-before-navigation", () => { prompts += 1; });
  const stop = watchHash((hash) => changes.push(hash), target);
  assert.equal(navigate(target.location.hash, target), true);
  assert.equal(prompts, 0);
  target.location.hash = "#/central/settings/scope";
  target.dispatchEvent(new Event("hashchange"));
  assert.deepEqual(changes, ["#/central/settings/scope"]);
  assert.equal(prompts, 1);
  stop();
  target.location.hash = "#/home";
  target.dispatchEvent(new Event("hashchange"));
  assert.equal(prompts, 1);
});
