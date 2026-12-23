import { t } from "./i18n.js";
// AI 스택 배포 화면의 판단 로직. JSX 와 브라우저 API 를 쓰지 않는다 (node --test 로 그대로 검사한다).
// 서버 응답(/api/ai-deploy/*)을 화면 상태·버튼·문구로 바꾸는 일만 한다. 배포 가능 여부와 소유 판정은 서버가 정한다.

export const AI_DEPLOY_HOME = "#/ai-deploy";
export const AI_DEPLOY_HREF = {
  status: AI_DEPLOY_HOME, wizard: "#/ai-deploy/wizard", jobs: "#/ai-deploy/jobs", remove: "#/ai-deploy/remove",
  investigations: "#/investigations",
};
export const LOG_LIMIT = 400000;          // 화면에 남기는 로그 글자 수
export const LOG_INTERVAL_MS = 2000;
export const STATUS_INTERVAL_MS = 5000;
export const INSTALLER_GROUP = "dbops-installers";
// 취소를 요청한 뒤의 안내. 서버가 문장을 보내면 그것을 쓴다 (상태 화면과 작업 화면이 같은 문장을 쓴다)
export const CANCEL_NOTE = t("취소를 요청했습니다. CloudFormation은 이미 받은 작업을 끝까지 진행하거나 되돌립니다.");

const JOB_ID = /^[0-9TZ]{16}-[0-9a-f]{6}$/;
const VPC_ID = /^vpc-[0-9a-f]{8,17}$/;
export const isJobId = (id) => typeof id === "string" && JOB_ID.test(id);
export const jobHref = (id) => (isJobId(id) ? `#/ai-deploy/jobs/${id}` : AI_DEPLOY_HREF.jobs);

// ───────────────────────── API 경로 (명세 4절) ─────────────────────────

export const AI_DEPLOY_API = {
  status: "/api/ai-deploy/status", inventory: "/api/ai-deploy/inventory", network: "/api/ai-deploy/inventory/network",
  draft: "/api/ai-deploy/draft", plan: "/api/ai-deploy/plan", removalPlan: "/api/ai-deploy/removal-plan",
  deploy: "/api/ai-deploy/deploy", remove: "/api/ai-deploy/remove", jobs: "/api/ai-deploy/jobs",
  reconnect: "/api/ai-deploy/reconnect", recover: "/api/ai-deploy/recover",
};
export const ENGINES = ["postgresql", "mysql", "sqlserver"];
// 엔진 이름. PostgreSQL · MySQL 은 Aurora 클러스터와 클러스터가 아닌 RDS 인스턴스를 모두 쓴다 (종류는 TARGET_KIND_LABEL)
export const ENGINE_TITLE = { postgresql: "PostgreSQL", mysql: "MySQL", sqlserver: "SQL Server" };
export const ENGINE_NAME = { ...ENGINE_TITLE, valkey: "Valkey" };
export const TARGET_KIND_LABEL = { aurora_cluster: t("Aurora 클러스터"), rds_instance: t("RDS 인스턴스"), rds_cluster: t("다중 AZ DB 클러스터"),
  replication_group: t("캐시 복제 그룹") };

// ───────────────────────── 조사 대상을 정하는 곳 ─────────────────────────
// monitoring: 이 콘솔이 모니터링하는 DB 가 조사 대상이다 (모니터링 대상이 바뀌면 따라간다). 그때 엔진별 DB 선택은
//             "조치 계정을 만들 DB" 이고 고르지 않아도 된다. prefix: 이름이 접두사로 시작하는 DB (예전 방식).
export const TARGET_SOURCE = { prefix: "prefix", monitoring: "monitoring" };
export const TARGET_SOURCE_LABEL = { monitoring: t("이 콘솔이 모니터링하는 DB"), prefix: t("이름이 접두사로 시작하는 DB (예전 방식)") };
export const usesMonitoring = (draft) => draft?.target_source === TARGET_SOURCE.monitoring;

export function monitoringOf(inventory) {
  const found = inventory?.monitoring || {};
  return { status: found.status || "absent", reason: found.reason || null, usable: found.usable === true,
    targets: found.targets || [], excluded: found.excluded || [], subnet_ids: found.subnet_ids || [], vpc_id: found.vpc_id || null };
}

// 대상 하나를 어떻게 조사하는가 (표의 "조사 방식")
export const targetScopeText = (target) => (target?.direct_sql ? t("DB 직접 조회 · AWS 지표 · 로그") : t("AWS 지표 · 로그"));
export const targetKindText = (target) => [ENGINE_NAME[target?.engine] || target?.engine, TARGET_KIND_LABEL[target?.kind] || target?.kind]
  .filter(Boolean).join(" · ");

// 조치 계정을 만들 DB 로 고를 수 있는 것: 모니터링하는 DB 가운데 조치할 수 있는 것 (읽기 복제본 · PostgreSQL 17 미만은 진단만)
export function actionDatabases(inventory, engine) {
  // SQL Server 에는 조치 계정이 없다 (읽기 전용 계정만). 접두사 방식에서 넘어온 배포가 이미 고른 값을 보여 줄 수 있게 목록에는 둔다
  const allowed = new Set(monitoringOf(inventory).targets
    .filter((t) => t.engine === engine && (t.actions_possible || engine === "sqlserver")).map((t) => t.id));
  return (inventory?.databases?.[engine] || []).filter((db) => allowed.has(db.identifier));
}

// 조사 대상을 정하는 곳을 바꾼다. 스택이 있으면 (잠긴 입력) 그 값만 바꾼다: 같은 스택에 대상 목록을 더하는 전환이다.
export function switchTargetSource(draft, source, inventory, derived) {
  const next = { ...draft, target_source: source };
  if (isLocked(derived, "infra_mode")) return next;
  const off = Object.fromEntries(ENGINES.map((engine) => [engine, ""]));
  if (source === TARGET_SOURCE.monitoring) {
    return { ...next, engines: Object.fromEntries(ENGINES.map((engine) => [engine, false])), databases: off, master_secrets: off,
      infra_mode: "published", infra_prefix: "", network: { ...next.network, subnet_ids: [...monitoringOf(inventory).subnet_ids] } };
  }
  return { ...next, engines: Object.fromEntries(ENGINES.map((engine) => [engine, true])), databases: off, master_secrets: off,
    more_action_dbs: { databases: [], master_secrets: [] },
    infra_mode: "", infra_prefix: "", network: { ...next.network, subnet_ids: [] } };
}

// Lambda 를 둘 VPC: 고른 DB 의 VPC, 조치 계정을 만들 DB 를 고르지 않은 모니터링 방식이면 모니터링하는 DB 가 가장 많은 VPC
export function lambdaVpc(inventory, draft) {
  const found = databaseVpc(inventory, draft?.databases);
  if (found.vpcId || !usesMonitoring(draft)) return found;
  return { vpcId: monitoringOf(inventory).vpc_id || "", mixed: false };
}
// DB 선택 목록의 "사용 안 함" 항목의 값 (DB 식별자는 영문·숫자·하이픈이라 겹치지 않는다)
export const ENGINE_UNUSED = "(unused)";
export const ENGINE_UNUSED_LABEL = t("사용 안 함");

// 초안이 쓰기로 한 엔진. engines 가 없는 예전 초안은 세 엔진 모두다 (서버 contract.enabled_engines 와 같은 규칙)
export function enabledEngines(draft) {
  const flags = draft?.engines;
  if (!flags || typeof flags !== "object") return [...ENGINES];
  return ENGINES.filter((engine) => flags[engine] !== false);
}
export const engineEnabled = (draft, engine) => enabledEngines(draft).includes(engine);

// 엔진을 쓰거나 쓰지 않기로 한다. 쓰지 않는 엔진에는 DB 와 마스터 시크릿을 남기지 않는다 (서버가 거부한다)
export function setEngine(draft, engine, enabled) {
  const engines = Object.fromEntries(ENGINES.map((name) => [name, name === engine ? Boolean(enabled) : engineEnabled(draft, name)]));
  const next = { ...(draft || {}), engines };
  if (enabled) return next;
  return { ...next, databases: { ...(next.databases || {}), [engine]: "" }, master_secrets: { ...(next.master_secrets || {}), [engine]: "" } };
}

// ── 같은 엔진의 DB 를 더 조치 대상으로 (초안의 more_action_dbs: 같은 순서의 두 목록) ──
// 엔진마다 고른 "조치 계정을 만들 DB" 말고 같은 엔진의 다른 DB 에도 조치 계정을 만든다. 그 DB 의 계정 시크릿은
// 부트스트랩 Lambda 가 만든다. 배포한 뒤에도 더하거나 뺄 수 있다. 수의 상한은 서버 contract.MAX_EXTRA_ACTION_TARGETS 와 같다
export const MAX_MORE_ACTION_DBS = 4;

// 조치 계정의 권한 범위 (bootstrap/src/bootstrap.py 가 주는 권한 그대로). 2026-12-04 까지는 이름이 workshop_ 로 시작하는
// 스키마뿐이었다. 지금은 그 DB 의 모든 스키마이므로, 고르기 전에 읽도록 경고로 보여 준다
export const ACTION_SCOPE_WARNING = {
  header: t("조치 계정은 고른 DB의 모든 스키마에서 조치를 실행합니다"),
  lines: [
    t("승인한 조치(세션 종료, VACUUM · ANALYZE · REINDEX, 테이블 분석 · 최적화 · 인덱스 추가)는 운영 테이블에 그대로 실행됩니다. AI에게 조치를 맡기지 않을 DB는 고르지 마세요. 고르지 않은 DB는 진단만 합니다."),
    t("PostgreSQL 조치 계정은 모든 스키마의 테이블을 읽을 수도 있습니다. MySQL은 계정을 만들 때 있던 스키마에만 권한이 가므로, 나중에 만든 스키마는 'DB 계정 부트스트랩 다시 실행'을 켜고 다시 배포해야 조치할 수 있습니다. 시스템 스키마에는 테이블 권한을 주지 않습니다."),
  ],
};
export function moreActionRows(draft) {
  const more = draft?.more_action_dbs || {};
  const secrets = more.master_secrets || [];
  return (more.databases || []).map((database, index) => ({ database, master_secret: secrets[index] || "" }));
}
export function setMoreActionRows(draft, rows) {
  return { ...(draft || {}), more_action_dbs: { databases: rows.map((row) => row.database || ""),
    master_secrets: rows.map((row) => row.master_secret || "") } };
}
// 더 고를 수 있는 DB: 모니터링하는 DB 가운데 조치할 수 있고, 그 엔진의 DB 를 이미 고른 엔진의 것.
// 엔진마다 고른 DB 와 다른 줄에서 고른 DB 는 뺀다 (index: 지금 고치는 줄)
export function moreActionCandidates(inventory, draft, index = -1) {
  const engines = enabledEngines(draft).filter((engine) => engine !== "sqlserver" && draft?.databases?.[engine]);
  const taken = new Set([...engines.map((engine) => draft.databases[engine]),
    ...moreActionRows(draft).filter((_, at) => at !== index).map((row) => row.database)].filter(Boolean));
  return engines.flatMap((engine) => actionDatabases(inventory, engine).filter((db) => !taken.has(db.identifier))
    .map((db) => ({ ...db, engine })));
}
// 더 고른 DB 의 마스터 시크릿 후보. 서버가 주는 엔진별 후보 가운데 RDS 가 관리하는 시크릿은 엔진마다 고른 DB 의 것이라 뺀다.
// 추천 표시도 하지 않는다: 어느 후보가 이 DB 의 것인지 화면은 알지 못한다 (운영자가 고르거나 이름을 입력한다)
export function moreActionSecretOptions(candidates) {
  return secretOptions((candidates || []).filter((c) => c.source !== "rds-managed")).map(({ tags, ...option }) => option);
}
// 조치 계정을 만드는 DB 전부 (엔진마다 고른 DB + 더 고른 DB). SQL Server 에는 조치 계정이 없다
export function actionDatabaseIds(draft) {
  const engines = enabledEngines(draft);
  return [...ENGINES.filter((engine) => engines.includes(engine) && engine !== "sqlserver").map((engine) => draft?.databases?.[engine]),
    ...moreActionRows(draft).map((row) => row.database)].filter(Boolean);
}
// 엔진을 "사용 안 함" 으로 돌리거나 그 엔진의 DB 를 바꾸면, 더 고른 DB 가운데 더는 고를 수 없는 줄을 뺀다
export function pruneMoreActionRows(draft, inventory) {
  const rows = moreActionRows(draft);
  if (!rows.length || !inventory) return draft;
  const kept = [];
  for (const row of rows) {
    if (moreActionCandidates(inventory, setMoreActionRows(draft, kept)).some((db) => db.identifier === row.database)) kept.push(row);
  }
  return kept.length === rows.length ? draft : setMoreActionRows(draft, kept);
}

export function jobPath(id) { return isJobId(id) ? `${AI_DEPLOY_API.jobs}/${id}` : null; }
export function jobLogPath(id, offset = 0) {
  const from = Number.isSafeInteger(offset) && offset > 0 ? offset : 0;
  return isJobId(id) ? `${AI_DEPLOY_API.jobs}/${id}/log?offset=${from}` : null;
}
export function jobCancelPath(id) { return isJobId(id) ? `${AI_DEPLOY_API.jobs}/${id}/cancel` : null; }
export function networkPath(vpcId) { return VPC_ID.test(vpcId || "") ? `${AI_DEPLOY_API.network}?vpc_id=${vpcId}` : null; }
// 고른 DB 에 맞는 시크릿 후보·접두사를 받으려면 아직 저장하지 않은 선택을 질의로 넘긴다.
// engines(쓰는 엔진 목록)를 주면 그것도 넘긴다: 서버는 쓰는 엔진의 DB 가 모두 정해졌을 때 접두사와 서브넷을 제안한다
export function inventoryPath(databases, engines) {
  const listed = Array.isArray(engines) ? ENGINES.filter((engine) => engines.includes(engine)) : null;
  const parts = ENGINES.filter((engine) => databases?.[engine] && (!listed || listed.includes(engine)))
    .map((engine) => `${engine}=${encodeURIComponent(databases[engine])}`);
  if (listed) parts.push(`engines=${listed.join(",")}`);
  const query = parts.join("&");
  return query ? `${AI_DEPLOY_API.inventory}?${query}` : AI_DEPLOY_API.inventory;
}

// ───────────────────────── 오류 문구 ─────────────────────────

// 명세 4절의 고정 코드(와 policy_bundle_invalid, job_start_failed)만 문장으로 바꾼다. 서버가 보낸 문장(고정 문구)이 있으면 그것을 쓴다:
// aws_error 의 문장에는 서버가 걸러 낸 연산 이름과 오류 코드가 들어 있다. internal 과 모르는 코드는 서버 글을 내지 않는다.
export const ERROR_TEXT = {
  bad_request: t("요청 값이 올바르지 않습니다. 입력을 확인하세요."),
  confirm_mismatch: t("확인 문구가 일치하지 않습니다."),
  forbidden: t("배포 권한이 없습니다 ({0} 그룹).", [INSTALLER_GROUP]),
  origin_required: t("요청의 출처를 확인할 수 없어 거부됐습니다. 콘솔 주소로 접속해 다시 시도하세요."),
  not_found: t("대상을 찾을 수 없습니다."),
  job_running: t("다른 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요."),
  policy_bundle_invalid: t("승인된 활동 정책을 검증할 수 없어 실행기 갱신을 거부합니다."),
  state_conflict: t("현재 상태에서는 이 작업을 할 수 없습니다. 상태를 새로 고친 뒤 확인하세요."),
  plan_changed: t("미리보기를 만든 뒤 AWS 상태나 입력이 바뀌었습니다. 검토 내용을 다시 확인하세요."),
  preflight_failed: t("사전 요건 점검을 통과하지 못했습니다. 점검 결과를 확인하세요."),
  agent_skipped: t("이 콘솔은 AI 백엔드 없이 실행 중이어서 연결을 새로 고칠 수 없습니다."),
  aws_error: t("AWS 호출에 실패했습니다. 잠시 뒤 다시 시도하세요."),
  job_start_failed: t("작업을 시작하지 못했습니다. 콘솔 호스트의 상태를 확인하세요."),
  internal: t("요청을 처리하지 못했습니다. 잠시 뒤 다시 시도하세요."),
};
const GENERIC_ERROR = t("요청을 처리하지 못했습니다. 잠시 뒤 다시 시도하세요.");

export function errorText(error) {
  if (!error) return "";
  const code = error.code;
  const message = typeof error.message === "string" ? error.message : "";
  if (code && code !== "internal" && Object.hasOwn(ERROR_TEXT, code)) {
    return message && !/^HTTP \d+$/.test(message) ? message : ERROR_TEXT[code];
  }
  // 서버에 닿지 못한 경우(상태 0)는 api.js 의 연결 안내 문장을 그대로 쓴다
  if (!code && !error.status && message) return message;
  return code === "internal" ? ERROR_TEXT.internal : GENERIC_ERROR;
}

// 라우트가 없는 콘솔(단독 AI 콘솔): 404, 또는 AI 백엔드도 없을 때의 503 agent_unavailable
export function isUnavailable(error) {
  if (!error) return false;
  return error.status === 404 || (error.status === 503 && error.code === "agent_unavailable");
}

// ───────────────────────── 화면 상태 (명세 9.3) ─────────────────────────

export const TEXT = {
  title: t("AI 스택 배포"),
  description: t("AI 장애 대응에 필요한 스택을 CloudFormation으로 배포하고, 상태를 확인하고, 제거합니다."),
  unavailable: t("이 콘솔 실행 방식에서는 AI 스택 배포를 사용할 수 없습니다 (통합 콘솔 전용)."),
  forbidden: t("배포 권한이 없습니다 ({0} 그룹).", [INSTALLER_GROUP]),
  notDeployed: t("AI 스택이 아직 배포되지 않았습니다."),
  deploying: t("AI 스택을 배포하고 있습니다."),
  removing: t("AI 스택을 제거하고 있습니다. 이 콘솔의 AI 장애 대응 화면은 제거가 시작될 때 연결이 끊깁니다."),
  busy: t("CloudFormation 작업이나 이전 작업의 프로세스가 아직 진행 중입니다. 끝난 뒤 다시 시도하세요."),
  deployed: t("AI 스택이 배포됐고 콘솔이 연결됐습니다."),
  notConnected: t("AI 스택은 배포됐지만 콘솔이 아직 연결되지 않았습니다."),
  noInputs: t("가져온 배포는 입력 값 기록이 없어 다시 실행할 수 없습니다. 제거한 뒤 새로 배포하세요."),
  recoverable: t("이 환경 이름으로 배포된 AI 스택이 있지만 이 콘솔의 기록과 맞지 않습니다 (콘솔 상태가 초기화됐거나 다른 콘솔이 마지막으로 작업했습니다)."),
  external: t("이 콘솔이 배포하지 않은 AI 스택입니다. 배포·제거는 배포한 곳에서 하세요."),
  failed: t("마지막 배포가 실패했습니다. 실패한 단계와 스택 이벤트를 확인한 뒤 다시 실행하세요. 끝난 단계는 다시 실행해도 안전합니다."),
  cancelled: t("마지막 배포를 취소했습니다. CloudFormation은 이미 받은 작업을 끝내거나 되돌립니다. 다시 실행하면 멈춘 단계부터 이어서 진행합니다."),
  interrupted: t("마지막 배포가 끝나기 전에 중단됐습니다 (콘솔이 다시 시작됐을 수 있습니다). CloudFormation은 이미 받은 작업을 끝내거나 되돌립니다. 다시 실행하면 같은 단계를 이어서 진행합니다."),
  // 제거가 끝나지 않았다: 이어서 할 일은 "제거"다. 여기서 배포를 다시 실행하면 방금 지운 스택이 다시 만들어진다
  removeFailed: t("제거가 끝나지 않았습니다. 실패한 단계와 스택 이벤트를 확인한 뒤 '제거 이어서 실행'을 누르세요. 남은 스택부터 이어서 지웁니다."),
  removeCancelled: t("제거를 취소했습니다. CloudFormation은 이미 받은 삭제를 끝냅니다. '제거 이어서 실행'을 누르면 남은 스택부터 이어서 지웁니다."),
  removeInterrupted: t("제거가 끝나기 전에 중단됐습니다 (콘솔이 다시 시작됐을 수 있습니다). CloudFormation은 이미 받은 삭제를 끝냅니다. '제거 이어서 실행'을 누르면 남은 스택부터 이어서 지웁니다."),
  partial: t("AI 스택의 일부만 배포된 상태입니다. 다시 실행하거나 제거하세요."),
  stale: t("상태를 새로 고치지 못했습니다. 아래 내용은 마지막으로 확인한 결과입니다."),
  loadFailed: t("배포 상태를 불러오지 못했습니다."),
};

export const zeroTargetsText = (prefix) => t("접두사 {0} 로 시작하는 DB가 없어 조사 대상이 없습니다.", [prefix || "-"]);
export function activityPolicyBundleText(bundle) {
  if (bundle?.status === "none") return t("번들 없음");
  if (bundle?.status === "redeploy_required" && /^[0-9a-f]{64}$/.test(bundle.sha256 || ""))
    return t("승인됨, 실행기 재배포 필요 (sha {0})", [bundle.sha256]);
  if (bundle?.status === "deployed" && /^[0-9a-f]{64}$/.test(bundle.sha256 || "") && bundle.deployed_at)
    return t("실행기 반영됨 (sha {0}, {1}, 마지막 콘솔 배포 기준)", [bundle.sha256, bundle.deployed_at]);
  return t("적용 확인 불가 · 실행기 미적용으로 취급");
}
export const prefixDiffersText = (consolePrefix) => t("AI 스택의 DB 접두사와 콘솔 시작 접두사는 다릅니다. 중앙 관리의 인시던트 보기는 콘솔 시작 접두사 {0} 를 계속 씁니다.", [consolePrefix || "-"]);
export function conflictText(status) {
  const names = managedStacks(status).filter((s) => s.ownership === "external").map((s) => s.name);
  return t("다음 스택은 이 콘솔이 만들지 않았습니다: {0}. 이 콘솔은 그 스택을 바꾸거나 지우지 않습니다. ", [names.join(", ") || "-"])
    + t("배포한 곳에서 직접 정리한 뒤 다시 시도하세요.");
}

const STATES = ["not_deployed", "external", "conflict", "recoverable", "deploying", "removing", "busy", "incomplete", "deployed"];
const SETTLED = new Set(["deployed", "incomplete"]);

export function managedStacks(status) {
  return (status?.stacks || []).filter((s) => s.managed !== false);
}

// 마지막 작업이 끝나지 않은 제거인지. 그때 이어서 할 일은 배포가 아니라 제거다.
export function removalPending(status) {
  const last = status?.job?.last;
  return status?.state === "incomplete" && last?.kind === "ai-remove" && ["failed", "cancelled", "interrupted"].includes(last.status);
}

// 끝나지 않은 마지막 작업을 설명하는 문장 (배포인지 제거인지, 실패·취소·중단 가운데 무엇인지)
function incompleteText(status) {
  const last = status.job?.last;
  const removing = removalPending(status);
  if (last?.status === "interrupted") return removing ? TEXT.removeInterrupted : TEXT.interrupted;
  if (last?.status === "cancelled") return removing ? TEXT.removeCancelled : TEXT.cancelled;
  if (last?.status === "failed") return removing ? TEXT.removeFailed : TEXT.failed;
  return TEXT.partial;
}

// → { kind, alert: {type, text} | null, notices: [{id, type, text}], show: {...}, canDeploy }
// kind: loading | unavailable | error | unknown | <서버 state>
export function viewState(status, error) {
  const none = { stacks: false, connection: false, deployment: false, job: false, lastJob: false, retained: false, intro: false };
  if (isUnavailable(error) || status?.enabled === false) {
    return { kind: "unavailable", alert: { type: "info", text: TEXT.unavailable }, notices: [], show: none, canDeploy: false };
  }
  if (!status) {
    if (!error) return { kind: "loading", alert: null, notices: [], show: none, canDeploy: false };
    return { kind: "error", alert: { type: "error", text: `${TEXT.loadFailed} ${errorText(error)}` }, notices: [], show: none, canDeploy: false };
  }
  const state = STATES.includes(status.state) ? status.state : "unknown";
  const canDeploy = status.can_deploy === true;
  const connection = status.connection || {};
  const last = status.job?.last || null;
  const notices = [];
  if (!canDeploy) notices.push({ id: "forbidden", type: "info", text: TEXT.forbidden });
  if (error) notices.push({ id: "stale", type: "warning", text: `${TEXT.stale} ${errorText(error)}` });

  let alert = null;
  const show = { ...none, stacks: state !== "unknown", job: Boolean(status.job?.current || last) };
  if (state === "not_deployed") {
    alert = { type: "info", text: TEXT.notDeployed };
    show.stacks = false;
    show.intro = true;
    show.retained = hasRetained(status.retained);
  } else if (state === "deploying") alert = { type: "info", text: TEXT.deploying };
  else if (state === "removing") alert = { type: "info", text: TEXT.removing };
  else if (state === "busy") alert = { type: "warning", text: TEXT.busy };
  else if (state === "recoverable") alert = { type: "warning", text: TEXT.recoverable };
  else if (state === "external") alert = { type: "info", text: TEXT.external };
  else if (state === "conflict") alert = { type: "error", text: conflictText(status) };
  else if (state === "incomplete") {
    alert = { type: last?.status === "cancelled" ? "warning" : "error", text: incompleteText(status) };
    show.lastJob = Boolean(last);
  } else if (state === "deployed") {
    if (!connection.ready) alert = { type: "warning", text: TEXT.notConnected };
    else if (!connection.targets) alert = { type: "warning", text: zeroTargetsText(status.infra_prefix) };
    else alert = { type: "success", text: TEXT.deployed };
  } else alert = { type: "warning", text: t("서버가 보낸 배포 상태를 이 화면이 알지 못합니다. 콘솔을 새로 고친 뒤 다시 확인하세요.") };

  if (SETTLED.has(state)) {
    show.connection = true;
    show.deployment = Boolean(status.deployment);
    if (status.prefix_differs) notices.push({ id: "prefix_differs", type: "info", text: prefixDiffersText(status.console_infra_prefix) });
    if (status.deployment && status.deployment.has_inputs === false) notices.push({ id: "no_inputs", type: "info", text: TEXT.noInputs });
  }
  if (["deploying", "removing", "recoverable"].includes(state)) show.deployment = Boolean(status.deployment);
  return { kind: state, alert, notices, show, canDeploy };
}

export function hasRetained(retained) {
  return Boolean(retained && ((retained.buckets || []).length || (retained.db_users || []).length || (retained.notes || []).length));
}

// 이전 제거·롤백에서 남은 리소스 → 화면에 적을 줄
export function retainedLines(retained) {
  if (!retained) return [];
  return [
    ...(retained.buckets || []).map((name) => t("S3 버킷 {0}", [name])),
    // 서버는 DB 식별자만 보낸다 (호스트 이름은 보내지 않는다). 식별자를 모르는 행은 엔진만 적는다
    ...(retained.db_users || []).map((row) => t("{0} {1} 의 DB 계정 {2}", [ENGINE_TITLE[row.engine] || row.engine, row.identifier || "", (row.users || []).join(", ")]).replace(/\s+/g, " ")),
    ...(retained.notes || []),
  ];
}

// 상태가 스스로 바뀌는 동안에는 주기적으로 다시 읽는다
export function shouldPollStatus(status) {
  return ["deploying", "removing", "busy"].includes(status?.state);
}

// ───────────────────────── 버튼 (명세 9.3 의 Actions 열) ─────────────────────────

const BUTTON = {
  start: { label: t("배포 시작"), variant: "primary", needs: "deploy" },
  rerun: { label: t("다시 실행"), variant: "primary", needs: "deploy" },
  edit: { label: t("설정 수정"), variant: "normal", needs: "deploy" },
  redeploy: { label: t("설정 변경 후 다시 배포"), variant: "normal", needs: "deploy" },
  remove: { label: t("제거"), variant: "normal", needs: "remove" },
  // 끝나지 않은 제거 뒤: 제거를 이어 가는 것이 먼저이고, 배포는 "다시 실행"이 아니라 따로 고르는 일이다
  resumeRemove: { label: t("제거 이어서 실행"), variant: "primary", needs: "remove" },
  deployAgain: { label: t("다시 배포"), variant: "normal", needs: "deploy" },
  reconnect: { label: t("AI 연결 새로 고침"), variant: "normal", needs: "reconnect" },
  recover: { label: t("이 콘솔로 가져오기"), variant: "primary", needs: "recover" },
  investigate: { label: t("조사 화면으로"), variant: "normal", needs: null },
  cancel: { label: t("취소"), variant: "normal", needs: null },
  refresh: { label: t("새로 고침"), variant: "normal", needs: null },
};
export const ACTION_LABEL = Object.fromEntries(Object.entries(BUTTON).map(([id, b]) => [id, b.label]));

function actionIds(status) {
  const noInputs = status.deployment?.has_inputs === false;
  switch (status.state) {
    case "not_deployed": return ["start"];
    case "deploying": case "removing": return ["cancel"];
    case "busy": return ["refresh"];
    case "recoverable": return ["recover"];
    case "incomplete":
      if (removalPending(status)) return noInputs ? ["resumeRemove", "reconnect"] : ["resumeRemove", "deployAgain"];
      return noInputs ? ["reconnect", "remove"] : ["rerun", "edit", "remove"];
    case "deployed":
      if (noInputs) return ["reconnect", "remove"];
      return status.connection?.ready ? ["reconnect", "redeploy", "remove", "investigate"] : ["reconnect", "redeploy", "remove"];
    default: return [];          // external, conflict, 모르는 상태
  }
}

// → [{ id, label, variant, disabled, reason }]. 배포 권한이 없으면 버튼이 없다.
export function actionsFor(status) {
  if (!status || status.enabled === false || status.can_deploy !== true) return [];
  const allowed = status.actions || {};
  const reasons = allowed.reasons || {};
  return actionIds(status).map((id) => {
    const { label, variant, needs } = BUTTON[id];
    let disabled = needs ? allowed[needs] !== true : false;
    let reason = needs && disabled ? reasons[needs] || "" : "";
    if (id === "cancel" && !isJobId(status.job?.current?.id)) { disabled = true; reason = t("진행 중인 작업을 찾지 못했습니다."); }
    // 연결되지 않은 배포에서는 연결 새로 고침이 먼저 할 일이다
    const primary = id === "reconnect" && status.state === "deployed" && !status.connection?.ready;
    return { id, label, variant: primary ? "primary" : variant, disabled, reason };
  });
}

// 마법사·제거 화면에 들어갈 수 있는지. 들어갈 수 없으면 이유를 돌려준다.
export function entryBlock(status, action) {
  if (!status) return null;
  if (status.can_deploy !== true) return TEXT.forbidden;
  if (status.actions?.[action] === true) return null;
  return status.actions?.reasons?.[action]
    || (action === "remove" ? t("지금은 제거를 시작할 수 없습니다. 배포 상태를 확인하세요.") : t("지금은 배포를 시작할 수 없습니다. 배포 상태를 확인하세요."));
}

// ───────────────────────── 스택·작업·연결 표시 ─────────────────────────

export const OWNERSHIP_LABEL = { owned: t("이 콘솔이 배포"), unclaimed: t("이 콘솔 기록 없음"), external: t("외부에서 배포"), absent: t("없음") };
export const STACK_TITLE = {
  deployer: t("배포 전용 역할 · 기반 Export"), bootstrap: t("기반 스택"), gateway: t("진단 도구 · Gateway"), harness: t("에이전트 Harness"),
  executor: t("조치 실행기"), workflow: t("인시던트 워크플로"), appsignals_mcp: t("서비스 조사 도구 (Application Signals)"),
};
// 서비스 조사 도구 스택은 배포 마법사의 "서비스 조사"를 켰을 때만 이 콘솔이 만든다 (managed). 다른 방법으로 만든 같은
// 이름의 스택은 보여 주기만 한다
export function ownershipLabel(stack) {
  if (!stack) return "-";
  if (stack.managed === false) return stack.exists ? t("이 콘솔이 만들지 않음 (이 화면은 조회만)") : OWNERSHIP_LABEL.absent;
  return OWNERSHIP_LABEL[stack.ownership] || stack.ownership || "-";
}

const COMPLETE = new Set(["CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "IMPORT_COMPLETE", "IMPORT_ROLLBACK_COMPLETE"]);
const RECREATE = new Set(["ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "DELETE_FAILED", "REVIEW_IN_PROGRESS", "CREATE_FAILED"]);
// → StatusIndicator 의 type 과 문구 (CloudFormation 상태 이름은 그대로 보여 준다)
export function stackBadge(stack) {
  const status = stack?.exists ? stack.status : null;
  if (!status || status === "DELETE_COMPLETE") return { type: "stopped", label: t("없음") };
  if (RECREATE.has(status)) return { type: "error", label: status };
  if (status.endsWith("_IN_PROGRESS")) return { type: "in-progress", label: status };
  if (COMPLETE.has(status)) return { type: "success", label: status };
  return { type: "warning", label: status };
}

export const JOB_KIND_LABEL = { "ai-deploy": t("AI 스택 배포"), "ai-remove": t("AI 스택 제거") };
export const jobTitle = (job) => job?.title || JOB_KIND_LABEL[job?.kind] || job?.kind || "-";
export const jobIsActive = (job) => ["running", "cancelling"].includes(job?.status);

// 단계 상태 → 설치 화면 StateBadge 의 state 와 덮어쓸 문구
export function stepBadge(status) {
  if (status === "pending") return { state: "waiting", label: t("대기") };
  if (status === "skipped") return { state: "stopped", label: t("건너뜀") };
  if (["running", "succeeded", "failed"].includes(status)) return { state: status, label: null };
  return { state: "unknown", label: status || "-" };
}

export function connectionItems(connection) {
  const c = connection || {};
  return [
    { label: t("AI 백엔드"), value: c.ready ? t("연결됨") : t("연결 안 됨"), ok: Boolean(c.ready) },
    { label: t("조사 대상"), value: t("{0}개", [Number(c.targets) || 0]), ok: Number(c.targets) > 0 },
    { label: t("지표 (AMP)"), value: c.amp ? t("연결됨") : t("연결 안 됨"), ok: Boolean(c.amp) },
    { label: "Harness", value: c.harness ? t("확인됨") : t("확인 안 됨"), ok: Boolean(c.harness) },
    { label: t("마지막 확인"), value: c.checked_at || "", ok: null, time: true },
  ];
}

export const INFRA_MODE_LABEL = { existing: t("기존 인프라 Export 사용"), published: t("이 콘솔이 Export 게시") };
export const PHASE_LABEL = { deployed: t("배포됨"), failed: t("실패"), deploying: t("배포 중"), removing: t("제거 중"), removed: t("제거됨") };
// 기록의 엔진 목록은 에이전트가 쓸 엔진이며 조치 계정 생성 여부가 아니다.
export function deployedEnginesText(engines) {
  const used = ENGINES.filter((engine) => engines.includes(engine));
  return used.length ? used.map((engine) => ENGINE_TITLE[engine] + (engine === "sqlserver" ? t(" (조사만)") : "")).join(", ") : "-";
}

export function deploymentItems(status) {
  const d = status?.deployment;
  if (!d) return [];
  return [
    { label: t("환경 이름"), value: status.env_name || "-" },
    { label: t("리전"), value: status.region || "-" },
    { label: t("DB 접두사"), value: status.infra_prefix || "-" },
    ...(Array.isArray(d.engines) ? [{ label: t("AI 스택 엔진"), value: deployedEnginesText(d.engines) }] : []),
    { label: t("기반 Export"), value: INFRA_MODE_LABEL[d.infra_mode] || d.infra_mode || "-" },
    { label: t("배포 ID"), value: d.id || "-" },
    { label: t("세대"), value: d.generation ?? "-" },
    { label: t("기록 상태"), value: `${PHASE_LABEL[d.phase] || d.phase || "-"}${d.recovered ? t(" (가져온 배포)") : ""}` },
    { label: t("배포 시작"), value: d.created_at || "", time: true },
    ...(d.created_by ? [{ label: t("요청자"), value: d.created_by }] : []),
  ];
}

// ───────────────────────── 점검 (명세 13.5) ─────────────────────────

const SEVERITY_ORDER = { error: 0, warning: 1, info: 2, ok: 3 };
export const SEVERITY = {
  error: { type: "error", label: t("오류") }, warning: { type: "warning", label: t("경고") },
  info: { type: "info", label: t("참고") }, ok: { type: "success", label: t("통과") },
};

// 오류 → 경고 → 참고 → 통과. 같은 등급 안에서는 서버가 준 순서를 지킨다.
export function sortChecks(checks) {
  return (checks || []).map((check, index) => ({ check, index }))
    .sort((a, b) => (SEVERITY_ORDER[a.check.severity] ?? 2) - (SEVERITY_ORDER[b.check.severity] ?? 2) || a.index - b.index)
    .map(({ check }) => check);
}

export function checkCounts(checks) {
  const counts = { error: 0, warning: 0, info: 0, ok: 0 };
  for (const check of checks || []) counts[Object.hasOwn(counts, check.severity) ? check.severity : "info"] += 1;
  return counts;
}

// 배포·제거 버튼을 막는 조건: 계획이 없거나, 서버가 blocking 이라 했거나, 오류 점검이 하나라도 있다
export function isBlocked(envelope) {
  if (!envelope || !envelope.plan || !envelope.digest) return true;
  return envelope.blocking === true || (envelope.checks || []).some((check) => check.severity === "error");
}

export function checkSummary(checks) {
  const c = checkCounts(checks);
  return t("오류 {0} · 경고 {1} · 참고 {2} · 통과 {3}", [c.error, c.warning, c.info, c.ok]);
}

// ───────────────────────── 확인 문구 · 로그 ─────────────────────────

// 서버도 같은 값을 검사한다. 앞뒤 공백을 봐주지 않는다 (서버가 봐주지 않는다).
export function confirmMatches(text, expected) {
  return typeof expected === "string" && expected !== "" && text === expected;
}

export function appendLog(previous, chunk) {
  if (!chunk) return previous || "";
  const next = (previous || "") + chunk;
  return next.length > LOG_LIMIT ? next.slice(-LOG_LIMIT) : next;
}

// 작업이 끝났고 새 글이 오지 않으면 로그 읽기를 멈춘다
export function shouldContinueLog(job, chunk) {
  return jobIsActive(job) || Boolean(chunk?.text);
}

// ───────────────────────── 마법사 (명세 9.4) ─────────────────────────

export const WIZARD_STEPS = [
  { id: "databases", title: t("대상 DB"), description: t("쓰는 엔진마다 DB 하나와 마스터 시크릿, 기반 Export 방식을 고릅니다"),
    monitoring: t("조사 대상(모니터링하는 DB)을 확인하고, 조치 계정을 만들 DB 를 고릅니다") },
  { id: "network", title: t("네트워크 · 지표"), description: t("Lambda가 들어갈 서브넷과 지표 원본을 정합니다") },
  { id: "approval", title: t("승인 · 알림"), description: t("조치 승인 경로와 알람 자동 시작, 알림, 서비스 조사를 정합니다") },
  { id: "review", title: t("검토 및 배포"), description: t("사전 요건 점검과 만들어질 리소스를 확인한 뒤 배포합니다") },
];
export const REVIEW_STEP = 3;

const STEP_OF_GROUP = {
  target_source: 0, engines: 0, databases: 0, master_secrets: 0, infra_mode: 0, infra_prefix: 0, db_users: 0,
  more_action_dbs: 0,
  network: 1, metrics: 1,
  approval: 2, alarm_trigger: 2, notify_email: 2, rerun_db_bootstrap: 2, app_services: 2,
};
const fieldGroup = (field) => String(field || "").split(/[.[]/)[0];
// 단계마다, 입력란 아래에 오류를 보여 주는 경로 (그 경로 자신과 그 아래). 마법사의 FormField 와 같은 목록이다
const STEP_INPUTS = [
  [...ENGINES.flatMap((engine) => [`engines.${engine}`, `databases.${engine}`, `master_secrets.${engine}`]), "infra_mode", "infra_prefix",
    "db_users.readonly", "db_users.action"],
  ["network", "metrics.amp_workspace_id", "metrics.label_mode", "metrics.redis_job"],
  ["approval", "alarm_trigger", "notify_email", "rerun_db_bootstrap", "app_services"],
];
const under = (field, path) => field === path || String(field).startsWith(`${path}.`) || String(field).startsWith(`${path}[`);

// 초안 경로("master_secrets.mysql") → 그 값을 고치는 단계 번호. 모르는 경로는 null.
export function stepForField(field) {
  const group = fieldGroup(field);
  return Object.hasOwn(STEP_OF_GROUP, group) ? STEP_OF_GROUP[group] : null;
}

export function stepLinkLabel(field) {
  const step = stepForField(field);
  return step === null ? "" : t("{0}단계 · {1}에서 수정", [step + 1, WIZARD_STEPS[step].title]);
}

// 서버의 입력 오류 목록. 어느 입력에도 묶이지 않은 오류는 field 가 null 로 온다 → "" 로 맞춘다 (경로 비교가 문자열을 전제한다).
export function normalizeErrors(errors) {
  return (Array.isArray(errors) ? errors : []).filter((e) => e && typeof e === "object")
    .map((e) => ({ field: typeof e.field === "string" ? e.field : "", message: String(e.message || "") }));
}

export function errorsForStep(errors, step) {
  return (errors || []).filter((e) => stepForField(e.field) === step);
}

export function fieldError(errors, ...prefixes) {
  return (errors || []).filter((e) => prefixes.some((p) => under(e.field, p))).map((e) => e.message).join(" · ");
}

// 그 단계의 오류 가운데 어느 입력란에도 붙지 않는 것 (예: field 가 "databases" — 고른 DB 가 한 VPC 에 없다, 공통 접두사가 없다,
// field 가 "engines" — 쓰는 엔진이 하나도 없다).
// 단계 맨 위에 따로 보여 준다: 보이지 않는 오류 때문에 다음 단계로 가지 못하는 일이 없어야 한다.
export function stepLevelErrors(errors, step) {
  const inputs = STEP_INPUTS[step] || [];
  return errorsForStep(errors, step).filter((e) => !inputs.some((path) => under(e.field, path)));
}

// 불변 갱신: setPath(d, "metrics.label_mode", "per_instance")
export function setPath(object, path, value) {
  const keys = path.split(".");
  const out = { ...(object || {}) };
  let cursor = out;
  for (const key of keys.slice(0, -1)) { cursor[key] = { ...(cursor[key] || {}) }; cursor = cursor[key]; }
  cursor[keys[keys.length - 1]] = value;
  return out;
}

// 스택이 하나라도 있으면 바꿀 수 없는 입력 (서버의 derived.immutable + prefix_locked)
export function isLocked(derived, field) {
  if (derived?.prefix_locked !== true) return false;
  const group = fieldGroup(field);
  return ["infra_mode", "infra_prefix"].includes(group) || (derived.immutable || []).includes(group);
}

export function databaseOptions(list) {
  return (list || []).map((db) => {
    const facts = [TARGET_KIND_LABEL[db.kind], db.engine_version, db.status].filter(Boolean).join(" · ");
    return {
      value: db.identifier, label: db.identifier,
      description: db.eligible === false ? [facts, db.reason || t("선택할 수 없습니다")].filter(Boolean).join(" — ") : facts,
      disabled: db.eligible === false,
      ...(db.eligible === false ? { disabledReason: db.reason || t("선택할 수 없습니다") } : {}),
    };
  });
}

const SECRET_SOURCE = { "rds-managed": t("RDS가 관리하는 마스터 시크릿"), "rds-owned": t("RDS 소유 시크릿"), named: t("이름이 <DB 식별자 앞부분>/<엔진>/master 인 시크릿") };

// 추천: RDS 관리형 마스터 시크릿, 없으면 이름 규칙에 맞는 후보가 하나뿐일 때 그 후보
export function suggestedSecret(candidates) {
  const list = candidates || [];
  const managed = list.find((c) => c.source === "rds-managed");
  if (managed) return managed.name;
  const named = list.filter((c) => c.source === "named");
  return named.length === 1 ? named[0].name : "";
}

export function secretOptions(candidates) {
  const suggested = suggestedSecret(candidates);
  return (candidates || []).map((c) => ({
    value: c.name, label: c.name, description: SECRET_SOURCE[c.source] || c.source || "",
    tags: c.name === suggested ? [t("추천")] : [],
  }));
}

// 후보 목록에 없는 이름 = 직접 입력한 시크릿 (부트스트랩 Lambda 역할이 읽게 된다)
export function isTypedSecret(name, candidates) {
  return Boolean(name) && !(candidates || []).some((c) => c.name === name);
}
export const typedSecretNotice = (name) => t("부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: {0}", [name]);

// 계획의 참고 문장 가운데, 직접 입력한 시크릿 경고(화면이 따로 크게 보여 준다)와 같은 문장은 뺀다
export function planNotes(plan) {
  const shown = new Set((plan?.master_secrets || []).filter((s) => s.typed).map((s) => typedSecretNotice(s.name)));
  return (plan?.notes || []).filter((note) => typeof note === "string" && note && !shown.has(note.replaceAll("`", "")));
}

export function selectedDatabase(inventory, engine, identifier) {
  return (inventory?.databases?.[engine] || []).find((db) => db.identifier === identifier) || null;
}

// 조회 목록에 있는 선택만 남긴다. 저장된 초안의 DB 가 그 사이 지워졌으면 그 식별자를 질의로 보내지 않는다
// (서버는 목록에 없는 식별자를 400 으로 거부한다. 지워진 DB 는 저장할 때 그 입력의 오류로 알려 준다).
export function listedDatabases(inventory, databases) {
  return Object.fromEntries(ENGINES.map((engine) => [engine, selectedDatabase(inventory, engine, databases?.[engine]) ? databases[engine] : ""]));
}

// 고른 DB 의 VPC. 서로 다르면 mixed (사전 점검 P08 이 오류로 알린다).
export function databaseVpc(inventory, databases) {
  const ids = ENGINES.map((engine) => selectedDatabase(inventory, engine, databases?.[engine])?.vpc_id).filter(Boolean);
  const unique = [...new Set(ids)];
  return { vpcId: unique.length === 1 ? unique[0] : "", mixed: unique.length > 1 };
}

// 1단계의 "접두사에 걸리는 리소스": 조회 목록에 있는 DB 가운데 식별자가 접두사로 시작하는 것.
// engines(쓰는 엔진)를 주면 그 엔진의 DB 만 센다: 쓰지 않는 엔진의 DB 는 접두사가 같아도 조사 대상이 아니다
export function prefixMatches(inventory, prefix, engines) {
  if (!prefix) return [];
  return ENGINES.filter((engine) => !Array.isArray(engines) || engines.includes(engine)).flatMap((engine) => (inventory?.databases?.[engine] || [])
    .filter((db) => String(db.identifier).startsWith(prefix))
    .map((db) => ({ engine, identifier: db.identifier })));
}

const longest = (list) => [...(list || [])].sort((a, b) => b.length - a.length)[0] || "";

// 방식을 바꾸면 접두사도 그 방식에서 쓸 수 있는 값으로 맞춘다
export function switchMode(draft, mode, inventory) {
  const existing = inventory?.prefixes?.existing || [];
  if (mode === "existing") {
    const prefix = existing.includes(draft.infra_prefix) ? draft.infra_prefix : longest(existing);
    return { ...draft, infra_mode: "existing", infra_prefix: prefix };
  }
  const prefix = !draft.infra_prefix || existing.includes(draft.infra_prefix) ? inventory?.prefixes?.suggested_published || "" : draft.infra_prefix;
  return { ...draft, infra_mode: "published", infra_prefix: prefix };
}

// 초안의 방식·접두사가 비어 있으면 서버가 정한 값(derived)으로 채운다. 서버는 빈 값을 "서버가 정한다"로 읽으므로
// (스택이 있으면 기록된 값, 없으면 기본값) 보내는 내용은 같고, 화면이 실제로 쓰일 방식과 접두사를 보여 주게 된다.
// 저장 응답과 처음 읽은 초안에만 쓴다 (DB 를 바꾼 직후의 derived 는 이전 DB 의 것이다).
export function adoptDerived(draft, derived) {
  if (!draft || !derived) return draft;
  let next = draft;
  if (!next.infra_mode && Object.hasOwn(INFRA_MODE_LABEL, derived.infra_mode || "")) next = { ...next, infra_mode: derived.infra_mode };
  if (!next.infra_prefix && derived.infra_prefix && next.infra_mode === derived.infra_mode) next = { ...next, infra_prefix: derived.infra_prefix };
  return next;
}

// 비어 있는 값만 조회 결과의 기본값으로 채운다. 이미 고른 값은 건드리지 않는다. 잠긴 입력도 건드리지 않는다.
export function applyInventoryDefaults(draft, inventory, derived) {
  if (!draft || !inventory) return draft;
  let next = draft;
  const locked = (field) => isLocked(derived, field);
  for (const engine of enabledEngines(next)) {          // "사용 안 함" 으로 둔 엔진은 채우지 않는다
    const eligible = (inventory.databases?.[engine] || []).filter((db) => db.eligible !== false);
    if (!next.databases?.[engine] && eligible.length === 1 && !locked("databases")) next = setPath(next, `databases.${engine}`, eligible[0].identifier);
    const suggestion = suggestedSecret(inventory.master_secret_candidates?.[engine]);
    if (!next.master_secrets?.[engine] && suggestion && next.databases?.[engine] && !locked("master_secrets")) {
      next = setPath(next, `master_secrets.${engine}`, suggestion);
    }
  }
  if (usesMonitoring(next) && !locked("infra_mode")) {
    // 모니터링하는 DB 를 조사하는 배포: 방식은 항상 "이 콘솔이 Export 게시", 접두사는 서버가 정한다 (Export 이름에만 쓰인다).
    //   서브넷은 모니터링하는 DB 의 VPC 에서 서버가 제안한 것으로 채운다.
    if (!next.infra_mode) next = { ...next, infra_mode: "published" };
    if (!(next.network?.subnet_ids || []).length && monitoringOf(inventory).subnet_ids.length) {
      next = setPath(next, "network.subnet_ids", [...monitoringOf(inventory).subnet_ids]);
    }
  } else if (!locked("infra_mode")) {
    const existing = inventory.prefixes?.existing || [];
    if (!next.infra_mode) next = { ...next, infra_mode: existing.length ? "existing" : "published" };
    if (!next.infra_prefix) {
      next = { ...next, infra_prefix: next.infra_mode === "existing" ? longest(existing) : inventory.prefixes?.suggested_published || "" };
    }
  }
  if (!locked("db_users")) {
    for (const kind of ["readonly", "action"]) {
      if (!next.db_users?.[kind] && inventory.defaults?.db_users?.[kind]) next = setPath(next, `db_users.${kind}`, inventory.defaults.db_users[kind]);
    }
  }
  return next;
}

// 게시 방식에서 서브넷을 아직 고르지 않았을 때 먼저 골라 둘 서브넷 (서버 규칙과 같이 최대 6개).
// 서버가 제안한 것(inventory.defaults.subnet_ids: 고른 DB 의 보안 그룹이 이미 받아 주는 프라이빗 서브넷)이 있으면 그것을,
// 없으면 NAT 기본 경로가 있는 프라이빗 서브넷을 쓴다. 콘솔은 보안 그룹을 바꾸지 않는다
export const MAX_SUBNETS = 6;
export function defaultSubnets(network, inventory) {
  const subnets = network?.subnets || [];
  const selectable = subnets.filter((s) => s.selectable).map((s) => s.id);
  const suggested = (inventory?.defaults?.subnet_ids || []).filter((id) => selectable.includes(id));
  const ids = suggested.length ? suggested : subnets.filter((s) => s.selectable && s.route === "nat").map((s) => s.id);
  return ids.slice(0, MAX_SUBNETS);
}

const ROUTE_LABEL = { nat: t("NAT 경로"), igw: t("인터넷 게이트웨이 경로 (퍼블릭)"), none: t("기본 경로 없음"), other: t("다른 기본 경로") };
export function subnetOptions(network) {
  return (network?.subnets || []).map((s) => ({
    value: s.id, label: s.id, description: [s.az, s.cidr, ROUTE_LABEL[s.route] || s.route].filter(Boolean).join(" · "),
    disabled: s.selectable !== true,
  }));
}

export const AMP_NONE = { value: "", label: t("사용 안 함"), description: t("PromQL 상태 점검과 AMP 도구가 데이터를 돌려주지 않습니다") };
export function ampOptions(workspaces) {
  return [AMP_NONE, ...(workspaces || []).map((w) => ({
    value: w.id, label: w.alias || w.id, disabled: w.status !== "ACTIVE",
    description: [w.id, w.status, w.mirror_of ? t("EKS {0} 지표 미러 (설치 마법사)", [w.mirror_of]) : ""].filter(Boolean).join(" · "),
  }))];
}

// 설치 마법사가 EKS 백엔드의 지표 미러로 만든 워크스페이스 (서버: model.metrics_mirrors)
export function metricsMirrors(inventory) {
  return (inventory?.amp_workspaces || []).filter((w) => w.mirror_of && w.status === "ACTIVE");
}

// 콘솔이 쓰는 워크스페이스 (서버가 강제한다: derived.amp_forced). 지표 미러 가운데 이 콘솔의 마법사가 배포한
// EKS(inventory.own_cluster)의 것이 있으면 그것, 아니면 미러가 하나일 때 그것, 여럿이면 강제하지 않는다.
// 미러가 없으면 별칭이 DB 접두사로 시작하는 워크스페이스 가운데 첫 번째.
export function forcedAmpId(inventory, prefix) {
  if (!prefix) return "";
  const mirrors = metricsMirrors(inventory);
  if (mirrors.length) {
    const own = mirrors.filter((w) => inventory?.own_cluster && w.mirror_of === inventory.own_cluster);
    if (own.length === 1) return own[0].id;
    return mirrors.length === 1 ? mirrors[0].id : "";
  }
  return (inventory?.amp_workspaces || []).find((w) => String(w.alias || "").startsWith(prefix))?.id || "";
}

// 설치 마법사 수집기의 지표를 읽을 때의 라벨 방식 (서버: model.WIZARD_LABEL_MODE)
export const WIZARD_LABEL_MODE = "target_id";

export const LABEL_MODES = [
  { value: "cluster_endpoint", label: t("클러스터 endpoint 라벨 (기본)"), description: t("지표에 클러스터 endpoint가 고정 라벨로 붙어 있을 때 고릅니다.") },
  { value: "per_instance", label: t("인스턴스별 라벨"), description: t("exporter가 실제 DB 인스턴스마다 따로 라벨을 붙여 수집할 때 고릅니다.") },
  { value: "target_id", label: t("설치 마법사 수집기 (식별자 그대로)"), description: t("이 콘솔의 설치 마법사로 수집기를 배포했을 때 고릅니다. 지표의 db_instance 라벨이 등록한 식별자(Aurora는 클러스터 식별자)입니다.") },
];

export const ROLE_COMMA_ERROR = t("쉼표가 들어간 역할 이름은 승인자 목록에 쓸 수 없습니다");
// 한 줄에 하나. 쉼표로 나누지 않는다 (쉼표가 든 이름은 그대로 두어 오류로 보이게 한다).
export function parseRoleNames(text) {
  return String(text || "").split("\n").map((line) => line.trim()).filter(Boolean);
}
export function roleNamesError(names) {
  const list = names || [];
  if (list.some((name) => name.includes(","))) return ROLE_COMMA_ERROR;
  if (list.length > 5) return t("IAM 역할 이름은 5개까지 넣을 수 있습니다");
  if (list.some((name) => !/^[A-Za-z0-9+=.@_-]{1,64}$/.test(name))) return t("IAM 역할 이름(ARN이 아닌 이름)을 한 줄에 하나씩 넣으세요");
  return "";
}

// ───────────────────────── 서비스 조사 (선택) ─────────────────────────
// 켜면 이 배포가 서비스 조사 도구(Application Signals 조회 서버)를 만들어 Gateway 에 붙이고, 워크플로에 애플리케이션
// 분기를 넣는다. 고를 수 있는 환경과 서비스는 서버가 준다 (inventory.app_services): 이 콘솔이 설치한 클러스터에서
// Application Signals 에 보고된 서비스다. 여기서는 그 목록을 화면의 선택지와 안내 문장으로 바꾸기만 한다.

export const SERVICE_HREF = { addons: "#/installer/addons", apps: "#/installer/apps" };
export const SERVICE_TEXT = {
  description: t("켜면 Application Signals 에 보고된 서비스를 조사 대상(svc-<서비스>)으로 넣습니다. 이 배포가 서비스 조사 도구를 만들고, 스스로 점검한 뒤 Gateway 에 붙입니다. 끄고 다시 배포하면 도구를 지웁니다."),
  noCluster: t("이 콘솔의 설치 마법사로 배포한 EKS 가 없습니다. '설치 · 배포 › 기본 배포 마법사' 로 EKS 를 배포한 뒤에 켤 수 있습니다."),
  noServices: t("Application Signals 에 보고된 서비스가 없습니다. '애드온 설치' 에서 Application Signals 를 설치하고 '앱 등록' 에서 서비스를 등록하세요. 요청이 몇 건 들어온 뒤에 목록에 나옵니다."),
  unreadable: t("Application Signals 에 보고된 서비스를 읽지 못했습니다. 잠시 뒤 다시 여세요."),
  foreign: (name) => t("{0} 스택이 이미 있고 이 콘솔이 만든 것이 아닙니다. 그 스택을 만든 쪽에서 먼저 지운 뒤에 켤 수 있습니다.", [name || t("서비스 조사 도구")]),
  removing: t("서비스 조사를 끄고 배포하면, 애플리케이션 분기를 뺀 워크플로를 배포한 뒤 서비스 조사 도구 스택을 지웁니다."),
};

const serviceRows = (inventory) => (Array.isArray(inventory?.app_services?.candidates) ? inventory.app_services.candidates : []);

// 스위치를 켤 수 있는지와, 켤 수 없을 때의 까닭. 이미 켜져 있는 초안은 끌 수 있어야 하므로 스위치 자체는 막지 않는다.
export function serviceAvailability(inventory) {
  const info = inventory?.app_services;
  if (!info) return { available: false, reason: "", links: false };          // 아직 조회 전
  if (["external", "unclaimed"].includes(info.stack)) return { available: false, reason: SERVICE_TEXT.foreign(info.stack_name), links: false };
  if (info.readable === false) {
    return { available: false, reason: [SERVICE_TEXT.unreadable, info.error ? `(${info.error})` : ""].filter(Boolean).join(" "), links: false };
  }
  if (!serviceRows(inventory).length) {
    return { available: false, reason: info.cluster ? SERVICE_TEXT.noServices : SERVICE_TEXT.noCluster, links: Boolean(info.cluster) };
  }
  return { available: true, reason: "", links: false };
}

export function serviceEnvironmentOptions(inventory) {
  return serviceRows(inventory).map((row) => ({
    value: row.environment, label: row.namespace || row.environment,
    description: t("{0} · 서비스 {1}개", [row.environment, (row.services || []).length]),
  }));
}

export function serviceOptions(inventory, environment) {
  const row = serviceRows(inventory).find((item) => item.environment === environment);
  return (row?.services || []).map((name) => ({ value: name, label: name, description: t("조사 대상 ID svc-{0}", [name]) }));
}

export const maxServices = (inventory) => Number(inventory?.app_services?.max_services) || 20;

// 환경을 고르면 그 환경의 서비스를 모두 (상한까지) 고른 채로 시작한다. 빼는 것은 사용자가 한다
export function switchServiceEnvironment(draft, environment, inventory) {
  const names = serviceOptions(inventory, environment).map((o) => o.value).slice(0, maxServices(inventory));
  return { ...draft, app_services: { ...(draft?.app_services || {}), enabled: draft?.app_services?.enabled === true, environment, services: names } };
}

// 스위치: 켤 때 환경이 비어 있고 후보가 하나뿐이면 그 환경과 그 서비스들을 채운다. 끌 때는 고른 값을 남겨 둔다
// (다시 켜면 그대로 쓴다. 서버는 꺼진 동안 그 값을 쓰지 않는다).
export function toggleServiceInvestigation(draft, enabled, inventory) {
  const current = draft?.app_services || { enabled: false, environment: "", services: [] };
  let next = { ...draft, app_services: { ...current, enabled: Boolean(enabled) } };
  const rows = serviceRows(inventory);
  const known = rows.some((row) => row.environment === current.environment);
  if (enabled && !known && rows.length === 1) next = switchServiceEnvironment(next, rows[0].environment, inventory);
  return next;
}

// 미리보기의 한 줄: 이번 배포가 서비스 조사에 대해 하는 일
export function serviceInvestigationSummary(plan) {
  const option = plan?.app_services || {};
  if (option.mode === "deploy") {
    return t("켜짐 — {0} 의 서비스 {1}개 ({2})", [option.environment || "-", (option.services || []).length, (option.services || []).join(", ") || "-"]);
  }
  if (option.mode === "remove") return t("끔 — 서비스 조사 도구 스택을 지웁니다");
  if (plan?.appsignals?.mcp_stack) {
    return plan.appsignals.preserved_environment
      ? t("꺼짐 — 이 콘솔이 만들지 않은 도구 스택이 있어 애플리케이션 분기를 그대로 둡니다 ({0})", [plan.appsignals.preserved_environment])
      : t("꺼짐 — 이 콘솔이 만들지 않은 도구 스택이 있습니다 (바꾸지 않습니다)");
  }
  return t("꺼짐");
}

// ───────────────────────── 미리보기 (명세 4.4) ─────────────────────────

export const OPERATION_LABEL = { create: t("새로 만듦"), update: t("변경"), recreate: t("삭제 후 다시 만듦"), none: t("변경 없음"), delete: t("삭제"), skip: t("건너뜀 (없음)") };
export const operationLabel = (operation) => OPERATION_LABEL[operation] || operation || "-";

const STEP_ORDER = ["deployer", "bootstrap", "gateway", "harness", "executor", "appsignals_mcp", "workflow"];
const plain = (value) => (value === "" || value === null || value === undefined ? '""' : String(value));

// 스크립트가 받을 변수를 단계별로 적은 글 (.yaml 블록). 값은 서버가 계정 ID 를 가린 그대로다.
export function parametersText(parameters) {
  const steps = Object.keys(parameters || {});
  const ordered = [...STEP_ORDER.filter((s) => steps.includes(s)), ...steps.filter((s) => !STEP_ORDER.includes(s))];
  return ordered.map((step) => {
    const vars = parameters[step] || {};
    const lines = Object.keys(vars).map((name) => `  ${name}: ${plain(vars[name])}`);
    return [`${step}:`, ...(lines.length ? lines : [t("  # 추가 변수 없음")])].join("\n");
  }).join("\n");
}

// 제거 계획의 목록은 문자열 또는 {name|title, detail} 로 올 수 있다 → 한 줄 글
export function planLines(items) {
  if (!items) return [];
  if (!Array.isArray(items)) return hasRetained(items) ? retainedLines(items) : [];
  return items.map((item) => {
    if (typeof item === "string") return item;
    const head = item?.title || item?.name || item?.kind || "";
    return [head, item?.detail].filter(Boolean).join(" — ");
  }).filter(Boolean);
}
