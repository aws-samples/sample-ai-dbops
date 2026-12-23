"""AI 스택 배포(aideploy): 읽기 전용 AWS 조회 → Facts.

마법사와 사전 확인(preflight.py)이 쓰는 사실을 콘솔 자신의 자격 증명으로 조회한다.

원칙
  - 부르는 연산은 OPERATIONS 표에 있는 읽기 전용 연산뿐이다. 표에 없는 연산은 호출 전에 거절한다.
    CloudFormation 스택·Export 는 주입받은 cfn 객체(describe, exports)로 읽는다
  - 시크릿은 이름·ARN·KMS 키·삭제 예약·소유 서비스만 읽는다. 값과 설명은 읽지도 돌려주지도 않는다
  - 마스터 시크릿 후보는 좁다: DB 에 붙은 RDS 관리 시크릿, RDS 가 소유한 시크릿, 이름이
    <접두사>/<엔진>/master 인 것. 직접 입력한 이름은 그 이름만 따로 조회한다
  - AWS 실패는 AwsError("<연산>: <오류 코드>") 로만 나간다 (botocore 문장에는 호출자 ARN 이 들어 있다)
  - 생성자는 AWS 를 부르지 않는다. 클라이언트는 처음 쓸 때 만든다. 결과는 5초 동안 다시 쓴다
  - 이 모듈이 직접 HTTP 요청을 만들지 않는다
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from botocore.config import Config

from . import contract

CACHE_S = 5.0
MAX_PAGES = 50                      # 한 목록의 쪽수 상한. 넘으면 일부만 보고 판단하지 않도록 오류로 끝낸다
MAX_EXECUTION_PAGES = 10            # 실행 중인 조사 수는 이만큼만 센다 (1,000건씩)
MAX_TYPED_SECRETS = 6
APP_SERVICE_HOURS = 24              # 서비스 조사 후보: 이 시간 안에 Application Signals 에 보고한 서비스
APP_SERVICE_PAGES = 20
APP_METRIC_NAMESPACE = "ApplicationSignals"
AGENTCORE_TYPES = ("AWS::BedrockAgentCore::Gateway", "AWS::BedrockAgentCore::GatewayTarget",
                   "AWS::BedrockAgentCore::Harness")
ALARM_RULE_SUFFIX = "-alarm-to-incident"
STATE_MACHINE_SUFFIX = "-incident"
# 워크플로 빌드가 애플리케이션 분기를 넣을 때 상태 머신 최상위에 더하는 상태들의 이름 머리 (workflow/statemachine.py).
# 분기가 없는 정의에는 이 머리로 시작하는 상태가 없다
APP_STATE_PREFIX = "App"
# 키 값이 아니라 AWS 관리형 KMS 키의 별칭 이름이다
_AWS_MANAGED_SM_KMS_ALIAS = "alias/aws/secretsmanager"
DEFAULT_SECRET_KEY = _AWS_MANAGED_SM_KMS_ALIAS

# (boto3 클라이언트 이름, 메서드) → 연산 이름. 이 표가 이 모듈이 AWS 에 보낼 수 있는 전부다.
OPERATIONS = {
    ("sts", "get_caller_identity"): "sts:GetCallerIdentity",
    ("cloudformation", "describe_type"): "cloudformation:DescribeType",
    ("rds", "describe_db_clusters"): "rds:DescribeDBClusters",
    ("rds", "describe_db_instances"): "rds:DescribeDBInstances",
    ("rds", "describe_db_subnet_groups"): "rds:DescribeDBSubnetGroups",
    ("elasticache", "describe_replication_groups"): "elasticache:DescribeReplicationGroups",
    ("ec2", "describe_vpcs"): "ec2:DescribeVpcs",
    ("ec2", "describe_subnets"): "ec2:DescribeSubnets",
    ("ec2", "describe_route_tables"): "ec2:DescribeRouteTables",
    ("ec2", "describe_security_groups"): "ec2:DescribeSecurityGroups",
    ("secretsmanager", "list_secrets"): "secretsmanager:ListSecrets",
    ("secretsmanager", "describe_secret"): "secretsmanager:DescribeSecret",
    ("kms", "describe_key"): "kms:DescribeKey",
    ("amp", "list_workspaces"): "aps:ListWorkspaces",
    ("events", "list_rules"): "events:ListRules",
    ("events", "describe_rule"): "events:DescribeRule",
    ("lambda", "get_account_settings"): "lambda:GetAccountSettings",
    ("stepfunctions", "list_executions"): "states:ListExecutions",
    ("stepfunctions", "describe_state_machine"): "states:DescribeStateMachine",
    ("application-signals", "list_services"): "application-signals:ListServices",
}
# 주입받은 cfn 객체의 메서드 → 연산 이름 (오류를 바꿀 때 쓴다)
CFN_OPERATIONS = {"describe": "cloudformation:DescribeStacks", "exports": "cloudformation:ListExports"}

_CLUSTER_ENGINES = {"aurora-postgresql": "postgresql", "aurora-mysql": "mysql", "postgres": "postgresql",
                    "mysql": "mysql"}
_NAMED_SECRET_RE = re.compile(r"([A-Za-z0-9_+=.@!-]{3,})/(postgresql|mysql|sqlserver)/master", re.ASCII)
_OPERATION_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,39}:[A-Za-z][A-Za-z0-9]{0,79}", re.ASCII)
_CODE_RE = re.compile(r"[A-Za-z][A-Za-z0-9._]{0,79}", re.ASCII)
_DIGITS12_RE = re.compile(r"\d{12}")
_PROTOCOLS = {"-1": "all", "6": "tcp", "17": "udp", "1": "icmp"}
_KMS_UNREADABLE = ("AccessDeniedException", "NotFoundException", "DisabledException", "KMSInvalidStateException",
                   "InvalidArnException")
_SOURCE_ORDER = {"rds-managed": 0, "named": 1, "rds-owned": 2, "typed": 3}


_MIRROR_TAG = "MetricsMirrorOf"          # installer/deploy.sh 가 지표 미러 워크스페이스에 붙이는 태그 (값 = EKS 이름)
_MIRROR_OF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", re.ASCII)


def own_cluster() -> str:
    """이 콘솔 호스트의 설치 마법사가 배포한 EKS 이름. 통합 호스트가 DBOPS_INSTALLER_DATA 로 설치 기록 위치를 알려 준다."""
    base = os.environ.get("DBOPS_INSTALLER_DATA")
    if not base:
        return ""
    try:
        record = json.loads((Path(base) / "deployed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    name = record.get("cluster_name") if isinstance(record, dict) else None
    return name if isinstance(name, str) and _MIRROR_OF_RE.fullmatch(name) else ""


def _mirror_of(workspace: dict) -> dict:
    """설치 마법사가 EKS 백엔드의 지표 미러로 만든 워크스페이스면 {"mirror_of": <EKS 이름>}, 아니면 {}."""
    value = (workspace.get("tags") or {}).get(_MIRROR_TAG) if isinstance(workspace.get("tags"), dict) else None
    return {"mirror_of": value} if isinstance(value, str) and _MIRROR_OF_RE.fullmatch(value) else {}


class AwsError(Exception):
    """AWS 조회 실패. text 는 "<연산>: <오류 코드>" 뿐이다 — 세 번째 인자로 받은 문장은 쓰지 않는다."""

    def __init__(self, operation: str, code: str, text: str | None = None):
        self.operation = _safe(operation, _OPERATION_RE, "aws:Unknown")
        self.code = _safe(code, _CODE_RE, "Unknown")
        self.text = f"{self.operation}: {self.code}"
        super().__init__(self.text)


def _safe(value, pattern, fallback: str) -> str:
    if isinstance(value, str) and pattern.fullmatch(value) and not _DIGITS12_RE.search(value):
        return value
    return fallback


def _aws_error(operation: str, exc: BaseException) -> AwsError:
    """예외 → AwsError. 예외 문장은 버리고 AWS 오류 코드(없으면 예외 종류)만 남긴다."""
    if isinstance(exc, AwsError):
        return exc
    response = getattr(exc, "response", None)
    code = None
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
    return AwsError(operation, code if isinstance(code, str) and code else type(exc).__name__)


def major_version(version) -> int | None:
    """"17.9" → 17. 읽을 수 없으면 None."""
    head = str(version or "").split(".", 1)[0]
    return int(head) if head.isdigit() else None


def classify_route(routes) -> str:
    """라우트 테이블의 IPv4 기본 경로 → "nat" | "igw" | "other" | "none".

    other 는 Transit Gateway·피어링·NAT 인스턴스처럼 인터넷 게이트웨이가 아닌 대상이다. blackhole 은 경로가 없는 것으로 본다.
    """
    for route in routes or []:
        if route.get("DestinationCidrBlock") != "0.0.0.0/0":
            continue
        if (route.get("State") or "active") != "active":
            continue
        if route.get("NatGatewayId"):
            return "nat"
        if str(route.get("GatewayId") or "").startswith("igw-"):
            return "igw"
        return "other"
    return "none"


def ingress_rules(permissions) -> list[dict]:
    """보안 그룹 IpPermissions → [{protocol, from, to, cidrs, groups}] (IPv4 CIDR 과 참조 그룹만)."""
    out = []
    for permission in permissions or []:
        raw = str(permission.get("IpProtocol"))
        protocol = _PROTOCOLS.get(raw, raw)
        everything = protocol == "all"
        out.append({
            "protocol": protocol,
            "from": None if everything else permission.get("FromPort"),
            "to": None if everything else permission.get("ToPort"),
            "cidrs": sorted(r["CidrIp"] for r in permission.get("IpRanges") or [] if r.get("CidrIp")),
            "groups": sorted(g["GroupId"] for g in permission.get("UserIdGroupPairs") or [] if g.get("GroupId")),
        })
    return out


def has_app_branch(definition) -> bool | None:
    """상태 머신 정의(JSON 문자열)에 애플리케이션 분기가 있는지. 읽을 수 없는 정의는 None (모른다)."""
    try:
        states = json.loads(definition)["States"]
    except (TypeError, ValueError, KeyError):
        return None
    if not isinstance(states, dict) or not states:
        return None
    return any(isinstance(name, str) and name.startswith(APP_STATE_PREFIX) for name in states)


def _instrumented(summary: dict) -> bool:
    """ListServices 의 항목이 Application Signals 지표를 보고하는 서비스인지.

    계측하지 않은 워크로드도 자동 발견되어 목록에 나오는데, 그 항목의 MetricReferences 는 Namespace 가 "N/A" 인
    자리표시자 하나다 (실환경 2026-12-01). 콘솔의 Application Signals 화면(appsignals_api._references)과 같은 기준이다.
    """
    return any(isinstance(ref, dict) and ref.get("Namespace") == APP_METRIC_NAMESPACE
               for ref in summary.get("MetricReferences") or [])


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Discovery:
    """읽기 전용 조회. facts(), network(), identity() 만 밖에서 쓴다."""

    def __init__(self, session, region: str, *, cfn, clock=time.time):
        self.session, self.region, self.cfn, self._clock = session, region, cfn, clock
        self._clients: dict = {}
        self._lock = threading.Lock()
        self._snapshots: dict = {}          # env_name → (만료 시각, snapshot)
        self._networks: dict = {}           # vpc_id → (만료 시각, 결과)
        self._caller: dict | None = None    # 이 콘솔의 자격 증명 (프로세스가 사는 동안 바뀌지 않는다)

    # ── 밖에서 쓰는 메서드 ──
    def identity(self) -> dict:
        """이 콘솔의 자격 증명: {"account_id", "arn", "role_name", "partition"}. 처음 한 번만 STS 에 묻는다.

        배포 기록이 이 계정의 것인지 가릴 때 쓴다 (상태 화면은 facts() 를 부르지 않는다).
        """
        with self._lock:
            if self._caller is None:
                self._caller = self._identity()
            return dict(self._caller)

    def facts(self, env_name: str, infra_prefix: str | None = None, *, typed_secret_names=(),
              refresh: bool = False) -> dict:
        """SPEC 13.3 의 Facts. 추가 키는 둘이다: env_secrets (이 환경 이름으로 시작하는 시크릿 이름),
        workflow_app_branch (배포된 워크플로에 애플리케이션 분기가 있는지: True | False | None)."""
        with self._lock:
            snapshot = self._snapshot(env_name, refresh)
            facts = copy.deepcopy(snapshot["facts"])
            facts["prefix_matches"] = self._prefix_matches(snapshot, infra_prefix)
            facts["secrets"] = self._secrets(snapshot, env_name, infra_prefix, typed_secret_names)
        return facts

    def network(self, vpc_id: str) -> dict:
        """→ {"vpc": {"id", "cidrs"}, "subnets": [{"id", "az", "cidr", "route", "selectable"}]}.

        없는 VPC 는 cidrs 와 subnets 가 빈 목록이다. selectable 은 기본 경로가 인터넷 게이트웨이가 아닌 서브넷이다.
        """
        with self._lock:
            now = self._clock()
            cached = self._networks.get(vpc_id)
            if not cached or cached[0] <= now:
                vpcs, subnets = self._vpc_network([vpc_id])
                result = {"vpc": {"id": vpc_id, "cidrs": (vpcs.get(vpc_id) or {}).get("cidrs", [])},
                          "subnets": [{"id": s["id"], "az": s["az"], "cidr": s["cidr"], "route": s["route"],
                                       "selectable": s["route"] in ("nat", "other")} for s in subnets]}
                cached = (now + CACHE_S, result)
                self._networks = {vpc_id: cached}
            return copy.deepcopy(cached[1])

    def target_inventory(self) -> dict:
        """조사 대상 목록(targets.py)을 만들 때 쓰는, 이 계정 · 리전의 DB 리소스 요약.

        → {"clusters": [...], "instances": [...], "replication_groups": [...]}. 주소는 소문자다.
        facts() 의 databases 와 달리 엔진으로 거르지 않고, 클러스터 구성 인스턴스와 읽기 복제 관계까지 담는다:
        모니터링에 등록한 주소가 어느 리소스의 것인지 찾아야 하기 때문이다.
        """
        with self._lock:
            groups = {group.get("DBSubnetGroupName"): group.get("VpcId")
                      for group in self._pages("rds", "describe_db_subnet_groups", "DBSubnetGroups", "Marker")}
            clusters = [{
                "identifier": str(c.get("DBClusterIdentifier") or ""), "engine": str(c.get("Engine") or ""),
                "engine_version": str(c.get("EngineVersion") or ""), "status": str(c.get("Status") or ""),
                "endpoint": str(c.get("Endpoint") or "").lower(), "reader_endpoint": str(c.get("ReaderEndpoint") or "").lower(),
                "port": c.get("Port"), "vpc_id": groups.get(c.get("DBSubnetGroup")),
                "security_group_ids": sorted(g["VpcSecurityGroupId"] for g in c.get("VpcSecurityGroups") or []
                                             if g.get("VpcSecurityGroupId")),
                "members": [{"identifier": str(m.get("DBInstanceIdentifier") or ""), "writer": bool(m.get("IsClusterWriter"))}
                            for m in c.get("DBClusterMembers") or []],
                "tags": {str(t.get("Key")): str(t.get("Value")) for t in c.get("TagList") or []},
            } for c in self._pages("rds", "describe_db_clusters", "DBClusters", "Marker")]
            instances = []
            for d in self._pages("rds", "describe_db_instances", "DBInstances", "Marker"):
                endpoint = d.get("Endpoint") or {}
                instances.append({
                    "identifier": str(d.get("DBInstanceIdentifier") or ""), "engine": str(d.get("Engine") or ""),
                    "engine_version": str(d.get("EngineVersion") or ""), "status": str(d.get("DBInstanceStatus") or ""),
                    "endpoint": str(endpoint.get("Address") or "").lower(), "port": endpoint.get("Port"),
                    "cluster": str(d.get("DBClusterIdentifier") or "") or None,
                    "resource_id": str(d.get("DbiResourceId") or "") or None,
                    "replica_of": str(d.get("ReadReplicaSourceDBInstanceIdentifier")
                                      or d.get("ReadReplicaSourceDBClusterIdentifier") or "") or None,
                    "vpc_id": (d.get("DBSubnetGroup") or {}).get("VpcId"),
                    "security_group_ids": sorted(g["VpcSecurityGroupId"] for g in d.get("VpcSecurityGroups") or []
                                                 if g.get("VpcSecurityGroupId")),
                    "tags": {str(t.get("Key")): str(t.get("Value")) for t in d.get("TagList") or []},
                })
            replication = []
            for g in self._pages("elasticache", "describe_replication_groups", "ReplicationGroups", "Marker"):
                endpoints, nodes = set(), []
                for address in ((g.get("ConfigurationEndpoint") or {}).get("Address"),):
                    endpoints.add(str(address or "").lower())
                for group in g.get("NodeGroups") or []:
                    endpoints.add(str((group.get("PrimaryEndpoint") or {}).get("Address") or "").lower())
                    endpoints.add(str((group.get("ReaderEndpoint") or {}).get("Address") or "").lower())
                    for member in group.get("NodeGroupMembers") or []:
                        nodes.append(str(member.get("CacheClusterId") or ""))
                        endpoints.add(str((member.get("ReadEndpoint") or {}).get("Address") or "").lower())
                port = next((item.get("Port") for item in [g.get("ConfigurationEndpoint") or {},
                             *[(ng.get("PrimaryEndpoint") or {}) for ng in g.get("NodeGroups") or []]] if item.get("Port")), None)
                replication.append({"identifier": str(g.get("ReplicationGroupId") or ""), "status": str(g.get("Status") or ""),
                                    "endpoints": sorted(endpoints - {""}), "port": port,
                                    "nodes": sorted(node for node in nodes if node)})
        return {"clusters": clusters, "instances": instances, "replication_groups": replication}

    def secret_arn(self, name: str) -> str | None:
        """시크릿 이름 → ARN (값은 읽지 않는다). 없으면 None."""
        with self._lock:
            found = self._call("secretsmanager", "describe_secret", missing=("ResourceNotFoundException",), SecretId=name)
        return str(found.get("ARN") or "") or None if found else None

    # ── AWS 호출 ──
    def _client(self, service: str):
        if service not in self._clients:
            self._clients[service] = self.session.client(
                service, region_name=self.region,
                config=Config(connect_timeout=5, read_timeout=20, retries={"max_attempts": 3, "mode": "standard"}))
        return self._clients[service]

    def _call(self, service: str, method: str, *, missing=(), **kwargs):
        """표에 있는 연산 하나를 부른다. missing 에 든 오류 코드는 "없음"(None)으로 돌려준다."""
        operation = OPERATIONS.get((service, method))
        if operation is None:
            raise AwsError("aws:Unknown", "OperationNotAllowed")
        try:
            return getattr(self._client(service), method)(**kwargs)
        except Exception as exc:
            error = _aws_error(operation, exc)
        if error.code in missing:
            return None
        raise error             # except 절 밖에서 올린다: 원래 예외(ARN 이 든 문장)가 따라붙지 않는다

    def _pages(self, service: str, method: str, key: str, token: str, *, limit: int | None = None,
               strict: bool = True, missing=(), **kwargs) -> list | None:
        """이어지는 목록을 끝까지 읽는다. strict 면 쪽수 상한을 넘을 때 오류로 끝낸다."""
        rows, marker = [], None
        for _ in range(limit or MAX_PAGES):
            if marker:
                kwargs[token] = marker
            page = self._call(service, method, missing=missing, **kwargs)
            if page is None:
                return None
            rows.extend(page.get(key) or [])
            marker = page.get(token)
            if not marker:
                return rows
        if strict:
            raise AwsError(OPERATIONS[(service, method)], "TooManyResults")
        return rows

    def _cfn(self, method: str, *args):
        try:
            return getattr(self.cfn, method)(*args)
        except Exception as exc:
            error = _aws_error(CFN_OPERATIONS[method], exc)
        raise error

    # ── 스냅숏 (5초) ──
    def _snapshot(self, env_name: str, refresh: bool) -> dict:
        now = self._clock()
        cached = self._snapshots.get(env_name)
        if cached and not refresh and cached[0] > now:
            return cached[1]
        snapshot = self._build(env_name)
        self._snapshots = {env_name: (self._clock() + CACHE_S, snapshot)}
        return snapshot

    def _build(self, env_name: str) -> dict:
        identity = self._identity()
        self._caller = dict(identity)
        stacks = {key: self._cfn("describe", contract.stack_name(env_name, key))
                  for key in (*contract.MANAGED_KEYS, contract.APPSIGNALS_KEY)}
        exports = self._cfn("exports") or {}
        databases, managed_arns, replication_groups = self._databases()
        every = [db for engine in contract.ENGINES for db in databases[engine]]
        vpcs, subnets = self._vpc_network(sorted({db["vpc_id"] for db in every if db["vpc_id"]}))
        security_groups = self._security_groups(sorted({g for db in every for g in db["security_group_ids"]}))
        secret_rows = self._secret_rows()
        snapshot = {"secret_rows": secret_rows, "managed": {}, "kms": {}, "typed": {},
                    "replication_groups": replication_groups}
        by_arn = {row["arn"]: row for row in secret_rows}
        for engine in contract.ENGINES:
            for db in databases[engine]:
                arn = managed_arns.get((engine, db["identifier"]))
                if not arn:
                    continue
                row = by_arn.get(arn) or self._describe_secret(arn)
                if row:
                    by_arn.setdefault(row["arn"], row)
                    db["managed_master_secret"] = row["name"]
                    snapshot["managed"][row["arn"]] = (engine, row)
        snapshot["facts"] = {
            "identity": identity,
            "region": self.region,
            "stacks": stacks,
            "exports": exports,
            "databases": databases,
            "prefix_matches": {"clusters": [], "instances": [], "replication_groups": []},
            "vpcs": vpcs,
            "subnets": subnets,
            "security_groups": security_groups,
            "secrets": [],
            "amp_workspaces": self._amp_workspaces(),
            **({"own_cluster": own_cluster()} if own_cluster() else {}),      # 통합 호스트에서만 있다
            "alarm_rule": self._alarm_rule(env_name),
            "alarm_rules_enabled": self._alarm_rules_enabled(env_name),
            "running_executions": self._running_executions(env_name, identity),
            "lambda": self._lambda_limits(),
            "agentcore_types_available": self._agentcore_types(),
            "env_secrets": sorted(row["name"] for row in secret_rows if row["name"].startswith(env_name + "/")),
            # 지금 배포된 워크플로에 애플리케이션 분기가 있는지. Application Signals 스택이 있을 때만 읽는다 (그 밖에는
            # 쓰이지 않는다): None = 읽지 않았거나 정의를 읽지 못했다
            "workflow_app_branch": self._workflow_app_branch(env_name, identity)
            if contract.status_group((stacks.get(contract.APPSIGNALS_KEY) or {}).get("status")) != "absent" else None,
            # 서비스 조사 후보: 이 콘솔이 설치한 클러스터에서 Application Signals 에 보고된 서비스. 설치한 클러스터가
            # 없으면 빈 목록, 조회하지 못했으면 None (까닭은 app_services_error 에 "<연산>: <오류 코드>")
            **self._app_services(),
            "fetched_at": _iso(self._clock()),
        }
        return snapshot

    def _identity(self) -> dict:
        response = self._call("sts", "get_caller_identity")
        arn = str(response.get("Arn") or "")
        parts = arn.split(":", 5)
        resource = parts[5] if len(parts) == 6 else ""
        pieces = resource.split("/")
        role_name = pieces[1] if pieces[0] in ("assumed-role", "role") and len(pieces) > 1 else None
        return {"account_id": str(response.get("Account") or ""), "arn": arn, "role_name": role_name,
                "partition": parts[1] if len(parts) == 6 and parts[1] else "aws"}

    # ── 데이터베이스 ──
    def _databases(self):
        clusters = self._pages("rds", "describe_db_clusters", "DBClusters", "Marker")
        instances = self._pages("rds", "describe_db_instances", "DBInstances", "Marker")
        groups = {}
        for group in self._pages("rds", "describe_db_subnet_groups", "DBSubnetGroups", "Marker"):
            groups[group.get("DBSubnetGroupName")] = {
                "vpc_id": group.get("VpcId"),
                "subnet_ids": sorted(s["SubnetIdentifier"] for s in group.get("Subnets") or []
                                     if s.get("SubnetIdentifier"))}
        replication = self._pages("elasticache", "describe_replication_groups", "ReplicationGroups", "Marker")
        databases = {engine: [] for engine in contract.ENGINES}
        managed = {}
        for cluster in clusters:
            engine = _CLUSTER_ENGINES.get(cluster.get("Engine") or "")
            if not engine:
                continue
            group = groups.get(cluster.get("DBSubnetGroup")) or {}
            row = self._database(
                engine, identifier=cluster.get("DBClusterIdentifier"),
                kind="aurora_cluster" if str(cluster.get("Engine")).startswith("aurora-") else "rds_cluster",
                version=cluster.get("EngineVersion"), status=cluster.get("Status"),
                endpoint=cluster.get("Endpoint"), port=cluster.get("Port"), vpc_id=group.get("vpc_id"),
                subnet_ids=group.get("subnet_ids") or [], groups=cluster.get("VpcSecurityGroups"),
                master=cluster.get("MasterUsername"))
            databases[engine].append(row)
            managed[(engine, row["identifier"])] = (cluster.get("MasterUserSecret") or {}).get("SecretArn")
        for instance in instances:
            raw = str(instance.get("Engine") or "")
            if raw.startswith("sqlserver"):
                engine = "sqlserver"
            elif raw in ("postgres", "mysql") and not instance.get("DBClusterIdentifier"):
                engine = _CLUSTER_ENGINES[raw]
            else:
                continue                # Aurora·다중 AZ 클러스터의 구성 인스턴스, 다른 엔진
            group = instance.get("DBSubnetGroup") or {}
            endpoint = instance.get("Endpoint") or {}
            row = self._database(
                engine, identifier=instance.get("DBInstanceIdentifier"), kind="rds_instance",
                version=instance.get("EngineVersion"), status=instance.get("DBInstanceStatus"),
                endpoint=endpoint.get("Address"), port=endpoint.get("Port"), vpc_id=group.get("VpcId"),
                subnet_ids=sorted(s["SubnetIdentifier"] for s in group.get("Subnets") or []
                                  if s.get("SubnetIdentifier")),
                groups=instance.get("VpcSecurityGroups"), master=instance.get("MasterUsername"))
            databases[engine].append(row)
            managed[(engine, row["identifier"])] = (instance.get("MasterUserSecret") or {}).get("SecretArn")
        for engine in contract.ENGINES:
            databases[engine].sort(key=lambda db: db["identifier"])
        ids = sorted(str(g.get("ReplicationGroupId") or "") for g in replication if g.get("ReplicationGroupId"))
        return databases, managed, ids

    @staticmethod
    def _database(engine, *, identifier, kind, version, status, endpoint, port, vpc_id, subnet_ids, groups, master):
        row = {"identifier": str(identifier or ""), "kind": kind, "engine_version": str(version or ""),
               "status": str(status or ""), "endpoint": str(endpoint or ""), "port": port, "vpc_id": vpc_id or None,
               "subnet_ids": list(subnet_ids),
               "security_group_ids": sorted(g["VpcSecurityGroupId"] for g in groups or []
                                            if g.get("VpcSecurityGroupId")),
               "master_username": master or None}
        row["managed_master_secret"] = None
        reasons = []
        default_port = contract.ENGINE_PORTS[engine]
        if engine != "sqlserver" and kind not in ("aurora_cluster", "rds_instance"):
            # Aurora 클러스터와 클러스터가 아닌 RDS 인스턴스는 둘 다 쓸 수 있다. 남는 것은 Aurora 가 아닌 다중 AZ DB 클러스터다
            reasons.append("Aurora 가 아닌 다중 AZ DB 클러스터는 지원하지 않습니다.")
        if row["status"] != "available":
            reasons.append(f"상태가 available 이 아닙니다 ({row['status'] or '알 수 없음'}).")
        if port != default_port:
            reasons.append(f"기본 포트 {default_port} 이 아닙니다 ({port if port is not None else '없음'}).")
        if engine == "postgresql" and kind in ("aurora_cluster", "rds_instance"):
            # 조치 계정의 pg_maintain 은 PostgreSQL 17 부터 있다 (Aurora 든 RDS 든 같다)
            major = major_version(version)
            if major is None or major < contract.POSTGRESQL_MIN_MAJOR:
                reasons.append(f"{'Aurora ' if kind == 'aurora_cluster' else ''}PostgreSQL {contract.POSTGRESQL_MIN_MAJOR} 미만입니다 "
                               f"({row['engine_version'] or '버전 알 수 없음'}).")
        if not row["vpc_id"]:
            reasons.append("VPC 를 확인하지 못했습니다.")
        if not row["endpoint"]:
            reasons.append("엔드포인트가 없습니다.")
        row["eligible"], row["reason"] = not reasons, " ".join(reasons)
        return row

    def _prefix_matches(self, snapshot: dict, infra_prefix: str | None) -> dict:
        """고정 빌드가 대상으로 넣는 것과 같은 범위: Aurora 클러스터, RDS 인스턴스(MySQL · PostgreSQL · SQL Server), 복제 그룹."""
        if not infra_prefix:
            return {"clusters": [], "instances": [], "replication_groups": []}
        databases = snapshot["facts"]["databases"]
        clusters = [db["identifier"] for engine in ("postgresql", "mysql") for db in databases[engine]
                    if db["kind"] == "aurora_cluster" and db["identifier"].startswith(infra_prefix)]
        instances = [db["identifier"] for engine in contract.ENGINES for db in databases[engine]
                     if db["kind"] == "rds_instance" and db["identifier"].startswith(infra_prefix)]
        groups = [name for name in snapshot["replication_groups"] if name.startswith(infra_prefix)]
        return {"clusters": sorted(clusters), "instances": sorted(instances), "replication_groups": sorted(groups)}

    # ── 네트워크 ──
    def _vpc_network(self, vpc_ids: list[str]):
        """→ ({vpc_id: {"cidrs"}}, [{id, vpc_id, az, cidr, route}]) — 주어진 VPC 의 모든 서브넷."""
        if not vpc_ids:
            return {}, []
        filters = [{"Name": "vpc-id", "Values": list(vpc_ids)}]
        vpcs = {}
        for vpc in self._pages("ec2", "describe_vpcs", "Vpcs", "NextToken", Filters=filters):
            cidrs = [a.get("CidrBlock") for a in vpc.get("CidrBlockAssociationSet") or []
                     if a.get("CidrBlock") and (a.get("CidrBlockState") or {}).get("State", "associated") == "associated"]
            if not cidrs and vpc.get("CidrBlock"):
                cidrs = [vpc["CidrBlock"]]
            vpcs[vpc.get("VpcId")] = {"cidrs": cidrs}
        tables = self._pages("ec2", "describe_route_tables", "RouteTables", "NextToken", Filters=filters)
        by_subnet, main = {}, {}
        for table in tables:
            route = classify_route(table.get("Routes"))
            for association in table.get("Associations") or []:
                if association.get("SubnetId"):
                    by_subnet[association["SubnetId"]] = route
                elif association.get("Main"):
                    main[table.get("VpcId")] = route
        subnets = []
        for subnet in self._pages("ec2", "describe_subnets", "Subnets", "NextToken", Filters=filters):
            subnet_id, vpc_id = subnet.get("SubnetId"), subnet.get("VpcId")
            subnets.append({"id": subnet_id, "vpc_id": vpc_id, "az": subnet.get("AvailabilityZone"),
                            "cidr": subnet.get("CidrBlock"),
                            "route": by_subnet.get(subnet_id) or main.get(vpc_id) or "none"})
        subnets.sort(key=lambda s: str(s["id"]))
        return vpcs, subnets

    def _security_groups(self, group_ids: list[str]) -> dict:
        if not group_ids:
            return {}
        rows = self._pages("ec2", "describe_security_groups", "SecurityGroups", "NextToken",
                           Filters=[{"Name": "group-id", "Values": list(group_ids)}])
        return {g.get("GroupId"): {"ingress": ingress_rules(g.get("IpPermissions"))} for g in rows}

    # ── 시크릿 (이름과 메타데이터만) ──
    @staticmethod
    def _secret_row(raw: dict) -> dict:
        """AWS 응답에서 쓰는 다섯 값만 꺼낸다. 설명·태그·버전은 여기서 버린다."""
        return {"name": str(raw.get("Name") or ""), "arn": str(raw.get("ARN") or ""),
                "kms_key": raw.get("KmsKeyId") or None, "deleted": bool(raw.get("DeletedDate")),
                "owning_service": raw.get("OwningService") or None}

    def _secret_rows(self) -> list[dict]:
        rows = self._pages("secretsmanager", "list_secrets", "SecretList", "NextToken",
                           IncludePlannedDeletion=True, MaxResults=100)
        return [row for row in (self._secret_row(raw) for raw in rows) if row["name"] and row["arn"]]

    def _describe_secret(self, secret_id: str) -> dict | None:
        raw = self._call("secretsmanager", "describe_secret", missing=("ResourceNotFoundException",),
                         SecretId=secret_id)
        row = self._secret_row(raw) if raw else None
        return row if row and row["name"] and row["arn"] else None

    def _kms(self, snapshot: dict, key_id: str | None) -> str:
        """"default" | "aws-managed" | "customer". 키 정책이 조회를 막거나 키가 없으면 고객 관리 키로 본다 (막는 쪽)."""
        if not key_id or key_id == DEFAULT_SECRET_KEY:
            return "default"
        cache = snapshot["kms"]
        if key_id not in cache:
            response = self._call("kms", "describe_key", missing=_KMS_UNREADABLE, KeyId=key_id)
            manager = ((response or {}).get("KeyMetadata") or {}).get("KeyManager")
            cache[key_id] = "aws-managed" if manager == "AWS" else "customer"
        return cache[key_id]

    def _secrets(self, snapshot: dict, env_name: str, infra_prefix: str | None, typed_secret_names) -> list[dict]:
        databases = snapshot["facts"]["databases"]
        out, listed = [], set()

        def add(row: dict, source: str, engine: str | None) -> None:
            listed.add(row["name"])
            out.append({"name": row["name"], "arn": row["arn"], "kms": self._kms(snapshot, row["kms_key"]),
                        "deleted": row["deleted"], "owning_service": row["owning_service"], "source": source,
                        "engine": engine})

        for engine, row in snapshot["managed"].values():
            if contract.secret_name_allowed(row["name"], env_name):
                add(row, "rds-managed", engine)
        for row in snapshot["secret_rows"]:
            name = row["name"]
            if name in listed or not contract.secret_name_allowed(name, env_name):
                continue
            if str(row["owning_service"] or "").lower() == "rds":
                add(row, "rds-owned", None)
                continue
            match = _NAMED_SECRET_RE.fullmatch(name)
            if not match:
                continue
            prefix, engine = match.group(1), match.group(2)
            if prefix == infra_prefix or any(db["identifier"].startswith(prefix) for db in databases[engine]):
                add(row, "named", engine)
        typed = [name for name in dict.fromkeys(typed_secret_names or ())
                 if isinstance(name, str) and name not in listed and contract.secret_name_allowed(name, env_name)]
        for name in typed[:MAX_TYPED_SECRETS]:
            if name not in snapshot["typed"]:
                snapshot["typed"][name] = self._describe_secret(name)
            row = snapshot["typed"][name]
            if row and row["name"] == name:
                add(row, "typed", None)
        engines = {engine: index for index, engine in enumerate(contract.ENGINES)}
        out.sort(key=lambda s: (engines.get(s["engine"], len(engines)), _SOURCE_ORDER[s["source"]], s["name"]))
        return out

    # ── 나머지 ──
    def _amp_workspaces(self) -> list[dict]:
        """API 가 준 순서를 지킨다: 콘솔은 별칭이 접두사로 시작하는 첫 워크스페이스를 쓴다."""
        rows = self._pages("amp", "list_workspaces", "workspaces", "nextToken")
        return [{"id": w.get("workspaceId"), "alias": w.get("alias") or "",
                 "status": (w.get("status") or {}).get("statusCode") or "", **_mirror_of(w)}
                for w in rows if w.get("workspaceId")]

    def _alarm_rule(self, env_name: str) -> dict | None:
        name = env_name + ALARM_RULE_SUFFIX
        rule = self._call("events", "describe_rule", missing=("ResourceNotFoundException",), Name=name)
        return {"name": name, "state": str(rule.get("State") or "")} if rule else None

    def _alarm_rules_enabled(self, env_name: str) -> list[str]:
        own = env_name + ALARM_RULE_SUFFIX
        rules = self._pages("events", "list_rules", "Rules", "NextToken", Limit=100)
        return sorted(str(r.get("Name")) for r in rules
                      if str(r.get("Name") or "").endswith(ALARM_RULE_SUFFIX) and r.get("Name") != own
                      and r.get("State") != "DISABLED")

    def _state_machine_arn(self, env_name: str, identity: dict) -> str:
        return ":".join(["arn", identity["partition"], "states", self.region, identity["account_id"], "stateMachine",
                         env_name + STATE_MACHINE_SUFFIX])

    def _workflow_app_branch(self, env_name: str, identity: dict) -> bool | None:
        """지금 배포된 <ENV>-incident 에 애플리케이션 분기가 있는지: True | False | None (정의를 읽지 못함).

        상태 머신이 없으면 분기도 없다 (False). 정의의 내용은 돌려주지도 기억하지도 않는다.
        """
        response = self._call("stepfunctions", "describe_state_machine", missing=("StateMachineDoesNotExist",),
                              stateMachineArn=self._state_machine_arn(env_name, identity))
        if response is None:
            return False
        return has_app_branch(response.get("definition"))

    def _app_services(self) -> dict:
        """→ {"app_services": [{"environment": "eks:<클러스터>/<네임스페이스>", "services": [이름]}] | None,
              "app_services_error": "<연산>: <오류 코드>" (조회하지 못했을 때만)}.

        이 조회가 실패해도 나머지 Facts 는 그대로 만든다: 서비스 조사는 선택 기능이다.
        """
        cluster = own_cluster()
        if not cluster:
            return {"app_services": []}
        prefix = f"eks:{cluster}/"
        end = datetime.fromtimestamp(self._clock(), timezone.utc)
        try:
            rows = self._pages("application-signals", "list_services", "ServiceSummaries", "NextToken",
                               limit=APP_SERVICE_PAGES, strict=False,
                               StartTime=end - timedelta(hours=APP_SERVICE_HOURS), EndTime=end, MaxResults=100)
        except AwsError as error:
            return {"app_services": None, "app_services_error": error.text}
        found: dict = {}
        for summary in rows or []:
            key = summary.get("KeyAttributes") if isinstance(summary, dict) else None
            if not isinstance(key, dict) or key.get("Type") != "Service":
                continue
            name, environment = key.get("Name"), key.get("Environment")
            if not isinstance(name, str) or not isinstance(environment, str) or not environment.startswith(prefix):
                continue      # 다른 클러스터, 계정 수준 리소스
            if not contract.APP_ENVIRONMENT_RE.fullmatch(environment) or not _instrumented(summary):
                continue      # 자동 발견만 된 워크로드(coredns 등)는 계측된 서비스가 아니다
            found.setdefault(environment, set()).add(name)
        return {"app_services": [{"environment": environment, "services": sorted(names)}
                                 for environment, names in sorted(found.items())]}

    def _running_executions(self, env_name: str, identity: dict) -> int | None:
        arn = self._state_machine_arn(env_name, identity)
        rows = self._pages("stepfunctions", "list_executions", "executions", "nextToken",
                           limit=MAX_EXECUTION_PAGES, strict=False, missing=("StateMachineDoesNotExist",),
                           stateMachineArn=arn, statusFilter="RUNNING", maxResults=1000)
        return None if rows is None else len(rows)

    def _lambda_limits(self) -> dict:
        response = self._call("lambda", "get_account_settings")
        return {"unreserved_concurrency": (response.get("AccountLimit") or {}).get("UnreservedConcurrentExecutions")}

    def _agentcore_types(self) -> bool:
        for type_name in AGENTCORE_TYPES:
            found = self._call("cloudformation", "describe_type", missing=("TypeNotFoundException",),
                               Type="RESOURCE", TypeName=type_name)
            if found is None:
                return False
        return True
