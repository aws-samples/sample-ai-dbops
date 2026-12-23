// AI 스택 배포 화면의 판단 로직 (ai-deploy-model.js) 검사. 브라우저 없이 node --test 로 돈다.
//   1) 명세 9.3 의 화면 상태 표: 예시 응답마다 어떤 화면·문구·버튼이 나오는지
//   2) 버튼이 켜지는 조건은 서버의 actions 를 따른다
//   3) 마법사: 단계 ↔ 입력 오류, 선택 목록, 기본값, 잠긴 입력, 승인 역할 이름
//   4) 점검 정렬과 배포 차단, 확인 문구, 로그 길이 제한, API 경로
import test from "node:test";
import assert from "node:assert/strict";
import {
  ACTION_LABEL, AI_DEPLOY_API, AI_DEPLOY_HOME, AI_DEPLOY_HREF, AMP_NONE, ENGINES, ENGINE_UNUSED, enabledEngines, engineEnabled, setEngine,
  ERROR_TEXT, INFRA_MODE_LABEL, LABEL_MODES, LOG_LIMIT, MAX_SUBNETS,
  OWNERSHIP_LABEL,
  REVIEW_STEP, ROLE_COMMA_ERROR, TEXT, WIZARD_STEPS, actionsFor, adoptDerived, ampOptions, appendLog, applyInventoryDefaults, checkCounts, checkSummary,
  confirmMatches, conflictText, connectionItems, databaseOptions, databaseVpc, defaultSubnets, deployedEnginesText, deploymentItems, entryBlock, errorText, forcedAmpId,
  activityPolicyBundleText,
  errorsForStep, fieldError, hasRetained, inventoryPath, isBlocked, isJobId, isLocked, isTypedSecret, isUnavailable, jobCancelPath, jobHref,
  jobIsActive, jobLogPath, jobPath, jobTitle, listedDatabases, managedStacks, networkPath, normalizeErrors, operationLabel, ownershipLabel, parametersText,
  parseRoleNames, planLines, planNotes,
  prefixDiffersText, prefixMatches, removalPending, retainedLines, roleNamesError, secretOptions, setPath, shouldContinueLog, shouldPollStatus,
  sortChecks, stackBadge, stepBadge, stepForField, stepLevelErrors, stepLinkLabel, subnetOptions, suggestedSecret, switchMode, typedSecretNotice,
  viewState, zeroTargetsText, WIZARD_LABEL_MODE, metricsMirrors,
  SERVICE_TEXT, maxServices, serviceAvailability, serviceEnvironmentOptions, serviceInvestigationSummary, serviceOptions,
  switchServiceEnvironment, toggleServiceInvestigation,
  MAX_MORE_ACTION_DBS, TARGET_SOURCE, actionDatabaseIds, moreActionCandidates, moreActionRows, moreActionSecretOptions, pruneMoreActionRows,
  setMoreActionRows, switchTargetSource,
} from "./ai-deploy-model.js";
import * as fx from "./ai-deploy-fixtures.js";

const labels = (status) => actionsFor(status).map((b) => b.label);
const notice = (view, id) => view.notices.find((n) => n.id === id);

// ───────────────────────── 1) 화면 상태 (명세 9.3) ─────────────────────────

test("every row of the page-state table resolves to its view and its buttons", () => {
  assert.ok(fx.VIEW_ROWS.length >= 15);
  for (const { row, status, error, kind, buttons } of fx.VIEW_ROWS) {
    const view = viewState(status, error);
    assert.equal(view.kind, kind, row);
    assert.deepEqual(view.kind === "unavailable" ? [] : labels(status), buttons, row);
  }
  // 표의 상태 이름이 모두 예시에 있다
  const kinds = new Set(fx.VIEW_ROWS.map((r) => r.kind));
  for (const state of ["unavailable", "not_deployed", "deploying", "incomplete", "deployed", "removing", "busy", "recoverable", "external", "conflict"]) {
    assert.ok(kinds.has(state), state);
  }
});

test("route missing: 404 or 503 agent_unavailable shows the 'not available here' notice and nothing else", () => {
  for (const error of [fx.errorRouteMissing, fx.errorAgentUnavailable]) {
    const view = viewState(null, error);
    assert.equal(view.kind, "unavailable");
    assert.equal(view.alert.text, "이 콘솔 실행 방식에서는 AI 스택 배포를 사용할 수 없습니다 (통합 콘솔 전용).");
    assert.deepEqual(view.notices, []);
    assert.equal(Object.values(view.show).some(Boolean), false);
    assert.equal(isUnavailable(error), true);
  }
  // 이전에 받은 상태가 있어도 라우트가 없어졌으면 안내만 보인다
  assert.equal(viewState(fx.statusDeployed, fx.errorRouteMissing).kind, "unavailable");
  assert.equal(viewState({ ...fx.statusDeployed, enabled: false }, null).kind, "unavailable");
  // 다른 오류는 "사용할 수 없음"이 아니다
  for (const error of [fx.errorAws, fx.errorInternal, Object.assign(new Error("x"), { status: 503 }), null]) assert.equal(isUnavailable(error), false);
});

test("loading and load failure are separate from the server states", () => {
  assert.deepEqual([viewState(null, null).kind, viewState(undefined, undefined).alert], ["loading", null]);
  const failed = viewState(null, fx.errorAws);
  assert.equal(failed.kind, "error");
  // 서버 문장 그대로: 어떤 호출이 무슨 코드로 실패했는지 보인다
  assert.equal(failed.alert.text, "배포 상태를 불러오지 못했습니다. AWS 호출에 실패했습니다 (cloudformation:DescribeStacks: Throttling).");
  // 내부 오류의 원문은 화면에 내지 않는다
  const internal = viewState(null, fx.errorInternal);
  assert.doesNotMatch(internal.alert.text, /KeyError|secret detail/);
  assert.match(internal.alert.text, /요청을 처리하지 못했습니다/);
  // 새로 고침만 실패했으면 마지막 상태를 그대로 보여 주고 알린다
  const stale = viewState(fx.statusDeployed, fx.errorAws);
  assert.equal(stale.kind, "deployed");
  assert.match(notice(stale, "stale").text, /마지막으로 확인한 결과입니다/);
  // 모르는 상태 값은 버튼 없이 경고만
  const unknown = viewState({ ...fx.statusDeployed, state: "something_new" }, null);
  assert.equal(unknown.kind, "unknown");
  assert.deepEqual(labels({ ...fx.statusDeployed, state: "something_new" }), []);
});

test("activity policy status distinguishes applied, pending, none, and unverified without exposing CodeKey", () => {
  const hash = "a".repeat(64);
  assert.equal(activityPolicyBundleText({ status: "none" }), "번들 없음");
  assert.match(activityPolicyBundleText({ status: "redeploy_required", sha256: hash }), /승인됨, 실행기 재배포 필요/);
  assert.match(activityPolicyBundleText({ status: "deployed", sha256: hash, deployed_at: "2026-12-01T00:30:00Z" }),
    /실행기 반영됨.*마지막 콘솔 배포 기준/);
  for (const bundle of [null, { status: "deployed", sha256: hash }, { status: "redeploy_required", sha256: "bogus" },
    { status: "unavailable", code_key: "secret-code-key" }]) {
    assert.match(activityPolicyBundleText(bundle), /적용 확인 불가/);
    assert.doesNotMatch(activityPolicyBundleText(bundle), /secret-code-key/);
  }
});

test("not_deployed shows the introduction, and what earlier removals left behind only when there is something", () => {
  const view = viewState(fx.statusNotDeployed, null);
  assert.deepEqual([view.show.intro, view.show.retained, view.show.stacks, view.show.connection], [true, false, false, false]);
  assert.equal(view.alert.text, TEXT.notDeployed);
  assert.equal(viewState(fx.statusNotDeployedRetained, null).show.retained, true);
  assert.equal(hasRetained(null), false);
  assert.equal(hasRetained({ buckets: [], db_users: [], notes: [] }), false);
  const lines = retainedLines(fx.retained);
  assert.equal(lines.length, 3);
  assert.match(lines[0], /^S3 버킷 example-env-artifacts-example$/);
  // DB 는 식별자로 적는다 (서버는 호스트 이름을 보내지 않는다). 식별자를 모르는 행은 엔진만 적는다
  assert.equal(lines[1], "PostgreSQL example-db-postgresql-cluster 의 DB 계정 example_env_ro, example_env_act");
  assert.deepEqual(retainedLines({ db_users: [{ engine: "mysql", identifier: null, users: ["a_ro"] }] }), ["MySQL 의 DB 계정 a_ro"]);
  assert.doesNotMatch(JSON.stringify(fx.retained) + JSON.stringify(fx.removalPlan) + JSON.stringify(fx.jobRemoved), /endpoint|example\.internal/);
  assert.deepEqual(retainedLines(null), []);
});

test("deployed: connection decides the main message; flags add notices without removing the state", () => {
  assert.deepEqual([viewState(fx.statusDeployed, null).alert.type, viewState(fx.statusDeployed, null).alert.text], ["success", TEXT.deployed]);
  const offline = viewState(fx.statusDeployedNotConnected, null);
  assert.deepEqual([offline.alert.type, offline.alert.text], ["warning", "AI 스택은 배포됐지만 콘솔이 아직 연결되지 않았습니다."]);
  const empty = viewState(fx.statusDeployedZeroTargets, null);
  assert.deepEqual([empty.alert.type, empty.alert.text], ["warning", "접두사 example-db 로 시작하는 DB가 없어 조사 대상이 없습니다."]);
  assert.equal(zeroTargetsText(""), "접두사 - 로 시작하는 DB가 없어 조사 대상이 없습니다.");

  const differs = viewState(fx.statusDeployedPrefixDiffers, null);
  assert.equal(notice(differs, "prefix_differs").text, "AI 스택의 DB 접두사와 콘솔 시작 접두사는 다릅니다. 중앙 관리의 인시던트 보기는 콘솔 시작 접두사 dbops-monitoring 를 계속 씁니다.");
  assert.equal(prefixDiffersText("x"), "AI 스택의 DB 접두사와 콘솔 시작 접두사는 다릅니다. 중앙 관리의 인시던트 보기는 콘솔 시작 접두사 x 를 계속 씁니다.");
  assert.equal(notice(viewState(fx.statusDeployed, null), "prefix_differs"), undefined);
  // 실패한 배포에도 같은 안내가 붙는다 (명세 4.1 의 예시)
  assert.ok(notice(viewState(fx.statusIncomplete, null), "prefix_differs"));
  // 배포되지 않은 상태에서는 붙지 않는다
  assert.equal(notice(viewState({ ...fx.statusNotDeployed, prefix_differs: true }, null), "prefix_differs"), undefined);

  for (const status of [fx.statusDeployedNoInputs, fx.statusIncompleteNoInputs]) {
    assert.equal(notice(viewState(status, null), "no_inputs").text, "가져온 배포는 입력 값 기록이 없어 다시 실행할 수 없습니다. 제거한 뒤 새로 배포하세요.");
    assert.deepEqual(labels(status), ["AI 연결 새로 고침", "제거"]);
  }
  const shown = viewState(fx.statusDeployed, null).show;
  assert.deepEqual([shown.stacks, shown.connection, shown.deployment, shown.intro], [true, true, true, false]);
});

test("incomplete names what happened to the last job: failed, cancelled, interrupted or partial", () => {
  assert.equal(viewState(fx.statusIncomplete, null).alert.text, TEXT.failed);
  assert.equal(viewState(fx.statusIncompleteInterrupted, null).alert.text, TEXT.interrupted);
  assert.match(TEXT.interrupted, /중단/);
  // 취소한 작업은 "실패"라고 하지 않는다
  const cancelled = viewState(fx.statusIncompleteCancelled, null);
  assert.deepEqual([cancelled.alert.type, cancelled.alert.text], ["warning", TEXT.cancelled]);
  assert.match(TEXT.cancelled, /취소했습니다/);
  assert.doesNotMatch(TEXT.cancelled, /실패/);
  const partial = { ...fx.statusIncomplete, job: { current: null, orphan: false, last: null } };
  assert.equal(viewState(partial, null).alert.text, TEXT.partial);
  assert.deepEqual([viewState(fx.statusIncomplete, null).show.lastJob, viewState(partial, null).show.lastJob], [true, false]);
  assert.equal(viewState(fx.statusIncomplete, null).alert.type, "error");
});

test("busy, recoverable, external and conflict carry the specified sentences", () => {
  assert.equal(viewState(fx.statusBusy, null).alert.text, "CloudFormation 작업이나 이전 작업의 프로세스가 아직 진행 중입니다. 끝난 뒤 다시 시도하세요.");
  assert.equal(viewState(fx.statusRecoverable, null).alert.text,
    "이 환경 이름으로 배포된 AI 스택이 있지만 이 콘솔의 기록과 맞지 않습니다 (콘솔 상태가 초기화됐거나 다른 콘솔이 마지막으로 작업했습니다).");
  assert.equal(viewState(fx.statusExternal, null).alert.text, "이 콘솔이 배포하지 않은 AI 스택입니다. 배포·제거는 배포한 곳에서 하세요.");
  const conflict = viewState(fx.statusConflict, null);
  assert.equal(conflict.alert.type, "error");
  assert.match(conflict.alert.text, /다음 스택은 이 콘솔이 만들지 않았습니다: example-env-gateway\./);
  assert.match(conflict.alert.text, /바꾸거나 지우지 않습니다/);
  assert.doesNotMatch(conflictText(fx.statusConflict), /example-env-bootstrap|appsignals/);
  for (const status of [fx.statusRecoverable, fx.statusExternal, fx.statusConflict, fx.statusBusy]) assert.equal(viewState(status, null).show.stacks, true);
  assert.equal(managedStacks(fx.statusDeployed).length, 6);                 // appsignals-mcp 는 관리 대상이 아니다
});

test("without the install right the content stays, the notice is added and there is no button", () => {
  for (const status of [fx.statusNotDeployed, fx.statusDeploying, fx.statusIncomplete, fx.statusDeployed, fx.statusRemoving, fx.statusBusy,
    fx.statusRecoverable, fx.statusExternal, fx.statusConflict]) {
    const viewer = fx.asViewer(status);
    const view = viewState(viewer, null);
    assert.equal(view.kind, status.state);
    assert.equal(view.canDeploy, false);
    assert.equal(notice(view, "forbidden").text, "배포 권한이 없습니다 (dbops-installers 그룹).");
    assert.equal(view.alert.text, viewState(status, null).alert.text);
    assert.deepEqual(actionsFor(viewer), [], status.state);
    for (const action of ["deploy", "remove"]) assert.equal(entryBlock(viewer, action), TEXT.forbidden);
  }
  assert.equal(notice(viewState(fx.statusDeployed, null), "forbidden"), undefined);
  assert.equal(fx.statusViewer.deployment.created_by, undefined);
  assert.equal(deploymentItems(fx.statusViewer).some((i) => i.label === "요청자"), false);
  assert.equal(deploymentItems(fx.statusDeployed).find((i) => i.label === "요청자").value, "cognito:operator@example.com#0a1b2c3d");
});

test("after a removal that did not finish, the page points at removal, never at a deployment re-run", () => {
  // 실패·취소·중단된 제거 뒤에 "다시 실행"(= 배포)을 권하면 방금 지운 스택이 다시 만들어진다
  const cases = [[fx.statusRemovalFailed, TEXT.removeFailed, "error"], [fx.statusRemovalCancelled, TEXT.removeCancelled, "warning"],
    [fx.statusRemovalInterrupted, TEXT.removeInterrupted, "error"]];
  for (const [status, text, type] of cases) {
    const view = viewState(status, null);
    assert.deepEqual([view.kind, view.alert.type, view.alert.text], ["incomplete", type, text], status.job.last.status);
    assert.match(view.alert.text, /제거/);
    assert.match(view.alert.text, /'제거 이어서 실행'/);
    assert.doesNotMatch(view.alert.text, /다시 실행하세요|다시 실행하면/);
    assert.equal(view.show.lastJob, true);
    const buttons = actionsFor(status);
    assert.deepEqual(buttons.map((b) => [b.id, b.label, b.variant, b.disabled]),
      [["resumeRemove", "제거 이어서 실행", "primary", false], ["deployAgain", "다시 배포", "normal", false]]);
    assert.equal(removalPending(status), true);
  }
  assert.doesNotMatch(TEXT.removeCancelled, /실패/);
  // 서버가 허용하는 동작을 따른다: 제거는 remove, 다시 배포는 deploy
  const blocked = actionsFor({ ...fx.statusRemovalFailed, actions: { deploy: false, remove: false, reconnect: false, recover: false,
    reasons: { remove: "R03 이유", deploy: "D 이유" } } });
  assert.deepEqual(blocked.map((b) => [b.disabled, b.reason]), [[true, "R03 이유"], [true, "D 이유"]]);
  // 입력 없이 가져온 배포는 다시 배포할 수 없다: 제거를 이어 가거나 연결을 새로 고친다
  const adopted = { ...fx.statusRemovalFailed, deployment: { ...fx.statusRemovalFailed.deployment, has_inputs: false } };
  assert.deepEqual(labels(adopted), ["제거 이어서 실행", "AI 연결 새로 고침"]);
  // 끝난 제거, 배포 작업, 다른 상태는 해당하지 않는다
  for (const status of [fx.statusIncomplete, fx.statusIncompleteInterrupted, fx.statusDeployed, fx.statusRemoving, fx.statusNotDeployed, null,
    { ...fx.statusRemovalFailed, job: { current: null, orphan: false, last: { ...fx.statusRemovalFailed.job.last, status: "succeeded" } } },
    { ...fx.statusRemovalFailed, state: "deployed" }]) assert.equal(removalPending(status), false);
  // 제거가 사전 확인에서 멈춰 아무것도 지우지 않았으면 (스택이 모두 그대로다) 상태는 deployed 이고 평소의 버튼이 나온다
  assert.deepEqual(labels({ ...fx.statusDeployed, job: { current: null, orphan: false, last: fx.statusRemovalFailed.job.last } }),
    ["AI 연결 새로 고침", "설정 변경 후 다시 배포", "제거", "조사 화면으로"]);
});

// ───────────────────────── 2) 버튼 ─────────────────────────

test("a button is enabled only when the server allows its action, and carries the server's reason otherwise", () => {
  const by = (status) => Object.fromEntries(actionsFor(status).map((b) => [b.id, b]));
  const incomplete = by(fx.statusIncomplete);
  assert.deepEqual(Object.keys(incomplete), ["rerun", "edit", "remove"]);
  assert.deepEqual(Object.values(incomplete).map((b) => b.disabled), [false, false, false]);
  assert.equal(incomplete.rerun.variant, "primary");

  const noDeploy = by({ ...fx.statusIncomplete, actions: { deploy: false, remove: true, reconnect: false, recover: false,
    reasons: { deploy: "이유 문장" } } });
  assert.deepEqual([noDeploy.rerun.disabled, noDeploy.edit.disabled, noDeploy.remove.disabled], [true, true, false]);
  assert.deepEqual([noDeploy.rerun.reason, noDeploy.edit.reason, noDeploy.remove.reason], ["이유 문장", "이유 문장", ""]);

  const deployed = by(fx.statusDeployed);
  assert.deepEqual(Object.values(deployed).map((b) => [b.id, b.disabled]),
    [["reconnect", false], ["redeploy", false], ["remove", false], ["investigate", false]]);
  const locked = by({ ...fx.statusDeployed, actions: { deploy: false, remove: false, reconnect: false, recover: false, reasons: { remove: "지금은 안 됩니다" } } });
  assert.deepEqual(Object.values(locked).map((b) => b.disabled), [true, true, true, false]);     // 조사 화면으로 가는 것은 서버 권한과 무관
  assert.equal(locked.remove.reason, "지금은 안 됩니다");
  // 연결되지 않은 배포에서는 연결 새로 고침이 주 버튼이고, 조사 화면 버튼은 없다
  const offline = by(fx.statusDeployedNotConnected);
  assert.deepEqual([offline.reconnect.variant, deployed.reconnect.variant, offline.investigate], ["primary", "normal", undefined]);

  assert.deepEqual(by(fx.statusNotDeployed).start, { id: "start", label: "배포 시작", variant: "primary", disabled: false, reason: "" });
  assert.equal(by(fx.statusRecoverable).recover.disabled, false);
  assert.equal(by({ ...fx.statusRecoverable, actions: { ...fx.statusRecoverable.actions, recover: false } }).recover.disabled, true);
  assert.equal(by(fx.statusBusy).refresh.disabled, false);
  // 취소는 진행 중인 작업의 id 가 있을 때만
  assert.equal(by(fx.statusDeploying).cancel.disabled, false);
  assert.equal(by(fx.statusRemoving).cancel.disabled, false);
  const lost = by({ ...fx.statusDeploying, job: { current: null, orphan: false, last: null } }).cancel;
  assert.deepEqual([lost.disabled, lost.reason], [true, "진행 중인 작업을 찾지 못했습니다."]);
  // actions 가 없는 응답은 아무것도 허용하지 않는다
  assert.deepEqual(actionsFor({ ...fx.statusDeployed, actions: undefined }).map((b) => b.disabled), [true, true, true, false]);
  assert.deepEqual(actionsFor(null), []);
});

test("the wizard and the removal view open only when the server allows the action", () => {
  assert.equal(entryBlock(fx.statusNotDeployed, "deploy"), null);
  assert.equal(entryBlock(fx.statusNotDeployed, "remove"), "제거할 AI 스택이 없습니다.");
  assert.equal(entryBlock(fx.statusDeployed, "remove"), null);
  assert.equal(entryBlock(fx.statusDeploying, "deploy"), "작업이 진행 중입니다.");
  assert.equal(entryBlock(fx.statusDeployedNoInputs, "deploy"), "가져온 배포는 입력 값 기록이 없어 다시 실행할 수 없습니다.");
  assert.match(entryBlock({ ...fx.statusExternal, actions: { deploy: false, remove: false } }, "deploy"), /지금은 배포를 시작할 수 없습니다/);
  assert.match(entryBlock({ ...fx.statusExternal, actions: { deploy: false, remove: false } }, "remove"), /지금은 제거를 시작할 수 없습니다/);
  assert.equal(entryBlock(null, "deploy"), null);
});

test("status is re-read on a timer only while it changes by itself", () => {
  assert.deepEqual([fx.statusDeploying, fx.statusRemoving, fx.statusBusy].map(shouldPollStatus), [true, true, true]);
  assert.deepEqual([fx.statusNotDeployed, fx.statusIncomplete, fx.statusDeployed, fx.statusRecoverable, fx.statusExternal, fx.statusConflict, null]
    .map(shouldPollStatus), [false, false, false, false, false, false, false]);
});

// ───────────────────────── 3) 마법사 ─────────────────────────

test("a field error leads back to the step that edits the field", () => {
  const expected = {
    "databases.postgresql": 0, "databases": 0, "master_secrets.sqlserver": 0, infra_mode: 0, infra_prefix: 0, "db_users.readonly": 0,
    "network.subnet_ids": 1, "network.subnet_ids[2]": 1, "metrics.amp_workspace_id": 1, "metrics.label_mode": 1, "metrics.redis_job": 1,
    "approval.iam_role_names": 2, "approval.iam_role_names[0]": 2, alarm_trigger: 2, notify_email: 2, rerun_db_bootstrap: 2,
  };
  for (const [field, step] of Object.entries(expected)) assert.equal(stepForField(field), step, field);
  for (const field of [null, undefined, "", "unknown", "databasesx", "stack.name"]) assert.equal(stepForField(field), null, String(field));
  // 초안의 모든 최상위 키가 어느 단계에 속한다
  for (const key of Object.keys(fx.draft)) assert.notEqual(stepForField(key), null, key);
  assert.equal(WIZARD_STEPS.length, 4);
  assert.deepEqual(WIZARD_STEPS.map((s) => s.title), ["대상 DB", "네트워크 · 지표", "승인 · 알림", "검토 및 배포"]);
  assert.equal(REVIEW_STEP, 3);
  assert.equal(stepLinkLabel("notify_email"), "3단계 · 승인 · 알림에서 수정");
  assert.equal(stepLinkLabel("nope"), "");

  const errors = fx.draftWithErrors.errors;
  assert.deepEqual(errorsForStep(errors, 0).map((e) => e.field), ["db_users.readonly"]);
  assert.deepEqual(errorsForStep(errors, 1), []);
  assert.deepEqual(errorsForStep(errors, 2).map((e) => e.field), ["notify_email"]);
  assert.equal(fieldError(errors, "db_users.readonly"), "소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다.");
  assert.equal(fieldError(errors, "db_users"), "소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다.");
  assert.equal(fieldError(errors, "db_users.action"), "");
  assert.equal(fieldError([{ field: "network.subnet_ids[1]", message: "a" }, { field: "network", message: "b" }], "network"), "a · b");
  assert.equal(fieldError(null, "x"), "");

  // 어느 입력에도 묶이지 않은 오류(field: null)는 어느 단계에도 속하지 않고, 경로 비교를 깨지 않는다
  const mixed = normalizeErrors([fx.unboundError, ...errors, null, "x"]);
  assert.deepEqual(mixed.map((e) => e.field), ["", "db_users.readonly", "notify_email"]);
  assert.equal(mixed[0].message, "스크립트로 넘길 수 없는 값이 있습니다.");
  assert.deepEqual([0, 1, 2].map((step) => errorsForStep(mixed, step).length), [1, 0, 1]);
  assert.equal(stepForField(mixed[0].field), null);
  assert.equal(fieldError(mixed, "db_users"), "소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다.");
  assert.deepEqual(normalizeErrors(undefined), []);
  assert.deepEqual(normalizeErrors({ field: "x" }), []);
});

test("an error of a step that no input shows is listed at the top of the step", () => {
  // 서버는 입력란 하나에 붙지 않는 오류도 낸다: 고른 DB 들의 조합(field "databases")이 대표적이다.
  // 그런 오류가 화면에 없으면 운영자는 이유를 모른 채 그 단계에서 다음으로 가지 못한다.
  const g = fx.groupErrors;
  assert.deepEqual(stepLevelErrors([g.vpc, g.prefix], 0), [g.vpc, g.prefix]);
  assert.deepEqual(stepLevelErrors([g.vpc], 1), []);
  // 입력란이 보여 주는 오류는 단계 머리에 다시 적지 않는다
  const shown = [...fx.draftWithErrors.errors, { field: "databases.mysql", message: "x" }, { field: "master_secrets.postgresql", message: "x" },
    { field: "infra_mode", message: "x" }, { field: "infra_prefix", message: "x" }, { field: "db_users.action", message: "x" },
    g.subnets, g.cidr, { field: "metrics.amp_workspace_id", message: "x" }, { field: "metrics.redis_job", message: "x" },
    { field: "metrics.label_mode", message: "x" }, { field: "approval.iam_role_names", message: "x" }, { field: "alarm_trigger", message: "x" },
    { field: "rerun_db_bootstrap", message: "x" }];
  for (const step of [0, 1, 2]) assert.deepEqual(stepLevelErrors(shown, step), [], String(step));
  // 그 단계에 속하지만 입력란이 없는 경로는 모두 단계 머리로 간다
  const loose = [{ field: "master_secrets", message: "a" }, { field: "db_users", message: "b" }, { field: "metrics", message: "c" },
    { field: "databases.oracle", message: "d" }];
  assert.deepEqual(stepLevelErrors(loose, 0).map((e) => e.message), ["a", "b", "d"]);
  assert.deepEqual(stepLevelErrors(loose, 1).map((e) => e.message), ["c"]);
  // 한 단계의 모든 오류는 입력란 아래 아니면 단계 머리, 둘 중 한 곳에 반드시 나온다
  const all = [...shown, ...loose, g.vpc];
  for (const step of [0, 1, 2]) {
    const top = stepLevelErrors(all, step);
    const below = errorsForStep(all, step).filter((e) => !top.includes(e));
    assert.equal(top.length + below.length, errorsForStep(all, step).length);
    for (const e of below) assert.notEqual(fieldError(all, e.field), "", e.field);
  }
  assert.deepEqual(stepLevelErrors(null, 0), []);
  assert.deepEqual(stepLevelErrors([g.vpc], 3), []);
});

test("database choices: ineligible entries are disabled and say why", () => {
  const options = databaseOptions(fx.inventory.databases.postgresql);
  assert.deepEqual(options.map((o) => [o.value, o.disabled]), [["example-db-postgresql-cluster", false], ["example-db-legacy-pg", true]]);
  assert.equal(options[0].description, "Aurora 클러스터 · 17.9 · available");      // 종류(Aurora 클러스터 · RDS 인스턴스)도 보여 준다
  assert.equal(options[1].description, "Aurora 클러스터 · 16.4 · available — Aurora PostgreSQL 17 이상이 필요합니다");
  assert.deepEqual(databaseOptions(undefined), []);
  assert.equal(databaseOptions([{ identifier: "a", eligible: false }])[0].description, "선택할 수 없습니다");
});

test("master-secret choices: candidates only, one suggestion, typed names are called out", () => {
  const pg = fx.inventory.master_secret_candidates.postgresql;
  assert.equal(suggestedSecret(pg), "rds!cluster-0a1b2c3d-example");                    // RDS 관리형이 먼저
  assert.equal(suggestedSecret(fx.inventory.master_secret_candidates.mysql), "example-db/mysql/master");   // 이름 규칙 후보가 하나뿐
  assert.equal(suggestedSecret(fx.inventory.master_secret_candidates.sqlserver), "");   // 둘이면 고르지 않는다
  assert.equal(suggestedSecret([]), "");
  const options = secretOptions(pg);
  assert.deepEqual(options.map((o) => [o.value, o.tags]), [["rds!cluster-0a1b2c3d-example", ["추천"]], ["example-db/postgresql/master", []]]);
  assert.match(options[0].description, /RDS가 관리하는 마스터 시크릿/);
  assert.deepEqual([isTypedSecret("legacy/admin", pg), isTypedSecret("example-db/postgresql/master", pg), isTypedSecret("", pg)], [true, false, false]);
  assert.equal(typedSecretNotice("legacy/admin"), "부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: legacy/admin");
  // 후보에는 이름·출처만 있다 (설명·ARN·값 없음)
  for (const engine of ENGINES) for (const c of fx.inventory.master_secret_candidates[engine]) assert.deepEqual(Object.keys(c).sort(), ["kms", "name", "source"]);
});

test("defaults fill only what is empty, and never a locked input", () => {
  const filled = applyInventoryDefaults(fx.emptyDraft, fx.inventory, fx.derived);
  assert.deepEqual(filled.databases, { postgresql: "example-db-postgresql-cluster", mysql: "example-db-mysql-cluster", sqlserver: "example-db-sqlserver" });
  assert.deepEqual(filled.master_secrets, { postgresql: "rds!cluster-0a1b2c3d-example", mysql: "example-db/mysql/master", sqlserver: "" });
  assert.deepEqual([filled.infra_mode, filled.infra_prefix], ["existing", "example-db"]);
  assert.deepEqual(filled.db_users, { readonly: "example_env_ro", action: "example_env_act" });
  assert.notEqual(filled, fx.emptyDraft);
  assert.equal(fx.emptyDraft.databases.postgresql, "");                                 // 입력을 고치지 않는다

  const published = applyInventoryDefaults(fx.emptyDraft, fx.inventoryNoExports, fx.derived);
  assert.deepEqual([published.infra_mode, published.infra_prefix], ["published", "example"]);
  // 이미 고른 값은 그대로
  assert.deepEqual(applyInventoryDefaults(fx.draft, fx.inventory, fx.derived), fx.draft);
  const chosen = { ...fx.emptyDraft, infra_mode: "published", infra_prefix: "exa", db_users: { readonly: "mine_ro", action: "" } };
  const kept = applyInventoryDefaults(chosen, fx.inventory, fx.derived);
  assert.deepEqual([kept.infra_mode, kept.infra_prefix, kept.db_users.readonly, kept.db_users.action], ["published", "exa", "mine_ro", "example_env_act"]);
  // 후보가 둘 이상이면 DB 를 대신 고르지 않는다
  const two = { ...fx.inventory, databases: { ...fx.inventory.databases, mysql: [...fx.inventory.databases.mysql, { identifier: "example-db-mysql-2", eligible: true }] } };
  assert.equal(applyInventoryDefaults(fx.emptyDraft, two, fx.derived).databases.mysql, "");
  // 스택이 있으면 잠긴 입력은 비어 있어도 채우지 않는다
  assert.deepEqual(applyInventoryDefaults(fx.emptyDraft, fx.inventory, fx.derivedLocked), fx.emptyDraft);
  assert.equal(applyInventoryDefaults(null, fx.inventory, fx.derived), null);
  assert.equal(applyInventoryDefaults(fx.draft, null, fx.derived), fx.draft);
});

test("an empty mode or prefix in the draft shows what the server decided, and nothing the operator chose is replaced", () => {
  // 스택이 있는 배포의 초안에 방식·접두사가 비어 있어도 (서버는 기록된 값으로 고정한다) 화면은 실제 값을 보여 준다
  const blank = { ...fx.draft, infra_mode: "", infra_prefix: "" };
  const lockedPublished = { ...fx.derivedLocked, infra_mode: "published", infra_prefix: "example-db" };
  const adopted = adoptDerived(blank, lockedPublished);
  assert.deepEqual([adopted.infra_mode, adopted.infra_prefix], ["published", "example-db"]);
  assert.deepEqual([blank.infra_mode, blank.infra_prefix], ["", ""]);                    // 입력을 고치지 않는다
  assert.deepEqual({ ...adopted, infra_mode: "", infra_prefix: "" }, blank);             // 다른 값은 그대로
  // 잠긴 입력은 조회 기본값으로 채우지 않으므로, 서버 값이 먼저 들어가야 한다
  assert.equal(applyInventoryDefaults(blank, fx.inventory, lockedPublished).infra_mode, "");
  assert.equal(applyInventoryDefaults(adopted, fx.inventory, lockedPublished).infra_mode, "published");
  // 게시 방식에서 접두사만 비웠으면 서버가 쓸 접두사를 보여 준다
  assert.equal(adoptDerived({ ...fx.draft, infra_mode: "published", infra_prefix: "" }, { ...fx.derived, infra_mode: "published", infra_prefix: "example" }).infra_prefix,
    "example");
  // 운영자가 고른 값은 서버 값과 달라도 바꾸지 않는다 (다르면 서버가 입력 오류로 알린다)
  assert.equal(adoptDerived(fx.draft, lockedPublished), fx.draft);
  const other = { ...fx.draft, infra_mode: "published", infra_prefix: "" };
  assert.equal(adoptDerived(other, fx.derived), other);                                   // 방식이 다르면 접두사도 채우지 않는다
  // 서버가 아직 정하지 못했거나(DB 를 다 고르지 않음) 모르는 값이면 그대로 둔다
  for (const derived of [null, undefined, {}, { infra_mode: "", infra_prefix: "" }, { infra_mode: null, infra_prefix: null },
    { infra_mode: "something_else", infra_prefix: "example-db" }, { infra_mode: "toString", infra_prefix: "x" }]) {
    assert.equal(adoptDerived(blank, derived), blank, JSON.stringify(derived));
  }
  assert.equal(adoptDerived(null, fx.derived), null);
});

test("a database that is no longer in the inventory is not sent as an inventory query", () => {
  const stale = { ...fx.draft.databases, mysql: "example-db-mysql-deleted" };
  assert.deepEqual(listedDatabases(fx.inventory, fx.draft.databases), fx.draft.databases);
  assert.deepEqual(listedDatabases(fx.inventory, stale), { ...fx.draft.databases, mysql: "" });
  assert.equal(inventoryPath(listedDatabases(fx.inventory, stale)),
    "/api/ai-deploy/inventory?postgresql=example-db-postgresql-cluster&sqlserver=example-db-sqlserver");
  // 목록을 아직 받지 못했으면 아무것도 보내지 않는다
  assert.equal(inventoryPath(listedDatabases(null, fx.draft.databases)), "/api/ai-deploy/inventory");
  assert.deepEqual(listedDatabases(fx.inventory, undefined), { postgresql: "", mysql: "", sqlserver: "" });
});

test("mode and prefix: switching keeps a usable prefix; everything immutable locks once a stack exists", () => {
  assert.deepEqual(INFRA_MODE_LABEL, { existing: "기존 인프라 Export 사용", published: "이 콘솔이 Export 게시" });
  const toPublished = switchMode(fx.draft, "published", fx.inventory);
  assert.deepEqual([toPublished.infra_mode, toPublished.infra_prefix], ["published", "example-db"]);      // 제안 접두사
  const custom = switchMode({ ...fx.draft, infra_mode: "published", infra_prefix: "exa" }, "published", fx.inventory);
  assert.equal(custom.infra_prefix, "exa");
  const back = switchMode({ ...fx.draft, infra_mode: "published", infra_prefix: "exa" }, "existing", fx.inventory);
  assert.deepEqual([back.infra_mode, back.infra_prefix], ["existing", "example-db"]);
  assert.equal(switchMode(fx.draft, "existing", { prefixes: { existing: ["ex", "example", "exam"] } }).infra_prefix, "example");   // 가장 긴 후보
  assert.equal(switchMode(fx.draft, "existing", fx.inventoryNoExports).infra_prefix, "");

  for (const field of ["databases.mysql", "master_secrets.postgresql", "infra_mode", "infra_prefix", "db_users.readonly", "network.subnet_ids"]) {
    assert.equal(isLocked(fx.derivedLocked, field), true, field);
    assert.equal(isLocked(fx.derived, field), false, field);
  }
  for (const field of ["metrics.amp_workspace_id", "approval.iam_role_names", "alarm_trigger", "notify_email", "rerun_db_bootstrap"]) {
    assert.equal(isLocked(fx.derivedLocked, field), false, field);
  }
  assert.equal(isLocked(null, "databases"), false);
  assert.equal(isLocked({ prefix_locked: true }, "infra_prefix"), true);

  assert.deepEqual(prefixMatches(fx.inventory, "example-db").map((m) => m.identifier),
    ["example-db-postgresql-cluster", "example-db-legacy-pg", "example-db-mysql-cluster", "example-db-sqlserver"]);
  assert.deepEqual(prefixMatches(fx.inventory, "example-db-my").map((m) => [m.engine, m.identifier]), [["mysql", "example-db-mysql-cluster"]]);
  assert.deepEqual(prefixMatches(fx.inventory, ""), []);
});

test("network and metrics choices", () => {
  assert.deepEqual(databaseVpc(fx.inventory, fx.draft.databases), { vpcId: "vpc-0a1b2c3d4e5f60718", mixed: false });
  assert.deepEqual(databaseVpc(fx.inventory, fx.emptyDraft.databases), { vpcId: "", mixed: false });
  const split = { ...fx.inventory, databases: { ...fx.inventory.databases, sqlserver: [{ ...fx.inventory.databases.sqlserver[0], vpc_id: "vpc-0fedcba987654321f" }] } };
  assert.deepEqual(databaseVpc(split, fx.draft.databases), { vpcId: "", mixed: true });

  assert.deepEqual(defaultSubnets(fx.network), ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"]);
  assert.deepEqual(defaultSubnets(null), []);
  // 서버가 제안한 서브넷(고른 DB 의 보안 그룹이 받아 주는 것)이 있으면 그것을 고른다. 고를 수 없는 것은 뺀다
  assert.deepEqual(defaultSubnets(fx.network, fx.inventory), ["subnet-0ddd3333eeee4444f"]);
  const stale = { defaults: { subnet_ids: ["subnet-0aaa5555bbbb6666c", "subnet-0ffffffffffffffff"] } };
  assert.deepEqual(defaultSubnets(fx.network, stale), ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"]);
  assert.deepEqual(defaultSubnets(fx.network, { defaults: {} }), ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"]);
  // 서버는 서브넷을 6개까지만 받는다: NAT 경로가 있는 서브넷이 더 많아도 6개까지만 골라 둔다
  const wide = { subnets: Array.from({ length: 9 }, (_, n) => ({ id: `subnet-0aaa000000000000${n}`, route: "nat", selectable: true })) };
  assert.equal(MAX_SUBNETS, 6);
  assert.deepEqual(defaultSubnets(wide), wide.subnets.slice(0, 6).map((subnet) => subnet.id));
  assert.equal(defaultSubnets(wide, { defaults: { subnet_ids: wide.subnets.map((subnet) => subnet.id) } }).length, 6);
  const subnets = subnetOptions(fx.network);
  assert.deepEqual(subnets.map((o) => o.disabled), [false, false, true, true]);
  assert.match(subnets[0].description, /ap-northeast-2a · 100\.64\.10\.0\/24 · NAT 경로/);
  assert.match(subnets[2].description, /인터넷 게이트웨이/);

  const amp = ampOptions(fx.inventory.amp_workspaces);
  assert.deepEqual(amp.map((o) => [o.value, Boolean(o.disabled)]), [["", false], ["ws-0a1b2c3d-example", false], ["ws-9f8e7d6c-example", true]]);
  assert.equal(amp[0], AMP_NONE);
  assert.equal(amp[1].label, "example-db-amp");
  assert.deepEqual(ampOptions(undefined), [AMP_NONE]);
  // 별칭이 접두사로 시작하는 첫 워크스페이스가 강제된다
  assert.equal(forcedAmpId(fx.inventory, "example-db"), "ws-0a1b2c3d-example");
  assert.equal(forcedAmpId(fx.inventory, "other"), "ws-9f8e7d6c-example");
  assert.equal(forcedAmpId(fx.inventory, "nothing-matches"), "");
  assert.equal(forcedAmpId(fx.inventory, ""), "");
  assert.equal(forcedAmpId(null, "example-db"), "");
  assert.deepEqual(LABEL_MODES.map((m) => m.value), ["cluster_endpoint", "per_instance", "target_id"]);
  assert.equal(WIZARD_LABEL_MODE, "target_id");
  // 설치 마법사의 지표 미러: 하나면 별칭 규칙보다 먼저 강제되고, 둘 이상이면 강제하지 않는다 (운영자가 고른다)
  const mirror = { id: "ws-mirror-1", alias: "mon-eks-metrics", status: "ACTIVE", mirror_of: "mon-eks" };
  const withMirror = { amp_workspaces: [...fx.inventory.amp_workspaces, mirror] };
  assert.equal(forcedAmpId(withMirror, "example-db"), "ws-mirror-1");
  assert.equal(forcedAmpId(withMirror, ""), "");
  assert.deepEqual(metricsMirrors(withMirror).map((w) => w.id), ["ws-mirror-1"]);
  assert.match(ampOptions(withMirror.amp_workspaces)[3].description, /EKS mon-eks 지표 미러/);
  const two = { amp_workspaces: [...withMirror.amp_workspaces, { ...mirror, id: "ws-mirror-2", mirror_of: "other-eks" }] };
  assert.equal(forcedAmpId(two, "example-db"), "");
  const creating = { amp_workspaces: [...fx.inventory.amp_workspaces, { ...mirror, status: "CREATING" }] };
  assert.equal(forcedAmpId(creating, "example-db"), "ws-0a1b2c3d-example");   // 아직 ACTIVE 가 아닌 미러는 세지 않는다
  for (const m of LABEL_MODES) assert.ok(m.description.length > 10);
});

test("approver role names: one per line, a comma is never a separator and is refused", () => {
  assert.deepEqual(parseRoleNames("ops-approver\n  dba-oncall \n\n"), ["ops-approver", "dba-oncall"]);
  assert.deepEqual(parseRoleNames("a,b"), ["a,b"]);                        // 쉼표로 나누지 않는다: 그대로 두어 오류로 보인다
  assert.deepEqual(parseRoleNames(""), []);
  assert.equal(ROLE_COMMA_ERROR, "쉼표가 들어간 역할 이름은 승인자 목록에 쓸 수 없습니다");
  for (const names of [["a,b"], [","], ["x,"], ["ok", "bad,name"]]) assert.equal(roleNamesError(names), ROLE_COMMA_ERROR, names.join("|"));
  assert.equal(roleNamesError(["ops-approver", "Team+Role=1.2@x_y"]), "");
  assert.equal(roleNamesError([]), "");
  assert.match(roleNamesError(["a", "b", "c", "d", "e", "f"]), /5개까지/);
  assert.match(roleNamesError(["has space"]), /이름/);
  assert.match(roleNamesError(["x".repeat(65)]), /이름/);
  assert.match(roleNamesError(["역할"]), /이름/);
});

test("setPath updates one value without touching the original draft", () => {
  const next = setPath(fx.draft, "metrics.label_mode", "per_instance");
  assert.equal(next.metrics.label_mode, "per_instance");
  assert.equal(fx.draft.metrics.label_mode, "cluster_endpoint");
  assert.equal(next.databases, fx.draft.databases);                         // 건드리지 않은 가지는 그대로
  assert.deepEqual(setPath({}, "a.b.c", 1), { a: { b: { c: 1 } } });
  assert.deepEqual(setPath(null, "a", 1), { a: 1 });
});

// ───────────────────────── 4) 점검 · 확인 문구 · 로그 · 경로 ─────────────────────────

test("checks: errors first, the server's order kept inside a severity, any error blocks", () => {
  const sorted = sortChecks(fx.checksBlocked);
  assert.deepEqual(sorted.map((c) => c.id), ["P11", "P03", "P13", "P19", "P10", "P08"]);
  assert.deepEqual(sorted.map((c) => c.severity), ["error", "error", "warning", "info", "ok", "ok"]);
  assert.deepEqual(fx.checksBlocked.map((c) => c.id), ["P10", "P13", "P19", "P08", "P11", "P03"]);      // 입력은 그대로
  assert.deepEqual(sortChecks(null), []);
  assert.deepEqual(sortChecks([{ id: "a", severity: "odd" }, { id: "b", severity: "error" }]).map((c) => c.id), ["b", "a"]);
  assert.deepEqual(checkCounts(fx.checksBlocked), { error: 2, warning: 1, info: 1, ok: 2 });
  assert.equal(checkSummary(fx.checksOk), "오류 0 · 경고 1 · 참고 1 · 통과 2");

  assert.equal(isBlocked(fx.planOk), false);
  assert.equal(isBlocked(fx.planBlocked), true);
  assert.equal(isBlocked({ ...fx.planOk, blocking: true }), true);                      // 서버가 막으면 막힌다
  assert.equal(isBlocked({ ...fx.planBlocked, blocking: false }), true);                // 오류 점검이 있으면 서버 표시와 무관하게 막힌다
  assert.equal(isBlocked(null), true);
  assert.equal(isBlocked({ ...fx.planOk, plan: null }), true);
  assert.equal(isBlocked({ ...fx.planOk, digest: "" }), true);                          // digest 없이는 요청할 수 없다
  assert.equal(isBlocked({ ...fx.planOk, checks: [{ id: "w", severity: "warning" }] }), false);
  assert.equal(isBlocked(fx.removalPlan), false);
  assert.equal(isBlocked(fx.removalPlanBlocked), true);
});

test("the typed confirmation must equal the expected text exactly", () => {
  assert.equal(confirmMatches("example-env", "example-env"), true);
  assert.equal(confirmMatches("delete example-env", fx.removalPlan.plan.confirm_text), true);
  for (const wrong of ["", "example-en", "example-env ", " example-env", "Example-env", "delete  example-env", "example-env\n"]) {
    assert.equal(confirmMatches(wrong, "example-env"), false, JSON.stringify(wrong));
  }
  // 기대 문구가 없으면 무엇을 입력해도 통과하지 않는다
  for (const expected of ["", null, undefined, 0]) assert.equal(confirmMatches(expected ?? "", expected), false);
  assert.equal(confirmMatches(undefined, undefined), false);
});

test("the log keeps the last 400,000 characters", () => {
  assert.equal(LOG_LIMIT, 400000);
  assert.equal(appendLog("", "abc"), "abc");
  assert.equal(appendLog("abc", "def"), "abcdef");
  assert.equal(appendLog("abc", ""), "abc");
  assert.equal(appendLog(undefined, undefined), "");
  const full = "x".repeat(LOG_LIMIT);
  assert.equal(appendLog(full, ""), full);
  const next = appendLog(full, "END");
  assert.equal(next.length, LOG_LIMIT);
  assert.ok(next.endsWith("xEND") && next.startsWith("x"));
  const huge = appendLog("old", "y".repeat(LOG_LIMIT + 10));
  assert.equal(huge.length, LOG_LIMIT);
  assert.doesNotMatch(huge.slice(0, 10), /old/);
  let log = "";
  for (let i = 0; i < 5; i += 1) log = appendLog(log, `${i}`.repeat(150000));
  assert.equal(log.length, LOG_LIMIT);
  assert.ok(log.endsWith("4".repeat(150000)));
});

test("log polling goes on while the job is active or new text arrived", () => {
  assert.equal(shouldContinueLog(fx.jobRunning, { text: "", next: 0 }), true);
  assert.equal(shouldContinueLog({ status: "cancelling" }, { text: "" }), true);
  assert.equal(shouldContinueLog(fx.jobFailed, fx.logChunk), true);                       // 끝났지만 아직 읽을 글이 있다
  assert.equal(shouldContinueLog(fx.jobFailed, { text: "", next: 58 }), false);
  assert.equal(shouldContinueLog({ status: "interrupted" }, { text: "" }), false);
  assert.deepEqual(["running", "cancelling", "succeeded", "failed", "cancelled", "interrupted"].map((status) => jobIsActive({ status })),
    [true, true, false, false, false, false]);
});

test("API paths and links are built only from validated ids", () => {
  assert.equal(AI_DEPLOY_HOME, "#/ai-deploy");
  assert.deepEqual(AI_DEPLOY_HREF, { status: "#/ai-deploy", wizard: "#/ai-deploy/wizard", jobs: "#/ai-deploy/jobs", remove: "#/ai-deploy/remove",
    investigations: "#/investigations" });
  for (const path of Object.values(AI_DEPLOY_API)) assert.match(path, /^\/api\/ai-deploy\/[a-z/-]+$/);
  assert.equal(AI_DEPLOY_API.removalPlan, "/api/ai-deploy/removal-plan");
  assert.equal(jobPath(fx.JOB_ID), `/api/ai-deploy/jobs/${fx.JOB_ID}`);
  assert.equal(jobLogPath(fx.JOB_ID, 18342), `/api/ai-deploy/jobs/${fx.JOB_ID}/log?offset=18342`);
  assert.equal(jobLogPath(fx.JOB_ID), `/api/ai-deploy/jobs/${fx.JOB_ID}/log?offset=0`);
  for (const offset of [-1, 1.5, "7", NaN, null]) assert.equal(jobLogPath(fx.JOB_ID, offset), `/api/ai-deploy/jobs/${fx.JOB_ID}/log?offset=0`);
  assert.equal(jobCancelPath(fx.JOB_ID), `/api/ai-deploy/jobs/${fx.JOB_ID}/cancel`);
  assert.equal(jobHref(fx.JOB_ID), `#/ai-deploy/jobs/${fx.JOB_ID}`);
  for (const bad of ["", "abc", "../status", `${fx.JOB_ID}/x`, `${fx.JOB_ID}?a=1`, fx.JOB_ID.toUpperCase(), null, undefined, 7]) {
    assert.equal(isJobId(bad), false, String(bad));
    assert.equal(jobPath(bad), null);
    assert.equal(jobLogPath(bad, 0), null);
    assert.equal(jobCancelPath(bad), null);
    assert.equal(jobHref(bad), "#/ai-deploy/jobs");
  }
  assert.equal(networkPath("vpc-0a1b2c3d4e5f60718"), "/api/ai-deploy/inventory/network?vpc_id=vpc-0a1b2c3d4e5f60718");
  for (const bad of ["", "vpc-xyz", "vpc-0a1b2c3d&x=1", "subnet-0aaa1111bbbb2222c", null]) assert.equal(networkPath(bad), null);
  assert.equal(inventoryPath(fx.draft.databases),
    "/api/ai-deploy/inventory?postgresql=example-db-postgresql-cluster&mysql=example-db-mysql-cluster&sqlserver=example-db-sqlserver");
  assert.equal(inventoryPath({ postgresql: "a&b=c", mysql: "", other: "x" }), "/api/ai-deploy/inventory?postgresql=a%26b%3Dc");
  assert.equal(inventoryPath(fx.emptyDraft.databases), "/api/ai-deploy/inventory");
  assert.equal(inventoryPath(undefined), "/api/ai-deploy/inventory");
});

// ───────────────────────── 문구 ─────────────────────────

test("labels for ownership, stack status, steps, jobs and connection", () => {
  assert.deepEqual(OWNERSHIP_LABEL, { owned: "이 콘솔이 배포", unclaimed: "이 콘솔 기록 없음", external: "외부에서 배포", absent: "없음" });
  const [deployer, , gateway, harness] = fx.statusIncomplete.stacks;
  assert.equal(ownershipLabel(deployer), "이 콘솔이 배포");
  assert.equal(ownershipLabel(harness), "없음");
  assert.equal(ownershipLabel(fx.statusRecoverable.stacks[0]), "이 콘솔 기록 없음");
  assert.equal(ownershipLabel(fx.statusExternal.stacks[1]), "외부에서 배포");
  const mcp = fx.statusDeployed.stacks.at(-1);
  assert.equal(ownershipLabel(mcp), "없음");
  // 다른 방법으로 만든 도구 스택은 조회만 한다. 배포 마법사의 "서비스 조사"로 이 콘솔이 만든 것은 다른 스택과 같이 적는다
  assert.match(ownershipLabel({ ...mcp, exists: true, status: "CREATE_COMPLETE", ownership: "external" }), /이 콘솔이 만들지 않음/);
  assert.equal(ownershipLabel({ ...mcp, exists: true, status: "CREATE_COMPLETE", ownership: "owned", managed: true }), "이 콘솔이 배포");
  assert.equal(ownershipLabel(null), "-");

  assert.deepEqual(stackBadge(deployer), { type: "success", label: "CREATE_COMPLETE" });
  assert.deepEqual(stackBadge(gateway), { type: "error", label: "ROLLBACK_COMPLETE" });
  assert.deepEqual(stackBadge(harness), { type: "stopped", label: "없음" });
  assert.deepEqual(stackBadge({ exists: true, status: "UPDATE_IN_PROGRESS" }), { type: "in-progress", label: "UPDATE_IN_PROGRESS" });
  assert.deepEqual(stackBadge({ exists: true, status: "UPDATE_ROLLBACK_FAILED" }), { type: "warning", label: "UPDATE_ROLLBACK_FAILED" });
  assert.deepEqual(stackBadge({ exists: true, status: "REVIEW_IN_PROGRESS" }), { type: "error", label: "REVIEW_IN_PROGRESS" });   // 다시 만들 스택
  assert.deepEqual(stackBadge({ exists: true, status: "DELETE_COMPLETE" }), { type: "stopped", label: "없음" });

  assert.deepEqual(["pending", "running", "succeeded", "failed", "skipped"].map((s) => stepBadge(s).state),
    ["waiting", "running", "succeeded", "failed", "stopped"]);
  assert.deepEqual([stepBadge("pending").label, stepBadge("skipped").label, stepBadge("failed").label], ["대기", "건너뜀", null]);
  assert.deepEqual(stepBadge("odd"), { state: "unknown", label: "odd" });

  assert.deepEqual([jobTitle(fx.jobFailed), jobTitle({ kind: "ai-remove" }), jobTitle({ kind: "x" }), jobTitle(null)],
    ["AI 스택 배포", "AI 스택 제거", "x", "-"]);
  assert.equal(ACTION_LABEL.recover, "이 콘솔로 가져오기");

  const items = connectionItems(fx.statusDeployed.connection);
  assert.deepEqual(items.map((i) => [i.label, i.value, i.ok]), [["AI 백엔드", "연결됨", true], ["조사 대상", "4개", true], ["지표 (AMP)", "연결됨", true],
    ["Harness", "확인됨", true], ["마지막 확인", "2026-11-18T03:41:12Z", null]]);
  assert.deepEqual(connectionItems(undefined).map((i) => i.value), ["연결 안 됨", "0개", "연결 안 됨", "확인 안 됨", ""]);
  const info = Object.fromEntries(deploymentItems(fx.statusDeployedNoInputs).map((i) => [i.label, i.value]));
  assert.equal(info["기반 Export"], "기존 인프라 Export 사용");
  assert.equal(info["기록 상태"], "배포됨 (가져온 배포)");
  assert.equal(info["환경 이름"], "example-env");
  assert.deepEqual(deploymentItems(fx.statusNotDeployed), []);
});

test("the status page names only the engines the deployment uses, without claiming action accounts", () => {
  const row = (engines) => deploymentItems({ ...fx.statusDeployed, deployment: { ...fx.statusDeployed.deployment, engines } })
    .find((item) => item.label === "AI 스택 엔진")?.value;
  assert.equal(row(["postgresql", "mysql", "sqlserver"]), "PostgreSQL, MySQL, SQL Server (조사만)");
  assert.equal(row(["mysql"]), "MySQL");
  assert.equal(row(["mysql", "postgresql"]), "PostgreSQL, MySQL");
  assert.equal(row([]), "-");
  assert.equal(row(undefined), undefined);          // 엔진을 알려 주지 않는 예전 서버: 줄을 만들지 않는다
  assert.equal(deployedEnginesText(["sqlserver"]), "SQL Server (조사만)");
  const labels = deploymentItems({ ...fx.statusDeployed, deployment: { ...fx.statusDeployed.deployment, engines: ["mysql"] } }).map((i) => i.label);
  assert.equal(labels[labels.indexOf("DB 접두사") + 1], "AI 스택 엔진");
});

test("error texts: the fixed codes of the API, never an exception text", () => {
  for (const code of ["bad_request", "confirm_mismatch", "forbidden", "origin_required", "not_found", "job_running", "policy_bundle_invalid", "state_conflict", "plan_changed",
    "preflight_failed", "agent_skipped", "aws_error", "job_start_failed", "internal"]) {
    assert.ok(ERROR_TEXT[code], code);
    // 서버 문장이 없으면(HTTP nnn) 화면의 고정 문장을 쓴다
    assert.equal(errorText(Object.assign(new Error("HTTP 409"), { status: 409, code })), ERROR_TEXT[code], code);
  }
  // 서버가 보낸 고정 문장은 그대로 보여 준다: AWS 실패는 연산 이름과 오류 코드까지, 작업을 시작하지 못한 것은 그 문장으로
  assert.equal(errorText(fx.errorAws), "AWS 호출에 실패했습니다 (cloudformation:DescribeStacks: Throttling).");
  assert.equal(errorText(fx.errorJobStart), "작업을 시작하지 못했습니다. 콘솔 호스트의 상태를 확인하세요.");
  assert.equal(errorText(Object.assign(new Error("기존 실행기 정책 번들이 있으나 중앙 바인딩을 확인할 수 없습니다."),
    { status: 409, code: "policy_bundle_invalid" })), "기존 실행기 정책 번들이 있으나 중앙 바인딩을 확인할 수 없습니다.");
  // internal 과 모르는 코드는 서버 글을 내지 않는다
  assert.equal(errorText(fx.errorInternal), ERROR_TEXT.internal);
  const odd = errorText(Object.assign(new Error("Traceback (most recent call last)"), { status: 500, code: "weird" }));
  assert.doesNotMatch(odd, /Traceback/);
  assert.equal(errorText(Object.assign(new Error("not found"), { status: 404 })), "요청을 처리하지 못했습니다. 잠시 뒤 다시 시도하세요.");
  // 서버에 닿지 못했을 때는 api.js 의 안내 문장
  assert.equal(errorText(Object.assign(new Error("콘솔과의 연결이 끊겼습니다."), { status: 0 })), "콘솔과의 연결이 끊겼습니다.");
  assert.equal(errorText(null), "");
});

test("preview texts: operations, script variables, lists", () => {
  assert.deepEqual(["create", "update", "recreate", "delete", "skip", "odd", undefined].map(operationLabel),
    ["새로 만듦", "변경", "삭제 후 다시 만듦", "삭제", "건너뜀 (없음)", "odd", "-"]);
  const text = parametersText(fx.plan.parameters);
  assert.deepEqual(text.split("\n").filter((l) => !l.startsWith(" ")), ["bootstrap:", "gateway:", "harness:", "executor:", "workflow:"]);
  assert.match(text, /^bootstrap:\n {2}ENV_NAME: example-env\n {2}INFRA_PREFIX: example-db\n/);
  assert.match(text, /\n {2}POSTGRESQL_MASTER_SECRET_ARN: example-db\/postgresql\/master\n/);      // 시크릿은 이름으로 온다
  assert.match(text, /\nworkflow:\n(?: {2}.+\n)* {2}ALARM_TRIGGER_STATE: DISABLED/);
  assert.equal(parametersText({ workflow: { A: "" }, bootstrap: {}, extra: { B: 1 } }), 'bootstrap:\n  # 추가 변수 없음\nworkflow:\n  A: ""\nextra:\n  B: 1');
  assert.equal(parametersText(undefined), "");
  assert.doesNotMatch(text, /MODEL_ID|WORKSHOP_GRADE/);

  assert.deepEqual(planLines(fx.plan.retained_on_removal), fx.plan.retained_on_removal);
  assert.deepEqual(planLines([{ name: "버킷", detail: "남음" }, { title: "계정" }, "글", {}]), ["버킷 — 남음", "계정", "글"]);
  assert.deepEqual(planLines(fx.retained), retainedLines(fx.retained));
  assert.deepEqual(planLines(null), []);
  // 제거 계획의 "남는 것"은 작업 결과와 같은 모양({buckets, db_users, notes})으로 온다
  const kept = planLines(fx.removalPlan.plan.retained);
  assert.equal(kept.length, 3);
  assert.match(kept[0], /^S3 버킷 example-env-artifacts-example$/);
  assert.match(kept[2], /모든 객체 버전과 함께 남습니다/);
  assert.deepEqual(planLines({ buckets: [], db_users: [], notes: [] }), []);

  // 참고 문장: 직접 입력한 시크릿 경고는 화면이 따로 보여 주므로 뺀다 (백틱이 있어도 같은 문장으로 본다)
  assert.deepEqual(planNotes(fx.plan), ["마스터 시크릿의 값은 콘솔이 읽지 않습니다. 부트스트랩 Lambda 만 VPC 안에서 읽습니다."]);
  assert.deepEqual(planNotes({ notes: ["부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: `x`"], master_secrets: [{ engine: "mysql", name: "x", typed: false }] }),
    ["부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: `x`"]);
  assert.deepEqual(planNotes({ notes: [null, "", 3, "글"] }), ["글"]);
  assert.deepEqual(planNotes(null), []);
});

// ───────────────────────── 서비스 조사 (선택) ─────────────────────────

test("service investigation: what can be chosen comes from the server's list", () => {
  assert.deepEqual(serviceEnvironmentOptions(fx.inventory).map((o) => [o.value, o.label]),
    [["eks:example-eks/shop", "shop"], ["eks:example-eks/billing", "billing"]]);
  assert.match(serviceEnvironmentOptions(fx.inventory)[0].description, /서비스 2개/);
  assert.deepEqual(serviceOptions(fx.inventory, "eks:example-eks/shop").map((o) => o.value), ["shop-api", "shop-web"]);
  assert.match(serviceOptions(fx.inventory, "eks:example-eks/shop")[0].description, /svc-shop-api/);
  assert.deepEqual(serviceOptions(fx.inventory, "eks:other/none"), []);
  assert.deepEqual(serviceEnvironmentOptions({}), []);
  assert.equal(maxServices(fx.inventory), 20);
  assert.equal(maxServices({}), 20);
});

test("service investigation: the switch explains why it cannot be turned on", () => {
  assert.deepEqual(serviceAvailability(fx.inventory), { available: true, reason: "", links: false });
  assert.deepEqual(serviceAvailability(null), { available: false, reason: "", links: false });           // 조회 전에는 문장이 없다
  const none = serviceAvailability(fx.inventoryNoServices);
  assert.equal(none.available, false);
  assert.equal(none.reason, SERVICE_TEXT.noServices);
  assert.equal(none.links, true);                                   // 애드온 설치·앱 등록으로 가는 버튼을 낸다
  const noCluster = serviceAvailability(fx.inventoryNoCluster);
  assert.equal(noCluster.reason, SERVICE_TEXT.noCluster);
  assert.equal(noCluster.links, false);
  const unreadable = serviceAvailability(fx.inventoryServicesUnreadable);
  assert.equal(unreadable.available, false);
  assert.match(unreadable.reason, /읽지 못했습니다.*application-signals:ListServices: AccessDeniedException/);
  const foreign = serviceAvailability(fx.inventoryForeignTool);
  assert.equal(foreign.available, false);
  assert.match(foreign.reason, /example-env-appsignals-mcp 스택이 이미 있고 이 콘솔이 만든 것이 아닙니다/);
  assert.equal(serviceAvailability(fx.inventoryOwnedTool).available, true);
});

test("service investigation: turning it on fills the only environment, turning it off keeps the selection", () => {
  const one = { ...fx.inventory, app_services: { ...fx.inventory.app_services, candidates: [fx.inventory.app_services.candidates[0]] } };
  const on = toggleServiceInvestigation(fx.draft, true, one);
  assert.deepEqual(on.app_services, { enabled: true, environment: "eks:example-eks/shop", services: ["shop-api", "shop-web"] });
  assert.equal(fx.draft.app_services.enabled, false);                                    // 원본은 바꾸지 않는다
  // 환경이 둘이면 고르게 둔다
  assert.deepEqual(toggleServiceInvestigation(fx.draft, true, fx.inventory).app_services, { enabled: true, environment: "", services: [] });
  // 이미 고른 환경이 목록에 있으면 그대로 둔다
  const kept = toggleServiceInvestigation({ ...fx.draftWithServices, app_services: { ...fx.draftWithServices.app_services, enabled: false,
    services: ["shop-api"] } }, true, one);
  assert.deepEqual(kept.app_services, { enabled: true, environment: "eks:example-eks/shop", services: ["shop-api"] });
  const off = toggleServiceInvestigation(fx.draftWithServices, false, fx.inventory);
  assert.deepEqual(off.app_services, { enabled: false, environment: "eks:example-eks/shop", services: ["shop-api", "shop-web"] });
  // 환경을 바꾸면 그 환경의 서비스를 상한까지 고른 채로 시작한다
  const switched = switchServiceEnvironment(fx.draftWithServices, "eks:example-eks/billing", fx.inventory);
  assert.deepEqual(switched.app_services, { enabled: true, environment: "eks:example-eks/billing", services: ["invoice-api"] });
  const many = { app_services: { max_services: 2, candidates: [{ environment: "eks:c/n", namespace: "n", services: ["a", "b", "c"] }] } };
  assert.deepEqual(switchServiceEnvironment(fx.draft, "eks:c/n", many).app_services.services, ["a", "b"]);
});

test("service investigation: errors land on step 3 and the preview says what this deployment does", () => {
  assert.equal(stepForField("app_services.enabled"), 2);
  assert.equal(stepForField("app_services.services"), 2);
  assert.match(stepLinkLabel("app_services.environment"), /3단계/);
  const errors = normalizeErrors([{ field: "app_services.services", message: "조사할 서비스를 하나 이상 고르세요." }]);
  assert.equal(fieldError(errors, "app_services.services"), "조사할 서비스를 하나 이상 고르세요.");
  assert.deepEqual(stepLevelErrors(errors, 2), []);                 // 입력란 아래에 보이므로 단계 머리에 다시 내지 않는다
  assert.equal(serviceInvestigationSummary(fx.plan), "꺼짐");
  assert.equal(serviceInvestigationSummary({ app_services: { mode: "deploy", environment: "eks:example-eks/shop", services: ["shop-api", "shop-web"] } }),
    "켜짐 — eks:example-eks/shop 의 서비스 2개 (shop-api, shop-web)");
  assert.match(serviceInvestigationSummary({ app_services: { mode: "remove" } }), /도구 스택을 지웁니다/);
  assert.match(serviceInvestigationSummary({ app_services: { mode: null }, appsignals: { mcp_stack: true, preserved_environment: "eks:c/n" } }),
    /이 콘솔이 만들지 않은 도구 스택이 있어 애플리케이션 분기를 그대로 둡니다 \(eks:c\/n\)/);
  assert.match(serviceInvestigationSummary({ appsignals: { mcp_stack: true, preserved_environment: null } }), /바꾸지 않습니다/);
  // 스크립트 변수는 실행 순서대로: 도구 단계가 workflow 앞이다
  const text = parametersText({ workflow: { A: "1" }, appsignals_mcp: { APP_SIGNALS_SERVICES: "shop-api" }, bootstrap: {} });
  assert.ok(text.indexOf("appsignals_mcp:") < text.indexOf("workflow:") && text.indexOf("bootstrap:") < text.indexOf("appsignals_mcp:"));
});

// ───────────────────────── 쓰는 엔진 ─────────────────────────

test("engines: a draft without the item uses all three, and an engine that is turned off keeps no database or secret", () => {
  const { engines: _, ...old } = fx.draft;                       // 엔진을 고르기 전에 저장한 초안
  assert.deepEqual(enabledEngines(old), ENGINES);
  assert.deepEqual(enabledEngines(undefined), ENGINES);
  assert.deepEqual(enabledEngines(fx.draft), ENGINES);
  assert.deepEqual(enabledEngines({ engines: { mysql: false } }), ["postgresql", "sqlserver"]);
  const off = setEngine(fx.draft, "sqlserver", false);
  assert.deepEqual(off.engines, { postgresql: true, mysql: true, sqlserver: false });
  assert.equal(off.databases.sqlserver, "");
  assert.equal(off.master_secrets.sqlserver, "");
  assert.equal(off.databases.mysql, fx.draft.databases.mysql);                 // 다른 엔진은 그대로다
  assert.equal(engineEnabled(off, "sqlserver"), false);
  assert.equal(engineEnabled(off, "mysql"), true);
  assert.deepEqual(fx.draft.engines, { postgresql: true, mysql: true, sqlserver: true });   // 원본은 바뀌지 않는다
  // 다시 쓰기로 하면 표시만 켠다: DB 와 시크릿은 운영자가 고른다 (후보가 하나면 자동 채움이 채운다)
  const on = setEngine(off, "sqlserver", true);
  assert.deepEqual(on.engines, { postgresql: true, mysql: true, sqlserver: true });
  assert.equal(on.databases.sqlserver, "");
  // 예전 초안(engines 없음)에서 한 엔진을 끄면 나머지 둘은 켠 채로 남는다
  assert.deepEqual(setEngine(old, "postgresql", false).engines, { postgresql: false, mysql: true, sqlserver: true });
  assert.equal(databaseOptions(fx.inventory.databases.mysql).some((option) => option.value === ENGINE_UNUSED), false);
});

test("engines: defaults never fill an engine that is turned off", () => {
  const off = setEngine(fx.emptyDraft, "mysql", false);                         // 후보가 하나뿐인 엔진을 껐다
  const filled = applyInventoryDefaults(off, fx.inventory, fx.derived);
  assert.equal(filled.databases.mysql, "");
  assert.equal(filled.master_secrets.mysql, "");
  assert.equal(filled.databases.postgresql, "example-db-postgresql-cluster");   // 켜 둔 엔진은 예전처럼 채운다
  assert.deepEqual(filled.engines, off.engines);
});

test("engines: the inventory query names the engines in use and leaves out the databases of the others", () => {
  const base = AI_DEPLOY_API.inventory;
  // engines 를 주지 않으면 예전과 같은 질의다
  assert.equal(inventoryPath(fx.draft.databases), `${base}?postgresql=example-db-postgresql-cluster&mysql=example-db-mysql-cluster&sqlserver=example-db-sqlserver`);
  assert.equal(inventoryPath(fx.draft.databases, ENGINES),
    `${base}?postgresql=example-db-postgresql-cluster&mysql=example-db-mysql-cluster&sqlserver=example-db-sqlserver&engines=postgresql,mysql,sqlserver`);
  assert.equal(inventoryPath(fx.draft.databases, ["mysql"]), `${base}?mysql=example-db-mysql-cluster&engines=mysql`);
  assert.equal(inventoryPath({ mysql: "" }, ["sqlserver", "mysql"]), `${base}?engines=mysql,sqlserver`);      // 순서는 고정이다
  assert.equal(inventoryPath({}, []), `${base}?engines=`);                      // 모두 껐다: 서버가 접두사를 제안하지 않는다
  assert.equal(inventoryPath({}, ["oracle"]), `${base}?engines=`);
});

test("engines: only the databases of engines in use count as matches of the prefix", () => {
  assert.equal(prefixMatches(fx.inventory, "example-db").length, 4);
  assert.deepEqual(prefixMatches(fx.inventory, "example-db", ["mysql"]), [{ engine: "mysql", identifier: "example-db-mysql-cluster" }]);
  assert.deepEqual(prefixMatches(fx.inventory, "example-db", []), []);
  assert.deepEqual(databaseVpc(fx.inventory, setEngine(fx.draft, "sqlserver", false).databases), { vpcId: "vpc-0a1b2c3d4e5f60718", mixed: false });
});

test("engines: errors about the selection lead to step 1; the one about having none is shown at the top of the step", () => {
  assert.equal(stepForField("engines"), 0);
  assert.equal(stepForField("engines.mysql"), 0);
  const errors = normalizeErrors([{ field: "engines", message: "엔진을 하나 이상 써야 합니다. 쓰는 엔진의 DB 를 고르세요." },
    { field: "engines.sqlserver", message: "AI 스택이 있는 동안에는 바꿀 수 없는 값입니다. 바꾸려면 먼저 제거하세요." }]);
  assert.deepEqual(stepLevelErrors(errors, 0).map((e) => e.field), ["engines"]);
  assert.equal(fieldError(errors, "engines.sqlserver"), "AI 스택이 있는 동안에는 바꿀 수 없는 값입니다. 바꾸려면 먼저 제거하세요.");
  assert.equal(isLocked({ prefix_locked: true, immutable: ["engines", "databases"] }, "engines.mysql"), true);
});

// ───────────────────────── 같은 엔진의 DB 를 더 조치 대상으로 (more_action_dbs) ─────────────────────────

test("more action databases: the draft keeps two lists in the same order, and rows read and write them", () => {
  assert.deepEqual(moreActionRows(fx.draft), []);                       // 항목이 없는 예전 초안
  assert.deepEqual(moreActionRows(fx.draftMonitoring), []);
  assert.deepEqual(moreActionRows(fx.draftMoreActionDbs), [
    { database: "example-shop-mysql", master_secret: "example-shop/mysql/master" },
    { database: "example-shop-pg", master_secret: "legacy/shop-pg-admin" }]);
  // 시크릿 목록이 짧으면 빈 이름으로 읽는다 (서버가 길이가 다른 초안을 거부한다)
  assert.deepEqual(moreActionRows({ more_action_dbs: { databases: ["a", "b"], master_secrets: ["s"] } }),
    [{ database: "a", master_secret: "s" }, { database: "b", master_secret: "" }]);
  const next = setMoreActionRows(fx.draftMonitoring, [{ database: "example-shop-pg", master_secret: "x/y" }]);
  assert.deepEqual(next.more_action_dbs, { databases: ["example-shop-pg"], master_secrets: ["x/y"] });
  assert.deepEqual(fx.draftMonitoring.more_action_dbs, { databases: [], master_secrets: [] });      // 원래 초안은 그대로
  assert.equal(next.databases, fx.draftMonitoring.databases);
  assert.equal(MAX_MORE_ACTION_DBS, 4);
});

test("more action databases: only monitored databases that can take actions, of an engine that already has its database", () => {
  const ids = (draft, index) => moreActionCandidates(fx.inventoryMonitoring, draft, index).map((db) => `${db.engine}:${db.identifier}`);
  // 엔진마다 고른 DB 와 읽기 복제본, SQL Server 는 빠진다
  assert.deepEqual(ids(fx.draftMonitoring), ["postgresql:example-shop-pg", "mysql:example-shop-mysql"]);
  // 다른 줄에서 고른 DB 는 빠지고, 지금 고치는 줄의 DB 는 남는다
  assert.deepEqual(ids(fx.draftMoreActionDbs), []);
  assert.deepEqual(ids(fx.draftMoreActionDbs, 0), ["mysql:example-shop-mysql"]);
  assert.deepEqual(ids(fx.draftMoreActionDbs, 1), ["postgresql:example-shop-pg"]);
  // 그 엔진의 DB 를 고르지 않았으면 (진단만) 그 엔진의 DB 는 더 고를 수 없다
  const mysqlOnly = { ...fx.draftMonitoring, databases: { ...fx.draftMonitoring.databases, postgresql: "" } };
  assert.deepEqual(ids(mysqlOnly), ["mysql:example-shop-mysql"]);
  const off = { ...fx.draftMonitoring, engines: { postgresql: true, mysql: false, sqlserver: false } };
  assert.deepEqual(ids(off), ["postgresql:example-shop-pg"]);
  // 목록을 아직 못 읽었으면 비어 있다
  assert.deepEqual(moreActionCandidates(null, fx.draftMonitoring), []);
  // 조치 계정을 만드는 DB 전부: 엔진마다 고른 것 + 더 고른 것 (조사 대상 표의 "조치함")
  assert.deepEqual(actionDatabaseIds(fx.draftMoreActionDbs),
    ["example-db-postgresql-cluster", "example-db-mysql-cluster", "example-shop-mysql", "example-shop-pg"]);
  assert.deepEqual(actionDatabaseIds(fx.draftMonitoring), ["example-db-postgresql-cluster", "example-db-mysql-cluster"]);
  assert.deepEqual(actionDatabaseIds({ ...fx.draft, target_source: "monitoring" }), ["example-db-postgresql-cluster", "example-db-mysql-cluster"]);
});

test("more action databases: the engine-level database's RDS-managed secret is never offered or recommended for another database", () => {
  const pg = moreActionSecretOptions(fx.inventoryMonitoring.master_secret_candidates.postgresql);
  assert.deepEqual(pg.map((o) => o.value), ["example-db/postgresql/master"]);
  const mysql = moreActionSecretOptions(fx.inventoryMonitoring.master_secret_candidates.mysql);
  assert.deepEqual(mysql.map((o) => o.value), ["example-db/mysql/master", "example-shop/mysql/master"]);
  for (const option of [...pg, ...mysql]) assert.equal(option.tags, undefined);       // "추천" 을 붙이지 않는다
  assert.deepEqual(moreActionSecretOptions(undefined), []);
});

test("more action databases: rows that can no longer be chosen are dropped when an engine's database changes", () => {
  // 그대로면 같은 초안을 돌려준다
  assert.equal(pruneMoreActionRows(fx.draftMoreActionDbs, fx.inventoryMonitoring), fx.draftMoreActionDbs);
  assert.equal(pruneMoreActionRows(fx.draftMonitoring, fx.inventoryMonitoring), fx.draftMonitoring);
  // MySQL 을 쓰지 않기로 하면 그 엔진의 줄이 빠진다
  const noMysql = { ...fx.draftMoreActionDbs, engines: { postgresql: true, mysql: false, sqlserver: false },
    databases: { ...fx.draftMoreActionDbs.databases, mysql: "" } };
  assert.deepEqual(pruneMoreActionRows(noMysql, fx.inventoryMonitoring).more_action_dbs,
    { databases: ["example-shop-pg"], master_secrets: ["legacy/shop-pg-admin"] });
  // 더 고른 DB 를 엔진의 DB 로 고르면 그 줄이 빠진다
  const promoted = { ...fx.draftMoreActionDbs, databases: { ...fx.draftMoreActionDbs.databases, postgresql: "example-shop-pg" } };
  assert.deepEqual(pruneMoreActionRows(promoted, fx.inventoryMonitoring).more_action_dbs,
    { databases: ["example-shop-mysql"], master_secrets: ["example-shop/mysql/master"] });
  // 목록을 못 읽은 동안에는 건드리지 않는다
  assert.equal(pruneMoreActionRows(noMysql, null), noMysql);
});

test("more action databases: switching to the prefix mode clears them; their errors lead to step 1", () => {
  const prefix = switchTargetSource(fx.draftMoreActionDbs, TARGET_SOURCE.prefix, fx.inventoryMonitoring, fx.derivedMonitoring);
  assert.deepEqual(prefix.more_action_dbs, { databases: [], master_secrets: [] });
  assert.equal(prefix.target_source, "prefix");
  const error = { field: "more_action_dbs", message: "추가로 고른 DB 는 4개까지입니다." };
  assert.equal(stepForField("more_action_dbs"), 0);
  assert.deepEqual(errorsForStep([error], 0), [error]);
  assert.deepEqual(errorsForStep([error], 1), []);
  assert.equal(fieldError([error], "more_action_dbs"), error.message);
});
