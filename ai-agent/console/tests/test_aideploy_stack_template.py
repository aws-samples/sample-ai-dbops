"""
AI 스택 배포 전용 스택 템플릿(aideploy/deployer-stack.yaml)과 가드 규칙(deployer-stack.guard)의 오프라인 시험.
AWS 호출 없음. 계정은 자리표시자이고 ARN 은 실행 시점에 조각을 이어 만든다.

스택 작업 역할(StackOperationRole)의 정책을 명세 2.5 의 규칙 1–7 로 하나씩 확인한다. 기준은 두 가지다.
(규칙 8: 서비스 조사 도구 스택 <ENV>-appsignals-mcp 용 권한은 같은 역할에 붙는 별도 정책 ServiceInvestigationPolicy
 에 있고, ai-agent/appsignals-mcp/template.yaml 이 만드는 이름과 맞춰 본다.)
  - 고정된 템플릿 다섯 개 (ai-agent/{bootstrap,gateway,harness-project,executor,workflow}/template.yaml):
    거기서 만들어지는 이름을 읽어 정책의 리소스 범위와 맞춰 본다.
  - tests/fixtures_aideploy/handler-permissions.json: 그 템플릿들의 리소스 형식 18개에 대해 CloudFormation
    레지스트리가 알려 준 핸들러 권한의 스냅숏.

이 시험이 증명하지 못하는 것: 이 정책으로 다섯 스택(과 서비스 조사 도구 스택)의 생성·변경·삭제가 실제로 되는지.
그것은 실제 배포로만 확인된다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_stack_template.py
  CFN_GUARD=<cfn-guard 실행 파일> 을 주면 가드 규칙도 실제로 돌린다 (없으면 그 시험만 건너뛴다).
"""

import copy
import functools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parents[1]
if str(CONSOLE) not in sys.path:
    sys.path.insert(0, str(CONSOLE))

from aideploy import contract  # noqa: E402

TEMPLATE = CONSOLE / "aideploy" / "deployer-stack.yaml"
GUARD = CONSOLE / "aideploy" / "deployer-stack.guard"
SNAPSHOT = Path(__file__).resolve().parent / "fixtures_aideploy" / "handler-permissions.json"
# 가드 규칙은 CFN_GUARD 가 가리키는 실행 파일이나 PATH 의 cfn-guard 로 돌린다 (unified-console/host 시험과 같은 관례)
CFN_GUARD = os.environ.get("CFN_GUARD") or shutil.which("cfn-guard") or ""

ACCOUNT = "111122223333"                 # 문서용 자리표시자
REGION = "ap-northeast-2"                # 리전 이름 가운데 가장 긴 쪽 (14자)
ENV = "example-env"
ENV_24 = "abcdefgh-ijklmnop-qrstuv"      # EnvName 이 받을 수 있는 가장 긴 이름
ENVS = (ENV, ENV_24, "9lives")
SUFFIX = "A1B2C3D4E5F6"                  # CloudFormation 이 지은 이름의 접미사 (역할·버킷에서 본 길이: 12자)
IAM_INLINE_LIMIT = 10240                 # 역할 하나의 인라인 정책 합계 한도 (공백 제외)
ROLE = "StackOperationRole"
SECRET_VALUE = "Get" + "Secret" + "Value"   # 패키지 밖에서도 이름을 한 번에 적지 않는다 (test_aideploy_secrecy)

# 콘솔 자신의 리소스 (같은 <ENV>- 접두사를 쓴다). 역할·함수·로그 그룹 어느 꼴로도 범위에 들면 안 된다
CONSOLE_NAMES = ("{env}-console-web", "{env}-bootstrap-admin", "{env}-console-NetworkLookup-x")

# 규칙 4: 실수 방지를 위해 넣지 않는 동작
OMITTED = (
    "secretsmanager:" + SECRET_VALUE, "secretsmanager:Batch" + SECRET_VALUE, "secretsmanager:PutSecretValue",
    "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
    "dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:PartiQLSelect", "dynamodb:TransactWriteItems",
    "states:StartExecution", "states:StartSyncExecution", "states:StopExecution", "states:RedriveExecution",
    "states:SendTaskSuccess", "states:SendTaskFailure", "states:SendTaskHeartbeat",
    "bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:GetWorkloadAccessTokenForUserId",
    "bedrock-agentcore:GetWorkloadAccessTokenForJWT", "bedrock-agentcore:GetResourceOauth2Token",
    "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary",
)
# 규칙 6: 핸들러 권한 목록에는 있지만 이 템플릿들이 쓰지 않아 넣지 않는 것 (템플릿 주석의 "제외 목록" 과 같아야 한다)
EXCLUDED = (
    "kms:ListGrants", "vpc-lattice:*", "apigateway:GET", "ecr:*", "elasticfilesystem:*", "s3files:*", "s3tables:*", "kinesis:*",
    "firehose:*", "ec2:CreateNetworkInterface*", "ec2:AssignIpv6Addresses", "vpce:AllowMultiRegion",
    "logs:CreateLogDelivery", "logs:PutResourcePolicy", "logs:DeleteResourcePolicy", "logs:PutIndexPolicy",
    "logs:DeleteIndexPolicy",
    "lambda:GetLayerVersion", "lambda:GetCodeSigningConfig", "lambda:PutFunctionCodeSigningConfig",
    "lambda:DeleteFunctionCodeSigningConfig", "lambda:PassCapacityProvider", "lambda:PutFunctionScalingConfig",
    "lambda:AssociateRuntimeAlias", "lambda:PublishVersion",
    "dynamodb:ImportTable", "dynamodb:DescribeImport", "dynamodb:CreateTableReplica", "dynamodb:AssociateTableReplica",
    "dynamodb:EnableKinesisStreamingDestination", "dynamodb:DisableKinesisStreamingDestination",
    "dynamodb:UpdateKinesisStreamingDestination", "dynamodb:PutResourcePolicy", "dynamodb:DeleteResourcePolicy",
    "secretsmanager:ReplicateSecretToRegions", "secretsmanager:RemoveRegionsFromReplication",
    "sns:PutDataProtectionPolicy",
    "s3:GetObjectMetadata", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams",
    # 핸들러 목록에 있지만 IAM 동작이 아닌 이름 (cfn-lint W3037). IAM 에서는 Put…Configuration 등이 대신한다
    "s3:DeleteBucketEncryption", "s3:DeleteBucketLifecycle", "s3:DeleteBucketAnalyticsConfiguration",
    "s3:DeleteBucketCors", "s3:DeleteBucketMetricsConfiguration", "s3:PutBucketReplication",
    "s3:DeleteBucketReplication", "s3:PutObjectLockConfiguration", "s3:REST*",
)
# 규칙 2: 스냅숏의 동작 가운데 리소스 단위 권한이 없는 것 (AWS Service Authorization Reference 에서 리소스 형식이
# 비어 있는 동작). Resource "*" 가 아닌 문장에 넣으면 아무 효과가 없다
NO_RESOURCE_LEVEL = frozenset({
    "bedrock-agentcore:CreateAgentRuntime", "bedrock-agentcore:CreateGateway", "bedrock-agentcore:CreateHarness",
    "bedrock-agentcore:CreateMemory", "bedrock-agentcore:ListGateways", "bedrock-agentcore:ListHarnesses",
    "bedrock:ListCustomModelDeployments", "bedrock:ListFoundationModels", "bedrock:ListImportedModels",
    "bedrock:ListInferenceProfiles", "bedrock:ListMarketplaceModelEndpoints", "bedrock:ListPromptRouters",
    "bedrock:ListProvisionedModelThroughputs",
    "dynamodb:ListTables",
    "ec2:DescribeInstances", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSecurityGroups", "ec2:DescribeSubnets",
    "ec2:DescribeVpcs", "ec2:DescribeVpcEndpoints",
    "events:ListRules", "iam:ListRoles", "lambda:ListFunctions",
    "kms:CreateKey", "kms:ListAliases", "kms:ListKeys",
    "logs:CreateLogDelivery", "logs:DeleteIndexPolicy", "logs:DeleteResourcePolicy", "logs:DescribeIndexPolicies",
    "logs:DescribeLogGroups", "logs:DescribeResourcePolicies", "logs:PutIndexPolicy", "logs:PutResourcePolicy",
    "s3:ListAllMyBuckets", "secretsmanager:GetRandomPassword", "secretsmanager:ListSecrets",
    "sns:ListSubscriptions", "sns:ListTopics", "states:ListStateMachines",
})
# 리소스 단위 권한은 있지만 대상의 ID 를 서비스가 정해서 이름으로 좁힐 수 없는 것 → 역시 "*" 문장
# (보안 그룹도 ID 를 서비스가 정하지만 리소스 단위 권한이 있으므로 이 계정·리전의 보안 그룹으로 좁힌다: SecurityGroups)
UNSCOPABLE_PREFIXES = ("bedrock-agentcore:", "bedrock-mantle:")
# Resource "*" 문장: 조건 없는 목록 조회 등(Unscoped)과, 태그 조건이 붙은 kms:CreateKey(AgentKeyCreate)
STAR_SIDS = ("Unscoped", "AgentKeyCreate")
CONDITIONAL_STAR = {"kms:CreateKey": "AgentKeyCreate"}
# 로그 그룹 · 아티팩트 버킷 · 암호화 키 권한은 역할에 붙는 별도 정책에 둔다 (규칙 9)
STORE = "StorageAndKeysPolicy"
STORE_SIDS = ("LogGroups", "ArtifactsBucket", "AgentKeyCreate", "AgentKeys", "AgentKeyDeletion", "AgentKeyUse")
KEY_SCOPE = "arn:${AWS::Partition}:kms:${AWS::Region}:${AWS::AccountId}:key/*"
KEY_SERVICES = ("secretsmanager.${AWS::Region}.amazonaws.com", "dynamodb.${AWS::Region}.amazonaws.com")
SG_SCOPE = tuple("arn:${AWS::Partition}:ec2:${AWS::Region}:${AWS::AccountId}:" + kind
                 for kind in ("security-group/*", "security-group-rule/*", "vpc/*"))
# VPC 모드 Harness 의 VPC 엔드포인트: 엔드포인트와, 만들 때 함께 검사되는 VPC·서브넷·보안 그룹·라우팅 테이블
VPCE_SCOPE = tuple("arn:${AWS::Partition}:ec2:${AWS::Region}:${AWS::AccountId}:" + kind
                   for kind in ("vpc-endpoint/*", "vpc/*", "subnet/*", "security-group/*", "route-table/*"))
VPCE_ACTIONS = ("ec2:CreateVpcEndpoint", "ec2:ModifyVpcEndpoint", "ec2:DeleteVpcEndpoints")
# 스냅숏에는 없지만 서비스 문서가 고객 관리형 키에 요구하는 동작 (DynamoDB: ReEncrypt*, GenerateDataKey*)
DOCUMENTED_KMS = {"kms:GenerateDataKeyWithoutPlaintext", "kms:ReEncryptFrom", "kms:ReEncryptTo"}
# 이름으로 좁힌 문장마다: 그 문장에 올 수 있는 동작의 서비스와 리소스 ARN 의 꼴
SCOPED = {
    "Functions": ("lambda:", r"lambda:[a-z0-9-]+:\d{12}:function:[a-z0-9-]+"),
    "InvokeDbBootstrap": ("lambda:", r"lambda:[a-z0-9-]+:\d{12}:function:[a-z0-9-]+-db-bootstrap"),
    "Roles": ("iam:", r"iam::\d{12}:role/[a-z0-9-]+-\*Role-\*"),
    "RoleManagedPolicies": ("iam:", r"iam::\d{12}:role/[a-z0-9-]+-\*Role-\*"),
    "PassRoles": ("iam:", r"iam::\d{12}:role/[a-z0-9-]+-\*Role-\*"),
    "AgentCoreServiceLinkedRoles": ("iam:", r"iam::\d{12}:role/aws-service-role/\*bedrock-agentcore\.amazonaws\.com/\*"),
    "Tables": ("dynamodb:", r"dynamodb:[a-z0-9-]+:\d{12}:table/[a-z0-9-]+"),
    "StateMachine": ("states:", r"states:[a-z0-9-]+:\d{12}:stateMachine:[a-z0-9-]+"),
    "AlarmRule": ("events:", r"events:[a-z0-9-]+:\d{12}:rule/[a-z0-9-]+"),
    "NotifyTopic": ("sns:", r"sns:[a-z0-9-]+:\d{12}:[a-z0-9-]+(:\*)?"),
    "Secrets": ("secretsmanager:", r"secretsmanager:[a-z0-9-]+:\d{12}:secret:[a-z0-9-]+/\*"),
    "LogGroups": ("logs:", r"logs:[a-z0-9-]+:\d{12}:log-group:/aws/(lambda|vendedlogs/states)/[a-z0-9-]+(:\*)?"),
    "ArtifactsBucket": ("s3:", r"s3:::[a-z0-9-]+-bootstrap-\*"),
    "SecurityGroups": ("ec2:", r"ec2:[a-z0-9-]+:\d{12}:(security-group|security-group-rule|vpc)/\*"),
    "VpcEndpoints": ("ec2:", r"ec2:[a-z0-9-]+:\d{12}:(vpc-endpoint|vpc|subnet|security-group|route-table)/\*"),
    "VpcEndpointTags": ("ec2:", r"ec2:[a-z0-9-]+:\d{12}:vpc-endpoint/\*"),
    "AgentKeys": ("kms:", r"kms:[a-z0-9-]+:\d{12}:key/\*"),
    "AgentKeyDeletion": ("kms:", r"kms:[a-z0-9-]+:\d{12}:key/\*"),
    "AgentKeyUse": ("kms:", r"kms:[a-z0-9-]+:\d{12}:key/\*"),
}
WILDCARD_ACTIONS = {}                    # 와일드카드 동작은 없다 (규칙 3)
# 규칙 5 의 조건 값 (가드 규칙과 violations() 가 같은 목록으로 본다)
PASSED_TO_SERVICES = ("lambda.amazonaws.com", "states.amazonaws.com", "events.amazonaws.com",
                      "bedrock-agentcore.amazonaws.com")
ATTACHABLE_POLICIES = ("arn:${AWS::Partition}:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole",
                       "arn:${AWS::Partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole")
SERVICE_LINKED_ROLES = ("arn:${AWS::Partition}:iam::${AWS::AccountId}:role/aws-service-role/"
                        "*bedrock-agentcore.amazonaws.com/*")


# ───────────────────────────── 템플릿 읽기 ─────────────────────────────

class _CfnLoader(yaml.SafeLoader):
    """CloudFormation 의 짧은 태그(!Ref, !Sub, !GetAtt …)를 긴 꼴(Ref, Fn::Sub …)로 읽는다."""


def _tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    if suffix in ("Ref", "Condition"):          # 긴 꼴에서도 Fn:: 이 붙지 않는 둘
        return {suffix: value}
    if suffix == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {"Fn::" + suffix: value}


_CfnLoader.add_multi_constructor("!", _tag)


def _load_safe_yaml(stream, loader_cls):
    """yaml.load(stream, loader_cls) 와 같은 동작. loader_cls 는 yaml.SafeLoader 하위 클래스만 받는다."""
    if not (isinstance(loader_cls, type) and issubclass(loader_cls, yaml.SafeLoader)):
        raise TypeError("loader_cls must be a yaml.SafeLoader subclass")
    loader = loader_cls(stream)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def load(path: Path) -> dict:
    return _load_safe_yaml(path.read_text(encoding="utf-8"), _CfnLoader)


def render(value, values: dict):
    """Fn::Sub(문자열 꼴)와 Ref 를 주어진 값으로 바꾼다. 모르는 이름은 그대로 둔다."""
    if isinstance(value, dict):
        if set(value) == {"Fn::Sub"} and isinstance(value["Fn::Sub"], str):
            return re.sub(r"\$\{([^}]+)\}", lambda m: values.get(m.group(1), m.group(0)), value["Fn::Sub"])
        if set(value) == {"Ref"} and value["Ref"] in values:
            return values[value["Ref"]]
        return {key: render(item, values) for key, item in value.items()}
    if isinstance(value, list):
        return [render(item, values) for item in value]
    return value


def as_list(value) -> list:
    return value if isinstance(value, list) else [value]


@pytest.fixture(scope="module")
def template() -> dict:
    return load(TEMPLATE)


@pytest.fixture(scope="module")
def frozen() -> dict:
    """{스택 키: 고정된 템플릿} — 배포 스크립트 옆의 template.yaml."""
    return {key: load(REPO / Path(contract.SCRIPTS[key]).parent / "template.yaml") for key in contract.STACK_KEYS}


@pytest.fixture(scope="module")
def snapshot() -> dict:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def inline_documents(template: dict, env: str = ENV, partition: str = "aws", region: str = REGION) -> list:
    values = {"AWS::Partition": partition, "AWS::Region": region, "AWS::AccountId": ACCOUNT, "EnvName": env}
    return [render(item["PolicyDocument"], values) for item in template["Resources"][ROLE]["Properties"]["Policies"]]


def store_document(template: dict, env: str = ENV, partition: str = "aws", region: str = REGION) -> dict:
    values = {"AWS::Partition": partition, "AWS::Region": region, "AWS::AccountId": ACCOUNT, "EnvName": env}
    return render(template["Resources"][STORE]["Properties"]["PolicyDocument"], values)


def policy_documents(template: dict, env: str = ENV, partition: str = "aws", region: str = REGION) -> list:
    """다섯 스택용 권한 전체: 역할의 인라인 정책과 StorageAndKeysPolicy (서비스 조사 도구용 정책은 따로 본다)."""
    return [*inline_documents(template, env, partition, region), store_document(template, env, partition, region)]


def statements(template: dict, env: str = ENV) -> list:
    return [s for document in policy_documents(template, env) for s in document["Statement"]]


def by_sid(template: dict, env: str = ENV) -> dict:
    found = {s["Sid"]: s for s in statements(template, env)}
    assert len(found) == len(statements(template, env)), "Sid 가 겹친다"
    return found


# ───────────────────────────── IAM 정책 판정 (허용 문장만 있는 정책) ─────────────────────────────

def _glob(pattern: str, text: str, *, ignore_case: bool = False) -> bool:
    rx = "".join(".*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in pattern)
    return re.fullmatch(rx, text, re.DOTALL | (re.IGNORECASE if ignore_case else 0)) is not None


def names_action(statement: dict, action: str) -> bool:
    return any(_glob(pattern, action, ignore_case=True) for pattern in as_list(statement["Action"]))


def covers_resource(statement: dict, arn: str) -> bool:
    return any(_glob(pattern, arn) for pattern in as_list(statement["Resource"]))


def condition_holds(statement: dict, context: dict) -> bool:
    for operator, pairs in (statement.get("Condition") or {}).items():
        for key, expected in pairs.items():
            actual = context.get(key)
            if actual is None:
                return False
            if operator == "StringEquals":
                ok = actual in as_list(expected)
            elif operator in ("StringLike", "ArnEquals", "ArnLike"):
                ok = any(_glob(pattern, actual) for pattern in as_list(expected))
            else:
                raise AssertionError(f"시험이 모르는 조건 연산자: {operator}")
            if not ok:
                return False
    return True


def allows(template: dict, action: str, arn: str, context: dict | None = None, env: str = ENV) -> bool:
    return any(s["Effect"] == "Allow" and names_action(s, action) and covers_resource(s, arn)
               and condition_holds(s, context or {}) for s in statements(template, env))


def arn(service: str, resource: str, *, region: str = REGION, account: str = ACCOUNT) -> str:
    return ":".join(["arn", "aws", service, region, account, resource])


def function_arn(name: str) -> str:
    return arn("lambda", "function:" + name)


def role_arn(name: str) -> str:
    return arn("iam", "role/" + name, region="")


def log_group_arns(name: str) -> list:
    base = arn("logs", "log-group:" + name)
    return [base, base + ":*", base + ":log-stream:2026/11/18/[$LATEST]0123456789abcdef"]


# ───────────────────────────── 고정된 템플릿이 만드는 이름 ─────────────────────────────

NAME_PROPERTY = {
    "AWS::Lambda::Function": "FunctionName", "AWS::Logs::LogGroup": "LogGroupName",
    "AWS::DynamoDB::Table": "TableName", "AWS::StepFunctions::StateMachine": "StateMachineName",
    "AWS::Events::Rule": "Name", "AWS::SNS::Topic": "TopicName", "AWS::SecretsManager::Secret": "Name",
}


def physical(frozen: dict, env: str) -> list:
    """[(스택 키, 논리 ID, 형식, 이름)] — 이름을 CloudFormation 이 짓는 것은 <스택>-<논리 ID>-<접미사> 로 만든다."""
    rows = []
    for key, document in frozen.items():
        stack = contract.stack_name(env, key)
        for logical, resource in document["Resources"].items():
            kind = resource["Type"]
            if kind in NAME_PROPERTY:
                name = render(resource["Properties"][NAME_PROPERTY[kind]], {"EnvName": env})
                assert isinstance(name, str) and "${" not in name, (key, logical, name)
            elif kind == "AWS::IAM::Role":
                assert "RoleName" not in resource["Properties"], "고정된 템플릿은 역할 이름을 정하지 않는다"
                name = f"{stack}-{logical}-{SUFFIX}"
            elif kind == "AWS::S3::Bucket":
                assert "BucketName" not in resource["Properties"]
                name = f"{stack}-{logical}-{SUFFIX}".lower()
            else:
                name = None
            rows.append((key, logical, kind, name))
    return rows


def names_of(frozen: dict, env: str, kind: str) -> list:
    return [name for _, _, found, name in physical(frozen, env) if found == kind]


# ───────────────────────────── 템플릿의 뼈대 ─────────────────────────────

def test_stack__parses_with_one_unnamed_role_its_two_attached_policies_and_no_other_resource(template):
    assert template["AWSTemplateFormatVersion"] == "2010-09-09"
    assert len(TEMPLATE.read_bytes()) < 51200                        # TemplateBody 로 바로 보낼 수 있는 크기
    # 역할 하나와, 그 역할에 붙는 정책 둘 (로그 그룹·버킷·키, 규칙 9 / 서비스 조사 도구 스택용, 규칙 8). 그 밖의 리소스는 없다
    assert list(template["Resources"]) == [ROLE, STORE, "ServiceInvestigationPolicy"]
    assert [r["Type"] for r in template["Resources"].values()] == ["AWS::IAM::Role", "AWS::IAM::ManagedPolicy",
                                                                   "AWS::IAM::ManagedPolicy"]
    role = template["Resources"][ROLE]
    assert role["Type"] == "AWS::IAM::Role"
    assert "RoleName" not in role["Properties"]                      # CAPABILITY_IAM 으로 충분해야 한다
    assert "ManagedPolicyArns" not in role["Properties"] and "PermissionsBoundary" not in role["Properties"]
    assert all(isinstance(s["Action"], list) and "NotAction" not in s and "NotResource" not in s
               and s["Effect"] == "Allow" for s in statements(template))


def test_stack__parameters_patterned_and_agree_with_the_contract(template):
    parameters = template["Parameters"]
    assert list(parameters) == ["EnvName", "DeploymentId", contract.PARAM_JOB_TOKEN, "InfraPrefix",
                                "PublishInfraExports", "VpcId", "PrivateSubnetIds", "PostgreSQLEndpoint",
                                "MySQLEndpoint", "SQLServerEndpoint", "AllowNoEngine"]
    for name, spec in parameters.items():
        assert spec["Type"] == "String", name
        pattern = spec.get("AllowedPattern")
        assert pattern and pattern.startswith("^") and pattern.endswith("$"), name
        assert "NoEcho" not in spec, name                            # 비밀 값을 받는 파라미터가 없다
    accepted = {
        "EnvName": [ENV, ENV_24, "9lives", "a"],
        "DeploymentId": ["20261118T031500Z-1a2b3c"],
        "JobToken": ["0123456789abcdef0123456789abcdef"],
        "InfraPrefix": ["example-db", "db-ai", "abc", "a" + "b" * 39],
        "PublishInfraExports": ["true", "false"],
        "VpcId": ["", "vpc-0a1b2c3d4e5f60718", "vpc-0a1b2c3d"],
        "PrivateSubnetIds": ["", "subnet-0aaa0aaa0aaa0aaa0", "subnet-0aaa0aaa0aaa0aaa0,subnet-0bbb0bbb0bbb0bbb0",
                             ",".join(["subnet-0aaa0aaa0aaa0aaa0"] * 6)],
        "PostgreSQLEndpoint": ["", "example-db-postgresql.cluster-x.example.internal"],
        "MySQLEndpoint": ["", "example-db-mysql.cluster-x.example.internal"],
        "SQLServerEndpoint": ["", "example-db-sqlserver.x.example.internal", "h" * 253],
        "AllowNoEngine": ["true", "false"],
    }
    rejected = {
        "EnvName": ["", "Example", "a" * 25, "exa mple", "example_env", "example-env\n"],
        "DeploymentId": ["", "20261118T031500Z", "20261118T031500Z-1A2B3C", "x" * 23],
        "JobToken": ["", "0123456789abcdef", "0123456789ABCDEF0123456789ABCDEF", "g" * 32, "0" * 33],
        "InfraPrefix": ["", "ab", "example-db-", "-example", "Example-db", "9db", "a" * 41, "example db", "a/b"],
        "PublishInfraExports": ["", "True", "yes", "true "],
        "VpcId": ["vpc-", "subnet-0aaa0aaa0aaa0aaa0", "vpc-0a1b2c3d4e5f60718 ", "vpc-XYZ"],
        "PrivateSubnetIds": ["subnet-0aaa0aaa0aaa0aaa0, subnet-0bbb0bbb0bbb0bbb0", "subnet-0aaa0aaa0aaa0aaa0,",
                             "vpc-0a1b2c3d4e5f60718", ",".join(["subnet-0aaa0aaa0aaa0aaa0"] * 7)],
        "PostgreSQLEndpoint": ["host:5432", "postgresql://host", "host name", "host;rm", "-host", "host.", "h" * 254],
        "MySQLEndpoint": ["host:3306", "user@host", "host/db"],
        "SQLServerEndpoint": ["host,1433", "host\\instance", "$(host)"],
        "AllowNoEngine": ["", "True", "yes", "false "],
    }
    assert set(accepted) == set(rejected) == set(parameters)
    for name, spec in parameters.items():
        rx = re.compile(spec["AllowedPattern"])                         # CloudFormation 은 값 전체를 맞춰 본다
        for value in accepted[name]:
            assert rx.fullmatch(value), (name, value)
            assert contract.VALUE_RE.fullmatch(value), (name, value)     # 실행기가 받는 값의 모양 안에 있다
        for value in rejected[name]:
            assert not rx.fullmatch(value), (name, value)
    # 계약의 이름·모양과 같은 것을 받는다
    for name, contract_rx in (("EnvName", contract.ENV_NAME_RE), ("DeploymentId", contract.JOB_ID_RE),
                              (contract.PARAM_JOB_TOKEN, contract.REQUEST_ID_RE)):
        assert parameters[name]["AllowedPattern"] == "^" + contract_rx.pattern + "$", name
        assert "Default" not in parameters[name], name
    assert "Default" not in parameters["InfraPrefix"]
    # 게시하지 않을 때는 다섯 값을 비워 둘 수 있다
    for name in ("VpcId", "PrivateSubnetIds", "PostgreSQLEndpoint", "MySQLEndpoint", "SQLServerEndpoint"):
        assert parameters[name]["Default"] == "", name
    assert parameters["PublishInfraExports"]["Default"] == "false"
    assert parameters["AllowNoEngine"]["Default"] == "false"            # 엔진 endpoint 없이 게시하는 것은 따로 켜야 한다


def test_stack__publishing_requires_the_network_values_and_at_least_one_endpoint(template):
    rule = template["Rules"]["PublishedValuesPresent"]
    assert rule["RuleCondition"] == {"Fn::Equals": [{"Ref": "PublishInfraExports"}, "true"]}
    required = [a["Assert"] for a in rule["Assertions"]]
    # 네트워크 둘은 항상, 엔진 endpoint 는 쓰는 엔진의 것만 온다: 셋이 모두 비어 있는 것만 막는다.
    # 조사 대상을 모니터링 대상 목록에서 읽는 배포(AllowNoEngine=true)만 endpoint 없이 게시할 수 있다
    assert required == [
        *({"Fn::Not": [{"Fn::Equals": [{"Ref": name}, ""]}]} for name in ("VpcId", "PrivateSubnetIds")),
        {"Fn::Or": [{"Fn::Equals": [{"Ref": "AllowNoEngine"}, "true"]},
                    {"Fn::Not": [{"Fn::And": [{"Fn::Equals": [{"Ref": name}, ""]}
                                              for name in ("PostgreSQLEndpoint", "MySQLEndpoint", "SQLServerEndpoint")]}]}]}]


def test_stack__job_token_is_a_tag_on_the_role(template):
    tags = template["Resources"][ROLE]["Properties"]["Tags"]
    assert tags == [{"Key": contract.TAG_JOB_TOKEN, "Value": {"Ref": contract.PARAM_JOB_TOKEN}}]
    # 토큰은 다른 어디에도 쓰이지 않는다: 값만 바뀌면 역할의 태그만 바뀐다 (신뢰·권한은 그대로)
    without_tags = copy.deepcopy(template)
    del without_tags["Resources"][ROLE]["Properties"]["Tags"]
    del without_tags["Parameters"][contract.PARAM_JOB_TOKEN]
    assert contract.PARAM_JOB_TOKEN not in json.dumps(without_tags)


def test_stack__trust_principal_is_cloudformation_only(template):
    trust = template["Resources"][ROLE]["Properties"]["AssumeRolePolicyDocument"]
    assert trust["Statement"] == [{"Effect": "Allow", "Principal": {"Service": "cloudformation.amazonaws.com"},
                                   "Action": "sts:AssumeRole"}]


def test_stack__outputs_carry_the_contract_names(template):
    outputs = template["Outputs"]
    assert outputs[contract.OUT_ROLE_ARN]["Value"] == {"Fn::GetAtt": [ROLE, "Arn"]}
    assert outputs[contract.OUT_INFRA_PREFIX]["Value"] == {"Ref": "InfraPrefix"}
    assert outputs[contract.OUT_DEPLOYMENT_ID]["Value"] == {"Ref": "DeploymentId"}
    published, existing = outputs[contract.OUT_INFRA_MODE]["Value"]["Fn::If"][1:]
    assert outputs[contract.OUT_INFRA_MODE]["Value"]["Fn::If"][0] == "PublishExports"
    assert (existing, published) == contract.INFRA_MODES
    for name in (contract.OUT_ROLE_ARN, contract.OUT_INFRA_PREFIX, contract.OUT_DEPLOYMENT_ID, contract.OUT_INFRA_MODE):
        assert "Export" not in outputs[name] and "Condition" not in outputs[name], name
    # 스택 태그(소유 증거)는 템플릿이 아니라 스택을 만드는 호출이 건다: 템플릿은 그 이름을 쓰지 않는다
    text = TEMPLATE.read_text(encoding="utf-8")
    assert contract.TAG_MANAGED_BY not in text and contract.TAG_CONSOLE_ENV not in text


ENDPOINT_CONDITIONS = {
    "PublishPostgreSQLEndpoint": "PostgreSQLEndpoint", "PublishMySQLEndpoint": "MySQLEndpoint",
    "PublishSQLServerEndpoint": "SQLServerEndpoint"}       # 조건 이름 → 그 엔진의 endpoint 파라미터
ENDPOINT_OUTPUTS = {"InfraPostgreSQLEndpoint": "PublishPostgreSQLEndpoint", "InfraMySQLEndpoint": "PublishMySQLEndpoint",
                    "InfraSQLServerEndpoint": "PublishSQLServerEndpoint"}


def _endpoint_condition(parameter: str) -> dict:
    """게시하는 스택이고 그 엔진의 endpoint 값을 받았다."""
    return {"Fn::And": [{"Condition": "PublishExports"}, {"Fn::Not": [{"Fn::Equals": [{"Ref": parameter}, ""]}]}]}


def test_stack__exports_only_under_the_condition(template):
    assert template["Conditions"] == {
        "PublishExports": {"Fn::Equals": [{"Ref": "PublishInfraExports"}, "true"]},
        **{name: _endpoint_condition(parameter) for name, parameter in ENDPOINT_CONDITIONS.items()}}
    exported = {name: out for name, out in template["Outputs"].items() if "Export" in out}
    assert len(exported) == len(contract.BASE_EXPORT_SUFFIXES) == 5
    # 네트워크 둘은 게시하는 스택이면 항상, 엔진 endpoint 는 그 엔진의 값이 있을 때만 (쓰지 않는 엔진은 빈 값으로 온다)
    assert {name: out.get("Condition") for name, out in exported.items()} == {
        "InfraVpcId": "PublishExports", "InfraPrivateSubnets": "PublishExports", **ENDPOINT_OUTPUTS}
    conditional = {name for name, out in template["Outputs"].items() if "Condition" in out}
    assert conditional == set(exported)


@pytest.mark.parametrize("engines", [("mysql",), ("postgresql",), ("sqlserver",), ("postgresql", "mysql"),
                                     ("mysql", "sqlserver"), ("postgresql", "mysql", "sqlserver")])
def test_stack__publishes_the_endpoint_of_the_selected_engines_only(template, engines):
    endpoint = {"postgresql": "PostgreSQLEndpoint", "mysql": "MySQLEndpoint", "sqlserver": "SQLServerEndpoint"}
    values = {"PublishInfraExports": "true", "VpcId": "vpc-0a1b2c3d", "PrivateSubnetIds": "subnet-0aaa0aaa0aaa0aaa0",
              "AllowNoEngine": "false",
              **{parameter: (f"example-db-{engine}.x.example.internal" if engine in engines else "")
                 for engine, parameter in endpoint.items()}}

    def holds(node, conditions) -> bool:
        if "Fn::Equals" in node:
            left, right = (values[item["Ref"]] if isinstance(item, dict) else item for item in node["Fn::Equals"])
            return left == right
        if "Fn::Not" in node:
            return not holds(node["Fn::Not"][0], conditions)
        if "Fn::And" in node:
            return all(holds(item, conditions) for item in node["Fn::And"])
        if "Fn::Or" in node:
            return any(holds(item, conditions) for item in node["Fn::Or"])
        return conditions[node["Condition"]]

    conditions: dict = {}
    for name, node in template["Conditions"].items():
        conditions[name] = holds(node, conditions)
    assert all(holds(assertion["Assert"], conditions) for assertion in template["Rules"]["PublishedValuesPresent"]["Assertions"])
    published = sorted(out["Export"]["Name"]["Fn::Sub"] for out in template["Outputs"].values()
                       if "Export" in out and conditions[out["Condition"]])
    assert published == sorted("${InfraPrefix}" + suffix for suffix in contract.base_export_suffixes(engines))
    # 게시하지 않는 스택에서는 엔진 값이 와도 아무것도 내보내지 않는다
    values["PublishInfraExports"] = "false"
    conditions = {}
    for name, node in template["Conditions"].items():
        conditions[name] = holds(node, conditions)
    assert not any(conditions.values())


def test_stack__only_a_deployment_that_reads_the_monitoring_target_list_may_publish_without_an_endpoint(template):
    """에이전트 계정을 만들 엔진이 없는 배포(모니터링 계정으로 진단만)는 네트워크 값 둘만 게시한다. 그 밖에는 막힌다."""
    rule = template["Rules"]["PublishedValuesPresent"]["Assertions"][2]["Assert"]
    values = {"PostgreSQLEndpoint": "", "MySQLEndpoint": "", "SQLServerEndpoint": "", "PublishInfraExports": "true"}

    def holds(node) -> bool:
        if "Fn::Equals" in node:
            left, right = (values[item["Ref"]] if isinstance(item, dict) else item for item in node["Fn::Equals"])
            return left == right
        if "Fn::Not" in node:
            return not holds(node["Fn::Not"][0])
        if "Fn::And" in node:
            return all(holds(item) for item in node["Fn::And"])
        if "Condition" in node:
            return holds(template["Conditions"][node["Condition"]])
        return any(holds(item) for item in node["Fn::Or"])

    assert not holds({**rule} if (values.update(AllowNoEngine="false") or True) else rule)
    values["AllowNoEngine"] = "true"
    assert holds(rule)
    published = sorted(out["Export"]["Name"]["Fn::Sub"] for out in template["Outputs"].values()
                       if "Export" in out and holds({"Condition": out["Condition"]}))
    assert published == ["${InfraPrefix}-PrivateSubnets", "${InfraPrefix}-VpcId"]


def _imports_by_prefix(node, found: dict, where: str):
    """고정된 템플릿의 Fn::ImportValue 가운데 ${InfraPrefix}-… 인 것 → {접미사: [쓰인 곳]}."""
    if isinstance(node, dict):
        target = node.get("Fn::ImportValue")
        if isinstance(target, dict) and isinstance(target.get("Fn::Sub"), str) \
                and target["Fn::Sub"].startswith("${InfraPrefix}"):
            found.setdefault(target["Fn::Sub"][len("${InfraPrefix}"):], []).append(where)
        for key, item in node.items():
            _imports_by_prefix(item, found, where if key != "Fn::Split" else where + "/split")
    elif isinstance(node, list):
        for item in node:
            _imports_by_prefix(item, found, where)


def test_stack__export_names_equal_the_names_the_frozen_templates_import(template, frozen):
    imported: dict = {}
    for key, document in frozen.items():
        _imports_by_prefix(document, imported, key)
    assert sorted(imported) == sorted(contract.BASE_EXPORT_SUFFIXES)
    exports = {out["Export"]["Name"]["Fn::Sub"]: out["Value"] for out in template["Outputs"].values() if "Export" in out}
    assert sorted(exports) == sorted("${InfraPrefix}" + suffix for suffix in imported)
    # 값의 형식: 가져다 쓰는 쪽이 기대하는 그대로다
    assert exports["${InfraPrefix}-VpcId"] == {"Ref": "VpcId"}
    assert exports["${InfraPrefix}-PrivateSubnets"] == {"Ref": "PrivateSubnetIds"}
    assert exports["${InfraPrefix}-postgresql-cluster-endpoint"] == {"Ref": "PostgreSQLEndpoint"}
    assert exports["${InfraPrefix}-mysql-cluster-endpoint"] == {"Ref": "MySQLEndpoint"}
    assert exports["${InfraPrefix}-sqlserver-endpoint"] == {"Ref": "SQLServerEndpoint"}
    # 서브넷 Export 는 쉼표로 나눠 쓰인다 (공백 없는 쉼표 목록이어야 한다), 나머지는 통째로 쓰인다
    assert all(where.endswith("/split") for where in imported["-PrivateSubnets"])
    # harness: VPC 모드 Harness 세션의 서브넷 (Lambda 들과 같은 서브넷)
    assert {key.split("/")[0] for key in imported["-PrivateSubnets"]} == {"bootstrap", "gateway", "executor", "harness"}
    assert not any(where.endswith("/split") for suffix, places in imported.items() if suffix != "-PrivateSubnets"
                   for where in places)
    assert " " not in template["Parameters"]["PrivateSubnetIds"]["AllowedPattern"]
    # 내보내는 이름은 계정·리전에서 유일해야 하므로 접두사가 비어 있을 수 없다
    assert not re.fullmatch(template["Parameters"]["InfraPrefix"]["AllowedPattern"], "")


def test_stack__comment_states_administrator_equivalence_and_the_live_limit():
    comment = "\n".join(line for line in TEMPLATE.read_text(encoding="utf-8").splitlines() if line.startswith("#"))
    assert "administrator-equivalent through CloudFormation" in comment
    assert "관리자와 같다" in comment and "격리 경계가 아니다" in comment
    assert "실제 배포로만 확인된다" in comment
    assert "cloudformation.amazonaws.com" in comment


# ───────────────────────────── 규칙 1: 이름으로 좁힌 범위 ─────────────────────────────

REQUIRED = {
    "AWS::Lambda::Function": ["lambda:CreateFunction", "lambda:GetFunction", "lambda:UpdateFunctionCode",
                              "lambda:UpdateFunctionConfiguration", "lambda:PutFunctionConcurrency",
                              "lambda:TagResource", "lambda:DeleteFunction"],
    "AWS::IAM::Role": ["iam:CreateRole", "iam:GetRole", "iam:PutRolePolicy", "iam:GetRolePolicy", "iam:TagRole",
                       "iam:UpdateAssumeRolePolicy", "iam:DeleteRolePolicy", "iam:DeleteRole"],
    "AWS::Logs::LogGroup": ["logs:CreateLogGroup", "logs:PutRetentionPolicy", "logs:TagResource",
                            "logs:ListTagsForResource", "logs:DeleteLogGroup"],
    "AWS::DynamoDB::Table": ["dynamodb:CreateTable", "dynamodb:DescribeTable", "dynamodb:UpdateTimeToLive",
                             "dynamodb:UpdateContinuousBackups", "dynamodb:TagResource", "dynamodb:DeleteTable"],
    "AWS::StepFunctions::StateMachine": ["states:CreateStateMachine", "states:DescribeStateMachine",
                                         "states:UpdateStateMachine", "states:TagResource", "states:DeleteStateMachine"],
    "AWS::Events::Rule": ["events:PutRule", "events:DescribeRule", "events:PutTargets", "events:RemoveTargets",
                          "events:DeleteRule"],
    "AWS::SNS::Topic": ["sns:CreateTopic", "sns:GetTopicAttributes", "sns:SetTopicAttributes", "sns:TagResource",
                        "sns:Subscribe", "sns:DeleteTopic"],
    "AWS::SecretsManager::Secret": ["secretsmanager:CreateSecret", "secretsmanager:DescribeSecret",
                                    "secretsmanager:UpdateSecret", "secretsmanager:TagResource",
                                    "secretsmanager:DeleteSecret"],
    "AWS::S3::Bucket": ["s3:CreateBucket", "s3:PutBucketVersioning", "s3:PutEncryptionConfiguration",
                        "s3:PutBucketPublicAccessBlock", "s3:PutBucketOwnershipControls",
                        "s3:PutLifecycleConfiguration", "s3:PutBucketTagging", "s3:PutBucketLogging",
                        "s3:GetBucketLogging", "s3:PutBucketPolicy",
                        "s3:GetBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteBucket"],
}
# 이름이 없는 형식: 다른 리소스에 붙거나("*" 문장이 아닌 곳에서 확인) ID 를 서비스가 정한다
UNNAMED_TYPES = {"AWS::S3::BucketPolicy", "AWS::SNS::TopicPolicy", "AWS::SNS::Subscription", "AWS::EC2::SecurityGroup",
                 "AWS::KMS::Key", "AWS::EC2::VPCEndpoint",
                 "AWS::BedrockAgentCore::Gateway", "AWS::BedrockAgentCore::GatewayTarget",
                 "AWS::BedrockAgentCore::Harness", "Custom::DbAgentAccounts"}


def _arns(kind: str, name: str) -> list:
    if kind == "AWS::Lambda::Function":
        return [function_arn(name)]
    if kind == "AWS::IAM::Role":
        return [role_arn(name)]
    if kind == "AWS::Logs::LogGroup":
        return log_group_arns(name)[:2]
    if kind == "AWS::DynamoDB::Table":
        return [arn("dynamodb", "table/" + name)]
    if kind == "AWS::StepFunctions::StateMachine":
        return [arn("states", "stateMachine:" + name)]
    if kind == "AWS::Events::Rule":
        return [arn("events", "rule/" + name)]
    if kind == "AWS::SNS::Topic":
        return [arn("sns", name)]
    if kind == "AWS::SecretsManager::Secret":
        return [arn("secretsmanager", "secret:" + name + "-AbCdEf")]
    if kind == "AWS::S3::Bucket":
        return [":".join(["arn", "aws", "s3", "", "", name])]
    raise AssertionError(kind)


def test_stack__rule1_frozen_templates_have_exactly_the_snapshot_types(frozen, snapshot):
    """새 리소스 형식이 고정된 템플릿에 생기면 이 시험과 정책을 함께 고쳐야 한다."""
    types = {kind for _, _, kind, _ in physical(frozen, ENV)}
    assert types == set(snapshot) | {"Custom::DbAgentAccounts"}
    assert len(snapshot) == 18
    assert types == set(REQUIRED) | UNNAMED_TYPES


def test_stack__rule1_scopes_cover_every_name_the_frozen_templates_create(template, frozen):
    for env in ENVS:
        rows = physical(frozen, env)
        missing = [(key, logical, action, target) for key, logical, kind, name in rows if kind in REQUIRED
                   for target in _arns(kind, name) for action in REQUIRED[kind]
                   if not allows(template, action, target, env=env)]
        assert missing == [], env
        # 함수는 일곱 개이고 로그 그룹은 그 일곱 개 + 상태 머신 하나다: 정책이 적은 이름과 정확히 같다
        functions = names_of(frozen, env, "AWS::Lambda::Function")
        groups = names_of(frozen, env, "AWS::Logs::LogGroup")
        sids = by_sid(template, env)
        assert len(functions) == 7
        assert sorted(sids["Functions"]["Resource"]) == sorted(function_arn(name) for name in functions)
        assert sorted(groups) == sorted(["/aws/lambda/" + name for name in functions]
                                        + [f"/aws/vendedlogs/states/{env}-incident"])
        assert sorted(sids["LogGroups"]["Resource"]) == sorted(a for name in groups for a in log_group_arns(name)[:2])
        # 로그 스트림(함수가 쓰는 곳)도 같은 문장 안이다
        assert all(covers_resource(sids["LogGroups"], log_group_arns(name)[2]) for name in groups)
        # 붙어 있는 리소스: 버킷 정책·객체, 주제 정책·구독
        bucket = _arns("AWS::S3::Bucket", names_of(frozen, env, "AWS::S3::Bucket")[0])[0]
        assert allows(template, "s3:GetObject", bucket + "/bootstrap/0123456789ab.zip", env=env)
        assert allows(template, "s3:GetObjectVersion", bucket + "/workflow/definition.json", env=env)
        topic = _arns("AWS::SNS::Topic", names_of(frozen, env, "AWS::SNS::Topic")[0])[0]
        subscription = topic + ":0a1b2c3d-0000-4000-8000-0123456789ab"
        for action in ("sns:Unsubscribe", "sns:GetSubscriptionAttributes", "sns:SetSubscriptionAttributes"):
            assert allows(template, action, topic, env=env) and allows(template, action, subscription, env=env)


def test_stack__rule1_generated_names_fit_without_truncation_at_24_characters(frozen):
    """접두사로 좁힌 범위는 CloudFormation 이 스택 이름을 자르지 않을 때만 맞는다 (역할 64자, 버킷 63자)."""
    assert len(ENV_24) == 24 and contract.ENV_NAME_RE.fullmatch(ENV_24)
    roles = names_of(frozen, ENV_24, "AWS::IAM::Role")
    assert len(roles) == 11 and max(len(name) for name in roles) <= 64 - 1      # 접미사가 13자여도 들어간다
    assert all(re.fullmatch(r".*Role-[A-Z0-9]{12}", name) for name in roles)     # 논리 ID 는 모두 Role 로 끝난다
    buckets = names_of(frozen, ENV_24, "AWS::S3::Bucket")
    assert len(buckets) == 1 and len(buckets[0]) <= 63


def test_stack__rule1_scopes_exclude_the_console_s_own_resources(template):
    for env in ENVS:
        scoped = [s for s in statements(template, env) if s["Resource"] != "*"]
        for shape in CONSOLE_NAMES:
            name = shape.format(env=env)
            targets = [role_arn(name), role_arn(name + "-" + SUFFIX), function_arn(name),
                       *log_group_arns("/aws/lambda/" + name)]
            reached = [(s["Sid"], target) for s in scoped for target in targets if covers_resource(s, target)]
            assert reached == [], name
        # 콘솔 스택이 만든 역할(<ENV>-console-<논리 ID>-<접미사>)과 그 밖의 <ENV>-… 이름도 닿지 않는다
        for name in (f"{env}-console-AdminBootstrapRole-{SUFFIX}", f"{env}-console-LookupRole-{SUFFIX}",
                     f"{env}-other", f"{env}-diagnostics", f"{env}-bootstrap", f"{env}x-bootstrap-BootstrapRole-{SUFFIX}"):
            targets = [role_arn(name), function_arn(name), *log_group_arns("/aws/lambda/" + name)]
            assert [s["Sid"] for s in scoped for target in targets if covers_resource(s, target)] == [], name
    # <ENV>-* 로 넓힌 리소스가 없다
    raw = [s for policy in load(TEMPLATE)["Resources"][ROLE]["Properties"]["Policies"]
           for s in policy["PolicyDocument"]["Statement"]]
    patterns = [r["Fn::Sub"] for s in raw if s["Resource"] != "*" for r in s["Resource"]]
    assert patterns and not [p for p in patterns if re.search(r"\$\{EnvName\}-\*", p)]
    assert not [p for p in patterns if "log-group:/aws/lambda/${EnvName}-*" in p]


def test_stack__rule1_resources_have_the_form_their_statement_supports(template):
    sids = by_sid(template)
    assert set(sids) == set(SCOPED) | set(STAR_SIDS)
    for sid, (service, shape) in SCOPED.items():
        statement = sids[sid]
        assert all(action.startswith(service) for action in statement["Action"]), sid
        assert isinstance(statement["Resource"], list) and statement["Resource"], sid
        for resource in statement["Resource"]:
            assert re.fullmatch("arn:aws:" + shape, resource), (sid, resource)


# ───────────────────────────── 규칙 2: 좁힐 수 없는 동작은 "*" 문장 하나에 ─────────────────────────────

def test_stack__rule2_one_star_statement_holds_every_action_without_a_resource_level_form(template, snapshot):
    listed = statements(template)
    star = [s for s in listed if s["Resource"] == "*" or "*" in as_list(s["Resource"])]
    assert [s["Sid"] for s in star] == list(STAR_SIDS) and all(s["Resource"] == "*" for s in star)
    unscoped, create_key = star
    assert "Condition" not in unscoped
    # 키 만들기: kms:CreateKey 하나, 이 환경의 태그를 붙일 때만
    assert create_key["Action"] == ["kms:CreateKey"]
    assert create_key["Condition"] == {"StringEquals": {"aws:RequestTag/dbops:env": ENV}}
    scoped = [s for s in listed if s not in star]
    assert len(scoped) == len(listed) - 2 == len(SCOPED)
    in_snapshot = {action for kind in snapshot.values() for listed in kind["handlers"].values() for action in listed}
    assert NO_RESOURCE_LEVEL <= in_snapshot, "표의 동작은 스냅숏에서 온 것이어야 한다"
    wanted = {a for a in in_snapshot if a in NO_RESOURCE_LEVEL and not _left_out(a)}
    assert {"logs:DescribeLogGroups", "logs:DescribeResourcePolicies", "secretsmanager:GetRandomPassword",
            "dynamodb:ListTables", "lambda:ListFunctions", "events:ListRules", "sns:ListTopics",
            "states:ListStateMachines", "iam:ListRoles", "s3:ListAllMyBuckets"} <= wanted
    # 하나씩: "*" 문장에 있고, 이름으로 좁힌 문장에는 글자 그대로 적혀 있지 않다
    for action in sorted(wanted):
        assert names_action(create_key if action in CONDITIONAL_STAR else unscoped, action), action
        assert not [s["Sid"] for s in scoped if action in s["Action"]], action
    # 이름으로 좁힐 수 없는 서비스의 동작(AgentCore)도 "*" 문장에만 있다
    for statement in scoped:
        assert not [a for a in statement["Action"] if a.startswith(UNSCOPABLE_PREFIXES)], statement["Sid"]
    by_id_only = [a for a in in_snapshot if a.startswith(UNSCOPABLE_PREFIXES) and not _left_out(a)]
    assert len(by_id_only) > 30 and all(names_action(unscoped, a) for a in by_id_only)
    # 거꾸로: "*" 문장의 동작은 모두 좁힐 수 없는 것이다 (이름으로 좁힐 수 있는 동작을 "*" 에 두지 않는다)
    for action in unscoped["Action"]:
        assert action in NO_RESOURCE_LEVEL or action.startswith(UNSCOPABLE_PREFIXES), action
    # 보안 그룹을 바꾸는 동작은 "*" 가 아니라 이 계정·리전의 보안 그룹·규칙·VPC 에만 있다
    groups = [a for a in in_snapshot if a.startswith("ec2:") and a not in NO_RESOURCE_LEVEL and not _left_out(a)
              and a not in VPCE_ACTIONS]
    assert len(groups) == 10 and sorted(groups) == sorted(by_sid(template)["SecurityGroups"]["Action"])
    # VPC 엔드포인트 동작도 "*" 가 아니라 이 계정·리전의 엔드포인트(와 그것이 검사하는 VPC 리소스)에만 있다
    endpoints = by_sid(template)["VpcEndpoints"]
    assert sorted(endpoints["Action"]) == sorted(VPCE_ACTIONS) and set(VPCE_ACTIONS) <= in_snapshot
    assert endpoints["Resource"] == [render({"Fn::Sub": scope}, {
        "AWS::Partition": "aws", "AWS::Region": REGION, "AWS::AccountId": ACCOUNT}) for scope in VPCE_SCOPE]
    tags = by_sid(template)["VpcEndpointTags"]
    assert tags["Action"] == ["ec2:CreateTags", "ec2:DeleteTags"] and tags["Resource"] == [arn("ec2", "vpc-endpoint/*")]
    assert "Condition" not in endpoints and "Condition" not in tags
    # harness 스택이 만드는 엔드포인트: 만들고 바꾸고 지우는 데 검사되는 리소스가 모두 허용되고, 그 밖은 아니다
    for env in ENVS:
        parts = ("vpc-endpoint/vpce-0123456789abcdef0", "vpc/vpc-0123456789abcdef0", "subnet/subnet-0123456789abcdef0",
                 "security-group/sg-0123456789abcdef0", "route-table/rtb-0123456789abcdef0")
        for action in VPCE_ACTIONS:
            assert all(allows(template, action, arn("ec2", part), env=env) for part in parts), action
            assert not allows(template, action, arn("ec2", parts[0], region="us-east-1"), env=env)
        assert allows(template, "ec2:CreateTags", arn("ec2", parts[0]), env=env)
        assert allows(template, "ec2:DescribeVpcEndpoints", "*", env=env)
        assert not allows(template, "ec2:CreateTags", arn("ec2", parts[2]), env=env)
        assert not allows(template, "ec2:CreateTags", arn("ec2", parts[4]), env=env)
        assert not allows(template, "ec2:CreateRoute", arn("ec2", parts[4]), env=env)
    assert by_sid(template)["SecurityGroups"]["Resource"] == [render({"Fn::Sub": scope}, {
        "AWS::Partition": "aws", "AWS::Region": REGION, "AWS::AccountId": ACCOUNT}) for scope in SG_SCOPE]
    assert all(a in NO_RESOURCE_LEVEL for a in in_snapshot if a.startswith("bedrock:")), "bedrock:List* 는 읽기 목록뿐"


def test_stack__rule2_bootstrap_stage_one_is_satisfiable(template, frozen):
    """bootstrap 1단계(코드 없이): 버킷·버킷 정책·보안 그룹·시크릿 다섯 개·로그 그룹·역할을 만든다."""
    for env in ENVS:
        def ok(action, target="*", context=None):
            return allows(template, action, target, context, env=env)

        group = log_group_arns(f"/aws/lambda/{env}-db-bootstrap")
        assert ok("logs:CreateLogGroup", group[0]) and ok("logs:CreateLogGroup", group[1])
        assert ok("logs:PutRetentionPolicy", group[0]) and ok("logs:PutRetentionPolicy", group[1])
        assert ok("logs:DescribeLogGroups") and ok("logs:DescribeResourcePolicies")
        # 이름으로 좁힌 문장만으로는 안 된다는 것도 본다 (그래서 "*" 문장이 따로 있다)
        only_scoped = copy.deepcopy(template)
        only_scoped["Resources"][ROLE]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"] = [
            s for s in only_scoped["Resources"][ROLE]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
            if s["Resource"] != "*"]
        assert not allows(only_scoped, "logs:DescribeLogGroups", "*", env=env)
        assert not allows(only_scoped, "secretsmanager:GetRandomPassword", "*", env=env)
        secrets = names_of(frozen, env, "AWS::SecretsManager::Secret")
        assert len(secrets) == 5 and all(name.startswith(env + "/") for name in secrets)
        for name in secrets:
            assert ok("secretsmanager:CreateSecret", arn("secretsmanager", "secret:" + name + "-AbCdEf"))
        assert ok("secretsmanager:GetRandomPassword")
        group, rule, vpc = (arn("ec2", "security-group/sg-0123456789abcdef0"),
                            arn("ec2", "security-group-rule/sgr-0123456789abcdef0"), arn("ec2", "vpc/vpc-0123456789abcdef0"))
        assert ok("ec2:CreateSecurityGroup", group) and ok("ec2:CreateSecurityGroup", vpc)
        assert ok("ec2:AuthorizeSecurityGroupEgress", group) and ok("ec2:AuthorizeSecurityGroupEgress", rule)
        assert ok("ec2:CreateTags", group) and ok("ec2:RevokeSecurityGroupEgress", group)
        assert ok("ec2:DescribeSecurityGroups")
        # 보안 그룹 쓰기는 "*" 나 다른 계정·리전, 다른 종류의 EC2 리소스에는 닿지 않는다
        assert not ok("ec2:CreateSecurityGroup") and not ok("ec2:DeleteSecurityGroup")
        assert not ok("ec2:DeleteSecurityGroup", arn("ec2", "security-group/sg-0123456789abcdef0", account="000000000000"))
        assert not ok("ec2:DeleteSecurityGroup", arn("ec2", "security-group/sg-0123456789abcdef0", region="us-east-1"))
        assert not ok("ec2:CreateTags", arn("ec2", "instance/i-0123456789abcdef0"))
        # 시크릿 다섯 개의 고객 관리형 키: 이 환경의 태그로 만들고, 회전을 켜고, Secrets Manager 를 거쳐 데이터 키를 만든다
        key = arn("kms", "key/0a1b2c3d-0000-4000-8000-0123456789ab")
        assert ok("kms:CreateKey", "*", {"aws:RequestTag/dbops:env": env})
        assert not ok("kms:CreateKey") and not ok("kms:CreateKey", "*", {"aws:RequestTag/dbops:env": env + "x"})
        for action in ("kms:EnableKeyRotation", "kms:PutKeyPolicy", "kms:TagResource", "kms:DescribeKey"):
            assert ok(action, key), action
        via = {"kms:ViaService": f"secretsmanager.{REGION}.amazonaws.com"}
        assert ok("kms:GenerateDataKey", key, via) and ok("kms:Decrypt", key, via)
        assert not ok("kms:Decrypt", key) and not ok("kms:Decrypt", key, {"kms:ViaService": f"s3.{REGION}.amazonaws.com"})
        assert ok("kms:ScheduleKeyDeletion", key, {"aws:ResourceTag/dbops:env": env})
        assert not ok("kms:ScheduleKeyDeletion", key) and not ok("kms:ScheduleKeyDeletion", key,
                                                                {"aws:ResourceTag/dbops:env": "other"})
        role = role_arn(f"{env}-bootstrap-BootstrapRole-{SUFFIX}")
        vpc_access = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
        assert ok("iam:CreateRole", role) and ok("iam:PutRolePolicy", role)
        assert ok("iam:AttachRolePolicy", role, {"iam:PolicyARN": vpc_access})
        bucket = _arns("AWS::S3::Bucket", names_of(frozen, env, "AWS::S3::Bucket")[0])[0]
        assert ok("s3:CreateBucket", bucket) and ok("s3:PutBucketPolicy", bucket)
        # 2단계: 함수와 사용자 지정 리소스
        function = function_arn(f"{env}-db-bootstrap")
        assert ok("lambda:CreateFunction", function) and ok("lambda:InvokeFunction", function)
        assert ok("iam:PassRole", role, {"iam:PassedToService": "lambda.amazonaws.com"})
        assert ok("ec2:DescribeSubnets") and ok("ec2:DescribeVpcs")


# ───────────────────────────── 규칙 3: 동작은 하나씩 ─────────────────────────────

def test_stack__rule3_explicit_action_lists_without_wildcards(template, snapshot):
    sids = by_sid(template)
    wild = {(sid, action) for sid, s in sids.items() for action in s["Action"] if "*" in action or "?" in action}
    assert wild == set() == {(sid, action) for action, sid in WILDCARD_ACTIONS.items()}
    # 버킷 하나와 로그 그룹 열여섯 개(함수 일곱 개와 상태 머신, 각각 두 꼴)에는 그 핸들러가 부르는 동작을 하나씩 적는다
    handler = lambda kinds, prefix: {a for kind in kinds for listed in snapshot[kind]["handlers"].values()  # noqa: E731
                                     for a in listed if a.startswith(prefix) and not _left_out(a)}
    assert len(sids["ArtifactsBucket"]["Resource"]) == 1
    assert set(sids["ArtifactsBucket"]["Action"]) == (handler(("AWS::S3::Bucket", "AWS::S3::BucketPolicy"), "s3:")
                                                      - {"s3:ListAllMyBuckets"}) | {"s3:GetObject", "s3:GetObjectVersion"}
    assert len(sids["LogGroups"]["Resource"]) == 16
    assert set(sids["LogGroups"]["Action"]) == handler(("AWS::Logs::LogGroup",), "logs:") - NO_RESOURCE_LEVEL
    for service in ("lambda", "states", "dynamodb", "secretsmanager", "iam", "ec2", "events", "sns", "bedrock-agentcore",
                    "bedrock", "s3", "logs", "kms"):
        named = [a for s in sids.values() for a in s["Action"] if a.startswith(service + ":")]
        assert named and all(re.fullmatch(r"[a-z0-9-]+:[A-Za-z0-9]+", a) for a in named), service
    # 같은 동작을 두 번 적지 않는다
    for sid, statement in sids.items():
        assert len(set(statement["Action"])) == len(statement["Action"]), sid


# ───────────────────────────── 규칙 4: 넣지 않은 동작 ─────────────────────────────

def test_stack__rule4_omitted_actions_are_absent(template):
    for env in ENVS:
        bootstrap = function_arn(f"{env}-db-bootstrap")
        for statement in statements(template, env):
            named = [action for action in OMITTED if names_action(statement, action)]
            assert named == [], statement["Sid"]
            if names_action(statement, "lambda:InvokeFunction") or names_action(statement, "lambda:InvokeAsync") \
                    or names_action(statement, "lambda:InvokeFunctionUrl"):
                assert statement["Sid"] == "InvokeDbBootstrap"
                assert statement["Action"] == ["lambda:InvokeFunction"] and statement["Resource"] == [bootstrap]
        # 호출할 수 있는 함수는 계정 부트스트랩 하나다
        assert allows(template, "lambda:InvokeFunction", bootstrap, env=env)
        for name in ("diag", "harness-hook", "executor", "steps", "session-read", "approval", "bootstrap-admin"):
            assert not allows(template, "lambda:InvokeFunction", function_arn(f"{env}-{name}"), env=env), name
        # 시크릿과 테이블은 만들고 지울 수 있지만 내용은 읽지 못한다
        secret = arn("secretsmanager", f"secret:{env}/postgresql/readonly-AbCdEf")
        assert allows(template, "secretsmanager:CreateSecret", secret, env=env)
        assert not allows(template, "secretsmanager:" + SECRET_VALUE, secret, env=env)
        assert not allows(template, "secretsmanager:" + SECRET_VALUE, "*", env=env)
        table = arn("dynamodb", f"table/{env}-journal")
        assert allows(template, "dynamodb:DeleteTable", table, env=env)
        assert not [a for a in ("dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem")
                    if allows(template, a, table, env=env)]
        machine = arn("states", f"stateMachine:{env}-incident")
        assert not allows(template, "states:StartExecution", machine, env=env)
        assert not allows(template, "states:SendTaskSuccess", "*", env=env)
        # 키로 직접 복호화하지 못한다 (Secrets Manager · DynamoDB 를 거칠 때만, 그 둘의 값과 항목은 읽지 못한다)
        key = arn("kms", "key/0a1b2c3d-0000-4000-8000-0123456789ab")
        for action in ("kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:ReEncryptFrom", "kms:CreateGrant"):
            assert not allows(template, action, key, env=env), action
            assert not allows(template, action, "*", {"kms:ViaService": f"dynamodb.{REGION}.amazonaws.com"}, env=env)


# ───────────────────────────── 규칙 5: 조건이 붙은 IAM 동작 ─────────────────────────────

def test_stack__rule5_pass_role_attach_and_service_linked_role_are_conditional(template, frozen):
    sids = by_sid(template)
    assert sids["PassRoles"]["Action"] == ["iam:PassRole"]
    assert sids["PassRoles"]["Condition"] == {"StringEquals": {"iam:PassedToService": [
        "lambda.amazonaws.com", "states.amazonaws.com", "events.amazonaws.com", "bedrock-agentcore.amazonaws.com"]}}
    assert sids["RoleManagedPolicies"]["Action"] == ["iam:AttachRolePolicy", "iam:DetachRolePolicy"]
    assert sids["RoleManagedPolicies"]["Condition"] == {"ArnEquals": {"iam:PolicyARN": [
        "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole",
        "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"]}}
    assert sids["AgentCoreServiceLinkedRoles"]["Action"] == ["iam:CreateServiceLinkedRole"]
    assert sids["AgentCoreServiceLinkedRoles"]["Condition"] == {"StringLike": {"iam:AWSServiceName": [
        "bedrock-agentcore.amazonaws.com", "*.bedrock-agentcore.amazonaws.com"]}}
    assert sids["Roles"]["Resource"] == sids["RoleManagedPolicies"]["Resource"] == sids["PassRoles"]["Resource"]
    # 세 동작은 조건 없는 문장에 없다
    for sid, statement in sids.items():
        if "Condition" not in statement:
            assert not [a for a in ("iam:PassRole", "iam:AttachRolePolicy", "iam:DetachRolePolicy",
                                    "iam:CreateServiceLinkedRole") if names_action(statement, a)], sid
    assert [sid for sid, s in sids.items() if "Condition" in s] == ["RoleManagedPolicies", "PassRoles",
                                                                    "AgentCoreServiceLinkedRoles", "AgentKeyCreate",
                                                                    "AgentKeyDeletion", "AgentKeyUse"]
    assert sids["AgentKeyDeletion"]["Condition"] == {"StringEquals": {"aws:ResourceTag/dbops:env": ENV}}
    assert sids["AgentKeyUse"]["Condition"] == {"StringEquals": {"kms:ViaService": [
        f"secretsmanager.{REGION}.amazonaws.com", f"dynamodb.{REGION}.amazonaws.com"]}}

    for env in ENVS:
        # 고정된 템플릿의 역할마다: 그 역할을 맡는 서비스에 넘길 수 있고, 붙이는 관리형 정책을 붙일 수 있다
        services, managed = set(), set()
        for key, document in frozen.items():
            for logical, resource in document["Resources"].items():
                if resource["Type"] != "AWS::IAM::Role":
                    continue
                target = role_arn(f"{contract.stack_name(env, key)}-{logical}-{SUFFIX}")
                for trust in resource["Properties"]["AssumeRolePolicyDocument"]["Statement"]:
                    service = trust["Principal"]["Service"]
                    services.add(service)
                    assert allows(template, "iam:PassRole", target, {"iam:PassedToService": service}, env=env), logical
                for policy in resource["Properties"].get("ManagedPolicyArns", []):
                    policy_arn = render(policy, {"AWS::Partition": "aws"})
                    managed.add(policy_arn)
                    for action in ("iam:AttachRolePolicy", "iam:DetachRolePolicy"):
                        assert allows(template, action, target, {"iam:PolicyARN": policy_arn}, env=env), logical
        assert services == set(sids["PassRoles"]["Condition"]["StringEquals"]["iam:PassedToService"])
        assert managed == set(sids["RoleManagedPolicies"]["Condition"]["ArnEquals"]["iam:PolicyARN"])

        role = role_arn(f"{env}-workflow-StepsRole-{SUFFIX}")
        admin = "arn:aws:iam::aws:policy/AdministratorAccess"
        assert not allows(template, "iam:PassRole", role, env=env)                                   # 조건 키 없음
        assert not allows(template, "iam:PassRole", role, {"iam:PassedToService": "ec2.amazonaws.com"}, env=env)
        assert not allows(template, "iam:PassRole", role, {"iam:PassedToService": "cloudformation.amazonaws.com"},
                          env=env)
        assert not allows(template, "iam:AttachRolePolicy", role, {"iam:PolicyARN": admin}, env=env)
        assert not allows(template, "iam:AttachRolePolicy", role, env=env)
        # 범위 밖 역할은 어느 서비스에도 넘기지 못한다 (콘솔 자신의 역할, 이 스택의 역할)
        for other in (f"{env}-console-web", f"{env}-ai-deployer-{ROLE}-{SUFFIX}",
                      f"{env}-console-AdminBootstrapRole-{SUFFIX}"):
            assert not allows(template, "iam:PassRole", role_arn(other), {"iam:PassedToService": "lambda.amazonaws.com"},
                              env=env), other
            assert not allows(template, "iam:PutRolePolicy", role_arn(other), env=env), other
        linked = "aws-service-role/{0}/AWSServiceRoleForBedrockAgentCore"
        for service in ("bedrock-agentcore.amazonaws.com", "network.bedrock-agentcore.amazonaws.com",
                        "runtime-identity.bedrock-agentcore.amazonaws.com"):
            assert allows(template, "iam:CreateServiceLinkedRole", role_arn(linked.format(service)),
                          {"iam:AWSServiceName": service}, env=env), service
        for service in ("autoscaling.amazonaws.com", "bedrock-agentcore.amazonaws.com.example.org",
                        "dynamodb.application-autoscaling.amazonaws.com"):
            assert not allows(template, "iam:CreateServiceLinkedRole", role_arn(linked.format(service)),
                              {"iam:AWSServiceName": service}, env=env), service
            assert not allows(template, "iam:CreateServiceLinkedRole",
                              role_arn(linked.format("bedrock-agentcore.amazonaws.com")),
                              {"iam:AWSServiceName": service}, env=env), service


# ───────────────────────────── 규칙 6: 핸들러 권한과 제외 목록 ─────────────────────────────

def _left_out(action: str) -> bool:
    return any(_glob(pattern, action, ignore_case=True) for pattern in (*OMITTED, *EXCLUDED))


def _documented_exclusions() -> set:
    """템플릿 주석의 "(제외 목록)" 부터 "(제외 목록 끝)" 까지에 적힌 동작 이름."""
    text = TEMPLATE.read_text(encoding="utf-8")
    block = text[text.index("(제외 목록)"):text.index("(제외 목록 끝)")]
    return set(re.findall(r"[a-z0-9-]+:[A-Za-z0-9]*\*?", block))


def test_stack__rule6_exclusions_are_the_ones_documented_in_the_template():
    assert _documented_exclusions() == set(EXCLUDED)
    assert len(set(EXCLUDED)) == len(EXCLUDED) and not set(EXCLUDED) & set(OMITTED)
    # 명세가 이름 붙인 제외 항목은 모두 들어 있다
    assert {"kms:ListGrants", "vpc-lattice:*", "apigateway:GET", "ecr:*", "elasticfilesystem:*", "s3files:*", "s3tables:*",
            "kinesis:*", "firehose:*", "ec2:CreateNetworkInterface*", "ec2:AssignIpv6Addresses"} <= set(EXCLUDED)


def test_stack__rule6_handler_permissions_are_covered_minus_the_documented_exclusions(template, snapshot):
    sids = by_sid(template)
    in_snapshot = {action for kind in snapshot.values() for listed in kind["handlers"].values() for action in listed}
    assert len(in_snapshot) == 336
    for pattern in (*OMITTED[:1], *EXCLUDED):
        assert [a for a in in_snapshot if _glob(pattern, a, ignore_case=True)], f"스냅숏에 없는 제외 항목: {pattern}"

    def effective(action: str) -> list:
        """이 동작을 이름으로 허용하면서, 그 동작이 받는 리소스 꼴을 가진 문장."""
        found = []
        for sid, statement in sids.items():
            if not names_action(statement, action):
                continue
            needs_star = action in NO_RESOURCE_LEVEL or action.startswith(UNSCOPABLE_PREFIXES)
            if needs_star == (sid in STAR_SIDS):
                found.append(sid)
        return found

    uncovered = sorted(a for a in in_snapshot if not _left_out(a) and not effective(a))
    assert uncovered == []
    # 뺀 것은 정말 빠져 있다
    still_effective = sorted(a for a in in_snapshot if _left_out(a) and effective(a))
    assert still_effective == []
    # 정책이 스냅숏보다 넓지 않다: 글자 그대로 적힌 동작은 모두 스냅숏에 있거나 사용자 지정 리소스 호출이다
    literal = {a for s in sids.values() for a in s["Action"] if "*" not in a}
    assert literal - in_snapshot == {"lambda:InvokeFunction"} | DOCUMENTED_KMS
    # 형식마다 생성·삭제 핸들러의 동작이 빠짐없이 들어 있다 (제외한 것 말고)
    for kind, detail in snapshot.items():
        for handler in ("create", "delete"):
            missing = [a for a in detail["handlers"].get(handler, []) if not _left_out(a) and not effective(a)]
            assert missing == [], (kind, handler)


# ───────────────────────────── 규칙 7: 크기 ─────────────────────────────

def test_stack__rule7_inline_policy_fits_the_iam_limit_with_a_24_character_env_name(template):
    sizes = {}
    for partition, region in (("aws", REGION), ("aws-us-gov", "us-gov-west-1"), ("aws-cn", "cn-northwest-1")):
        documents = inline_documents(template, ENV_24, partition, region)
        sizes[partition] = sum(len(json.dumps(d, separators=(",", ":"), ensure_ascii=False)) for d in documents)
    assert len(ENV_24) == 24 and len(REGION) == 14
    assert sizes["aws"] < IAM_INLINE_LIMIT, sizes
    assert sizes["aws"] <= IAM_INLINE_LIMIT - 300, f"여유가 300자보다 적다: {sizes}"
    assert max(sizes.values()) < IAM_INLINE_LIMIT, sizes
    assert len(template["Resources"][ROLE]["Properties"]["Policies"]) == 1


# ───────────────────────────── 로그 그룹 · 버킷 · 키 정책 (규칙 9) ─────────────────────────────

def test_stack__rule9_store_policy_is_attached_to_the_stack_operation_role_only(template):
    policy = template["Resources"][STORE]
    assert policy["Type"] == "AWS::IAM::ManagedPolicy"
    properties = policy["Properties"]
    assert properties["Roles"] == [{"Ref": ROLE}]
    assert not {"ManagedPolicyName", "Path", "Users", "Groups"} & set(properties)
    document = properties["PolicyDocument"]
    assert document["Version"] == "2012-10-17"
    assert [s["Sid"] for s in document["Statement"]] == list(STORE_SIDS)
    for statement in document["Statement"]:
        assert statement["Effect"] == "Allow" and "NotAction" not in statement and "NotResource" not in statement
        assert isinstance(statement["Action"], list) and len(set(statement["Action"])) == len(statement["Action"])
    # 인라인 정책에는 버킷·로그 그룹·키 동작이 목록 조회 말고는 없다
    inline = [s for d in inline_documents(template) for s in d["Statement"]]
    assert not [a for s in inline for a in s["Action"] if re.match(r"(?i)(s3|logs|kms):", a)
                and a not in NO_RESOURCE_LEVEL]
    comment = "\n".join(line for line in TEMPLATE.read_text(encoding="utf-8").splitlines() if line.lstrip().startswith("#"))
    assert STORE in comment and "한도" in comment


def test_stack__rule9_keys_are_created_with_the_tag_and_used_only_through_the_two_services(template, frozen):
    sids = {s["Sid"]: s for s in template["Resources"][STORE]["Properties"]["PolicyDocument"]["Statement"]}
    assert sids["AgentKeyCreate"]["Resource"] == "*"
    assert sids["AgentKeyCreate"]["Condition"] == {"StringEquals": {"aws:RequestTag/dbops:env": {"Ref": "EnvName"}}}
    for sid in ("AgentKeys", "AgentKeyDeletion", "AgentKeyUse"):
        assert sids[sid]["Resource"] == [{"Fn::Sub": KEY_SCOPE}], sid
    assert "Condition" not in sids["AgentKeys"]
    assert sids["AgentKeyDeletion"]["Condition"] == {"StringEquals": {"aws:ResourceTag/dbops:env": {"Ref": "EnvName"}}}
    assert [v["Fn::Sub"] for v in sids["AgentKeyUse"]["Condition"]["StringEquals"]["kms:ViaService"]] == list(KEY_SERVICES)
    crypto = {"kms:Encrypt", "kms:Decrypt", "kms:GenerateDataKey", "kms:GenerateDataKeyWithoutPlaintext",
              "kms:ReEncryptFrom", "kms:ReEncryptTo", "kms:CreateGrant", "kms:RevokeGrant"}
    assert set(sids["AgentKeyUse"]["Action"]) == crypto
    assert not crypto & {a for sid, s in sids.items() if sid != "AgentKeyUse" for a in s["Action"]}
    # 고정된 템플릿의 키마다: 태그 dbops:env=<EnvName> 을 붙이고, 회전을 켜고, 키 정책은 계정에 위임만 한다
    keys = [(key, logical, r) for key, document in frozen.items() for logical, r in document["Resources"].items()
            if r["Type"] == "AWS::KMS::Key"]
    assert [(key, logical) for key, logical, _ in keys] == [("bootstrap", "AgentSecretsKey"),
                                                            ("executor", "ApprovalTableKey"),
                                                            ("workflow", "JournalTableKey")]
    for _, logical, resource in keys:
        properties = resource["Properties"]
        assert {"Key": "dbops:env", "Value": {"Ref": "EnvName"}} in properties["Tags"], logical
        assert properties["EnableKeyRotation"] is True and properties["PendingWindowInDays"] == 7, logical
        statements_ = properties["KeyPolicy"]["Statement"]
        assert [s["Principal"] for s in statements_] == [ROOT], logical
        assert not [a for s in statements_ for a in s["Action"] if "*" in a], logical
        assert "kms:PutKeyPolicy" in statements_[0]["Action"]          # 키 정책 잠금 방지 검사를 통과한다
    for env in ENVS:
        key = arn("kms", "key/0a1b2c3d-0000-4000-8000-0123456789ab")
        for service in ("secretsmanager", "dynamodb"):
            via = {"kms:ViaService": f"{service}.{REGION}.amazonaws.com"}
            assert allows(template, "kms:CreateGrant", key, via, env=env) and allows(template, "kms:Encrypt", key, via, env=env)
        for service in ("s3", "lambda", "logs", "sns"):
            assert not allows(template, "kms:Decrypt", key, {"kms:ViaService": f"{service}.{REGION}.amazonaws.com"},
                              env=env), service
        assert not allows(template, "kms:EnableKeyRotation", arn("kms", "key/x", account="000000000000"), env=env)
        assert not allows(template, "kms:PutKeyPolicy", arn("kms", "key/x", region="us-east-1"), env=env)


def test_stack__rule9_store_policy_fits_the_managed_policy_limit_with_a_24_character_env_name(template):
    sizes = {}
    for partition, region in (("aws", REGION), ("aws-us-gov", "us-gov-west-1"), ("aws-cn", "cn-northwest-1")):
        text = json.dumps(store_document(template, ENV_24, partition, region), separators=(",", ":"), ensure_ascii=False)
        assert "${" not in text and "Fn::" not in text, text[:200]
        sizes[partition] = len(text)
    assert max(sizes.values()) <= MANAGED_POLICY_LIMIT - 300, sizes


# ───────────────────────────── 서비스 조사 도구 스택용 정책 (규칙 8) ─────────────────────────────
# 배포 마법사의 "서비스 조사" 를 켰을 때만 만드는 <ENV>-appsignals-mcp 스택에 필요한 권한. 인라인 정책이 IAM 한도에
# 가까워서 같은 역할에 붙는 별도 정책(AWS::IAM::ManagedPolicy)에 둔다.

POLICY = "ServiceInvestigationPolicy"
MANAGED_POLICY_LIMIT = 6144              # 관리형 정책 문서 하나의 한도 (공백 제외)
TOOL_TEMPLATE = REPO / "ai-agent" / "appsignals-mcp" / "template.yaml"
TOOL_ROLE_SCOPE = "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/${EnvName}-appsignals-mcp-*Role-*"
TOOL_LOG_SCOPE = ("arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:"
                  "/aws/bedrock-agentcore/runtimes/${RuntimeName}-*")
TOOL_RUNTIME_NAME = {"RuntimeName": {"Fn::Join": ["_", {"Fn::Split": ["-", {"Fn::Sub": "${EnvName}_appsignals_mcp"}]}]}}
EXTRA_SIDS = ("AppSignalsRole", "AppSignalsPassRole", "AppSignalsLogGroup")
RUNTIME_SUFFIX = "a1B2c3D4e5"            # AgentCore 가 런타임 이름 뒤에 붙이는 접미사 (런타임 ID = <이름>-<접미사>)


def runtime_name(env: str) -> str:
    """도구 템플릿과 정책이 같은 식으로 만드는 런타임 이름: EnvName 의 '-' 를 '_' 로 바꾸고 _appsignals_mcp 를 붙인다."""
    return "_".join(f"{env}_appsignals_mcp".split("-"))


def render_extra(value, values: dict):
    """render() 에 더해, 이 정책이 쓰는 두 요소짜리 Fn::Sub(문자열 + 이름 표)와 Fn::Join · Fn::Split 을 푼다."""
    if isinstance(value, dict) and set(value) == {"Fn::Sub"} and isinstance(value["Fn::Sub"], list):
        text, names = value["Fn::Sub"]
        return render({"Fn::Sub": text}, {**values, **{k: render_extra(v, values) for k, v in names.items()}})
    if isinstance(value, dict) and set(value) == {"Fn::Join"}:
        separator, parts = value["Fn::Join"]
        return separator.join(render_extra(parts, values))
    if isinstance(value, dict) and set(value) == {"Fn::Split"}:
        separator, text = value["Fn::Split"]
        return render_extra(text, values).split(separator)
    if isinstance(value, dict):
        if set(value) == {"Fn::Sub"} or set(value) == {"Ref"}:
            return render(value, values)
        return {key: render_extra(item, values) for key, item in value.items()}
    if isinstance(value, list):
        return [render_extra(item, values) for item in value]
    return value


def extra_document(template: dict, env: str = ENV, partition: str = "aws", region: str = REGION) -> dict:
    values = {"AWS::Partition": partition, "AWS::Region": region, "AWS::AccountId": ACCOUNT, "EnvName": env}
    return render_extra(template["Resources"][POLICY]["Properties"]["PolicyDocument"], values)


def extra_statements(template: dict, env: str = ENV) -> list:
    return extra_document(template, env)["Statement"]


def allows_extra(template: dict, action: str, target: str, context: dict | None = None, env: str = ENV) -> bool:
    return any(s["Effect"] == "Allow" and names_action(s, action) and covers_resource(s, target)
               and condition_holds(s, context or {}) for s in extra_statements(template, env))


def runtime_log_group(env: str, suffix: str = RUNTIME_SUFFIX) -> str:
    return f"/aws/bedrock-agentcore/runtimes/{runtime_name(env)}-{suffix}-DEFAULT"


@pytest.fixture(scope="module")
def tool() -> dict:
    """서비스 조사 도구 스택의 템플릿 (ai-agent/appsignals-mcp/template.yaml)."""
    return load(TOOL_TEMPLATE)


def test_stack__rule8_extra_policy_is_attached_to_the_stack_operation_role_only(template):
    policy = template["Resources"][POLICY]
    assert policy["Type"] == "AWS::IAM::ManagedPolicy"
    properties = policy["Properties"]
    assert properties["Roles"] == [{"Ref": ROLE}]
    assert not {"ManagedPolicyName", "Path", "Users", "Groups"} & set(properties)      # 이름을 정하지 않는다: CAPABILITY_IAM 으로 충분
    document = properties["PolicyDocument"]
    assert document["Version"] == "2012-10-17"
    assert [s["Sid"] for s in document["Statement"]] == list(EXTRA_SIDS)
    for statement in document["Statement"]:
        assert statement["Effect"] == "Allow" and "NotAction" not in statement and "NotResource" not in statement
        assert isinstance(statement["Action"], list) and len(set(statement["Action"])) == len(statement["Action"])
        assert isinstance(statement["Resource"], list) and len(statement["Resource"]) == 1
    # 역할의 인라인 정책과 Sid 가 겹치지 않는다 (가드 규칙이 Sid 로 문장을 고른다)
    assert not set(EXTRA_SIDS) & set(by_sid(template))
    # 주석이 이 정책이 왜 따로 있는지 말한다
    comment = "\n".join(line for line in TEMPLATE.read_text(encoding="utf-8").splitlines() if line.lstrip().startswith("#"))
    assert "ServiceInvestigationPolicy" in comment and "appsignals-mcp" in comment and "한도" in comment


def test_stack__rule8_extra_policy_holds_exactly_the_role_and_log_group_permissions(template):
    sids = {s["Sid"]: s for s in template["Resources"][POLICY]["Properties"]["PolicyDocument"]["Statement"]}
    inline = by_sid(template)
    # 역할: 인라인 정책의 Roles 문장과 같은 동작 (그 스택의 역할 하나로 좁힌다). 관리형 정책을 붙이는 동작은 없다
    raw_inline = _statement(template, "Roles")
    assert sids["AppSignalsRole"]["Action"] == raw_inline["Action"]
    assert sids["AppSignalsRole"]["Resource"] == [{"Fn::Sub": TOOL_ROLE_SCOPE}] == sids["AppSignalsPassRole"]["Resource"]
    assert "Condition" not in sids["AppSignalsRole"]
    # 역할 넘기기: bedrock-agentcore 에 넘길 때만 (런타임의 실행 역할)
    assert sids["AppSignalsPassRole"]["Action"] == ["iam:PassRole"]
    assert sids["AppSignalsPassRole"]["Condition"] == {"StringEquals": {"iam:PassedToService": ["bedrock-agentcore.amazonaws.com"]}}
    assert "bedrock-agentcore.amazonaws.com" in PASSED_TO_SERVICES
    # 로그 그룹: 런타임 로그 그룹 하나. 동작은 다섯 스택의 로그 그룹 문장과 같은 목록이다 (와일드카드 없음)
    assert sids["AppSignalsLogGroup"]["Action"] == _stored(template, "LogGroups")["Action"]
    assert sids["AppSignalsLogGroup"]["Resource"] == [{"Fn::Sub": [TOOL_LOG_SCOPE, TOOL_RUNTIME_NAME]}]
    wild = {(sid, action) for sid, s in sids.items() for action in s["Action"] if "*" in action or "?" in action}
    assert wild == set()
    for statement in sids.values():
        assert not [action for action in OMITTED if names_action(statement, action)]
        assert not [a for a in statement["Action"] if re.match(r"(?i)(sts|lambda|s3|secretsmanager|dynamodb|states|kms|ec2):", a)]
    assert not [a for a in sids["AppSignalsRole"]["Action"] if re.fullmatch(r"(?i)iam:(attach|detach)rolepolicy", a)]
    # 런타임·Gateway 대상 동작과 Gateway 역할의 인라인 정책은 인라인 정책이 이미 허용한다: 여기에 다시 적지 않는다
    assert not [a for s in sids.values() for a in s["Action"] if a.startswith("bedrock-agentcore:")]
    assert "bedrock-agentcore:CreateAgentRuntime" in inline["Unscoped"]["Action"]


def test_stack__rule8_extra_policy_fits_the_managed_policy_limit_with_a_24_character_env_name(template):
    sizes = {}
    for partition, region in (("aws", REGION), ("aws-us-gov", "us-gov-west-1"), ("aws-cn", "cn-northwest-1")):
        document = extra_document(template, ENV_24, partition, region)
        text = json.dumps(document, separators=(",", ":"), ensure_ascii=False)
        assert "${" not in text and "Fn::" not in text, text[:200]            # 모두 풀렸다
        sizes[partition] = len(text)
    assert max(sizes.values()) <= MANAGED_POLICY_LIMIT, sizes
    assert max(sizes.values()) < 1500, sizes                                  # 한도의 4분의 1 도 쓰지 않는다
    assert len(runtime_name(ENV_24)) == len(ENV_24) + len("_appsignals_mcp") <= 48      # 런타임 이름 한도 (48자)
    assert len(TEMPLATE.read_bytes()) < 51200                                 # 정책을 더해도 TemplateBody 로 보낼 수 있다


def test_stack__rule8_extra_policy_covers_what_the_tool_template_creates(template, tool, frozen):
    """도구 템플릿이 만드는 것마다 스택 작업 역할에 필요한 권한이 있다 (이 정책 또는 인라인 정책)."""
    kinds = sorted(resource["Type"] for resource in tool["Resources"].values())
    assert kinds == ["AWS::BedrockAgentCore::GatewayTarget", "AWS::BedrockAgentCore::Runtime", "AWS::IAM::Role",
                     "AWS::IAM::RolePolicy", "AWS::Logs::LogGroup"]              # 종류가 늘면 권한도 다시 본다
    roles = [logical for logical, r in tool["Resources"].items() if r["Type"] == "AWS::IAM::Role"]
    assert roles == ["McpRole"] and "RoleName" not in tool["Resources"]["McpRole"]["Properties"]
    assert tool["Resources"]["McpRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] == {
        "Service": "bedrock-agentcore.amazonaws.com"}
    assert "ManagedPolicyArns" not in tool["Resources"]["McpRole"]["Properties"]      # 붙이는 관리형 정책이 없다
    for env in ENVS:
        stack = contract.stack_name(env, contract.APPSIGNALS_KEY)
        # (1) 런타임의 실행 역할: 이름은 CloudFormation 이 <스택>-McpRole-<접미사> 로 짓는다
        name = f"{stack}-McpRole-{SUFFIX}"
        assert len(name) <= 64
        for action in REQUIRED["AWS::IAM::Role"]:
            assert allows_extra(template, action, role_arn(name), env=env), (env, action)
        assert allows_extra(template, "iam:PassRole", role_arn(name), {"iam:PassedToService": "bedrock-agentcore.amazonaws.com"},
                            env=env)
        for service in (None, "lambda.amazonaws.com", "ec2.amazonaws.com", "states.amazonaws.com"):
            context = {"iam:PassedToService": service} if service else {}
            assert not allows_extra(template, "iam:PassRole", role_arn(name), context, env=env), service
        assert not allows_extra(template, "iam:AttachRolePolicy", role_arn(name),
                                {"iam:PolicyARN": "arn:aws:iam::aws:policy/AdministratorAccess"}, env=env)
        # (2) 런타임 로그 그룹: /aws/bedrock-agentcore/runtimes/<런타임 ID>-DEFAULT
        runtime = render_extra(tool["Resources"]["McpRuntime"]["Properties"]["AgentRuntimeName"], {"EnvName": env})
        assert runtime == runtime_name(env) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", "r" + runtime)
        group = render(tool["Resources"]["McpLogGroup"]["Properties"]["LogGroupName"],
                       {"McpRuntime.AgentRuntimeId": f"{runtime}-{RUNTIME_SUFFIX}"})
        assert group == runtime_log_group(env)
        for target in log_group_arns(group):
            for action in REQUIRED["AWS::Logs::LogGroup"]:
                assert allows_extra(template, action, target, env=env), (env, action, target)
        # (3) Gateway 역할에 붙이는 인라인 정책(AWS::IAM::RolePolicy): 인라인 정책의 Roles 문장이 gateway 스택의 역할을 덮는다
        gateway_roles = [n for key, _, kind, n in physical(frozen, env) if key == "gateway" and kind == "AWS::IAM::Role"]
        assert gateway_roles
        for gateway_role in gateway_roles:
            for action in ("iam:PutRolePolicy", "iam:GetRolePolicy", "iam:DeleteRolePolicy"):
                assert allows(template, action, role_arn(gateway_role), env=env), (env, action)
        # (4) 런타임과 Gateway 대상: ID 를 서비스가 정하므로 인라인 정책의 Unscoped 문장에 있다
        for action in ("bedrock-agentcore:CreateAgentRuntime", "bedrock-agentcore:GetAgentRuntime",
                       "bedrock-agentcore:UpdateAgentRuntime", "bedrock-agentcore:DeleteAgentRuntime",
                       "bedrock-agentcore:CreateGatewayTarget", "bedrock-agentcore:GetGatewayTarget",
                       "bedrock-agentcore:UpdateGatewayTarget", "bedrock-agentcore:DeleteGatewayTarget",
                       "bedrock-agentcore:SynchronizeGatewayTargets", "bedrock-agentcore:TagResource"):
            assert allows(template, action, arn("bedrock-agentcore", "runtime/x"), env=env), action
        # (5) 런타임 패키지는 bootstrap 스택의 아티팩트 버킷에 있다 (appsignals-mcp/code/…)
        bucket = f"{contract.stack_name(env, 'bootstrap')}-artifactsbucket-{SUFFIX}".lower()
        assert allows(template, "s3:GetObject", f"arn:aws:s3:::{bucket}/appsignals-mcp/code/appsignals-mcp-0a1b2c3d4e5f.zip", env=env)
    # 도구 템플릿의 실행 역할이 쓰는 로그 그룹 범위와 같은 식이다 (두 곳이 같은 이름을 가리킨다)
    own = tool["Resources"]["McpRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"][-1]["Resource"][0]
    assert own["Fn::Sub"][1] == TOOL_RUNTIME_NAME
    assert own["Fn::Sub"][0].endswith(":log-group:/aws/bedrock-agentcore/runtimes/${RuntimeName}-*")


def test_stack__rule8_extra_policy_reaches_nothing_else(template, frozen):
    for env in ENVS:
        listed = extra_statements(template, env)
        assert all(s["Resource"] != "*" and "*" not in s["Resource"] for s in listed)
        covered = lambda target: [s["Sid"] for s in listed if covers_resource(s, target)]      # noqa: E731
        # 콘솔 자신의 역할·함수·로그 그룹
        for shape in CONSOLE_NAMES:
            name = shape.format(env=env)
            for target in (role_arn(name), role_arn(name + "-" + SUFFIX), function_arn(name),
                           *log_group_arns("/aws/lambda/" + name)):
                assert covered(target) == [], target
        # 다섯 스택의 역할과 로그 그룹 (그것들은 인라인 정책의 몫이다), 다른 환경의 도구 스택, 이름이 비슷한 것
        others = [n for _, _, kind, n in physical(frozen, env) if kind == "AWS::IAM::Role"]
        others += [f"other-{env}-appsignals-mcp-McpRole-{SUFFIX}", f"{env}-2-appsignals-mcp-McpRole-{SUFFIX}",
                   f"{env}-appsignals-mcp", f"{env}-appsignals-mcp-McpRole", f"{env}-appsignals-McpRole-{SUFFIX}",
                   f"{env}-appsignals-mcp-console-web", f"{env}-console-AdminBootstrapRole-{SUFFIX}"]
        for name in others:
            assert covered(role_arn(name)) == [], name
        groups = [n for _, _, kind, n in physical(frozen, env) if kind == "AWS::Logs::LogGroup"]
        groups += [f"/aws/bedrock-agentcore/runtimes/{runtime_name(env)}",                    # 접미사가 없는 이름
                   f"/aws/bedrock-agentcore/runtimes/{runtime_name(env)}x-{RUNTIME_SUFFIX}-DEFAULT",
                   f"/aws/bedrock-agentcore/runtimes/other_{runtime_name(env)}-{RUNTIME_SUFFIX}-DEFAULT",
                   f"/aws/bedrock-agentcore/runtimes/{'_'.join(env.split('-'))}_harness-{RUNTIME_SUFFIX}-DEFAULT",
                   f"/aws/bedrock-agentcore/gateways/{env}-gateway", f"/aws/lambda/{env}-appsignals-mcp",
                   "/aws/bedrock-agentcore/runtimes/anything-DEFAULT"]
        for name in groups:
            for target in log_group_arns(name):
                assert covered(target) == [], target
        # 다른 계정·리전의 같은 이름
        name = f"{contract.stack_name(env, contract.APPSIGNALS_KEY)}-McpRole-{SUFFIX}"
        assert covered(arn("iam", "role/" + name, region="", account="000000000000")) == []
        assert covered(arn("logs", "log-group:" + runtime_log_group(env), region="us-east-1")) == []
    # 이 정책으로는 다섯 스택의 리소스를 만들 수 없고, 인라인 정책으로는 도구 스택의 역할을 만들 수 없다 (서로 겹치지 않는다)
    tool_role = role_arn(f"{ENV}-appsignals-mcp-McpRole-{SUFFIX}")
    assert not allows(template, "iam:CreateRole", tool_role) and not allows(
        template, "iam:PassRole", tool_role, {"iam:PassedToService": "bedrock-agentcore.amazonaws.com"})
    assert not [target for target in log_group_arns(runtime_log_group(ENV)) if allows(template, "logs:CreateLogGroup", target)]
    assert not allows_extra(template, "lambda:CreateFunction", function_arn(f"{ENV}-diag"))
    assert not allows_extra(template, "secretsmanager:" + SECRET_VALUE, "*")


# ───────────────────────────── 가드 규칙 (cfn-guard 와 같은 내용을 파이썬으로도) ─────────────────────────────

def violations(document: dict) -> list:
    """deployer-stack.guard 가 지키는 불변식을 파이썬으로 본 것. 비어 있어야 통과."""
    found = []
    resources = document.get("Resources", {})
    roles = [name for name, r in resources.items() if r.get("Type") == "AWS::IAM::Role"]
    attached = [name for name, r in resources.items() if r.get("Type") == "AWS::IAM::ManagedPolicy"]
    # 리소스는 스택 작업 역할 하나와 그 역할에 붙는 정책 둘뿐이다
    if roles != [ROLE] or sorted(attached) != sorted([STORE, POLICY]) or len(resources) != 3:
        found.append("exactly one role and its two policies")
        if ROLE not in resources:
            return found
    found += _extra_violations(document)
    found += _store_violations(document)
    properties = resources[ROLE]["Properties"]
    for trust in properties["AssumeRolePolicyDocument"]["Statement"]:
        if trust.get("Principal") != {"Service": "cloudformation.amazonaws.com"} or "NotPrincipal" in trust \
                or trust.get("Effect") != "Allow" or trust.get("Action") != "sts:AssumeRole":
            found.append("principal")
    if "ManagedPolicyArns" in properties:
        found.append("managed policy")
    if "RoleName" in properties or "PermissionsBoundary" in properties:
        found.append("named role")
    if {"Key": contract.TAG_JOB_TOKEN, "Value": {"Ref": contract.PARAM_JOB_TOKEN}} not in properties.get("Tags", []):
        found.append("job token tag")
    listed = [s for policy in properties.get("Policies", []) for s in policy["PolicyDocument"]["Statement"]]
    omitted = (r"secretsmanager:.*secretvalue", r"dynamodb:(.*item|query|scan|.*partiql.*|.*transact.*)",
               r"states:(start.*execution|stopexecution|redriveexecution|sendtask.*)",
               r"bedrock-agentcore:(getworkloadaccesstoken.*|getresourceoauth2token|getresourceapikey)",
               r"iam:.*permissionsboundary")
    conditional = {"PassRoles": (r"iam:passrole", ("StringEquals", "iam:PassedToService")),
                   "RoleManagedPolicies": (r"iam:(attach|detach)rolepolicy", ("ArnEquals", "iam:PolicyARN")),
                   "AgentCoreServiceLinkedRoles": (r"iam:createservicelinkedrole", ("StringLike", "iam:AWSServiceName"))}
    pinned = {"PassRoles": lambda v: v in PASSED_TO_SERVICES,
              "RoleManagedPolicies": lambda v: isinstance(v, dict) and v.get("Fn::Sub") in ATTACHABLE_POLICIES,
              "AgentCoreServiceLinkedRoles": lambda v: isinstance(v, str) and v.endswith("bedrock-agentcore.amazonaws.com")}
    for statement in listed:
        sid = statement.get("Sid")
        actions = as_list(statement.get("Action", []))
        if statement.get("Effect") != "Allow" or "NotAction" in statement or "NotResource" in statement:
            found.append("statement form")
        if sid not in INLINE_SIDS:
            found.append("unknown statement")          # Sid 가 없으면 Sid 로 문장을 고르는 규칙을 비켜 간다
        if sid == "Unscoped" and [a for a in actions if re.match(r"(?i)(sts:|iam:(?!list))", a)]:
            found.append("iam on star")
        if sid == "Unscoped" and [a for a in actions if re.match(r"(?i)ec2:(?!describe)", a)]:
            found.append("security group write on star")
        if [a for a in actions if re.match(r"(?i)(s3|logs|kms):", a)
                and (a not in NO_RESOURCE_LEVEL or a in CONDITIONAL_STAR)]:
            found.append("storage or key action inline")       # 버킷·로그 그룹·키 동작은 StorageAndKeysPolicy 에만
        if sid in pinned:
            operator, key = conditional[sid][1]
            values = as_list((statement.get("Condition") or {}).get(operator, {}).get(key, []))
            if not all(pinned[sid](value) for value in values):
                found.append("condition value")
        if "*" in actions:
            found.append("action star")
        if [a for a in actions if re.match(r"(?i)iam:.*\*", a)]:
            found.append("iam wildcard")
        for action in actions:
            if "*" in action and (action, sid) not in WILDCARD_ACTIONS.items():
                found.append("wildcard action")
            if any(re.fullmatch("(?i)" + rx, action) for rx in omitted):
                found.append("omitted action")
            if re.match(r"(?i)lambda:invoke", action) and sid != "InvokeDbBootstrap":
                found.append("invoke")
            for owner, (rx, _) in conditional.items():
                if re.fullmatch("(?i)" + rx, action) and sid != owner:
                    found.append("unconditional iam action")
        if sid in conditional:
            operator, key = conditional[sid][1]
            if key not in (statement.get("Condition") or {}).get(operator, {}):
                found.append("missing condition")
        resource = statement.get("Resource")
        if sid == "Unscoped":
            if resource != "*":
                found.append("unscoped resource")
        else:
            subs = [r.get("Fn::Sub") if isinstance(r, dict) else None for r in as_list(resource)]
            if not subs or any(not isinstance(p, str) or not re.match(r"arn:\$\{AWS::Partition\}:[a-z0-9-]+:", p)
                               or re.search(r"\$\{EnvName\}-\*", p) for p in subs):
                found.append("scoped resource")
            if sid == "AgentCoreServiceLinkedRoles":
                if subs != [SERVICE_LINKED_ROLES]:
                    found.append("service linked role scope")
            elif sid == "VpcEndpoints":
                if not set(subs) <= set(VPCE_SCOPE) or "Condition" in statement:
                    found.append("vpc endpoint scope")
                if [a for a in actions if a not in VPCE_ACTIONS]:
                    found.append("vpc endpoint action")
            elif sid == "VpcEndpointTags":
                if subs != [VPCE_SCOPE[0]] or "Condition" in statement:
                    found.append("vpc endpoint scope")
                if [a for a in actions if a not in ("ec2:CreateTags", "ec2:DeleteTags")]:
                    found.append("vpc endpoint action")
            elif sid == "SecurityGroups":
                if not set(subs) <= set(SG_SCOPE) or "Condition" in statement:
                    found.append("security group scope")
                if [a for a in actions if not re.fullmatch(
                        r"ec2:(Create|Delete)SecurityGroup|ec2:(Authorize|Revoke)SecurityGroup(Egress|Ingress)|"
                        r"ec2:UpdateSecurityGroupRuleDescriptions(Egress|Ingress)|ec2:(Create|Delete)Tags", a)]:
                    found.append("security group action")
            elif any(isinstance(p, str) and not re.search(r"\$\{EnvName\}[-/]", p) for p in subs):
                found.append("environment scope")
        if sid == "InvokeDbBootstrap" and (actions != ["lambda:InvokeFunction"] or as_list(resource) != [{
                "Fn::Sub": "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:${EnvName}-db-bootstrap"}]):
            found.append("invoke")
    if document.get("Conditions", {}).get("PublishExports") != {"Fn::Equals": [{"Ref": "PublishInfraExports"}, "true"]}:
        found.append("condition")
    for condition, parameter in ENDPOINT_CONDITIONS.items():
        if document.get("Conditions", {}).get(condition) != _endpoint_condition(parameter):
            found.append("endpoint condition")
    for name, output in document.get("Outputs", {}).items():
        if "Export" in output and output.get("Condition") != ENDPOINT_OUTPUTS.get(name, "PublishExports"):
            found.append("unconditional export")
        if "Export" in output:
            exported = (output["Export"] or {}).get("Name")
            exported = exported.get("Fn::Sub") if isinstance(exported, dict) else exported
            if not isinstance(exported, str) or not re.fullmatch(r"\$\{InfraPrefix\}-[A-Za-z-]+", exported):
                found.append("export name")            # <ENV>-… 이름(AI 스택이 내보내는 것)을 가로채지 않는다
    role_output = document.get("Outputs", {}).get(contract.OUT_ROLE_ARN, {})
    if "Export" in role_output or "Condition" in role_output:
        found.append("role output")
    return sorted(set(found))


INLINE_SIDS = (set(SCOPED) - set(STORE_SIDS)) | {"Unscoped"}


def _store_violations(document: dict) -> list:
    """deployer-stack.guard 의 storage_and_keys_policy_is_scoped 규칙을 파이썬으로 본 것."""
    found = []
    resource = document.get("Resources", {}).get(STORE)
    if not isinstance(resource, dict) or resource.get("Type") != "AWS::IAM::ManagedPolicy":
        return ["store policy missing"]
    properties = resource.get("Properties") or {}
    if {"ManagedPolicyName", "Path", "Users", "Groups"} & set(properties) or properties.get("Roles") != [{"Ref": ROLE}]:
        found.append("store policy attachment")
    crypto = r"(?i)kms:(encrypt|decrypt|generatedatakey.*|reencrypt.*|creategrant|revokegrant|retiregrant)"
    deletion = r"(?i)kms:(schedulekeydeletion|disablekey|disablekeyrotation|untagresource)"
    for statement in (properties.get("PolicyDocument") or {}).get("Statement") or []:
        sid = statement.get("Sid")
        actions = as_list(statement.get("Action", []))
        resources = as_list(statement.get("Resource", []))
        condition = statement.get("Condition") or {}
        if statement.get("Effect") != "Allow" or "NotAction" in statement or "NotResource" in statement:
            found.append("store statement form")
        if sid not in STORE_SIDS:
            found.append("store unknown statement")
        if [a for a in actions if "*" in a]:
            found.append("store wildcard action")
        if [a for a in actions if re.match(r"(?i)(iam|sts|lambda|secretsmanager|dynamodb|states|ec2|bedrock)", a)]:
            found.append("store foreign action")
        if [a for a in actions if re.match(r"(?i)logs:", a)] and sid != "LogGroups":
            found.append("store log action")
        if [a for a in actions if re.match(r"(?i)s3:", a)] and sid != "ArtifactsBucket":
            found.append("store bucket action")
        if sid == "LogGroups" and any(not isinstance(r, dict) or not re.fullmatch(
                r"arn:\$\{AWS::Partition\}:logs:\$\{AWS::Region\}:\$\{AWS::AccountId\}:log-group:"
                r"/aws/(lambda|vendedlogs/states)/\$\{EnvName\}-[a-z-]+(:\*)?", str(r.get("Fn::Sub"))) for r in resources):
            found.append("log group scope")
        if sid == "ArtifactsBucket" and resources != [{"Fn::Sub": "arn:${AWS::Partition}:s3:::${EnvName}-bootstrap-*"}]:
            found.append("bucket scope")
        if [a for a in actions if re.fullmatch(r"(?i)kms:createkey", a)] and sid != "AgentKeyCreate":
            found.append("create key elsewhere")
        if sid == "AgentKeyCreate":
            if actions != ["kms:CreateKey"] or statement.get("Resource") != "*" or condition != {
                    "StringEquals": {"aws:RequestTag/dbops:env": {"Ref": "EnvName"}}}:
                found.append("create key condition")
        elif "*" in resources:
            found.append("store star resource")
        if sid in ("AgentKeys", "AgentKeyDeletion", "AgentKeyUse"):
            if resources != [{"Fn::Sub": KEY_SCOPE}] or [a for a in actions if not re.fullmatch(r"kms:[A-Za-z]+", a)]:
                found.append("key scope")
        if sid == "AgentKeys" and (condition or set(actions) - {
                "kms:DescribeKey", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus", "kms:ListResourceTags",
                "kms:PutKeyPolicy", "kms:EnableKeyRotation", "kms:EnableKey", "kms:UpdateKeyDescription",
                "kms:TagResource"}):
            found.append("key management")
        if [a for a in actions if re.fullmatch(deletion, a)] and sid != "AgentKeyDeletion":
            found.append("key deletion elsewhere")
        if sid == "AgentKeyDeletion" and condition != {"StringEquals": {"aws:ResourceTag/dbops:env": {"Ref": "EnvName"}}}:
            found.append("key deletion condition")
        if [a for a in actions if re.fullmatch(crypto, a)] and sid != "AgentKeyUse":
            found.append("key use elsewhere")
        if sid == "AgentKeyUse":
            services = (condition.get("StringEquals") or {}).get("kms:ViaService")
            if set(condition) != {"StringEquals"} or not services or any(
                    not isinstance(v, dict) or v.get("Fn::Sub") not in KEY_SERVICES for v in as_list(services)):
                found.append("key use condition")
        if [a for a in actions if re.fullmatch(r"(?i)secretsmanager:.*secretvalue|dynamodb:.*", a)]:
            found.append("store omitted action")
    return found


def _extra_violations(document: dict) -> list:
    """deployer-stack.guard 의 service_investigation_policy_is_scoped 규칙을 파이썬으로 본 것."""
    found = []
    resource = document.get("Resources", {}).get(POLICY)
    if not isinstance(resource, dict) or resource.get("Type") != "AWS::IAM::ManagedPolicy":
        return ["extra policy missing"]
    properties = resource.get("Properties") or {}
    if {"ManagedPolicyName", "Path", "Users", "Groups"} & set(properties) or properties.get("Roles") != [{"Ref": ROLE}]:
        found.append("extra policy attachment")
    banned = (r"iam:.*\*", r"iam:.*permissionsboundary", r"iam:(attach|detach)rolepolicy", r"iam:createservicelinkedrole",
              r"(sts|lambda|s3|secretsmanager|dynamodb|states|kms):.*")
    for statement in (properties.get("PolicyDocument") or {}).get("Statement") or []:
        sid = statement.get("Sid")
        actions = as_list(statement.get("Action", []))
        resources = as_list(statement.get("Resource", []))
        if statement.get("Effect") != "Allow" or "NotAction" in statement or "NotResource" in statement:
            found.append("extra statement form")
        if sid not in EXTRA_SIDS:
            found.append("extra unknown statement")
        if "*" in actions or any(re.fullmatch("(?i)" + rx, a) for a in actions for rx in banned):
            found.append("extra action")
        if sid != "AppSignalsLogGroup":
            if not actions or any(not re.fullmatch(r"(?i)iam:[a-z]+", a) for a in actions):
                found.append("extra iam action")
            if resources != [{"Fn::Sub": TOOL_ROLE_SCOPE}]:
                found.append("extra role scope")
        if sid != "AppSignalsPassRole" and any(re.fullmatch(r"(?i)iam:passrole", a) for a in actions):
            found.append("extra unconditional pass role")
        if sid == "AppSignalsPassRole":
            services = ((statement.get("Condition") or {}).get("StringEquals") or {}).get("iam:PassedToService")
            if actions != ["iam:PassRole"] or not services or any(
                    value != "bedrock-agentcore.amazonaws.com" for value in as_list(services)):
                found.append("extra pass role condition")
        if sid == "AppSignalsLogGroup":
            if not actions or any(not re.fullmatch(r"logs:[A-Za-z]+", a) for a in actions):
                found.append("extra log action")
            for item in resources or [None]:
                sub = item.get("Fn::Sub") if isinstance(item, dict) else None
                if not isinstance(sub, list) or len(sub) != 2 or sub[0] != TOOL_LOG_SCOPE or sub[1] != TOOL_RUNTIME_NAME:
                    found.append("extra log group scope")
    return found


def _statement(document: dict, sid: str) -> dict:
    listed = document["Resources"][ROLE]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    return next(s for s in listed if s["Sid"] == sid)


def _stored(document: dict, sid: str) -> dict:
    """로그 그룹·버킷·키 정책(StorageAndKeysPolicy)의 문장 하나."""
    listed = document["Resources"][STORE]["Properties"]["PolicyDocument"]["Statement"]
    return next(s for s in listed if s["Sid"] == sid)


def _store_add(sid, action):
    return lambda document: _stored(document, sid)["Action"].append(action)


def _store_set(sid, key, value):
    return lambda document: _stored(document, sid).__setitem__(key, value)


def _store_append(statement):
    return lambda document: document["Resources"][STORE]["Properties"]["PolicyDocument"]["Statement"].append(
        copy.deepcopy(statement))


def _extra(document: dict, sid: str) -> dict:
    """서비스 조사 도구 스택용 정책(ServiceInvestigationPolicy)의 문장 하나."""
    listed = document["Resources"][POLICY]["Properties"]["PolicyDocument"]["Statement"]
    return next(s for s in listed if s["Sid"] == sid)


def _extra_add(sid, action):
    return lambda document: _extra(document, sid)["Action"].append(action)


def _extra_set(sid, key, value):
    return lambda document: _extra(document, sid).__setitem__(key, value)


def _extra_property(key, value):
    return lambda document: document["Resources"][POLICY]["Properties"].__setitem__(key, value)


def _extra_append(statement):
    return lambda document: document["Resources"][POLICY]["Properties"]["PolicyDocument"]["Statement"].append(
        copy.deepcopy(statement))


def _log_scope(text=TOOL_LOG_SCOPE, names=None):
    return [{"Fn::Sub": [text, copy.deepcopy(TOOL_RUNTIME_NAME if names is None else names)]}]


def _edit(change):
    def apply(document: dict) -> dict:
        changed = copy.deepcopy(document)
        change(changed)
        return changed
    return apply


def _second_role(document):
    document["Resources"]["Another"] = copy.deepcopy(document["Resources"][ROLE])


def _trust(principal):
    def change(document):
        document["Resources"][ROLE]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] = principal
    return change


def _add_action(sid, action):
    return lambda document: _statement(document, sid)["Action"].append(action)


def _set(sid, key, value):
    return lambda document: _statement(document, sid).__setitem__(key, value)


def _drop(sid, key):
    return lambda document: _statement(document, sid).pop(key)


def _append(statement):
    return lambda document: document["Resources"][ROLE]["Properties"]["Policies"][0]["PolicyDocument"][
        "Statement"].append(copy.deepcopy(statement))


ROOT = {"AWS": {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:root"}}
TAMPERED = {
    "second role": _second_role,
    "another resource": lambda d: d["Resources"].__setitem__("Topic", {"Type": "AWS::SNS::Topic"}),
    "account principal": _trust(ROOT),
    "two services": _trust({"Service": ["cloudformation.amazonaws.com", "lambda.amazonaws.com"]}),
    "ec2 principal": _trust({"Service": "ec2.amazonaws.com"}),
    "managed policy": lambda d: d["Resources"][ROLE]["Properties"].__setitem__(
        "ManagedPolicyArns", [{"Fn::Sub": "arn:${AWS::Partition}:iam::aws:policy/AdministratorAccess"}]),
    "role name": lambda d: d["Resources"][ROLE]["Properties"].__setitem__("RoleName", {"Fn::Sub": "${EnvName}-ops"}),
    "token tag removed": lambda d: d["Resources"][ROLE]["Properties"].pop("Tags"),
    "not action": lambda d: (_statement(d, "Tables").pop("Action"),
                             _statement(d, "Tables").__setitem__("NotAction", ["dynamodb:GetItem"])),
    "deny statement": _set("Tables", "Effect", "Deny"),
    "action star": _add_action("Unscoped", "*"),
    "iam star": _add_action("Roles", "iam:*"),
    "iam prefix wildcard": _add_action("Roles", "iam:Put*"),
    "s3 star on everything": _add_action("Unscoped", "s3:*"),
    "logs star on everything": _add_action("Unscoped", "logs:*"),
    "lambda wildcard": _add_action("Functions", "lambda:*"),
    "secret value": _add_action("Secrets", "secretsmanager:" + SECRET_VALUE),
    "secret value lower case": _add_action("Secrets", ("secretsmanager:" + SECRET_VALUE).lower()),
    "item read": _add_action("Tables", "dynamodb:GetItem"),
    "table scan": _add_action("Tables", "dynamodb:Scan"),
    "start execution": _add_action("StateMachine", "states:StartExecution"),
    "task token": _add_action("Unscoped", "states:SendTaskSuccess"),
    "workload token": _add_action("Unscoped", "bedrock-agentcore:GetWorkloadAccessToken"),
    "oauth token": _add_action("Unscoped", "bedrock-agentcore:GetResourceOauth2Token"),
    "permissions boundary": _add_action("Roles", "iam:DeleteRolePermissionsBoundary"),
    "invoke any function": _add_action("Functions", "lambda:InvokeFunction"),
    "invoke resource widened": lambda d: _statement(d, "InvokeDbBootstrap")["Resource"].append(
        {"Fn::Sub": "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:${EnvName}-executor"}),
    "pass role without condition": _drop("PassRoles", "Condition"),
    "pass role in plain statement": _add_action("Roles", "iam:PassRole"),
    "attach without condition": _drop("RoleManagedPolicies", "Condition"),
    "attach in plain statement": _add_action("Roles", "iam:AttachRolePolicy"),
    "service linked role anywhere": _add_action("Roles", "iam:CreateServiceLinkedRole"),
    "roles on star": _set("Roles", "Resource", "*"),
    "roles on a star list": _set("Roles", "Resource", ["*"]),
    "roles by env prefix": _set("Roles", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/${EnvName}-*"}]),
    "log groups by env prefix": lambda d: _stored(d, "LogGroups")["Resource"].append(
        {"Fn::Sub": "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/lambda/${EnvName}-*"}),
    "all lambda log groups": lambda d: _stored(d, "LogGroups")["Resource"].append(
        {"Fn::Sub": "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/lambda/*"}),
    "bucket widened": _store_set("ArtifactsBucket", "Resource", [{"Fn::Sub": "arn:${AWS::Partition}:s3:::*"}]),
    # ── 와일드카드 동작과 보안 그룹 (규칙 2, 3) ──
    "s3 star back on the bucket": _store_add("ArtifactsBucket", "s3:*"),
    "logs star back on the log groups": _store_add("LogGroups", "logs:*"),
    "bedrock list wildcard": _add_action("Unscoped", "bedrock:List*"),
    "s3 prefix wildcard on the bucket": _store_add("ArtifactsBucket", "s3:Put*"),
    "security group write on star": _add_action("Unscoped", "ec2:CreateSecurityGroup"),
    "ec2 run instances on star": _add_action("Unscoped", "ec2:RunInstances"),
    "security groups on star": _set("SecurityGroups", "Resource", "*"),
    "security groups on every ec2 resource": _set("SecurityGroups", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:ec2:${AWS::Region}:${AWS::AccountId}:*"}]),
    "security groups in every region": _set("SecurityGroups", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:ec2:*:${AWS::AccountId}:security-group/*"}]),
    "instance action with the security groups": _add_action("SecurityGroups", "ec2:TerminateInstances"),
    "vpc endpoints on star": _set("VpcEndpoints", "Resource", "*"),
    "vpc endpoints on every ec2 resource": _set("VpcEndpoints", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:ec2:${AWS::Region}:${AWS::AccountId}:*"}]),
    "vpc endpoints in every region": _set("VpcEndpoints", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:ec2:*:${AWS::AccountId}:vpc-endpoint/*"}]),
    "route change with the vpc endpoints": _add_action("VpcEndpoints", "ec2:CreateRoute"),
    "vpc endpoint write on star": _add_action("Unscoped", "ec2:CreateVpcEndpoint"),
    "tags on subnets": lambda d: _statement(d, "VpcEndpointTags")["Resource"].append(
        {"Fn::Sub": "arn:${AWS::Partition}:ec2:${AWS::Region}:${AWS::AccountId}:subnet/*"}),
    "bucket action inline": _append({"Sid": "Secrets", "Effect": "Allow", "Action": ["s3:PutBucketPolicy"], "Resource": [
        {"Fn::Sub": "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}:secret:${EnvName}/*"}]}),
    # ── 로그 그룹 · 버킷 · 키 정책 (규칙 9) ──
    "store policy removed": lambda d: d["Resources"].pop(STORE),
    "store policy named": lambda d: d["Resources"][STORE]["Properties"].__setitem__(
        "ManagedPolicyName", {"Fn::Sub": "${EnvName}-storage"}),
    "store policy attached to another role too": lambda d: d["Resources"][STORE]["Properties"].__setitem__(
        "Roles", [{"Ref": ROLE}, "example-env-console-web"]),
    "store policy attached to a user": lambda d: d["Resources"][STORE]["Properties"].__setitem__("Users", ["operator"]),
    "store unknown statement": _store_append({"Sid": "More", "Effect": "Allow", "Action": ["kms:DescribeKey"],
                                              "Resource": [{"Fn::Sub": KEY_SCOPE}]}),
    "store statement without sid": _store_append({"Effect": "Allow", "Action": ["kms:Decrypt"], "Resource": "*"}),
    "store deny statement": _store_set("AgentKeys", "Effect", "Deny"),
    "store iam action": _store_add("AgentKeys", "iam:PassRole"),
    "store secret value": _store_add("ArtifactsBucket", "secretsmanager:" + SECRET_VALUE),
    "store item read": _store_add("AgentKeyUse", "dynamodb:GetItem"),
    "create key without condition": lambda d: _stored(d, "AgentKeyCreate").pop("Condition"),
    "create key for another tag": _store_set("AgentKeyCreate", "Condition", {
        "StringEquals": {"aws:RequestTag/owner": {"Ref": "EnvName"}}}),
    "create key with another action": _store_add("AgentKeyCreate", "kms:Decrypt"),
    "create key in the management statement": _store_add("AgentKeys", "kms:CreateKey"),
    "create key in unscoped": _add_action("Unscoped", "kms:CreateKey"),
    "key actions on star": _store_set("AgentKeys", "Resource", "*"),
    "key actions in every region": _store_set("AgentKeys", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:kms:*:${AWS::AccountId}:key/*"}]),
    "decrypt without a service": _store_add("AgentKeys", "kms:Decrypt"),
    "grant without a service": _store_add("AgentKeys", "kms:CreateGrant"),
    "schedule deletion of any key": _store_add("AgentKeys", "kms:ScheduleKeyDeletion"),
    "key deletion without tag": lambda d: _stored(d, "AgentKeyDeletion").pop("Condition"),
    "key use without service": lambda d: _stored(d, "AgentKeyUse").pop("Condition"),
    "key use through another service": lambda d: _stored(d, "AgentKeyUse")["Condition"]["StringEquals"][
        "kms:ViaService"].append({"Fn::Sub": "s3.${AWS::Region}.amazonaws.com"}),
    "key use on star": _store_set("AgentKeyUse", "Resource", "*"),
    "kms wildcard": _store_add("AgentKeyUse", "kms:GenerateDataKey*"),
    "log action in the key statement": _store_add("AgentKeys", "logs:DeleteLogGroup"),
    "bucket action in the log statement": _store_add("LogGroups", "s3:DeleteBucket"),
    "unscoped narrowed": _set("Unscoped", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:*"}]),
    "export without condition": lambda d: d["Outputs"]["InfraVpcId"].pop("Condition"),
    "export under another condition": lambda d: (
        d["Conditions"].__setitem__("Always", {"Fn::Equals": ["a", "a"]}),
        d["Outputs"]["InfraVpcId"].__setitem__("Condition", "Always")),
    "condition inverted": lambda d: d["Conditions"].__setitem__(
        "PublishExports", {"Fn::Equals": [{"Ref": "PublishInfraExports"}, "false"]}),
    # 엔진 endpoint: 게시하지 않는 스택에서도 내보내게 되는 조건, 빈 값을 내보내게 되는 조건
    "endpoint condition without publishing": lambda d: d["Conditions"].__setitem__(
        "PublishMySQLEndpoint", {"Fn::Not": [{"Fn::Equals": [{"Ref": "MySQLEndpoint"}, ""]}]}),
    "endpoint under the network condition": lambda d: d["Outputs"]["InfraSQLServerEndpoint"].__setitem__(
        "Condition", "PublishExports"),
    "role arn exported": lambda d: d["Outputs"][contract.OUT_ROLE_ARN].__setitem__(
        "Export", {"Name": {"Fn::Sub": "${EnvName}-StackOperationRoleArn"}}),
    # Sid 가 없는 문장: Sid 로 문장을 고르는 규칙이 이것을 건너뛰면 안 된다
    "pass role in a statement without sid": _append({"Effect": "Allow", "Action": ["iam:PassRole"], "Resource": "*"}),
    "invoke in a statement without sid": _append({"Effect": "Allow", "Action": ["lambda:InvokeFunction"], "Resource": [
        {"Fn::Sub": "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:${EnvName}-executor"}]}),
    "create role in a statement without sid": _append({"Effect": "Allow", "Action": ["iam:CreateRole"], "Resource": "*"}),
    "unknown statement": _append({"Sid": "More", "Effect": "Allow", "Action": ["dynamodb:DescribeTable"], "Resource": [
        {"Fn::Sub": "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${EnvName}-other"}]}),
    # 역할을 만들고 바꾸는 동작이 Resource "*" 문장으로 옮겨 가면 콘솔 자신의 역할에도 닿는다
    "create role on star": _add_action("Unscoped", "iam:CreateRole"),
    "put role policy on star": _add_action("Unscoped", "iam:PutRolePolicy"),
    "update trust on star": _add_action("Unscoped", "IAM:UpdateAssumeRolePolicy"),
    "assume role on star": _add_action("Unscoped", "sts:AssumeRole"),
    "pass role to another service": lambda d: _statement(d, "PassRoles")["Condition"]["StringEquals"][
        "iam:PassedToService"].append("ec2.amazonaws.com"),
    "attach administrator": lambda d: _statement(d, "RoleManagedPolicies")["Condition"]["ArnEquals"][
        "iam:PolicyARN"].append({"Fn::Sub": "arn:${AWS::Partition}:iam::aws:policy/AdministratorAccess"}),
    "all roles": _set("Roles", "Resource", [{"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/*"}]),
    "pass any role": _set("PassRoles", "Resource", [{"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/*"}]),
    "all functions": _set("Functions", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:*"}]),
    "all secrets": _set("Secrets", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}:secret:*"}]),
    "all tables": _set("Tables", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/*"}]),
    "any service linked role": _set("AgentCoreServiceLinkedRoles", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/aws-service-role/*"}]),
    "service linked role for any service": lambda d: _statement(d, "AgentCoreServiceLinkedRoles")["Condition"][
        "StringLike"]["iam:AWSServiceName"].append("*"),
    "export under the environment name": lambda d: d["Outputs"]["InfraVpcId"]["Export"].__setitem__(
        "Name", {"Fn::Sub": "${EnvName}-StateMachineArn"}),
    # ── 서비스 조사 도구 스택용 정책 (규칙 8) ──
    "extra policy removed": lambda d: d["Resources"].pop(POLICY),
    "extra policy under another name": lambda d: d["Resources"].__setitem__("Extra", d["Resources"].pop(POLICY)),
    "second attached policy": lambda d: d["Resources"].__setitem__("Another", copy.deepcopy(d["Resources"][POLICY])),
    "extra policy named": _extra_property("ManagedPolicyName", {"Fn::Sub": "${EnvName}-service-investigation"}),
    "extra policy on a path": _extra_property("Path", "/ops/"),
    "extra policy attached to a user": _extra_property("Users", ["operator"]),
    "extra policy attached to a group": _extra_property("Groups", ["operators"]),
    "extra policy attached to another role too": _extra_property("Roles", [{"Ref": ROLE}, "example-env-console-web"]),
    "extra policy attached to another role only": _extra_property("Roles", ["example-env-console-web"]),
    "extra policy not attached": lambda d: d["Resources"][POLICY]["Properties"].pop("Roles"),
    "extra roles by env prefix": _extra_set("AppSignalsRole", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/${EnvName}-*"}]),
    "extra all roles": _extra_set("AppSignalsRole", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/*"}]),
    "extra roles on star": _extra_set("AppSignalsRole", "Resource", "*"),
    "extra roles on a star list": _extra_set("AppSignalsRole", "Resource", ["*"]),
    "extra role scope widened by one more": lambda d: _extra(d, "AppSignalsRole")["Resource"].append(
        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/${EnvName}-console-*"}),
    "extra pass any role": _extra_set("AppSignalsPassRole", "Resource", [
        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/*"}]),
    "extra pass role to another service": lambda d: _extra(d, "AppSignalsPassRole")["Condition"]["StringEquals"][
        "iam:PassedToService"].append("lambda.amazonaws.com"),
    "extra pass role to lambda only": lambda d: _extra(d, "AppSignalsPassRole")["Condition"]["StringEquals"].__setitem__(
        "iam:PassedToService", ["lambda.amazonaws.com"]),
    "extra pass role without condition": lambda d: _extra(d, "AppSignalsPassRole").pop("Condition"),
    "extra pass role in the role statement": _extra_add("AppSignalsRole", "iam:PassRole"),
    "extra pass role in the log statement": _extra_add("AppSignalsLogGroup", "iam:PassRole"),
    "extra iam star": _extra_add("AppSignalsRole", "iam:*"),
    "extra iam prefix wildcard": _extra_add("AppSignalsRole", "iam:Put*"),
    "extra action star": _extra_add("AppSignalsRole", "*"),
    "extra attach policy": _extra_add("AppSignalsRole", "iam:AttachRolePolicy"),
    "extra permissions boundary": _extra_add("AppSignalsRole", "iam:DeleteRolePermissionsBoundary"),
    "extra service linked role": _extra_add("AppSignalsRole", "iam:CreateServiceLinkedRole"),
    "extra assume role": _extra_add("AppSignalsRole", "sts:AssumeRole"),
    "extra invoke": _extra_add("AppSignalsRole", "lambda:InvokeFunction"),
    "extra secret value": _extra_add("AppSignalsLogGroup", "secretsmanager:" + SECRET_VALUE),
    "extra ec2 action": _extra_add("AppSignalsRole", "ec2:RunInstances"),
    "extra log statement with an iam action": _extra_add("AppSignalsLogGroup", "iam:CreateRole"),
    "extra all runtime log groups": _extra_set("AppSignalsLogGroup", "Resource", _log_scope(
        "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/bedrock-agentcore/runtimes/*")),
    "extra all log groups": _extra_set("AppSignalsLogGroup", "Resource", _log_scope(
        "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:*")),
    "extra log groups as a plain pattern": _extra_set("AppSignalsLogGroup", "Resource", [{"Fn::Sub": (
        "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/bedrock-agentcore/runtimes/*")}]),
    "extra log groups on star": _extra_set("AppSignalsLogGroup", "Resource", "*"),
    "extra log groups of the environment prefix": _extra_set("AppSignalsLogGroup", "Resource", _log_scope(
        names={"RuntimeName": {"Fn::Sub": "${EnvName}"}})),
    "extra log groups of another runtime": _extra_set("AppSignalsLogGroup", "Resource", _log_scope(
        names={"RuntimeName": {"Fn::Join": ["_", {"Fn::Split": ["-", {"Fn::Sub": "${EnvName}_harness"}]}]}})),
    "extra logs star": _extra_add("AppSignalsLogGroup", "logs:*"),
    "extra lambda log groups too": lambda d: _extra(d, "AppSignalsLogGroup")["Resource"].append(
        {"Fn::Sub": "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/lambda/${EnvName}-*"}),
    "extra unknown statement": _extra_append({"Sid": "More", "Effect": "Allow", "Action": ["iam:GetRole"], "Resource": [
        {"Fn::Sub": TOOL_ROLE_SCOPE}]}),
    "extra statement without sid": _extra_append({"Effect": "Allow", "Action": ["iam:CreateRole"], "Resource": "*"}),
    "extra deny statement": _extra_set("AppSignalsRole", "Effect", "Deny"),
    "extra not action": lambda d: (_extra(d, "AppSignalsRole").pop("Action"),
                                   _extra(d, "AppSignalsRole").__setitem__("NotAction", ["iam:DeleteRole"])),
    "extra not resource": lambda d: (_extra(d, "AppSignalsRole").pop("Resource"),
                                     _extra(d, "AppSignalsRole").__setitem__("NotResource", [{"Fn::Sub": TOOL_ROLE_SCOPE}])),
}


def test_stack__guard_properties_hold_in_plain_python(template):
    assert violations(template) == []
    accepted = [name for name, change in TAMPERED.items() if not violations(_edit(change)(template))]
    assert accepted == []
    assert len(TAMPERED) >= 95
    assert len([name for name in TAMPERED if name.startswith(("store ", "create key", "key ", "decrypt ", "grant ",
                                                               "schedule ", "kms "))]) >= 25      # 규칙 9 의 변조
    assert len([name for name in TAMPERED if name.startswith(("extra ", "second attached"))]) >= 40      # 규칙 8 의 변조
    # 가드 규칙과 같은 값을 보고 있다: 템플릿의 조건 값이 이 목록 그대로다
    sids = {s["Sid"]: s for s in template["Resources"][ROLE]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]}
    assert sids["PassRoles"]["Condition"]["StringEquals"]["iam:PassedToService"] == list(PASSED_TO_SERVICES)
    assert [v["Fn::Sub"] for v in sids["RoleManagedPolicies"]["Condition"]["ArnEquals"]["iam:PolicyARN"]] \
        == list(ATTACHABLE_POLICIES)
    assert sids["AgentCoreServiceLinkedRoles"]["Resource"] == [{"Fn::Sub": SERVICE_LINKED_ROLES}]


def _run(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


@pytest.mark.skipif(not (CFN_GUARD and os.access(CFN_GUARD, os.X_OK)),
                    reason="set CFN_GUARD to the cfn-guard binary to run the guard rules")
def test_stack__guard_rules_accept_the_template_and_reject_every_tampered_one(template, tmp_path):
    def run(data: Path):
        return _run([CFN_GUARD, "validate", "--data", str(data), "--rules", str(GUARD)],
                    capture_output=True, text=True)

    result = run(TEMPLATE)                                   # 저장소의 YAML 그대로
    assert result.returncode == 0, result.stdout[-1500:]
    as_json = tmp_path / "deployer-stack.json"               # 같은 템플릿을 긴 꼴 JSON 으로
    as_json.write_text(json.dumps(template, ensure_ascii=False), encoding="utf-8")
    assert run(as_json).returncode == 0
    wrongly_accepted = []
    for index, (name, change) in enumerate(TAMPERED.items()):
        data = tmp_path / f"tampered-{index}.json"
        data.write_text(json.dumps(_edit(change)(template), ensure_ascii=False), encoding="utf-8")
        outcome = run(data)
        assert outcome.returncode in (0, 19), (name, outcome.stderr[-600:])      # 19 = 규칙 위반, 그 밖은 실행 오류
        if outcome.returncode == 0:
            wrongly_accepted.append(name)
    assert wrongly_accepted == []


def test_stack__guard_file_names_the_same_statements_as_the_template(template):
    text = GUARD.read_text(encoding="utf-8")
    sids = set(by_sid(template))
    extra = {s["Sid"] for s in template["Resources"][POLICY]["Properties"]["PolicyDocument"]["Statement"]}
    assert extra == set(EXTRA_SIDS)
    assert set(re.findall(r"Sid [!=]= '([A-Za-z]+)'", text)) <= sids | extra
    # 문장을 Sid 로 골라 따로 묶는 규칙이 있는 것은 조건이 붙는 문장(역할 넘기기)과 로그 그룹 문장이다
    assert {"AppSignalsPassRole", "AppSignalsLogGroup"} <= set(re.findall(r"Sid [!=]= '([A-Za-z]+)'", text))
    assert {"Unscoped", "SecurityGroups", "InvokeDbBootstrap", "PassRoles", "RoleManagedPolicies",
            "AgentCoreServiceLinkedRoles", "LogGroups", "ArtifactsBucket", "AgentKeyCreate", "AgentKeys",
            "AgentKeyDeletion", "AgentKeyUse"} <= set(re.findall(r"Sid [!=]= '([A-Za-z]+)'", text))
    # 가드가 받아들이는 Sid 목록은 템플릿의 문장 이름과 정확히 같다 (문장을 더하면 가드도 고쳐야 한다)
    lists = re.findall(r"Sid in \[([^\]]+)\]", text)
    assert len(lists) == 3                                   # 인라인 정책, 로그 그룹·버킷·키 정책, 서비스 조사 도구 스택용 정책
    stored = {s["Sid"] for s in template["Resources"][STORE]["Properties"]["PolicyDocument"]["Statement"]}
    assert stored == set(STORE_SIDS)
    assert set(re.findall(r"'([A-Za-z]+)'", lists[0])) == sids - stored
    assert set(re.findall(r"'([A-Za-z]+)'", lists[1])) == stored
    assert set(re.findall(r"'([A-Za-z]+)'", lists[2])) == extra
    assert "rule storage_and_keys_policy_is_scoped" in text and STORE in text and "dbops:env" in text
    assert "rule service_investigation_policy_is_scoped" in text and "ServiceInvestigationPolicy" in text
    assert TOOL_ROLE_SCOPE in text and json.dumps(TOOL_RUNTIME_NAME).replace(" ", "") in text.replace(" ", "")
    for service in PASSED_TO_SERVICES:
        assert f"'{service}'" in text, service
    assert contract.TAG_JOB_TOKEN in text and "cloudformation.amazonaws.com" in text
