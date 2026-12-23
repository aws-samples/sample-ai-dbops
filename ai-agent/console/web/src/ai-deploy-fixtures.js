// 테스트 전용 예시 응답 (ai-deploy-model.test.js, ai-deploy-render.test.js). 화면 코드는 이 파일을 가져오지 않는다.
// 모양은 /api/ai-deploy/* 응답(명세 4절, 13.5, 13.6)과 같고 값은 모두 지어낸 것이다 (실제 계정·호스트·시크릿 없음).
const ENV = "example-env";
const PREFIX = "example-db";
const DEPLOYMENT_ID = "20261118T031500Z-1a2b3c";
export const JOB_ID = "20261118T031502Z-4d5e6f";
export const REMOVE_JOB_ID = "20261118T051000Z-7a8b9c";

const KEYS = ["deployer", "bootstrap", "gateway", "harness", "executor", "workflow"];
const SUFFIX = { deployer: "ai-deployer", bootstrap: "bootstrap", gateway: "gateway", harness: "harness", executor: "executor",
  workflow: "workflow" };
const absent = (key) => ({ key, name: `${ENV}-${SUFFIX[key]}`, exists: false, ownership: "absent" });
const present = (key, ownership = "owned", status = "CREATE_COMPLETE") =>
  ({ key, name: `${ENV}-${SUFFIX[key]}`, exists: true, status, ownership, updated: "2026-11-18T03:24:40Z" });
const mcpAbsent = { key: "appsignals_mcp", name: `${ENV}-appsignals-mcp`, exists: false, ownership: "absent", managed: false };
const stacks = (make) => [...KEYS.map(make), mcpAbsent];

const NO_ACTIONS = { deploy: false, remove: false, reconnect: false, recover: false, reasons: {} };
const NOT_CONNECTED = { ready: false, targets: 0, amp: false, harness: false, checked_at: null };
const CONNECTED = { ready: true, targets: 4, amp: true, harness: true, checked_at: "2026-11-18T03:41:12Z" };
const DEPLOYMENT = { id: DEPLOYMENT_ID, generation: 1, infra_mode: "existing", phase: "deployed", recovered: false, has_inputs: true,
  created_at: "2026-11-18T03:15:00Z", created_by: "cognito:operator@example.com#0a1b2c3d" };
const LAST_OK = { id: JOB_ID, kind: "ai-deploy", status: "succeeded", step: "[9/9] 배포 확인", started: "2026-11-18T03:15:02Z",
  ended: "2026-11-18T03:40:55Z" };
const LAST_FAILED = { id: JOB_ID, kind: "ai-deploy", status: "failed", step: "[5/9] 진단 도구 · Gateway (gateway)",
  started: "2026-11-18T03:15:02Z", ended: "2026-11-18T03:27:05Z" };

const base = {
  enabled: true, can_deploy: true, mode: "web", env_name: ENV, region: "ap-northeast-2",
  console_infra_prefix: PREFIX, infra_prefix: PREFIX, prefix_differs: false,
  deployment: null, job: { current: null, orphan: false, last: null }, connection: NOT_CONNECTED, retained: null,
};

// ───────────────────────── GET status: 명세 9.3 의 행마다 하나 ─────────────────────────

export const statusNotDeployed = {
  ...base, state: "not_deployed", stacks: stacks(absent),
  actions: { ...NO_ACTIONS, deploy: true, reasons: { remove: "제거할 AI 스택이 없습니다.", reconnect: "AI 스택 배포가 끝난 뒤에 사용할 수 있습니다." } },
};

// 남은 DB 계정은 DB 식별자와 함께 온다 (호스트 이름은 서버가 보내지 않는다). 식별자를 모르는 행은 identifier 가 null 이다
export const retained = {
  buckets: ["example-env-artifacts-example"],
  db_users: [{ engine: "postgresql", identifier: "example-db-postgresql-cluster", users: ["example_env_ro", "example_env_act"] }],
  notes: ["AgentCore 서비스가 만든 로그 그룹은 남아 있을 수 있습니다."],
};
export const statusNotDeployedRetained = { ...statusNotDeployed, retained };

export const statusDeploying = {
  ...base, state: "deploying",
  stacks: stacks((key) => (key === "deployer" ? present(key) : key === "bootstrap" ? present(key, "owned", "CREATE_IN_PROGRESS") : absent(key))),
  deployment: { ...DEPLOYMENT, phase: "deploying" },
  job: { current: { id: JOB_ID, kind: "ai-deploy", status: "running", step: "[4/9] 기반 스택 (bootstrap)", started: "2026-11-18T03:15:02Z" },
    orphan: false, last: null },
  actions: { ...NO_ACTIONS, reasons: { deploy: "작업이 진행 중입니다.", remove: "작업이 진행 중입니다." } },
};

// 명세 4.1 의 예시 그대로: gateway 단계에서 실패, 접두사가 콘솔 시작 값과 다르다
export const statusIncomplete = {
  ...base, state: "incomplete", console_infra_prefix: "dbops-monitoring", prefix_differs: true,
  stacks: stacks((key) => (key === "deployer" ? present(key) : key === "bootstrap" ? present(key, "owned", "UPDATE_COMPLETE")
    : key === "gateway" ? present(key, "owned", "ROLLBACK_COMPLETE") : absent(key))),
  deployment: { ...DEPLOYMENT, phase: "failed" },
  job: { current: null, orphan: false, last: LAST_FAILED },
  actions: { ...NO_ACTIONS, deploy: true, remove: true, reasons: { reconnect: "AI 스택 배포가 끝난 뒤에 사용할 수 있습니다." } },
};

export const statusIncompleteInterrupted = {
  ...statusIncomplete, console_infra_prefix: PREFIX, prefix_differs: false,
  job: { current: null, orphan: false, last: { ...LAST_FAILED, status: "interrupted", ended: null } },
};

// 끝나지 않은 제거: gateway 스택 삭제에서 멈췄다 (workflow · executor · harness 는 이미 지워졌다)
const LAST_REMOVE_FAILED = { id: REMOVE_JOB_ID, kind: "ai-remove", status: "failed", step: "[6/9] 진단 도구 · Gateway (gateway) 삭제",
  started: "2026-11-18T05:10:00Z", ended: "2026-11-18T05:19:30Z" };
export const statusRemovalFailed = {
  ...base, state: "incomplete",
  stacks: stacks((key) => (["deployer", "bootstrap"].includes(key) ? present(key) : key === "gateway" ? present(key, "owned", "DELETE_FAILED")
    : absent(key))),
  deployment: { ...DEPLOYMENT, phase: "failed" },
  job: { current: null, orphan: false, last: LAST_REMOVE_FAILED },
  actions: { ...NO_ACTIONS, deploy: true, remove: true, reasons: { reconnect: "AI 스택 배포가 끝난 뒤에 사용할 수 있습니다." } },
};
export const statusRemovalCancelled = { ...statusRemovalFailed, job: { current: null, orphan: false, last: { ...LAST_REMOVE_FAILED, status: "cancelled" } } };
export const statusRemovalInterrupted = {
  ...statusRemovalFailed, job: { current: null, orphan: false, last: { ...LAST_REMOVE_FAILED, status: "interrupted", ended: null } },
};
export const statusIncompleteCancelled = { ...statusIncomplete, job: { current: null, orphan: false, last: { ...LAST_FAILED, status: "cancelled" } } };

export const statusDeployed = {
  ...base, state: "deployed", stacks: stacks((key) => present(key)), deployment: DEPLOYMENT,
  job: { current: null, orphan: false, last: LAST_OK }, connection: CONNECTED,
  actions: { deploy: true, remove: true, reconnect: true, recover: false, reasons: {} },
};

export const statusDeployedNotConnected = { ...statusDeployed, connection: NOT_CONNECTED };

export const statusDeployedZeroTargets = { ...statusDeployed, connection: { ...CONNECTED, targets: 0 } };

export const statusDeployedPrefixDiffers = { ...statusDeployed, console_infra_prefix: "dbops-monitoring", prefix_differs: true };

// 가져온 배포: 입력 값 기록이 없어 다시 실행할 수 없다
export const statusDeployedNoInputs = {
  ...statusDeployed, deployment: { ...DEPLOYMENT, recovered: true, has_inputs: false },
  actions: { deploy: false, remove: true, reconnect: true, recover: false,
    reasons: { deploy: "가져온 배포는 입력 값 기록이 없어 다시 실행할 수 없습니다." } },
};
export const statusIncompleteNoInputs = {
  ...statusIncomplete, deployment: { ...DEPLOYMENT, phase: "failed", recovered: true, has_inputs: false },
  actions: { deploy: false, remove: true, reconnect: true, recover: false,
    reasons: { deploy: "가져온 배포는 입력 값 기록이 없어 다시 실행할 수 없습니다." } },
};

export const statusRemoving = {
  ...base, state: "removing",
  stacks: stacks((key) => (key === "workflow" ? present(key, "owned", "DELETE_IN_PROGRESS") : present(key))),
  deployment: { ...DEPLOYMENT, phase: "removing" },
  job: { current: { id: REMOVE_JOB_ID, kind: "ai-remove", status: "running", step: "[3/9] 인시던트 워크플로 (workflow)",
    started: "2026-11-18T05:10:00Z" }, orphan: false, last: LAST_OK },
  actions: { ...NO_ACTIONS, reasons: { deploy: "작업이 진행 중입니다.", remove: "작업이 진행 중입니다." } },
};

// 실행 잠금은 잡혀 있는데 이 콘솔의 작업은 없다 (이전 작업의 프로세스가 남아 있다)
export const statusBusy = {
  ...base, state: "busy",
  stacks: stacks((key) => (key === "deployer" ? present(key) : key === "bootstrap" ? present(key, "owned", "UPDATE_IN_PROGRESS") : absent(key))),
  deployment: { ...DEPLOYMENT, phase: "failed" },
  job: { current: null, orphan: true, last: { ...LAST_FAILED, status: "interrupted", ended: null } },
  actions: { ...NO_ACTIONS, reasons: { deploy: "진행 중인 작업이 끝난 뒤에 사용할 수 있습니다." } },
};

export const statusRecoverable = {
  ...base, state: "recoverable", stacks: stacks((key) => present(key, "unclaimed")),
  actions: { ...NO_ACTIONS, recover: true, reasons: { deploy: "먼저 이 콘솔로 가져와야 합니다.", remove: "먼저 이 콘솔로 가져와야 합니다." } },
};

export const statusExternal = {
  ...base, state: "external", stacks: stacks((key) => (key === "deployer" ? absent(key) : present(key, "external", "UPDATE_COMPLETE"))),
  actions: { ...NO_ACTIONS, reasons: { deploy: "이 콘솔이 배포하지 않은 AI 스택이 있습니다." } },
};

export const statusConflict = {
  ...base, state: "conflict",
  stacks: stacks((key) => (key === "deployer" || key === "bootstrap" ? present(key) : key === "gateway" ? present(key, "external", "UPDATE_COMPLETE")
    : absent(key))),
  deployment: { ...DEPLOYMENT, phase: "failed" },
  actions: { ...NO_ACTIONS, reasons: { deploy: "이 콘솔이 배포하지 않은 스택이 섞여 있습니다." } },
};

// 배포 권한이 없는 사용자: 같은 본문에 can_deploy=false, 모든 action 이 false, created_by 없음
export function asViewer(status) {
  const deployment = status.deployment ? { ...status.deployment } : null;
  if (deployment) delete deployment.created_by;
  return { ...status, can_deploy: false, deployment, actions: { ...NO_ACTIONS } };
}
export const statusViewer = asViewer(statusDeployed);

// GET status 가 없는 콘솔 (단독 AI 콘솔): 모르는 경로의 404, 또는 AI 백엔드도 없을 때의 503
export const errorRouteMissing = Object.assign(new Error("not found"), { status: 404 });
export const errorAgentUnavailable = Object.assign(new Error("AI 스택이 배포되어 있지 않습니다."), { status: 503, code: "agent_unavailable" });
// 서버의 aws_error 문장에는 걸러 낸 연산 이름과 오류 코드가 들어 있다 (routes.py). api.js 는 error 문장과 code 만 넘긴다
export const errorAws = Object.assign(new Error("AWS 호출에 실패했습니다 (cloudformation:DescribeStacks: Throttling)."),
  { status: 502, code: "aws_error" });
export const errorJobStart = Object.assign(new Error("작업을 시작하지 못했습니다. 콘솔 호스트의 상태를 확인하세요."),
  { status: 500, code: "job_start_failed" });
export const errorInternal = Object.assign(new Error("KeyError: 'secret detail'"), { status: 500, code: "internal" });

// 명세 9.3 의 행 → 예시. 표를 따라 검사할 때 쓴다 (model, render 테스트)
export const VIEW_ROWS = [
  { row: "route missing (404)", status: null, error: errorRouteMissing, kind: "unavailable", buttons: [] },
  { row: "route missing (503)", status: null, error: errorAgentUnavailable, kind: "unavailable", buttons: [] },
  { row: "not_deployed", status: statusNotDeployed, kind: "not_deployed", buttons: ["배포 시작"] },
  { row: "not_deployed, retained", status: statusNotDeployedRetained, kind: "not_deployed", buttons: ["배포 시작"] },
  { row: "deploying", status: statusDeploying, kind: "deploying", buttons: ["취소"] },
  { row: "incomplete (failed)", status: statusIncomplete, kind: "incomplete", buttons: ["다시 실행", "설정 수정", "제거"] },
  { row: "incomplete (interrupted)", status: statusIncompleteInterrupted, kind: "incomplete", buttons: ["다시 실행", "설정 수정", "제거"] },
  { row: "incomplete (cancelled)", status: statusIncompleteCancelled, kind: "incomplete", buttons: ["다시 실행", "설정 수정", "제거"] },
  // 끝나지 않은 제거 뒤에는 제거를 이어 가는 것이 먼저다 ("다시 실행"은 배포를 뜻하므로 내지 않는다)
  { row: "incomplete (removal failed)", status: statusRemovalFailed, kind: "incomplete", buttons: ["제거 이어서 실행", "다시 배포"] },
  { row: "incomplete (removal cancelled)", status: statusRemovalCancelled, kind: "incomplete", buttons: ["제거 이어서 실행", "다시 배포"] },
  { row: "incomplete (removal interrupted)", status: statusRemovalInterrupted, kind: "incomplete", buttons: ["제거 이어서 실행", "다시 배포"] },
  { row: "deployed, connected", status: statusDeployed, kind: "deployed",
    buttons: ["AI 연결 새로 고침", "설정 변경 후 다시 배포", "제거", "조사 화면으로"] },
  { row: "deployed, not connected", status: statusDeployedNotConnected, kind: "deployed",
    buttons: ["AI 연결 새로 고침", "설정 변경 후 다시 배포", "제거"] },
  { row: "deployed, connected, 0 targets", status: statusDeployedZeroTargets, kind: "deployed",
    buttons: ["AI 연결 새로 고침", "설정 변경 후 다시 배포", "제거", "조사 화면으로"] },
  { row: "deployed, prefix_differs", status: statusDeployedPrefixDiffers, kind: "deployed",
    buttons: ["AI 연결 새로 고침", "설정 변경 후 다시 배포", "제거", "조사 화면으로"] },
  { row: "deployed, has_inputs=false", status: statusDeployedNoInputs, kind: "deployed", buttons: ["AI 연결 새로 고침", "제거"] },
  { row: "incomplete, has_inputs=false", status: statusIncompleteNoInputs, kind: "incomplete", buttons: ["AI 연결 새로 고침", "제거"] },
  { row: "removing", status: statusRemoving, kind: "removing", buttons: ["취소"] },
  { row: "busy", status: statusBusy, kind: "busy", buttons: ["새로 고침"] },
  { row: "recoverable", status: statusRecoverable, kind: "recoverable", buttons: ["이 콘솔로 가져오기"] },
  { row: "external", status: statusExternal, kind: "external", buttons: [] },
  { row: "conflict", status: statusConflict, kind: "conflict", buttons: [] },
  { row: "can_deploy=false (deployed)", status: statusViewer, kind: "deployed", buttons: [] },
  { row: "can_deploy=false (not_deployed)", status: asViewer(statusNotDeployed), kind: "not_deployed", buttons: [] },
  { row: "can_deploy=false (recoverable)", status: asViewer(statusRecoverable), kind: "recoverable", buttons: [] },
];

// ───────────────────────── GET inventory, inventory/network ─────────────────────────

const VPC = "vpc-0a1b2c3d4e5f60718";
export const inventory = {
  databases: {
    postgresql: [
      { identifier: "example-db-postgresql-cluster", kind: "aurora_cluster", engine_version: "17.9", status: "available", port: 5432,
        vpc_id: VPC, eligible: true, reason: "" },
      { identifier: "example-db-legacy-pg", kind: "aurora_cluster", engine_version: "16.4", status: "available", port: 5432,
        vpc_id: VPC, eligible: false, reason: "Aurora PostgreSQL 17 이상이 필요합니다" },
    ],
    mysql: [{ identifier: "example-db-mysql-cluster", kind: "aurora_cluster", engine_version: "8.0.mysql_aurora.3.08.0", status: "available",
      port: 3306, vpc_id: VPC, eligible: true, reason: "" }],
    sqlserver: [{ identifier: "example-db-sqlserver", kind: "rds_instance", engine_version: "16.00", status: "available", port: 1433,
      vpc_id: VPC, eligible: true, reason: "" }],
  },
  master_secret_candidates: {
    postgresql: [{ name: "rds!cluster-0a1b2c3d-example", source: "rds-managed", kms: "default" },
      { name: "example-db/postgresql/master", source: "named", kms: "default" }],
    mysql: [{ name: "example-db/mysql/master", source: "named", kms: "default" }],
    sqlserver: [{ name: "example-db/sqlserver/master", source: "named", kms: "default" },
      { name: "example-db-old/sqlserver/master", source: "named", kms: "default" }],
  },
  amp_workspaces: [{ id: "ws-0a1b2c3d-example", alias: "example-db-amp", status: "ACTIVE" },
    { id: "ws-9f8e7d6c-example", alias: "other-amp", status: "CREATING" }],
  prefixes: { existing: ["example-db"], suggested_published: "example-db" },
  defaults: { db_users: { readonly: "example_env_ro", action: "example_env_act" },
    approval: { cognito: true, approver_group: "dbops-approver" }, subnet_ids: ["subnet-0ddd3333eeee4444f"] },
  // 서비스 조사 (선택): 이 콘솔이 설치한 클러스터에서 Application Signals 에 보고된 서비스
  own_cluster: "example-eks",
  app_services: {
    cluster: "example-eks", readable: true, error: null, stack: "absent", stack_name: `${ENV}-appsignals-mcp`, max_services: 20,
    candidates: [
      { environment: "eks:example-eks/shop", namespace: "shop", services: ["shop-api", "shop-web"] },
      { environment: "eks:example-eks/billing", namespace: "billing", services: ["invoice-api"] },
    ],
  },
};
// 서비스 조사를 켤 수 없는 경우들
export const inventoryNoServices = { ...inventory, app_services: { ...inventory.app_services, candidates: [] } };
export const inventoryNoCluster = { ...inventory, own_cluster: "", app_services: { ...inventory.app_services, cluster: "", candidates: [] } };
export const inventoryServicesUnreadable = { ...inventory,
  app_services: { ...inventory.app_services, candidates: [], readable: false, error: "application-signals:ListServices: AccessDeniedException" } };
export const inventoryForeignTool = { ...inventory, app_services: { ...inventory.app_services, stack: "external" } };
export const inventoryOwnedTool = { ...inventory, app_services: { ...inventory.app_services, stack: "owned" } };

export const inventoryNoExports = { ...inventory, prefixes: { existing: [], suggested_published: "example" } };

export const network = {
  vpc: { id: VPC, cidrs: ["100.64.0.0/16"] },
  subnets: [
    { id: "subnet-0aaa1111bbbb2222c", az: "ap-northeast-2a", cidr: "100.64.10.0/24", route: "nat", selectable: true },
    { id: "subnet-0ddd3333eeee4444f", az: "ap-northeast-2c", cidr: "100.64.11.0/24", route: "nat", selectable: true },
    { id: "subnet-0aaa5555bbbb6666c", az: "ap-northeast-2a", cidr: "100.64.0.0/24", route: "igw", selectable: false },
    { id: "subnet-0ddd7777eeee8888f", az: "ap-northeast-2c", cidr: "100.64.20.0/24", route: "none", selectable: false },
  ],
};

// ───────────────────────── GET/POST draft ─────────────────────────

export const draft = {
  engines: { postgresql: true, mysql: true, sqlserver: true },
  databases: { postgresql: "example-db-postgresql-cluster", mysql: "example-db-mysql-cluster", sqlserver: "example-db-sqlserver" },
  infra_mode: "existing", infra_prefix: PREFIX,
  master_secrets: { postgresql: "example-db/postgresql/master", mysql: "example-db/mysql/master", sqlserver: "example-db/sqlserver/master" },
  db_users: { readonly: "example_env_ro", action: "example_env_act" },
  network: { subnet_ids: [] },
  metrics: { amp_workspace_id: "ws-0a1b2c3d-example", label_mode: "cluster_endpoint", redis_job: "redis" },
  approval: { iam_role_names: [] }, alarm_trigger: "DISABLED", notify_email: "", rerun_db_bootstrap: false,
  app_services: { enabled: false, environment: "", services: [] },
};
export const draftWithServices = { ...draft,
  app_services: { enabled: true, environment: "eks:example-eks/shop", services: ["shop-api", "shop-web"] } };
export const derived = {
  infra_mode: "existing", infra_prefix: PREFIX, prefix_locked: false, existing_prefixes: [PREFIX], harness_name: "example_env",
  immutable: ["databases", "infra_mode", "infra_prefix", "master_secrets", "db_users", "network"], amp_forced: true,
  subnet_ids: ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"],          // 기존 Export 방식: Export 에서 읽은 서브넷
  app_services_mode: null,
};
export const draftResponse = { draft, derived, errors: [] };
export const draftWithErrors = {
  draft: { ...draft, db_users: { readonly: "Example", action: "example_env_act" }, notify_email: "not-an-address" },
  derived,
  errors: [{ field: "db_users.readonly", message: "소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다." },
    { field: "notify_email", message: "이메일 주소 형식이 아닙니다." }],
};
// 입력란 하나에 붙지 않는 오류 (서버의 model.resolve 가 실제로 내는 것): 고른 DB 들의 조합, 기존 Export 의 서브넷
export const groupErrors = {
  vpc: { field: "databases", message: "세 DB 가 모두 같은 VPC 에 있어야 합니다." },
  prefix: { field: "databases", message: "세 DB 식별자에 3자 이상의 공통 접두사가 없습니다. 고정된 배포 코드는 접두사로 대상을 찾습니다." },
  subnets: { field: "network.subnet_ids", message: "선택한 DB 의 VPC 에 없는 서브넷입니다: subnet-0fff9999aaaa0000b" },
  cidr: { field: "network.subnet_ids", message: "Lambda 서브넷과 DB 서브넷을 모두 담는 VPC CIDR 블록이 하나여야 합니다 (여러 CIDR 에 걸친 구성은 지원하지 않습니다)." },
};
// 어느 입력에도 묶이지 않은 오류는 field 가 null 로 온다
export const unboundError = { field: null, message: "스크립트로 넘길 수 없는 값이 있습니다." };
// 처음 여는 마법사: 아무것도 고르지 않은 초안
export const emptyDraft = {
  engines: { postgresql: true, mysql: true, sqlserver: true },
  databases: { postgresql: "", mysql: "", sqlserver: "" }, infra_mode: "", infra_prefix: "",
  master_secrets: { postgresql: "", mysql: "", sqlserver: "" }, db_users: { readonly: "", action: "" },
  network: { subnet_ids: [] }, metrics: { amp_workspace_id: "", label_mode: "cluster_endpoint", redis_job: "redis" },
  approval: { iam_role_names: [] }, alarm_trigger: "DISABLED", notify_email: "", rerun_db_bootstrap: false,
};
export const derivedLocked = { ...derived, prefix_locked: true };

// ───────────────────────── GET plan, removal-plan ─────────────────────────

const DIGEST = "9f2c".padEnd(64, "0");
export const checksOk = [
  { id: "P10", severity: "ok", title: "DB 보안 그룹 인바운드", detail: "3개 엔진 모두 Lambda 서브넷을 허용합니다.", field: null },
  { id: "P13", severity: "warning", title: "지표 원본 (AMP)", detail: "선택한 워크스페이스는 진단 Lambda에만 연결됩니다.", field: "metrics.amp_workspace_id" },
  { id: "P19", severity: "info", title: "접두사에 걸리는 다른 리소스", detail: "example-db-valkey-cluster 도 조사 대상에 포함됩니다.", field: null },
  { id: "P08", severity: "ok", title: "DB 상태와 버전", detail: "세 엔진 모두 사용할 수 있습니다.", field: "databases" },
];
export const checksBlocked = [
  ...checksOk,
  { id: "P11", severity: "error", title: "마스터 시크릿", detail: "example-db/mysql/master 가 삭제 예약 상태입니다.", field: "master_secrets.mysql" },
  { id: "P03", severity: "error", title: "빌드 환경 (PyPI)", detail: "pypi.org 에 5초 안에 닿지 못했습니다.", field: null },
];

export const plan = {
  action: "deploy", env_name: ENV, infra_prefix: PREFIX, infra_mode: "existing", operation: "create",
  stacks: [
    { key: "deployer", name: "example-env-ai-deployer", operation: "create", status: null, creates: ["CloudFormation 전용 IAM 역할 1개"] },
    { key: "bootstrap", name: "example-env-bootstrap", operation: "create",
      creates: ["S3 버킷 1개 (삭제 시 보존)", "보안 그룹 1개", "Secrets Manager 시크릿 5개", "Lambda 1개", "IAM 역할 1개", "로그 그룹 1개", "DB 계정 생성 (아래)"] },
    { key: "gateway", name: "example-env-gateway", operation: "create", creates: ["AgentCore Gateway 1개", "Lambda 1개", "IAM 역할 2개"] },
    { key: "harness", name: "example-env-harness", operation: "create", creates: ["AgentCore Harness 1개", "IAM 역할 1개"] },
    { key: "executor", name: "example-env-executor", operation: "create", creates: ["Lambda 2개", "DynamoDB 테이블 1개 (승인 기록)", "IAM 역할 2개"] },
    { key: "workflow", name: "example-env-workflow", operation: "create",
      creates: ["Step Functions 상태 머신 1개", "DynamoDB 테이블 1개 (조사 이력)", "Lambda 6개", "SNS 토픽 1개", "EventBridge 규칙 1개 (꺼짐)"] },
  ],
  databases: [
    { engine: "postgresql", identifier: "example-db-postgresql-cluster", port: 5432, accounts: ["example_env_ro", "example_env_act"],
      grants: ["example_env_ro: pg_monitor, pg_read_all_stats", "example_env_act: pg_signal_backend, pg_maintain"] },
    { engine: "mysql", identifier: "example-db-mysql-cluster", port: 3306, accounts: ["example_env_ro", "example_env_act"],
      grants: ["example_env_ro: SELECT, PROCESS", "example_env_act: CONNECTION_ADMIN"] },
    { engine: "sqlserver", identifier: "example-db-sqlserver", port: 1433, accounts: ["example_env_ro", "example_env_act"],
      grants: ["example_env_ro: VIEW SERVER STATE", "example_env_act: ALTER ANY CONNECTION"] },
  ],
  master_secrets: [
    { engine: "postgresql", name: "example-db/postgresql/master", typed: false },
    { engine: "mysql", name: "example-db/mysql/master", typed: false },
    { engine: "sqlserver", name: "legacy/sqlserver-admin", typed: true },
  ],
  extra_targets: ["example-db-valkey-cluster"],
  network: { vpc_id: VPC, vpc_cidr: "100.64.0.0/16", subnet_ids: ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"] },
  metrics: { amp_workspace: { id: "ws-0a1b2c3d-example", alias: "example-db-amp" }, label_mode: "cluster_endpoint", redis_job: "redis" },
  approval: { cognito_group: "dbops-approver", iam_roles: [], iam_path_closed: true },
  alarm_trigger: "DISABLED", notify_email: null, harness_name: "example_env",
  model: "고정 템플릿의 기본 모델", appsignals: { mcp_stack: false, preserved_environment: null },
  app_services: { mode: null, environment: null, namespace: null, services: [] },
  parameters: {
    bootstrap: { ENV_NAME: ENV, INFRA_PREFIX: PREFIX, VPC_CIDR: "100.64.0.0/16", READONLY_USERNAME: "example_env_ro",
      ACTION_USERNAME: "example_env_act", RUN_VERSION: "1", POSTGRESQL_MASTER_SECRET_ARN: "example-db/postgresql/master" },
    gateway: { ENV_NAME: ENV, INFRA_PREFIX: PREFIX, AMP_WORKSPACE_ID: "ws-0a1b2c3d-example" },
    harness: { ENV_NAME: ENV, INFRA_PREFIX: PREFIX, HARNESS_NAME: "example_env" },
    executor: { ENV_NAME: ENV, INFRA_PREFIX: PREFIX },
    workflow: { ENV_NAME: ENV, INFRA_PREFIX: PREFIX, ALARM_TRIGGER_STATE: "DISABLED", AMP_LABEL_MODE: "cluster_endpoint", REDIS_JOB: "redis",
      COGNITO_APPROVER_GROUP: "dbops-approver" },
  },
  base_exports: { published: false, names: ["example-db-VpcId", "example-db-PrivateSubnets"] },
  notes: ["부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: `legacy/sqlserver-admin`",
    "마스터 시크릿의 값은 콘솔이 읽지 않습니다. 부트스트랩 Lambda 만 VPC 안에서 읽습니다."],
  retained_on_removal: ["S3 버킷 (조사 리포트·코드)", "DB 계정 example_env_ro, example_env_act"],
  confirm_text: ENV,
};
// 다시 실행하는 배포: 일부 스택은 지금 상태가 있고, 게시 방식이면 콘솔이 Export 를 게시한다
export const planRerun = {
  digest: "3c5d".padEnd(64, "0"), blocking: false, checks: checksOk,
  plan: { ...plan, operation: "update", infra_mode: "published",
    stacks: plan.stacks.map((s, i) => (i === 0 ? { ...s, operation: "update", status: "CREATE_COMPLETE" }
      : i === 2 ? { ...s, operation: "recreate", status: "ROLLBACK_COMPLETE" } : s)),
    base_exports: { published: true, names: ["example-db-VpcId", "example-db-PrivateSubnets", "example-db-postgresql-cluster-endpoint"] },
    notes: ["다시 실행하면 빌드한 패키지가 달라진 Lambda 의 코드가 바뀔 수 있습니다."] },
};
export const planOk = { digest: DIGEST, blocking: false, checks: checksOk, plan };
export const planBlocked = { digest: DIGEST, blocking: true, checks: checksBlocked, plan };

export const removalPlan = {
  digest: "7a1e".padEnd(64, "0"), blocking: false,
  checks: [
    { id: "R01", severity: "ok", title: "스택 소유", detail: "여섯 스택 모두 이 콘솔이 배포했습니다.", field: null },
    { id: "R06", severity: "ok", title: "알람 자동 시작", detail: "example-env-alarm-to-incident 규칙이 꺼져 있습니다.", field: null },
  ],
  plan: {
    action: "remove", env_name: ENV, infra_prefix: PREFIX, infra_mode: "existing",
    stacks: [
      { key: "workflow", name: "example-env-workflow", operation: "delete", status: "UPDATE_COMPLETE" },
      { key: "executor", name: "example-env-executor", operation: "delete" },
      { key: "harness", name: "example-env-harness", operation: "skip", status: null },
      { key: "gateway", name: "example-env-gateway", operation: "delete" },
      { key: "bootstrap", name: "example-env-bootstrap", operation: "delete" },
      { key: "deployer", name: "example-env-ai-deployer", operation: "delete" },
    ],
    deletes: ["조사 이력 (Journal 테이블과 기록)", "승인 기록 (Approval 테이블)", "에이전트 계정 시크릿 5개 (복구 기간 없이 삭제)",
      "알림 토픽과 알람 규칙"],
    retained: { ...retained, notes: ["S3 버킷은 모든 객체 버전과 함께 남습니다. 비우고 지우는 것은 직접 해야 합니다."] },
    notes: ["기존 인프라의 기반 스택과 Export 는 건드리지 않습니다."],
    confirm_text: `delete ${ENV}`,
  },
};
export const removalPlanBlocked = {
  ...removalPlan, blocking: true,
  checks: [{ id: "R06", severity: "error", title: "알람 자동 시작",
    detail: "example-env-alarm-to-incident 규칙이 켜져 있습니다. 알람 자동 시작을 끄고 다시 배포한 뒤 제거하세요.", field: "alarm_trigger" },
  ...removalPlan.checks.slice(0, 1)],
};

// ───────────────────────── 작업 (명세 4.6, 13.6) ─────────────────────────

const STEP = (id, title, status, extra = {}) => ({ id, title, status, started: "", ended: "", detail: "", stack: null, events: [], ...extra });
export const resultFailed = {
  schema: 1, request_id: "0123456789abcdef0123456789abcdef", action: "deploy", status: "failed",
  summary: "진단 도구 · Gateway (gateway) 단계에서 실패했습니다.", failed_step: "gateway",
  started: "2026-11-18T03:15:02Z", ended: "2026-11-18T03:27:05Z",
  steps: [
    STEP("guard", "사전 확인", "succeeded"),
    STEP("deployer", "배포 전용 역할 · 기반 Export (ai-deployer)", "succeeded",
      { stack: { name: "example-env-ai-deployer", stack_id: "stack-id-deployer", status: "CREATE_COMPLETE" } }),
    STEP("workspace", "작업 공간 · 빌드 환경", "succeeded"),
    STEP("bootstrap", "기반 스택 (bootstrap)", "succeeded",
      { stack: { name: "example-env-bootstrap", stack_id: "stack-id-bootstrap", status: "UPDATE_COMPLETE" } }),
    STEP("gateway", "진단 도구 · Gateway (gateway)", "failed", { detail: "exit 255",
      stack: { name: "example-env-gateway", stack_id: "stack-id-gateway", status: "ROLLBACK_COMPLETE" },
      events: [{ logical_id: "DiagFunction", type: "AWS::Lambda::Function", status: "CREATE_FAILED",
        reason: "Resource handler returned message: the function could not be created" }] }),
    STEP("harness", "에이전트 Harness (harness)", "skipped"),
    STEP("executor", "조치 실행기 (executor)", "skipped"),
    STEP("workflow", "인시던트 워크플로 (workflow)", "skipped"),
    STEP("verify", "배포 확인", "skipped"),
  ],
  retained_buckets: [], retained: null,
};

export const jobRunning = {
  id: JOB_ID, kind: "ai-deploy", title: "AI 스택 배포", status: "running", step: "[4/9] 기반 스택 (bootstrap)",
  started: "2026-11-18T03:15:02Z", ended: null, exit_code: null, by: "cognito:operator@example.com#0a1b2c3d",
  result: { ...resultFailed, status: "running", summary: "", failed_step: null, ended: null,
    steps: resultFailed.steps.map((s, i) => (i < 3 ? s : i === 3 ? { ...s, status: "running", stack: null } : { ...s, status: "pending", events: [], stack: null, detail: "" })) },
};
export const jobFailed = {
  id: JOB_ID, kind: "ai-deploy", title: "AI 스택 배포", status: "failed", step: "[5/9] 진단 도구 · Gateway (gateway)",
  started: "2026-11-18T03:15:02Z", ended: "2026-11-18T03:27:05Z", exit_code: 1, by: "cognito:operator@example.com#0a1b2c3d",
  result: resultFailed,
};
export const jobRemoved = {
  id: REMOVE_JOB_ID, kind: "ai-remove", title: "AI 스택 제거", status: "succeeded", step: "[9/9] 남은 리소스 정리 안내",
  started: "2026-11-18T05:10:00Z", ended: "2026-11-18T05:31:44Z", exit_code: 0, by: "cognito:operator@example.com#0a1b2c3d",
  result: { schema: 1, request_id: "fedcba9876543210fedcba9876543210", action: "remove", status: "succeeded",
    summary: "AI 스택을 제거했습니다.", failed_step: null, started: "2026-11-18T05:10:00Z", ended: "2026-11-18T05:31:44Z",
    steps: [STEP("guard", "사전 확인", "succeeded"), STEP("finalize", "남은 리소스 정리 안내", "succeeded")],
    retained_buckets: [], retained },
};
export const jobs = { jobs: [jobRemoved, jobFailed].map(({ result, ...record }) => record) };
export const logChunk = { text: "[03:15:02] ▶ [1/9] 사전 확인\n[03:15:04] ✔ 사전 확인\n", next: 58 };

// ───────────────────────── 모니터링 대상 방식 + 같은 엔진의 DB 더 추가 ─────────────────────────
// 이 콘솔이 모니터링하는 DB 가 조사 대상이고, 같은 엔진의 DB 가 둘 이상 있다. 읽기 복제본과 SQL Server 는 조치할 수 없다
const TARGET = (id, engine, kind, extra = {}) => ({ id, name: id, engine, kind, role: "writer", engine_version: null, direct_sql: true,
  actions_possible: true, warnings: [], sources: ["installer"], grade: null, ...extra });
const DB_ROW = (identifier, engine_version, port) => ({ identifier, kind: "rds_instance", engine_version, status: "available", port,
  vpc_id: VPC, eligible: true, reason: "" });
export const inventoryMonitoring = {
  ...inventory,
  databases: {
    postgresql: [inventory.databases.postgresql[0], DB_ROW("example-shop-pg", "17.12", 5432)],
    mysql: [inventory.databases.mysql[0], DB_ROW("example-shop-mysql", "8.0.46", 3306), DB_ROW("example-shop-mysql-replica", "8.0.46", 3306)],
    sqlserver: inventory.databases.sqlserver,
  },
  master_secret_candidates: {
    postgresql: inventory.master_secret_candidates.postgresql,          // RDS 가 관리하는 시크릿(엔진마다 고른 DB 의 것) + 이름 규칙 후보
    mysql: [{ name: "example-db/mysql/master", source: "named", kms: "default" }, { name: "example-shop/mysql/master", source: "named", kms: "default" }],
    sqlserver: inventory.master_secret_candidates.sqlserver,
  },
  monitoring: { status: "ok", reason: null, usable: true, vpc_id: VPC, subnet_ids: ["subnet-0aaa1111bbbb2222c"], excluded: [],
    targets: [
      TARGET("example-db-postgresql-cluster", "postgresql", "aurora_cluster"),
      TARGET("example-shop-pg", "postgresql", "rds_instance"),
      TARGET("example-db-mysql-cluster", "mysql", "aurora_cluster"),
      TARGET("example-shop-mysql", "mysql", "rds_instance"),
      TARGET("example-shop-mysql-replica", "mysql", "rds_instance", { role: "replica", actions_possible: false }),
      TARGET("example-db-sqlserver", "sqlserver", "rds_instance", { actions_possible: false }),
    ] },
};
export const draftMonitoring = {
  ...draft, target_source: "monitoring", engines: { postgresql: true, mysql: true, sqlserver: false },
  databases: { postgresql: "example-db-postgresql-cluster", mysql: "example-db-mysql-cluster", sqlserver: "" },
  master_secrets: { postgresql: "example-db/postgresql/master", mysql: "example-db/mysql/master", sqlserver: "" },
  infra_mode: "published", infra_prefix: "", more_action_dbs: { databases: [], master_secrets: [] },
};
// 같은 엔진의 DB 둘을 더 고른 초안: 하나는 후보에서 고른 시크릿, 하나는 직접 입력한 시크릿
export const draftMoreActionDbs = { ...draftMonitoring,
  more_action_dbs: { databases: ["example-shop-mysql", "example-shop-pg"], master_secrets: ["example-shop/mysql/master", "legacy/shop-pg-admin"] } };
export const derivedMonitoring = { ...derived, infra_mode: "published", infra_prefix: "", amp_forced: false };
const SHOP_GRANTS = {
  postgresql: ["example_env_ro: pg_monitor, pg_read_all_stats", "example_env_act: pg_signal_backend, pg_maintain"],
  mysql: ["example_env_ro: SELECT, PROCESS", "example_env_act: CONNECTION_ADMIN"],
};
export const planMoreActionDbs = {
  ...plan, infra_mode: "published", target_source: "monitoring", targets: inventoryMonitoring.monitoring.targets, targets_excluded: [],
  stacks: plan.stacks.map((s) => (s.key === "bootstrap"
    ? { ...s, creates: [...s.creates, "추가로 고른 DB 의 에이전트 계정 시크릿 4개 (부트스트랩 Lambda 가 만들고, AI 스택을 제거할 때 지웁니다)"] } : s)),
  databases: [...plan.databases.slice(0, 2),
    { engine: "mysql", identifier: "example-shop-mysql", port: 3306, accounts: ["example_env_ro", "example_env_act"], grants: SHOP_GRANTS.mysql, extra: true },
    { engine: "postgresql", identifier: "example-shop-pg", port: 5432, accounts: ["example_env_ro", "example_env_act"], grants: SHOP_GRANTS.postgresql,
      extra: true }],
  master_secrets: [...plan.master_secrets.slice(0, 2),
    { engine: "mysql", name: "example-shop/mysql/master", typed: false, identifier: "example-shop-mysql" },
    { engine: "postgresql", name: "legacy/shop-pg-admin", typed: true, identifier: "example-shop-pg" }],
  extra_targets: [],
  notes: ["같은 엔진의 DB 2개에도 조치 계정을 만듭니다. 그 DB 의 계정 시크릿(example-env/db/<DB 식별자>/readonly · action)은 부트스트랩 Lambda 가 만듭니다."],
};
