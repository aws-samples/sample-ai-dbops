"""
AI 스택 배포: 사전 확인(aideploy/preflight.py) 오프라인 시험. AWS 호출 없음 — Facts 와 입력은
tests/fixtures_aideploy/aws_fakes.py 의 합성 한 벌이고 probes 는 대역이다.

P01–P22, R01–R06 마다 test_preflight__<id>_passes 와 test_preflight__<id>_fails 가 있다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_preflight.py
"""

import ast
import copy
import json
import re
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures_aideploy"
for _path in (str(CONSOLE), str(FIXTURES)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import aws_fakes as kit  # noqa: E402
from aideploy import contract, model, preflight  # noqa: E402

MYSQL_RDS_MANAGED_NAME = "rds!cluster-0bbb"     # RDS 관리형 마스터 시크릿의 이름 (값이 아니다)
DEPLOY_IDS = [f"P{n:02d}" for n in range(1, 23)]
REMOVAL_IDS = [f"R{n:02d}" for n in range(1, 7)]
OTHER_PREFIX = "other-db"


def run(inputs=None, facts=None, ctx=None, record=None, history=None, probes=None) -> dict:
    checks = preflight.run(kit.good_inputs() if inputs is None else inputs,
                           kit.good_facts() if facts is None else facts,
                           kit.context() if ctx is None else ctx, record, history or [],
                           probes=probes or kit.FakeProbes())
    assert [c["id"] for c in checks] == DEPLOY_IDS
    return {c["id"]: c for c in checks}


def removal(facts=None, ctx=None, record=None, probes=None) -> dict:
    facts = kit.deployed_facts() if facts is None else facts
    checks = preflight.run_removal(facts, kit.context() if ctx is None else ctx,
                                   kit.record(facts["stacks"]) if record is None else record,
                                   probes=probes or kit.FakeProbes())
    assert [c["id"] for c in checks] == REMOVAL_IDS
    return {c["id"]: c for c in checks}


def deployed(**changes):
    """여섯 스택이 이 콘솔 소유로 떠 있는 다시 실행 상황: (inputs, facts, record)."""
    facts = kit.deployed_facts()
    facts.update(changes)
    return kit.good_inputs(), facts, kit.record(facts["stacks"])


def published_pair(prefix=kit.PREFIX):
    inputs, facts = kit.good_inputs(), kit.good_facts()
    kit.published(inputs, facts, prefix)
    return inputs, facts


def own_published(values=None):
    """게시 방식으로 배포돼 있는 상황: ai-deployer 스택이 Export 다섯 개를 낸다. (inputs, facts, record)"""
    inputs, facts = published_pair()
    facts["stacks"] = kit.owned_stacks()
    facts["exports"] = kit.base_exports(owner=facts["stacks"]["deployer"]["stack_id"])
    for name, value in (values or {}).items():
        facts["exports"][name]["value"] = value
    record = kit.record(facts["stacks"], inputs=copy.deepcopy({k: v for k, v in inputs.items() if k != "resolved"}))
    record["infra_mode"] = "published"
    return inputs, facts, record


# ───────────────────────────── 전체 ─────────────────────────────
def test_preflight__good_fixture_has_no_blocking_check():
    checks = run()
    assert {c["severity"] for c in checks.values()} <= {"ok", "info"}
    assert [c["id"] for c in checks.values() if c["severity"] == "info"] == ["P05", "P11", "P19"]
    for check in checks.values():
        assert set(check) == {"id", "severity", "title", "detail", "field"}
        assert check["title"] and check["detail"] and len(check["detail"]) <= 600
        assert re.search("[가-힣]", check["title"]) and re.search("[가-힣]", check["detail"])
        assert check["field"] is None


def test_preflight__rerun_on_a_deployed_environment_has_no_blocking_check():
    inputs, facts, record = deployed()
    checks = run(inputs, facts, record=record)
    assert {c["severity"] for c in checks.values()} <= {"ok", "info"}
    inputs, facts, record = own_published()
    checks = run(inputs, facts, record=record)
    assert {c["severity"] for c in checks.values()} <= {"ok", "info"}, checks


def test_preflight__details_are_short_and_carry_no_account_id():
    inputs, facts = published_pair()
    inputs["network"]["subnet_ids"] = inputs["resolved"]["subnet_ids"] = [f"subnet-0{n:016x}" for n in range(30)]
    facts["security_groups"] = {group: {"ingress": []} for group in facts["security_groups"]}
    facts["stacks"]["gateway"] = kit.stack_info("gateway", "UPDATE_ROLLBACK_FAILED", name=f"stack-{kit.ACCOUNT}")
    facts["alarm_rules_enabled"] = [f"rule-{n}-{kit.ACCOUNT}-alarm-to-incident" for n in range(40)]
    facts["prefix_matches"]["clusters"] += [f"{kit.PREFIX}-extra-{n}" for n in range(60)]
    inputs["alarm_trigger"] = "ENABLED"
    inputs["master_secrets"]["mysql"] = f"acct {kit.ACCOUNT} " + "x" * 2000
    other = "4444" + "5555" + "6666"
    inputs["master_secrets"]["postgresql"] = f"acct {other} x"
    checks = run(inputs, facts)
    assert "acct *** x" in checks["P11"]["detail"]
    text = json.dumps(list(checks.values()), ensure_ascii=False)
    assert kit.ACCOUNT not in text and other not in text and "arn:" not in text
    assert all(len(c["detail"]) <= 600 for c in checks.values())
    assert checks["P10"]["severity"] == "error" and checks["P04"]["severity"] == "error"
    assert checks["P09"]["severity"] == "error" and len(checks["P09"]["detail"]) == 600
    assert checks["P09"]["detail"].endswith("…")


def test_preflight__a_check_that_cannot_be_evaluated_is_an_error():
    class Broken:
        def tools(self):
            raise RuntimeError("boom " + kit.arn("iam", "role/x", region=""))

        def pypi_reachable(self):
            raise OSError("no route")

    checks = run(probes=Broken())
    for check_id in ("P02", "P03"):
        assert checks[check_id]["severity"] == "error"
        assert "확인하지 못했습니다" in checks[check_id]["detail"] and "boom" not in checks[check_id]["detail"]
    assert "RuntimeError" in checks["P02"]["detail"]
    garbage = preflight.run("not a dict", None, None, "x", None, probes=kit.FakeProbes())
    assert [c["id"] for c in garbage] == DEPLOY_IDS
    blocking = {c["id"] for c in garbage if c["severity"] == "error"}
    assert {"P01", "P06", "P07", "P08", "P09", "P10", "P11", "P12", "P14", "P15", "P18"} <= blocking
    broken_stacks = kit.good_facts()
    broken_stacks["stacks"] = {"deployer": "oops"}
    assert run(facts=broken_stacks)["P04"]["severity"] == "error"


def test_preflight__module_is_standard_library_only_and_calls_no_aws():
    tree = ast.parse((CONSOLE / "aideploy" / "preflight.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
    assert imported == {"__future__", "importlib", "ipaddress", "os", "re", "shutil", "subprocess", "urllib",
                        "functools", "."}
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not names & {"boto3", "botocore", "discovery"}


def test_preflight__ownership_is_decided_by_the_contract(monkeypatch):
    seen = []

    def owners(stacks, env_name, record):
        seen.append((env_name, record))
        return {key: contract.EXTERNAL for key in contract.MANAGED_KEYS}

    monkeypatch.setattr(contract, "owners", owners)
    inputs, facts, record = deployed()
    checks = run(inputs, facts, record=record)
    assert seen and seen[0] == (kit.ENV, record)
    assert checks["P04"]["severity"] == "error" and checks["P04"]["detail"].count("이 기능으로 만든 스택이 아닙니다") == 6
    assert removal(facts, record=record)["R01"]["severity"] == "error"


# ───────────────────────────── P01 자격 증명 ─────────────────────────────
def test_preflight__P01_passes():
    assert run()["P01"]["severity"] == "ok"
    assert run(ctx=kit.context("local"))["P01"]["severity"] == "ok"


def test_preflight__P01_fails():
    facts = kit.good_facts()
    facts["identity"] = {}
    assert run(facts=facts)["P01"]["severity"] == "error"
    local = kit.context("local")
    local["local_profile"] = None
    check = run(ctx=local)["P01"]
    assert check["severity"] == "error" and "AWS_PROFILE" in check["detail"]


def test_preflight__P01_role_name_mismatch_is_a_warning():
    facts = kit.good_facts()
    facts["identity"]["role_name"] = "someone-else"
    check = run(facts=facts)["P01"]
    assert check["severity"] == "warning" and kit.HOST_ROLE in check["detail"]


# ───────────────────────────── P02 도구, P03 PyPI ─────────────────────────────
def test_preflight__P02_passes():
    assert run()["P02"]["severity"] == "ok"
    minimal = {"bash": True, "aws": "aws-cli/2.38.0".split("/")[1], "zip": True, "venv": True, "missing_files": []}
    assert run(probes=kit.FakeProbes(tools=minimal))["P02"]["severity"] == "ok"        # "aws" 자리에 버전 문자열


@pytest.mark.parametrize("change,needle", [
    ({"bash": False}, "bash"),
    ({"aws": False, "aws_version": None}, "AWS CLI"),
    ({"aws_version": "1.32.4"}, "버전 2"),
    ({"aws_version": None}, "버전 2"),
    ({"zip": False}, "zip"),
    ({"venv": False}, "python -m venv"),
    ({"missing_files": ["ai-agent/gateway/deploy.sh", "ai-agent/deploy-common.sh"]}, "ai-agent/gateway/deploy.sh"),
])
def test_preflight__P02_fails(change, needle):
    check = run(probes=kit.FakeProbes(tools={**kit.good_tools(), **change}))["P02"]
    assert check["severity"] == "error" and needle in check["detail"]


def test_preflight__P02_unknown_answers_fail_closed():
    assert run(probes=kit.FakeProbes(tools={}))["P02"]["severity"] == "error"
    assert run(probes=kit.FakeProbes(tools={"bash": True, "aws": "1.9"}))["P02"]["severity"] == "error"
    tools = kit.good_tools()
    del tools["aws_version"]                                               # AWS CLI 는 있는데 버전을 모른다
    check = run(probes=kit.FakeProbes(tools=tools))["P02"]
    assert check["severity"] == "error" and "버전 2" in check["detail"]
    check = run(probes=kit.FakeProbes(tools={**kit.good_tools(), "aws_version": 2}))["P02"]     # 문자열이 아니다
    assert check["severity"] == "error" and "버전 2" in check["detail"]
    for unknown in ({"missing_files": None}, {"missing_files": "none"}):   # 배포 파일을 확인한 결과가 없다
        check = run(probes=kit.FakeProbes(tools={**kit.good_tools(), **unknown}))["P02"]
        assert check["severity"] == "error" and "확인하지 못했습니다" in check["detail"]
    tools = kit.good_tools()
    del tools["missing_files"]
    assert run(probes=kit.FakeProbes(tools=tools))["P02"]["severity"] == "error"

    class Odd(kit.FakeProbes):
        def tools(self):
            return None

    assert run(probes=Odd())["P02"]["severity"] == "error"


def test_preflight__P03_passes():
    assert run()["P03"]["severity"] == "ok"


def test_preflight__P03_fails():
    check = run(probes=kit.FakeProbes(pypi=False))["P03"]
    assert check["severity"] == "error" and "PyPI" in check["detail"]
    assert run(probes=kit.FakeProbes(pypi=None))["P03"]["severity"] == "error"
    assert run(probes=kit.FakeProbes(pypi="yes"))["P03"]["severity"] == "error"


# ───────────────────────────── P04 스택 상태와 소유 ─────────────────────────────
def test_preflight__P04_passes():
    assert run()["P04"]["severity"] == "ok"
    inputs, facts, record = deployed()
    assert run(inputs, facts, record=record)["P04"]["severity"] == "ok"
    facts["stacks"]["gateway"]["status"] = "ROLLBACK_COMPLETE"
    facts["stacks"]["workflow"] = kit.stack_info("workflow", "REVIEW_IN_PROGRESS", role=False)
    check = run(inputs, facts, record=record)["P04"]
    assert check["severity"] == "info" and check["detail"].count("삭제 후 다시 만듭니다") == 2


@pytest.mark.parametrize("status,needle", [
    ("UPDATE_IN_PROGRESS", "진행 중"), ("DELETE_IN_PROGRESS", "진행 중"), ("UPDATE_ROLLBACK_FAILED", "먼저 복구"),
    ("UPDATE_FAILED", "먼저 복구"), ("SOMETHING_NEW", "먼저 복구")])
def test_preflight__P04_fails(status, needle):
    inputs, facts, record = deployed()
    facts["stacks"]["executor"]["status"] = status
    check = run(inputs, facts, record=record)["P04"]
    assert check["severity"] == "error" and needle in check["detail"] and kit.ENV + "-executor" in check["detail"]


def test_preflight__P04_stacks_of_someone_else_block():
    inputs, facts, record = deployed()
    facts["stacks"]["gateway"]["role_arn"] = None                          # 워크스테이션에서 배포한 스택
    check = run(inputs, facts, record=record)["P04"]
    assert check["severity"] == "error" and "이 기능으로 만든 스택이 아닙니다" in check["detail"]
    inputs, facts, _ = deployed()
    check = run(inputs, facts, record=None)["P04"]                         # AWS 쪽 증거는 있지만 기록이 없다
    assert check["severity"] == "error" and check["detail"].count("가져오기") == 6
    inputs, facts, record = deployed()
    record["tokens"] = ["f" * 32]                                          # 다른 콘솔이 마지막으로 작업했다
    assert run(inputs, facts, record=record)["P04"]["severity"] == "error"


# ───────────────────────────── P05 이름 충돌 ─────────────────────────────
class HarnessProbes(kit.FakeProbes):
    def __init__(self, names):
        super().__init__()
        self.names = names

    def harness_names(self):
        return self.names


def test_preflight__P05_passes():
    check = run()["P05"]
    assert check["severity"] == "info" and "확인하지 않았습니다" in check["detail"] and "example_env" in check["detail"]
    assert run(probes=HarnessProbes(["another"]))["P05"]["severity"] == "ok"
    inputs, facts, record = deployed()                                     # 시크릿 다섯 개는 소유한 bootstrap 의 것
    assert run(inputs, facts, record=record, probes=HarnessProbes(["example_env"]))["P05"]["severity"] == "ok"


def test_preflight__P05_fails():
    facts = kit.good_facts()
    facts["env_secrets"] = [kit.ENV + "/mysql/action", kit.ENV + "/unrelated"]
    check = run(facts=facts)["P05"]
    assert check["severity"] == "error" and kit.ENV + "/mysql/action" in check["detail"]
    assert kit.ENV + "/unrelated" not in check["detail"]
    inputs, facts, record = deployed()
    facts["stacks"]["bootstrap"]["role_arn"] = None                        # 남의 bootstrap 스택 안에 있다
    assert run(inputs, facts, record=record)["P05"]["severity"] == "error"
    facts = kit.good_facts()
    facts["stacks"]["deployer"] = kit.stack_info("deployer", tags={"Project": "something-else"})
    check = run(facts=facts)["P05"]
    assert check["severity"] == "error" and kit.ENV + "-ai-deployer" in check["detail"]
    assert run(probes=HarnessProbes(["example_env"]))["P05"]["severity"] == "error"


def test_preflight__P05_secret_names_are_the_ones_the_frozen_template_creates():
    template = (CONSOLE.parent / "bootstrap" / "template.yaml").read_text(encoding="utf-8")
    assert set(re.findall(r'Name: !Sub "\$\{EnvName\}/([a-z/]+)"', template)) == set(preflight.AGENT_SECRET_SUFFIXES)
    executor = (CONSOLE.parent / "executor" / "template.yaml").read_text(encoding="utf-8")
    assert f"ReservedConcurrentExecutions: {preflight.EXECUTOR_RESERVED_CONCURRENCY}\n" in executor


# ───────────────────────────── P06 접두사와 방식 ─────────────────────────────
def test_preflight__P06_passes():
    assert run()["P06"]["severity"] == "ok"
    inputs, facts = published_pair("example")                              # 운영자가 고른, Export 가 없는 접두사
    assert run(inputs, facts)["P06"]["severity"] == "ok"
    inputs, facts = kit.good_inputs(), kit.good_facts()
    inputs["infra_mode"] = inputs["resolved"]["infra_mode"] = "published"   # 기존 Export 가 있어도 다른 접두사면 된다
    inputs["infra_prefix"] = inputs["resolved"]["infra_prefix"] = "example"
    assert run(inputs, facts)["P06"]["severity"] == "ok"
    inputs, facts, record = own_published()                                # 다시 실행: 내 스택이 낸 Export
    assert run(inputs, facts, record=record)["P06"]["severity"] == "ok"


def _with_prefix(mode, prefix):
    inputs = kit.good_inputs()
    inputs["infra_mode"] = inputs["resolved"]["infra_mode"] = mode
    inputs["infra_prefix"] = inputs["resolved"]["infra_prefix"] = prefix
    return inputs


@pytest.mark.parametrize("mode,prefix,needle", [
    ("existing", "example", "기존 인프라 Export 사용"),                 # 공통 접두사지만 그 아래 Export 가 없다
    ("published", kit.PREFIX, "이미 있어"),                      # 남이 낸 Export 가 있는 접두사
    ("published", "example-", "하이픈으로 끝날 수 없습니다"),
    ("published", "ex", "3~40자"),
    ("published", "Example", "소문자"),
    ("existing", "example-db-postgresql", "앞부분이 아닙니다"),
    ("existing", OTHER_PREFIX, "앞부분이 아닙니다"),
    ("something", kit.PREFIX, "Export 방식"),
    (None, kit.PREFIX, "Export 방식"),
])
def test_preflight__P06_fails(mode, prefix, needle):
    check = run(_with_prefix(mode, prefix))["P06"]
    assert check["severity"] == "error" and needle in check["detail"], check


def test_preflight__P06_needs_a_common_prefix_of_three_engines():
    inputs, facts = kit.good_inputs(), kit.good_facts()
    facts["databases"]["mysql"][0]["identifier"] = inputs["databases"]["mysql"] = "zz-mysql-cluster"
    check = run(inputs, facts)["P06"]
    assert check["severity"] == "error" and "공통 접두사" in check["detail"] and check["field"] == "databases"
    inputs = kit.good_inputs()
    inputs["databases"]["sqlserver"] = ""
    assert run(inputs)["P06"]["severity"] == "error"
    inputs, facts = kit.good_inputs(), kit.good_facts()                    # 공통 부분이 "ex-" 뿐: 3자 미만
    for engine in kit.ENGINES:
        facts["databases"][engine][0]["identifier"] = inputs["databases"][engine] = f"ex-{engine}"
    assert "공통 접두사" in run(inputs, facts)["P06"]["detail"]


def test_preflight__P06_partial_or_foreign_export_set_blocks_publishing():
    inputs, facts = published_pair()
    facts["exports"] = {kit.PREFIX + "-VpcId": {"value": kit.VPC, "stack_id": kit.stack_id("someone")}}
    check = run(inputs, facts)["P06"]
    assert check["severity"] == "error" and kit.PREFIX + "-VpcId" in check["detail"]
    inputs, facts, record = own_published()                                # 기록이 없으면 그 스택은 내 것이 아니다
    assert run(inputs, facts, record=None)["P06"]["severity"] == "error"


def test_preflight__P06_mode_and_prefix_are_locked_once_a_stack_exists():
    inputs, facts, record = deployed()
    record["infra_prefix"] = "example"
    check = run(inputs, facts, record=record)["P06"]
    assert check["severity"] == "error" and "바꿀 수 없습니다" in check["detail"] and check["field"] == "infra_prefix"
    inputs, facts, record = deployed()
    record["infra_mode"] = "published"
    assert run(inputs, facts, record=record)["P06"]["severity"] == "error"
    record["infra_mode"] = "existing"
    facts["stacks"] = kit.owned_stacks(())                                 # 스택이 없으면 잠기지 않는다
    record["infra_prefix"] = "example"
    assert run(inputs, facts, record=record)["P06"]["severity"] == "ok"


# ───────────────────────────── P07 기반 Export ─────────────────────────────
def test_preflight__P07_passes():
    assert run()["P07"]["severity"] == "ok"
    inputs, facts = published_pair()
    check = run(inputs, facts)["P07"]
    assert check["severity"] == "ok" and kit.ENV + "-ai-deployer" in check["detail"]
    inputs, facts, record = own_published()
    assert run(inputs, facts, record=record)["P07"]["severity"] == "ok"


@pytest.mark.parametrize("suffix,value,needle", [
    ("-VpcId", "vpc-0fff0fff0fff0fff0", "VPC"),
    ("-postgresql-cluster-endpoint", "old.example.internal", "엔드포인트"),
    ("-mysql-cluster-endpoint", None, "없습니다"),
    ("-sqlserver-endpoint", "", "없습니다"),
    ("-PrivateSubnets", None, "없습니다"),
    ("-PrivateSubnets", kit.SUBNET_A, "서브넷"),
])
def test_preflight__P07_fails(suffix, value, needle):
    facts = kit.good_facts()
    if value is None:
        del facts["exports"][kit.PREFIX + suffix]
    else:
        facts["exports"][kit.PREFIX + suffix]["value"] = value
    check = run(facts=facts)["P07"]
    assert check["severity"] == "error" and needle in check["detail"] and kit.PREFIX + suffix in check["detail"]


def test_preflight__P07_published_exports_must_be_ours_and_equal():
    inputs, facts = published_pair()
    facts["exports"] = {kit.PREFIX + "-sqlserver-endpoint": {"value": kit.ENDPOINTS["sqlserver"],
                                                             "stack_id": kit.stack_id("someone")}}
    check = run(inputs, facts)["P07"]
    assert check["severity"] == "error" and "다른 스택" in check["detail"]
    for name, value in ((kit.PREFIX + "-mysql-cluster-endpoint", "moved.example.internal"),
                        (kit.PREFIX + "-VpcId", "vpc-0fff0fff0fff0fff0"),
                        (kit.PREFIX + "-PrivateSubnets", kit.SUBNET_A)):
        inputs, facts, record = own_published({name: value})
        check = run(inputs, facts, record=record)["P07"]
        assert check["severity"] == "error" and name in check["detail"], name


def test_preflight__P07_existing_mode_refuses_exports_published_by_this_environment():
    inputs, facts, record = own_published()
    inputs["infra_mode"] = inputs["resolved"]["infra_mode"] = "existing"
    check = run(inputs, facts, record=record)["P07"]
    assert check["severity"] == "error" and "이 콘솔이 Export 게시" in check["detail"]


# ───────────────────────────── P08 데이터베이스 ─────────────────────────────
def test_preflight__P08_passes():
    assert run()["P08"]["severity"] == "ok"
    facts = kit.good_facts()
    facts["databases"]["postgresql"][0]["engine_version"] = "18.1"
    assert run(facts=facts)["P08"]["severity"] == "ok"


@pytest.mark.parametrize("version", ["16.6", "16.x", "15.10", "", "banana"])
def test_preflight__P08_fails(version):
    """Aurora PostgreSQL 17 미만은 경고가 아니라 error 다 (pg_maintain)."""
    facts = kit.good_facts()
    facts["databases"]["postgresql"][0]["engine_version"] = version
    check = run(facts=facts)["P08"]
    assert check["severity"] == "error" and check["field"] == "databases.postgresql"
    assert ("Aurora PostgreSQL 17 미만에서는 `pg_maintain` 권한이 없어 계정 부트스트랩이 실패하고, 실패 전에 만든 계정이 "
            "DB 에 남습니다") in check["detail"]
    assert contract.POSTGRESQL_MIN_MAJOR == 17


@pytest.mark.parametrize("engine,change,needle", [
    ("mysql", {"status": "modifying"}, "available"),
    ("sqlserver", {"port": 1434}, "기본 포트 1433"),
    ("postgresql", {"port": 5433}, "기본 포트 5432"),
    ("mysql", {"kind": "rds_cluster"}, "Aurora 가 아닌 다중 AZ DB 클러스터입니다"),
    ("postgresql", {"kind": "rds_cluster"}, "Aurora 가 아닌 다중 AZ DB 클러스터입니다"),
    ("sqlserver", {"kind": "aurora_cluster"}, "SQL Server 인스턴스가 아닙니다"),
    ("mysql", {"vpc_id": "vpc-0fff0fff0fff0fff0"}, "한 VPC"),
    ("sqlserver", {"vpc_id": None}, "한 VPC"),
    ("mysql", {"endpoint": ""}, "엔드포인트"),
])
def test_preflight__P08_other_database_rules(engine, change, needle):
    facts = kit.good_facts()
    facts["databases"][engine][0].update(change)
    check = run(facts=facts)["P08"]
    assert check["severity"] == "error" and needle in check["detail"]


@pytest.mark.parametrize("engine", ["mysql", "postgresql"])
def test_preflight__P08_accepts_a_plain_rds_instance(engine):
    """클러스터가 아닌 RDS for MySQL / PostgreSQL 인스턴스도 고를 수 있다. PostgreSQL 은 Aurora 와 같이 17 이상이어야 한다."""
    facts = kit.good_facts()
    facts["databases"][engine][0].update(kind="rds_instance")
    assert run(facts=facts)["P08"]["severity"] == "ok"
    if engine == "postgresql":
        facts["databases"][engine][0].update(engine_version="16.16")
        check = run(facts=facts)["P08"]
        assert check["severity"] == "error" and "pg_maintain" in check["detail"]


def test_preflight__P08_needs_all_three_engines_from_the_discovered_list():
    inputs = kit.good_inputs()
    inputs["databases"]["mysql"] = ""
    check = run(inputs)["P08"]
    # 쓰기로 한 엔진의 DB 를 고르지 않았다: 그 엔진을 쓰지 않으려면 "사용 안 함" 으로 두라고 알려 준다
    assert check["severity"] == "error" and check["field"] == "databases.mysql" and "사용 안 함" in check["detail"]
    inputs["databases"]["mysql"] = "not-in-the-list"
    assert "찾지 못했습니다" in run(inputs)["P08"]["detail"]


# ───────────────────────────── P09 서브넷 ─────────────────────────────
def test_preflight__P09_passes():
    assert run()["P09"]["severity"] == "ok"
    inputs, facts = published_pair()
    assert run(inputs, facts)["P09"]["severity"] == "ok"
    facts = kit.good_facts()
    for subnet in facts["subnets"]:
        if subnet["route"] == "nat":
            subnet["route"] = "other"                                      # Transit Gateway·피어링 경로
    assert run(facts=facts)["P09"]["severity"] == "ok"


@pytest.mark.parametrize("subnets,needle", [
    ([kit.SUBNET_A, kit.SUBNET_PUBLIC], "인터넷 게이트웨이"),               # route = igw
    ([kit.SUBNET_A, kit.SUBNET_ISOLATED], "기본 경로가 없습니다"),          # route = none
    ([kit.SUBNET_A, "subnet-0fff0fff0fff0fff0"], "서브넷이 아닙니다"),
    ([], "서브넷이 없습니다"),
])
def test_preflight__P09_fails(subnets, needle):
    inputs, facts = published_pair()
    inputs["network"]["subnet_ids"] = inputs["resolved"]["subnet_ids"] = subnets
    check = run(inputs, facts)["P09"]
    assert check["severity"] == "error" and needle in check["detail"] and check["field"] == "network.subnet_ids"


def test_preflight__P09_existing_mode_reads_the_exported_subnets():
    facts = kit.good_facts()
    facts["exports"][kit.PREFIX + "-PrivateSubnets"]["value"] = f"{kit.SUBNET_A},{kit.SUBNET_PUBLIC}"
    inputs = kit.good_inputs()
    inputs["network"]["subnet_ids"] = [kit.SUBNET_A, kit.SUBNET_B]         # existing 방식에서는 쓰이지 않는다
    assert "인터넷 게이트웨이" in run(inputs, facts)["P09"]["detail"]


def test_preflight__P09_one_vpc_cidr_block_must_hold_lambda_and_database_subnets():
    facts = kit.good_facts()
    facts["vpcs"][kit.VPC]["cidrs"] = ["100.64.0.0/20", "100.64.16.0/20"]   # 서브넷이 두 블록에 걸친다
    for subnet in facts["subnets"]:
        if subnet["id"] == kit.SUBNET_B:
            subnet["cidr"] = "100.64.17.0/24"
    inputs = kit.good_inputs()
    inputs["resolved"]["vpc_cidr"] = "100.64.0.0/20"
    check = run(inputs, facts)["P09"]
    assert check["severity"] == "error" and "100.64.0.0/20" in check["detail"]
    del inputs["resolved"]["vpc_cidr"]
    assert "VPC CIDR 블록이 없습니다" in run(inputs, facts)["P09"]["detail"]
    facts = kit.good_facts()
    facts["vpcs"][kit.VPC]["cidrs"] = ["100.65.0.0/16", kit.VPC_CIDR]       # 보조 블록이 있어도 한 블록에 다 들면 된다
    assert run(facts=facts)["P09"]["severity"] == "ok"
    inputs = kit.good_inputs()
    inputs["resolved"]["vpc_cidr"] = "100.65.0.0/16"
    assert run(inputs, facts)["P09"]["severity"] == "error"


def test_preflight__P09_single_subnet_or_zone_is_a_warning():
    inputs, facts = published_pair()
    inputs["network"]["subnet_ids"] = inputs["resolved"]["subnet_ids"] = [kit.SUBNET_A]
    check = run(inputs, facts)["P09"]
    assert check["severity"] == "warning" and "한 가용 영역" in check["detail"]
    for subnet in facts["subnets"]:
        subnet["az"] = kit.REGION + "a"
    inputs["network"]["subnet_ids"] = inputs["resolved"]["subnet_ids"] = [kit.SUBNET_A, kit.SUBNET_B]
    assert run(inputs, facts)["P09"]["severity"] == "warning"


# ───────────────────────────── P10 보안 그룹 ─────────────────────────────
def rule(protocol="tcp", low=None, high=None, cidrs=(), groups=()):
    return {"protocol": protocol, "from": low, "to": high, "cidrs": list(cidrs), "groups": list(groups)}


@pytest.mark.parametrize("rules,expected", [
    ([rule("tcp", 5432, 5432, [kit.CIDR_A])], True),                            # 같은 CIDR
    ([rule("tcp", 5432, 5432, [kit.VPC_CIDR])], True),                          # CIDR 안
    ([rule("tcp", 5432, 5432, ["0.0.0.0/0"])], True),
    ([rule("tcp", 5432, 5432, ["100.64.11.0/25"])], False),                     # 서브넷의 절반만
    ([rule("tcp", 5432, 5432, [kit.CIDR_B])], False),                           # CIDR 밖
    ([rule("tcp", 5432, 5432, ["100.64.11.0/25"]), rule("tcp", 5432, 5432, ["100.64.11.128/25"])], True),   # 합치면 전체
    ([rule("all", None, None, [kit.CIDR_A])], True),                            # 모든 프로토콜 규칙
    ([rule("all", None, None, [kit.CIDR_B])], False),
    ([rule("tcp", 1024, 6000, [kit.CIDR_A])], True),                            # 포트 범위 안
    ([rule("tcp", 0, 65535, [kit.CIDR_A])], True),
    ([rule("tcp", 5433, 6000, [kit.CIDR_A])], False),                           # 포트 범위 밖
    ([rule("tcp", 3306, 3306, [kit.CIDR_A])], False),
    ([rule("tcp", None, None, [kit.CIDR_A])], False),
    ([rule("udp", 5432, 5432, [kit.CIDR_A])], False),
    ([rule("icmp", -1, -1, [kit.CIDR_A])], False),
    ([rule("tcp", 5432, 5432, [], ["sg-0eee0eee0eee0eee0"])], False),           # 보안 그룹만 참조하는 규칙
    ([rule("tcp", 5432, 5432, ["not-a-cidr", "2001:db8::/32"])], False),
    ([], False),
    (None, False),
])
def test_preflight__P10_security_group_containment(rules, expected):
    assert preflight.admits(rules, 5432, kit.CIDR_A) is expected


def test_preflight__P10_passes():
    check = run()["P10"]
    assert (check["severity"], check["detail"]) == ("ok", "3개 엔진 모두 Lambda 서브넷을 허용합니다.")
    facts = kit.good_facts()                                               # DB 에 그룹이 둘이면 합쳐서 본다
    facts["databases"]["mysql"][0]["security_group_ids"] = ["sg-0eee0eee0eee0eee0", kit.SG_MYSQL]
    facts["security_groups"]["sg-0eee0eee0eee0eee0"] = {"ingress": []}
    assert run(facts=facts)["P10"]["severity"] == "ok"


@pytest.mark.parametrize("engine,ingress,missing", [
    ("postgresql", [rule("tcp", 5432, 5432, [kit.CIDR_A])], [f"{kit.SG_PG} ← tcp 5432 {kit.CIDR_B}"]),
    ("mysql", [rule("tcp", 3306, 3306, [], [kit.SG_PG])],
     [f"{kit.SG_MYSQL} ← tcp 3306 {kit.CIDR_A}", f"{kit.SG_MYSQL} ← tcp 3306 {kit.CIDR_B}"]),
    ("sqlserver", [rule("all", None, None, [kit.CIDR_A]), rule("tcp", 1434, 2048, [kit.CIDR_B])],
     [f"{kit.SG_MSSQL} ← tcp 1433 {kit.CIDR_B}"]),
    ("mysql", [rule("tcp", 3306, 3306, ["100.65.0.0/16"])],
     [f"{kit.SG_MYSQL} ← tcp 3306 {kit.CIDR_A}", f"{kit.SG_MYSQL} ← tcp 3306 {kit.CIDR_B}"]),
])
def test_preflight__P10_fails(engine, ingress, missing):
    facts = kit.good_facts()
    facts["security_groups"][kit.GROUPS[engine]] = {"ingress": ingress}
    check = run(facts=facts)["P10"]
    assert check["severity"] == "error" and check["field"] == "network.subnet_ids"
    assert f"필요한 규칙 {len(missing)}개" in check["detail"]
    for line in missing:
        assert line in check["detail"]
    assert "추가하지 않습니다" in check["detail"]
    assert "또는 2단계 네트워크에서 이 서브넷을 빼세요" in check["detail"]


@pytest.mark.parametrize("admitted", [2, 1, 0])
def test_preflight__published_subnet_defaults_allow_a_single_admitted_zone(admitted):
    inputs, facts = published_pair()
    private = [subnet for subnet in facts["subnets"] if subnet["route"] == "nat"]
    for engine in kit.ENGINES:
        facts["security_groups"][kit.GROUPS[engine]]["ingress"] = [
            rule("tcp", kit.PORTS[engine], kit.PORTS[engine], [subnet["cidr"] for subnet in private[:admitted]])]
    selected = {engine: facts["databases"][engine][0] for engine in kit.ENGINES}
    chosen = model.default_subnets(selected, facts)
    assert chosen == [subnet["id"] for subnet in (private[:admitted] or private)]
    inputs["network"]["subnet_ids"] = inputs["resolved"]["subnet_ids"] = chosen
    checks = run(inputs, facts)
    assert checks["P09"]["severity"] == ("warning" if admitted == 1 else "ok")
    assert checks["P10"]["severity"] == ("ok" if admitted else "error")
    if admitted:
        assert not [check for check in checks.values() if check["severity"] == "error"], checks
    else:
        assert "2단계 네트워크에서 이 서브넷을 빼세요" in checks["P10"]["detail"]


def test_preflight__P10_unreadable_group_blocks():
    facts = kit.good_facts()
    del facts["security_groups"][kit.SG_MSSQL]
    assert run(facts=facts)["P10"]["severity"] == "error"
    facts = kit.good_facts()
    facts["databases"]["mysql"][0]["security_group_ids"] = []
    assert run(facts=facts)["P10"]["severity"] == "error"


# ───────────────────────────── P11 마스터 시크릿 ─────────────────────────────
def _secret(facts, engine):
    return next(row for row in facts["secrets"] if row["engine"] == engine)


def test_preflight__P11_passes():
    check = run()["P11"]
    assert check["severity"] == "info" and "username" in check["detail"] and "password" in check["detail"]
    facts = kit.good_facts()
    _secret(facts, "mysql")["kms"] = "aws-managed"                         # AWS 관리 키 (RDS 관리 시크릿)
    _secret(facts, "mysql").update(source="rds-managed", owning_service="rds")
    facts["databases"]["mysql"][0]["managed_master_secret"] = f"{kit.PREFIX}/mysql/master"
    assert run(facts=facts)["P11"]["severity"] == "info"


def test_preflight__P11_secret_of_another_database_is_a_warning():
    """RDS 가 암호를 관리하는 DB 에 다른 시크릿을 고르거나, 다른 DB 에 붙은 RDS 관리 시크릿을 고르면 알린다."""
    name = f"{kit.PREFIX}/mysql/master"
    facts = kit.good_facts()
    facts["databases"]["mysql"][0]["managed_master_secret"] = MYSQL_RDS_MANAGED_NAME
    check = run(facts=facts)["P11"]
    assert check["severity"] == "warning" and check["field"] == "master_secrets.mysql"
    assert "rds!cluster-0bbb" in check["detail"] and name in check["detail"]
    for source, engine in (("rds-managed", "mysql"), ("rds-owned", None)):
        facts = kit.good_facts()
        _secret(facts, "mysql").update(source=source, owning_service="rds", engine=engine)
        check = run(facts=facts)["P11"]
        assert check["severity"] == "warning" and "다른 DB" in check["detail"], source
        assert check["field"] == "master_secrets.mysql"


@pytest.mark.parametrize("change,needle", [
    ({"deleted": True}, "삭제가 예약"),
    ({"kms": "customer"}, "고객 관리 KMS 키"),                              # KMS 키 관리 주체
    ({"kms": None}, "고객 관리 KMS 키"),
    ({"arn": ""}, "찾지 못했습니다"),
])
def test_preflight__P11_fails(change, needle):
    facts = kit.good_facts()
    _secret(facts, "sqlserver").update(change)
    check = run(facts=facts)["P11"]
    assert check["severity"] == "error" and needle in check["detail"] and check["field"] == "master_secrets.sqlserver"
    assert f"{kit.PREFIX}/sqlserver/master" in check["detail"]


@pytest.mark.parametrize("name,needle", [
    ("", "고르지 않았습니다"),
    ("missing/secret", "찾지 못했습니다"),
    ("other-env/postgresql/readonly", "쓸 수 없는 이름"),
    (kit.ENV + "/postgresql/master", "쓸 수 없는 이름"),
    ("OriginSecret-abc123", "쓸 수 없는 이름"),
    ("has space", "쓸 수 없는 이름"),
])
def test_preflight__P11_unusable_names(name, needle):
    inputs, facts = kit.good_inputs(), kit.good_facts()
    inputs["master_secrets"]["postgresql"] = name
    facts["secrets"].append({"name": name, "arn": kit.secret_arn("x"), "kms": "default", "deleted": False,
                             "owning_service": None, "source": "typed", "engine": None})
    if name == "missing/secret":
        facts["secrets"].pop()
    check = run(inputs, facts)["P11"]
    assert check["severity"] == "error" and needle in check["detail"]


def test_preflight__P11_typed_name_is_a_warning_that_names_the_secret():
    inputs, facts = kit.good_inputs(), kit.good_facts()
    inputs["master_secrets"]["mysql"] = "team/shared-admin"
    inputs["resolved"]["typed_secrets"] = ["team/shared-admin"]
    facts["secrets"].append({"name": "team/shared-admin", "arn": kit.secret_arn("team/shared-admin"),
                             "kms": "default", "deleted": False, "owning_service": None, "source": "typed",
                             "engine": None})
    check = run(inputs, facts)["P11"]
    assert check["severity"] == "warning" and check["field"] == "master_secrets.mysql"
    assert "부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: `team/shared-admin`" in check["detail"]
    inputs["resolved"]["typed_secrets"] = []                               # Facts 의 source 만으로도 알아본다
    assert run(inputs, facts)["P11"]["severity"] == "warning"
    inputs = kit.good_inputs()
    inputs["master_secrets"]["mysql"] = f"{kit.PREFIX}/sqlserver/master"    # 다른 엔진의 후보
    assert run(inputs)["P11"]["severity"] == "warning"


# ───────────────────────────── P12 DB 계정 이름 ─────────────────────────────
def test_preflight__P12_passes():
    assert run()["P12"]["severity"] == "ok"
    history = [{"retained": {"db_users": [
        {"engine": "postgresql", "endpoint": "elsewhere.example.internal", "users": ["example_env_ro"]},
        {"engine": "mysql", "endpoint": kit.ENDPOINTS["mysql"], "users": ["example_env_ro_g0"]}], "buckets": []}},
        {"retained": None}, {}, "garbage"]
    assert run(history=history)["P12"]["severity"] == "ok"


@pytest.mark.parametrize("users,field", [
    ({"readonly": "Example_ro", "action": "example_env_act"}, "db_users.readonly"),
    ({"readonly": "example_env_ro", "action": "1act"}, "db_users.action"),
    ({"readonly": "example_env_ro", "action": "a"}, "db_users.action"),
    ({"readonly": "example_env_ro", "action": "x" * 33}, "db_users.action"),
    ({"readonly": "exämple", "action": "example_env_act"}, "db_users.readonly"),
    ({"readonly": "same_name", "action": "same_name"}, "db_users.action"),
    ({"readonly": None, "action": "example_env_act"}, "db_users.readonly"),
    ({}, "db_users.readonly"),
])
def test_preflight__P12_fails(users, field):
    inputs = kit.good_inputs()
    inputs["db_users"] = users
    check = run(inputs)["P12"]
    assert (check["severity"], check["field"]) == ("error", field)


def test_preflight__P12_names_left_by_a_deployment_known_by_its_database_identifier_only():
    """제거가 끝났는데 기록을 history/ 로 옮기지 못한 배포는 서버가 기록만으로 지난 배포 목록에 넣는다: 엔드포인트는 모르고
    DB 식별자를 안다. 같은 계정·리전에서 식별자가 같으면 같은 DB 다."""
    left = [{"deployment_id": "20261101T000000Z-aaaaaa", "retained": {"buckets": [], "db_users": [
        {"engine": engine, "identifier": kit.IDENTIFIERS[engine], "endpoint": "",
         "users": ["example_env_ro"] if engine == "sqlserver" else ["example_env_ro", "example_env_act"]}
        for engine in ("postgresql", "mysql", "sqlserver")]}}]
    check = run(history=left)["P12"]
    assert check["severity"] == "error" and check["field"] in ("db_users.readonly", "db_users.action")
    assert "example_env_ro" in check["detail"] and "example_env_act" in check["detail"] and "이전 배포" in check["detail"]
    inputs = kit.good_inputs()
    inputs["db_users"] = {"readonly": "example_env_ro_g2", "action": "example_env_act_g2"}
    assert run(inputs, history=left)["P12"]["severity"] == "ok"
    # 다른 DB (식별자도 엔드포인트도 다르다) 에 남은 같은 이름은 막지 않는다
    elsewhere = [{"retained": {"db_users": [{"engine": "mysql", "identifier": "other-mysql-cluster", "endpoint": "",
                                             "users": ["example_env_ro"]}]}}]
    assert run(history=elsewhere)["P12"]["severity"] == "ok"
    # 다른 엔진의 식별자와 우연히 같은 값은 그 엔진의 DB 가 아니다
    crossed = [{"retained": {"db_users": [{"engine": "mysql", "identifier": kit.IDENTIFIERS["postgresql"], "endpoint": "",
                                           "users": ["example_env_ro"]}]}}]
    assert run(history=crossed)["P12"]["severity"] == "ok"


def test_preflight__P12_names_kept_by_an_earlier_removal_on_the_same_endpoint():
    history = [{"deployment_id": "20261101T000000Z-aaaaaa", "retained": {"buckets": [], "db_users": [
        {"engine": "sqlserver", "endpoint": kit.ENDPOINTS["sqlserver"], "users": ["example_env_ro", "old_act"]}]}}]
    check = run(history=history)["P12"]
    assert check["severity"] == "error" and check["field"] == "db_users.readonly"
    assert "example_env_ro" in check["detail"] and "SQL Server" in check["detail"]
    inputs = kit.good_inputs()
    inputs["db_users"] = {"readonly": "example_env_ro_g2", "action": "example_env_act_g2"}
    assert run(inputs, history=history)["P12"]["severity"] == "ok"


# ───────────────────────────── P13 AMP ─────────────────────────────
def _amp(choice, workspaces=None, prefix=None):
    inputs, facts = kit.good_inputs(), kit.good_facts()
    inputs["metrics"]["amp_workspace_id"] = inputs["resolved"]["amp_workspace_id"] = choice
    if workspaces is not None:
        facts["amp_workspaces"] = workspaces
    return run(inputs, facts)["P13"]


def test_preflight__P13_passes():
    check = _amp(kit.WORKSPACE)
    assert check["severity"] == "ok" and kit.PREFIX + "-amp" in check["detail"]


def test_preflight__P13_fails():
    other = {"id": "ws-other", "alias": "team-metrics", "status": "ACTIVE"}
    forced = {"id": kit.WORKSPACE, "alias": kit.PREFIX + "-amp", "status": "ACTIVE"}
    check = _amp("", [other, forced])                                      # 별칭이 맞는 것이 있으면 그것이어야 한다
    assert check["severity"] == "error" and kit.PREFIX + "-amp" in check["detail"]
    assert check["field"] == "metrics.amp_workspace_id"
    assert _amp("ws-other", [other, forced])["severity"] == "error"
    assert _amp("ws-missing", [other])["severity"] == "error"
    creating = dict(forced, status="CREATING")
    check = _amp(kit.WORKSPACE, [creating])
    assert check["severity"] == "error" and "ACTIVE" in check["detail"]
    second = {"id": "ws-second", "alias": kit.PREFIX + "-amp-2", "status": "ACTIVE"}
    assert _amp("ws-second", [forced, second])["severity"] == "error"       # 콘솔은 첫 번째 것을 쓴다
    assert _amp(kit.WORKSPACE, [forced, second])["severity"] == "ok"


def test_preflight__P13_no_or_unrelated_workspace_is_a_warning():
    other = {"id": "ws-other", "alias": "team-metrics", "status": "ACTIVE"}
    nameless = {"id": "ws-nameless", "alias": "", "status": "ACTIVE"}
    check = _amp("", [other, nameless])
    assert check["severity"] == "warning" and "PromQL" in check["detail"] and "비어 있습니다" in check["detail"]
    assert _amp("", [])["severity"] == "warning"
    check = _amp("ws-other", [other, nameless])
    assert check["severity"] == "warning" and "진단 Lambda 에만" in check["detail"] and "team-metrics" in check["detail"]
    assert _amp("ws-nameless", [other, nameless])["severity"] == "warning"
    inputs = kit.good_inputs()                                             # resolved 가 없으면 초안 값을 본다
    del inputs["resolved"]["amp_workspace_id"]
    assert run(inputs)["P13"]["severity"] == "ok"


# ───────────────────────────── P14 AgentCore 유형 ─────────────────────────────
def test_preflight__P14_passes():
    assert run()["P14"]["severity"] == "ok"


@pytest.mark.parametrize("value", [False, None, "true", 1])
def test_preflight__P14_fails(value):
    facts = kit.good_facts()
    facts["agentcore_types_available"] = value
    check = run(facts=facts)["P14"]
    assert check["severity"] == "error" and "AWS::BedrockAgentCore::Gateway" in check["detail"]
    assert kit.REGION in check["detail"]


# ───────────────────────────── P15 승인 ─────────────────────────────
def _approval(names, prefixes=None, mode="web"):
    inputs = kit.good_inputs()
    inputs["approval"]["iam_role_names"] = names
    inputs["resolved"]["approver_prefixes"] = (
        [kit.approver_prefix(n) for n in names] if prefixes is None else prefixes)
    return inputs, kit.context(mode)


def test_preflight__P15_passes():
    check = run()["P15"]
    assert check["severity"] == "ok" and "Cognito" in check["detail"] and "닫혀" in check["detail"]
    inputs, ctx = _approval(["dba-approver", "sre.on-call"])
    assert run(inputs, ctx=ctx)["P15"]["severity"] == "ok"
    inputs, ctx = _approval(["operator"], mode="local")
    assert run(inputs, ctx=ctx)["P15"]["severity"] == "ok"


def test_preflight__P15_fails():
    ctx = kit.context()
    ctx["cognito"]["client_id"] = ""
    assert run(ctx=ctx)["P15"]["severity"] == "error"
    ctx["cognito"] = None
    assert "Cognito" in run(ctx=ctx)["P15"]["detail"]
    inputs, ctx = _approval([], prefixes=[kit.approver_prefix(kit.HOST_ROLE)], mode="local")
    check = run(inputs, ctx=ctx)["P15"]                                    # 로컬 모드는 역할 이름이 하나 이상
    assert check["severity"] == "error" and check["field"] == "approval.iam_role_names"
    inputs, ctx = _approval([kit.HOST_ROLE])                               # 호스트 역할은 승인자가 될 수 없다
    check = run(inputs, ctx=ctx)["P15"]
    assert check["severity"] == "error" and kit.HOST_ROLE in check["detail"]
    inputs, ctx = _approval([kit.HOST_ROLE], mode="local")
    assert run(inputs, ctx=ctx)["P15"]["severity"] == "error"


@pytest.mark.parametrize("names,prefixes", [
    ([], []),                                                  # 빈 목록 = 계정의 누구나 승인
    ([], None),
    (["dba"], []),
    (["dba"], ["WILDCARD"]),
    (["dba"], ["PREFIX:dba"]),                                 # 끝의 / 가 없다: dba-other 도 통과한다
    (["dba"], ["PREFIX:dba/", "PREFIX:extra/"]),               # 입력에 없는 역할
    (["dba", "sre"], ["PREFIX:dba/"]),                         # 빠진 역할
    (["x,"], ["PREFIX:x,/"]),                                  # 쉼표: 고정 파서가 둘로 나눈다
    ([","], ["PREFIX:,/"]),
    (["a,b"], ["PREFIX:a,b/"]),
    (["dba"], [" PREFIX:dba/"]),
    (["dba"], ["PREFIX:dba/ "]),
    ([], ["PREFIX:someone-else/"]),                            # 웹 모드의 빈 목록은 호스트 역할 하나뿐이어야 한다
    (["역할"], ["PREFIX:역할/"]),
])
def test_preflight__P15_approver_prefix_round_trip(names, prefixes):
    base = kit.approver_prefix("x")[:-2]                       # …:assumed-role/
    if prefixes is not None:
        prefixes = [p.replace("PREFIX:", base).replace("WILDCARD", base[:base.index("assumed-role")]) for p in prefixes]
    inputs, ctx = _approval(names, prefixes=prefixes)
    if prefixes is None:
        inputs["resolved"]["approver_prefixes"] = None
    check = run(inputs, ctx=ctx)["P15"]
    assert check["severity"] == "error", check


def test_preflight__P15_prefixes_of_another_account_or_partition_block():
    other = "4444" + "5555" + "6666"
    for prefix in (kit.arn("sts", "assumed-role/dba/", region="", account=other),
                   kit.approver_prefix("dba").replace("arn:aws:", "arn:aws-cn:")):
        inputs, ctx = _approval(["dba"], prefixes=[prefix])
        check = run(inputs, ctx=ctx)["P15"]
        assert check["severity"] == "error" and check["field"] == "approval.iam_role_names", prefix
        assert other not in check["detail"]
    inputs, ctx = _approval([], prefixes=[kit.arn("sts", f"assumed-role/{kit.HOST_ROLE}/", region="", account=other)])
    assert run(inputs, ctx=ctx)["P15"]["severity"] == "error"              # 닫힌 목록도 이 계정의 호스트 역할이어야 한다
    inputs, ctx = _approval(["dba"])
    facts = kit.good_facts()
    facts["identity"] = {}                                                 # 계정을 모르면 대조할 수 없다
    assert run(inputs, facts, ctx=ctx)["P15"]["severity"] == "error"


def test_preflight__P15_split_is_the_frozen_parser():
    """접두사 목록을 나누는 방식이 고정된 승인 코드와 같다 (읽기만 한다)."""
    source = (CONSOLE.parent / "workflow" / "src" / "identity.py").read_text(encoding="utf-8")
    assert 'return [p.strip() for p in (value or "").split(",") if p.strip()]' in source
    ours = (CONSOLE / "aideploy" / "preflight.py").read_text(encoding="utf-8")
    assert '[p.strip() for p in ",".join(prefixes).split(",") if p.strip()]' in ours


# ───────────────────────────── P16–P18 ─────────────────────────────
def test_preflight__P16_passes():
    assert run()["P16"]["severity"] == "ok"
    facts = kit.good_facts()
    facts["alarm_rules_enabled"] = ["other-env-alarm-to-incident"]
    assert run(facts=facts)["P16"]["severity"] == "ok"                     # 끈 채로 배포하면 겹치지 않는다
    inputs = kit.good_inputs()
    inputs["alarm_trigger"] = "ENABLED"
    assert run(inputs)["P16"]["severity"] == "ok"


def test_preflight__P16_fails():
    inputs, facts = kit.good_inputs(), kit.good_facts()
    inputs["alarm_trigger"] = "ENABLED"
    facts["alarm_rules_enabled"] = ["other-env-alarm-to-incident"]
    check = run(inputs, facts)["P16"]
    assert check["severity"] == "warning" and "other-env-alarm-to-incident" in check["detail"]
    assert check["field"] == "alarm_trigger"


def _appsignals(enable="true", allowed="eks:example-eks/shop", keep="eks:example-eks/shop", workflow=True, branch=True):
    """Application Signals 스택이 있는 환경의 다시 실행. branch: 지금 배포된 워크플로에 분기가 있는지 (Facts 의
    workflow_app_branch), keep: 계획이 워크플로 단계에 넘기기로 한 APP_SIGNALS_ENVIRONMENT."""
    inputs, facts, record = deployed()
    facts["stacks"]["appsignals_mcp"] = kit.stack_info(
        "appsignals_mcp", parameters={"EnvName": kit.ENV, "EnableGatewayTarget": enable, "AllowedEnvironments": allowed})
    facts["workflow_app_branch"] = branch
    if not workflow:
        facts["stacks"]["workflow"] = None
        record["stack_ids"]["workflow"] = None
        record["started"].remove("workflow")
    inputs["resolved"]["app_signals_environment"] = keep
    return run(inputs, facts, record=record)["P17"]


def test_preflight__P17_passes():
    assert run()["P17"]["severity"] == "ok"                                # 그 스택이 없다
    # 분기가 배포돼 있고 환경이 하나: 그대로 둔다. 막지는 않지만, 워크플로를 이 릴리스의 소스로 다시 빌드한다는 것을 알린다
    check = _appsignals()
    assert check["severity"] == "warning" and "APP_SIGNALS_ENVIRONMENT=eks:example-eks/shop" in check["detail"]
    assert "이 콘솔 릴리스의 소스로 다시 빌드" in check["detail"] and check["field"] is None
    # workflow 를 처음 만든다: 분기는 넣지 않는다 (워크스테이션 절차로 켠다)
    first = _appsignals(enable="false", keep=None, workflow=False, branch=None)
    assert first["severity"] == "info" and "넣지" in first["detail"]
    assert _appsignals(keep=None, workflow=False, branch=None)["severity"] == "info"


def test_preflight__P17_the_branch_is_not_switched_on_when_the_deployed_workflow_has_none():
    """MCP 스택이 "대상 켜짐, 환경 하나" 여도 배포된 워크플로에 분기가 없으면 넘기지 않는다 (다른 팀 절차의 중간 구간).
    넘기지 않는 계획은 통과하고 (경고), 넘기려는 계획은 막힌다."""
    check = _appsignals(keep=None, branch=False)
    assert check["severity"] == "warning" and "분기가 없습니다" in check["detail"] and "넣지 않고" in check["detail"]
    assert "이 콘솔 릴리스의 소스로 다시 빌드" in check["detail"] and "APP_SIGNALS_ENVIRONMENT=" not in check["detail"]
    assert _appsignals(enable="false", keep=None, branch=False)["severity"] == "warning"      # 지킬 분기가 없으니 막을 것도 없다
    stale = _appsignals(keep="eks:example-eks/shop", branch=False)
    assert stale["severity"] == "error" and "미리보기를 다시" in stale["detail"]


@pytest.mark.parametrize("enable,allowed,keep,branch", [
    ("false", "eks:example-eks/shop", None, True),                         # 분기가 있는데 Gateway 대상이 꺼져 있다
    ("true", "eks:example-eks/shop,eks:example-eks/pay", None, True),      # 분기가 있는데 환경이 둘
    ("true", "", None, True),
    ("true", "eks:example-eks/shop", None, True),                          # 지킬 수 있는데 계획이 넘기지 않는다
    ("true", "eks:example-eks/shop", "eks:example-eks/other", True),
    ("false", "eks:example-eks/shop", "eks:example-eks/shop", True),
    ("true", "eks:example-eks/shop", None, None),                          # 분기가 있는지 확인하지 못했다
    ("true", "eks:example-eks/shop", "eks:example-eks/shop", None),
])
def test_preflight__P17_fails(enable, allowed, keep, branch):
    check = _appsignals(enable, allowed, keep, branch=branch)
    assert check["severity"] == "error" and kit.ENV + "-appsignals-mcp" in check["detail"]
    assert "워크스테이션" in check["detail"] or "미리보기를 다시" in check["detail"]


# ── P17: 서비스 조사 옵션이 이 배포를 맡은 경우 (도구 스택을 이 콘솔이 만들거나 지운다) ──
APP_ENV = "eks:example-eks/shop"
APP_NAMES = ["shop-api", "shop-web"]
TOOL_NAME = kit.ENV + "-appsignals-mcp"


def tool_stack(status="CREATE_COMPLETE", **extra):
    """배포 마법사의 "서비스 조사" 로 만든 도구 스택: 배포 전용 역할이 붙어 있다."""
    return kit.stack_info("appsignals_mcp", status, role_arn=kit.role_arn(kit.ENV + "-ai-deployer-StackOperationRole-EXAMPLE"),
                          parameters={"EnvName": kit.ENV, "EnableGatewayTarget": "true", "AllowedEnvironments": APP_ENV},
                          **extra)


def with_tool(record, stack):
    """기록이 그 도구 스택을 가리키게 한다 (이 콘솔이 만든 것)."""
    record["stack_ids"]["appsignals_mcp"] = stack["stack_id"]
    record["started"].append("appsignals_mcp")
    return record


def _option(mode, *, stack=None, enabled=None, reported=True, status="CREATE_COMPLETE", services=None):
    """서비스 조사 옵션이 걸린 다시 실행. mode: 계획(입력을 해석한 결과)이 정한 것. → (inputs, facts, record)"""
    inputs, facts, record = deployed()
    services = APP_NAMES if services is None else services
    enabled = (mode == "deploy") if enabled is None else enabled
    inputs["app_services"] = {"enabled": enabled, "environment": APP_ENV if enabled else "", "services": services if enabled else []}
    inputs["resolved"]["app_services"] = {"mode": mode, "environment": APP_ENV if mode == "deploy" else None,
                                          "namespace": "shop" if mode == "deploy" else None,
                                          "services": list(services) if mode == "deploy" else []}
    inputs["resolved"]["app_signals_environment"] = APP_ENV if mode == "deploy" else None
    facts["app_services"] = [{"environment": APP_ENV, "services": APP_NAMES}] if reported else []
    if stack == "owned":
        facts["stacks"]["appsignals_mcp"] = tool_stack(status)
        with_tool(record, facts["stacks"]["appsignals_mcp"])
        record["inputs"]["app_services"] = {"enabled": True, "environment": APP_ENV, "services": APP_NAMES}
    elif stack == "external":
        facts["stacks"]["appsignals_mcp"] = kit.stack_info("appsignals_mcp")
    elif stack == "unclaimed":
        facts["stacks"]["appsignals_mcp"] = tool_stack()
    return inputs, facts, record


def _p17(inputs, facts, record):
    return run(inputs, facts, record=record)["P17"]


def test_preflight__P17_option_passes():
    create = _p17(*_option("deploy"))
    assert create["severity"] == "ok" and TOOL_NAME in create["detail"] and "만들고" in create["detail"]
    assert APP_ENV in create["detail"] and "서비스 2개" in create["detail"] and "점검" in create["detail"]
    update = _p17(*_option("deploy", stack="owned"))
    assert update["severity"] == "ok" and "고치고" in update["detail"]
    # 이미 조사 대상으로 쓰고 있는 서비스는 지금 보고가 없어도 다시 배포할 수 있다
    quiet = _p17(*_option("deploy", stack="owned", reported=False))
    assert quiet["severity"] == "ok"
    # 옵션을 끈 배포: 막지는 않지만 도구 스택을 지운다는 것을 알린다
    off = _p17(*_option("remove", stack="owned"))
    assert off["severity"] == "warning" and "지웁니다" in off["detail"] and TOOL_NAME in off["detail"]
    assert off["field"] is None


@pytest.mark.parametrize("label,arguments", [
    ("the selected services are no longer reported", {"mode": "deploy", "reported": False}),
    ("a stack of the same name was made elsewhere meanwhile", {"mode": "deploy", "stack": "external"}),
    ("a stack this console does not have on record", {"mode": "deploy", "stack": "unclaimed"}),
    ("the plan removes a stack that is gone", {"mode": "remove"}),
    ("the plan removes but the option is on again", {"mode": "remove", "stack": "owned", "enabled": True}),
    ("the plan ignores a tool stack of this console", {"mode": None, "stack": "owned"}),
])
def test_preflight__P17_option_fails_when_the_state_changed_after_the_plan(label, arguments):
    check = _p17(*_option(**arguments))
    assert check["severity"] == "error" and TOOL_NAME in check["detail"] and "미리보기를 다시" in check["detail"], label


def test_preflight__P17_option_fails_on_a_selection_other_than_the_planned_one():
    inputs, facts, record = _option("deploy")
    inputs["app_services"]["services"] = ["shop-web"]                      # 계획은 두 서비스였다
    assert _p17(inputs, facts, record)["severity"] == "error"
    inputs, facts, record = _option("deploy")
    inputs["resolved"]["app_services"]["environment"] = "eks:example-eks/pay"
    assert _p17(inputs, facts, record)["severity"] == "error"


@pytest.mark.parametrize("mode", ["deploy", "remove"])
@pytest.mark.parametrize("status,word", [("UPDATE_IN_PROGRESS", "진행 중"), ("DELETE_IN_PROGRESS", "진행 중"),
                                         ("UPDATE_ROLLBACK_FAILED", "복구")])
def test_preflight__P17_option_fails_while_the_tool_stack_is_busy_or_broken(mode, status, word):
    check = _p17(*_option(mode, stack="owned", status=status))
    assert check["severity"] == "error" and status in check["detail"] and word in check["detail"]
    assert TOOL_NAME in check["detail"]


def test_preflight__P17_option_recreates_a_rolled_back_tool_stack():
    check = _p17(*_option("deploy", stack="owned", status="ROLLBACK_COMPLETE"))
    assert check["severity"] == "ok"                                       # 실행기가 지우고 다시 만든다


def test_preflight__P18_passes():
    assert run()["P18"]["severity"] == "ok"
    facts = kit.good_facts()
    facts["lambda"]["unreserved_concurrency"] = 102
    assert run(facts=facts)["P18"]["severity"] == "ok"
    inputs, facts, record = deployed()                                     # 이미 예약돼 있으면 더 빼지 않는다
    facts["lambda"]["unreserved_concurrency"] = 100
    assert run(inputs, facts, record=record)["P18"]["severity"] == "ok"


@pytest.mark.parametrize("value", [101, 100, 0, None, "998", True])
def test_preflight__P18_fails(value):
    facts = kit.good_facts()
    facts["lambda"]["unreserved_concurrency"] = value
    assert run(facts=facts)["P18"]["severity"] == "error"
    if value == 101:
        assert "99" in run(facts=facts)["P18"]["detail"]


# ───────────────────────────── P19–P22 ─────────────────────────────
def test_preflight__P19_passes():
    facts = kit.good_facts()
    facts["prefix_matches"]["replication_groups"] = []
    assert run(facts=facts)["P19"]["severity"] == "ok"
    check = run()["P19"]                                                   # 복제 그룹은 알림만
    assert check["severity"] == "info" and kit.PREFIX + "-valkey" in check["detail"]
    assert "다른 리소스가 없습니다" not in check["detail"]


def test_preflight__P19_fails():
    facts = kit.good_facts()
    facts["prefix_matches"]["clusters"].append(kit.PREFIX + "-reporting")
    check = run(facts=facts)["P19"]
    assert check["severity"] == "warning" and kit.PREFIX + "-reporting" in check["detail"]
    assert kit.IDENTIFIERS["postgresql"] not in check["detail"] and "접속에 실패" in check["detail"]
    facts = kit.good_facts()
    facts["prefix_matches"]["instances"].append(kit.PREFIX + "-sqlserver-2")
    assert run(facts=facts)["P19"]["severity"] == "warning"


def test_preflight__P20_passes():
    assert run()["P20"]["severity"] == "ok"
    inputs, facts, record = deployed()
    inputs["alarm_trigger"], inputs["notify_email"] = "ENABLED", "ops@example.com"      # 바꿀 수 있는 입력
    inputs["metrics"]["label_mode"] = "per_instance"
    inputs["network"]["subnet_ids"] = [kit.SUBNET_A]                       # existing 방식에서는 쓰이지 않는다
    assert run(inputs, facts, record=record)["P20"]["severity"] == "ok"
    inputs, facts, record = deployed()
    facts["stacks"] = kit.owned_stacks(())                                 # 스택이 없으면 다시 정할 수 있다
    inputs["db_users"]["readonly"] = "another_ro"
    assert run(inputs, facts, record=record)["P20"]["severity"] == "ok"
    record["inputs"] = None
    assert run(inputs, facts, record=record)["P20"]["severity"] == "ok"
    assert run(inputs, facts, record=None)["P20"]["severity"] == "ok"
    inputs, facts, record = own_published()
    record["inputs"]["network"]["subnet_ids"] = [kit.SUBNET_B, kit.SUBNET_A]            # 순서만 다르다
    assert run(inputs, facts, record=record)["P20"]["severity"] == "ok"


@pytest.mark.parametrize("path,value,field", [
    (("databases", "mysql"), "example-db-mysql-2", "databases.mysql"),
    (("master_secrets", "sqlserver"), "example-db/sqlserver/master2", "master_secrets.sqlserver"),
    (("db_users", "action"), "another_act", "db_users.action"),
    (("db_users", "readonly"), "another_ro", "db_users.readonly"),
])
def test_preflight__P20_fails(path, value, field):
    inputs, facts, record = deployed()
    inputs[path[0]][path[1]] = value
    check = run(inputs, facts, record=record)["P20"]
    assert (check["severity"], check["field"]) == ("error", field) and field in check["detail"]


def test_preflight__P20_stacks_without_recorded_inputs_block():
    """스택은 있는데 대조할 입력 기록이 없으면 (입력 없이 가져온 배포, 기록 없음) 같다고 보지 않는다."""
    inputs, facts, record = deployed()
    record["inputs"] = None
    check = run(inputs, facts, record=record)["P20"]
    assert check["severity"] == "error" and "입력 기록이 없어" in check["detail"]
    assert run(inputs, facts, record=None)["P20"]["severity"] == "error"
    facts["stacks"] = kit.owned_stacks(("deployer",))
    record["inputs"] = "garbage"
    assert run(inputs, facts, record=record)["P20"]["severity"] == "error"


def test_preflight__P20_mode_prefix_and_published_subnets():
    inputs, facts, record = deployed()
    record["infra_prefix"] = "example"
    assert run(inputs, facts, record=record)["P20"]["field"] == "infra_prefix"
    inputs, facts, record = deployed()
    record["infra_mode"] = "published"
    assert run(inputs, facts, record=record)["P20"]["field"] == "infra_mode"
    inputs, facts, record = own_published()
    inputs["network"]["subnet_ids"] = [kit.SUBNET_A]
    check = run(inputs, facts, record=record)["P20"]
    assert (check["severity"], check["field"]) == ("error", "network.subnet_ids")
    inputs, facts, record = deployed()                                     # 스택 하나만 남아 있어도 잠긴다
    facts["stacks"] = kit.owned_stacks(("deployer",))
    inputs["db_users"]["action"] = "another_act"
    assert run(inputs, facts, record=record)["P20"]["severity"] == "error"


def test_preflight__P21_passes():
    assert run()["P21"]["severity"] == "ok"                                # 상태 머신이 없다 (None)
    inputs, facts, record = deployed()
    assert run(inputs, facts, record=record)["P21"]["severity"] == "ok"    # 0건


def test_preflight__P21_fails():
    inputs, facts, record = deployed(running_executions=3)
    check = run(inputs, facts, record=record)["P21"]
    assert check["severity"] == "warning" and "3건" in check["detail"] and kit.ENV + "-incident" in check["detail"]


def test_preflight__P22_passes():
    assert run()["P22"]["severity"] == "ok"
    # 고른 DB 식별자가 <접두사>-<엔진>-cluster 모양이 아니어도 이 확인과는 무관하다 (그 이름을 쓰던 화면은 없다)
    inputs, facts = published_pair("example")
    ctx = kit.context()
    ctx["console_infra_prefix"] = "example"
    check = run(inputs, facts, ctx=ctx)["P22"]
    assert check["severity"] == "ok" and "장애 주입" not in check["detail"]


def test_preflight__P22_fails():
    ctx = kit.context()
    ctx["console_infra_prefix"] = "dbops-monitoring"                       # quick-create 콘솔의 기본 접두사
    check = run(ctx=ctx)["P22"]
    assert check["severity"] == "warning" and "dbops-monitoring" in check["detail"] and "중앙 관리의 인시던트 보기" in check["detail"]


# ───────────────────────────── 제거 확인 R01–R06 ─────────────────────────────
def test_preflight__removal_of_an_owned_deployment_has_no_blocking_check():
    probes = kit.FakeProbes(importers={kit.ENV + "-GatewayId": [kit.ENV + "-harness"],
                                       kit.PREFIX + "-VpcId": ["someone-else"]})
    checks = removal(probes=probes)
    assert {c["severity"] for c in checks.values()} == {"ok"}
    for check in checks.values():
        assert set(check) == {"id", "severity", "title", "detail", "field"} and check["field"] is None
        assert re.search("[가-힣]", check["title"]) and len(check["detail"]) <= 600
    # 지울 스택이 낸 Export 만 묻는다 (기반 인프라 스택의 Export 는 묻지 않는다)
    assert probes.asked == sorted([kit.ENV + "-ArtifactsBucket", kit.ENV + "-GatewayId", kit.ENV + "-StateMachineArn"])


def test_preflight__R01_passes():
    assert removal()["R01"]["severity"] == "ok"
    facts = kit.deployed_facts()
    facts["stacks"] = kit.owned_stacks(("deployer", "bootstrap"))          # 일부만 남은 배포
    assert removal(facts)["R01"]["severity"] == "ok"
    facts["stacks"] = kit.owned_stacks(())
    check = removal(facts)["R01"]
    assert check["severity"] == "ok" and "지울 스택이 없습니다" in check["detail"]


def test_preflight__R01_says_what_it_counts():
    """삭제 순서에는 서비스 조사 도구 스택까지 일곱 개가 나오는데 점검은 "스택 6개" 라고만 해서 숫자가 달라 보였다."""
    plain = removal()["R01"]["detail"]
    assert "기본 스택 6개는 모두 이 콘솔이 배포했습니다." in plain and "서비스 조사" not in plain
    facts = kit.deployed_facts()
    record = kit.record(facts["stacks"])
    facts["stacks"]["appsignals_mcp"] = tool_stack()
    with_tool(record, facts["stacks"]["appsignals_mcp"])
    check = removal(facts, record=record)["R01"]
    assert check["severity"] == "ok"
    assert "기본 스택 6개는 모두 이 콘솔이 배포했습니다 (이 콘솔이 만든 서비스 조사 도구 스택 1개도 함께 지웁니다)." in check["detail"]


def test_preflight__R01_fails():
    facts = kit.deployed_facts()
    record = kit.record(facts["stacks"])
    facts["stacks"]["workflow"]["role_arn"] = None                         # 하나라도 남의 것이면 전체를 거절한다
    check = removal(facts, record=record)["R01"]
    assert check["severity"] == "error" and kit.ENV + "-workflow" in check["detail"]
    assert "제거 전체를 하지 않습니다" in check["detail"]
    facts = kit.deployed_facts()
    check = preflight.run_removal(facts, kit.context(), None, probes=kit.FakeProbes())[0]     # 기록이 없다: unclaimed
    assert check["id"] == "R01" and check["severity"] == "error" and "가져오기" in check["detail"]
    facts = kit.deployed_facts()
    record = kit.record(facts["stacks"])
    record["stack_ids"]["gateway"] = kit.stack_id(kit.ENV + "-gateway", 9)  # 같은 이름의 다른 스택
    assert removal(facts, record=record)["R01"]["severity"] == "error"
    facts = kit.deployed_facts()                                           # 워크스테이션에서 배포한 환경
    facts["stacks"] = {key: (kit.stack_info(key, role=False, tags={}, outputs={}) if key != "appsignals_mcp" else None)
                       for key in facts["stacks"]}
    check = removal(facts, record=kit.record(kit.owned_stacks()))["R01"]
    assert check["severity"] == "error" and check["detail"].count("이 기능으로 만든 스택이 아닙니다") >= 5


def test_preflight__R02_passes():
    assert removal()["R02"]["severity"] == "ok"
    facts = kit.deployed_facts()
    facts["running_executions"] = None                                     # 상태 머신이 이미 없다
    assert removal(facts)["R02"]["severity"] == "ok"


def test_preflight__R02_fails():
    facts = kit.deployed_facts()
    facts["running_executions"] = 2
    check = removal(facts)["R02"]
    assert check["severity"] == "error" and "2건" in check["detail"]


def test_preflight__R03_passes():
    probes = kit.FakeProbes(importers={
        kit.ENV + "-GatewayId": [kit.ENV + "-harness", kit.ENV + "-workflow"],
        kit.ENV + "-ArtifactsBucket": [kit.ENV + "-gateway", kit.ENV + "-executor", kit.ENV + "-ai-deployer"]})
    assert removal(probes=probes)["R03"]["severity"] == "ok"
    facts = kit.deployed_facts()                                           # 게시한 기반 Export 를 내 스택들이 가져간다
    facts["exports"].update(kit.base_exports(owner=facts["stacks"]["deployer"]["stack_id"]))
    probes = kit.FakeProbes(importers={kit.PREFIX + "-VpcId": [kit.ENV + "-bootstrap"]})
    assert removal(facts, probes=probes)["R03"]["severity"] == "ok"
    assert kit.PREFIX + "-VpcId" in probes.asked


def test_preflight__R03_fails():
    probes = kit.FakeProbes(importers={
        kit.ENV + "-ArtifactsBucket": [kit.ENV + "-appsignals-images", kit.ENV + "-gateway"],
        kit.ENV + "-GatewayId": [kit.ENV + "-appsignals-images"]})
    check = removal(probes=probes)["R03"]
    assert check["severity"] == "error" and kit.ENV + "-appsignals-images" in check["detail"]
    assert kit.ENV + "-ArtifactsBucket" in check["detail"] and kit.ENV + "-GatewayId" in check["detail"]
    assert kit.ENV + "-gateway 스택이" not in check["detail"]
    facts = kit.deployed_facts()
    facts["exports"].update(kit.base_exports(owner=facts["stacks"]["deployer"]["stack_id"]))
    probes = kit.FakeProbes(importers={kit.PREFIX + "-VpcId": ["another-env-bootstrap"]})
    assert "another-env-bootstrap" in removal(facts, probes=probes)["R03"]["detail"]


def test_preflight__R03_appsignals_stack_blocks_and_names_the_workstation_command():
    facts = kit.deployed_facts()
    facts["stacks"]["appsignals_mcp"] = kit.stack_info("appsignals_mcp")
    probes = kit.FakeProbes(importers={kit.ENV + "-GatewayId": [kit.ENV + "-appsignals-mcp"]})
    check = removal(facts, probes=probes)["R03"]
    assert check["severity"] == "error" and kit.ENV + "-appsignals-mcp" in check["detail"]
    # 워크스테이션에서 그 스택을 지우는 명령을 알려 준다. 다른 기능의 안내서 문장과는 대조하지 않는다 (그쪽이 고칠 수 있다)
    assert "appsignals-mcp/deploy.sh cleanup" in check["detail"]
    assert check["detail"].count(kit.ENV + "-appsignals-mcp") == 1         # 같은 스택을 두 번 말하지 않는다
    probes = kit.FakeProbes(importers={kit.ENV + "-GatewayId": [kit.ENV + "-appsignals-mcp"]})
    check = removal(probes=probes)["R03"]                                  # 스택 조회에는 없는데 가져가는 쪽에 나온다
    assert check["severity"] == "error" and kit.ENV + "-appsignals-mcp" in check["detail"]


def test_preflight__R03_a_tool_stack_of_this_console_is_removed_with_the_rest():
    """배포 마법사의 "서비스 조사" 로 만든 도구 스택은 이번 제거가 맨 먼저 지운다: Export 를 가져가도 막지 않는다."""
    facts = kit.deployed_facts()
    facts["stacks"]["appsignals_mcp"] = tool_stack()
    record = with_tool(kit.record(facts["stacks"]), facts["stacks"]["appsignals_mcp"])
    probes = kit.FakeProbes(importers={kit.ENV + "-GatewayId": [TOOL_NAME, kit.ENV + "-harness"],
                                       kit.ENV + "-ArtifactsBucket": [TOOL_NAME]})
    check = removal(facts, record=record, probes=probes)["R03"]
    assert check["severity"] == "ok" and TOOL_NAME not in check["detail"]
    # 그 밖의 스택이 가져가면 여전히 막는다
    probes = kit.FakeProbes(importers={kit.ENV + "-GatewayId": [TOOL_NAME, "another-env-tool"]})
    check = removal(facts, record=record, probes=probes)["R03"]
    assert check["severity"] == "error" and "another-env-tool" in check["detail"] and TOOL_NAME not in check["detail"]


def test_preflight__R03_a_tool_stack_missing_from_the_record_blocks_and_asks_for_recovery():
    facts = kit.deployed_facts()
    facts["stacks"]["appsignals_mcp"] = tool_stack()                       # 역할은 맞지만 이 콘솔의 기록에 없다
    probes = kit.FakeProbes(importers={kit.ENV + "-GatewayId": [TOOL_NAME]})
    check = removal(facts, probes=probes)["R03"]
    assert check["severity"] == "error" and "이 콘솔로 가져오기" in check["detail"]
    assert "deploy.sh cleanup" not in check["detail"] and check["detail"].count(TOOL_NAME) == 1
    # 기록이 다른 id 를 가리킨다 (같은 이름으로 다시 만들어진 스택)
    record = with_tool(kit.record(facts["stacks"]), tool_stack(serial=2))
    assert removal(facts, record=record, probes=probes)["R03"]["severity"] == "error"


def test_preflight__R03_unknown_importers_block():
    from aideploy import discovery

    check = removal(probes=kit.FakeProbes(error=discovery.AwsError("cloudformation:ListImports", "Throttling")))["R03"]
    assert check["severity"] == "error" and "cloudformation:ListImports: Throttling" in check["detail"]
    check = removal(probes=kit.FakeProbes(error=kit.client_error("ListImports")))["R03"]
    assert check["severity"] == "error" and "ClientError" in check["detail"]
    assert kit.ACCOUNT not in check["detail"] and "arn:" not in check["detail"]
    class Chatty(Exception):                                               # .text 가 있어도 모양이 다르면 싣지 않는다
        text = "User " + kit.arn("iam", "role/x", region="") + " is not authorized: ListImports"

    check = removal(probes=kit.FakeProbes(error=Chatty()))["R03"]
    assert check["severity"] == "error" and "Chatty" in check["detail"]
    assert "authorized" not in check["detail"] and "arn:" not in check["detail"] and "role/x" not in check["detail"]
    facts = kit.deployed_facts()                                           # probes 없이 부르면 물어볼 cfn 이 없다
    checks = preflight.run_removal(facts, kit.context(), kit.record(facts["stacks"]))
    assert {c["id"]: c["severity"] for c in checks}["R03"] == "error"


def test_preflight__R04_passes():
    assert removal()["R04"]["severity"] == "ok"


@pytest.mark.parametrize("status", ["UPDATE_IN_PROGRESS", "DELETE_IN_PROGRESS", "UPDATE_ROLLBACK_IN_PROGRESS",
                                    "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS"])
def test_preflight__R04_fails(status):
    facts = kit.deployed_facts()
    record = kit.record(facts["stacks"])
    facts["stacks"]["bootstrap"]["status"] = status
    checks = removal(facts, record=record)
    assert checks["R04"]["severity"] == "error" and status in checks["R04"]["detail"]
    assert checks["R05"]["severity"] == "ok"


def test_preflight__R05_passes():
    assert removal()["R05"]["severity"] == "ok"
    facts = kit.deployed_facts()
    record = kit.record(facts["stacks"])
    facts["stacks"]["gateway"]["status"] = "DELETE_FAILED"                 # 다시 지우면 되는 상태
    facts["stacks"]["harness"]["status"] = "ROLLBACK_COMPLETE"
    checks = removal(facts, record=record)
    assert checks["R05"]["severity"] == "ok" and checks["R04"]["severity"] == "ok"


@pytest.mark.parametrize("status", ["UPDATE_ROLLBACK_FAILED", "UPDATE_FAILED", "SOMETHING_NEW"])
def test_preflight__R05_fails(status):
    facts = kit.deployed_facts()
    record = kit.record(facts["stacks"])
    facts["stacks"]["executor"]["status"] = status
    check = removal(facts, record=record)["R05"]
    assert check["severity"] == "error" and "먼저 복구" in check["detail"] and kit.ENV + "-executor" in check["detail"]


def test_preflight__R06_passes():
    assert removal()["R06"]["severity"] == "ok"                            # DISABLED
    facts = kit.deployed_facts()
    facts["alarm_rule"] = None                                             # 규칙이 없다
    assert removal(facts)["R06"]["severity"] == "ok"


@pytest.mark.parametrize("state", ["ENABLED", "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS", "", None])
def test_preflight__R06_fails(state):
    facts = kit.deployed_facts()
    facts["alarm_rule"] = {"name": kit.ENV + "-alarm-to-incident", "state": state}
    check = removal(facts)["R06"]
    assert check["severity"] == "error" and kit.ENV + "-alarm-to-incident" in check["detail"]
    assert "알람 자동 시작을 끄고 다시 배포" in check["detail"]
    # 고치는 곳은 배포 마법사의 알람 자동 시작이다: 제거 화면이 이 값으로 그 단계의 링크를 붙인다
    assert check["field"] == "alarm_trigger"


def test_preflight__R06_is_the_only_removal_check_that_points_at_a_wizard_field():
    facts = kit.deployed_facts()
    facts["alarm_rule"] = {"name": kit.ENV + "-alarm-to-incident", "state": "ENABLED"}
    assert {check["id"]: check["field"] for check in removal(facts).values()} == {
        "R01": None, "R02": None, "R03": None, "R04": None, "R05": None, "R06": "alarm_trigger"}
    assert {check["field"] for check in removal().values()} == {None}       # 통과한 확인에는 붙이지 않는다


# ───────────────────────────── DefaultProbes ─────────────────────────────
class _Done:
    def __init__(self, stdout="", stderr=""):
        self.stdout, self.stderr, self.returncode = stdout, stderr, 0


def _release(tmp_path, skip=()):
    for path in preflight.REQUIRED_FILES:
        if path not in skip:
            target = tmp_path / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# stub\n", encoding="utf-8")
    return str(tmp_path)


def _probes(root, *, found=("bash", "aws", "zip"), version="aws-cli/2.15.30 Python/3.11.8 Linux/6.1 exe/x86_64",
            specs=("venv", "ensurepip"), urlopen=None, cfn=None):
    ran = []

    def run_command(argv, **kwargs):
        ran.append((argv, kwargs))
        if isinstance(version, Exception):
            raise version
        return _Done(stdout=version)

    probes = preflight.DefaultProbes(
        cfn, root, which=lambda name: f"/usr/bin/{name}" if name in found else None, run=run_command,
        urlopen=urlopen or (lambda request, timeout: (_ for _ in ()).throw(AssertionError("no network in tests"))),
        find_spec=lambda name: object() if name in specs else None)
    return probes, ran


def test_preflight__default_probes_tools(tmp_path):
    probes, ran = _probes(_release(tmp_path))
    assert probes.tools() == kit.good_tools()
    assert ran == [(["/usr/bin/aws", "--version"], {"capture_output": True, "text": True, "timeout": 10,
                                                   "check": False})]
    assert run(probes=kit.FakeProbes(tools=probes.tools()))["P02"]["severity"] == "ok"


def test_preflight__default_probes_report_what_is_missing(tmp_path):
    root = _release(tmp_path, skip=("ai-agent/workflow/deploy.sh", "ai-agent/bootstrap/build.py"))
    probes, ran = _probes(root, found=("bash",), specs=("venv",))
    tools = probes.tools()
    assert tools == {"bash": True, "aws": False, "aws_version": None, "zip": False, "venv": False,
                     "missing_files": ["ai-agent/workflow/deploy.sh", "ai-agent/bootstrap/build.py"]}
    assert ran == []                                                       # aws 가 없으면 실행하지 않는다
    assert _probes(root, version="aws-cli/1.32.4 Python/3.9")[0].tools()["aws_version"] == "1.32.4"
    assert _probes(root, version="something else")[0].tools()["aws_version"] is None
    assert _probes(root, version=OSError("exec failed"))[0].tools()["aws_version"] is None
    assert _probes(str(tmp_path / "missing"))[0].tools()["missing_files"] == list(preflight.REQUIRED_FILES)
    assert _probes(None)[0].tools()["missing_files"] == list(preflight.REQUIRED_FILES)


def test_preflight__default_probes_required_files_exist_in_this_repository():
    root = CONSOLE.parents[1]
    # 스크립트 6 + 템플릿 6 + 다섯 스택의 build.py 4 + 서비스 조사 도구의 빌드·점검 파일 8 + deploy-common.sh
    assert len(preflight.REQUIRED_FILES) == 25 and len(set(preflight.REQUIRED_FILES)) == 25
    assert [path for path in preflight.REQUIRED_FILES if not (root / path).is_file()] == []
    assert set(contract.SCRIPTS.values()) <= set(preflight.REQUIRED_FILES)
    assert not (root / "ai-agent" / "harness-project" / "build.py").exists()      # 다섯 스택의 build.py 는 네 곳뿐이다
    # 서비스 조사 도구: 콘솔 작업용 스크립트가 부르는 것이 모두 있다 (워크스테이션용 deploy.sh 는 필요하지 않다)
    tool = "ai-agent/appsignals-mcp/"
    assert set(preflight.SERVICE_TOOL_FILES) == {tool + name for name in (
        "build.py", "requirements.txt", "main.py", "tool_policy.py", "trace_finder.py", "operation_filter.py",
        "smoke.py", "console_calls.py")}
    assert tool + "deploy-console.sh" in preflight.REQUIRED_FILES and tool + "template.yaml" in preflight.REQUIRED_FILES
    assert tool + "deploy.sh" not in preflight.REQUIRED_FILES
    script = (root / tool / "deploy-console.sh").read_text(encoding="utf-8")
    build = (root / tool / "build.py").read_text(encoding="utf-8")
    for name in ("build.py", "console_calls.py", "template.yaml"):
        assert "${DIR}/" + name in script, name
    assert "smoke.py --stack" in script and "deploy-common.sh" in script
    sources = re.search(r"RUNTIME_SOURCES = \[([^\]]+)\]", build).group(1)
    assert {tool + name for name in re.findall(r'"([a-z_]+\.py)"', sources)} <= set(preflight.SERVICE_TOOL_FILES)
    assert _probes(str(root))[0].tools()["missing_files"] == []


def test_preflight__default_probes_pypi(tmp_path):
    seen = []

    class Response:
        def __init__(self, status):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(status):
        def urlopen(request, timeout):
            seen.append((request.full_url, request.get_method(), timeout))
            if isinstance(status, Exception):
                raise status
            return Response(status)
        return urlopen

    assert _probes(str(tmp_path), urlopen=opener(200))[0].pypi_reachable() is True
    assert seen == [("https://pypi.org/simple/pip/", "HEAD", 5)]
    assert _probes(str(tmp_path), urlopen=opener(503))[0].pypi_reachable() is False
    assert _probes(str(tmp_path), urlopen=opener(TimeoutError("timed out")))[0].pypi_reachable() is False
    assert _probes(str(tmp_path), urlopen=opener(OSError("unreachable")))[0].pypi_reachable() is False


def test_preflight__default_probes_importers_come_from_the_injected_cfn(tmp_path):
    cfn = kit.FakeCfn(importers={kit.ENV + "-GatewayId": [kit.ENV + "-harness"]})
    probes, _ = _probes(str(tmp_path), cfn=cfn)
    assert probes.importers(kit.ENV + "-GatewayId") == [kit.ENV + "-harness"]
    assert probes.importers(kit.ENV + "-Other") == []
    assert cfn.calls == [("importers", kit.ENV + "-GatewayId"), ("importers", kit.ENV + "-Other")]
    facts = kit.deployed_facts()
    checks = preflight.run_removal(facts, kit.context(), kit.record(facts["stacks"]), probes=probes)
    assert {c["severity"] for c in checks} == {"ok"}


def test_preflight__default_signature_matches_the_specification():
    import inspect

    assert list(inspect.signature(preflight.run).parameters) == ["inputs", "facts", "ctx", "record", "history",
                                                                 "probes"]
    assert list(inspect.signature(preflight.run_removal).parameters) == ["facts", "ctx", "record", "probes"]
    assert inspect.signature(preflight.run).parameters["probes"].kind is inspect.Parameter.KEYWORD_ONLY
    assert list(inspect.signature(preflight.DefaultProbes.__init__).parameters)[:3] == ["self", "cfn", "release_root"]
    for name in ("tools", "pypi_reachable", "importers"):
        assert callable(getattr(preflight.DefaultProbes, name))


# ───────────────────────────── 이름 규칙 ─────────────────────────────
def test_preflight__every_check_id_has_a_passing_and_a_failing_test():
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    names = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    missing = [f"test_preflight__{check_id}_{kind}" for check_id in DEPLOY_IDS + REMOVAL_IDS
               for kind in ("passes", "fails") if f"test_preflight__{check_id}_{kind}" not in names]
    assert missing == []
    assert [c[0] for c in preflight._DEPLOY_CHECKS] == DEPLOY_IDS
    assert [c[0] for c in preflight._REMOVAL_CHECKS] == REMOVAL_IDS
    assert all(name.startswith("test_preflight__") for name in names if name.startswith("test_"))


# ───────────────────────────── 쓰는 엔진만 ─────────────────────────────

SG_OF = {"postgresql": kit.SG_PG, "mysql": kit.SG_MYSQL, "sqlserver": kit.SG_MSSQL}
ENDPOINT_SUFFIX = contract.ENDPOINT_EXPORT_SUFFIX


def selection(engines, *, others: str = "absent"):
    """engines 만 쓰는 (inputs, facts). others="absent" 이면 쓰지 않는 엔진의 DB · 시크릿 · 보안 그룹 · endpoint Export 가
    계정에 아예 없고, "present" 이면 같은 접두사로 그대로 있다."""
    inputs, facts = kit.good_inputs(), kit.good_facts()
    inputs["engines"] = {engine: engine in engines for engine in kit.ENGINES}
    for engine in kit.ENGINES:
        if engine in engines:
            continue
        inputs["databases"][engine] = inputs["master_secrets"][engine] = ""
        inputs["resolved"]["endpoints"].pop(engine)
        inputs["resolved"]["master_secret_arns"].pop(engine)
        if others == "absent":
            facts["databases"][engine] = []
            facts["secrets"] = [row for row in facts["secrets"] if row["engine"] != engine]
            facts["security_groups"].pop(SG_OF[engine])
            facts["exports"].pop(kit.PREFIX + ENDPOINT_SUFFIX[engine])
            for group in ("clusters", "instances"):
                facts["prefix_matches"][group] = [name for name in facts["prefix_matches"][group]
                                                  if name != kit.IDENTIFIERS[engine]]
    return inputs, facts


@pytest.mark.parametrize("others", ["absent", "present"])
@pytest.mark.parametrize("engines", [("mysql",), ("postgresql",), ("sqlserver",), ("postgresql", "mysql"),
                                     ("mysql", "sqlserver"), ("postgresql", "sqlserver")], ids="+".join)
def test_preflight__engines_that_are_not_used_block_nothing(engines, others):
    """쓰지 않는 엔진 때문에 막히는 점검이 없다: 그 엔진의 DB · 시크릿 · 보안 그룹 · Export 가 없어도, 같은 접두사로 있어도."""
    inputs, facts = selection(engines, others=others)
    checks = run(inputs, facts)
    assert [(check["id"], check["detail"]) for check in checks.values() if check["severity"] in ("error", "warning")] == []
    labels = [preflight.ENGINE_LABELS[engine] for engine in kit.ENGINES if engine not in engines]
    assert checks["P08"]["detail"] == (f"고른 DB {len(engines)}개가 available 이고 기본 포트를 쓰며 한 VPC 에 있습니다. "
                                       f"쓰지 않는 엔진: {', '.join(labels)}.")
    assert checks["P10"]["detail"] == (f"{preflight.ENGINE_LABELS[engines[0]]} DB 의 보안 그룹이 Lambda 서브넷을 허용합니다." if len(engines) == 1
                                       else f"{len(engines)}개 엔진 모두 Lambda 서브넷을 허용합니다.")
    assert checks["P07"]["detail"] == f"기존 Export {2 + len(engines)}개({kit.PREFIX}-…)가 고른 VPC·엔드포인트와 같습니다."
    assert ", ".join(preflight.ENGINE_LABELS[engine] for engine in engines) + " 에 만듭니다" in checks["P12"]["detail"]
    left_out = [kit.IDENTIFIERS[engine] for engine in kit.ENGINES if engine not in engines]
    if others == "present":
        # 접두사가 같은 DB 가 있지만 쓰지 않는 엔진의 것이다: 조사 대상에 넣지 않는다고 알릴 뿐, 경고가 아니다
        assert checks["P19"]["severity"] == "info"
        assert all(name in checks["P19"]["detail"] for name in left_out) and "넣지 않습니다" in checks["P19"]["detail"]
    else:
        assert not [name for name in left_out if name in checks["P19"]["detail"]]


def test_preflight__P08_needs_at_least_one_engine():
    inputs, facts = selection(())
    check = run(inputs, facts)["P08"]
    assert (check["severity"], check["field"]) == ("error", "engines") and "엔진을 하나 이상" in check["detail"]


def test_preflight__P05_ignores_the_agent_secret_names_of_engines_that_are_not_used():
    inputs, facts = selection(("mysql",))
    facts["env_secrets"] = [kit.ENV + "/sqlserver/readonly"]            # 쓰지 않는 엔진의 이름: 이 배포는 만들지 않는다
    assert run(inputs, facts)["P05"]["severity"] != "error"
    facts["env_secrets"] = [kit.ENV + "/mysql/readonly"]
    assert run(inputs, facts)["P05"]["severity"] == "error"


def test_preflight__P07_does_not_ask_for_the_export_of_an_engine_that_is_not_used():
    inputs, facts = selection(("postgresql", "mysql"))
    assert kit.PREFIX + ENDPOINT_SUFFIX["sqlserver"] not in facts["exports"]
    assert run(inputs, facts)["P07"]["severity"] == "ok"
    facts["exports"].pop(kit.PREFIX + ENDPOINT_SUFFIX["mysql"])           # 쓰는 엔진의 Export 는 여전히 있어야 한다
    check = run(inputs, facts)["P07"]
    assert check["severity"] == "error" and kit.PREFIX + ENDPOINT_SUFFIX["mysql"] in check["detail"]


def test_preflight__P20_fails_when_the_engines_in_use_change_while_stacks_exist():
    inputs, facts, record = deployed()                                    # 세 엔진으로 배포돼 있다 (기록에 engines 없음)
    assert run(inputs, facts, record=record)["P20"]["severity"] == "ok"
    inputs["engines"] = {"postgresql": True, "mysql": True, "sqlserver": False}
    check = run(inputs, facts, record=record)["P20"]
    assert check["severity"] == "error" and "engines.sqlserver" in check["detail"]
    # 두 엔진으로 배포한 기록에 엔진을 더하는 것도 막는다
    record["inputs"]["engines"] = {"postgresql": True, "mysql": True, "sqlserver": False}
    inputs["engines"] = {engine: True for engine in kit.ENGINES}
    check = run(inputs, facts, record=record)["P20"]
    assert check["severity"] == "error" and "engines.sqlserver" in check["detail"]
