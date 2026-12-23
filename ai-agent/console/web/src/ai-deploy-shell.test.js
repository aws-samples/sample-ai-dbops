// AI 스택 배포 화면이 공통 셸에 붙는 부분의 검사:
//   1) 경로 해석 (새 경로 다섯 개, 잘못된 경로 여덟 개, 기존 경로는 그대로)
//   2) App.jsx: 메뉴 항목과 화면 분기의 순서 (앞뒤 줄의 내용은 보지 않는다: 이 두 파일은 다른 기능도 고친다)
//   3) 새 파일의 CSP·번들 규칙: 인라인 스타일·원시 HTML·외부 주소·후방 탐색 없음, 새 CSS 없음, 화면 코드는 예시 파일을 가져오지 않음
// App.jsx 와 shell-model.js 에 줄을 끼워 넣기만 했다는 것은 이 변경에 대한 사실이지 두 파일이 지켜야 할 규칙이 아니다.
// 그래서 여기서 검사하지 않는다 (git diff --numstat 로 확인해 통합 기록에 적었다).
import test, { after } from "node:test";
import assert from "node:assert/strict";
import { copyFileSync, existsSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolveRoute } from "./shell-model.js";
import { AI_DEPLOY_HOME, AI_DEPLOY_HREF, jobHref } from "./ai-deploy-model.js";
import * as fx from "./ai-deploy-fixtures.js";

const SRC = dirname(fileURLToPath(import.meta.url));
const WEB = dirname(SRC);
const PAGE_FILES = ["pages/AiDeploy.jsx", ...["StatusPanel", "DeployWizard", "PlanPreview", "CheckList", "TypedConfirmModal", "JobPanel", "JobHistory",
  "RemovePanel"].map((n) => `components/aideploy/${n}.jsx`)];
const NEW_FILES = [...PAGE_FILES, "ai-deploy-model.js", "ai-deploy-fixtures.js"];
const TEST_FILES = ["ai-deploy-model.test.js", "ai-deploy-shell.test.js", "ai-deploy-render.test.js"];
const read = (name) => readFileSync(join(SRC, name), "utf8");
const HUNK_START = "    // AI 스택 배포: 상태·마법사·작업·제거 화면이 모두 같은 메뉴 항목에 속한다 (화면 로직은 ai-deploy-model.js)";

const temporary = [];
after(() => { for (const dir of temporary) rmSync(dir, { recursive: true, force: true }); });

// ───────────────────────── 1) 경로 ─────────────────────────

const route = (sub, id, hash) => ({ module: "agent", page: "ai-deploy", sub, id, hash, activeHref: "#/ai-deploy" });

test("the five AI stack deployment routes resolve to one page and keep one navigation entry active", () => {
  const J = fx.JOB_ID;
  assert.deepEqual(resolveRoute("#/ai-deploy"), route("status", null, "#/ai-deploy"));
  assert.deepEqual(resolveRoute("#/ai-deploy/wizard"), route("wizard", null, "#/ai-deploy/wizard"));
  assert.deepEqual(resolveRoute("#/ai-deploy/jobs"), route("jobs", null, "#/ai-deploy/jobs"));
  assert.deepEqual(resolveRoute(`#/ai-deploy/jobs/${J}`), route("job", J, `#/ai-deploy/jobs/${J}`));
  assert.deepEqual(resolveRoute("#/ai-deploy/remove"), route("remove", null, "#/ai-deploy/remove"));
  // 화면이 만드는 링크가 모두 이 경로로 해석된다
  assert.equal(AI_DEPLOY_HOME, "#/ai-deploy");
  assert.deepEqual(["status", "wizard", "jobs", "remove"].map((k) => resolveRoute(AI_DEPLOY_HREF[k]).sub), ["status", "wizard", "jobs", "remove"]);
  assert.deepEqual([resolveRoute(jobHref(J)).sub, resolveRoute(jobHref(fx.REMOVE_JOB_ID)).id], ["job", fx.REMOVE_JOB_ID]);
  assert.equal(resolveRoute(jobHref("not-a-job-id")).sub, "jobs");
  assert.equal(resolveRoute(AI_DEPLOY_HREF.investigations).page, "investigations");
});

test("malformed deployment routes are unknown, never another screen", () => {
  const J = fx.JOB_ID;
  for (const hash of ["#/ai-deploy/", "#/ai-deploy/x", `#/ai-deploy/wizard/${J}`, `#/ai-deploy/remove/${J}`, "#/ai-deploy/jobs/abc", `#/ai-deploy/jobs/${J}/x`,
    "#/ai-deployx", "#/ai-deploy?x=1"]) {
    assert.deepEqual(resolveRoute(hash), { module: "unknown", page: "unknown", hash, activeHref: "" }, hash);
  }
  // 그 밖의 변형도 다른 화면으로 가지 않는다
  for (const hash of ["#/ai-deploy/status", "#/ai-deploy/job", `#/ai-deploy/job/${J}`, "#/ai-deploy/jobs/", `#/ai-deploy/jobs/${J.toUpperCase()}`,
    `#/ai-deploy/jobs/${J}?x=1`, "#/ai-deploy/wizard?step=3", "#/ai-deploy/WIZARD", "#/ai_deploy", "#/ai-deploy/jobs/../status",
    `#/ai-deploy/jobs/${J.slice(0, -1)}`, `#/ai-deploy/jobs/${J}0`]) {
    assert.equal(resolveRoute(hash).module, "unknown", hash);
  }
});

const EXISTING_ROUTES = ["#/home", "#", "#/", "", "#/investigations", "#/new", "#/fleet", "#/fleet/abc-1", "#/fleet/example-postgresql-cluster", "#/prevention", "#/lab",
  "#/appsignals", "#/appsignals/dependencies", "#/appsignals/slo", "#/appsignals/traces", "#/appsignals/service/order-api",
  "#/appsignals/traces?service=order-api&filter=fault", "#/appsignals/unknown", "#/incident/INC-20261117T023456Z-abcdef12", "#/incident/x",
  "#/installer", "#/installer/overview", "#/installer/wizard", "#/installer/install", "#/installer/jobs", "#/installer/jobs/x", "#/installer/installations/c1",
  "#/installer/nope", "#/installer/wizard/x", "#/central", "#/central/settings/monitoring", "#/central/settings/nope", "#/central/catalog", "#/central/health",
  "#/nope", "#/fleet/a/b", "#/lab/x", "#/investigations?x=1"];

test("the routes that existed before resolve exactly as before", async () => {
  // 고정된 기대값 (git 이력과 무관하게 항상 본다)
  const id = "INC-20261117T023456Z-abcdef12";
  assert.deepEqual(resolveRoute(`#/incident/${id}`), { module: "agent", page: "incident", id, hash: `#/incident/${id}`, activeHref: "#/investigations" });
  assert.deepEqual(resolveRoute("#/fleet/abc-1"), { module: "agent", page: "health", id: "abc-1", hash: "#/fleet/abc-1", activeHref: "#/fleet" });
  for (const hash of ["#/investigations", "#/fleet"]) {
    assert.deepEqual(resolveRoute(hash), { module: "agent", page: hash.slice(2), hash, activeHref: hash });
  }
  assert.deepEqual(resolveRoute("#/new"), { module: "agent", page: "new", hash: "#/new", activeHref: "#/investigations" });
  assert.deepEqual(resolveRoute("#/appsignals/slo"), { module: "agent", page: "appsignals", sub: "slo", id: null, hash: "#/appsignals/slo", activeHref: "#/appsignals" });
  assert.deepEqual(resolveRoute("#/installer/install"), { module: "installer", page: "install", hash: "#/installer/install", activeHref: "#/installer/wizard" });
  assert.deepEqual(resolveRoute("#/central"),
    { module: "central", page: "monitoring", hash: "#/central/settings/monitoring", activeHref: "#/central/settings/monitoring" });
  assert.deepEqual(resolveRoute(""), { module: "home", page: "home", hash: "#/home", activeHref: "#/home" });
  assert.deepEqual(resolveRoute("#/nope"), { module: "unknown", page: "unknown", hash: "#/nope", activeHref: "" });

  // 끼워 넣은 다섯 줄을 뺀 shell-model.js 와 같은 결과를 낸다
  const source = read("shell-model.js").split("\n");
  const at = source.indexOf(HUNK_START);
  assert.ok(at > 0, "shell-model.js 에 끼워 넣은 블록이 있다");
  const stripped = [...source.slice(0, at), ...source.slice(at + 5)].join("\n");
  assert.doesNotMatch(stripped, /ai-deploy/);
  const dir = realpathSync(mkdtempSync(join(tmpdir(), "aideploy-shell-")));
  temporary.push(dir);
  for (const name of readdirSync(SRC)) if (/\.js$/.test(name) && !/\.test\.js$/.test(name)) copyFileSync(join(SRC, name), join(dir, name));
  writeFileSync(join(dir, "shell-model.js"), stripped);
  writeFileSync(join(dir, "package.json"), '{"type":"module"}');
  const before = await import(pathToFileURL(join(dir, "shell-model.js")).href);
  for (const hash of EXISTING_ROUTES) assert.deepEqual(resolveRoute(hash), before.resolveRoute(hash), hash);
  // 끼워 넣기 전에는 새 경로가 모두 "없는 화면"이었다
  for (const hash of ["#/ai-deploy", "#/ai-deploy/wizard", "#/ai-deploy/jobs", `#/ai-deploy/jobs/${fx.JOB_ID}`, "#/ai-deploy/remove"]) {
    assert.equal(before.resolveRoute(hash).module, "unknown", hash);
  }
});

// ───────────────────────── 2) App.jsx ─────────────────────────

test("App.jsx: the link is the first item of the AI section, the page branch precedes the connection branches", () => {
  const app = read("App.jsx");
  const at = (text) => { const i = app.indexOf(text); assert.ok(i >= 0, text); return i; };
  // 메뉴: "AI 장애 대응" 구역의 맨 위 (AI 스택을 먼저 배포해야 나머지 화면을 쓸 수 있다). 2026-12-12 까지는 애플리케이션 링크 뒤였다
  const link = at('{ type: "link", text: t("AI 스택 배포"), href: "#/ai-deploy" }');
  assert.ok(at('text: t("AI 장애 대응")') < link);
  for (const later of ['href: "#/investigations"', 'href: "#/fleet"', 'href: "#/appsignals"']) assert.ok(link < at(later), later);
  // 애드온 설치의 하위 메뉴는 늘 보이는 link-group 이다 (펼침 그룹은 다른 화면으로 가면 접혔다: 2026-12-12 실제 콘솔에서 확인)
  assert.ok(at('{ type: "link-group", text: t("애드온 설치"), href: "#/installer/addons",') < at('text: t("AI 장애 대응")'));
  assert.ok(!app.includes('type: "expandable-link-group"'));
  assert.ok(at('href: "#/ai-deploy"') < at('text: t("중앙 관리")'));
  assert.equal(app.split('href: "#/ai-deploy"').length, 2, "메뉴 항목은 하나");
  assert.equal(resolveRoute("#/ai-deploy").activeHref, "#/ai-deploy");

  // 화면 분기: 없는 화면 분기 뒤, 설정 확인 중(!config)·연결 안 됨(!capability.ready) 분기 앞, config 가 있을 때만
  const branch = 'else if (config && route.page === "ai-deploy") content = <AiDeploy route={route} config={config} notify={notify} reloadConfig={reload} />;';
  assert.ok(at('route.module === "unknown") content') < at(branch));
  assert.ok(at(branch) < at("else if (!config) content"));
  assert.ok(at(branch) < at("else if (!capability.ready"));
  assert.ok(at(branch) < at('route.module === "installer") content'));
  assert.match(app, /^import AiDeploy from "\.\/pages\/AiDeploy\.jsx";$/m);
});

test("the page takes its sub-view from the resolved route and does not parse the hash again", () => {
  const page = read("pages/AiDeploy.jsx");
  assert.match(page, /route\.sub/);
  assert.match(page, /route\.id/);
  assert.match(page, /export default function AiDeploy\(\{ route, config, notify, reloadConfig \}\)/);
  for (const file of PAGE_FILES) {
    assert.doesNotMatch(read(file), /location\.hash|route\.hash|window\.location|hashchange|\.split\("\/"\)/, file);
  }
  // 다섯 화면을 모두 다룬다
  for (const sub of ["status", "wizard", "jobs", "job", "remove"]) assert.match(page, new RegExp(`sub === "${sub}"`), sub);
});

// ───────────────────────── 3) 새 파일의 규칙 ─────────────────────────

test("new files: no inline style, raw HTML, external address, lookbehind or new CSS", () => {
  for (const file of [...NEW_FILES, ...TEST_FILES]) assert.ok(existsSync(join(SRC, file)), file);
  const allowedClasses = new Set(["joblog", "yaml", "md-list", "md"]);
  for (const file of NEW_FILES) {
    const source = read(file);
    assert.doesNotMatch(source, /\bstyle\s*=/, `${file}: 인라인 스타일`);
    assert.doesNotMatch(source, /dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML|document\.write/, `${file}: 원시 HTML`);
    assert.doesNotMatch(source, /https?:\/\/|["'`]\/\/[a-z]/i, `${file}: 외부 주소`);
    assert.doesNotMatch(source, /<script|<iframe|<link\b|<img\b|javascript:|\beval\(|new Function\(/, `${file}: 스크립트·외부 리소스`);
    assert.doesNotMatch(source, /\(\?<[=!]/, `${file}: 후방 탐색`);
    assert.doesNotMatch(source, /\.css["']|styled|createGlobalStyle/, `${file}: 새 CSS`);
    assert.doesNotMatch(source, /localStorage|sessionStorage|document\.cookie/, `${file}: 브라우저 저장소`);
    for (const m of source.matchAll(/className=(?:"([^"]*)"|\{[^}]*\})/g)) {
      assert.ok(m[1] !== undefined, `${file}: className 은 고정 문자열이어야 한다`);
      for (const cls of m[1].split(/\s+/).filter(Boolean)) assert.ok(allowedClasses.has(cls), `${file}: 새 CSS 클래스 ${cls}`);
    }
  }
  // 다시 쓰는 클래스는 이미 번들에 있다: .md-list 는 styles.css, .joblog · .yaml 은 설치 화면의 styles.css (UnifiedInstaller.jsx 가 가져온다)
  assert.match(read("styles.css"), /^\.md-list \{/m);
  assert.match(read("styles.css"), /^\.md \{[^}]*overflow-wrap: anywhere/m);      // 긴 낱말도 줄을 바꾼다 (단계 표의 스택 · 내용 칸)
  const installer = readFileSync(join(WEB, "../../../installer/console/web/src/styles.css"), "utf8");
  assert.match(installer, /^\.joblog \{/m);
  assert.match(installer, /^\.yaml \{/m);
  assert.match(read("App.jsx"), /import UnifiedInstaller from "@installer-ui\/UnifiedInstaller\.jsx";/);
});

test("the logic module is plain JavaScript: no import, no JSX, no browser API", () => {
  const model = read("ai-deploy-model.js");
  // the one import is the text function of the screen language (i18n.js, plain JavaScript as well)
  assert.doesNotMatch(model.replace('import { t } from "./i18n.js";', ""), /^\s*import\s/m);
  assert.doesNotMatch(model, /\brequire\(/);
  assert.doesNotMatch(model, /<\/[A-Za-z]|\/>/, "JSX");
  assert.doesNotMatch(model, /\b(window|document|location|navigator|history|fetch|setTimeout|setInterval)\b/);
  for (const name of ["AI_DEPLOY_HOME", "viewState", "actionsFor", "stepForField", "sortChecks", "confirmMatches", "appendLog"]) {
    assert.match(model, new RegExp(`^export (const|function) ${name}\\b`, "m"), name);
  }
  const fixtures = read("ai-deploy-fixtures.js");
  assert.doesNotMatch(fixtures, /^\s*import\s/m);
});

test("page files reuse the shared pieces and never import the fixtures", () => {
  const importers = (needle) => PAGE_FILES.filter((file) => read(file).includes(needle));
  for (const file of [...PAGE_FILES, "ai-deploy-model.js", "App.jsx", "shell-model.js"]) assert.doesNotMatch(read(file), /ai-deploy-fixtures/, file);
  // 다시 쓰는 것: api (api.js), 조회 재시도(startPolling), 상태 표시(StateBadge), 고친 입력의 오류 지우기(field-errors)
  assert.deepEqual(importers('from "@installer-ui/polling.js"'), ["components/aideploy/JobPanel.jsx", "components/aideploy/JobHistory.jsx"]);
  assert.deepEqual(importers('from "@installer-ui/components/StateBadge.jsx"'),
    ["components/aideploy/StatusPanel.jsx", "components/aideploy/JobPanel.jsx", "components/aideploy/JobHistory.jsx"]);
  assert.deepEqual(importers('from "@installer-ui/field-errors.js"'), ["components/aideploy/DeployWizard.jsx"]);
  for (const file of PAGE_FILES) {
    const source = read(file);
    // 설치 화면의 전송 계층(@installer-ui/api.js)과 ConfirmModal 은 쓰지 않는다. 서버 호출은 api.js 의 api 하나로만 한다
    assert.doesNotMatch(source, /@installer-ui\/api\.js|@installer-ui\/components\/ConfirmModal|@central-ui/, file);
    assert.doesNotMatch(source, /\bfetch\(|XMLHttpRequest|EventSource|WebSocket/, file);
    for (const m of source.matchAll(/from "(@installer-ui\/[^"]+)"/g)) {
      assert.ok(["@installer-ui/polling.js", "@installer-ui/components/StateBadge.jsx", "@installer-ui/field-errors.js"].includes(m[1]), `${file}: ${m[1]}`);
    }
  }
  assert.match(read("components/aideploy/JobPanel.jsx"), /<pre ref=\{preRef\} className="joblog">/);
  assert.match(read("components/aideploy/PlanPreview.jsx"), /<pre className="yaml">/);
  // 모델·등급을 고르는 칸은 없다 (고정 템플릿의 기본값)
  assert.doesNotMatch(read("components/aideploy/DeployWizard.jsx"), /MODEL_ID|model_id|WORKSHOP_GRADE|default_grade/);
});

test("no real identifier shape in the new files, fixtures included", () => {
  const allowed = new Set(["111122223333", "123456789012", "000000000000"]);
  for (const file of [...NEW_FILES, ...TEST_FILES]) {
    const source = read(file);
    for (const m of source.matchAll(/(?:^|[^0-9A-Za-z-])(\d{12})(?![0-9A-Za-z])/g)) assert.ok(allowed.has(m[1]), `${file}: 12자리 숫자 ${m[1]}`);
    assert.doesNotMatch(source, /arn:aws:[a-z0-9-]+:[a-z0-9-]*:\d{12}/, `${file}: 계정이 든 ARN`);
    assert.doesNotMatch(source, /(?:^|[^0-9.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?!\.?\d)/, `${file}: 사설 IP`);
    assert.doesNotMatch(source, /(?:AKIA|ASIA)[0-9A-Z]{16}/, `${file}: 액세스 키`);
    assert.doesNotMatch(source, /\.(?:rds|cache)\.amazonaws\.com/, `${file}: DB 호스트 이름`);
  }
});
