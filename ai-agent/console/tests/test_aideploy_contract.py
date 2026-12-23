"""
AI 스택 배포(aideploy)의 공용 계약 모듈 contract.py 시험. AWS 호출 없음.

contract.py 는 설계 문서가 정한 파일의 바이트 사본이다 (해시로 고정). 그 안의 이름이 고정된 배포 스크립트와
템플릿(ai-agent/{bootstrap,gateway,harness-project,executor,workflow})이 실제로 쓰는 이름과 같은지는 그 파일들을
읽어서 대조한다. 서비스 조사 도구 스택(ai-agent/appsignals-mcp, 선택)의 이름도 같은 방법으로 대조한다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_contract.py
"""

import ast
import hashlib
import re
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import model_kit as kit  # noqa: E402
from aideploy import contract as c  # noqa: E402

# 설계 문서(design/contract/contract.py)의 SHA-256. 계약을 바꾸는 것은 명세를 바꾸는 일이다
CONTRACT_SHA256 = "2a3d6bb4da3256ae17a069f73a9873a29044e6016978481c5344f2c1e697a1ee"
PACKAGE = CONSOLE / "aideploy"
SCRIPT_DIRS = {"bootstrap": "bootstrap", "gateway": "gateway", "harness": "harness-project", "executor": "executor",
               "workflow": "workflow"}
OPTIONAL_SCRIPT = "ai-agent/appsignals-mcp/deploy-console.sh"       # 서비스 조사 도구 (선택 스택) 의 콘솔 작업용 스크립트
ENV = "example-env"
ROLE = "role-arn-1"


# ───────────────────────────── 파일 자체 ─────────────────────────────

def test_contract__file_is_the_design_copy():
    assert hashlib.sha256((PACKAGE / "contract.py").read_bytes()).hexdigest() == CONTRACT_SHA256


def test_contract__package_init_is_empty():
    assert (PACKAGE / "__init__.py").read_bytes() == b""


@pytest.mark.parametrize("name", ["contract.py", "model.py", "plan.py", "store.py"])
def test_contract__pure_modules_import_only_the_standard_library(name):
    tree = ast.parse((PACKAGE / name).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:                       # 패키지 안의 상대 import
                assert node.level == 1 and node.module is None
                assert {alias.name for alias in node.names} <= {"contract", "model"}
            else:
                imported.add(node.module.split(".")[0])
    assert imported <= set(sys.stdlib_module_names), imported
    assert "boto3" not in imported and "botocore" not in imported and "subprocess" not in imported


# ───────────────────────────── 소유 판정 (진리표 24행) ─────────────────────────────

def _dep(status="CREATE_COMPLETE", env=ENV, sid="D1", job_ref="t1", managed="ai-deployer"):
    return {"stack_id": sid, "status": status, "tags": {c.TAG_MANAGED_BY: managed, c.TAG_CONSOLE_ENV: env},
            "outputs": {c.OUT_ROLE_ARN: ROLE}, "parameters": {c.PARAM_JOB_TOKEN: job_ref}}


def _st(sid="S1", status="CREATE_COMPLETE", role=ROLE):
    return {"stack_id": sid, "status": status, "role_arn": role}


_REC = {"stack_ids": {"deployer": "D1", "bootstrap": "S1", "gateway": None},
        "started": ["deployer", "bootstrap", "gateway"], "tokens": ["t0", "t1"]}

# (설명, 스택 키, 스택, ai-deployer 스택, 기록, 기대하는 판정) — design/contract/check_contract.py 의 24행과 같다
OWNERSHIP_ROWS = [
    ("absent none", "bootstrap", None, _dep(), _REC, "absent"),
    ("absent deleted", "bootstrap", _st(status="DELETE_COMPLETE"), _dep(), _REC, "absent"),
    ("owned", "bootstrap", _st(), _dep(), _REC, "owned"),
    ("owned started id-not-yet", "gateway", _st("G9"), _dep(), _REC, "owned"),
    ("unclaimed id differs", "bootstrap", _st("S2"), _dep(), _REC, "unclaimed"),
    ("unclaimed no record", "bootstrap", _st(), _dep(), None, "unclaimed"),
    ("unclaimed not started", "harness", _st("H1"), _dep(), _REC, "unclaimed"),
    ("unclaimed foreign token", "bootstrap", _st(), _dep(job_ref="zz"), _REC, "unclaimed"),
    ("unclaimed deployer id differs", "bootstrap", _st(), _dep(sid="D2"), _REC, "unclaimed"),
    ("external no role", "bootstrap", _st(role=None), _dep(), _REC, "external"),
    ("external other role", "bootstrap", _st(role="x"), _dep(), _REC, "external"),
    ("external no deployer", "bootstrap", _st(), None, _REC, "external"),
    ("external deployer other env", "bootstrap", _st(), _dep(env="other"), _REC, "external"),
    ("external deployer untagged", "bootstrap", _st(), _dep(managed=""), _REC, "external"),
    ("external deployer deleted", "bootstrap", _st(), _dep(status="DELETE_COMPLETE"), _REC, "external"),
    ("review owned by record", "gateway", _st("G1", "REVIEW_IN_PROGRESS", None), _dep(), _REC, "owned"),
    ("review external w/o record", "harness", _st("H1", "REVIEW_IN_PROGRESS", None), _dep(), _REC, "external"),
    ("review external id differs", "bootstrap", _st("S9", "REVIEW_IN_PROGRESS", None), _dep(), _REC, "external"),
    ("deployer owned", "deployer", _dep(), _dep(), _REC, "owned"),
    ("deployer unclaimed no record", "deployer", _dep(), None, None, "unclaimed"),
    ("deployer unclaimed token", "deployer", _dep(job_ref="zz"), None, _REC, "unclaimed"),
    ("deployer external", "deployer", _dep(env="other"), None, _REC, "external"),
    ("deployer owned rollback", "deployer", _dep(status="ROLLBACK_COMPLETE"), None, _REC, "owned"),
    ("deployer no token yet", "deployer", _dep(job_ref=""), None, _REC, "owned"),
]


def test_contract__ownership_table_has_the_24_design_rows():
    assert len(OWNERSHIP_ROWS) == 24 and len({row[0] for row in OWNERSHIP_ROWS}) == 24
    assert {row[5] for row in OWNERSHIP_ROWS} == {c.OWNED, c.UNCLAIMED, c.EXTERNAL, c.ABSENT}


@pytest.mark.parametrize("label,key,stack,deployer,record,want", OWNERSHIP_ROWS, ids=[r[0] for r in OWNERSHIP_ROWS])
def test_contract__ownership_truth_table(label, key, stack, deployer, record, want):
    assert c.ownership(key, stack, deployer, ENV, record) == want


def test_contract__ownership_rejects_unmanaged_keys_and_owners_cover_six():
    for key in ("appsignals", "console", "", None):
        with pytest.raises(ValueError):
            c.ownership(key, _st(), _dep(), ENV, _REC)
    owners = c.owners({"deployer": _dep(), "bootstrap": _st(), c.APPSIGNALS_KEY: _st("A1")}, ENV, _REC)
    assert set(owners) == set(c.MANAGED_KEYS) and len(c.MANAGED_KEYS) == 6      # 서비스 조사 도구 스택은 따로 묻는다
    assert owners["deployer"] == owners["bootstrap"] == "owned"
    assert {owners[key] for key in ("gateway", "harness", "executor", "workflow")} == {"absent"}
    assert c.OPTIONAL_KEYS == (c.APPSIGNALS_KEY,) and c.TRACKED_KEYS == (*c.MANAGED_KEYS, c.APPSIGNALS_KEY)
    assert not set(c.OPTIONAL_KEYS) & set(c.MANAGED_KEYS)


_REC_TOOL = {"stack_ids": {"deployer": "D1", "bootstrap": "S1", c.APPSIGNALS_KEY: "A1"},
             "started": ["deployer", "bootstrap", c.APPSIGNALS_KEY], "tokens": ["t0", "t1"]}


@pytest.mark.parametrize("label,stack,deployer,record,want", [
    ("absent", None, _dep(), _REC_TOOL, "absent"),
    ("absent deleted", _st("A1", "DELETE_COMPLETE"), _dep(), _REC_TOOL, "absent"),
    ("owned", _st("A1"), _dep(), _REC_TOOL, "owned"),                                   # 배포 전용 역할 + 기록의 id
    ("owned started id-not-yet", _st("A7"), _dep(), {**_REC_TOOL, "stack_ids": {"deployer": "D1"}}, "owned"),
    ("external made elsewhere", _st("A1", role=None), _dep(), _REC_TOOL, "external"),   # 워크스테이션: 서비스 역할이 없다
    ("external other role", _st("A1", role="x"), _dep(), _REC_TOOL, "external"),
    ("external no deployer", _st("A1"), None, _REC_TOOL, "external"),
    ("unclaimed not in the record", _st("A1"), _dep(), _REC, "unclaimed"),              # 역할은 맞지만 기록에 없다
    ("unclaimed id differs", _st("A2"), _dep(), _REC_TOOL, "unclaimed"),
    ("unclaimed no record", _st("A1"), _dep(), None, "unclaimed"),
    ("unclaimed foreign token", _st("A1"), _dep(job_ref="zz"), _REC_TOOL, "unclaimed"),
    ("review owned by record", _st("A1", "REVIEW_IN_PROGRESS", None), _dep(), _REC_TOOL, "owned"),
    ("review external w/o record", _st("A1", "REVIEW_IN_PROGRESS", None), _dep(), _REC, "external"),
])
def test_contract__optional_owner_judges_the_service_investigation_stack_like_the_five(label, stack, deployer, record,
                                                                                    want):
    stacks = {c.DEPLOYER_KEY: deployer, c.APPSIGNALS_KEY: stack}
    assert c.optional_owner(stacks, ENV, record) == want
    assert c.ownership(c.APPSIGNALS_KEY, stack, deployer, ENV, record) == want
    assert c.optional_owner({c.DEPLOYER_KEY: deployer}, ENV, record) == "absent"        # 스택이 목록에 없어도 된다


def test_contract__deployer_proof_and_token():
    assert c.deployer_proof(_dep(), ENV) and not c.deployer_proof(_dep(), "other-env")
    assert not c.deployer_proof(None, ENV) and not c.deployer_proof(_dep(status="DELETE_COMPLETE"), ENV)
    assert c.token_known(None, None) and c.token_known(_dep(job_ref=""), None)
    assert c.token_known(_dep(job_ref="t0"), _REC) and not c.token_known(_dep(job_ref="t1"), None)


# ───────────────────────────── 스택 상태 ─────────────────────────────

@pytest.mark.parametrize("status,group", [
    (None, "absent"), ("", "absent"), ("DELETE_COMPLETE", "absent"),
    ("CREATE_COMPLETE", "complete"), ("UPDATE_COMPLETE", "complete"), ("UPDATE_ROLLBACK_COMPLETE", "complete"),
    ("IMPORT_COMPLETE", "complete"),
    ("CREATE_IN_PROGRESS", "in_progress"), ("UPDATE_IN_PROGRESS", "in_progress"),
    ("UPDATE_ROLLBACK_IN_PROGRESS", "in_progress"), ("DELETE_IN_PROGRESS", "in_progress"),
    ("ROLLBACK_IN_PROGRESS", "in_progress"), ("UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "in_progress"),
    ("ROLLBACK_COMPLETE", "recreate"), ("ROLLBACK_FAILED", "recreate"), ("DELETE_FAILED", "recreate"),
    ("CREATE_FAILED", "recreate"), ("REVIEW_IN_PROGRESS", "recreate"),
    ("UPDATE_ROLLBACK_FAILED", "manual"), ("UPDATE_FAILED", "manual"), ("SOMETHING_NEW", "manual"),
])
def test_contract__status_groups(status, group):
    assert c.status_group(status) == group


def test_contract__rolling_back_is_only_a_rollback_in_progress():
    assert c.rolling_back("ROLLBACK_IN_PROGRESS") and c.rolling_back("UPDATE_ROLLBACK_IN_PROGRESS")
    # 되돌린 뒤 새로 만든 리소스를 지우는 동안도 되돌리는 중이다 (첫 배포의 계정 생성 실패는 여기서 20분을 보낸다)
    assert c.rolling_back("UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS")
    for status in (None, "", "CREATE_IN_PROGRESS", "UPDATE_IN_PROGRESS", "ROLLBACK_COMPLETE", "UPDATE_ROLLBACK_COMPLETE",
                   "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE_ROLLBACK_FAILED", "DELETE_IN_PROGRESS"):
        assert not c.rolling_back(status), status


# ───────────────────────────── 값 패턴 ─────────────────────────────

def test_contract__value_pattern_accepts_an_rds_managed_secret_arn():
    arn = kit.ARN + ":secretsmanager:" + kit.REGION + ":" + kit.ACCOUNT + ":secret:rds!cluster-0a1b2c3d-4e5f-AbCdEf"
    assert "!" in arn and c.VALUE_RE.fullmatch(arn)
    assert c.VALUE_RE.fullmatch("") and c.VALUE_RE.fullmatch("subnet-0aaa,subnet-0bbb")
    assert c.VALUE_RE.fullmatch("x" * 1024) and not c.VALUE_RE.fullmatch("x" * 1025)


@pytest.mark.parametrize("value", ["a b", "a$b", "a'b", 'a"b', "a`b", "a;b", "a%b", "운영자", "a\nb", "a|b", "a&b",
                                   "a(b", "a\\b", "a*b", "a?b", "a{b", "a~b", "a<b", "a#b", "a\tb", "a\x00b", "ａ"])
def test_contract__value_pattern_rejects_shell_and_non_ascii(value):
    assert not c.VALUE_RE.fullmatch(value)


def test_contract__role_name_pattern_has_no_comma_and_is_ascii():
    for bad in [",", "x,", "a,b", "운영자", "", "a b", "a/b", "x" * 65]:
        assert not c.ROLE_NAME_RE.fullmatch(bad), bad
    for good in ["Ops.Admin+1@x_y-z=", "a", "x" * 64]:
        assert c.ROLE_NAME_RE.fullmatch(good), good


def test_contract__email_pattern_rejects_percent():
    assert c.EMAIL_RE.fullmatch("ops+team@example.com") and c.EMAIL_RE.fullmatch("a.b_c-d@mail.example.org")
    for bad in ["ops%team@example.com", "ops team@example.com", "ops@example", "운영@example.com", "@example.com",
                "ops@@example.com", "ops@example.c"]:
        assert not c.EMAIL_RE.fullmatch(bad), bad
    # 이메일 패턴이 받는 글자는 모두 값 패턴도 받는다 (입력은 받고 실행기가 거절하는 일이 없다)
    assert c.VALUE_RE.fullmatch("A.z_0+9-x@a-b.example.com")


def test_contract__identifier_patterns():
    assert c.ENV_NAME_RE.fullmatch("example-env") and c.ENV_NAME_RE.fullmatch("x" * 24)
    assert not c.ENV_NAME_RE.fullmatch("x" * 25) and not c.ENV_NAME_RE.fullmatch("Example")
    assert c.JOB_ID_RE.fullmatch(kit.DEPLOYMENT_ID) and not c.JOB_ID_RE.fullmatch("../" + kit.DEPLOYMENT_ID)
    assert c.REQUEST_ID_RE.fullmatch(kit.REQUEST_ID) and not c.REQUEST_ID_RE.fullmatch(kit.REQUEST_ID[:-1])
    assert c.DB_USER_RE.fullmatch("example_env_ro") and not c.DB_USER_RE.fullmatch("1abc")
    assert not c.DB_USER_RE.fullmatch("a") and not c.DB_USER_RE.fullmatch("a" * 33) and not c.DB_USER_RE.fullmatch("Abc")
    for pattern in (c.ENV_NAME_RE, c.JOB_ID_RE, c.REQUEST_ID_RE, c.VALUE_RE, c.ROLE_NAME_RE, c.DB_USER_RE, c.EMAIL_RE,
                    c.SECRET_NAME_RE, *c.SECRET_DENY_RES, c.SERVICE_NAME_RE, c.APP_ENVIRONMENT_RE):
        assert pattern.flags & re.ASCII and r"\w" not in pattern.pattern


def test_contract__service_names_and_environments_are_the_ones_the_frozen_files_accept():
    """조사 대상 서비스 이름은 대상 ID(svc-<이름>)가 되고, 환경은 도구 스택의 파라미터와 워크플로 빌드의 변수가 된다."""
    for good in ["shop-web", "a", "A1", "x" * 59, "9lives"]:
        assert c.SERVICE_NAME_RE.fullmatch(good), good
    for bad in ["", "-shop", "shop.web", "shop_web", "shop web", "shop,web", "shop/web", "x" * 60, "서비스", "a;b", "*"]:
        assert not c.SERVICE_NAME_RE.fullmatch(bad), bad
    build = kit.frozen_text("ai-agent/workflow/build.py")
    target = re.compile(re.search(r'TARGET_ID_RE = re\.compile\(r"([^"]+)"\)', build).group(1))
    for name in ["shop-web", "a", "x" * 59]:        # 받아들인 이름은 접두사를 붙여도 워크플로가 받는 대상 ID 다
        assert target.fullmatch(c.SERVICE_TARGET_PREFIX + name), name
    assert not target.fullmatch(c.SERVICE_TARGET_PREFIX + "x" * 60) and c.SERVICE_TARGET_PREFIX == "svc-"
    assert json_default_prefix() == c.SERVICE_TARGET_PREFIX
    # 환경 하나의 모양: 워크플로 빌드의 식, 도구 템플릿의 AllowedEnvironments 가 받는 한 항목과 같다
    assert f'APP_ENVIRONMENT_RE = re.compile(r"^{c.APP_ENVIRONMENT_RE.pattern}$")' in build
    allowed = kit.frozen_template(c.APPSIGNALS_KEY)["Parameters"]["AllowedEnvironments"]["AllowedPattern"]
    assert allowed == f"^{c.APP_ENVIRONMENT_RE.pattern}(,{c.APP_ENVIRONMENT_RE.pattern})*$"
    for good in ["eks:example-eks/shop", "eks:a_b-1/ns-1"]:
        assert c.APP_ENVIRONMENT_RE.fullmatch(good) and c.VALUE_RE.fullmatch(good), good
    for bad in ["shop", "eks:example-eks", "eks:example-eks/Shop", "eks:a/b,eks:a/c", "ecs:a/b", "eks:a b/c", "eks:/shop"]:
        assert not c.APP_ENVIRONMENT_RE.fullmatch(bad), bad
    assert c.MAX_APP_SERVICES == 20 and c.APP_SERVICES_FILE == "ai-agent/workflow/app_services.json"
    assert (kit.REPO / c.APP_SERVICES_FILE).is_file()


def json_default_prefix() -> str:
    import json
    return json.loads(kit.frozen_text(c.APP_SERVICES_FILE))["target_prefix"]


def test_contract__master_secret_names():
    for good in ["example-db/postgresql/master", "rds!cluster-0a1b2c3d-4e5f", "rds!db-0a1b", "team/db_master+1=x@y",
                 "postgresql/readonly-master"]:
        assert c.secret_name_allowed(good, ENV), good
    for bad in ["dbops-unified/postgresql/readonly", "x/y/mysql/action", "sqlserver/action", "valkey/readonly",
                "OriginSecret-abc", ENV + "/postgresql/readonly", ENV + "/anything", "has space", "a$b", "",
                "x" * 513, None, 7, "시크릿"]:
        assert not c.secret_name_allowed(bad, ENV), bad


# ───────────────────────────── 고정된 스크립트·템플릿과 대조 ─────────────────────────────

def test_contract__stack_names_match_the_frozen_scripts():
    for key, script in c.SCRIPTS.items():
        text = kit.frozen_text(script)
        # 서비스 조사 도구는 콘솔 작업용 스크립트를 쓴다 (워크스테이션용 deploy.sh 는 변경 세트를 직접 만든다)
        assert script == (OPTIONAL_SCRIPT if key == c.APPSIGNALS_KEY else f"ai-agent/{SCRIPT_DIRS[key]}/deploy.sh")
        assert f'STACK_NAME="${{ENV_NAME}}-{c.STACK_SUFFIX[key]}"' in text, key
        assert c.stack_name(ENV, key) == f"{ENV}-{c.STACK_SUFFIX[key]}"
    assert tuple(c.SCRIPTS) == (*c.STACK_KEYS, c.APPSIGNALS_KEY)
    assert c.stack_name(ENV, c.DEPLOYER_KEY) == ENV + "-ai-deployer"
    assert c.stack_name(ENV, c.APPSIGNALS_KEY) == ENV + "-appsignals-mcp"
    assert 'STACK_NAME="${ENV_NAME}-appsignals-mcp"' in kit.frozen_text("ai-agent/appsignals-mcp/deploy.sh")
    # 고정 템플릿이 금지 목록에 둔 콘솔 호스트 역할과 겹치지 않는다
    assert ENV + "-console-web" not in {c.stack_name(ENV, key) for key in c.STACK_SUFFIX}


def test_contract__deploy_order_follows_the_export_dependencies():
    """각 스택은 앞선 스택의 Export 만 가져온다 (배포는 STACK_KEYS 순서, 제거는 그 역순)."""
    exported_by = {}
    for key in c.STACK_KEYS:
        for output in (kit.frozen_template(key).get("Outputs") or {}).values():
            name = (output.get("Export") or {}).get("Name")
            if name:
                exported_by[name] = key
    checked = 0
    for position, key in enumerate(c.STACK_KEYS):
        text = kit.frozen_text(kit.TEMPLATES[key])
        for name in set(re.findall(r'Fn::ImportValue"?: !Sub "(\$\{EnvName\}-[A-Za-z]+)"', text)):
            assert c.STACK_KEYS.index(exported_by[name]) < position, (key, name)
            checked += 1
    assert checked >= 10        # 정규식이 실제로 가져오기 구문을 찾았다
    assert c.DEPLOY_STEPS == ("guard", "deployer", "workspace", "bootstrap", "gateway", "harness", "executor",
                              "workflow", "verify")
    assert c.REMOVE_STEPS == ("guard", "claim", "workflow", "executor", "harness", "gateway", "bootstrap", "deployer",
                              "finalize")
    assert [s for s in c.REMOVE_STEPS if s in c.STACK_KEYS] == list(reversed(c.STACK_KEYS))
    assert set(c.DEPLOY_STEPS) | set(c.REMOVE_STEPS) | {c.APPSIGNALS_KEY} == set(c.STEP_TITLES)
    assert c.JOB_KINDS == {"deploy": "ai-deploy", "remove": "ai-remove"}


def test_contract__optional_step_sits_where_the_export_dependencies_allow():
    """서비스 조사 도구 스택은 bootstrap 과 gateway 의 Export 를 가져오고 아무것도 내보내지 않는다. 워크플로의 애플리케이션
    분기는 도구가 Gateway 에 붙은 뒤에 넣고, 도구를 지우는 것은 분기를 뺀 워크플로가 배포된 뒤다."""
    text = kit.frozen_text(kit.TEMPLATES[c.APPSIGNALS_KEY])
    imports = set(re.findall(r'Fn::ImportValue"?: !Sub "(\$\{EnvName\}-[A-Za-z]+)"', text))
    assert imports == {"${EnvName}-ArtifactsBucket", "${EnvName}-GatewayId"}
    template = kit.frozen_template(c.APPSIGNALS_KEY)
    assert not [name for name, output in template["Outputs"].items() if "Export" in output]
    assert c.deploy_steps() == c.deploy_steps(None) == c.DEPLOY_STEPS
    assert c.deploy_steps("deploy") == ("guard", "deployer", "workspace", "bootstrap", "gateway", "harness", "executor",
                                        c.APPSIGNALS_KEY, "workflow", "verify")
    assert c.deploy_steps("remove") == ("guard", "deployer", "workspace", "bootstrap", "gateway", "harness", "executor",
                                        "workflow", c.APPSIGNALS_KEY, "verify")
    deploy = c.deploy_steps("deploy")
    assert deploy.index("gateway") < deploy.index(c.APPSIGNALS_KEY) < deploy.index("workflow")
    for bad in ("", "update", "DEPLOY", True, 1):
        with pytest.raises(ValueError):
            c.deploy_steps(bad)
    assert c.remove_steps() == c.remove_steps(False) == c.REMOVE_STEPS
    assert c.remove_steps(True) == ("guard", "claim", c.APPSIGNALS_KEY, "workflow", "executor", "harness", "gateway",
                                    "bootstrap", "deployer", "finalize")       # Export 를 가져가는 쪽을 먼저 지운다
    assert c.OPTIONAL_MODES == ("deploy", "remove")
    assert c.DEPLOY_STEPS == c.deploy_steps() and c.REMOVE_STEPS == c.remove_steps()      # 상수는 바뀌지 않는다


# 스크립트가 읽지만 이 기능이 넘기지 않는 변수 (고정 템플릿의 기본값을 쓴다) 와 실행기가 공통으로 넣는 변수
# INVESTIGATION_LANGUAGE: 사람이 시작하지 않은 조사(알람·임계치 트리거)의 결과 언어. 콘솔 배포는 넘기지 않아 기본값(ko)이다.
# 콘솔에서 시작한 조사는 요청마다 화면 언어를 보낸다
# HARNESS_VPC_ENDPOINTS: Harness 의 VPC 엔드포인트를 만들지 않으려면 none (워크스테이션 배포용). 콘솔 배포는 넘기지 않아
# 기본값(auto: VPC 에 이미 있는 것은 쓰고 없는 것만 만든다)이다
NEVER_SENT = {"MASTER_PASSWORD_SECRET_NAME", "MODEL_ID", "INFERENCE_PROFILE_MODEL_NAME", "WORKSHOP_GRADE", "INVESTIGATION_LANGUAGE",
              "HARNESS_VPC_ENDPOINTS"}
RUNNER_COMMON = {"AWS_PROFILE", "AWS_REGION", "BUILD_PYTHON"}
EXECUTOR_BUNDLE_ONLY = {"ACTIVITY_POLICY_FILE", "AI_DEPLOY_REQUEST_ID"}


def _script_inputs(key: str) -> set:
    """deploy.sh 가 ${NAME:-…} / ${NAME:+…} / ${NAME:?…} 로 읽는 변수와 build.py 가 os.environ 에서 읽는 변수."""
    directory = f"ai-agent/{SCRIPT_DIRS[key]}"
    names = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*):[-+?]", kit.frozen_text(f"{directory}/deploy.sh")))
    build = kit.REPO / directory / "build.py"
    if build.exists():
        names |= set(re.findall(r"os\.environ(?:\.get\(|\[)\s*[\"']([A-Z][A-Z0-9_]*)[\"']",
                                build.read_text(encoding="utf-8")))
    return names


@pytest.mark.parametrize("key", list(SCRIPT_DIRS))
def test_contract__step_env_is_exactly_what_the_frozen_script_reads(key):
    inputs = _script_inputs(key)
    runner_bundle = EXECUTOR_BUNDLE_ONLY if key == "executor" else set()
    assert inputs - RUNNER_COMMON - NEVER_SENT - set(c.COMMON_STEP_ENV) - runner_bundle == set(c.STEP_ENV[key]), key
    if key == "executor":
        assert EXECUTOR_BUNDLE_ONLY <= inputs and c.STEP_ENV[key] == ("TARGET_SOURCE", "ACTION_TARGETS")
    assert not set(c.STEP_ENV[key]) & (NEVER_SENT | RUNNER_COMMON | set(c.COMMON_STEP_ENV))
    assert "ENV_NAME" in inputs


def test_contract__optional_step_env_is_exactly_what_the_console_script_reads():
    text = kit.frozen_text(OPTIONAL_SCRIPT)
    inputs = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*):[-+?]", text))
    tuning = {"SMOKE_ATTEMPTS", "SMOKE_RETRY_SECONDS"}        # 기본값이 있고 실행기는 넘기지 않는다
    assert inputs - RUNNER_COMMON - tuning - {"ENV_NAME"} == set(c.STEP_ENV[c.APPSIGNALS_KEY])
    assert c.STEP_ENV[c.APPSIGNALS_KEY] == ("APP_SIGNALS_ENVIRONMENT", "APP_SIGNALS_SERVICES")
    assert "ENV_NAME" in inputs and RUNNER_COMMON <= inputs
    # 실행기가 넘기는 값의 모양을 스크립트도 한 번 더 본다: 환경은 하나, 서비스는 20개까지
    assert f"^{c.APP_ENVIRONMENT_RE.pattern}$" in text
    one = c.SERVICE_NAME_RE.pattern
    assert f"^{one}(,{one}){{0,{c.MAX_APP_SERVICES - 1}}}$" in text


def test_contract__step_env_covers_every_step_and_common_names():
    assert set(c.STEP_ENV) == {*c.STACK_KEYS, c.APPSIGNALS_KEY} and c.COMMON_STEP_ENV == ("ENV_NAME", "INFRA_PREFIX")
    for names in c.STEP_ENV.values():
        assert len(set(names)) == len(names)
    everything = {name for names in c.STEP_ENV.values() for name in names}
    assert not everything & NEVER_SENT
    assert "ALARM_TRIGGER_STATE" in c.STEP_ENV["workflow"] and "APP_SIGNALS_ENVIRONMENT" in c.STEP_ENV["workflow"]
    # INFRA_PREFIX 는 Export 이름의 접두사이자 대상 필터다: 그것을 읽는 스크립트·빌드가 실제로 있다
    assert sum("INFRA_PREFIX" in _script_inputs(key) for key in SCRIPT_DIRS) >= 4


def test_contract__base_export_suffixes_are_the_imports_of_the_frozen_templates():
    imported = set()
    for key in c.STACK_KEYS:
        imported |= set(re.findall(r"\$\{InfraPrefix\}(-[A-Za-z-]+)", kit.frozen_text(kit.TEMPLATES[key])))
    assert imported == set(c.BASE_EXPORT_SUFFIXES) and len(c.BASE_EXPORT_SUFFIXES) == 5


def test_contract__verify_exports_are_exported_by_the_frozen_templates():
    exported = set()
    for key in c.STACK_KEYS:
        for output in (kit.frozen_template(key).get("Outputs") or {}).values():
            name = (output.get("Export") or {}).get("Name") or ""
            if name.startswith("${EnvName}"):
                exported.add(name[len("${EnvName}"):])
    assert set(c.VERIFY_EXPORT_SUFFIXES) <= exported
    server = (CONSOLE / "server.py").read_text(encoding="utf-8")
    for suffix in c.VERIFY_EXPORT_SUFFIXES:        # 콘솔 백엔드가 연결할 때 찾는 이름들이다
        assert "{ENV_NAME}" + suffix in server, suffix


def test_contract__tags_ports_and_patterns_match_the_frozen_files():
    for script in c.SCRIPTS.values():
        assert "--tags Project=" + c.FIXED_TAGS["Project"] in kit.frozen_text(script)
    assert c.FIXED_TAGS["Component"] != "dbops-agent"       # 다섯 스택의 태그와 구분된다
    bootstrap = kit.frozen_template("bootstrap")
    egress = bootstrap["Resources"]["AgentDbClientSg"]["Properties"]["SecurityGroupEgress"]
    ports = {rule["FromPort"] for rule in egress}
    assert set(c.ENGINE_PORTS.values()) <= ports and set(c.ENGINE_PORTS) == set(c.ENGINES)
    for parameter in ("ReadonlyUsername", "ActionUsername"):
        assert bootstrap["Parameters"][parameter]["AllowedPattern"] == "^" + c.DB_USER_RE.pattern + "$"
    source = kit.frozen_text("ai-agent/bootstrap/src/bootstrap.py")
    assert re.search(r'"GRANT pg_maintain TO \{\}", ac_id\), None, True\)', source) and c.POSTGRESQL_MIN_MAJOR == 17
    assert c.INFRA_MODES == ("existing", "published")


def test_contract__copy_lists_name_existing_frozen_sources():
    for directory in c.COPY_DIRS:
        assert (kit.REPO / directory).is_dir(), directory
    for path in c.COPY_FILES:
        assert (kit.REPO / path).is_file(), path
    for script in c.SCRIPTS.values():
        assert any(script.startswith(directory + "/") for directory in c.COPY_DIRS)
    assert "ai-agent/deploy-common.sh" in c.COPY_FILES and {"build", ".venv", "tests"} <= set(c.COPY_SKIP_DIRS)
    assert c.WEB_PROFILE == "dbops-ai-deploy" and c.SCHEMA == 1
