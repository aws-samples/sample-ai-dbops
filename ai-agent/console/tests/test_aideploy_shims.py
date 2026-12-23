"""
AI 스택 배포 작업의 aws / shasum 문(aideploy/aws_shim.py, shasum_shim.py) 오프라인 시험.

실제 aws CLI 는 한 번도 실행하지 않는다: "진짜 aws" 자리에는 받은 인자를 적기만 하는 임시 스크립트를 둔다.
고정된 배포 스크립트 다섯 개는 저장소에서 읽기만 하고, 실행은 임시 디렉터리의 사본에서 가짜 aws·가짜 빌드
인터프리터로 한다 (저장소 안에는 build/ 나 .venv 가 생기지 않는다).

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_aideploy_shims.py
"""

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import runner_kit as kit  # noqa: E402
from aideploy import aws_shim, contract, shasum_shim, workspace  # noqa: E402

REPO = kit.REPO
SCRIPT_FILES = {key: REPO / rel for key, rel in contract.SCRIPTS.items()}
COMMON = REPO / "ai-agent" / "deploy-common.sh"
LEAD = ["--profile", contract.WEB_PROFILE, "--region", kit.REGION]          # deploy-common.sh 가 앞에 붙이는 것
SHIM_ENV = {"AI_DEPLOY_STACKS": ",".join(kit.STACK_NAMES), "AI_DEPLOY_CFN_ROLE_ARN": kit.SERVICE_ROLE}


def classify(*args, **env):
    return aws_shim.classify([*LEAD, *args], {**SHIM_ENV, **env})


@pytest.fixture
def box(tmp_path):
    """bin/aws, bin/shasum 과 가짜 '진짜 aws' 가 있는 작업 디렉터리. → (환경, 가짜 aws 가 받은 인자를 읽는 함수)"""
    work = tmp_path / "work"
    work.mkdir()
    made = workspace.write_shims(work)
    log = tmp_path / "aws.log"
    real = kit.fake_bin(tmp_path / "realbin", log) / "aws"
    env = {"PATH": os.pathsep.join([made["bin"], "/usr/bin", "/bin"]), "AI_DEPLOY_PYTHON": sys.executable,
           "AI_DEPLOY_LIBEXEC": made["libexec"], "AI_DEPLOY_REAL_AWS": str(real), "HOME": str(tmp_path), **SHIM_ENV}

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return env, calls


def run_aws(env, *args):
    return subprocess.run(["aws", *args], env=env, capture_output=True, text=True, timeout=60)


# ───────────────────────────── 고정 스크립트의 명령 모양 ─────────────────────────────

def aws_shapes(text: str) -> set:
    """스크립트 본문에서 `aws <서비스> <작업>` 모양을 모은다 (주석 줄 제외, 줄 이음 포함, 앞의 전역 옵션 건너뜀)."""
    lines = [line for line in text.replace("\\\n", " ").splitlines() if not line.lstrip().startswith("#")]
    found = set()
    for line in lines:
        # 서비스 이름에는 하이픈이 있을 수 있다 (bedrock-agentcore-control)
        for match in re.finditer(r'(?<![\w./-])aws\s+((?:--[a-z-]+\s+"\$[A-Z_]+"\s+)*)([a-z0-9][a-z0-9-]*)\s+([a-z][a-z0-9-]+)', line):
            found.add((match.group(2), match.group(3)))
    return found


EXPECTED_SHAPES = {
    ("sts", "get-caller-identity"): "pass",
    ("cloudformation", "describe-stacks"): "pass",
    ("cloudformation", "list-exports"): "pass",
    ("cloudformation", "wait"): "pass",
    ("cloudformation", "deploy"): "role",
    ("cloudformation", "delete-stack"): "refuse",
    ("s3", "cp"): "pass",
    ("lambda", "invoke"): "pass",
    ("amp", "list-workspaces"): "pass",
    # 서비스 조사 도구의 콘솔 작업용 스크립트 (ai-agent/appsignals-mcp/deploy-console.sh)
    ("s3api", "head-object"): "pass",
    ("bedrock-agentcore-control", "get-gateway"): "pass",
    ("bedrock-agentcore-control", "synchronize-gateway-targets"): "pass",
    # harness-project/deploy.sh: VPC 모드 엔드포인트를 정하려고 VPC 를 읽는다 (읽기 전용)
    ("cloudformation", "describe-stack-resources"): "pass",
    ("ec2", "describe-vpcs"): "pass",
    ("ec2", "describe-vpc-attribute"): "pass",
    ("ec2", "describe-subnets"): "pass",
    ("ec2", "describe-route-tables"): "pass",
    ("ec2", "describe-vpc-endpoints"): "pass",
}


@pytest.mark.parametrize("name", [*SCRIPT_FILES, "common"])
def test_shim__each_real_deploy_script_passes_bash_n(name):
    text = (SCRIPT_FILES.get(name) or COMMON).read_text(encoding="utf-8")
    done = subprocess.run(["bash", "-n"], input=text, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_shim__every_aws_command_line_shape_in_the_deploy_scripts_is_classified():
    shapes = aws_shapes(COMMON.read_text(encoding="utf-8"))
    for path in SCRIPT_FILES.values():
        shapes |= aws_shapes(path.read_text(encoding="utf-8"))
    # 고정 스크립트에 새 모양이 생기면 여기서 걸린다: 그때 shim 의 분류를 다시 본다
    assert shapes == set(EXPECTED_SHAPES)
    # 스택을 지우는 모양(cleanup 모드)은 다섯 스크립트에만 있다. 작업은 그 모드를 쓰지 않고, 쓰더라도 거절된다
    assert ("cloudformation", "delete-stack") not in aws_shapes(SCRIPT_FILES[kit.TOOL].read_text(encoding="utf-8"))
    for (service, operation), expected in EXPECTED_SHAPES.items():
        extra = ["--stack-name", kit.NAMES["gateway"]] if operation == "deploy" else []
        action, value = classify(service, operation, *extra)
        assert action == expected, (service, operation, value)
        if action == "pass":
            assert value == [*LEAD, service, operation]                      # 한 글자도 바꾸지 않는다
        if action == "role":
            assert value == [*LEAD, service, operation, *extra, "--role-arn", kit.SERVICE_ROLE]
    assert classify("amp", "list-workspaces", AI_DEPLOY_AMP_NONE="1") == ("answer", "None")


def test_shim__deploy_common_puts_profile_and_region_first():
    """shim 이 건너뛰어야 하는 앞부분이 실제 스크립트의 것과 같다."""
    text = COMMON.read_text(encoding="utf-8")
    assert 'command aws --profile "$AWS_PROFILE" --region "$AWS_REGION" "$@"' in text
    assert 'command aws --profile "$AWS_PROFILE" --region "$AWS_REGION" \\\n    sts get-caller-identity' in text


@pytest.mark.parametrize("lead", [
    [], ["--profile", "p"], ["--profile=p", "--region=r"], ["--region", "r", "--profile", "p", "--no-cli-pager"],
    ["--output", "text", "--debug"], ["--endpoint-url", "https://example.internal"],
])
def test_shim__leading_global_options_are_skipped(lead):
    assert aws_shim.split_command([*lead, "cloudformation", "deploy", "--stack-name", "x"])[:2] == ("cloudformation", "deploy")
    action, value = aws_shim.classify([*lead, "cloudformation", "deploy", "--stack-name", kit.NAMES["bootstrap"]], SHIM_ENV)
    assert action == "role" and value[-2:] == ["--role-arn", kit.SERVICE_ROLE] and value[:len(lead)] == lead
    assert aws_shim.classify([*lead, "cloudformation", "delete-stack", "--stack-name", "x"], SHIM_ENV)[0] == "refuse"
    assert aws_shim.classify([*lead, "s3", "cp", "a", "b"], SHIM_ENV) == ("pass", [*lead, "s3", "cp", "a", "b"])


# 인증서 검증을 끄는 CLI 전역 옵션. 리터럴로 쓰지 않고 조각을 이어 만든다 (shim 은 이 옵션을 거절해야 한다)
TLS_VERIFY_OFF_FLAG = "--no-" + "verify-" + "ssl"


@pytest.mark.parametrize("argv", [
    [TLS_VERIFY_OFF_FLAG, "s3", "cp", "a", "b"],
    ["--endpoint-url", "https://example.internal", TLS_VERIFY_OFF_FLAG, "s3", "cp", "a", "b"],
    ["--profile", "p", "cloudformation", "deploy", "--stack-name", "x", TLS_VERIFY_OFF_FLAG],
    ["sts", "get-caller-identity", TLS_VERIFY_OFF_FLAG],
])
def test_shim__tls_verification_off_flag_is_refused(argv):
    action, _ = aws_shim.classify(argv, SHIM_ENV)
    assert action == "refuse"


def test_shim__role_is_added_only_for_the_five_stack_names():
    for name in kit.STACK_NAMES:
        action, value = classify("cloudformation", "deploy", "--stack-name", name, "--template-file", "t.yaml",
                                 "--parameter-overrides", "EnvName=x", "--capabilities", "CAPABILITY_IAM")
        assert action == "role" and value[-2:] == ["--role-arn", kit.SERVICE_ROLE]
        assert classify("cloudformation", "deploy", f"--stack-name={name}")[0] == "role"
    refused = [
        ["--stack-name", kit.NAMES["deployer"]],                             # 배포 스택은 스크립트가 건드릴 수 없다
        ["--stack-name", f"{kit.ENV}-appsignals-mcp"],
        ["--stack-name", f"{kit.ENV}-console"],
        ["--stack-name", "other-env-gateway"],
        ["--template-file", "t.yaml"],                                       # 이름 없음
        ["--stack-name", kit.STACK_NAMES[0], "--stack-name", kit.STACK_NAMES[1]],
        ["--stack-name"],
        ["--stack", kit.STACK_NAMES[0]],                                     # 줄여 쓴 옵션
        ["--stack-name", kit.STACK_NAMES[0], "--role-arn", "another-role"],  # 이미 역할이 있다
        ["--stack-name", kit.STACK_NAMES[0], "--role-arn=another-role"],
        ["--stack-name", kit.STACK_NAMES[0], "--role", "another-role"],
        ["--stack-name", kit.STACK_NAMES[0], "--r", "another-role"],         # CLI 가 --role-arn 으로 받아들일 수 있는 가장 짧은 모양
        ["--stack-name", kit.STACK_NAMES[0], "--ro=another-role"],
        ["--s", "other-env-gateway", "--stack-name", kit.STACK_NAMES[0]],
        ["--st", "other-env-gateway", "--stack-name", kit.STACK_NAMES[0]],
    ]
    for extra in refused:
        assert classify("cloudformation", "deploy", *extra)[0] == "refuse", extra
    assert aws_shim.classify([*LEAD, "cloudformation", "deploy", "--stack-name", kit.STACK_NAMES[0]],
                             {"AI_DEPLOY_STACKS": ",".join(kit.STACK_NAMES)})[0] == "refuse"       # 역할이 없다
    assert aws_shim.classify([*LEAD, "cloudformation", "deploy", "--stack-name", kit.STACK_NAMES[0]],
                             {"AI_DEPLOY_CFN_ROLE_ARN": kit.SERVICE_ROLE})[0] == "refuse"           # 이름 목록이 없다


MUTATING = ["create-stack", "update-stack", "delete-stack", "create-change-set", "execute-change-set",
            "delete-change-set", "set-stack-policy", "update-termination-protection", "continue-update-rollback",
            "rollback-stack", "cancel-update-stack", "create-stack-set", "delete-stack-instances", "package",
            "signal-resource", "register-type", "an-operation-added-later"]
READ_ONLY = ["describe-stacks", "describe-stack-events", "describe-stack-resources", "list-exports", "list-imports",
             "list-stack-resources", "get-template", "get-template-summary", "wait", "validate-template"]


def test_shim__other_mutating_cloudformation_operations_are_refused():
    for operation in MUTATING:
        action, _ = classify("cloudformation", operation, "--stack-name", kit.STACK_NAMES[0])
        assert action == "refuse", operation
    for operation in READ_ONLY:
        assert classify("cloudformation", operation, "--stack-name", "x")[0] == "pass", operation
    assert classify("cloudformation")[0] == "refuse"                          # 작업 이름이 없다
    assert aws_shim.classify(["--unknown-option", "cloudformation", "describe-stacks"], SHIM_ENV)[0] == "refuse"


def test_shim__operation_is_the_word_after_the_global_options_not_an_option_value():
    """전역 옵션의 값이 읽기 전용 작업 이름처럼 생겨도 속지 않는다: 진짜 CLI 가 실행할 작업으로 분류한다."""
    name = kit.STACK_NAMES[0]
    smuggled = [
        ["cloudformation", "--query", "describe-stacks", "delete-stack", "--stack-name", name],
        ["cloudformation", "--output", "list-exports", "update-stack", "--stack-name", name],
        ["cloudformation", "--region", "get-template", "create-change-set", "--stack-name", name],
        ["cloudformation", "--query=wait", "delete-stack", "--stack-name", name],
        ["cloudformation", "--no-paginate", "--profile", "validate-template", "execute-change-set"],
        ["cloudformation", "--output", "deploy", "update-stack", "--stack-name", name],      # deploy 가 아니다: 역할도 붙이지 않는다
        ["cloudformation", "--unknown-option", "describe-stacks", "delete-stack"],          # 사이에 모르는 옵션: 작업을 알 수 없다
        ["cloudformation", "--query"],
    ]
    for args in smuggled:
        assert classify(*args)[0] == "refuse", args
        assert aws_shim.classify(args, SHIM_ENV)[0] == "refuse", args         # 앞에 --profile/--region 이 없어도
    # 서비스 뒤에 전역 옵션이 와도 진짜 작업이 읽기 전용이면 그대로 넘기고, deploy 면 역할을 붙인다
    assert classify("cloudformation", "--output", "text", "describe-stacks", "--stack-name", name)[0] == "pass"
    assert classify("cloudformation", "--no-cli-pager", "--query", "delete-stack", "list-exports")[0] == "pass"
    action, value = classify("cloudformation", "--output", "json", "deploy", "--stack-name", name)
    assert action == "role" and value[-2:] == ["--role-arn", kit.SERVICE_ROLE]
    assert aws_shim.split_command(["cloudformation", "--query", "describe-stacks", "delete-stack"])[:2] == (
        "cloudformation", "delete-stack")
    assert aws_shim.split_command(["s3", "--weird", "cp", "a", "b"])[:2] == ("s3", None)
    # 다른 서비스는 작업을 알 수 없어도 그대로 넘긴다. amp 의 답은 진짜 작업이 list-workspaces 일 때만 한다
    assert aws_shim.classify(["s3", "--weird", "cp", "a", "b"], SHIM_ENV) == ("pass", ["s3", "--weird", "cp", "a", "b"])
    assert classify("amp", "--output", "text", "list-workspaces", AI_DEPLOY_AMP_NONE="1") == ("answer", "None")
    assert classify("amp", "--query", "list-workspaces", "delete-workspace", AI_DEPLOY_AMP_NONE="1")[0] == "pass"


def test_shim__refusal_exits_64_without_calling_the_real_cli(box):
    env, calls = box
    for args in (["cloudformation", "delete-stack", "--stack-name", kit.STACK_NAMES[0]],
                 ["cloudformation", "deploy", "--stack-name", "other-env-gateway"],
                 ["cloudformation", "deploy", "--stack-name", kit.STACK_NAMES[0], "--role-arn", "x"]):
        done = run_aws(env, *LEAD, *args)
        assert done.returncode == 64 == aws_shim.REFUSED
        assert "거절" in done.stderr and done.stdout == ""
    assert calls() == []


def test_shim__launcher_passes_everything_else_to_the_real_cli_unchanged(box):
    env, calls = box
    args = [*LEAD, "s3", "cp", "a file with spaces", "s3://example-bucket/key", "--only-show-errors"]
    done = run_aws(env, *args)
    assert done.returncode == 0 and done.stdout.startswith("fake-aws ")
    query = "Stacks[0].Outputs[?OutputKey=='ArtifactsBucket'].OutputValue"
    run_aws(env, *LEAD, "cloudformation", "describe-stacks", "--stack-name", "x", "--query", query, "--output", "text")
    run_aws(env, *LEAD, "cloudformation", "deploy", "--stack-name", kit.NAMES["executor"], "--template-file", "t.yaml")
    assert calls() == [
        args,
        [*LEAD, "cloudformation", "describe-stacks", "--stack-name", "x", "--query", query, "--output", "text"],
        [*LEAD, "cloudformation", "deploy", "--stack-name", kit.NAMES["executor"], "--template-file", "t.yaml",
         "--role-arn", kit.SERVICE_ROLE],
    ]


def test_shim__missing_or_self_referencing_real_cli_is_refused(box):
    env, calls = box
    without = {k: v for k, v in env.items() if k != "AI_DEPLOY_REAL_AWS"}
    assert run_aws(without, *LEAD, "s3", "ls").returncode == 64
    itself = {**env, "AI_DEPLOY_REAL_AWS": str(Path(env["AI_DEPLOY_LIBEXEC"]).parent / "bin" / "aws")}
    assert run_aws(itself, *LEAD, "s3", "ls").returncode == 64                # 자기 자신을 다시 부르지 않는다
    assert calls() == []


def amp_lines() -> list:
    """gateway/deploy.sh 에서 AMP 워크스페이스를 고르는 두 줄 (그대로)."""
    lines = SCRIPT_FILES["gateway"].read_text(encoding="utf-8").splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith('AMP_ID="${AMP_WORKSPACE_ID:-$(aws amp list-workspaces'))
    assert lines[index + 1].startswith('[[ "$AMP_ID" == "None" ]] && AMP_ID=""')
    return lines[index:index + 2]


def run_amp_lines(env, tmp_path, **extra):
    script = tmp_path / "amp.sh"
    script.write_text("\n".join(["set -euo pipefail", f"source '{COMMON}'", *amp_lines(),
                                 "printf 'AMP_ID=[%s]\\n' \"$AMP_ID\""]) + "\n", encoding="utf-8")
    full = {**env, "AWS_PROFILE": contract.WEB_PROFILE, "AWS_REGION": kit.REGION, "INFRA_PREFIX": kit.PREFIX, **extra}
    return subprocess.run(["bash", str(script)], env=full, capture_output=True, text=True, timeout=60)


def test_shim__exact_amp_line_of_gateway_script_answers_none_only_with_the_flag(box, tmp_path):
    env, calls = box
    answered = run_amp_lines(env, tmp_path, AI_DEPLOY_AMP_NONE="1")
    assert answered.returncode == 0, answered.stderr
    assert answered.stdout == "AMP_ID=[]\n"                                   # None → 스크립트가 빈 값으로 바꾼다
    assert calls() == []                                                      # AWS 를 부르지 않았다

    passed = run_amp_lines(env, tmp_path)
    assert passed.returncode == 0, passed.stderr
    expression = f"workspaces[?starts_with(alias, '{kit.PREFIX}')].workspaceId | [0]"
    assert calls() == [[*LEAD, "amp", "list-workspaces", "--query", expression, "--output", "text"]]
    assert passed.stdout.startswith("AMP_ID=[fake-aws ")                      # 진짜 CLI 의 답이 그대로 쓰인다

    for value in ("0", "", "true"):                                           # 정확히 "1" 일 때만
        assert aws_shim.classify([*LEAD, "amp", "list-workspaces"], {**SHIM_ENV, "AI_DEPLOY_AMP_NONE": value})[0] == "pass"
    assert classify("amp", "describe-workspace", AI_DEPLOY_AMP_NONE="1")[0] == "pass"

    chosen = run_amp_lines(env, tmp_path, AMP_WORKSPACE_ID="ws-0a1b2c3d-example", AI_DEPLOY_AMP_NONE="1")
    assert chosen.stdout == "AMP_ID=[ws-0a1b2c3d-example]\n"                  # 지정한 값이 있으면 묻지도 않는다


# ───────────────────────────── 실제 스크립트를 사본에서, 가짜 aws 로 ─────────────────────────────

FAKE_AWS = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
open({log!r}, "a").write(json.dumps(args) + "\n")
text = " ".join(args)
marker = {marker!r}
if "sts get-caller-identity" in text:
    print({account!r} + "\t" + {caller!r})
elif "cloudformation describe-stacks" in text:
    if "ActivityPolicyBundled" in text:
        if not os.path.exists(marker):
            print("\nAn error occurred (ValidationError) when calling the DescribeStacks operation: "
                  "Stack with id " + args[args.index("--stack-name") + 1] + " does not exist", file=sys.stderr)
            sys.exit(255)
        print("no")
    else:
        if not os.path.exists(marker):
            sys.exit(255)
        print("example-artifacts-bucket" if "ArtifactsBucket" in text else "ok")
elif "cloudformation deploy" in text:
    open(marker, "w").close()
elif "cloudformation list-exports" in text:
    if "-VpcId'" in text:
        print("vpc-0a1b2c3d")
    elif "-PrivateSubnets'" in text:
        print("subnet-0a000001,subnet-0b000002,subnet-0a000003")
    else:
        print("example-artifacts-bucket")
elif "cloudformation describe-stack-resources" in text:
    sys.exit(255)                                   # 스택이 아직 없다
elif "ec2 describe-vpcs" in text:
    print(json.dumps({{"Vpcs": [{{"VpcId": "vpc-0a1b2c3d", "CidrBlock": "198.51.100.0/24", "CidrBlockAssociationSet": [
        {{"CidrBlock": "198.51.100.0/24", "CidrBlockState": {{"State": "associated"}}}}]}}]}}))
elif "ec2 describe-vpc-attribute" in text:
    print("True")
elif "ec2 describe-subnets" in text:
    print(json.dumps({{"Subnets": [
        {{"SubnetId": "subnet-0a000001", "AvailabilityZone": "ap-northeast-2a", "AvailabilityZoneId": "apne2-az1"}},
        {{"SubnetId": "subnet-0b000002", "AvailabilityZone": "ap-northeast-2b", "AvailabilityZoneId": "apne2-az2"}},
        {{"SubnetId": "subnet-0a000003", "AvailabilityZone": "ap-northeast-2a", "AvailabilityZoneId": "apne2-az1"}}]}}))
elif "ec2 describe-route-tables" in text:
    print(json.dumps({{"RouteTables": [
        {{"RouteTableId": "rtb-0000main", "Associations": [{{"Main": True}}]}},
        {{"RouteTableId": "rtb-00000a01", "Associations": [{{"SubnetId": "subnet-0a000001"}}, {{"SubnetId": "subnet-0a000003"}}]}}]}}))
elif "ec2 describe-vpc-endpoints" in text:
    # 다른 곳에서 만든 ecr.dkr 엔드포인트(프라이빗 DNS)와, 기본 라우팅 테이블에 붙은 S3 게이트웨이 엔드포인트가 이미 있다
    print(json.dumps({{"VpcEndpoints": [
        {{"VpcEndpointId": "vpce-0theirs1", "ServiceName": "com.amazonaws.{region}.ecr.dkr", "VpcEndpointType": "Interface",
         "PrivateDnsEnabled": True, "State": "available"}},
        {{"VpcEndpointId": "vpce-0theirs2", "ServiceName": "com.amazonaws.{region}.s3", "VpcEndpointType": "Gateway",
         "RouteTableIds": ["rtb-0000main"], "State": "available"}}]}}))
elif "amp list-workspaces" in text:
    print("ws-chosen-by-alias")
'''
FAKE_BUILD_PYTHON = '''#!/bin/sh
# 빌드 인터프리터 자리: build.py 가 남길 파일만 만든다 (pip, 네트워크 없음)
dir=$(cd "$(dirname "$1")" && pwd)
mkdir -p "$dir/build/schemas"
for f in db-bootstrap.zip dbops-diag.zip schemas/diag.json dbops-executor.zip dbops-steps.zip statemachine.asl.json; do
  printf 'artifact' > "$dir/build/$f"
done
'''
ARTIFACT_PREFIX = hashlib.sha256(b"artifact").hexdigest()[:12]


@pytest.fixture
def private_copy(tmp_path):
    """고정 소스의 사본 + shim + 가짜 aws + 가짜 빌드 인터프리터. → (스크립트 실행 함수, aws 호출 기록 함수, 사본 경로)"""
    work = tmp_path / "work"
    src = work / "src"
    src.mkdir(parents=True)
    workspace.copy_sources(REPO, src)
    made = workspace.write_shims(work)
    log, marker = tmp_path / "aws.log", tmp_path / "stack-exists"
    real = tmp_path / "realbin" / "aws"
    real.parent.mkdir()
    real.write_text(FAKE_AWS.format(python=sys.executable, log=str(log), marker=str(marker), account=kit.ACCOUNT,
                                    caller=kit.CALLER_ARN, region=kit.REGION), encoding="utf-8")
    real.chmod(0o755)
    tools = tmp_path / "tools"
    tools.mkdir()
    os.symlink(sys.executable, tools / "python3")                             # harness 의 `python3 - <<EOF`
    build_python = tools / "build-python"
    build_python.write_text(FAKE_BUILD_PYTHON, encoding="utf-8")
    build_python.chmod(0o755)
    base = {
        "PATH": os.pathsep.join([made["bin"], str(tools), "/usr/bin", "/bin"]), "HOME": str(tmp_path),
        "AWS_PROFILE": contract.WEB_PROFILE, "AWS_REGION": kit.REGION, "AWS_DEFAULT_REGION": kit.REGION,
        "ENV_NAME": kit.ENV, "INFRA_PREFIX": kit.PREFIX, "EXPECTED_AWS_ACCOUNT": kit.ACCOUNT,
        "EXPECTED_AWS_ROLE": kit.ROLE_NAME, "BUILD_PYTHON": str(build_python), "PYTHONDONTWRITEBYTECODE": "1",
        "AI_DEPLOY_PYTHON": sys.executable, "AI_DEPLOY_LIBEXEC": made["libexec"], "AI_DEPLOY_REAL_AWS": str(real),
        **SHIM_ENV,
    }

    def run_script(key, **extra):
        script = src / contract.SCRIPTS[key]
        env = {**base, **{k: v for k, v in kit.STEP_ENV[key].items() if v}, **extra}
        return subprocess.run(["bash", str(script)], cwd=script.parent, env=env, capture_output=True, text=True,
                              timeout=120)

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return run_script, calls, src


def deploy_calls(calls):
    return [call for call in calls if call[4:6] == ["cloudformation", "deploy"]]


@pytest.mark.parametrize("key", contract.STACK_KEYS)
def test_shim__real_script_in_a_private_copy_reaches_aws_only_through_the_shim(private_copy, key):
    if key == "harness" and not shutil.which("zip"):
        pytest.skip("zip 이 없다 (harness-project/deploy.sh 가 쓴다)")
    run_script, calls, src = private_copy
    before = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--", "ai-agent/" + Path(contract.SCRIPTS[key]).parts[1]],
                            capture_output=True, text=True).stdout
    done = run_script(key, AI_DEPLOY_AMP_NONE="1") if key == "gateway" else run_script(key)
    assert done.returncode == 0, done.stderr[-2000:]
    seen = calls()
    assert seen and all(call[:4] == LEAD for call in seen)                    # 모든 호출이 프로파일·리전으로 시작한다
    deploys = deploy_calls(seen)
    assert len(deploys) == (2 if key == "bootstrap" else 1)
    for call in deploys:
        assert call[-2:] == ["--role-arn", kit.SERVICE_ROLE]                  # 역할이 붙었다
        assert call[call.index("--stack-name") + 1] == kit.NAMES[key]
        assert call.count("--role-arn") == 1
    assert all("--role-arn" not in call for call in seen if call not in deploys)
    services = {tuple(call[4:6]) for call in seen}
    assert services <= set(EXPECTED_SHAPES) and ("cloudformation", "delete-stack") not in services
    # 스크립트의 `shasum -a 256 … | cut -c1-12` 가 우리 shasum 으로 계산한 값이 S3 키에 들어갔다
    copies = [call for call in seen if call[4:6] == ["s3", "cp"]]
    assert copies
    if key != "harness":
        assert all(ARTIFACT_PREFIX in call[7] for call in copies), copies
    else:
        hook = hashlib.sha256((src / "ai-agent/harness-project/hook/hook.py").read_bytes()).hexdigest()[:12]
        assert copies[0][7].endswith(f"harness/hook-{hook}.zip")
        # VPC 모드: 가용 영역마다 서브넷 하나, 이미 있는 ecr.dkr 엔드포인트와 S3 엔드포인트가 붙은 기본 테이블은 쓰지 않는다
        params = deploys[0]
        for expected in (f"InfraPrefix={kit.PREFIX}", "VpcCidr=198.51.100.0/24",
                         "EndpointSubnetIds=subnet-0a000001,subnet-0b000002", "CreateEcrApiEndpoint=true",
                         "CreateEcrDkrEndpoint=false", "CreateBedrockRuntimeEndpoint=true",
                         "S3EndpointRouteTableIds=rtb-00000a01"):
            assert expected in params, (expected, params)
        assert all(call[4] in ("sts", "cloudformation", "s3", "ec2") for call in seen)
        assert all(call[5].startswith("describe-") for call in seen if call[4] == "ec2")      # VPC 는 읽기만 한다
    if key == "gateway":
        assert ("amp", "list-workspaces") not in services                     # "사용 안 함": AWS 에 묻지 않았다
        assert "AmpWorkspaceId=" in deploys[0]
    if key == "bootstrap":
        params = deploys[1]
        assert f"PostgreSQLMasterSecretArn={kit.SECRET_ARN}" in params        # '!' 가 든 ARN 이 그대로 간다
        assert not any(p.startswith("MasterUsername=") for p in params)       # 빈 값은 보내지 않았다
    # 사본에서만 돌았다: 저장소의 해당 디렉터리는 그대로다
    after = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--", "ai-agent/" + Path(contract.SCRIPTS[key]).parts[1]],
                           capture_output=True, text=True).stdout
    assert after == before
    assert not (REPO / contract.SCRIPTS[key]).with_name("build").exists()


def test_shim__gateway_script_without_the_flag_lets_the_cli_choose_and_with_an_id_does_not_ask(private_copy):
    run_script, calls, _ = private_copy
    assert run_script("gateway").returncode == 0
    first = calls()
    assert [*LEAD, "amp", "list-workspaces"] == [c for c in first if c[4] == "amp"][0][:6]
    assert "AmpWorkspaceId=ws-chosen-by-alias" in deploy_calls(first)[0]
    assert run_script("gateway", AMP_WORKSPACE_ID="ws-0a1b2c3d-example").returncode == 0
    second = calls()[len(first):]
    assert not [c for c in second if c[4] == "amp"]
    assert "AmpWorkspaceId=ws-0a1b2c3d-example" in deploy_calls(second)[0]


def test_shim__real_script_stops_before_mutation_under_another_account(private_copy):
    """EXPECTED_AWS_ACCOUNT 는 shim 을 거쳐도 그대로 작동한다 (deploy-common.sh 의 확인)."""
    run_script, calls, _ = private_copy
    done = run_script("executor", EXPECTED_AWS_ACCOUNT="000000000000")
    assert done.returncode != 0 and "mismatch" in done.stderr
    assert not deploy_calls(calls()) and not [c for c in calls() if c[4:6] == ["s3", "cp"]]


# ───────────────────────────── shasum ─────────────────────────────

# ───────────────────────────── 서비스 조사 도구의 콘솔 작업용 스크립트 (deploy-console.sh) ─────────────────────────────

TOOL = kit.TOOL
TOOL_NAME = kit.NAMES[TOOL]
TOOL_SCRIPT = SCRIPT_FILES[TOOL]
TOOL_ENV = {**SHIM_ENV, "AI_DEPLOY_STACKS": ",".join([*kit.STACK_NAMES, TOOL_NAME])}       # 서비스 조사를 켠 배포 작업의 값
GATEWAY_ROLE = f"{kit.ENV}-gateway-GatewayRole-EXAMPLE"

TOOL_FAKE_AWS = r"""#!{python}
import json, os, re, sys
args = sys.argv[1:]
open({log!r}, "a").write(json.dumps(args) + "\n")
text = " ".join(args)
state_path = {state!r}
state = json.load(open(state_path)) if os.path.exists(state_path) else None
if "sts get-caller-identity" in text:
    print({account!r} + "\t" + {caller!r})
elif "cloudformation describe-stacks" in text:
    if state is None:
        sys.exit(255)
    query = args[args.index("--query") + 1] if "--query" in args else ""
    name = re.search(r"(?:ParameterKey|OutputKey)=='([A-Za-z]+)'", query)
    if "StackStatus" in query:
        print("CREATE_COMPLETE")
    elif name:
        print(state.get(name.group(1), "None"))
    else:
        print("outputs-table")
elif "cloudformation list-exports" in text:
    print("example-artifacts-bucket" if "ArtifactsBucket" in text else "gw-example")
elif "cloudformation deploy" in text:
    state = dict(state or {{}})
    overrides = args[args.index("--parameter-overrides") + 1:args.index("--capabilities")]
    state.update(item.split("=", 1) for item in overrides)
    state["GatewayTargetId"] = "TARGET1" if state["EnableGatewayTarget"] == "true" else "None"
    json.dump(state, open(state_path, "w"))
elif "bedrock-agentcore-control get-gateway" in text:
    print({role!r})
elif "s3api head-object" in text:
    sys.exit(254)
"""
# 빌드 인터프리터 자리: build.py 는 패키지 파일만 남기고 (pip·네트워크 없음), smoke.py 는 호출만 적고 (런타임을 부르지 않는다),
# console_calls.py 는 진짜 파이썬으로 그대로 실행한다 (표준 라이브러리만 쓴다)
TOOL_FAKE_PYTHON = r"""#!/bin/sh
case "$(basename "$1")" in
  build.py) dir=$(cd "$(dirname "$1")" && pwd); mkdir -p "$dir/build"; printf 'artifact' > "$dir/build/appsignals-mcp.zip" ;;
  smoke.py) printf '%s\n' "[\"smoke\", \"$*\", \"$(pwd)\"]" >> {log}
            if [ -f {fail} ]; then echo "Traceback: boom" >&2; exit 1; fi
            echo '{{"tools": {{"count": 12, "matches_policy": true}}, "calls": [], "failures": [], "warnings": []}}' ;;
  *) exec {python} "$@" ;;
esac
"""


@pytest.fixture
def tool_copy(tmp_path):
    """고정 소스의 사본에서 진짜 deploy-console.sh 를 돌리는 한 벌: shim, 가짜 aws, 가짜 빌드 인터프리터.
    → (실행 함수, 호출 기록 함수, 스택 상태 파일, 점검 실패 표시 파일, 사본의 스크립트 폴더)"""
    work = tmp_path / "work"
    src = work / "src"
    src.mkdir(parents=True)
    workspace.copy_sources(REPO, src)
    made = workspace.write_shims(work)
    log, state, fail = tmp_path / "aws.log", tmp_path / "stack.json", tmp_path / "smoke-fails"
    real = tmp_path / "realbin" / "aws"
    real.parent.mkdir()
    real.write_text(TOOL_FAKE_AWS.format(python=sys.executable, log=str(log), state=str(state), account=kit.ACCOUNT,
                                         caller=kit.CALLER_ARN, role=kit.arn("iam", "role/" + GATEWAY_ROLE, region="")),
                    encoding="utf-8")
    real.chmod(0o755)
    tools = tmp_path / "tools"
    tools.mkdir()
    build_python = tools / "build-python"
    build_python.write_text(TOOL_FAKE_PYTHON.format(python=sys.executable, log=str(log), fail=str(fail)), encoding="utf-8")
    build_python.chmod(0o755)
    base = {
        "PATH": os.pathsep.join([made["bin"], str(tools), "/usr/bin", "/bin"]), "HOME": str(tmp_path),
        "AWS_PROFILE": contract.WEB_PROFILE, "AWS_REGION": kit.REGION, "AWS_DEFAULT_REGION": kit.REGION,
        "EXPECTED_AWS_ACCOUNT": kit.ACCOUNT, "EXPECTED_AWS_ROLE": kit.ROLE_NAME, "BUILD_PYTHON": str(build_python),
        "PYTHONDONTWRITEBYTECODE": "1", "AI_DEPLOY_PYTHON": sys.executable, "AI_DEPLOY_LIBEXEC": made["libexec"],
        "AI_DEPLOY_REAL_AWS": str(real), "SMOKE_RETRY_SECONDS": "0", **TOOL_ENV,
        **kit.STEP_ENV[TOOL],
    }
    script = src / contract.SCRIPTS[TOOL]

    def run_script(**extra):
        env = {key: value for key, value in {**base, **extra}.items() if value is not None}
        return subprocess.run(["bash", str(script)], cwd=script.parent, env=env, capture_output=True, text=True, timeout=120)

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return run_script, calls, state, fail, script.parent


def _overrides(call) -> dict:
    values = call[call.index("--parameter-overrides") + 1:call.index("--capabilities")]
    return dict(item.split("=", 1) for item in values)


def _kinds(seen) -> list:
    """호출의 종류를 순서대로: 점검(smoke) 또는 "<서비스> <작업>"."""
    return ["smoke" if call[0] == "smoke" else " ".join(call[4:6]) for call in seen]


def test_shim__console_script_only_uses_cloudformation_deploy_to_change_a_stack():
    """작업의 aws 는 cloudformation deploy 에만 배포 전용 역할을 붙이고 스택을 바꾸는 다른 CloudFormation 작업은 거절한다.
    워크스테이션용 deploy.sh 는 변경 세트를 직접 만들고 스택을 지우므로 이 작업에서 쓸 수 없다: 콘솔용 스크립트는 그러지 않는다."""
    shapes = aws_shapes(TOOL_SCRIPT.read_text(encoding="utf-8"))
    cloudformation = {operation for service, operation in shapes if service == "cloudformation"}
    assert cloudformation == {"deploy", "describe-stacks", "list-exports"}
    for service, operation in shapes:
        extra = ["--stack-name", TOOL_NAME] if operation == "deploy" else []
        action, _ = aws_shim.classify([*LEAD, service, operation, *extra], TOOL_ENV)
        assert action == ("role" if operation == "deploy" else "pass"), (service, operation)
    workstation = aws_shapes((TOOL_SCRIPT.parent / "deploy.sh").read_text(encoding="utf-8"))
    refused = {operation for service, operation in workstation if service == "cloudformation"
               and classify(service, operation, "--stack-name", TOOL_NAME)[0] == "refuse"}
    assert {"create-change-set", "execute-change-set", "delete-change-set", "delete-stack"} <= refused
    code = "\n".join(line for line in TOOL_SCRIPT.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("#"))               # 주석 줄은 뺀다
    assert "--role-arn" not in code and "change-set" not in code.replace("--no-fail-on-empty-changeset", "")
    assert "read -r" not in code                                              # 묻지 않는다 (작업에는 입력이 없다)


def test_shim__role_is_added_for_the_tool_stack_only_in_a_job_that_deploys_it():
    args = [*LEAD, "cloudformation", "deploy", "--stack-name", TOOL_NAME, "--template-file", "template.yaml"]
    assert aws_shim.classify(args, SHIM_ENV)[0] == "refuse"                   # 서비스 조사를 다루지 않는 작업
    action, value = aws_shim.classify(args, TOOL_ENV)
    assert action == "role" and value == [*args, "--role-arn", kit.SERVICE_ROLE]
    for name in kit.STACK_NAMES:                                              # 다섯 스택은 그대로다
        assert aws_shim.classify([*LEAD, "cloudformation", "deploy", "--stack-name", name], TOOL_ENV)[0] == "role"
    for operation in ("delete-stack", "create-change-set", "execute-change-set", "update-stack"):
        assert aws_shim.classify([*LEAD, "cloudformation", operation, "--stack-name", TOOL_NAME], TOOL_ENV)[0] == "refuse"


def test_shim__console_script_deploys_checks_then_attaches_the_tool_to_the_gateway(tool_copy):
    run_script, calls, state, _, directory = tool_copy
    before = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--", "ai-agent/appsignals-mcp"],
                            capture_output=True, text=True).stdout
    done = run_script()
    assert done.returncode == 0, (done.stdout[-1500:], done.stderr[-1500:])
    seen = calls()
    aws_calls = [call for call in seen if call[0] != "smoke"]
    assert aws_calls and all(call[:4] == LEAD for call in aws_calls)          # 모든 호출이 프로파일·리전으로 시작한다
    deploys = [call for call in aws_calls if call[4:6] == ["cloudformation", "deploy"]]
    assert [_overrides(call)["EnableGatewayTarget"] for call in deploys] == ["false", "true"]
    # 순서: Gateway 대상을 끈 배포 → 점검 → 대상을 켠 배포. 점검을 통과하기 전에는 Gateway 에 붙지 않는다
    kinds = _kinds(seen)
    order = [kind for kind in kinds if kind in ("cloudformation deploy", "smoke")]
    assert order == ["cloudformation deploy", "smoke", "cloudformation deploy"]
    key = f"appsignals-mcp/code/appsignals-mcp-{ARTIFACT_PREFIX}.zip"
    pattern = kit_template_pattern("CodeKey")
    for call in deploys:
        assert call[-2:] == ["--role-arn", kit.SERVICE_ROLE] and call.count("--role-arn") == 1      # 배포 전용 역할
        assert call[call.index("--stack-name") + 1] == TOOL_NAME
        assert call[call.index("--template-file") + 1] == str(directory / "template.yaml")
        assert call[call.index("--capabilities") + 1] == "CAPABILITY_IAM" and "--no-fail-on-empty-changeset" in call
        assert call[call.index("--tags") + 1:call.index("--tags") + 3] == ["Project=ai-dbops-workshop", "Component=dbops-agent"]
        overrides = _overrides(call)
        # 템플릿의 파라미터 여섯 가운데 다섯을 넘긴다. ExcludedOperationPaths 는 넘기지 않는다 (새 스택은 템플릿 기본값,
        # 있는 스택은 현재 값)
        assert set(overrides) == {"EnvName", "CodeKey", "EnableGatewayTarget", "GatewayRoleName", "AllowedEnvironments"}
        assert overrides["EnvName"] == kit.ENV and overrides["CodeKey"] == key and re.fullmatch(pattern, key)
        assert overrides["GatewayRoleName"] == GATEWAY_ROLE and overrides["AllowedEnvironments"] == kit.APP_ENVIRONMENT
    assert all("--role-arn" not in call for call in aws_calls if call not in deploys)
    assert set(kit_template_parameters()) - set(_overrides(deploys[0])) == {"ExcludedOperationPaths"}
    # 패키지는 내용 해시가 든 키로 한 번 올린다. 스택을 바꾸는 다른 CloudFormation 작업은 없다
    copies = [call for call in aws_calls if call[4:6] == ["s3", "cp"]]
    assert len(copies) == 1 and copies[0][7] == f"s3://example-artifacts-bucket/{key}"
    services = {tuple(call[4:6]) for call in aws_calls}
    assert services == {("cloudformation", "describe-stacks"), ("cloudformation", "list-exports"),
                        ("cloudformation", "deploy"), ("bedrock-agentcore-control", "get-gateway"),
                        ("s3api", "head-object"), ("s3", "cp"), ("sts", "get-caller-identity")}
    assert "거절했습니다" not in done.stderr and "synchronize" not in " ".join(kinds)
    # 점검: 사본의 스크립트 폴더에서, 고른 서비스로 만든 호출 목록으로 런타임 스택을 직접 부른다
    smoke = next(call for call in seen if call[0] == "smoke")
    calls_file = directory / "build" / "smoke" / "calls.json"
    assert smoke[1] == f"smoke.py --stack --calls {calls_file}" and smoke[2] == str(directory)
    listed = json.loads(calls_file.read_text(encoding="utf-8"))
    assert listed[0]["name"] == "list_monitored_services"
    assert {call["arguments"].get("service_name") for call in listed if not call.get("expect_error")} >= {"shop-web", "shop-api"}
    assert "smoke summary: tools 12 (policy match: True), calls 0, failures 0, warnings 0" in done.stdout
    assert "1/3" in done.stdout and "2/3" in done.stdout and "3/3" in done.stdout
    assert json.loads(state.read_text())["EnableGatewayTarget"] == "true"
    # 사본에서만 돌았다: 저장소의 폴더는 그대로다
    after = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--", "ai-agent/appsignals-mcp"],
                           capture_output=True, text=True).stdout
    assert after == before and not (REPO / "ai-agent" / "appsignals-mcp" / "build").exists()


def kit_template_parameters() -> dict:
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    Loader.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_scalar(node)
                                 if isinstance(node, yaml.ScalarNode) else (loader.construct_sequence(node, deep=True)
                                 if isinstance(node, yaml.SequenceNode) else loader.construct_mapping(node, deep=True)))
    from cfn_resolve import load_safe_yaml

    return load_safe_yaml((TOOL_SCRIPT.parent / "template.yaml").read_text(encoding="utf-8"), Loader)["Parameters"]


def kit_template_pattern(name: str) -> str:
    return kit_template_parameters()[name]["AllowedPattern"].strip("^$")


def test_shim__console_script_never_attaches_a_runtime_that_fails_the_check(tool_copy):
    run_script, calls, state, fail, _ = tool_copy
    fail.touch()
    done = run_script(SMOKE_ATTEMPTS="3")
    assert done.returncode == 1 and "Gateway 에 붙이지 않았습니다" in done.stdout
    kinds = [kind for kind in _kinds(calls()) if kind in ("cloudformation deploy", "smoke")]
    assert kinds == ["cloudformation deploy", "smoke", "smoke", "smoke"]      # 다시 해 보고, 끝내 대상을 켜지 않는다
    assert json.loads(state.read_text())["EnableGatewayTarget"] == "false"
    assert "시도 3회" in done.stdout and "Traceback: boom" in done.stdout     # 요약도 못 낸 실패는 마지막 줄을 보여 준다
    # 다음 실행에서 점검을 통과하면 대상을 켠다 (런타임 스택은 남아 있었다: 대상이 꺼진 스택으로 본다)
    fail.unlink()
    before = len(calls())
    done = run_script()
    assert done.returncode == 0, done.stdout[-1500:]
    later = calls()[before:]
    deploys = [call for call in later if call[4:6] == ["cloudformation", "deploy"]]
    assert [_overrides(call)["EnableGatewayTarget"] for call in deploys] == ["false", "true"]
    assert [kind for kind in _kinds(later) if kind in ("cloudformation deploy", "smoke")] == [
        "cloudformation deploy", "smoke", "cloudformation deploy"]


def test_shim__console_script_keeps_an_attached_target_on_and_resyncs_it_when_the_runtime_changes(tool_copy):
    run_script, calls, state, fail, _ = tool_copy
    current = {"EnvName": kit.ENV, "CodeKey": "appsignals-mcp/code/appsignals-mcp-000000000000.zip",
               "EnableGatewayTarget": "true", "GatewayRoleName": GATEWAY_ROLE, "AllowedEnvironments": kit.APP_ENVIRONMENT,
               "ExcludedOperationPaths": "/chaos,/admin", "GatewayTargetId": "TARGET1"}
    state.write_text(json.dumps(current), encoding="utf-8")
    done = run_script()
    assert done.returncode == 0, (done.stdout[-1500:], done.stderr[-1500:])
    seen = calls()
    deploys = [call for call in seen if call[4:6] == ["cloudformation", "deploy"]]
    assert [_overrides(call)["EnableGatewayTarget"] for call in deploys] == ["true"]      # 대상을 껐다 켜지 않는다
    assert deploys[0][-2:] == ["--role-arn", kit.SERVICE_ROLE]
    sync = [call for call in seen if call[4:6] == ["bedrock-agentcore-control", "synchronize-gateway-targets"]]
    assert len(sync) == 1 and sync[0][6:10] == ["--gateway-identifier", "gw-example", "--target-id-list", "TARGET1"]
    kinds = [kind for kind in _kinds(seen) if kind in ("cloudformation deploy", "smoke") or "synchronize" in kind]
    assert kinds == ["cloudformation deploy", "bedrock-agentcore-control synchronize-gateway-targets", "smoke"]
    assert "ExcludedOperationPaths" not in _overrides(deploys[0])
    assert json.loads(state.read_text())["ExcludedOperationPaths"] == "/chaos,/admin"       # 스택의 현재 값이 유지된다
    # 패키지도 환경도 그대로면 대상을 다시 동기화하지 않는다
    before = len(seen)
    assert run_script().returncode == 0
    assert not [call for call in calls()[before:] if "synchronize-gateway-targets" in call]
    # 점검에 실패하면 작업은 실패한다 (대상은 켜진 채로 남는다고 알린다)
    fail.touch()
    done = run_script(SMOKE_ATTEMPTS="1")
    assert done.returncode == 1 and "켜진 채로" in done.stdout


def test_shim__console_script_is_refused_by_the_shim_outside_a_job_that_deploys_the_tool(tool_copy):
    run_script, calls, state, _, _ = tool_copy
    done = run_script(AI_DEPLOY_STACKS=",".join(kit.STACK_NAMES))             # 서비스 조사를 다루지 않는 작업의 값
    assert done.returncode == aws_shim.REFUSED and "거절했습니다" in done.stderr
    assert not [call for call in calls() if call[4:6] == ["cloudformation", "deploy"]] and not state.exists()


@pytest.mark.parametrize("change,message", [
    ({"APP_SIGNALS_ENVIRONMENT": "eks:example-eks/shop,eks:example-eks/pay"}, "APP_SIGNALS_ENVIRONMENT"),
    ({"APP_SIGNALS_ENVIRONMENT": "shop"}, "APP_SIGNALS_ENVIRONMENT"),
    ({"APP_SIGNALS_ENVIRONMENT": None}, "APP_SIGNALS_ENVIRONMENT"),
    ({"APP_SIGNALS_SERVICES": "shop.web"}, "APP_SIGNALS_SERVICES"),
    ({"APP_SIGNALS_SERVICES": "shop-web,,shop-api"}, "APP_SIGNALS_SERVICES"),
    ({"APP_SIGNALS_SERVICES": ",".join(f"s{i}" for i in range(21))}, "APP_SIGNALS_SERVICES"),
    ({"APP_SIGNALS_SERVICES": None}, "APP_SIGNALS_SERVICES"),
    ({"ENV_NAME": None}, "ENV_NAME"), ({"BUILD_PYTHON": None}, "BUILD_PYTHON"),
])
def test_shim__console_script_checks_its_inputs_before_any_aws_call(tool_copy, change, message):
    run_script, calls, state, _, _ = tool_copy
    done = run_script(**change)
    assert done.returncode != 0 and message in (done.stdout + done.stderr)
    assert calls() == [] and not state.exists()


def test_shim__console_script_stops_before_mutation_under_another_account(tool_copy):
    run_script, calls, state, _, _ = tool_copy
    done = run_script(EXPECTED_AWS_ACCOUNT="000000000000")
    assert done.returncode != 0 and "mismatch" in done.stderr
    seen = calls()
    assert not [c for c in seen if c[4:6] in (["cloudformation", "deploy"], ["s3", "cp"])] and not state.exists()


def test_shim__shasum_output_equals_hashlib_and_the_format_cut_expects(box, tmp_path):
    env, _ = box
    small, big = tmp_path / "small.bin", tmp_path / "a big file.zip"
    small.write_bytes(b"")
    big.write_bytes(os.urandom(3 * (1 << 20) + 17))
    for path in (small, big):
        expected = hashlib.sha256(path.read_bytes()).hexdigest()
        done = subprocess.run(["shasum", "-a", "256", str(path)], env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0 and done.stdout == f"{expected}  {path}\n"
        cut = subprocess.run(["bash", "-c", 'shasum -a 256 "$1" | cut -c1-12', "_", str(path)], env=env,
                             capture_output=True, text=True, timeout=60)
        assert cut.stdout == expected[:12] + "\n"
    both = subprocess.run(["shasum", "-a", "256", str(small), str(big)], env=env, capture_output=True, text=True)
    assert [line.split("  ", 1)[1] for line in both.stdout.splitlines()] == [str(small), str(big)]
    if shutil.which("shasum", path="/usr/bin:/bin"):                          # 있는 기계에서는 진짜와도 같다
        real = subprocess.run(["/usr/bin/shasum", "-a", "256", str(big)], capture_output=True, text=True)
        if real.returncode == 0:
            assert real.stdout == f"{hashlib.sha256(big.read_bytes()).hexdigest()}  {big}\n"


@pytest.mark.parametrize("args", [[], ["-a", "256"], ["-a", "1", "f"], ["-a", "512", "f"], ["-c", "f"], ["f"],
                                  ["-a", "256", "-"], ["-a", "256", "--check", "f"], ["--algorithm", "256", "f"]])
def test_shim__shasum_refuses_anything_else_with_exit_2(box, args):
    env, _ = box
    done = subprocess.run(["shasum", *args], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 2 == shasum_shim.USAGE and done.stdout == ""


def test_shim__shasum_missing_file_is_an_error_not_a_hash(box, tmp_path):
    env, _ = box
    done = subprocess.run(["shasum", "-a", "256", str(tmp_path / "missing.zip")], env=env, capture_output=True, text=True)
    assert done.returncode == 1 and done.stdout == ""


# ───────────────────────────── 혼자 실행되는 파일 ─────────────────────────────

@pytest.mark.parametrize("module", [aws_shim, shasum_shim])
def test_shim__shims_import_only_the_standard_library(module):
    """libexec 로 복사되어 혼자 실행되므로 패키지의 다른 모듈을 import 하면 안 된다."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        if isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
    assert imported <= {"os", "sys", "hashlib"}


def test_shim__launchers_are_two_lines_and_read_paths_from_the_job_environment(box):
    env, _ = box
    for name, shim_file in workspace.SHIMS.items():
        launcher = Path(env["AI_DEPLOY_LIBEXEC"]).parent / "bin" / name
        assert launcher.read_text(encoding="utf-8").splitlines() == [
            "#!/bin/sh", f'exec "$AI_DEPLOY_PYTHON" -I "$AI_DEPLOY_LIBEXEC/{shim_file}" "$@"']
        assert os.access(launcher, os.X_OK)
        copied = Path(env["AI_DEPLOY_LIBEXEC"]) / shim_file
        assert copied.read_bytes() == (CONSOLE / "aideploy" / shim_file).read_bytes()
