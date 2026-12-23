"""AI 조사 대상을 모니터링 대상에서 만드는 규칙과, Lambda 가 실행 중에 그 목록을 읽는 규칙.

  - aideploy/targets.py        : 설치 설정 · 수집기 → 대상 목록 (Aurora 클러스터, 클러스터가 아닌 RDS, 복제본, 제외 이유)
  - security/target_registry.py: 목록 파일 검사, 기억, 읽지 못할 때
  - security/action_guard.py   : 모니터링 계정으로 접속할 때의 결속 (진단은 모니터링 계정, 조치 계정은 꾸러미의 것, RDS API 대조)
  - workflow/src               : 인스턴스 대상의 점검 목록, 지표 이름, 로그 그룹

실행: cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_ai_targets.py
"""
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

AGENT = Path(__file__).resolve().parents[2]
# security 꾸러미의 __init__ 은 psycopg2 를 들여온다 (진단 꾸러미에는 있다). 여기서는 두 모듈만 파일로 들여온다:
# action_guard 는 꾸러미 밖에서 들여오면 같은 폴더의 target_registry 를 쓴다.
for _path in (str(AGENT / "console"), str(AGENT / "security")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import action_guard  # noqa: E402
import target_registry  # noqa: E402
from aideploy import collectors, targets  # noqa: E402

ACCOUNT, REGION = "111122223333", "ap-northeast-2"
RDS = f"abcdefghijkl.{REGION}.rds.amazonaws.com"
NOW = datetime(2026, 12, 3, 9, 0, 0, tzinfo=timezone.utc)
NO_SECRET_ARN = None            # 수집기에 시크릿 ARN 이 없다
# 가짜 DB 로그인 값 (시험용 자리표시자)
AGENT_RO_PW = "agent-password"
MONITOR_PW = "monitor-password"
MONITOR_PW_A = "monitor-password-a"
DISCO_PW = "pw-2"


def secret(name: str, account: str = ACCOUNT, region: str = REGION) -> str:
    return f"arn:aws:secretsmanager:{region}:{account}:secret:{name}-AbCdEf"


def inventory() -> dict:
    return {
        "clusters": [
            {"identifier": "shop-amysql", "engine": "aurora-mysql", "engine_version": "8.0.mysql_aurora.3.10.3", "status": "available",
             "endpoint": f"shop-amysql.cluster-{RDS}", "reader_endpoint": f"shop-amysql.cluster-ro-{RDS}", "port": 3306,
             "vpc_id": "vpc-db", "security_group_ids": ["sg-1"], "tags": {},
             "members": [{"identifier": "shop-amysql-1", "writer": True}, {"identifier": "shop-amysql-2", "writer": False}]},
            {"identifier": "shop-multiaz", "engine": "postgres", "engine_version": "16.4", "status": "available",
             "endpoint": f"shop-multiaz.cluster-{RDS}", "reader_endpoint": "", "port": 5432, "vpc_id": "vpc-db",
             "security_group_ids": [], "tags": {}, "members": []},
        ],
        "instances": [
            {"identifier": "shop-amysql-1", "engine": "aurora-mysql", "engine_version": "8.0", "status": "available",
             "endpoint": f"shop-amysql-1.{RDS}", "port": 3306, "cluster": "shop-amysql", "resource_id": "db-AAA1", "replica_of": None,
             "vpc_id": "vpc-db", "security_group_ids": ["sg-1"], "tags": {}},
            {"identifier": "shop-amysql-2", "engine": "aurora-mysql", "engine_version": "8.0", "status": "available",
             "endpoint": f"shop-amysql-2.{RDS}", "port": 3306, "cluster": "shop-amysql", "resource_id": "db-AAA2", "replica_of": None,
             "vpc_id": "vpc-db", "security_group_ids": ["sg-1"], "tags": {}},
            {"identifier": "shop-mysql", "engine": "mysql", "engine_version": "8.0.46", "status": "available",
             "endpoint": f"shop-mysql.{RDS}", "port": 3306, "cluster": None, "resource_id": "db-BBB1", "replica_of": None,
             "vpc_id": "vpc-db", "security_group_ids": ["sg-1"], "tags": {"monitoring:grade": "silver"}},
            {"identifier": "shop-mysql-r1", "engine": "mysql", "engine_version": "8.0.46", "status": "available",
             "endpoint": f"shop-mysql-r1.{RDS}", "port": 3306, "cluster": None, "resource_id": "db-BBB2", "replica_of": "shop-mysql",
             "vpc_id": "vpc-db", "security_group_ids": ["sg-1"], "tags": {}},
            {"identifier": "shop-pg16", "engine": "postgres", "engine_version": "16.16", "status": "available",
             "endpoint": f"shop-pg16.{RDS}", "port": 5432, "cluster": None, "resource_id": "db-CCC1", "replica_of": None,
             "vpc_id": "vpc-other", "security_group_ids": ["sg-2"], "tags": {}},
            {"identifier": "shop-pg17", "engine": "postgres", "engine_version": "17.12", "status": "modifying",
             "endpoint": f"shop-pg17.{RDS}", "port": 5432, "cluster": None, "resource_id": "db-CCC2", "replica_of": None,
             "vpc_id": "vpc-db", "security_group_ids": ["sg-2"], "tags": {}},
            {"identifier": "shop-mssql", "engine": "sqlserver-ex", "engine_version": "15.00", "status": "available",
             "endpoint": f"shop-mssql.{RDS}", "port": 1433, "cluster": None, "resource_id": "db-DDD1", "replica_of": None,
             "vpc_id": "vpc-db", "security_group_ids": ["sg-3"], "tags": {}},
        ],
        "replication_groups": [{"identifier": "shop-cache", "status": "available", "port": 6379, "nodes": ["shop-cache-001"],
                                "endpoints": [f"master.shop-cache.abcdef.apn2.cache.amazonaws.com"]}],
    }


def row(section, name, endpoint, user="monitor", arn=None, **extra):
    return {"section": section, "engine": targets.SECTION_ENGINE[section], "name": name, "endpoint": endpoint,
            "port": extra.pop("port", None), "username": user, "secret_arn": arn or secret(f"db-monitoring/{name}/monitor"),
            "grade": extra.pop("grade", None), **extra}


def installation(rows, unsupported=()):
    return {"status": "ok", "reason": None, "account_id": ACCOUNT, "region": REGION, "rows": list(rows),
            "unsupported": list(unsupported)}


def build(rows, **kwargs):
    kwargs.setdefault("installation", installation(rows))
    return targets.build(env_name="example-env", account_id=ACCOUNT, region=REGION, inventory=inventory(), now=NOW,
                         lambda_vpc="vpc-db", **kwargs)


ALL_ROWS = [
    row("aurora_mysql", "shop-amysql", f"shop-amysql.cluster-{RDS}", grade="gold"),
    row("aurora_mysql", "shop-mysql", f"shop-mysql.{RDS}"),
    row("aurora_mysql", "shop-mysql-r1", f"shop-mysql-r1.{RDS}"),
    row("aurora_postgresql", "pg-sixteen", f"shop-pg16.{RDS}"),          # 등록한 이름이 식별자와 다르다
    row("aurora_postgresql", "shop-pg17", f"shop-pg17.{RDS}"),
    row("rds_sqlserver", "shop-mssql", f"shop-mssql.{RDS}"),
    row("elasticache_redis", "shop-cache", "master.shop-cache.abcdef.apn2.cache.amazonaws.com", user=None, arn=None),
]


# ───────────────────────────── targets.build ─────────────────────────────

def test_targets__an_aurora_cluster_and_plain_rds_instances_are_both_targets():
    """Aurora 클러스터도, 클러스터가 아닌 RDS 인스턴스도 대상이다. id 는 AWS 식별자, 이름과 지표 이름은 등록한 이름."""
    result = build(ALL_ROWS)
    doc = result["doc"]["targets"]
    assert sorted(doc) == ["shop-amysql", "shop-cache", "shop-mssql", "shop-mysql", "shop-mysql-r1", "shop-pg16", "shop-pg17"]
    assert result["excluded"] == []
    aurora = doc["shop-amysql"]
    assert (aurora["kind"], aurora["role"], aurora["endpoint"], aurora["port"]) == \
        ("aurora_cluster", "writer", f"shop-amysql.cluster-{RDS}", 3306)
    assert aurora["resource_ids"] == ["shop-amysql", "shop-amysql-1", "shop-amysql-2", "db-AAA1", "db-AAA2"]
    assert aurora["monitoring"] == {"username": "monitor", "secret_arn": secret("db-monitoring/shop-amysql/monitor"), "format": "password"}
    assert (aurora["grade"], aurora["grade_basis"]) == ("gold", "모니터링에 등록한 등급")
    plain = doc["shop-mysql"]
    assert (plain["kind"], plain["role"], plain["resource_ids"]) == ("rds_instance", "single", ["shop-mysql", "db-BBB1"])
    assert (plain["grade"], plain["grade_basis"]) == ("silver", "DB 의 monitoring:grade 태그")
    assert plain["warnings"] == [] and plain["actions_possible"] is True
    renamed = doc["shop-pg16"]                       # 주소로 찾았으므로 등록한 이름이 달라도 대상 id 는 식별자다
    assert (renamed["name"], renamed["metric_label"]) == ("pg-sixteen", "pg-sixteen")
    assert doc["shop-pg17"]["grade_basis"].startswith("기본값")


def test_targets__what_only_gets_diagnosis_and_why():
    doc = build(ALL_ROWS)["doc"]["targets"]
    replica = doc["shop-mysql-r1"]
    assert replica["role"] == "replica" and replica["actions_possible"] is False
    assert replica["warnings"] == ["읽기 복제본입니다 (원본 shop-mysql). 진단만 하고 조치는 하지 않습니다."]
    assert doc["shop-pg16"]["actions_possible"] is False and doc["shop-pg17"]["actions_possible"] is True     # pg_maintain 은 17 부터
    assert targets.WARNING["other_vpc"].format(vpc="vpc-other") in doc["shop-pg16"]["warnings"]
    assert doc["shop-pg17"]["warnings"] == ["DB 상태가 available 이 아닙니다 (modifying)."]
    mssql = doc["shop-mssql"]                         # SQL Server 는 DB 에 직접 접속하는 도구가 없다
    assert mssql["monitoring"] is None and mssql["warnings"] == [targets.WARNING["sqlserver"]] and mssql["actions_possible"] is False
    cache = doc["shop-cache"]
    assert (cache["kind"], cache["monitoring"], cache["resource_ids"]) == ("replication_group", None, ["shop-cache", "shop-cache-001"])


def test_targets__what_is_left_out_is_listed_with_the_reason():
    rows = [row("aurora_mysql", "elsewhere", f"elsewhere.cluster-zzzzzzzzzzzz.{REGION}.rds.amazonaws.com"),
            row("aurora_postgresql", "shop-multiaz", f"shop-multiaz.cluster-{RDS}"),
            row("aurora_postgresql", "wrong-engine", f"shop-mysql.{RDS}"),
            row("aurora_mysql", None, f"shop-mysql.{RDS}")]
    result = build(rows, installation=installation(rows, unsupported=[{"name": "legacy-ora", "label": "Oracle"}]))
    assert result["doc"]["targets"] == {}
    assert {(item["name"], item["reason"]) for item in result["excluded"]} == {
        ("elsewhere", targets.REASON["not_found"]),
        ("shop-multiaz", targets.REASON["multi_az_cluster"]),
        ("wrong-engine", "모니터링에 등록한 엔진(PostgreSQL)과 실제 엔진(mysql)이 다릅니다."),
        ("(이름 없음)", targets.REASON["bad_entry"]),
        ("legacy-ora", "AI 조사가 지원하지 않는 엔진입니다 (Oracle)."),
    }


def test_targets__a_secret_that_this_account_cannot_be_given_means_no_direct_login():
    rows = [row("aurora_mysql", "shop-mysql", f"shop-mysql.{RDS}", arn=secret("x", account="999900001111")),
            row("aurora_postgresql", "shop-pg17", f"shop-pg17.{RDS}", user=None),
            row("aurora_postgresql", "shop-pg16", f"shop-pg16.{RDS}", arn="not-an-arn")]
    doc = build(rows)["doc"]["targets"]
    assert doc["shop-mysql"]["monitoring"] is None and targets.WARNING["secret_elsewhere"] in doc["shop-mysql"]["warnings"]
    assert doc["shop-pg17"]["monitoring"] is None and targets.WARNING["no_login"] in doc["shop-pg17"]["warnings"]
    assert doc["shop-pg16"]["monitoring"] is None


def test_targets__collectors_attached_by_auto_discovery_are_targets_too():
    """자동 발견으로 수집기가 붙은 DB: 수집기는 주소가 아니라 식별자를 안다. 식별자가 곧 지표 이름이고, 시크릿은
    {"username", "password"} 형식이다. Aurora 는 구성 인스턴스마다 수집기가 붙지만 대상은 클러스터 하나다.
    다른 계정의 DB 와 이 계정에 없는 식별자는 이유와 함께 뺀다."""
    found = [
        {"identifier": "shop-pg17", "engine": "postgresql", "account_id": ACCOUNT, "region": REGION, "grade": "silver",
         "secret_arn": secret("/db-monitoring/shop-pg17/credentials")},
        {"identifier": "shop-amysql-2", "engine": "aurora-mysql", "account_id": ACCOUNT, "region": REGION, "secret_arn": NO_SECRET_ARN},
        {"identifier": "shop-mysql-r1", "engine": "mysql", "account_id": None, "region": None, "secret_arn": NO_SECRET_ARN},
        {"identifier": "far-mysql", "engine": "mysql", "account_id": "999900001111", "region": REGION, "secret_arn": NO_SECRET_ARN},
        {"identifier": "gone-mysql", "engine": "mysql", "account_id": ACCOUNT, "region": REGION, "secret_arn": NO_SECRET_ARN},
        {"identifier": "odd", "engine": "oracle-ee", "account_id": ACCOUNT, "region": REGION, "secret_arn": NO_SECRET_ARN},
    ]
    result = build([row("aurora_mysql", "shop-amysql", f"shop-amysql.cluster-{RDS}")], collectors=found)
    doc = result["doc"]["targets"]
    assert sorted(doc) == ["shop-amysql", "shop-mysql-r1", "shop-pg17"]
    pg = doc["shop-pg17"]
    assert pg["monitoring"] == {"username": None, "secret_arn": secret("/db-monitoring/shop-pg17/credentials"), "format": "json"}
    assert (pg["sources"], pg["metric_label"], pg["name"], pg["grade"]) == (["collector"], "shop-pg17", "shop-pg17", "silver")
    assert (pg["kind"], pg["endpoint"], pg["port"]) == ("rds_instance", f"shop-pg17.{RDS}", 5432)       # 주소는 RDS 가 알려 준 것
    assert doc["shop-amysql"]["sources"] == ["collector", "installer"]          # 같은 클러스터: 하나로 합친다
    assert doc["shop-amysql"]["monitoring"]["format"] == "password"             # 설치 설정의 계정 정보가 기준이다
    assert doc["shop-amysql"]["warnings"] == []                                 # 인스턴스 수집기는 정상이다 (주소 경고 없음)
    replica = doc["shop-mysql-r1"]                                              # 시크릿이 없다: AWS 지표 · 로그로만
    assert replica["role"] == "replica" and replica["monitoring"] is None and replica["actions_possible"] is False
    assert targets.WARNING["no_login"] in replica["warnings"]
    assert result["excluded"] == [
        {"name": "far-mysql", "engine": "MySQL",
         "reason": "다른 계정 또는 리전의 DB 입니다 (999900001111 / ap-northeast-2). AI 스택은 이 계정 · 리전의 DB 만 조사합니다."},
        {"name": "gone-mysql", "engine": "MySQL", "reason": targets.REASON["not_found_id"]}]


def test_targets__a_cluster_seen_only_through_its_instance_collectors_is_one_cluster_target():
    found = [{"identifier": name, "engine": "aurora-mysql", "account_id": ACCOUNT, "region": REGION,
              "secret_arn": secret("/db-monitoring/shop-amysql/credentials")} for name in ("shop-amysql-1", "shop-amysql-2")]
    doc = build([], collectors=found)["doc"]["targets"]
    assert list(doc) == ["shop-amysql"]
    assert (doc["shop-amysql"]["kind"], doc["shop-amysql"]["role"], doc["shop-amysql"]["name"]) == ("aurora_cluster", "writer", "shop-amysql")
    assert doc["shop-amysql"]["endpoint"] == f"shop-amysql.cluster-{RDS}" and doc["shop-amysql"]["monitoring"]["format"] == "json"


# ───────────────────────────── collectors (클러스터의 자동 발견 수집기) ─────────────────────────────

def deployment(identifier, engine, *, account=ACCOUNT, region=REGION, managed="auto-discovery", replicas=1, grade="gold"):
    return {"metadata": {"name": f"exporter-{identifier}", "labels": {
        "managed-by": managed, "component": "database-exporter", "db-instance": identifier, "db-engine": engine,
        "account-id": account, "region": region, "monitoring-grade": grade}}, "spec": {"replicas": replicas}}


class FakeRun:
    """subprocess.run 대역: kubectl 의 출력만 돌려준다."""

    def __init__(self, stdout="", returncode=0, error=None):
        self.stdout, self.returncode, self.error, self.calls = stdout, returncode, error, []

    def __call__(self, command, **_):
        self.calls.append(command)
        if self.error:
            raise self.error
        return type("Done", (), {"returncode": self.returncode, "stdout": self.stdout, "stderr": "secret detail"})()


def test_collectors__the_labels_of_a_collector_say_which_db_it_watches():
    doc = {"items": [
        deployment("shop-pg17", "postgresql", grade="silver"),
        deployment("shop-pg17", "postgresql"),                                   # 같은 DB 의 두 번째 수집기
        deployment("shop-mysql", "mysql", managed="deploy-sh"),                  # 설치 설정의 DB: 여기서 읽지 않는다
        deployment("paused-mysql", "mysql", replicas=0),                         # 내려 둔 수집기
        deployment("bad id!", "mysql"),
        deployment("far-mysql", "mysql", account="not-an-account", region="nowhere"),
        "not a deployment",
    ]}
    assert collectors.parse(doc) == [
        {"identifier": "far-mysql", "engine": "mysql", "account_id": None, "region": None, "grade": "gold"},
        {"identifier": "shop-pg17", "engine": "postgresql", "account_id": ACCOUNT, "region": REGION, "grade": "silver"}]
    assert collectors.parse({}) == [] and collectors.parse(None) == []


class FakeTools(FakeRun):
    """aws eks update-kubeconfig 는 파일을 만들고, kubectl 은 준비한 출력을 돌려준다."""

    def __call__(self, command, **options):
        if command[0] == "aws":
            self.calls.append(command)
            if self.error:
                raise self.error
            if self.returncode == 0:
                Path(command[command.index("--kubeconfig") + 1]).write_text("kubeconfig", encoding="utf-8")
            return type("Done", (), {"returncode": self.returncode, "stdout": "", "stderr": "secret detail"})()
        return super().__call__(command, **options)


def test_collectors__one_read_only_kubectl_call_with_a_kubeconfig_of_its_own(tmp_path):
    kube = tmp_path / "kube"
    run = FakeTools(json.dumps({"items": [deployment("shop-pg17", "postgresql")]}))
    found = collectors.read("example-eks", str(tmp_path), REGION, run=run, kube_dir=kube)
    assert found["status"] == "ok" and [r["identifier"] for r in found["rows"]] == ["shop-pg17"]
    config = str(kube / f"{REGION}--example-eks")
    assert run.calls == [
        ["aws", "eks", "update-kubeconfig", "--name", "example-eks", "--region", REGION, "--kubeconfig", config,
         "--alias", "example-eks"],
        ["kubectl", "--kubeconfig", config, "--request-timeout", "15s", "-n", "db-monitoring", "get", "deployments", "-l",
         "managed-by=auto-discovery,component=database-exporter", "-o", "json"]]
    assert (kube.stat().st_mode & 0o777, (kube / f"{REGION}--example-eks").stat().st_mode & 0o777) == (0o700, 0o600)
    # 두 번째에는 kubeconfig 를 다시 만들지 않는다. 10분이 지난 파일은 다시 만든다 (같은 이름으로 다시 만든 클러스터)
    collectors.read("example-eks", str(tmp_path), REGION, run=run, kube_dir=kube)
    assert [c[0] for c in run.calls] == ["aws", "kubectl", "kubectl"]
    os.utime(config, (0, 0))
    collectors.read("example-eks", str(tmp_path), REGION, run=run, kube_dir=kube)
    assert [c[0] for c in run.calls] == ["aws", "kubectl", "kubectl", "aws", "kubectl"]
    # 읽지 못한 이유에 kubectl 의 출력이나 예외 문장을 옮기지 않는다
    failed = collectors.read("example-eks", str(tmp_path), REGION, run=FakeTools(returncode=1), kube_dir=kube)
    assert failed["status"] == "unreadable" and failed["rows"] == [] and "secret detail" not in failed["reason"]
    broken = collectors.read("example-eks", str(tmp_path), REGION, kube_dir=kube,
                             run=FakeTools(error=OSError("kubectl not found at /secret/path")))
    assert broken["status"] == "unreadable" and "/secret/path" not in broken["reason"] and "OSError" in broken["reason"]
    garbage = collectors.read("example-eks", str(tmp_path), REGION, run=FakeTools("not json"), kube_dir=kube)
    assert garbage["status"] == "unreadable"
    nowhere = collectors.read("example-eks", str(tmp_path), REGION, run=FakeTools(returncode=1), kube_dir=tmp_path / "other")
    assert nowhere["status"] == "unreadable" and "접속 설정" in nowhere["reason"]
    # 이 콘솔이 설치한 클러스터가 없다: 묻지 않는다
    idle = FakeTools()
    assert collectors.read("", str(tmp_path), REGION, run=idle)["status"] == "absent"
    assert collectors.read("example-eks", None, REGION, run=idle)["status"] == "absent"
    assert collectors.read("bad name;rm", str(tmp_path), REGION, run=idle)["status"] == "absent" and idle.calls == []


def test_collectors__the_secret_name_follows_auto_discovery_instance_first_then_cluster():
    cluster_of = {"shop-amysql-1": "shop-amysql"}
    assert collectors.secret_names({"identifier": "shop-pg17"}, cluster_of) == ["/db-monitoring/shop-pg17/credentials"]
    assert collectors.secret_names({"identifier": "shop-amysql-1"}, cluster_of) == [
        "/db-monitoring/shop-amysql-1/credentials", "/db-monitoring/shop-amysql/credentials"]
    assert collectors.secret_names({"identifier": "shop-pg17"}, {}, "team/{identifier}/monitor") == ["team/shop-pg17/monitor"]
    # 규칙이 이상하면 기본 규칙을 쓴다 (설정 파일의 값을 그대로 믿지 않는다)
    assert collectors.secret_names({"identifier": "shop-pg17"}, {}, "no placeholder") == ["/db-monitoring/shop-pg17/credentials"]
    assert collectors.secret_names({"identifier": "shop-pg17"}, {}, "bad name $(x) {identifier}") == ["/db-monitoring/shop-pg17/credentials"]


def test_read_installation__carries_the_secret_name_rule_of_auto_discovery(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "aws_account_id: '111122223333'\naws_region: ap-northeast-2\n"
        "monitoring:\n  auto_discovery:\n    enabled: true\n    secret_name_pattern: team/{identifier}/monitor\ndatabases: {}\n",
        encoding="utf-8")
    assert targets.read_installation(tmp_path)["secret_name_pattern"] == "team/{identifier}/monitor"


def test_targets__default_subnets_prefer_those_the_target_security_groups_already_admit():
    """실습 콘솔 (2026-12-04): 기본 서브넷을 id 순으로 골랐더니 DB 보안 그룹이 받지 않는 서브넷이 뽑혀 사전 확인이 막았다."""
    from aideploy import model
    doc = build(ALL_ROWS)["doc"]
    subnets = [{"id": f"subnet-0{n}", "vpc_id": "vpc-db", "route": "nat", "cidr": f"10.0.{n}.0/24"} for n in (1, 2, 3, 4)] + [
        {"id": "subnet-00", "vpc_id": "vpc-db", "route": "igw", "cidr": "10.0.0.0/24"},
        {"id": "subnet-99", "vpc_id": "vpc-other", "route": "nat", "cidr": "10.9.9.0/24"}]
    rule = lambda cidr, port: {"protocol": "tcp", "from": port, "to": port, "cidrs": [cidr]}  # noqa: E731
    groups = {"sg-1": {"ingress": [rule("10.0.3.0/24", 3306), rule("10.0.3.0/24", 5432), rule("10.0.4.0/24", 3306)]}}
    picked = targets.default_subnets(doc, "vpc-db", subnets, groups, model.admits)
    assert picked[:2] == ["subnet-03", "subnet-04"] and len(picked) == 3          # 받아 주는 대상이 많은 순, 그다음 id 순
    assert "subnet-00" not in picked and "subnet-99" not in picked                 # 퍼블릭 · 다른 VPC 는 고르지 않는다
    # 보안 그룹 정보가 없으면 NAT 서브넷을 id 순으로 낸다 (무엇이 빠졌는지는 사전 확인이 알려 준다)
    assert targets.default_subnets(doc, "vpc-db", subnets, {}, model.admits) == ["subnet-01", "subnet-02", "subnet-03"]
    assert targets.default_subnets(doc, None, subnets, groups, model.admits) == []


def test_targets__the_digest_ignores_only_the_timestamp_and_the_summary_carries_no_address_or_secret():
    first, later = build(ALL_ROWS), targets.build(
        env_name="example-env", account_id=ACCOUNT, region=REGION, inventory=inventory(), lambda_vpc="vpc-db",
        installation=installation(ALL_ROWS), now=datetime(2026, 12, 4, tzinfo=timezone.utc))
    assert first["digest"] == later["digest"] and first["doc"]["generated_at"] != later["doc"]["generated_at"]
    assert build(ALL_ROWS[:-1])["digest"] != first["digest"]
    text = json.dumps(targets.summary(first), ensure_ascii=False)
    assert "amazonaws.com" not in text and "secretsmanager" not in text and ACCOUNT not in text
    assert [item["id"] for item in targets.summary(first)["targets"]] == sorted(first["doc"]["targets"])


def test_targets__read_installation(tmp_path):
    assert targets.read_installation(None)["status"] == "absent"
    assert targets.read_installation(tmp_path)["status"] == "absent"
    (tmp_path / "config.yaml").write_text("databases: [", encoding="utf-8")
    assert targets.read_installation(tmp_path)["status"] == "unreadable"
    (tmp_path / "config.yaml").write_text(json.dumps({
        "aws_account_id": ACCOUNT, "aws_region": REGION,
        "databases": {"aurora_mysql": [{"name": "shop-mysql", "endpoint": f"Shop-MySQL.{RDS}", "port": 3306, "username": "monitor",
                                        "password_secret_arn": secret("m"), "grade": "silver"}],
                      "rds_oracle": [{"name": "legacy-ora", "endpoint": "x"}], "dynamodb": [{"table_name": "*"}],
                      "elasticache_redis": [{"name": "shop-cache", "endpoint": "c.cache.amazonaws.com", "port": 6379}]}}), encoding="utf-8")
    found = targets.read_installation(tmp_path)
    assert found["status"] == "ok" and (found["account_id"], found["region"]) == (ACCOUNT, REGION)
    assert found["rows"][0] == {"section": "aurora_mysql", "engine": "mysql", "name": "shop-mysql", "endpoint": f"shop-mysql.{RDS}",
                                "port": 3306, "username": "monitor", "secret_arn": secret("m"), "grade": "silver"}
    assert [r["engine"] for r in found["rows"]] == ["mysql", "valkey"]
    assert found["unsupported"] == [{"name": "legacy-ora", "label": "Oracle"}]


# ───────────────────────────── target_registry (Lambda 쪽) ─────────────────────────────

@pytest.fixture
def registry(monkeypatch):
    """목록 파일을 S3 대신 메모리에서 읽는다. → 바꿔 끼울 수 있는 dict"""
    box = {"doc": build(ALL_ROWS)["doc"], "calls": 0, "fail": False}

    def fetch():
        box["calls"] += 1
        if box["fail"]:
            raise RuntimeError("s3 down")
        return json.loads(json.dumps(box["doc"]))

    monkeypatch.setenv(target_registry.ENV_URI, "s3://example-bucket/config/targets.json")
    monkeypatch.setattr(target_registry, "_fetch", fetch)
    target_registry.reset()
    yield box
    target_registry.reset()


def test_registry__without_the_setting_nothing_changes(monkeypatch):
    monkeypatch.delenv(target_registry.ENV_URI, raising=False)
    target_registry.reset()
    assert target_registry.configured() is False
    assert target_registry.load() == {"configured": False, "targets": {}, "generated_at": None, "stale": False, "error": None}
    assert target_registry.db_config_targets() == {} and target_registry.workflow_targets() == {}


def test_registry__reads_what_the_console_wrote_in_the_three_shapes(registry):
    loaded = target_registry.load()
    assert loaded["configured"] and not loaded["stale"] and sorted(loaded["targets"]) == sorted(registry["doc"]["targets"])
    direct = target_registry.db_config_targets()
    assert sorted(direct) == ["shop-amysql", "shop-mysql", "shop-mysql-r1", "shop-pg16", "shop-pg17"]          # SQL Server · Valkey 는 직접 접속하지 않는다
    assert direct["shop-mysql"] == {
        "engine": "mysql", "endpoints": [f"shop-mysql.{RDS}"], "aliases": [], "kind": "rds_instance", "registry": True,
        "readonly": {"secret_arn": secret("db-monitoring/shop-mysql/monitor"), "username": "monitor", "format": "password",
                     "host": f"shop-mysql.{RDS}", "port": 3306}}
    engines, ids = target_registry.allowed_resources()
    assert engines["shop-pg16"] == "postgresql" and "shop-mssql" not in engines
    assert {"shop-mssql", "db-DDD1", "shop-amysql-2", "db-AAA2", "shop-cache-001"} <= ids
    flow = target_registry.workflow_targets()
    assert flow["shop-pg16"] == {"kind": "rds_instance", "engine": "postgresql", "amp_label": "pg-sixteen", "metric_label": "pg-sixteen",
                                 "grade": "gold", "grade_basis": "기본값 (등록한 등급과 태그가 없음)", "registry": True,
                                 "direct_sql": True, "warnings": [targets.WARNING["other_vpc"].format(vpc="vpc-other")]}
    assert flow["shop-cache"]["kind"] == "replication_group" and flow["shop-mssql"]["direct_sql"] is False


def test_registry__entries_that_do_not_look_right_are_dropped(registry):
    good = registry["doc"]["targets"]["shop-mysql"]
    registry["doc"]["targets"] = {
        "shop-mysql": good,
        "evil-host": {**good, "endpoint": "db.attacker.example.com"},                # RDS 주소가 아니다
        "bad id!": good,
        "wrong-kind": {**good, "engine": "sqlserver", "kind": "aurora_cluster"},
        "bad-port": {**good, "port": 70000},
        "no-user": {**good, "monitoring": {"secret_arn": good["monitoring"]["secret_arn"], "format": "password"}},
    }
    loaded = target_registry.load(force=True)
    assert sorted(loaded["targets"]) == ["no-user", "shop-mysql"]
    assert loaded["targets"]["no-user"]["monitoring"] is None           # 사용자 이름이 없으면 직접 접속하지 않는 대상이 된다
    registry["doc"] = {"schema": "something/else", "targets": {}}
    assert target_registry.load(force=True)["error"] == "RegistryError"


def test_registry__remembers_for_a_minute_and_keeps_the_last_good_copy(registry, monkeypatch):
    clock = {"t": 1000.0}
    now = lambda: clock["t"]                                          # noqa: E731
    target_registry.load(now=now); target_registry.load(now=now)
    assert registry["calls"] == 1
    clock["t"] += 61
    target_registry.load(now=now)
    assert registry["calls"] == 2
    registry["fail"] = True
    clock["t"] += 61
    stale = target_registry.load(now=now)
    assert stale["stale"] and stale["error"] == "RuntimeError" and "shop-mysql" in stale["targets"]      # 마지막 정상본
    target_registry.reset()
    never = target_registry.load(now=now)
    assert never["targets"] == {} and never["stale"]                                                 # 한 번도 못 읽었으면 대상 없음


# ───────────────────────────── action_guard: 모니터링 계정으로 접속 ─────────────────────────────

class FakeSecrets:
    def __init__(self, values):
        self.values, self.asked = values, []

    def get_secret_value(self, SecretId):          # noqa: N803 (boto3 인자 이름)
        self.asked.append(SecretId)
        return {"SecretString": self.values[SecretId]}


class FakeRds:
    def __init__(self, clusters=None, instances=None):
        self.clusters, self.instances = clusters or {}, instances or {}

    def describe_db_clusters(self, DBClusterIdentifier):          # noqa: N803
        return {"DBClusters": [{"Endpoint": self.clusters[DBClusterIdentifier]}]}

    def describe_db_instances(self, DBInstanceIdentifier):        # noqa: N803
        return {"DBInstances": [{"Endpoint": {"Address": self.instances[DBInstanceIdentifier]}}]}


@pytest.fixture
def guard(registry, monkeypatch, tmp_path):
    """꾸러미의 db_config.yaml 에는 shop-amysql 의 에이전트 계정(읽기 · 조치)만 있다. 대상 목록에는 모니터링 계정이 있다."""
    baked = {"targets": {"shop-amysql": {"engine": "mysql", "endpoints": [f"shop-amysql.cluster-{RDS}"], "aliases": [],
                                         "readonly": {"secret_arn": secret("example-env/mysql/readonly")},
                                         "action": {"secret_arn": secret("example-env/mysql/action")}}}}
    path = tmp_path / "db_config.yaml"
    path.write_text(json.dumps(baked), encoding="utf-8")
    monkeypatch.setattr(action_guard, "_CONFIG_PATH", str(path))
    monkeypatch.setattr(action_guard, "_endpoint_cache", {})
    secrets = FakeSecrets({
        secret("example-env/mysql/readonly"): json.dumps({"host": f"shop-amysql.cluster-{RDS}", "port": 3306, "username": "agent_ro",
                                                          "password": AGENT_RO_PW, "dbname": "information_schema"}),
        secret("db-monitoring/shop-amysql/monitor"): "monitor-password-a",
        secret("db-monitoring/shop-mysql/monitor"): "monitor-password",
        secret("db-monitoring/pg-sixteen/monitor"): "monitor-password-pg",
    })
    rds = FakeRds(clusters={"shop-amysql": f"shop-amysql.cluster-{RDS}"},
                  instances={"shop-mysql": f"shop-mysql.{RDS}", "shop-pg16": f"shop-pg16.{RDS}"})
    with patch("boto3.client", side_effect=lambda name, **_: {"secretsmanager": secrets, "rds": rds}[name]):
        yield {"secrets": secrets, "rds": rds, "registry": registry}


def test_guard__mysql_diagnosis_uses_the_monitoring_account_even_where_an_agent_account_exists(guard):
    """MySQL 의 에이전트 읽기 계정은 workshop_% 스키마만 읽는다: 목록을 쓰는 배포에서 진단은 모니터링 계정으로 한다.
    꾸러미의 조치 계정은 그대로 남는다."""
    cred = action_guard.resolve_credential("mysql", "readonly", "shop-amysql")
    assert cred["secret_arn"] == secret("db-monitoring/shop-amysql/monitor")
    assert cred["login"]["username"] == "monitor" and cred["login"]["kind"] == "aurora_cluster"
    assert action_guard.open_login(cred, 3306, "mysql") == {
        "host": f"shop-amysql.cluster-{RDS}", "port": 3306, "username": "monitor", "password": MONITOR_PW_A, "dbname": "mysql"}
    action = action_guard.resolve_credential("mysql", "action", "shop-amysql")
    assert action["secret_arn"] == secret("example-env/mysql/action") and "login" not in action


def test_guard__postgresql_diagnosis_keeps_the_agent_account_where_one_exists(guard, tmp_path):
    """PostgreSQL 의 에이전트 읽기 계정은 모든 테이블을 읽는다 (pg_read_all_data): 있으면 그것을 쓴다.
    에이전트 계정이 없는 PostgreSQL 대상은 모니터링 계정으로 조회한다."""
    baked = {"targets": {"shop-pg17": {"engine": "postgresql", "endpoints": [f"shop-pg17.{RDS}"], "aliases": [],
                                       "readonly": {"secret_arn": secret("example-env/postgresql/readonly")}}}}
    path = tmp_path / "db_config_pg.yaml"
    path.write_text(json.dumps(baked), encoding="utf-8")
    with patch.object(action_guard, "_CONFIG_PATH", str(path)):
        cred = action_guard.resolve_credential("postgresql", "readonly", "shop-pg17")
        assert cred["secret_arn"] == secret("example-env/postgresql/readonly") and "login" not in cred
        other = action_guard.resolve_credential("postgresql", "readonly", "shop-pg16")
        assert other["secret_arn"] == secret("db-monitoring/pg-sixteen/monitor") and other["login"]["username"] == "monitor"


def test_guard__without_a_monitoring_account_in_the_list_the_agent_account_is_used(guard):
    guard["registry"]["doc"]["targets"]["shop-amysql"]["monitoring"] = None
    target_registry.reset()
    cred = action_guard.resolve_credential("mysql", "readonly", "shop-amysql")
    assert cred["secret_arn"] == secret("example-env/mysql/readonly") and "login" not in cred
    assert action_guard.open_login(cred, 3306, "mysql") == {
        "host": f"shop-amysql.cluster-{RDS}", "port": 3306, "username": "agent_ro", "password": AGENT_RO_PW,
        "dbname": "information_schema"}


def test_guard__a_plain_rds_instance_is_reached_with_the_monitoring_account(guard):
    cred = action_guard.resolve_credential("mysql", "readonly", "shop-mysql")
    assert cred["login"] == {"format": "password", "username": "monitor", "host": f"shop-mysql.{RDS}", "port": 3306, "kind": "rds_instance"}
    assert action_guard.open_login(cred, 3306, "mysql") == {
        "host": f"shop-mysql.{RDS}", "port": 3306, "username": "monitor", "password": MONITOR_PW, "dbname": "mysql"}
    login = action_guard.open_login(action_guard.resolve_credential("postgresql", "readonly", "shop-pg16"), 5432, "postgres")
    assert (login["username"], login["dbname"], login["port"]) == ("monitor", "postgres", 5432)
    # 조치용 계정은 대상 목록에 없다: 모니터링 계정으로는 조치하지 않는다
    with pytest.raises(action_guard.GuardError) as refused:
        action_guard.resolve_credential("mysql", "action", "shop-mysql")
    assert refused.value.code == "NO_CREDENTIAL"
    with pytest.raises(action_guard.GuardError) as unknown:
        action_guard.resolve_credential("mysql", "readonly", "not-monitored")
    assert unknown.value.code == "UNKNOWN_TARGET"


def test_guard__the_address_in_the_list_must_be_the_address_rds_reports(guard):
    """목록 파일만 믿고 접속하지 않는다: 식별자로 조회한 실제 엔드포인트와 다르면 시크릿을 쓰지 않는다."""
    guard["rds"].instances["shop-mysql"] = f"moved.{RDS}"
    cred = action_guard.resolve_credential("mysql", "readonly", "shop-mysql")
    with pytest.raises(action_guard.GuardError) as mismatch:
        action_guard.open_login(cred, 3306, "mysql")
    assert mismatch.value.code == "HOST_MISMATCH" and "monitor-password" not in str(mismatch.value)
    action_guard._endpoint_cache.clear()
    del guard["rds"].instances["shop-mysql"]
    with pytest.raises(action_guard.GuardError) as missing:
        action_guard.open_login(cred, 3306, "mysql")
    assert missing.value.code == "TARGET_LOOKUP_FAILED"


def test_guard__the_auto_discovery_secret_is_json_with_the_user_name_inside(guard):
    entry = guard["registry"]["doc"]["targets"]["shop-mysql"]
    entry["monitoring"] = {"username": None, "secret_arn": secret("/db-monitoring/shop-mysql/credentials"), "format": "json"}
    guard["secrets"].values[secret("/db-monitoring/shop-mysql/credentials")] = json.dumps({"username": "disco", "password": DISCO_PW})
    target_registry.reset()
    login = action_guard.open_login(action_guard.resolve_credential("mysql", "readonly", "shop-mysql"), 3306, "mysql")
    assert (login["username"], login["password"]) == ("disco", "pw-2")
    guard["secrets"].values[secret("/db-monitoring/shop-mysql/credentials")] = "not json"
    with pytest.raises(action_guard.GuardError) as bad:
        action_guard.open_login(action_guard.resolve_credential("mysql", "readonly", "shop-mysql"), 3306, "mysql")
    assert bad.value.code == "BAD_SECRET" and "not json" not in str(bad.value)


# ───────────────────────────── 조사 흐름: 인스턴스 대상 ─────────────────────────────

def _load(name: str, path: Path, env=None):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with patch("boto3.client"), patch("boto3.resource"), patch.dict(os.environ, env or {}):
        spec.loader.exec_module(module)
    return module


def test_checks__a_plain_instance_gets_no_aurora_replication_check_and_reads_the_instance_log_group():
    sys.path.insert(0, str(AGENT / "workflow" / "src"))
    checks = _load("targets_checks", AGENT / "workflow" / "src" / "checks.py")
    for engine in ("postgresql", "mysql"):
        assert checks.for_target(engine, "aurora_cluster", "writer") is checks.CHECKS[engine]        # Aurora 는 그대로
        single = checks.for_target(engine, "rds_instance", "single")
        ids = [c["id"] for c in single]
        assert not any(i.endswith("-REPL") or i.endswith("-RLAG") for i in ids)
        assert len(single) == len(checks.CHECKS[engine]) - 1
        logs = [c for c in single if c.get("tool") in ("get_postgresql_error_log", "get_mysql_error_log")]
        assert [c["args"]["is_cluster"] for c in logs] == [False]
        replica = checks.for_target(engine, "rds_instance", "replica")
        lag = [c for c in replica if c["id"].endswith("-RLAG")]
        assert len(lag) == 1 and (lag[0]["metric"], lag[0]["dims"], lag[0]["unit"]) == ("ReplicaLag", {"DBInstanceIdentifier": "{W}"}, "s")
    assert checks.for_target("sqlserver", "rds_instance", "single") is checks.CHECKS["sqlserver"]
    # 원본 목록은 바뀌지 않는다
    assert "is_cluster" not in next(c for c in checks.CHECKS["mysql"] if c.get("tool") == "get_mysql_error_log")["args"]


def test_intake__a_listed_target_uses_the_registered_metric_name_whatever_the_label_mode(monkeypatch):
    sys.path.insert(0, str(AGENT / "workflow" / "src"))
    intake = _load("targets_intake", AGENT / "workflow" / "src" / "intake.py", {"ACCOUNT_ID": ACCOUNT, "AWS_REGION": REGION})
    for mode in ("cluster_endpoint", "per_instance", "target_id"):
        monkeypatch.setenv("AMP_LABEL_MODE", mode)
        spec = {"kind": "rds_instance", "registry": True, "metric_label": "pg-sixteen", "amp_label": "pg-sixteen"}
        assert intake.metric_scope(spec, {"instance_id": "shop-pg16"}) == ("pg-sixteen", 'db_instance="pg-sixteen"')
    cache = {"kind": "replication_group", "registry": True, "metric_label": "shop-cache"}
    assert intake.metric_scope(cache, {"nodes": ["shop-cache-001"]}) == ("", 'job="redis",db_instance=~"shop\\\\-cache|shop\\\\-cache\\\\-001"')


def test_log_tools__the_instance_log_group_is_chosen_for_a_listed_plain_instance(registry, monkeypatch):
    strands, package = type(sys)("strands"), type(sys)("security")
    strands.tool, package.target_registry = (lambda f: f), target_registry          # 도구 데코레이터와 대상 목록만 쓰는 모듈
    monkeypatch.setitem(sys.modules, "strands", sys.modules.get("strands") or strands)
    monkeypatch.setitem(sys.modules, "security", package)
    monkeypatch.setitem(sys.modules, "security.target_registry", target_registry)
    logs = _load("targets_logs", AGENT / "tools" / "log_analysis_tools.py")
    assert logs._rds_log_scope("shop-mysql", True) == "instance"          # 대상 목록이 인스턴스로 안다
    assert logs._rds_log_scope("shop-amysql", True) == "cluster"
    assert logs._rds_log_scope("unknown-db", True) == "cluster"           # 모르는 식별자는 예전과 같다
    assert logs._rds_log_scope("shop-amysql", False) == "instance"        # 호출한 쪽이 인스턴스라고 하면 그대로
