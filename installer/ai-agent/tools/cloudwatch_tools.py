"""
CloudWatch Database Insight Tools.

표면 신호 수집: CPU, Memory, IOPS, Latency, Connections, Storage.
Performance Insights 통합으로 Top SQL, Wait Events 조회.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import os
import boto3  # R7-DIAG-010: region 빈 문자열 → None 정규화(boto3 기본 리전 사용)
import structlog

logger = structlog.get_logger(__name__)

# [FullScan3x B5-02] CloudWatch dimension 해석(WORKSHOP _resolve_cw_dim 이식).
#   Aurora 클러스터 식별자는 DBInstanceIdentifier 차원으로 조회하면 빈 Datapoints 가 돌아와
#   증거가 통째로 결측된다(confidence 영구 LOW). 클러스터면 DBClusterIdentifier 를 쓴다.
#   매 메트릭 호출마다 describe 하지 않도록 식별자→차원키를 프로세스 캐시한다.
_CW_DIM_CACHE: dict[str, str] = {}


def _resolve_cw_dim(db_identifier: str) -> str:
    """Aurora 클러스터면 DBClusterIdentifier, 아니면 DBInstanceIdentifier. 조회 실패 시 인스턴스로."""
    if db_identifier in _CW_DIM_CACHE:
        return _CW_DIM_CACHE[db_identifier]
    dim = "DBInstanceIdentifier"
    try:
        rds = boto3.client("rds", region_name=os.environ.get("AWS_REGION") or None)
        rds.describe_db_clusters(DBClusterIdentifier=db_identifier)
        dim = "DBClusterIdentifier"
    except Exception:
        dim = "DBInstanceIdentifier"
    _CW_DIM_CACHE[db_identifier] = dim
    return dim

# ─────────────────────────────────────────────────────────────────────
# CloudWatch Metrics
# ─────────────────────────────────────────────────────────────────────

# 엔진별 핵심 CloudWatch 메트릭
ENGINE_METRICS: dict[str, list[str]] = {
    "aurora-postgresql": [
        "CPUUtilization",
        "FreeableMemory",
        "DatabaseConnections",
        "ReadIOPS",
        "WriteIOPS",
        "ReadLatency",
        "WriteLatency",
        "NetworkReceiveThroughput",
        "NetworkTransmitThroughput",
        "FreeLocalStorage",
        "AuroraReplicaLag",
        "BufferCacheHitRatio",
        "Deadlocks",
        "SwapUsage",
    ],
    "aurora-mysql": [
        "CPUUtilization",
        "FreeableMemory",
        "DatabaseConnections",
        "ReadIOPS",
        "WriteIOPS",
        "ReadLatency",
        "WriteLatency",
        "NetworkReceiveThroughput",
        "NetworkTransmitThroughput",
        "FreeLocalStorage",
        "AuroraReplicaLag",
        "BufferCacheHitRatio",
        "Deadlocks",
        "BinLogDiskUsage",
        "AuroraDMLRejectedMasterFull",
    ],
    "sqlserver": [
        "CPUUtilization",
        "FreeableMemory",
        "DatabaseConnections",
        "ReadIOPS",
        "WriteIOPS",
        "ReadLatency",
        "WriteLatency",
        "NetworkReceiveThroughput",
        "NetworkTransmitThroughput",
        "FreeStorageSpace",
    ],
    "redis": [
        "CPUUtilization",
        "FreeableMemory",
        "CurrConnections",
        "NewConnections",
        "CacheHitRate",
        "Evictions",
        "CurrItems",
        "BytesUsedForCache",
        "ReplicationLag",
        "EngineCPUUtilization",
    ],
}


def get_metric_statistics(
    instance_id: str,
    metric_name: str,
    namespace: str = "AWS/RDS",
    period: int = 300,
    minutes_back: int = 60,
    statistics: list[str] | None = None,
    region: str = "",
) -> dict[str, Any]:
    """CloudWatch에서 단일 메트릭의 통계를 조회합니다.

    Args:
        instance_id: DB 인스턴스 식별자 또는 클러스터 식별자.
        metric_name: CloudWatch 메트릭 이름 (예: CPUUtilization).
        namespace: CloudWatch 네임스페이스 (기본: AWS/RDS, Redis: AWS/ElastiCache).
        period: 집계 주기 (초, 기본 300 = 5분).
        minutes_back: 현재로부터 몇 분 이전까지 조회할지 (기본 60분).
        statistics: 통계 유형 리스트 (기본: ["Average", "Maximum"]).
        region: AWS 리전.

    Returns:
        메트릭 통계 딕셔너리 (Datapoints, Label 포함).
    """
    if statistics is None:
        statistics = ["Average", "Maximum"]

    client = boto3.client("cloudwatch", region_name=(region or None))

    now = datetime.now(timezone.utc)
    start_time = now - timedelta(minutes=minutes_back)

    # 네임스페이스에 따라 dimension 키 결정
    # [FullScan3x B5-02] RDS/Aurora 는 인스턴스/클러스터 식별자에 맞는 차원을 조회로 결정한다.
    #   (Aurora 클러스터 ID 를 DBInstanceIdentifier 로 조회하면 빈 Datapoints → 증거 결측)
    if namespace == "AWS/ElastiCache":
        dimension_key = "CacheClusterId"
    else:
        dimension_key = _resolve_cw_dim(instance_id)
    resolved_dimension = dimension_key

    response = client.get_metric_statistics(
        Namespace=namespace,
        MetricName=metric_name,
        Dimensions=[{"Name": dimension_key, "Value": instance_id}],
        StartTime=start_time,
        EndTime=now,
        Period=period,
        Statistics=statistics,
    )

    # 시간순 정렬
    datapoints = sorted(response.get("Datapoints", []), key=lambda x: x["Timestamp"])

    logger.info(
        "cloudwatch_metric_fetched",
        instance=instance_id,
        metric=metric_name,
        datapoints_count=len(datapoints),
    )

    return {
        "instance_id": instance_id,
        "metric_name": metric_name,
        "namespace": namespace,
        "period_seconds": period,
        "time_range": {
            "start": start_time.isoformat(),
            "end": now.isoformat(),
        },
        "datapoints": [
            {
                "timestamp": dp["Timestamp"].isoformat(),
                **{stat: dp.get(stat) for stat in statistics if stat in dp},
            }
            for dp in datapoints
        ],
        "summary": {
            "count": len(datapoints),
            "latest": datapoints[-1] if datapoints else None,
        },
    }


def get_db_instance_metrics(
    instance_id: str,
    engine: str,
    minutes_back: int = 60,
    region: str = "",
) -> dict[str, Any]:
    """엔진별 핵심 CloudWatch 메트릭을 일괄 조회합니다.

    Args:
        instance_id: DB 인스턴스 식별자.
        engine: DB 엔진 (aurora-postgresql, aurora-mysql, sqlserver, redis).
        minutes_back: 조회 기간 (분).
        region: AWS 리전.

    Returns:
        엔진별 핵심 메트릭 요약 딕셔너리.
    """
    metrics = ENGINE_METRICS.get(engine, ENGINE_METRICS["aurora-postgresql"])
    namespace = "AWS/ElastiCache" if engine == "redis" else "AWS/RDS"

    results: dict[str, Any] = {}
    for metric_name in metrics:
        try:
            result = get_metric_statistics(
                instance_id=instance_id,
                metric_name=metric_name,
                namespace=namespace,
                minutes_back=minutes_back,
                region=region,
            )
            # 최근 값과 최대값만 요약
            if result["datapoints"]:
                latest = result["datapoints"][-1]
                max_val = max(
                    (dp.get("Maximum", 0) for dp in result["datapoints"]),
                    default=0,
                )
                results[metric_name] = {
                    "latest_avg": latest.get("Average"),
                    "latest_max": latest.get("Maximum"),
                    "period_max": max_val,
                    "datapoints_count": result["summary"]["count"],
                }
            else:
                results[metric_name] = {"latest_avg": None, "note": "No datapoints"}
        except Exception as e:
            logger.warning("cloudwatch_metric_error", metric=metric_name, error=str(e))
            results[metric_name] = {"error": str(e)}

    return {
        "instance_id": instance_id,
        "engine": engine,
        "time_range_minutes": minutes_back,
        "metrics": results,
    }


# ─────────────────────────────────────────────────────────────────────
# Performance Insights
# ─────────────────────────────────────────────────────────────────────


def get_performance_insights(
    resource_arn: str,
    minutes_back: int = 60,
    max_results: int = 10,
    region: str = "",
) -> dict[str, Any]:
    """Performance Insights에서 Top SQL과 Wait Events 조회.

    Args:
        resource_arn: DB 인스턴스의 DbiResourceId (pi- 접두사).
        minutes_back: 조회 기간 (분).
        max_results: 반환할 Top SQL 수.
        region: AWS 리전.

    Returns:
        Top SQL, Wait Events 요약.
    """
    client = boto3.client("pi", region_name=(region or None))

    now = datetime.now(timezone.utc)
    start_time = now - timedelta(minutes=minutes_back)

    # DB Load by Wait Event
    response = client.get_resource_metrics(
        ServiceType="RDS",
        Identifier=resource_arn,
        MetricQueries=[
            {
                "Metric": "db.load.avg",
                "GroupBy": {"Group": "db.wait_event", "Limit": max_results},
            },
        ],
        StartTime=start_time,
        EndTime=now,
        PeriodInSeconds=300,
    )

    # Top SQL by DB Load
    sql_response = client.get_resource_metrics(
        ServiceType="RDS",
        Identifier=resource_arn,
        MetricQueries=[
            {
                "Metric": "db.load.avg",
                "GroupBy": {"Group": "db.sql", "Limit": max_results},
            },
        ],
        StartTime=start_time,
        EndTime=now,
        PeriodInSeconds=300,
    )

    logger.info(
        "performance_insights_fetched",
        resource_arn=resource_arn,
        minutes_back=minutes_back,
    )

    return {
        "resource_arn": resource_arn,
        "time_range_minutes": minutes_back,
        "wait_events": _extract_pi_groups(response),
        "top_sql": _extract_pi_groups(sql_response),
    }


def _extract_pi_groups(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Performance Insights 응답에서 그룹 데이터 추출.

    PI GetResourceMetrics 실제 응답 구조: MetricList[].{Key, DataPoints[]}.
    (KeyDataPoints 필드는 존재하지 않음 → 이전 코드는 항상 빈 결과 반환.)
    각 MetricList 항목의 Key(Metric/Dimensions)와 DataPoints(Timestamp/Value)를 사용한다.
    """
    results = []
    for metric_result in response.get("MetricList", []):
        key = metric_result.get("Key", {})
        for dp in metric_result.get("DataPoints", []):
            results.append(
                {
                    "group": key.get("Dimensions", {}) or key,
                    "metric": key.get("Metric"),
                    "timestamp": dp.get("Timestamp"),
                    "value": dp.get("Value"),
                }
            )
    return results
