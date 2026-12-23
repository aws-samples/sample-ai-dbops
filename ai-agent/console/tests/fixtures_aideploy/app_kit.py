"""
AI 스택 배포(aideploy) 의 HTTP 서비스(app.py, routes.py, link.py, jobs.py) 시험 도구: 협력 객체의 대역과 합성 값.

실제 계정에서 가져온 값은 없다. 계정 ID 는 자리표시자이고 ARN 은 실행 시점에 조각을 이어 만든다.
대역은 SPEC 13.9 의 인터페이스만 흉내 낸다 (실제 model / plan / store / discovery / preflight / cfn 은 각 패키지의 시험과
통합 시험이 본다). FileStore 는 실제 파일을 쓴다: "GET 은 상태 디렉터리를 바꾸지 않는다" 를 바이트 단위로 확인하기 위해서다.
"""

import copy
import email.message
import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONSOLE = HERE.parents[1]
if str(CONSOLE) not in sys.path:
    sys.path.insert(0, str(CONSOLE))

import module_gateway  # noqa: E402
from aideploy import app as app_mod  # noqa: E402
from aideploy import contract, jobs as jobs_mod, link as link_mod  # noqa: E402
from aideploy import plan as real_plan  # noqa: E402

ENV = "example-env"
REGION = "ap-northeast-2"
ACCOUNT = "111122223333"
PREFIX = "example-db"
CONSOLE_PREFIX = "dbops-monitoring"
ARN = ":".join(["arn", "aws"])
CALLER = f"{ARN}:sts::{ACCOUNT}:assumed-role/{ENV}-console-web/i-0abc0abc0abc0abc0"
ROLE_ARN = f"{ARN}:iam::{ACCOUNT}:role/{ENV}-ai-deployer-StackOperationRole-EXAMPLE"
# 작업 요청 ID (32 자리 16 진수) 시험값 — 자격 증명이 아니다
JOB_ID_HEX = "0123456789abcdef0123456789abcdef"
OTHER_JOB_ID_HEX = "fedcba9876543210fedcba9876543210"
TOKEN = JOB_ID_HEX
OTHER_TOKEN = OTHER_JOB_ID_HEX
NO_MANAGED_SECRET = None        # RDS 관리형 마스터 시크릿이 없다
FAKE_ID_JWT = "x"               # 세션에 든 ID 토큰 자리표시자 (서명된 JWT 가 아니다)
DEPLOYMENT = "20261118T031500Z-1a2b3c"
NOW = 1_795_000_000.0
INSTALLER = {"sub": "0a1b2c3d-0000-1111-2222-3333aaaa5555", "email": "operator@example.com",
             "cognito:groups": ["dbops-installers"]}
VIEWER = {"sub": "9f8e7d6c-0000-1111-2222-3333bbbb5555", "email": "viewer@example.com", "cognito:groups": []}
FORBIDDEN = "AI 스택을 배포·제거할 권한이 없습니다 (dbops-installers 그룹 사용자만 할 수 있습니다)."
ANCHORED_ACCOUNT = re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z])")

DRAFT = {
    "engines": {"postgresql": True, "mysql": True, "sqlserver": True},
    "databases": {"postgresql": f"{PREFIX}-postgresql-cluster", "mysql": f"{PREFIX}-mysql-cluster",
                  "sqlserver": f"{PREFIX}-sqlserver"},
    "target_source": "prefix",
    "infra_mode": "existing", "infra_prefix": PREFIX,
    "master_secrets": {"postgresql": f"{PREFIX}/postgresql/master", "mysql": f"{PREFIX}/mysql/master",
                       "sqlserver": f"{PREFIX}/sqlserver/master"},
    "db_users": {"readonly": "example_env_ro", "action": "example_env_act"},
    "network": {"subnet_ids": []},
    "metrics": {"amp_workspace_id": "ws-0a1b2c3d-example", "label_mode": "cluster_endpoint", "redis_job": "redis"},
    "approval": {"iam_role_names": []}, "alarm_trigger": "DISABLED", "notify_email": "",
    "rerun_db_bootstrap": False,
    "app_services": {"enabled": False, "environment": "", "services": []},
    "more_action_dbs": {"databases": [], "master_secrets": []},
}


def leaks(value) -> list[str]:
    """브라우저로 나가는 응답에 남으면 안 되는 것. 비어 있어야 통과."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    found = []
    if ACCOUNT in text or ANCHORED_ACCOUNT.search(text):
        found.append("account")
    if re.search(r":[0-9]{12}:", text):
        found.append("arn_account")
    return found


def stack_id(key: str, serial: int = 1, env: str = ENV) -> str:
    return (f"{ARN}:cloudformation:{REGION}:{ACCOUNT}:stack/{contract.stack_name(env, key)}/"
            f"0000000{serial}-aaaa-bbbb-cccc-0123456789ab")


def stack(key: str, status: str = "CREATE_COMPLETE", *, role=ROLE_ARN, token: str = TOKEN, serial: int = 1,
          env: str = ENV, ours: bool = True, deployment: str = DEPLOYMENT) -> dict:
    """StackInfo (SPEC 13.4). 배포 스택은 태그와 출력으로, AI 스택은 서비스 역할로 이 기능의 것임을 보인다."""
    info = {"name": contract.stack_name(env, key), "stack_id": stack_id(key, serial, env), "status": status,
            "role_arn": None, "created": "2026-11-18T03:16:10Z", "updated": "2026-11-18T03:24:40Z",
            "parameters": {}, "outputs": {}, "tags": {"Project": "ai-dbops-workshop"}}
    if key == contract.DEPLOYER_KEY:
        info["parameters"] = {contract.PARAM_JOB_TOKEN: token, "EnvName": env}
        info["outputs"] = {contract.OUT_ROLE_ARN: ROLE_ARN, contract.OUT_INFRA_PREFIX: PREFIX,
                           contract.OUT_INFRA_MODE: "existing", contract.OUT_DEPLOYMENT_ID: deployment}
        if ours:
            info["tags"] = {**contract.FIXED_TAGS, contract.TAG_MANAGED_BY: contract.MANAGED_BY,
                            contract.TAG_CONSOLE_ENV: env, contract.TAG_DEPLOYMENT_ID: deployment}
    elif key in contract.STACK_KEYS:
        info["role_arn"] = role
    return info


def all_stacks(**overrides) -> dict:
    """여섯 스택이 모두 있고 완료된 상태. overrides: {key: StackInfo 또는 None}."""
    stacks = {key: stack(key) for key in contract.MANAGED_KEYS}
    stacks[contract.APPSIGNALS_KEY] = None
    stacks.update(overrides)
    return stacks


def no_stacks() -> dict:
    return {key: None for key in (*contract.MANAGED_KEYS, contract.APPSIGNALS_KEY)}


def record_for(stacks: dict, *, token: str = TOKEN, inputs=DRAFT, phase: str = "deployed", last_request: str = TOKEN,
               deployment: str = DEPLOYMENT) -> dict:
    """주어진 스택들을 가진 배포 기록 (SPEC 13.8)."""
    ids = {key: (stacks.get(key) or {}).get("stack_id") for key in contract.MANAGED_KEYS}
    return {"schema": 1, "deployment_id": deployment, "generation": 1, "env_name": ENV, "region": REGION,
            "account_id": ACCOUNT, "infra_prefix": PREFIX, "infra_mode": "existing", "phase": phase,
            "inputs": copy.deepcopy(inputs), "run_version": 1, "plan_digest": "9f" * 32,
            "created": {"at": "2026-11-18T03:15:00Z", "by": "cognito:operator@example.com#0a1b2c3d"},
            "updated": {"at": "2026-11-18T03:27:05Z", "by": "cognito:operator@example.com#0a1b2c3d"},
            "stack_ids": ids, "started": [key for key in contract.MANAGED_KEYS if ids[key]], "tokens": [token],
            "role_arn": ROLE_ARN, "last_job": None, "last_request": last_request, "retained_buckets": [],
            "connection": {"ready": False, "targets": 0, "checked_at": None}, "recovered": False}


def result_for(request_id: str, action: str = "deploy", status: str = "succeeded", steps=None, **extra) -> dict:
    """작업 결과 파일 (SPEC 13.6)."""
    names = contract.DEPLOY_STEPS if action == "deploy" else contract.REMOVE_STEPS
    if steps is None:
        steps = [{"id": name, "title": contract.STEP_TITLES[name], "status": "succeeded", "detail": "", "events": [],
                  "stack": ({"name": contract.stack_name(ENV, name), "stack_id": stack_id(name),
                             "status": "CREATE_COMPLETE"} if name in contract.MANAGED_KEYS else None)}
                 for name in names]
    return {"schema": 1, "request_id": request_id, "action": action, "status": status, "summary": "", "failed_step": None,
            "source_digest": "5b" * 32, "started": "2026-11-18T03:15:02Z", "ended": "2026-11-18T03:27:05Z",
            "steps": steps, "role_arn": ROLE_ARN, "retained_buckets": [], "retained": None, **extra}


def database(engine: str, identifier: str, **extra) -> dict:
    return {"identifier": identifier, "kind": "rds_instance" if engine == "sqlserver" else "aurora_cluster",
            "engine_version": "17.9", "status": "available", "endpoint": f"{identifier}.x.example.internal",
            "port": contract.ENGINE_PORTS[engine], "vpc_id": "vpc-0a1b2c3d4e5f60718",
            "subnet_ids": ["subnet-0aaa0aaa0aaa0aaa0"], "security_group_ids": ["sg-0bbb0bbb0bbb0bbb0"],
            "master_username": "admin", "managed_master_secret": NO_MANAGED_SECRET, "eligible": True, "reason": "", **extra}


def facts(stacks: dict | None = None, **extra) -> dict:
    """Facts (SPEC 13.3) 의 이 패키지가 읽는 부분."""
    secrets = [{"name": f"{PREFIX}/{engine}/master", "arn": f"{ARN}:secretsmanager:{REGION}:{ACCOUNT}:secret:{PREFIX}/{engine}/master-AbCdEf",
                "kms": "default", "deleted": False, "owning_service": None, "source": "named", "engine": engine}
               for engine in contract.ENGINES]
    return {"identity": {"account_id": ACCOUNT, "arn": CALLER, "role_name": f"{ENV}-console-web", "partition": "aws"},
            "region": REGION, "stacks": copy.deepcopy(stacks if stacks is not None else no_stacks()),
            "exports": {}, "databases": {engine: [database(engine, DRAFT["databases"][engine])] for engine in contract.ENGINES},
            "prefix_matches": {"clusters": [], "instances": [], "replication_groups": []},
            "secrets": secrets, "amp_workspaces": [{"id": "ws-0a1b2c3d-example", "alias": f"{PREFIX}-amp", "status": "ACTIVE"}],
            "fetched_at": "2026-11-18T03:14:55Z", **extra}


def aws_failure(operation: str = "DescribeStacks", code: str = "AccessDenied"):
    """botocore ClientError. 문장에는 실제처럼 계정 ID 와 역할 ARN 이 들어 있다 (응답에 나오면 안 된다)."""
    from botocore.exceptions import ClientError
    message = (f"User: {CALLER} is not authorized to perform: cloudformation:{operation} on resource: "
               f"{stack_id('bootstrap')} in account {ACCOUNT}")
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class AwsError(Exception):
    """aideploy.discovery.AwsError 와 같은 모양 (이름과 속성으로 알아본다)."""

    def __init__(self, operation: str, code: str):
        self.operation, self.code, self.text = operation, code, f"{operation}: {code}"
        super().__init__(f"{self.text} — {CALLER} in account {ACCOUNT}")


# ───────────────────────────── 대역 ─────────────────────────────

class FakeCfn:
    """cfn.Cfn 의 describe 만. 이름으로 찾는다."""

    def __init__(self, stacks: dict | None = None):
        self.stacks = stacks if stacks is not None else no_stacks()
        self.calls, self.error = [], None

    def describe(self, name_or_id: str):
        self.calls.append(name_or_id)
        if self.error is not None:
            raise self.error
        for info in self.stacks.values():
            if info and name_or_id in (info["name"], info["stack_id"]):
                return copy.deepcopy(info)
        return None


class FakeDiscovery:
    def __init__(self, cfn: FakeCfn):
        self.cfn, self.calls, self.error, self.extra = cfn, [], None, {}
        self.account = ACCOUNT          # 이 콘솔의 자격 증명이 속한 계정 (STS 가 답하는 값)

    def facts(self, env_name, infra_prefix=None, *, typed_secret_names=(), refresh=False):
        self.calls.append({"env": env_name, "prefix": infra_prefix, "typed": tuple(typed_secret_names), "refresh": refresh})
        if self.error is not None:
            raise self.error
        return facts(self.cfn.stacks, **self.extra)

    def identity(self):
        self.calls.append({"identity": True})
        if self.error is not None:
            raise self.error
        return {"account_id": self.account, "arn": CALLER, "role_name": f"{ENV}-console-web", "partition": "aws"}

    def network(self, vpc_id):
        self.calls.append({"network": vpc_id})
        if self.error is not None:
            raise self.error
        return {"vpc": {"id": vpc_id, "cidrs": ["100.64.0.0/16"]},
                "subnets": [{"id": "subnet-0aaa0aaa0aaa0aaa0", "az": f"{REGION}a", "cidr": "100.64.11.0/24",
                             "route": "nat", "selectable": True}]}


class ShapeError(ValueError):
    """model.DraftShapeError 와 같은 모양: errors 속성이 있는 ValueError."""

    def __init__(self, errors):
        super().__init__(f"draft shape for {CALLER}")
        self.errors = errors


class FakeModel:
    """model 모듈 대역: 모양 오류(예외, 실제 model.DraftShapeError 와 같은 모양), 항목 오류, 허용 모양을 벗어난 값(ValueError)."""

    def __init__(self):
        self.calls = []

    @staticmethod
    def prefix_options(databases, facts_, ctx, engines=None):
        return {"existing": [PREFIX], "suggested_published": "example"}

    @staticmethod
    def default_subnets(selected, facts_):
        return ["subnet-0aaa0aaa0aaa0aaa0"]

    @staticmethod
    def service_choices(facts_, ctx, record):
        """실제 model.service_choices 와 같은 모양: 조회하지 못했으면 None, 아니면 환경별 서비스 이름."""
        rows = facts_.get("app_services")
        if not isinstance(rows, list):
            return None
        return [{"environment": row["environment"], "namespace": row["environment"].split("/", 1)[1],
                 "services": sorted(row["services"])} for row in rows]

    def validate_draft(self, raw, ctx):
        self.calls.append("validate_draft")
        errors = []
        if not isinstance(raw, dict):
            errors, raw = [{"field": "", "message": "객체가 아닙니다."}], {}
        errors += [{"field": key, "message": "모르는 항목입니다."} for key in raw if key not in DRAFT]
        draft = {**copy.deepcopy(DRAFT), **{key: copy.deepcopy(value) for key, value in raw.items() if key in DRAFT}}
        if not isinstance(draft["rerun_db_bootstrap"], bool):
            errors.append({"field": "rerun_db_bootstrap", "message": "true 또는 false 여야 합니다."})
        if errors:
            raise ShapeError(errors)
        users = draft["db_users"] if isinstance(draft["db_users"], dict) else {}
        if not contract.DB_USER_RE.fullmatch(str(users.get("readonly", ""))):
            errors.append({"field": "db_users.readonly", "message": "소문자로 시작하는 2~32자의 소문자·숫자·밑줄이어야 합니다."})
        secrets = draft["master_secrets"] if isinstance(draft["master_secrets"], dict) else {}
        errors += [{"field": f"master_secrets.{engine}", "message": "마스터 시크릿을 선택하세요."}
                   for engine in contract.ENGINES if not secrets.get(engine)]      # 실제 model 처럼: 비어 있으면 오류
        return draft, errors

    def typed_secret_names(self, draft, facts_):
        known = {item["name"] for item in facts_.get("secrets") or []}
        return sorted(name for name in draft["master_secrets"].values() if name and name not in known)

    def resolve(self, draft, facts_, ctx, record, history):
        self.calls.append("resolve")
        draft, errors = self.validate_draft(draft, ctx)
        if not errors and not contract.VALUE_RE.fullmatch(draft["metrics"]["redis_job"]):
            raise ValueError(f"REDIS_JOB outside the value pattern for {CALLER}")
        exists = any(app_mod.exists(facts_["stacks"].get(key)) for key in contract.MANAGED_KEYS)
        version = (record or {}).get("run_version") or 0
        if record is None or draft["rerun_db_bootstrap"]:
            version += 1
        resolved = {"infra_mode": draft["infra_mode"] or "existing", "infra_prefix": draft["infra_prefix"] or PREFIX,
                    "prefix_locked": exists, "existing_prefixes": [PREFIX], "harness_name": "example_env",
                    "immutable": ["databases", "infra_mode", "infra_prefix", "master_secrets", "db_users", "network"] if exists else [],
                    "master_secret_arns": {item["engine"]: item["arn"] for item in facts_["secrets"] if item.get("engine")},
                    "run_version": version, "generation": len(history) + 1}
        return {**draft, "resolved": resolved}, errors

    def default_draft(self, ctx, facts_, history):
        self.calls.append("default_draft")
        draft = copy.deepcopy(DRAFT)
        draft["master_secrets"] = {engine: "" for engine in contract.ENGINES}
        if history:                    # 이전 배포의 계정이 DB 에 남아 있다: 다음 세대의 이름
            draft["db_users"] = {name: f"{value}_g{len(history) + 1}" for name, value in draft["db_users"].items()}
        return draft

    @staticmethod
    def scrub(value, account_id):
        if isinstance(value, str):
            return value.replace(account_id, "***")
        if isinstance(value, dict):
            return {key: FakeModel.scrub(item, account_id) for key, item in value.items()}
        if isinstance(value, list):
            return [FakeModel.scrub(item, account_id) for item in value]
        return value


class FakePlan:
    """plan 모듈 대역. build_request 는 값을 검사하지 않는다: 검사는 app.assert_request 가 하는지 본다."""

    def __init__(self):
        self.calls, self.refuse_request = [], False

    def build_plan(self, inputs, facts_, ctx, record):
        self.calls.append(("build_plan", copy.deepcopy(record)))
        resolved = inputs["resolved"]
        return {"action": "deploy", "env_name": ctx["env_name"], "infra_prefix": resolved["infra_prefix"],
                "infra_mode": resolved["infra_mode"], "operation": "create" if record is None else "update",
                "stacks": [{"key": key, "name": contract.stack_name(ctx["env_name"], key)} for key in contract.MANAGED_KEYS],
                "parameters": {"bootstrap": {"POSTGRESQL_MASTER_SECRET_ARN": resolved["master_secret_arns"]["postgresql"]}},
                "notify_email": inputs["notify_email"] or None, "confirm_text": ctx["env_name"]}

    @staticmethod
    def record_engines(facts_, record):
        """이 배포가 쓰는 엔진. 기록과 스택만 보는 규칙이라 실제 plan.record_engines 를 그대로 쓴다."""
        return real_plan.record_engines(facts_, record)

    # 기록에 적는 추가 조치 대상 (같은 엔진의 다른 DB): 값만 옮기는 규칙이라 실제 plan 의 것을 그대로 쓴다
    extra_rows = staticmethod(real_plan.extra_rows)
    merged_extra_rows = staticmethod(real_plan.merged_extra_rows)
    extra_account_rows = staticmethod(real_plan.extra_account_rows)

    @staticmethod
    def leftovers(record):
        """기록만 보고 아는, 그 배포가 남긴 것 (실제 plan.leftovers 와 같은 모양)."""
        record = record or {}
        kept = record.get("retained") if isinstance(record.get("retained"), dict) else {}
        users = [copy.deepcopy(row) for row in kept.get("db_users") or []]
        inputs = record.get("inputs") or {}
        if "bootstrap" in (record.get("started") or []) and not users and inputs:
            users = [{"engine": engine, "identifier": inputs["databases"][engine], "endpoint": "",
                      "users": [inputs["db_users"]["readonly"], *([] if engine == "sqlserver" else [inputs["db_users"]["action"]])]}
                     for engine in contract.ENGINES]
        buckets = [*(kept.get("buckets") or []), *[b for b in record.get("retained_buckets") or [] if b not in (kept.get("buckets") or [])]]
        return {"buckets": buckets, "db_users": users}

    def build_removal_plan(self, facts_, ctx, record):
        self.calls.append(("build_removal_plan", copy.deepcopy(record)))
        users = (record.get("inputs") or {}).get("db_users") or {}
        return {"action": "remove", "env_name": ctx["env_name"],
                "stacks": [{"key": key, "name": contract.stack_name(ctx["env_name"], key), "operation": "delete"}
                           for key in contract.REMOVE_STEPS if key in contract.MANAGED_KEYS],
                # 실제 plan.retained_resources 와 같은 모양: 엔드포인트(호스트 이름)가 들어 있다 (브라우저로는 나가면 안 된다)
                "retained": {"buckets": [f"{ENV}-bootstrap-artifactsbucket-example"],
                             "db_users": [{"engine": "postgresql", "endpoint": f"{PREFIX}-postgresql-cluster.x.example.internal",
                                           "users": [name for name in (users.get("readonly"), users.get("action")) if name]}],
                             "notes": ["S3 버킷은 남습니다."]},
                "confirm_text": "delete " + ctx["env_name"]}

    @staticmethod
    def plan_digest(plan, facts_):
        state = {key: [(info or {}).get("stack_id"), (info or {}).get("status")] for key, info in facts_["stacks"].items()}
        return hashlib.sha256(json.dumps([plan, state], sort_keys=True).encode()).hexdigest()

    def _header(self, action, facts_, ctx, record, request_id, requested_by, now):
        state = ctx["state_dir"]
        return {"schema": 1, "request_id": request_id, "action": action, "deployment_id": record["deployment_id"],
                "requested_by": requested_by, "requested_at": now, "env_name": ctx["env_name"], "region": ctx["region"],
                "infra_prefix": record["infra_prefix"],
                "expect": {"account_id": facts_["identity"]["account_id"], "stack_ids": dict(record["stack_ids"]),
                           "started": list(record["started"]), "tokens": list(record["tokens"])},
                "paths": {"result": os.path.join(state, "results", request_id + ".json"),
                          "lock": os.path.join(state, "run.lock")}}

    def build_request(self, plan, inputs, facts_, ctx, record, *, request_id, requested_by, now):
        self.calls.append(("build_request", copy.deepcopy(record)))
        if self.refuse_request:
            raise ValueError(f"unusable value in a request for {CALLER}")
        request = self._header("deploy", facts_, ctx, record, request_id, requested_by, now)
        common = {"ENV_NAME": ctx["env_name"], "INFRA_PREFIX": record["infra_prefix"]}
        request["steps"] = [{"id": key, "title": contract.STEP_TITLES[key], "stack": contract.stack_name(ctx["env_name"], key),
                             "script": contract.SCRIPTS[key], "timeout_s": 900, "env": dict(common)}
                            for key in contract.STACK_KEYS]
        request["steps"][-1]["env"].update(ALARM_TRIGGER_STATE=inputs["alarm_trigger"])
        if inputs["notify_email"]:
            request["steps"][-1]["env"]["NOTIFY_EMAIL"] = inputs["notify_email"]
        request["deployer_stack"] = {"name": contract.stack_name(ctx["env_name"], "deployer"),
                                     "parameters": {"EnvName": ctx["env_name"], "JobToken": request_id},
                                     "tags": {contract.TAG_CONSOLE_ENV: ctx["env_name"]}}
        return request

    def build_removal_request(self, plan, facts_, ctx, record, *, request_id, requested_by, now):
        self.calls.append(("build_removal_request", copy.deepcopy(record)))
        request = self._header("remove", facts_, ctx, record, request_id, requested_by, now)
        request["stacks"] = [{"key": key, "name": contract.stack_name(ctx["env_name"], key),
                              "stack_id": record["stack_ids"].get(key), "timeout_s": 900}
                             for key in contract.REMOVE_STEPS if key in contract.MANAGED_KEYS]
        return request

    def adopted_record(self, facts_, ctx, previous, history, *, now, by):
        self.calls.append(("adopted_record", copy.deepcopy(previous)))
        stacks = facts_["stacks"]
        deployer = stacks["deployer"]
        # 실제 plan.adopted_record 와 같은 순서: 출력 → 파라미터 → 태그 (롤백된 배포 스택에는 출력이 없다)
        deployment = (deployer["outputs"].get(contract.OUT_DEPLOYMENT_ID) or deployer["parameters"].get("DeploymentId")
                      or deployer["tags"].get(contract.TAG_DEPLOYMENT_ID))
        prefix = deployer["outputs"].get(contract.OUT_INFRA_PREFIX) or deployer["parameters"].get("InfraPrefix")
        if not deployment or not prefix:
            raise ValueError(f"nothing to adopt in {deployer['stack_id']}")
        record = record_for(stacks, token=deployer["parameters"][contract.PARAM_JOB_TOKEN], inputs=None,
                            deployment=deployment)
        record.update(infra_prefix=prefix, recovered=True,
                      created={"at": now, "by": by}, updated={"at": now, "by": by}, last_request=None)
        if previous is not None:
            record.update(inputs=copy.deepcopy(previous.get("inputs")), generation=previous.get("generation"))
        return record


class FakePreflight:
    def __init__(self):
        self.calls = []
        self.checks = [{"id": "P04", "severity": "ok", "title": "스택 상태", "detail": "문제 없음", "field": None}]
        self.removal_checks = [{"id": "R01", "severity": "ok", "title": "소유", "detail": "문제 없음", "field": None}]

    def run(self, inputs, facts_, ctx, record, history, *, probes=None):
        self.calls.append("run")
        return copy.deepcopy(self.checks)

    def run_removal(self, facts_, ctx, record, *, probes=None):
        self.calls.append("run_removal")
        return copy.deepcopy(self.removal_checks)


class FileStore:
    """store.Store 대역. 같은 배치(SPEC 2.3)로 실제 파일을 쓴다. 읽기는 아무것도 만들지 않는다."""

    def __init__(self, state_dir):
        self.root, self.calls = str(state_dir), []

    def path(self, name):
        return os.path.join(self.root, {"lock": "run.lock", "jobs_root": "jobs", "results": "results"}[name])

    @staticmethod
    def _read(path):
        try:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return None

    def _write(self, relpath, value):
        path = os.path.join(self.root, relpath)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True)
        os.chmod(path, 0o600)
        return path

    def load_draft(self):
        return self._read(os.path.join(self.root, "draft.json"))

    def load_record(self):
        return self._read(os.path.join(self.root, "deployment.json"))

    def read_result(self, request_id):
        return self._read(os.path.join(self.root, "results", f"{request_id}.json"))

    def view_record(self):
        record = self.load_record()
        if record is None:
            return None
        result = self.read_result(record.get("last_request") or "none")
        if result and result.get("action") == "deploy":
            for step in result.get("steps") or []:
                if step["id"] in contract.MANAGED_KEYS and step["status"] in ("running", "succeeded", "failed"):
                    record["stack_ids"][step["id"]] = (step.get("stack") or {}).get("stack_id")
                    if step["id"] not in record["started"]:
                        record["started"].append(step["id"])
            record["role_arn"] = result.get("role_arn") or record.get("role_arn")
        if result:
            record["retained_buckets"] = [*record.get("retained_buckets", []),
                                          *[name for name in result.get("retained_buckets") or []
                                            if name not in record.get("retained_buckets", [])]]
        return record

    def effective_prefix(self, env_name, region):
        record = self.load_record()
        if not record or record.get("env_name") != env_name or record.get("region") != region:
            return None
        return record.get("infra_prefix")

    def history(self):
        try:
            names = sorted(os.listdir(os.path.join(self.root, "history")))
        except OSError:
            return []
        return [self._read(os.path.join(self.root, "history", name)) for name in names]

    def save_draft(self, draft):
        self.calls.append("save_draft")
        self._write("draft.json", draft)

    def save_record(self, record):
        self.calls.append(("save_record", record.get("phase")))
        self._write("deployment.json", record)

    def archive_record(self, record):
        self.calls.append("archive_record")
        self._write(os.path.join("history", record["deployment_id"] + ".json"), record)
        try:
            os.unlink(os.path.join(self.root, "deployment.json"))
        except FileNotFoundError:
            pass

    def save_app_services(self, namespace, names):
        self.calls.append("save_app_services")
        self._write("app_services.json", {"version": 1, "namespace": namespace, "target_prefix": "svc-",
                                          "services": [{"name": name, "depends_on": [], "stores": []} for name in names]})

    def clear_app_services(self):
        self.calls.append("clear_app_services")
        try:
            os.unlink(os.path.join(self.root, "app_services.json"))
        except FileNotFoundError:
            pass

    def write_request(self, request):
        self.calls.append("write_request")
        relpath = os.path.join("requests", request["request_id"] + ".json")
        if os.path.exists(os.path.join(self.root, relpath)):
            raise FileExistsError(relpath)
        return self._write(relpath, request)

    def write_result(self, result):
        """러너가 하는 일 (시험이 대신 쓴다)."""
        return self._write(os.path.join("results", result["request_id"] + ".json"), result)


class FakeJobs:
    """jobs.JobRunner 대역. finish() 는 설치 콘솔의 Jobs 처럼 작업 기록이 아직 running 인 동안 콜백을 부른다."""

    def __init__(self, store: FileStore | None = None):
        self.store, self.records, self.current, self.lock = store, [], None, False
        self.callbacks, self.status_seen_by_callback, self.refuse = {}, {}, None

    def running(self):
        return self.current or ("orphan" if self.lock else None)

    def start(self, kind, title, argv, *, meta, secret_values=(), on_exit=None):
        if self.store is not None:
            self.store.calls.append("start_job")
        if self.refuse is not None:
            raise self.refuse
        if self.running():
            raise jobs_mod.JobBusy("job running")
        job_id = "20261118T0315%02dZ-4d5e6f" % (len(self.records) + 2)
        job = {"id": job_id, "kind": kind, "title": title, "argv": list(argv), "status": "running",
               "started": "2026-11-18T03:15:02Z", "ended": None, "exit_code": None, "step": None,
               "meta": dict(meta), "pgid": 4242, "secret_values": tuple(secret_values)}
        self.records.insert(0, job)
        self.current, self.callbacks[job_id] = job_id, on_exit
        return copy.deepcopy(job)

    def finish(self, code: int, status: str | None = None):
        job = self.records[0]
        callback = self.callbacks.pop(job["id"])
        self.status_seen_by_callback[job["id"]] = job["status"]
        if callback:
            callback(code)
        job.update(status=status or ("succeeded" if code == 0 else "failed"), exit_code=code, ended="2026-11-18T03:27:05Z")
        self.current = None

    def get(self, job_id):
        return next((copy.deepcopy(job) for job in self.records if job["id"] == job_id), None)

    def list(self):
        return copy.deepcopy(self.records)

    def log(self, job_id, offset):
        text = "[1/9] 사전 확인\n계정 *** 확인\n"
        return {"text": text[offset:], "next": max(offset, len(text))}

    def cancel(self, job_id):
        if self.current != job_id:
            raise jobs_mod.JobNotRunning("not running")
        self.records[0]["status"] = "cancelling"
        return copy.deepcopy(self.records[0])


class FakeBackend:
    """server.Backend 대역. 만들 때의 접두사를 기억한다 (Backend 는 전역 INFRA_PREFIX 를 읽는다)."""

    made = 0
    fail = None

    def __init__(self, state: dict | None = None):
        type(self).made += 1
        if type(self).fail is not None:
            raise type(self).fail
        self.prefix = state["INFRA_PREFIX"] if state is not None else None
        self.targets = [{"target_id": f"{PREFIX}-postgresql-cluster"}, {"target_id": f"{PREFIX}-mysql-cluster"}]
        self.me = {"Account": ACCOUNT, "Arn": CALLER}
        self.agent = type("Agent", (), {"amp_endpoint": "https://aps.example.internal/ws", "harness_arn": None})()


class SpyLink(link_mod.Link):
    """reload 호출을 세는 Link."""

    def __init__(self, state, *, skip_agent=False, clock=lambda: NOW):
        super().__init__(state, skip_agent=skip_agent, clock=clock)
        self.reloads = []

    def reload(self, infra_prefix=None, disconnect=False):
        self.reloads.append((infra_prefix, disconnect))
        return super().reload(infra_prefix, disconnect)


class SpyModules(module_gateway.Modules):
    """실제 권한 규칙 + roles() 호출 기록 (웹 모드에서 roles(None) 을 부르지 않는지 본다)."""

    def __init__(self, config=None):
        super().__init__(config or {})
        self.asked = []

    def roles(self, claims=None):
        self.asked.append(claims)
        return super().roles(claims)


class FakeWeb:
    """web_auth.WebAuth 에서 서버와 이 패키지가 쓰는 것만."""

    public_host = "console.example.com"
    origin = "https://console.example.com"
    approver_group = "dbops-approver"

    def __init__(self):
        self.sessions = {"s" * 24: {"id_token": FAKE_ID_JWT, "claims": INSTALLER, "exp": NOW + 3600},
                         "v" * 24: {"id_token": FAKE_ID_JWT, "claims": VIEWER, "exp": NOW + 3600}}

    def session(self, sid):
        return self.sessions.get(sid or "")

    @staticmethod
    def who(claims):
        return f"cognito:{claims['email']}#{claims['sub'][:8]}"

    @staticmethod
    def is_approver(claims):
        return False


class FakeHandler:
    """server.Handler 에서 이 패키지가 쓰는 것만: path, headers, sess, command, _json, _body, close_connection."""

    def __init__(self, method: str, path: str, body=None, *, sess=None, origin=None, raw: bytes | None = None,
                 content_type: str | None = "application/json", headers=()):
        self.command, self.path, self.sess, self.close_connection = method, path, sess, False
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        self.headers = email.message.Message()
        if method == "POST" or data:
            self.headers["Content-Length"] = str(len(data))
            if content_type:
                self.headers["Content-Type"] = content_type
        if origin:
            self.headers["Origin"] = origin
        for name, value in headers:
            del self.headers[name]
            self.headers[name] = value
        self.rfile, self.sent, self.fail_send = io.BytesIO(data), [], None

    def _json(self, code, obj):
        if self.fail_send is not None:
            raise self.fail_send
        self.sent.append((code, json.loads(json.dumps(obj, ensure_ascii=False, default=str))))

    def _body(self):          # server.Handler._body 와 같은 규칙
        n = int(self.headers.get("Content-Length") or 0)
        if n > 16 * 1024:
            raise ValueError("body too large")
        if n == 0:
            return {}
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ValueError("Content-Type must be application/json")
        data = json.loads(self.rfile.read(n))
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
        return data


def tree(directory) -> dict:
    """디렉터리의 모든 항목: 상대 경로 → (종류, 권한, 내용, 수정 시각). 없으면 None."""
    directory = Path(directory)
    if not directory.exists():
        return None
    out = {}
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        out[str(path.relative_to(directory))] = ("dir" if path.is_dir() else "file", info.st_mode & 0o777,
                                                 None if path.is_dir() else path.read_bytes(), info.st_mtime_ns)
    return out


class Kit:
    """App 하나와 그 협력 대역. 상태 디렉터리는 만들지 않은 채로 시작한다."""

    def __init__(self, tmp_path, monkeypatch, *, mode: str = "local", stacks: dict | None = None, connected: bool = False,
                 skip_agent: bool = False, jobs: bool = False, model=None):
        monkeypatch.setenv("INFRA_PREFIX", CONSOLE_PREFIX)      # Link 가 바꾼 환경 변수를 시험 뒤에 되돌린다
        self.state_dir = Path(tmp_path) / "state" / "ai-deploy"
        self.backend_class = type("Backend", (FakeBackend,), {"made": 0, "fail": None})
        self.state = {"INFRA_PREFIX": CONSOLE_PREFIX, "BE": None, "AGENT_ERROR": link_mod.FAILED,
                      "Backend": lambda: self.backend_class(self.state)}
        if connected:
            self.state.update(BE=self.backend_class(self.state), AGENT_ERROR=None)
            self.backend_class.made = 0
        self.web = FakeWeb() if mode == "web" else None
        self.modules = SpyModules()
        self.link = SpyLink(self.state, skip_agent=skip_agent)
        self.store = FileStore(self.state_dir)
        self.cfn = FakeCfn(stacks)
        self.discovery = FakeDiscovery(self.cfn)
        self.model, self.plan, self.preflight = model or FakeModel(), FakePlan(), FakePreflight()
        self.jobs = FakeJobs(self.store)
        self.created_jobs, self.logs = [], []
        self.ctx = {"env_name": ENV, "region": REGION, "console_infra_prefix": CONSOLE_PREFIX, "mode": mode,
                    "local_profile": "example" if mode == "local" else None,
                    "cognito": {"user_pool_id": f"{REGION}_EXAMPLE", "client_id": "exampleclientid",
                                "approver_group": "dbops-approver"} if mode == "web" else None,
                    "release_root": str(CONSOLE.parents[1]), "state_dir": str(self.state_dir),
                    "python": sys.executable, "skip_agent": skip_agent}
        self.app = app_mod.App(ctx=self.ctx, link=self.link, store=self.store, model=self.model, plan=self.plan,
                               discovery=self.discovery, preflight=self.preflight, cfn=self.cfn, modules=self.modules,
                               web=self.web, jobs=self.jobs if jobs else None, jobs_factory=self._jobs_factory,
                               lock_held=lambda path: self.jobs.lock, clock=lambda: NOW, log=self.logs.append,
                               stacks_ttl=0)

    def _jobs_factory(self):
        self.created_jobs.append("created")
        return self.jobs

    # ── 요청 ──
    def call(self, method: str, path: str, body=None, *, user="installer", **options):
        """→ (HTTP 코드, 응답 본문, handler). user: "installer" | "viewer" | None (세션 없음). 로컬 모드에서는 무시한다."""
        sess = None
        if self.web is not None and user is not None:
            sess = {"id_token": FAKE_ID_JWT, "claims": INSTALLER if user == "installer" else VIEWER, "exp": NOW + 3600}
            if method == "POST":
                options.setdefault("origin", self.web.origin)
        if method == "POST" and body is None and "raw" not in options:
            body = {}
        handler = FakeHandler(method, "/api/ai-deploy/" + path, body, sess=sess, **options)
        target = self.app.handle_post if method == "POST" else self.app.handle_get
        assert target(handler, handler.path.split("?")[0]) is None
        assert len(handler.sent) == 1, handler.sent
        return handler.sent[0][0], handler.sent[0][1], handler

    def get(self, path: str, **options):
        return self.call("GET", path, **options)

    def post(self, path: str, body=None, **options):
        return self.call("POST", path, body, **options)

    # ── 상태 만들기 ──
    def deployed(self, **overrides) -> dict:
        """여섯 스택이 모두 있고 이 콘솔의 기록이 그것을 가리킨다. → 기록"""
        self.cfn.stacks = all_stacks(**overrides)
        record = record_for(self.cfn.stacks)
        self.store._write("deployment.json", record)
        self.store._write("draft.json", DRAFT)
        return record

    def plan_digest(self, removal: bool = False) -> str:
        status, body, _ = self.get("removal-plan" if removal else "plan")
        assert status == 200, body
        return body["digest"]
