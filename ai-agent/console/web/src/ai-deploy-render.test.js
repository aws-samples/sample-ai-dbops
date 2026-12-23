// AI 스택 배포 화면 조각을 예시 응답으로 실제로 그려 본다 (Vite 의 SSR 변환 + react-dom/server; 브라우저 없음).
// 앞선 예: appsignals-shell.test.js. 그 변환기는 vite.config.js 를 읽지 않으므로 @installer-ui 별칭을 여기서 준다.
//   1) 상태 화면: 명세 9.3 의 행마다 문구와 버튼(있는지, 꺼져 있는지)
//   2) 확인 창: 문구가 틀리면 실행 버튼이 꺼지고 맞으면 켜진다
//   3) 마법사의 검토 단계: 오류 점검이 있으면 배포 버튼이 꺼지고 없으면 켜진다. 나머지 단계의 안내 문구
//   4) 작업 화면, 작업 기록, 제거 화면
// Cloudscape 의 Modal 은 포털로 그려 서버 렌더링에서는 비어 있다. 그래서 확인 창은 본문·버튼 조각(ConfirmBody, ConfirmFooter)을 그린다.
import test, { after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, realpathSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";
import { ROLE_COMMA_ERROR, TEXT, actionsFor, errorsForStep, planLines, viewState } from "./ai-deploy-model.js";
import * as fx from "./ai-deploy-fixtures.js";

const SRC = dirname(fileURLToPath(import.meta.url));
const WEB = dirname(SRC);

const temporary = [];
function scratch(prefix) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), prefix)));
  temporary.push(dir);
  return dir;
}

// Vite 로 JSX·Cloudscape(CSS import 포함)를 Node 에서 읽을 수 있게 바꾼다. 빌드 산출물(dist)은 건드리지 않는다.
// 별칭과 dedupe 는 vite.config.js 와 같다: 설치 화면의 조각도 이 패키지의 React·Cloudscape 한 벌을 쓴다.
async function renderer(root) {
  const server = await createServer({
    configFile: false, root, cacheDir: scratch("aideploy-vite-"), logLevel: "silent", appType: "custom",
    esbuild: { jsx: "automatic" },
    resolve: {
      alias: { "@installer-ui": join(root, "../../../installer/console/web/src") },
      dedupe: ["react", "react-dom", "@cloudscape-design/components", "@cloudscape-design/chat-components", "@cloudscape-design/global-styles",
        "@cloudscape-design/design-tokens"],
    },
    server: { middlewareMode: true, hmr: false, watch: null, ws: false },
    optimizeDeps: { noDiscovery: true, include: [] },
    ssr: { noExternal: [/^@cloudscape-design\//] },
  });
  return { load: (path) => server.ssrLoadModule(path), close: () => server.close() };
}

// react-dom/server 는 useLayoutEffect 경고를 console.error 로 낸다 (Cloudscape 내부). 그 경고만 가린다.
function markup(component, props) {
  const saved = console.error;
  console.error = (...args) => { if (!String(args[0]).includes("useLayoutEffect")) saved(...args); };
  try {
    return renderToStaticMarkup(createElement(component, props));
  } finally {
    console.error = saved;
  }
}

const text = (html) => html.replace(/<[^>]+>/g, " ").replace(/&quot;/g, '"').replace(/&amp;/g, "&").replace(/&gt;/g, ">").replace(/&lt;/g, "<")
  .replace(/&#x27;/g, "'").replace(/\s+/g, " ").trim();
const HIDDEN = /<span[^>]*\shidden=""[^>]*>([\s\S]*?)<\/span>/;
// 그려진 <button> 들: 글자, 꺼져 있는지, 꺼진 이유(disabledReason)
function buttons(html) {
  return [...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)].map(([, attrs, inner]) => ({
    label: text(inner.replace(new RegExp(HIDDEN.source, "g"), "")),
    disabled: /\sdisabled=""/.test(attrs) || /\saria-disabled="true"/.test(attrs),
    reason: text((inner.match(HIDDEN) || [])[1] || ""),
  }));
}
const button = (html, label) => buttons(html).find((b) => b.label === label);
// 주 버튼(variant="primary")의 글자
const primaryLabels = (html) => [...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)]
  .filter(([, attrs]) => /class="[^"]*variant-primary/.test(attrs))
  .map(([, , inner]) => text(inner.replace(new RegExp(HIDDEN.source, "g"), "")));
const noop = () => {};

const web = await renderer(WEB);
after(async () => {
  await web.close();
  for (const dir of temporary) rmSync(dir, { recursive: true, force: true });
});
const component = async (path, name = "default") => (await web.load(`/src/${path}`))[name];

// ───────────────────────── 1) 상태 화면 ─────────────────────────

test("status panel: every row of the page-state table shows its text and exactly its buttons", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  for (const { row, status, error, buttons: expected } of fx.VIEW_ROWS) {
    const html = markup(StatusPanel, { status, error, onAction: noop, onRecover: noop });
    const shown = text(html);
    const view = viewState(status, error);
    assert.match(shown, /AI 스택 배포/, row);
    assert.ok(shown.includes(view.alert.text), `${row}: ${view.alert.text}`);
    for (const n of view.notices) assert.ok(shown.includes(n.text), `${row}: ${n.text}`);
    assert.deepEqual(buttons(html).map((b) => b.label), expected, row);
    // 예시 응답의 actions 는 표의 버튼을 모두 허용한다
    assert.deepEqual(buttons(html).filter((b) => b.disabled).map((b) => b.label), [], row);
  }
});

test("status panel: route missing, loading and load failure", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  for (const error of [fx.errorRouteMissing, fx.errorAgentUnavailable]) {
    const html = markup(StatusPanel, { status: null, error });
    const shown = text(html);
    assert.match(shown, /이 콘솔 실행 방식에서는 AI 스택 배포를 사용할 수 없습니다 \(통합 콘솔 전용\)\./);
    assert.deepEqual(buttons(html), []);
    assert.doesNotMatch(shown, /not found|CloudFormation 상태|사전 요건|콘솔 연결/);
  }
  // 이전에 받은 상태가 남아 있어도 라우트가 없으면 안내만 보이고 버튼은 없다
  const stale = markup(StatusPanel, { status: fx.statusDeployed, error: fx.errorRouteMissing });
  assert.match(text(stale), /통합 콘솔 전용/);
  assert.deepEqual(buttons(stale), []);
  assert.doesNotMatch(text(stale), /example-env-bootstrap|콘솔 연결/);
  const loading = markup(StatusPanel, { status: null, error: null });
  assert.match(text(loading), /배포 상태를 확인하고 있습니다/);
  assert.deepEqual(buttons(loading), []);
  const failed = markup(StatusPanel, { status: null, error: fx.errorInternal });
  assert.match(text(failed), /배포 상태를 불러오지 못했습니다/);
  assert.doesNotMatch(text(failed), /KeyError|secret detail/);
  assert.deepEqual(buttons(failed).map((b) => b.label), ["다시 시도"]);
});

test("status panel: not deployed explains what will be created and lists what earlier removals left", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  const shown = text(markup(StatusPanel, { status: fx.statusNotDeployed }));
  assert.match(shown, /PostgreSQL·MySQL DB를 조치 대상으로 고른 경우에만 해당 DB에 읽기 전용 계정과 조치 계정을 만듭니다/);
  assert.match(shown, /SQL Server는 조사만 하며 조치 계정을 만들지 않습니다/);
  assert.doesNotMatch(shown, /고른 엔진의 DB에 읽기 전용 계정과 조치 계정을 만듭니다/);
  for (const need of [/AI 스택이 아직 배포되지 않았습니다/, /배포하면 만들어지는 것/, /사전 요건/, /조사 대상은 이 콘솔이 모니터링하는 DB 입니다/, /PostgreSQL 은 17 이상/,
    /콘솔은 그 값을 읽지 않습니다/, /콘솔은 보안 그룹을 바꾸지 않습니다/, /dbops-installers/]) assert.match(shown, need);
  assert.doesNotMatch(shown, /남아 있는 리소스|CloudFormation 상태|콘솔 연결|마지막 작업/);
  const kept = text(markup(StatusPanel, { status: fx.statusNotDeployedRetained }));
  assert.match(kept, /남아 있는 리소스/);
  assert.match(kept, /S3 버킷 example-env-artifacts-example/);
  assert.match(kept, /PostgreSQL example-db-postgresql-cluster 의 DB 계정 example_env_ro, example_env_act/);
  assert.match(kept, /AgentCore 서비스가 만든 로그 그룹/);
  // 설치 권한이 없는 사용자에게는 서버가 남은 리소스를 보내지 않는다 (retained: null): 그 상자가 없다
  const viewer = text(markup(StatusPanel, { status: fx.asViewer({ ...fx.statusNotDeployedRetained, retained: null }) }));
  assert.doesNotMatch(viewer, /남아 있는 리소스|example_env_ro|example-env-artifacts-example/);
});

test("status panel: deploying and removing show the step and the stacks, with cancel as the only button", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  const deploying = markup(StatusPanel, { status: fx.statusDeploying });
  const shown = text(deploying);
  assert.match(shown, /AI 스택을 배포하고 있습니다/);
  assert.match(shown, /진행 중인 작업/);
  assert.match(shown, /\[4\/9\] 기반 스택 \(bootstrap\)/);
  assert.match(shown, /example-env-bootstrap/);
  assert.match(shown, /CREATE_IN_PROGRESS/);
  assert.deepEqual(buttons(deploying), [{ label: "취소", disabled: false, reason: "" }]);
  // 화면(AiDeploy)이 넘겨 준 작업 조각(로그)이 있으면 그것을 그린다
  const withLog = text(markup(StatusPanel, { status: fx.statusDeploying, jobView: createElement("pre", { className: "joblog" }, "로그 한 줄") }));
  assert.match(withLog, /로그 한 줄/);
  // 요청을 보내는 동안에는 다시 누를 수 없다
  assert.equal(button(markup(StatusPanel, { status: fx.statusDeploying, busyAction: "cancel" }), "취소").disabled, true);

  const removing = markup(StatusPanel, { status: fx.statusRemoving });
  assert.match(text(removing), /AI 스택을 제거하고 있습니다/);
  assert.match(text(removing), /\[3\/9\] 인시던트 워크플로 \(workflow\)/);
  assert.match(text(removing), /DELETE_IN_PROGRESS/);
  assert.deepEqual(buttons(removing).map((b) => b.label), ["취소"]);
});

test("status panel: an incomplete deployment shows the failed step with its stack events", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  const html = markup(StatusPanel, { status: fx.statusIncomplete, lastJob: fx.jobFailed });
  const shown = text(html);
  assert.ok(shown.includes(TEXT.failed));
  assert.match(shown, /마지막 작업/);
  assert.match(shown, /\[5\/9\] 진단 도구 · Gateway \(gateway\)/);
  assert.match(shown, /진단 도구 · Gateway \(gateway\) 단계에서 실패했습니다\./);
  assert.match(shown, /DiagFunction \(AWS::Lambda::Function\) CREATE_FAILED: Resource handler returned message/);
  assert.match(shown, /exit 255/);
  assert.match(shown, /건너뜀/);                             // 실패 뒤의 단계
  assert.match(shown, /ROLLBACK_COMPLETE/);
  assert.match(shown, /이 콘솔이 배포/);
  assert.match(shown, /없음/);
  assert.match(shown, /AI 스택의 DB 접두사와 콘솔 시작 접두사는 다릅니다\./);
  assert.match(shown, /중앙 관리의 인시던트 보기는 콘솔 시작 접두사 dbops-monitoring 를 계속 씁니다\./);
  assert.match(html, /href="#\/ai-deploy\/jobs\/20261118T031502Z-4d5e6f"/);
  // 다른 작업의 결과는 붙이지 않는다
  assert.doesNotMatch(text(markup(StatusPanel, { status: fx.statusIncomplete, lastJob: fx.jobRemoved })), /DiagFunction|AI 스택을 제거했습니다/);
  assert.ok(text(markup(StatusPanel, { status: fx.statusIncompleteInterrupted })).includes(TEXT.interrupted));
  assert.match(text(markup(StatusPanel, { status: fx.statusIncompleteInterrupted })), /중단됨/);
});

test("status panel: after a removal that did not finish, removal is the primary action and nothing says 're-run'", async () => {
  // 실패·취소·중단된 제거 뒤에 "다시 실행"(= 배포)을 주 버튼으로 내면, 지우던 운영자가 방금 지운 스택을 다시 만들게 된다
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  for (const [status, sentence] of [[fx.statusRemovalFailed, TEXT.removeFailed], [fx.statusRemovalCancelled, TEXT.removeCancelled],
    [fx.statusRemovalInterrupted, TEXT.removeInterrupted]]) {
    const html = markup(StatusPanel, { status });
    const shown = text(html);
    assert.ok(shown.includes(sentence), status.job.last.status);
    assert.deepEqual(buttons(html).map((b) => [b.label, b.disabled]), [["제거 이어서 실행", false], ["다시 배포", false]]);
    assert.deepEqual(primaryLabels(html), ["제거 이어서 실행"]);
    assert.equal(button(html, "다시 실행"), undefined);
    assert.doesNotMatch(shown, /다시 실행하세요|다시 실행하면/);
    assert.match(shown, /AI 스택 제거/);                              // 마지막 작업이 제거였다는 것이 보인다
    assert.match(shown, /DELETE_FAILED/);
  }
  assert.doesNotMatch(text(markup(StatusPanel, { status: fx.statusRemovalCancelled })), /실패했습니다/);
  // 배포가 실패한 경우에는 전과 같이 "다시 실행"이 주 버튼이다. 취소한 배포는 실패라고 하지 않는다
  assert.deepEqual(primaryLabels(markup(StatusPanel, { status: fx.statusIncomplete })), ["다시 실행"]);
  const cancelled = text(markup(StatusPanel, { status: fx.statusIncompleteCancelled }));
  assert.ok(cancelled.includes(TEXT.cancelled));
  assert.doesNotMatch(cancelled, /마지막 배포가 실패했습니다/);
});

test("status panel: deployed shows stacks, connection and deployment facts; warnings for no connection and no targets", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  const html = markup(StatusPanel, { status: fx.statusDeployed });
  const shown = text(html);
  assert.match(shown, /AI 스택이 배포됐고 콘솔이 연결됐습니다/);
  for (const name of ["example-env-ai-deployer", "example-env-bootstrap", "example-env-gateway", "example-env-harness", "example-env-executor",
    "example-env-workflow", "example-env-appsignals-mcp"]) assert.ok(shown.includes(name), name);
  assert.equal((shown.match(/이 콘솔이 배포(?!한)/g) || []).length, 6);      // 스택 표의 소유 칸 (설명 문장 제외)
  assert.match(shown, /콘솔 연결/);
  assert.match(shown, /조사 대상 4개/);
  assert.match(shown, /지표 \(AMP\) 연결됨/);
  assert.match(shown, /배포 정보/);
  assert.match(shown, /AI 스택 엔진은 에이전트가 사용할 수 있는 엔진 목록이며 조사 대상이나 조치 계정을 만든 DB 목록은 아닙니다/);
  assert.match(shown, /SQL Server는 조사만 하고, PostgreSQL과 MySQL은 DB를 고른 경우에만 조치 계정을 만들 수 있습니다/);
  assert.doesNotMatch(shown, /조치 계정을 만든 DB 목록은 아닙니다[^<]*계정을 만듭니다/);
  assert.match(shown, /20261118T031500Z-1a2b3c/);
  assert.match(shown, /기존 인프라 Export 사용/);
  assert.match(shown, /cognito:operator@example\.com#0a1b2c3d/);
  assert.match(shown, /2026-11-18 12:41:12 KST/);            // 콘솔 표시 시간은 한국 표준시
  assert.equal(button(html, "AI 연결 새로 고침").disabled, false);

  const offline = markup(StatusPanel, { status: fx.statusDeployedNotConnected });
  assert.match(text(offline), /AI 스택은 배포됐지만 콘솔이 아직 연결되지 않았습니다\./);
  assert.match(text(offline), /AI 백엔드 연결 안 됨/);
  assert.equal(button(offline, "조사 화면으로"), undefined);
  assert.match(text(markup(StatusPanel, { status: fx.statusDeployedZeroTargets })), /접두사 example-db 로 시작하는 DB가 없어 조사 대상이 없습니다\./);
  assert.match(text(markup(StatusPanel, { status: fx.statusDeployedPrefixDiffers })),
    /중앙 관리의 인시던트 보기는 콘솔 시작 접두사 dbops-monitoring 를 계속 씁니다\./);
  const adopted = markup(StatusPanel, { status: fx.statusDeployedNoInputs });
  assert.match(text(adopted), /가져온 배포는 입력 값 기록이 없어 다시 실행할 수 없습니다\. 제거한 뒤 새로 배포하세요\./);
  assert.match(text(adopted), /가져온 배포/);
  assert.deepEqual(buttons(adopted).map((b) => b.label), ["AI 연결 새로 고침", "제거"]);
});

test("status panel: policy bundle shows verified and pending states, never stale applied status", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  const hash = "a".repeat(64);
  const deployed = { status: "deployed", sha256: hash, deployed_at: "2026-12-01T00:30:00Z" };
  const render = (bundle, error = null) => text(markup(StatusPanel, {
    status: { ...fx.statusDeployed, activity_policy_bundle: bundle }, error,
  }));
  assert.match(render(deployed), /활동 정책: 실행기 반영됨.*마지막 콘솔 배포 기준/);
  assert.match(render({ status: "redeploy_required", sha256: hash }), /승인됨, 실행기 재배포 필요/);
  assert.match(render({ status: "none" }), /번들 없음/);
  assert.match(render({ status: "unavailable" }), /적용 확인 불가/);
  const stale = render(deployed, fx.errorInternal);
  assert.match(stale, /마지막 상태 새로고침 실패/);
  assert.doesNotMatch(stale, /실행기 반영됨/);
  assert.doesNotMatch(render({ status: "unavailable", code_key: "private-code-key" }), /private-code-key/);
});

test("status panel: a button the server does not allow is rendered disabled with the server's reason", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  const status = { ...fx.statusDeployed, actions: { deploy: false, remove: false, reconnect: true, recover: false,
    reasons: { deploy: "지금은 다시 배포할 수 없습니다.", remove: "알람 자동 시작을 먼저 끄세요." } } };
  const html = markup(StatusPanel, { status });
  assert.deepEqual(buttons(html), [
    { label: "AI 연결 새로 고침", disabled: false, reason: "" },
    { label: "설정 변경 후 다시 배포", disabled: true, reason: "지금은 다시 배포할 수 없습니다." },
    { label: "제거", disabled: true, reason: "알람 자동 시작을 먼저 끄세요." },
    { label: "조사 화면으로", disabled: false, reason: "" },
  ]);
  assert.deepEqual(buttons(html).map((b) => b.disabled), actionsFor(status).map((b) => b.disabled));
  const incomplete = markup(StatusPanel, { status: { ...fx.statusIncomplete, actions: { deploy: false, remove: true, reconnect: false, recover: false, reasons: {} } } });
  assert.deepEqual(buttons(incomplete).map((b) => [b.label, b.disabled]), [["다시 실행", true], ["설정 수정", true], ["제거", false]]);
  const recoverable = markup(StatusPanel, { status: { ...fx.statusRecoverable, actions: { ...fx.statusRecoverable.actions, recover: false } } });
  assert.deepEqual(buttons(recoverable).map((b) => [b.label, b.disabled]), [["이 콘솔로 가져오기", true]]);
  // 한 요청이 진행 중이면 다른 버튼은 꺼진다
  const busy = markup(StatusPanel, { status: fx.statusDeployed, busyAction: "reconnect" });
  assert.deepEqual(buttons(busy).map((b) => b.disabled), [true, true, true, true]);
});

test("status panel: busy, recoverable, external and conflict are read-only views with the stacks", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  const busy = markup(StatusPanel, { status: fx.statusBusy });
  assert.match(text(busy), /CloudFormation 작업이나 이전 작업의 프로세스가 아직 진행 중입니다\. 끝난 뒤 다시 시도하세요\./);
  assert.match(text(busy), /UPDATE_IN_PROGRESS/);
  assert.deepEqual(buttons(busy), [{ label: "새로 고침", disabled: false, reason: "" }]);

  const recoverable = markup(StatusPanel, { status: fx.statusRecoverable });
  assert.match(text(recoverable), /이 환경 이름으로 배포된 AI 스택이 있지만 이 콘솔의 기록과 맞지 않습니다/);
  assert.equal((text(recoverable).match(/이 콘솔 기록 없음/g) || []).length, 6);
  assert.deepEqual(buttons(recoverable).map((b) => b.label), ["이 콘솔로 가져오기"]);

  const external = markup(StatusPanel, { status: fx.statusExternal });
  assert.match(text(external), /이 콘솔이 배포하지 않은 AI 스택입니다\. 배포·제거는 배포한 곳에서 하세요\./);
  assert.equal((text(external).match(/외부에서 배포/g) || []).length, 5);
  assert.deepEqual(buttons(external), []);

  const conflict = markup(StatusPanel, { status: fx.statusConflict });
  assert.match(text(conflict), /다음 스택은 이 콘솔이 만들지 않았습니다: example-env-gateway\./);
  assert.match(text(conflict), /배포한 곳에서 직접 정리한 뒤 다시 시도하세요/);
  assert.deepEqual(buttons(conflict), []);
});

test("status panel: without the install right the same content is shown with the notice and no button or job link", async () => {
  const StatusPanel = await component("components/aideploy/StatusPanel.jsx");
  for (const status of [fx.statusNotDeployed, fx.statusDeploying, fx.statusIncomplete, fx.statusDeployed, fx.statusRemoving, fx.statusBusy,
    fx.statusRecoverable, fx.statusExternal, fx.statusConflict]) {
    const html = markup(StatusPanel, { status: fx.asViewer(status) });
    const shown = text(html);
    assert.match(shown, /배포 권한이 없습니다 \(dbops-installers 그룹\)/, status.state);
    assert.ok(shown.includes(viewState(status, null).alert.text), status.state);
    assert.deepEqual(buttons(html), [], status.state);
    assert.doesNotMatch(html, /href="#\/ai-deploy\/(wizard|remove|jobs)/, status.state);
    assert.doesNotMatch(shown, /cognito:operator/, status.state);
  }
  // 권한이 있는 사용자에게는 안내가 없다
  assert.doesNotMatch(text(markup(StatusPanel, { status: fx.statusDeployed })), /배포 권한이 없습니다/);
});

// ───────────────────────── 2) 확인 창 ─────────────────────────

test("typed confirmation: the action stays disabled until the text equals the expected text", async () => {
  const ConfirmFooter = await component("components/aideploy/TypedConfirmModal.jsx", "ConfirmFooter");
  const ConfirmBody = await component("components/aideploy/TypedConfirmModal.jsx", "ConfirmBody");
  const TypedConfirmModal = await component("components/aideploy/TypedConfirmModal.jsx");
  const footer = (typed, expected = "example-env", extra = {}) =>
    buttons(markup(ConfirmFooter, { text: typed, expected, actionLabel: "배포", onCancel: noop, onConfirm: noop, ...extra }));

  for (const wrong of ["", "example-en", "example-env ", "Example-env", "delete example-env"]) {
    assert.deepEqual(footer(wrong), [{ label: "닫기", disabled: false, reason: "" }, { label: "배포", disabled: true, reason: "" }], JSON.stringify(wrong));
  }
  assert.deepEqual(footer("example-env"), [{ label: "닫기", disabled: false, reason: "" }, { label: "배포", disabled: false, reason: "" }]);
  // 제거는 "delete <환경 이름>"
  assert.equal(footer("example-env", "delete example-env")[1].disabled, true);
  assert.equal(footer("delete example-env", "delete example-env")[1].disabled, false);
  // 기대 문구를 아직 모르면(계획 없음) 빈 입력으로도 켜지지 않는다
  assert.equal(footer("", "")[1].disabled, true);
  assert.equal(footer("", undefined)[1].disabled, true);
  // 요청을 보내는 동안에는 둘 다 누를 수 없다
  assert.deepEqual(footer("example-env", "example-env", { loading: true }).map((b) => b.disabled), [true, true]);

  const body = markup(ConfirmBody, { danger: "요금이 발생합니다.", expected: "example-env", subject: "환경 이름", text: "exam", placeholder: "위 문구를 그대로 입력", onText: noop,
    children: createElement("div", null, "스택 6개") });
  assert.match(text(body), /요금이 발생합니다\./);
  assert.match(text(body), /스택 6개/);
  assert.match(text(body), /확인을 위해 환경 이름 example-env 을 입력하세요/);
  assert.match(body, /<input[^>]*value="exam"/);
  assert.match(body, /<input[^>]*placeholder="위 문구를 그대로 입력"/);
  assert.doesNotMatch(body, /<input[^>]*placeholder="example-env"/);
  const removal = markup(ConfirmBody, { expected: "delete example-env", subject: "문구", text: "", onText: noop });
  assert.match(text(removal), /확인을 위해 문구 delete example-env 을 입력하세요/);
  assert.match(removal, /<input[^>]*placeholder="위 문구를 그대로 입력"/);
  assert.doesNotMatch(removal, /<input[^>]*placeholder="delete example-env"/);

  // 창 전체도 오류 없이 그려진다 (Modal 은 포털이라 서버 렌더링 결과는 비어 있다: 버튼은 위의 조각으로 본다)
  for (const initialText of ["wrong", "example-env"]) {
    const html = markup(TypedConfirmModal, { visible: true, title: "AI 스택 배포", expected: "example-env", actionLabel: "배포", initialText,
      onCancel: noop, onConfirm: noop });
    assert.deepEqual(buttons(html), []);
  }
});

// ───────────────────────── 3) 마법사 ─────────────────────────

const wizardProps = (extra) => ({
  step: 3, draft: fx.draft, derived: fx.derived, errors: [], inventory: fx.inventory, network: fx.network, mode: "web",
  review: { envelope: fx.planOk, loading: false, error: null },
  onChange: noop, onDatabase: noop, onMode: noop, onNavigate: noop, onCancel: noop, onDeploy: noop, onReloadReview: noop, onField: noop, ...extra,
});

test("review step: the deploy button is disabled while any check is an error, enabled otherwise", async () => {
  const WizardView = await component("components/aideploy/DeployWizard.jsx", "WizardView");

  const blockedHtml = markup(WizardView, wizardProps({ review: { envelope: fx.planBlocked, loading: false, error: null } }));
  const deployBlocked = button(blockedHtml, "배포");
  assert.deepEqual([deployBlocked.disabled, deployBlocked.reason], [true, "오류로 표시된 점검과 입력 오류를 먼저 해결하세요."]);
  const blocked = text(blockedHtml);
  assert.match(blocked, /지금은 배포할 수 없습니다/);
  assert.match(blocked, /오류 2 · 경고 1 · 참고 1 · 통과 2/);
  // 오류가 맨 위, 그다음 경고·참고·통과
  const order = ["P11 마스터 시크릿", "P03 빌드 환경 (PyPI)", "P13 지표 원본 (AMP)", "P19 접두사에 걸리는 다른 리소스", "P10 DB 보안 그룹 인바운드"].map((t) => blocked.indexOf(t));
  assert.ok(order.every((at) => at >= 0), order.join(","));
  assert.deepEqual([...order].sort((a, b) => a - b), order);
  // 입력에 묶인 점검은 그 입력을 고치는 단계로 가는 링크가 있다. 묶이지 않은 점검에는 없다
  assert.ok(button(blockedHtml, "1단계 · 대상 DB에서 수정"));
  assert.ok(button(blockedHtml, "2단계 · 네트워크 · 지표에서 수정"));
  assert.equal(buttons(blockedHtml).filter((b) => /단계 · .*에서 수정/.test(b.label)).length, 3);     // P11, P13, P08

  const okHtml = markup(WizardView, wizardProps());
  assert.deepEqual(button(okHtml, "배포"), { label: "배포", disabled: false, reason: "" });
  assert.match(text(okHtml), /배포할 수 있습니다/);
  assert.deepEqual(buttons(okHtml).filter((b) => ["나가기", "이전", "배포", "다음"].includes(b.label)).map((b) => b.label), ["나가기", "이전", "배포"]);

  // 서버가 blocking 이라고 한 계획, 입력 오류가 남은 초안, 점검 중, 계획 없음: 모두 꺼진다
  for (const extra of [
    { review: { envelope: { ...fx.planOk, blocking: true }, loading: false, error: null } },
    { errors: fx.draftWithErrors.errors },
    { review: { envelope: null, loading: true, error: null } },
    { review: { envelope: null, loading: false, error: fx.errorAws } },
    { review: { envelope: null, loading: false, error: null } },
    { busy: true },
  ]) assert.equal(button(markup(WizardView, wizardProps(extra)), "배포").disabled, true, JSON.stringify(Object.keys(extra)));
  // 경고만 있는 계획은 배포할 수 있다
  const warned = { ...fx.planOk, checks: fx.checksOk.map((c) => ({ ...c, severity: "warning" })) };
  assert.equal(button(markup(WizardView, wizardProps({ review: { envelope: warned, loading: false, error: null } })), "배포").disabled, false);
});

test("review step: the preview lists everything that will be created, the script variables and what removal keeps", async () => {
  const WizardView = await component("components/aideploy/DeployWizard.jsx", "WizardView");
  const html = markup(WizardView, wizardProps());
  const shown = text(html);
  for (const stack of fx.plan.stacks) {
    assert.ok(shown.includes(stack.name), stack.name);
    for (const item of stack.creates) assert.ok(shown.includes(item), item);
  }
  assert.match(shown, /만들어질 스택과 리소스/);
  assert.match(shown, /S3 버킷 1개 \(삭제 시 보존\)/);
  assert.match(shown, /DB 계정과 권한/);
  assert.match(shown, /example-db-postgresql-cluster \(포트 5432\)/);
  assert.match(shown, /example_env_act: pg_signal_backend, pg_maintain/);
  // 마스터 시크릿: 이름만, 직접 입력한 것은 표시하고 경고한다
  assert.match(shown, /legacy\/sqlserver-admin/);
  assert.match(shown, /직접 입력/);
  assert.match(shown, /부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: legacy\/sqlserver-admin/);
  assert.equal((shown.match(/부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다/g) || []).length, 1);
  assert.match(shown, /example-db-valkey-cluster/);
  assert.match(shown, /vpc-0a1b2c3d4e5f60718 \(100\.64\.0\.0\/16\)/);
  assert.match(shown, /subnet-0aaa1111bbbb2222c/);
  assert.match(shown, /example-db-amp \(ws-0a1b2c3d-example\)/);
  assert.match(shown, /dbops-approver/);
  assert.match(shown, /IAM 자격 증명으로 승인하는 경로는 닫힙니다/);
  assert.match(shown, /알람 자동 시작 꺼짐/);
  assert.match(shown, /고정 템플릿의 기본 모델/);
  // 스크립트 변수는 .yaml 블록에 단계별로
  const yaml = html.match(/<pre class="yaml">([\s\S]*?)<\/pre>/);
  assert.ok(yaml);
  assert.match(html, /<details[\s\S]*?<summary>자세히 보기[\s\S]*?<pre class="yaml">/);
  assert.match(shown, /배포 스크립트 설정값/);
  assert.match(yaml[1], /^bootstrap:\n {2}ENV_NAME: example-env\n/);
  assert.match(yaml[1], /\nworkflow:\n/);
  assert.match(yaml[1], /ALARM_TRIGGER_STATE: DISABLED/);
  assert.match(shown, /제거해도 남는 것/);
  assert.match(shown, /S3 버킷 \(조사 리포트·코드\)/);
  assert.match(shown, /DB 계정 example_env_ro, example_env_act/);
  // 미리보기에는 계정 ID·ARN 모양이 없다
  assert.doesNotMatch(shown, /arn:aws|\b\d{12}\b/);
  // 서버의 참고 문장도 보인다 (직접 입력한 시크릿 경고는 한 번만: 위에서 셌다)
  assert.match(shown, /부트스트랩 Lambda 만 VPC 안에서 읽습니다/);
  // 기존 Export 를 쓰는 배포에서는 "게시하는 Export" 를 보여 주지 않는다
  assert.doesNotMatch(shown, /이 콘솔이 게시하는 기반 Export/);

  // 다시 실행: 스택마다 지금 상태와 이번에 할 일, 게시 방식이면 게시할 Export 이름
  const rerun = text(markup(WizardView, wizardProps({ review: { envelope: fx.planRerun, loading: false, error: null } })));
  assert.match(rerun, /변경 지금 CREATE_COMPLETE/);
  assert.match(rerun, /삭제 후 다시 만듦 지금 ROLLBACK_COMPLETE/);
  assert.match(rerun, /이 콘솔이 게시하는 기반 Export/);
  assert.match(rerun, /example-db-postgresql-cluster-endpoint/);
  assert.match(rerun, /Lambda 의 코드가 바뀔 수 있습니다/);
});

test("review step: field errors link back to their step, and a failed preview offers a retry without the exception text", async () => {
  const WizardView = await component("components/aideploy/DeployWizard.jsx", "WizardView");
  const html = markup(WizardView, wizardProps({ errors: fx.draftWithErrors.errors, review: { envelope: null, loading: false, error: null } }));
  const shown = text(html);
  assert.match(shown, /고칠 입력 2개/);
  assert.match(shown, /db_users\.readonly : 소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다\./);
  assert.ok(button(html, "1단계 · 대상 DB에서 수정"));
  assert.ok(button(html, "3단계 · 승인 · 알림에서 수정"));
  assert.doesNotMatch(shown, /만들어질 스택과 리소스/);
  // 입력에 묶이지 않은 오류는 링크 없이 문장만 보이고, 배포는 막힌다
  const unbound = markup(WizardView, wizardProps({ errors: [{ field: "", message: "스크립트로 넘길 수 없는 값이 있습니다." }],
    review: { envelope: null, loading: false, error: null } }));
  assert.match(text(unbound), /고칠 입력 1개/);
  assert.match(text(unbound), /스크립트로 넘길 수 없는 값이 있습니다\./);
  assert.equal(buttons(unbound).filter((b) => /에서 수정/.test(b.label)).length, 0);
  assert.equal(button(unbound, "배포").disabled, true);

  const failed = markup(WizardView, wizardProps({ review: { envelope: null, loading: false, error: fx.errorInternal } }));
  assert.match(text(failed), /미리보기를 만들지 못했습니다/);
  assert.doesNotMatch(text(failed), /KeyError|secret detail/);
  assert.ok(button(failed, "다시 시도"));
  assert.match(text(markup(WizardView, wizardProps({ review: { envelope: null, loading: true, error: null } }))), /사전 요건을 점검하고 미리보기를 만드는 중입니다/);
});

test("wizard steps 1 to 3: notices, read-only inputs once a stack exists, no model or grade field", async () => {
  const WizardView = await component("components/aideploy/DeployWizard.jsx", "WizardView");
  const stepText = (step, extra) => text(markup(WizardView, wizardProps({ step, review: { envelope: null, loading: false, error: null }, ...extra })));

  const one = stepText(0);
  for (const need of [/쓰는 엔진만 고릅니다\./, /엔진은 하나 이상 필요합니다\./, /마스터 시크릿의 값은 콘솔이 읽지 않습니다\. 부트스트랩 Lambda만 읽습니다\./,
    /Export 5개를 새로 게시합니다/, /PostgreSQL DB/, /MySQL DB/,
    /SQL Server DB/, /다른 시크릿 이름 직접 입력/, /직접 입력한 시크릿은 부트스트랩 Lambda 역할이 읽을 수 있게 됩니다/, /기존 인프라 Export 사용/,
    /이 콘솔이 Export 게시/, /이 접두사로 시작하는 DB/, /example-db-legacy-pg \(PostgreSQL\)/, /읽기 전용 계정/, /조치 계정/, /1단계/, /4단계/]) assert.match(one, need);
  // 고른 값이 보인다. 시크릿은 이름만
  assert.match(one, /example-db-postgresql-cluster/);
  assert.match(one, /example-db\/mysql\/master/);
  // 첫 단계의 기본 버튼은 그대로 (다음), 배포 버튼은 없다
  const firstHtml = markup(WizardView, wizardProps({ step: 0 }));
  assert.ok(button(firstHtml, "다음"));
  assert.equal(button(firstHtml, "배포"), undefined);
  // 직접 입력한 시크릿은 경고와 함께 입력란에 보인다
  const typedHtml = markup(WizardView, wizardProps({ step: 0, draft: { ...fx.draft, master_secrets: { ...fx.draft.master_secrets, sqlserver: "legacy/admin" } } }));
  assert.match(text(typedHtml), /부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: legacy\/admin/);
  assert.match(typedHtml, /<input[^>]*value="legacy\/admin"/);
  // 쓰지 않는 엔진: DB 자리에 "사용 안 함" 이 보이고 시크릿은 고르지 않는다. Export 수는 네트워크 둘 + 쓰는 엔진 수다
  assert.doesNotMatch(one, /이 엔진을 쓰지 않으므로 고르지 않습니다/);
  const mysqlOnly = { ...fx.draft, engines: { postgresql: false, mysql: true, sqlserver: false },
    databases: { postgresql: "", mysql: "example-db-mysql-cluster", sqlserver: "" },
    master_secrets: { postgresql: "", mysql: "example-db/mysql/master", sqlserver: "" } };
  const subset = stepText(0, { draft: mysqlOnly });
  assert.equal((subset.match(/이 엔진을 쓰지 않으므로 고르지 않습니다/g) || []).length, 2);
  assert.match(subset, /Export 3개를 새로 게시합니다/);
  assert.match(subset, /example-db-mysql-cluster \(MySQL\)/);
  assert.doesNotMatch(subset, /example-db-legacy-pg \(PostgreSQL\)|example-db-sqlserver \(SQL Server\)/);      // 쓰지 않는 엔진의 DB 는 조사 대상이 아니다
  assert.doesNotMatch(subset, /example-db\/postgresql\/master|example-db\/sqlserver\/master/);
  // "엔진을 하나 이상" 오류는 어느 입력란에도 붙지 않고 단계 위에 보인다
  assert.match(stepText(0, { draft: mysqlOnly, errors: [{ field: "engines", message: "엔진을 하나 이상 써야 합니다. 쓰는 엔진의 DB 를 고르세요." }] }),
    /이 단계의 선택으로는 배포할 수 없습니다 엔진을 하나 이상 써야 합니다/);
  // 스택이 있으면 바꿀 수 없는 입력은 읽기 전용이다
  const lockedHtml = markup(WizardView, wizardProps({ step: 0, derived: fx.derivedLocked }));
  assert.ok((text(lockedHtml).match(/이미 만들어진 스택이 있어 바꿀 수 없습니다/g) || []).length >= 6);
  assert.match(lockedHtml, /<input[^>]*readonly=""[^>]*value="example_env_ro"|<input[^>]*value="example_env_ro"[^>]*readonly=""/);
  assert.doesNotMatch(firstHtml, /<input[^>]*readonly=""[^>]*value="example_env_ro"|<input[^>]*value="example_env_ro"[^>]*readonly=""/);
  // 입력 오류는 그 입력 아래에 보인다
  assert.match(stepText(0, { errors: fx.draftWithErrors.errors }), /소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다\./);

  const two = stepText(1);
  for (const need of [/Lambda 서브넷/, /vpc-0a1b2c3d4e5f60718/, /100\.64\.0\.0\/16/, /기존 Export example-db-PrivateSubnets 의 프라이빗 서브넷을 그대로 씁니다/,
    /AMP 워크스페이스/, /그 워크스페이스를 씁니다 \(바꿀 수 없음\)/, /클러스터 endpoint 라벨 \(기본\)/, /인스턴스별 라벨/, /Valkey job 이름/]) assert.match(two, need);
  // 강제되는 워크스페이스는 초안의 값이 비어 있어도 그 별칭이 보인다
  const forcedOnly = stepText(1, { draft: { ...fx.draft, metrics: { ...fx.draft.metrics, amp_workspace_id: "" } } });
  assert.match(forcedOnly, /example-db-amp/);
  assert.doesNotMatch(forcedOnly, /사용 안 함/);
  const published = stepText(1, { draft: { ...fx.draft, infra_mode: "published", network: { subnet_ids: ["subnet-0aaa1111bbbb2222c"] },
    metrics: { ...fx.draft.metrics, amp_workspace_id: "" } }, derived: { ...fx.derived, amp_forced: false } });
  assert.match(published, /NAT 기본 경로가 있는 프라이빗 서브넷을 1~6개 고릅니다/);
  assert.match(published, /subnet-0aaa1111bbbb2222c/);
  assert.match(published, /AMP 없이 배포하면 PromQL 상태 점검과 AMP 도구가 데이터를 돌려주지 않습니다/);
  assert.doesNotMatch(published, /PrivateSubnets/);

  // 설치 마법사의 지표 미러가 있으면 그 워크스페이스가 강제되고, 라벨 방식에 설치 마법사 수집기 항목이 있다
  const mirrorInventory = { ...fx.inventory, amp_workspaces: [...fx.inventory.amp_workspaces,
    { id: "ws-mirror-example", alias: "mon-eks-metrics", status: "ACTIVE", mirror_of: "mon-eks" }] };
  const mirrored = stepText(1, { inventory: mirrorInventory, draft: { ...fx.draft, metrics: { ...fx.draft.metrics, amp_workspace_id: "" } } });
  for (const need of [/mon-eks-metrics/, /설치 마법사가 EKS mon-eks의 지표 미러로 만든 워크스페이스가 있어 그 워크스페이스를 씁니다 \(바꿀 수 없음\)/,
    /설치 마법사 수집기 \(식별자 그대로\)/, /이 워크스페이스는 설치 마법사 수집기의 지표를 받습니다/]) assert.match(mirrored, need);
  assert.doesNotMatch(stepText(1, { inventory: mirrorInventory, draft: { ...fx.draft, metrics: { ...fx.draft.metrics, label_mode: "target_id" } } }),
    /이 워크스페이스는 설치 마법사 수집기의 지표를 받습니다/);
  assert.doesNotMatch(two, /지표 미러/);

  const three = stepText(2);
  for (const need of [/승인자 그룹 \(Cognito\)/, /dbops-approver/, /IAM 승인 역할 이름 \(선택\)/, /쉼표가 들어간 이름은 받지 않습니다/,
    /비워 두면 IAM 자격 증명으로 승인하는 경로는 닫히고 Cognito 승인자 그룹으로만 승인합니다/, /알람 자동 시작/,
    /AI 스택을 제거하려면 알람 자동 시작이 꺼져 있어야 합니다/, /알림 이메일/, /DB 계정 부트스트랩 다시 실행/,
    /모델과 기본 등급은 고정 템플릿의 기본값을 씁니다\./]) assert.match(three, need);
  assert.doesNotMatch(three, /모델 ID|등급 선택/);
  // 쉼표가 든 역할 이름은 바로 오류로 보인다. 알람을 켜면 경고가 나온다
  const risky = stepText(2, { draft: { ...fx.draft, approval: { iam_role_names: ["ops,all"] }, alarm_trigger: "ENABLED" } });
  assert.ok(risky.includes(ROLE_COMMA_ERROR));
  assert.match(risky, /알람이 울릴 때마다 조사가 시작되어 모델 사용 요금이 발생합니다/);
  assert.doesNotMatch(three, /알람이 울릴 때마다 조사가 시작되어/);
  assert.match(stepText(2, { mode: "local" }), /로컬 실행에서는 승인할 IAM 역할이 하나 이상 필요합니다/);

  // 서비스 조사 (선택): 꺼져 있으면 스위치와 설명만, 켜면 환경과 서비스 선택이 나온다
  assert.match(three, /서비스 조사 \(선택\)/);
  assert.match(three, /서비스 조사 사용/);
  assert.doesNotMatch(three, /조사할 서비스/);
  assert.doesNotMatch(three, /지금은 켤 수 없습니다/);
  const on = stepText(2, { draft: fx.draftWithServices, derived: { ...fx.derived, app_services_mode: "deploy" } });
  for (const need of [/환경 \(네임스페이스\)/, /조사할 서비스/, /클러스터 example-eks/, /shop-api/, /shop-web/,
    /점검을 통과하지 못하면 Gateway 에 붙이지 않고 배포를 멈춥니다/]) assert.match(on, need);
  // 켤 수 없는 까닭과 갈 곳을 알려 준다
  const none = stepText(2, { inventory: fx.inventoryNoServices });
  assert.match(none, /지금은 켤 수 없습니다/);
  assert.match(none, /Application Signals 에 보고된 서비스가 없습니다/);
  assert.match(none, /애드온 설치 열기/);
  assert.match(none, /앱 등록 열기/);
  assert.match(stepText(2, { inventory: fx.inventoryForeignTool }), /example-env-appsignals-mcp 스택이 이미 있고 이 콘솔이 만든 것이 아닙니다/);
  assert.doesNotMatch(stepText(2, { inventory: fx.inventoryNoCluster }), /애드온 설치 열기/);
  // 이 콘솔이 만든 도구가 있는데 스위치를 끄면 지운다고 알린다
  assert.match(stepText(2, { inventory: fx.inventoryOwnedTool }), /서비스 조사를 끄고 배포하면.*서비스 조사 도구 스택을 지웁니다/);
  // 입력 오류는 그 입력란 아래에 보인다
  const wrong = stepText(2, { draft: { ...fx.draftWithServices, app_services: { ...fx.draftWithServices.app_services, services: [] } },
    errors: [{ field: "app_services.services", message: "조사할 서비스를 하나 이상 고르세요." }] });
  assert.match(wrong, /조사할 서비스를 하나 이상 고르세요\./);
});

test("wizard steps 1 to 3: every error the server returns for a step is visible in that step", async () => {
  // 서버(model.resolve)가 실제로 내는 오류들. 입력란 하나에 붙지 않는 것(field "databases")과, 기존 Export 방식에서는
  // 고칠 입력란이 없는 것(network.subnet_ids)이 있다. 보이지 않는 오류가 있으면 운영자는 그 단계에서 나가지 못한다.
  const WizardView = await component("components/aideploy/DeployWizard.jsx", "WizardView");
  const render = (step, errors, extra) => markup(WizardView, wizardProps({ step, errors, review: { envelope: null, loading: false, error: null }, ...extra }));
  const g = fx.groupErrors;
  const published = { draft: { ...fx.draft, infra_mode: "published", network: { subnet_ids: ["subnet-0aaa1111bbbb2222c"] } } };
  const cases = [
    ["다른 VPC 의 DB", 0, [g.vpc], {}],
    ["공통 접두사 없음", 0, [g.prefix], {}],
    ["둘 다", 0, [g.vpc, g.prefix, ...fx.draftWithErrors.errors], {}],
    ["기존 Export 의 서브넷이 DB VPC 밖", 1, [g.subnets], {}],
    ["기존 Export, 여러 CIDR", 1, [g.cidr], {}],
    ["게시 방식의 서브넷", 1, [g.subnets], published],
    ["게시 방식, 여러 CIDR", 1, [g.cidr], published],
    ["승인 역할", 2, [{ field: "approval.iam_role_names", message: "로컬 모드에서는 승인할 IAM 역할 이름이 하나 이상 필요합니다." }], {}],
    ["입력란이 없는 경로", 2, [{ field: "approval", message: "승인 설정을 확인하세요." }], {}],
    ["입력란이 없는 경로", 1, [{ field: "metrics", message: "지표 설정을 확인하세요." }], {}],
  ];
  for (const [name, step, errors, extra] of cases) {
    const html = render(step, errors, extra);
    const shown = text(html);
    const mine = errorsForStep(errors, step);
    assert.ok(mine.length > 0, name);
    for (const e of mine) assert.ok(shown.includes(e.message), `${name}: ${e.message}`);
    // 그 단계에 오류가 있다는 안내와, 무엇이 문제인지가 함께 보인다
    assert.match(shown, /이 단계에 표시된 입력 오류를 고쳐야 다음 단계로 갈 수 있습니다\./, name);
  }
  // 입력란에 붙지 않는 오류는 단계 맨 위에 따로 묶여 나온다. 오류가 없으면 그 상자는 없다
  assert.match(text(render(0, [g.vpc])), /이 단계의 선택으로는 배포할 수 없습니다 세 DB 가 모두 같은 VPC 에 있어야 합니다\./);
  assert.doesNotMatch(text(render(0, [])), /이 단계의 선택으로는 배포할 수 없습니다/);
  assert.doesNotMatch(text(render(0, fx.draftWithErrors.errors)), /이 단계의 선택으로는 배포할 수 없습니다/);     // 입력란 아래에 이미 보인다
  // 다른 단계의 오류는 이 단계에 끼어들지 않는다
  assert.doesNotMatch(text(render(1, [g.vpc])), /같은 VPC 에 있어야 합니다/);
  // 기존 Export 방식: 고칠 입력란이 없으므로 무엇을 하면 되는지도 알려 준다
  const existing = text(render(1, [g.subnets]));
  assert.match(existing, /이 Export 의 서브넷으로는 배포할 수 없습니다/);
  assert.match(existing, /기반 Export 를 고치거나, 1단계에서 '이 콘솔이 Export 게시'를 골라 서브넷을 직접 고르세요/);
});

test("wizard step 2: the existing-export mode lists the subnets the export names, read-only", async () => {
  const WizardView = await component("components/aideploy/DeployWizard.jsx", "WizardView");
  const stepHtml = (extra) => markup(WizardView, wizardProps({ step: 1, review: { envelope: null, loading: false, error: null }, ...extra }));
  const html = stepHtml();
  const shown = text(html);
  assert.match(shown, /기존 Export example-db-PrivateSubnets 의 프라이빗 서브넷을 그대로 씁니다/);
  for (const id of fx.derived.subnet_ids) assert.ok(shown.includes(id), id);
  assert.doesNotMatch(shown, /서브넷 선택|NAT 기본 경로가 있는 프라이빗 서브넷을 1~6개 고릅니다/);          // 고르는 입력란은 없다
  // 서버가 아직 알려 주지 않았거나, 마지막으로 저장한 방식·접두사가 화면의 것과 다르면 목록 대신 안내만 보인다
  for (const derived of [{ ...fx.derived, subnet_ids: [] }, { ...fx.derived, subnet_ids: undefined }, { ...fx.derived, infra_prefix: "other" },
    { ...fx.derived, infra_mode: "published" }, null]) {
    const other = text(stepHtml({ derived }));
    assert.match(other, /실제로 쓰이는 서브넷 ID는 검토 단계의 미리보기에 나옵니다/);
    assert.doesNotMatch(other, /subnet-0ddd3333eeee4444f/);
  }
});

// ───────────────────────── 4) 작업 · 제거 ─────────────────────────

test("job view: state, per-step result with failed events, the log block, and cancel only while it runs", async () => {
  const JobView = await component("components/aideploy/JobPanel.jsx", "JobView");
  const running = markup(JobView, { job: fx.jobRunning, log: fx.logChunk.text, follow: true, onFollow: noop, onCancel: noop });
  assert.match(text(running), /실행 중/);
  assert.match(text(running), /\[4\/9\] 기반 스택 \(bootstrap\)/);
  assert.match(text(running), /대기/);
  assert.deepEqual(buttons(running).filter((b) => b.label === "취소").map((b) => b.disabled), [false]);
  const log = running.match(/<pre class="joblog">([\s\S]*?)<\/pre>/);
  assert.ok(log);
  assert.match(log[1], /\[03:15:02\] ▶ \[1\/9\] 사전 확인/);
  assert.match(text(running), /끝까지 따라가기/);
  // 상태 화면에 끼워 넣을 때는 취소 버튼을 상태 화면이 가진다
  assert.equal(button(markup(JobView, { job: fx.jobRunning, canCancel: false, embedded: true }), "취소"), undefined);

  const failed = markup(JobView, { job: fx.jobFailed, log: "" });
  const shown = text(failed);
  assert.match(shown, /실패/);
  assert.match(shown, /진단 도구 · Gateway \(gateway\) 단계에서 실패했습니다\./);
  assert.match(shown, /example-env-gateway/);
  assert.match(shown, /DiagFunction \(AWS::Lambda::Function\) CREATE_FAILED/);
  assert.match(shown, /cognito:operator@example\.com#0a1b2c3d/);
  assert.match(shown, /2026-11-18 12:15:02 KST/);
  assert.match(shown, /기록된 로그가 없습니다/);
  assert.equal(button(failed, "취소"), undefined);
  assert.doesNotMatch(shown, /arn:aws|0123456789abcdef0123456789abcdef/);      // 역할 ARN·요청 id 는 그리지 않는다

  const removed = text(markup(JobView, { job: fx.jobRemoved, log: "" }));
  assert.match(removed, /AI 스택을 제거했습니다\./);
  assert.match(removed, /지워지지 않고 남은 리소스/);
  assert.match(removed, /S3 버킷 example-env-artifacts-example/);
  assert.match(removed, /PostgreSQL example-db-postgresql-cluster 의 DB 계정 example_env_ro, example_env_act/);      // 호스트 이름이 아닌 식별자
  const lost = text(markup(JobView, { job: null, log: "", error: Object.assign(new Error("HTTP 404"), { status: 404, code: "not_found" }) }));
  assert.match(lost, /작업을 불러오지 못했습니다/);
  assert.match(lost, /대상을 찾을 수 없습니다/);
  assert.match(text(markup(JobView, { job: fx.jobRunning, stale: true })), /다시 연결하는 중입니다/);
});

test("job history: one row per job with a link to its page", async () => {
  const JobTable = await component("components/aideploy/JobHistory.jsx", "JobTable");
  const html = markup(JobTable, { jobs: fx.jobs.jobs, onRefresh: noop });
  assert.match(text(html), /작업 기록 \(2\)/);
  assert.match(text(html), /AI 스택 제거/);
  assert.match(text(html), /AI 스택 배포/);
  assert.match(html, /href="#\/ai-deploy\/jobs\/20261118T051000Z-7a8b9c"/);
  assert.match(html, /href="#\/ai-deploy\/jobs\/20261118T031502Z-4d5e6f"/);
  assert.match(text(markup(JobTable, { jobs: [], onRefresh: noop })), /아직 실행한 배포·제거 작업이 없습니다/);
  assert.match(text(markup(JobTable, { jobs: null, error: fx.errorAws, onRefresh: noop })), /작업 기록을 불러오지 못했습니다/);
});

test("removal view: checks, deletion order, what is deleted for good and what stays, remove disabled on an error check", async () => {
  const RemoveView = await component("components/aideploy/RemovePanel.jsx", "RemoveView");
  const html = markup(RemoveView, { envelope: fx.removalPlan, onReload: noop, onRemove: noop, onField: noop });
  const shown = text(html);
  assert.match(shown, /제거를 시작하면 이 콘솔의 AI 장애 대응 화면은 바로 연결이 끊깁니다/);
  assert.match(shown, /제거 전 점검/);
  assert.match(shown, /R06 알람 자동 시작/);
  // 삭제 순서: 배포의 역순, 배포 전용 스택이 마지막
  const order = fx.removalPlan.plan.stacks.map((s) => shown.indexOf(s.name));
  assert.ok(order.every((at) => at >= 0));
  assert.deepEqual([...order].sort((a, b) => a - b), order);
  assert.match(shown, /건너뜀 \(없음\)/);
  // 두 상자: 완전히 삭제되는 것 / 남는 것
  const [gone, kept] = [shown.indexOf("완전히 삭제되는 것"), shown.indexOf("남는 것")];
  assert.ok(gone >= 0 && kept > gone);
  for (const line of fx.removalPlan.plan.deletes) { const at = shown.indexOf(line); assert.ok(at > gone && at < kept, line); }
  const keptLines = planLines(fx.removalPlan.plan.retained);
  assert.equal(keptLines.length, 3);
  for (const line of keptLines) assert.ok(shown.indexOf(line) > kept, line);
  assert.match(shown, /기존 인프라의 기반 스택과 Export 는 건드리지 않습니다/);
  assert.match(shown, /삭제 지금 UPDATE_COMPLETE/);
  assert.deepEqual(button(html, "제거"), { label: "제거", disabled: false, reason: "" });

  // 서버의 참고 문장이 안내 제목과 같은 말이면 한 번만 보인다 (실제 제거 계획의 첫 문장이 그렇다)
  const repeated = { ...fx.removalPlan, plan: { ...fx.removalPlan.plan,
    notes: ["제거를 시작하면 이 콘솔의 AI 장애 대응 화면은 바로 연결이 끊깁니다.", ...fx.removalPlan.plan.notes] } };
  const once = text(markup(RemoveView, { envelope: repeated, onReload: noop, onRemove: noop, onField: noop }));
  assert.equal((once.match(/제거를 시작하면 이 콘솔의 AI 장애 대응 화면은 바로 연결이 끊깁니다/g) || []).length, 1);
  assert.match(once, /기존 인프라의 기반 스택과 Export 는 건드리지 않습니다/);

  const blockedHtml = markup(RemoveView, { envelope: fx.removalPlanBlocked, onReload: noop, onRemove: noop, onField: noop });
  assert.deepEqual(button(blockedHtml, "제거"), { label: "제거", disabled: true, reason: "오류로 표시된 점검을 먼저 해결하세요." });
  assert.match(text(blockedHtml), /알람 자동 시작을 끄고 다시 배포한 뒤 제거하세요/);
  // R06 은 field: "alarm_trigger" 로 온다 (서버의 preflight._r06): 고치는 곳인 마법사 3단계로 가는 링크가 붙는다
  assert.equal(fx.removalPlanBlocked.checks[0].field, "alarm_trigger");
  assert.ok(button(blockedHtml, "3단계 · 승인 · 알림에서 수정"));
  // field 가 없는 점검에는 링크가 없다
  const unlinked = { ...fx.removalPlanBlocked, checks: fx.removalPlanBlocked.checks.map((c) => ({ ...c, field: null })) };
  assert.equal(button(markup(RemoveView, { envelope: unlinked, onReload: noop, onRemove: noop, onField: noop }), "3단계 · 승인 · 알림에서 수정"), undefined);
  // 계획을 아직 받지 못했거나 만들지 못했으면 제거할 수 없다
  assert.equal(button(markup(RemoveView, { envelope: null, loading: true, onReload: noop, onRemove: noop }), "제거").disabled, true);
  const failed = markup(RemoveView, { envelope: null, error: Object.assign(new Error("HTTP 409"), { status: 409, code: "state_conflict" }), onReload: noop, onRemove: noop });
  assert.equal(button(failed, "제거").disabled, true);
  assert.match(text(failed), /제거 계획을 만들지 못했습니다/);
});

test("the page container renders the 'not available' and loading states without a browser", async () => {
  // AiDeploy 는 조회를 effect 에서 시작하므로 서버 렌더링에서는 첫 화면(확인 중)만 나온다: 가져오기와 첫 렌더가 깨지지 않는지 본다
  const AiDeploy = await component("pages/AiDeploy.jsx");
  for (const sub of ["status", "wizard", "jobs", "job", "remove"]) {
    const html = markup(AiDeploy, { route: { module: "agent", page: "ai-deploy", sub, id: sub === "job" ? fx.JOB_ID : null }, config: { modules: {} },
      notify: noop, reloadConfig: noop });
    assert.match(text(html), /AI 스택 배포/, sub);
    assert.match(text(html), /배포 상태를 확인하고 있습니다/, sub);
    assert.deepEqual(buttons(html), [], sub);
  }
});

// ───────────────────────── 같은 엔진의 DB 를 더 조치 대상으로 ─────────────────────────

test("wizard step 1 (monitoring): more databases of an engine can be chosen, each with its own master secret", async () => {
  const WizardView = await component("components/aideploy/DeployWizard.jsx", "WizardView");
  const props = (draft, extra) => wizardProps({ step: 0, draft, derived: fx.derivedMonitoring, inventory: fx.inventoryMonitoring,
    review: { envelope: null, loading: false, error: null }, ...extra });

  // 고른 것이 없으면 접혀 있고 (머리글만), 줄은 없다
  const emptyHtml = markup(WizardView, props(fx.draftMonitoring));
  const empty = text(emptyHtml);
  assert.match(empty, /조치 계정을 만들 DB \(선택\)/);
  assert.match(empty, /같은 엔진의 DB 더 추가 \(선택\)/);
  assert.doesNotMatch(empty, /개 고름/);
  assert.doesNotMatch(empty, /추가 DB 1/);
  // 접힌 칸의 머리글: 이 글자 바로 앞의 aria-expanded 가 그 칸의 것이다
  const expanded = (page) => (page.match(/aria-expanded="(true|false)"(?:(?!aria-expanded=)[\s\S])*?같은 엔진의 DB 더 추가/) || [])[1];
  assert.equal(expanded(emptyHtml), "false");
  assert.equal(button(emptyHtml, "DB 추가").disabled, false);

  // 둘을 고르면 펼쳐져 있고, 줄마다 DB 와 시크릿 이름이 보인다. 조사 대상 표에서 그 DB 도 "조치함" 이다
  const html = markup(WizardView, props(fx.draftMoreActionDbs));
  const shown = text(html);
  assert.match(shown, /같은 엔진의 DB 더 추가 \(선택\) · 2개 고름/);
  assert.equal(expanded(html), "true");
  assert.match(shown, /4개까지/);
  assert.match(shown, /목록에서 빼면 그 DB 는 진단만 합니다\. 계정과 계정 시크릿은 AI 스택을 제거할 때까지 남고, 다시 더하면 그대로 씁니다\./);
  // 줄마다 DB (엔진 · 종류 · 버전) 와 그 DB 의 마스터 시크릿 이름
  assert.match(shown, /추가 DB[\s\S]*그 DB 의 마스터 시크릿/);
  assert.match(shown, /example-shop-mysql MySQL · RDS 인스턴스 · 8\.0\.46 · available/);
  assert.match(shown, /example-shop-pg PostgreSQL · RDS 인스턴스 · 17\.12 · available/);
  assert.match(html, /<input[^>]*value="example-shop\/mysql\/master"/);
  assert.match(html, /<input[^>]*value="legacy\/shop-pg-admin"/);
  assert.equal((shown.match(/조치함/g) || []).length, 4);
  assert.equal((shown.match(/진단만(?! 합니다)/g) || []).length, 2);      // 표의 "진단만": 읽기 복제본과 SQL Server (설명문의 "진단만 합니다" 는 세지 않는다)
  // 더 고를 DB 가 없으면 추가 버튼이 꺼지고 이유가 보인다
  assert.equal(button(html, "DB 추가").disabled, true);
  assert.match(shown, /모니터링하는 DB 가운데 더 고를 수 있는 DB 를 모두 골랐습니다\./);
  // 줄마다 빼기 버튼이 있고, 어느 DB 를 빼는지 이름에 있다
  assert.match(html, /aria-label="example-shop-mysql 빼기"/);
  assert.match(html, /aria-label="example-shop-pg 빼기"/);
  assert.equal(buttons(html).filter((b) => b.label === "빼기").length, 2);
  // 엔진의 DB 를 하나도 고르지 않았으면 더할 수 없고, 무엇을 먼저 해야 하는지 알려 준다
  const diagnosisOnly = { ...fx.draftMonitoring, databases: { postgresql: "", mysql: "", sqlserver: "" },
    master_secrets: { postgresql: "", mysql: "", sqlserver: "" } };
  const none = markup(WizardView, props(diagnosisOnly));
  // 조치하지 않기로 한 엔진의 시크릿 칸: "엔진을 쓰지 않는다"가 아니라 "조치 계정을 만들지 않는다"고 적는다 (진단은 계속한다)
  const pgDiagnosisOnly = text(markup(WizardView, props({ ...fx.draftMonitoring, engines: { ...fx.draftMonitoring.engines, postgresql: false },
    databases: { ...fx.draftMonitoring.databases, postgresql: "" }, master_secrets: { ...fx.draftMonitoring.master_secrets, postgresql: "" } })));
  assert.match(pgDiagnosisOnly, /이 엔진의 DB에는 조치 계정을 만들지 않으므로 고르지 않습니다\./);
  assert.doesNotMatch(pgDiagnosisOnly, /이 엔진을 쓰지 않으므로 고르지 않습니다/);
  assert.equal(button(none, "DB 추가").disabled, true);
  assert.match(text(none), /더 고른 DB 가 없습니다\./);
  assert.match(text(none), /더 고를 수 있는 DB 가 없습니다\. 위에서 그 엔진의 DB 를 먼저 고르세요\./);

  // 서버가 돌려준 오류는 그 자리에 보이고, 접혀 있지 않다
  const failed = markup(WizardView, props(fx.draftMonitoring, { errors: [{ field: "more_action_dbs", message: "추가로 고른 DB example-shop-pg 을(를) 찾지 못했습니다." }] }));
  assert.match(text(failed), /추가로 고른 DB example-shop-pg 을\(를\) 찾지 못했습니다\./);
  assert.equal(expanded(failed), "true");

  // 접두사 방식의 첫 단계에는 이 칸이 없다
  assert.doesNotMatch(text(markup(WizardView, wizardProps({ step: 0, review: { envelope: null, loading: false, error: null } }))),
    /같은 엔진의 DB 더 추가/);
});

test("review step: databases chosen in addition are listed with their own master secret", async () => {
  const WizardView = await component("components/aideploy/DeployWizard.jsx", "WizardView");
  const html = markup(WizardView, wizardProps({ draft: fx.draftMoreActionDbs, derived: fx.derivedMonitoring, inventory: fx.inventoryMonitoring,
    review: { envelope: { ...fx.planOk, plan: fx.planMoreActionDbs }, loading: false, error: null } }));
  const shown = text(html);
  assert.match(shown, /추가로 고른 DB 의 에이전트 계정 시크릿 4개 \(부트스트랩 Lambda 가 만들고, AI 스택을 제거할 때 지웁니다\)/);
  // 같은 엔진의 줄이 둘씩: 엔진마다 고른 DB 와 더 고른 DB
  assert.match(shown, /example-db-mysql-cluster \(포트 3306\)/);
  assert.match(shown, /example-shop-mysql \(포트 3306\) 같은 엔진에 더 고른 DB/);
  assert.match(shown, /example-shop-pg \(포트 5432\) 같은 엔진에 더 고른 DB/);
  assert.equal((shown.match(/같은 엔진에 더 고른 DB/g) || []).length, 2);
  // 마스터 시크릿: 더 고른 DB 의 것은 어느 DB 의 것인지 적는다. 직접 입력한 이름은 경고한다
  assert.match(shown, /MySQL · example-shop-mysql/);
  assert.match(shown, /PostgreSQL · example-shop-pg/);
  assert.match(shown, /example-shop\/mysql\/master/);
  assert.match(shown, /부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: legacy\/shop-pg-admin/);
  assert.match(shown, /같은 엔진의 DB 2개에도 조치 계정을 만듭니다/);
  // 조사 대상 표: 조치 계정을 만드는 DB 넷이 "조치함"
  assert.equal((shown.match(/조치함/g) || []).length, 4);
  assert.doesNotMatch(shown, /arn:aws|\b\d{12}\b/);
});

test("unavailable AI page distinguishes pending deployment from an actual connection failure", async () => {
  const ModuleUnavailable = await component("pages/Workspace.jsx", "ModuleUnavailable");
  const info = text(markup(ModuleUnavailable, { moduleId: "agent", capability: { enabled: true, deploymentPending: true,
    error: "AI 인프라 연결에 실패했습니다. ENV_NAME" }, reload: noop }));
  assert.match(info, /AI 스택 배포\(4장\)가 끝나면 연결됩니다/);
  assert.doesNotMatch(info, /ENV_NAME|연결에 실패/);
  const failure = text(markup(ModuleUnavailable, { moduleId: "agent", capability: { enabled: true, deploymentPending: false,
    error: "AI 연결 실패" }, reload: noop }));
  assert.match(failure, /AI 연결 실패/);
});
