"""
CloudFormation 래퍼(aideploy/cfn.py) 오프라인 시험. AWS 호출 없음: 클라이언트는 호출을 기록하고 미리 정한 응답을
돌려주는 가짜 객체다. 계정은 자리표시자이고 스택 ID(ARN)는 실행 시점에 조각을 이어 만든다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_cfn.py
"""

import ast
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

CONSOLE = Path(__file__).resolve().parents[1]
if str(CONSOLE) not in sys.path:
    sys.path.insert(0, str(CONSOLE))

from aideploy import cfn as cfn_mod  # noqa: E402
from aideploy import contract  # noqa: E402
from aideploy.cfn import Cfn, CfnError, CfnTimeout, stack_info  # noqa: E402

ACCOUNT = "111122223333"                 # 문서용 자리표시자
REGION = "ap-northeast-2"
ENV = "example-env"
NAME = contract.stack_name(ENV, contract.DEPLOYER_KEY)
STACK_ID = ":".join(["arn", "aws", "cloudformation", REGION, ACCOUNT,
                     f"stack/{NAME}/0a1b2c3d-0000-4000-8000-0123456789ab"])
ROLE_ARN = ":".join(["arn", "aws", "iam", "", ACCOUNT, f"role/{NAME}-StackOperationRole-A1B2C3D4E5F6"])
# 작업 요청 ID (32 자리 16 진수) 시험값 — 자격 증명이 아니다
JOB_ID_HEX = "0123456789abcdef0123456789abcdef"
OTHER_JOB_ID_HEX = "fedcba9876543210fedcba9876543210"
TOKEN = JOB_ID_HEX
OTHER_TOKEN = OTHER_JOB_ID_HEX
CREATED = datetime(2026, 11, 18, 3, 16, 10, 987000, tzinfo=timezone.utc)
UPDATED = datetime(2026, 11, 18, 12, 24, 40, tzinfo=timezone(timedelta(hours=9)))      # = 03:24:40Z
PARAMETERS = {"EnvName": ENV, "DeploymentId": "20261118T031500Z-1a2b3c", contract.PARAM_JOB_TOKEN: TOKEN,
              "InfraPrefix": "example-db", "PublishInfraExports": "false", "VpcId": "", "PrivateSubnetIds": "",
              "PostgreSQLEndpoint": "", "MySQLEndpoint": "", "SQLServerEndpoint": ""}
TAGS = {**contract.FIXED_TAGS, contract.TAG_MANAGED_BY: contract.MANAGED_BY, contract.TAG_CONSOLE_ENV: ENV,
        contract.TAG_DEPLOYMENT_ID: "20261118T031500Z-1a2b3c"}
BODY = "AWSTemplateFormatVersion: '2010-09-09'\n"


def aws_error(code: str, message: str, operation: str = "Operation") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def missing(name: str = NAME) -> ClientError:
    return aws_error("ValidationError", f"Stack with id {name} does not exist", "DescribeStacks")


def raw_stack(status: str = "CREATE_COMPLETE", **extra) -> dict:
    stack = {"StackName": NAME, "StackId": STACK_ID, "StackStatus": status, "CreationTime": CREATED,
             "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in PARAMETERS.items()],
             "Outputs": [{"OutputKey": contract.OUT_ROLE_ARN, "OutputValue": ROLE_ARN},
                         {"OutputKey": contract.OUT_INFRA_MODE, "OutputValue": "existing"}],
             "Tags": [{"Key": key, "Value": value} for key, value in TAGS.items()]}
    stack.update(extra)
    return stack


def described(status: str = "CREATE_COMPLETE", **extra) -> dict:
    return {"Stacks": [raw_stack(status, **extra)]}


class FakeClient:
    """연산마다 응답 목록(차례로 하나씩) 또는 함수. 정해 두지 않은 연산이 불리면 시험이 실패한다."""

    def __init__(self, **script):
        self.script = script
        self.calls = []

    def __getattr__(self, operation):
        if operation.startswith("_") or operation in ("script", "calls"):
            raise AttributeError(operation)

        def call(**arguments):
            self.calls.append((operation, arguments))
            assert operation in self.script, f"예상하지 않은 호출: {operation}"
            planned = self.script[operation]
            if callable(planned):
                outcome = planned(**arguments)
            else:
                assert planned, f"{operation}: 준비한 응답이 모자란다"
                outcome = planned.pop(0) if len(planned) > 1 else planned[0]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return call

    def named(self, operation: str) -> list:
        return [arguments for name, arguments in self.calls if name == operation]

    def operations(self) -> list:
        return [name for name, _ in self.calls]


class Clock:
    """sleep 이 시간을 앞으로 보내는 가짜 시계."""

    def __init__(self, start: float = 1_800_000_000.0):
        self.now = start
        self.slept = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def make(**script) -> tuple:
    client, clock = FakeClient(**script), Clock()
    return Cfn(client, sleep=clock.sleep, clock=clock.time), client, clock


# ───────────────────────────── StackInfo ─────────────────────────────

def test_cfn__stack_info_maps_every_field_of_the_contract():
    info = stack_info(raw_stack("UPDATE_COMPLETE", RoleARN=ROLE_ARN, LastUpdatedTime=UPDATED))
    assert info == {
        "name": NAME, "stack_id": STACK_ID, "status": "UPDATE_COMPLETE", "role_arn": ROLE_ARN,
        "created": "2026-11-18T03:16:10Z", "updated": "2026-11-18T03:24:40Z",
        "parameters": PARAMETERS, "outputs": {contract.OUT_ROLE_ARN: ROLE_ARN, contract.OUT_INFRA_MODE: "existing"},
        "tags": TAGS,
    }
    # 계약의 판정 함수가 그대로 쓸 수 있는 모양이다
    assert contract.status_group(info["status"]) == "complete"
    assert contract.deployer_proof(info, ENV) and not contract.deployer_proof(info, "other-env")
    assert contract.token_known(info, {"tokens": [TOKEN]}) and not contract.token_known(info, {"tokens": [OTHER_TOKEN]})


def test_cfn__stack_info_tolerates_what_cloudformation_leaves_out():
    """역할 없이 만든 스택, 변경된 적 없는 스택, 출력·태그가 없는 스택(변경 세트만 있는 스택)."""
    bare = stack_info({"StackName": NAME, "StackId": STACK_ID, "StackStatus": "REVIEW_IN_PROGRESS",
                       "CreationTime": CREATED.replace(tzinfo=None)})
    assert bare == {"name": NAME, "stack_id": STACK_ID, "status": "REVIEW_IN_PROGRESS", "role_arn": None,
                    "created": "2026-11-18T03:16:10Z", "updated": "2026-11-18T03:16:10Z",
                    "parameters": {}, "outputs": {}, "tags": {}}
    assert stack_info(raw_stack(RoleARN=""))["role_arn"] is None
    partial = stack_info(raw_stack(Parameters=[{"ParameterKey": "EnvName"}], Outputs=[{"OutputKey": "X"}]))
    assert partial["parameters"] == {"EnvName": ""} and partial["outputs"] == {"X": ""}


def test_cfn__describe_returns_stack_info_or_none():
    cfn, client, _ = make(describe_stacks=[described("UPDATE_COMPLETE", RoleARN=ROLE_ARN)])
    info = cfn.describe(NAME)
    assert info["stack_id"] == STACK_ID and info["role_arn"] == ROLE_ARN and info["status"] == "UPDATE_COMPLETE"
    assert client.calls == [("describe_stacks", {"StackName": NAME})]

    cfn, _, _ = make(describe_stacks=[missing()])
    assert cfn.describe(NAME) is None
    cfn, _, _ = make(describe_stacks=[{"Stacks": []}])
    assert cfn.describe(NAME) is None
    # 스택 ID 로 본 지워진 스택은 DELETE_COMPLETE 로 돌아오고, 계약은 그것을 "없음"으로 본다
    cfn, _, _ = make(describe_stacks=[described("DELETE_COMPLETE")])
    assert contract.status_group(cfn.describe(STACK_ID)["status"]) == "absent"


def test_cfn__describe_passes_other_errors_through():
    for error in (aws_error("AccessDenied", "not authorized"), aws_error("ValidationError", "Stack name is malformed"),
                  aws_error("Throttling", "Rate exceeded"), RuntimeError("connection reset")):
        cfn, _, _ = make(describe_stacks=[error])
        with pytest.raises(type(error)) as caught:
            cfn.describe(NAME)
        assert caught.value is error


# ───────────────────────────── Export ─────────────────────────────

def test_cfn__exports_reads_every_page():
    pages = [{"Exports": [{"Name": "example-db-VpcId", "Value": "vpc-0a1b2c3d4e5f60718", "ExportingStackId": STACK_ID}],
              "NextToken": "page-2"},
             {"Exports": [{"Name": "example-db-PrivateSubnets", "Value": "subnet-0aaa0aaa0aaa0aaa0",
                           "ExportingStackId": STACK_ID}], "NextToken": "page-3"},
             {"Exports": []}]
    cfn, client, _ = make(list_exports=list(pages))
    assert cfn.exports() == {
        "example-db-VpcId": {"value": "vpc-0a1b2c3d4e5f60718", "stack_id": STACK_ID},
        "example-db-PrivateSubnets": {"value": "subnet-0aaa0aaa0aaa0aaa0", "stack_id": STACK_ID}}
    assert client.named("list_exports") == [{}, {"NextToken": "page-2"}, {"NextToken": "page-3"}]

    cfn, _, _ = make(list_exports=[{}])
    assert cfn.exports() == {}


def test_cfn__importers_lists_stack_names_over_pages():
    cfn, client, _ = make(list_imports=[{"Imports": ["example-env-bootstrap"], "NextToken": "more"},
                                        {"Imports": ["example-env-gateway", "example-env-executor"]}])
    assert cfn.importers("example-db-PrivateSubnets") == ["example-env-bootstrap", "example-env-gateway",
                                                         "example-env-executor"]
    assert client.named("list_imports") == [{"ExportName": "example-db-PrivateSubnets"},
                                            {"ExportName": "example-db-PrivateSubnets", "NextToken": "more"}]


def test_cfn__importers_treats_the_not_imported_error_as_empty():
    not_imported = aws_error("ValidationError", "Export 'example-db-VpcId' is not imported by any stack.", "ListImports")
    cfn, client, _ = make(list_imports=[not_imported])
    assert cfn.importers("example-db-VpcId") == []
    assert len(client.calls) == 1
    # 같은 모양(.response)의 다른 예외 클래스여도 된다: 이 모듈은 botocore 를 불러오지 않는다
    lookalike = type("Lookalike", (Exception,), {"response": not_imported.response})()
    cfn, _, _ = make(list_imports=[lookalike])
    assert cfn.importers("example-db-VpcId") == []
    # 다른 오류는 빈 목록으로 바꾸지 않는다 ("아무도 쓰지 않는다"로 잘못 읽히면 Export 를 지우게 된다)
    for error in (aws_error("AccessDenied", "not authorized"), aws_error("ValidationError", "something else")):
        cfn, client, clock = make(list_imports=[error])
        with pytest.raises(ClientError):
            cfn.importers("example-db-VpcId")
        assert len(client.calls) == 1 and clock.slept == []          # 호출 한도 오류가 아니면 다시 부르지 않는다


def test_cfn__importers_waits_and_asks_again_when_the_call_rate_is_exceeded():
    """ListImports 는 호출 한도가 낮다: 미리보기와 작업의 사전 확인이 연달아 부르면 Throttling 이 난다 (실환경 2026-12-01)."""
    throttled = aws_error("Throttling", "Rate exceeded", "ListImports")
    # 두 번 거절된 뒤 답이 온다: 2초, 4초를 기다리고 결과를 돌려준다
    cfn, client, clock = make(list_imports=[throttled, throttled, {"Imports": ["example-env-gateway"]}])
    assert cfn.importers("example-db-VpcId") == ["example-env-gateway"]
    assert len(client.calls) == 3 and clock.slept == [2, 4]
    # 기다린 뒤의 답이 "아무도 쓰지 않는다" 여도 된다
    unused = aws_error("ValidationError", "Export 'example-db-VpcId' is not imported by any stack.", "ListImports")
    cfn, _, clock = make(list_imports=[throttled, unused])
    assert cfn.importers("example-db-VpcId") == [] and clock.slept == [2]
    # 쪽을 넘기다 거절되면 처음부터 다시 읽는다 (앞쪽의 이름이 두 번 들어가지 않는다)
    cfn, client, _ = make(list_imports=[{"Imports": ["a"], "NextToken": "more"}, throttled,
                                        {"Imports": ["a"], "NextToken": "more"}, {"Imports": ["b"]}])
    assert cfn.importers("example-db-VpcId") == ["a", "b"] and len(client.calls) == 4
    # 끝까지 거절되면 그 오류를 올린다. 빈 목록으로 바꾸지 않는다 (Export 를 쓰는 스택이 없다고 읽으면 지우게 된다)
    cfn, client, clock = make(list_imports=[throttled])
    with pytest.raises(ClientError):
        cfn.importers("example-db-VpcId")
    assert len(client.calls) == cfn_mod.IMPORT_RETRIES + 1 and clock.slept == [2, 4, 6, 8, 10]
    for code in cfn_mod.THROTTLE_CODES:          # 호출 한도 오류의 다른 이름들도 같다
        cfn, _, clock = make(list_imports=[aws_error(code, "slow down", "ListImports"), {"Imports": []}])
        assert cfn.importers("example-db-VpcId") == [] and clock.slept == [2], code


# ───────────────────────────── 만들기·바꾸기 ─────────────────────────────

def test_cfn__create_or_update_creates_a_missing_stack_with_tags_and_iam_capability():
    cfn, client, _ = make(describe_stacks=[missing()], create_stack=[{"StackId": STACK_ID}])
    assert cfn.create_or_update(NAME, BODY, PARAMETERS, TAGS) == {"operation": "create", "stack_id": STACK_ID}
    assert client.operations() == ["describe_stacks", "create_stack"]
    sent = client.named("create_stack")[0]
    assert sent == {
        "StackName": NAME, "TemplateBody": BODY, "Capabilities": ["CAPABILITY_IAM"],
        "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in PARAMETERS.items()],
        "Tags": [{"Key": key, "Value": value} for key, value in TAGS.items()]}
    assert "RoleARN" not in sent and "OnFailure" not in sent and "DisableRollback" not in sent


def test_cfn__create_or_update_creates_again_after_a_deleted_stack():
    cfn, client, _ = make(describe_stacks=[described("DELETE_COMPLETE")], create_stack=[{"StackId": STACK_ID}])
    assert cfn.create_or_update(NAME, BODY, PARAMETERS, TAGS)["operation"] == "create"
    assert client.operations() == ["describe_stacks", "create_stack"]


def test_cfn__create_or_update_updates_an_existing_stack_by_id_and_leaves_tags_alone():
    cfn, client, _ = make(describe_stacks=[described("UPDATE_COMPLETE")], update_stack=[{"StackId": STACK_ID}])
    changed = dict(PARAMETERS, **{contract.PARAM_JOB_TOKEN: OTHER_TOKEN})
    assert cfn.create_or_update(NAME, BODY, changed, TAGS) == {"operation": "update", "stack_id": STACK_ID}
    assert client.operations() == ["describe_stacks", "update_stack"]
    assert client.named("update_stack")[0] == {
        "StackName": STACK_ID, "TemplateBody": BODY, "Capabilities": ["CAPABILITY_IAM"],
        "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in changed.items()]}


def test_cfn__create_or_update_reports_no_updates_as_none():
    nothing = aws_error("ValidationError", "No updates are to be performed.", "UpdateStack")
    cfn, client, _ = make(describe_stacks=[described()], update_stack=[nothing])
    assert cfn.create_or_update(NAME, BODY, PARAMETERS, TAGS) == {"operation": "none", "stack_id": STACK_ID}
    assert "create_stack" not in client.operations()


def test_cfn__create_or_update_passes_real_failures_through():
    for error in (aws_error("ValidationError", f"Stack:{STACK_ID} is in ROLLBACK_COMPLETE state and can not be updated."),
                  aws_error("InsufficientCapabilitiesException", "Requires capabilities : [CAPABILITY_NAMED_IAM]"),
                  aws_error("AccessDenied", "not authorized")):
        cfn, _, _ = make(describe_stacks=[described("ROLLBACK_COMPLETE")], update_stack=[error])
        with pytest.raises(ClientError) as caught:
            cfn.create_or_update(NAME, BODY, PARAMETERS, TAGS)
        assert caught.value is error
    exists = aws_error("AlreadyExistsException", f"Stack [{NAME}] already exists", "CreateStack")
    cfn, _, _ = make(describe_stacks=[missing()], create_stack=[exists])
    with pytest.raises(ClientError):
        cfn.create_or_update(NAME, BODY, PARAMETERS, TAGS)


def test_cfn__set_parameter_keeps_the_template_and_every_other_value():
    cfn, client, _ = make(describe_stacks=[described("UPDATE_COMPLETE")], update_stack=[{"StackId": STACK_ID}])
    assert cfn.set_parameter(STACK_ID, contract.PARAM_JOB_TOKEN, OTHER_TOKEN) == {"operation": "update",
                                                                                 "stack_id": STACK_ID}
    assert client.named("describe_stacks") == [{"StackName": STACK_ID}]
    sent = client.named("update_stack")[0]
    assert set(sent) == {"StackName", "UsePreviousTemplate", "Parameters", "Capabilities"}
    assert sent["StackName"] == STACK_ID and sent["UsePreviousTemplate"] is True
    assert sent["Capabilities"] == ["CAPABILITY_IAM"]
    assert sent["Parameters"] == [
        {"ParameterKey": key, "ParameterValue": OTHER_TOKEN} if key == contract.PARAM_JOB_TOKEN
        else {"ParameterKey": key, "UsePreviousValue": True} for key in PARAMETERS]
    assert len(sent["Parameters"]) == 10
    # 다른 파라미터의 값은 요청에 한 글자도 실리지 않는다
    assert all("ParameterValue" not in p for p in sent["Parameters"] if p["ParameterKey"] != contract.PARAM_JOB_TOKEN)


def test_cfn__set_parameter_same_value_is_none_and_bad_targets_are_refused():
    nothing = aws_error("ValidationError", "No updates are to be performed.", "UpdateStack")
    cfn, _, _ = make(describe_stacks=[described()], update_stack=[nothing])
    assert cfn.set_parameter(STACK_ID, contract.PARAM_JOB_TOKEN, TOKEN) == {"operation": "none", "stack_id": STACK_ID}

    cfn, client, _ = make(describe_stacks=[described()])
    with pytest.raises(CfnError):
        cfn.set_parameter(STACK_ID, "NoSuchParameter", "x")
    assert client.operations() == ["describe_stacks"]
    for gone in ([missing(STACK_ID)], [described("DELETE_COMPLETE")]):
        cfn, client, _ = make(describe_stacks=gone)
        with pytest.raises(CfnError) as caught:
            cfn.set_parameter(STACK_ID, contract.PARAM_JOB_TOKEN, OTHER_TOKEN)
        assert client.operations() == ["describe_stacks"]
        assert ACCOUNT not in str(caught.value)


# ───────────────────────────── 기다리기 ─────────────────────────────

def test_cfn__wait_returns_the_final_stack_info_and_reports_each_poll():
    cfn, client, clock = make(describe_stacks=[described("CREATE_IN_PROGRESS"), described("CREATE_IN_PROGRESS"),
                                               described("CREATE_COMPLETE", RoleARN=ROLE_ARN)])
    seen = []
    info = cfn.wait(STACK_ID, timeout_s=600, on_poll=lambda current: seen.append(current["status"]))
    assert info["status"] == "CREATE_COMPLETE" and info["role_arn"] == ROLE_ARN and info["stack_id"] == STACK_ID
    assert seen == ["CREATE_IN_PROGRESS", "CREATE_IN_PROGRESS"]
    assert clock.slept == [cfn_mod.POLL_SECONDS, cfn_mod.POLL_SECONDS]
    assert client.named("describe_stacks") == [{"StackName": STACK_ID}] * 3


def test_cfn__wait_stops_at_every_settled_status_without_sleeping():
    settled = ["CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "ROLLBACK_COMPLETE", "ROLLBACK_FAILED",
               "CREATE_FAILED", "DELETE_FAILED", "DELETE_COMPLETE", "UPDATE_ROLLBACK_FAILED", "UPDATE_FAILED",
               "REVIEW_IN_PROGRESS", "IMPORT_COMPLETE"]
    for status in settled:
        cfn, client, clock = make(describe_stacks=[described(status)])
        assert cfn.wait(STACK_ID, timeout_s=60)["status"] == status
        assert clock.slept == [] and len(client.calls) == 1
    in_progress = ["CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS", "DELETE_IN_PROGRESS", "UPDATE_IN_PROGRESS",
                   "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE_ROLLBACK_IN_PROGRESS",
                   "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS", "IMPORT_IN_PROGRESS"]
    for status in in_progress:
        cfn, _, clock = make(describe_stacks=[described(status), described("UPDATE_COMPLETE")])
        assert cfn.wait(STACK_ID, timeout_s=60)["status"] == "UPDATE_COMPLETE"
        assert clock.slept == [cfn_mod.POLL_SECONDS], status


def test_cfn__wait_follows_a_failed_create_through_rollback():
    statuses = ["CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS", "ROLLBACK_IN_PROGRESS", "ROLLBACK_COMPLETE"]
    cfn, _, clock = make(describe_stacks=[described(s) for s in statuses])
    info = cfn.wait(STACK_ID, timeout_s=600)
    assert info["status"] == "ROLLBACK_COMPLETE" and contract.status_group(info["status"]) == "recreate"
    assert len(clock.slept) == 3


def test_cfn__wait_raises_cfn_timeout_when_the_stack_never_settles():
    cfn, client, clock = make(describe_stacks=[described("DELETE_IN_PROGRESS")])
    started = clock.time()
    with pytest.raises(CfnTimeout) as caught:
        cfn.wait(STACK_ID, timeout_s=30)
    error = caught.value
    assert isinstance(error, CfnError)
    assert (error.stack_id, error.status, error.timeout_s) == (STACK_ID, "DELETE_IN_PROGRESS", 30)
    assert 30 <= clock.time() - started < 30 + cfn_mod.POLL_SECONDS
    assert len(client.calls) == 30 // cfn_mod.POLL_SECONDS + 1
    # 메시지는 기록과 화면에 그대로 나갈 수 있다: 스택 ID 도 계정도 없다
    assert "arn:" not in str(error) and ACCOUNT not in str(error) and "DELETE_IN_PROGRESS" in str(error)
    # 시간이 0 이어도 한 번은 본다
    cfn, client, clock = make(describe_stacks=[described("UPDATE_IN_PROGRESS")])
    with pytest.raises(CfnTimeout):
        cfn.wait(STACK_ID, timeout_s=0)
    assert len(client.calls) == 1 and clock.slept == []


def test_cfn__wait_rides_out_throttling_but_not_other_errors():
    throttled = aws_error("Throttling", "Rate exceeded", "DescribeStacks")
    cfn, _, clock = make(describe_stacks=[described("UPDATE_IN_PROGRESS"), throttled, throttled,
                                          described("UPDATE_COMPLETE")])
    assert cfn.wait(STACK_ID, timeout_s=600)["status"] == "UPDATE_COMPLETE"
    assert len(clock.slept) == 3
    # 조절만 계속되면 시간 초과로 끝난다 (마지막으로 본 상태를 알려 준다)
    cfn, _, _ = make(describe_stacks=[described("UPDATE_IN_PROGRESS"), throttled])
    with pytest.raises(CfnTimeout) as caught:
        cfn.wait(STACK_ID, timeout_s=20)
    assert caught.value.status == "UPDATE_IN_PROGRESS"
    denied = aws_error("AccessDenied", "not authorized", "DescribeStacks")
    cfn, _, _ = make(describe_stacks=[described("UPDATE_IN_PROGRESS"), denied])
    with pytest.raises(ClientError) as caught:
        cfn.wait(STACK_ID, timeout_s=600)
    assert caught.value is denied


def test_cfn__wait_reads_a_vanished_stack_as_deleted():
    cfn, _, _ = make(describe_stacks=[described("DELETE_IN_PROGRESS"), missing()])
    info = cfn.wait(NAME, timeout_s=600)
    assert info["status"] == "DELETE_COMPLETE" and contract.status_group(info["status"]) == "absent"
    assert info["name"] == NAME and info["stack_id"] is None and info["role_arn"] is None
    assert set(info) == set(stack_info(raw_stack()))
    cfn, _, _ = make(describe_stacks=[missing(STACK_ID)])
    assert cfn.wait(STACK_ID, timeout_s=600)["stack_id"] == STACK_ID


# ───────────────────────────── 지우기 ─────────────────────────────

def test_cfn__delete_addresses_the_stack_by_id_only():
    cfn, client, _ = make(delete_stack=[{}])
    assert cfn.delete(STACK_ID) is None
    assert client.calls == [("delete_stack", {"StackName": STACK_ID})]      # 역할·보존 목록을 덧붙이지 않는다


def test_cfn__delete_refuses_a_stack_name():
    for target in (NAME, "", None, "example-env-bootstrap", "stack/" + NAME, ROLE_ARN):
        cfn, client, _ = make(delete_stack=[{}])
        with pytest.raises(CfnError):
            cfn.delete(target)
        assert client.calls == [], target


# ───────────────────────────── 스택 리소스·이벤트 ─────────────────────────────

def test_cfn__resource_physical_id_finds_the_resource_over_pages():
    pages = [{"StackResourceSummaries": [{"LogicalResourceId": "BootstrapRole",
                                          "PhysicalResourceId": "example-env-bootstrap-BootstrapRole-A1B2C3D4E5F6"}],
              "NextToken": "next"},
             {"StackResourceSummaries": [{"LogicalResourceId": "ArtifactsBucket",
                                          "PhysicalResourceId": "example-env-bootstrap-artifactsbucket-a1b2c3d4e5f6"},
                                         {"LogicalResourceId": "Pending"}]}]
    cfn, client, _ = make(list_stack_resources=[dict(p) for p in pages])
    assert cfn.resource_physical_id(STACK_ID, "ArtifactsBucket") == "example-env-bootstrap-artifactsbucket-a1b2c3d4e5f6"
    assert client.named("list_stack_resources") == [{"StackName": STACK_ID}, {"StackName": STACK_ID, "NextToken": "next"}]
    cfn, _, _ = make(list_stack_resources=[dict(p) for p in pages])
    assert cfn.resource_physical_id(STACK_ID, "NoSuchResource") is None
    cfn, _, _ = make(list_stack_resources=[dict(p) for p in pages])
    assert cfn.resource_physical_id(STACK_ID, "Pending") is None                # 아직 물리 ID 가 없다


def test_cfn__resource_physical_id_is_none_for_a_missing_stack():
    cfn, _, _ = make(list_stack_resources=[missing(STACK_ID)])
    assert cfn.resource_physical_id(STACK_ID, "ArtifactsBucket") is None
    cfn, _, _ = make(list_stack_resources=[aws_error("AccessDenied", "not authorized")])
    with pytest.raises(ClientError):
        cfn.resource_physical_id(STACK_ID, "ArtifactsBucket")


def _event(seconds: int, logical: str, status: str, reason: str | None = None, kind: str = "AWS::Lambda::Function"):
    event = {"Timestamp": CREATED + timedelta(seconds=seconds), "LogicalResourceId": logical, "ResourceType": kind,
             "ResourceStatus": status}
    if reason is not None:
        event["ResourceStatusReason"] = reason
    return event


def test_cfn__failed_events_extracts_causes_in_order_and_drops_cancellations():
    newest_first = [
        _event(60, NAME, "ROLLBACK_COMPLETE", kind="AWS::CloudFormation::Stack"),
        _event(50, "DiagFunction", "DELETE_COMPLETE"),
        _event(40, NAME, "ROLLBACK_IN_PROGRESS", "The following resource(s) failed to create: [DiagFunction].",
               kind="AWS::CloudFormation::Stack"),
        _event(31, "GatewayRole", "CREATE_FAILED", "Resource creation cancelled", kind="AWS::IAM::Role"),
        _event(30, "DiagFunction", "CREATE_FAILED", "Resource handler returned message: not authorized to perform x"),
        _event(20, "DiagLogGroup", "CREATE_FAILED", "already exists", kind="AWS::Logs::LogGroup"),
        _event(10, "DiagFunction", "CREATE_IN_PROGRESS"),
        _event(0, NAME, "CREATE_IN_PROGRESS", "User Initiated", kind="AWS::CloudFormation::Stack"),
    ]
    cfn, client, _ = make(describe_stack_events=[{"StackEvents": newest_first[:4], "NextToken": "older"},
                                                 {"StackEvents": newest_first[4:]}])
    events = cfn.failed_events(STACK_ID)
    assert events == [
        {"logical_id": "DiagLogGroup", "type": "AWS::Logs::LogGroup", "status": "CREATE_FAILED",
         "reason": "already exists"},
        {"logical_id": "DiagFunction", "type": "AWS::Lambda::Function", "status": "CREATE_FAILED",
         "reason": "Resource handler returned message: not authorized to perform x"}]
    assert client.named("describe_stack_events") == [{"StackName": STACK_ID},
                                                     {"StackName": STACK_ID, "NextToken": "older"}]
    # 원인이 따로 없으면 취소된 것이라도 보여 준다
    cfn, _, _ = make(describe_stack_events=[{"StackEvents": [newest_first[3]]}])
    assert [e["logical_id"] for e in cfn.failed_events(STACK_ID)] == ["GatewayRole"]
    cfn, _, _ = make(describe_stack_events=[{"StackEvents": [newest_first[0], newest_first[1]]}])
    assert cfn.failed_events(STACK_ID) == []


def test_cfn__failed_events_respects_since_limit_and_reason_length():
    since = (CREATED + timedelta(seconds=100)).timestamp()
    newest_first = [
        _event(130, "B", "UPDATE_FAILED", "second"),
        _event(120, "A", "DELETE_FAILED", "r" * 2000),
        _event(110, "Quiet", "CREATE_FAILED"),
        _event(90, "Old", "CREATE_FAILED", "from an earlier operation"),
    ]

    def never_second_page(**arguments):
        assert "NextToken" not in arguments, "since 보다 오래된 이벤트를 본 뒤에는 더 읽지 않는다"
        return {"StackEvents": newest_first, "NextToken": "older"}

    cfn, _, _ = make(describe_stack_events=never_second_page)
    events = cfn.failed_events(STACK_ID, since=since)
    assert [e["logical_id"] for e in events] == ["Quiet", "A", "B"]
    assert events[0]["reason"] == "" and len(events[1]["reason"]) == cfn_mod.REASON_LIMIT
    assert all(set(e) == {"logical_id", "type", "status", "reason"} for e in events)
    cfn, _, _ = make(describe_stack_events=never_second_page)
    assert [e["logical_id"] for e in cfn.failed_events(STACK_ID, since=since, limit=2)] == ["Quiet", "A"]
    cfn, _, _ = make(describe_stack_events=never_second_page)
    assert cfn.failed_events(STACK_ID, since=since, limit=0) == []
    # since 가 없으면 끝없이 뒤로 읽지 않는다
    cfn, client, _ = make(describe_stack_events=lambda **arguments: {"StackEvents": [], "NextToken": "more"})
    assert cfn.failed_events(STACK_ID) == []
    assert len(client.calls) == cfn_mod.EVENT_PAGES


# ───────────────────────────── 모듈의 경계 ─────────────────────────────

def test_cfn__module_uses_aws_only_through_the_injected_client():
    source = (CONSOLE / "aideploy" / "cfn.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module.split(".")[0] if node.module else "." * node.level)
    assert imported == {"__future__", "time", "."}          # boto3·botocore 를 불러오지 않는다
    # 13.9 의 인터페이스 그대로다
    public = {name for name in vars(Cfn) if not name.startswith("_")}
    assert public == {"describe", "exports", "importers", "create_or_update", "set_parameter", "wait", "delete",
                      "resource_physical_id", "failed_events"}
    assert cfn_mod.CAPABILITIES == ["CAPABILITY_IAM"]
    # 클라이언트에서 부르는 연산은 이 여덟 개뿐이다
    called = {node.attr for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Attribute)
              and isinstance(node.value, ast.Attribute) and node.value.attr == "_client"}
    assert called == {"describe_stacks", "list_exports", "list_imports", "list_stack_resources", "describe_stack_events",
                      "create_stack", "update_stack", "delete_stack"}


def test_cfn__default_clock_and_sleep_are_the_real_ones():
    import time
    cfn = Cfn(FakeClient())
    assert cfn._sleep is time.sleep and cfn._clock is time.time
