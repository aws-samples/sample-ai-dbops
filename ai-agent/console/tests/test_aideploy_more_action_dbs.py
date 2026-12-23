"""
AI 스택 배포(aideploy): 같은 엔진의 DB 를 더 조치 대상으로 고르는 배포 (초안의 more_action_dbs) 시험. AWS 호출 없음.

엔진마다 하나인 "조치 계정을 만들 DB" 말고 같은 엔진의 다른 DB 에도 조치 계정을 만든다. 그 DB 의 계정 시크릿은
기반 스택의 부트스트랩 Lambda 가 만든다 (ai-agent/tests/test_bootstrap_extra_targets.py 가 그쪽을 본다).
여기서는 초안 검증 · 해석 · 스크립트 변수 (model) 를 본다. 합성 데이터는 test_aideploy_monitoring_mode 의 것을 쓴다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_more_action_dbs.py
"""

import copy
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures_aideploy"
for _path in (str(CONSOLE), str(FIXTURES), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import model_kit as kit  # noqa: E402
import test_aideploy_monitoring_mode as mm  # noqa: E402
from aideploy import contract as c  # noqa: E402
from aideploy import model  # noqa: E402

MISSING = None                  # 값이 없는 변수
NOT_AN_ARN = "not-an-arn"
PLACEHOLDER_REF = "x"           # 형식만 맞춘 시크릿 참조 자리표시자
FIELD = "more_action_dbs"
SHOP_MYSQL, SHOP_PG17 = "shop-mysql", "shop-pg17"
SHOP_MYSQL_SECRET, SHOP_PG17_SECRET = "shop/mysql/master", "shop/pg17/master"
# 모니터링하는 DB 에 PostgreSQL 17 인스턴스를 하나 더한다 (기본 fleet 의 shop-pg16 은 조치할 수 없는 버전이다)
FLEET = (*mm.FLEET, (SHOP_PG17, "postgresql", "rds_instance", "postgres", "17.4", "aurora_postgresql", None))
PRIMARY = {"postgresql": mm.APG, "mysql": mm.AMYSQL}


def facts(**over) -> dict:
    """모니터링하는 DB 일곱 개 (shop-pg17 포함) 와, 추가 대상이 쓸 마스터 시크릿 두 개."""
    out = mm.facts(found=mm.monitoring(mm.rows(FLEET), inventory=mm.fleet_inventory(FLEET)))
    out["databases"]["postgresql"].append(kit.database("postgresql", identifier=SHOP_PG17, kind="rds_instance",
                                                       endpoint=mm.host(SHOP_PG17), engine_version="17.4"))
    out["secrets"] += [kit.secret(SHOP_MYSQL_SECRET, "mysql"), kit.secret(SHOP_PG17_SECRET, None, source="typed")]
    out.update(over)
    return out


def draft(more=((SHOP_MYSQL, SHOP_MYSQL_SECRET),), action=None, **over) -> dict:
    action = PRIMARY if action is None else action
    return mm.draft(action, more_action_dbs={"databases": [db for db, _ in more], "master_secrets": [s for _, s in more]},
                    **over)


def resolve(more=((SHOP_MYSQL, SHOP_MYSQL_SECRET),), found=None, **over):
    return model.resolve(draft(more, **over), facts() if found is None else found, kit.ctx(), None, [])


def messages(errors) -> list:
    return [e["message"] for e in errors if e["field"] == FIELD]


# ───────────────────────────── 초안 ─────────────────────────────

def test_more__empty_draft_and_old_drafts_have_no_extra_database():
    assert model.empty_draft()[FIELD] == {"databases": [], "master_secrets": []}
    old = mm.draft(PRIMARY)
    del old[FIELD]                                         # 이 항목이 생기기 전에 저장한 초안과 배포 기록
    shaped, errors = model.validate_draft(old, kit.ctx())
    assert errors == [] and shaped[FIELD] == {"databases": [], "master_secrets": []}


@pytest.mark.parametrize("more, text", [
    ({"databases": [SHOP_MYSQL], "master_secrets": []}, "마스터 시크릿을 하나씩"),
    ({"databases": [SHOP_MYSQL, SHOP_MYSQL], "master_secrets": [SHOP_MYSQL_SECRET] * 2}, "두 번"),
    ({"databases": [mm.AMYSQL], "master_secrets": [SHOP_MYSQL_SECRET]}, "두 번"),            # 엔진마다 고른 DB 와 같다
    ({"databases": ["Bad_Name"], "master_secrets": [SHOP_MYSQL_SECRET]}, "식별자"),
    ({"databases": [SHOP_MYSQL], "master_secrets": ["has space"]}, "시크릿 이름"),
    ({"databases": [SHOP_MYSQL], "master_secrets": [f"{kit.ENV}/db/x/action"]}, "마스터 시크릿으로 쓸 수 없습니다"),
    ({"databases": [SHOP_MYSQL], "master_secrets": ["other-env/db/shop-mysql/action"]}, "마스터 시크릿으로 쓸 수 없습니다"),
    ({"databases": [f"db{i}" for i in range(c.MAX_EXTRA_ACTION_TARGETS + 1)],
      "master_secrets": [SHOP_MYSQL_SECRET] * (c.MAX_EXTRA_ACTION_TARGETS + 1)}, "개까지"),
])
def test_more__draft_values_are_checked_before_anything_is_looked_up(more, text):
    _, errors = model.validate_draft(mm.draft(PRIMARY, more_action_dbs=more), kit.ctx())
    assert [e["field"] for e in errors] == [FIELD] and text in errors[0]["message"]


def test_more__only_the_monitoring_mode_takes_extra_databases():
    old_style = kit.draft(more_action_dbs={"databases": [SHOP_MYSQL], "master_secrets": [SHOP_MYSQL_SECRET]})
    _, errors = model.validate_draft(old_style, kit.ctx())
    assert [e["field"] for e in errors] == [FIELD] and "모니터링하는 DB" in errors[0]["message"]


def test_more__shape_errors_are_refused_outright():
    for broken in ({"databases": "shop-mysql", "master_secrets": []}, {"databases": [1], "master_secrets": []},
                   {"databases": [], "master_secrets": [], "extra": []}, ["shop-mysql"]):
        with pytest.raises(model.DraftShapeError):
            model.validate_draft(mm.draft(PRIMARY, **{FIELD: broken}) if isinstance(broken, list)
                                 else {**mm.draft(PRIMARY), FIELD: broken}, kit.ctx())


# ───────────────────────────── 해석 ─────────────────────────────

def test_more__resolved_lists_the_extra_target_after_the_engine_level_databases():
    inputs, errors = resolve()
    assert errors == []
    found = inputs["resolved"]
    assert found["action_targets"] == [
        {"engine": "postgresql", "kind": "aurora_cluster", "id": mm.APG},
        {"engine": "mysql", "kind": "aurora_cluster", "id": mm.AMYSQL},
        {"engine": "mysql", "kind": "rds_instance", "id": SHOP_MYSQL}]
    assert found["extra_action_targets"] == [{"engine": "mysql", "kind": "rds_instance", "id": SHOP_MYSQL,
                                       "host": mm.host(SHOP_MYSQL), "port": 3306,
                                       "master_secret_arn": kit.secret_arn(SHOP_MYSQL_SECRET)}]
    # 엔진 단위 값은 그대로다: 엔진마다 고른 DB 의 엔드포인트와 마스터 시크릿
    assert found["endpoints"] == {"postgresql": kit.endpoint("postgresql"), "mysql": kit.endpoint("mysql")}
    assert set(found["master_secret_arns"]) == {"postgresql", "mysql"}
    assert model.draft_of(inputs)[FIELD] == {"databases": [SHOP_MYSQL], "master_secrets": [SHOP_MYSQL_SECRET]}


def test_more__script_variables_carry_the_two_lists_in_the_same_order():
    more = ((SHOP_MYSQL, SHOP_MYSQL_SECRET), (SHOP_PG17, SHOP_PG17_SECRET))
    inputs, errors = resolve(more)
    assert errors == []
    variables = model.step_variables(inputs, kit.ctx())
    model.assert_variables(variables)
    bootstrap = variables["bootstrap"]
    assert bootstrap["EXTRA_ACTION_TARGETS"] == (f"mysql!rds_instance!{SHOP_MYSQL}!{mm.host(SHOP_MYSQL)}!3306,"
                                                 f"postgresql!rds_instance!{SHOP_PG17}!{mm.host(SHOP_PG17)}!5432")
    assert bootstrap["EXTRA_MASTER_SECRET_ARNS"] == f"{kit.secret_arn(SHOP_MYSQL_SECRET)},{kit.secret_arn(SHOP_PG17_SECRET)}"
    listed = (f"postgresql:aurora_cluster:{mm.APG},mysql:aurora_cluster:{mm.AMYSQL},"
              f"mysql:rds_instance:{SHOP_MYSQL},postgresql:rds_instance:{SHOP_PG17}")
    assert variables["gateway"]["ACTION_TARGETS"] == variables["executor"]["ACTION_TARGETS"] \
        == variables["workflow"]["ACTION_TARGETS"] == listed
    for step in ("gateway", "harness", "executor", "workflow"):
        assert not [name for name in variables[step] if name.startswith("EXTRA_")]
    # 직접 입력한 시크릿 이름은 다음 조회 때 따로 찾는다
    assert SHOP_PG17_SECRET in inputs["resolved"]["typed_secrets"]
    assert model.typed_secret_names(draft(more), {"secrets": []}) == sorted(
        {SHOP_MYSQL_SECRET, SHOP_PG17_SECRET, kit.secret_name("postgresql"), kit.secret_name("mysql")})


def test_more__without_extra_databases_nothing_new_is_passed():
    inputs, errors = model.resolve(mm.draft(PRIMARY), facts(), kit.ctx(), None, [])
    assert errors == [] and inputs["resolved"]["extra_action_targets"] == []
    variables = model.step_variables(inputs, kit.ctx())
    assert not [name for step in variables.values() for name in step if name.startswith("EXTRA_")]


@pytest.mark.parametrize("more, text", [
    ((("no-such-db", SHOP_MYSQL_SECRET),), "찾을 수 없습니다"),
    (((mm.UNMONITORED, SHOP_MYSQL_SECRET),), "모니터링하는 DB 가운데"),             # 모니터링하지 않는 DB
    ((("shop-mysql-r1", SHOP_MYSQL_SECRET),), "모니터링하는 DB 가운데"),             # 읽기 복제본
    ((("shop-pg16", SHOP_PG17_SECRET),), "모니터링하는 DB 가운데"),                  # PostgreSQL 17 미만
    (((mm.MSSQL, SHOP_MYSQL_SECRET),), "찾을 수 없습니다"),                          # SQL Server 는 추가 대상이 아니다
    (((SHOP_MYSQL, "no/such/secret"),), "시크릿을 찾을 수 없습니다"),
])
def test_more__an_extra_database_must_be_a_monitored_database_that_can_take_actions(more, text):
    inputs, errors = resolve(more)
    assert [e["field"] for e in errors] == [FIELD] and text in errors[0]["message"] and more[0][0] in errors[0]["message"]
    assert inputs["resolved"]["extra_action_targets"] == [] and len(inputs["resolved"]["action_targets"]) == 2


def test_more__the_engine_needs_its_own_database_first():
    inputs, errors = resolve(action={"postgresql": mm.APG})          # MySQL 은 "사용 안 함"
    assert [e["field"] for e in errors] == [FIELD] and "먼저 고르세요" in errors[0]["message"]
    assert inputs["resolved"]["extra_action_targets"] == []


def test_more__master_secret_rules_are_those_of_the_engine_level_secret():
    for change, text in (({"kms": "customer"}, "고객 관리형 KMS"), ({"deleted": True}, "삭제가 예약된"),
                         ({"arn": kit.secret_arn("another/name")}, "ARN 을 확인할 수 없습니다")):
        found = facts()
        entry = next(s for s in found["secrets"] if s["name"] == SHOP_MYSQL_SECRET)
        entry.update(change)
        _, errors = resolve(found=found)
        assert [e["field"] for e in errors] == [FIELD] and text in errors[0]["message"], change


def test_more__an_extra_database_in_another_vpc_is_refused():
    found = facts()
    next(db for db in found["databases"]["mysql"] if db["identifier"] == SHOP_MYSQL)["vpc_id"] = "vpc-0ffff0000ffff0000"
    _, errors = resolve(found=found)
    assert "databases" in {e["field"] for e in errors}
    assert any("같은 VPC" in e["message"] for e in errors)


def test_more__account_names_left_on_an_extra_database_cannot_be_reused():
    history = [kit.history_entry()]
    history[0]["retained"]["db_users"] = [{"engine": "mysql", "endpoint": mm.host(SHOP_MYSQL), "identifier": SHOP_MYSQL,
                                           "users": ["example_env_ro", "example_env_act"]}]
    inputs, errors = model.resolve(draft(), facts(), kit.ctx(), None, history)
    assert sorted(e["field"] for e in errors) == ["db_users.action", "db_users.readonly"]
    assert inputs["resolved"]["retained_user_names"] == ["example_env_ro", "example_env_act"]


def test_more__extra_databases_can_change_while_the_stacks_exist():
    """엔진마다 고른 DB 는 스택이 있는 동안 고정이지만, 추가 대상은 더하거나 뺄 수 있다."""
    first, errors = resolve()
    assert errors == []
    stacks = kit.deployed(deployer=kit.deployer_stack(mode="published", prefix=kit.ENV))
    stacks["deployer"]["parameters"]["PrivateSubnetIds"] = f"{mm.SUBNET_A},{mm.SUBNET_B}"
    record = kit.record(stacks=stacks, inputs=copy.deepcopy(first), infra_mode="published", infra_prefix=kit.ENV)
    found = facts(stacks=stacks)
    for more in ((), ((SHOP_MYSQL, SHOP_MYSQL_SECRET), (SHOP_PG17, SHOP_PG17_SECRET)), ((SHOP_PG17, SHOP_PG17_SECRET),)):
        inputs, errors = model.resolve(draft(more), found, kit.ctx(), record, [])
        assert [e for e in errors if e["field"] == FIELD] == [], (more, errors)
        assert [t["id"] for t in inputs["resolved"]["extra_action_targets"]] == [db for db, _ in more]


# ───────────────────────────── 스크립트 변수의 대조 ─────────────────────────────

def _variables(more=((SHOP_MYSQL, SHOP_MYSQL_SECRET),)) -> dict:
    inputs, errors = resolve(more)
    assert errors == []
    return model.step_variables(inputs, kit.ctx())


def test_more__variables_are_refused_when_the_lists_do_not_line_up():
    good = _variables()
    model.assert_variables(good)
    for change in (
        {"EXTRA_MASTER_SECRET_ARNS": MISSING},                                            # 시크릿이 없다
        {"EXTRA_MASTER_SECRET_ARNS": NOT_AN_ARN},
        {"EXTRA_ACTION_TARGETS": good["bootstrap"]["EXTRA_ACTION_TARGETS"].replace(SHOP_MYSQL, "other-db")},
        {"EXTRA_ACTION_TARGETS": good["bootstrap"]["EXTRA_ACTION_TARGETS"].replace("!3306", "!0")},
        {"EXTRA_ACTION_TARGETS": good["bootstrap"]["EXTRA_ACTION_TARGETS"].replace("mysql!", "sqlserver!")},
        {"EXTRA_ACTION_TARGETS": None, "EXTRA_MASTER_SECRET_ARNS": MISSING},               # ACTION_TARGETS 에는 남아 있다
    ):
        broken = copy.deepcopy(good)
        for name, value in change.items():
            if value is None:
                broken["bootstrap"].pop(name)
            else:
                broken["bootstrap"][name] = value
        with pytest.raises(ValueError, match="EXTRA_ACTION_TARGETS"):
            model.assert_variables(broken)


def test_more__an_action_target_listed_twice_is_refused():
    broken = _variables()
    for step in ("gateway", "executor", "workflow"):
        broken[step]["ACTION_TARGETS"] += f",mysql:rds_instance:{SHOP_MYSQL}"
    with pytest.raises(ValueError, match="twice"):
        model.assert_variables(broken)


def test_more__the_contract_names_the_new_variables_for_the_base_stack_only():
    assert {"EXTRA_ACTION_TARGETS", "EXTRA_MASTER_SECRET_ARNS", "EXTRA_RETIRED_TARGETS"} <= set(c.STEP_ENV["bootstrap"])
    for step in ("gateway", "harness", "executor", "workflow"):
        assert not {"EXTRA_ACTION_TARGETS", "EXTRA_MASTER_SECRET_ARNS"} & set(c.STEP_ENV[step])
    assert c.EXTRA_ACTION_ENGINES == ("postgresql", "mysql")
    item = f"mysql!rds_instance!{SHOP_MYSQL}!{mm.host(SHOP_MYSQL)}!3306"
    assert c.EXTRA_ACTION_TARGET_RE.fullmatch(item) and c.VALUE_RE.fullmatch(item)
    assert not c.EXTRA_ACTION_TARGET_RE.fullmatch(item.replace("!", ":"))


# ───────────────────────────── 고정 템플릿 · 배포 스크립트 · 빌드 ─────────────────────────────

import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import test_aideploy_engine_selection as es  # noqa: E402

TWO = ("postgresql", "mysql")
READ = "secretsmanager:GetSecretValue"
EXTRA_JSON = json.dumps([{"engine": "mysql", "kind": "rds_instance", "id": SHOP_MYSQL, "host": mm.host(SHOP_MYSQL),
                          "port": 3306, "master_secret_arn": kit.secret_arn(SHOP_MYSQL_SECRET)}], separators=(",", ":"))


def _statements(resources: dict) -> dict:
    """역할의 인라인 정책 문장을 Sid 로."""
    found = {}
    for item in resources.values():
        if item["Type"] != "AWS::IAM::Role":
            continue
        for policy in item["Properties"].get("Policies") or []:
            for statement in policy["PolicyDocument"]["Statement"]:
                if "Sid" in statement:
                    found[statement["Sid"]] = statement
    return found


def test_more__base_template_adds_the_extra_policy_and_variables_only_with_extra_targets():
    doc = es.template("bootstrap")
    base = {**es.CODE, **es.enable(TWO), **{es.MASTER_PARAMETER[e]: kit.secret_arn(kit.secret_name(e)) for e in TWO}}
    plain = es.cfn.resolved(doc, base)["Resources"]
    assert [p["PolicyName"] for p in plain["BootstrapRole"]["Properties"]["Policies"]] == ["db-bootstrap-secrets"]
    variables = plain["BootstrapFunction"]["Properties"]["Environment"]["Variables"]
    assert not {"ENV_NAME", "EXTRA_TARGETS", "READONLY_USERNAME", "ACTION_USERNAME"} & set(variables)
    assert "ExtraTargets" not in plain["DbAccounts"]["Properties"]

    more = es.cfn.resolved(doc, {**base, "ExtraTargets": EXTRA_JSON,
                                 "ExtraMasterSecretArns": kit.secret_arn(SHOP_MYSQL_SECRET)})["Resources"]
    assert [p["PolicyName"] for p in more["BootstrapRole"]["Properties"]["Policies"]] == [
        "db-bootstrap-secrets", "db-bootstrap-extra-targets"]
    statements = _statements(more)
    assert statements["ReadExtraMasterSecrets"]["Resource"] == {"Ref": "ExtraMasterSecretArns"}
    manage = statements["ManageExtraAccountSecrets"]
    assert manage["Resource"] == {"Fn::Sub": "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}:"
                                             "secret:${EnvName}/db/*"}
    assert set(manage["Action"]) == {READ, *(f"secretsmanager:{name}" for name in (
        "CreateSecret", "PutSecretValue", "DeleteSecret", "TagResource"))}
    variables = more["BootstrapFunction"]["Properties"]["Environment"]["Variables"]
    assert variables["ENV_NAME"] == {"Ref": "EnvName"} and variables["EXTRA_TARGETS"] == {"Ref": "ExtraTargets"}
    assert variables["READONLY_USERNAME"] == {"Ref": "ReadonlyUsername"}
    assert variables["ACTION_USERNAME"] == {"Ref": "ActionUsername"}
    assert more["DbAccounts"]["Properties"]["ExtraTargets"] == {"Ref": "ExtraTargets"}       # 바뀌면 다시 실행된다
    assert es.cfn.references(more) <= set(more) | set(doc["Parameters"])
    # 엔진 단위 시크릿은 추가 대상이 있어도 그대로다
    assert {n for n, r in more.items() if r["Type"] == "AWS::SecretsManager::Secret"} == es.secret_names(TWO)


@pytest.mark.parametrize("key, sid, role", [("gateway", "ExtraReadonlyDbSecrets", "readonly"),
                                            ("executor", "ExtraActionDbSecrets", "action")])
def test_more__later_stacks_read_the_extra_account_secrets_only_when_told(key, sid, role):
    doc = es.template(key)
    base = {name: value for name, value in es.enable(TWO).items() if name in doc["Parameters"]}
    assert sid not in _statements(es.cfn.resolved(doc, base)["Resources"])
    assert doc["Parameters"]["ExtraAccountSecrets"]["Default"] == "false"
    statement = _statements(es.cfn.resolved(doc, {**base, "ExtraAccountSecrets": "true"})["Resources"])[sid]
    assert statement["Action"] == READ
    assert statement["Resource"] == {"Fn::Sub": "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}:"
                                                f"secret:${{EnvName}}/db/*/{role}-??????"}


def test_more__deploy_scripts_pass_the_extra_targets_every_time():
    listed = f"postgresql:aurora_cluster:{mm.APG},mysql:aurora_cluster:{mm.AMYSQL}"
    for targets, wanted in ((listed, "false"), (listed + f",mysql:rds_instance:{SHOP_MYSQL}", "true"), ("", "false")):
        done = es.bash("extra_account_secrets", {"ACTION_TARGETS": targets})
        assert (done.returncode, done.stdout.strip()) == (0, wanted), done.stderr
    for key in ("gateway", "executor"):
        assert '"ExtraAccountSecrets=$(extra_account_secrets)"' in (es.AGENT / key / "deploy.sh").read_text(encoding="utf-8")
    # 조치 실행기는 모니터링 대상 방식의 배포에서만 이 파라미터를 넘긴다: 그 밖의 배포는 명령이 예전과 같다
    #   (ai-agent/tests/test_executor_activity_policy_bundle.py 가 그 명령을 그대로 본다)
    executor = (es.AGENT / "executor" / "deploy.sh").read_text(encoding="utf-8")
    assert 'if [[ "${TARGET_SOURCE:-prefix}" == "monitoring" ]]; then\n  PARAMETERS+=("ExtraAccountSecrets=$(extra_account_secrets)")\nfi' in executor
    text = (es.AGENT / "bootstrap" / "deploy.sh").read_text(encoding="utf-8")
    # 넘기지 않으면 CloudFormation 은 스택의 이전 값을 쓴다: 추가 대상을 모두 뺀 배포도 "없음" 을 넘겨야 한다
    assert '"ExtraTargets=${EXTRA_TARGETS_JSON}" "ExtraMasterSecretArns=${EXTRA_MASTER_SECRET_ARNS:-}"' in text
    assert '"ExtraRetiredTargets=${EXTRA_RETIRED_TARGETS:-}"' in text


def test_more__builds_point_each_extra_target_at_its_own_account_secret(monkeypatch):
    build = es.load_build(monkeypatch, "gateway", TWO)
    outputs = {"PgReadonlySecretArn": kit.secret_arn(f"{kit.ENV}/postgresql/readonly"),
               "MysqlReadonlySecretArn": kit.secret_arn(f"{kit.ENV}/mysql/readonly"),
               "MysqlActionSecretArn": kit.secret_arn(f"{kit.ENV}/mysql/action")}
    items = build.action_targets(f"postgresql:aurora_cluster:{mm.APG},mysql:aurora_cluster:{mm.AMYSQL},"
                                 f"mysql:rds_instance:{SHOP_MYSQL},postgresql:rds_instance:{SHOP_PG17}")
    head = outputs["MysqlReadonlySecretArn"].split(":secret:")[0]
    assert build.account_secrets(items, outputs, "Readonly") == {
        mm.APG: outputs["PgReadonlySecretArn"], mm.AMYSQL: outputs["MysqlReadonlySecretArn"],
        SHOP_MYSQL: f"{head}:secret:{kit.ENV}/db/{SHOP_MYSQL}/readonly",
        SHOP_PG17: f"{head}:secret:{kit.ENV}/db/{SHOP_PG17}/readonly"}
    # 기반 스택이 켜지 않은 엔진(여기서는 PostgreSQL 의 조치 계정 출력이 없다)의 대상은 넣지 않는다
    assert build.account_secrets(items, outputs, "Action") == {
        mm.AMYSQL: outputs["MysqlActionSecretArn"], SHOP_MYSQL: f"{head}:secret:{kit.ENV}/db/{SHOP_MYSQL}/action"}
    assert build.account_secrets([], outputs, "Readonly") == {}


class _TargetSession:
    """기반 스택의 출력과, 식별자로 조회하는 RDS."""

    def __init__(self, outputs):
        self.outputs = outputs

    def client(self, name):
        if name == "cloudformation":
            return SimpleNamespace(describe_stacks=lambda StackName: {"Stacks": [{"Outputs": [
                {"OutputKey": key, "OutputValue": value} for key, value in self.outputs.items()]}]})
        if name == "rds":
            return SimpleNamespace(
                describe_db_clusters=lambda DBClusterIdentifier: {"DBClusters": [
                    {"Endpoint": mm.host(DBClusterIdentifier), "DBClusterMembers": []}]},
                describe_db_instances=lambda DBInstanceIdentifier: {"DBInstances": [
                    {"DBInstanceIdentifier": DBInstanceIdentifier, "DbiResourceId": "db-EXAMPLE",
                     "Endpoint": {"Address": mm.host(DBInstanceIdentifier)}}]})
        raise AssertionError(name)


def test_more__executor_config_has_every_action_target_with_its_secret(monkeypatch, tmp_path):
    import boto3
    import yaml

    build = es.load_build(monkeypatch, "executor", TWO)
    outputs = {"ArtifactsBucket": "example-bucket", "PgActionSecretArn": kit.secret_arn(f"{kit.ENV}/postgresql/action"),
               "MysqlActionSecretArn": kit.secret_arn(f"{kit.ENV}/mysql/action")}
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: _TargetSession(outputs))
    monkeypatch.setenv("TARGET_SOURCE", "monitoring")
    monkeypatch.setenv("ACTION_TARGETS", f"postgresql:aurora_cluster:{mm.APG},mysql:aurora_cluster:{mm.AMYSQL},"
                                         f"mysql:rds_instance:{SHOP_MYSQL}")
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(build, "PKG_DIR", tmp_path)
    build.render_config()
    written = yaml.safe_load((tmp_path / "config" / "db_config.yaml").read_text(encoding="utf-8"))["targets"]
    head = outputs["MysqlActionSecretArn"].split(":secret:")[0]
    assert {name: row["action"]["secret_arn"] for name, row in written.items()} == {
        mm.APG: outputs["PgActionSecretArn"], mm.AMYSQL: outputs["MysqlActionSecretArn"],
        SHOP_MYSQL: f"{head}:secret:{kit.ENV}/db/{SHOP_MYSQL}/action"}
    assert written[SHOP_MYSQL]["endpoints"] == [mm.host(SHOP_MYSQL)] and written[SHOP_MYSQL]["kind"] == "rds_instance"


# ───────────────────────────── 미리 보기 · 사전 확인 · 제거 ─────────────────────────────

from aideploy import plan  # noqa: E402


def _built(more=((SHOP_MYSQL, SHOP_MYSQL_SECRET),)):
    inputs, errors = resolve(more)
    assert errors == []
    found = facts()
    return inputs, found, plan.build_plan(inputs, found, kit.ctx(), None)


def test_more__preview_lists_the_extra_database_with_the_same_accounts_and_grants():
    inputs, found, built = _built()
    rows = {row["identifier"]: row for row in built["databases"]}
    assert list(rows) == [mm.APG, mm.AMYSQL, SHOP_MYSQL]
    assert rows[SHOP_MYSQL]["extra"] is True and "extra" not in rows[mm.AMYSQL]
    assert rows[SHOP_MYSQL]["grants"] == rows[mm.AMYSQL]["grants"] and rows[SHOP_MYSQL]["accounts"] == rows[mm.AMYSQL]["accounts"]
    assert built["master_secrets"][-1] == {"engine": "mysql", "name": SHOP_MYSQL_SECRET, "typed": False,
                                           "identifier": SHOP_MYSQL}
    base = next(row for row in built["stacks"] if row["key"] == "bootstrap")
    assert any("추가로 고른 DB 의 에이전트 계정 시크릿 2개" in line for line in base["creates"])
    assert any("같은 엔진의 DB 1개" in note and f"{kit.ENV}/db/" in note for note in built["notes"])
    # 시크릿은 미리 보기에 이름으로만 나온다
    shown = built["parameters"]["bootstrap"]
    assert shown["EXTRA_MASTER_SECRET_ARNS"] == SHOP_MYSQL_SECRET and "secretsmanager" not in json.dumps(shown)
    request = mm.request_for(inputs, found, kit.ctx())
    assert f"mysql!rds_instance!{SHOP_MYSQL}!{mm.host(SHOP_MYSQL)}!3306" in json.dumps(request)


def test_more__preview_without_extra_databases_is_unchanged():
    inputs, errors = model.resolve(mm.draft(PRIMARY), facts(), kit.ctx(), None, [])
    built = plan.build_plan(inputs, facts(), kit.ctx(), None)
    assert not any("extra" in row for row in built["databases"]) and len(built["master_secrets"]) == 2
    assert not any("추가로 고른" in line for row in built["stacks"] for line in row["creates"])
    assert not any("같은 엔진의 DB" in note for note in built["notes"])


def test_more__preflight_looks_at_the_extra_database_too():
    inputs, found, _ = _built()
    checks = mm.checks(inputs, found, kit.ctx())
    assert checks["P08"]["severity"] == "ok" and "고른 DB 3개" in checks["P08"]["detail"]
    assert checks["P10"]["severity"] == "ok" and "고른 DB 3개" in checks["P10"]["detail"]
    assert checks["P11"]["severity"] in ("ok", "info")

    # 보안 그룹이 Lambda 서브넷을 받지 않는 추가 대상: 배포를 막는다 (콘솔은 규칙을 추가하지 않는다)
    closed = facts()
    closed["security_groups"]["sg-0ccc0ccc0ccc0ccc0"] = {"ingress": []}
    next(db for db in closed["databases"]["mysql"] if db["identifier"] == SHOP_MYSQL)["security_group_ids"] = [
        "sg-0ccc0ccc0ccc0ccc0"]
    blocked = mm.checks(inputs, closed, kit.ctx())["P10"]
    assert blocked["severity"] == "error" and "sg-0ccc0ccc0ccc0ccc0" in blocked["detail"]

    # 상태가 available 이 아닌 추가 대상, 고객 관리형 키로 암호화한 마스터 시크릿
    for change, check, text in ((("databases", {"status": "modifying"}), "P08", "available 이 아닙니다"),
                                (("secrets", {"kms": "customer"}), "P11", "고객 관리 KMS")):
        broken = facts()
        if change[0] == "databases":
            next(db for db in broken["databases"]["mysql"] if db["identifier"] == SHOP_MYSQL).update(change[1])
        else:
            next(row for row in broken["secrets"] if row["name"] == SHOP_MYSQL_SECRET).update(change[1])
        result = mm.checks(inputs, broken, kit.ctx())[check]
        assert result["severity"] == "error" and text in result["detail"] and result["field"] == FIELD, change


def test_more__typed_master_secret_of_an_extra_database_is_pointed_out():
    inputs, errors = resolve(((SHOP_PG17, SHOP_PG17_SECRET),))
    assert errors == []
    check = mm.checks(inputs, facts(), kit.ctx())["P11"]
    assert check["severity"] == "warning" and SHOP_PG17_SECRET in check["detail"]


def test_more__a_master_secret_chosen_for_two_databases_is_pointed_out():
    """후보 목록에는 같은 엔진의 다른 DB 것이 함께 나온다. 실환경에서 이 실수는 부트스트랩의 접속 거부로 끝났다."""
    engine_level = mm.draft(PRIMARY)["master_secrets"]["mysql"]
    inputs, errors = resolve(((SHOP_MYSQL, engine_level),))
    assert errors == []
    check = mm.checks(inputs, facts(), kit.ctx())["P11"]
    assert check["severity"] == "warning"
    assert f"{SHOP_MYSQL}: 마스터 시크릿 {engine_level} 은(는) {mm.AMYSQL} 에도 골랐습니다" in check["detail"]
    # 두 추가 DB 가 같은 시크릿을 쓸 때도 알린다. 저마다 다른 시크릿이면 이 경고는 없다
    inputs, errors = resolve(((SHOP_MYSQL, SHOP_MYSQL_SECRET), (SHOP_PG17, SHOP_MYSQL_SECRET)))
    detail = mm.checks(inputs, facts(), kit.ctx())["P11"]["detail"]
    assert f"{SHOP_PG17}: 마스터 시크릿 {SHOP_MYSQL_SECRET} 은(는) {SHOP_MYSQL} 에도 골랐습니다" in detail
    inputs, errors = resolve()
    assert "에도 골랐습니다" not in mm.checks(inputs, facts(), kit.ctx())["P11"]["detail"]


def _deployed_record(more=((SHOP_MYSQL, SHOP_MYSQL_SECRET),), retired=""):
    inputs, errors = resolve(more)
    assert errors == []
    stacks = kit.deployed(deployer=kit.deployer_stack(mode="published", prefix=kit.ENV))
    # 끝까지 성공한 배포: 기반 스택의 파라미터에 추가 대상이 있고, 계정 생성 리소스의 결과가 출력값에 있다
    stacks["bootstrap"]["parameters"].update(
        ExtraTargets=json.dumps([{"engine": t["engine"], "id": t["id"], "host": t["host"], "port": t["port"],
                                  "master_secret_arn": t["master_secret_arn"]}
                                 for t in inputs["resolved"]["extra_action_targets"]], separators=(",", ":")),
        ExtraRetiredTargets=retired)
    stacks["bootstrap"]["outputs"]["BootstrapResult"] = "ok=postgresql,mysql extra=" + ",".join(db for db, _ in more)
    record = kit.record(stacks=stacks, inputs=model.draft_of(inputs), infra_mode="published", infra_prefix=kit.ENV,
                        started=["deployer", "bootstrap"],
                        extra_action_dbs=plan.merged_extra_rows(None, plan.extra_rows(inputs["resolved"])))
    return facts(stacks=stacks), record


def test_more__record_rows_accumulate_and_ignore_malformed_entries():
    first = plan.extra_rows({"extra_action_targets": [{"engine": "mysql", "kind": "rds_instance", "id": SHOP_MYSQL,
                                               "host": mm.host(SHOP_MYSQL), "port": 3306, "master_secret_arn": PLACEHOLDER_REF}]})
    assert first == [{"engine": "mysql", "identifier": SHOP_MYSQL, "endpoint": mm.host(SHOP_MYSQL)}]
    second = [{"engine": "postgresql", "identifier": SHOP_PG17, "endpoint": mm.host(SHOP_PG17)}]
    merged = plan.merged_extra_rows(first, second)                 # 목록에서 뺀 DB 도 남는다 (계정이 그 DB 에 남아 있다)
    assert [row["identifier"] for row in merged] == [SHOP_MYSQL, SHOP_PG17]
    assert plan.merged_extra_rows([{"engine": "sqlserver", "identifier": "x"}, "junk", {"identifier": 3}], []) == []
    assert plan.extra_rows(None) == [] and plan.merged_extra_rows(None, []) == []
    assert plan.extra_databases({"more_action_dbs": {"databases": [SHOP_MYSQL, 3, "Bad Name"]}}) == [SHOP_MYSQL]
    assert plan.extra_databases({}) == [] and plan.extra_databases(None) == []


def test_more__removal_counts_the_secrets_the_lambda_made_and_names_the_accounts_left_behind():
    found, record = _deployed_record()
    built = plan.build_removal_plan(found, kit.ctx(), record)
    assert any("에이전트 계정 시크릿 6개" in line for line in built["deletes"])       # 엔진 단위 4개 + 추가 대상 2개
    rows = built["retained"]["db_users"]
    assert {"engine": "mysql", "endpoint": mm.host(SHOP_MYSQL), "identifier": SHOP_MYSQL,
            "users": ["example_env_ro", "example_env_act"]} in rows
    assert len(rows) == 3
    # 기록만 보고 아는 것 (스택이 이미 없을 때): 추가 대상에 남긴 계정도 다음 배포가 그 이름을 쓰지 못하게 한다
    left = plan.leftovers(record)["db_users"]
    assert [row.get("identifier") for row in left] == [mm.APG, mm.AMYSQL, SHOP_MYSQL]
    inputs, errors = model.resolve(draft(), facts(), kit.ctx(), None, [{"retained": {"db_users": left}}])
    assert sorted(e["field"] for e in errors) == ["db_users.action", "db_users.readonly"]


# ───────────────────────────── 목록에서 뺀 추가 대상: 계정 시크릿은 스택을 지울 때까지 남는다 ─────────────────────────────
# 뺄 때 시크릿을 지우면 두 가지가 깨진다: 같은 DB 를 다시 더할 때 DB 에 남은 계정의 비밀번호와 새 시크릿이 달라
# 부트스트랩이 실패하고, 마지막 추가 대상을 뺀 배포에서는 지우는 권한이 Lambda 를 부르기 전에 역할에서 빠진다.

def test_more__a_database_that_left_the_list_is_passed_on_so_that_its_secrets_go_with_the_stack():
    found, record = _deployed_record()
    # 뺐다: 조치 대상에서 빠지고, 식별자만 기반 스택으로 간다
    inputs, errors = model.resolve(draft(()), found, kit.ctx(), record, [])
    assert errors == [] and inputs["resolved"]["retired_extra_targets"] == [SHOP_MYSQL]
    variables = model.step_variables(inputs, kit.ctx())
    model.assert_variables(variables)
    assert variables["bootstrap"]["EXTRA_RETIRED_TARGETS"] == SHOP_MYSQL
    assert "EXTRA_ACTION_TARGETS" not in variables["bootstrap"] and "EXTRA_MASTER_SECRET_ARNS" not in variables["bootstrap"]
    assert SHOP_MYSQL not in variables["gateway"]["ACTION_TARGETS"] and SHOP_MYSQL not in variables["executor"]["ACTION_TARGETS"]
    # 다른 DB 를 더했다: 뺀 DB 는 그대로 넘어가고 새 DB 는 추가 대상이다
    inputs, errors = model.resolve(draft(((SHOP_PG17, SHOP_PG17_SECRET),)), found, kit.ctx(), record, [])
    assert errors == [] and inputs["resolved"]["retired_extra_targets"] == [SHOP_MYSQL]
    assert [t["id"] for t in inputs["resolved"]["extra_action_targets"]] == [SHOP_PG17]
    model.assert_variables(model.step_variables(inputs, kit.ctx()))
    # 다시 더했다: 더는 "뺀 DB" 가 아니다 (남아 있던 시크릿을 그대로 쓴다)
    inputs, errors = model.resolve(draft(), found, kit.ctx(), record, [])
    assert errors == [] and inputs["resolved"]["retired_extra_targets"] == []
    assert "EXTRA_RETIRED_TARGETS" not in model.step_variables(inputs, kit.ctx())["bootstrap"]


def test_more__nothing_is_passed_on_without_the_base_stack_or_without_a_record():
    found, record = _deployed_record()
    assert model.resolve(draft(()), facts(), kit.ctx(), record, [])[0]["resolved"]["retired_extra_targets"] == []   # 스택이 없다
    assert model.resolve(draft(()), found, kit.ctx(), None, [])[0]["resolved"]["retired_extra_targets"] == []
    # 기록의 모양을 믿지 않는다
    record["extra_action_dbs"] = [{"identifier": "Bad Name"}, "junk", {"identifier": SHOP_MYSQL}, {"identifier": SHOP_MYSQL}, 3]
    assert model.recorded_extra_ids(record) == [SHOP_MYSQL]
    assert model.recorded_extra_ids(None) == [] and model.recorded_extra_ids({"extra_action_dbs": "x"}) == []


def test_more__the_passed_on_list_is_checked_like_every_other_variable():
    good = _variables()
    for value in ("Bad Name", f"{SHOP_PG17},{SHOP_PG17}", SHOP_MYSQL, "shop-pg17;rm"):       # 모양, 두 번, 지금의 추가 대상과 겹침
        broken = copy.deepcopy(good)
        broken["bootstrap"]["EXTRA_RETIRED_TARGETS"] = value
        with pytest.raises(ValueError):
            model.assert_variables(broken)
    fine = copy.deepcopy(good)
    fine["bootstrap"]["EXTRA_RETIRED_TARGETS"] = f"{SHOP_PG17},other-db"
    model.assert_variables(fine)


def test_more__base_template_keeps_the_cleanup_right_for_databases_that_left_the_list():
    doc = es.template("bootstrap")
    base = {**es.CODE, **es.enable(TWO), **{es.MASTER_PARAMETER[e]: kit.secret_arn(kit.secret_name(e)) for e in TWO}}
    only = es.cfn.resolved(doc, {**base, "ExtraRetiredTargets": SHOP_MYSQL})["Resources"]
    assert [p["PolicyName"] for p in only["BootstrapRole"]["Properties"]["Policies"]] == [
        "db-bootstrap-secrets", "db-bootstrap-extra-targets"]
    statements = _statements(only)
    # 지금 추가 대상이 없으면 마스터 시크릿을 읽는 문장은 없다 (빈 Resource 는 정책이 되지 못한다). 지우는 권한은 남는다
    assert "ReadExtraMasterSecrets" not in statements
    assert "secretsmanager:DeleteSecret" in statements["ManageExtraAccountSecrets"]["Action"]
    variables = only["BootstrapFunction"]["Properties"]["Environment"]["Variables"]
    assert variables["ENV_NAME"] == {"Ref": "EnvName"}                    # 지울 시크릿의 이름을 만든다
    assert not {"EXTRA_TARGETS", "READONLY_USERNAME", "ACTION_USERNAME"} & set(variables)
    properties = only["DbAccounts"]["Properties"]
    assert properties["ExtraRetiredTargets"] == {"Ref": "ExtraRetiredTargets"} and "ExtraTargets" not in properties
    both = es.cfn.resolved(doc, {**base, "ExtraTargets": EXTRA_JSON, "ExtraMasterSecretArns": kit.secret_arn(SHOP_MYSQL_SECRET),
                                 "ExtraRetiredTargets": SHOP_PG17})["Resources"]
    assert {"ReadExtraMasterSecrets", "ManageExtraAccountSecrets"} <= set(_statements(both))
    assert both["DbAccounts"]["Properties"]["ExtraRetiredTargets"] == {"Ref": "ExtraRetiredTargets"}
    # 파라미터는 식별자 목록만 받는다
    import re
    pattern = re.compile(doc["Parameters"]["ExtraRetiredTargets"]["AllowedPattern"])
    assert doc["Parameters"]["ExtraRetiredTargets"]["Default"] == ""
    for value, ok in (("", True), (SHOP_MYSQL, True), (f"{SHOP_MYSQL},{SHOP_PG17}", True), ("a,", False), ("a b", False),
                      ("../x", False), (f"{SHOP_MYSQL};x", False)):
        assert bool(pattern.fullmatch(value)) is ok, value


def test_more__preview_says_what_happens_to_a_database_that_left_the_list():
    found, record = _deployed_record()
    inputs, errors = model.resolve(draft(()), found, kit.ctx(), record, [])
    assert errors == []
    built = plan.build_plan(inputs, found, kit.ctx(), record)
    note = next(note for note in built["notes"] if "목록에서 뺀 DB" in note)
    assert SHOP_MYSQL in note and "진단만" in note and "AI 스택을 제거할 때 지웁니다" in note
    assert built["parameters"]["bootstrap"]["EXTRA_RETIRED_TARGETS"] == SHOP_MYSQL
    assert not any("같은 엔진의 DB" in note for note in built["notes"])
    assert not any(row.get("extra") for row in built["databases"])


def test_more__removal_counts_the_secrets_of_databases_that_left_the_list_too():
    found, record = _deployed_record()
    # 지금은 shop-pg17 만 추가 대상이고, shop-mysql 은 전에 추가 대상이었다
    now, errors = resolve(((SHOP_PG17, SHOP_PG17_SECRET),))
    assert errors == []
    record["inputs"] = model.draft_of(now)
    record["extra_action_dbs"] = plan.merged_extra_rows(record["extra_action_dbs"], plan.extra_rows(now["resolved"]))
    # 그 배포가 끝난 뒤의 기반 스택: 지금의 추가 대상은 shop-pg17, 전에 추가 대상이었던 것은 shop-mysql
    found, _ = _deployed_record(((SHOP_PG17, SHOP_PG17_SECRET),), retired=SHOP_MYSQL)
    built = plan.build_removal_plan(found, kit.ctx(), record)
    assert any("에이전트 계정 시크릿 8개" in line for line in built["deletes"])       # 엔진 단위 4개 + 추가 대상 둘 × 2개
    assert not any("끝까지 성공하지 못한 배포가 남긴" in line for line in built["deletes"])
    left = {row.get("identifier") for row in built["retained"]["db_users"]}
    assert {SHOP_MYSQL, SHOP_PG17} <= left                                          # 두 DB 모두 계정이 남는다


# ───────────────────────────── 검토에서 나온 것 (2026-12-04) ─────────────────────────────

def test_more__removal_names_the_secrets_the_stack_cannot_know_about():
    """끝까지 성공하지 못한 배포가 만든 계정 시크릿은 스택이 모른다: 스택이 지우는 수에는 넣지 않고, 제거 작업이 직접
    지운다고 이름을 알린다 (남는 것에는 적지 않는다)."""
    found, record = _deployed_record()
    # 그 뒤에 shop-pg17 을 더한 배포가 실패해 되돌려졌다: 기록에는 있고 (배포를 시작할 때 적는다) 스택에는 없다
    record["extra_action_dbs"] = plan.merged_extra_rows(record["extra_action_dbs"],
                                                        [{"engine": "postgresql", "identifier": SHOP_PG17,
                                                          "endpoint": mm.host(SHOP_PG17)}])
    built = plan.build_removal_plan(found, kit.ctx(), record)
    assert any("에이전트 계정 시크릿 6개" in line for line in built["deletes"])       # 스택이 아는 것만: 4 + shop-mysql 의 2
    note = next(line for line in built["deletes"] if "끝까지 성공하지 못한 배포가 남긴" in line)
    assert f"{kit.ENV}/db/{SHOP_PG17}/readonly" in note and f"{kit.ENV}/db/{SHOP_PG17}/action" in note
    assert SHOP_MYSQL not in note and "남아 있으면 복구 기간 없이 삭제" in note
    assert not any("시크릿" in text for text in built["retained"]["notes"])            # 남는 것이 아니다
    # 계정 생성 리소스가 아예 없는 스택 (첫 배포가 실패해 되돌려졌다): 추가 대상의 시크릿은 하나도 지우지 못한다
    del found["stacks"]["bootstrap"]["outputs"]["BootstrapResult"]
    assert plan.stack_extra_ids(found) is None
    built = plan.build_removal_plan(found, kit.ctx(), record)
    assert any("에이전트 계정 시크릿 4개" in line for line in built["deletes"])
    note = next(line for line in built["deletes"] if "끝까지 성공하지 못한 배포가 남긴" in line)
    assert f"{kit.ENV}/db/{SHOP_MYSQL}/action" in note and f"{kit.ENV}/db/{SHOP_PG17}/action" in note
    # 스택의 파라미터를 믿지 않는다
    found["stacks"]["bootstrap"]["outputs"]["BootstrapResult"] = "ok"
    found["stacks"]["bootstrap"]["parameters"].update(ExtraTargets="not json", ExtraRetiredTargets="Bad Name,shop-ok,../x")
    assert plan.stack_extra_ids(found) == ["shop-ok"]


def test_more__accounts_left_on_extra_databases_reach_the_history_of_a_finished_removal():
    """제거 작업의 결과에는 엔진마다 고른 DB 의 계정만 있다. 더 고른 DB 의 줄을 더해야 다음 배포가 그 이름을 쓰지 못한다."""
    from aideploy import store
    found, record = _deployed_record()
    rows = plan.extra_account_rows(record)
    assert rows == [{"engine": "mysql", "endpoint": mm.host(SHOP_MYSQL), "identifier": SHOP_MYSQL,
                     "users": ["example_env_ro", "example_env_act"]}]
    assert plan.extra_account_rows(None) == [] and plan.extra_account_rows({"extra_action_dbs": "x"}) == []
    # app._job_exit 가 하는 합치기 그대로: 제거 작업의 결과(엔진 단위 줄만) + 기록의 추가 대상 줄
    result = {"buckets": ["b"], "db_users": [{"engine": "mysql", "endpoint": mm.host(mm.AMYSQL), "users": ["example_env_ro"]}]}
    kept = store.merge_retained(store.merge_retained(record.get("retained"), {"db_users": rows}), result, ())
    assert rows[0] in kept["db_users"] and result["db_users"][0] in kept["db_users"] and kept["buckets"] == ["b"]
    # 다음 배포: 같은 계정 이름으로 그 DB 를 다시 더하면 마법사가 막는다 (부트스트랩까지 가서 실패하지 않는다)
    inputs, errors = model.resolve(draft(), facts(), kit.ctx(), None, [{"retained": kept}])
    assert sorted(e["field"] for e in errors) == ["db_users.action", "db_users.readonly"]
    # 이름을 바꾸면 통과한다
    renamed = draft(db_users={"readonly": "next_ro", "action": "next_act"})
    assert model.resolve(renamed, facts(), kit.ctx(), None, [{"retained": kept}])[1] == []


def test_more__digest_follows_the_engine_level_database_when_an_extra_shares_its_engine():
    inputs, found, built = _built()
    before = plan.plan_digest(built, found)
    seen = plan._digest_facts(built, found)["databases"]
    assert set(seen) == {"postgresql", "mysql", f"mysql:{SHOP_MYSQL}"}
    assert seen["mysql"]["identifier"] == mm.AMYSQL and seen[f"mysql:{SHOP_MYSQL}"]["identifier"] == SHOP_MYSQL
    changed = copy.deepcopy(found)
    for db in changed["databases"]["mysql"]:
        if db["identifier"] == mm.AMYSQL:
            db["security_group_ids"] = ["sg-0changed0changed0"]
    assert plan._digest_facts(built, changed)["databases"]["mysql"] != seen["mysql"]
    assert plan.plan_digest(built, changed) != before          # 미리보기 뒤에 바뀌면 배포가 "계획이 바뀌었습니다" 로 멈춘다


def test_more__preview_does_not_send_database_addresses():
    inputs, found, built = _built()
    shown = built["parameters"]["bootstrap"]["EXTRA_ACTION_TARGETS"]
    assert shown == f"mysql!rds_instance!{SHOP_MYSQL}!<host>!3306"
    assert mm.host(SHOP_MYSQL) not in json.dumps(built, ensure_ascii=False)
    # 스크립트로 가는 값에는 주소가 있다 (미리보기에서만 가린다)
    assert mm.host(SHOP_MYSQL) in model.step_variables(inputs, kit.ctx())["bootstrap"]["EXTRA_ACTION_TARGETS"]
