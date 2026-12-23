import test from "node:test";
import assert from "node:assert/strict";
import { baseInstalled, hiddenInUnified, ADDON_PAGES, addonMenu, addonPath, addonOfJob, waitingDatabases } from "../src/install-state.js";

test("the wizard offers apply-changes only for the finished install that the open draft describes", () => {
  const session = { base_installed: true, project: "lab-mon", eks: { name: "lab-mon-eks", status: "ACTIVE" } };
  const draft = { project_name: "lab-mon", eks: { cluster_name: "lab-mon-eks" } };
  assert.equal(baseInstalled(session, draft), true);
  // 아직 받지 못한 세션, 끝나지 않은 설치, 다른 프로젝트·클러스터는 모두 '배포'
  assert.equal(baseInstalled(null, draft), false);
  assert.equal(baseInstalled(session, null), false);
  assert.equal(baseInstalled({ ...session, base_installed: false }, draft), false);
  assert.equal(baseInstalled({ ...session, base_installed: undefined }, draft), false);
  assert.equal(baseInstalled(session, { ...draft, project_name: "other" }), false);
  assert.equal(baseInstalled(session, { ...draft, eks: { cluster_name: "other-eks" } }), false);
  assert.equal(baseInstalled({ base_installed: true }, {}), false);
});

test("the legacy AI agent add-on is hidden in the unified console unless this console installed it", () => {
  assert.equal(hiddenInUnified(true, "ai-agent", false), true);
  assert.equal(hiddenInUnified(true, "ai-agent", null), true);       // 확인 불가도 숨긴다
  assert.equal(hiddenInUnified(true, "ai-agent", undefined), true);
  assert.equal(hiddenInUnified(true, "ai-agent", true), false);      // 설치돼 있으면 제거할 수 있게 보인다
  assert.equal(hiddenInUnified(false, "ai-agent", false), false);    // 단독 설치 콘솔은 그대로
  assert.equal(hiddenInUnified(undefined, "ai-agent", false), false);
  for (const id of ["custom-metrics", "central-sync", "network", "auto-discovery", "daily-reporting", "multi-account", "app-signals"])
    assert.equal(hiddenInUnified(true, id, false), false, id);
});

test("every add-on has its own page; the unified console menu leaves the legacy AI agent out", () => {
  assert.equal(new Set(ADDON_PAGES.map((a) => a.id)).size, ADDON_PAGES.length);
  assert.deepEqual(addonMenu(false).map((a) => a.id), ADDON_PAGES.map((a) => a.id));
  assert.deepEqual(addonMenu(true).map((a) => a.id),
    ["custom-metrics", "central-sync", "network", "auto-discovery", "daily-reporting", "multi-account", "app-signals"]);
  // 주소: 목록, 애드온 페이지, 다른 EKS 를 보고 있을 때
  assert.equal(addonPath(""), "/addons");
  assert.equal(addonPath("auto-discovery"), "/addons/auto-discovery");
  assert.equal(addonPath("app-signals", "team-a eks"), "/addons/app-signals?cluster=team-a%20eks");
  assert.equal(addonPath("", "lab-mon-eks"), "/addons?cluster=lab-mon-eks");
});

test("a finished job goes back to the page of the add-on that started it", () => {
  assert.equal(addonOfJob({ addon: "auto-discovery" }), "auto-discovery");
  assert.equal(addonOfJob({ addon: "app-signals" }), "app-signals");
  // 애드온 페이지가 없는 작업은 애드온 목록으로 간다: 마법사 5단계의 변경 적용, 앱 등록
  assert.equal(addonOfJob({ addon: "base-config" }), "");
  assert.equal(addonOfJob({ addon: "app-registration" }), "");
  assert.equal(addonOfJob(undefined), "");
});

test("databases skipped for missing credentials: other accounts are labelled and get their own instruction", () => {
  const own = "111122223333", other = "444455556666";
  const local = { engine: "mysql", identifier: "labdb-mysql", account: own, region: "ap-northeast-2" };
  const remote = { engine: "aurora-mysql", identifier: "tgtdb-mysql-1", account: other, region: "ap-northeast-2" };
  // 이 계정의 DB만: 예전과 같은 문장, 계정 번호를 붙이지 않는다
  let w = waitingDatabases([local], own);
  assert.deepEqual(w.labels, ["labdb-mysql"]);
  assert.equal(w.how, "수집하려면 '모니터링 계정 만들기'에서 그 DB의 계정을 만드세요. ");
  // 다른 계정의 DB만: '모니터링 계정 만들기'로 보내지 않는다
  w = waitingDatabases([remote], own);
  assert.deepEqual(w.labels, ["tgtdb-mysql-1 (계정 444455556666)"]);
  assert.ok(!w.how.includes("에서 계정을 만드세요"));
  assert.ok(w.how.includes("그 계정의 Secrets Manager에 /db-monitoring/<DB 식별자>/credentials 비밀"));
  // 섞여 있을 때: 두 안내가 모두 나온다
  w = waitingDatabases([local, remote], own);
  assert.deepEqual(w.labels, ["labdb-mysql", "tgtdb-mysql-1 (계정 444455556666)"]);
  assert.ok(w.how.startsWith("이 계정의 DB는 '모니터링 계정 만들기'에서 계정을 만드세요. 다른 계정의 DB는"));
  // 계정을 모르는 항목, 이 콘솔의 계정을 아직 모를 때: 이 계정의 DB로 본다 (예전 문장)
  assert.equal(waitingDatabases([{ identifier: "x", account: "" }], own).how, waitingDatabases([local], own).how);
  assert.deepEqual(waitingDatabases([remote], undefined).labels, ["tgtdb-mysql-1"]);
  assert.deepEqual(waitingDatabases(undefined, own), { labels: [], own: false, other: false, how: "" });
});
