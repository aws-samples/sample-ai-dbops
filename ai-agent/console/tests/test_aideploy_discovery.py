"""
AI 스택 배포: 읽기 전용 조회(aideploy/discovery.py) 오프라인 시험. AWS 호출 없음 — boto3 세션·클라이언트와 cfn 은
tests/fixtures_aideploy/aws_fakes.py 의 대역이고 응답은 합성 데이터다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_discovery.py
"""

import importlib.util
import json
import re
import sys
from collections import Counter
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError

CONSOLE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures_aideploy"
for _path in (str(CONSOLE), str(FIXTURES)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import aws_fakes as kit  # noqa: E402
from aideploy import contract, discovery  # noqa: E402

# RDS 가 만든 관리형 마스터 시크릿의 이름 (값이 아니다)
PG_RDS_MANAGED_NAME = "rds!cluster-0aaa"
MYSQL_RDS_MANAGED_NAME = "rds!cluster-0bbb"
MSSQL_RDS_MANAGED_NAME = "rds!db-0ccc"
FAKE_AWS_CREDENTIAL = "x"           # 요청 모양만 보는 boto3 세션의 더미 자격 증명
PACKAGE = CONSOLE / "aideploy"


def facts_of(world, **kwargs):
    disco, session, cfn = world.discovery(discovery)
    return disco.facts(kit.ENV, kwargs.pop("infra_prefix", kit.PREFIX), **kwargs), session, cfn


def secrets_by_name(facts):
    return {row["name"]: row for row in facts["secrets"]}


# ───────────────────────────── Facts 모양 ─────────────────────────────
def test_discovery__facts_example_of_the_spec_from_canned_responses():
    facts, _, _ = facts_of(kit.World.example())
    expected = kit.facts_example()
    assert {key: facts[key] for key in expected} == expected
    assert list(facts)[:len(expected) - 1] == list(expected)[:-1]          # 키 순서도 SPEC 13.3 과 같다
    assert set(facts) - set(expected) == {"env_secrets", "workflow_app_branch", "app_services"}      # 추가 키는 셋뿐
    assert facts["env_secrets"] == [] and facts["workflow_app_branch"] is None and facts["app_services"] == []
    json.dumps(facts)                                                      # 그대로 JSON 이 된다


def test_discovery__facts_example_survives_pagination():
    """모든 목록을 한 줄씩 나눠 줘도 같은 Facts 가 나오고, 이어 읽기 토큰이 그대로 다음 호출에 실린다."""
    one_page, _, _ = facts_of(kit.World.example())
    paged, session, _ = facts_of(kit.World.example(page_size=1))
    assert paged == one_page
    calls = session.calls()
    assert [kw.get("NextToken") for name, op, kw in calls if op == "list_rules"] == [None, "1", "2", "3"]
    assert [kw.get("NextToken") for name, op, kw in calls if op == "list_secrets"] == [None, "1"]


def test_discovery__default_world_equals_the_preflight_fixture():
    """사전 확인 시험이 쓰는 good_facts() 는 Discovery 가 실제로 만드는 모양이다 (세 엔진, 한 줄씩 나눈 목록)."""
    facts, session, _ = facts_of(kit.World(page_size=1))
    assert facts == kit.good_facts()
    counts = {}
    for name, operation, _ in session.calls():
        counts[(name, operation)] = counts.get((name, operation), 0) + 1
    assert counts[("rds", "describe_db_clusters")] == 2 and counts[("rds", "describe_db_instances")] == 2
    assert counts[("ec2", "describe_subnets")] == 4 and counts[("ec2", "describe_route_tables")] == 3
    assert counts[("ec2", "describe_security_groups")] == 3 and counts[("secretsmanager", "list_secrets")] == 7
    assert counts[("elasticache", "describe_replication_groups")] == 2


def test_discovery__stacks_and_exports_come_from_the_injected_cfn():
    world = kit.World()
    world.stacks = kit.owned_stacks(("deployer", "bootstrap"))
    facts, _, cfn = facts_of(world)
    assert facts["stacks"]["bootstrap"] == kit.stack_info("bootstrap")
    assert facts["stacks"]["gateway"] is None and set(facts["stacks"]) == {*contract.MANAGED_KEYS, "appsignals_mcp"}
    assert [arg for name, arg in cfn.calls if name == "describe"] == [
        kit.ENV + suffix for suffix in ("-ai-deployer", "-bootstrap", "-gateway", "-harness", "-executor", "-workflow",
                                        "-appsignals-mcp")]
    assert facts["exports"] == kit.base_exports()


def test_discovery__too_many_pages_is_an_error_not_a_partial_answer(monkeypatch):
    monkeypatch.setattr(discovery, "MAX_PAGES", 2)
    world = kit.World(page_size=1)
    disco, _, _ = world.discovery(discovery)
    with pytest.raises(discovery.AwsError) as caught:
        disco.facts(kit.ENV, kit.PREFIX)
    assert caught.value.text == "ec2:DescribeRouteTables: TooManyResults"       # 라우트 테이블 3개 = 3쪽


# ───────────────────────────── 읽기 전용 연산만 ─────────────────────────────
def test_discovery__only_read_only_operations_of_spec_3_4_are_called(monkeypatch, tmp_path):
    kit.install_cluster(monkeypatch, tmp_path)                    # 설치한 클러스터가 있을 때만 보고된 서비스를 읽는다
    world = kit.World(page_size=2)
    world.app_summaries = [kit.service_summary("shop-web", "eks:example-eks/shop")]
    world.clusters[0] = kit.cluster("postgresql", managed_secret=PG_RDS_MANAGED_NAME)
    world.secrets += [kit.secret("rds!cluster-0aaa", kms="example-aws-key", owning="rds"),
                      kit.secret("typed/master", kms="example-customer-key")]
    world.kms_keys = {"example-aws-key": "AWS", "example-customer-key": "CUSTOMER"}
    world.rules = [{"Name": kit.ENV + "-alarm-to-incident", "State": "ENABLED"}]
    world.executions = [{"name": "run-1"}]
    world.stacks["appsignals_mcp"] = kit.stack_info("appsignals_mcp")      # 이 스택이 있을 때만 상태 머신 정의를 읽는다
    world.definition = kit.state_machine(app_branch=True)
    disco, session, cfn = world.discovery(discovery)
    disco.facts(kit.ENV, kit.PREFIX, typed_secret_names=("typed/master", "missing/secret"))
    disco.network(kit.VPC)
    called = {(name, operation) for name, operation, _ in session.calls()}
    assert called <= kit.SPEC_OPERATIONS
    assert called == set(discovery.OPERATIONS)                    # 표의 연산이 모두 쓰였고 그 밖의 것은 없다
    assert {name for name, _ in session.created} == {name for name, _ in discovery.OPERATIONS}
    assert {name for name, _ in cfn.calls} == {"describe", "exports"}
    assert all(kit.SECRET_VALUE_OPERATION not in operation for _, operation, _ in session.calls())
    assert not any(op.startswith(("create", "update", "delete", "put", "tag", "start", "invoke", "batch_get"))
                   for _, op, _ in session.calls())


def test_discovery__operation_table_is_a_subset_of_spec_3_4():
    assert set(discovery.OPERATIONS) <= kit.SPEC_OPERATIONS
    assert set(discovery.CFN_OPERATIONS.values()) == {"cloudformation:DescribeStacks", "cloudformation:ListExports"}
    spec = {"sts:GetCallerIdentity", "cloudformation:DescribeType", "rds:DescribeDBClusters",
            "rds:DescribeDBInstances", "rds:DescribeDBSubnetGroups", "elasticache:DescribeReplicationGroups",
            "ec2:DescribeVpcs", "ec2:DescribeSubnets", "ec2:DescribeRouteTables", "ec2:DescribeSecurityGroups",
            "secretsmanager:ListSecrets", "secretsmanager:DescribeSecret", "kms:DescribeKey", "aps:ListWorkspaces",
            "events:ListRules", "events:DescribeRule", "lambda:GetAccountSettings", "states:ListExecutions"}
    # SPEC 3.4 의 목록에 둘을 더했다 (읽기 전용): 배포된 워크플로에 애플리케이션 분기가 있는지 보는 것과, 서비스 조사의
    # 후보로 Application Signals 에 보고된 서비스를 읽는 것
    assert set(discovery.OPERATIONS.values()) == spec | {"states:DescribeStateMachine",
                                                         "application-signals:ListServices"}


def test_discovery__an_operation_outside_the_table_is_refused_before_any_call():
    disco, session, _ = kit.World().discovery(discovery)
    with pytest.raises(discovery.AwsError) as caught:
        disco._call("secretsmanager", kit.SECRET_VALUE_OPERATION, SecretId="x")
    assert caught.value.code == "OperationNotAllowed"
    assert session.created == [] and session.calls() == []


def test_discovery__package_never_names_the_secret_value_operation():
    """패키지의 어떤 파일에도 시크릿 값을 읽는 연산 이름이 없다 (이 패키지가 만든 두 파일 포함)."""
    needles = (kit.SECRET_VALUE_OPERATION, "GetSecret" + "Value", "batch_get_secret", "BatchGetSecret")
    for name in ("discovery.py", "preflight.py"):
        text = (PACKAGE / name).read_text(encoding="utf-8")
        assert not [needle for needle in needles if needle in text], name


def test_discovery__calls_fit_the_real_boto3_service_models(monkeypatch, tmp_path):
    """가짜가 받은 메서드와 인자 이름이 설치된 boto3 의 서비스 모델에 실제로 있다 (네트워크 없음)."""
    kit.install_cluster(monkeypatch, tmp_path)
    world = kit.World(page_size=1)
    world.app_summaries = [kit.service_summary("shop-web", "eks:example-eks/shop"),
                           kit.service_summary("shop-api", "eks:example-eks/shop")]
    world.secrets.append(kit.secret("typed/master", kms="example-customer-key"))
    world.executions = []
    world.stacks["appsignals_mcp"] = kit.stack_info("appsignals_mcp")
    world.definition = kit.state_machine()
    disco, session, _ = world.discovery(discovery)
    disco.facts(kit.ENV, kit.PREFIX, typed_secret_names=("typed/master",))
    disco.network(kit.VPC)
    real = boto3.Session(region_name=kit.REGION, aws_access_key_id=FAKE_AWS_CREDENTIAL, aws_secret_access_key=FAKE_AWS_CREDENTIAL)
    seen = set()
    for name, operation, kwargs in session.calls():
        client = real.client(name)
        api_name = client.meta.method_to_api_mapping[operation]         # 없는 메서드면 KeyError
        members = client.meta.service_model.operation_model(api_name).input_shape.members
        assert set(kwargs) <= set(members), (name, operation, sorted(kwargs))
        service = {"amp": "aps", "stepfunctions": "states"}.get(name, name)
        assert discovery.OPERATIONS[(name, operation)] == f"{service}:{api_name}"
        seen.add((name, operation))
    assert seen == set(discovery.OPERATIONS)


def test_discovery__constructor_is_silent_and_clients_are_created_on_first_use():
    world = kit.World()
    disco, session, cfn = world.discovery(discovery)
    assert session.created == [] and cfn.calls == []
    disco.network(kit.VPC)
    assert [name for name, _ in session.created] == ["ec2"]
    assert session.created[0][1]["region_name"] == kit.REGION
    disco.facts(kit.ENV)
    names = [name for name, _ in session.created]
    assert len(names) == len(set(names))                    # 서비스마다 한 번만 만든다
    assert "kms" not in names                               # 필요할 때까지 만들지 않는다


def test_discovery__five_second_cache_and_refresh():
    now = [kit.NOW]
    world = kit.World()
    disco, session, cfn = world.discovery(discovery, clock=lambda: now[0])
    first = disco.facts(kit.ENV, kit.PREFIX)
    before = Counter((n, o) for n, o, _ in session.calls())
    made, described = len(session.calls()), len(cfn.calls)
    world.unreserved = 5
    now[0] += 4.9
    again = disco.facts(kit.ENV, "other-prefix", typed_secret_names=("missing/secret",))
    assert again["lambda"] == first["lambda"] and again["fetched_at"] == first["fetched_at"]
    assert again["prefix_matches"] == {"clusters": [], "instances": [], "replication_groups": []}
    after = Counter((n, o) for n, o, _ in session.calls())
    assert after - before == Counter({("secretsmanager", "describe_secret"): 1}) and len(cfn.calls) == described
    disco.facts(kit.ENV, kit.PREFIX, typed_secret_names=("missing/secret",))
    assert len(session.calls()) == made + 1                 # 직접 입력한 이름도 5초 동안 한 번만 조회한다
    now[0] += 0.2
    assert disco.facts(kit.ENV, kit.PREFIX)["lambda"] == {"unreserved_concurrency": 5}
    world.unreserved = 7
    assert disco.facts(kit.ENV, kit.PREFIX)["lambda"] == {"unreserved_concurrency": 5}
    assert disco.facts(kit.ENV, kit.PREFIX, refresh=True)["lambda"] == {"unreserved_concurrency": 7}


def test_discovery__callers_get_their_own_copy():
    disco, _, _ = kit.World().discovery(discovery)
    first = disco.facts(kit.ENV, kit.PREFIX)
    first["databases"]["postgresql"].clear()
    first["exports"].clear()
    assert disco.facts(kit.ENV, kit.PREFIX) == kit.good_facts()
    network = disco.network(kit.VPC)
    network["subnets"].clear()
    assert len(disco.network(kit.VPC)["subnets"]) == 4


# ───────────────────────────── 시크릿: 후보만, 값·설명 없음 ─────────────────────────────
def test_discovery__secret_candidates_only():
    world = kit.World()
    world.clusters[1] = kit.cluster("mysql", managed_secret=MYSQL_RDS_MANAGED_NAME)
    world.secrets += [
        kit.secret("rds!cluster-0bbb", owning="rds"),                       # 목록에 있는 DB 의 관리 시크릿
        kit.secret("rds!db-0ccc", owning="rds"),                            # RDS 소유지만 목록의 DB 것이 아니다
        kit.secret(kit.ENV + "/postgresql/master"),                         # 이 환경 이름 아래: 금지
        kit.secret("example/sqlserver/master"),                             # 접두사 example 로 시작하는 DB 가 있다
        kit.secret("ex/mysql/master"),                                      # 접두사가 3자 미만
        kit.secret("example-db/valkey/master"), kit.secret("example-db/postgresql/master/old"),
    ]
    facts, _, _ = facts_of(world)
    rows = secrets_by_name(facts)
    assert set(rows) == {"example-db/postgresql/master", "example-db/mysql/master", "example-db/sqlserver/master",
                         "example/sqlserver/master", "rds!cluster-0bbb", "rds!db-0ccc"}
    assert (rows["rds!cluster-0bbb"]["source"], rows["rds!cluster-0bbb"]["engine"]) == ("rds-managed", "mysql")
    assert (rows["rds!db-0ccc"]["source"], rows["rds!db-0ccc"]["engine"]) == ("rds-owned", None)
    assert rows["rds!db-0ccc"]["owning_service"] == "rds"
    assert (rows["example/sqlserver/master"]["source"], rows["example/sqlserver/master"]["engine"]) == \
        ("named", "sqlserver")
    assert facts["databases"]["mysql"][0]["managed_master_secret"] == "rds!cluster-0bbb"
    assert [row["engine"] for row in facts["secrets"]] == ["postgresql", "mysql", "mysql", "sqlserver", "sqlserver",
                                                           None]
    for row in facts["secrets"]:
        assert set(row) == {"name", "arn", "kms", "deleted", "owning_service", "source", "engine"}
        assert contract.secret_name_allowed(row["name"], kit.ENV)


def test_discovery__named_candidate_follows_the_given_prefix_too():
    """<접두사>/<엔진>/master: 접두사는 그 엔진 DB 식별자의 앞부분이거나, 넘겨받은 접두사 그대로다."""
    world = kit.World()
    facts, _, _ = facts_of(world, infra_prefix="nothing")
    assert "nothing/postgresql/master" in secrets_by_name(facts)
    facts, _, _ = facts_of(world, infra_prefix=None)
    assert "nothing/postgresql/master" not in secrets_by_name(facts)
    assert facts["prefix_matches"] == {"clusters": [], "instances": [], "replication_groups": []}


def test_discovery__no_description_and_no_value_anywhere():
    world = kit.World()
    world.clusters[0] = kit.cluster("postgresql", managed_secret=PG_RDS_MANAGED_NAME)
    world.secrets.append(kit.secret("rds!cluster-0aaa", kms="example-aws-key", owning="rds"))
    world.secrets.append(kit.secret("typed/master"))
    world.kms_keys = {"example-aws-key": "AWS"}
    disco, session, _ = world.discovery(discovery)
    facts = disco.facts(kit.ENV, kit.PREFIX, typed_secret_names=("typed/master",))
    text = json.dumps(facts, ensure_ascii=False)
    assert kit.DESCRIPTION not in text and "Description" not in text and "Tags" not in text
    assert "SecretString" not in text and "AWSCURRENT" not in text
    for snapshot in disco._snapshots.values():                 # 캐시에도 남기지 않는다
        assert kit.DESCRIPTION not in repr(snapshot)
    assert kit.SECRET_VALUE_OPERATION not in session.clients["secretsmanager"].names()
    assert set(session.clients["secretsmanager"].names()) == {"list_secrets", "describe_secret"}


def test_discovery__typed_names_are_looked_up_by_name_and_denied_names_never():
    world = kit.World()
    world.secrets += [kit.secret("typed/master"), kit.secret(kit.ENV + "/mysql/action")]
    typed = ("typed/master", "missing/secret", "other-env/postgresql/readonly", kit.ENV + "/mysql/action",
             "OriginSecret-abc123", "bad name", 7, "example-db/mysql/master", "typed/master")
    disco, session, _ = world.discovery(discovery)
    facts = disco.facts(kit.ENV, kit.PREFIX, typed_secret_names=typed)
    rows = secrets_by_name(facts)
    assert rows["typed/master"] == {"name": "typed/master", "arn": kit.secret_arn("typed/master"), "kms": "default",
                                    "deleted": False, "owning_service": None, "source": "typed", "engine": None}
    assert "missing/secret" not in rows and "OriginSecret-abc123" not in rows
    assert rows["example-db/mysql/master"]["source"] == "named"            # 후보에 있으면 후보로 남는다
    described = [kw["SecretId"] for op, kw in session.clients["secretsmanager"].calls if op == "describe_secret"]
    assert described == ["typed/master", "missing/secret"]
    assert facts["secrets"][-1]["source"] == "typed"


def test_discovery__kms_key_manager():
    world = kit.World()
    names = {"aws": "kms/postgresql/master", "customer": "kms/mysql/master", "hidden": "kms/sqlserver/master"}
    world.secrets = [kit.secret(f"{kit.PREFIX}/postgresql/master"),
                     kit.secret(f"{kit.PREFIX}/mysql/master", kms="alias/aws/secretsmanager"),
                     kit.secret(names["aws"], kms="example-aws-key"),
                     kit.secret(names["customer"], kms="example-customer-key"),
                     kit.secret(names["hidden"], kms="example-hidden-key"),
                     kit.secret("unrelated/app/config", kms="example-unrelated-key")]
    world.kms_keys = {"example-aws-key": "AWS", "example-customer-key": "CUSTOMER",
                      "example-hidden-key": "AccessDeniedException"}
    disco, session, _ = world.discovery(discovery)
    rows = secrets_by_name(disco.facts(kit.ENV, "kms"))
    assert rows[f"{kit.PREFIX}/postgresql/master"]["kms"] == "default"
    assert rows[f"{kit.PREFIX}/mysql/master"]["kms"] == "default"
    assert rows[names["aws"]]["kms"] == "aws-managed"
    assert rows[names["customer"]]["kms"] == "customer"
    assert rows[names["hidden"]]["kms"] == "customer"          # 키 정책이 조회를 막으면 고객 관리 키로 본다
    keys = [kw["KeyId"] for _, kw in session.clients["kms"].calls]
    assert sorted(keys) == ["example-aws-key", "example-customer-key", "example-hidden-key"]   # 후보의 키만, 한 번씩
    disco.facts(kit.ENV, "kms")
    assert len(session.clients["kms"].calls) == 3


def test_discovery__kms_throttling_is_an_error_not_a_guess():
    world = kit.World()
    world.secrets = [kit.secret(f"{kit.PREFIX}/postgresql/master", kms="example-key")]
    world.kms_keys = {"example-key": "ThrottlingException"}
    disco, _, _ = world.discovery(discovery)
    with pytest.raises(discovery.AwsError) as caught:
        disco.facts(kit.ENV, kit.PREFIX)
    assert caught.value.text == "kms:DescribeKey: ThrottlingException"


def test_discovery__planned_deletion_is_listed_and_flagged():
    world = kit.World()
    world.secrets[0] = kit.secret(f"{kit.PREFIX}/postgresql/master", deleted=True)
    world.secrets.append(kit.secret(kit.ENV + "/mysql/readonly", deleted=True))
    disco, session, _ = world.discovery(discovery)
    facts = disco.facts(kit.ENV, kit.PREFIX)
    assert secrets_by_name(facts)[f"{kit.PREFIX}/postgresql/master"]["deleted"] is True
    assert secrets_by_name(facts)[f"{kit.PREFIX}/mysql/master"]["deleted"] is False
    assert facts["env_secrets"] == [kit.ENV + "/mysql/readonly"]            # 삭제 예약 중에도 이름을 차지한다
    assert session.clients["secretsmanager"].calls[0][1]["IncludePlannedDeletion"] is True


def test_discovery__env_secrets_are_names_only():
    world = kit.World()
    world.secrets += [kit.secret(kit.ENV + "/postgresql/readonly"), kit.secret(kit.ENV + "/extra"),
                      kit.secret(kit.ENV + "x/postgresql/readonly")]
    facts, _, _ = facts_of(world)
    assert facts["env_secrets"] == [kit.ENV + "/extra", kit.ENV + "/postgresql/readonly"]
    assert not [row for row in facts["secrets"] if row["name"].startswith(kit.ENV + "/")]


def test_discovery__managed_master_secret_missing_from_the_list_is_described_by_arn():
    world = kit.World()
    world.instances[0] = kit.instance(managed_secret=MSSQL_RDS_MANAGED_NAME)
    hidden = kit.secret("rds!db-0ccc", owning="rds")
    disco, session, _ = world.discovery(discovery)
    session.clients["secretsmanager"].handlers["describe_secret"] = lambda **kw: dict(hidden)
    facts = disco.facts(kit.ENV, kit.PREFIX)
    assert facts["databases"]["sqlserver"][0]["managed_master_secret"] == "rds!db-0ccc"
    row = secrets_by_name(facts)["rds!db-0ccc"]
    assert (row["source"], row["engine"], row["arn"]) == ("rds-managed", "sqlserver", kit.secret_arn("rds!db-0ccc"))
    assert [kw for op, kw in session.clients["secretsmanager"].calls if op == "describe_secret"] == [
        {"SecretId": kit.secret_arn("rds!db-0ccc")}]


# ───────────────────────────── 데이터베이스 ─────────────────────────────
def test_discovery__database_eligibility_and_reasons():
    world = kit.World()
    world.clusters += [
        kit.cluster("postgresql", identifier="old-postgresql-cluster", version="16.6"),
        kit.cluster("postgresql", identifier="plain-postgresql", aurora=False),
        kit.cluster("mysql", identifier="odd-mysql-cluster", port=3307, status="modifying"),
        {"DBClusterIdentifier": "docs", "Engine": "docdb", "Status": "available"},
    ]
    world.instances += [
        kit.instance(identifier="standalone-pg", engine="postgres", port=5432, version="17.2"),
        kit.instance(identifier="member-mysql", engine="mysql", port=3306, DBClusterIdentifier="plain-mysql"),
        kit.instance(identifier="maria", engine="mariadb", port=3306),
        kit.instance(identifier="creating-mssql", engine="sqlserver-ee", status="creating", Endpoint=None),
    ]
    facts, _, _ = facts_of(world)
    by_id = {db["identifier"]: db for engine in kit.ENGINES for db in facts["databases"][engine]}
    assert [db["identifier"] for db in facts["databases"]["postgresql"]] == [
        "example-db-postgresql-cluster", "old-postgresql-cluster", "plain-postgresql", "standalone-pg"]
    assert set(by_id) == {"example-db-postgresql-cluster", "old-postgresql-cluster", "plain-postgresql",
                          "standalone-pg", "example-db-mysql-cluster", "odd-mysql-cluster", "example-db-sqlserver",
                          "creating-mssql"}
    assert by_id["example-db-postgresql-cluster"]["eligible"] and by_id["example-db-sqlserver"]["eligible"]
    old = by_id["old-postgresql-cluster"]
    assert not old["eligible"] and "Aurora PostgreSQL 17 미만" in old["reason"] and "16.6" in old["reason"]
    assert (by_id["plain-postgresql"]["kind"], by_id["standalone-pg"]["kind"]) == ("rds_cluster", "rds_instance")
    # Aurora 가 아닌 다중 AZ DB 클러스터만 고를 수 없다. 클러스터가 아닌 RDS 인스턴스는 고를 수 있다 (PostgreSQL 17 이상이면)
    assert not by_id["plain-postgresql"]["eligible"]
    assert "Aurora 가 아닌 다중 AZ DB 클러스터는 지원하지 않습니다" in by_id["plain-postgresql"]["reason"]
    assert by_id["standalone-pg"]["eligible"] and not by_id["standalone-pg"]["reason"]
    odd = by_id["odd-mysql-cluster"]
    assert not odd["eligible"] and "3307" in odd["reason"] and "modifying" in odd["reason"]
    creating = by_id["creating-mssql"]
    assert not creating["eligible"] and creating["endpoint"] == "" and creating["port"] is None
    assert by_id["example-db-sqlserver"] == kit.good_facts()["databases"]["sqlserver"][0]
    for db in by_id.values():
        assert set(db) == set(kit.facts_example()["databases"]["postgresql"][0])


def test_discovery__cluster_without_a_known_subnet_group_is_not_eligible():
    world = kit.World()
    world.subnet_groups = []
    facts, session, _ = facts_of(world)
    db = facts["databases"]["postgresql"][0]
    assert db["vpc_id"] is None and db["subnet_ids"] == [] and not db["eligible"]
    assert "VPC 를 확인하지 못했습니다" in db["reason"]
    assert facts["vpcs"] == {kit.VPC: {"cidrs": [kit.VPC_CIDR]}}              # SQL Server 인스턴스의 VPC 는 안다


def test_discovery__prefix_matches_follow_the_frozen_builds():
    """고정 빌드와 같은 범위: Aurora 클러스터, RDS 인스턴스(MySQL · PostgreSQL · SQL Server), 복제 그룹 — 식별자가 접두사로
    시작하는 것. Aurora 가 아닌 다중 AZ DB 클러스터는 들어가지 않는다."""
    world = kit.World()
    world.clusters += [kit.cluster("postgresql", identifier="example-db-reporting"),
                       kit.cluster("mysql", identifier="example-db-plain", aurora=False),
                       kit.cluster("mysql", identifier="other-mysql-cluster")]
    world.instances += [kit.instance(identifier="example-db-sqlserver-2"),
                        kit.instance(identifier="example-db-pg-standalone", engine="postgres", port=5432)]
    facts, _, _ = facts_of(world)
    assert facts["prefix_matches"] == {
        "clusters": ["example-db-mysql-cluster", "example-db-postgresql-cluster", "example-db-reporting"],
        "instances": ["example-db-pg-standalone", "example-db-sqlserver", "example-db-sqlserver-2"],
        "replication_groups": ["example-db-valkey"]}
    facts, _, _ = facts_of(world, infra_prefix="other")
    assert facts["prefix_matches"] == {"clusters": ["other-mysql-cluster"], "instances": [],
                                       "replication_groups": ["other-cache"]}


def test_discovery__frozen_builds_use_the_same_target_rule():
    """prefix_matches 가 흉내 내는 고정 코드가 그대로인지 (읽기만 한다)."""
    workflow = (CONSOLE.parent / "workflow" / "build.py").read_text(encoding="utf-8")
    assert 'cid.startswith(INFRA_PREFIX) and engine' in workflow
    assert 'iid.startswith(INFRA_PREFIX) and d["Engine"].startswith("sqlserver")' in workflow
    assert 'rg["ReplicationGroupId"].startswith(INFRA_PREFIX)' in workflow
    assert '{"aurora-postgresql": "postgresql", "aurora-mysql": "mysql"}' in workflow
    templates = "".join((CONSOLE.parent / d / "template.yaml").read_text(encoding="utf-8")
                        for d in ("gateway", "harness-project"))
    assert set(re.findall(r"AWS::BedrockAgentCore::\w+", templates)) == set(discovery.AGENTCORE_TYPES)
    workflow_template = (CONSOLE.parent / "workflow" / "template.yaml").read_text(encoding="utf-8")
    assert 'Name: !Sub "${EnvName}' + discovery.ALARM_RULE_SUFFIX + '"' in workflow_template
    assert 'StateMachineName: !Sub "${EnvName}' + discovery.STATE_MACHINE_SUFFIX + '"' in workflow_template


# ───────────────────────────── 네트워크 ─────────────────────────────
@pytest.mark.parametrize("routes,expected", [
    ([], "none"),
    (None, "none"),
    ([{"DestinationCidrBlock": "100.64.0.0/16", "GatewayId": "local", "State": "active"}], "none"),
    ([{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-0abc", "State": "active"}], "nat"),
    ([{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-0abc", "State": "active"}], "igw"),
    ([{"DestinationCidrBlock": "0.0.0.0/0", "TransitGatewayId": "tgw-0abc", "State": "active"}], "other"),
    ([{"DestinationCidrBlock": "0.0.0.0/0", "VpcPeeringConnectionId": "pcx-0abc", "State": "active"}], "other"),
    ([{"DestinationCidrBlock": "0.0.0.0/0", "NetworkInterfaceId": "eni-0abc", "InstanceId": "i-0abc"}], "other"),
    ([{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "vgw-0abc", "State": "active"}], "other"),
    ([{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-0abc", "State": "blackhole"}], "none"),
    ([{"DestinationIpv6CidrBlock": "::/0", "EgressOnlyInternetGatewayId": "eigw-0abc", "State": "active"}], "none"),
    ([{"DestinationPrefixListId": "pl-0abc", "GatewayId": "vpce-0abc", "State": "active"},
      {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-0abc", "State": "active"}], "nat"),
])
def test_discovery__route_classification(routes, expected):
    assert discovery.classify_route(routes) == expected


def test_discovery__subnet_routes_use_the_explicit_table_then_the_main_table():
    world = kit.World()
    world.route_tables = [
        kit.route_table("rtb-0main", main=True, default={"TransitGatewayId": "tgw-0abc0abc0abc0abc0"}),
        kit.route_table("rtb-0public", subnets=(kit.SUBNET_PUBLIC,), default={"GatewayId": "igw-0abc0abc0abc0abc0"}),
        kit.route_table("rtb-0nat", subnets=(kit.SUBNET_A,), default={"NatGatewayId": "nat-0abc0abc0abc0abc0"}),
        kit.route_table("rtb-0none", subnets=(kit.SUBNET_ISOLATED,)),
    ]
    facts, _, _ = facts_of(world)
    assert {s["id"]: s["route"] for s in facts["subnets"]} == {
        kit.SUBNET_A: "nat", kit.SUBNET_B: "other", kit.SUBNET_PUBLIC: "igw", kit.SUBNET_ISOLATED: "none"}
    assert [s["id"] for s in facts["subnets"]] == sorted(s["id"] for s in facts["subnets"])


def test_discovery__vpc_cidr_blocks_only_when_associated():
    world = kit.World()
    world.vpcs[0]["CidrBlockAssociationSet"] += [
        {"CidrBlock": "100.65.0.0/16", "CidrBlockState": {"State": "associated"}},
        {"CidrBlock": "100.66.0.0/16", "CidrBlockState": {"State": "disassociated"}}]
    facts, _, _ = facts_of(world)
    assert facts["vpcs"] == {kit.VPC: {"cidrs": [kit.VPC_CIDR, "100.65.0.0/16"]}}


def test_discovery__security_group_rules_are_normalised():
    rules = discovery.ingress_rules([
        kit.permission("tcp", 5432, cidrs=("100.64.12.0/24", "100.64.11.0/24")),
        kit.permission("-1", cidrs=("100.64.0.0/16",)),
        kit.permission("6", 1024, 2048, groups=("sg-0eee0eee0eee0eee0",)),
        kit.permission("udp", 53, cidrs=("100.64.0.0/16",)),
        {"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "Ipv6Ranges": [{"CidrIpv6": "2001:db8::/32"}]},
    ])
    assert rules == [
        {"protocol": "tcp", "from": 5432, "to": 5432, "cidrs": ["100.64.11.0/24", "100.64.12.0/24"], "groups": []},
        {"protocol": "all", "from": None, "to": None, "cidrs": ["100.64.0.0/16"], "groups": []},
        {"protocol": "tcp", "from": 1024, "to": 2048, "cidrs": [], "groups": ["sg-0eee0eee0eee0eee0"]},
        {"protocol": "udp", "from": 53, "to": 53, "cidrs": ["100.64.0.0/16"], "groups": []},
        {"protocol": "tcp", "from": 5432, "to": 5432, "cidrs": [], "groups": []},
    ]
    assert discovery.ingress_rules(None) == []
    assert kit.ACCOUNT not in json.dumps(rules)                 # 참조 그룹의 소유 계정은 싣지 않는다


def test_discovery__network_lists_the_subnets_of_one_vpc():
    disco, session, _ = kit.World(page_size=1).discovery(discovery)
    result = disco.network(kit.VPC)
    assert result == {"vpc": {"id": kit.VPC, "cidrs": [kit.VPC_CIDR]}, "subnets": [
        {"id": kit.SUBNET_A, "az": kit.REGION + "a", "cidr": kit.CIDR_A, "route": "nat", "selectable": True},
        {"id": kit.SUBNET_B, "az": kit.REGION + "b", "cidr": kit.CIDR_B, "route": "nat", "selectable": True},
        {"id": kit.SUBNET_PUBLIC, "az": kit.REGION + "a", "cidr": kit.CIDR_PUBLIC, "route": "igw",
         "selectable": False},
        {"id": kit.SUBNET_ISOLATED, "az": kit.REGION + "c", "cidr": kit.CIDR_ISOLATED, "route": "none",
         "selectable": False}]}
    assert {name for name, _, _ in session.calls()} == {"ec2"}
    made = len(session.calls())
    disco.network(kit.VPC)
    assert len(session.calls()) == made
    assert disco.network("vpc-0fff0fff0fff0fff0") == {"vpc": {"id": "vpc-0fff0fff0fff0fff0", "cidrs": []},
                                                     "subnets": []}


# ───────────────────────────── 나머지 사실 ─────────────────────────────
def test_discovery__alarm_rule_and_state_machine_absent_are_null():
    facts, _, _ = facts_of(kit.World())
    assert facts["alarm_rule"] is None and facts["running_executions"] is None
    assert facts["alarm_rules_enabled"] == []


def test_discovery__alarm_rules_and_running_executions():
    world = kit.World(page_size=2)
    world.rules = [{"Name": kit.ENV + "-alarm-to-incident", "State": "ENABLED"},
                   {"Name": "b-alarm-to-incident", "State": "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"},
                   {"Name": "a-alarm-to-incident", "State": "ENABLED"},
                   {"Name": "c-alarm-to-incident", "State": "DISABLED"},
                   {"Name": "alarm-to-incident-report", "State": "ENABLED"}]
    world.executions = [{"name": f"run-{n}"} for n in range(5)]
    facts, session, _ = facts_of(world)
    assert facts["alarm_rule"] == {"name": kit.ENV + "-alarm-to-incident", "state": "ENABLED"}
    assert facts["alarm_rules_enabled"] == ["a-alarm-to-incident", "b-alarm-to-incident"]
    assert facts["running_executions"] == 5
    assert len([1 for _, op, _ in session.calls() if op == "list_executions"]) == 3


def test_discovery__workflow_app_branch_is_read_from_the_deployed_state_machine_only_with_the_mcp_stack():
    """Application Signals 스택이 있을 때만, 지금 배포된 <ENV>-incident 의 정의에 애플리케이션 분기가 있는지 읽는다.
    MCP 스택의 파라미터가 아니라 워크플로 자신이 기준이다. 정의의 내용은 Facts 에 싣지 않는다."""
    world = kit.World()
    world.definition = kit.state_machine(app_branch=True)
    facts, session, _ = facts_of(world)                         # MCP 스택이 없다: 읽지 않는다
    assert facts["workflow_app_branch"] is None
    assert not [1 for _, op, _ in session.calls() if op == "describe_state_machine"]
    for definition, expected in ((kit.state_machine(app_branch=True), True), (kit.state_machine(), False),
                                 (None, False),                                  # 상태 머신이 없으면 분기도 없다
                                 ("not json", None), ("{}", None), ('{"States": []}', None), ('{"States": {}}', None)):
        world = kit.World()
        world.stacks["appsignals_mcp"] = kit.stack_info("appsignals_mcp")
        world.definition = definition
        facts, session, _ = facts_of(world)
        assert facts["workflow_app_branch"] is expected, definition
        calls = [kwargs for _, op, kwargs in session.calls() if op == "describe_state_machine"]
        assert calls == [{"stateMachineArn": kit.arn("states", "stateMachine:" + kit.ENV + "-incident")}]
        assert "AppHealthCheck" not in json.dumps(facts) and "QueryLanguage" not in json.dumps(facts)
    # 지워진 MCP 스택은 없는 것이다
    world = kit.World()
    world.stacks["appsignals_mcp"] = kit.stack_info("appsignals_mcp", "DELETE_COMPLETE")
    world.definition = kit.state_machine(app_branch=True)
    assert facts_of(world)[0]["workflow_app_branch"] is None
    assert discovery.has_app_branch(kit.state_machine(app_branch=True)) is True
    assert discovery.has_app_branch(None) is None and discovery.has_app_branch(b"\xff") is None


# ───────────────────────────── 서비스 조사 후보 (Application Signals 에 보고된 서비스) ─────────────────────────────
def test_discovery__reported_services_are_not_asked_for_without_an_installed_cluster():
    """설치 마법사가 배포한 클러스터가 없는 콘솔: 후보는 빈 목록이고 Application Signals 를 부르지 않는다."""
    world = kit.World()
    world.app_summaries = [kit.service_summary("shop-web", "eks:example-eks/shop")]
    facts, session, _ = facts_of(world)
    assert facts["app_services"] == [] and "app_services_error" not in facts and "own_cluster" not in facts
    assert "application-signals" not in {name for name, _ in session.created}


def test_discovery__reported_services_of_the_installed_cluster_only(monkeypatch, tmp_path):
    kit.install_cluster(monkeypatch, tmp_path)
    world = kit.World(page_size=2)
    world.app_summaries = [
        kit.service_summary("shop-web", "eks:example-eks/shop"), kit.service_summary("shop-api", "eks:example-eks/shop"),
        kit.service_summary("shop-web", "eks:example-eks/shop"),                              # 같은 서비스가 두 번
        kit.service_summary("pay-api", "eks:example-eks/pay"),
        kit.service_summary("other-web", "eks:other-eks/shop"),                               # 다른 클러스터
        kit.service_summary("prefix-web", "eks:example-eks-2/shop"),                          # 이름이 이 클러스터로 시작할 뿐
        kit.service_summary("bucket", "eks:example-eks/shop", kind="AWS::Resource"),          # 서비스가 아니다
        # 계측되지 않은 자동 발견 항목: MetricReferences 가 비어 있지 않고 Namespace 가 "N/A" 인 자리표시자 하나다
        kit.service_summary("coredns", "eks:example-eks/kube-system", metrics=False),
        kit.service_summary("aws-node", "eks:example-eks/kube-system", metrics=False),
        kit.service_summary("discovered", "eks:example-eks/shop", metrics=False),
        {**kit.service_summary("no-references", "eks:example-eks/shop"), "MetricReferences": []},
        {**kit.service_summary("null-references", "eks:example-eks/shop"), "MetricReferences": None},
        {**kit.service_summary("odd-references", "eks:example-eks/shop"), "MetricReferences": ["Latency", None, 7]},
        {**kit.service_summary("other-namespace", "eks:example-eks/shop"),
         "MetricReferences": [{"Namespace": "AWS/ApplicationELB", "MetricType": "LATENCY", "MetricName": "Latency"}]},
        # 자리표시자와 실제 지표가 함께 온 항목은 계측된 서비스다
        {**kit.service_summary("pay-worker", "eks:example-eks/pay"),
         "MetricReferences": [dict(kit.UNINSTRUMENTED_REFERENCE), kit.metric_reference("pay-worker")]},
        kit.service_summary("generic-app", "generic:default"), kit.service_summary("bad-env", "eks:example-eks/Shop"),
        {"KeyAttributes": {"Type": "Service", "Name": 7, "Environment": "eks:example-eks/shop"},
         "MetricReferences": [{"MetricName": "Latency"}]},
        {"KeyAttributes": None}, "broken",
    ]
    facts, session, _ = facts_of(world)
    assert facts["own_cluster"] == kit.OWN_CLUSTER and "app_services_error" not in facts
    assert facts["app_services"] == [{"environment": "eks:example-eks/pay", "services": ["pay-api", "pay-worker"]},
                                     {"environment": "eks:example-eks/shop", "services": ["shop-api", "shop-web"]}]
    # 자동 발견만 된 워크로드의 네임스페이스(kube-system)는 후보의 환경으로도 나오지 않는다
    assert "kube-system" not in json.dumps(facts["app_services"]) and "coredns" not in json.dumps(facts["app_services"])
    calls = [kwargs for name, op, kwargs in session.calls() if (name, op) == ("application-signals", "list_services")]
    assert len(calls) == 10 and [kw.get("NextToken") for kw in calls] == [None, *(str(n) for n in range(2, 20, 2))]
    assert calls[0]["EndTime"].timestamp() == kit.NOW                # 조회 구간은 콘솔의 시계로 정한다 (24시간)
    assert (calls[0]["EndTime"] - calls[0]["StartTime"]).total_seconds() == discovery.APP_SERVICE_HOURS * 3600 == 86400
    text = json.dumps(facts["app_services"])                        # 이름과 환경뿐이다 (지표·속성은 싣지 않는다)
    assert "Latency" not in text and "PlatformType" not in text and "Dimensions" not in text
    # 조회 결과는 다른 Facts 와 같이 5초 동안 다시 쓴다
    disco, session, _ = world.discovery(discovery)
    disco.facts(kit.ENV, kit.PREFIX), disco.facts(kit.ENV, kit.PREFIX)
    assert len([1 for name, op, _ in session.calls() if op == "list_services"]) == 10


@pytest.mark.parametrize("references,instrumented", [
    ([kit.metric_reference("shop-web")], True),
    ([kit.metric_reference("shop-web", "Fault"), kit.metric_reference("shop-web", "Error")], True),
    ([dict(kit.UNINSTRUMENTED_REFERENCE), kit.metric_reference("shop-web")], True),
    ([dict(kit.UNINSTRUMENTED_REFERENCE)], False),                   # 자동 발견만 된 워크로드 (실환경의 모양)
    ([], False), (None, False), (["ApplicationSignals"], False), ([None], False),
    ([{"Namespace": "applicationsignals"}], False), ([{"Namespace": "N/A"}], False), ([{"MetricName": "Latency"}], False),
])
def test_discovery__a_service_is_instrumented_only_when_it_reports_application_signals_metrics(references, instrumented):
    """MetricReferences 가 비어 있지 않다는 것만으로는 계측된 서비스가 아니다: 계측하지 않은 워크로드에도 Namespace 가
    "N/A" 인 자리표시자가 하나 온다. 콘솔의 Application Signals 화면(appsignals_api._references)과 같은 기준이다."""
    summary = {"KeyAttributes": {"Type": "Service", "Name": "shop-web", "Environment": "eks:example-eks/shop"},
               "MetricReferences": references}
    assert discovery._instrumented(summary) is instrumented
    assert discovery._instrumented({}) is False and discovery.APP_METRIC_NAMESPACE == "ApplicationSignals"


def test_discovery__only_uninstrumented_workloads_mean_no_candidates(monkeypatch, tmp_path):
    """새 클러스터에 애드온만 설치한 상태: 목록에는 시스템 워크로드만 있고, 조사 대상으로 고를 것은 없다."""
    kit.install_cluster(monkeypatch, tmp_path)
    world = kit.World()
    world.app_summaries = [kit.service_summary(name, "eks:example-eks/" + namespace, metrics=False)
                           for name, namespace in (("coredns", "kube-system"), ("aws-node", "kube-system"),
                                                   ("cloudwatch-agent", "amazon-cloudwatch"))]
    facts, _, _ = facts_of(world)
    assert facts["app_services"] == [] and "app_services_error" not in facts
    api = (CONSOLE / "appsignals_api.py").read_text(encoding="utf-8")       # 화면 쪽도 같은 네임스페이스로 가린다
    assert 'NAMESPACE = "ApplicationSignals"' in api and "def _references(" in api


def test_discovery__reported_services_stop_at_the_page_limit_without_failing(monkeypatch, tmp_path):
    kit.install_cluster(monkeypatch, tmp_path)
    monkeypatch.setattr(discovery, "APP_SERVICE_PAGES", 2)
    world = kit.World(page_size=1)
    world.app_summaries = [kit.service_summary(f"svc-{i}", "eks:example-eks/shop") for i in range(5)]
    facts, _, _ = facts_of(world)                                   # 후보 목록은 일부만 읽어도 된다 (오류로 끝내지 않는다)
    assert facts["app_services"] == [{"environment": "eks:example-eks/shop", "services": ["svc-0", "svc-1"]}]


@pytest.mark.parametrize("error,text", [
    (kit.client_error("ListServices", "AccessDeniedException"), "application-signals:ListServices: AccessDeniedException"),
    (kit.client_error("ListServices", "ValidationException"), "application-signals:ListServices: ValidationException"),
    (EndpointConnectionError(endpoint_url="https://application-signals.example.internal"),
     "application-signals:ListServices: EndpointConnectionError"),
])
def test_discovery__reported_services_that_cannot_be_read_do_not_fail_the_other_facts(monkeypatch, tmp_path, error, text):
    """서비스 조사는 선택 기능이다: 이 조회가 실패해도 나머지 Facts 는 그대로 나온다. 까닭은 연산과 오류 코드뿐이다."""
    kit.install_cluster(monkeypatch, tmp_path)
    world = kit.World()
    world.errors[("application-signals", "list_services")] = error
    facts, _, _ = facts_of(world)
    assert facts["app_services"] is None and facts["app_services_error"] == text
    expected = kit.good_facts()
    assert {key: facts[key] for key in expected if key != "app_services"} \
        == {key: value for key, value in expected.items() if key != "app_services"}
    assert kit.ACCOUNT not in facts["app_services_error"] and "arn:" not in facts["app_services_error"]


def test_discovery__an_unusable_installation_record_means_no_installed_cluster(monkeypatch, tmp_path):
    for content in ('{"cluster_name": "bad name"}', '{"cluster_name": 7}', "[]", "not json", None):
        kit.install_cluster(monkeypatch, tmp_path)
        record = tmp_path / "installer-data" / "deployed.json"
        if content is None:
            record.unlink()
        else:
            record.write_text(content, encoding="utf-8")
        facts, session, _ = facts_of(kit.World())
        assert facts["app_services"] == [] and "application-signals" not in {name for name, _ in session.created}


def test_discovery__the_app_branch_rule_matches_what_the_workflow_build_generates():
    """실제 워크플로 빌드(ai-agent/workflow/statemachine.py)가 만든 정의로 본다: 분기 없는 정의에는 App 으로 시작하는
    상태가 없고, 분기가 있는 정의에는 있다. 그 모듈은 다른 기능의 것이라, 모양이 달라져 부를 수 없으면 건너뛴다."""
    path = PACKAGE.parents[1] / "workflow" / "statemachine.py"
    if not path.is_file():
        pytest.skip("ai-agent/workflow/statemachine.py 가 없다")
    spec = importlib.util.spec_from_file_location("workflow_statemachine_for_aideploy_discovery", path)
    module = importlib.util.module_from_spec(spec)
    prompts = {name: "prompt " + name for name in ("hypothesize", "verify", "judge", "planner", "postcheck")}
    try:                    # 다른 기능의 모듈을 부르는 부분만 감싼다
        spec.loader.exec_module(module)
        plain = module.build(dict(prompts))
        branch = module.build_with_app(dict(prompts), {name: "application " + name for name in module.APP_PROMPT_NAMES})
    except (ImportError, AttributeError, TypeError, KeyError, ValueError) as error:
        pytest.skip(f"워크플로 빌드 모듈을 이 시험이 아는 방식으로 부를 수 없다 ({type(error).__name__})")
    assert discovery.has_app_branch(json.dumps(plain)) is False
    assert discovery.has_app_branch(json.dumps(branch)) is True


def test_discovery__identity_asks_sts_once_and_is_shared_with_facts():
    """상태 화면은 facts() 를 부르지 않는다. 배포 기록이 이 계정의 것인지 가릴 때는 identity() 로 계정만 묻는다."""
    disco, session, _ = kit.World().discovery(discovery)
    first = disco.identity()
    assert first == {"account_id": kit.ACCOUNT, "arn": kit.approver_prefix(kit.HOST_ROLE) + "i-0abc",
                     "role_name": kit.HOST_ROLE, "partition": "aws"}
    first["account_id"] = "changed"
    assert disco.identity()["account_id"] == kit.ACCOUNT
    assert [(name, op) for name, op, _ in session.calls()] == [("sts", "get_caller_identity")]
    disco, session, _ = kit.World().discovery(discovery)
    disco.facts(kit.ENV, kit.PREFIX)
    made = len(session.calls())
    assert disco.identity()["account_id"] == kit.ACCOUNT and len(session.calls()) == made      # facts 가 읽은 것을 쓴다
    world = kit.World()
    world.errors[("sts", "get_caller_identity")] = kit.client_error("GetCallerIdentity", "ExpiredToken")
    disco, _, _ = world.discovery(discovery)
    with pytest.raises(discovery.AwsError) as caught:
        disco.identity()
    assert caught.value.text == "sts:GetCallerIdentity: ExpiredToken"


def test_discovery__amp_workspaces_keep_the_api_order():
    world = kit.World()
    world.workspaces = [{"workspaceId": "ws-2", "status": {"statusCode": "CREATING"}},
                        {"workspaceId": "ws-1", "alias": "example-db-amp", "status": {"statusCode": "ACTIVE"}}]
    facts, _, _ = facts_of(world)
    assert facts["amp_workspaces"] == [{"id": "ws-2", "alias": "", "status": "CREATING"},
                                       {"id": "ws-1", "alias": "example-db-amp", "status": "ACTIVE"}]


def test_discovery__agentcore_types_missing_in_the_region():
    world = kit.World()
    world.types.discard("AWS::BedrockAgentCore::Harness")
    facts, session, _ = facts_of(world)
    assert facts["agentcore_types_available"] is False
    asked = [kw["TypeName"] for _, op, kw in session.calls() if op == "describe_type"]
    assert asked == list(discovery.AGENTCORE_TYPES)


@pytest.mark.parametrize("arn_resource,service,role", [
    ("assumed-role/" + kit.HOST_ROLE + "/i-0abc", "sts", kit.HOST_ROLE),
    ("role/operators/admin", "iam", "operators"),
    ("user/alice", "iam", None),
    ("root", "iam", None),
])
def test_discovery__identity(arn_resource, service, role):
    world = kit.World()
    world.identity["Arn"] = kit.arn(service, arn_resource, region="")
    facts, _, _ = facts_of(world)
    assert facts["identity"] == {"account_id": kit.ACCOUNT, "arn": world.identity["Arn"], "role_name": role,
                                 "partition": "aws"}


# ───────────────────────────── 오류 ─────────────────────────────
@pytest.mark.parametrize("client,operation,code,expected", [
    ("sts", "get_caller_identity", "ExpiredToken", "sts:GetCallerIdentity: ExpiredToken"),
    ("rds", "describe_db_clusters", "AccessDenied", "rds:DescribeDBClusters: AccessDenied"),
    ("ec2", "describe_subnets", "UnauthorizedOperation", "ec2:DescribeSubnets: UnauthorizedOperation"),
    ("secretsmanager", "list_secrets", "AccessDeniedException", "secretsmanager:ListSecrets: AccessDeniedException"),
    ("amp", "list_workspaces", "ThrottlingException", "aps:ListWorkspaces: ThrottlingException"),
    ("events", "describe_rule", "InternalException", "events:DescribeRule: InternalException"),
    ("stepfunctions", "list_executions", "AccessDeniedException", "states:ListExecutions: AccessDeniedException"),
    ("lambda", "get_account_settings", "TooManyRequestsException", "lambda:GetAccountSettings: TooManyRequestsException"),
    ("cloudformation", "describe_type", "CFNRegistryException", "cloudformation:DescribeType: CFNRegistryException"),
])
def test_discovery__aws_error_carries_only_operation_and_code(client, operation, code, expected):
    world = kit.World()
    world.errors[(client, operation)] = kit.client_error("Whatever", code)
    disco, _, _ = world.discovery(discovery)
    with pytest.raises(discovery.AwsError) as caught:
        disco.facts(kit.ENV, kit.PREFIX)
    error = caught.value
    assert error.text == expected == str(error) and error.args == (expected,)
    assert (error.operation, error.code) == tuple(expected.split(": "))
    assert error.__cause__ is None and error.__context__ is None        # botocore 문장이 따라붙지 않는다
    for text in (repr(error), str(vars(error))):
        assert kit.ACCOUNT not in text and "arn:" not in text and "not authorized" not in text


def test_discovery__connection_failure_becomes_the_exception_type():
    world = kit.World()
    world.errors[("ec2", "describe_vpcs")] = EndpointConnectionError(endpoint_url="https://ec2.example.internal/")
    disco, _, _ = world.discovery(discovery)
    with pytest.raises(discovery.AwsError) as caught:
        disco.network(kit.VPC)
    assert caught.value.text == "ec2:DescribeVpcs: EndpointConnectionError"
    assert "example.internal" not in str(caught.value)


def test_discovery__client_creation_failure_is_an_aws_error_too():
    class Broken:
        def client(self, name, **kwargs):
            raise RuntimeError("no credentials for " + kit.arn("iam", "role/x", region=""))

    disco = discovery.Discovery(Broken(), kit.REGION, cfn=kit.FakeCfn())
    with pytest.raises(discovery.AwsError) as caught:
        disco.facts(kit.ENV)
    assert caught.value.text == "sts:GetCallerIdentity: RuntimeError"


def test_discovery__cfn_collaborator_errors_are_wrapped():
    world = kit.World()
    disco, _, cfn = world.discovery(discovery)
    cfn.error = kit.client_error("DescribeStacks", "ValidationError")
    with pytest.raises(discovery.AwsError) as caught:
        disco.facts(kit.ENV)
    assert caught.value.text == "cloudformation:DescribeStacks: ValidationError"
    assert caught.value.__context__ is None
    cfn.error = discovery.AwsError("cloudformation:ListExports", "Throttling")
    with pytest.raises(discovery.AwsError) as caught:
        disco.facts(kit.ENV)
    assert caught.value is cfn.error


def test_discovery__aws_error_text_is_always_operation_and_code():
    leaky = "User " + kit.arn("iam", "role/x", region="") + " is not authorized"
    error = discovery.AwsError("rds:DescribeDBClusters", "AccessDenied", leaky)
    assert error.text == "rds:DescribeDBClusters: AccessDenied" == str(error)
    assert discovery.AwsError(leaky, leaky).text == "aws:Unknown: Unknown"
    assert discovery.AwsError("rds:DescribeDBClusters", "Code" + kit.ACCOUNT).text == "rds:DescribeDBClusters: Unknown"
    assert discovery.AwsError("rds:DescribeDBClusters", None).code == "Unknown"
    assert discovery.AwsError("ec2:DescribeVpcs", "InvalidVpcID.NotFound").code == "InvalidVpcID.NotFound"


def test_discovery__a_failed_fetch_is_not_cached():
    world = kit.World()
    world.errors[("lambda", "get_account_settings")] = kit.client_error("GetAccountSettings", "ServiceException")
    disco, session, _ = world.discovery(discovery)
    with pytest.raises(discovery.AwsError):
        disco.facts(kit.ENV, kit.PREFIX)
    session.clients["lambda"].handlers["get_account_settings"] = lambda: {
        "AccountLimit": {"UnreservedConcurrentExecutions": 400}}
    assert disco.facts(kit.ENV, kit.PREFIX)["lambda"] == {"unreserved_concurrency": 400}


def test_discovery__major_version():
    assert [discovery.major_version(v) for v in ("17.9", "16", "8.0.mysql_aurora.3.08.0", "", None, "x.1")] == [
        17, 16, 8, None, None, None]
