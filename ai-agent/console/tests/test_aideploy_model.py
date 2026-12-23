"""
AI 스택 배포(aideploy)의 초안 검증·해석 model.py 시험. AWS 호출 없음: 사실(Facts)은 tests/fixtures_aideploy 의
합성 데이터다 (자리표시자 계정, 예시 이름, 100.64.0.0/16).

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_model.py
"""

import copy
import json
import random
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


def fields(errors):
    return sorted({e["field"] for e in errors})


def resolve(draft=None, facts=None, ctx=None, record=None, history=None):
    return model.resolve(kit.draft() if draft is None else draft, kit.facts() if facts is None else facts,
                         kit.ctx() if ctx is None else ctx, record, history or [])


def set_path(draft: dict, path: str, value) -> dict:
    out = copy.deepcopy(draft)
    node = out
    keys = path.split(".")
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value
    return out


# ───────────────────────────── 모양 (400 이 되는 오류) ─────────────────────────────

def test_model__valid_draft_has_no_errors_and_keeps_its_shape():
    draft, errors = model.validate_draft(kit.draft(), kit.ctx())
    assert errors == [] and draft == kit.draft()
    assert set(draft) == set(model.empty_draft())


@pytest.mark.parametrize("raw", [None, [], "draft", 7, True])
def test_model__draft_that_is_not_an_object_is_a_shape_error(raw):
    with pytest.raises(model.DraftShapeError) as caught:
        model.validate_draft(raw, kit.ctx())
    assert isinstance(caught.value, ValueError) and caught.value.errors


@pytest.mark.parametrize("path,value", [
    ("surprise", "x"), ("databases.oracle", "x"), ("metrics.model_id", "x"), ("db_users.admin", "x"),
    ("approval.cognito_group", "x"), ("network.vpc_id", "vpc-0a1b2c3d"), ("env_name", "other"),
    ("master_secrets.postgresql_value", "hunter2"), ("app_services.namespace", "shop"), ("app_services.stack", "x"),
])
def test_model__unknown_keys_are_a_shape_error(path, value):
    with pytest.raises(model.DraftShapeError):
        model.validate_draft(set_path(kit.draft(), path, value), kit.ctx())


@pytest.mark.parametrize("path,value", [
    ("rerun_db_bootstrap", "true"), ("rerun_db_bootstrap", 1), ("rerun_db_bootstrap", 0), ("rerun_db_bootstrap", None),
    ("databases", "example"), ("databases.postgresql", 7), ("databases.mysql", None), ("infra_prefix", ["x"]),
    ("network.subnet_ids", "subnet-0aaa0aaa0aaa0aaa0"), ("network.subnet_ids", [1, 2]),
    ("approval.iam_role_names", {"a": 1}), ("approval.iam_role_names", ["ok", 3]), ("approval", []),
    ("metrics", "x"), ("notify_email", False), ("alarm_trigger", True), ("metrics.redis_job", 5),
    ("notify_email", "x" * 2000), ("approval.iam_role_names", ["r"] * 50),
    ("app_services", "on"), ("app_services", []), ("app_services.enabled", "true"), ("app_services.enabled", 1),
    ("app_services.enabled", None), ("app_services.environment", 7), ("app_services.services", "shop-web"),
    ("app_services.services", ["shop-web", 3]), ("app_services.services", ["s"] * 21),
])
def test_model__wrong_types_and_non_boolean_flags_are_a_shape_error(path, value):
    with pytest.raises(model.DraftShapeError) as caught:
        model.validate_draft(set_path(kit.draft(), path, value), kit.ctx())
    assert path in {e["field"] for e in caught.value.errors}
    assert "hunter2" not in str(caught.value)


def test_model__shape_error_text_never_carries_a_value():
    with pytest.raises(model.DraftShapeError) as caught:
        model.validate_draft({"password": LEAK_PROBE, "databases": {"postgresql": {"secret": LEAK_PROBE}}}, kit.ctx())
    assert "hunter2" not in str(caught.value) and "hunter2" not in json.dumps(caught.value.errors)


def test_model__missing_keys_are_filled_and_resolved_block_is_dropped():
    draft, errors = model.validate_draft({"databases": {"postgresql": kit.identifier("postgresql")}}, kit.ctx())
    assert set(draft) == set(model.empty_draft()) and draft["rerun_db_bootstrap"] is False
    assert "databases.mysql" in fields(errors) and "databases.postgresql" not in fields(errors)
    inputs, _ = resolve()
    again, errors = model.validate_draft(inputs, kit.ctx())          # resolve 의 결과를 다시 넣어도 된다
    assert errors == [] and "resolved" not in again and again == kit.draft()
    assert model.draft_of(inputs) == kit.draft() and model.draft_of(None) is None


# ───────────────────────────── 항목별 값 검증 ─────────────────────────────

LEAK_PROBE = "hunter2"          # 오류 문구에 새어 나오면 안 되는 가짜 값
FIELD_TABLE = [
    # (항목, 받아들이는 값들, 거절하는 값들)
    ("databases.postgresql", ["example-db-postgresql-cluster", "a", "db1"],
     ["", "Example", "1db", "db_1", "db 1", "db;1", "디비", "x" * 64]),
    ("databases.sqlserver", ["example-db-sqlserver"], ["", "-db", "db$"]),
    ("target_source", ["prefix", "monitoring"], ["", "auto", "Monitoring"]),
    ("infra_mode", ["", "existing", "published"], ["auto", "EXISTING", " existing"]),
    ("infra_prefix", ["", "example-db", "abc", "a" * 40],
     ["ab", "example-", "Example", "1ab", "ex_db", "ex db", "예시-db", "a" * 41, "ex;db"]),
    ("master_secrets.postgresql", ["example-db/postgresql/master", "rds!cluster-0a1b2c3d-4e5f", "team/db_master+1=x@y"],
     ["", "has space", "a$b", "시크릿", "x" * 513, "other-env/postgresql/readonly", "x/mysql/action",
      "valkey/readonly", "OriginSecret-abc", ENV + "/postgresql/readonly", ENV + "/anything"]),
    ("db_users.readonly", ["example_env_ro", "ab", "a" + "b" * 31],
     ["", "a", "1abc", "Abc", "a-b", "a b", "계정", "a" * 33, "example_env_act"]),
    ("db_users.action", ["example_env_act", "x1"], ["", "_x", "x;y", "example_env_ro"]),
    ("network.subnet_ids", [[], [kit.SUBNETS["a"]], [f"subnet-{i:08x}" for i in range(6)]],
     [["subnet-xyz"], ["sn-0aaa0aaa"], [kit.SUBNETS["a"], kit.SUBNETS["a"]], [f"subnet-{i:08x}" for i in range(7)],
      ["subnet-0aaa0aaa0aaa0aaa0 "]]),
    ("metrics.amp_workspace_id", ["", kit.WORKSPACE, "ws-0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d"],
     ["ws 1", "ws;1", "-ws", "워크", "w" * 65]),
    ("metrics.label_mode", ["cluster_endpoint", "per_instance", "target_id"], ["", "auto", "PER_INSTANCE"]),
    ("metrics.redis_job", ["redis", "valkey_exporter-1", "r" * 128], ["", "redis job", "redis;x", "레디스", "r" * 129]),
    ("approval.iam_role_names", [[], ["OpsAdmin"], ["Ops.Admin+1@x_y-z=", "b"], ["r1", "r2", "r3", "r4", "r5"]],
     [[","], ["x,"], ["a,b"], ["운영자"], [""], ["a b"], ["a/b"], ["x" * 65], ["dup", "dup"],
      ["r1", "r2", "r3", "r4", "r5", "r6"], [ENV + "-console-web"]]),
    ("alarm_trigger", ["DISABLED", "ENABLED"], ["", "enabled", "ON"]),
    ("notify_email", ["", "ops+team@example.com", "a.b@mail.example.org"],
     ["ops%team@example.com", "ops team@example.com", "ops@example", "운영@example.com", "ops@example.com;x",
      "ops@example.com\n"]),
    # 서비스 조사를 꺼 둔 초안 (기본): 비어 있어도 되고, 남겨 둔 값의 모양은 본다
    ("app_services.environment", ["", "eks:example-eks/shop", "eks:a_b-1/ns-1"],
     ["shop", "eks:example-eks", "eks:example-eks/Shop", "eks:example-eks/shop,eks:example-eks/pay", "eks:a b/c",
      "ecs:example/shop", "eks:example-eks/shop;x"]),
    ("app_services.services", [[], ["shop-web"], ["shop-web", "shop-api"], ["A1", "x" * 59]],
     [["shop.web"], ["shop_web"], ["-shop"], [""], ["shop web"], ["x" * 60], ["서비스"], ["dup", "dup"], ["a;b"]]),
]
ACCEPTED = [(field, value) for field, good, _ in FIELD_TABLE for value in good]
REJECTED = [(field, value) for field, _, bad in FIELD_TABLE for value in bad]


def _apply(field, value):
    draft = kit.draft()
    if field == "db_users.readonly" and value == "example_env_act":
        return set_path(draft, field, value), "db_users.action"       # 같은 이름은 조치 계정 쪽에 오류를 단다
    return set_path(draft, field, value), field


@pytest.mark.parametrize("field,value", ACCEPTED, ids=[f"{f}={str(v)[:24]}" for f, v in ACCEPTED])
def test_model__field_accepts(field, value):
    draft, _ = _apply(field, value)
    _, errors = model.validate_draft(draft, kit.ctx())
    assert field not in fields(errors), errors


@pytest.mark.parametrize("field,value", REJECTED, ids=[f"{f}={str(v)[:24]}" for f, v in REJECTED])
def test_model__field_rejects(field, value):
    draft, wanted = _apply(field, value)
    stored, errors = model.validate_draft(draft, kit.ctx())
    assert fields(errors) == [wanted], errors
    assert all(set(e) == {"field", "message"} and e["message"] for e in errors)
    assert stored == draft            # 값 오류가 있는 초안도 그대로 돌려준다 (저장해서 마법사가 보여 준다)


def test_model__field_table_covers_every_draft_field():
    covered = {field for field, _, _ in FIELD_TABLE}
    leaves = set()
    for key, value in model.empty_draft().items():
        leaves |= {f"{key}.{sub}" for sub in value} if isinstance(value, dict) else {key}
    assert leaves - covered == {"databases.mysql", "master_secrets.mysql", "master_secrets.sqlserver",
                                "rerun_db_bootstrap", "app_services.enabled",        # 같은 규칙을 쓰는 형제 항목과 불리언
                                *(f"engines.{engine}" for engine in c.ENGINES),          # 쓰는 엔진 (불리언)
                                # 같은 엔진의 DB 를 더 고르는 두 목록: test_aideploy_more_action_dbs.py 가 본다
                                "more_action_dbs.databases", "more_action_dbs.master_secrets"}


def test_model__comma_in_a_role_name_gets_its_own_message():
    for names in ([","], ["x,"], ["a,b"], ["ok", "x,"]):
        _, errors = model.validate_draft(kit.draft(approval={"iam_role_names": names}), kit.ctx())
        assert [e["message"] for e in errors] == ["쉼표가 들어간 역할 이름은 승인자 목록에 쓸 수 없습니다"]


def test_model__patterns_are_ascii_and_never_use_word_class():
    import re
    for name in dir(model):
        value = getattr(model, name)
        if isinstance(value, re.Pattern):
            assert value.flags & re.ASCII and r"\w" not in value.pattern, name
    source = (CONSOLE / "aideploy" / "model.py").read_text(encoding="utf-8")
    assert ".fullmatch(" in source and "re.match(" not in source and "re.search(" not in source


# ───────────────────────────── 환경 이름에서 만드는 이름 ─────────────────────────────

@pytest.mark.parametrize("env", ["example-env", "9lives", "0", "-", "a", "x" * 24, "9" * 24, "a-b-c-d-e-f-g-h-i-j-k-l",
                                 "-lead", "trail-"])
def test_model__derived_names_fit_their_patterns_for_awkward_env_names(env):
    assert c.ENV_NAME_RE.fullmatch(env)
    assert model.HARNESS_RE.fullmatch(model.harness_name(env))
    for generation in (1, 2, 12, 345, 99999):
        users = model.default_db_users(env, generation)
        assert c.DB_USER_RE.fullmatch(users["readonly"]) and c.DB_USER_RE.fullmatch(users["action"]), users
        assert users["readonly"] != users["action"]
        assert users["readonly"].endswith("_ro" if generation == 1 else f"_ro_g{generation}")


def test_model__derived_names_examples():
    assert model.harness_name("example-env") == "example_env" and model.harness_name("9lives") == "h_9lives"
    assert model.default_db_users("example-env", 1) == {"readonly": "example_env_ro", "action": "example_env_act"}
    assert model.default_db_users("example-env", 2) == {"readonly": "example_env_ro_g2", "action": "example_env_act_g2"}
    assert model.default_db_users("9lives", 1)["readonly"] == "a_9lives_ro"
    assert model.default_db_users("x" * 24, 1)["action"] == "x" * 24 + "_act"
    assert model.host_role_name("example-env") == "example-env-console-web"


# ───────────────────────────── 승인자 접두사 ─────────────────────────────

@pytest.fixture(scope="module")
def frozen_parse_prefixes():
    return kit.load_by_path("frozen_workflow_identity", "ai-agent/workflow/src/identity.py").parse_prefixes


def test_model__approver_prefixes_are_never_empty_in_web_mode(frozen_parse_prefixes):
    inputs, errors = resolve()
    assert errors == []
    prefixes = inputs["resolved"]["approver_prefixes"]
    # 빈 목록은 콘솔 호스트 역할 하나가 된다: 템플릿이 같은 역할을 금지하므로 STS 승인 경로가 닫힌다
    assert prefixes == [kit.approver_prefix(ENV + "-console-web")]
    denied = kit.frozen_text("ai-agent/workflow/template.yaml")
    assert 'assumed-role/${EnvName}-console-web/"' in denied
    value = model.step_variables(inputs, kit.ctx())["workflow"]["ALLOWED_APPROVER_PREFIXES"]
    assert value and frozen_parse_prefixes(value) == prefixes


@pytest.mark.parametrize("names", [["OpsAdmin"], ["Ops.Admin+1@x_y-z=", "second-role"], ["a", "b", "c", "d", "e"]])
def test_model__approver_value_round_trips_through_the_frozen_parser(names, frozen_parse_prefixes):
    inputs, errors = resolve(kit.draft(approval={"iam_role_names": names}))
    assert errors == []
    value = model.step_variables(inputs, kit.ctx())["workflow"]["ALLOWED_APPROVER_PREFIXES"]
    assert frozen_parse_prefixes(value) == [kit.approver_prefix(name) for name in names]
    assert frozen_parse_prefixes(value) == model.frozen_split(value) == inputs["resolved"]["approver_prefixes"]
    for entry in frozen_parse_prefixes(value):
        assert entry.endswith("/") and ":assumed-role/" in entry and entry.count(",") == 0


@pytest.mark.parametrize("names", [[","], ["x,"], ["a,b"], ["운영자"], [""], ["a b"], [" lead"]])
def test_model__role_names_that_would_widen_approval_are_rejected(names, frozen_parse_prefixes):
    _, errors = model.validate_draft(kit.draft(approval={"iam_role_names": names}), kit.ctx())
    assert fields(errors) == ["approval.iam_role_names"]
    inputs, errors = resolve(kit.draft(approval={"iam_role_names": names}))
    assert "approval.iam_role_names" in fields(errors) and inputs["resolved"]["approver_prefixes"] == []
    # 만드는 함수 자체도 거절한다 (검증을 건너뛰고 불러도 넓어진 값이 나오지 않는다)
    with pytest.raises(ValueError):
        model.approver_prefixes(names, "aws", kit.ACCOUNT)
    # 이 이름을 그대로 이어 붙였다면 고정 파서가 무엇으로 읽었을지: 의도한 목록과 다르다
    naive = ",".join(kit.approver_prefix(name) for name in names)
    if "," in "".join(names):
        assert frozen_parse_prefixes(naive) != [kit.approver_prefix(name) for name in names]


def test_model__approver_prefixes_refuse_empty_list_and_bad_account():
    with pytest.raises(ValueError):
        model.approver_prefixes([], "aws", kit.ACCOUNT)
    for partition, account in (("aws", "1234"), ("aws", ""), ("aws", None), ("AWS", kit.ACCOUNT), ("aws,x", kit.ACCOUNT)):
        with pytest.raises(ValueError):
            model.approver_prefixes(["OpsAdmin"], partition, account)
    assert model.approver_prefixes(["OpsAdmin"], "aws-cn", kit.ACCOUNT)[0].startswith("arn:aws-cn:sts::")
    facts = kit.facts()
    facts["identity"]["account_id"] = None
    _, errors = resolve(facts=facts)
    assert fields(errors) == ["approval.iam_role_names"]


def test_model__host_role_is_never_an_approver():
    _, errors = resolve(kit.draft(approval={"iam_role_names": [ENV + "-console-web"]}))
    assert fields(errors) == ["approval.iam_role_names"]
    facts = kit.facts()
    facts["identity"]["role_name"] = "renamed-host-role"            # 실제 호스트 역할 이름이 다를 때도 막는다
    _, errors = resolve(kit.draft(approval={"iam_role_names": ["renamed-host-role"]}), facts)
    assert fields(errors) == ["approval.iam_role_names"]


def test_model__local_mode_needs_a_role_and_defaults_to_the_caller(frozen_parse_prefixes):
    ctx = kit.ctx("local")
    facts = kit.facts()
    facts["identity"]["role_name"] = "WorkstationAdmin"
    _, errors = resolve(kit.draft(), facts, ctx)
    assert fields(errors) == ["approval.iam_role_names"]
    draft = model.default_draft(ctx, facts, [])
    assert draft["approval"]["iam_role_names"] == ["WorkstationAdmin"]
    inputs, errors = resolve(draft, facts, ctx)
    assert errors == []
    variables = model.step_variables(inputs, ctx)["workflow"]
    assert frozen_parse_prefixes(variables["ALLOWED_APPROVER_PREFIXES"]) == [kit.approver_prefix("WorkstationAdmin")]
    assert not any(name.startswith("COGNITO_") for name in variables)      # 로컬 모드는 Cognito 변수를 넘기지 않는다
    assert model.default_draft(kit.ctx("web"), facts, [])["approval"]["iam_role_names"] == []


# ───────────────────────────── 마스터 시크릿 ─────────────────────────────

def _managed_facts():
    """PostgreSQL 클러스터의 마스터 시크릿을 RDS 가 관리한다 (이름에 '!' 가 있다)."""
    facts = kit.facts()
    name = "rds!cluster-0a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d"
    facts["databases"]["postgresql"][0]["managed_master_secret"] = name
    facts["secrets"].insert(0, kit.secret(name, "postgresql", "rds-managed"))
    return facts, name


def test_model__rds_managed_secret_arn_with_bang_is_accepted():
    facts, name = _managed_facts()
    assert model.default_draft(kit.ctx(), facts, [])["master_secrets"]["postgresql"] == name
    inputs, errors = resolve(kit.draft(master_secrets={"postgresql": name}), facts)
    assert errors == []
    arn = inputs["resolved"]["master_secret_arns"]["postgresql"]
    assert "!" in arn and arn == kit.secret_arn(name) and c.VALUE_RE.fullmatch(arn)
    assert model.step_variables(inputs, kit.ctx())["bootstrap"]["POSTGRESQL_MASTER_SECRET_ARN"] == arn
    assert inputs["resolved"]["typed_secrets"] == []


@pytest.mark.parametrize("name", ["dbops-unified/postgresql/readonly", "x/y/mysql/action", "sqlserver/action",
                                  "valkey/readonly", "OriginSecret-abc", ENV + "/postgresql/readonly", ENV + "/x"])
def test_model__denied_secret_names_are_rejected_even_when_they_exist(name):
    facts = kit.facts()
    facts["secrets"].append(kit.secret(name, None, "typed"))
    inputs, errors = resolve(kit.draft(master_secrets={"mysql": name}), facts)
    assert fields(errors) == ["master_secrets.mysql"] and "mysql" not in inputs["resolved"]["master_secret_arns"]
    assert model.typed_secret_names(kit.draft(master_secrets={"mysql": name}), facts) == [] or name.startswith(ENV + "/")


def test_model__typed_secret_is_flagged_and_listed_for_discovery():
    typed = "team/shared-db-master"
    draft = kit.draft(master_secrets={"sqlserver": typed})
    assert model.typed_secret_names(draft, kit.facts()) == [typed]
    assert model.typed_secret_names(kit.draft(), kit.facts()) == []
    _, errors = resolve(draft)                                   # 아직 조회하지 않았다: 찾을 수 없음
    assert fields(errors) == ["master_secrets.sqlserver"]
    facts = kit.facts()
    facts["secrets"].append(kit.secret(typed, None, "typed"))
    inputs, errors = resolve(draft, facts)
    assert errors == [] and inputs["resolved"]["typed_secrets"] == [typed]
    assert inputs["resolved"]["master_secret_arns"]["sqlserver"] == kit.secret_arn(typed)
    # 다른 엔진의 후보를 고른 것도 "직접 고른 것" 으로 표시한다
    inputs, errors = resolve(kit.draft(master_secrets={"mysql": kit.secret_name("postgresql")}))
    assert errors == [] and inputs["resolved"]["typed_secrets"] == [kit.secret_name("postgresql")]


def test_model__typed_secret_names_never_asks_discovery_for_denied_or_malformed_names():
    names = model.typed_secret_names(
        {"master_secrets": {"postgresql": "x/postgresql/readonly", "mysql": "has space", "sqlserver": "OriginSecret-1"}},
        kit.facts())
    assert names == []
    assert model.typed_secret_names(None, None) == [] and model.typed_secret_names({"master_secrets": "x"}, {}) == []


@pytest.mark.parametrize("change", [{"deleted": True}, {"kms": "customer"}, {"arn": None}, {"arn": "not-an-arn"},
                                     {"arn": "arn:aws:secretsmanager:x:y:secret:other-name-AbCdEf"},
                                     {"arn": kit.secret_arn(kit.secret_name("mysql")) + " x"},
                                     # 모양은 맞지만 고른 이름이 아닌 다른 시크릿을 가리키는 ARN
                                     {"arn": kit.secret_arn(kit.secret_name("postgresql"))},
                                     {"arn": kit.secret_arn(kit.secret_name("mysql") + "-extra")},
                                     {"arn": kit.secret_arn("team/other-master")}])
def test_model__unusable_master_secret_is_an_error(change):
    facts = kit.facts()
    facts["secrets"][1].update(change)
    inputs, errors = resolve(facts=facts)
    assert fields(errors) == ["master_secrets.mysql"] and "mysql" not in inputs["resolved"]["master_secret_arns"]


def test_model__aws_managed_kms_key_is_fine():
    facts = kit.facts()
    facts["secrets"][0]["kms"] = "aws-managed"
    assert resolve(facts=facts)[1] == []


@pytest.mark.parametrize("kms", [None, "", "unknown", "CUSTOMER", 7])
def test_model__master_secret_with_an_unclassified_kms_key_is_refused(kms):
    """어떤 키인지 확인하지 못한 시크릿은 고객 관리형 키와 같이 막는다 (받는 값은 default · aws-managed 뿐이다)."""
    facts = kit.facts()
    facts["secrets"][2]["kms"] = kms
    inputs, errors = resolve(facts=facts)
    assert fields(errors) == ["master_secrets.sqlserver"]
    assert "sqlserver" not in inputs["resolved"]["master_secret_arns"]
    assert model.USABLE_KMS == ("default", "aws-managed")


# ───────────────────────────── 접두사와 모드 (SPEC 3.3) ─────────────────────────────

def test_model__existing_is_the_default_when_a_complete_matching_export_set_exists():
    draft = model.default_draft(kit.ctx(), kit.facts(), [])
    assert (draft["infra_mode"], draft["infra_prefix"]) == ("existing", PREFIX)
    inputs, errors = resolve(kit.draft(infra_mode="", infra_prefix=""))
    resolved = inputs["resolved"]
    assert errors == [] and (resolved["infra_mode"], resolved["infra_prefix"]) == ("existing", PREFIX)
    assert resolved["existing_prefixes"] == [PREFIX] and resolved["prefix_locked"] is False
    assert resolved["subnet_ids"] == [kit.SUBNETS["a"], kit.SUBNETS["b"]]         # Export 가 정한 서브넷
    assert resolved["immutable"] == []


def test_model__longest_matching_prefix_wins():
    facts = kit.facts()
    facts["exports"].update({name.replace(PREFIX, "example", 1): value for name, value in kit.base_exports().items()})
    inputs, errors = resolve(kit.draft(infra_mode="", infra_prefix=""), facts)
    assert errors == [] and inputs["resolved"]["existing_prefixes"] == [PREFIX, "example"]
    assert inputs["resolved"]["infra_prefix"] == PREFIX
    inputs, errors = resolve(kit.draft(infra_prefix="example"), facts)             # 운영자가 다른 후보를 고른다
    assert errors == [] and inputs["resolved"]["infra_prefix"] == "example"


def test_model__published_is_the_default_without_exports():
    facts = kit.facts(exports="none")
    draft = model.default_draft(kit.ctx(), facts, [])
    assert (draft["infra_mode"], draft["infra_prefix"]) == ("published", PREFIX)
    assert draft["network"]["subnet_ids"] == [kit.SUBNETS["a"], kit.SUBNETS["b"]]     # NAT 경로가 있는 서브넷만
    inputs, errors = resolve(draft, facts)
    assert errors == [] and inputs["resolved"]["infra_mode"] == "published"
    assert inputs["resolved"]["existing_prefixes"] == []
    # 콘솔 자신의 접두사가 세 식별자의 접두사이면 그것을 제안한다
    assert model.suggested_published({e: facts["databases"][e][0] for e in kit.ENGINES}, facts,
                                     kit.ctx(console_infra_prefix="exam")) == "exam"


def test_model__operator_may_switch_to_published_with_a_free_prefix():
    """Export 가 다 있어 기본값이 existing 인 환경에서, 스택이 없는 동안 published 로 바꾼다 (실환경의 db-ai 경우)."""
    facts = kit.facts()
    inputs, errors = resolve(kit.published_draft("example"), facts)
    resolved = inputs["resolved"]
    assert errors == [] and (resolved["infra_mode"], resolved["infra_prefix"]) == ("published", "example")
    assert resolved["existing_prefixes"] == [PREFIX] and resolved["suggested_published"] == "example"
    assert model.deployer_parameters(inputs, kit.ctx(), deployment_id=kit.DEPLOYMENT_ID,
                                     job_token=kit.REQUEST_ID)["PublishInfraExports"] == "true"
    # 접두사를 비워 두면 서버가 비어 있는 접두사를 제안해서 쓴다
    inputs, errors = resolve(kit.published_draft(""), facts)
    assert errors == [] and inputs["resolved"]["infra_prefix"] == "example"
    # 그리고 다시 existing 으로 돌아올 수 있다
    inputs, errors = resolve(kit.draft(infra_mode="existing", infra_prefix=""), facts)
    assert errors == [] and inputs["resolved"]["infra_prefix"] == PREFIX


def test_model__published_with_a_taken_or_partial_export_set_is_rejected():
    _, errors = resolve(kit.published_draft(PREFIX))                 # 다섯 개가 모두 있는 접두사
    assert fields(errors) == ["infra_prefix"]
    partial = kit.facts(exports="none")
    partial["exports"] = {f"{PREFIX}-VpcId": {"value": kit.VPC, "stack_id": "x"}}       # 하나만 있다
    _, errors = resolve(kit.published_draft(PREFIX), partial)
    assert fields(errors) == ["infra_prefix"] and f"{PREFIX}-VpcId" in errors[0]["message"]
    inputs, errors = resolve(kit.published_draft("", infra_mode=""), partial)
    assert errors == [] and inputs["resolved"]["infra_mode"] == "published"
    assert inputs["resolved"]["infra_prefix"] == "example"           # 걸리는 이름이 없는 접두사로 내려간다
    _, errors = resolve(kit.draft(infra_mode="existing", infra_prefix=PREFIX), partial)
    assert fields(errors) == ["infra_mode"]                           # 부분 집합은 existing 후보가 아니다


@pytest.mark.parametrize("name,value", [
    (f"{PREFIX}-VpcId", "vpc-0ffffffffffffffff"), (f"{PREFIX}-postgresql-cluster-endpoint", "other.example.internal"),
    (f"{PREFIX}-sqlserver-endpoint", None), (f"{PREFIX}-PrivateSubnets", None),
])
def test_model__exports_that_do_not_match_the_selection_are_not_an_existing_candidate(name, value):
    facts = kit.facts()
    facts["exports"] = kit.base_exports(**{name: value})
    inputs, errors = resolve(kit.draft(), facts)
    assert inputs["resolved"]["existing_prefixes"] == [] and fields(errors) == ["infra_mode"]
    inputs, _ = resolve(kit.draft(infra_mode="", infra_prefix=""), facts)
    assert inputs["resolved"]["infra_mode"] == "published"


def test_model__existing_with_a_prefix_that_is_not_a_candidate_is_rejected():
    _, errors = resolve(kit.draft(infra_prefix="example"))
    assert fields(errors) == ["infra_prefix"]
    _, errors = resolve(kit.published_draft("other-db"), kit.facts(exports="none"))      # 공통 접두사가 아니다
    assert fields(errors) == ["infra_prefix"]


def test_model__no_common_prefix_of_three_characters_is_blocking():
    facts = kit.facts(exports="none")
    facts["databases"]["mysql"] = [kit.database("mysql", identifier="zz-mysql-cluster")]
    draft = kit.published_draft("", databases={"mysql": "zz-mysql-cluster"})
    inputs, errors = resolve(draft, facts)
    assert fields(errors) == ["databases"] and inputs["resolved"]["vpc_cidr"] is None
    facts["databases"]["mysql"] = [kit.database("mysql", identifier="ex-mysql-cluster")]      # 공통 접두사 "ex"
    _, errors = resolve(kit.published_draft("", databases={"mysql": "ex-mysql-cluster"}), facts)
    assert fields(errors) == ["databases"]
    assert model.common_prefix(["ab-1", "ab-2", "ab-"]) == "ab-" and model.common_prefix([]) == ""


def test_model__prefix_and_mode_are_locked_once_a_stack_exists():
    facts = kit.facts(stacks=kit.deployed())
    record = kit.record()
    inputs, errors = resolve(kit.draft(), facts, record=record)
    resolved = inputs["resolved"]
    assert errors == [] and resolved["prefix_locked"] is True
    assert resolved["immutable"] == list(model.IMMUTABLE_FIELDS) == [
        "engines", "databases", "infra_mode", "infra_prefix", "master_secrets", "db_users", "network"]
    # 잠긴 뒤에는 published 로도, 다른 접두사로도 바꿀 수 없다
    _, errors = resolve(kit.published_draft("example"), facts, record=record)
    assert {"infra_mode", "infra_prefix"} <= set(fields(errors))
    # 빈 값은 "기록된 값 그대로" 다
    inputs, errors = resolve(kit.draft(infra_mode="", infra_prefix=""), facts, record=record)
    assert errors == [] and inputs["resolved"]["infra_prefix"] == PREFIX
    # 스택이 하나만 남아 있어도 (실패한 배포) 잠긴다
    one = kit.facts(stacks={**{key: None for key in kit.STACK_KEYS}, "deployer": kit.deployer_stack(),
                            "appsignals_mcp": None})
    assert resolve(kit.draft(), one, record=record)[0]["resolved"]["prefix_locked"] is True
    # 지워진 스택은 스택이 아니다
    gone = kit.facts(stacks={**{key: None for key in kit.STACK_KEYS},
                             "deployer": kit.deployer_stack(status="DELETE_COMPLETE"), "appsignals_mcp": None})
    assert resolve(kit.draft(), gone, record=record)[0]["resolved"]["prefix_locked"] is False


def test_model__locked_values_come_from_the_deployer_stack_when_there_is_no_record():
    stacks = kit.deployed(deployer=kit.deployer_stack(mode="published", prefix="example"))
    facts = kit.facts(exports="none", stacks=stacks)
    inputs, errors = resolve(kit.published_draft(""), facts)
    assert errors == [] and inputs["resolved"]["infra_prefix"] == "example"
    assert inputs["resolved"]["infra_mode"] == "published" and inputs["resolved"]["prefix_locked"] is True


def test_model__prefix_options_for_the_inventory():
    options = model.prefix_options({e: kit.identifier(e) for e in kit.ENGINES}, kit.facts(), kit.ctx())
    assert options == {"existing": [PREFIX], "suggested_published": "example"}
    assert model.prefix_options({}, kit.facts(), kit.ctx()) == {"existing": [], "suggested_published": ""}


# ───────────────────────────── 바꿀 수 없는 입력 ─────────────────────────────

@pytest.mark.parametrize("path,value,facts_change", [
    ("databases.postgresql", "example-db-postgresql-two", "database"),
    ("master_secrets.mysql", "example-db/mysql/master2", "secret"),
    ("db_users.readonly", "another_ro", None),
    ("db_users.action", "another_act", None),
])
def test_model__immutable_input_that_differs_from_the_record_is_an_error(path, value, facts_change):
    facts = kit.facts(stacks=kit.deployed())
    if facts_change == "database":
        facts["databases"]["postgresql"].append(kit.database("postgresql", identifier=value))
    if facts_change == "secret":
        facts["secrets"].append(kit.secret(value, "mysql"))
    changed = set_path(kit.draft(), path, value)
    assert path in fields(resolve(changed, facts, record=kit.record())[1])
    # 스택이 없으면 같은 변경이 허용된다 (기록만 남아 있는 경우)
    assert path not in fields(resolve(changed, {**facts, "stacks": kit.facts()["stacks"]}, record=kit.record())[1])


def test_model__adopted_deployment_without_inputs_cannot_be_resolved_for_a_rerun():
    """입력 없이 가져온 배포는 무엇으로 만들었는지 모른다: 스택이 있는 동안에는 어떤 초안도 받아들이지 않는다.

    (대조할 기록이 없으므로 다른 DB · 다른 계정 이름의 초안이 "바꿀 수 없는 입력" 검사를 그냥 지나간다)
    """
    facts = kit.facts(stacks=kit.deployed())
    adopted = kit.record(inputs=None, recovered=True)
    other = kit.draft(db_users={"readonly": "another_ro", "action": "another_act"})
    for draft in (kit.draft(), other):
        inputs, errors = resolve(draft, facts, record=adopted)
        assert fields(errors) == ["databases"] and "다시 실행할 수 없습니다" in errors[0]["message"]
        with pytest.raises(ValueError):                      # 오류가 있는 입력으로는 계획도 요청도 만들지 않는다
            plan.build_request({"action": "deploy"}, {**inputs, "resolved": None}, facts, kit.ctx(), adopted,
                               request_id=kit.REQUEST_ID, requested_by=kit.BY, now=kit.NOW)
    # 같은 배포 id 의 기록에서 입력을 이어받은 경우와, 스택이 모두 없어진 뒤에는 막지 않는다
    assert resolve(kit.draft(), facts, record=kit.record(recovered=True))[1] == []
    assert resolve(other, kit.facts(), record=adopted)[1] == []


def test_model__mutable_inputs_may_change_while_stacks_exist():
    facts = kit.facts(stacks=kit.deployed())
    changed = kit.draft(alarm_trigger="ENABLED", notify_email="ops@example.com",
                        metrics={"label_mode": "per_instance", "redis_job": "valkey"},
                        approval={"iam_role_names": ["OpsAdmin"]})
    assert resolve(changed, facts, record=kit.record())[1] == []


def test_model__published_subnets_are_immutable_while_stacks_exist():
    stacks = kit.deployed(deployer=kit.deployer_stack(mode="published"))
    facts = kit.facts(exports="none", stacks=stacks)
    record = kit.record(infra_mode="published", inputs=kit.published_draft())
    assert resolve(kit.published_draft(), facts, record=record)[1] == []
    fewer = kit.published_draft(network={"subnet_ids": [kit.SUBNETS["a"]]})
    assert fields(resolve(fewer, facts, record=record)[1]) == ["network.subnet_ids"]


# ───────────────────────────── 이전 제거가 남긴 계정 이름 ─────────────────────────────

def test_model__user_names_retained_by_an_earlier_removal_are_refused():
    history = [kit.history_entry()]
    inputs, errors = resolve(history=history)
    assert fields(errors) == ["db_users.action", "db_users.readonly"]
    assert inputs["resolved"]["retained_user_names"] == ["example_env_ro", "example_env_act"]
    assert inputs["resolved"]["generation"] == 2
    # 두 번째 세대의 기본 이름은 _g2 가 붙어 겹치지 않는다
    draft = model.default_draft(kit.ctx(), kit.facts(), history)
    assert draft["db_users"] == {"readonly": "example_env_ro_g2", "action": "example_env_act_g2"}
    assert resolve(draft, history=history)[1] == []


def test_model__retained_names_on_other_endpoints_do_not_block():
    entry = kit.history_entry()
    for item in entry["retained"]["db_users"]:
        item["endpoint"] = "old-" + item["endpoint"]
    inputs, errors = resolve(history=[entry])
    assert errors == [] and inputs["resolved"]["retained_user_names"] == []
    assert model.retained_user_names([{"retained": None}, {}, "x", {"retained": {"db_users": [{"users": ["a"]}]}}],
                                     {"postgresql": "h"}) == []


# ───────────────────────────── DB · 네트워크 · 지표 ─────────────────────────────

def test_model__database_must_be_listed_and_eligible():
    _, errors = resolve(kit.draft(databases={"mysql": "example-db-mysql-other"}))
    assert fields(errors) == ["databases.mysql"]
    facts = kit.facts()
    facts["databases"]["postgresql"][0].update(eligible=False, reason="Aurora PostgreSQL 17 이상이 필요합니다")
    _, errors = resolve(facts=facts)
    assert [e for e in errors if e["field"] == "databases.postgresql"][0]["message"].startswith("Aurora PostgreSQL 17")
    facts = kit.facts()
    facts["databases"]["sqlserver"][0]["endpoint"] = "bad host;name"
    assert "databases.sqlserver" in fields(resolve(facts=facts)[1])


def test_model__endpoint_pattern_is_the_one_the_deployer_stack_accepts():
    """게시 모드에서 엔드포인트는 ai-deployer 스택의 파라미터가 된다: 받아들이는 모양이 그 AllowedPattern 과 같아야 한다."""
    assert model.HOST_RE.fullmatch("a" * 253) and not model.HOST_RE.fullmatch("a" * 254)
    for bad in ["", "-lead.example.internal", "trail.example.internal-", "a b", "a;b", "호스트.example.internal"]:
        assert not model.HOST_RE.fullmatch(bad), bad
    template = CONSOLE / "aideploy" / "deployer-stack.yaml"
    if not template.exists():
        pytest.skip("deployer-stack.yaml 은 다른 작업 묶음의 파일이다")
    text = template.read_text(encoding="utf-8")
    assert text.count(f'AllowedPattern: "^({model.HOST_RE.pattern.replace("(?:", "(")})?$"') == 3
    assert f'AllowedPattern: "^({model.VPC_RE.pattern})?$"' in text
    assert 'AllowedPattern: "^[a-z][a-z0-9-]{1,38}[a-z0-9]$"' in text       # = PREFIX_RE 이면서 하이픈으로 끝나지 않는다
    for prefix in ["abc", "a" * 40, "example-db", "ab", "example-", "a" * 41, "a-", "a--", "a1b"]:
        import re
        assert bool(re.fullmatch(r"[a-z][a-z0-9-]{1,38}[a-z0-9]", prefix)) == model.valid_prefix(prefix), prefix


def test_model__databases_in_two_vpcs_are_rejected():
    facts = kit.facts()
    facts["databases"]["mysql"][0]["vpc_id"] = "vpc-0ffffffffffffffff"
    assert "databases" in fields(resolve(facts=facts)[1])


def test_model__default_draft_preselects_only_a_single_eligible_candidate():
    facts = kit.facts()
    facts["databases"]["postgresql"].append(kit.database("postgresql", identifier="example-db-postgresql-two"))
    facts["databases"]["mysql"].append(kit.database("mysql", identifier="example-db-mysql-old", eligible=False))
    draft = model.default_draft(kit.ctx(), facts, [])
    assert draft["databases"] == {"postgresql": "", "mysql": kit.identifier("mysql"),
                                  "sqlserver": kit.identifier("sqlserver")}
    assert draft["master_secrets"]["postgresql"] == "" and draft["master_secrets"]["mysql"] == kit.secret_name("mysql")
    assert draft["infra_mode"] == "" and draft["infra_prefix"] == ""
    assert model.validate_draft(draft, kit.ctx())[0] == draft
    empty = model.default_draft(kit.ctx(), {}, None)
    assert empty["databases"] == {e: "" for e in kit.ENGINES} and empty["alarm_trigger"] == "DISABLED"
    assert empty["rerun_db_bootstrap"] is False and empty["notify_email"] == ""


def test_model__default_subnets_prefer_what_the_database_security_groups_admit():
    """게시 방식의 기본 서브넷: NAT 경로가 있는 프라이빗 서브넷 가운데 세 DB 의 보안 그룹이 받아 주는 것부터, 최대 6개.
    콘솔은 보안 그룹을 바꾸지 않으므로 받아 주지 않는 서브넷을 기본으로 고르면 첫 미리보기부터 P10 이 막는다."""
    def subnet(n: int, cidr: str, route: str = "nat", vpc: str = kit.VPC) -> dict:
        return {"id": f"subnet-0{n:07x}", "vpc_id": vpc, "az": kit.REGION + "abc"[n % 3], "cidr": cidr, "route": route}

    facts = kit.facts(exports="none")
    facts["subnets"] = [subnet(1, "100.64.31.0/24"), subnet(2, "100.64.11.0/24"), subnet(3, "100.64.1.0/24", "igw"),
                        subnet(4, "100.64.12.0/24"), subnet(5, "100.64.41.0/24", "none"),
                        subnet(6, "100.65.11.0/24", vpc="vpc-0ffffffffffffffff")]
    groups = {"postgresql": "sg-0aaa0aaa0aaa0aaa1", "mysql": "sg-0aaa0aaa0aaa0aaa2", "sqlserver": "sg-0aaa0aaa0aaa0aaa3"}
    for engine in kit.ENGINES:
        facts["databases"][engine][0]["security_group_ids"] = [groups[engine]]
    rule = lambda protocol, low, high, *cidrs: {"protocol": protocol, "from": low, "to": high,  # noqa: E731
                                                "cidrs": list(cidrs), "groups": []}
    facts["security_groups"] = {
        groups["postgresql"]: {"ingress": [rule("tcp", 5432, 5432, "100.64.11.0/24", "100.64.12.0/24", "100.64.31.0/24")]},
        groups["mysql"]: {"ingress": [rule("all", None, None, "100.64.8.0/21")]},            # 11, 12 는 들어가고 31 은 아니다
        groups["sqlserver"]: {"ingress": [rule("tcp", 1024, 2048, "100.64.11.0/24"), rule("tcp", 1433, 1433, "100.64.12.0/25"),
                                          rule("tcp", 1433, 1433, "100.64.12.128/25"), rule("tcp", 3306, 3306, "100.64.31.0/24")]},
    }
    selected = {engine: facts["databases"][engine][0] for engine in kit.ENGINES}
    # 세 보안 그룹이 모두 받는 것은 2 와 4 뿐이다 (1 은 MySQL·SQL Server 가 받지 않는다). 퍼블릭·경로 없음·다른 VPC 는 빠진다
    assert model.default_subnets(selected, facts) == [subnet(2, "")["id"], subnet(4, "")["id"]]
    draft = model.default_draft(kit.ctx(), facts, [])
    assert draft["infra_mode"] == "published" and draft["network"]["subnet_ids"] == [subnet(2, "")["id"], subnet(4, "")["id"]]
    inputs, errors = resolve(draft, facts)
    assert errors == [] and inputs["resolved"]["subnet_ids"] == draft["network"]["subnet_ids"]
    # 받아 주는 서브넷이 하나도 없으면 NAT 경로가 있는 서브넷을 그대로 낸다 (무엇이 빠졌는지는 P10 이 알려 준다)
    closed = kit.clone(facts)
    closed["security_groups"][groups["mysql"]] = {"ingress": [rule("tcp", 3306, 3306), {"protocol": "tcp", "from": 3306,
                                                  "to": 3306, "cidrs": [], "groups": ["sg-0ccc0ccc0ccc0ccc0"]}]}
    assert model.default_subnets(selected, closed) == [subnet(1, "")["id"], subnet(2, "")["id"], subnet(4, "")["id"]]
    # 여섯 개까지만 고른다 (받아 주는 것이 더 많아도, 하나도 없어도)
    many = kit.clone(facts)
    many["subnets"] = [subnet(n, f"100.64.{100 + n}.0/24") for n in range(1, 10)]
    assert model.default_subnets(selected, many) == [s["id"] for s in many["subnets"][:6]]      # 아무도 받지 않는다
    for group in groups.values():
        many["security_groups"][group] = {"ingress": [rule("all", None, None, kit.VPC_CIDR)]}
    assert model.default_subnets(selected, many) == [s["id"] for s in many["subnets"][:6]]      # 모두 받는다
    assert model.MAX_SUBNETS == 6
    # DB 를 다 고르지 않았거나 VPC 가 갈리면 고르지 않는다
    assert model.default_subnets({**selected, "mysql": None}, facts) == []
    assert model.default_subnets({**selected, "mysql": {**selected["mysql"], "vpc_id": "vpc-0ffffffffffffffff"}}, facts) == []
    assert model.default_subnets({}, facts) == [] and model.default_subnets(selected, {}) == []


def test_model__published_subnets_prioritize_two_admitted_availability_zones():
    facts = kit.facts(exports="none")
    ids = [f"subnet-0{n:07x}" for n in range(1, 5)]
    zones = ["a", "a", "b", "c"]
    facts["subnets"] = [{"id": subnet_id, "vpc_id": kit.VPC, "az": kit.REGION + zone,
                         "cidr": f"100.64.{n}.0/24", "route": "nat"}
                        for n, (subnet_id, zone) in enumerate(zip(ids, zones), 1)]
    port_rules = [{"protocol": "all", "cidrs": ["100.64.0.0/16"]}]
    for group in facts["security_groups"].values():
        group["ingress"] = port_rules
    selected = {engine: facts["databases"][engine][0] for engine in kit.ENGINES}
    assert model.default_subnets(selected, facts) == [ids[0], ids[2], ids[1], ids[3]]
    facts["subnets"].reverse()
    assert model.default_subnets(selected, facts) == [ids[0], ids[2], ids[1], ids[3]]
    for group in facts["security_groups"].values():
        group["ingress"] = [{"protocol": "all", "cidrs": ["100.64.1.0/24"]}]
    assert model.default_subnets(selected, facts) == [ids[0]]
    for group in facts["security_groups"].values():
        group["ingress"] = [{"protocol": "all", "cidrs": ["100.64.1.0/24", "100.64.2.0/24"]}]
    assert model.default_subnets(selected, facts) == ids[:2]
    for group in facts["security_groups"].values():
        group["ingress"] = []
    assert model.default_subnets(selected, facts) == ids


@pytest.mark.parametrize("admitted", [2, 1, 0])
def test_model__prefix_default_draft_uses_only_admitted_subnets_until_none_are_available(admitted):
    facts = kit.facts(exports="none")
    private = [subnet for subnet in facts["subnets"] if subnet["route"] == "nat"]
    for group in facts["security_groups"].values():
        group["ingress"] = [{"protocol": "all", "cidrs": [subnet["cidr"] for subnet in private[:admitted]]}]
    expected = [subnet["id"] for subnet in (private[:admitted] or private)]
    selected = {engine: facts["databases"][engine][0] for engine in kit.ENGINES}
    assert model.default_subnets(selected, facts) == expected
    draft = model.default_draft(kit.ctx(), facts, [])
    assert draft["target_source"] == "prefix" and draft["infra_mode"] == "published"
    assert draft["network"]["subnet_ids"] == expected
    inputs, errors = resolve(draft, facts)
    assert errors == [] and inputs["resolved"]["subnet_ids"] == expected


def test_model__published_subnets_must_be_in_the_database_vpc():
    facts = kit.facts(exports="none")
    _, errors = resolve(kit.published_draft(network={"subnet_ids": []}), facts)
    assert fields(errors) == ["network.subnet_ids"]
    _, errors = resolve(kit.published_draft(network={"subnet_ids": ["subnet-0ddd0ddd0ddd0ddd0"]}), facts)
    assert fields(errors) == ["network.subnet_ids"]
    facts["subnets"].append({"id": "subnet-0ddd0ddd0ddd0ddd0", "vpc_id": "vpc-0ffffffffffffffff", "az": "x",
                             "cidr": "100.65.0.0/24", "route": "nat"})
    _, errors = resolve(kit.published_draft(network={"subnet_ids": ["subnet-0ddd0ddd0ddd0ddd0"]}), facts)
    assert fields(errors) == ["network.subnet_ids"]
    # existing 모드에서는 초안의 서브넷을 보지 않는다
    inputs, errors = resolve(kit.draft(network={"subnet_ids": ["subnet-0ddd0ddd0ddd0ddd0"]}))
    assert errors == [] and inputs["resolved"]["subnet_ids"] == [kit.SUBNETS["a"], kit.SUBNETS["b"]]


def test_model__vpc_cidr_is_the_one_block_that_holds_lambda_and_database_subnets():
    facts = kit.facts()
    facts["vpcs"][kit.VPC]["cidrs"] = ["100.65.0.0/16", kit.VPC_CIDR]
    inputs, errors = resolve(facts=facts)
    assert errors == [] and inputs["resolved"]["vpc_cidr"] == kit.VPC_CIDR
    assert model.step_variables(inputs, kit.ctx())["bootstrap"]["VPC_CIDR"] == kit.VPC_CIDR
    facts["subnets"][1]["cidr"] = "100.65.12.0/24"                    # 두 CIDR 블록에 걸쳐 있다
    inputs, errors = resolve(facts=facts)
    assert fields(errors) == ["network.subnet_ids"] and inputs["resolved"]["vpc_cidr"] is None
    facts = kit.facts()
    facts["vpcs"][kit.VPC]["cidrs"] = ["100.64.0.0/16; rm -rf /", "nonsense"]
    assert fields(resolve(facts=facts)[1]) == ["network.subnet_ids"]


def test_model__exported_subnet_list_must_be_plain_subnet_ids():
    facts = kit.facts()
    facts["exports"][f"{PREFIX}-PrivateSubnets"]["value"] = f"{kit.SUBNETS['a']}, {kit.SUBNETS['b']}"     # 공백
    assert fields(resolve(facts=facts)[1]) == ["network.subnet_ids"]


def test_model__amp_workspace_is_forced_by_alias_and_otherwise_chosen():
    inputs, errors = resolve(kit.draft(metrics={"amp_workspace_id": ""}))
    assert errors == [] and inputs["resolved"]["amp_workspace_id"] == kit.WORKSPACE and inputs["resolved"]["amp_forced"]
    facts = kit.facts()
    facts["amp_workspaces"] = [{"id": "ws-other", "alias": "team-amp", "status": "ACTIVE"},
                               {"id": "ws-none", "alias": None, "status": "ACTIVE"}]
    inputs, errors = resolve(kit.draft(metrics={"amp_workspace_id": ""}), facts)
    assert errors == [] and inputs["resolved"]["amp_workspace_id"] == "" and not inputs["resolved"]["amp_forced"]
    assert "AMP_WORKSPACE_ID" not in model.step_variables(inputs, kit.ctx())["gateway"]
    inputs, errors = resolve(kit.draft(metrics={"amp_workspace_id": "ws-other"}), facts)
    assert errors == [] and inputs["resolved"]["amp_workspace_id"] == "ws-other"
    _, errors = resolve(kit.draft(metrics={"amp_workspace_id": "ws-unlisted"}), facts)
    assert fields(errors) == ["metrics.amp_workspace_id"]
    assert model.forced_amp_workspace(facts, "") == "" and model.forced_amp_workspace(None, PREFIX) == ""


def test_model__master_username_only_when_all_three_agree():
    assert resolve()[0]["resolved"]["master_username"] == "dbadmin"
    facts = kit.facts()
    facts["databases"]["postgresql"][0]["master_username"] = "postgres"
    inputs, errors = resolve(facts=facts)
    assert errors == [] and inputs["resolved"]["master_username"] is None
    assert "MASTER_USERNAME" not in model.step_variables(inputs, kit.ctx())["bootstrap"]
    for engine in kit.ENGINES:
        facts["databases"][engine][0]["master_username"] = "odd name;x"
    assert resolve(facts=facts)[0]["resolved"]["master_username"] is None


def test_model__run_version_and_generation():
    assert resolve()[0]["resolved"]["run_version"] == 1
    assert resolve(kit.draft(rerun_db_bootstrap=True))[0]["resolved"]["run_version"] == 1       # 첫 배포
    facts = kit.facts(stacks=kit.deployed())
    assert resolve(kit.draft(), facts, record=kit.record(run_version=3))[0]["resolved"]["run_version"] == 3
    again = resolve(kit.draft(rerun_db_bootstrap=True), facts, record=kit.record(run_version=3))[0]
    assert again["resolved"]["run_version"] == 4
    assert model.step_variables(again, kit.ctx())["bootstrap"]["RUN_VERSION"] == "4"
    assert resolve(kit.draft(), facts, record=kit.record(generation=5))[0]["resolved"]["generation"] == 5


ONE_ENV = kit.appsignals_stack("true", "eks:example-eks/shop")


@pytest.mark.parametrize("stack,workflow,branch,want_case,want_env,want_blocked", [
    (None, True, None, "no_stack", None, False),                                   # MCP 스택 없음
    (None, True, True, "no_stack", None, False),                                   # … 워크플로에 분기가 남아 있어도 넘기지 않는다
    (ONE_ENV, True, True, "kept", "eks:example-eks/shop", False),                  # 분기가 있고 환경이 하나: 그대로 둔다
    (ONE_ENV, True, False, "absent", None, False),                                 # 대상은 켜졌지만 워크플로에는 분기가 없다
    (ONE_ENV, True, None, "unknown", None, True),                                  # 분기가 있는지 확인하지 못했다
    (ONE_ENV, True, "yes", "unknown", None, True),                                 # 참·거짓이 아닌 값도 모르는 것이다
    (kit.appsignals_stack("false", "eks:example-eks/shop"), True, True, "unpreservable", None, True),     # 대상이 꺼져 있다
    (kit.appsignals_stack("true", "eks:example-eks/shop,eks:example-eks/pay"), True, True, "unpreservable", None, True),
    (kit.appsignals_stack("false", "eks:example-eks/shop"), True, False, "absent", None, False),          # 지킬 분기가 없다
    (kit.appsignals_stack("false", "eks:example-eks/shop"), False, None, "first_deploy", None, False),    # workflow 를 처음 만든다
    (ONE_ENV, False, True, "first_deploy", None, False),                           # 처음 만들 때는 분기를 켜지 않는다
])
def test_model__application_signals_branch_follows_the_deployed_workflow(stack, workflow, branch, want_case, want_env,
                                                                        want_blocked):
    """넘길지 말지는 지금 배포된 워크플로에 분기가 있는지로 정한다. MCP 스택의 파라미터만으로 분기를 켜지 않는다."""
    stacks = kit.deployed(appsignals_mcp=stack)
    if not workflow:
        stacks["workflow"] = None
    facts = kit.facts(stacks=stacks, workflow_app_branch=branch)
    assert model.app_signals_state(facts) == {"mcp_stack": stack is not None, "case": want_case, "environment": want_env,
                                              "blocked": want_blocked}
    inputs, errors = resolve(kit.draft(), facts, record=kit.record(stacks=stacks))
    assert errors == []
    assert inputs["resolved"]["app_signals_environment"] == want_env
    assert inputs["resolved"]["app_signals_blocked"] is want_blocked and inputs["resolved"]["app_signals_case"] == want_case
    variables = model.step_variables(inputs, kit.ctx())["workflow"]
    assert variables.get("APP_SIGNALS_ENVIRONMENT") == want_env
    # Facts 에 그 값이 없는 (이전 모양의) 조회 결과도 모르는 것으로 본다
    del facts["workflow_app_branch"]
    assert model.app_signals_state(facts)["case"] == (want_case if want_case in ("no_stack", "first_deploy") else "unknown")


# ───────────────────────────── 서비스 조사 (선택) ─────────────────────────────

APP_ENV, APP_NAMES = kit.APP_ENVIRONMENT, kit.APP_SERVICES
TOOL_STACK = ENV + "-appsignals-mcp"


def owned_tool_facts(**over):
    """이 콘솔이 "서비스 조사" 로 만든 도구 스택이 있는 환경과 그 기록. → (facts, record)"""
    stacks = kit.deployed(appsignals_mcp=kit.owned_appsignals_stack())
    facts = kit.facts(stacks=stacks, workflow_app_branch=True, **over)
    return facts, kit.record(stacks=stacks, inputs=kit.draft(app_services=kit.app_option()))


def test_model__service_option_is_off_by_default_and_checked_when_on():
    assert model.empty_draft()["app_services"] == {"enabled": False, "environment": "", "services": []}
    on = kit.draft(app_services=kit.app_option())
    assert model.validate_draft(on, kit.ctx()) == (on, [])
    for change, field in [({"environment": ""}, "app_services.environment"),       # 켰으면 환경과 서비스가 있어야 한다
                          ({"services": []}, "app_services.services"),
                          ({"environment": "shop"}, "app_services.environment"),
                          ({"environment": APP_ENV + ",eks:example-eks/pay"}, "app_services.environment"),   # 환경은 하나다
                          ({"services": ["shop.web"]}, "app_services.services"),    # 점·밑줄은 대상 ID 가 될 수 없다
                          ({"services": ["shop_web"]}, "app_services.services"),
                          ({"services": ["shop-web", "shop-web"]}, "app_services.services")]:
        draft = kit.draft(app_services={**kit.app_option(), **change})
        stored, errors = model.validate_draft(draft, kit.ctx())
        assert fields(errors) == [field] and stored == draft, (change, errors)
    # 꺼 둔 동안에는 비어 있어도 된다. 남겨 둔 값의 모양은 본다 (다시 켰을 때 그대로 쓰인다)
    off = kit.draft(app_services=kit.app_option(enabled=False))
    assert model.validate_draft(off, kit.ctx())[1] == []
    assert fields(model.validate_draft(kit.draft(app_services={"services": ["a b"]}), kit.ctx())[1]) == ["app_services.services"]
    # 21개는 목록의 모양 오류다 (저장하지 않는다)
    with pytest.raises(model.DraftShapeError):
        model.validate_draft(kit.draft(app_services={**kit.app_option(), "services": [f"s{i}" for i in range(21)]}), kit.ctx())
    twenty = kit.draft(app_services={**kit.app_option(), "services": [f"s{i}" for i in range(c.MAX_APP_SERVICES)]})
    assert model.validate_draft(twenty, kit.ctx())[1] == []


def test_model__service_candidates_keep_only_what_can_become_a_target():
    assert model.service_candidates({}) is None and model.service_candidates({"app_services": None}) is None
    assert model.service_candidates(None) is None and model.service_candidates({"app_services": "x"}) is None
    assert model.service_candidates({"app_services": []}) == []
    rows = [{"environment": "eks:example-eks/shop", "services": ["shop-web", "shop.internal", "shop-api", "shop-web", 7]},
            {"environment": "eks:example-eks/Pay", "services": ["pay-api"]},          # 환경 모양이 아니다
            {"environment": "eks:example-eks/ops", "services": ["ops_tool", ""]},     # 쓸 수 있는 이름이 없다
            {"environment": "eks:example-eks/api", "services": ["gateway"]}, "broken", {"services": ["x"]}]
    assert model.service_candidates({"app_services": rows}) == [
        {"environment": "eks:example-eks/api", "namespace": "api", "services": ["gateway"]},
        {"environment": "eks:example-eks/shop", "namespace": "shop", "services": ["shop-api", "shop-web"]}]


def test_model__service_choices_keep_what_this_deployment_already_investigates():
    """요청이 한동안 없던 서비스가 보고 목록에서 빠졌다고 다른 까닭의 재배포가 막히면 안 된다."""
    facts, record = owned_tool_facts()
    kept = [{"environment": APP_ENV, "namespace": "shop", "services": ["shop-api", "shop-web"]}]
    assert facts["app_services"] == [] and model.service_choices(facts, kit.ctx(), record) == kept
    facts["app_services"] = None                                  # 조회하지 못해도 쓰고 있는 것은 남는다
    assert model.service_choices(facts, kit.ctx(), record) == kept
    facts["app_services"] = [{"environment": APP_ENV, "services": ["shop-cart"]},
                             {"environment": "eks:example-eks/pay", "services": ["pay-api"]}]
    assert model.service_choices(facts, kit.ctx(), record) == [
        {"environment": "eks:example-eks/pay", "namespace": "pay", "services": ["pay-api"]},
        {"environment": APP_ENV, "namespace": "shop", "services": ["shop-api", "shop-cart", "shop-web"]}]
    # 기록의 선택을 더하는 것은 이 콘솔의 도구 스택이 있을 때뿐이다
    reported = model.service_candidates(facts)
    for stack in (None, kit.appsignals_stack()):                  # 없음, 다른 방법으로 만든 스택
        other = {**facts, "stacks": {**facts["stacks"], "appsignals_mcp": stack}}
        assert model.service_choices(other, kit.ctx(), record) == reported
    assert model.service_choices(facts, kit.ctx(), None) == reported                      # 기록이 없다 (unclaimed)
    off = {**record, "inputs": kit.draft(app_services=kit.app_option(enabled=False))}
    assert model.service_choices(facts, kit.ctx(), off) == reported
    assert model.service_choices(facts, kit.ctx(), {**record, "inputs": None}) == reported
    assert model.service_choices({**facts, "app_services": None}, kit.ctx(), off) is None


def _option(draft, facts, record=None):
    return model.service_option(draft, facts, kit.ctx(), record)


def test_model__service_option_decides_what_this_deployment_does_with_the_tool_stack():
    on, off = kit.draft(app_services=kit.app_option()), kit.draft()
    reported = kit.facts(app_services=kit.reported())
    empty = {"environment": None, "namespace": None, "services": [], "errors": []}
    # 꺼져 있고 이 콘솔의 도구 스택도 없다: 아무것도 하지 않는다 (다른 방법으로 만든 스택은 읽기만 한다)
    assert _option(off, reported) == {"mode": None, "owner": "absent", **empty}
    elsewhere = kit.facts(stacks=kit.deployed(appsignals_mcp=kit.appsignals_stack()), app_services=kit.reported())
    assert _option(off, elsewhere, kit.record()) == {"mode": None, "owner": "external", **empty}
    # 켜져 있고 스택이 없다: 만든다
    assert _option(on, reported) == {"mode": "deploy", "owner": "absent", "environment": APP_ENV, "namespace": "shop",
                                     "services": APP_NAMES, "errors": []}
    # 이 콘솔의 도구 스택이 있다: 켜져 있으면 고치고, 꺼져 있으면 지운다
    facts, record = owned_tool_facts(app_services=kit.reported())
    assert _option(on, facts, record)["mode"] == "deploy" and _option(on, facts, record)["owner"] == "owned"
    assert _option(off, facts, record) == {"mode": "remove", "owner": "owned", **empty}
    one = kit.draft(app_services=kit.app_option(services=["shop-web"]))
    assert _option(one, facts, record)["services"] == ["shop-web"]                        # 고른 순서와 수 그대로
    assert _option(None, kit.facts())["mode"] is None and _option({}, kit.facts())["mode"] is None


@pytest.mark.parametrize("label,draft_change,facts_change,field,message", [
    ("made elsewhere", {}, {"stacks": kit.deployed(appsignals_mcp=kit.appsignals_stack())}, "app_services.enabled",
     model.MSG_APP_FOREIGN.format(name=TOOL_STACK)),
    ("not in this console's record", {}, {"stacks": kit.deployed(appsignals_mcp=kit.owned_appsignals_stack(serial="b2"))},
     "app_services.enabled", model.MSG_APP_FOREIGN.format(name=TOOL_STACK)),
    ("unreadable", {}, {"app_services": None}, "app_services.enabled", model.MSG_APP_UNREAD),
    ("nothing reported", {}, {"app_services": []}, "app_services.enabled", model.MSG_APP_NONE),
    ("another environment", {"environment": "eks:example-eks/pay"}, {}, "app_services.environment", None),
    ("another cluster", {"environment": "eks:other-eks/shop"}, {}, "app_services.environment", None),
    ("service not reported", {"services": ["shop-web", "shop-cart"]}, {}, "app_services.services", None),
])
def test_model__service_option_that_cannot_be_used_is_an_error_and_does_nothing(label, draft_change, facts_change,
                                                                               field, message):
    draft = kit.draft(app_services={**kit.app_option(), **draft_change})
    facts = kit.facts(**{"app_services": kit.reported(), **facts_change})
    record = kit.record(stacks={**kit.deployed(), "appsignals_mcp": kit.owned_appsignals_stack(serial="a1")}) \
        if label == "not in this console's record" else (kit.record() if "stacks" in facts_change else None)
    found = _option(draft, facts, record)
    assert found["mode"] is None and found["environment"] is None and found["services"] == []
    assert [e["field"] for e in found["errors"]] == [field]
    if message:
        assert found["errors"][0]["message"] == message and TOOL_STACK in model.MSG_APP_FOREIGN.format(name=TOOL_STACK)
    inputs, errors = resolve(draft, facts, record=record)
    assert fields(errors) == [field]
    assert inputs["resolved"]["app_services"] == {"mode": None, "environment": None, "namespace": None, "services": []}
    assert "shop-cart" not in json.dumps([e["message"] for e in errors])                  # 문장에 값이 없다


def test_model__resolve_hands_the_chosen_environment_to_the_tool_and_the_workflow():
    draft = kit.draft(app_services=kit.app_option())
    inputs, errors = resolve(draft, kit.facts(app_services=kit.reported()))
    resolved = inputs["resolved"]
    assert errors == [] and model.draft_of(inputs) == draft
    assert resolved["app_services"] == {"mode": "deploy", "environment": APP_ENV, "namespace": "shop", "services": APP_NAMES}
    assert (resolved["app_signals_environment"], resolved["app_signals_blocked"], resolved["app_signals_case"]) \
        == (APP_ENV, False, "console")
    variables = model.step_variables(inputs, kit.ctx())
    assert list(variables) == [*c.STACK_KEYS, c.APPSIGNALS_KEY]
    assert variables[c.APPSIGNALS_KEY] == {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX, "APP_SIGNALS_ENVIRONMENT": APP_ENV,
                                           "APP_SIGNALS_SERVICES": "shop-api,shop-web"}
    assert variables["workflow"]["APP_SIGNALS_ENVIRONMENT"] == APP_ENV
    model.assert_variables(variables)
    # 옵션이 꺼져 있고 도구 스택도 없으면 그 단계가 없다
    plain, _ = resolve(kit.draft(), kit.facts(app_services=kit.reported()))
    assert plain["resolved"]["app_services"]["mode"] is None and plain["resolved"]["app_signals_case"] == "no_stack"
    assert list(model.step_variables(plain, kit.ctx())) == list(c.STACK_KEYS)


@pytest.mark.parametrize("branch", [True, False, None])
def test_model__an_owned_tool_stack_is_decided_by_the_option_not_by_the_deployed_workflow(branch):
    """이 콘솔이 만든 도구 스택은 옵션이 맡는다: 배포된 워크플로를 읽지 못해도 막지 않는다 (다른 방법으로 켠 분기를
    지키는 규칙은 그 스택이 이 콘솔의 것이 아닐 때만 쓴다)."""
    facts, record = owned_tool_facts(app_services=kit.reported())
    facts["workflow_app_branch"] = branch
    on, errors = resolve(kit.draft(app_services=kit.app_option()), facts, record=record)
    assert errors == [] and on["resolved"]["app_services"]["mode"] == "deploy"
    assert (on["resolved"]["app_signals_environment"], on["resolved"]["app_signals_blocked"]) == (APP_ENV, False)
    off, errors = resolve(kit.draft(), facts, record=record)
    assert errors == []
    assert off["resolved"]["app_services"] == {"mode": "remove", "environment": None, "namespace": None, "services": []}
    assert (off["resolved"]["app_signals_environment"], off["resolved"]["app_signals_blocked"],
            off["resolved"]["app_signals_case"]) == (None, False, "console_remove")
    variables = model.step_variables(off, kit.ctx())
    assert variables[c.APPSIGNALS_KEY] == {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX}      # 지우기만 한다
    assert "APP_SIGNALS_ENVIRONMENT" not in variables["workflow"]                         # 분기를 뺀 워크플로
    model.assert_variables(variables)


def test_model__a_broken_selection_is_reported_once_and_the_tool_stack_is_not_consulted():
    draft = kit.draft(app_services={**kit.app_option(), "services": ["shop.web"]})
    inputs, errors = resolve(draft, kit.facts(app_services=kit.reported()))
    assert fields(errors) == ["app_services.services"] and inputs["resolved"]["app_services"]["mode"] is None


def test_model__assert_variables_checks_the_optional_step_against_the_workflow():
    inputs, _ = resolve(kit.draft(app_services=kit.app_option()), kit.facts(app_services=kit.reported()))
    good = model.step_variables(inputs, kit.ctx())
    key = c.APPSIGNALS_KEY
    model.assert_variables(good)
    changes = [
        (key, "APP_SIGNALS_ENVIRONMENT", "eks:example-eks/pay"),             # 워크플로와 다른 환경
        ("workflow", "APP_SIGNALS_ENVIRONMENT", "eks:example-eks/pay"),
        ("workflow", "APP_SIGNALS_ENVIRONMENT", None),                       # 도구는 붙는데 분기는 없다
        (key, "APP_SIGNALS_ENVIRONMENT", APP_ENV + ",eks:example-eks/pay"),  # 환경은 하나다
        (key, "APP_SIGNALS_SERVICES", "shop.web"), (key, "APP_SIGNALS_SERVICES", "shop-web,shop-web"),
        (key, "APP_SIGNALS_SERVICES", ",".join(f"s{i}" for i in range(21))), (key, "APP_SIGNALS_SERVICES", None),
        (key, "APP_SIGNALS_SERVICES", "shop web"), (key, "APP_SIGNALS_SERVICES", 3),
        (key, "ENV_NAME", None), (key, "INFRA_PREFIX", None), (key, "ENV_NAME", "Bad Env"),
        (key, "AMP_WORKSPACE_ID", "ws-1"), (key, "AWS_SECRET_ACCESS_KEY", "x"),
    ]
    for step, name, value in changes:
        bad = copy.deepcopy(good)
        if value is None:
            del bad[step][name]
        else:
            bad[step][name] = value
        with pytest.raises(ValueError):
            model.assert_variables(bad)
    # 지우는 단계: 공통 변수만 있고, 워크플로에는 환경을 넘기지 않는다
    removing = copy.deepcopy(good)
    removing[key] = {"ENV_NAME": ENV, "INFRA_PREFIX": PREFIX}
    with pytest.raises(ValueError):
        model.assert_variables(removing)                                     # 워크플로에 환경이 남아 있다
    del removing["workflow"]["APP_SIGNALS_ENVIRONMENT"]
    model.assert_variables(removing)
    # 그 단계가 없으면 워크플로의 환경은 예전 규칙대로 있을 수도 없을 수도 있다
    plain = {step: env for step, env in good.items() if step != key}
    model.assert_variables(plain)
    with pytest.raises(ValueError):
        model.assert_variables({**plain, "appsignals": good[key]})


# ───────────────────────────── 브라우저로 나가는 값 ─────────────────────────────

def test_model__scrub_replaces_the_account_id_everywhere():
    value = {"a": kit.secret_arn("x"), "list": [kit.ACCOUNT, {"k-" + kit.ACCOUNT: (kit.ACCOUNT, 5)}], "n": 12, "b": True,
             "none": None}
    out = model.scrub(value, kit.ACCOUNT)
    assert kit.ACCOUNT not in json.dumps(out) and out["n"] == 12 and out["b"] is True and out["none"] is None
    assert out["a"] == kit.secret_arn("x").replace(kit.ACCOUNT, "***") and out["list"][1] == {"k-***": ["***", 5]}
    assert kit.ACCOUNT in json.dumps(value)                      # 원본은 바꾸지 않는다
    assert model.scrub(value, "") is value and model.scrub(value, None) is value


def test_model__resolve_does_not_change_its_arguments():
    draft, facts, record, history = kit.draft(), kit.facts(stacks=kit.deployed()), kit.record(), [kit.history_entry()]
    before = copy.deepcopy((draft, facts, record, history))
    model.resolve(draft, facts, kit.ctx(), record, history)
    model.default_draft(kit.ctx(), facts, history)
    assert (draft, facts, record, history) == before


# ───────────────────────────── 스크립트로 가는 값의 마지막 확인 ─────────────────────────────

def test_model__resolve_raises_when_a_script_value_is_outside_the_value_pattern():
    """항목 오류로 잡히지 않는 경로(콘솔 설정에서 오는 값)도 기록·요청을 쓰기 전에 막는다."""
    ctx = kit.ctx()
    ctx["cognito"]["user_pool_id"] = "pool id; curl example.internal"
    with pytest.raises(ValueError) as caught:
        resolve(ctx=ctx)
    assert "curl" not in str(caught.value) and "COGNITO_USER_POOL_ID" in str(caught.value)
    ctx = kit.ctx()
    ctx["cognito"]["approver_group"] = "그룹"
    with pytest.raises(ValueError):
        resolve(ctx=ctx)
    with pytest.raises(ValueError):
        resolve(ctx=kit.ctx(env_name="Bad Env"))


def test_model__assert_variables_refuses_names_outside_the_allow_list():
    inputs, _ = resolve()
    good = model.step_variables(inputs, kit.ctx())
    model.assert_variables(good)
    for step, name, value in [("harness", "MODEL_ID", "x"), ("harness", "INFERENCE_PROFILE_MODEL_NAME", "x"),
                              ("workflow", "WORKSHOP_GRADE", "gold"), ("bootstrap", "MASTER_PASSWORD_SECRET_NAME", "x"),
                              ("gateway", "HARNESS_NAME", "x"), ("executor", "AWS_SECRET_ACCESS_KEY", "x"),
                              ("workflow", "REDIS_JOB", "a b"), ("workflow", "NOTIFY_EMAIL", "a%b@example.com"),
                              ("bootstrap", "RUN_VERSION", 2), ("workflow", "ALARM_TRIGGER_STATE", "MAYBE"),
                              ("workflow", "ALLOWED_APPROVER_PREFIXES", "x,"), ("harness", "HARNESS_NAME", "9bad"),
                              ("bootstrap", "READONLY_USERNAME", "Bad-Name")]:
        bad = copy.deepcopy(good)
        bad[step][name] = value
        with pytest.raises(ValueError):
            model.assert_variables(bad)
    for step, name in [("workflow", "ALARM_TRIGGER_STATE"), ("workflow", "ALLOWED_APPROVER_PREFIXES"),
                       ("bootstrap", "VPC_CIDR"), ("bootstrap", "MYSQL_MASTER_SECRET_ARN"), ("harness", "HARNESS_NAME"),
                       ("executor", "ENV_NAME"), ("gateway", "INFRA_PREFIX"), ("workflow", "COGNITO_CLIENT_ID")]:
        bad = copy.deepcopy(good)
        del bad[step][name]
        with pytest.raises(ValueError):
            model.assert_variables(bad)
    with pytest.raises(ValueError):
        model.assert_variables({**good, "extra": {}})
    with pytest.raises(ValueError):
        model.assert_values({"VpcId": "vpc-1 x"})
    with pytest.raises(ValueError):
        model.assert_values({"VpcId": None})


# ───────────────────────────── 속성 시험 ─────────────────────────────

NASTY = ["a b", "$(id)", "`id`", "x;y", "a%b", "운영자", "a\nb", "it's", 'say "x"', "a|b", "a&b", "a,b", ",", "x,",
         "../../etc", "", " ", "\t", "${HOME}", "a\\b", "<x>", "#x", "a*b", "ａ", "--role-arn", "é"]


def _mutate(rng, draft, facts, ctx):
    """초안·사실·컨텍스트의 임의의 자리에 이상한 값을 넣는다. → 바꾼 자리 이름들."""
    spots = {
        "d.pg": lambda v: draft["databases"].__setitem__("postgresql", v),
        "d.prefix": lambda v: draft.__setitem__("infra_prefix", v),
        "d.secret": lambda v: draft["master_secrets"].__setitem__("mysql", v),
        "d.ro": lambda v: draft["db_users"].__setitem__("readonly", v),
        "d.act": lambda v: draft["db_users"].__setitem__("action", v),
        "d.subnets": lambda v: draft["network"].__setitem__("subnet_ids", [v]),
        "d.amp": lambda v: draft["metrics"].__setitem__("amp_workspace_id", v),
        "d.redis": lambda v: draft["metrics"].__setitem__("redis_job", v),
        "d.roles": lambda v: draft["approval"].__setitem__("iam_role_names", [v, "OpsAdmin"]),
        "d.email": lambda v: draft.__setitem__("notify_email", v),
        "d.alarm": lambda v: draft.__setitem__("alarm_trigger", v),
        "d.label": lambda v: draft["metrics"].__setitem__("label_mode", v),
        "f.endpoint": lambda v: facts["databases"]["mysql"][0].__setitem__("endpoint", v),
        "f.arn": lambda v: facts["secrets"][2].__setitem__("arn", kit.secret_arn(kit.secret_name("sqlserver")) + v),
        "f.cidr": lambda v: facts["vpcs"][kit.VPC].__setitem__("cidrs", [v]),
        "f.master": lambda v: [db[0].__setitem__("master_username", v) for db in facts["databases"].values()],
        "f.account": lambda v: facts["identity"].__setitem__("account_id", v),
        "f.partition": lambda v: facts["identity"].__setitem__("partition", v),
        "f.ws": lambda v: facts["amp_workspaces"].append({"id": v, "alias": f"{PREFIX}-x", "status": "ACTIVE"}),
        "f.subnet_export": lambda v: facts["exports"].get(f"{PREFIX}-PrivateSubnets", {}).__setitem__("value", v),
        "f.app_env": lambda v: facts["stacks"].__setitem__("appsignals_mcp", kit.appsignals_stack("true", v)),
        "d.app_environment": lambda v: draft["app_services"].__setitem__("environment", v or "x"),
        "d.app_service": lambda v: draft["app_services"].__setitem__("services", [v]),
        # 보고된 서비스가 이상한 값뿐이다: 서비스 조사를 켠 입력은 고른 것이 목록에 없어서 거절된다
        "f.app_reported": lambda v: (facts.__setitem__("app_services", [{"environment": v, "services": [v]}]),
                                     draft.__setitem__("app_services", kit.app_option())),
        "c.pool": lambda v: ctx["cognito"].__setitem__("user_pool_id", v) if ctx.get("cognito") else None,
        "c.client": lambda v: ctx["cognito"].__setitem__("client_id", v) if ctx.get("cognito") else None,
        "c.group": lambda v: ctx["cognito"].__setitem__("approver_group", v) if ctx.get("cognito") else None,
    }
    chosen = rng.sample(sorted(spots), rng.choice([0, 0, 1, 1, 2, 3]))
    for name in chosen:
        spots[name](rng.choice(NASTY))
    return chosen


def _good_variation(rng):
    """받아들여져야 하는 입력의 변형 (모드, 승인자, 알림, AMP, 관리형 시크릿, 재실행 …)."""
    mode = rng.choice(["web", "web", "local"])
    ctx = kit.ctx(mode)
    facts = kit.facts(exports=rng.choice(["existing", "none"]))
    published = not facts["exports"] or rng.random() < 0.3
    draft = kit.published_draft("example" if facts["exports"] else rng.choice([PREFIX, "example", "exa", ""])) \
        if published else kit.draft(infra_prefix=rng.choice([PREFIX, ""]))
    roles = rng.sample(["OpsAdmin", "Ops.Admin+1@x_y-z=", "role-2", "A" * 64], rng.randint(0 if mode == "web" else 1, 3))
    draft["approval"]["iam_role_names"] = roles
    draft["notify_email"] = rng.choice(["", "ops+team@example.com"])
    draft["alarm_trigger"] = rng.choice(["DISABLED", "ENABLED"])
    draft["metrics"]["label_mode"] = rng.choice(["cluster_endpoint", "per_instance"])
    draft["metrics"]["redis_job"] = rng.choice(["redis", "valkey_exporter-1"])
    draft["rerun_db_bootstrap"] = rng.random() < 0.3
    if rng.random() < 0.3:
        name = "rds!cluster-0a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d"
        facts["secrets"].append(kit.secret(name, "postgresql", "rds-managed"))
        draft["master_secrets"]["postgresql"] = name
    if rng.random() < 0.3:
        facts["amp_workspaces"] = []
        draft["metrics"]["amp_workspace_id"] = ""
    if rng.random() < 0.2:
        facts["stacks"]["appsignals_mcp"] = kit.appsignals_stack()
    elif rng.random() < 0.3:          # 서비스 조사를 켠다 (같은 이름의 스택이 다른 방법으로 만들어져 있지 않을 때만 된다)
        facts["app_services"] = kit.reported()
        draft["app_services"] = kit.app_option(services=rng.sample(kit.APP_SERVICES, rng.randint(1, 2)))
    return draft, facts, ctx


def test_model__property_accepted_inputs_only_yield_allowed_variables_with_safe_values():
    """validate_draft + resolve 가 받아들인 것은 무엇이든: 변수 이름은 STEP_ENV 안, 값은 VALUE_RE, 요청도 만들어진다."""
    rng = random.Random(20261118)
    accepted = refused = raised = tooled = 0
    never = {"MODEL_ID", "INFERENCE_PROFILE_MODEL_NAME", "WORKSHOP_GRADE", "MASTER_PASSWORD_SECRET_NAME"}
    for _ in range(1500):
        draft, facts, ctx = _good_variation(rng)
        touched = _mutate(rng, draft, facts, ctx)
        try:
            checked, errors = model.validate_draft(draft, ctx)
            inputs, more = model.resolve(checked, facts, ctx, None, [])
        except ValueError:
            raised += 1
            assert touched, "an untouched input must not raise"
            continue
        if errors or more:
            refused += 1
            assert touched, (errors, more)
            continue
        accepted += 1
        variables = model.step_variables(inputs, ctx)
        with_tool = inputs["app_services"]["enabled"]
        tooled += with_tool
        assert list(variables) == [*c.STACK_KEYS, *([c.APPSIGNALS_KEY] if with_tool else [])]
        if with_tool:
            assert variables["workflow"]["APP_SIGNALS_ENVIRONMENT"] == variables[c.APPSIGNALS_KEY]["APP_SIGNALS_ENVIRONMENT"]
        for step, env in variables.items():
            assert set(env) <= set(c.STEP_ENV[step]) | set(c.COMMON_STEP_ENV), (step, env)
            assert not set(env) & never
            for name, value in env.items():
                assert isinstance(value, str) and value and c.VALUE_RE.fullmatch(value), (step, name, value)
        assert "ALARM_TRIGGER_STATE" in variables["workflow"] and variables["workflow"]["ALLOWED_APPROVER_PREFIXES"]
        built = plan.build_plan(inputs, facts, ctx, None)
        try:
            request = plan.build_request(built, inputs, facts, ctx, {"deployment_id": kit.DEPLOYMENT_ID}, request_id=kit.REQUEST_ID,
                                         requested_by=kit.BY, now=kit.NOW)
        except ValueError:
            # 받아들인 입력으로 요청이 거절되는 것은 웹 모드의 Cognito 설정이 빠졌을 때뿐이다 (P15 가 막는 경우)
            assert ctx["mode"] == "web" and (not ctx["cognito"]["user_pool_id"] or not ctx["cognito"]["client_id"])
            continue
        for step in request["steps"]:
            assert step["env"] == variables[step["id"]]
        assert [step["id"] for step in request["steps"]] == list(c.deploy_steps("deploy" if with_tool else None)[3:-1])
        for value in [*request["deployer_stack"]["parameters"].values(), *request["deployer_stack"]["tags"].values(),
                      *request["expect"]["base_exports"].values()]:
            assert isinstance(value, str) and c.VALUE_RE.fullmatch(value)
    assert accepted >= 400 and refused >= 200 and raised >= 20, (accepted, refused, raised)
    assert tooled >= 50, tooled          # 서비스 조사를 켠 입력도 충분히 받아들여졌다
