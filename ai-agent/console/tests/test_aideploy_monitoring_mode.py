"""
AI 스택 배포(aideploy): 조사 대상이 "이 콘솔이 모니터링하는 DB" 인 배포 (초안의 target_source = monitoring) 시험. AWS 호출 없음.

초안 검증 · 기본 초안 · 해석 (model), 미리 보기와 작업 요청 (plan), 사전 확인 (preflight), 작업이 대상 목록을 올리는 순서
(runner), 콘솔이 만드는 모니터링 요약과 대상 목록 갱신 (app) 을 한 파일에서 본다. 접두사 방식(예전 동작)이 그대로인지도
여기서 본다: 모니터링 방식에서만 생기는 변수 · 요청 항목 · 점검이 접두사 방식에는 하나도 없어야 한다.

모니터링하는 DB 의 요약 (facts["monitoring"]) 은 aideploy.targets.build 에 합성 인벤토리와 설치 설정을 넣어 만든다.
그 모양이 콘솔(app._monitoring)이 만드는 것과 같은지는 test_app__facts_carry_the_summary_of_the_monitored_databases 가 본다.
실제 계정에서 가져온 값은 없다 (자리표시자 계정, 예시 이름, 100.64.0.0/16). ARN 과 호스트 이름은 실행할 때 이어 만든다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_monitoring_mode.py
"""

import copy
import io
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

CONSOLE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures_aideploy"
for _path in (str(CONSOLE), str(FIXTURES)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import app_kit  # noqa: E402
import aws_fakes  # noqa: E402
import model_kit as kit  # noqa: E402
import runner_kit  # noqa: E402
from aideploy import contract as c  # noqa: E402
from aideploy import model, plan, preflight, runner, targets, workspace  # noqa: E402

ENV, PREFIX, ACCOUNT, REGION = kit.ENV, kit.PREFIX, kit.ACCOUNT, kit.REGION
VPC, SUBNET_A, SUBNET_B = kit.VPC, kit.SUBNETS["a"], kit.SUBNETS["b"]
NON_ARN_MONITOR_REF = "db-monitoring/shop-mysql/monitor"     # ARN 이 아닌 시크릿 이름 (거부되어야 한다)
GROUP = "sg-0bbb0bbb0bbb0bbb0"
MOMENT = datetime(2026, 12, 3, 9, 0, 0, tzinfo=timezone.utc)
BUCKET = f"{ENV}-bootstrap-artifactsbucket-abc123example"
MONITORING = c.TARGET_SOURCE_MONITORING
ONLY_MONITORING = ("TARGET_SOURCE", "ACTION_TARGETS", "MONITORING_SECRET_ARNS")      # 모니터링 방식에서만 넘기는 변수
SOURCE_STEPS = ("bootstrap", "gateway", "executor", "workflow")                     # TARGET_SOURCE 를 받는 단계

# 모니터링에 등록한 DB 여섯 개. 앞의 셋은 model_kit 의 기본 DB (접두사 example-db) 이고, 뒤의 셋은 접두사와 무관한 이름의
# 클러스터가 아닌 RDS 다: (식별자, AI 엔진, 종류, RDS 엔진 이름, 버전, 설치 설정의 키, 원본 — 읽기 복제본일 때)
APG, AMYSQL, MSSQL = kit.identifier("postgresql"), kit.identifier("mysql"), kit.identifier("sqlserver")
FLEET = (
    (APG, "postgresql", "aurora_cluster", "aurora-postgresql", "17.9", "aurora_postgresql", None),
    (AMYSQL, "mysql", "aurora_cluster", "aurora-mysql", "8.0.mysql_aurora.3.10.0", "aurora_mysql", None),
    (MSSQL, "sqlserver", "rds_instance", "sqlserver-se", "16.00", "rds_sqlserver", None),
    ("shop-mysql", "mysql", "rds_instance", "mysql", "8.0.40", "aurora_mysql", None),
    ("shop-mysql-r1", "mysql", "rds_instance", "mysql", "8.0.40", "aurora_mysql", "shop-mysql"),
    ("shop-pg16", "postgresql", "rds_instance", "postgres", "16.8", "aurora_postgresql", None),
)
IDS = sorted(row[0] for row in FLEET)
UNMONITORED = "other-mysql"            # 계정에는 있지만 모니터링에 등록하지 않은 DB
CLUSTER = "example-eks"                # 이 콘솔의 설치 마법사가 배포한 EKS (모니터링 수집기가 도는 곳)


# ───────────────────────────── 합성 데이터 ─────────────────────────────

def host(identifier: str) -> str:
    known = {APG: kit.endpoint("postgresql"), AMYSQL: kit.endpoint("mysql"), MSSQL: kit.endpoint("sqlserver")}
    return known.get(identifier) or f"{identifier}.x0example.{REGION}.db.example.internal"


def monitor_secret(identifier: str) -> str:
    """설치 콘솔이 만드는 모니터링 계정 시크릿의 ARN (이름 규약 db-monitoring/…)."""
    return kit.secret_arn(f"db-monitoring/{identifier}/monitor")


def fleet_inventory(fleet=FLEET) -> dict:
    """Discovery.target_inventory() 가 돌려주는 모양 (이 계정 · 리전의 RDS 요약)."""
    out = {"clusters": [], "instances": [], "replication_groups": []}
    for identifier, engine, kind, rds_engine, version, _, source in fleet:
        common = {"engine": rds_engine, "engine_version": version, "status": "available", "port": c.ENGINE_PORTS[engine],
                  "vpc_id": VPC, "security_group_ids": [GROUP], "tags": {}}
        if kind == "aurora_cluster":
            out["clusters"].append({**common, "identifier": identifier, "endpoint": host(identifier),
                                    "reader_endpoint": host(identifier + "-ro"),
                                    "members": [{"identifier": identifier + "-1", "writer": True}]})
            out["instances"].append({**common, "identifier": identifier + "-1", "endpoint": host(identifier + "-1"),
                                     "cluster": identifier, "resource_id": "db-EXAMPLE" + identifier[-3:].upper(),
                                     "replica_of": None})
        else:
            out["instances"].append({**common, "identifier": identifier, "endpoint": host(identifier), "cluster": None,
                                     "resource_id": "db-EXAMPLE" + identifier[-3:].upper(), "replica_of": source})
    return out


def rows(fleet=FLEET, **secrets) -> list:
    """설치 설정에 등록한 DB (targets.read_installation 의 rows). secrets: {식별자: 모니터링 계정 시크릿 ARN}."""
    return [{"section": section, "engine": targets.SECTION_ENGINE[section], "name": identifier, "endpoint": host(identifier),
             "port": c.ENGINE_PORTS[engine], "username": "monitor",
             "secret_arn": secrets.get(identifier.replace("-", "_")) or monitor_secret(identifier), "grade": None}
            for identifier, engine, _, _, _, section, _ in fleet]


def installation(listed=None, unsupported=()) -> dict:
    """targets.read_installation() 의 결과와 같은 모양. 키는 그 함수가 돌려주는 것을 그대로 따른다 (없는 설정의 기본값)."""
    out = targets.read_installation(None)
    out.update(status="ok", reason=None, account_id=ACCOUNT, region=REGION,
               rows=rows() if listed is None else list(listed), unsupported=list(unsupported))
    return out


def monitoring(listed=None, *, inventory=None, unsupported=(), **over) -> dict:
    """facts["monitoring"]: 콘솔(app._monitoring)이 설치 설정과 인벤토리로 만드는 요약과 같은 모양."""
    arguments = dict(env_name=ENV, account_id=ACCOUNT, region=REGION, installation=installation(listed, unsupported),
                     inventory=fleet_inventory() if inventory is None else inventory)
    vpc_id = targets.lambda_vpc(targets.build(**arguments)["doc"])
    result = targets.build(lambda_vpc=vpc_id, now=MOMENT, **arguments)
    out = {"status": "ok", "reason": None, "usable": bool(result["doc"]["targets"]), "summary": targets.summary(result),
           "vpc_id": vpc_id, "subnet_ids": [SUBNET_A, SUBNET_B],
           "extra_secret_arns": targets.unconventional_secrets(result["doc"]), "doc": result["doc"]}
    out.update(over)
    return out


def absent_monitoring(reason="이 콘솔에 연결된 모니터링 설치가 없습니다.") -> dict:
    return {"status": "absent", "reason": reason, "usable": False, "summary": {"targets": [], "excluded": [], "digest": None},
            "vpc_id": None, "subnet_ids": [], "extra_secret_arns": [], "doc": None}


def fleet_databases() -> dict:
    """facts["databases"]: 계정의 DB (조치 계정을 만들 DB 를 여기서 고른다). 모니터링하지 않는 DB 도 하나 있다."""
    out = {engine: [] for engine in c.ENGINES}
    for identifier, engine, kind, _, version, _, _ in FLEET:
        out[engine].append(kit.database(engine, identifier=identifier, kind=kind, endpoint=host(identifier),
                                        engine_version=version))
    out["mysql"].append(kit.database("mysql", identifier=UNMONITORED, kind="rds_instance", endpoint=host(UNMONITORED),
                                     engine_version="8.0.40"))
    return out


def facts(found="fleet", **over) -> dict:
    """model_kit 의 사실 + 모니터링하는 DB. 기반 Export 는 예전 접두사(example-db)의 것만 있다."""
    out = kit.facts(databases=fleet_databases(), env_secrets=[], workflow_app_branch=None, own_cluster=CLUSTER,
                    # 모니터링을 설치한 콘솔에는 설치 마법사가 만든 지표 미러 워크스페이스가 있다 (콘솔과 배포가 그것을 쓴다)
                    amp_workspaces=[{"id": kit.WORKSPACE, "alias": f"{PREFIX}-amp", "status": "ACTIVE", "mirror_of": CLUSTER}])
    # 보안 그룹은 VPC 전체에서 DB 포트를 받는다 (사전 확인의 인바운드 점검이 읽는 모양)
    out["security_groups"] = {GROUP: {"ingress": [{"protocol": "all", "from": None, "to": None, "cidrs": [kit.VPC_CIDR],
                                                   "groups": []}]}}
    out["monitoring"] = monitoring() if found == "fleet" else found
    out.update(over)
    return out


def draft(action=None, **over) -> dict:
    """모니터링하는 DB 를 조사하는 초안. action: {엔진: 식별자} — 조치 계정을 만들 DB (비우면 진단만 한다)."""
    action = action or {}
    base = {"target_source": MONITORING, "engines": {engine: engine in action for engine in c.ENGINES},
            "databases": {engine: action.get(engine, "") for engine in c.ENGINES},
            "master_secrets": {engine: kit.secret_name(engine) if engine in action else "" for engine in c.ENGINES},
            "infra_mode": "published", "infra_prefix": ENV, "network": {"subnet_ids": [SUBNET_A, SUBNET_B]},
            "metrics": {"label_mode": model.WIZARD_LABEL_MODE}}
    for key, value in over.items():          # 묶음(엔진별 값 등)은 주어진 항목만 바꾼다
        base[key] = {**base[key], **value} if isinstance(value, dict) and isinstance(base.get(key), dict) else value
    return kit.draft(**base)


def fields(errors) -> list:
    return sorted({e["field"] for e in errors})


def messages(errors, field) -> list:
    return [e["message"] for e in errors if e["field"] == field]


def resolved(action=None, found_facts=None, ctx=None, record=None, **over):
    """→ (inputs, facts, ctx). 오류 없이 풀리는 입력만 쓴다."""
    found_facts = facts() if found_facts is None else found_facts
    ctx = kit.ctx() if ctx is None else ctx
    inputs, errors = model.resolve(draft(action, **over), found_facts, ctx, record, [])
    assert errors == [], errors
    return inputs, found_facts, ctx


def first_record() -> dict:
    """첫 배포를 시작할 때 서버가 만드는 기록에서 요청이 읽는 부분 (test_aideploy_plan 과 같다)."""
    return {"deployment_id": kit.DEPLOYMENT_ID, "stack_ids": {key: None for key in c.MANAGED_KEYS}, "started": [],
            "tokens": [kit.REQUEST_ID]}


def request_for(inputs, found_facts, ctx, record=None) -> dict:
    built = plan.build_plan(inputs, found_facts, ctx, record)
    # 서버는 요청을 만들기 전에 기록에 입력을 적는다 (app.post_deploy). 요청의 엔진 목록은 그 입력에서 나온다
    started = {**first_record(), "inputs": inputs} if record is None else record
    return plan.build_request(built, inputs, found_facts, ctx, started,
                              request_id=kit.REQUEST_ID, requested_by=kit.BY, now=kit.NOW)


def checks(inputs, found_facts, ctx, record=None) -> dict:
    found = preflight.run(inputs, found_facts, ctx, record, [], probes=aws_fakes.FakeProbes())
    return {check["id"]: check for check in found}


def switched(mode="existing"):
    """접두사 방식으로 배포해 둔 환경 (세 엔진): (facts, record). 스택 여섯 개가 있고 기록의 입력은 prefix 다.
    mode: "existing" — 기존 인프라의 Export 를 쓴다. "published" — 이 콘솔의 ai-deployer 스택이 Export 를 게시했다."""
    label = {"metrics": {"label_mode": model.WIZARD_LABEL_MODE}}          # 지표는 설치 마법사의 수집기 것이다 (지표 미러)
    if mode == "existing":
        stacks = kit.deployed()
        return facts(stacks=stacks), kit.record(stacks=stacks, inputs=kit.draft(**label))
    stacks = kit.deployed(deployer=kit.deployer_stack(mode="published"))
    stacks["deployer"]["parameters"]["PrivateSubnetIds"] = f"{SUBNET_A},{SUBNET_B}"
    exports = {name: {**entry, "stack_id": stacks["deployer"]["stack_id"]} for name, entry in kit.base_exports().items()}
    record = kit.record(stacks=stacks, inputs=kit.published_draft(**label), infra_mode="published")
    return facts(stacks=stacks, exports=exports), record


def test_fixture__the_summary_lists_the_six_monitored_databases():
    """이 파일의 시험이 기대는 바탕: 여섯 DB 가 모두 대상이고, 조치할 수 있는 것과 없는 것이 섞여 있다."""
    found = monitoring()
    by_id = {row["id"]: row for row in found["summary"]["targets"]}
    assert sorted(by_id) == IDS and found["usable"] and found["summary"]["excluded"] == []
    assert {target_id: row["actions_possible"] for target_id, row in by_id.items()} == {
        APG: True, AMYSQL: True, "shop-mysql": True, MSSQL: False, "shop-mysql-r1": False, "shop-pg16": False}
    assert by_id["shop-mysql-r1"]["role"] == "replica" and by_id["shop-mysql"]["kind"] == "rds_instance"
    assert found["vpc_id"] == VPC and found["extra_secret_arns"] == []
    assert found["summary"]["digest"] == targets.digest(found["doc"])


# ───────────────────────────── model: 초안 검증 ─────────────────────────────

def test_model__target_source_is_prefix_or_monitoring():
    assert c.TARGET_SOURCES == ("prefix", MONITORING) and model.empty_draft()["target_source"] == "prefix"
    for value in c.TARGET_SOURCES:
        assert model.validate_draft(kit.draft(target_source=value), kit.ctx())[1] == []
    for value in ("", "auto", "Monitoring", "prefix,monitoring"):
        _, errors = model.validate_draft(kit.draft(target_source=value), kit.ctx())
        assert fields(errors) == ["target_source"], value
    for value in (None, True, ["monitoring"], 1):          # 문자열이 아니면 모양 오류다 (400)
        with pytest.raises(model.DraftShapeError):
            model.validate_draft(kit.draft(target_source=value), kit.ctx())
    # 이 항목이 생기기 전에 저장한 초안: 접두사 방식으로 읽는다
    old = {key: value for key, value in kit.draft().items() if key != "target_source"}
    shaped, errors = model.validate_draft(old, kit.ctx())
    assert errors == [] and shaped["target_source"] == "prefix"


def test_model__no_engine_is_allowed_only_when_the_monitored_databases_are_the_targets():
    """조치 계정을 만들 DB 가 하나도 없는 초안: 모니터링 방식에서는 된다 (진단만). 접두사 방식에서는 엔진이 있어야 한다."""
    nothing = {"engines": {engine: False for engine in c.ENGINES}, "databases": {engine: "" for engine in c.ENGINES},
               "master_secrets": {engine: "" for engine in c.ENGINES}}
    _, errors = model.validate_draft(kit.draft(target_source="prefix", **nothing), kit.ctx())
    assert fields(errors) == ["engines"]
    shaped, errors = model.validate_draft(kit.draft(target_source=MONITORING, **nothing), kit.ctx())
    assert errors == [] and model.enabled_engines(shaped) == ()
    assert model.validate_draft(draft(), kit.ctx())[1] == []
    # 쓰기로 한 엔진은 모니터링 방식에서도 DB 와 마스터 시크릿을 골라야 한다
    _, errors = model.validate_draft(draft({"mysql": "shop-mysql"}, databases={"mysql": ""}, master_secrets={"mysql": ""}),
                                     kit.ctx())
    assert fields(errors) == ["databases.mysql", "master_secrets.mysql"]


def test_targets__workshop_default_subnets_omit_unadmitted_private_c():
    subnet_ids = {zone: f"subnet-0{number:07x}" for zone, number in (("a", 1), ("b", 2), ("c", 3), ("public", 4))}
    subnets = [{"id": subnet_ids[zone], "vpc_id": VPC, "az": REGION + zone[0],
                "cidr": f"192.0.2.{number * 16}/28", "route": "igw" if zone == "public" else "nat"}
               for zone, number in (("a", 1), ("b", 2), ("c", 3), ("public", 4))]
    ingress = [{"protocol": "tcp", "from": port, "to": port,
                "cidrs": ["192.0.2.16/28", "192.0.2.32/28"], "groups": []}
               for port in (5432, 3306, 1433)]
    ingress.extend({"protocol": "tcp", "from": port, "to": port, "cidrs": [],
                    "groups": ["sg-0cccccccccccccccc"]} for port in (5432, 3306, 1433))
    doc = {"targets": {engine: {"engine": engine, "port": port, "vpc_id": VPC,
                               "security_group_ids": [GROUP], "monitoring": {"username": "monitor"}}
                       for engine, port in (("postgresql", 5432), ("mysql", 3306), ("sqlserver", 1433))}}
    chosen = targets.default_subnets(doc, VPC, subnets, {GROUP: {"ingress": ingress}}, model.admits)
    assert chosen == [subnet_ids["a"], subnet_ids["b"]]
    assert model.default_draft(kit.ctx(), facts(monitoring(subnet_ids=chosen)), [])["network"]["subnet_ids"] == chosen
    assert targets.default_subnets(doc, VPC, subnets, {GROUP: {"ingress": ingress}}, model.admits, limit=1) == [subnet_ids["a"]]


def test_targets__default_subnets_prefer_only_full_admission_and_preserve_two_zones():
    doc = {"targets": {engine: {"engine": engine, "port": port, "vpc_id": VPC,
                               "security_group_ids": [GROUP], "monitoring": {"username": "monitor"}}
                       for engine, port in (("postgresql", 5432), ("mysql", 3306))}}
    subnets = [{"id": f"subnet-0{number:07x}", "vpc_id": VPC, "az": REGION + az,
                "route": "nat", "cidr": f"192.0.2.{number * 16}/28"}
               for number, az in ((1, "a"), (2, "a"), (3, "a"), (4, "b"), (5, "b"))]
    ingress = [{"protocol": "tcp", "from": port, "to": port, "cidrs": allowed, "groups": []}
               for port, allowed in ((5432, ["192.0.2.16/28", "192.0.2.32/28", "192.0.2.48/28", "192.0.2.64/28"]),
                                     (3306, ["192.0.2.16/28", "192.0.2.32/28", "192.0.2.48/28", "192.0.2.64/28", "192.0.2.80/28"]))]
    picked = targets.default_subnets(doc, VPC, subnets, {GROUP: {"ingress": ingress}}, model.admits)
    assert picked == [subnets[0]["id"], subnets[3]["id"], subnets[1]["id"]]
    ingress[0]["cidrs"] = ["192.0.2.16/28"]
    assert targets.default_subnets(doc, VPC, subnets, {GROUP: {"ingress": ingress}}, model.admits) == [subnets[0]["id"]]
    ingress[0]["cidrs"] = ["192.0.2.16/28", "192.0.2.32/28"]
    assert targets.default_subnets(doc, VPC, subnets, {GROUP: {"ingress": ingress}}, model.admits) == [s["id"] for s in subnets[:2]]
    ingress[0]["cidrs"] = []
    fallback = targets.default_subnets(doc, VPC, subnets, {GROUP: {"ingress": ingress}}, model.admits)
    assert fallback == [subnets[0]["id"], subnets[1]["id"], subnets[2]["id"]]
    assert len(fallback) == 3


# ───────────────────────────── model: 기본 초안 ─────────────────────────────

@pytest.mark.parametrize("admitted", [2, 1, 0])
def test_model__monitoring_default_subnets_keep_admission_through_preflight(admitted):
    found_facts = facts()
    private = [subnet for subnet in found_facts["subnets"] if subnet["route"] == "nat"]
    found_facts["security_groups"][GROUP]["ingress"] = [
        {"protocol": "all", "cidrs": [subnet["cidr"] for subnet in private[:admitted]]}]
    chosen = targets.default_subnets(found_facts["monitoring"]["doc"], VPC, found_facts["subnets"],
                                     found_facts["security_groups"], model.admits)
    assert chosen == [subnet["id"] for subnet in (private[:admitted] or private)]
    found_facts["monitoring"]["subnet_ids"] = chosen
    made = model.default_draft(kit.ctx(), found_facts, [])
    assert made["target_source"] == MONITORING and made["network"]["subnet_ids"] == chosen
    inputs, found_facts, ctx = resolved({"postgresql": APG, "mysql": AMYSQL}, found_facts,
                                       network={"subnet_ids": made["network"]["subnet_ids"]})
    found = checks(inputs, found_facts, ctx)
    assert found["P09"]["severity"] == ("warning" if admitted == 1 else "ok")
    assert found["P10"]["severity"] == ("ok" if admitted else "error")
    if admitted:
        assert not [check for check in found.values() if check["severity"] == "error"], found
    else:
        assert "2단계 네트워크에서 이 서브넷을 빼세요" in found["P10"]["detail"]


def test_model__default_draft_investigates_the_monitored_databases_when_there_are_any():
    made = model.default_draft(kit.ctx(), facts(), [])
    assert made["target_source"] == MONITORING
    # 조치 계정을 만들 DB 는 운영자가 고른다: 기본은 엔진마다 "사용 안 함"
    assert made["engines"] == {engine: False for engine in c.ENGINES}
    assert made["databases"] == made["master_secrets"] == {engine: "" for engine in c.ENGINES}
    assert (made["infra_mode"], made["infra_prefix"]) == ("published", ENV)          # 접두사 = 환경 이름 (Export 이름에만 쓴다)
    assert made["network"]["subnet_ids"] == [SUBNET_A, SUBNET_B]
    assert made["metrics"]["label_mode"] == "target_id" == model.WIZARD_LABEL_MODE
    assert made["db_users"] == model.default_db_users(ENV, 1)
    assert model.default_draft(kit.ctx(), facts(), [{}, {}])["db_users"] == model.default_db_users(ENV, 3)
    inputs, errors = model.resolve(made, facts(), kit.ctx(), None, [])               # 기본 초안 그대로 배포할 수 있다
    assert errors == [] and inputs["resolved"]["target_source"] == MONITORING and inputs["resolved"]["vpc_id"] == VPC
    # 모니터링 요약의 서브넷 가운데 모양이 맞는 것만, 여섯 개까지
    many = monitoring(subnet_ids=["subnet-xyz", *[f"subnet-{n:08x}" for n in range(9)]])
    assert model.default_draft(kit.ctx(), facts(many), [])["network"]["subnet_ids"] == [f"subnet-{n:08x}" for n in range(6)]
    local = model.default_draft(kit.ctx("local"), facts(identity={**kit.facts()["identity"], "role_name": "WorkstationAdmin"}), [])
    assert local["target_source"] == MONITORING and local["approval"]["iam_role_names"] == ["WorkstationAdmin"]


def test_model__default_draft_keeps_the_prefix_without_usable_monitoring_or_with_stacks():
    legacy = model.default_draft(kit.ctx(), kit.facts(databases=fleet_databases()), [])      # facts 에 monitoring 이 없다
    assert legacy["target_source"] == "prefix"
    for found in (absent_monitoring(), monitoring(usable=False), monitoring([]), None, "broken"):
        made = model.default_draft(kit.ctx(), facts(found), [])
        assert made == legacy, found
    # 스택이 하나라도 있으면 (이미 배포한 환경) 기본값을 모니터링 방식으로 바꾸지 않는다
    existing, _ = switched()
    assert model.default_draft(kit.ctx(), existing, [])["target_source"] == "prefix"


def test_model__default_prefix_of_a_monitoring_deployment_is_the_environment_name():
    assert model.default_ai_prefix(ENV) == ENV
    for env_name in ("x1", "example-", "Example"):          # 접두사로 쓸 수 없는 환경 이름: ai- 를 붙인다
        made = model.default_ai_prefix(env_name)
        assert made.startswith("ai-") and not made.endswith("-") and len(made) <= 40
    assert model.monitoring_of(None) == {} == model.monitoring_of({"monitoring": "x"})
    assert model.monitoring_of({"monitoring": {"usable": True}}) == {"usable": True}


# ───────────────────────────── model: 해석 ─────────────────────────────

@pytest.mark.parametrize("found, reason", [
    (absent_monitoring(), "이 콘솔에 연결된 모니터링 설치가 없습니다."),
    (monitoring(usable=False, reason="모니터링하는 DB 가운데 AI 가 조사할 수 있는 것이 없습니다."),
     "모니터링하는 DB 가운데 AI 가 조사할 수 있는 것이 없습니다."),
    (None, "이 콘솔이 모니터링하는 DB 가 없습니다."),
    ({**absent_monitoring(), "reason": None}, "이 콘솔이 모니터링하는 DB 가 없습니다."),
])
def test_model__monitoring_without_usable_targets_is_an_error(found, reason):
    inputs, errors = model.resolve(draft(), facts(found), kit.ctx(), None, [])
    assert "target_source" in fields(errors)
    assert messages(errors, "target_source")[0].startswith(reason)
    assert inputs["resolved"]["target_source"] == MONITORING
    # 같은 사실로 접두사 방식은 영향을 받지 않는다
    assert model.resolve(kit.draft(), facts(found), kit.ctx(), None, [])[1] == []


def test_model__no_action_database_resolves_to_a_diagnosis_only_deployment():
    inputs, found_facts, _ = resolved()
    got = inputs["resolved"]
    assert got["target_source"] == MONITORING and got["target_source_locked"] is False
    assert got["engines"] == [] and got["action_targets"] == [] and got["endpoints"] == {} and got["master_secret_arns"] == {}
    assert (got["infra_mode"], got["infra_prefix"]) == ("published", ENV)
    # Lambda 를 둘 VPC 는 고른 서브넷의 VPC 다 (조치 DB 가 없어 DB 에서 정할 수 없다)
    assert (got["vpc_id"], got["vpc_cidr"], got["subnet_ids"]) == (VPC, kit.VPC_CIDR, [SUBNET_A, SUBNET_B])
    assert got["monitoring_secret_arns"] == [] and got["targets_digest"] == found_facts["monitoring"]["summary"]["digest"]
    assert got["master_username"] is None and got["existing_prefixes"] == [] and got["suggested_published"] == ENV
    parameters = model.deployer_parameters(inputs, kit.ctx(), deployment_id=kit.DEPLOYMENT_ID, job_token=kit.REQUEST_ID)
    assert parameters["AllowNoEngine"] == "true" and parameters["PublishInfraExports"] == "true"
    assert (parameters["VpcId"], parameters["PrivateSubnetIds"]) == (VPC, f"{SUBNET_A},{SUBNET_B}")
    assert [parameters[name] for name in ("PostgreSQLEndpoint", "MySQLEndpoint", "SQLServerEndpoint")] == ["", "", ""]


def test_model__without_subnets_the_lambda_vpc_comes_from_the_monitored_databases_and_subnets_are_asked_for():
    inputs, errors = model.resolve(draft(network={"subnet_ids": []}), facts(), kit.ctx(), None, [])
    assert fields(errors) == ["network.subnet_ids"] and inputs["resolved"]["vpc_id"] == VPC
    # 모니터링 요약에도 VPC 가 없으면 서브넷부터 고르라고 한다
    _, errors = model.resolve(draft(network={"subnet_ids": []}), facts(monitoring(vpc_id=None)), kit.ctx(), None, [])
    assert fields(errors) == ["network.subnet_ids"] and "서브넷을 고르세요" in messages(errors, "network.subnet_ids")[0]
    # 다른 VPC 의 서브넷은 받지 않는다
    elsewhere = facts()
    elsewhere["subnets"].append({"id": "subnet-0ddd0ddd0ddd0ddd0", "vpc_id": "vpc-0ffffffffffffffff", "az": REGION + "a",
                                 "cidr": "100.65.1.0/24", "route": "nat"})
    _, errors = model.resolve(draft(network={"subnet_ids": [SUBNET_A, "subnet-0ddd0ddd0ddd0ddd0"]}), elsewhere, kit.ctx(),
                              None, [])
    assert "network.subnet_ids" in fields(errors)


@pytest.mark.parametrize("engine, identifier, kind", [
    ("postgresql", APG, "aurora_cluster"), ("mysql", AMYSQL, "aurora_cluster"),
    ("mysql", "shop-mysql", "rds_instance"),               # 클러스터가 아닌 RDS 도 조치 계정을 만들 수 있다
    ("sqlserver", MSSQL, "rds_instance"),                  # SQL Server 는 읽기 계정만 만든다 (조치는 없다): 고를 수 있다
])
def test_model__an_action_database_is_a_monitored_target_that_can_take_actions(engine, identifier, kind):
    inputs, _, _ = resolved({engine: identifier})
    got = inputs["resolved"]
    assert got["engines"] == [engine] and got["action_targets"] == [{"engine": engine, "kind": kind, "id": identifier}]
    assert got["endpoints"] == {engine: host(identifier)}
    assert got["master_secret_arns"] == {engine: kit.secret_arn(kit.secret_name(engine))}
    parameters = model.deployer_parameters(inputs, kit.ctx(), deployment_id=kit.DEPLOYMENT_ID, job_token=kit.REQUEST_ID)
    assert parameters["AllowNoEngine"] == "false"


@pytest.mark.parametrize("engine, identifier, why", [
    ("mysql", "shop-mysql-r1", "읽기 복제본"),
    ("postgresql", "shop-pg16", "PostgreSQL 17 미만"),
    ("mysql", UNMONITORED, "모니터링에 등록하지 않은 DB"),
])
def test_model__a_database_that_cannot_take_actions_is_refused_as_an_action_database(engine, identifier, why):
    inputs, errors = model.resolve(draft({engine: identifier}), facts(), kit.ctx(), None, [])
    field = f"databases.{engine}"
    assert fields(errors) == [field], why
    assert messages(errors, field) == ["모니터링하는 DB 가운데 조치 계정을 만들 수 있는 DB 가 아닙니다. 조사 대상 표에서 확인하세요."]
    # 같은 DB 를 모니터링하고 조치도 할 수 있게 되면 (요약이 바뀌면) 받아들인다
    able = monitoring()
    row = next((item for item in able["summary"]["targets"] if item["id"] == identifier), None)
    if row is None:
        able["summary"]["targets"].append({"id": identifier, "engine": engine, "actions_possible": True})
    else:
        row["actions_possible"] = True
    assert model.resolve(draft({engine: identifier}), facts(able), kit.ctx(), None, [])[1] == []


def test_model__an_action_database_that_is_not_in_the_account_is_refused():
    _, errors = model.resolve(draft({"mysql": "nowhere-mysql"}), facts(), kit.ctx(), None, [])
    assert fields(errors) == ["databases.mysql"]
    assert messages(errors, "databases.mysql") == ["선택한 DB 를 찾을 수 없습니다. 목록에서 다시 고르세요."]


def test_model__several_action_databases_keep_the_engine_order():
    inputs, _, _ = resolved({"sqlserver": MSSQL, "mysql": "shop-mysql", "postgresql": APG})
    assert inputs["resolved"]["action_targets"] == [
        {"engine": "postgresql", "kind": "aurora_cluster", "id": APG},
        {"engine": "mysql", "kind": "rds_instance", "id": "shop-mysql"},
        {"engine": "sqlserver", "kind": "rds_instance", "id": MSSQL}]
    assert inputs["resolved"]["engines"] == list(c.ENGINES)


def test_model__the_prefix_of_a_monitoring_deployment_only_names_the_exports():
    """접두사로 대상을 찾지 않는다: DB 식별자와 맞출 필요가 없고, Export 는 항상 이 콘솔이 게시한다."""
    inputs, _, _ = resolved({"mysql": "shop-mysql", "postgresql": APG})       # 두 식별자에 공통 접두사가 없다
    assert (inputs["resolved"]["infra_mode"], inputs["resolved"]["infra_prefix"]) == ("published", ENV)
    blank, _, _ = resolved(infra_mode="", infra_prefix="")                    # 비워 두면 환경 이름
    assert (blank["resolved"]["infra_mode"], blank["resolved"]["infra_prefix"]) == ("published", ENV)
    other, _, _ = resolved(infra_prefix="any-name")
    assert other["resolved"]["infra_prefix"] == "any-name"
    _, errors = model.resolve(draft(infra_mode="existing"), facts(), kit.ctx(), None, [])
    assert fields(errors) == ["infra_mode"] and "이 콘솔이 Export 게시" in messages(errors, "infra_mode")[0]
    # 다른 스택이 이미 그 이름으로 Export 를 내고 있으면 쓸 수 없다 (예전 접두사 example-db 의 Export 가 있다)
    _, errors = model.resolve(draft(infra_prefix=PREFIX), facts(), kit.ctx(), None, [])
    assert fields(errors) == ["infra_prefix"] and f"{PREFIX}-VpcId" in messages(errors, "infra_prefix")[0]
    # 같은 선택을 접두사 방식으로 하면 공통 접두사가 없어 거절된다 (예전 규칙 그대로)
    same = draft({"mysql": "shop-mysql", "postgresql": APG}, target_source="prefix", infra_prefix="", infra_mode="")
    assert "databases" in fields(model.resolve(same, facts(), kit.ctx(), None, [])[1])


def test_model__resolved_carries_the_secrets_outside_the_naming_convention_and_the_list_digest():
    odd = kit.secret_arn("legacy/shop-mysql-monitor")
    found = monitoring(rows(shop_mysql=odd))
    assert found["extra_secret_arns"] == [odd]
    inputs, _, _ = resolved({"mysql": "shop-mysql"}, facts(found))
    assert inputs["resolved"]["monitoring_secret_arns"] == [odd]
    assert inputs["resolved"]["targets_digest"] == found["summary"]["digest"] == targets.digest(found["doc"])
    # ARN 모양이 아닌 것은 스크립트 변수로 넘어가지 않는다
    tampered = monitoring(extra_secret_arns=[odd, "not-an-arn", None, kit.secret_arn("x") + " ; rm"])
    assert resolved(found_facts=facts(tampered))[0]["resolved"]["monitoring_secret_arns"] == [odd]
    # 접두사 방식의 해석에는 모니터링 쪽 값이 없다
    legacy, errors = model.resolve(kit.draft(), facts(found), kit.ctx(), None, [])
    assert errors == []
    assert (legacy["resolved"]["target_source"], legacy["resolved"]["monitoring_secret_arns"],
            legacy["resolved"]["targets_digest"], legacy["resolved"]["target_source_locked"]) == ("prefix", [], None, False)


def test_model__a_prefix_deployment_can_switch_to_monitoring_in_place():
    """접두사 방식으로 배포해 둔 환경: 같은 스택에 대상 목록을 더한다. 접두사 · 엔진 · DB · Export 방식은 기록 그대로다."""
    found_facts, record = switched()
    change = kit.draft(target_source=MONITORING)                # 기록의 입력에서 target_source 만 바꾼다
    inputs, errors = model.resolve(change, found_facts, kit.ctx(), record, [])
    assert errors == [], errors
    got = inputs["resolved"]
    assert got["target_source"] == MONITORING and got["target_source_locked"] is False and got["prefix_locked"] is True
    assert (got["infra_mode"], got["infra_prefix"]) == ("existing", PREFIX)
    assert [t["id"] for t in got["action_targets"]] == [APG, AMYSQL, MSSQL]
    variables = model.step_variables(inputs, kit.ctx())
    assert variables["bootstrap"]["DB_ENGINES"] == "postgresql,mysql,sqlserver" and variables["bootstrap"]["INFRA_PREFIX"] == PREFIX
    assert variables["gateway"]["ACTION_TARGETS"] == \
        f"postgresql:aurora_cluster:{APG},mysql:aurora_cluster:{AMYSQL},sqlserver:rds_instance:{MSSQL}"
    # 바꾸면서 엔진이나 DB 를 함께 바꿀 수는 없다
    fewer = kit.draft(target_source=MONITORING, engines={"sqlserver": False}, databases={"sqlserver": ""},
                      master_secrets={"sqlserver": ""})
    assert "engines.sqlserver" in fields(model.resolve(fewer, found_facts, kit.ctx(), record, [])[1])


def test_model__a_monitoring_deployment_cannot_go_back_to_the_prefix():
    found_facts, record = switched()
    record["inputs"] = kit.draft(target_source=MONITORING)              # 이미 모니터링 방식으로 배포했다
    inputs, errors = model.resolve(kit.draft(target_source="prefix"), found_facts, kit.ctx(), record, [])
    assert fields(errors) == ["target_source"]
    assert messages(errors, "target_source") == ["AI 스택이 있는 동안에는 바꿀 수 없는 값입니다. 바꾸려면 먼저 제거하세요."]
    assert inputs["resolved"]["target_source_locked"] is True
    # 그대로 다시 실행하는 것은 된다 (잠겨 있다는 표시만 있다)
    again, errors = model.resolve(kit.draft(target_source=MONITORING), found_facts, kit.ctx(), record, [])
    assert errors == [] and again["resolved"]["target_source_locked"] is True
    # 스택이 없으면 (제거한 뒤) 잠기지 않는다
    gone, errors = model.resolve(kit.draft(target_source="prefix"), facts(), kit.ctx(), record, [])
    assert errors == [] and gone["resolved"]["target_source_locked"] is False


# ───────────────────────────── model: 스크립트 변수 ─────────────────────────────

def test_model__target_source_goes_only_to_the_steps_the_contract_lists():
    assert tuple(step for step in c.STACK_KEYS if "TARGET_SOURCE" in c.STEP_ENV[step]) == SOURCE_STEPS
    # 조치 계정이 있는 DB 의 목록: 진단 · 조치 실행기는 계정을 쓰고, 조사 흐름은 그 밖의 대상에 실행 단계를 만들지 않는 데 쓴다
    assert [step for step in c.STACK_KEYS if "ACTION_TARGETS" in c.STEP_ENV[step]] == ["gateway", "executor", "workflow"]
    assert [step for step in c.STACK_KEYS if "MONITORING_SECRET_ARNS" in c.STEP_ENV[step]] == ["gateway"]
    inputs, _, ctx = resolved({"mysql": "shop-mysql", "postgresql": APG})
    variables = model.step_variables(inputs, ctx)
    assert set(variables) == set(c.STACK_KEYS)
    for step in c.STACK_KEYS:
        assert variables[step].get("TARGET_SOURCE") == (MONITORING if step in SOURCE_STEPS else None), step
        assert set(variables[step]) <= set(c.COMMON_STEP_ENV) | set(c.STEP_ENV[step]), step
        assert variables[step]["INFRA_PREFIX"] == ENV
    listed = f"postgresql:aurora_cluster:{APG},mysql:rds_instance:shop-mysql"
    assert variables["gateway"]["ACTION_TARGETS"] == variables["executor"]["ACTION_TARGETS"] == listed
    assert variables["workflow"]["ACTION_TARGETS"] == listed           # 계획 게이트: 이 목록 밖의 대상은 진단만
    assert all(c.ACTION_TARGET_RE.fullmatch(item) for item in listed.split(","))
    assert all("ACTION_TARGETS" not in variables[step] for step in ("bootstrap", "harness"))
    boot = variables["bootstrap"]
    assert boot["DB_ENGINES"] == "postgresql,mysql" and "SQLSERVER_MASTER_SECRET_ARN" not in boot
    assert boot["MYSQL_MASTER_SECRET_ARN"] == kit.secret_arn(kit.secret_name("mysql"))
    assert "MONITORING_SECRET_ARNS" not in variables["gateway"]          # 모두 이름 규약 안의 시크릿이다
    assert variables["workflow"]["AMP_LABEL_MODE"] == "target_id"
    model.assert_variables(variables, mode="web", strict=True)


def test_model__no_engine_is_passed_as_none():
    inputs, _, ctx = resolved()
    variables = model.step_variables(inputs, ctx)
    boot = variables["bootstrap"]
    assert boot["DB_ENGINES"] == c.NO_ENGINES == "none" and boot["TARGET_SOURCE"] == MONITORING
    assert not [name for name in boot if name.endswith("_MASTER_SECRET_ARN")] and "MASTER_USERNAME" not in boot
    assert boot["VPC_CIDR"] == kit.VPC_CIDR
    for step in ("gateway", "executor"):
        assert "ACTION_TARGETS" not in variables[step] and variables[step]["TARGET_SOURCE"] == MONITORING
    model.assert_variables(variables, mode="web", strict=True)
    model.assert_variables(model.step_variables(*resolved(ctx=kit.ctx("local"), approval={"iam_role_names": ["Operator"]})[::2]),
                           mode="local", strict=True)


def test_model__secrets_outside_the_naming_convention_go_to_the_gateway_step():
    first, second = kit.secret_arn("legacy/shop-mysql-monitor"), kit.secret_arn("team/pg16@monitor")
    found = monitoring(rows(shop_mysql=first, shop_pg16=second))
    inputs, _, ctx = resolved(found_facts=facts(found))
    variables = model.step_variables(inputs, ctx)
    assert variables["gateway"]["MONITORING_SECRET_ARNS"] == ",".join(sorted([first, second]))
    assert all("MONITORING_SECRET_ARNS" not in variables[step] for step in c.STACK_KEYS if step != "gateway")
    model.assert_variables(variables, mode="web", strict=True)


def test_model__a_prefix_deployment_gets_the_same_variables_as_before():
    """접두사 방식: 모니터링 방식의 변수가 하나도 없고, 이 항목이 생기기 전의 초안으로 만든 변수와 한 글자도 다르지 않다."""
    ctx = kit.ctx()
    with_field = model.resolve(kit.draft(), kit.facts(), ctx, None, [])[0]
    old_draft = {key: value for key, value in kit.draft().items() if key != "target_source"}
    without_field = model.resolve(old_draft, kit.facts(), ctx, None, [])[0]
    monitored_facts = model.resolve(kit.draft(), facts(), ctx, None, [])[0]          # 모니터링하는 DB 가 있어도 같다
    dumps = [json.dumps(model.step_variables(inputs, ctx), sort_keys=True, ensure_ascii=False)
             for inputs in (with_field, without_field, monitored_facts)]
    assert dumps[0] == dumps[1] == dumps[2]
    variables = model.step_variables(with_field, ctx)
    for step in c.STACK_KEYS:
        assert not set(variables[step]) & set(ONLY_MONITORING), step
    assert {step: sorted(env) for step, env in variables.items()} == {
        "bootstrap": sorted(["ENV_NAME", "INFRA_PREFIX", "VPC_CIDR", "DB_ENGINES", "POSTGRESQL_MASTER_SECRET_ARN",
                             "MYSQL_MASTER_SECRET_ARN", "SQLSERVER_MASTER_SECRET_ARN", "READONLY_USERNAME",
                             "ACTION_USERNAME", "RUN_VERSION", "MASTER_USERNAME"]),
        "gateway": ["AMP_WORKSPACE_ID", "ENV_NAME", "INFRA_PREFIX"],
        "harness": ["ENV_NAME", "HARNESS_NAME", "INFRA_PREFIX"],
        "executor": ["ENV_NAME", "INFRA_PREFIX"],
        "workflow": sorted(["ENV_NAME", "INFRA_PREFIX", "ALARM_TRIGGER_STATE", "ALLOWED_APPROVER_PREFIXES", "AMP_LABEL_MODE",
                            "REDIS_JOB", "COGNITO_USER_POOL_ID", "COGNITO_CLIENT_ID", "COGNITO_APPROVER_GROUP"])}
    assert variables["bootstrap"]["DB_ENGINES"] == "postgresql,mysql,sqlserver"
    parameters = model.deployer_parameters(with_field, ctx, deployment_id=kit.DEPLOYMENT_ID, job_token=kit.REQUEST_ID)
    assert parameters["AllowNoEngine"] == "false"


def _variables(action=None):
    inputs, _, ctx = resolved(action)
    return model.step_variables(inputs, ctx)


@pytest.mark.parametrize("label, change", [
    ("한 단계만 다른 값", lambda v: v["workflow"].update(TARGET_SOURCE="prefix")),
    ("한 단계에 빠짐", lambda v: v["executor"].pop("TARGET_SOURCE")),
    ("모르는 값", lambda v: [v[step].update(TARGET_SOURCE="auto") for step in SOURCE_STEPS]),
    ("받지 않는 단계", lambda v: v["harness"].update(TARGET_SOURCE=MONITORING)),
    ("두 단계의 조치 대상이 다름", lambda v: v["executor"].update(ACTION_TARGETS=f"mysql:aurora_cluster:{AMYSQL}")),
    ("조치 대상이 한 단계에만", lambda v: v["executor"].pop("ACTION_TARGETS")),
    ("조사 흐름의 조치 대상이 다름", lambda v: v["workflow"].update(ACTION_TARGETS=f"mysql:aurora_cluster:{AMYSQL}")),
    ("조치 대상의 모양", lambda v: [v[step].update(ACTION_TARGETS="mysql:shop-mysql") for step in ("gateway", "executor")]),
    ("모르는 종류", lambda v: [v[step].update(ACTION_TARGETS="mysql:rds_cluster:shop-mysql") for step in ("gateway", "executor")]),
    ("켜지 않은 엔진의 조치 대상",
     lambda v: [v[step].update(ACTION_TARGETS=f"postgresql:aurora_cluster:{APG}") for step in ("gateway", "executor")]),
    ("받지 않는 단계의 조치 대상", lambda v: v["bootstrap"].update(ACTION_TARGETS="mysql:rds_instance:shop-mysql")),
    ("ARN 이 아닌 시크릿", lambda v: v["gateway"].update(MONITORING_SECRET_ARNS=NON_ARN_MONITOR_REF)),
    ("받지 않는 단계의 시크릿", lambda v: v["workflow"].update(MONITORING_SECRET_ARNS=monitor_secret("shop-mysql"))),
    ("엔진 없음과 엔진을 함께", lambda v: v["bootstrap"].update(DB_ENGINES="none,mysql")),
    ("엔진 없음인데 마스터 시크릿", lambda v: v["bootstrap"].update(DB_ENGINES="none")),
])
def test_model__variables_that_do_not_fit_the_monitoring_rules_are_refused(label, change):
    variables = _variables({"mysql": "shop-mysql"})
    model.assert_variables(variables, mode="web", strict=True)
    change(variables)
    with pytest.raises(ValueError):
        model.assert_variables(variables, mode="web", strict=True)


@pytest.mark.parametrize("label, change", [
    ("조치 대상", lambda v: [v[step].update(ACTION_TARGETS=f"mysql:aurora_cluster:{AMYSQL}") for step in ("gateway", "executor")]),
    ("모니터링 계정 시크릿", lambda v: v["gateway"].update(MONITORING_SECRET_ARNS=monitor_secret("shop-mysql"))),
    ("엔진 없음", lambda v: v["bootstrap"].update(DB_ENGINES="none")),
])
def test_model__a_prefix_deployment_never_carries_the_monitoring_variables(label, change):
    inputs = model.resolve(kit.draft(), kit.facts(), kit.ctx(), None, [])[0]
    variables = model.step_variables(inputs, kit.ctx())
    model.assert_variables(variables, mode="web", strict=True)
    change(variables)
    with pytest.raises(ValueError):
        model.assert_variables(variables, mode="web", strict=True)


# ───────────────────────────── plan: 미리 보기 ─────────────────────────────

def test_plan__a_monitoring_plan_lists_the_targets_without_addresses_or_secrets():
    unsupported = [{"name": "legacy-ora", "label": "Oracle"}]
    found = monitoring(unsupported=unsupported)
    inputs, found_facts, ctx = resolved({"mysql": "shop-mysql"}, facts(found))
    built = plan.build_plan(inputs, found_facts, ctx, None)
    assert built["target_source"] == MONITORING
    assert [row["id"] for row in built["targets"]] == IDS and built["targets"] == found["summary"]["targets"]
    assert built["targets"] is not found["summary"]["targets"]
    hidden = {"endpoint", "port", "monitoring", "secret_arn", "resource_ids", "security_group_ids", "vpc_id"}
    assert all({"id", "engine", "kind", "role", "actions_possible", "warnings"} <= set(row) and not hidden & set(row)
               for row in built["targets"])
    assert built["targets_excluded"] == [{"name": "legacy-ora", "engine": "Oracle",
                                          "reason": "AI 조사가 지원하지 않는 엔진입니다 (Oracle)."}]
    assert built["extra_targets"] == []                 # 접두사가 같은 다른 리소스는 대상이 아니다
    assert (built["infra_mode"], built["infra_prefix"], built["operation"]) == ("published", ENV, "create")
    assert [row["identifier"] for row in built["databases"]] == ["shop-mysql"]          # 조치 계정을 만드는 DB
    text = json.dumps([built["targets"], built["targets_excluded"], built["notes"]], ensure_ascii=False)
    assert "db.example.internal" not in text and "secretsmanager" not in text and ACCOUNT not in text
    assert ACCOUNT not in json.dumps(built, ensure_ascii=False)
    notes = "\n".join(built["notes"])
    assert "조사 대상은 이 콘솔이 모니터링하는 DB 입니다" in notes and "다시 배포하지 않아도" in notes
    assert "진단은 모니터링 계정으로 합니다" in notes and "조치는 아래 'DB 계정과 권한' 에 있는 DB 에서만" in notes
    assert built["parameters"]["gateway"]["TARGET_SOURCE"] == MONITORING
    assert built["parameters"]["gateway"]["ACTION_TARGETS"] == "mysql:rds_instance:shop-mysql"
    assert built["parameters"]["bootstrap"]["MYSQL_MASTER_SECRET_ARN"] == kit.secret_name("mysql")      # 시크릿은 이름으로만


def test_plan__a_plan_names_the_secrets_outside_the_naming_convention():
    odd = kit.secret_arn("legacy/shop-mysql-monitor")
    inputs, found_facts, ctx = resolved({"postgresql": APG}, facts(monitoring(rows(shop_mysql=odd))))
    built = plan.build_plan(inputs, found_facts, ctx, None)
    assert "진단 Lambda 역할이 이 모니터링 계정 시크릿도 읽게 됩니다: `legacy/shop-mysql-monitor-AbCdEf`" in built["notes"]
    assert ACCOUNT not in json.dumps(built, ensure_ascii=False)
    assert built["parameters"]["gateway"]["MONITORING_SECRET_ARNS"] == odd.replace(ACCOUNT, "***")


def test_plan__a_diagnosis_only_plan_creates_no_agent_accounts():
    inputs, found_facts, ctx = resolved()
    built = plan.build_plan(inputs, found_facts, ctx, None)
    assert built["databases"] == [] and built["master_secrets"] == []
    assert built["retained_on_removal"] == ["S3 버킷 (조사 리포트·코드)"]              # 남는 DB 계정이 없다
    assert "조치 계정을 만들 DB 를 고르지 않았습니다. 이 배포는 진단만 하고 조치는 하지 않습니다." in built["notes"]
    assert not [note for note in built["notes"] if "마스터 시크릿" in note]
    bootstrap = next(row for row in built["stacks"] if row["key"] == "bootstrap")["creates"]
    assert "S3 버킷 1개 (삭제 시 보존)" in bootstrap and any(line.startswith("보안 그룹") for line in bootstrap)
    assert not [line for line in bootstrap if line.startswith(("Secrets Manager 시크릿", "Lambda 함수", "DB 계정 생성"))]
    # 네트워크 Export 둘만 게시한다
    assert built["base_exports"] == {"published": True, "names": [f"{ENV}-VpcId", f"{ENV}-PrivateSubnets"]}
    assert built["parameters"]["bootstrap"]["DB_ENGINES"] == "none"
    # 엔진을 하나라도 쓰면 계정 시크릿 · 부트스트랩 Lambda · 계정 생성 단계가 있다
    with_action = plan.build_plan(*resolved({"mysql": "shop-mysql"}), None)
    listed = next(row for row in with_action["stacks"] if row["key"] == "bootstrap")["creates"]
    assert any(line.startswith("Secrets Manager 시크릿 2개") for line in listed) and "DB 계정 생성 (아래)" in listed
    assert with_action["retained_on_removal"] == ["S3 버킷 (조사 리포트·코드)", "DB 계정 example_env_ro, example_env_act"]


def test_plan__creates_table_skips_the_account_resources_only_for_the_bootstrap_stack_without_engines():
    skipped = {"AWS::SecretsManager::Secret", "AWS::Lambda::Function", "AWS::KMS::Key", "Custom::DbAgentAccounts"}
    assert skipped <= set(plan.STACK_RESOURCES["bootstrap"])
    lines = plan._creates("bootstrap", False, ())
    assert len(lines) == len(plan.STACK_RESOURCES["bootstrap"]) - len(skipped)
    for key in ("gateway", "harness", "executor", "workflow"):               # 다른 스택은 엔진이 없어도 그대로다
        assert plan._creates(key, False, ()) == plan._creates(key, False, c.ENGINES), key
    assert len(plan._creates("bootstrap", False, c.ENGINES)) == len(plan.STACK_RESOURCES["bootstrap"])


def test_plan__a_prefix_plan_has_no_monitoring_targets():
    inputs = model.resolve(kit.draft(), facts(), kit.ctx(), None, [])[0]          # 모니터링하는 DB 가 있어도
    built = plan.build_plan(inputs, facts(), kit.ctx(), None)
    assert built["target_source"] == "prefix" and built["targets"] == [] and built["targets_excluded"] == []
    assert not [note for note in built["notes"] if "모니터링" in note]
    assert not [name for step in built["parameters"].values() for name in step if name in ONLY_MONITORING]
    # 미리 보기에 든 것은 이 항목들이 생기기 전과 같다 (새 키 셋과 대상 표를 빼면 모니터링 요약이 없는 사실로 만든 것과 같다)
    plain_facts = facts()
    del plain_facts["monitoring"]
    assert plan.build_plan(model.resolve(kit.draft(), plain_facts, kit.ctx(), None, [])[0], plain_facts, kit.ctx(), None) == built


def test_plan__the_digest_follows_the_target_list():
    """미리 본 뒤에 모니터링 대상이 바뀌면 지문이 달라진다 (확인한 계획과 다른 것을 배포하지 않는다)."""
    inputs, found_facts, ctx = resolved({"mysql": "shop-mysql"})
    before = plan.plan_digest(plan.build_plan(inputs, found_facts, ctx, None), found_facts)
    fewer = facts(monitoring(rows(FLEET[:5]), inventory=fleet_inventory()))
    again = model.resolve(draft({"mysql": "shop-mysql"}), fewer, ctx, None, [])[0]
    assert again["resolved"]["targets_digest"] != inputs["resolved"]["targets_digest"]
    assert plan.plan_digest(plan.build_plan(again, fewer, ctx, None), fewer) != before


# ───────────────────────────── plan: 작업 요청 ─────────────────────────────

def test_plan__a_monitoring_request_carries_the_target_list():
    inputs, found_facts, ctx = resolved({"mysql": "shop-mysql"})
    request = request_for(inputs, found_facts, ctx)
    assert plan.TARGETS_KEY == targets.OBJECT_KEY == runner.TARGETS_KEY == "config/targets.json"
    assert request["targets"] == {"key": "config/targets.json", "doc": found_facts["monitoring"]["doc"]}
    assert request["targets"]["doc"] is not found_facts["monitoring"]["doc"]            # 사본이다
    assert request["targets"]["doc"]["schema"] == targets.SCHEMA == runner.TARGETS_SCHEMA
    assert sorted(request["targets"]["doc"]["targets"]) == IDS
    env = {step["id"]: step["env"] for step in request["steps"]}
    assert all(env[step]["TARGET_SOURCE"] == MONITORING for step in SOURCE_STEPS) and "TARGET_SOURCE" not in env["harness"]
    assert env["gateway"]["ACTION_TARGETS"] == env["executor"]["ACTION_TARGETS"] == "mysql:rds_instance:shop-mysql"
    assert request["deployer_stack"]["parameters"]["AllowNoEngine"] == "false"
    assert request["deployer_stack"]["parameters"]["MySQLEndpoint"] == host("shop-mysql")
    assert request["deployer_stack"]["parameters"]["PostgreSQLEndpoint"] == ""


def test_plan__a_prefix_request_has_no_target_list():
    inputs = model.resolve(kit.draft(), facts(), kit.ctx(), None, [])[0]
    request = request_for(inputs, facts(), kit.ctx())
    assert "targets" not in request
    assert not [name for step in request["steps"] for name in step["env"] if name in ONLY_MONITORING]
    assert request["deployer_stack"]["parameters"]["AllowNoEngine"] == "false"


def test_plan__a_monitoring_request_without_a_usable_list_is_refused():
    inputs, found_facts, ctx = resolved({"mysql": "shop-mysql"})
    built = plan.build_plan(inputs, found_facts, ctx, None)
    arguments = {"request_id": kit.REQUEST_ID, "requested_by": kit.BY, "now": kit.NOW}
    for broken in (None, {}, {"schema": targets.SCHEMA, "targets": {}}, "doc"):
        later = copy.deepcopy(found_facts)          # 계획을 만든 뒤에 목록을 읽지 못하게 됐다
        later["monitoring"]["doc"] = broken
        with pytest.raises(ValueError):
            plan.build_request(built, inputs, later, ctx, first_record(), **arguments)
    plan.build_request(built, inputs, found_facts, ctx, first_record(), **arguments)


@pytest.mark.parametrize("action", [None, {"mysql": "shop-mysql"},
                                    {"postgresql": APG, "mysql": AMYSQL, "sqlserver": MSSQL}])
def test_plan__monitoring_requests_pass_the_runner_validation(tmp_path, action):
    """계획이 만든 요청을 러너가 그대로 받는다 (엔진 없음, 조치 DB 하나, 세 엔진)."""
    state = tmp_path / "ai-deploy"
    (state / "requests").mkdir(parents=True)
    ctx = kit.ctx(state_dir=str(state), release_root=str(kit.REPO))
    inputs, found_facts, _ = resolved(action, ctx=ctx)
    request = request_for(inputs, found_facts, ctx)
    path = str(state / "requests" / f"{kit.REQUEST_ID}.json")
    runner.validate_request(request, path)
    runner.validate_request(json.loads(json.dumps(request, ensure_ascii=False)), path)       # 파일에 쓴 그대로도
    assert request["steps"][0]["env"]["DB_ENGINES"] == (",".join(e for e in c.ENGINES if e in (action or {})) or "none")
    assert request["expect"]["engines"] == [e for e in c.ENGINES if e in (action or {})]      # 엔진 없음은 빈 목록이다


def test_plan__removing_a_diagnosis_only_deployment_names_no_database_account():
    """실환경의 제거 화면 (2026-12-03): 계정을 만들지 않은 배포인데 "DB 계정은 남습니다 · 이름을 찾지 못했습니다" 가 나왔다."""
    inputs, found_facts, _ = resolved(None)
    record = {**first_record(), "inputs": inputs, "started": ["deployer", "bootstrap"], "infra_mode": "published",
              "infra_prefix": ENV}
    kept = plan.retained_resources(found_facts, record)
    assert kept["db_users"] == []
    assert any("계정을 만들지 않았습니다" in note for note in kept["notes"])
    assert not any("DROP" in note or "찾지 못했습니다" in note for note in kept["notes"])
    # 조치 계정을 만든 배포는 전과 같다
    inputs, found_facts, _ = resolved({"mysql": "shop-mysql"})
    kept = plan.retained_resources(found_facts, {**record, "inputs": inputs})
    assert any("DROP" in note for note in kept["notes"]) and [row["engine"] for row in kept["db_users"]] == ["mysql"]


def test_plan__the_switch_of_a_prefix_deployment_builds_a_request_with_the_list():
    found_facts, record = switched()
    inputs, errors = model.resolve(kit.draft(target_source=MONITORING), found_facts, kit.ctx(), record, [])
    assert errors == []
    built = plan.build_plan(inputs, found_facts, kit.ctx(), record)
    assert built["operation"] == "update" and built["target_source"] == MONITORING and len(built["targets"]) == 6
    assert (built["infra_mode"], built["infra_prefix"]) == ("existing", PREFIX)
    request = request_for(inputs, found_facts, kit.ctx(), record)
    assert sorted(request["targets"]["doc"]["targets"]) == IDS
    assert request["deployer_stack"]["parameters"]["PublishInfraExports"] == "false"
    assert request["deployer_stack"]["parameters"]["AllowNoEngine"] == "false"


# ───────────────────────────── preflight ─────────────────────────────

BASE_IDS = [f"P{n:02d}" for n in range(1, 23)]


def test_preflight__the_target_check_exists_only_for_a_monitoring_deployment():
    inputs, found_facts, ctx = resolved()
    assert list(checks(inputs, found_facts, ctx)) == [*BASE_IDS, "P23"]
    legacy = model.resolve(kit.draft(), found_facts, ctx, None, [])[0]
    assert list(checks(legacy, found_facts, ctx)) == BASE_IDS                       # 모니터링하는 DB 가 있어도 접두사 방식에는 없다
    assert list(checks(model.resolve(kit.draft(), kit.facts(), ctx, None, [])[0], kit.facts(), ctx)) == BASE_IDS


@pytest.mark.parametrize("action", [None, {"mysql": "shop-mysql"}, {"postgresql": APG, "mysql": AMYSQL, "sqlserver": MSSQL}])
def test_preflight__a_monitoring_deployment_has_no_blocking_check(action):
    inputs, found_facts, ctx = resolved(action)
    found = checks(inputs, found_facts, ctx)
    blocking = {check_id: check["detail"] for check_id, check in found.items() if check["severity"] in ("error", "warning")}
    assert blocking == {}
    for check in found.values():
        assert set(check) == {"id", "severity", "title", "detail", "field"} and len(check["detail"]) <= 600
    assert found["P23"]["title"] == "조사 대상 (모니터링하는 DB)"


def test_preflight__the_prefix_is_not_matched_against_the_database_names():
    """P06 · P19 · P22: 접두사는 Export 의 이름일 뿐이다. 식별자와 맞지 않아도, 콘솔의 접두사와 달라도 경고하지 않는다."""
    inputs, found_facts, ctx = resolved({"mysql": "shop-mysql", "postgresql": APG})
    assert ctx["console_infra_prefix"] != inputs["resolved"]["infra_prefix"] == ENV
    found_facts["prefix_matches"] = {"clusters": [APG, AMYSQL], "instances": [f"{ENV}-other-db"],
                                     "replication_groups": [f"{ENV}-cache"]}
    found = checks(inputs, found_facts, ctx)
    assert found["P06"]["severity"] == "ok"
    assert found["P06"]["detail"] == f"조사 대상은 모니터링하는 DB 입니다 (접두사로 찾지 않습니다). 기반 Export 의 이름에 {ENV} 을(를) 씁니다."
    assert found["P19"]["severity"] == "ok" and "접두사가 같은 다른 리소스는 대상에 들어가지 않습니다" in found["P19"]["detail"]
    assert found["P22"]["severity"] == "ok" and "접두사로 찾지 않으므로" in found["P22"]["detail"]
    assert "인시던트 보기" not in found["P22"]["detail"]           # 확인하지 않은 화면에 대해서는 말하지 않는다
    assert found["P07"]["severity"] == "ok"
    # 같은 사실에서 접두사 방식은 예전처럼 경고한다 (콘솔을 시작할 때의 접두사와 다르다)
    legacy = model.resolve(kit.draft(), found_facts, ctx, None, [])[0]
    before = checks(legacy, found_facts, ctx)
    assert before["P22"]["severity"] == "warning" and "중앙 관리의 인시던트 보기" in before["P22"]["detail"]
    assert before["P06"]["detail"].startswith(f"접두사 {PREFIX}")


def test_preflight__a_monitoring_deployment_must_publish_its_own_exports():
    inputs, found_facts, ctx = resolved()
    inputs["infra_mode"] = inputs["resolved"]["infra_mode"] = "existing"
    found = checks(inputs, found_facts, ctx)
    assert (found["P06"]["severity"], found["P06"]["field"]) == ("error", "infra_mode")
    # 다른 스택이 그 이름으로 Export 를 내고 있다
    inputs, found_facts, ctx = resolved()
    inputs["infra_prefix"] = inputs["resolved"]["infra_prefix"] = PREFIX
    found = checks(inputs, found_facts, ctx)
    assert (found["P06"]["severity"], found["P06"]["field"]) == ("error", "infra_prefix") and f"{PREFIX}-VpcId" in found["P06"]["detail"]


def test_preflight__no_action_database_is_reported_as_diagnosis_only():
    inputs, found_facts, ctx = resolved()
    found = checks(inputs, found_facts, ctx)
    assert found["P08"]["severity"] == "ok"
    assert found["P08"]["detail"] == "조치 계정을 만들 DB 를 고르지 않았습니다. 모니터링 계정으로 진단만 하고, 조치는 하지 않습니다."
    assert found["P10"]["severity"] == "ok" and "조치 계정을 만들 DB 가 없습니다" in found["P10"]["detail"]
    assert found["P09"]["severity"] == "ok" and found["P11"]["severity"] in ("ok", "info")
    # 접두사 방식에서 엔진이 하나도 없으면 여전히 막는다
    legacy = model.resolve(kit.draft(), found_facts, ctx, None, [])[0]
    legacy["engines"] = {engine: False for engine in c.ENGINES}
    assert checks(legacy, found_facts, ctx)["P08"]["severity"] == "error"


def test_preflight__the_target_check_counts_the_targets_and_points_at_the_limited_ones():
    unsupported = [{"name": "legacy-ora", "label": "Oracle"}]
    found_facts = facts(monitoring(unsupported=unsupported))
    inputs, _, ctx = resolved(found_facts=found_facts)
    check = checks(inputs, found_facts, ctx)["P23"]
    assert check["severity"] == "info" and check["field"] is None
    assert f"조사 방식에 제한이 있는 대상: {MSSQL}, shop-mysql-r1." in check["detail"]          # 경고가 붙은 대상 (SQL Server, 복제본)
    assert "조사 대상이 아닌 것 1개: legacy-ora." in check["detail"]
    # 제한이 있는 대상이 없으면 몇 개를 어떻게 조사하는지 말한다
    plain_fleet = [row for row in FLEET if row[0] in (APG, AMYSQL, "shop-mysql", "shop-pg16")]
    plain_facts = facts(monitoring(rows(plain_fleet)))
    plain = checks(model.resolve(draft(), plain_facts, ctx, None, [])[0], plain_facts, ctx)["P23"]
    assert plain["severity"] == "ok"
    assert plain["detail"] == ("모니터링하는 DB 4개가 조사 대상입니다 (DB 직접 조회 4개, AWS 지표 · 로그만 0개). "
                               "모니터링 대상이 바뀌면 다시 배포하지 않아도 따라갑니다.")


def test_preflight__the_target_check_fails_without_usable_monitoring():
    inputs, found_facts, ctx = resolved()
    for found, reason in ((absent_monitoring(), "이 콘솔에 연결된 모니터링 설치가 없습니다."),
                          (None, "이 콘솔이 모니터링하는 DB 가 없습니다.")):
        later = {**found_facts, "monitoring": found}          # 입력을 푼 뒤에 모니터링 설정이 사라졌다
        check = checks(inputs, later, ctx)["P23"]
        assert (check["severity"], check["field"]) == ("error", "target_source") and check["detail"].startswith(reason)


def test_preflight__a_security_group_that_does_not_admit_the_lambda_subnets_is_a_warning_not_an_error():
    """콘솔은 보안 그룹을 바꾸지 않는다. 닿지 않는 DB 는 대상에 남고, DB 직접 조회만 실패한다."""
    inputs, found_facts, ctx = resolved()
    found_facts["security_groups"] = {GROUP: {"ingress": [{"protocol": "tcp", "from": 3306, "to": 3306,
                                                           "cidrs": [kit.VPC_CIDR], "groups": []}]}}      # MySQL 포트만 받는다
    check = checks(inputs, found_facts, ctx)["P23"]
    assert (check["severity"], check["field"]) == ("warning", "network.subnet_ids")
    assert f"보안 그룹이 Lambda 서브넷을 받지 않는 DB 가 있습니다: {APG}, shop-pg16." in check["detail"]
    assert "AWS 지표 · 로그로만 조사합니다" in check["detail"] and "콘솔은 보안 그룹을 바꾸지 않습니다" in check["detail"]
    # 읽지 못한 보안 그룹은 판정하지 않는다 (닫혀 있다고 하지 않는다)
    found_facts["security_groups"] = {}
    assert checks(inputs, found_facts, ctx)["P23"]["severity"] == "info"


def switch_checks(mode: str) -> dict:
    """접두사 방식으로 배포해 둔 환경을 그대로 모니터링 방식으로 바꿀 때의 사전 확인 (입력은 오류 없이 풀린다)."""
    found_facts, record = switched(mode)
    found_facts.update(alarm_rule={"name": ENV + "-alarm-to-incident", "state": "DISABLED"}, running_executions=0)
    change = {**record["inputs"], "target_source": MONITORING}
    inputs, errors = model.resolve(change, found_facts, kit.ctx(), record, [])
    assert errors == [] and inputs["resolved"]["infra_mode"] == mode
    return checks(inputs, found_facts, kit.ctx(), record)


@pytest.mark.parametrize("mode", ["published", "existing"])
def test_preflight__the_switch_of_a_prefix_deployment_keeps_the_other_checks_green(mode):
    found = switch_checks(mode)
    assert list(found)[-1] == "P23"
    blocking = {check_id: check["detail"] for check_id, check in found.items()
                if check["severity"] in ("error", "warning") and check_id != "P06"}          # P06 은 아래 시험이 본다
    assert blocking == {}
    assert found["P20"]["severity"] == "ok" and found["P22"]["severity"] == "ok"


@pytest.mark.parametrize("mode", ["published", "existing"])
def test_preflight__the_switch_of_a_prefix_deployment_passes_the_prefix_check(mode):
    """입력을 풀 수 있는 전환은 사전 확인도 막지 않는다 (방식과 접두사는 기록 그대로이고, 잠겨 있어 고칠 수도 없다)."""
    check = switch_checks(mode)["P06"]
    assert (check["severity"], check["field"]) == ("ok", None), check["detail"]
    assert check["detail"].startswith("조사 대상은 모니터링하는 DB 입니다") and f"이름에 {PREFIX} " in check["detail"]


# ───────────────────────────── runner: 요청 검사와 대상 목록 올리기 ─────────────────────────────

class BucketCfn(runner_kit.FakeCfn):
    """기반 스택이 생기면 그 스택의 버킷 이름을 답한다 (가짜 스크립트는 스택만 만들고 리소스는 적지 않는다)."""

    bucket = BUCKET

    def resource_physical_id(self, stack_id_, logical_id):
        boot = self.stacks.get(runner_kit.NAMES["bootstrap"])
        if self.bucket and boot and boot["stack_id"] == stack_id_ and logical_id == runner.BUCKET_LOGICAL_ID:
            self.calls.append(("resource_physical_id", stack_id_, logical_id))
            return self.bucket
        return super().resource_physical_id(stack_id_, logical_id)


class FakeS3:
    def __init__(self, error=None):
        self.puts, self.error, self.seen = [], error, []
        self.popen = None

    def put_object(self, **kwargs):
        self.seen.append(list(self.popen.scripts()) if self.popen else None)      # 그때까지 돈 스크립트
        if self.error is not None:
            raise self.error
        self.puts.append(kwargs)
        return {"ETag": "example"}


@pytest.fixture
def site(tmp_path, monkeypatch):
    """가짜 릴리스와 상태 디렉터리 (test_aideploy_runner 의 Site 와 같은 준비)."""
    release = runner_kit.make_release(tmp_path / "release")
    state = runner_kit.make_state(tmp_path / "state")
    bin_dir = runner_kit.fake_bin(tmp_path / "realbin")
    for name in (*workspace.PASS_ENV, *workspace.LOCAL_PASS_ENV, "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LANG", "C.UTF-8")
    return types.SimpleNamespace(release=release, state=state)


def listed_request(site, doc="fleet") -> dict:
    """모니터링하는 DB 를 조사하는 배포 요청: 스크립트 변수와 대상 목록이 함께 있다."""
    request = runner_kit.deploy_request(site.state, site.release)
    for step in request["steps"]:
        if step["id"] in SOURCE_STEPS:
            step["env"]["TARGET_SOURCE"] = MONITORING
    request["targets"] = {"key": runner.TARGETS_KEY, "doc": monitoring()["doc"] if doc == "fleet" else doc}
    return request


def deploy(site, request, cfn=None, s3=None):
    """→ (결과, 출력, cfn, popen). s3 를 주지 않으면 러너는 올릴 곳이 없다 (None)."""
    out = io.StringIO()
    deps = runner_kit.deps(cfn or BucketCfn(), out=out)
    if s3 is not None:
        s3.popen = deps["popen"]
    result = runner.run(request, runner_kit.write_request(site.state, request), s3=s3, **deps)
    return result, out.getvalue(), deps["cfn"], deps["popen"]


def test_runner__a_request_with_a_target_list_is_valid(site):
    request = listed_request(site)
    runner.validate_request(request, runner_kit.write_request(site.state, request))
    plain = runner_kit.deploy_request(site.state, site.release)                  # 목록이 없는 요청 (접두사 방식) 도 그대로 된다
    runner.validate_request(plain, runner_kit.write_request(site.state, plain))


@pytest.mark.parametrize("label, change", [
    ("객체가 아님", lambda r: r.update(targets="config/targets.json")),
    ("목록이 아님", lambda r: r.update(targets=[r["targets"]])),
    ("문서 없음", lambda r: r["targets"].pop("doc")),
    ("자리 없음", lambda r: r["targets"].pop("key")),
    ("모르는 항목", lambda r: r["targets"].update(bucket="other-bucket")),
    ("다른 자리", lambda r: r["targets"].update(key="config/other.json")),
    ("버킷 밖을 가리키는 자리", lambda r: r["targets"].update(key="../config/targets.json")),
    ("문서가 객체가 아님", lambda r: r["targets"].update(doc="{}")),
    ("문서가 없음", lambda r: r["targets"].update(doc=None)),
    ("다른 형식", lambda r: r["targets"]["doc"].update(schema="dbops.ai.targets/v0")),
    ("형식 표시 없음", lambda r: r["targets"]["doc"].pop("schema")),
    ("대상이 목록", lambda r: r["targets"]["doc"].update(targets=list(r["targets"]["doc"]["targets"]))),
    ("대상 없음", lambda r: r["targets"]["doc"].update(targets={})),
    ("너무 큼", lambda r: r["targets"]["doc"].update(padding="x" * 1_000_001)),
])
def test_runner__a_malformed_target_list_is_refused(site, label, change):
    request = listed_request(site)
    path = runner_kit.write_request(site.state, request)
    runner.validate_request(request, path)
    change(request)
    with pytest.raises(ValueError) as caught:
        runner.validate_request(request, path)
    assert "targets" in str(caught.value) and ACCOUNT not in str(caught.value)


def test_runner__a_removal_request_never_carries_a_target_list(site):
    cfn = runner_kit.FakeCfn()
    cfn.add_all()
    removal = runner_kit.remove_request(site.state, site.release, cfn)
    path = runner_kit.write_request(site.state, removal)
    runner.validate_request(removal, path)
    removal["targets"] = {"key": runner.TARGETS_KEY, "doc": monitoring()["doc"]}
    with pytest.raises(ValueError):
        runner.validate_request(removal, path)


def test_runner__the_target_list_is_uploaded_right_after_the_bootstrap_step(site):
    """버킷은 기반 스택이 만든다: 그 단계가 끝난 바로 뒤, 목록을 읽는 Lambda 를 만드는 단계들보다 먼저 올린다."""
    request, s3 = listed_request(site), FakeS3()
    result, output, cfn, popen = deploy(site, request, s3=s3)
    assert result["status"] == "succeeded" and result["failed_step"] is None
    assert popen.scripts() == list(c.STACK_KEYS)
    assert s3.seen == [["bootstrap"]]                                   # 한 번, bootstrap 스크립트만 돈 때
    put = s3.puts[0]
    assert set(put) == {"Bucket", "Key", "ContentType", "Body"}
    assert (put["Bucket"], put["Key"], put["ContentType"]) == (BUCKET, "config/targets.json", "application/json")
    assert json.loads(put["Body"].decode("utf-8")) == request["targets"]["doc"]
    assert "조사 대상 목록을 올렸습니다 (대상 6개)" in output and ACCOUNT not in output
    boot = cfn.stacks[runner_kit.NAMES["bootstrap"]]
    assert ("resource_physical_id", boot["stack_id"], "ArtifactsBucket") in cfn.calls
    # 스크립트는 요청의 변수를 그대로 받는다
    assert popen.call_of("gateway")["env"]["TARGET_SOURCE"] == MONITORING
    assert "TARGET_SOURCE" not in popen.call_of("harness")["env"]


def test_runner__a_rerun_uploads_the_list_again(site):
    """이미 배포한 환경을 다시 실행해도 (기반 스택은 UPDATE) 그 요청의 목록을 올린다."""
    cfn = BucketCfn()
    cfn.bucket = None                      # 가짜 CloudFormation 이 그 스택의 리소스로 적어 둔 버킷을 답한다 (add_all)
    cfn.add_all()
    request, s3 = listed_request(site), FakeS3()
    request["expect"].update(stack_ids=cfn.ids(), started=list(c.MANAGED_KEYS))
    result, _, _, _ = deploy(site, request, cfn, s3)
    assert result["status"] == "succeeded", result["summary"]
    assert [put["Key"] for put in s3.puts] == ["config/targets.json"] and s3.seen == [["bootstrap"]]
    assert s3.puts[0]["Bucket"] == f"{ENV}-bootstrap-artifactsbucket-abc"       # 그 스택의 버킷 (add_all 이 적어 둔 것)


def test_runner__a_prefix_deployment_uploads_nothing(site):
    s3 = FakeS3()
    result, output, cfn, popen = deploy(site, runner_kit.deploy_request(site.state, site.release), s3=s3)
    assert result["status"] == "succeeded" and s3.puts == [] and s3.seen == []
    assert "조사 대상 목록" not in output
    assert not [call for call in cfn.calls if call[0] == "resource_physical_id"]
    assert not [name for key in c.STACK_KEYS for name in popen.call_of(key)["env"] if name in ONLY_MONITORING]


@pytest.mark.parametrize("label, setup, detail", [
    ("버킷을 찾지 못함", lambda cfn: setattr(cfn, "bucket", None), "아티팩트 버킷을 확인하지 못해 조사 대상 목록을 올리지 못했습니다."),
    ("S3 를 쓸 수 없음", None, "아티팩트 버킷을 확인하지 못해 조사 대상 목록을 올리지 못했습니다."),
    ("올리기 실패", "error", "조사 대상 목록을 올리지 못했습니다"),
])
def test_runner__a_list_that_cannot_be_uploaded_stops_the_job_before_the_lambdas(site, label, setup, detail):
    """목록 없이 진단 · 조사 흐름 Lambda 를 만들지 않는다 (그 Lambda 는 목록을 읽지 못하면 대상이 없다)."""
    cfn = BucketCfn()
    s3 = FakeS3(runner_kit.FakeError("PutObject", "AccessDenied")) if setup == "error" else (FakeS3() if setup else None)
    if callable(setup):
        setup(cfn)
    result, output, _, popen = deploy(site, listed_request(site), cfn, s3)
    assert result["status"] == "failed" and result["failed_step"] == "bootstrap"
    assert popen.scripts() == ["bootstrap"]                              # gateway 부터는 돌지 않았다
    step = runner_kit.step(result, "bootstrap")
    assert step["status"] == "failed" and detail in step["detail"]
    assert ACCOUNT not in step["detail"] and "arn:" not in step["detail"]         # 오류 문장의 계정 · ARN 은 남기지 않는다
    assert runner_kit.CALLER_ARN not in json.dumps(result, ensure_ascii=False) + output
    assert all(runner_kit.step(result, key)["status"] != "succeeded" for key in ("gateway", "harness", "executor", "workflow"))


# ───────────────────────────── app: 모니터링 요약과 대상 목록 갱신 ─────────────────────────────

class FakeSession:
    def __init__(self, s3):
        self.s3, self.asked = s3, []

    def client(self, name, **kwargs):
        self.asked.append((name, kwargs))
        assert name == "s3"
        return self.s3


def write_config(workspace_dir: Path, fleet=FLEET, *, extra=None, text=None) -> None:
    """중앙 관리 작업공간의 config.yaml (설치 마법사가 만든 설치 설정): 모니터링에 등록한 DB."""
    workspace_dir.mkdir(parents=True, exist_ok=True)
    if text is not None:
        (workspace_dir / "config.yaml").write_text(text, encoding="utf-8")
        return
    databases = {}
    for row in rows(fleet):
        databases.setdefault(row["section"], []).append(
            {"name": row["name"], "endpoint": row["endpoint"], "port": row["port"], "username": row["username"],
             "password_secret_arn": row["secret_arn"]})
    databases.update(extra or {})
    body = {"aws_account_id": ACCOUNT, "aws_region": REGION, "databases": databases}
    (workspace_dir / "config.yaml").write_text(yaml.safe_dump(body, allow_unicode=True), encoding="utf-8")


class Console:
    """App 하나 (app_kit.Kit) + 중앙 관리 작업공간 + 인벤토리와 S3 대역."""

    def __init__(self, tmp_path, monkeypatch, *, fleet=FLEET, configured=True):
        self.kit = app_kit.Kit(tmp_path / "console", monkeypatch)
        self.workspace = tmp_path / "central"
        if configured:
            write_config(self.workspace, fleet)
            self.kit.ctx["central_workspace"] = str(self.workspace)
        self.inventory, self.inventory_error, self.inventory_calls = fleet_inventory(), None, 0
        self.s3 = FakeS3()
        self.session = FakeSession(self.s3)
        self.kit.discovery.target_inventory = self._inventory
        self.kit.discovery.session = self.session
        self.kit.discovery.extra = {"subnets": kit.facts()["subnets"]}
        # 자동 발견으로 붙은 수집기는 이 파일의 범위가 아니다 (tests/test_ai_targets.py): 클러스터를 읽지 않게 없다고 답한다
        self.kit.app._read_collectors = lambda *args, **kwargs: {"status": "absent", "reason": None, "rows": []}
        self.now = app_kit.NOW
        self.app._clock = lambda: self.now

    @property
    def app(self):
        return self.kit.app

    def _inventory(self):
        self.inventory_calls += 1
        if self.inventory_error is not None:
            raise self.inventory_error
        return copy.deepcopy(self.inventory)

    def later(self, seconds: float = 31) -> None:
        """시계를 민다 (모니터링 요약은 30초 동안 기억한다)."""
        self.now += seconds

    def deployed(self, source=MONITORING, bucket=BUCKET) -> dict:
        """여섯 스택이 있고 이 콘솔의 기록이 그것을 가리킨다. source: 기록에 적힌 조사 대상 방식."""
        stacks = app_kit.all_stacks()
        if bucket:
            stacks["bootstrap"]["outputs"] = {"ArtifactsBucket": bucket}
        self.kit.cfn.stacks = stacks
        inputs = copy.deepcopy(app_kit.DRAFT)
        if source is None:
            del inputs["target_source"]              # 이 항목이 생기기 전에 배포한 기록
        else:
            inputs["target_source"] = source
        record = app_kit.record_for(stacks, inputs=inputs)
        self.kit.store._write("deployment.json", record)
        return record


@pytest.fixture
def console(tmp_path, monkeypatch):
    return Console(tmp_path, monkeypatch)


SUMMARY_KEYS = ("status", "reason", "usable", "summary", "vpc_id", "subnet_ids", "extra_secret_arns", "doc")


def comparable(found: dict) -> dict:
    """모델 · 계획 · 사전 확인이 읽는 항목만, 만든 시각을 빼고 (시각은 부를 때마다 다르다)."""
    out = copy.deepcopy({key: found[key] for key in SUMMARY_KEYS})
    if isinstance(out["doc"], dict):
        out["doc"].pop("generated_at", None)
    out["summary"].pop("generated_at", None)
    return out


def test_app__config_file_reads_back_as_the_registered_databases(tmp_path):
    """이 파일이 쓰는 config.yaml 을 설치 설정 읽기(targets.read_installation)가 같은 행으로 읽는다."""
    write_config(tmp_path / "central")
    found = targets.read_installation(tmp_path / "central")
    assert (found["status"], found["account_id"], found["region"]) == ("ok", ACCOUNT, REGION)
    wanted = {row["name"]: row for row in rows()}
    assert sorted(row["name"] for row in found["rows"]) == sorted(wanted)
    for row in found["rows"]:
        assert {key: row[key] for key in wanted[row["name"]]} == wanted[row["name"]], row["name"]


def test_app__facts_carry_the_summary_of_the_monitored_databases(console):
    found = console.app._facts(None)["monitoring"]
    assert set(found) >= set(SUMMARY_KEYS)
    assert (found["status"], found["reason"], found["usable"]) == ("ok", None, True)
    assert [row["id"] for row in found["summary"]["targets"]] == IDS and found["summary"]["excluded"] == []
    assert (found["vpc_id"], found["subnet_ids"]) == (VPC, sorted([SUBNET_A, SUBNET_B]))       # 그 VPC 의 NAT 서브넷
    assert found["doc"]["schema"] == targets.SCHEMA and found["doc"]["env_name"] == ENV
    assert found["doc"]["targets"]["shop-mysql"]["monitoring"] == {
        "username": "monitor", "secret_arn": monitor_secret("shop-mysql"), "format": "password"}
    # 이 파일의 다른 시험이 쓰는 요약과 같은 모양 · 같은 내용이다
    assert comparable(found) == comparable(monitoring())
    assert found["summary"]["digest"] == monitoring()["summary"]["digest"]
    # 모델이 이 요약으로 기본 초안과 해석을 만든다
    found_facts = {**facts(), "monitoring": found}
    assert model.default_draft(kit.ctx(), found_facts, [])["target_source"] == MONITORING
    assert model.resolve(draft({"mysql": "shop-mysql"}), found_facts, kit.ctx(), None, [])[1] == []


def test_app__the_summary_is_remembered_for_thirty_seconds(console):
    first = console.app._facts(None)["monitoring"]
    write_config(console.workspace, FLEET[:2])
    assert console.app._facts(None)["monitoring"] is first and console.inventory_calls == 1      # 다시 읽지 않았다
    console.later(29)
    assert console.app._facts(None)["monitoring"] is first
    console.later(2)
    fresh = console.app._facts(None)["monitoring"]
    assert [row["id"] for row in fresh["summary"]["targets"]] == sorted([APG, AMYSQL])
    write_config(console.workspace, FLEET[:1])
    assert [row["id"] for row in console.app._facts(None, refresh=True)["monitoring"]["summary"]["targets"]] == [APG]


def test_app__summary_without_a_monitoring_installation(tmp_path, monkeypatch):
    bare = Console(tmp_path, monkeypatch, configured=False)
    found = bare.app._facts(None)["monitoring"]
    assert comparable(found) == comparable(absent_monitoring()) and bare.inventory_calls == 0
    bare.kit.ctx["central_workspace"] = str(bare.workspace)               # 연결은 했지만 설치 설정이 아직 없다
    bare.later()
    found = bare.app._facts(None)["monitoring"]
    assert (found["status"], found["usable"], found["doc"]) == ("absent", False, None)
    assert found["reason"] == "모니터링 설치 설정(config.yaml)이 아직 없습니다."


def test_app__summary_of_an_installation_without_databases_is_an_empty_list(console):
    """설정은 읽었는데 등록한 DB 가 없다: 빈 목록이 사실이다 (쓸 수는 없다)."""
    write_config(console.workspace, ())
    found = console.app._facts(None)["monitoring"]
    assert (found["status"], found["usable"]) == ("ok", False) and found["reason"]
    assert found["doc"]["targets"] == {} and found["doc"]["schema"] == targets.SCHEMA
    assert found["summary"]["targets"] == [] and console.inventory_calls == 0
    # 등록은 했지만 AI 가 조사할 수 있는 것이 없다 (지원하지 않는 엔진뿐)
    write_config(console.workspace, (), extra={"rds_oracle": [{"name": "legacy-ora", "endpoint": host("legacy-ora")}]})
    console.later()
    found = console.app._facts(None)["monitoring"]
    assert (found["status"], found["usable"]) == ("ok", False)
    assert "AI 가 조사할 수 있는 것이 없습니다" in found["reason"]
    assert [item["name"] for item in found["summary"]["excluded"]] == ["legacy-ora"]


def test_app__summary_that_cannot_be_built_says_so_without_the_error_text(console):
    console.inventory_error = app_kit.aws_failure("DescribeDBInstances")
    found = console.app._facts(None)["monitoring"]
    assert (found["status"], found["usable"], found["doc"]) == ("unreadable", False, None)
    assert found["reason"] == "모니터링하는 DB 를 확인하지 못했습니다 (ClientError). 잠시 뒤에 다시 시도하세요."
    assert app_kit.leaks(found) == []
    console.inventory_error = None
    write_config(console.workspace, text="databases: [unclosed\n")
    console.later()
    found = console.app._facts(None)["monitoring"]
    assert (found["status"], found["usable"]) == ("unreadable", False) and "읽지 못했습니다" in found["reason"]


def test_app__inventory_shows_the_targets_without_addresses_or_secrets(console):
    status, body, _ = console.kit.get("inventory")
    assert status == 200
    shown = body["monitoring"]
    assert set(shown) >= {"status", "reason", "usable", "targets", "excluded", "subnet_ids", "vpc_id"}
    assert "doc" not in shown and "extra_secret_arns" not in shown
    assert shown["usable"] is True and [row["id"] for row in shown["targets"]] == IDS
    text = json.dumps(body, ensure_ascii=False)
    assert app_kit.leaks(body) == [] and "db-monitoring/" not in text
    assert not [row for row in FLEET if host(row[0]) in text]


def test_app__sync_does_nothing_for_a_deployment_that_finds_targets_by_prefix(console):
    assert console.app.sync_targets() == {"synced": False, "reason": "not_monitoring", "targets": None}       # 기록이 없다
    for source in ("prefix", None):
        console.deployed(source)
        assert console.app.sync_targets() == {"synced": False, "reason": "not_monitoring", "targets": None}, source
    assert console.s3.puts == [] and console.session.asked == []


def test_app__sync_needs_the_bucket_of_the_bootstrap_stack(console):
    console.deployed(bucket=None)                                        # 기반 스택에 버킷 출력이 없다
    assert console.app.sync_targets() == {"synced": False, "reason": "no_bucket", "targets": None}
    console.deployed()
    console.kit.cfn.stacks["bootstrap"]["status"] = "DELETE_COMPLETE"     # 기반 스택이 없다
    assert console.app.sync_targets()["reason"] == "no_bucket"
    assert console.s3.puts == []


def test_app__sync_keeps_the_published_list_when_the_configuration_cannot_be_read(console):
    """설정을 읽지 못했을 때는 올리지 않는다: 전에 올린 목록이 남는다."""
    console.deployed()
    console.inventory_error = app_kit.aws_failure("DescribeDBClusters")
    assert console.app.sync_targets() == {"synced": False, "reason": "unreadable", "targets": None}
    console.inventory_error = None
    (console.workspace / "config.yaml").unlink()                          # 설치 설정이 사라졌다
    console.later()
    assert console.app.sync_targets()["reason"] == "unreadable"
    write_config(console.workspace, text="databases: [unclosed\n")
    console.later()
    assert console.app.sync_targets()["reason"] == "unreadable"
    assert console.s3.puts == []


def test_app__sync_uploads_the_list_once_and_again_when_it_changes(console):
    console.deployed()
    assert console.app.sync_targets() == {"synced": True, "reason": None, "targets": 6}
    put = console.s3.puts[0]
    assert (put["Bucket"], put["Key"], put["ContentType"]) == (BUCKET, "config/targets.json", "application/json")
    doc = json.loads(put["Body"].decode("utf-8"))
    assert doc["schema"] == targets.SCHEMA and sorted(doc["targets"]) == IDS
    assert console.session.asked == [("s3", {"region_name": REGION})]
    # 내용이 같으면 다시 올리지 않는다 (30초가 지나 다시 읽어도)
    assert console.app.sync_targets() == {"synced": False, "reason": "unchanged", "targets": None}
    console.later()
    assert console.app.sync_targets()["reason"] == "unchanged" and len(console.s3.puts) == 1
    # 모니터링에서 DB 를 하나 뺐다: 다시 배포하지 않아도 목록이 따라간다
    write_config(console.workspace, FLEET[:5])
    console.later()
    assert console.app.sync_targets() == {"synced": True, "reason": None, "targets": 5}
    assert sorted(json.loads(console.s3.puts[1]["Body"].decode("utf-8"))["targets"]) == sorted(row[0] for row in FLEET[:5])
    # 등록한 DB 를 모두 뺐다: 빈 목록을 올린다 (전에 올린 목록을 그대로 두면 없는 DB 를 계속 조사한다)
    write_config(console.workspace, ())
    console.later()
    assert console.app.sync_targets() == {"synced": True, "reason": None, "targets": 0}
    assert json.loads(console.s3.puts[2]["Body"].decode("utf-8"))["targets"] == {}


def test_app__sync_waits_while_a_job_is_running(console):
    """배포 작업은 스스로 올린다. 그동안 콘솔은 손대지 않는다."""
    console.deployed()
    console.kit.jobs.lock = True
    assert console.app.sync_targets() == {"synced": False, "reason": "job_running", "targets": None}
    assert console.s3.puts == [] and console.inventory_calls == 0
    console.kit.jobs.lock = False
    assert console.app.sync_targets()["synced"] is True


def test_app__sync_never_raises_and_retries_after_a_failed_upload(console):
    console.deployed()
    console.s3.error = app_kit.aws_failure("PutObject")
    assert console.app.sync_targets() == {"synced": False, "reason": "ClientError", "targets": None}
    console.s3.error = None
    assert console.app.sync_targets() == {"synced": True, "reason": None, "targets": 6}        # 올리지 못한 것은 다음에 다시 올린다
    console.kit.cfn.error = app_kit.aws_failure()                         # 스택을 읽지 못한다
    assert console.app.sync_targets() == {"synced": False, "reason": "ClientError", "targets": None}
