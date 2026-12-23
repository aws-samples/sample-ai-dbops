"""
AI 스택 배포(aideploy)의 model · plan · store 시험이 함께 쓰는 합성 데이터.

실제 계정에서 가져온 값은 없다. 계정 ID 는 자리표시자이고, ARN 과 호스트 이름은 실행 시점에 조각을 이어 만든다
(저장소에는 계정이 든 ARN, 사설 IP, RDS 호스트 이름을 그대로 두지 않는다). 주소는 100.64.0.0/16 대역이다.

  ctx()      SPEC 13.2 의 컨텍스트
  facts()    SPEC 13.3 의 Facts (세 엔진, 기반 Export 가 있는 "existing" 환경이 기본)
  draft()    facts() 에 맞는 올바른 초안
  record()   SPEC 13.8 의 배포 기록
  deployed() 이 콘솔이 배포한 여섯 스택의 StackInfo
"""

import copy
import importlib.util
import re
import sys
from pathlib import Path

import yaml

from cfn_resolve import load_safe_yaml

HERE = Path(__file__).resolve().parent
CONSOLE = HERE.parents[1]
REPO = HERE.parents[3]

NO_MANAGED_SECRET = None        # RDS 관리형 마스터 시크릿이 없다
ACCOUNT = "111122223333"
REGION = "ap-northeast-2"
ENV = "example-env"
PREFIX = "example-db"
VPC = "vpc-0a1b2c3d4e5f60718"
VPC_CIDR = "100.64.0.0/16"
ARN = ":".join(["arn", "aws"])
REQUEST_ID = "0123456789abcdef0123456789abcdef"
OTHER_REQUEST_ID = "fedcba9876543210fedcba9876543210"
DEPLOYMENT_ID = "20261118T031500Z-1a2b3c"
NOW = "2026-11-18T03:15:00Z"
BY = "cognito:operator@example.com#0a1b2c3d"
ENGINES = ("postgresql", "mysql", "sqlserver")
STACK_KEYS = ("deployer", "bootstrap", "gateway", "harness", "executor", "workflow")
SUFFIX = {"deployer": "ai-deployer", "bootstrap": "bootstrap", "gateway": "gateway", "harness": "harness",
          "executor": "executor", "workflow": "workflow", "appsignals_mcp": "appsignals-mcp"}
SUBNETS = {"a": "subnet-0aaa0aaa0aaa0aaa0", "b": "subnet-0bbb0bbb0bbb0bbb0", "public": "subnet-0ccc0ccc0ccc0ccc0"}
WORKSPACE = "ws-0a1b2c3d-example"


# ───────────────────────────── 이름과 ARN ─────────────────────────────

def identifier(engine: str, prefix: str = PREFIX) -> str:
    return f"{prefix}-{engine}-cluster" if engine != "sqlserver" else f"{prefix}-sqlserver"


def endpoint(engine: str, prefix: str = PREFIX) -> str:
    return f"{identifier(engine, prefix)}.x0example.{REGION}.db.example.internal"


def secret_name(engine: str, prefix: str = PREFIX) -> str:
    return f"{prefix}/{engine}/master"


def secret_arn(name: str) -> str:
    return f"{ARN}:secretsmanager:{REGION}:{ACCOUNT}:secret:{name}-AbCdEf"


def stack_id(key: str, env: str = ENV, serial: str = "a1") -> str:
    return f"{ARN}:cloudformation:{REGION}:{ACCOUNT}:stack/{env}-{SUFFIX[key]}/0a1b2c3d-1111-4222-8333-abcdefabc0{serial}"


def role_arn(env: str = ENV) -> str:
    return f"{ARN}:iam::{ACCOUNT}:role/{env}-ai-deployer-StackOperationRole-EXAMPLE"


def approver_prefix(role: str) -> str:
    return f"{ARN}:sts::{ACCOUNT}:assumed-role/{role}/"


# ───────────────────────────── 컨텍스트 ─────────────────────────────

def ctx(mode: str = "web", **over) -> dict:
    out = {
        "env_name": ENV, "region": REGION, "console_infra_prefix": "dbops-monitoring", "mode": mode,
        "local_profile": None if mode == "web" else "example-profile",
        "cognito": {"user_pool_id": REGION + "_EXAMPLE", "client_id": "exampleclientid",
                    "approver_group": "dbops-approver"} if mode == "web" else None,
        "release_root": "/opt/example/app", "state_dir": "/var/lib/example/modules/ai-deploy",
        "python": "/opt/example/bin/python", "skip_agent": False,
    }
    out.update(over)
    return out


# ───────────────────────────── Facts ─────────────────────────────

def database(engine: str, prefix: str = PREFIX, **over) -> dict:
    out = {
        "identifier": identifier(engine, prefix),
        "kind": "rds_instance" if engine == "sqlserver" else "aurora_cluster",
        "engine_version": {"postgresql": "17.9", "mysql": "8.0.mysql_aurora.3.10.0", "sqlserver": "16.00"}[engine],
        "status": "available", "endpoint": endpoint(engine, prefix),
        "port": {"postgresql": 5432, "mysql": 3306, "sqlserver": 1433}[engine],
        "vpc_id": VPC, "subnet_ids": [SUBNETS["a"], SUBNETS["b"]],
        "security_group_ids": ["sg-0bbb0bbb0bbb0bbb0"], "master_username": "dbadmin",
        "managed_master_secret": NO_MANAGED_SECRET, "eligible": True, "reason": "",
    }
    out.update(over)
    return out


def base_exports(prefix: str = PREFIX, **over) -> dict:
    """기존 인프라 스택이 내보내는 다섯 Export (값은 facts() 의 DB · VPC 와 같다)."""
    owner = f"{ARN}:cloudformation:{REGION}:{ACCOUNT}:stack/{prefix}-base/0a1b2c3d-1111-4222-8333-abcdefabc0b1"
    values = {
        f"{prefix}-VpcId": VPC,
        f"{prefix}-PrivateSubnets": ",".join([SUBNETS["a"], SUBNETS["b"]]),
        f"{prefix}-postgresql-cluster-endpoint": endpoint("postgresql"),
        f"{prefix}-mysql-cluster-endpoint": endpoint("mysql"),
        f"{prefix}-sqlserver-endpoint": endpoint("sqlserver"),
    }
    values.update(over)
    return {name: {"value": value, "stack_id": owner} for name, value in values.items() if value is not None}


def secret(name: str, engine: str | None, source: str = "named", **over) -> dict:
    out = {"name": name, "arn": secret_arn(name), "kms": "default", "deleted": False,
           "owning_service": "rds" if source.startswith("rds") else None, "source": source, "engine": engine}
    out.update(over)
    return out


def facts(*, exports: str = "existing", **over) -> dict:
    """세 엔진이 한 VPC 에 있고 스택은 하나도 없는 환경. exports="none" 이면 기반 Export 가 없다 (published)."""
    out = {
        "identity": {"account_id": ACCOUNT, "arn": f"{ARN}:sts::{ACCOUNT}:assumed-role/{ENV}-console-web/i-0example",
                     "role_name": f"{ENV}-console-web", "partition": "aws"},
        "region": REGION,
        "stacks": {key: None for key in (*STACK_KEYS, "appsignals_mcp")},
        "exports": base_exports() if exports == "existing" else {},
        "databases": {engine: [database(engine)] for engine in ENGINES},
        "prefix_matches": {"clusters": [identifier("postgresql"), identifier("mysql")],
                           "instances": [identifier("sqlserver"), f"{PREFIX}-postgresql-1"],
                           "replication_groups": [f"{PREFIX}-valkey-cluster"]},
        "vpcs": {VPC: {"cidrs": [VPC_CIDR]}},
        "subnets": [
            {"id": SUBNETS["a"], "vpc_id": VPC, "az": REGION + "a", "cidr": "100.64.11.0/24", "route": "nat"},
            {"id": SUBNETS["b"], "vpc_id": VPC, "az": REGION + "b", "cidr": "100.64.12.0/24", "route": "nat"},
            {"id": SUBNETS["public"], "vpc_id": VPC, "az": REGION + "a", "cidr": "100.64.1.0/24", "route": "igw"},
        ],
        "security_groups": {"sg-0bbb0bbb0bbb0bbb0": {"ingress": [
            {"protocol": "-1", "from": None, "to": None, "cidrs": [VPC_CIDR], "groups": []}]}},
        "secrets": [secret(secret_name(engine), engine) for engine in ENGINES],
        "amp_workspaces": [{"id": WORKSPACE, "alias": f"{PREFIX}-amp", "status": "ACTIVE"}],
        "alarm_rule": None, "alarm_rules_enabled": [], "running_executions": None,
        "lambda": {"unreserved_concurrency": 998}, "agentcore_types_available": True,
        # 서비스 조사 후보: 이 콘솔이 설치한 클러스터가 없으면 빈 목록이다 (discovery._app_services)
        "app_services": [],
        "fetched_at": "2026-11-18T03:14:55Z",
    }
    out.update(over)
    return out


APP_ENVIRONMENT = "eks:example-eks/shop"
APP_SERVICES = ["shop-api", "shop-web"]


def reported(environment: str = APP_ENVIRONMENT, services=tuple(APP_SERVICES)) -> list:
    """facts["app_services"]: Application Signals 에 보고된 서비스 (한 환경)."""
    return [{"environment": environment, "services": list(services)}]


def app_option(environment: str = APP_ENVIRONMENT, services=tuple(APP_SERVICES), enabled: bool = True) -> dict:
    """초안의 app_services (서비스 조사 옵션)."""
    return {"enabled": enabled, "environment": environment, "services": list(services)}


def draft(**over) -> dict:
    out = {
        "engines": {engine: True for engine in ENGINES},
        "databases": {engine: identifier(engine) for engine in ENGINES},
        "target_source": "prefix",
        "infra_mode": "existing", "infra_prefix": PREFIX,
        "master_secrets": {engine: secret_name(engine) for engine in ENGINES},
        "db_users": {"readonly": "example_env_ro", "action": "example_env_act"},
        "network": {"subnet_ids": []},
        "metrics": {"amp_workspace_id": WORKSPACE, "label_mode": "cluster_endpoint", "redis_job": "redis"},
        "approval": {"iam_role_names": []}, "alarm_trigger": "DISABLED", "notify_email": "",
        "rerun_db_bootstrap": False,
        "app_services": {"enabled": False, "environment": "", "services": []},
        "more_action_dbs": {"databases": [], "master_secrets": []},
    }
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = {**out[key], **value}
        else:
            out[key] = value
    return out


def published_draft(prefix: str = PREFIX, **over) -> dict:
    base = {"infra_mode": "published", "infra_prefix": prefix,
            "network": {"subnet_ids": [SUBNETS["a"], SUBNETS["b"]]}}
    base.update(over)
    return draft(**base)


# ───────────────────────────── 스택과 기록 ─────────────────────────────

def stack(key: str, status: str = "CREATE_COMPLETE", *, with_role: bool = True, serial: str = "a1", **over) -> dict:
    out = {
        "name": f"{ENV}-{SUFFIX[key]}", "stack_id": stack_id(key, serial=serial), "status": status,
        "role_arn": role_arn() if with_role and key not in ("deployer", "appsignals_mcp") else None,
        "created": "2026-11-18T03:16:10Z", "updated": "2026-11-18T03:24:40Z",
        "parameters": {"EnvName": ENV}, "outputs": {},
        "tags": {"Project": "ai-dbops-workshop", "Component": "dbops-agent"},
    }
    if key == "bootstrap":
        out["parameters"].update({"InfraPrefix": PREFIX, "ReadonlyUsername": "example_env_ro",
                                  "ActionUsername": "example_env_act", "RunVersion": "1"})
        out["outputs"] = {"ArtifactsBucket": f"{ENV}-bootstrap-artifactsbucket-abc123example"}
    out.update(over)
    return out


def deployer_stack(*, token: str = REQUEST_ID, mode: str = "existing", prefix: str = PREFIX,
                   deployment_id: str = DEPLOYMENT_ID, status: str = "CREATE_COMPLETE", **over) -> dict:
    out = stack("deployer", status)
    out["parameters"] = {"EnvName": ENV, "DeploymentId": deployment_id, "JobToken": token, "InfraPrefix": prefix,
                         "PublishInfraExports": "true" if mode == "published" else "false"}
    out["outputs"] = {"StackOperationRoleArn": role_arn(), "InfraPrefix": prefix, "DeploymentId": deployment_id,
                      "InfraMode": mode}
    out["tags"] = {"Project": "ai-dbops-workshop", "Component": "dbops-agent-deployer",
                   "dbops:managed-by": "ai-deployer", "dbops:console-env": ENV, "dbops:deployment-id": deployment_id}
    out.update(over)
    return out


def deployed(**over) -> dict:
    """이 콘솔이 배포를 끝낸 상태의 facts["stacks"]."""
    out = {key: stack(key) for key in STACK_KEYS if key != "deployer"}
    out["deployer"] = deployer_stack()
    out["appsignals_mcp"] = None
    out.update(over)
    return out


def appsignals_stack(enable: str = "true", allowed: str = "eks:example-eks/shop") -> dict:
    return stack("appsignals_mcp", parameters={"EnvName": ENV, "EnableGatewayTarget": enable,
                                                 "AllowedEnvironments": allowed})


def owned_appsignals_stack(enable: str = "true", allowed: str = APP_ENVIRONMENT, **over) -> dict:
    """이 콘솔이 "서비스 조사" 로 만든 도구 스택: 배포 전용 역할이 붙어 있다 (기록에 id 가 있어야 owned 다)."""
    return stack("appsignals_mcp", role_arn=role_arn(), parameters={
        "EnvName": ENV, "EnableGatewayTarget": enable, "AllowedEnvironments": allowed}, **over)


def record(*, inputs="draft", stacks: dict | None = None, **over) -> dict:
    """SPEC 13.8. stacks 를 주면 그 스택들의 id 를 기록한다 (기본: deployed())."""
    stacks = deployed() if stacks is None else stacks
    ids = {key: (stacks.get(key) or {}).get("stack_id") for key in STACK_KEYS}
    extra = stacks.get("appsignals_mcp") or {}
    if extra.get("role_arn"):          # 이 콘솔이 만든 도구 스택만 기록에 있다 (다른 방법으로 만든 스택은 역할이 없다)
        ids["appsignals_mcp"] = extra.get("stack_id")
    out = {
        "schema": 1, "deployment_id": DEPLOYMENT_ID, "generation": 1, "env_name": ENV, "region": REGION,
        "account_id": ACCOUNT, "infra_prefix": PREFIX, "infra_mode": "existing", "phase": "deployed",
        "inputs": draft() if inputs == "draft" else inputs, "run_version": 1, "plan_digest": "9f2c" * 16,
        "created": {"at": NOW, "by": BY}, "updated": {"at": NOW, "by": BY},
        "stack_ids": ids, "started": [key for key in (*STACK_KEYS, "appsignals_mcp") if ids.get(key)],
        "tokens": [REQUEST_ID], "role_arn": role_arn(), "last_job": "20261118T031502Z-4d5e6f",
        "last_request": REQUEST_ID, "retained_buckets": [],
        "connection": {"ready": True, "targets": 4, "checked_at": NOW}, "recovered": False,
    }
    out.update(over)
    return out


def history_entry(*, users=("example_env_ro", "example_env_act"), deployment_id: str = "20261101T000000Z-aaaaaa",
                  bucket: str = "example-env-bootstrap-artifactsbucket-old") -> dict:
    """제거가 끝난 배포 (history/<id>.json): DB 계정과 버킷이 남았다."""
    out = record(deployment_id=deployment_id, phase="removing")
    out["removed"] = {"at": "2026-11-02T00:00:00Z", "by": BY}
    out["retained"] = {"buckets": [bucket], "notes": [], "db_users": [
        {"engine": engine, "endpoint": endpoint(engine), "users": list(users if engine != "sqlserver" else users[:1])}
        for engine in ENGINES]}
    return out


def result(action: str = "deploy", status: str = "succeeded", *, steps=None, request_id: str = REQUEST_ID, **over) -> dict:
    """SPEC 13.6 의 작업 결과. steps = [(id, status, stack_id 또는 None 또는 "absent")]."""
    rows = []
    for step_id, step_status, sid in steps or []:
        row = {"id": step_id, "title": step_id, "status": step_status, "started": NOW, "ended": NOW, "detail": "",
               "events": []}
        if sid != "absent":
            row["stack"] = {"name": f"{ENV}-{SUFFIX.get(step_id, step_id)}", "stack_id": sid, "status": "CREATE_COMPLETE"}
        rows.append(row)
    out = {"schema": 1, "request_id": request_id, "action": action, "status": status, "summary": "",
           "failed_step": None, "source_digest": "5b1f" * 16, "started": NOW, "ended": NOW, "steps": rows,
           "role_arn": role_arn(), "retained_buckets": [], "retained": None}
    out.update(over)
    return out


# ───────────────────────────── 고정 파일 읽기 ─────────────────────────────

class _CfnLoader(yaml.SafeLoader):
    """CloudFormation 의 짧은 태그(!Sub, !Ref …)를 그대로 넘기는 로더."""


def _any_tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


_CfnLoader.add_multi_constructor("!", _any_tag)

TEMPLATES = {"bootstrap": "ai-agent/bootstrap/template.yaml", "gateway": "ai-agent/gateway/template.yaml",
             "harness": "ai-agent/harness-project/template.yaml", "executor": "ai-agent/executor/template.yaml",
             "workflow": "ai-agent/workflow/template.yaml",
             "appsignals_mcp": "ai-agent/appsignals-mcp/template.yaml"}       # 서비스 조사 도구 (선택 스택)


def frozen_text(relpath: str) -> str:
    return (REPO / relpath).read_text(encoding="utf-8")


def frozen_template(key: str) -> dict:
    return load_safe_yaml(frozen_text(TEMPLATES[key]), _CfnLoader)


def load_by_path(name: str, relpath: str):
    """고정된 모듈을 경로로 불러온다 (그 디렉터리를 sys.path 에 넣지 않는다)."""
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True      # 고정 디렉터리에 __pycache__ 를 남기지 않는다
    try:
        spec = importlib.util.spec_from_file_location(name, REPO / relpath)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    return module


ANCHORED_ACCOUNT = re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z])")


def clone(value):
    return copy.deepcopy(value)
