"""
AI 스택 배포(aideploy) 시험의 가짜 AWS: 호출을 기록하는 boto3 대역, 합성 응답, 사전 확인용 Facts·입력.

실제 계정에서 가져온 값은 없다. 계정 ID 는 자리표시자이고, ARN 은 실행 시점에 조각을 이어 만든다. 주소는
100.64.0.0/16 대역, 호스트 이름은 example.internal 아래다.

  World        boto3 응답 모양의 합성 계정. clients() 가 서비스별 FakeClient 를 만든다 (목록은 page_size 로 나뉜다)
  FakeCfn      주입하는 cfn 대역 (describe, exports, importers)
  FakeProbes   preflight 의 probes 대역
  good_facts / good_inputs / context / owned_stacks / record   사전 확인이 모두 통과하는 한 벌
"""

import copy
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

ACCOUNT = "111122223333"
REGION = "ap-northeast-2"
ENV = "example-env"
PREFIX = "example-db"
NOW = datetime(2026, 11, 18, 3, 14, 55, tzinfo=timezone.utc).timestamp()
FETCHED_AT = "2026-11-18T03:14:55Z"
HOST_ROLE = ENV + "-console-web"
JOB_ID_HEX = "0123456789abcdef0123456789abcdef"     # 작업 요청 ID 시험값 — 자격 증명이 아니다
TOKEN = JOB_ID_HEX
NO_MANAGED_SECRET = None                               # RDS 관리형 마스터 시크릿이 없다
DEPLOYMENT_ID = "20261118T031500Z-1a2b3c"

VPC = "vpc-0a1b2c3d4e5f60718"
VPC_CIDR = "100.64.0.0/16"
SUBNET_A, SUBNET_B = "subnet-0aaa0aaa0aaa0aaa0", "subnet-0bbb0bbb0bbb0bbb0"
SUBNET_PUBLIC, SUBNET_ISOLATED = "subnet-0ccc0ccc0ccc0ccc0", "subnet-0ddd0ddd0ddd0ddd0"
CIDR_A, CIDR_B, CIDR_PUBLIC, CIDR_ISOLATED = "100.64.11.0/24", "100.64.12.0/24", "100.64.1.0/24", "100.64.21.0/24"
SG_PG, SG_MYSQL, SG_MSSQL = "sg-0bbb0bbb0bbb0bbb0", "sg-0ccc0ccc0ccc0ccc0", "sg-0ddd0ddd0ddd0ddd0"
WORKSPACE = "ws-0a1b2c3d-example"
ENGINES = ("postgresql", "mysql", "sqlserver")
PORTS = {"postgresql": 5432, "mysql": 3306, "sqlserver": 1433}
IDENTIFIERS = {"postgresql": PREFIX + "-postgresql-cluster", "mysql": PREFIX + "-mysql-cluster",
               "sqlserver": PREFIX + "-sqlserver"}
ENDPOINTS = {"postgresql": PREFIX + "-postgresql.cluster-x.example.internal",
             "mysql": PREFIX + "-mysql.cluster-x.example.internal", "sqlserver": PREFIX + "-sqlserver.x.example.internal"}
GROUPS = {"postgresql": SG_PG, "mysql": SG_MYSQL, "sqlserver": SG_MSSQL}
MASTER_USERS = {"postgresql": "postgres", "mysql": "admin", "sqlserver": "admin"}
AGENTCORE_TYPES = ("AWS::BedrockAgentCore::Gateway", "AWS::BedrockAgentCore::GatewayTarget",
                   "AWS::BedrockAgentCore::Harness")
SECRET_VALUE_OPERATION = "get_secret" + "_value"          # 이 이름은 어디서도 불리면 안 된다
DESCRIPTION = "설명 문장 — 어떤 응답에도 나오면 안 된다"

# SPEC 3.4 의 읽기 전용 연산 (boto3 클라이언트 이름, 메서드) + states:DescribeStateMachine. 시험이 이 목록과 대조한다.
# DescribeStateMachine 은 검토 뒤에 더했다: Application Signals 스택이 있을 때, 지금 배포된 워크플로에 애플리케이션
# 분기가 있는지 본다 (MCP 스택의 파라미터만으로 분기를 켜지 않으려고). 정의의 내용은 돌려주지 않는다.
SPEC_OPERATIONS = {
    ("sts", "get_caller_identity"),
    ("cloudformation", "describe_stacks"), ("cloudformation", "list_exports"), ("cloudformation", "list_imports"),
    ("cloudformation", "list_stack_resources"), ("cloudformation", "describe_type"),
    ("rds", "describe_db_clusters"), ("rds", "describe_db_instances"), ("rds", "describe_db_subnet_groups"),
    ("elasticache", "describe_replication_groups"),
    ("ec2", "describe_vpcs"), ("ec2", "describe_subnets"), ("ec2", "describe_route_tables"),
    ("ec2", "describe_security_groups"),
    ("secretsmanager", "list_secrets"), ("secretsmanager", "describe_secret"),
    ("kms", "describe_key"), ("amp", "list_workspaces"),
    ("events", "list_rules"), ("events", "describe_rule"),
    ("lambda", "get_account_settings"), ("stepfunctions", "list_executions"),
    ("stepfunctions", "describe_state_machine"),
    # 배포 마법사의 "서비스 조사" 를 넣으면서 더했다 (읽기 전용): 이 콘솔이 설치한 클러스터에서 Application Signals 에
    # 보고된 서비스의 이름과 환경만 읽는다. 설치한 클러스터가 없으면 부르지 않는다.
    ("application-signals", "list_services"),
}


def arn(service: str, resource: str, region: str = REGION, account: str = ACCOUNT) -> str:
    return ":".join(["arn", "aws", service, region, account, resource])


def secret_arn(name: str) -> str:
    return arn("secretsmanager", "secret:" + name + "-AbCdEf")


def role_arn(name: str) -> str:
    return arn("iam", "role/" + name, region="")


def approver_prefix(role_name: str) -> str:
    return arn("sts", "assumed-role/" + role_name + "/", region="")


def stack_id(name: str, serial: int = 1) -> str:
    return arn("cloudformation", f"stack/{name}/{serial:08d}-aaaa-4bbb-8ccc-0123456789ab")


def client_error(operation: str, code: str = "AccessDeniedException") -> ClientError:
    """botocore 오류. 문장에는 실제처럼 호출자 ARN 과 계정 ID 를 넣는다 (밖으로 나오면 안 된다)."""
    message = (f"User: {approver_prefix(HOST_ROLE)}i-0abc is not authorized to perform this action on "
               f"resource {arn('rds', 'cluster:*')} in account {ACCOUNT}")
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class FakeClient:
    """boto3 클라이언트 대역. 준비하지 않은 연산을 부르면 시험이 실패한다. 호출은 모두 calls 에 남는다."""

    def __init__(self, name: str, **handlers):
        self._name, self.calls, self.handlers = name, [], dict(handlers)

    def __getattr__(self, operation):
        if operation.startswith("_"):
            raise AttributeError(operation)

        def call(*args, **kwargs):
            assert not args, f"{self._name}.{operation} 는 키워드 인자로만 부른다"
            self.calls.append((operation, kwargs))
            handler = self.handlers.get(operation)
            if handler is None:
                raise AssertionError(f"unexpected AWS call {self._name}.{operation}")
            if isinstance(handler, Exception):
                raise handler
            return handler(**kwargs) if callable(handler) else handler
        return call

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakeSession:
    region_name = REGION

    def __init__(self, **clients):
        self.clients, self.created = clients, []

    def client(self, name, **kwargs):
        self.created.append((name, kwargs))
        if name not in self.clients:
            raise AssertionError(f"unexpected boto3 client {name}")
        return self.clients[name]

    def calls(self) -> list[tuple]:
        """[(클라이언트 이름, 메서드, kwargs)] — 모든 클라이언트의 호출."""
        return [(name, operation, kwargs) for name, client in self.clients.items()
                for operation, kwargs in client.calls]


class FakeCfn:
    """aideploy.cfn.Cfn 대역: describe(name) → StackInfo | None, exports(), importers(name)."""

    def __init__(self, stacks=None, exports=None, importers=None, error=None):
        self.stacks, self.export_map, self.importer_map = stacks or {}, exports or {}, importers or {}
        self.error, self.calls = error, []

    def describe(self, name_or_id):
        self.calls.append(("describe", name_or_id))
        if self.error:
            raise self.error
        for stack in self.stacks.values():
            if stack and name_or_id in (stack["name"], stack["stack_id"]):
                return copy.deepcopy(stack)
        return None

    def exports(self):
        self.calls.append(("exports", None))
        if self.error:
            raise self.error
        return copy.deepcopy(self.export_map)

    def importers(self, export_name):
        self.calls.append(("importers", export_name))
        if self.error:
            raise self.error
        return list(self.importer_map.get(export_name, []))


class FakeProbes:
    def __init__(self, tools=None, pypi=True, importers=None, error=None):
        self._tools = tools if tools is not None else good_tools()
        self._pypi, self._importers, self._error, self.asked = pypi, importers or {}, error, []

    def tools(self):
        return self._tools

    def pypi_reachable(self):
        return self._pypi

    def importers(self, export_name):
        self.asked.append(export_name)
        if self._error:
            raise self._error
        return list(self._importers.get(export_name, []))


def good_tools() -> dict:
    return {"bash": True, "aws": True, "aws_version": "2.15.30", "zip": True, "venv": True, "missing_files": []}


# ───────────────────────────── 합성 계정 ─────────────────────────────
def cluster(engine: str, *, identifier=None, aurora=True, version=None, status="available", port=None,
            managed_secret=None, **extra) -> dict:
    raw = {"postgresql": "aurora-postgresql" if aurora else "postgres", "mysql": "aurora-mysql" if aurora else "mysql"}
    row = {"DBClusterIdentifier": identifier or IDENTIFIERS[engine], "Engine": raw[engine],
           "EngineVersion": version or ("17.9" if engine == "postgresql" else "8.0.mysql_aurora.3.08.0"),
           "Status": status, "Endpoint": ENDPOINTS[engine] if identifier is None else identifier + ".x.example.internal",
           "Port": PORTS[engine] if port is None else port, "DBSubnetGroup": PREFIX + "-subnets",
           "VpcSecurityGroups": [{"VpcSecurityGroupId": GROUPS[engine], "Status": "active"}],
           "MasterUsername": MASTER_USERS[engine], "DBClusterArn": arn("rds", "cluster:" + (identifier or IDENTIFIERS[engine]))}
    if managed_secret:
        row["MasterUserSecret"] = {"SecretArn": secret_arn(managed_secret), "SecretStatus": "active"}
    row.update(extra)
    return row


def instance(*, identifier=None, engine="sqlserver-se", version="16.00.4185.3.v1", status="available", port=1433,
             subnets=(SUBNET_A, SUBNET_B), managed_secret=None, **extra) -> dict:
    name = identifier or IDENTIFIERS["sqlserver"]
    row = {"DBInstanceIdentifier": name, "Engine": engine, "EngineVersion": version, "DBInstanceStatus": status,
           "Endpoint": {"Address": ENDPOINTS["sqlserver"] if identifier is None else name + ".x.example.internal",
                        "Port": port},
           "DBSubnetGroup": {"DBSubnetGroupName": PREFIX + "-subnets", "VpcId": VPC,
                             "Subnets": [{"SubnetIdentifier": s} for s in subnets]},
           "VpcSecurityGroups": [{"VpcSecurityGroupId": SG_MSSQL, "Status": "active"}], "MasterUsername": "admin"}
    if managed_secret:
        row["MasterUserSecret"] = {"SecretArn": secret_arn(managed_secret), "SecretStatus": "active"}
    row.update(extra)
    return row


def secret(name: str, *, kms=None, deleted=False, owning=None) -> dict:
    row = {"Name": name, "ARN": secret_arn(name), "Description": DESCRIPTION,
           "Tags": [{"Key": "note", "Value": DESCRIPTION}], "SecretVersionsToStages": {"v1": ["AWSCURRENT"]}}
    if kms:
        row["KmsKeyId"] = kms
    if deleted:
        row["DeletedDate"] = datetime(2026, 11, 20, tzinfo=timezone.utc)
    if owning:
        row["OwningService"] = owning
    return row


def permission(protocol="tcp", low=None, high=None, cidrs=(), groups=()) -> dict:
    row = {"IpProtocol": protocol, "IpRanges": [{"CidrIp": c} for c in cidrs],
           "UserIdGroupPairs": [{"GroupId": g, "UserId": ACCOUNT} for g in groups], "Ipv6Ranges": [],
           "PrefixListIds": []}
    if low is not None:
        row["FromPort"], row["ToPort"] = low, high if high is not None else low
    return row


def route_table(table_id: str, *, subnets=(), main=False, vpc=VPC, default=None) -> dict:
    """default: None(기본 경로 없음) 또는 기본 경로 한 줄에 넣을 키 dict (예 {"NatGatewayId": "nat-0abc"})."""
    routes = [{"DestinationCidrBlock": VPC_CIDR, "GatewayId": "local", "State": "active"}]
    if default is not None:
        routes.append({"DestinationCidrBlock": "0.0.0.0/0", "State": "active", **default})
    associations = [{"SubnetId": s, "Main": False} for s in subnets]
    if main:
        associations.append({"Main": True})
    return {"RouteTableId": table_id, "VpcId": vpc, "Routes": routes, "Associations": associations}


class World:
    """합성 계정. 속성을 고친 뒤 session() 이나 discovery() 를 부른다."""

    def __init__(self, page_size: int = 100):
        self.page_size = page_size
        self.identity = {"Account": ACCOUNT, "UserId": "AROAEXAMPLEEXAMPLE:i-0abc",
                         "Arn": approver_prefix(HOST_ROLE) + "i-0abc"}
        self.clusters = [cluster("postgresql"), cluster("mysql")]
        self.instances = [
            instance(),
            # Aurora 클러스터의 구성 인스턴스: 목록에 넣지 않아야 한다
            instance(identifier=PREFIX + "-postgresql-writer", engine="aurora-postgresql", port=5432,
                     DBClusterIdentifier=IDENTIFIERS["postgresql"]),
        ]
        self.subnet_groups = [{"DBSubnetGroupName": PREFIX + "-subnets", "VpcId": VPC,
                               "Subnets": [{"SubnetIdentifier": SUBNET_A}, {"SubnetIdentifier": SUBNET_B}]}]
        self.replication_groups = [{"ReplicationGroupId": PREFIX + "-valkey"}, {"ReplicationGroupId": "other-cache"}]
        self.vpcs = [{"VpcId": VPC, "CidrBlock": VPC_CIDR,
                      "CidrBlockAssociationSet": [{"CidrBlock": VPC_CIDR, "CidrBlockState": {"State": "associated"}}]}]
        self.subnets = [
            {"SubnetId": SUBNET_B, "VpcId": VPC, "AvailabilityZone": REGION + "b", "CidrBlock": CIDR_B},
            {"SubnetId": SUBNET_A, "VpcId": VPC, "AvailabilityZone": REGION + "a", "CidrBlock": CIDR_A},
            {"SubnetId": SUBNET_PUBLIC, "VpcId": VPC, "AvailabilityZone": REGION + "a", "CidrBlock": CIDR_PUBLIC},
            {"SubnetId": SUBNET_ISOLATED, "VpcId": VPC, "AvailabilityZone": REGION + "c", "CidrBlock": CIDR_ISOLATED},
        ]
        self.route_tables = [
            route_table("rtb-0private", subnets=(SUBNET_A, SUBNET_B), default={"NatGatewayId": "nat-0abc0abc0abc0abc0"}),
            route_table("rtb-0public", subnets=(SUBNET_PUBLIC,), default={"GatewayId": "igw-0abc0abc0abc0abc0"}),
            route_table("rtb-0main", main=True),
        ]
        self.security_groups = [
            {"GroupId": SG_PG, "IpPermissions": [permission("tcp", 5432, cidrs=(VPC_CIDR,))]},
            {"GroupId": SG_MYSQL, "IpPermissions": [permission("tcp", 3306, cidrs=(CIDR_A, CIDR_B))]},
            {"GroupId": SG_MSSQL, "IpPermissions": [permission("-1", cidrs=(CIDR_A,)),
                                                    permission("tcp", 1024, 2048, cidrs=(CIDR_B,))]},
        ]
        self.secrets = [secret(f"{PREFIX}/{engine}/master") for engine in ENGINES] + [
            secret("OriginSecret-abc123"), secret("other-env/postgresql/readonly"), secret("unrelated/app/config"),
            secret("nothing/postgresql/master")]
        self.kms_keys = {}                  # KeyId → "AWS" | "CUSTOMER" | 오류 코드
        self.workspaces = [{"workspaceId": WORKSPACE, "alias": PREFIX + "-amp", "status": {"statusCode": "ACTIVE"},
                            "arn": arn("aps", "workspace/" + WORKSPACE)}]
        self.rules = []                     # [{"Name", "State"}]
        self.executions = None              # None = 상태 머신 없음, 목록 = RUNNING 실행
        self.definition = None              # None = 상태 머신 없음, 문자열 = 상태 머신 정의(JSON). state_machine() 참고
        self.app_summaries = []             # Application Signals ListServices 의 ServiceSummaries. service_summary() 참고
        self.unreserved = 998
        self.types = set(AGENTCORE_TYPES)
        self.stacks = {}                    # key → StackInfo
        self.exports = base_exports()
        self.errors = {}                    # (클라이언트, 메서드) → 예외

    # ── 가짜 클라이언트 ──
    def _page(self, rows, key, token, kwargs):
        start = int(kwargs.get(token) or 0)
        out = {key: copy.deepcopy(rows[start:start + self.page_size])}
        if start + self.page_size < len(rows):
            out[token] = str(start + self.page_size)
        return out

    @staticmethod
    def _filtered(rows, kwargs, name, field):
        filters = kwargs.get("Filters") or []
        assert [f["Name"] for f in filters] == [name], filters
        return [row for row in rows if row[field] in filters[0]["Values"]]

    def clients(self) -> dict:
        w = self

        def only(kwargs, *allowed):
            assert set(kwargs) <= set(allowed), sorted(kwargs)

        def clusters(**kw):
            only(kw, "Marker")
            return w._page(w.clusters, "DBClusters", "Marker", kw)

        def instances(**kw):
            only(kw, "Marker")
            return w._page(w.instances, "DBInstances", "Marker", kw)

        def subnet_groups(**kw):
            only(kw, "Marker")
            return w._page(w.subnet_groups, "DBSubnetGroups", "Marker", kw)

        def replication_groups(**kw):
            only(kw, "Marker")
            return w._page(w.replication_groups, "ReplicationGroups", "Marker", kw)

        def vpcs(**kw):
            only(kw, "Filters", "NextToken")
            return w._page(w._filtered(w.vpcs, kw, "vpc-id", "VpcId"), "Vpcs", "NextToken", kw)

        def subnets(**kw):
            only(kw, "Filters", "NextToken")
            return w._page(w._filtered(w.subnets, kw, "vpc-id", "VpcId"), "Subnets", "NextToken", kw)

        def route_tables(**kw):
            only(kw, "Filters", "NextToken")
            return w._page(w._filtered(w.route_tables, kw, "vpc-id", "VpcId"), "RouteTables", "NextToken", kw)

        def groups(**kw):
            only(kw, "Filters", "NextToken")
            return w._page(w._filtered(w.security_groups, kw, "group-id", "GroupId"), "SecurityGroups", "NextToken", kw)

        def list_secrets(**kw):
            only(kw, "IncludePlannedDeletion", "MaxResults", "NextToken")
            rows = [s for s in w.secrets if kw.get("IncludePlannedDeletion") or not s.get("DeletedDate")]
            return w._page(rows, "SecretList", "NextToken", kw)

        def describe_secret(**kw):
            only(kw, "SecretId")
            for row in w.secrets:
                if kw["SecretId"] in (row["Name"], row["ARN"]):
                    return copy.deepcopy(row)
            raise client_error("DescribeSecret", "ResourceNotFoundException")

        def describe_key(**kw):
            only(kw, "KeyId")
            manager = w.kms_keys.get(kw["KeyId"], "NotFoundException")
            if manager not in ("AWS", "CUSTOMER"):
                raise client_error("DescribeKey", manager)
            return {"KeyMetadata": {"KeyId": "example-key", "KeyManager": manager, "Description": DESCRIPTION}}

        def workspaces(**kw):
            only(kw, "nextToken")
            return w._page(w.workspaces, "workspaces", "nextToken", kw)

        def list_rules(**kw):
            only(kw, "Limit", "NextToken")
            return w._page(w.rules, "Rules", "NextToken", kw)

        def describe_rule(**kw):
            only(kw, "Name")
            for rule in w.rules:
                if rule["Name"] == kw["Name"]:
                    return copy.deepcopy(rule)
            raise client_error("DescribeRule", "ResourceNotFoundException")

        def executions(**kw):
            only(kw, "stateMachineArn", "statusFilter", "maxResults", "nextToken")
            assert kw["statusFilter"] == "RUNNING"
            assert kw["stateMachineArn"] == arn("states", "stateMachine:" + ENV + "-incident"), kw["stateMachineArn"]
            if w.executions is None:
                raise client_error("ListExecutions", "StateMachineDoesNotExist")
            return w._page(w.executions, "executions", "nextToken", kw)

        def describe_state_machine(**kw):
            only(kw, "stateMachineArn")
            assert kw["stateMachineArn"] == arn("states", "stateMachine:" + ENV + "-incident"), kw["stateMachineArn"]
            if w.definition is None:
                raise client_error("DescribeStateMachine", "StateMachineDoesNotExist")
            return {"stateMachineArn": kw["stateMachineArn"], "name": ENV + "-incident", "status": "ACTIVE",
                    "definition": w.definition, "roleArn": role_arn(ENV + "-workflow-StateMachineRole-EXAMPLE"),
                    "type": "STANDARD"}

        def list_services(**kw):
            only(kw, "StartTime", "EndTime", "MaxResults", "NextToken")
            assert kw["EndTime"] - kw["StartTime"] == timedelta(hours=24) and kw["EndTime"].tzinfo is timezone.utc
            assert kw["MaxResults"] == 100
            return {"StartTime": kw["StartTime"], "EndTime": kw["EndTime"],
                    **w._page(w.app_summaries, "ServiceSummaries", "NextToken", kw)}

        def describe_type(**kw):
            only(kw, "Type", "TypeName")
            assert kw["Type"] == "RESOURCE"
            if kw["TypeName"] not in w.types:
                raise client_error("DescribeType", "TypeNotFoundException")
            return {"TypeName": kw["TypeName"], "Type": "RESOURCE", "Arn": arn("cloudformation", "type/resource/x")}

        out = {
            "sts": FakeClient("sts", get_caller_identity=lambda: copy.deepcopy(w.identity)),
            "cloudformation": FakeClient("cloudformation", describe_type=describe_type),
            "rds": FakeClient("rds", describe_db_clusters=clusters, describe_db_instances=instances,
                              describe_db_subnet_groups=subnet_groups),
            "elasticache": FakeClient("elasticache", describe_replication_groups=replication_groups),
            "ec2": FakeClient("ec2", describe_vpcs=vpcs, describe_subnets=subnets, describe_route_tables=route_tables,
                              describe_security_groups=groups),
            "secretsmanager": FakeClient("secretsmanager", list_secrets=list_secrets, describe_secret=describe_secret),
            "kms": FakeClient("kms", describe_key=describe_key),
            "amp": FakeClient("amp", list_workspaces=workspaces),
            "events": FakeClient("events", list_rules=list_rules, describe_rule=describe_rule),
            "lambda": FakeClient("lambda", get_account_settings=lambda: {
                "AccountLimit": {"ConcurrentExecutions": 1000, "UnreservedConcurrentExecutions": w.unreserved},
                "AccountUsage": {"FunctionCount": 3}}),
            "stepfunctions": FakeClient("stepfunctions", list_executions=executions,
                                        describe_state_machine=describe_state_machine),
            "application-signals": FakeClient("application-signals", list_services=list_services),
        }
        for (name, operation), error in self.errors.items():
            out[name].handlers[operation] = error
        return out

    def session(self) -> FakeSession:
        return FakeSession(**self.clients())

    def cfn(self) -> FakeCfn:
        return FakeCfn(stacks=self.stacks, exports=self.exports)

    def discovery(self, module, clock=None):
        """(Discovery, FakeSession, FakeCfn). 시계는 NOW 로 고정한다."""
        session, cfn = self.session(), self.cfn()
        return module.Discovery(session, REGION, cfn=cfn, clock=clock or (lambda: NOW)), session, cfn

    @classmethod
    def example(cls, page_size: int = 100) -> "World":
        """SPEC 13.3 의 예시를 만드는 작은 계정: PostgreSQL 클러스터 하나."""
        w = cls(page_size)
        w.clusters = [cluster("postgresql")]
        w.instances = []
        w.subnet_groups = [{"DBSubnetGroupName": PREFIX + "-subnets", "VpcId": VPC,
                            "Subnets": [{"SubnetIdentifier": SUBNET_A}]}]
        w.replication_groups = [{"ReplicationGroupId": PREFIX + "-valkey"}]
        w.subnets = [s for s in w.subnets if s["SubnetId"] == SUBNET_A]
        w.security_groups = [{"GroupId": SG_PG, "IpPermissions": [permission("tcp", 5432, cidrs=(CIDR_A,))]}]
        w.secrets = [secret(PREFIX + "/postgresql/master"), secret("unrelated/app/config")]
        w.rules = [{"Name": ENV + "-alarm-to-incident", "State": "DISABLED"},
                   {"Name": "other-env-alarm-to-incident", "State": "ENABLED"},
                   {"Name": "off-env-alarm-to-incident", "State": "DISABLED"},
                   {"Name": "nightly-report", "State": "ENABLED"}]
        w.executions = []
        w.exports = {PREFIX + "-VpcId": {"value": VPC, "stack_id": stack_id(PREFIX + "-base")}}
        return w


OWN_CLUSTER = "example-eks"


def install_cluster(monkeypatch, tmp_path, name=OWN_CLUSTER) -> None:
    """이 콘솔의 설치 마법사가 EKS 를 배포한 호스트처럼 만든다 (discovery.own_cluster 가 읽는 설치 기록)."""
    import json
    data = tmp_path / "installer-data"
    data.mkdir(exist_ok=True)
    (data / "deployed.json").write_text(json.dumps({"cluster_name": name}), encoding="utf-8")
    monkeypatch.setenv("DBOPS_INSTALLER_DATA", str(data))


# 계측하지 않은 워크로드(coredns, aws-node …)도 자동 발견되어 ListServices 에 나온다. 그 항목의 MetricReferences 는
# 비어 있지 않다: Namespace 가 "N/A" 인 자리표시자 하나다 (실환경 2026-12-01)
UNINSTRUMENTED_REFERENCE = {"Namespace": "N/A", "MetricType": "CUSTOM", "MetricName": "N/A"}


def metric_reference(name: str, metric: str = "Latency") -> dict:
    """계측된 서비스가 보고하는 지표 하나 (ListServices 의 MetricReferences 항목)."""
    return {"Namespace": "ApplicationSignals", "MetricType": metric.upper(), "MetricName": metric,
            "Dimensions": [{"Name": "Environment", "Value": "eks:example"}, {"Name": "Service", "Value": name}]}


def service_summary(name: str, environment: str, *, kind: str = "Service", metrics: bool = True) -> dict:
    """Application Signals ListServices 의 ServiceSummaries 한 줄. metrics=False 는 계측되지 않은 자동 발견 항목이다
    (지표 대신 자리표시자 하나가 온다)."""
    key = {"Type": kind, "Name": name, "Environment": environment}
    references = [metric_reference(name, metric) for metric in ("Latency", "Fault", "Error")] if metrics \
        else [dict(UNINSTRUMENTED_REFERENCE)]
    return {"KeyAttributes": key, "AttributeMaps": [{"PlatformType": "AWS::EKS"}], "MetricReferences": references}


def base_exports(prefix: str = PREFIX, owner: str | None = None) -> dict:
    """기반 Export 다섯 개 (기존 인프라 스택이 낸 것)."""
    owner = owner or stack_id(prefix + "-base")
    values = {"-VpcId": VPC, "-PrivateSubnets": f"{SUBNET_A},{SUBNET_B}",
              "-postgresql-cluster-endpoint": ENDPOINTS["postgresql"], "-mysql-cluster-endpoint": ENDPOINTS["mysql"],
              "-sqlserver-endpoint": ENDPOINTS["sqlserver"]}
    return {prefix + suffix: {"value": value, "stack_id": owner} for suffix, value in values.items()}


def facts_example() -> dict:
    """SPEC 13.3 의 Facts 예시 (자리표시자는 실행 시점 값으로 채움). World.example() 에서 나와야 한다."""
    return {
        "identity": {"account_id": ACCOUNT, "arn": approver_prefix(HOST_ROLE) + "i-0abc", "role_name": HOST_ROLE,
                     "partition": "aws"},
        "region": REGION,
        "stacks": {"deployer": None, "bootstrap": None, "gateway": None, "harness": None, "executor": None,
                   "workflow": None, "appsignals_mcp": None},
        "exports": {PREFIX + "-VpcId": {"value": VPC, "stack_id": stack_id(PREFIX + "-base")}},
        "databases": {"postgresql": [{
            "identifier": PREFIX + "-postgresql-cluster", "kind": "aurora_cluster", "engine_version": "17.9",
            "status": "available", "endpoint": PREFIX + "-postgresql.cluster-x.example.internal", "port": 5432,
            "vpc_id": VPC, "subnet_ids": [SUBNET_A], "security_group_ids": [SG_PG], "master_username": "postgres",
            "managed_master_secret": NO_MANAGED_SECRET, "eligible": True, "reason": ""}],
            "mysql": [], "sqlserver": []},
        "prefix_matches": {"clusters": [PREFIX + "-postgresql-cluster"], "instances": [],
                           "replication_groups": [PREFIX + "-valkey"]},
        "vpcs": {VPC: {"cidrs": [VPC_CIDR]}},
        "subnets": [{"id": SUBNET_A, "vpc_id": VPC, "az": REGION + "a", "cidr": CIDR_A, "route": "nat"}],
        "security_groups": {SG_PG: {"ingress": [{"protocol": "tcp", "from": 5432, "to": 5432, "cidrs": [CIDR_A],
                                                 "groups": []}]}},
        "secrets": [{"name": PREFIX + "/postgresql/master", "arn": secret_arn(PREFIX + "/postgresql/master"),
                     "kms": "default", "deleted": False, "owning_service": None, "source": "named",
                     "engine": "postgresql"}],
        "amp_workspaces": [{"id": WORKSPACE, "alias": PREFIX + "-amp", "status": "ACTIVE"}],
        "alarm_rule": {"name": ENV + "-alarm-to-incident", "state": "DISABLED"},
        "alarm_rules_enabled": ["other-env-alarm-to-incident"],
        "running_executions": 0,
        "lambda": {"unreserved_concurrency": 998},
        "agentcore_types_available": True,
        "fetched_at": FETCHED_AT,
    }


# ───────────────────────────── 사전 확인용 한 벌 ─────────────────────────────
def _database(engine: str) -> dict:
    return {"identifier": IDENTIFIERS[engine], "kind": "rds_instance" if engine == "sqlserver" else "aurora_cluster",
            "engine_version": {"postgresql": "17.9", "mysql": "8.0.mysql_aurora.3.08.0",
                               "sqlserver": "16.00.4185.3.v1"}[engine],
            "status": "available", "endpoint": ENDPOINTS[engine], "port": PORTS[engine], "vpc_id": VPC,
            "subnet_ids": [SUBNET_A, SUBNET_B], "security_group_ids": [GROUPS[engine]],
            "master_username": MASTER_USERS[engine], "managed_master_secret": NO_MANAGED_SECRET, "eligible": True, "reason": ""}


def good_facts() -> dict:
    """World() 를 Discovery 로 읽은 결과와 같다 (test_discovery__default_world_equals_the_preflight_fixture)."""
    def rule(protocol, low, high, cidrs):
        return {"protocol": protocol, "from": low, "to": high, "cidrs": list(cidrs), "groups": []}

    return {
        "identity": {"account_id": ACCOUNT, "arn": approver_prefix(HOST_ROLE) + "i-0abc", "role_name": HOST_ROLE,
                     "partition": "aws"},
        "region": REGION,
        "stacks": {"deployer": None, "bootstrap": None, "gateway": None, "harness": None, "executor": None,
                   "workflow": None, "appsignals_mcp": None},
        "exports": base_exports(),
        "databases": {engine: [_database(engine)] for engine in ENGINES},
        "prefix_matches": {"clusters": [IDENTIFIERS["mysql"], IDENTIFIERS["postgresql"]],
                           "instances": [IDENTIFIERS["sqlserver"]], "replication_groups": [PREFIX + "-valkey"]},
        "vpcs": {VPC: {"cidrs": [VPC_CIDR]}},
        "subnets": [{"id": SUBNET_A, "vpc_id": VPC, "az": REGION + "a", "cidr": CIDR_A, "route": "nat"},
                    {"id": SUBNET_B, "vpc_id": VPC, "az": REGION + "b", "cidr": CIDR_B, "route": "nat"},
                    {"id": SUBNET_PUBLIC, "vpc_id": VPC, "az": REGION + "a", "cidr": CIDR_PUBLIC, "route": "igw"},
                    {"id": SUBNET_ISOLATED, "vpc_id": VPC, "az": REGION + "c", "cidr": CIDR_ISOLATED, "route": "none"}],
        "security_groups": {
            SG_PG: {"ingress": [rule("tcp", 5432, 5432, [VPC_CIDR])]},
            SG_MYSQL: {"ingress": [rule("tcp", 3306, 3306, [CIDR_A, CIDR_B])]},
            SG_MSSQL: {"ingress": [rule("all", None, None, [CIDR_A]), rule("tcp", 1024, 2048, [CIDR_B])]}},
        "secrets": [{"name": f"{PREFIX}/{engine}/master", "arn": secret_arn(f"{PREFIX}/{engine}/master"),
                     "kms": "default", "deleted": False, "owning_service": None, "source": "named", "engine": engine}
                    for engine in ENGINES],
        "amp_workspaces": [{"id": WORKSPACE, "alias": PREFIX + "-amp", "status": "ACTIVE"}],
        "alarm_rule": None,
        "alarm_rules_enabled": [],
        "running_executions": None,
        "lambda": {"unreserved_concurrency": 998},
        "agentcore_types_available": True,
        "env_secrets": [],
        "workflow_app_branch": None,
        "app_services": [],                 # 이 콘솔이 설치한 클러스터가 없다: 서비스 조사 후보가 없다
        "fetched_at": FETCHED_AT,
    }


def state_machine(app_branch: bool = False) -> str:
    """<ENV>-incident 의 정의 (JSON 문자열). 워크플로 빌드가 만드는 것처럼 분기의 상태는 이름이 App 으로 시작한다."""
    import json
    states = {"Intake": {"Type": "Task", "Next": "RouteIntake"}, "RouteIntake": {"Type": "Choice", "Default": "HealthCheck"},
              "HealthCheck": {"Type": "Task", "Next": "Report"}, "WaitApproval": {"Type": "Task", "Next": "Report"},
              "Report": {"Type": "Task", "End": True}}
    if app_branch:
        states.update({"AppHealthCheck": {"Type": "Task", "Next": "AppSummarize"},
                       "AppSummarize": {"Type": "Task", "Next": "Report"}})
    return json.dumps({"Comment": "example", "QueryLanguage": "JSONata", "StartAt": "Intake", "States": states})


def good_draft() -> dict:
    return {"databases": dict(IDENTIFIERS), "infra_mode": "existing", "infra_prefix": PREFIX,
            "master_secrets": {engine: f"{PREFIX}/{engine}/master" for engine in ENGINES},
            "db_users": {"readonly": "example_env_ro", "action": "example_env_act"},
            "network": {"subnet_ids": []},
            "metrics": {"amp_workspace_id": WORKSPACE, "label_mode": "cluster_endpoint", "redis_job": "redis"},
            "approval": {"iam_role_names": []}, "alarm_trigger": "DISABLED", "notify_email": "",
            "rerun_db_bootstrap": False,
            "app_services": {"enabled": False, "environment": "", "services": []},
            "more_action_dbs": {"databases": [], "master_secrets": []}}


def good_inputs() -> dict:
    """model.resolve 가 돌려주는 모양: 초안 + resolved."""
    inputs = good_draft()
    inputs["resolved"] = {
        "infra_mode": "existing", "infra_prefix": PREFIX, "prefix_locked": False, "existing_prefixes": [PREFIX],
        "harness_name": "example_env", "vpc_id": VPC, "vpc_cidr": VPC_CIDR, "subnet_ids": [SUBNET_A, SUBNET_B],
        "endpoints": dict(ENDPOINTS),
        "master_secret_arns": {engine: secret_arn(f"{PREFIX}/{engine}/master") for engine in ENGINES},
        "typed_secrets": [], "master_username": None, "approver_prefixes": [approver_prefix(HOST_ROLE)],
        "amp_workspace_id": WORKSPACE, "app_signals_environment": None, "run_version": 1, "generation": 1,
        "immutable": ["databases", "infra_mode", "infra_prefix", "master_secrets", "db_users", "network"]}
    return inputs


def published(inputs: dict, facts: dict, prefix: str = PREFIX) -> None:
    """한 벌을 '이 콘솔이 Export 게시' 방식으로 바꾼다 (기반 Export 없음, 서브넷을 직접 고름)."""
    inputs["infra_mode"] = inputs["resolved"]["infra_mode"] = "published"
    inputs["infra_prefix"] = inputs["resolved"]["infra_prefix"] = prefix
    inputs["network"]["subnet_ids"] = [SUBNET_A, SUBNET_B]
    inputs["resolved"]["existing_prefixes"] = []
    facts["exports"] = {}


def context(mode: str = "web") -> dict:
    web = mode == "web"
    return {"env_name": ENV, "region": REGION, "console_infra_prefix": PREFIX, "mode": mode,
            "local_profile": None if web else "example-profile",
            "cognito": {"user_pool_id": REGION + "_EXAMPLE", "client_id": "exampleclientid",
                        "approver_group": "dbops-approver"} if web else None,
            "release_root": "/opt/example/app", "state_dir": "/var/lib/example/modules/ai-deploy",
            "python": "/opt/example/bin/python", "skip_agent": False}


def stack_info(key: str, status: str = "CREATE_COMPLETE", *, serial: int = 1, role: bool = True, **extra) -> dict:
    """StackInfo (SPEC 13.4). deployer 는 이 기능의 태그·출력·토큰을, 나머지는 서비스 역할을 가진다."""
    suffix = {"deployer": "ai-deployer", "appsignals_mcp": "appsignals-mcp"}.get(key, key)
    name = f"{ENV}-{suffix}"
    service_role = role_arn(ENV + "-ai-deployer-StackOperationRole-EXAMPLE")
    info = {"name": name, "stack_id": stack_id(name, serial), "status": status, "role_arn": None,
            "created": "2026-11-18T03:16:10Z", "updated": "2026-11-18T03:24:40Z", "parameters": {"EnvName": ENV},
            "outputs": {}, "tags": {"Project": "ai-dbops-workshop"}}
    if key == "deployer":
        info["parameters"].update({"JobToken": TOKEN, "InfraPrefix": PREFIX, "DeploymentId": DEPLOYMENT_ID})
        info["outputs"] = {"StackOperationRoleArn": service_role, "InfraPrefix": PREFIX, "InfraMode": "existing",
                           "DeploymentId": DEPLOYMENT_ID}
        info["tags"] = {"Project": "ai-dbops-workshop", "Component": "dbops-agent-deployer",
                        "dbops:managed-by": "ai-deployer", "dbops:console-env": ENV,
                        "dbops:deployment-id": DEPLOYMENT_ID}
    elif key != "appsignals_mcp" and role:
        info["role_arn"] = service_role
    info.update(extra)
    return info


MANAGED = ("deployer", "bootstrap", "gateway", "harness", "executor", "workflow")


def owned_stacks(keys=MANAGED) -> dict:
    stacks = {key: None for key in (*MANAGED, "appsignals_mcp")}
    for key in keys:
        stacks[key] = stack_info(key)
    return stacks


def record(stacks: dict | None = None, inputs: dict | None = None) -> dict:
    """이 콘솔의 배포 기록 (SPEC 13.8 에서 사전 확인이 읽는 부분)."""
    stacks = stacks if stacks is not None else owned_stacks()
    ids = {key: (stacks[key] or {}).get("stack_id") for key in MANAGED}
    return {"schema": 1, "deployment_id": DEPLOYMENT_ID, "generation": 1, "env_name": ENV, "region": REGION,
            "account_id": ACCOUNT, "infra_prefix": PREFIX, "infra_mode": "existing", "phase": "deployed",
            "inputs": inputs if inputs is not None else good_draft(), "stack_ids": ids,
            "started": [key for key in MANAGED if ids[key]], "tokens": [TOKEN]}


def deployed_facts() -> dict:
    """여섯 스택이 모두 이 콘솔 소유로 떠 있는 상태 (다시 실행·제거 확인용)."""
    facts = good_facts()
    facts["stacks"] = owned_stacks()
    facts["alarm_rule"] = {"name": ENV + "-alarm-to-incident", "state": "DISABLED"}
    facts["running_executions"] = 0
    facts["env_secrets"] = [f"{ENV}/{suffix}" for suffix in (
        "mysql/action", "mysql/readonly", "postgresql/action", "postgresql/readonly", "sqlserver/readonly")]
    for name, owner in ((ENV + "-GatewayId", "gateway"), (ENV + "-ArtifactsBucket", "bootstrap"),
                        (ENV + "-StateMachineArn", "workflow")):
        facts["exports"][name] = {"value": "example-value", "stack_id": facts["stacks"][owner]["stack_id"]}
    return facts
