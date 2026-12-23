"""AI 스택 배포(aideploy): 미리 보기 계획, 계획 지문, 작업 요청 파일, 배포 기록의 모양.

순수 함수만 있다 (표준 라이브러리, 파일·AWS 호출 없음). 요청을 돌려주기 전에 스크립트 변수·스택 파라미터·태그를
contract.STEP_ENV / contract.VALUE_RE 로 확인하고 벗어나면 ValueError 를 던진다: 기록이나 요청 파일이 쓰이기 전이다.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re

from . import contract as c
from . import model

DEPLOYER_TEMPLATE = "ai-agent/console/aideploy/deployer-stack.yaml"
# harness: VPC 엔드포인트를 만들고 (몇 분), 지울 때는 Harness 의 네트워크 인터페이스가 풀린 뒤에야 보안 그룹이 지워진다
STEP_TIMEOUTS = {"bootstrap": 1800, "gateway": 1500, "harness": 1500, "executor": 1200, "workflow": 1500,
                 c.APPSIGNALS_KEY: 1800}
REMOVE_TIMEOUTS = {"workflow": 1200, "executor": 1500, "harness": 1800, "gateway": 1800, "bootstrap": 2700,
                   "deployer": 600, c.APPSIGNALS_KEY: 1200}
REMOVE_ORDER = tuple(step for step in c.REMOVE_STEPS if step in c.MANAGED_KEYS)
MODEL_NOTE = "고정 템플릿의 기본 모델"

# 고정 템플릿 다섯 개가 만드는 리소스 종류와 개수 (tests/test_aideploy_plan.py 가 템플릿과 대조한다).
# bootstrap 의 시크릿 수는 세 엔진을 모두 쓸 때의 값이다. 쓰는 엔진만의 수는 agent_secret_count() 가 센다
STACK_RESOURCES = {
    "bootstrap": {"AWS::S3::Bucket": 1, "AWS::S3::BucketPolicy": 1, "AWS::EC2::SecurityGroup": 1,
                  "AWS::SecretsManager::Secret": 5, "AWS::Lambda::Function": 1, "AWS::IAM::Role": 1,
                  "AWS::Logs::LogGroup": 1, "AWS::KMS::Key": 1, "Custom::DbAgentAccounts": 1},
    "gateway": {"AWS::BedrockAgentCore::Gateway": 1, "AWS::BedrockAgentCore::GatewayTarget": 1,
                "AWS::Lambda::Function": 1, "AWS::IAM::Role": 2, "AWS::Logs::LogGroup": 1},
    "harness": {"AWS::BedrockAgentCore::Harness": 1, "AWS::Lambda::Function": 1, "AWS::IAM::Role": 2,
                "AWS::Logs::LogGroup": 1, "AWS::EC2::SecurityGroup": 2, "AWS::EC2::VPCEndpoint": 4},
    "executor": {"AWS::DynamoDB::Table": 1, "AWS::Lambda::Function": 1, "AWS::IAM::Role": 1,
                 "AWS::Logs::LogGroup": 1, "AWS::KMS::Key": 1},
    "workflow": {"AWS::StepFunctions::StateMachine": 1, "AWS::DynamoDB::Table": 1, "AWS::Lambda::Function": 3,
                 "AWS::IAM::Role": 5, "AWS::Logs::LogGroup": 4, "AWS::Events::Rule": 1, "AWS::SNS::Topic": 1,
                 "AWS::SNS::TopicPolicy": 1, "AWS::SNS::Subscription": 1, "AWS::KMS::Key": 1},
    # 서비스 조사 도구 (ai-agent/appsignals-mcp/template.yaml, Gateway 대상을 켠 상태)
    c.APPSIGNALS_KEY: {"AWS::BedrockAgentCore::Runtime": 1, "AWS::BedrockAgentCore::GatewayTarget": 1,
                       "AWS::IAM::Role": 1, "AWS::IAM::RolePolicy": 1, "AWS::Logs::LogGroup": 1},
}
RESOURCE_LABELS = {
    "AWS::S3::Bucket": "S3 버킷", "AWS::S3::BucketPolicy": "S3 버킷 정책", "AWS::EC2::SecurityGroup": "보안 그룹",
    "AWS::SecretsManager::Secret": "Secrets Manager 시크릿", "AWS::Lambda::Function": "Lambda",
    "AWS::IAM::Role": "IAM 역할", "AWS::Logs::LogGroup": "로그 그룹",
    "AWS::BedrockAgentCore::Gateway": "AgentCore Gateway", "AWS::BedrockAgentCore::GatewayTarget": "Gateway 대상",
    "AWS::BedrockAgentCore::Harness": "AgentCore Harness", "AWS::DynamoDB::Table": "DynamoDB 테이블",
    "AWS::StepFunctions::StateMachine": "Step Functions 상태 머신", "AWS::Events::Rule": "EventBridge 규칙",
    "AWS::SNS::Topic": "SNS 토픽", "AWS::SNS::TopicPolicy": "SNS 토픽 정책", "AWS::SNS::Subscription": "이메일 구독",
    "AWS::BedrockAgentCore::Runtime": "AgentCore Runtime", "AWS::IAM::RolePolicy": "IAM 역할 인라인 정책",
    "AWS::KMS::Key": "KMS 고객 관리형 키", "AWS::EC2::VPCEndpoint": "VPC 엔드포인트",
}
RESOURCE_NOTES = {
    ("bootstrap", "AWS::S3::Bucket"): " (삭제 시 보존)",
    ("bootstrap", "AWS::SecretsManager::Secret"): " (에이전트 계정용, 비밀번호는 CloudFormation 이 생성)",
    ("bootstrap", "AWS::KMS::Key"): " (계정 시크릿 암호화, 삭제 시 7일 뒤 삭제)",
    ("executor", "AWS::KMS::Key"): " (승인 테이블 암호화, 삭제 시 7일 뒤 삭제)",
    ("workflow", "AWS::KMS::Key"): " (Journal 테이블 암호화, 삭제 시 7일 뒤 삭제)",
    ("harness", "AWS::EC2::SecurityGroup"): " (Harness 세션과 VPC 엔드포인트용)",
    ("harness", "AWS::EC2::VPCEndpoint"): " (ECR · Bedrock Runtime · S3. VPC 에 이미 있는 것은 만들지 않고 그대로 씀, "
                                          "인터페이스 엔드포인트는 가용 영역마다 시간당 요금)",
    ("executor", "AWS::DynamoDB::Table"): " (승인 기록)",
    ("workflow", "AWS::DynamoDB::Table"): " (조사 이력)",
    ("workflow", "AWS::Events::Rule"): " (알람 → 조사 시작)",
    (c.APPSIGNALS_KEY, "AWS::BedrockAgentCore::Runtime"): " (Application Signals 읽기 전용 조회 서버)",
    (c.APPSIGNALS_KEY, "AWS::IAM::RolePolicy"): " (Gateway 역할이 이 런타임을 호출하게 한다)",
}

# 부트스트랩 Lambda 가 계정에 주는 권한. 문구는 고정된 bootstrap/src/bootstrap.py 에 있는 그대로다 (시험이 대조한다)
GRANTS = {
    "postgresql": {
        "readonly": ("GRANT pg_monitor", "GRANT pg_read_all_data", "default_transaction_read_only = on",
                     "CONNECTION LIMIT 10"),
        "action": ("GRANT pg_monitor", "GRANT pg_maintain", "GRANT pg_signal_backend", "GRANT pg_read_all_data",
                   "CONNECTION LIMIT 3"),
    },
    "mysql": {
        "readonly": ("GRANT PROCESS, REPLICATION CLIENT ON *.*", "GRANT SELECT ON performance_schema.*",
                     "GRANT SELECT, EXECUTE ON sys.*", "GRANT SELECT ON mysql.innodb_index_stats",
                     "GRANT SELECT ON mysql.innodb_table_stats", "GRANT SELECT, SHOW VIEW ON",
                     "MAX_USER_CONNECTIONS 10"),
        "action": ("GRANT PROCESS ON *.*", "GRANT SELECT ON performance_schema.*",
                   "GRANT SELECT, INSERT, ALTER, INDEX ON", "GRANT CONNECTION_ADMIN ON *.*",
                   "MAX_USER_CONNECTIONS 3"),
    },
    "sqlserver": {"readonly": ("GRANT VIEW SERVER STATE", "GRANT VIEW ANY DEFINITION")},
}
# 위 문구 가운데 대상이 문장 밖에 있는 것: 어디에 주는지를 미리보기에 함께 적는다 (bootstrap.py 가 실행될 때 정한다)
GRANT_SCOPE = {
    "GRANT pg_read_all_data": " (모든 스키마의 사용 · 조회)",
    "GRANT SELECT, SHOW VIEW ON": " 사용자 스키마마다 (시스템 스키마 제외)",
    "GRANT SELECT, INSERT, ALTER, INDEX ON": " 사용자 스키마마다 (시스템 스키마 제외)",
}


def _grant_line(account: str, text: str) -> str:
    return f"{account}: {text}{GRANT_SCOPE.get(text, '')}"


_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)      # 요청 시각 (UTC, 초)


# ───────────────────────────── 작은 도구 ─────────────────────────────

def _stacks(facts: dict) -> dict:
    return (facts or {}).get("stacks") or {}


def _identity(facts: dict) -> dict:
    return (facts or {}).get("identity") or {}


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def _stack_operation(stack: dict | None) -> str:
    if not model.stack_exists(stack):
        return "create"
    return "recreate" if c.status_group(stack.get("status")) == "recreate" else "update"


def agent_secret_count(engines) -> int:
    """기반 스택이 만드는 에이전트 계정 시크릿 수: 엔진마다 계정 종류(읽기 전용 · 조치)만큼. SQL Server 는 읽기 전용뿐이다."""
    return sum(len(GRANTS[engine]) for engine in c.ENGINES if engine in engines)


def record_engines(facts: dict, record: dict | None) -> tuple:
    """이 배포가 쓰는 엔진: 기록의 입력, 없으면 (입력 없이 가져온 배포) bootstrap 스택의 Enable* 파라미터.

    둘 다 없으면 세 엔진이다: 엔진을 고르기 전에 만든 배포는 세 엔진을 쓴다."""
    inputs = model.draft_of((record or {}).get("inputs"))
    if inputs is not None:
        return model.enabled_engines(inputs)
    params = (_stacks(facts).get("bootstrap") or {}).get("parameters") or {}
    return tuple(engine for engine in c.ENGINES if params.get(c.ENABLE_PARAMETER[engine]) != "false")


TARGETS_KEY = "config/targets.json"         # AI 스택 버킷 안의 조사 대상 목록 (targets.OBJECT_KEY 와 같다)
EXTRA_SECRETS_PER_DB = 2                    # 추가 조치 대상 하나에 부트스트랩 Lambda 가 만드는 계정 시크릿 (읽기 전용 · 조치)


def extra_databases(inputs: dict | None) -> list[str]:
    """초안이 고른 추가 조치 대상 (같은 엔진의 다른 DB) 의 식별자. 항목이 없는 예전 초안과 기록은 빈 목록이다."""
    more = (inputs or {}).get("more_action_dbs") if isinstance(inputs, dict) else None
    listed = more.get("databases") if isinstance(more, dict) else None
    return [name for name in listed if isinstance(name, str) and model.DB_ID_RE.fullmatch(name)] \
        if isinstance(listed, list) else []


def extra_rows(resolved: dict | None) -> list[dict]:
    """기록에 적어 둘 추가 조치 대상: [{"engine", "identifier", "endpoint"}] (시크릿은 넣지 않는다)."""
    return [{"engine": t["engine"], "identifier": t["id"], "endpoint": t["host"]}
            for t in (resolved or {}).get("extra_action_targets") or []]


def merged_extra_rows(earlier, now: list[dict]) -> list[dict]:
    """이 배포가 지금까지 계정을 만든 추가 조치 대상: 앞선 실행의 것에 이번 것을 더한다 (목록에서 뺀 DB 에도 계정은 남는다)."""
    rows = {row["identifier"]: row for row in recorded_extra_rows(earlier)}
    rows.update({row["identifier"]: row for row in now})
    return list(rows.values())


def recorded_extra_rows(value) -> list[dict]:
    """기록의 extra_action_dbs 가운데 모양이 맞는 행만 (파일의 모양을 믿지 않는다)."""
    rows = []
    for item in _items(value):
        if isinstance(item, dict) and item.get("engine") in c.EXTRA_ACTION_ENGINES \
                and isinstance(item.get("identifier"), str) and model.DB_ID_RE.fullmatch(item["identifier"]):
            rows.append({"engine": item["engine"], "identifier": item["identifier"],
                         "endpoint": item["endpoint"] if isinstance(item.get("endpoint"), str) else ""})
    return rows


def _creates(key: str, with_email: bool, engines=c.ENGINES) -> list[str]:
    lines = []
    for kind, count in STACK_RESOURCES[key].items():
        if key == "bootstrap" and not engines and kind in ("AWS::SecretsManager::Secret", "AWS::Lambda::Function",
                                                          "AWS::KMS::Key", "Custom::DbAgentAccounts"):
            continue        # 에이전트 계정을 만들 엔진이 없다: 계정 시크릿과 그 키 · 부트스트랩 Lambda · 계정 생성 단계를 만들지 않는다
        if key == "bootstrap" and kind == "AWS::SecretsManager::Secret":
            count = agent_secret_count(engines)
        if kind == "Custom::DbAgentAccounts":
            lines.append("DB 계정 생성 (아래)")
        elif kind == "AWS::SNS::Subscription":
            if with_email:
                lines.append(f"{RESOURCE_LABELS[kind]} {count}개 (알림 이메일)")
        else:
            lines.append(f"{RESOURCE_LABELS[kind]} {count}개{RESOURCE_NOTES.get((key, kind), '')}")
    return lines


def _require_resolved(inputs: dict) -> dict:
    resolved = (inputs or {}).get("resolved") if isinstance(inputs, dict) else None
    if not isinstance(resolved, dict):
        raise ValueError("inputs are not resolved")
    for key in ("infra_mode", "infra_prefix", "vpc_id", "vpc_cidr", "subnet_ids", "approver_prefixes"):
        if not resolved.get(key):
            raise ValueError(f"inputs are not resolved: {key}")
    engines = model.enabled_engines(inputs)
    # 모니터링하는 DB 를 조사하는 배포는 조치 계정을 만들 엔진이 없어도 된다 (진단만 하는 배포)
    if not engines and resolved.get("target_source") != c.TARGET_SOURCE_MONITORING:
        raise ValueError("inputs are not resolved: engines")
    for key in ("endpoints", "master_secret_arns"):
        if set(resolved.get(key) or {}) != set(engines):
            raise ValueError(f"inputs are not resolved: {key}")
    return resolved


def _items(value) -> list:
    """목록이면 그대로, 아니면 빈 목록 (파일에서 읽은 기록의 모양을 믿지 않는다)."""
    return value if isinstance(value, list) else []


def base_export_names(infra_prefix: str, engines=None) -> list[str]:
    """이 접두사의 기반 Export 이름: 네트워크 둘과 쓰는 엔진의 endpoint (engines 를 주지 않으면 세 엔진)."""
    return [infra_prefix + suffix for suffix in c.base_export_suffixes(engines)]


def _present_base_exports(facts: dict, infra_prefix: str, engines=None) -> dict:
    exports = (facts or {}).get("exports") or {}
    out = {}
    for name in base_export_names(infra_prefix or "", engines):
        entry = exports.get(name)
        value = entry.get("value") if isinstance(entry, dict) else entry
        if isinstance(value, str):
            out[name] = value
    return out


# ───────────────────────────── 배포 계획 ─────────────────────────────

def build_plan(inputs: dict, facts: dict, ctx: dict, record: dict | None) -> dict:
    """미리 보기 (SPEC 4.4 의 "plan"). 만들어질 스택·역할·Export·시크릿·DB 계정·권한을 모두 적는다.

    브라우저로 나가는 값이다: 마스터 시크릿은 이름으로만, 계정 ID 는 *** 로 가려서 넣는다.
    """
    resolved = _require_resolved(inputs)
    facts = facts or {}
    env_name = ctx["env_name"]
    mode = ctx.get("mode") or "web"
    account_id = _identity(facts).get("account_id") or ""
    stacks = _stacks(facts)
    users = inputs["db_users"]
    engines = model.enabled_engines(inputs)
    published = resolved["infra_mode"] == "published"
    previous = model.draft_of((record or {}).get("inputs")) or {}
    notify_email = inputs["notify_email"] or previous.get("notify_email") or None

    stack_rows = []
    for key in c.MANAGED_KEYS:
        if key == c.DEPLOYER_KEY:
            creates = ["CloudFormation 전용 IAM 역할 1개"]
            if published:
                creates.append(f"기반 Export {len(c.base_export_suffixes(engines))}개 ({resolved['infra_prefix']}-…)")
        else:
            creates = _creates(key, bool(notify_email), engines)
            if key == "bootstrap" and resolved.get("extra_action_targets"):
                count = EXTRA_SECRETS_PER_DB * len(resolved["extra_action_targets"])
                creates.append(f"추가로 고른 DB 의 에이전트 계정 시크릿 {count}개 (부트스트랩 Lambda 가 만들고, AI 스택을 제거할 때 지웁니다)")
        stack = stacks.get(key)
        stack_rows.append({"key": key, "name": c.stack_name(env_name, key), "operation": _stack_operation(stack),
                           "status": (stack or {}).get("status") if model.stack_exists(stack) else None,
                           "creates": creates})
    # 서비스 조사 도구 스택: 이번 배포가 다룰 때만 줄이 있다. 실행 순서대로 둔다 (만들 때는 workflow 앞, 지울 때는 뒤)
    option = resolved.get("app_services") or {}
    if option.get("mode") in c.OPTIONAL_MODES:
        key, stack = c.APPSIGNALS_KEY, stacks.get(c.APPSIGNALS_KEY)
        removing = option["mode"] == "remove"
        row = {"key": key, "name": c.stack_name(env_name, key),
               "operation": "delete" if removing else _stack_operation(stack),
               "status": (stack or {}).get("status") if model.stack_exists(stack) else None,
               "creates": [] if removing else _creates(key, False)}
        at = next(i for i, item in enumerate(stack_rows) if item["key"] == "workflow") + (1 if removing else 0)
        stack_rows.insert(at, row)

    databases = []
    for engine in engines:
        accounts = [users["readonly"], users["action"]] if "action" in GRANTS[engine] else [users["readonly"]]
        grants = []
        for kind, account in (("readonly", users["readonly"]), ("action", users["action"])):
            grants += [_grant_line(account, text) for text in GRANTS[engine].get(kind, ())]
        databases.append({"engine": engine, "identifier": inputs["databases"][engine],
                          "port": c.ENGINE_PORTS[engine], "accounts": accounts, "grants": grants})
    for target in resolved.get("extra_action_targets") or []:      # 같은 엔진의 다른 DB: 계정 이름과 권한은 같고 시크릿만 따로다
        grants = [_grant_line(account, text) for kind, account in (("readonly", users["readonly"]), ("action", users["action"]))
                  for text in GRANTS[target["engine"]].get(kind, ())]
        databases.append({"engine": target["engine"], "identifier": target["id"], "port": target["port"],
                          "accounts": [users["readonly"], users["action"]], "grants": grants, "extra": True})

    variables = model.step_variables(inputs, ctx)
    parameters = copy.deepcopy(variables)
    for engine in engines:          # 시크릿은 이름으로만 보여 준다
        parameters["bootstrap"][model.MASTER_SECRET_ENV[engine]] = inputs["master_secrets"][engine]
    if "EXTRA_MASTER_SECRET_ARNS" in parameters["bootstrap"]:
        parameters["bootstrap"]["EXTRA_MASTER_SECRET_ARNS"] = ",".join(inputs["more_action_dbs"]["master_secrets"])
        # DB 의 주소는 브라우저로 보내지 않는다 (엔진마다 고른 DB 의 주소도 미리보기에 없다)
        parameters["bootstrap"]["EXTRA_ACTION_TARGETS"] = ",".join(
            f"{t['engine']}!{t['kind']}!{t['id']}!<host>!{t['port']}" for t in resolved.get("extra_action_targets") or [])
    parameters = model.scrub(parameters, account_id)

    chosen = {inputs["databases"][engine] for engine in engines}
    matches = facts.get("prefix_matches") or {}
    # 쓰지 않는 엔진의 DB 는 접두사가 같아도 조사 대상이 아니다 (기반 스택이 그 엔진을 켜지 않아 빌드가 뺀다)
    unused = {db.get("identifier") for engine in c.ENGINES if engine not in engines
              for db in (facts.get("databases") or {}).get(engine) or [] if isinstance(db, dict)}
    extra = sorted({name for group in ("clusters", "instances", "replication_groups")
                    for name in matches.get(group) or []
                    if isinstance(name, str) and name not in chosen and name not in unused})
    # 조사 대상이 이 콘솔이 모니터링하는 DB 인 배포: 대상은 접두사가 아니라 모니터링 대상 목록에서 온다
    monitoring = resolved.get("target_source") == c.TARGET_SOURCE_MONITORING
    monitored = (model.monitoring_of(facts).get("summary") or {}) if monitoring else {}
    if monitoring:
        extra = []
    workspace = None
    if resolved.get("amp_workspace_id"):
        alias = next((ws.get("alias") for ws in facts.get("amp_workspaces") or []
                      if isinstance(ws, dict) and ws.get("id") == resolved["amp_workspace_id"]), None)
        workspace = {"id": resolved["amp_workspace_id"], "alias": alias, "forced": bool(resolved.get("amp_forced"))}

    notes = [f"부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: `{name}`" for name in resolved.get("typed_secrets") or []]
    if monitoring:
        notes.append("조사 대상은 이 콘솔이 모니터링하는 DB 입니다. 모니터링 대상이 바뀌면 다시 배포하지 않아도 조사 대상이 따라갑니다.")
        notes.append("진단은 모니터링 계정으로 합니다 (읽기 전용 세션). 진단 Lambda 는 이름이 db-monitoring/ 또는 /db-monitoring/ 으로 "
                     "시작하는 시크릿을 읽을 수 있게 됩니다.")
        for arn in resolved.get("monitoring_secret_arns") or []:
            notes.append(f"진단 Lambda 역할이 이 모니터링 계정 시크릿도 읽게 됩니다: `{arn.split(':secret:', 1)[-1]}`")
        notes.append("조치는 아래 'DB 계정과 권한' 에 있는 DB 에서만 할 수 있습니다." if engines
                     else "조치 계정을 만들 DB 를 고르지 않았습니다. 이 배포는 진단만 하고 조치는 하지 않습니다.")
        if resolved.get("extra_action_targets"):
            notes.append(f"같은 엔진의 DB {len(resolved['extra_action_targets'])}개에도 조치 계정을 만듭니다. 그 DB 의 계정 시크릿"
                         f"({env_name}/db/<DB 식별자>/readonly · action)은 부트스트랩 Lambda 가 만듭니다.")
        if resolved.get("retired_extra_targets"):
            notes.append(f"전에 조치 대상이었다가 목록에서 뺀 DB 는 진단만 합니다: {', '.join(resolved['retired_extra_targets'])}. "
                         "그 DB 의 계정과 계정 시크릿은 남아 있고 (다시 더하면 그대로 씁니다), 계정 시크릿은 AI 스택을 제거할 때 지웁니다.")
    if engines:
        notes.append("마스터 시크릿의 값은 콘솔이 읽지 않습니다. 부트스트랩 Lambda 만 VPC 안에서 읽습니다.")
    notes.append("모델과 기본 등급은 고정 템플릿의 기본값을 씁니다.")
    if record and inputs.get("rerun_db_bootstrap"):
        notes.append(f"DB 계정 부트스트랩을 다시 실행합니다 (RUN_VERSION {resolved['run_version']}).")
    if not inputs["notify_email"] and notify_email:
        notes.append("알림 이메일은 비워도 지워지지 않습니다. 이전에 등록한 구독이 유지됩니다.")
    if any(row["operation"] not in ("create", "delete") for row in stack_rows):
        notes.append("다시 실행하면 빌드한 패키지가 달라진 Lambda 의 코드가 바뀔 수 있습니다.")
    if option.get("mode") == "deploy":
        notes.append(f"서비스 조사를 켭니다: {option['environment']} 의 서비스 {len(option['services'])}개를 조사 대상으로 "
                     "넣습니다. 도구는 배포 직후 스스로 점검하고, 점검을 통과해야 Gateway 에 붙습니다.")
    elif option.get("mode") == "remove":
        notes.append("서비스 조사를 끕니다: 애플리케이션 분기를 뺀 워크플로를 배포한 뒤 서비스 조사 도구 스택을 지웁니다.")

    roles = list(inputs["approval"]["iam_role_names"])
    cognito = ctx.get("cognito") if mode == "web" else None
    return {
        "action": "deploy", "env_name": env_name, "infra_prefix": resolved["infra_prefix"],
        "infra_mode": resolved["infra_mode"],
        "operation": "update" if model.any_stack_exists(facts) else "create",
        "generation": resolved.get("generation"), "run_version": resolved.get("run_version"),
        "stacks": stack_rows, "databases": databases,
        "master_secrets": [{"engine": engine, "name": inputs["master_secrets"][engine],
                            "typed": inputs["master_secrets"][engine] in (resolved.get("typed_secrets") or [])}
                           for engine in engines]
        + [{"engine": target["engine"], "name": name, "typed": name in (resolved.get("typed_secrets") or []),
            "identifier": target["id"]}
           for target, name in zip(resolved.get("extra_action_targets") or [], inputs["more_action_dbs"]["master_secrets"])],
        "base_exports": {"published": published, "names": base_export_names(resolved["infra_prefix"], engines)},
        "extra_targets": extra,
        # 조사 대상을 정하는 곳과, 모니터링 대상 방식일 때의 대상 표 (주소 · 시크릿은 넣지 않는다)
        "target_source": resolved.get("target_source") or c.TARGET_SOURCES[0],
        "targets": list(monitored.get("targets") or []), "targets_excluded": list(monitored.get("excluded") or []),
        "network": {"vpc_id": resolved["vpc_id"], "vpc_cidr": resolved["vpc_cidr"],
                    "subnet_ids": list(resolved["subnet_ids"])},
        "metrics": {"amp_workspace": workspace, "label_mode": inputs["metrics"]["label_mode"],
                    "redis_job": inputs["metrics"]["redis_job"]},
        "approval": {"cognito_group": (cognito or {}).get("approver_group"), "iam_roles": roles,
                     "iam_path_closed": mode == "web" and not roles},
        "alarm_trigger": inputs["alarm_trigger"], "notify_email": notify_email,
        "harness_name": resolved["harness_name"], "model": MODEL_NOTE,
        "appsignals": {"mcp_stack": model.app_signals_state(facts)["mcp_stack"],
                       "preserved_environment": resolved.get("app_signals_environment"),
                       "blocked": bool(resolved.get("app_signals_blocked"))},
        "app_services": {"mode": option.get("mode"), "environment": option.get("environment"),
                         "namespace": option.get("namespace"), "services": list(option.get("services") or [])},
        "parameters": parameters,
        "notes": notes,
        "retained_on_removal": ["S3 버킷 (조사 리포트·코드)", *(["DB 계정 " + ", ".join(
            name for name in (users["readonly"], users["action"])
            if any(name in row["accounts"] for row in databases))] if databases else [])],
        "confirm_text": env_name,
    }


# ───────────────────────────── 제거 계획 ─────────────────────────────

def _removal_users(facts: dict, record: dict) -> tuple[str | None, str | None]:
    """DB 계정 이름: 기록의 입력, 없으면 (입력 없이 가져온 배포) bootstrap 스택의 파라미터."""
    users = (model.draft_of((record or {}).get("inputs")) or {}).get("db_users") or {}
    params = (_stacks(facts).get("bootstrap") or {}).get("parameters") or {}
    readonly = users.get("readonly") or params.get("ReadonlyUsername")
    action = users.get("action") or params.get("ActionUsername")
    ok = lambda name: name if isinstance(name, str) and c.DB_USER_RE.fullmatch(name) else None  # noqa: E731
    return ok(readonly), ok(action)


def _removal_endpoints(facts: dict, record: dict) -> dict:
    """엔진별 엔드포인트: 기록한 DB 의 현재 엔드포인트, 없으면 접두사의 Export 값, 없으면 빈 문자열."""
    chosen = (model.draft_of((record or {}).get("inputs")) or {}).get("databases") or {}
    engines = record_engines(facts, record)
    exports = _present_base_exports(facts, (record or {}).get("infra_prefix") or "", engines)
    prefix = (record or {}).get("infra_prefix") or ""
    out = {}
    for engine in engines:
        endpoint = ""
        for db in ((facts or {}).get("databases") or {}).get(engine) or []:
            if isinstance(db, dict) and db.get("identifier") == chosen.get(engine) and db.get("endpoint"):
                endpoint = db["endpoint"]
        out[engine] = endpoint or exports.get(prefix + model.ENDPOINT_EXPORT_SUFFIX[engine]) or ""
    return out


def _engine_accounts(engine: str, readonly, action) -> list[str]:
    """고정된 부트스트랩이 그 엔진에 만드는 계정 이름 (SQL Server 에는 읽기 전용 로그인만 만든다)."""
    return [name for name in ((readonly, action) if "action" in GRANTS[engine] else (readonly,)) if name]


def _retained_rows(value) -> list[dict]:
    """기록·결과 파일에서 읽은 retained.db_users 가운데 모양이 맞는 행만 (파일의 모양을 믿지 않는다)."""
    rows = []
    for item in _items(value):
        if not isinstance(item, dict) or item.get("engine") not in c.ENGINES:
            continue
        names = [n for n in _items(item.get("users")) if isinstance(n, str) and c.DB_USER_RE.fullmatch(n)]
        if not names:
            continue
        row = {"engine": item["engine"], "endpoint": item["endpoint"] if isinstance(item.get("endpoint"), str) else "",
               "users": names}
        if isinstance(item.get("identifier"), str) and item["identifier"]:
            row["identifier"] = item["identifier"]
        rows.append(row)
    return rows


def leftovers(record: dict | None) -> dict:
    """기록만 보고 아는, 이 배포가 S3 와 DB 에 남긴 것: {"buckets", "db_users"} (AWS 를 보지 않는다).

    제거 작업이 적어 둔 것(record["retained"])과 롤백이 남긴 버킷을 합치고, bootstrap 단계를 시작한 배포라면 기록된
    입력의 DB 계정 이름을 엔진별로 더한다. 제거가 끝났는데 종료 콜백이 기록을 옮기지 못했거나 스택을 콘솔 밖에서
    지운 배포도, 다음 배포가 같은 계정 이름을 쓰지 않게 하는 데 쓴다. 입력 없이 가져온 배포는 계정 이름을 알 수 없다.
    """
    record = record if isinstance(record, dict) else {}
    earlier = record.get("retained") if isinstance(record.get("retained"), dict) else {}
    buckets = []
    for name in [*_items(earlier.get("buckets")), *_items(record.get("retained_buckets"))]:
        if isinstance(name, str) and name and name not in buckets:
            buckets.append(name)
    db_users = _retained_rows(earlier.get("db_users"))
    if "bootstrap" in _items(record.get("started")):
        inputs = model.draft_of(record.get("inputs")) or {}
        users, databases = inputs.get("db_users") or {}, inputs.get("databases") or {}
        ok = lambda name: name if isinstance(name, str) and c.DB_USER_RE.fullmatch(name) else None  # noqa: E731
        for engine in model.enabled_engines(inputs):      # 쓰지 않은 엔진에는 계정을 만든 적이 없다
            names = _engine_accounts(engine, ok(users.get("readonly")), ok(users.get("action")))
            covered = any(row["engine"] == engine and set(names) <= set(row["users"]) for row in db_users)
            if names and not covered:
                identifier = databases.get(engine)
                db_users.append({"engine": engine, "endpoint": "", "users": names,
                                 **({"identifier": identifier} if isinstance(identifier, str) and identifier else {})})
        for row in recorded_extra_rows(record.get("extra_action_dbs")):      # 같은 엔진의 다른 DB 에 만든 계정
            names = _engine_accounts(row["engine"], ok(users.get("readonly")), ok(users.get("action")))
            covered = any(item["engine"] == row["engine"] and item.get("identifier") == row["identifier"]
                          and set(names) <= set(item["users"]) for item in db_users)
            if names and not covered:
                db_users.append({"engine": row["engine"], "endpoint": row["endpoint"], "users": names,
                                 "identifier": row["identifier"]})
    return {"buckets": buckets, "db_users": db_users}


def extra_account_rows(record: dict | None) -> list[dict]:
    """이 배포가 같은 엔진에 더 고른 DB 에 남긴 계정: [{"engine", "endpoint", "users", "identifier"}] (기록만 본다).
    제거 작업은 스택에서 엔진마다 고른 DB 의 계정만 읽으므로, 제거가 끝난 기록에 이 줄들을 더해 둔다."""
    wanted = {row["identifier"] for row in recorded_extra_rows((record or {}).get("extra_action_dbs"))}
    return [row for row in leftovers(record)["db_users"] if row.get("identifier") in wanted]


def stack_extra_ids(facts: dict) -> list[str] | None:
    """기반 스택이 알고 있는 추가 대상 (지금의 것 + 전에 추가 대상이었던 것): 스택을 지울 때 부트스트랩 Lambda 가 계정
    시크릿을 지우는 DB 들이다. 계정 생성 리소스가 없으면 (만든 적이 없거나 만들기가 실패해 되돌려졌다) None."""
    stack = _stacks(facts).get("bootstrap") or {}
    if not model.stack_exists(stack) or "BootstrapResult" not in (stack.get("outputs") or {}):
        return None
    parameters = stack.get("parameters") or {}
    names: list[str] = []
    try:
        listed = json.loads(parameters.get("ExtraTargets") or "[]")
    except ValueError:
        listed = []
    for item in listed if isinstance(listed, list) else []:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            names.append(item["id"])
    names += [part for part in str(parameters.get("ExtraRetiredTargets") or "").split(",") if part]
    return [name for name in dict.fromkeys(names) if model.DB_ID_RE.fullmatch(name)]


def unknown_extra_secrets(facts: dict, record: dict, env_name: str) -> list[str]:
    """기반 스택을 지워도 함께 지워지지 않는 계정 시크릿의 이름: 이 배포가 추가 대상으로 삼은 적이 있는데 기반 스택은
    모르는 DB 의 것. 마지막 배포가 끝까지 성공하지 못한 경우에만 생긴다 (그 실행이 시크릿을 만들었을 수 있다)."""
    recorded = [row["identifier"] for row in recorded_extra_rows((record or {}).get("extra_action_dbs"))]
    known = stack_extra_ids(facts) or []
    return [f"{env_name}/db/{name}/{role}" for name in recorded if name not in known for role in ("readonly", "action")]


def retained_resources(facts: dict, record: dict) -> dict:
    """제거 뒤에도 남는 것: {"buckets", "db_users", "notes"} (작업 결과의 retained 와 같은 모양).

    db_users 의 endpoint 는 다음 배포의 계정 이름 확인에 쓰는 값이고 브라우저로는 나가지 않는다 (app.public_retained 가
    DB 식별자만 남긴다).
    """
    record = record or {}
    stacks = _stacks(facts)
    # 앞선 제거 시도가 적어 둔 것 (store.merge_result 가 기록에 합쳐 둔다): bootstrap 스택이 이미 지워진 뒤에
    # 제거를 다시 실행하면 버킷 이름과 DB 계정 이름을 읽을 스택이 없다
    earlier = record.get("retained") if isinstance(record.get("retained"), dict) else {}
    buckets = []
    current = ((stacks.get("bootstrap") or {}).get("outputs") or {}).get("ArtifactsBucket")
    for name in [current, *_items(record.get("retained_buckets")), *_items(earlier.get("buckets"))]:
        if isinstance(name, str) and name and name not in buckets:
            buckets.append(name)
    db_users = []
    bootstrap_ran = model.stack_exists(stacks.get("bootstrap")) or "bootstrap" in (record.get("started") or [])
    readonly, action = _removal_users(facts, record)
    # 진단만 하는 배포 (모니터링하는 DB 를 조사, 에이전트 계정을 만들 엔진 없음) 는 DB 에 계정을 만들지 않았다
    no_accounts = not record_engines(facts, record)
    notes = ["S3 버킷은 모든 객체 버전과 함께 남습니다. 비우고 지우는 것은 직접 해야 합니다.",
             "이 배포는 DB 에 계정을 만들지 않았습니다 (조치 계정을 만들 DB 를 고르지 않은 배포)." if no_accounts else
             "DB 계정과 권한은 계정을 만든 DB 에 그대로 남습니다. 필요하면 직접 DROP 하세요. 다음 배포는 다른 계정 이름을 씁니다.",
             "AgentCore 서비스가 스스로 만든 로그 그룹은 남을 수 있습니다."]
    if bootstrap_ran:
        endpoints = _removal_endpoints(facts, record)
        chosen = (model.draft_of(record.get("inputs")) or {}).get("databases") or {}
        for engine in endpoints:                # 이 배포가 쓴 엔진만 (record_engines)
            names = _engine_accounts(engine, readonly, action)
            if names:
                identifier = chosen.get(engine)
                db_users.append({"engine": engine, "endpoint": endpoints[engine], "users": names,
                                 **({"identifier": identifier} if isinstance(identifier, str) and identifier else {})})
        for row in recorded_extra_rows(record.get("extra_action_dbs")):      # 같은 엔진의 다른 DB 에 만든 계정
            names = _engine_accounts(row["engine"], readonly, action)
            if names:
                db_users.append({"engine": row["engine"], "endpoint": row["endpoint"], "users": names,
                                 "identifier": row["identifier"]})
    for item in _retained_rows(earlier.get("db_users")):
        covered = any(row["engine"] == item["engine"] and row["endpoint"] == item["endpoint"]
                      and set(item["users"]) <= set(row["users"]) for row in db_users)
        if not covered:
            db_users.append(item)
    if bootstrap_ran and not db_users and not no_accounts:
        notes.append("DB 계정 이름을 기록이나 스택 파라미터에서 찾지 못했습니다. DB 에서 직접 확인하세요.")
    return {"buckets": buckets, "db_users": db_users, "notes": notes}


_DELETES = {
    "workflow": ["조사 이력 (Journal 테이블과 기록)", "인시던트 상태 머신과 단계 Lambda", "알림 토픽과 구독",
                 "알람 → 조사 시작 규칙"],
    "executor": ["승인 기록 (승인 테이블)", "조치 실행 Lambda"],
    "harness": ["AgentCore Harness 와 hook Lambda"],
    "gateway": ["AgentCore Gateway 와 진단 Lambda"],
    "bootstrap": ["에이전트 계정 시크릿 {secrets}개 (복구 기간 없이 삭제)", "DB 클라이언트 보안 그룹", "부트스트랩 Lambda"],
    "deployer": ["CloudFormation 전용 IAM 역할"],
    c.APPSIGNALS_KEY: ["서비스 조사 도구 (Application Signals 조회 런타임과 Gateway 대상)"],
}


def removal_order(facts: dict, ctx: dict, record: dict | None) -> tuple:
    """제거할 스택의 순서. 이 콘솔이 만든 서비스 조사 도구 스택이 있으면 맨 먼저 지운다 (gateway·bootstrap 의 Export 를
    가져가는 쪽이다). 다른 방법으로 만든 같은 이름의 스택은 넣지 않는다 (사전 확인 R03 이 먼저 지우라고 막는다)."""
    owner = c.optional_owner(_stacks(facts), ctx["env_name"], record)
    return (c.APPSIGNALS_KEY, *REMOVE_ORDER) if owner == c.OWNED else REMOVE_ORDER


def build_removal_plan(facts: dict, ctx: dict, record: dict) -> dict:
    """제거 미리 보기. record["inputs"] 가 None (입력 없이 가져온 배포) 이어도 만들어진다."""
    record = record or {}
    env_name = ctx["env_name"]
    stacks = _stacks(facts)
    engines = record_engines(facts, record)
    rows, deletes = [], []
    for key in removal_order(facts, ctx, record):
        stack = stacks.get(key)
        exists = model.stack_exists(stack)
        rows.append({"key": key, "name": c.stack_name(env_name, key), "operation": "delete" if exists else "skip",
                     "status": stack.get("status") if exists else None})
        if exists:
            # 추가로 고른 DB 의 계정 시크릿은 부트스트랩 Lambda 가 스택을 지울 때 함께 지운다 (목록에서 뺀 DB 의 것까지).
            # 스택이 아는 DB 의 것만 센다: 끝까지 성공하지 못한 배포가 만든 시크릿은 아래 "남는 것" 에 따로 적는다
            secrets = agent_secret_count(engines) + EXTRA_SECRETS_PER_DB * len(stack_extra_ids(facts) or [])
            deletes += [text.format(secrets=secrets) for text in _DELETES[key]]
            if key == c.DEPLOYER_KEY and record.get("infra_mode") == "published":
                deletes.append(f"이 콘솔이 게시한 기반 Export {len(c.base_export_suffixes(engines))}개")
    return {
        "action": "remove", "env_name": env_name, "infra_prefix": record.get("infra_prefix"),
        "infra_mode": record.get("infra_mode"), "deployment_id": record.get("deployment_id"),
        "has_inputs": record.get("inputs") is not None,
        "stacks": rows, "deletes": [*deletes, *_unknown_secret_lines(unknown_extra_secrets(facts, record, env_name))],
        "retained": retained_resources(facts, record),
        "notes": ["제거를 시작하면 이 콘솔의 AI 장애 대응 화면은 바로 연결이 끊깁니다.",
                  "기존 인프라의 기반 스택과 Export 는 건드리지 않습니다."],
        "confirm_text": f"delete {env_name}",
    }


def _unknown_secret_lines(names: list[str]) -> list[str]:
    """끝까지 성공하지 못한 배포가 만들었을 수 있는 계정 시크릿: 기반 스택은 모르므로 제거 작업이 직접 지운다
    (runner._sweep_account_secrets: 이름과 태그가 이 환경의 것인 시크릿만). 있는지는 지울 때 알게 된다."""
    if not names:
        return []
    # 이름은 지금 기록에 있는 DB 의 것만 적는다. 제거 작업은 이 환경의 이름 · 태그를 가진 계정 시크릿을 모두 지운다
    # (앞선 실패에서 남은 것까지)
    return ["끝까지 성공하지 못한 배포가 남긴 계정 시크릿 (남아 있으면 복구 기간 없이 삭제. 이 환경의 이름과 태그를 가진 "
            "계정 시크릿이 더 남아 있으면 함께 삭제): " + ", ".join(names)]


# ───────────────────────────── 계획 지문 ─────────────────────────────

def _digest_facts(plan: dict, facts: dict) -> dict:
    """계획이 기대는 사실만 고른다 (조회 시각처럼 매번 달라지는 값은 넣지 않는다)."""
    facts = facts or {}
    stacks = {}
    for key in (*c.MANAGED_KEYS, c.APPSIGNALS_KEY):
        stack = _stacks(facts).get(key)
        if not stack:
            stacks[key] = None
            continue
        row = {"stack_id": stack.get("stack_id"), "status": stack.get("status"), "role_arn": stack.get("role_arn")}
        if key == c.DEPLOYER_KEY:
            row["token"] = (stack.get("parameters") or {}).get(c.PARAM_JOB_TOKEN)
            row["outputs"] = stack.get("outputs") or {}
            row["tags"] = stack.get("tags") or {}
        elif key == c.APPSIGNALS_KEY:
            params = stack.get("parameters") or {}
            row["parameters"] = {name: params.get(name) for name in ("EnableGatewayTarget", "AllowedEnvironments")}
        elif key == "bootstrap":
            params = stack.get("parameters") or {}
            row["parameters"] = {name: params.get(name) for name in ("ReadonlyUsername", "ActionUsername",
                                                                     *c.ENABLE_PARAMETER.values())}
            row["bucket"] = (stack.get("outputs") or {}).get("ArtifactsBucket")
        stacks[key] = row
    exports = (facts.get("exports") or {})
    # 배포 계획은 그 계획이 쓰는 엔진의 Export 만 본다. 제거 계획에는 DB 줄이 없으므로 세 엔진의 이름을 모두 본다
    engines = list(dict.fromkeys(row.get("engine") for row in plan.get("databases") or [])) or None
    wanted = base_export_names(plan.get("infra_prefix") or "", engines) + [plan.get("env_name", "") + s
                                                                           for s in c.VERIFY_EXPORT_SUFFIXES]
    # 계획의 DB 줄마다 하나 (엔진마다 고른 DB 와 같은 엔진에 더 고른 DB): 엔진으로만 묶으면 뒤의 줄이 앞의 줄을 덮는다
    databases = {}
    for row in plan.get("databases") or []:
        engine, identifier = row.get("engine"), row.get("identifier")
        for db in (facts.get("databases") or {}).get(engine) or []:
            if isinstance(db, dict) and db.get("identifier") == identifier:
                databases[engine if not row.get("extra") else f"{engine}:{identifier}"] = {
                    k: db.get(k) for k in ("identifier", "endpoint", "status", "port", "vpc_id", "engine_version",
                                           "subnet_ids", "security_group_ids", "master_username", "eligible")}
    names = {row.get("name") for row in plan.get("master_secrets") or []}
    secrets = sorted(([s.get("name"), s.get("arn"), s.get("kms"), bool(s.get("deleted")), s.get("source")]
                      for s in facts.get("secrets") or [] if isinstance(s, dict) and s.get("name") in names),
                     key=_canonical)
    network = plan.get("network") or {}
    subnets = sorted(([s.get("id"), s.get("vpc_id"), s.get("cidr"), s.get("route")]
                      for s in facts.get("subnets") or []
                      if isinstance(s, dict) and s.get("id") in (network.get("subnet_ids") or [])), key=_canonical)
    workspace = ((plan.get("metrics") or {}).get("amp_workspace") or {}).get("id")
    identity = _identity(facts)
    return {
        "account_id": identity.get("account_id"), "role_name": identity.get("role_name"),
        "region": facts.get("region"), "stacks": stacks,
        "exports": {name: (exports.get(name) or {}).get("value") if isinstance(exports.get(name), dict)
                    else exports.get(name) for name in wanted},
        "databases": databases, "secrets": secrets, "subnets": subnets,
        "vpc": (facts.get("vpcs") or {}).get(network.get("vpc_id")),
        "amp": [[ws.get("id"), ws.get("alias"), ws.get("status")] for ws in facts.get("amp_workspaces") or []
                if isinstance(ws, dict) and ws.get("id") == workspace],
        "prefix_matches": facts.get("prefix_matches") or {},
    }


def plan_digest(plan: dict, facts: dict) -> str:
    """계획과 그 계획이 기대는 사실(스택 id·상태, Export 값, 엔드포인트)의 SHA-256. 배포·제거 요청이 이 값에 묶인다."""
    body = _canonical({"schema": c.SCHEMA, "plan": plan, "facts": _digest_facts(plan, facts)})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# ───────────────────────────── 작업 요청 ─────────────────────────────

def _state_paths(ctx: dict, deployment_id: str, request_id: str) -> dict:
    state = str(ctx["state_dir"])
    return {
        "release_root": str(ctx["release_root"]),
        "work_dir": os.path.join(state, "work", deployment_id),
        "venv_root": os.path.join(state, "venv"),
        "pip_cache": os.path.join(state, "pip-cache"),
        "result": os.path.join(state, "results", f"{request_id}.json"),
        "lock": os.path.join(state, "run.lock"),
    }


def _aws_block(ctx: dict) -> dict:
    if (ctx.get("mode") or "web") == "web":
        return {"mode": "web", "profile": c.WEB_PROFILE}
    profile = ctx.get("local_profile")
    if not isinstance(profile, str) or not profile or not c.VALUE_RE.fullmatch(profile):
        raise ValueError("local mode needs a usable AWS profile name")
    return {"mode": "local", "profile": profile}


def _header(action: str, facts: dict, ctx: dict, record: dict, digest: str, *, request_id: str, requested_by: str,
            now: str) -> dict:
    env_name = ctx["env_name"]
    deployment_id = record.get("deployment_id")
    if not c.REQUEST_ID_RE.fullmatch(str(request_id)) or not c.JOB_ID_RE.fullmatch(str(deployment_id)):
        raise ValueError("request id or deployment id outside the allowed pattern")
    if not c.ENV_NAME_RE.fullmatch(str(env_name)):
        raise ValueError("environment name outside the allowed pattern")
    if not isinstance(now, str) or not _TIME_RE.fullmatch(now):
        raise ValueError("request time outside the allowed pattern")
    identity = _identity(facts)
    if not model.ACCOUNT_RE.fullmatch(str(identity.get("account_id") or "")):
        raise ValueError("caller account is not known")
    infra_prefix = record.get("infra_prefix")
    tokens = [t for t in record.get("tokens") or [] if isinstance(t, str) and t != request_id]
    tokens = [*tokens, request_id][-model.MAX_TOKENS:]
    stack_ids = {key: (record.get("stack_ids") or {}).get(key) for key in c.MANAGED_KEYS}
    for key in c.OPTIONAL_KEYS:          # 서비스 조사 도구 스택: 이 배포가 만든 적이 있을 때만 싣는다
        if (record.get("stack_ids") or {}).get(key):
            stack_ids[key] = record["stack_ids"][key]
    return {
        "schema": c.SCHEMA, "request_id": request_id, "action": action, "deployment_id": deployment_id,
        "requested_by": str(requested_by)[:200], "requested_at": str(now), "plan_digest": digest,
        "env_name": env_name, "region": ctx["region"], "infra_prefix": infra_prefix,
        "expect": {
            "account_id": identity["account_id"], "role_name": identity.get("role_name"),
            "infra_mode": record.get("infra_mode"),
            # 이 배포가 쓰는 엔진과, 그 엔진의 기반 Export 가운데 지금 있는 것 (러너의 guard 단계가 대조한다)
            "engines": list(record_engines(facts, record)),
            "base_exports": _present_base_exports(facts, infra_prefix or "", record_engines(facts, record)),
            "stack_ids": stack_ids,
            "started": [key for key in c.TRACKED_KEYS if key in (record.get("started") or [])],
            "tokens": tokens,
        },
        "aws": _aws_block(ctx),
        "paths": _state_paths(ctx, deployment_id, request_id),
    }


def _check_header(request: dict) -> None:
    if not model.valid_prefix(request["infra_prefix"]) or request["expect"]["infra_mode"] not in c.INFRA_MODES:
        raise ValueError("infra prefix or mode outside the allowed values")
    if not isinstance(request["region"], str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]", request["region"]):
        raise ValueError("region outside the allowed pattern")
    model.assert_values(request["expect"]["base_exports"])
    for key, stack_id in request["expect"]["stack_ids"].items():
        if stack_id is not None and (not isinstance(stack_id, str) or not c.VALUE_RE.fullmatch(stack_id)):
            raise ValueError(f"recorded stack id outside the allowed pattern: {key}")
    if any(not c.REQUEST_ID_RE.fullmatch(token) for token in request["expect"]["tokens"]):
        raise ValueError("token outside the allowed pattern")
    for name, path in request["paths"].items():
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ValueError(f"path is not absolute: {name}")


def build_request(plan: dict, inputs: dict, facts: dict, ctx: dict, record: dict | None, *, request_id: str,
                  requested_by: str, now: str) -> dict:
    """배포 작업 요청 (SPEC 13.7). record 는 이 작업과 함께 쓰일 배포 기록이다 (deployment_id, tokens).

    돌려주기 전에 모든 스크립트 변수·스택 파라미터·태그를 contract.STEP_ENV / VALUE_RE 로 확인한다 (ValueError).
    """
    resolved = _require_resolved(inputs)
    if plan.get("action") != "deploy":
        raise ValueError("not a deployment plan")
    if resolved.get("app_signals_blocked"):
        # 다른 팀이 켠 애플리케이션 분기를 지킬 수 없는 재배포는 요청을 만들지 않는다 (SPEC 2.9)
        raise ValueError("the application branch of the workflow cannot be preserved")
    env_name = ctx["env_name"]
    mode = ctx.get("mode") or "web"
    record = dict(record or {})          # 배포 id 는 기록을 만드는 쪽(app.post_deploy)이 정한다. 없으면 _header 가 거절한다
    record["infra_prefix"], record["infra_mode"] = resolved["infra_prefix"], resolved["infra_mode"]
    request = _header("deploy", facts, ctx, record, plan_digest(plan, facts), request_id=request_id,
                      requested_by=requested_by, now=now)
    deployment_id = request["deployment_id"]
    variables = model.step_variables(inputs, ctx)
    model.assert_variables(variables, mode=mode, strict=True)
    parameters = model.deployer_parameters(inputs, ctx, deployment_id=deployment_id, job_token=request_id)
    tags = {**c.FIXED_TAGS, c.TAG_MANAGED_BY: c.MANAGED_BY, c.TAG_CONSOLE_ENV: env_name,
            c.TAG_DEPLOYMENT_ID: deployment_id}
    model.assert_values(parameters)
    model.assert_values(tags)
    endpoint_parameter = {"postgresql": "PostgreSQLEndpoint", "mysql": "MySQLEndpoint", "sqlserver": "SQLServerEndpoint"}
    engines = model.enabled_engines(inputs)
    if parameters["PublishInfraExports"] == "true":
        # 네트워크 둘과 쓰는 엔진의 endpoint 는 값이 있어야 하고, 쓰지 않는 엔진의 endpoint 는 비어 있어야 한다
        if not all(parameters[name] for name in ("VpcId", "PrivateSubnetIds",
                                                 *(endpoint_parameter[engine] for engine in engines))):
            raise ValueError("published mode needs every base export value")
        if any(parameters[endpoint_parameter[engine]] for engine in c.ENGINES if engine not in engines):
            raise ValueError("published mode must not publish the endpoint of an unused engine")
    request["deployer_stack"] = {"name": c.stack_name(env_name, c.DEPLOYER_KEY), "template": DEPLOYER_TEMPLATE,
                                 "parameters": parameters, "tags": tags}
    if resolved.get("target_source") == c.TARGET_SOURCE_MONITORING:
        # 조사 대상 목록. 버킷은 기반 스택이 만들므로 작업이 bootstrap 단계 뒤에 올린다 (runner). 그 뒤로는 콘솔이 갱신한다
        doc = model.monitoring_of(facts).get("doc")
        if not isinstance(doc, dict) or not doc.get("targets"):
            raise ValueError("the monitoring target list is empty")
        request["targets"] = {"key": TARGETS_KEY, "doc": copy.deepcopy(doc)}
    mode = (resolved.get("app_services") or {}).get("mode")
    if mode not in (None, *c.OPTIONAL_MODES) or (c.APPSIGNALS_KEY in variables) != bool(mode):
        raise ValueError("service investigation step outside the allowed values")
    request["steps"] = []
    for key in c.deploy_steps(mode)[3:-1]:          # 스택 단계만 (guard · deployer · workspace 와 verify 사이)
        step = {"id": key, "title": c.STEP_TITLES[key], "stack": c.stack_name(env_name, key),
                "script": c.SCRIPTS[key], "timeout_s": STEP_TIMEOUTS[key], "env": variables[key]}
        if key == c.APPSIGNALS_KEY:
            step["mode"] = mode
            if mode == "remove":
                step["timeout_s"] = REMOVE_TIMEOUTS[key]
        request["steps"].append(step)
    request["verify"] = {"exports": [env_name + suffix for suffix in c.VERIFY_EXPORT_SUFFIXES]}
    _check_header(request)
    if any(not 60 <= step["timeout_s"] <= 3600 for step in request["steps"]):
        raise ValueError("step timeout outside 60-3600 seconds")
    return request


def build_removal_request(plan: dict, facts: dict, ctx: dict, record: dict, *, request_id: str, requested_by: str,
                          now: str) -> dict:
    """제거 작업 요청 (SPEC 13.7). record["inputs"] 가 None 이어도 된다.

    스택은 기록된 스택 id 로만 지운다: id 는 같은 이름의 다른 스택을 가리킬 수 없다.
    """
    if plan.get("action") != "remove" or not record:
        raise ValueError("not a removal plan or no deployment record")
    env_name = ctx["env_name"]
    stacks = _stacks(facts)
    request = _header("remove", facts, ctx, record, plan_digest(plan, facts), request_id=request_id,
                      requested_by=requested_by, now=now)
    deployer = stacks.get(c.DEPLOYER_KEY) or {}
    role_arn = (deployer.get("outputs") or {}).get(c.OUT_ROLE_ARN) or record.get("role_arn")
    machine = ((facts or {}).get("exports") or {}).get(f"{env_name}-StateMachineArn")
    machine = machine.get("value") if isinstance(machine, dict) else machine
    request["expect"].update({"role_arn": role_arn or None, "alarm_rule": f"{env_name}-alarm-to-incident",
                              "state_machine_arn": machine or None})
    rows = []
    for key in [row.get("key") for row in plan.get("stacks") or []]:
        if key not in REMOVE_TIMEOUTS:
            raise ValueError("removal plan lists an unknown stack")
        live = stacks.get(key)
        recorded = (record.get("stack_ids") or {}).get(key)
        # 기록된 id 가 먼저다. 기록에 id 가 아직 없을 때만 (만들기 시작한 뒤 중단된 스택) 지금 있는 스택의 id 를 쓴다.
        # 어느 쪽이든 실행기가 지우기 직전에 소유 판정을 다시 한다. 둘 다 없으면 None 이고 그 단계는 건너뛴다.
        stack_id = recorded or (live.get("stack_id") if model.stack_exists(live) else None) or None
        rows.append({"key": key, "name": c.stack_name(env_name, key), "stack_id": stack_id,
                     "timeout_s": REMOVE_TIMEOUTS[key]})
    request["stacks"] = rows
    _check_header(request)
    for row in rows:
        if row["stack_id"] is not None and (not isinstance(row["stack_id"], str)
                                            or not c.VALUE_RE.fullmatch(row["stack_id"])):
            raise ValueError(f"stack id outside the allowed pattern: {row['key']}")
    for name in ("role_arn", "state_machine_arn"):
        value = request["expect"][name]
        if value is not None and (not isinstance(value, str) or not c.VALUE_RE.fullmatch(value)):
            raise ValueError(f"value outside the allowed pattern: {name}")
    return request


# ───────────────────────────── 배포 기록 ─────────────────────────────

def _blank_record(ctx: dict, facts: dict) -> dict:
    return {
        "schema": c.SCHEMA, "deployment_id": None, "generation": 1,
        "env_name": ctx["env_name"], "region": ctx["region"], "account_id": _identity(facts).get("account_id"),
        "infra_prefix": None, "infra_mode": None, "phase": "failed", "inputs": None,
        "run_version": 1, "plan_digest": None,
        "created": {"at": None, "by": None}, "updated": {"at": None, "by": None},
        "stack_ids": {key: None for key in c.MANAGED_KEYS}, "started": [], "tokens": [],
        "role_arn": None, "last_job": None, "last_request": None, "retained_buckets": [],
        "connection": {"ready": False, "targets": 0, "checked_at": None}, "recovered": False,
    }


def adopted_record(facts: dict, ctx: dict, previous: dict | None, history: list[dict], *, now: str, by: str) -> dict:
    """"이 콘솔로 가져오기" 가 쓰는 기록 (SPEC 2.8). ai-deployer 스택이 적어 둔 값과 AWS 쪽 증거가 있는 스택만 담는다.

    같은 배포 id 의 기록(previous)이 있으면 입력과 세대를 지킨다. 없으면 입력이 없는 기록이고, 그런 배포는
    다시 연결하고 제거할 수만 있다.
    """
    env_name = ctx["env_name"]
    stacks = _stacks(facts)
    deployer = stacks.get(c.DEPLOYER_KEY)
    if not c.deployer_proof(deployer, env_name):
        raise ValueError("no deployer stack of this environment to adopt")
    outputs, params, tags = deployer.get("outputs") or {}, deployer.get("parameters") or {}, deployer.get("tags") or {}
    deployment_id = outputs.get(c.OUT_DEPLOYMENT_ID) or params.get("DeploymentId") or tags.get(c.TAG_DEPLOYMENT_ID)
    infra_prefix = outputs.get(c.OUT_INFRA_PREFIX) or params.get("InfraPrefix")
    infra_mode = outputs.get(c.OUT_INFRA_MODE)
    if infra_mode not in c.INFRA_MODES and params.get("PublishInfraExports") in ("true", "false"):
        infra_mode = "published" if params["PublishInfraExports"] == "true" else "existing"
    if not c.JOB_ID_RE.fullmatch(str(deployment_id)) or not model.valid_prefix(infra_prefix) \
            or infra_mode not in c.INFRA_MODES:
        raise ValueError("the deployer stack does not carry a usable deployment id, prefix and mode")
    same = previous if previous and previous.get("deployment_id") == deployment_id else None
    out = {**_blank_record(ctx, facts), **(copy.deepcopy(same) if same else {})}
    role_arn = outputs.get(c.OUT_ROLE_ARN) or None
    stack_ids = {key: None for key in c.MANAGED_KEYS}
    stack_ids[c.DEPLOYER_KEY] = deployer.get("stack_id")
    for key in (*c.STACK_KEYS, *c.OPTIONAL_KEYS):      # 서비스 조사 도구 스택은 이 역할로 만든 것이 있을 때만 담긴다
        stack = stacks.get(key)
        if model.stack_exists(stack) and role_arn and stack.get("role_arn") == role_arn:
            stack_ids[key] = stack.get("stack_id")
    token = params.get(c.PARAM_JOB_TOKEN)
    tokens = [t for t in out.get("tokens") or [] if isinstance(t, str)]
    if isinstance(token, str) and token and token not in tokens:
        tokens.append(token)
    run_version = out.get("run_version") or 1
    if not same:
        raw = ((stacks.get("bootstrap") or {}).get("parameters") or {}).get("RunVersion")
        run_version = int(raw) if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) < 7 else 1
    complete = all(stack_ids[key] and c.status_group((stacks.get(key) or {}).get("status")) == "complete"
                   for key in c.MANAGED_KEYS)
    out.update({
        "deployment_id": deployment_id, "generation": same.get("generation") if same else len(history or []) + 1,
        "infra_prefix": infra_prefix, "infra_mode": infra_mode, "phase": "deployed" if complete else "failed",
        "inputs": copy.deepcopy(same.get("inputs")) if same else None, "run_version": max(1, run_version),
        "created": copy.deepcopy(same.get("created")) if same and same.get("created") else {"at": now, "by": by},
        "updated": {"at": now, "by": by},
        "stack_ids": stack_ids, "started": [key for key in c.TRACKED_KEYS if stack_ids.get(key)],
        "tokens": tokens[-model.MAX_TOKENS:], "role_arn": role_arn, "recovered": True,
    })
    return out
