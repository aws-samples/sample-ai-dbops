"""쓰는 DB 엔진을 고르는 배포: 템플릿 · 배포 스크립트 · 부트스트랩 Lambda · 빌드 · 모델이 고른 엔진만 다루는지.

AI 스택은 Aurora PostgreSQL, Aurora MySQL, RDS SQL Server 가운데 고른 엔진(하나 이상)만으로 배포된다.
  - 고른 엔진의 Export · 계정 시크릿 · DB 계정 · IAM 권한만 만든다.
  - 고르지 않은 엔진 때문에 스택 생성 · 부트스트랩 · 사전 점검이 실패하지 않는다.
  - 세 엔진을 모두 고르면 엔진을 고를 수 없던 때와 똑같다 (templates_before_engine_selection.json 과 대조한다).
입력에서 제거까지의 흐름은 test_aideploy_integration.py 의
test_integration__only_the_selected_engines_are_deployed_rerun_and_removed 가 조합마다 돌린다. AWS 를 부르지 않는다.
"""
import copy
import functools
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures_aideploy"
for _path in (str(CONSOLE), str(FIXTURES)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import cfn_resolve as cfn  # noqa: E402
import model_kit as kit  # noqa: E402
from aideploy import contract as c  # noqa: E402
from aideploy import model, plan  # noqa: E402

REPO = kit.REPO
AGENT = REPO / "ai-agent"
ENV, PREFIX = kit.ENV, kit.PREFIX
ALL = c.ENGINES
SUBSETS = [("mysql",), ("postgresql",), ("sqlserver",), ("postgresql", "mysql"), ("mysql", "sqlserver"),
           ("postgresql", "sqlserver")]
COMBINATIONS = [*SUBSETS, ALL]
IDS = "+".join
BASE_KEY = {"postgresql": "Pg", "mysql": "Mysql", "sqlserver": "SqlServer"}
ACCOUNT_KINDS = {"postgresql": ("Readonly", "Action"), "mysql": ("Readonly", "Action"), "sqlserver": ("Readonly",)}
ENDPOINT_SUFFIX = c.ENDPOINT_EXPORT_SUFFIX
MASTER_PARAMETER = {"postgresql": "PostgreSQLMasterSecretArn", "mysql": "MySQLMasterSecretArn",
                    "sqlserver": "SQLServerMasterSecretArn"}
LAMBDA_PREFIX = {"postgresql": "PG", "mysql": "MYSQL", "sqlserver": "MSSQL"}
CODE = {"BootstrapCodeKey": "bootstrap/db-bootstrap-0123456789ab.zip"}


def enable(engines) -> dict:
    """고정 템플릿의 Enable* 파라미터."""
    return {c.ENABLE_PARAMETER[engine]: "true" if engine in engines else "false" for engine in ALL}


def template(key: str) -> dict:
    return cfn.template_of(AGENT / key / "template.yaml")


def secret_names(engines) -> set:
    return {f"{BASE_KEY[engine]}{kind}Secret" for engine in engines for kind in ACCOUNT_KINDS[engine]}


# ───────────────────────────── 세 엔진: 예전과 같다 ─────────────────────────────

BEFORE = json.loads((FIXTURES / "templates_before_engine_selection.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(BEFORE["cases"]))
def test_engines__all_three_engines_resolve_to_the_templates_before_engine_selection(name):
    """Enable* 의 기본값(셋 다 true)으로 조건을 풀면 리소스와 출력이 엔진을 고를 수 없던 때의 템플릿과 한 글자도 다르지 않다."""
    case = BEFORE["cases"][name]
    current = template(case["template"])
    assert cfn.resolved(current, case["parameters"]) == case["resolved"]
    explicit = {name_: "true" for name_ in c.ENABLE_PARAMETER.values() if name_ in current["Parameters"]}
    assert cfn.resolved(current, {**case["parameters"], **explicit}) == case["resolved"]


def test_engines__enable_parameters_default_to_true_and_take_only_true_or_false():
    for key, names in (("bootstrap", ALL), ("gateway", ALL), ("executor", ("postgresql", "mysql"))):
        parameters = template(key)["Parameters"]
        assert {name for name in parameters if name.startswith("Enable") and name in c.ENABLE_PARAMETER.values()} == \
            {c.ENABLE_PARAMETER[engine] for engine in names}, key
        for engine in names:
            spec = parameters[c.ENABLE_PARAMETER[engine]]
            assert (spec["Type"], spec["Default"], spec["AllowedValues"]) == ("String", "true", ["true", "false"])
    # 엔진을 고르지 않는 스택에는 이 파라미터가 없다
    for key in ("harness-project", "workflow"):
        assert not [name for name in template(key)["Parameters"] if name in c.ENABLE_PARAMETER.values()]


# ───────────────────────────── 템플릿: 고른 엔진만 ─────────────────────────────

@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__bootstrap_template_creates_only_the_selected_engines(engines):
    doc = template("bootstrap")
    masters = {MASTER_PARAMETER[engine]: kit.secret_arn(kit.secret_name(engine)) for engine in engines}
    parameters = {**CODE, **enable(engines), **masters}
    assert cfn.rules_hold(doc, parameters)
    resolved = cfn.resolved(doc, parameters)
    resources, outputs = resolved["Resources"], resolved["Outputs"]
    # 계정 시크릿: 고른 엔진의 것만 (PostgreSQL · MySQL 은 읽기 전용과 조치, SQL Server 는 읽기 전용뿐)
    secrets = {name for name, item in resources.items() if item["Type"] == "AWS::SecretsManager::Secret"}
    assert secrets == secret_names(engines)
    assert len(secrets) == plan.agent_secret_count(engines)
    # 출력 · Export: 고른 엔진의 시크릿만. 버킷과 보안 그룹은 엔진과 상관없이 있다
    assert set(outputs) == {"ArtifactsBucket", "AgentDbClientSgId", "BootstrapResult", *(name + "Arn" for name in secrets)}
    exported = {item["Export"]["Name"]["Fn::Sub"] for item in outputs.values() if "Export" in item}
    assert exported == {"${EnvName}-ArtifactsBucket", "${EnvName}-AgentDbClientSgId",
                        *("${EnvName}-" + name + "Arn" for name in secrets)}
    # 가져오는 Export: 네트워크 둘과 고른 엔진의 endpoint 뿐이다 (고르지 않은 엔진의 endpoint 는 없어도 된다)
    assert cfn.imports_of(resolved, {"InfraPrefix": PREFIX}) == {PREFIX + suffix for suffix in c.base_export_suffixes(engines)}
    # 조건을 푼 뒤 남은 참조는 모두 남아 있는 리소스나 파라미터를 가리킨다
    assert cfn.references(resolved) <= set(resources) | set(doc["Parameters"])
    # 부트스트랩 Lambda 의 권한: 고른 엔진의 마스터 시크릿과 그 엔진의 계정 시크릿만 읽는다
    statement, decrypt = resources["BootstrapRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    assert statement["Action"] == "secretsmanager:GetSecretValue"
    # 계정 시크릿의 고객 관리형 키: Secrets Manager 를 거친 복호화만 (키는 계정을 만들 엔진이 있을 때만 있다)
    assert "AgentSecretsKey" in resources and "KmsKeyId" not in resources.get("ArtifactsBucket", {}).get("Properties", {})
    assert all(item["Properties"]["KmsKeyId"] == {"Ref": "AgentSecretsKey"} for name, item in resources.items()
               if item["Type"] == "AWS::SecretsManager::Secret")
    assert decrypt == {"Sid": "DecryptAgentSecrets", "Effect": "Allow", "Action": "kms:Decrypt",
                       "Resource": {"Fn::GetAtt": ["AgentSecretsKey", "Arn"]},
                       "Condition": {"StringEquals": {"kms:ViaService": {"Fn::Sub": "secretsmanager.${AWS::Region}.amazonaws.com"}}}}
    assert statement["Resource"] == [*({"Ref": MASTER_PARAMETER[engine]} for engine in engines),
                                     *({"Ref": name} for engine in engines
                                       for name in (f"{BASE_KEY[engine]}{kind}Secret" for kind in ACCOUNT_KINDS[engine]))]
    # Lambda 환경 변수: 고르지 않은 엔진의 변수는 아예 없다 (bootstrap.py 가 이것으로 실행할 엔진을 정한다)
    variables = resources["BootstrapFunction"]["Properties"]["Environment"]["Variables"]
    per_engine = {name for name in variables if name.split("_")[0] in LAMBDA_PREFIX.values()}
    assert per_engine == {f"{LAMBDA_PREFIX[engine]}_{suffix}" for engine in engines
                          for suffix in ("MASTER_SECRET_ID", "READONLY_SECRET_ARN",
                                         *(("ACTION_SECRET_ARN",) if "Action" in ACCOUNT_KINDS[engine] else ()))}
    # Custom Resource: 고른 엔진의 시크릿만 넘긴다 (엔진 선택이 바뀌면 값이 달라져 다시 실행된다)
    assert resources["DbAccounts"]["Properties"]["Secrets"] == [
        {"Ref": f"{BASE_KEY[engine]}{kind}Secret"} for engine in engines for kind in ACCOUNT_KINDS[engine]]


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__bootstrap_template_without_a_dedicated_master_secret_reads_the_shared_one_once_per_engine(engines):
    """콘솔 밖에서 쓰는 경로 (EXISTING_INFRASTRUCTURE.md): 엔진별 마스터 시크릿을 주지 않으면 공통 시크릿 이름을 읽는다."""
    resolved = cfn.resolved(template("bootstrap"), {**CODE, **enable(engines)})
    statement, _ = resolved["Resources"]["BootstrapRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    shared = [item for item in statement["Resource"] if "Fn::Sub" in item]
    assert len(shared) == len(engines) and all("${MasterPasswordSecretName}" in item["Fn::Sub"] for item in shared)


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__gateway_template_reads_only_the_readonly_secrets_of_the_selected_engines(engines):
    doc = template("gateway")
    parameters = {"CodeKey": "gateway/code/x.zip", "DiagSchemaKey": "gateway/schemas/x.json", **enable(engines)}
    assert cfn.rules_hold(doc, parameters)
    resolved = cfn.resolved(doc, parameters)
    statements = resolved["Resources"]["DiagRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    secrets = next(item for item in statements if item["Sid"] == "ReadonlyDbSecrets")
    assert secrets["Resource"] == [{"Fn::ImportValue": {"Fn::Sub": "${EnvName}-" + BASE_KEY[engine] + "ReadonlySecretArn"}}
                                   for engine in engines]
    imported = cfn.imports_of(resolved, {"EnvName": ENV, "InfraPrefix": PREFIX})
    assert {name for name in imported if name.endswith("SecretArn")} == \
        {f"{ENV}-{BASE_KEY[engine]}ReadonlySecretArn" for engine in engines}
    assert cfn.references(resolved) <= set(resolved["Resources"]) | set(doc["Parameters"])


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__executor_template_reads_only_the_action_secrets_of_the_selected_engines(engines):
    doc = template("executor")
    parameters = {"CodeKey": "executor/code/x.zip",
                  **{name: value for name, value in enable(engines).items() if name in doc["Parameters"]}}
    resolved = cfn.resolved(doc, parameters)
    statements = resolved["Resources"]["ExecutorRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    found = [item for item in statements if item.get("Sid") == "ActionDbSecrets"]
    acting = [engine for engine in engines if "Action" in ACCOUNT_KINDS[engine]]
    if not acting:
        # SQL Server 만 쓰는 배포: 조치 계정이 없으므로 권한 문장 자체가 없다 (Resource 가 빈 문장은 만들 수 없다)
        assert found == [] and all(isinstance(item, dict) and item.get("Sid") for item in statements)
    else:
        assert found[0]["Resource"] == [{"Fn::ImportValue": {"Fn::Sub": "${EnvName}-" + BASE_KEY[engine] + "ActionSecretArn"}}
                                        for engine in acting]
    imported = cfn.imports_of(resolved, {"EnvName": ENV, "InfraPrefix": PREFIX})
    assert {name for name in imported if name.endswith("SecretArn")} == \
        {f"{ENV}-{BASE_KEY[engine]}ActionSecretArn" for engine in acting}
    assert cfn.references(resolved) <= set(resolved["Resources"]) | set(doc["Parameters"])


def test_engines__no_engine_at_all_is_refused_by_the_template_rules():
    nothing = enable(())
    assert not cfn.rules_hold(template("bootstrap"), nothing)
    assert not cfn.rules_hold(template("gateway"), nothing)
    for engines in COMBINATIONS:
        assert cfn.rules_hold(template("bootstrap"), enable(engines)) and cfn.rules_hold(template("gateway"), enable(engines))
    # 실행기는 SQL Server 만 쓰는 배포에서도 만들어진다 (조치 시크릿을 읽지 않을 뿐이다)
    assert "Rules" not in template("executor")


# ───────────────────────────── 배포 스크립트 ─────────────────────────────

def _run(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def bash(script: str, env: dict | None = None, tools: Path | None = None) -> subprocess.CompletedProcess:
    full = {"PATH": (str(tools) + os.pathsep if tools else "") + os.environ["PATH"], "AWS_PROFILE": "example",
            "AWS_REGION": kit.REGION, "ENV_NAME": ENV, **(env or {})}
    return _run(["bash", "-c", f'set -euo pipefail; source "{AGENT / "deploy-common.sh"}"; {script}'],
                capture_output=True, text=True, env=full, timeout=30)


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__deploy_script_turns_db_engines_into_the_enable_parameters(engines):
    done = bash('for e in postgresql mysql sqlserver; do printf "%s=%s\\n" "$e" "$(engine_selected "$e")"; done',
                {"DB_ENGINES": ",".join(engines)})
    assert done.returncode == 0, done.stderr
    assert dict(line.split("=") for line in done.stdout.split()) == \
        {engine: "true" if engine in engines else "false" for engine in ALL}


def test_engines__deploy_script_without_db_engines_uses_all_three_and_refuses_anything_else():
    done = bash('printf "%s %s %s\\n" "$(engine_selected postgresql)" "$(engine_selected mysql)" "$(engine_selected sqlserver)"')
    assert (done.returncode, done.stdout.strip()) == (0, "true true true")          # 엔진을 고르지 않던 때와 같다
    for bad in ("oracle", "mysql,oracle", "mysql;rm", "postgresql,mysql,sqlserver,mysql", ",", "mysql,", "MySQL", " "):
        refused = bash("db_engines", {"DB_ENGINES": bad})
        assert refused.returncode != 0 and refused.stdout == "" and "DB_ENGINES" in refused.stderr, bad
    text = (AGENT / "bootstrap" / "deploy.sh").read_text(encoding="utf-8")
    # 기반 스택은 세 파라미터를 항상 넘긴다 (넘기지 않으면 CloudFormation 은 스택의 이전 값을 쓴다)
    assert '"EnablePostgreSQL=$(engine_selected postgresql)" "EnableMySQL=$(engine_selected mysql)" ' \
           '"EnableSQLServer=$(engine_selected sqlserver)"' in text
    assert 'DB_ENGINES="${DB_ENGINES:-postgresql,mysql,sqlserver}"' in text


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__later_stacks_follow_the_exports_of_the_base_stack(engines, tmp_path):
    """gateway · executor 스크립트는 DB_ENGINES 를 읽지 않는다: 기반 스택이 그 엔진의 시크릿을 Export 하는지로 정한다."""
    tools = tmp_path / "bin"
    tools.mkdir()
    exported = [f"{ENV}-{BASE_KEY[engine]}ReadonlySecretArn" for engine in engines]
    fake = tools / "aws"
    # 대역: list-exports --query "Exports[?Name=='<이름>'].Value" → 있으면 값, 없으면 빈 줄 (AWS CLI 의 --output text)
    fake.write_text("#!/bin/sh\nfor name in " + " ".join(exported) + "; do\n"
                    "  case \"$*\" in *\"Name=='$name'\"*) echo \"example-value\"; exit 0;; esac\ndone\necho\n", encoding="utf-8")
    fake.chmod(0o755)
    done = bash('for k in Pg Mysql SqlServer; do printf "%s=%s\\n" "$k" "$(engine_in_base_stack "$k")"; done',
                {"DB_ENGINES": "postgresql,mysql,sqlserver"}, tools)            # DB_ENGINES 가 달라도 기반 스택을 따른다
    assert done.returncode == 0, done.stderr
    assert dict(line.split("=") for line in done.stdout.split()) == \
        {BASE_KEY[engine]: "true" if engine in engines else "false" for engine in ALL}
    gateway = (AGENT / "gateway" / "deploy.sh").read_text(encoding="utf-8")
    executor = (AGENT / "executor" / "deploy.sh").read_text(encoding="utf-8")
    assert '"EnablePostgreSQL=$(engine_in_base_stack Pg)" "EnableMySQL=$(engine_in_base_stack Mysql)" ' \
           '"EnableSQLServer=$(engine_in_base_stack SqlServer)"' in gateway
    assert '"EnablePostgreSQL=$(engine_in_base_stack Pg)" "EnableMySQL=$(engine_in_base_stack Mysql)"' in executor
    assert "DB_ENGINES" not in gateway and "DB_ENGINES" not in executor
    # 뒤의 두 스택은 조사 대상을 정하는 곳(TARGET_SOURCE)과 에이전트 계정을 만든 DB(ACTION_TARGETS)만 더 받는다
    assert c.STEP_ENV["gateway"] == ("AMP_WORKSPACE_ID", "TARGET_SOURCE", "ACTION_TARGETS", "MONITORING_SECRET_ARNS")
    assert c.STEP_ENV["executor"] == ("TARGET_SOURCE", "ACTION_TARGETS")
    assert "DB_ENGINES" in c.STEP_ENV["bootstrap"]


# ───────────────────────────── 부트스트랩 Lambda ─────────────────────────────

@pytest.fixture
def bootstrap(monkeypatch):
    from unittest.mock import patch
    path = AGENT / "bootstrap" / "src" / "bootstrap.py"
    spec = importlib.util.spec_from_file_location("bootstrap_engines_test", path)
    module = importlib.util.module_from_spec(spec)
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        with patch("boto3.client"):
            spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    for name in list(os.environ):
        if name.split("_")[0] in LAMBDA_PREFIX.values() or name in ("MASTER_SECRET_ID", "MASTER_USERNAME"):
            monkeypatch.delenv(name)
    return module


def lambda_env(monkeypatch, engines) -> None:
    """템플릿이 켠 엔진에만 넣는 변수 (test_engines__bootstrap_template_creates_only_the_selected_engines 가 대조한다)."""
    for engine in engines:
        prefix = LAMBDA_PREFIX[engine]
        monkeypatch.setenv(f"{prefix}_MASTER_SECRET_ID", f"example-db/{engine}/master")
        monkeypatch.setenv(f"{prefix}_READONLY_SECRET_ARN", f"example-env/{engine}/readonly")
    monkeypatch.setenv("MASTER_USERNAME", "dbadmin")


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__bootstrap_lambda_runs_only_the_selected_engines(bootstrap, monkeypatch, engines):
    lambda_env(monkeypatch, engines)
    asked, ran = [], []

    def credentials(engine):
        asked.append(engine)
        return "dbadmin", "example"

    monkeypatch.setattr(bootstrap, "_master_credentials", credentials)
    steps = []
    for prefix, name, _ in bootstrap.ENGINE_STEPS:
        steps.append((prefix, name, lambda user, password, name=name: ran.append(name) or {
            "engine": name, "host": "h", "users": [], "warnings": []}))
    monkeypatch.setattr(bootstrap, "ENGINE_STEPS", tuple(steps))
    summary = bootstrap.run()
    assert ran == list(engines) and summary["ok"] == list(engines) and summary["errors"] == []
    assert summary["skipped"] == [engine for engine in ALL if engine not in engines]
    # 고르지 않은 엔진은 마스터 시크릿조차 읽지 않는다 (공통 마스터 시크릿으로 넘어가지 않는다)
    assert asked == [LAMBDA_PREFIX[engine] for engine in engines]


def test_engines__bootstrap_lambda_still_fails_when_a_selected_engine_fails_and_refuses_an_empty_selection(
        bootstrap, monkeypatch):
    lambda_env(monkeypatch, ("postgresql", "mysql"))
    monkeypatch.setattr(bootstrap, "_master_credentials", lambda engine: ("dbadmin", "example"))

    def broken(user, password):
        raise RuntimeError("connection refused")

    ok = lambda user, password: {"engine": "mysql", "host": "h", "users": [], "warnings": []}  # noqa: E731
    never = lambda user, password: pytest.fail("an unselected engine was bootstrapped")  # noqa: E731
    monkeypatch.setattr(bootstrap, "ENGINE_STEPS", (("PG", "postgresql", broken), ("MYSQL", "mysql", ok),
                                                    ("MSSQL", "sqlserver", never)))
    with pytest.raises(RuntimeError, match="connection refused"):
        bootstrap.run()                                     # 고른 엔진이 실패하면 스택도 실패한다 (예전과 같다)
    for engine in ("postgresql", "mysql"):
        monkeypatch.delenv(f"{LAMBDA_PREFIX[engine]}_READONLY_SECRET_ARN")
    with pytest.raises(RuntimeError, match="no database engine"):
        bootstrap.run()


def test_engines__bootstrap_lambda_reports_skipped_engines_only_when_there_are_some(bootstrap, monkeypatch):
    sent = []
    monkeypatch.setattr(bootstrap, "_cfn_respond", lambda event, context, status, data=None, reason="": sent.append((status, data)))
    for summary, text in (({"ok": ["postgresql", "mysql", "sqlserver"], "warnings": {}, "errors": [], "skipped": []},
                           "ok=postgresql,mysql,sqlserver"),                    # 세 엔진: 문장이 예전과 같다
                          ({"ok": ["mysql"], "warnings": {}, "errors": [], "skipped": ["postgresql", "sqlserver"]},
                           "ok=mysql skipped=postgresql,sqlserver")):
        monkeypatch.setattr(bootstrap, "run", lambda extra=None, run_version="", summary=summary: summary)   # 추가 대상 목록 · 실행 버전을 받는다
        bootstrap.lambda_handler({"RequestType": "Create"}, SimpleNamespace(log_stream_name="x"))
        assert sent[-1] == ("SUCCESS", {"Summary": text})


# ───────────────────────────── 빌드: 조사 대상 ─────────────────────────────

class FakeSession:
    """세 엔진의 DB 와 캐시가 모두 같은 접두사로 있는 계정. 기반 스택은 engines 의 시크릿만 내보낸다."""

    def __init__(self, engines):
        self.engines = engines

    def client(self, name):
        outputs = {"ArtifactsBucket": "example-bucket"}
        for engine in self.engines:
            for kind in ACCOUNT_KINDS[engine]:
                outputs[f"{BASE_KEY[engine]}{kind}SecretArn"] = f"example-{engine}-{kind.lower()}"
        if name == "cloudformation":
            return SimpleNamespace(
                describe_stacks=lambda StackName: {"Stacks": [{"Outputs": [
                    {"OutputKey": key, "OutputValue": value} for key, value in outputs.items()]}]},
                get_paginator=lambda operation: SimpleNamespace(paginate=lambda: [{"Exports": [
                    {"Name": f"{ENV}-{key}", "Value": value} for key, value in outputs.items()]}]))
        if name == "rds":
            return SimpleNamespace(
                describe_db_clusters=lambda: {"DBClusters": [
                    {"DBClusterIdentifier": f"{PREFIX}-postgresql-cluster", "Engine": "aurora-postgresql",
                     "Endpoint": "pg.example.internal", "TagList": []},
                    {"DBClusterIdentifier": f"{PREFIX}-mysql-cluster", "Engine": "aurora-mysql",
                     "Endpoint": "mysql.example.internal", "TagList": []},
                    {"DBClusterIdentifier": "other-mysql", "Engine": "aurora-mysql", "Endpoint": "x", "TagList": []}]},
                describe_db_instances=lambda: {"DBInstances": [
                    {"DBInstanceIdentifier": f"{PREFIX}-sqlserver", "Engine": "sqlserver-se", "DbiResourceId": "db-SQLSERVER",
                     "TagList": []},
                    {"DBInstanceIdentifier": f"{PREFIX}-postgresql-writer", "Engine": "aurora-postgresql",
                     "DbiResourceId": "db-PGWRITER", "TagList": []},
                    {"DBInstanceIdentifier": f"{PREFIX}-mysql-writer", "Engine": "aurora-mysql",
                     "DbiResourceId": "db-MYSQLWRITER", "TagList": []}]})
        if name == "elasticache":
            return SimpleNamespace(
                describe_replication_groups=lambda: {"ReplicationGroups": [
                    {"ReplicationGroupId": f"{PREFIX}-valkey", "ARN": "example-arn", "MemberClusters": [f"{PREFIX}-valkey-001"]}]},
                list_tags_for_resource=lambda ResourceName: {"TagList": []})
        raise AssertionError(name)


def load_build(monkeypatch, directory: str, engines):
    monkeypatch.setenv("ENV_NAME", ENV)
    monkeypatch.setenv("INFRA_PREFIX", PREFIX)
    monkeypatch.setattr(sys, "path", [str(AGENT / directory), *sys.path])
    for name in ("statemachine",):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = kit.load_by_path(f"{directory.replace('-', '_')}_build_engines_test", f"ai-agent/{directory}/build.py")
    import boto3
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: FakeSession(engines))
    return module


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__gateway_build_targets_only_the_selected_engines(monkeypatch, capsys, engines):
    build = load_build(monkeypatch, "gateway", engines)
    targets, allowed = build._discover_targets()
    direct = [engine for engine in engines if engine != "sqlserver"]      # 직접 접속하는 진단 도구는 PostgreSQL · MySQL 뿐이다
    assert {row["engine"] for row in targets.values()} == set(direct)
    assert set(targets) == {f"{PREFIX}-{engine}-cluster" for engine in direct}
    assert allowed["db_targets"] == {f"{PREFIX}-{engine}-cluster": engine for engine in direct}
    for engine, row in ((row["engine"], row) for row in targets.values()):
        assert row["readonly"] == {"secret_arn": f"example-{engine}-readonly"}
    # API 도구(CloudWatch · Performance Insights)가 받는 식별자: 고르지 않은 엔진의 인스턴스는 없다. 캐시는 그대로 있다
    ids = set(allowed["resource_ids"])
    assert (f"{PREFIX}-sqlserver" in ids) == ("sqlserver" in engines)
    assert (f"{PREFIX}-postgresql-writer" in ids) == ("postgresql" in engines)
    assert (f"{PREFIX}-mysql-writer" in ids) == ("mysql" in engines)
    assert {f"{PREFIX}-valkey", f"{PREFIX}-valkey-001"} <= ids and "other-mysql" not in ids
    skipped = [line for line in capsys.readouterr().out.splitlines() if "is not enabled" in line]
    assert len(skipped) == len([engine for engine in ("postgresql", "mysql") if engine not in engines])


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__executor_build_targets_only_the_selected_engines(monkeypatch, tmp_path, engines):
    import yaml
    build = load_build(monkeypatch, "executor", engines)
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(build, "PKG_DIR", tmp_path)
    build.render_config()                                    # 예전에는 기반 스택에 출력이 없으면 KeyError 로 멈췄다
    written = yaml.safe_load((tmp_path / "config" / "db_config.yaml").read_text(encoding="utf-8"))
    acting = [engine for engine in engines if engine != "sqlserver"]
    assert {name: row["engine"] for name, row in written["targets"].items()} == \
        {f"{PREFIX}-{engine}-cluster": engine for engine in acting}
    for row in written["targets"].values():
        assert row["action"] == {"secret_arn": f"example-{row['engine']}-action"}


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__workflow_build_targets_only_the_selected_engines(monkeypatch, engines):
    build = load_build(monkeypatch, "workflow", engines)
    assert build.enabled_engines(FakeSession(engines)) == set(engines)
    targets = build.discover_targets()
    assert {row["engine"] for row in targets.values()} == {*engines, "valkey"}
    assert set(targets) == {*(f"{PREFIX}-{engine}-cluster" for engine in engines if engine != "sqlserver"),
                            *([f"{PREFIX}-sqlserver"] if "sqlserver" in engines else []), f"{PREFIX}-valkey"}


def test_engines__workflow_build_without_any_engine_export_keeps_every_engine(monkeypatch):
    """기반 스택의 엔진 Export 를 하나도 찾지 못하면 엔진을 가리지 않는다 (엔진과 무관한 구성에서 대상을 잃지 않는다)."""
    build = load_build(monkeypatch, "workflow", ())
    assert build.enabled_engines(FakeSession(())) == set(ALL)


# ───────────────────────────── 모델: 초안 ─────────────────────────────

def only(engines, **over) -> dict:
    """engines 만 쓰는 초안 (나머지 엔진은 사용 안 함: DB 와 시크릿이 비어 있다)."""
    draft = kit.draft(**over)
    draft["engines"] = {engine: engine in engines for engine in ALL}
    for engine in ALL:
        if engine not in engines:
            draft["databases"][engine] = draft["master_secrets"][engine] = ""
    return draft


def facts_with(engines, exports: str = "existing") -> dict:
    """engines 의 DB · 시크릿 · (기존 인프라의) endpoint Export 만 있는 계정."""
    facts = kit.facts(exports=exports)
    for engine in ALL:
        if engine not in engines:
            facts["databases"][engine] = []
            facts["exports"].pop(PREFIX + ENDPOINT_SUFFIX[engine], None)
    facts["secrets"] = [row for row in facts["secrets"] if row.get("engine") in engines]
    facts["prefix_matches"] = {"clusters": [kit.identifier(e) for e in engines if e != "sqlserver"],
                               "instances": [kit.identifier("sqlserver")] if "sqlserver" in engines else [],
                               "replication_groups": [f"{PREFIX}-valkey-cluster"]}
    return facts


def fields(errors) -> list:
    return sorted({error["field"] for error in errors})


def test_engines__draft_without_the_engines_item_means_all_three():
    """엔진을 고르기 전에 저장한 초안과 배포 기록에는 engines 가 없다: 세 엔진을 쓰는 것으로 읽는다."""
    old = kit.draft()
    del old["engines"]
    assert model.enabled_engines(old) == c.enabled_engines(old) == ALL
    shaped, errors = model.validate_draft(old, kit.ctx())
    assert errors == [] and shaped["engines"] == {engine: True for engine in ALL} and shaped == kit.draft()
    assert model.enabled_engines(None) == model.enabled_engines({"engines": "all"}) == ALL
    assert model.enabled_engines({"engines": {"mysql": False}}) == ("postgresql", "sqlserver")
    assert model.empty_draft()["engines"] == {engine: True for engine in ALL}


@pytest.mark.parametrize("engines", SUBSETS, ids=IDS)
def test_engines__draft_needs_a_database_and_a_secret_for_the_selected_engines_only(engines):
    draft, errors = model.validate_draft(only(engines), kit.ctx())
    assert errors == [] and model.enabled_engines(draft) == engines
    # 쓰는 엔진의 DB 와 시크릿은 여전히 필수다
    missing = only(engines)
    missing["databases"][engines[0]] = missing["master_secrets"][engines[0]] = ""
    assert fields(model.validate_draft(missing, kit.ctx())[1]) == [f"databases.{engines[0]}", f"master_secrets.{engines[0]}"]
    # 쓰지 않는 엔진에 DB 나 시크릿을 남겨 둘 수 없다 (무엇을 배포하는지 흐려진다)
    unused = next(engine for engine in ALL if engine not in engines)
    left = only(engines)
    left["databases"][unused] = kit.identifier(unused)
    left["master_secrets"][unused] = kit.secret_name(unused)
    errors = model.validate_draft(left, kit.ctx())[1]
    assert fields(errors) == [f"databases.{unused}", f"master_secrets.{unused}"]
    assert all("사용 안 함" in error["message"] for error in errors)


def test_engines__draft_needs_at_least_one_engine_and_boolean_flags():
    errors = model.validate_draft(only(()), kit.ctx())[1]
    assert [error for error in errors if error["field"] == "engines"] == [
        {"field": "engines", "message": "엔진을 하나 이상 써야 합니다. 쓰는 엔진의 DB 를 고르세요."}]
    for bad in ({"mysql": "yes"}, {"mysql": 1}, {"oracle": True}, ["mysql"], "mysql"):
        with pytest.raises(model.DraftShapeError):
            model.validate_draft({**kit.draft(), "engines": bad}, kit.ctx())


@pytest.mark.parametrize("engines", SUBSETS, ids=IDS)
def test_engines__default_draft_turns_off_the_engines_that_have_no_database(engines):
    facts = facts_with(engines)
    draft = model.default_draft(kit.ctx(), facts, [])
    assert draft["engines"] == {engine: engine in engines for engine in ALL}
    assert draft["databases"] == {engine: (kit.identifier(engine) if engine in engines else "") for engine in ALL}
    assert draft["master_secrets"] == {engine: (kit.secret_name(engine) if engine in engines else "") for engine in ALL}
    assert (draft["infra_mode"], draft["infra_prefix"]) == ("existing", PREFIX)     # 네트워크 둘 + 고른 엔진의 Export 로 충분하다
    assert model.validate_draft(draft, kit.ctx())[1] == []
    # 계정에 DB 가 하나도 없으면 세 엔진을 그대로 둔다 (무엇이 없는지 보이게)
    assert model.default_draft(kit.ctx(), facts_with(()), [])["engines"] == {engine: True for engine in ALL}


# ───────────────────────────── 모델: 해석과 스크립트 변수 ─────────────────────────────

@pytest.mark.parametrize("infra", ["existing", "published"])
@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__resolve_makes_variables_and_parameters_for_the_selected_engines_only(engines, infra):
    facts = facts_with(engines, exports="existing" if infra == "existing" else "none")
    over = {} if infra == "existing" else {"infra_mode": "published", "network": {"subnet_ids": [kit.SUBNETS["a"], kit.SUBNETS["b"]]}}
    inputs, errors = model.resolve(only(engines, **over), facts, kit.ctx(), None, [])
    assert errors == []
    resolved = inputs["resolved"]
    assert resolved["engines"] == list(engines)
    assert set(resolved["endpoints"]) == set(resolved["master_secret_arns"]) == set(engines)
    assert (resolved["infra_mode"], resolved["infra_prefix"]) == (infra, PREFIX)
    variables = model.step_variables(inputs, kit.ctx())
    model.assert_variables(variables, mode="web", strict=False)
    bootstrap_env = variables["bootstrap"]
    assert bootstrap_env["DB_ENGINES"] == ",".join(engines)
    assert {name: value for name, value in bootstrap_env.items() if name.endswith("_MASTER_SECRET_ARN")} == \
        {model.MASTER_SECRET_ENV[engine]: kit.secret_arn(kit.secret_name(engine)) for engine in engines}
    assert not [step for step in ("gateway", "harness", "executor", "workflow") if "DB_ENGINES" in variables[step]]
    parameters = model.deployer_parameters(inputs, kit.ctx(), deployment_id=kit.DEPLOYMENT_ID, job_token=kit.REQUEST_ID)
    names = {"postgresql": "PostgreSQLEndpoint", "mysql": "MySQLEndpoint", "sqlserver": "SQLServerEndpoint"}
    assert {engine: parameters[names[engine]] for engine in ALL} == \
        {engine: (kit.endpoint(engine) if infra == "published" and engine in engines else "") for engine in ALL}
    deployer = cfn.template_of(CONSOLE / "aideploy" / "deployer-stack.yaml")
    assert cfn.rules_hold(deployer, parameters)


def test_engines__existing_mode_needs_only_the_exports_of_the_selected_engines():
    engines = ("mysql",)
    facts = facts_with(engines)
    assert sorted(facts["exports"]) == sorted(PREFIX + suffix for suffix in c.base_export_suffixes(engines))
    assert model.resolve(only(engines), facts, kit.ctx(), None, [])[1] == []
    # 그 엔진의 endpoint Export 가 없으면 기존 인프라 방식을 쓸 수 없다 (개수는 이 배포가 쓰는 Export 의 수다)
    facts["exports"].pop(PREFIX + ENDPOINT_SUFFIX["mysql"])
    errors = model.resolve(only(engines), facts, kit.ctx(), None, [])[1]
    assert [(error["field"], error["message"]) for error in errors] == [
        ("infra_mode", "선택한 DB 와 일치하는 기존 인프라 Export 3개가 없습니다. '이 콘솔이 Export 게시' 를 고르세요.")]
    # 세 엔진이면 5개다
    three = kit.facts()
    three["exports"].pop(PREFIX + ENDPOINT_SUFFIX["sqlserver"])
    assert "Export 5개" in model.resolve(kit.draft(), three, kit.ctx(), None, [])[1][0]["message"]


def test_engines__one_engine_published_suggests_a_prefix_of_that_database():
    engines = ("mysql",)
    facts = facts_with(engines, exports="none")
    draft = only(engines, infra_mode="", infra_prefix="", network={"subnet_ids": [kit.SUBNETS["a"]]})
    inputs, errors = model.resolve(draft, facts, kit.ctx(), None, [])
    assert errors == [] and inputs["resolved"]["infra_mode"] == "published"
    prefix = inputs["resolved"]["infra_prefix"]
    assert kit.identifier("mysql").startswith(prefix) and len(prefix) >= 3
    # 운영자가 더 짧은 접두사를 고를 수 있다 (같은 접두사의 캐시까지 조사 대상에 넣을 때)
    shorter = only(engines, infra_mode="published", infra_prefix=PREFIX, network={"subnet_ids": [kit.SUBNETS["a"]]})
    assert model.resolve(shorter, facts, kit.ctx(), None, [])[1] == []
    wrong = only(engines, infra_mode="published", infra_prefix="other-db", network={"subnet_ids": [kit.SUBNETS["a"]]})
    assert [e["message"] for e in model.resolve(wrong, facts, kit.ctx(), None, [])[1]] == [
        "고른 DB 식별자의 공통 접두사(3자 이상)여야 합니다."]


def test_engines__variables_are_refused_when_they_do_not_match_the_engine_list():
    inputs, errors = model.resolve(only(("postgresql", "mysql")), facts_with(("postgresql", "mysql")), kit.ctx(), None, [])
    assert errors == []
    good = model.step_variables(inputs, kit.ctx())
    model.assert_variables(good, mode="web", strict=False)
    arn = kit.secret_arn(kit.secret_name("sqlserver"))
    for name, change, message in (
            ("unused engine's secret", lambda env: env.__setitem__("SQLSERVER_MASTER_SECRET_ARN", arn), "unused engine"),
            ("missing secret", lambda env: env.pop("MYSQL_MASTER_SECRET_ARN"), "missing: bootstrap.MYSQL_MASTER_SECRET_ARN"),
            ("no list", lambda env: env.pop("DB_ENGINES"), "missing: bootstrap.DB_ENGINES"),
            ("unknown engine", lambda env: env.__setitem__("DB_ENGINES", "postgresql,oracle"), "list of engines"),
            ("wrong order", lambda env: env.__setitem__("DB_ENGINES", "mysql,postgresql"), "list of engines"),
            ("repeated", lambda env: env.__setitem__("DB_ENGINES", "mysql,mysql"), "list of engines")):
        variables = copy.deepcopy(good)
        change(variables["bootstrap"])
        with pytest.raises(ValueError, match=message):
            model.assert_variables(variables, mode="web", strict=False)
        assert name


# ───────────────────────────── 모델: 스택이 있는 동안 ─────────────────────────────

def test_engines__the_selection_cannot_change_while_the_stacks_exist():
    engines = ("postgresql", "mysql")
    facts = kit.facts(stacks=kit.deployed())
    record = kit.record(inputs=only(engines), stacks=facts["stacks"])
    inputs, errors = model.resolve(only(engines), facts, kit.ctx(), record, [])
    assert errors == [] and "engines" in inputs["resolved"]["immutable"]
    # 엔진을 더하는 것도, 빼는 것도 막는다 (바꾸려면 제거한 뒤 새로 배포한다)
    added = fields(model.resolve(kit.draft(), facts, kit.ctx(), record, [])[1])
    assert {"engines.sqlserver", "databases.sqlserver", "master_secrets.sqlserver"} <= set(added)
    removed = fields(model.resolve(only(("mysql",)), facts, kit.ctx(), record, [])[1])
    assert {"engines.postgresql", "databases.postgresql", "master_secrets.postgresql"} <= set(removed)


def test_engines__a_record_from_before_engine_selection_reruns_as_all_three():
    """엔진을 고를 수 없던 때 배포한 기록(engines 없음)으로 다시 실행한다: 세 엔진 그대로이고 막히지 않는다."""
    facts = kit.facts(stacks=kit.deployed())
    old_inputs = kit.draft()
    del old_inputs["engines"]
    record = kit.record(inputs=old_inputs, stacks=facts["stacks"])
    inputs, errors = model.resolve(copy.deepcopy(old_inputs), facts, kit.ctx(), record, [])
    assert errors == [] and inputs["resolved"]["engines"] == list(ALL)
    assert model.step_variables(inputs, kit.ctx())["bootstrap"]["DB_ENGINES"] == "postgresql,mysql,sqlserver"
    assert plan.record_engines(facts, record) == ALL
    # 그 배포에서 엔진을 끄려 하면 막힌다
    assert "engines.sqlserver" in fields(model.resolve(only(("postgresql", "mysql")), facts, kit.ctx(), record, [])[1])


# ───────────────────────────── 계획과 작업 요청 ─────────────────────────────

def planned(engines, infra: str = "existing"):
    facts = facts_with(engines, exports="existing" if infra == "existing" else "none")
    over = {} if infra == "existing" else {"infra_mode": "published", "network": {"subnet_ids": [kit.SUBNETS["a"], kit.SUBNETS["b"]]}}
    inputs, errors = model.resolve(only(engines, **over), facts, kit.ctx(), None, [])
    assert errors == []
    return inputs, facts, plan.build_plan(inputs, facts, kit.ctx(), None)


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__plan_lists_only_the_selected_engines(engines):
    inputs, facts, preview = planned(engines, "published")
    assert [row["engine"] for row in preview["databases"]] == [row["engine"] for row in preview["master_secrets"]] == list(engines)
    assert preview["base_exports"]["names"] == [PREFIX + suffix for suffix in c.base_export_suffixes(engines)]
    creates = {row["key"]: " / ".join(row["creates"]) for row in preview["stacks"]}
    assert f"Secrets Manager 시크릿 {plan.agent_secret_count(engines)}개" in creates["bootstrap"]
    assert f"기반 Export {2 + len(engines)}개" in creates["deployer"]
    assert plan.agent_secret_count(ALL) == plan.STACK_RESOURCES["bootstrap"]["AWS::SecretsManager::Secret"] == 5
    # 남는 계정: 조치 계정은 그것을 만드는 엔진(PostgreSQL · MySQL)을 쓸 때만 적는다
    users = inputs["db_users"]
    expected = [users["readonly"], users["action"]] if set(engines) & {"postgresql", "mysql"} else [users["readonly"]]
    assert preview["retained_on_removal"][1] == "DB 계정 " + ", ".join(expected)
    assert json.dumps(preview, ensure_ascii=False).count(":secret:") == 0


@pytest.mark.parametrize("infra", ["existing", "published"])
@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__request_names_the_engines_and_expects_only_their_exports(engines, infra):
    inputs, facts, preview = planned(engines, infra)
    record = kit.record(inputs=model.draft_of(inputs))
    request = plan.build_request(preview, inputs, facts, kit.ctx(), record, request_id=kit.REQUEST_ID,
                                 requested_by=kit.BY, now=kit.NOW)
    assert request["expect"]["engines"] == list(engines)
    names = [PREFIX + suffix for suffix in c.base_export_suffixes(engines)]
    assert sorted(request["expect"]["base_exports"]) == (sorted(names) if infra == "existing" else [])
    bootstrap_step = next(step for step in request["steps"] if step["id"] == "bootstrap")
    assert bootstrap_step["env"]["DB_ENGINES"] == ",".join(engines)
    parameters = request["deployer_stack"]["parameters"]
    assert parameters["PublishInfraExports"] == ("true" if infra == "published" else "false")


def test_engines__request_is_refused_when_published_values_do_not_match_the_selection(monkeypatch):
    engines = ("mysql",)
    inputs, facts, preview = planned(engines, "published")
    record = kit.record(inputs=model.draft_of(inputs))
    build = lambda: plan.build_request(preview, inputs, facts, kit.ctx(), record, request_id=kit.REQUEST_ID,  # noqa: E731
                                       requested_by=kit.BY, now=kit.NOW)
    original = model.deployer_parameters
    monkeypatch.setattr(model, "deployer_parameters", lambda *args, **kwargs: {
        **original(*args, **kwargs), "PostgreSQLEndpoint": kit.endpoint("postgresql")})
    with pytest.raises(ValueError, match="unused engine"):
        build()                                             # 쓰지 않는 엔진의 endpoint 를 게시하려는 요청
    monkeypatch.setattr(model, "deployer_parameters", lambda *args, **kwargs: {
        **original(*args, **kwargs), "MySQLEndpoint": ""})
    with pytest.raises(ValueError, match="every base export value"):
        build()                                             # 쓰는 엔진의 endpoint 가 빠진 요청


@pytest.mark.parametrize("engines", COMBINATIONS, ids=IDS)
def test_engines__removal_keeps_accounts_of_the_selected_engines_only(engines):
    facts = facts_with(engines)
    facts["stacks"] = kit.deployed()
    record = kit.record(inputs=only(engines), stacks=facts["stacks"], started=["deployer", "bootstrap"])
    removal = plan.build_removal_plan(facts, kit.ctx(), record)
    users = ["example_env_ro", "example_env_act"]
    assert [(row["engine"], row["users"]) for row in removal["retained"]["db_users"]] == \
        [(engine, users if engine != "sqlserver" else users[:1]) for engine in engines]
    assert f"에이전트 계정 시크릿 {plan.agent_secret_count(engines)}개 (복구 기간 없이 삭제)" in removal["deletes"]
    assert [row["engine"] for row in plan.leftovers(record)["db_users"]] == list(engines)


def test_engines__a_deployment_adopted_without_inputs_reads_the_engines_from_the_base_stack():
    """입력 없이 가져온 배포: 쓰는 엔진을 bootstrap 스택의 Enable* 파라미터에서 읽는다 (없으면 세 엔진)."""
    stacks = kit.deployed()
    stacks["bootstrap"]["parameters"] = {"ReadonlyUsername": "example_env_ro", "ActionUsername": "example_env_act",
                                         "EnablePostgreSQL": "false", "EnableMySQL": "true", "EnableSQLServer": "false"}
    facts = kit.facts(stacks=stacks)
    record = kit.record(inputs=None, stacks=stacks, started=["deployer", "bootstrap"])
    assert plan.record_engines(facts, record) == ("mysql",)
    removal = plan.build_removal_plan(facts, kit.ctx(), record)
    assert [row["engine"] for row in removal["retained"]["db_users"]] == ["mysql"]
    stacks["bootstrap"]["parameters"] = {"ReadonlyUsername": "example_env_ro", "ActionUsername": "example_env_act"}
    assert plan.record_engines(kit.facts(stacks=stacks), record) == ALL          # 엔진을 고르기 전에 만든 스택
