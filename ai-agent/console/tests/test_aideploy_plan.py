"""
AI 스택 배포(aideploy)의 미리 보기 계획·지문·작업 요청 plan.py 시험. AWS 호출 없음.

계획이 말하는 "만들어지는 것" 은 고정된 템플릿 다섯 개와 부트스트랩 Lambda 소스를 읽어서 대조한다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_plan.py
"""

import collections
import copy
import json
import re
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import model_kit as kit  # noqa: E402
from aideploy import contract as c  # noqa: E402
from aideploy import model, plan  # noqa: E402

ENV, PREFIX = kit.ENV, kit.PREFIX
NEVER = {"MODEL_ID", "INFERENCE_PROFILE_MODEL_NAME", "WORKSHOP_GRADE", "MASTER_PASSWORD_SECRET_NAME"}


def prepared(draft=None, facts=None, ctx=None, record=None, history=None):
    """→ (inputs, facts, ctx, plan). 오류 없이 풀리는 입력만 쓴다."""
    facts = kit.facts() if facts is None else facts
    ctx = kit.ctx() if ctx is None else ctx
    inputs, errors = model.resolve(kit.draft() if draft is None else draft, facts, ctx, record, history or [])
    assert errors == [], errors
    return inputs, facts, ctx, plan.build_plan(inputs, facts, ctx, record)


def first_record() -> dict:
    """첫 배포를 시작할 때 서버(app.post_deploy)가 만드는 기록에서 요청이 읽는 부분: 배포 id 는 기록을 만드는 쪽이 정한다."""
    return {"deployment_id": kit.DEPLOYMENT_ID, "stack_ids": {key: None for key in c.MANAGED_KEYS}, "started": [],
            "tokens": [kit.REQUEST_ID]}


def request_for(draft=None, facts=None, ctx=None, record=None, **over):
    """계획은 지금의 기록(첫 배포면 None)으로 만들고, 요청은 이 작업과 함께 쓰일 기록으로 만든다."""
    inputs, facts, ctx, built = prepared(draft, facts, ctx, record)
    args = {"request_id": kit.REQUEST_ID, "requested_by": kit.BY, "now": kit.NOW, **over}
    starting = first_record() if record is None else record
    return plan.build_request(built, inputs, facts, ctx, starting, **args), built, inputs, facts, ctx


def local_setup():
    ctx = kit.ctx("local")
    facts = kit.facts()
    facts["identity"].update(role_name="WorkstationAdmin",
                             arn=f"{kit.ARN}:sts::{kit.ACCOUNT}:assumed-role/WorkstationAdmin/session")
    return kit.draft(approval={"iam_role_names": ["WorkstationAdmin"]}), facts, ctx


# ───────────────────────────── 계획의 내용 ─────────────────────────────

def test_plan__lists_every_stack_with_what_it_creates():
    _, _, _, built = prepared()
    assert built["action"] == "deploy" and built["operation"] == "create" and built["confirm_text"] == ENV
    assert built["env_name"] == ENV and built["infra_prefix"] == PREFIX and built["infra_mode"] == "existing"
    assert [row["key"] for row in built["stacks"]] == list(c.MANAGED_KEYS)
    assert [row["name"] for row in built["stacks"]] == [c.stack_name(ENV, key) for key in c.MANAGED_KEYS]
    assert all(row["operation"] == "create" and row["status"] is None and row["creates"] for row in built["stacks"])
    assert built["stacks"][0]["creates"] == ["CloudFormation 전용 IAM 역할 1개"]
    bootstrap = built["stacks"][1]["creates"]
    assert "S3 버킷 1개 (삭제 시 보존)" in bootstrap and "DB 계정 생성 (아래)" in bootstrap
    assert any(line.startswith("Secrets Manager 시크릿 5개") for line in bootstrap)
    assert built["model"] == "고정 템플릿의 기본 모델" and built["harness_name"] == "example_env"
    assert built["retained_on_removal"] == ["S3 버킷 (조사 리포트·코드)", "DB 계정 example_env_ro, example_env_act"]


def test_plan__stack_resource_table_equals_the_frozen_templates():
    """미리 보기가 말하는 리소스 종류와 개수는 고정 템플릿 다섯 개를 세어 본 것과 같다.
    서비스 조사 도구 스택(선택)은 test_plan__optional_stack_resource_table_equals_its_template 이 따로 센다."""
    assert set(plan.STACK_RESOURCES) == {*c.STACK_KEYS, c.APPSIGNALS_KEY} == set(kit.TEMPLATES)
    kinds = set()
    for key in c.STACK_KEYS:
        resources = kit.frozen_template(key)["Resources"]
        counted = dict(collections.Counter(resource["Type"] for resource in resources.values()))
        assert plan.STACK_RESOURCES[key] == counted, key
        kinds |= set(counted)
    optional_only = set(plan.STACK_RESOURCES[c.APPSIGNALS_KEY]) - kinds          # 도구 스택에만 있는 종류
    assert optional_only == {"AWS::BedrockAgentCore::Runtime", "AWS::IAM::RolePolicy"}
    labelled = (set(plan.RESOURCE_LABELS) | {"Custom::DbAgentAccounts"}) - optional_only
    assert kinds == labelled and len([k for k in kinds if k.startswith("AWS::")]) == 18      # KMS 키, VPC 엔드포인트가 더해졌다
    # 삭제해도 남는다고 적은 것은 템플릿에서 Retain 인 그 버킷 하나다
    retained = [name for key in c.STACK_KEYS for name, resource in kit.frozen_template(key)["Resources"].items()
                if resource.get("DeletionPolicy") == "Retain"]
    assert retained == ["ArtifactsBucket"]
    assert plan.RESOURCE_NOTES[("bootstrap", "AWS::S3::Bucket")] == " (삭제 시 보존)"


def test_plan__creates_lines_follow_the_table():
    _, _, _, built = prepared(kit.draft(notify_email="ops@example.com"))
    for row in built["stacks"][1:]:
        table = plan.STACK_RESOURCES[row["key"]]
        assert len(row["creates"]) == len(table)
        for kind, count in table.items():
            if kind != "Custom::DbAgentAccounts":
                assert any(line.startswith(f"{plan.RESOURCE_LABELS[kind]} {count}개") for line in row["creates"]), kind
    _, _, _, without = prepared()
    workflow = without["stacks"][-1]["creates"]            # 이메일이 없으면 구독은 만들어지지 않는다 (조건부 리소스)
    assert not any(line.startswith("이메일 구독") for line in workflow)
    assert len(workflow) == len(plan.STACK_RESOURCES["workflow"]) - 1


def test_plan__grant_keywords_exist_in_the_frozen_bootstrap_source():
    source = kit.frozen_text("ai-agent/bootstrap/src/bootstrap.py")
    assert set(plan.GRANTS) == set(c.ENGINES)
    for engine, kinds in plan.GRANTS.items():
        for kind, texts in kinds.items():
            assert kind in ("readonly", "action") and texts
            for text in texts:
                assert text in source, (engine, text)
    # SQL Server 에는 조치 계정이 없다 (고정 소스가 읽기 전용 로그인만 만든다)
    assert set(plan.GRANTS["sqlserver"]) == {"readonly"} and "MSSQL_ACTION_SECRET_ARN" not in source
    assert "MSSQL_READONLY_SECRET_ARN" in source


def test_plan__databases_show_accounts_and_grants():
    _, _, _, built = prepared()
    by_engine = {row["engine"]: row for row in built["databases"]}
    assert list(by_engine) == list(c.ENGINES)
    assert by_engine["postgresql"]["accounts"] == ["example_env_ro", "example_env_act"]
    assert by_engine["sqlserver"]["accounts"] == ["example_env_ro"]
    assert {row["port"] for row in built["databases"]} == {5432, 3306, 1433}
    assert "example_env_act: GRANT pg_maintain" in by_engine["postgresql"]["grants"]
    assert all(grant.startswith("example_env_ro: ") for grant in by_engine["sqlserver"]["grants"])
    assert by_engine["mysql"]["identifier"] == kit.identifier("mysql")
    assert built["extra_targets"] == [f"{PREFIX}-postgresql-1", f"{PREFIX}-valkey-cluster"]


def test_plan__shows_secret_names_never_arns_and_scrubs_the_account():
    _, facts, _, built = prepared(kit.draft(approval={"iam_role_names": ["OpsAdmin"]}))
    text = json.dumps(built, ensure_ascii=False)
    assert kit.ACCOUNT not in text and "secretsmanager" not in text and not kit.ANCHORED_ACCOUNT.search(text)
    bootstrap = built["parameters"]["bootstrap"]
    assert bootstrap["POSTGRESQL_MASTER_SECRET_ARN"] == kit.secret_name("postgresql")
    assert built["parameters"]["workflow"]["ALLOWED_APPROVER_PREFIXES"] == \
        kit.approver_prefix("OpsAdmin").replace(kit.ACCOUNT, "***")
    assert built["master_secrets"] == [{"engine": e, "name": kit.secret_name(e), "typed": False} for e in c.ENGINES]
    assert built["approval"] == {"cognito_group": "dbops-approver", "iam_roles": ["OpsAdmin"], "iam_path_closed": False}
    assert prepared()[3]["approval"]["iam_path_closed"] is True
    for value in facts["exports"].values():                 # 스택 id (계정이 든 ARN) 는 계획에 없다
        assert value["stack_id"] not in text


def test_plan__typed_secret_is_called_out():
    typed = "team/shared-db-master"
    facts = kit.facts()
    facts["secrets"].append(kit.secret(typed, None, "typed"))
    _, _, _, built = prepared(kit.draft(master_secrets={"sqlserver": typed}), facts)
    assert {"engine": "sqlserver", "name": typed, "typed": True} in built["master_secrets"]
    assert f"부트스트랩 Lambda 역할이 이 시크릿을 읽게 됩니다: `{typed}`" in built["notes"]
    assert not any("읽게 됩니다" in note for note in prepared()[3]["notes"])


def test_plan__published_mode_shows_the_exports_this_console_publishes():
    _, _, _, built = prepared(kit.published_draft(), kit.facts(exports="none"))
    assert built["infra_mode"] == "published" and built["base_exports"]["published"] is True
    assert built["base_exports"]["names"] == [PREFIX + suffix for suffix in c.BASE_EXPORT_SUFFIXES]
    assert built["stacks"][0]["creates"] == ["CloudFormation 전용 IAM 역할 1개", f"기반 Export 5개 ({PREFIX}-…)"]
    assert built["network"] == {"vpc_id": kit.VPC, "vpc_cidr": kit.VPC_CIDR,
                                "subnet_ids": [kit.SUBNETS["a"], kit.SUBNETS["b"]]}


def test_plan__metrics_and_optional_values():
    _, _, _, built = prepared()
    assert built["metrics"] == {"amp_workspace": {"id": kit.WORKSPACE, "alias": f"{PREFIX}-amp", "forced": True},
                                "label_mode": "cluster_endpoint", "redis_job": "redis"}
    assert built["notify_email"] is None and built["alarm_trigger"] == "DISABLED"
    facts = kit.facts(amp_workspaces=[])
    _, _, _, none = prepared(kit.draft(metrics={"amp_workspace_id": ""}), facts)
    assert none["metrics"]["amp_workspace"] is None and "AMP_WORKSPACE_ID" not in none["parameters"]["gateway"]


def test_plan__rerun_shows_update_recreate_and_notes():
    stacks = kit.deployed(gateway=kit.stack("gateway", "ROLLBACK_COMPLETE"), harness=None, executor=None, workflow=None)
    record = kit.record(stacks=stacks, inputs=kit.draft(notify_email="old@example.com"), run_version=2)
    _, _, _, built = prepared(kit.draft(rerun_db_bootstrap=True), kit.facts(stacks=stacks), record=record)
    operations = {row["key"]: (row["operation"], row["status"]) for row in built["stacks"]}
    assert operations == {"deployer": ("update", "CREATE_COMPLETE"), "bootstrap": ("update", "CREATE_COMPLETE"),
                          "gateway": ("recreate", "ROLLBACK_COMPLETE"), "harness": ("create", None),
                          "executor": ("create", None), "workflow": ("create", None)}
    assert built["operation"] == "update" and built["run_version"] == 3
    assert built["parameters"]["bootstrap"]["RUN_VERSION"] == "3"
    assert any("RUN_VERSION 3" in note for note in built["notes"])
    # 알림 이메일은 비워도 지워지지 않는다: 이전 값이 유지된다고 보여 준다
    assert built["notify_email"] == "old@example.com" and "NOTIFY_EMAIL" not in built["parameters"]["workflow"]
    assert any("이전에 등록한 구독" in note for note in built["notes"])


def test_plan__refuses_unresolved_inputs():
    inputs, errors = model.resolve(kit.draft(databases={"mysql": "example-db-missing"}), kit.facts(), kit.ctx(), None, [])
    assert errors
    with pytest.raises(ValueError):
        plan.build_plan(inputs, kit.facts(), kit.ctx(), None)
    with pytest.raises(ValueError):
        plan.build_plan(kit.draft(), kit.facts(), kit.ctx(), None)          # resolved 가 없다
    with pytest.raises(ValueError):
        plan.build_request({"action": "deploy"}, kit.draft(), kit.facts(), kit.ctx(), None, request_id=kit.REQUEST_ID,
                           requested_by=kit.BY, now=kit.NOW)


# ───────────────────────────── 단계별 변수 (SPEC 5.2) ─────────────────────────────

def test_plan__step_variables_exactly_as_specified_in_web_mode():
    request, built, inputs, _, _ = request_for(kit.draft(notify_email="ops+team@example.com"))
    envs = {step["id"]: step["env"] for step in request["steps"]}
    common = {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX}
    assert envs["bootstrap"] == {
        **common, "VPC_CIDR": kit.VPC_CIDR, "DB_ENGINES": "postgresql,mysql,sqlserver",
        "POSTGRESQL_MASTER_SECRET_ARN": kit.secret_arn(kit.secret_name("postgresql")),
        "MYSQL_MASTER_SECRET_ARN": kit.secret_arn(kit.secret_name("mysql")),
        "SQLSERVER_MASTER_SECRET_ARN": kit.secret_arn(kit.secret_name("sqlserver")),
        "READONLY_USERNAME": "example_env_ro", "ACTION_USERNAME": "example_env_act", "RUN_VERSION": "1",
        "MASTER_USERNAME": "dbadmin"}
    assert envs["gateway"] == {**common, "AMP_WORKSPACE_ID": kit.WORKSPACE}
    assert envs["harness"] == {**common, "HARNESS_NAME": "example_env"}
    assert envs["executor"] == common
    assert envs["workflow"] == {
        **common, "ALARM_TRIGGER_STATE": "DISABLED",
        "ALLOWED_APPROVER_PREFIXES": kit.approver_prefix(ENV + "-console-web"),
        "AMP_LABEL_MODE": "cluster_endpoint", "REDIS_JOB": "redis",
        "COGNITO_USER_POOL_ID": kit.REGION + "_EXAMPLE", "COGNITO_CLIENT_ID": "exampleclientid",
        "COGNITO_APPROVER_GROUP": "dbops-approver", "NOTIFY_EMAIL": "ops+team@example.com"}
    assert set(built["parameters"]) == set(envs)
    for key in c.STACK_KEYS:                                 # 미리 보기는 같은 변수 이름을 보여 준다
        assert set(built["parameters"][key]) == set(envs[key])


def test_plan__step_variables_in_local_mode():
    draft, facts, ctx = local_setup()
    request, _, _, _, _ = request_for(draft, facts, ctx)
    workflow = request["steps"][-1]["env"]
    assert workflow == {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX, "ALARM_TRIGGER_STATE": "DISABLED",
                        "ALLOWED_APPROVER_PREFIXES": kit.approver_prefix("WorkstationAdmin"),
                        "AMP_LABEL_MODE": "cluster_endpoint", "REDIS_JOB": "redis"}
    assert request["aws"] == {"mode": "local", "profile": "example-profile"}
    assert request["expect"]["role_name"] == "WorkstationAdmin"
    with pytest.raises(ValueError):                           # 로컬 모드에 프로파일이 없으면 요청을 만들지 않는다
        request_for(draft, facts, kit.ctx("local", local_profile=None))
    with pytest.raises(ValueError):
        request_for(draft, facts, kit.ctx("local", local_profile="bad profile"))


@pytest.mark.parametrize("mode", ["web", "local"])
@pytest.mark.parametrize("alarm", ["DISABLED", "ENABLED"])
def test_plan__alarm_trigger_state_is_always_sent(mode, alarm):
    """템플릿 기본값이 ENABLED 이므로 꺼 둘 때도 반드시 보낸다."""
    assert kit.frozen_template("workflow")["Parameters"]["AlarmTriggerState"]["Default"] == "ENABLED"
    draft, facts, ctx = local_setup() if mode == "local" else (kit.draft(), kit.facts(), kit.ctx())
    draft["alarm_trigger"] = alarm
    request, built, _, _, _ = request_for(draft, facts, ctx)
    assert request["steps"][-1]["env"]["ALARM_TRIGGER_STATE"] == alarm
    assert built["parameters"]["workflow"]["ALARM_TRIGGER_STATE"] == alarm


def test_plan__model_and_grade_variables_are_never_sent():
    for draft, facts, ctx in (local_setup(), (kit.draft(notify_email="a@example.com"), kit.facts(), kit.ctx())):
        request, built, _, _, _ = request_for(draft, facts, ctx)
        for step in request["steps"]:
            assert not set(step["env"]) & NEVER, step["id"]
            assert set(step["env"]) <= set(c.STEP_ENV[step["id"]]) | set(c.COMMON_STEP_ENV)
        assert not NEVER & {name for env in built["parameters"].values() for name in env}
    assert not NEVER & {name for names in c.STEP_ENV.values() for name in names}


def test_plan__empty_optionals_are_omitted():
    facts = kit.facts(amp_workspaces=[])
    facts["databases"]["mysql"][0]["master_username"] = "admin"          # 세 엔진의 마스터 이름이 다르다
    request, _, _, _, _ = request_for(kit.draft(metrics={"amp_workspace_id": ""}), facts)
    envs = {step["id"]: step["env"] for step in request["steps"]}
    assert "AMP_WORKSPACE_ID" not in envs["gateway"] and "MASTER_USERNAME" not in envs["bootstrap"]
    assert "NOTIFY_EMAIL" not in envs["workflow"] and "APP_SIGNALS_ENVIRONMENT" not in envs["workflow"]
    for env in envs.values():
        assert all(isinstance(value, str) and value for value in env.values())


# ───────────────────────────── Application Signals 분기 보존 (SPEC 2.9) ─────────────────────────────

def _rerun(appsignals, branch=True):
    """다시 실행. branch: 지금 배포된 워크플로에 애플리케이션 분기가 있는지 (Facts 의 workflow_app_branch)."""
    stacks = kit.deployed(appsignals_mcp=appsignals)
    return kit.draft(), kit.facts(stacks=stacks, workflow_app_branch=branch if appsignals else None), kit.ctx(), \
        kit.record(stacks=stacks)


def test_plan__appsignals_case_1_no_mcp_stack_sends_nothing():
    draft, facts, ctx, record = _rerun(None)
    request, built, _, _, _ = request_for(draft, facts, ctx, record)
    assert "APP_SIGNALS_ENVIRONMENT" not in request["steps"][-1]["env"]
    assert built["appsignals"] == {"mcp_stack": False, "preserved_environment": None, "blocked": False}


def test_plan__appsignals_case_2_single_environment_is_preserved():
    draft, facts, ctx, record = _rerun(kit.appsignals_stack("true", "eks:example-eks/shop"))
    request, built, _, _, _ = request_for(draft, facts, ctx, record)
    assert request["steps"][-1]["env"]["APP_SIGNALS_ENVIRONMENT"] == "eks:example-eks/shop"
    assert built["appsignals"] == {"mcp_stack": True, "preserved_environment": "eks:example-eks/shop", "blocked": False}
    assert built["parameters"]["workflow"]["APP_SIGNALS_ENVIRONMENT"] == "eks:example-eks/shop"
    # 고정된 빌드가 받는 형식과 같다
    pattern = re.search(r'APP_ENVIRONMENT_RE = re\.compile\(r"\^(.+)\$"\)', kit.frozen_text("ai-agent/workflow/build.py"))
    assert pattern and pattern.group(1) == model.APP_ENVIRONMENT_RE.pattern


def test_plan__appsignals_the_branch_is_never_switched_on_from_the_mcp_stack_alone():
    """MCP 스택이 "Gateway 대상 켜짐, 환경 하나" 여도 배포된 워크플로에 분기가 없으면 변수를 넘기지 않는다.

    다른 팀의 절차에는 그런 구간이 둘 있다: 대상을 켠 뒤 워크플로를 배포하기 전, 워크플로를 되돌린 뒤 MCP 를 되돌리기 전.
    그때 다시 실행(알림 이메일이나 알람 스위치를 바꾸는 보통의 방법)이 분기를 켜면 그쪽의 게이트를 거치지 않게 된다."""
    draft, facts, ctx, record = _rerun(kit.appsignals_stack("true", "eks:example-eks/shop"), branch=False)
    request, built, inputs, _, _ = request_for(draft, facts, ctx, record)
    assert "APP_SIGNALS_ENVIRONMENT" not in request["steps"][-1]["env"]
    assert built["appsignals"] == {"mcp_stack": True, "preserved_environment": None, "blocked": False}
    assert inputs["resolved"]["app_signals_case"] == "absent"
    # 분기가 있는지 모르면 (정의를 읽지 못했다) 요청을 만들지 않는다
    draft, facts, ctx, record = _rerun(kit.appsignals_stack("true", "eks:example-eks/shop"), branch=None)
    inputs, _, _, built = prepared(draft, facts, ctx, record)
    assert built["appsignals"] == {"mcp_stack": True, "preserved_environment": None, "blocked": True}
    assert inputs["resolved"]["app_signals_case"] == "unknown"
    with pytest.raises(ValueError):
        plan.build_request(built, inputs, facts, ctx, record, request_id=kit.OTHER_REQUEST_ID, requested_by=kit.BY, now=kit.NOW)


@pytest.mark.parametrize("stack", [
    kit.appsignals_stack("false", "eks:example-eks/shop"),                              # 3: Gateway 대상이 꺼져 있다
    kit.appsignals_stack("true", "eks:example-eks/shop,eks:example-eks/pay"),           # 4: 환경이 하나가 아니다
], ids=["case_3_target_off", "case_4_two_environments"])
def test_plan__appsignals_cases_3_and_4_block_the_rerun(stack):
    draft, facts, ctx, record = _rerun(stack)
    inputs, _, _, built = prepared(draft, facts, ctx, record)
    assert built["appsignals"] == {"mcp_stack": True, "preserved_environment": None, "blocked": True}
    assert "APP_SIGNALS_ENVIRONMENT" not in built["parameters"]["workflow"]
    with pytest.raises(ValueError):                   # 분기를 조용히 빼는 요청은 만들어지지 않는다
        plan.build_request(built, inputs, facts, ctx, record, request_id=kit.OTHER_REQUEST_ID, requested_by=kit.BY,
                           now=kit.NOW)


def test_plan__appsignals_parameters_exist_in_the_other_teams_template():
    text = kit.frozen_text("ai-agent/appsignals-mcp/template.yaml")
    assert re.search(r"^  EnableGatewayTarget:", text, re.M) and re.search(r"^  AllowedEnvironments:", text, re.M)


# ───────────────────────────── 서비스 조사 (선택 스택) ─────────────────────────────

TOOL = c.APPSIGNALS_KEY
APP_ENV = kit.APP_ENVIRONMENT


def tool_first():
    """서비스 조사를 켠 첫 배포. → request_for 의 인자 (draft, facts)"""
    return kit.draft(app_services=kit.app_option()), kit.facts(app_services=kit.reported())


def tool_owned(option=True):
    """이 콘솔이 만든 도구 스택이 있는 다시 실행. option: 초안에서 서비스 조사가 켜져 있는지. → (draft, facts, ctx, record)"""
    stacks = kit.deployed(appsignals_mcp=kit.owned_appsignals_stack())
    facts = kit.facts(stacks=stacks, workflow_app_branch=True, app_services=kit.reported())
    record = kit.record(stacks=stacks, inputs=kit.draft(app_services=kit.app_option()))
    return kit.draft(app_services=kit.app_option(enabled=option)), facts, kit.ctx(), record


def test_plan__optional_stack_resource_table_equals_its_template():
    resources = kit.frozen_template(TOOL)["Resources"]
    assert plan.STACK_RESOURCES[TOOL] == dict(collections.Counter(r["Type"] for r in resources.values()))
    assert all(kind in plan.RESOURCE_LABELS for kind in plan.STACK_RESOURCES[TOOL])
    # Gateway 에 붙는 두 리소스는 대상을 켰을 때만 있다 (계획은 켠 상태를 말한다: 점검을 통과한 배포의 끝 모습)
    conditional = sorted(r["Type"] for r in resources.values() if r.get("Condition") == "WithGatewayTarget")
    assert conditional == ["AWS::BedrockAgentCore::GatewayTarget", "AWS::IAM::RolePolicy"]
    assert not [name for name, r in resources.items() if r.get("DeletionPolicy") == "Retain"]      # 지우면 남는 것이 없다
    assert set(plan.STEP_TIMEOUTS) == set(c.SCRIPTS) and set(plan.REMOVE_TIMEOUTS) == set(c.TRACKED_KEYS)
    assert all(60 <= seconds <= 3600 for seconds in (*plan.STEP_TIMEOUTS.values(), *plan.REMOVE_TIMEOUTS.values()))


def test_plan__service_option_adds_the_tool_stack_before_the_workflow():
    draft, facts = tool_first()
    _, _, _, built = prepared(draft, facts)
    keys = [row["key"] for row in built["stacks"]]
    assert keys == ["deployer", "bootstrap", "gateway", "harness", "executor", TOOL, "workflow"]      # 실행 순서
    row = built["stacks"][keys.index(TOOL)]
    assert row["name"] == f"{ENV}-appsignals-mcp" and row["operation"] == "create" and row["status"] is None
    assert row["creates"] == ["AgentCore Runtime 1개 (Application Signals 읽기 전용 조회 서버)", "Gateway 대상 1개",
                              "IAM 역할 1개", "IAM 역할 인라인 정책 1개 (Gateway 역할이 이 런타임을 호출하게 한다)",
                              "로그 그룹 1개"]
    assert built["app_services"] == {"mode": "deploy", "environment": APP_ENV, "namespace": "shop",
                                     "services": kit.APP_SERVICES}
    assert built["appsignals"] == {"mcp_stack": False, "preserved_environment": APP_ENV, "blocked": False}
    assert built["parameters"][TOOL] == {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX, "APP_SIGNALS_ENVIRONMENT": APP_ENV,
                                         "APP_SIGNALS_SERVICES": "shop-api,shop-web"}
    assert built["parameters"]["workflow"]["APP_SIGNALS_ENVIRONMENT"] == APP_ENV
    assert any("서비스 조사를 켭니다" in note and "2개" in note and "점검" in note for note in built["notes"])
    # 옵션이 꺼져 있으면 그 줄도 그 말도 없다
    _, _, _, plain = prepared()
    assert [r["key"] for r in plain["stacks"]] == list(c.MANAGED_KEYS) and TOOL not in plain["parameters"]
    assert plain["app_services"] == {"mode": None, "environment": None, "namespace": None, "services": []}
    assert not any("서비스 조사" in note for note in plain["notes"])


def test_plan__service_option_on_a_rerun_updates_and_off_removes_after_the_workflow():
    draft, facts, ctx, record = tool_owned()
    _, _, _, built = prepared(draft, facts, ctx, record)
    row = next(r for r in built["stacks"] if r["key"] == TOOL)
    assert (row["operation"], row["status"]) == ("update", "CREATE_COMPLETE") and built["app_services"]["mode"] == "deploy"
    draft, facts, ctx, record = tool_owned(option=False)
    _, _, _, built = prepared(draft, facts, ctx, record)
    keys = [r["key"] for r in built["stacks"]]
    assert keys == ["deployer", "bootstrap", "gateway", "harness", "executor", "workflow", TOOL]      # 분기를 뺀 뒤에 지운다
    assert built["stacks"][-1] == {"key": TOOL, "name": f"{ENV}-appsignals-mcp", "operation": "delete",
                                   "status": "CREATE_COMPLETE", "creates": []}
    assert built["app_services"] == {"mode": "remove", "environment": None, "namespace": None, "services": []}
    assert built["parameters"][TOOL] == {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX}
    assert "APP_SIGNALS_ENVIRONMENT" not in built["parameters"]["workflow"]
    assert any("서비스 조사를 끕니다" in note for note in built["notes"])
    # 롤백된 도구 스택은 다시 만든다
    draft, facts, ctx, record = tool_owned()
    facts["stacks"][TOOL]["status"] = "ROLLBACK_COMPLETE"
    _, _, _, built = prepared(draft, facts, ctx, record)
    assert next(r for r in built["stacks"] if r["key"] == TOOL)["operation"] == "recreate"


def test_plan__request_carries_the_tool_step_before_the_workflow_when_the_option_is_on():
    draft, facts = tool_first()
    request, built, inputs, _, ctx = request_for(draft, facts)
    assert [step["id"] for step in request["steps"]] == ["bootstrap", "gateway", "harness", "executor", TOOL, "workflow"]
    assert [step["id"] for step in request["steps"]] == list(c.deploy_steps("deploy")[3:-1])
    step = request["steps"][4]
    assert set(step) == {"id", "title", "stack", "script", "timeout_s", "env", "mode"}
    assert step == {"id": TOOL, "title": c.STEP_TITLES[TOOL], "stack": f"{ENV}-appsignals-mcp",
                    "script": "ai-agent/appsignals-mcp/deploy-console.sh", "timeout_s": plan.STEP_TIMEOUTS[TOOL],
                    "mode": "deploy", "env": {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX,
                                              "APP_SIGNALS_ENVIRONMENT": APP_ENV,
                                              "APP_SIGNALS_SERVICES": "shop-api,shop-web"}}
    assert request["steps"][-1]["env"]["APP_SIGNALS_ENVIRONMENT"] == APP_ENV
    for other in request["steps"]:
        if other["id"] != TOOL:
            assert set(other) == {"id", "title", "stack", "script", "timeout_s", "env"}       # mode 는 그 단계에만 있다
    assert request["expect"]["stack_ids"] == {key: None for key in c.MANAGED_KEYS}             # 아직 만든 적이 없다
    assert "app_services" not in request                      # 서비스 목록은 그 단계의 변수에서 온다 (따로 싣지 않는다)
    assert request["plan_digest"] == plan.plan_digest(built, facts) != plan.plan_digest(prepared()[3], kit.facts())
    json.dumps(request)


def test_plan__request_of_a_rerun_knows_the_tool_stack_and_removes_it_after_the_workflow_when_switched_off():
    draft, facts, ctx, record = tool_owned()
    request, _, _, _, _ = request_for(draft, facts, ctx, record)
    tool_id = facts["stacks"][TOOL]["stack_id"]
    assert request["expect"]["stack_ids"][TOOL] == tool_id and TOOL in request["expect"]["started"]
    assert request["expect"]["started"] == [*c.MANAGED_KEYS, TOOL]
    assert next(s for s in request["steps"] if s["id"] == TOOL)["mode"] == "deploy"
    draft, facts, ctx, record = tool_owned(option=False)
    request, _, _, _, _ = request_for(draft, facts, ctx, record)
    assert [step["id"] for step in request["steps"]] == ["bootstrap", "gateway", "harness", "executor", "workflow", TOOL]
    step = request["steps"][-1]
    assert step["mode"] == "remove" and step["env"] == {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX}
    assert step["timeout_s"] == plan.REMOVE_TIMEOUTS[TOOL] != plan.STEP_TIMEOUTS[TOOL]
    assert "APP_SIGNALS_ENVIRONMENT" not in request["steps"][-2]["env"]
    assert request["expect"]["stack_ids"][TOOL] == tool_id       # 지울 스택을 기록된 id 로 찾는다


def test_plan__request_is_refused_when_the_tool_step_and_the_variables_disagree():
    draft, facts = tool_first()
    inputs, facts, ctx, built = prepared(draft, facts)
    args = {"request_id": kit.REQUEST_ID, "requested_by": kit.BY, "now": kit.NOW}
    for change in ({"mode": "update"}, {"mode": True}, {"mode": "remove"},          # remove 인데 워크플로에 환경이 간다
                   {"mode": "deploy", "environment": "eks:x/pay"},                 # 도구와 워크플로의 환경이 다르다
                   {"mode": "deploy", "services": ["shop.web"]}, {"mode": "deploy", "services": []}):
        bad = copy.deepcopy(inputs)
        bad["resolved"]["app_services"].update(change)
        with pytest.raises(ValueError):
            plan.build_request(built, bad, facts, ctx, first_record(), **args)
    plan.build_request(built, inputs, facts, ctx, first_record(), **args)


def test_plan__requests_with_the_tool_step_pass_the_runner_validation(tmp_path):
    runner = pytest.importorskip("aideploy.runner")
    state = tmp_path / "ai-deploy"
    (state / "requests").mkdir(parents=True)
    ctx = kit.ctx(state_dir=str(state), release_root=str(kit.REPO))
    path = str(state / "requests" / f"{kit.REQUEST_ID}.json")
    draft, facts = tool_first()
    runner.validate_request(request_for(draft, facts, ctx=ctx)[0], path)
    for option in (True, False):
        draft, facts, _, record = tool_owned(option)
        runner.validate_request(request_for(draft, facts, ctx, record)[0], path)
    _, facts, _, record = tool_owned()
    removal = plan.build_removal_request(plan.build_removal_plan(facts, ctx, record), facts, ctx, record,
                                         request_id=kit.REQUEST_ID, requested_by=kit.BY, now=kit.NOW)
    runner.validate_request(removal, path)


def test_plan__digest_follows_the_tool_stack_and_the_selection():
    draft, facts, ctx, record = tool_owned()
    _, _, _, built = prepared(draft, facts, ctx, record)
    base = plan.plan_digest(built, facts)
    for change in (lambda f: f["stacks"][TOOL].__setitem__("status", "UPDATE_COMPLETE"),
                   lambda f: f["stacks"][TOOL].__setitem__("role_arn", None),
                   lambda f: f["stacks"][TOOL]["parameters"].__setitem__("EnableGatewayTarget", "false"),
                   lambda f: f["stacks"][TOOL]["parameters"].__setitem__("AllowedEnvironments", "eks:example-eks/pay"),
                   lambda f: f["stacks"].__setitem__(TOOL, None)):
        other = copy.deepcopy(facts)
        change(other)
        assert plan.plan_digest(built, other) != base
    one = kit.draft(app_services=kit.app_option(services=["shop-web"]))
    _, _, _, narrower = prepared(one, facts, ctx, record)
    assert plan.plan_digest(narrower, facts) != base


def test_plan__removal_deletes_an_owned_tool_stack_first():
    _, facts, ctx, record = tool_owned()
    assert plan.removal_order(facts, ctx, record) == (TOOL, "workflow", "executor", "harness", "gateway", "bootstrap",
                                                     "deployer")
    built = plan.build_removal_plan(facts, ctx, record)
    assert [row["key"] for row in built["stacks"]] == list(plan.removal_order(facts, ctx, record))
    assert built["stacks"][0] == {"key": TOOL, "name": f"{ENV}-appsignals-mcp", "operation": "delete",
                                  "status": "CREATE_COMPLETE"}
    assert built["deletes"][0].startswith("서비스 조사 도구")
    request = plan.build_removal_request(built, facts, ctx, record, request_id=kit.OTHER_REQUEST_ID, requested_by=kit.BY,
                                         now=kit.NOW)
    assert [row["key"] for row in request["stacks"]] == [TOOL, "workflow", "executor", "harness", "gateway", "bootstrap",
                                                         "deployer"]
    assert request["stacks"][0] == {"key": TOOL, "name": f"{ENV}-appsignals-mcp",
                                    "stack_id": facts["stacks"][TOOL]["stack_id"], "timeout_s": plan.REMOVE_TIMEOUTS[TOOL]}
    assert request["expect"]["stack_ids"][TOOL] == facts["stacks"][TOOL]["stack_id"]
    with pytest.raises(ValueError):                           # 계획에 모르는 스택이 있으면 요청을 만들지 않는다
        plan.build_removal_request({**built, "stacks": [{"key": "console"}, *built["stacks"]]}, facts, ctx, record,
                                   request_id=kit.OTHER_REQUEST_ID, requested_by=kit.BY, now=kit.NOW)


@pytest.mark.parametrize("label,stack,record_stacks", [
    ("absent", None, None),
    ("made elsewhere", kit.appsignals_stack(), None),                                       # 서비스 역할이 없다
    ("not in the record", kit.owned_appsignals_stack(), kit.deployed()),                     # 역할은 맞지만 기록에 없다
    ("another stack of the same name", kit.owned_appsignals_stack(serial="b2"),
     kit.deployed(appsignals_mcp=kit.owned_appsignals_stack())),
])
def test_plan__removal_never_lists_a_tool_stack_this_console_did_not_make(label, stack, record_stacks):
    stacks = kit.deployed(appsignals_mcp=stack)
    facts = kit.facts(stacks=stacks)
    record = kit.record(stacks=stacks if record_stacks is None else record_stacks)
    assert plan.removal_order(facts, kit.ctx(), record) == plan.REMOVE_ORDER
    built = plan.build_removal_plan(facts, kit.ctx(), record)
    assert [row["key"] for row in built["stacks"]] == list(plan.REMOVE_ORDER)
    assert not any("서비스 조사 도구" in line for line in built["deletes"])
    request = plan.build_removal_request(built, facts, kit.ctx(), record, request_id=kit.REQUEST_ID, requested_by=kit.BY,
                                         now=kit.NOW)
    assert TOOL not in [row["key"] for row in request["stacks"]]


def test_plan__adopted_record_takes_the_tool_stack_only_when_it_carries_the_role():
    stacks = kit.deployed(appsignals_mcp=kit.owned_appsignals_stack())
    record = plan.adopted_record(kit.facts(stacks=stacks), kit.ctx(), None, [], now=kit.NOW, by=kit.BY)
    assert record["stack_ids"][TOOL] == stacks[TOOL]["stack_id"] and record["started"] == [*c.MANAGED_KEYS, TOOL]
    assert record["phase"] == "deployed"                                 # 여섯 스택이 완료면 배포된 것이다
    assert c.optional_owner(stacks, ENV, None) == "unclaimed" and c.optional_owner(stacks, ENV, record) == "owned"
    assert plan.removal_order(kit.facts(stacks=stacks), kit.ctx(), record)[0] == TOOL
    # 다른 방법으로 만든 스택(서비스 역할 없음)은 가져오지 않는다
    elsewhere = kit.deployed(appsignals_mcp=kit.appsignals_stack())
    record = plan.adopted_record(kit.facts(stacks=elsewhere), kit.ctx(), None, [], now=kit.NOW, by=kit.BY)
    assert TOOL not in record["stack_ids"] and TOOL not in record["started"]
    assert set(record["stack_ids"]) == set(c.MANAGED_KEYS)
    assert c.optional_owner(elsewhere, ENV, record) == "external"
    # 도구 스택이 완료 상태가 아니어도 여섯 스택의 판정(phase)은 그대로다
    broken = kit.deployed(appsignals_mcp=kit.owned_appsignals_stack(status="UPDATE_ROLLBACK_FAILED"))
    assert plan.adopted_record(kit.facts(stacks=broken), kit.ctx(), None, [], now=kit.NOW, by=kit.BY)["phase"] == "deployed"


# ───────────────────────────── 지문 ─────────────────────────────

def test_plan__plan_and_digest_are_deterministic():
    first = prepared()
    second = prepared()
    assert first[3] == second[3]
    digest = plan.plan_digest(first[3], first[1])
    assert digest == plan.plan_digest(second[3], second[1]) and re.fullmatch(r"[0-9a-f]{64}", digest)
    shuffled = copy.deepcopy(first[1])                      # 사실의 dict 순서는 지문에 영향이 없다
    shuffled["exports"] = dict(reversed(list(shuffled["exports"].items())))
    shuffled["stacks"] = dict(reversed(list(shuffled["stacks"].items())))
    assert plan.plan_digest(first[3], shuffled) == digest
    later = copy.deepcopy(first[1])                         # 조회 시각·실행 수처럼 흔들리는 값도 영향이 없다
    later.update(fetched_at="2026-11-18T04:00:00Z", running_executions=2)
    assert plan.plan_digest(first[3], later) == digest


FACT_CHANGES = {
    "stack appears": lambda f: f["stacks"].__setitem__("bootstrap", kit.stack("bootstrap")),
    "deployer appears": lambda f: f["stacks"].__setitem__("deployer", kit.deployer_stack()),
    "export value": lambda f: f["exports"][f"{PREFIX}-PrivateSubnets"].__setitem__("value", kit.SUBNETS["a"]),
    "export removed": lambda f: f["exports"].pop(f"{PREFIX}-VpcId"),
    "endpoint": lambda f: f["databases"]["mysql"][0].__setitem__("endpoint", "moved.example.internal"),
    "database status": lambda f: f["databases"]["postgresql"][0].__setitem__("status", "modifying"),
    "secret arn": lambda f: f["secrets"][0].__setitem__("arn", kit.secret_arn(kit.secret_name("postgresql")) + "x"),
    "secret deleted": lambda f: f["secrets"][2].__setitem__("deleted", True),
    "account": lambda f: f["identity"].__setitem__("account_id", "123456789012"),
    "appsignals stack": lambda f: f["stacks"].__setitem__("appsignals_mcp", kit.appsignals_stack()),
    "prefix match": lambda f: f["prefix_matches"]["clusters"].append(f"{PREFIX}-new-cluster"),
    "vpc cidr": lambda f: f["vpcs"][kit.VPC]["cidrs"].append("100.65.0.0/16"),
    "workspace status": lambda f: f["amp_workspaces"][0].__setitem__("status", "DELETING"),
    "verify export": lambda f: f["exports"].__setitem__(f"{ENV}-StateMachineArn", {"value": "x", "stack_id": "y"}),
}


@pytest.mark.parametrize("name", list(FACT_CHANGES))
def test_plan__digest_changes_when_a_fact_changes(name):
    _, facts, _, built = prepared()
    changed = copy.deepcopy(facts)
    FACT_CHANGES[name](changed)
    assert plan.plan_digest(built, changed) != plan.plan_digest(built, facts)


def test_plan__digest_changes_with_stack_state_token_and_plan():
    stacks = kit.deployed()
    record = kit.record(stacks=stacks)
    _, facts, _, built = prepared(facts=kit.facts(stacks=stacks), record=record)
    base = plan.plan_digest(built, facts)
    for change in (lambda f: f["stacks"]["workflow"].__setitem__("status", "UPDATE_ROLLBACK_COMPLETE"),
                   lambda f: f["stacks"]["gateway"].__setitem__("stack_id", kit.stack_id("gateway", serial="b2")),
                   lambda f: f["stacks"]["executor"].__setitem__("role_arn", None),
                   lambda f: f["stacks"]["deployer"]["parameters"].__setitem__("JobToken", kit.OTHER_REQUEST_ID)):
        changed = copy.deepcopy(facts)
        change(changed)
        assert plan.plan_digest(built, changed) != base
    other = copy.deepcopy(built)
    other["alarm_trigger"] = "ENABLED"
    assert plan.plan_digest(other, facts) != base


# ───────────────────────────── 배포 요청 (SPEC 13.7) ─────────────────────────────

def test_plan__request_has_the_specified_shape():
    record = first_record()
    request, built, _, facts, ctx = request_for()
    assert set(request) == {"schema", "request_id", "action", "deployment_id", "requested_by", "requested_at",
                            "plan_digest", "env_name", "region", "infra_prefix", "expect", "aws", "paths",
                            "deployer_stack", "steps", "verify"}
    assert request["schema"] == 1 and request["action"] == "deploy" and request["request_id"] == kit.REQUEST_ID
    assert request["deployment_id"] == record["deployment_id"] and c.JOB_ID_RE.fullmatch(request["deployment_id"])
    assert request["requested_by"] == kit.BY and request["requested_at"] == kit.NOW
    assert request["plan_digest"] == plan.plan_digest(built, facts)
    assert (request["env_name"], request["region"], request["infra_prefix"]) == (ENV, kit.REGION, PREFIX)
    assert request["aws"] == {"mode": "web", "profile": c.WEB_PROFILE}
    assert request["verify"] == {"exports": [ENV + suffix for suffix in c.VERIFY_EXPORT_SUFFIXES]}
    assert [step["id"] for step in request["steps"]] == list(c.STACK_KEYS)
    for step in request["steps"]:
        assert set(step) == {"id", "title", "stack", "script", "timeout_s", "env"}
        assert step["stack"] == c.stack_name(ENV, step["id"]) and step["script"] == c.SCRIPTS[step["id"]]
        assert step["title"] == c.STEP_TITLES[step["id"]] and 60 <= step["timeout_s"] <= 3600
    assert [step["timeout_s"] for step in request["steps"]] == [1800, 1500, 1500, 1200, 1500]
    json.dumps(request)                                       # 파일로 쓸 수 있다


def test_plan__request_carries_expect_tokens_started_and_stack_ids():
    stacks = kit.deployed(harness=None, executor=None, workflow=None)
    record = kit.record(stacks=stacks, tokens=[kit.OTHER_REQUEST_ID], phase="failed")
    record["tokens"].append(kit.REQUEST_ID)                    # 서버가 이번 요청 id 를 먼저 기록에 넣는다
    request, _, _, _, _ = request_for(facts=kit.facts(stacks=stacks), record=record)
    expect = request["expect"]
    assert set(expect) == {"account_id", "role_name", "infra_mode", "engines", "base_exports", "stack_ids", "started",
                           "tokens"}
    assert expect["engines"] == list(c.ENGINES)
    assert expect["tokens"] == [kit.OTHER_REQUEST_ID, kit.REQUEST_ID] and expect["tokens"][-1] == request["request_id"]
    assert expect["started"] == ["deployer", "bootstrap", "gateway"]
    assert expect["stack_ids"] == {**{key: None for key in c.MANAGED_KEYS},
                                   **{key: stacks[key]["stack_id"] for key in ("deployer", "bootstrap", "gateway")}}
    assert expect["account_id"] == kit.ACCOUNT and expect["role_name"] == ENV + "-console-web"
    assert expect["infra_mode"] == "existing"
    assert expect["base_exports"] == {name: value["value"] for name, value in kit.base_exports().items()}
    assert request["deployment_id"] == kit.DEPLOYMENT_ID
    # 기록에 이번 요청 id 가 없어도 expect.tokens 에는 들어간다
    request, _, _, _, _ = request_for(facts=kit.facts(stacks=stacks),
                                      record=kit.record(stacks=stacks, tokens=[kit.OTHER_REQUEST_ID]))
    assert request["expect"]["tokens"] == [kit.OTHER_REQUEST_ID, kit.REQUEST_ID]
    # 첫 배포: 스택 id 도 시작한 단계도 없다. 배포 id 는 기록을 만드는 쪽(서버)이 정하고, 없으면 요청을 만들지 않는다
    first, built, inputs, facts, ctx = request_for()
    assert first["expect"]["tokens"] == [kit.REQUEST_ID] and first["expect"]["started"] == []
    assert first["expect"]["stack_ids"] == {key: None for key in c.MANAGED_KEYS}
    assert first["deployment_id"] == kit.DEPLOYMENT_ID
    args = {"request_id": kit.REQUEST_ID, "requested_by": kit.BY, "now": kit.NOW}
    for record in (None, {}, {"deployment_id": None}, {"deployment_id": "20261118"}):
        with pytest.raises(ValueError):
            plan.build_request(built, inputs, facts, ctx, record, **args)
    assert not hasattr(plan, "new_deployment_id") and not hasattr(plan, "start_record")      # 기록은 한 곳(app)에서만 만든다


def test_plan__request_paths_and_lock_sit_under_the_state_directory():
    request, _, _, _, ctx = request_for(record=kit.record(stacks={}))
    state = ctx["state_dir"]
    assert request["paths"] == {
        "release_root": ctx["release_root"], "work_dir": f"{state}/work/{kit.DEPLOYMENT_ID}",
        "venv_root": f"{state}/venv", "pip_cache": f"{state}/pip-cache",
        "result": f"{state}/results/{kit.REQUEST_ID}.json", "lock": f"{state}/run.lock"}
    from aideploy.store import Store
    store = Store(state)
    assert request["paths"]["lock"] == store.path("lock") and request["paths"]["venv_root"] == store.path("venv")
    assert request["paths"]["pip_cache"] == store.path("pip_cache")
    assert request["paths"]["result"].startswith(store.path("results") + "/")
    assert request["paths"]["work_dir"].startswith(store.path("work") + "/")


def test_plan__deployer_stack_block_carries_job_token_and_ownership_tags():
    request, _, _, _, _ = request_for(record=kit.record(stacks={}))
    block = request["deployer_stack"]
    assert block["name"] == ENV + "-ai-deployer" and block["template"] == "ai-agent/console/aideploy/deployer-stack.yaml"
    assert block["parameters"] == {
        "EnvName": ENV, "DeploymentId": kit.DEPLOYMENT_ID, "JobToken": kit.REQUEST_ID, "InfraPrefix": PREFIX,
        "PublishInfraExports": "false", "VpcId": "", "PrivateSubnetIds": "", "PostgreSQLEndpoint": "",
        "MySQLEndpoint": "", "SQLServerEndpoint": "", "AllowNoEngine": "false"}
    assert block["parameters"][c.PARAM_JOB_TOKEN] == request["request_id"]
    assert block["tags"] == {"Project": "ai-dbops-workshop", "Component": "dbops-agent-deployer",
                             "dbops:managed-by": "ai-deployer", "dbops:console-env": ENV,
                             "dbops:deployment-id": kit.DEPLOYMENT_ID}
    # 이 태그와 파라미터로 만든 스택은 contract 의 소유 증거를 갖는다
    assert c.deployer_proof({"status": "CREATE_COMPLETE", "tags": block["tags"]}, ENV)


def test_plan__published_request_publishes_the_selected_values():
    request, _, _, _, _ = request_for(kit.published_draft(), kit.facts(exports="none"))
    parameters = request["deployer_stack"]["parameters"]
    assert parameters["PublishInfraExports"] == "true" and parameters["VpcId"] == kit.VPC
    assert parameters["PrivateSubnetIds"] == f"{kit.SUBNETS['a']},{kit.SUBNETS['b']}" and " " not in parameters["PrivateSubnetIds"]
    assert parameters["PostgreSQLEndpoint"] == kit.endpoint("postgresql")
    assert parameters["MySQLEndpoint"] == kit.endpoint("mysql") and parameters["SQLServerEndpoint"] == kit.endpoint("sqlserver")
    assert request["expect"]["infra_mode"] == "published" and request["expect"]["base_exports"] == {}
    # 값의 형식은 고정 템플릿이 가져다 쓰는 형식이다: 쉼표로 이은 서브넷 (!Split), 호스트 이름
    assert '!Split [",", { "Fn::ImportValue": !Sub "${InfraPrefix}-PrivateSubnets" }]' in \
        kit.frozen_text("ai-agent/bootstrap/template.yaml")
    # 다시 실행: 배포 스택이 낸 Export 가 이제 있다 → 그 값이 expect 에 들어간다
    facts = kit.facts(exports="existing", stacks=kit.deployed(deployer=kit.deployer_stack(mode="published")))
    record = kit.record(infra_mode="published", inputs=kit.published_draft())
    again, _, _, _, _ = request_for(kit.published_draft(), facts, record=record)
    assert set(again["expect"]["base_exports"]) == {PREFIX + suffix for suffix in c.BASE_EXPORT_SUFFIXES}


def test_plan__request_accepts_an_rds_managed_secret_arn():
    name = "rds!cluster-0a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d"
    facts = kit.facts()
    facts["secrets"].append(kit.secret(name, "postgresql", "rds-managed"))
    request, built, _, _, _ = request_for(kit.draft(master_secrets={"postgresql": name}), facts)
    arn = request["steps"][0]["env"]["POSTGRESQL_MASTER_SECRET_ARN"]
    assert arn == kit.secret_arn(name) and "!" in arn
    assert built["parameters"]["bootstrap"]["POSTGRESQL_MASTER_SECRET_ARN"] == name


def test_plan__request_is_refused_before_anything_is_written_when_a_value_is_unsafe():
    """resolve 를 거치지 않고 손댄 inputs 로도 요청이 만들어지지 않는다 (마지막 확인은 build_request 안에 있다)."""
    inputs, facts, ctx, built = prepared()
    args = {"request_id": kit.REQUEST_ID, "requested_by": kit.BY, "now": kit.NOW}
    tampered = [
        ("db_users", {"readonly": "ro; drop", "action": "example_env_act"}),
        ("notify_email", "ops%team@example.com"),
        ("alarm_trigger", "ENABLED --role-arn x"),
        ("metrics", {"amp_workspace_id": "", "label_mode": "cluster_endpoint", "redis_job": "redis job"}),
    ]
    for key, value in tampered:
        bad = copy.deepcopy(inputs)
        bad[key] = value
        with pytest.raises(ValueError) as caught:
            plan.build_request(built, bad, facts, ctx, first_record(), **args)
        assert "drop" not in str(caught.value) and "%" not in str(caught.value)
    for key, value in [("vpc_cidr", "100.64.0.0/16 x"), ("harness_name", "bad name"), ("infra_prefix", "Bad Prefix"),
                       ("amp_workspace_id", "ws 1"), ("app_signals_environment", "eks:x/y z"),
                       ("approver_prefixes", ["arn:aws:sts::x:assumed-role/a/", ","]),
                       ("master_secret_arns", {**inputs["resolved"]["master_secret_arns"], "mysql": "$(id)"}),
                       ("master_username", "admin user")]:
        bad = copy.deepcopy(inputs)
        bad["resolved"][key] = value
        with pytest.raises(ValueError):
            plan.build_request(built, bad, facts, ctx, first_record(), **args)
    for over in ({"request_id": "not-an-id"}, {"request_id": kit.REQUEST_ID.upper()}, {"now": "yesterday"}):
        with pytest.raises(ValueError):
            plan.build_request(built, inputs, facts, ctx, first_record(), **{**args, **over})
    with pytest.raises(ValueError):
        plan.build_request(built, inputs, facts, ctx, kit.record(deployment_id="../../etc"), **args)
    with pytest.raises(ValueError):
        plan.build_request(built, inputs, facts, kit.ctx(env_name="Bad Env"), first_record(), **args)
    with pytest.raises(ValueError):
        plan.build_request({**built, "action": "remove"}, inputs, facts, ctx, first_record(), **args)
    with pytest.raises(ValueError):                           # 계정을 모르면 실행기가 신원을 확인할 수 없다
        plan.build_request(built, inputs, {**facts, "identity": {}}, ctx, first_record(), **args)
    plan.build_request(built, inputs, facts, ctx, first_record(), **args)        # 손대지 않은 것은 만들어진다


def test_plan__web_request_needs_the_cognito_configuration():
    """resolve 는 넘어가고 (사전 확인 P15 가 보여 준다) 요청은 만들어지지 않는다."""
    ctx = kit.ctx()
    ctx["cognito"]["user_pool_id"] = ""
    inputs, errors = model.resolve(kit.draft(), kit.facts(), ctx, None, [])
    assert errors == []
    built = plan.build_plan(inputs, kit.facts(), ctx, None)
    with pytest.raises(ValueError):
        plan.build_request(built, inputs, kit.facts(), ctx, None, request_id=kit.REQUEST_ID, requested_by=kit.BY,
                           now=kit.NOW)


def test_plan__request_passes_the_runner_validation_when_the_runner_is_present(tmp_path):
    """실행기(다른 작업 묶음)가 있으면 그 검사에 통과하는지 본다. 없으면 건너뛴다."""
    runner = pytest.importorskip("aideploy.runner")
    state = tmp_path / "ai-deploy"
    (state / "requests").mkdir(parents=True)
    ctx = kit.ctx(state_dir=str(state), release_root=str(kit.REPO))
    path = state / "requests" / f"{kit.REQUEST_ID}.json"
    request, _, _, _, _ = request_for(ctx=ctx)
    runner.validate_request(request, str(path))
    stacks = kit.deployed()
    record = kit.record(stacks=stacks)
    facts = kit.facts(stacks=stacks)
    removal = plan.build_removal_request(plan.build_removal_plan(facts, ctx, record), facts, ctx, record,
                                         request_id=kit.REQUEST_ID, requested_by=kit.BY, now=kit.NOW)
    runner.validate_request(removal, str(path))
    adopted = plan.adopted_record(facts, ctx, None, [], now=kit.NOW, by=kit.BY)
    removal = plan.build_removal_request(plan.build_removal_plan(facts, ctx, adopted), facts, ctx, adopted,
                                         request_id=kit.REQUEST_ID, requested_by=kit.BY, now=kit.NOW)
    runner.validate_request(removal, str(path))


# ───────────────────────────── 제거 계획과 요청 ─────────────────────────────

def test_plan__removal_plan_lists_stacks_in_reverse_order():
    stacks = kit.deployed()
    facts = kit.facts(stacks=stacks)
    built = plan.build_removal_plan(facts, kit.ctx(), kit.record(stacks=stacks))
    assert built["action"] == "remove" and built["confirm_text"] == f"delete {ENV}" and built["has_inputs"] is True
    assert [row["key"] for row in built["stacks"]] == ["workflow", "executor", "harness", "gateway", "bootstrap",
                                                       "deployer"]
    assert [row["key"] for row in built["stacks"]] == [s for s in c.REMOVE_STEPS if s in c.MANAGED_KEYS]
    assert all(row["operation"] == "delete" and row["name"] == c.stack_name(ENV, row["key"]) for row in built["stacks"])
    assert any("조사 이력" in line for line in built["deletes"]) and any("승인 기록" in line for line in built["deletes"])
    assert any("시크릿 5개" in line for line in built["deletes"])
    retained = built["retained"]
    assert retained["buckets"] == [f"{ENV}-bootstrap-artifactsbucket-abc123example"]
    # 엔드포인트는 다음 배포의 계정 이름 확인에 쓰는 값이고, 브라우저로는 식별자만 나간다 (app.public_retained)
    assert retained["db_users"] == [
        {"engine": engine, "endpoint": kit.endpoint(engine), "identifier": kit.identifier(engine),
         "users": ["example_env_ro"] if engine == "sqlserver" else ["example_env_ro", "example_env_act"]}
        for engine in c.ENGINES]
    assert retained["notes"]
    text = json.dumps(built, ensure_ascii=False)                       # 브라우저로 나간다
    assert kit.ACCOUNT not in text and "arn:" not in text


def test_plan__removal_plan_skips_missing_stacks_and_keeps_rollback_buckets():
    stacks = kit.deployed(workflow=None, executor=kit.stack("executor", "DELETE_COMPLETE"))
    record = kit.record(stacks=stacks, retained_buckets=["example-env-bootstrap-artifactsbucket-old"])
    built = plan.build_removal_plan(kit.facts(stacks=stacks), kit.ctx(), record)
    operations = {row["key"]: row["operation"] for row in built["stacks"]}
    assert operations == {"workflow": "skip", "executor": "skip", "harness": "delete", "gateway": "delete",
                          "bootstrap": "delete", "deployer": "delete"}
    assert not any("조사 이력" in line for line in built["deletes"])
    assert built["retained"]["buckets"] == [f"{ENV}-bootstrap-artifactsbucket-abc123example",
                                            "example-env-bootstrap-artifactsbucket-old"]
    published = plan.build_removal_plan(kit.facts(stacks=kit.deployed()), kit.ctx(), kit.record(infra_mode="published"))
    assert any("기반 Export 5개" in line for line in published["deletes"])


def test_plan__removal_plan_without_inputs_reads_user_names_from_stack_parameters():
    """입력 없이 가져온 배포: 계정 이름은 bootstrap 스택의 파라미터에서, 엔드포인트는 접두사의 Export 에서 온다."""
    stacks = kit.deployed()
    stacks["bootstrap"]["parameters"].update(ReadonlyUsername="adopted_ro", ActionUsername="adopted_act")
    facts = kit.facts(stacks=stacks)
    record = plan.adopted_record(facts, kit.ctx(), None, [], now=kit.NOW, by=kit.BY)
    assert record["inputs"] is None
    built = plan.build_removal_plan(facts, kit.ctx(), record)
    assert built["has_inputs"] is False and built["confirm_text"] == f"delete {ENV}"
    assert built["retained"]["db_users"] == [
        {"engine": "postgresql", "endpoint": kit.endpoint("postgresql"), "users": ["adopted_ro", "adopted_act"]},
        {"engine": "mysql", "endpoint": kit.endpoint("mysql"), "users": ["adopted_ro", "adopted_act"]},
        {"engine": "sqlserver", "endpoint": kit.endpoint("sqlserver"), "users": ["adopted_ro"]}]
    request = plan.build_removal_request(built, facts, kit.ctx(), record, request_id=kit.OTHER_REQUEST_ID,
                                         requested_by=kit.BY, now=kit.NOW)
    assert [row["stack_id"] for row in request["stacks"]] == [stacks[row["key"]]["stack_id"] for row in request["stacks"]]
    # 파라미터에도 없으면 이름을 지어내지 않고 모른다고 적는다
    stacks["bootstrap"]["parameters"] = {"EnvName": ENV}
    unknown = plan.build_removal_plan(kit.facts(stacks=stacks), kit.ctx(), record)
    assert unknown["retained"]["db_users"] == [] and any("찾지 못했습니다" in note for note in unknown["retained"]["notes"])


def test_plan__removal_plan_after_bootstrap_is_gone_keeps_what_an_earlier_attempt_recorded():
    """제거가 bootstrap 스택을 지운 뒤에 멈췄다가 다시 실행될 때: 버킷과 DB 계정을 읽을 스택이 없다.

    앞선 시도의 결과가 기록에 합쳐 둔 retained 를 미리 보기에 그대로 보여 준다 (입력 없이 가져온 배포에서도).
    """
    stacks = kit.deployed()
    bucket = stacks["bootstrap"]["outputs"]["ArtifactsBucket"]
    earlier = {"buckets": [bucket], "notes": ["n"], "db_users": [
        {"engine": engine, "endpoint": kit.endpoint(engine), "users": ["adopted_ro", "adopted_act"]}
        for engine in c.ENGINES]}
    left = {**{key: None for key in kit.STACK_KEYS}, "deployer": kit.deployer_stack(), "appsignals_mcp": None}
    facts = kit.facts(stacks=left)
    adopted = kit.record(inputs=None, recovered=True, retained=earlier)
    built = plan.build_removal_plan(facts, kit.ctx(), adopted)
    assert built["retained"]["buckets"] == [bucket]
    assert built["retained"]["db_users"] == earlier["db_users"]
    assert not any("찾지 못했습니다" in note for note in built["retained"]["notes"])
    # 입력이 있는 기록: 입력에서 만든 줄이 먼저고, 같은 내용은 두 번 적지 않는다
    same = {"buckets": [bucket, "example-env-bootstrap-artifactsbucket-first"], "db_users": [
        {"engine": "postgresql", "endpoint": kit.endpoint("postgresql"), "users": ["example_env_ro", "example_env_act"]},
        {"engine": "sqlserver", "endpoint": kit.endpoint("sqlserver"), "users": ["example_env_ro", "example_env_act"]},
        {"engine": "mysql", "endpoint": "other.example.internal", "users": ["older_ro", "bad name;x"]},
        {"engine": "oracle", "endpoint": "x", "users": ["u1"]}, "junk"]}
    built = plan.build_removal_plan(facts, kit.ctx(), kit.record(retained=same))
    assert built["retained"]["buckets"] == [bucket, "example-env-bootstrap-artifactsbucket-first"]
    rows = built["retained"]["db_users"]
    assert rows[:3] == [
        {"engine": engine, "endpoint": kit.endpoint(engine), "identifier": kit.identifier(engine),
         "users": ["example_env_ro"] if engine == "sqlserver" else ["example_env_ro", "example_env_act"]}
        for engine in c.ENGINES]
    assert rows[3:] == [
        {"engine": "sqlserver", "endpoint": kit.endpoint("sqlserver"), "users": ["example_env_ro", "example_env_act"]},
        {"engine": "mysql", "endpoint": "other.example.internal", "users": ["older_ro"]}]
    # 기록에 retained 가 없거나 모양이 틀려도 그대로 동작한다
    for junk in (None, "x", [], {"buckets": "x", "db_users": "y"}):
        plain = plan.build_removal_plan(kit.facts(stacks=stacks), kit.ctx(), kit.record(retained=junk))
        assert plain["retained"]["buckets"] == [bucket] and len(plain["retained"]["db_users"]) == 3


def test_plan__removal_request_has_the_specified_shape():
    stacks = kit.deployed()
    facts = kit.facts(stacks=stacks)
    machine = f"{kit.ARN}:states:{kit.REGION}:{kit.ACCOUNT}:stateMachine:{ENV}-incident"
    facts["exports"][f"{ENV}-StateMachineArn"] = {"value": machine, "stack_id": stacks["workflow"]["stack_id"]}
    record = kit.record(stacks=stacks, tokens=[kit.REQUEST_ID, kit.OTHER_REQUEST_ID], last_request=kit.OTHER_REQUEST_ID)
    built = plan.build_removal_plan(facts, kit.ctx(), record)
    request = plan.build_removal_request(built, facts, kit.ctx(), record, request_id=kit.OTHER_REQUEST_ID,
                                         requested_by=kit.BY, now=kit.NOW)
    assert set(request) == {"schema", "request_id", "action", "deployment_id", "requested_by", "requested_at",
                            "plan_digest", "env_name", "region", "infra_prefix", "expect", "aws", "paths", "stacks"}
    assert request["action"] == "remove" and "steps" not in request and "deployer_stack" not in request
    assert request["plan_digest"] == plan.plan_digest(built, facts)
    expect = request["expect"]
    assert expect["role_arn"] == kit.role_arn() and expect["alarm_rule"] == f"{ENV}-alarm-to-incident"
    assert expect["state_machine_arn"] == machine
    assert expect["tokens"] == [kit.REQUEST_ID, kit.OTHER_REQUEST_ID] and expect["tokens"][-1] == request["request_id"]
    assert expect["stack_ids"] == {key: stacks[key]["stack_id"] for key in c.MANAGED_KEYS}
    assert [row["key"] for row in request["stacks"]] == ["workflow", "executor", "harness", "gateway", "bootstrap",
                                                         "deployer"]
    assert [row["timeout_s"] for row in request["stacks"]] == [1200, 1500, 1800, 1800, 2700, 600]
    for row in request["stacks"]:
        assert set(row) == {"key", "name", "stack_id", "timeout_s"}
        assert row["name"] == c.stack_name(ENV, row["key"]) and row["stack_id"] == stacks[row["key"]]["stack_id"]
    assert request["paths"]["lock"].endswith("/run.lock") and request["paths"]["result"].endswith(f"{kit.OTHER_REQUEST_ID}.json")
    # 고정 템플릿의 알람 규칙 이름과 같다
    assert 'Name: !Sub "${EnvName}-alarm-to-incident"' in kit.frozen_text("ai-agent/workflow/template.yaml")


def test_plan__removal_request_uses_recorded_ids_never_names():
    stacks = kit.deployed(workflow=None, gateway=kit.stack("gateway", serial="b2"), executor=kit.stack("executor"))
    record = kit.record(stacks=kit.deployed())                 # 기록에는 여섯 개의 id 가 모두 있다
    record["stack_ids"]["executor"] = None                     # 만들기 시작했지만 id 를 적기 전에 중단됐다
    facts = kit.facts(stacks=stacks)
    request = plan.build_removal_request(plan.build_removal_plan(facts, kit.ctx(), record), facts, kit.ctx(), record,
                                         request_id=kit.REQUEST_ID, requested_by=kit.BY, now=kit.NOW)
    ids = {row["key"]: row["stack_id"] for row in request["stacks"]}
    assert ids["workflow"] == kit.stack_id("workflow")         # 지금은 없어도 기록된 id (실행기가 "이미 없음" 으로 건너뛴다)
    assert ids["gateway"] == kit.stack_id("gateway")           # 같은 이름의 다른 스택(b2)이 아니라 기록된 스택
    assert ids["executor"] == kit.stack_id("executor")         # 기록에 id 가 없을 때만 지금 있는 스택의 id
    assert all(value is None or ":stack/" in value for value in ids.values())
    empty = kit.record(stacks={})
    request = plan.build_removal_request(plan.build_removal_plan(kit.facts(), kit.ctx(), empty), kit.facts(), kit.ctx(),
                                         empty, request_id=kit.REQUEST_ID, requested_by=kit.BY, now=kit.NOW)
    assert [row["stack_id"] for row in request["stacks"]] == [None] * 6
    assert request["expect"]["state_machine_arn"] is None


def test_plan__removal_request_refuses_bad_input():
    stacks = kit.deployed()
    facts, record = kit.facts(stacks=stacks), kit.record(stacks=stacks)
    built = plan.build_removal_plan(facts, kit.ctx(), record)
    args = {"request_id": kit.REQUEST_ID, "requested_by": kit.BY, "now": kit.NOW}
    with pytest.raises(ValueError):
        plan.build_removal_request(built, facts, kit.ctx(), None, **args)
    with pytest.raises(ValueError):
        plan.build_removal_request({**built, "action": "deploy"}, facts, kit.ctx(), record, **args)
    with pytest.raises(ValueError):
        plan.build_removal_request(built, facts, kit.ctx(), {**record, "deployment_id": "x"}, **args)
    with pytest.raises(ValueError):
        plan.build_removal_request(built, facts, kit.ctx(), {**record, "infra_prefix": None}, **args)
    bad = copy.deepcopy(record)
    bad["stack_ids"]["gateway"] = "stack id with spaces"
    with pytest.raises(ValueError):
        plan.build_removal_request(built, facts, kit.ctx(), bad, **args)


# ───────────────────────────── 배포 기록 (SPEC 13.8) ─────────────────────────────

RECORD_KEYS = {"schema", "deployment_id", "generation", "env_name", "region", "account_id", "infra_prefix",
               "infra_mode", "phase", "inputs", "run_version", "plan_digest", "created", "updated", "stack_ids",
               "started", "tokens", "role_arn", "last_job", "last_request", "retained_buckets", "connection",
               "recovered"}


def test_plan__adopted_record_without_a_local_record():
    stacks = kit.deployed(deployer=kit.deployer_stack(token=kit.OTHER_REQUEST_ID, mode="published", prefix="example"))
    stacks["bootstrap"]["parameters"]["RunVersion"] = "4"
    facts = kit.facts(stacks=stacks)
    record = plan.adopted_record(facts, kit.ctx(), None, [kit.history_entry()], now=kit.NOW, by=kit.BY)
    assert set(record) == RECORD_KEYS
    assert record["recovered"] is True and record["inputs"] is None and record["phase"] == "deployed"
    assert (record["deployment_id"], record["infra_prefix"], record["infra_mode"]) == (kit.DEPLOYMENT_ID, "example",
                                                                                      "published")
    assert record["tokens"] == [kit.OTHER_REQUEST_ID] and record["role_arn"] == kit.role_arn()
    assert record["stack_ids"] == {key: stacks[key]["stack_id"] for key in c.MANAGED_KEYS}
    assert record["started"] == list(c.MANAGED_KEYS) and record["generation"] == 2 and record["run_version"] == 4
    assert record["created"] == {"at": kit.NOW, "by": kit.BY}
    # 가져온 기록으로 보면 여섯 스택이 모두 이 콘솔의 것이다 (가져오기 전에는 unclaimed)
    assert set(c.owners(stacks, ENV, None).values()) == {"unclaimed"}
    assert set(c.owners(stacks, ENV, record).values()) == {"owned"}


def test_plan__adopted_record_takes_only_stacks_with_aws_proof():
    stacks = kit.deployed(gateway=kit.stack("gateway", with_role=False),                       # 워크스테이션에서 배포한 것
                          harness=kit.stack("harness", "REVIEW_IN_PROGRESS", with_role=False),  # 역할이 보이지 않는다
                          workflow=None)
    record = plan.adopted_record(kit.facts(stacks=stacks), kit.ctx(), None, [], now=kit.NOW, by=kit.BY)
    assert record["stack_ids"]["gateway"] is None and record["stack_ids"]["harness"] is None
    assert record["started"] == ["deployer", "bootstrap", "executor"] and record["phase"] == "failed"
    owners = c.owners(stacks, ENV, record)
    assert owners["gateway"] == "external" and owners["harness"] == "external" and owners["bootstrap"] == "owned"


def test_plan__adopted_record_keeps_inputs_of_a_same_id_record():
    stacks = kit.deployed(deployer=kit.deployer_stack(token=kit.OTHER_REQUEST_ID))
    previous = kit.record(generation=3, run_version=2, retained_buckets=["old-bucket"], created={"at": "t0", "by": "first"})
    record = plan.adopted_record(kit.facts(stacks=stacks), kit.ctx(), previous, [], now=kit.NOW, by=kit.BY)
    assert record["inputs"] == kit.draft() and record["generation"] == 3 and record["run_version"] == 2
    assert record["tokens"] == [kit.REQUEST_ID, kit.OTHER_REQUEST_ID] and record["retained_buckets"] == ["old-bucket"]
    assert record["created"] == {"at": "t0", "by": "first"} and record["updated"] == {"at": kit.NOW, "by": kit.BY}
    assert record["recovered"] is True
    other = kit.record(deployment_id="20260101T000000Z-ffffff", generation=9)        # 다른 배포의 기록은 쓰지 않는다
    record = plan.adopted_record(kit.facts(stacks=stacks), kit.ctx(), other, [], now=kit.NOW, by=kit.BY)
    assert record["inputs"] is None and record["generation"] == 1 and record["tokens"] == [kit.OTHER_REQUEST_ID]


@pytest.mark.parametrize("deployer", [
    None,
    kit.deployer_stack(tags={"Project": "ai-dbops-workshop"}),                                  # 이 기능의 태그가 없다
    kit.deployer_stack(tags={"dbops:managed-by": "ai-deployer", "dbops:console-env": "other-env"}),
    kit.deployer_stack(status="DELETE_COMPLETE"),
    kit.deployer_stack(outputs={}, parameters={"EnvName": ENV}),                                # 적어 둔 값이 없다
    kit.deployer_stack(deployment_id="not-an-id"),
], ids=["absent", "untagged", "other-env", "deleted", "no-facts", "bad-id"])
def test_plan__adopted_record_refuses_stacks_that_are_not_ours(deployer):
    stacks = kit.deployed(deployer=deployer)
    with pytest.raises(ValueError):
        plan.adopted_record(kit.facts(stacks=stacks), kit.ctx(), None, [], now=kit.NOW, by=kit.BY)


def test_plan__adopted_record_reads_parameters_when_outputs_are_missing():
    """배포 스택이 롤백된 상태면 출력이 없다: 파라미터와 태그에서 같은 값을 읽는다."""
    deployer = kit.deployer_stack(status="UPDATE_ROLLBACK_COMPLETE", mode="published", outputs={})
    stacks = {**{key: None for key in kit.STACK_KEYS}, "deployer": deployer, "appsignals_mcp": None}
    record = plan.adopted_record(kit.facts(stacks=stacks), kit.ctx(), None, [], now=kit.NOW, by=kit.BY)
    assert (record["deployment_id"], record["infra_prefix"], record["infra_mode"]) == (kit.DEPLOYMENT_ID, PREFIX,
                                                                                      "published")
    assert record["role_arn"] is None and record["started"] == ["deployer"] and record["phase"] == "failed"


def test_plan__builders_do_not_change_their_arguments():
    stacks = kit.deployed()
    inputs, facts, ctx, built = prepared(facts=kit.facts(stacks=stacks), record=kit.record(stacks=stacks))
    record = kit.record(stacks=stacks)
    before = copy.deepcopy((inputs, facts, ctx, built, record))
    plan.build_request(built, inputs, facts, ctx, record, request_id=kit.OTHER_REQUEST_ID, requested_by=kit.BY, now=kit.NOW)
    removal = plan.build_removal_plan(facts, ctx, record)
    plan.build_removal_request(removal, facts, ctx, record, request_id=kit.OTHER_REQUEST_ID, requested_by=kit.BY, now=kit.NOW)
    plan.adopted_record(facts, ctx, record, [], now=kit.NOW, by=kit.BY)
    plan.plan_digest(built, facts)
    assert (inputs, facts, ctx, built, record) == before
