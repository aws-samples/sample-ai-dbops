"""AI 스택 배포(aideploy): 여러 모듈이 함께 쓰는 이름·상수·소유 판정.

표준 라이브러리만 쓴다. 이 파일의 값은 고정된 배포 스크립트·템플릿(ai-agent/{bootstrap,gateway,
harness-project,executor,workflow,appsignals-mcp})이 쓰는 이름과 같아야 한다 (tests/test_aideploy_contract.py 가 대조한다).
"""
from __future__ import annotations

import re

SCHEMA = 1

# ── 스택 ──
STACK_KEYS = ("bootstrap", "gateway", "harness", "executor", "workflow")     # 배포 순서
DEPLOYER_KEY = "deployer"
# 서비스 조사 옵션을 켠 배포만 가지는 스택. 이 콘솔이 만든 것(배포 전용 역할 + 기록)만 바꾸거나 지운다.
# 워크스테이션에서 만든 같은 이름의 스택은 지금처럼 읽기만 한다.
APPSIGNALS_KEY = "appsignals_mcp"
MANAGED_KEYS = (DEPLOYER_KEY, *STACK_KEYS)                                   # 배포마다 반드시 있는 여섯
OPTIONAL_KEYS = (APPSIGNALS_KEY,)
TRACKED_KEYS = (*MANAGED_KEYS, *OPTIONAL_KEYS)                               # 기록(stack_ids·started)과 소유 판정의 대상
STACK_SUFFIX = {
    "deployer": "ai-deployer", "bootstrap": "bootstrap", "gateway": "gateway", "harness": "harness",
    "executor": "executor", "workflow": "workflow", "appsignals_mcp": "appsignals-mcp",
}
SCRIPTS = {
    "bootstrap": "ai-agent/bootstrap/deploy.sh", "gateway": "ai-agent/gateway/deploy.sh",
    "harness": "ai-agent/harness-project/deploy.sh", "executor": "ai-agent/executor/deploy.sh",
    "workflow": "ai-agent/workflow/deploy.sh",
    APPSIGNALS_KEY: "ai-agent/appsignals-mcp/deploy-console.sh",
}
STEP_TITLES = {
    "guard": "사전 확인", "deployer": "배포 전용 역할 · 기반 Export (ai-deployer)", "workspace": "작업 공간 · 빌드 환경",
    "bootstrap": "기반 스택 (bootstrap)", "gateway": "진단 도구 · Gateway (gateway)", "harness": "에이전트 Harness (harness)",
    "executor": "조치 실행기 (executor)", "workflow": "인시던트 워크플로 (workflow)", "verify": "배포 확인",
    "claim": "작업 표시", "finalize": "남은 리소스 정리 안내",
    APPSIGNALS_KEY: "서비스 조사 도구 (appsignals-mcp)",
}
DEPLOY_STEPS = ("guard", "deployer", "workspace", *STACK_KEYS, "verify")
REMOVE_STEPS = ("guard", "claim", "workflow", "executor", "harness", "gateway", "bootstrap", "deployer", "finalize")
# 서비스 조사 도구 스택을 다루는 작업에서 그 단계가 들어가는 자리.
#   deploy  workflow 앞: 도구가 Gateway 에 붙은 뒤에 워크플로에 애플리케이션 분기를 넣는다
#   remove  workflow 뒤: 분기를 뺀 워크플로가 배포된 뒤에 도구를 지운다 (제거 작업에서는 맨 먼저: Export 를 가져가는 쪽)
OPTIONAL_MODES = ("deploy", "remove")


def deploy_steps(optional_mode: str | None = None) -> tuple:
    """배포 작업의 단계 id. optional_mode: None(서비스 조사 도구를 다루지 않음) | "deploy" | "remove"."""
    if optional_mode is None:
        return DEPLOY_STEPS
    if optional_mode not in OPTIONAL_MODES:
        raise ValueError("unknown optional step mode")
    stacks = list(STACK_KEYS)
    at = stacks.index("workflow") + (0 if optional_mode == "deploy" else 1)
    stacks.insert(at, APPSIGNALS_KEY)
    return ("guard", "deployer", "workspace", *stacks, "verify")


def remove_steps(with_optional: bool = False) -> tuple:
    """제거 작업의 단계 id. 서비스 조사 도구 스택이 이 배포의 것이면 맨 먼저 지운다."""
    if not with_optional:
        return REMOVE_STEPS
    return (*REMOVE_STEPS[:2], APPSIGNALS_KEY, *REMOVE_STEPS[2:])
JOB_KINDS = {"deploy": "ai-deploy", "remove": "ai-remove"}
WEB_PROFILE = "dbops-ai-deploy"

# 작업용 사본에 복사하는 고정 소스 (릴리스 루트 기준)
COPY_DIRS = ("ai-agent/bootstrap", "ai-agent/gateway", "ai-agent/harness-project", "ai-agent/executor",
             "ai-agent/workflow", "ai-agent/tools", "ai-agent/security", "ai-agent/policy", "ai-agent/config",
             "ai-agent/promql", "ai-agent/appsignals-mcp")
COPY_FILES = ("ai-agent/deploy-common.sh", "custom-metrics/monitoring-config.yaml")
COPY_SKIP_DIRS = ("build", ".venv", "__pycache__", "tests", "node_modules")

# ── <ENV>-ai-deployer 스택 ──
TAG_MANAGED_BY = "dbops:managed-by"
TAG_CONSOLE_ENV = "dbops:console-env"
TAG_DEPLOYMENT_ID = "dbops:deployment-id"
MANAGED_BY = "ai-deployer"
FIXED_TAGS = {"Project": "ai-dbops-workshop", "Component": "dbops-agent-deployer"}
OUT_ROLE_ARN = "StackOperationRoleArn"
OUT_INFRA_PREFIX = "InfraPrefix"
OUT_INFRA_MODE = "InfraMode"
OUT_DEPLOYMENT_ID = "DeploymentId"
# 아래 두 값은 자격 증명이 아니라 CloudFormation 파라미터 이름과 태그 키다.
_JOB_PARAM_NAME = "JobToken"
_JOB_TAG_KEY = "dbops:job-token"
PARAM_JOB_TOKEN = _JOB_PARAM_NAME
TAG_JOB_TOKEN = _JOB_TAG_KEY          # StackOperationRole 의 리소스 태그 (값 = JobToken 파라미터)
INFRA_MODES = ("existing", "published")
NETWORK_EXPORT_SUFFIXES = ("-VpcId", "-PrivateSubnets")
ENDPOINT_EXPORT_SUFFIX = {"postgresql": "-postgresql-cluster-endpoint", "mysql": "-mysql-cluster-endpoint",
                          "sqlserver": "-sqlserver-endpoint"}
# 세 엔진을 모두 쓸 때의 기반 Export (고정 템플릿이 가져올 수 있는 이름 전부). 쓰는 엔진만의 목록은 base_export_suffixes()
BASE_EXPORT_SUFFIXES = (*NETWORK_EXPORT_SUFFIXES, "-postgresql-cluster-endpoint", "-mysql-cluster-endpoint",
                        "-sqlserver-endpoint")
VERIFY_EXPORT_SUFFIXES = ("-StateMachineArn", "-JournalTable", "-ApprovalTable", "-ApprovalFunctionName",
                          "-ArtifactsBucket")

ENGINES = ("postgresql", "mysql", "sqlserver")


#: 고정 템플릿(bootstrap · gateway · executor)이 엔진을 켜고 끄는 파라미터. "false" 가 아니면 켜진 것이다
#: (엔진을 고르기 전에 만든 스택에는 이 파라미터가 없고, 그 스택은 세 엔진을 쓴다)
ENABLE_PARAMETER = {"postgresql": "EnablePostgreSQL", "mysql": "EnableMySQL", "sqlserver": "EnableSQLServer"}


def enabled_engines(draft) -> tuple:
    """초안·기록의 입력이 쓰기로 한 엔진 (ENGINES 순서). engines 항목이 없는 예전 초안과 기록은 세 엔진 모두다."""
    flags = draft.get("engines") if isinstance(draft, dict) else None
    if not isinstance(flags, dict):
        return tuple(ENGINES)
    return tuple(engine for engine in ENGINES if flags.get(engine, True) is not False)


def base_export_suffixes(engines=None) -> tuple:
    """이 배포가 쓰는 기반 Export 의 접미사: 네트워크 둘과 쓰는 엔진의 endpoint. engines 를 주지 않으면 세 엔진 모두다.

    쓰지 않는 엔진의 endpoint Export 는 만들지도 가져오지도 않는다 (기반 스택이 그 엔진의 시크릿을 만들지 않는다).
    """
    chosen = ENGINES if engines is None else [engine for engine in ENGINES if engine in engines]
    return (*NETWORK_EXPORT_SUFFIXES, *(ENDPOINT_EXPORT_SUFFIX[engine] for engine in chosen))


ENGINE_PORTS = {"postgresql": 5432, "mysql": 3306, "sqlserver": 1433}
POSTGRESQL_MIN_MAJOR = 17          # bootstrap.py 가 pg_maintain 을 필수로 부여한다 (PostgreSQL 17 부터 있다)

# ── 식별자와 값 ──
ENV_NAME_RE = re.compile(r"[a-z0-9-]{1,24}", re.ASCII)
JOB_ID_RE = re.compile(r"[0-9TZ]{16}-[0-9a-f]{6}", re.ASCII)       # 작업 id 와 배포 id
REQUEST_ID_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)
# 스크립트 환경 변수와 스택 파라미터로 넘어가는 모든 값. 공백·따옴표·$·백틱·세미콜론이 없다.
# '!' 는 RDS 가 관리하는 마스터 시크릿 이름(rds!cluster-…, rds!db-…) 때문에 허용한다.
VALUE_RE = re.compile(r"[A-Za-z0-9_.:/@+=,!-]{0,1024}", re.ASCII)
ROLE_NAME_RE = re.compile(r"[A-Za-z0-9+=.@_-]{1,64}", re.ASCII)   # 쉼표 없음: 승인자 접두사 목록이 쉼표로 나뉜다
DB_USER_RE = re.compile(r"[a-z][a-z0-9_]{1,31}", re.ASCII)
EMAIL_RE = re.compile(r"[A-Za-z0-9._+-]{1,64}@[A-Za-z0-9.-]{1,180}\.[A-Za-z]{2,24}", re.ASCII)
SECRET_NAME_RE = re.compile(r"[A-Za-z0-9/_+=.@!-]{1,512}", re.ASCII)
# 마스터 시크릿으로 고를 수 없는 이름: 에이전트 계정 시크릿(다른 환경 것 포함), CloudFront 원본 인증 시크릿
SECRET_DENY_RES = (
    re.compile(r"(?:.*/)?(?:postgresql|mysql|sqlserver|valkey)/(?:readonly|action)", re.ASCII),
    re.compile(r"(?:.*/)?db/[A-Za-z][A-Za-z0-9-]{0,62}/(?:readonly|action)", re.ASCII),      # DB 마다 만든 에이전트 계정 시크릿
    re.compile(r"OriginSecret-.*", re.ASCII),
)

# 조사 대상을 정하는 곳 (TARGET_SOURCE). prefix: 접두사로 찾는다 (예전 동작, 변수를 넘기지 않는다).
# monitoring: 콘솔이 모니터링 대상으로 만든 목록을 Lambda 가 실행 중에 읽는다.
TARGET_SOURCES = ("prefix", "monitoring")
TARGET_SOURCE_MONITORING = "monitoring"
NO_ENGINES = "none"                 # DB_ENGINES 의 값: 에이전트 계정을 만들 엔진이 없다 (monitoring 에서만)
# ACTION_TARGETS 의 한 항목: <엔진>:<종류>:<식별자> (쉼표로 잇는다). 에이전트 계정을 만든 DB 다
ACTION_TARGET_RE = re.compile(r"(postgresql|mysql|sqlserver):(aurora_cluster|rds_instance):[A-Za-z][A-Za-z0-9-]{0,62}", re.ASCII)
# 같은 엔진의 DB 를 더 조치 대상으로 쓸 때 (monitoring 에서만). 그 DB 의 계정 시크릿(<ENV>/db/<식별자>/readonly · action)은
# 기반 스택의 부트스트랩 Lambda 가 만들고 지운다. ACTION_TARGETS 에서는 엔진마다 첫 항목이 엔진 단위 시크릿을 쓰는 DB 이고,
# 같은 엔진의 그 뒤 항목이 추가 대상이다.
#   EXTRA_ACTION_TARGETS      <엔진>!<종류>!<식별자>!<주소>!<포트> 를 쉼표로 이은 목록 (bootstrap 단계)
#   EXTRA_MASTER_SECRET_ARNS  같은 순서의 마스터 시크릿 ARN (bootstrap 단계)
#   EXTRA_RETIRED_TARGETS     이 배포에서 전에 추가 대상이었다가 빠진 DB 의 식별자 (bootstrap 단계). 그 DB 의 계정 시크릿은
#                             남겨 두었다가 (다시 더하면 같은 계정을 그대로 쓴다) 스택을 지울 때 지운다
EXTRA_ACTION_ENGINES = ("postgresql", "mysql")
MAX_EXTRA_ACTION_TARGETS = 4            # 두 변수가 VALUE_RE 의 1024자 안에 들어가는 수
EXTRA_ACTION_TARGET_RE = re.compile(r"(postgresql|mysql)!(aurora_cluster|rds_instance)!([A-Za-z][A-Za-z0-9-]{0,62})"
                                    r"!([a-z0-9][a-z0-9.-]{0,252})!([0-9]{1,5})", re.ASCII)
COMMON_STEP_ENV = ("ENV_NAME", "INFRA_PREFIX")
STEP_ENV = {
    "bootstrap": ("VPC_CIDR", "DB_ENGINES", "POSTGRESQL_MASTER_SECRET_ARN", "MYSQL_MASTER_SECRET_ARN",
                  "SQLSERVER_MASTER_SECRET_ARN", "READONLY_USERNAME", "ACTION_USERNAME", "RUN_VERSION", "MASTER_USERNAME",
                  "TARGET_SOURCE", "EXTRA_ACTION_TARGETS", "EXTRA_MASTER_SECRET_ARNS", "EXTRA_RETIRED_TARGETS"),
    "gateway": ("AMP_WORKSPACE_ID", "TARGET_SOURCE", "ACTION_TARGETS", "MONITORING_SECRET_ARNS"),
    "harness": ("HARNESS_NAME",),
    "executor": ("TARGET_SOURCE", "ACTION_TARGETS"),
    "workflow": ("ALARM_TRIGGER_STATE", "ALLOWED_APPROVER_PREFIXES", "AMP_LABEL_MODE", "REDIS_JOB",
                 "COGNITO_USER_POOL_ID", "COGNITO_CLIENT_ID", "COGNITO_APPROVER_GROUP", "NOTIFY_EMAIL",
                 "APP_SIGNALS_ENVIRONMENT", "TARGET_SOURCE", "ACTION_TARGETS"),
    # 서비스 조사 도구: 허용 환경 하나와, 점검에 쓸 서비스 이름 (쉼표로 이은 목록)
    APPSIGNALS_KEY: ("APP_SIGNALS_ENVIRONMENT", "APP_SIGNALS_SERVICES"),
}
# 조사 대상 서비스 이름. 대상 ID 가 svc-<이름> 이고 워크플로가 받는 대상 ID 는 영문·숫자·하이픈 63자까지다
# (workflow/build.py 의 TARGET_ID_RE). 점이나 밑줄이 든 이름의 서비스는 조사 대상으로 고를 수 없다
SERVICE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,58}", re.ASCII)
SERVICE_TARGET_PREFIX = "svc-"
APP_SERVICES_FILE = "ai-agent/workflow/app_services.json"      # 워크플로 빌드가 읽는 서비스 목록 (작업 사본 안)
APP_ENVIRONMENT_RE = re.compile(r"eks:[A-Za-z0-9_-]{1,100}/[a-z0-9-]{1,63}", re.ASCII)
MAX_APP_SERVICES = 20

# ── 스택 상태 ──
COMPLETE = frozenset({"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "IMPORT_COMPLETE",
                      "IMPORT_ROLLBACK_COMPLETE"})
RECREATE = frozenset({"ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "DELETE_FAILED", "REVIEW_IN_PROGRESS", "CREATE_FAILED"})
REVIEW = "REVIEW_IN_PROGRESS"
GONE = "DELETE_COMPLETE"

OWNED, UNCLAIMED, EXTERNAL, ABSENT = "owned", "unclaimed", "external", "absent"


def stack_name(env_name: str, key: str) -> str:
    return f"{env_name}-{STACK_SUFFIX[key]}"


def secret_name_allowed(name: str, env_name: str) -> bool:
    """마스터 시크릿 이름으로 받아도 되는지 (모양 + 금지 목록). 후보 목록에 있는지는 따로 본다."""
    if not isinstance(name, str) or not SECRET_NAME_RE.fullmatch(name):
        return False
    if name.startswith(env_name + "/"):
        return False
    return not any(rx.fullmatch(name) for rx in SECRET_DENY_RES)


def status_group(status: str | None) -> str:
    """→ "absent" | "in_progress" | "complete" | "recreate" | "manual"."""
    if not status or status == GONE:
        return "absent"
    if status in RECREATE:
        return "recreate"
    if status.endswith("_IN_PROGRESS"):
        return "in_progress"
    if status in COMPLETE:
        return "complete"
    return "manual"            # UPDATE_ROLLBACK_FAILED, UPDATE_FAILED, 모르는 상태: 사람이 먼저 고친다


def rolling_back(status: str | None) -> bool:
    """실패한 스택 작업을 CloudFormation 이 되돌리는 중인지.

    ROLLBACK_IN_PROGRESS · UPDATE_ROLLBACK_IN_PROGRESS, 그리고 되돌린 뒤 새로 만든 리소스를 지우는
    UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS. 기반 스택은 Lambda 없이 먼저 만들고 업데이트로 Lambda 와 계정 생성을
    더하므로, 첫 배포의 계정 생성 실패는 업데이트의 되돌리기다: UPDATE_ROLLBACK_IN_PROGRESS 는 몇 초 만에 지나가고
    VPC 안의 Lambda 를 지우는 20분은 CLEANUP 상태로 보낸다 (2026-12-04 의 스택 이벤트).
    """
    return bool(status) and (status.endswith("ROLLBACK_IN_PROGRESS") or status == "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS")


def deployer_proof(deployer: dict | None, env_name: str) -> bool:
    """<ENV>-ai-deployer 스택이 이 기능으로 만든 것이라는 AWS 쪽 증거 (스택 태그)."""
    if not deployer or status_group(deployer.get("status")) == "absent":
        return False
    tags = deployer.get("tags") or {}
    return tags.get(TAG_MANAGED_BY) == MANAGED_BY and tags.get(TAG_CONSOLE_ENV) == env_name


def token_known(deployer: dict | None, record: dict | None) -> bool:
    """배포 스택의 JobToken 이 이 콘솔이 낸 요청 id 인지. 스택이나 토큰이 아직 없으면 참."""
    if not deployer or status_group(deployer.get("status")) == "absent":
        return True
    token = (deployer.get("parameters") or {}).get(PARAM_JOB_TOKEN) or ""
    if not token:
        return True
    return bool(record) and token in (record.get("tokens") or [])


def _recorded(record: dict | None, key: str, stack_id: str | None) -> bool:
    """이 콘솔의 기록이 바로 이 스택(같은 id, 또는 만들기 시작했고 id 를 아직 못 적은 것)을 가리키는지."""
    if not record:
        return False
    known = (record.get("stack_ids") or {}).get(key)
    if known:
        return known == stack_id
    return key in (record.get("started") or [])


def ownership(key: str, stack: dict | None, deployer: dict | None, env_name: str, record: dict | None) -> str:
    """스택 하나의 소유 판정.

    owned     AWS 쪽 증거가 있고 이 콘솔의 기록과도 맞는다 → 배포·제거 대상
    unclaimed AWS 쪽 증거는 있지만 이 콘솔의 기록이 없거나 다르다 → "가져오기" 전에는 읽기 전용
    external  이 기능으로 만든 증거가 없다 → 절대 바꾸거나 지우지 않는다
    absent    없다
    """
    if key not in TRACKED_KEYS:
        raise ValueError(f"not a managed stack key: {key}")
    if not stack or status_group(stack.get("status")) == "absent":
        return ABSENT
    stack_id = stack.get("stack_id")
    if key == DEPLOYER_KEY:
        if not deployer_proof(stack, env_name):
            return EXTERNAL
        return OWNED if _recorded(record, key, stack_id) and token_known(stack, record) else UNCLAIMED
    if stack.get("status") == REVIEW:
        # 변경 세트만 만들어진 스택은 역할이 보이지 않는다: 이 콘솔이 만들기 시작했다는 기록만이 근거다
        return OWNED if _recorded(record, key, stack_id) else EXTERNAL
    role = ((deployer or {}).get("outputs") or {}).get(OUT_ROLE_ARN)
    if not deployer_proof(deployer, env_name) or not role or stack.get("role_arn") != role:
        return EXTERNAL
    if _recorded(record, key, stack_id) and _recorded(record, DEPLOYER_KEY, deployer.get("stack_id")) \
            and token_known(deployer, record):
        return OWNED
    return UNCLAIMED


def owners(stacks: dict, env_name: str, record: dict | None) -> dict:
    """{key: StackInfo|None} → {key: 소유 판정} (반드시 있는 여섯 스택)."""
    deployer = stacks.get(DEPLOYER_KEY)
    return {key: ownership(key, stacks.get(key), deployer, env_name, record) for key in MANAGED_KEYS}


def optional_owner(stacks: dict, env_name: str, record: dict | None, key: str = APPSIGNALS_KEY) -> str:
    """서비스 조사 도구 스택의 소유 판정. external = 워크스테이션에서 만든 스택 (읽기만 한다)."""
    return ownership(key, stacks.get(key), stacks.get(DEPLOYER_KEY), env_name, record)
