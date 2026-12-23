#!/usr/bin/env python3
"""Connect selected DB networks before granting access from the EKS node group."""
import argparse
import json
from pathlib import Path
import time

import boto3
from botocore.exceptions import ClientError
import yaml


def record(folder, name, line):
    path = folder / name
    existing = set(path.read_text().splitlines()) if path.exists() else set()
    if line not in existing:
        with path.open("a") as stream:
            stream.write(line + "\n")


def ensure_route(ec2, table, cidr, peer, state):
    route = next((r for r in table["Routes"] if r.get("DestinationCidrBlock") == cidr), None)
    if route:
        if route.get("VpcPeeringConnectionId") != peer or route.get("State") == "blackhole":
            raise ValueError(f"{table['RouteTableId']}의 {cidr} 경로가 다른 연결을 사용합니다. 기존 경로를 확인하세요.")
        return
    if not ec2.create_route(RouteTableId=table["RouteTableId"], DestinationCidrBlock=cidr,
                           VpcPeeringConnectionId=peer)["Return"]:
        raise ValueError("VPC 피어링 경로를 만들지 못했습니다.")
    record(state, "routes-created", f"{table['RouteTableId']}|{cidr}|{peer}")


def ensure_peer(ec2, hub, target, config, state):
    if hub == target:
        return
    vpcs = {v["VpcId"]: v for v in ec2.describe_vpcs(VpcIds=[hub, target])["Vpcs"]}
    if any(v.get("OwnerId") != config["aws_account_id"] for v in vpcs.values()):
        raise ValueError("자동 피어링은 같은 계정의 VPC를 선택하세요. 멀티 계정 연결은 대상 계정에서도 구성해야 합니다.")
    candidates = []
    for page in ec2.get_paginator("describe_vpc_peering_connections").paginate(
            Filters=[{"Name": "status-code", "Values": [
                "initiating-request", "pending-acceptance", "provisioning", "active"]}]):
        candidates.extend(p for p in page["VpcPeeringConnections"]
                          if {p["RequesterVpcInfo"]["VpcId"], p["AccepterVpcInfo"]["VpcId"]} == {hub, target})
    if len(candidates) > 1:
        raise ValueError(f"{hub} ↔ {target} 사이에 여러 피어링이 있습니다. 사용할 연결을 정리한 뒤 다시 실행하세요.")
    if candidates:
        peer = candidates[0]
        print(f"[INFO] 기존 VPC 피어링 재사용: {peer['VpcPeeringConnectionId']}", flush=True)
    else:
        peer = ec2.create_vpc_peering_connection(VpcId=hub, PeerVpcId=target, TagSpecifications=[{
            "ResourceType": "vpc-peering-connection", "Tags": [
                {"Key": "Project", "Value": config["project_name"]},
                {"Key": "ManagedBy", "Value": "db-monitoring-platform"}]}])["VpcPeeringConnection"]
        record(state, "vpc-peering-ids", peer["VpcPeeringConnectionId"])
    peer_id = peer["VpcPeeringConnectionId"]
    accepted = False
    deadline = time.monotonic() + 120
    while True:
        status = ec2.describe_vpc_peering_connections(
            VpcPeeringConnectionIds=[peer_id])["VpcPeeringConnections"][0]["Status"]["Code"]
        if status == "active":
            break
        # Create can return initiating-request before acceptance becomes possible.
        # Observe that transition instead of only inspecting the create response.
        if status == "pending-acceptance" and not accepted:
            ec2.accept_vpc_peering_connection(VpcPeeringConnectionId=peer_id)
            accepted = True
        if status not in {"initiating-request", "pending-acceptance", "provisioning"}:
            raise ValueError(f"VPC 피어링 {peer_id}: {status}")
        if time.monotonic() >= deadline:
            raise ValueError(f"VPC 피어링 활성화 대기 시간 초과: {peer_id} ({status})")
        time.sleep(3)
    for source, destination in ((hub, target), (target, hub)):
        for page in ec2.get_paginator("describe_route_tables").paginate(
                Filters=[{"Name": "vpc-id", "Values": [source]}]):
            for table in page["RouteTables"]:
                ensure_route(ec2, table, vpcs[destination]["CidrBlock"], peer_id, state)
    ec2.modify_vpc_peering_connection_options(VpcPeeringConnectionId=peer_id,
        RequesterPeeringConnectionOptions={"AllowDnsResolutionFromRemoteVpc": True},
        AccepterPeeringConnectionOptions={"AllowDnsResolutionFromRemoteVpc": True})
    print(f"[INFO] VPC 피어링 active·양방향 경로·DNS 확인: {peer_id}", flush=True)


def attached_ports(session, groups):
    """Ports of the RDS/Aurora/ElastiCache resources that use each security group.

    A selected group gets only the ports its own databases listen on. A group with
    no such resource (self-managed DB, lookup not permitted) is absent from the result
    and the caller falls back to the ports of the configured databases."""
    found = {}
    wanted = set(groups)

    def add(ids, port):
        if port:
            for group in wanted.intersection(ids):
                found.setdefault(group, set()).add(int(port))
    try:
        rds = session.client("rds")
        for page in rds.get_paginator("describe_db_instances").paginate():
            for db in page["DBInstances"]:
                add([g["VpcSecurityGroupId"] for g in db.get("VpcSecurityGroups", [])],
                    (db.get("Endpoint") or {}).get("Port") or db.get("DbInstancePort"))
        for page in rds.get_paginator("describe_db_clusters").paginate():
            for db in page["DBClusters"]:
                add([g["VpcSecurityGroupId"] for g in db.get("VpcSecurityGroups", [])], db.get("Port"))
        cache = session.client("elasticache")
        for page in cache.get_paginator("describe_cache_clusters").paginate(ShowCacheNodeInfo=True):
            for db in page["CacheClusters"]:
                nodes = db.get("CacheNodes") or [{}]
                add([g["SecurityGroupId"] for g in db.get("SecurityGroups", [])],
                    (db.get("ConfigurationEndpoint") or nodes[0].get("Endpoint") or {}).get("Port"))
    except ClientError as error:
        print(f"[WARN] 보안 그룹별 DB 포트 조회 실패, 설정한 DB 포트를 사용합니다: "
              f"{error.response['Error']['Code']}", flush=True)
        return {}
    return found


def configure(session, config, state):
    identity = session.client("sts").get_caller_identity()
    if identity["Account"] != config["aws_account_id"]:
        raise ValueError("네트워크 적용 계정과 설정 계정이 다릅니다.")
    cluster = session.client("eks").describe_cluster(name=config["eks"]["cluster_name"])["cluster"]
    hub = cluster["resourcesVpcConfig"]["vpcId"]
    group = cluster["resourcesVpcConfig"]["clusterSecurityGroupId"]
    ec2 = session.client("ec2")
    network = config["network"]
    state.mkdir(parents=True, exist_ok=True)
    # Referencing a peer security group is valid only AFTER peering is active.
    if network.get("create_vpc_peering"):
        for target in dict.fromkeys(network.get("db_vpc_ids") or []):
            ensure_peer(ec2, hub, target, config, state)
    ports = sorted({int(db["port"]) for engine, dbs in config["databases"].items()
                    if engine != "dynamodb" for db in (dbs or [])})
    targets = list(dict.fromkeys(network.get("db_security_group_ids") or []))
    by_group = attached_ports(session, targets) if targets else {}
    for target in targets:
        for port in sorted(by_group.get(target) or ports):
            try:
                result = ec2.authorize_security_group_ingress(GroupId=target, IpPermissions=[{
                    "IpProtocol": "tcp", "FromPort": port, "ToPort": port,
                    "UserIdGroupPairs": [{"GroupId": group}]}])
            except ClientError as error:
                if error.response["Error"]["Code"] != "InvalidPermission.Duplicate":
                    raise
                print(f"[INFO] 기존 DB 접근 규칙 유지: {target} tcp/{port}", flush=True)
            else:
                for rule in result.get("SecurityGroupRules", []):
                    record(state, "sg-rules-created", f"{target}|{rule['SecurityGroupRuleId']}")
                print(f"[INFO] DB 접근 규칙 추가: {target} tcp/{port} ← {group}", flush=True)
    print("[INFO] 네트워크 설정 적용 완료. DB 통신은 후속 지표 검증에서 확인합니다.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    config = yaml.safe_load(args.config.read_text())
    configure(boto3.Session(region_name=config["aws_region"]), config, args.state_dir)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"[ERROR] 네트워크 설정 실패: {error}") from None
