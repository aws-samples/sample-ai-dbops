"""
애플리케이션(Application Signals) 화면이 쓰는 IAM 읽기 권한과 AI 전용 웹 콘솔 설정의 오프라인 시험.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_appsignals_iam.py

웹 콘솔 역할(web/console-web.yaml)과 운영자 역할(production/operator-role.yaml)은 같은 권한을 가진다.
통합 콘솔 템플릿(console-host.json, quick-create.json)은 console-web.yaml 에서 만들어지지만 이 두 문장은 옮기지 않는다:
그 역할에는 AdministratorAccess 가 이미 있어 읽기가 허용되고, 역할을 고치면 CloudFormation 이 그 역할의 Arn 을 쓰는
MetricsAccessEntry 를 조건부 교체로 표시하기 때문이다. 통합 템플릿의 역할은 이 기능 이전(c7ce36d)과 같다.
"""

import json
import re
from pathlib import Path

import pytest
import yaml

AGENT = Path(__file__).resolve().parents[2]
WEB_TEMPLATE = AGENT / "web" / "console-web.yaml"
OPERATOR_TEMPLATE = AGENT / "production" / "operator-role.yaml"
ROLES = [(WEB_TEMPLATE, "ConsoleRole"), (OPERATOR_TEMPLATE, "OperatorRole")]

# appsignals_api.py 가 부르는 API 와 정확히 같아야 한다 (더도 덜도 아님)
READ_STATEMENTS = {
    "ReadApplicationSignals": [
        "application-signals:ListServices",
        "application-signals:ListServiceOperations",
        "application-signals:ListServiceDependencies",
        "application-signals:ListServiceDependents",
        "application-signals:ListServiceLevelObjectives",
        "application-signals:BatchGetServiceLevelObjectiveBudgetReport",
    ],
    "ReadTraces": ["xray:GetTraceSummaries", "xray:BatchGetTraces"],
}
DENY_SIDS = ["DenyTaskTokenUse", "DenyExecutionTampering", "DenyDirectExecutor",
             "DenyAgentFunctionChanges", "DenyRecordWrites", "DenyAgentSecrets"]
REPO = AGENT.parent
UNIFIED_HOST = REPO / "unified-console" / "host"
ADMINISTRATOR_ACCESS = {"Fn::Sub": "arn:${AWS::Partition}:iam::aws:policy/AdministratorAccess"}
# 통합 템플릿의 ConsoleRole: 이 기능 이전에 두 템플릿을 마지막으로 바꾼 커밋과, 그 커밋의 역할 리소스를
# 파일의 키 순서 그대로 separators (",", ":") 로 직렬화한 SHA-256
UNIFIED_ROLE_COMMIT = "c7ce36d"
UNIFIED_ROLE_SHA256 = {
    "console-host.json": "5f8f898885979999934e6cecffb5b2753e1a85352d49db6bbaef32dbdb151eb4",
    "quick-create.json": "779188cd48ba94f606667b46396a9d01dedc532ba1beac701705464aa5c8e32f",
}


class _Loader(yaml.SafeLoader):
    """CloudFormation 짧은 태그(!Sub, !Ref …)를 Fn:: 형태 dict 로 읽는다."""


def _intrinsic(loader, suffix, node):
    value = (loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
             else loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode)
             else loader.construct_mapping(node, deep=True))
    return {suffix if suffix in ("Ref", "Condition") else "Fn::" + suffix: value}


_Loader.add_multi_constructor("!", _intrinsic)


def _load_safe_yaml(stream, loader_cls):
    """yaml.load(stream, loader_cls) 와 같은 동작. loader_cls 는 yaml.SafeLoader 하위 클래스만 받는다."""
    if not (isinstance(loader_cls, type) and issubclass(loader_cls, yaml.SafeLoader)):
        raise TypeError("loader_cls must be a yaml.SafeLoader subclass")
    loader = loader_cls(stream)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _template(path: Path) -> dict:
    return _load_safe_yaml(path.read_text(encoding="utf-8"), _Loader)


def _statements(path: Path, role: str) -> list:
    policies = _template(path)["Resources"][role]["Properties"]["Policies"]
    assert len(policies) == 1, path.name
    return policies[0]["PolicyDocument"]["Statement"]


@pytest.mark.parametrize("path,role", ROLES, ids=[p.name for p, _ in ROLES])
def test_role_has_exactly_the_application_signals_reads(path, role):
    """두 문장이 있고 액션이 정확히 같다. 읽기 전용이며 리소스 수준 권한이 없어 "*" 이다."""
    statements = _statements(path, role)
    sids = [s["Sid"] for s in statements]
    assert len(sids) == len(set(sids)), path.name
    for sid, actions in READ_STATEMENTS.items():
        assert sids.count(sid) == 1, (path.name, sid)
        statement = statements[sids.index(sid)]
        assert statement == {"Sid": sid, "Effect": "Allow", "Action": actions, "Resource": "*"}, (path.name, sid)
    # ReadCloudWatchMetrics 바로 뒤, 두 문장이 이 순서로 온다
    at = sids.index("ReadCloudWatchMetrics")
    assert sids[at + 1:at + 3] == list(READ_STATEMENTS), path.name


@pytest.mark.parametrize("path,role", ROLES, ids=[p.name for p, _ in ROLES])
def test_no_application_signals_or_xray_action_outside_the_two_statements(path, role):
    """Allow 문장 어디에도 이 두 서비스의 다른 액션(쓰기 포함)이나 와일드카드가 없다."""
    allowed = {a for actions in READ_STATEMENTS.values() for a in actions}
    for statement in _statements(path, role):
        if statement["Effect"] != "Allow":
            continue
        actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        for action in actions:
            # "*" 하나만 있어도 두 서비스의 쓰기 액션까지 허용된다
            assert action != "*", (path.name, statement["Sid"])
            if action.startswith(("application-signals:", "xray:")):
                assert statement["Sid"] in READ_STATEMENTS and action in allowed, (path.name, action)
    for sid, actions in READ_STATEMENTS.items():
        for action in actions:
            assert not re.search(r"Create|Update|Delete|Put|Start|\*", action), action


@pytest.mark.parametrize("path,role", ROLES, ids=[p.name for p, _ in ROLES])
def test_read_statements_are_ascii_without_stack_imports_and_denies_remain(path, role):
    """다른 스택에 기대지 않는 문장: ASCII 만, Fn::ImportValue 없음. 명시적 거부 6개는 그대로."""
    statements = _statements(path, role)
    by_sid = {s["Sid"]: s for s in statements}
    for sid in READ_STATEMENTS:
        text = json.dumps(by_sid[sid], ensure_ascii=False)
        assert text.isascii() and "Fn::ImportValue" not in text and "Fn::Sub" not in text, (path.name, sid)
    for sid in DENY_SIDS:
        assert by_sid[sid]["Effect"] == "Deny", (path.name, sid)
    assert by_sid["ReadCloudWatchMetrics"]["Action"] == "cloudwatch:GetMetricData", path.name


def test_scoped_roles_have_no_administrator_policy():
    """명시적 읽기 문장이 필요한 이유: 범위가 좁은 두 역할에는 AdministratorAccess 가 없다."""
    for path, role in ROLES:
        managed = _template(path)["Resources"][role]["Properties"].get("ManagedPolicyArns", [])
        assert "AdministratorAccess" not in json.dumps(managed), path.name


def _role_text(template: dict) -> str:
    return json.dumps(template["Resources"]["ConsoleRole"], ensure_ascii=False, separators=(",", ":"))


@pytest.mark.parametrize("name", sorted(UNIFIED_ROLE_SHA256))
def test_unified_templates_leave_the_host_role_unchanged(name):
    """통합 템플릿의 ConsoleRole 은 c7ce36d 와 바이트 단위로 같다 (다른 것이 하나도 없다)."""
    import hashlib
    import subprocess
    template = json.loads((UNIFIED_HOST / name).read_text(encoding="utf-8"))
    assert hashlib.sha256(_role_text(template).encode()).hexdigest() == UNIFIED_ROLE_SHA256[name]
    shown = subprocess.run(["git", "-C", str(REPO), "show", f"{UNIFIED_ROLE_COMMIT}:unified-console/host/{name}"],
                           capture_output=True)
    if shown.returncode == 0:       # 그 커밋이 없는 체크아웃(얕은 복제 등)에서는 위의 고정 해시가 비교다
        assert _role_text(template) == _role_text(json.loads(shown.stdout))


@pytest.mark.parametrize("name", sorted(UNIFIED_ROLE_SHA256))
def test_unified_host_role_reads_through_administrator_access(name):
    """통합 템플릿에서 읽기를 허용하는 것은 AdministratorAccess 다: 두 문장도, 두 서비스의 액션도 인라인 정책에 없다."""
    template = json.loads((UNIFIED_HOST / name).read_text(encoding="utf-8"))
    role = template["Resources"]["ConsoleRole"]["Properties"]
    assert role["ManagedPolicyArns"].count(ADMINISTRATOR_ACCESS) == 1
    assert len(role["Policies"]) == 1
    statements = role["Policies"][0]["PolicyDocument"]["Statement"]
    by_sid = {s["Sid"]: s for s in statements}
    assert len(by_sid) == len(statements)
    for sid in READ_STATEMENTS:
        assert sid not in by_sid, (name, sid)
    for statement in statements:
        assert "NotAction" not in statement, (name, statement["Sid"])
        actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        for action in actions:
            assert not action.lower().startswith(("application-signals:", "xray:")), (name, statement["Sid"], action)
    # 명시적 거부 6개는 그대로이고, 화면이 쓰는 읽기를 막는 거부는 없다
    for sid in DENY_SIDS:
        assert by_sid[sid]["Effect"] == "Deny", (name, sid)
    for statement in statements:
        if statement["Effect"] == "Deny":
            actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
            assert not [a for a in actions if a == "*" or a.lower().startswith("cloudwatch:")], (name, statement["Sid"])
    # 역할의 Arn 을 쓰는 접근 항목은 건드리지 않는다
    assert template["Resources"]["MetricsAccessEntry"]["Properties"]["PrincipalArn"] == {
        "Fn::GetAtt": ["ConsoleRole", "Arn"]}


def test_web_and_operator_roles_have_the_same_read_statements():
    """console-web.yaml 주석대로 운영자 역할과 같은 권한을 유지한다."""
    web = {s["Sid"]: s for s in _statements(WEB_TEMPLATE, "ConsoleRole")}
    operator = {s["Sid"]: s for s in _statements(OPERATOR_TEMPLATE, "OperatorRole")}
    for sid in READ_STATEMENTS:
        assert web[sid] == operator[sid], sid


def _web_config(**values) -> dict:
    value = _template(WEB_TEMPLATE)["Resources"]["WebConfigParam"]["Properties"]["Value"]["Fn::Sub"]
    text, variables = value
    # PublicHost: 자체 도메인(DomainName)이 있으면 그 이름, 없으면 CloudFront 기본 주소
    assert set(variables) == {"Bucket", "PublicHost"}
    assert variables["PublicHost"] == {"Fn::If": ["CustomDomain", {"Ref": "DomainName"},
                                                  {"Fn::GetAtt": "Distribution.DomainName"}]}
    raw = dict(values)
    return json.loads(re.sub(r"\$\{([^}]+)\}", lambda m: raw.get(m.group(1), "x-" + m.group(1)), text))


def test_ai_only_web_config_has_cluster_and_account():
    """AI 전용 템플릿의 웹 설정에 클러스터 이름과 계정 ID 가 들어간다 (없으면 화면이 no_cluster, 계정 가림이 빈 값)."""
    config = _web_config()
    assert config["eks_cluster_name"] == "x-EksClusterName"
    assert config["account_id"] == "x-AWS::AccountId"
    assert config["code_bucket"] == "x-Bucket" and config["code_key"] == "x-CodeKey"
    assert set(config) == {"user_pool_id", "client_id", "domain", "public_host", "approver_group",
                           "code_bucket", "code_key", "eks_cluster_name", "account_id"}


def test_ai_only_template_has_no_scenario_switch():
    """시나리오 스위치는 통합 콘솔 템플릿에만 있다: 이 역할은 dbops-unified-metrics 그룹의 Kubernetes 신원이 없다."""
    template = _template(WEB_TEMPLATE)
    text = WEB_TEMPLATE.read_text(encoding="utf-8")
    assert "EnableAppScenarios" not in template["Parameters"]
    assert "EnableAppScenarios" not in text and "app_scenarios_enabled" not in text
    assert "app_scenarios_enabled" not in _web_config()
    # 이 템플릿에는 EKS access entry 가 없다 (랩 access entry 도 없어졌다)
    assert not [name for name, res in template["Resources"].items() if res["Type"] == "AWS::EKS::AccessEntry"]
    # eks:DescribeCluster 문장은 남아 있다: 통합 콘솔 템플릿의 호스트 역할을 바꾸지 않기 위해서다
    describe = next(s for s in _statements(WEB_TEMPLATE, "ConsoleRole") if s["Sid"] == "LabDescribeCluster")
    assert describe["Effect"] == "Allow" and describe["Action"] == "eks:DescribeCluster"


def test_ai_only_bundle_lists_the_application_signals_files():
    """AI 전용 묶음(web/package.py)에도 화면 모듈·서비스 목록·후속 질문 프롬프트가 들어간다."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("appsignals_web_package", AGENT / "web" / "package.py")
    web_package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(web_package)   # 상수와 함수 정의뿐, 실행되는 것은 없다
    expected = ["console/appsignals_api.py", "console/appsignals_routes.py", "workflow/app_services.json",
                "harness-project/prompts/application/ask.md"]
    assert not any("applab" in rel for rel in web_package.FILES)
    assert len(web_package.FILES) == len(set(web_package.FILES))
    for rel in expected:
        assert rel in web_package.FILES, rel
        # 없으면 package.py main() 이 read_bytes 에서 멈춘다
        assert (AGENT / rel).is_file(), rel
    # 기존 파일은 그대로 앞에 있다 (랩 모듈은 없다)
    assert web_package.FILES[:8] == [
        "console/server.py", "console/module_gateway.py", "console/agent_api.py", "console/web_auth.py",
        "console/tool_view.py", "workflow/src/checks.py", "workflow/src/cognito_jwt.py", "harness-project/prompts/ask.md"]
    assert not any("/lab/" in rel for rel in web_package.FILES)
