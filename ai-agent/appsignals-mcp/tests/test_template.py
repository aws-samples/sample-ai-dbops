"""template.yaml 과 deploy.sh 가 tool_policy 와 맞는지 시험 (AWS 호출 없음).

template.yaml 은 글로 읽어 검사한다 (PyYAML 이 없는 환경에서도 돈다). PyYAML 이 있으면 구조로도 한 번 더 본다.
deploy.sh 는 임시 폴더에 복사해 가짜 aws 실행 파일로 돌린다 — 실제 빌드, 업로드, change set 은 일어나지 않는다.
"""

import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import shapes
import tool_policy as tp

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "template.yaml").read_text(encoding="utf-8")
DEPLOY = (ROOT / "deploy.sh").read_text(encoding="utf-8")
ACTION = re.compile(r"(?<![A-Za-z0-9:_-])([a-z0-9-]+:[A-Z][A-Za-z0-9]+)\b")


def section(name: str) -> str:
    """최상위 구획(Parameters, Resources, …)의 본문."""
    match = re.search(rf"^{name}:\n(.*?)(?=^\S|\Z)", TEMPLATE, re.MULTILINE | re.DOTALL)
    assert match, name
    return match.group(1)


def entries(body: str) -> dict[str, str]:
    """구획 안의 2칸 들여쓰기 항목 이름 → 그 항목의 본문 (주석 줄은 건너뛴다)."""
    out, current = {}, None
    for line in body.splitlines():
        head = re.fullmatch(r"  ([A-Za-z0-9]+):\s*", line)
        if head:
            current = head.group(1)
            out[current] = ""
        elif current and not line.lstrip().startswith("#"):
            out[current] += line + "\n"
    return out


def actions(text: str) -> set[str]:
    return {a for a in ACTION.findall(text) if not a.startswith("aws:")} - {"sts:AssumeRole"}


RESOURCES = entries(section("Resources"))
PARAMETERS = entries(section("Parameters"))
OUTPUTS = entries(section("Outputs"))


# ───────────────────────────── 실행 역할 ─────────────────────────────

def test_runtime_role_actions_equal_the_tool_policy_union():
    """많아도 적어도 안 된다: 노출 도구 + find_traces + 감사 보조 + 자기 로그 쓰기."""
    granted = actions(RESOURCES["McpRole"])
    assert granted == tp.role_actions(), (sorted(granted - tp.role_actions()), sorted(tp.role_actions() - granted))
    assert len(granted) == 20


def test_runtime_role_has_no_write_storage_or_log_query_action():
    role = RESOURCES["McpRole"]
    granted = actions(role)
    writes = sorted(a for a in granted if not re.match(r"[a-z0-9-]+:(Get|List|BatchGet)", a))
    assert writes == sorted(tp.OWN_LOG_ACTIONS)  # 자기 로그 스트림 쓰기만
    for prefix in ("s3:", "iam:", "lambda:", "rum:", "bedrock-agentcore:", "logs:StartQuery", "logs:GetQueryResults",
                   "logs:CreateLogGroup", "logs:FilterLogEvents"):
        assert not [a for a in granted if a.startswith(prefix)], prefix
    assert not re.search(r"Action:\s*\"?\*", role) and "NotAction" not in role
    # 로그 쓰기는 이 런타임의 로그 그룹으로 한정, 나머지 읽기는 리소스 단위로 좁힐 수 없어 "*"
    logs = role[role.index("Sid: OwnRuntimeLogs"):]
    assert logs.count("log-group:/aws/bedrock-agentcore/runtimes/${RuntimeName}-*") == 2 and '"*"' not in logs
    assert role[:role.index("Sid: OwnRuntimeLogs")].count('Resource: "*"') == 5
    assert "bedrock-agentcore.amazonaws.com" in role and "aws:SourceAccount" in role and "aws:SourceArn" in role


def test_only_the_gateway_role_policy_can_invoke_the_runtime():
    assert set(RESOURCES) == {"McpRole", "McpRuntime", "McpLogGroup", "GatewayInvokeRuntime", "AppSignalsTarget"}
    invoke = RESOURCES["GatewayInvokeRuntime"]
    assert actions(invoke) == {"bedrock-agentcore:InvokeAgentRuntime"}
    assert "PolicyName: invoke-appsignals-mcp-runtime" in invoke and "RoleName: !Ref GatewayRoleName" in invoke
    assert "!GetAtt McpRuntime.AgentRuntimeArn" in invoke
    assert "${McpRuntime.AgentRuntimeArn}/runtime-endpoint/*" in invoke
    assert '"*"' not in invoke
    for name in ("GatewayInvokeRuntime", "AppSignalsTarget"):
        assert "Condition: WithGatewayTarget" in RESOURCES[name], name
    target = RESOURCES["AppSignalsTarget"]
    assert "Name: appsignals" in target and "DependsOn: GatewayInvokeRuntime" in target
    assert "CredentialProviderType: GATEWAY_IAM_ROLE" in target and "Service: bedrock-agentcore" in target
    assert "ListingMode: DEFAULT" in target
    assert "WithGatewayTarget: !Equals [!Ref EnableGatewayTarget, \"true\"]" in section("Conditions")


# ───────────────────────────── 파라미터, 환경변수, 출력 ─────────────────────────────

def allowed_pattern() -> re.Pattern:
    raw = re.search(r'AllowedPattern: "(.+)"', PARAMETERS["AllowedEnvironments"]).group(1)
    return re.compile(raw.replace("\\\\", "\\"))


def test_parameters_are_the_contract_names_and_allowed_environments_has_no_default():
    assert list(PARAMETERS) == ["EnvName", "CodeKey", "EnableGatewayTarget", "GatewayRoleName", "AllowedEnvironments",
                                "ExcludedOperationPaths"]
    body = PARAMETERS["AllowedEnvironments"]
    assert "Type: String" in body and "Default" not in body and "AllowedPattern" in body
    assert 'Default: "false"' in PARAMETERS["EnableGatewayTarget"]
    assert "appsignals-mcp/code/" in PARAMETERS["CodeKey"]


@pytest.mark.parametrize("value, ok", [
    ("eks:shop-cluster/shop", True),
    ("eks:recording_cluster-01/shop", True),
    ("eks:shop-cluster/shop,eks:shop-cluster/batch", True),
    ("", False), ("shop", False), ("eks:shop-cluster", False), ("eks:shop-cluster/", False),
    ("eks:*/shop", False), ("eks:shop-cluster/*", False), ("*", False),
    ("eks:shop-cluster/shop, eks:shop-cluster/batch", False), ("eks:shop-cluster/shop,", False),
    ("ecs:shop-cluster/shop", False), ("eks:shop-cluster/Shop", False),
    ('eks:c/ns" OR service("x")', False), ("eks:c/ns\neks:d/ns", False),
])
def test_allowed_environments_pattern(value, ok):
    assert bool(allowed_pattern().fullmatch(value)) is ok
    if ok:  # 템플릿이 받는 값은 서버도 받는다
        assert tp.Scope.parse_environments(value) == tuple(value.split(","))


def test_runtime_environment_variables_are_the_contract_names():
    runtime = RESOURCES["McpRuntime"]
    block = runtime[runtime.index("EnvironmentVariables:"):]
    variables = dict(re.findall(r"^        ([A-Z_]+): (.+)$", block, re.MULTILINE))
    assert variables == {"APPSIGNALS_REGION": "!Ref AWS::Region", "MAX_RESULT_CHARS": '"12000"',
                         "TOOL_TIMEOUT_SECONDS": '"120"', "APPSIGNALS_ACCOUNT_ID": "!Ref AWS::AccountId",
                         "APPSIGNALS_ALLOWED_ENVIRONMENTS": "!Ref AllowedEnvironments",
                         "APPSIGNALS_EXCLUDED_OPERATION_PATHS": "!Ref ExcludedOperationPaths"}
    assert {tp.ENV_ACCOUNT_ID, tp.ENV_ALLOWED_ENVIRONMENTS, tp.ENV_EXCLUDED_OPERATION_PATHS} <= set(variables)
    assert int(variables["MAX_RESULT_CHARS"].strip('"')) == tp.DEFAULT_MAX_RESULT_CHARS
    assert float(variables["TOOL_TIMEOUT_SECONDS"].strip('"')) == tp.DEFAULT_TOOL_TIMEOUT_SECONDS
    assert "ProtocolConfiguration: MCP" in runtime and "NetworkMode: PUBLIC" in runtime
    assert "Runtime: PYTHON_3_13" in runtime and "EntryPoint: [main.py]" in runtime
    assert "IdleRuntimeSessionTimeout: 300" in runtime and "AuthorizerConfiguration" not in runtime
    assert 'AgentRuntimeName: !Join ["_", !Split ["-", !Sub "${EnvName}_appsignals_mcp"]]' in runtime
    assert "RetentionInDays: 30" in RESOURCES["McpLogGroup"]


def excluded_paths_pattern() -> re.Pattern:
    raw = re.search(r'AllowedPattern: "(.+)"', PARAMETERS["ExcludedOperationPaths"]).group(1)
    return re.compile(raw.replace("\\\\", "\\"))


def test_excluded_operation_paths_default_is_the_sample_control_path_only():
    """기본값은 예제 서비스의 제어 경로(/chaos)뿐이고, 템플릿은 그 값을 런타임에 항상 넘긴다."""
    body = PARAMETERS["ExcludedOperationPaths"]
    assert 'Default: "/chaos"' in body and "Type: String" in body and "AllowedPattern" in body
    assert tp.OperationExclusion().prefixes == ("/chaos",) == tp.OperationExclusion.from_setting("/chaos").prefixes
    runtime = RESOURCES["McpRuntime"]
    assert f"{tp.ENV_EXCLUDED_OPERATION_PATHS}: !Ref ExcludedOperationPaths" in runtime


@pytest.mark.parametrize("value, ok", [
    ("/chaos", True), ("/chaos,/internal/admin", True), ("/v1.2/_ops-x", True), ("none", True),
    ("/a//b/", True),                       # 서버가 겹친 '/' 와 끝의 '/' 를 정리한다
    ("," .join(f"/p{i}" for i in range(8)), True),
    ("," .join(f"/p{i}" for i in range(9)), False),
    ("", False), ("/", False), ("//", False), ("chaos", False), ("/chaos, /admin", False), ("/chaos,", False),
    ("/*", False), ("*", False), ("/cha os", False), ('/x" OR fault', False), ("/x\n/y", False),
    ("NONE", False), ("/" + "a" * 64, False),
])
def test_excluded_operation_paths_pattern(value, ok):
    assert bool(excluded_paths_pattern().fullmatch(value)) is ok
    if ok:  # 템플릿이 받는 값은 서버도 받는다 (받지 못하면 런타임이 시작하지 않는다)
        exclusion = tp.OperationExclusion.from_setting(value)
        assert bool(exclusion) is (value != "none")
        for clause in exclusion.filter_clauses():   # X-Ray 필터식의 따옴표 안에 넣어도 되는 글자뿐이다
            assert re.fullmatch(r'annotation\[aws\.local\.operation\] != "[A-Z]+ [A-Za-z0-9._/-]+"', clause), clause


def test_outputs_imports_and_exports():
    assert list(OUTPUTS) == ["RuntimeArn", "RuntimeId", "RuntimeVersion", "RuntimeRoleArn", "RuntimeMcpUrl",
                             "GatewayTargetId"]
    assert "Condition: WithGatewayTarget" in OUTPUTS["GatewayTargetId"]
    assert not re.search(r"^\s*Export:", TEMPLATE, re.MULTILINE)  # 내보내는 값이 없다
    imports = set(re.findall(r'"Fn::ImportValue": !Sub "([^"]+)"', TEMPLATE))
    assert imports == {"${EnvName}-ArtifactsBucket", "${EnvName}-GatewayId"}


def test_template_holds_no_account_address_or_host():
    assert tp.find_identifiers(TEMPLATE) == []
    assert not re.search(r"arn:aws:[a-z0-9-]+:[a-z0-9-]*:\d{12}", TEMPLATE)
    assert "${AWS::AccountId}" in TEMPLATE  # 계정은 항상 참조로 쓴다


def test_template_structure_with_a_yaml_parser():
    yaml = pytest.importorskip("yaml", reason="PyYAML 이 있는 환경에서만 구조로 한 번 더 확인")

    class Loader(yaml.SafeLoader):
        pass

    def tagged(loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return {suffix: loader.construct_scalar(node)}
        if isinstance(node, yaml.SequenceNode):
            return {suffix: loader.construct_sequence(node, deep=True)}
        return {suffix: loader.construct_mapping(node, deep=True)}

    Loader.add_multi_constructor("!", tagged)
    template = yaml.load(TEMPLATE, Loader=Loader)
    statements = template["Resources"]["McpRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    granted = set()
    for statement in statements:
        assert statement["Effect"] == "Allow"
        listed = statement["Action"]
        granted |= set([listed] if isinstance(listed, str) else listed)
    assert granted == tp.role_actions()
    assert set(template["Parameters"]) == set(PARAMETERS)
    assert "Default" not in template["Parameters"]["AllowedEnvironments"]
    variables = template["Resources"]["McpRuntime"]["Properties"]["EnvironmentVariables"]
    assert variables[tp.ENV_ACCOUNT_ID] == {"Ref": "AWS::AccountId"}
    assert variables[tp.ENV_ALLOWED_ENVIRONMENTS] == {"Ref": "AllowedEnvironments"}
    assert variables[tp.ENV_EXCLUDED_OPERATION_PATHS] == {"Ref": "ExcludedOperationPaths"}
    assert template["Parameters"]["ExcludedOperationPaths"]["Default"] == "/chaos"
    assert set(template["Outputs"]) == set(OUTPUTS)
    assert all("Export" not in output for output in template["Outputs"].values())


# ───────────────────────────── deploy.sh ─────────────────────────────

FAKE_AWS = textwrap.dedent('''\
    #!/usr/bin/env python3
    """시험용 가짜 aws: 호출을 기록하고 환경변수에 적힌 대로 답한다. AWS 에 접속하지 않는다."""
    import os, sys
    args = sys.argv[1:]
    while args and args[0] in ("--profile", "--region"):
        args = args[2:]
    with open(os.environ["FAKE_AWS_LOG"], "a", encoding="utf-8") as log:
        log.write("\\t".join(args) + "\\n")
    command, text = " ".join(args[:2]), " ".join(args)
    status = os.environ.get("FAKE_STACK_STATUS", "")
    if command == "cloudformation describe-stacks":
        if not status:
            sys.exit(255)
        if "StackStatus" in text:
            print(status)
        elif "ParameterKey=='EnableGatewayTarget'" in text:
            print(os.environ.get("FAKE_PARAM_ENABLE", "None"))
        elif "ParameterKey=='AllowedEnvironments'" in text:
            print(os.environ.get("FAKE_PARAM_ENVIRONMENTS", "None"))
        elif "ParameterKey=='ExcludedOperationPaths'" in text:
            print(os.environ.get("FAKE_PARAM_EXCLUDED", "None"))
    elif command == "cloudformation list-exports":
        print("fake-artifacts" if "ArtifactsBucket" in text else "gw-fake")
    elif command == "bedrock-agentcore-control get-gateway":
        print("role/fake-gateway-role")
    elif command == "sts get-caller-identity":
        print("0" * 12 + "\\tx:assumed-role/Admin/session")
    elif command == "cloudformation describe-change-set":
        print("Modify\\tMcpRuntime\\tAWS::BedrockAgentCore::Runtime\\tFalse")
    elif command == "cloudformation create-change-set":
        print("change-set-id")
    ''')


@pytest.fixture
def deploy(tmp_path):
    """deploy.sh 를 임시 폴더에서 plan 모드로 돌린다 → run(env) = (종료 코드, 출력, aws 호출 목록)."""
    package = tmp_path / "ai-agent" / "appsignals-mcp"
    package.mkdir(parents=True)
    shutil.copy(ROOT / "deploy.sh", package / "deploy.sh")
    shutil.copy(ROOT / "template.yaml", package / "template.yaml")
    shutil.copy(ROOT.parent / "deploy-common.sh", tmp_path / "ai-agent" / "deploy-common.sh")
    # 빌드 자리: zip 하나만 만든다 (실제 build.py 는 PyPI 에서 휠을 내려받는다)
    (package / "build.py").write_text(
        "from pathlib import Path\nout = Path(__file__).parent / 'build'\nout.mkdir(exist_ok=True)\n"
        "(out / 'appsignals-mcp.zip').write_bytes(b'not a real package')\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "aws"
    fake.write_text(FAKE_AWS.replace("#!/usr/bin/env python3", "#!" + sys.executable), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "aws.log"

    def run(mode="plan", **variables):
        log.write_text("", encoding="utf-8")
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path),
               "AWS_PROFILE": "fake", "AWS_REGION": "us-east-1", "ENV_NAME": "unit",
               "BUILD_PYTHON": sys.executable, "FAKE_AWS_LOG": str(log), **variables}
        done = subprocess.run(["bash", str(package / "deploy.sh"), mode], env=env, capture_output=True, text=True,
                              timeout=60)
        calls = [line.split("\t") for line in log.read_text(encoding="utf-8").splitlines()]
        return done.returncode, done.stdout + done.stderr, calls

    run.package = package
    return run


def parameters(calls):
    """create-change-set 에 넘어간 --parameters 값 (없으면 None)."""
    for call in calls:
        if call[:2] == ["cloudformation", "create-change-set"]:
            start = call.index("--parameters") + 1
            end = next(i for i in range(start, len(call)) if call[i].startswith("--"))
            return call[start:end], call[call.index("--change-set-type") + 1]
    return None


def commands(calls):
    return [" ".join(call[:2]) for call in calls]


def test_deploy_script_is_valid_bash_and_uses_the_template_pattern():
    subprocess.run(["bash", "-n", str(ROOT / "deploy.sh")], check=True)
    in_script = re.search(r"ENVIRONMENT_PATTERN='(.+)'", DEPLOY).group(1)
    in_template = re.search(r'AllowedPattern: "(.+)"', PARAMETERS["AllowedEnvironments"]).group(1)
    assert in_script == in_template
    assert 'ParameterKey=AllowedEnvironments,ParameterValue=\'${APP_SIGNALS_ENVIRONMENT}\'' in DEPLOY
    in_script = re.search(r"EXCLUDED_PATHS_PATTERN='(.+)'", DEPLOY).group(1)
    in_template = re.search(r'AllowedPattern: "(.+)"', PARAMETERS["ExcludedOperationPaths"]).group(1)
    assert in_script == in_template
    assert re.search(r"DEFAULT_EXCLUDED_PATHS='(.+)'", DEPLOY).group(1) == "/chaos"
    assert 'ParameterKey=ExcludedOperationPaths,ParameterValue=\'${APP_SIGNALS_EXCLUDED_PATHS}\'' in DEPLOY
    assert "--template-body" in DEPLOY and "CAPABILITY_IAM" in DEPLOY


def test_new_stack_needs_app_signals_environment(deploy):
    code, output, calls = deploy()
    assert code == 1 and "APP_SIGNALS_ENVIRONMENT 를 지정하세요" in output
    assert commands(calls) == ["cloudformation describe-stacks"]  # 스택 상태만 읽고 멈춘다
    assert not (deploy.package / "build").exists()                 # 빌드도 업로드도 하지 않았다


def test_new_stack_passes_the_environment_as_allowed_environments(deploy):
    code, output, calls = deploy(APP_SIGNALS_ENVIRONMENT="eks:shop-cluster/shop")
    assert code == 0, output
    values, kind = parameters(calls)
    assert kind == "CREATE"
    assert values[0] == "ParameterKey=EnvName,ParameterValue=unit"
    assert re.fullmatch(r"ParameterKey=CodeKey,ParameterValue=appsignals-mcp/code/appsignals-mcp-[0-9a-f]{12}\.zip",
                        values[1])
    assert values[2:] == ["ParameterKey=EnableGatewayTarget,ParameterValue=false",
                          "ParameterKey=GatewayRoleName,ParameterValue=fake-gateway-role",
                          "ParameterKey=AllowedEnvironments,ParameterValue='eks:shop-cluster/shop'",
                          "ParameterKey=ExcludedOperationPaths,ParameterValue='/chaos'"]  # 주지 않아도 기본값을 넘긴다
    assert "AllowedEnvironments=eks:shop-cluster/shop" in output and "plan 만 수행했습니다" in output
    assert "ExcludedOperationPaths=/chaos" in output
    done = [command for command in commands(calls) if command != "sts get-caller-identity"]  # 신원 검사 제외
    assert "cloudformation execute-change-set" not in done  # plan 은 실행하지 않는다
    # CREATE change set 만 있던 빈 스택은 change set 과 함께 지운다
    assert done[-3:] == ["cloudformation delete-change-set", "cloudformation delete-stack", "cloudformation wait"]
    assert commands(calls).count("sts get-caller-identity") >= 1  # 변경 전에 대상 계정·역할을 확인한다
    assert "s3 cp" not in done  # 같은 키가 이미 있다고 답했다 (head-object)


def test_existing_stack_keeps_its_values_when_the_variables_are_unset(deploy):
    code, output, calls = deploy(FAKE_STACK_STATUS="UPDATE_COMPLETE", FAKE_PARAM_ENABLE="true",
                                 FAKE_PARAM_ENVIRONMENTS="eks:shop-cluster/shop,eks:shop-cluster/batch")
    assert code == 0, output
    assert "ENABLE_GATEWAY_TARGET 미지정 → 스택의 현재 값 유지: true" in output
    assert "APP_SIGNALS_ENVIRONMENT 미지정 → 스택의 현재 값 유지: eks:shop-cluster/shop,eks:shop-cluster/batch" in output
    values, kind = parameters(calls)
    assert kind == "UPDATE"
    assert values[2] == "ParameterKey=EnableGatewayTarget,ParameterValue=true"
    assert values[4] == "ParameterKey=AllowedEnvironments,ParameterValue='eks:shop-cluster/shop,eks:shop-cluster/batch'"
    assert "cloudformation delete-stack" not in commands(calls)  # 있는 스택은 지우지 않는다


def test_existing_stack_without_the_parameter_stops_before_building(deploy):
    """이 파라미터가 생기기 전에 만든 스택: 유지할 값이 없다 → 값을 추측하지 않는다."""
    code, output, calls = deploy(FAKE_STACK_STATUS="UPDATE_COMPLETE", FAKE_PARAM_ENABLE="false")
    assert code == 1 and "APP_SIGNALS_ENVIRONMENT 를 지정하세요" in output
    assert "cloudformation create-change-set" not in commands(calls)
    assert not (deploy.package / "build").exists()

    code, output, calls = deploy(FAKE_STACK_STATUS="UPDATE_COMPLETE", FAKE_PARAM_ENABLE="false",
                                 APP_SIGNALS_ENVIRONMENT="eks:shop-cluster/shop", ENABLE_GATEWAY_TARGET="true")
    assert code == 0, output
    values, kind = parameters(calls)
    assert kind == "UPDATE" and values[2] == "ParameterKey=EnableGatewayTarget,ParameterValue=true"
    assert values[4] == "ParameterKey=AllowedEnvironments,ParameterValue='eks:shop-cluster/shop'"
    assert "ParameterKey=='AllowedEnvironments'" not in " ".join(sum(calls, []))  # 지정한 값은 스택에서 읽지 않는다


def test_excluded_paths_keep_the_stack_value_or_fall_back_to_the_default(deploy):
    stack = {"FAKE_STACK_STATUS": "UPDATE_COMPLETE", "FAKE_PARAM_ENABLE": "false",
             "FAKE_PARAM_ENVIRONMENTS": "eks:shop-cluster/shop"}
    # 이 파라미터가 생기기 전에 만든 스택 (describe-stacks 가 None 을 준다): 기본값을 넘긴다 — 제외 없이 배포하지 않는다
    code, output, calls = deploy(**stack)
    assert code == 0, output
    assert parameters(calls)[0][5] == "ParameterKey=ExcludedOperationPaths,ParameterValue='/chaos'"
    assert "APP_SIGNALS_EXCLUDED_PATHS 미지정 → 기본값: /chaos" in output
    # 스택에 값이 있으면 유지한다 (끈 것도 유지한다)
    for current in ("/chaos,/internal/admin", "none"):
        code, output, calls = deploy(**stack, FAKE_PARAM_EXCLUDED=current)
        assert code == 0, output
        assert parameters(calls)[0][5] == f"ParameterKey=ExcludedOperationPaths,ParameterValue='{current}'"
        assert f"APP_SIGNALS_EXCLUDED_PATHS 미지정 → 스택의 현재 값 유지: {current}" in output
    # 변수를 주면 그 값이고 스택에서 읽지 않는다
    code, output, calls = deploy(**stack, FAKE_PARAM_EXCLUDED="none", APP_SIGNALS_EXCLUDED_PATHS="/chaos,/ops")
    assert code == 0, output
    assert parameters(calls)[0][5] == "ParameterKey=ExcludedOperationPaths,ParameterValue='/chaos,/ops'"
    assert "ParameterKey=='ExcludedOperationPaths'" not in " ".join(sum(calls, []))
    assert "ExcludedOperationPaths=/chaos,/ops" in output


@pytest.mark.parametrize("value", ["chaos", "/", "/chaos, /admin", "/*", "NONE", '/x" OR fault'])
def test_invalid_excluded_paths_value_stops_before_any_aws_call(deploy, value):
    code, output, calls = deploy(APP_SIGNALS_EXCLUDED_PATHS=value, APP_SIGNALS_ENVIRONMENT="eks:shop-cluster/shop",
                                 FAKE_STACK_STATUS="UPDATE_COMPLETE")
    assert code == 1 and "APP_SIGNALS_EXCLUDED_PATHS 형식" in output
    assert calls == []


@pytest.mark.parametrize("value", ["shop", "*", "eks:*/shop", "eks:shop-cluster/shop, eks:shop-cluster/batch",
                                   "eks:shop-cluster", "ecs:shop-cluster/shop"])
def test_invalid_environment_value_stops_before_any_aws_call(deploy, value):
    code, output, calls = deploy(APP_SIGNALS_ENVIRONMENT=value, FAKE_STACK_STATUS="UPDATE_COMPLETE")
    assert code == 1 and "APP_SIGNALS_ENVIRONMENT 형식" in output
    assert calls == []


def test_fixture_environment_matches_the_template_pattern():
    assert allowed_pattern().fullmatch(shapes.ENVIRONMENT)
    assert allowed_pattern().fullmatch(os.environ[tp.ENV_ALLOWED_ENVIRONMENTS])
