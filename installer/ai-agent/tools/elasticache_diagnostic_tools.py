"""
ElastiCache (Valkey/Redis) Diagnostic Tools (CloudWatch 전용)

ElastiCache의 CloudWatch 메트릭을 활용한 진단 도구.
DB에 직접 연결하지 않습니다 (Tier 1 전용).
redis_exporter 메트릭은 Prometheus에서 수집합니다.

참고: https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/CacheMetrics.html
"""

import json
import os
from datetime import datetime, timedelta, timezone

import boto3
from strands import tool


def _get_cw_client():
    return boto3.client("cloudwatch", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))

def _get_ec_client():
    return boto3.client("elasticache", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


@tool
def list_elasticache_clusters() -> dict:
    """현재 리전의 ElastiCache 클러스터(Valkey/Redis) 목록을 조회합니다."""
    ec = _get_ec_client()
    clusters = []
    try:
        # Replication Groups (클러스터 모드)
        # paginator 사용 — Replication Group이 많은 환경에서 누락 방지
        rg_paginator = ec.get_paginator("describe_replication_groups")
        for page in rg_paginator.paginate():
          for rg in page.get("ReplicationGroups", []):
            clusters.append({
                "replication_group_id": rg["ReplicationGroupId"],
                "status": rg["Status"],
                "description": rg.get("Description", ""),
                # [FullScan3x B4-S06] engine 자리에 노드타입을 넣던 오류 교정. Engine(redis/valkey)과 노드타입 분리.
                "engine": rg.get("Engine", ""),
                "cache_node_type": rg.get("CacheNodeType", ""),
                "num_node_groups": len(rg.get("NodeGroups", [])),
                "num_members": sum(len(ng.get("NodeGroupMembers", [])) for ng in rg.get("NodeGroups", [])),
                "primary_endpoint": rg.get("NodeGroups", [{}])[0].get("PrimaryEndpoint", {}).get("Address", "") if rg.get("NodeGroups") else "",
            })
    except Exception as e:
        return {"error": str(e)}

    return {"clusters": clusters, "count": len(clusters)}


@tool
def get_elasticache_cloudwatch_metrics(
    cache_cluster_id: str,
    period_minutes: int = 30,
) -> dict:
    """
    ElastiCache의 CloudWatch 핵심 메트릭을 조회합니다.

    주요 메트릭:
    - CPUUtilization / EngineCPUUtilization: CPU 사용률
    - CurrConnections: 현재 연결 수
    - CacheHits / CacheMisses: 캐시 히트/미스
    - Evictions: 메모리 부족으로 퇴출된 키 수
    - BytesUsedForCache / DatabaseMemoryUsagePercentage: 메모리 사용량
    - CurrItems: 현재 저장된 키 수
    - ReplicationLag: 복제 지연 (초)
    - NetworkBytesIn/Out: 네트워크 처리량
    """
    cw = _get_cw_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    metrics_to_fetch = [
        ("CPUUtilization", "Percent", "Average"),
        ("EngineCPUUtilization", "Percent", "Average"),
        ("CurrConnections", "Count", "Average"),
        ("NewConnections", "Count", "Sum"),
        ("CacheHits", "Count", "Sum"),
        ("CacheMisses", "Count", "Sum"),
        ("Evictions", "Count", "Sum"),
        ("BytesUsedForCache", "Bytes", "Average"),
        ("DatabaseMemoryUsagePercentage", "Percent", "Average"),
        ("CurrItems", "Count", "Average"),
        ("ReplicationLag", "Seconds", "Average"),
        ("NetworkBytesIn", "Bytes", "Sum"),
        ("NetworkBytesOut", "Bytes", "Sum"),
        ("SetTypeCmds", "Count", "Sum"),
        ("GetTypeCmds", "Count", "Sum"),
        ("KeyBasedCmds", "Count", "Sum"),
        ("StringBasedCmds", "Count", "Sum"),
        ("CommandLatency", "Microseconds", "Average"),
    ]

    results = {}
    for metric_name, unit, stat in metrics_to_fetch:
        try:
            resp = cw.get_metric_statistics(
                Namespace="AWS/ElastiCache",
                MetricName=metric_name,
                Dimensions=[{"Name": "CacheClusterId", "Value": cache_cluster_id}],
                StartTime=start_time, EndTime=end_time,
                Period=300, Statistics=[stat],
            )
            datapoints = sorted(resp["Datapoints"], key=lambda x: x["Timestamp"])
            if datapoints:
                # [FullScan3x B4-S08] Sum=창 전체 합산 / Max·Min=창 집계 / 그 외=평균. 0건도 키 채워 결측≠0.
                if stat == "Sum":
                    agg = round(sum(d[stat] for d in datapoints), 4)
                elif stat == "Maximum":
                    agg = round(max(d[stat] for d in datapoints), 4)
                elif stat == "Minimum":
                    agg = round(min(d[stat] for d in datapoints), 4)
                else:
                    agg = round(sum(d[stat] for d in datapoints) / len(datapoints), 4)
                results[metric_name] = {"value": agg, "unit": unit, "statistic": stat,
                                        "period_seconds": 300, "window_minutes": period_minutes,
                                        "datapoints": len(datapoints),
                                        "timestamp": datapoints[-1]["Timestamp"].isoformat()}
            else:
                results[metric_name] = {"value": None, "status": "no_data", "statistic": stat}
        except Exception as e:
            results[metric_name] = {"error": str(e)}

    # Hit Ratio 계산
    # [FullScan3x B4-S07] 결측/조회오류를 0으로 뭉개면 misses 결측→100%(정상 오판)/hits 결측→0%(오판). 결측≠0.
    _h = results.get("CacheHits", {})
    _m = results.get("CacheMisses", {})
    hits = _h.get("value") if isinstance(_h, dict) else None
    misses = _m.get("value") if isinstance(_m, dict) else None
    if isinstance(hits, (int, float)) and isinstance(misses, (int, float)):
        if hits + misses > 0:
            results["CacheHitRatio"] = {"value": round(hits * 100.0 / (hits + misses), 2), "unit": "Percent"}
        else:
            results["CacheHitRatio"] = {"value": None, "status": "no_activity"}
    else:
        _missing = [k for k, v in (("CacheHits", hits), ("CacheMisses", misses)) if not isinstance(v, (int, float))]
        results["CacheHitRatio"] = {"value": None, "status": "unavailable", "missing": _missing}

    return {"cache_cluster_id": cache_cluster_id, "period_minutes": period_minutes, "metrics": results}


@tool
def get_elasticache_node_metrics(
    replication_group_id: str,
    period_minutes: int = 30,
) -> dict:
    """
    ElastiCache Replication Group의 노드별 메트릭을 조회합니다.
    Primary/Replica 간 불균형 감지에 활용합니다.
    """
    ec = _get_ec_client()
    cw = _get_cw_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    try:
        resp = ec.describe_replication_groups(ReplicationGroupId=replication_group_id)
        rg = resp["ReplicationGroups"][0]
    except Exception as e:
        return {"error": str(e)}

    node_metrics = []
    for ng in rg.get("NodeGroups", []):
        for member in ng.get("NodeGroupMembers", []):
            cache_cluster_id = member.get("CacheClusterId", "")
            role = member.get("CurrentRole", "unknown")

            # CPU만 빠르게 확인
            # R7-DIAG-013: 노드별 지표는 CacheClusterId + CacheNodeId 조합이 필요(Redis 는 보통 "0001").
            node_id = member.get("CacheNodeId", "0001") or "0001"
            try:
                cpu_resp = cw.get_metric_statistics(
                    Namespace="AWS/ElastiCache",
                    MetricName="EngineCPUUtilization",
                    Dimensions=[
                        {"Name": "CacheClusterId", "Value": cache_cluster_id},
                        {"Name": "CacheNodeId", "Value": node_id},
                    ],
                    StartTime=start_time, EndTime=end_time,
                    Period=300, Statistics=["Average"],
                )
                cpu_dps = sorted(cpu_resp["Datapoints"], key=lambda x: x["Timestamp"])
                cpu_avg = round(cpu_dps[-1]["Average"], 2) if cpu_dps else None
            except Exception:
                cpu_avg = None

            node_metrics.append({
                "cache_cluster_id": cache_cluster_id,
                "role": role,
                "engine_cpu_avg": cpu_avg,
            })

    return {"replication_group_id": replication_group_id, "nodes": node_metrics, "count": len(node_metrics)}
