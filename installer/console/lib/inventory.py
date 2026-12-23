"""계정 안의 선택지를 읽어 온다 (읽기 전용): 리전 정보, VPC·서브넷·보안 그룹, EKS 클러스터, DB 후보, 암호(이름만).

auto-discovery/discovery.sh와 같은 API를 쓴다(describe-db-clusters/instances, describe-replication-groups,
dynamodb list-tables). Secrets Manager는 ListSecrets(메타데이터)만 부르고 값은 절대 읽지 않는다.
"""
import re
from concurrent.futures import ThreadPoolExecutor

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

ERRORS = (BotoCoreError, ClientError)
# describe-db-* Engine → 콘솔 엔진
RDS_ENGINES = {"aurora-mysql": "aurora-mysql", "mysql": "aurora-mysql", "aurora-postgresql": "aurora-postgresql",
               "postgres": "aurora-postgresql", "sqlserver-ee": "sqlserver", "sqlserver-se": "sqlserver",
               "sqlserver-ex": "sqlserver", "sqlserver-web": "sqlserver", "oracle-ee": "oracle", "oracle-se2": "oracle",
               "oracle-ee-cdb": "oracle", "oracle-se2-cdb": "oracle"}


def suggest_name(identifier):
    """DB 식별자 → 쿠버네티스 이름으로 쓸 수 있는 이름."""
    s = re.sub(r"[^a-z0-9-]+", "-", identifier.lower()).strip("-")
    if len(s) > 40:   # 40자를 넘으면 단어 경계에서 자른다 (중간에서 잘린 이름 방지)
        s = s[:41].rsplit("-", 1)[0]
    return s.rstrip("-") or "db"


def _tag(tags, key):
    return next((t.get("Value") for t in tags or [] if t.get("Key") == key), None)


def _pages(client, op, key, **kw):
    out = []
    for page in client.get_paginator(op).paginate(**kw):
        out.extend(page.get(key) or [])
    return out


def identity(session):
    sts = session.client("sts")
    who = sts.get_caller_identity()
    return {"account": who["Account"], "arn": who["Arn"], "region": session.region_name}


def network(session):
    ec2 = session.client("ec2")
    vpcs = [{"id": v["VpcId"], "cidr": v.get("CidrBlock"), "name": _tag(v.get("Tags"), "Name") or "",
             "default": v.get("IsDefault", False)} for v in _pages(ec2, "describe_vpcs", "Vpcs")]
    # 프라이빗 판정: 라우트 테이블에 인터넷 게이트웨이(igw-) 기본 경로가 없고 NAT 경로가 있으면 private
    rts = _pages(ec2, "describe_route_tables", "RouteTables")
    main_rt = {}
    sub_rt = {}
    for rt in rts:
        for a in rt.get("Associations") or []:
            if a.get("Main"):
                main_rt[rt["VpcId"]] = rt
            elif a.get("SubnetId"):
                sub_rt[a["SubnetId"]] = rt

    def kind(subnet):
        rt = sub_rt.get(subnet["SubnetId"]) or main_rt.get(subnet["VpcId"]) or {}
        gw = [r for r in rt.get("Routes") or []
              if r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("State") != "blackhole"]
        if any((r.get("GatewayId") or "").startswith("igw-") for r in gw):
            return "public"
        if any(r.get("NatGatewayId") or r.get("TransitGatewayId") or r.get("NetworkInterfaceId") for r in gw):
            return "private"
        return "isolated"

    subnets = [{"id": s["SubnetId"], "vpc_id": s["VpcId"], "az": s["AvailabilityZone"], "cidr": s["CidrBlock"],
                "name": _tag(s.get("Tags"), "Name") or "", "kind": kind(s)}
               for s in _pages(ec2, "describe_subnets", "Subnets")]
    sgs = [{"id": g["GroupId"], "vpc_id": g["VpcId"], "name": g.get("GroupName", ""), "description": g.get("Description", "")}
           for g in _pages(ec2, "describe_security_groups", "SecurityGroups")]
    return {"vpcs": vpcs, "subnets": subnets, "security_groups": sgs}


def eks_clusters(session):
    eks = session.client("eks")
    out = []
    for name in _pages(eks, "list_clusters", "clusters"):
        try:
            c = eks.describe_cluster(name=name)["cluster"]
        except ERRORS:
            continue
        vpc = c.get("resourcesVpcConfig") or {}
        out.append({"name": name, "version": c.get("version"), "status": c.get("status"),
                    "vpc_id": vpc.get("vpcId"), "subnet_ids": vpc.get("subnetIds") or [],
                    "endpoint_public": vpc.get("endpointPublicAccess"),
                    "oidc": bool(((c.get("identity") or {}).get("oidc") or {}).get("issuer"))})
    return out


def eks_options(session, subnet_ids=(), vpc_id=""):
    """Fresh AWS choices for new Linux monitoring nodes; never infer AZ offerings."""
    subnet_ids = sorted(set(subnet_ids))
    if len(subnet_ids) > 16 or any(not re.fullmatch(r"subnet-[0-9a-f]+", x) for x in subnet_ids):
        raise ValueError("서브넷 ID 형식을 확인하세요.")
    config = Config(connect_timeout=4, read_timeout=12, retries={"mode": "standard", "total_max_attempts": 2})
    eks = session.client("eks", config=config)
    ec2 = session.client("ec2", config=config)

    def versions():
        rows = []
        for v in _pages(eks, "describe_cluster_versions", "clusterVersions"):
            status = v.get("versionStatus") or v.get("status", "").upper().replace("-", "_")
            if status not in {"STANDARD_SUPPORT", "EXTENDED_SUPPORT"}:
                continue
            rows.append({"version": v["clusterVersion"], "status": status, "default": v.get("defaultVersion", False),
                         "standard_support_end": v.get("endOfStandardSupportDate"),
                         "extended_support_end": v.get("endOfExtendedSupportDate")})
        return sorted(rows, key=lambda v: tuple(map(int, v["version"].split("."))), reverse=True)

    def instances():
        azs = []
        if subnet_ids:
            subnets = ec2.describe_subnets(SubnetIds=subnet_ids)["Subnets"]
            if {s["SubnetId"] for s in subnets} != set(subnet_ids):
                raise ValueError("선택한 서브넷을 모두 찾지 못했습니다.")
            if not vpc_id or any(s["VpcId"] != vpc_id for s in subnets):
                raise ValueError("선택한 VPC에 속한 서브넷을 고르세요.")
            azs = sorted({s["AvailabilityZone"] for s in subnets})
        filters = [
            {"Name": "processor-info.supported-architecture", "Values": ["x86_64"]},
            {"Name": "supported-virtualization-type", "Values": ["hvm"]},
            {"Name": "supported-root-device-type", "Values": ["ebs"]},
            {"Name": "hypervisor", "Values": ["nitro"]},
            {"Name": "bare-metal", "Values": ["false"]},
            {"Name": "instance-type", "Values": ["m*", "c*", "r*", "t*"]},
        ]
        types = _pages(ec2, "describe_instance_types", "InstanceTypes", Filters=filters)
        offered = {}
        kwargs = {"LocationType": "availability-zone" if azs else "region"}
        if azs:
            kwargs["Filters"] = [{"Name": "location", "Values": azs}]
        for item in _pages(ec2, "describe_instance_type_offerings", "InstanceTypeOfferings", **kwargs):
            offered.setdefault(item["InstanceType"], set()).add(item["Location"])
        rows = []
        for t in types:
            name = t["InstanceType"]
            cpu, memory = t["VCpuInfo"]["DefaultVCpus"], t["MemoryInfo"]["SizeInMiB"] / 1024
            # Exporter images currently target amd64. Keep tiny/bare-metal and
            # accelerated instances out of this monitoring-node selector.
            if cpu < 2 or memory < 8 or name not in offered or (azs and not set(azs) <= offered[name]):
                continue
            rows.append({"type": name, "vcpu": cpu, "memory_gib": memory, "architecture": "x86_64",
                         "burstable": t.get("BurstablePerformanceSupported", False),
                         "current_generation": t.get("CurrentGeneration", False)})
        return sorted(rows, key=lambda t: (t["vcpu"], t["memory_gib"], t["type"])), azs

    with ThreadPoolExecutor(max_workers=2) as pool:
        version_future, instance_future = pool.submit(versions), pool.submit(instances)
        version_rows = version_future.result()
        instance_rows, azs = instance_future.result()
    preferred = sorted(instance_rows, key=lambda t: not t["current_generation"])
    baseline = next((t["type"] for t in preferred
                     if t["type"].startswith("m") and t["vcpu"] == 2 and t["memory_gib"] == 8), "")
    return {"region": session.region_name, "versions": version_rows, "instance_types": instance_rows,
            "default_instance_type": baseline,
            "availability_zones": azs, "subnet_ids": subnet_ids}


def validate_eks_options(draft, options):
    """Reject stale or forged values before creating any resources."""
    errors = []
    eks = draft["eks"]
    if eks.get("version") not in {v["version"] for v in options["versions"]}:
        errors.append({"field": "eks.version", "message": "이 리전에서 지원하는 쿠버네티스 버전을 목록에서 고르세요."})
    if eks.get("node_instance_type") not in {t["type"] for t in options["instance_types"]}:
        errors.append({"field": "eks.node_instance_type", "message": "선택한 모든 서브넷의 가용 영역에서 제공되는 노드 인스턴스 타입을 고르세요."})
    if len(options["availability_zones"]) < 2:
        errors.append({"field": "eks.subnet_ids", "message": "서로 다른 가용 영역의 서브넷을 2개 이상 고르세요."})
    return errors


def validate_existing_eks_options(draft, cluster, nodegroup):
    """Creation settings cannot be applied by a deployment that skips EKS."""
    requested = draft["eks"]
    actual = {
        "version": cluster["version"],
        "vpc_id": cluster["resourcesVpcConfig"]["vpcId"],
        "subnet_ids": sorted(cluster["resourcesVpcConfig"]["subnetIds"]),
        "node_instance_type": nodegroup["instanceTypes"],
        "node_count": nodegroup["scalingConfig"]["desiredSize"],
        "node_min": nodegroup["scalingConfig"]["minSize"],
        "node_max": nodegroup["scalingConfig"]["maxSize"],
    }
    labels = {"version": "Kubernetes 버전", "vpc_id": "VPC", "subnet_ids": "서브넷",
              "node_instance_type": "노드 타입", "node_count": "기본 노드 수",
              "node_min": "최소 노드 수", "node_max": "최대 노드 수"}
    errors = []
    for key, value in actual.items():
        selected = requested.get(key)
        if key.startswith("node_") and key != "node_instance_type":
            selected = int(selected)
        elif key == "subnet_ids":
            selected = sorted(selected or [])
        elif key == "node_instance_type":
            selected = [selected]
        if selected != value:
            errors.append({"field": f"eks.{key}", "message":
                           f"이미 생성된 EKS의 {labels[key]}({value})와 선택값이 다릅니다. "
                           "재배포는 EKS 생성 설정을 변경하지 않습니다. 기존 값을 사용하거나 "
                           "'기존 클러스터 사용'을 선택해 현재 EKS에 모니터링을 배포하세요."})
    return errors


def databases(session):
    """RDS·Aurora·ElastiCache 후보. 클러스터에 속한 인스턴스는 클러스터 한 줄로 묶는다(exporter는 writer 엔드포인트로)."""
    rds = session.client("rds")
    out, errors = [], []
    in_cluster = set()
    try:
        for c in _pages(rds, "describe_db_clusters", "DBClusters"):
            eng = RDS_ENGINES.get(c.get("Engine"))
            if not eng or not c.get("Endpoint"):
                continue
            for m in c.get("DBClusterMembers") or []:
                in_cluster.add(m["DBInstanceIdentifier"])
            out.append({"kind": "rds-cluster", "id": c["DBClusterIdentifier"], "engine": eng,
                        "engine_version": c.get("EngineVersion"), "endpoint": c["Endpoint"], "port": c.get("Port"),
                        "status": c.get("Status"), "members": len(c.get("DBClusterMembers") or []),
                        "vpc_security_groups": [g["VpcSecurityGroupId"] for g in c.get("VpcSecurityGroups") or []],
                        "master_username": c.get("MasterUsername"), "suggested_name": suggest_name(c["DBClusterIdentifier"])})
        for i in _pages(rds, "describe_db_instances", "DBInstances"):
            eng = RDS_ENGINES.get(i.get("Engine"))
            if not eng or i["DBInstanceIdentifier"] in in_cluster or not i.get("Endpoint"):
                continue
            ep = i["Endpoint"]
            out.append({"kind": "rds-instance", "id": i["DBInstanceIdentifier"], "engine": eng,
                        "engine_version": i.get("EngineVersion"), "endpoint": ep.get("Address"), "port": ep.get("Port"),
                        "status": i.get("DBInstanceStatus"),
                        "vpc_security_groups": [g["VpcSecurityGroupId"] for g in i.get("VpcSecurityGroups") or []],
                        "master_username": i.get("MasterUsername"), "vpc_id": (i.get("DBSubnetGroup") or {}).get("VpcId"),
                        "service_name": i.get("DBName") if eng == "oracle" else None,
                        "suggested_name": suggest_name(i["DBInstanceIdentifier"])})
    except ERRORS as e:
        errors.append(f"RDS: {e}")
    try:
        ec = session.client("elasticache")
        nodes = {n["CacheClusterId"]: n for n in _pages(ec, "describe_cache_clusters", "CacheClusters")}
        for g in _pages(ec, "describe_replication_groups", "ReplicationGroups"):
            if g.get("ClusterEnabled"):
                ep = g.get("ConfigurationEndpoint") or {}
            else:
                ep = ((g.get("NodeGroups") or [{}])[0].get("PrimaryEndpoint")) or {}
            if not ep.get("Address"):
                continue
            members = [nodes[n] for n in g.get("MemberClusters", []) if n in nodes]
            security_groups = sorted({sg["SecurityGroupId"] for n in members
                                      for sg in n.get("SecurityGroups", [])})
            out.append({"kind": "elasticache", "id": g["ReplicationGroupId"], "engine": "redis",
                        "engine_version": next((n.get("EngineVersion") for n in members), g.get("Engine")),
                        "endpoint": ep["Address"], "port": ep.get("Port"),
                        "status": g.get("Status"), "tls": bool(g.get("TransitEncryptionEnabled")),
                        "auth": bool(g.get("AuthTokenEnabled")), "cluster_mode": bool(g.get("ClusterEnabled")),
                        "vpc_security_groups": security_groups,
                        "suggested_name": suggest_name(g["ReplicationGroupId"])})
    except ERRORS as e:
        errors.append(f"ElastiCache: {e}")
    tables = 0
    try:
        tables = len(_pages(session.client("dynamodb"), "list_tables", "TableNames"))
    except ERRORS as e:
        errors.append(f"DynamoDB: {e}")
    return {"databases": out, "dynamodb_tables": tables, "errors": errors}


def secrets(session):
    """Secrets Manager 비밀 목록 — 이름·ARN·설명·태그만 (ListSecrets). 값(GetSecretValue)은 읽지 않는다."""
    sm = session.client("secretsmanager")
    return [{"name": s["Name"], "arn": s["ARN"], "description": s.get("Description", ""),
             "last_changed": s.get("LastChangedDate")}
            for s in _pages(sm, "list_secrets", "SecretList")]


def identity_center_groups(session):
    """AMG 권한용 IAM Identity Center 그룹 (없으면 빈 목록, enabled=False)."""
    try:
        inst = session.client("sso-admin").list_instances().get("Instances") or []
    except ERRORS as error:
        return {"enabled": None, "groups": [], "error": f"Identity Center 상태를 조회하지 못했습니다: {error}"}
    if not inst:
        return {"enabled": False, "groups": []}
    try:
        ids = session.client("identitystore")
        groups = _pages(ids, "list_groups", "Groups", IdentityStoreId=inst[0]["IdentityStoreId"])
        return {"enabled": True, "groups": [{"id": g["GroupId"], "name": g.get("DisplayName", "")} for g in groups]}
    except ERRORS as error:
        return {"enabled": True, "groups": [], "error": f"Identity Center 그룹을 조회하지 못했습니다: {error}"}
