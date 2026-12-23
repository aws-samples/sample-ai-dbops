"""
RDS SQL Server Diagnostic Tools (CloudWatch / PI 전용)

RDS SQL Server의 CloudWatch 메트릭, Database Insights(Performance Insights),
Enhanced Monitoring을 활용한 진단 도구입니다.

DB에 직접 연결하지 않습니다 (Tier 1 전용).
DMV 쿼리 등 DB Native 접근은 Exporter-Prometheus에서 수집합니다.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Literal

import boto3
from strands import tool


def _get_pi_client():
    return boto3.client("pi", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


def _get_cw_client():
    return boto3.client("cloudwatch", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


def _get_rds_client():
    return boto3.client("rds", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


@tool
def list_rds_sqlserver_instances() -> dict:
    """
    현재 리전의 RDS SQL Server 인스턴스 목록을 조회합니다.

    Returns:
        dict: 인스턴스 목록 (identifier, status, engine_version, endpoint, class)
    """
    rds = _get_rds_client()
    paginator = rds.get_paginator("describe_db_instances")
    instances = []
    for page in paginator.paginate():
        for db in page["DBInstances"]:
            if "sqlserver" in db.get("Engine", ""):
                instances.append({
                    "identifier": db["DBInstanceIdentifier"],
                    "status": db["DBInstanceStatus"],
                    "engine": db["Engine"],
                    "engine_version": db["EngineVersion"],
                    "instance_class": db["DBInstanceClass"],
                    "endpoint": db.get("Endpoint", {}).get("Address", ""),
                    "port": db.get("Endpoint", {}).get("Port", 1433),
                    "multi_az": db.get("MultiAZ", False),
                    "storage_type": db.get("StorageType", ""),
                    "allocated_storage_gb": db.get("AllocatedStorage", 0),
                })
    return {"instances": instances, "count": len(instances)}


@tool
def get_sqlserver_cloudwatch_metrics(
    db_instance_id: str,
    period_minutes: int = 30,
) -> dict:
    """
    RDS SQL Server의 CloudWatch 핵심 메트릭을 조회합니다.

    Args:
        db_instance_id: RDS 인스턴스 식별자
        period_minutes: 조회 기간 (분, 기본 30분)

    Returns:
        dict: CPU, 메모리, IOPS, 연결, 스토리지 메트릭
    """
    cw = _get_cw_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    metrics_to_fetch = [
        ("CPUUtilization", "Percent", "Average"),
        ("FreeableMemory", "Bytes", "Average"),
        ("DatabaseConnections", "Count", "Average"),
        ("ReadIOPS", "Count/Second", "Average"),
        ("WriteIOPS", "Count/Second", "Average"),
        ("ReadLatency", "Seconds", "Average"),
        ("WriteLatency", "Seconds", "Average"),
        ("ReadThroughput", "Bytes/Second", "Average"),
        ("WriteThroughput", "Bytes/Second", "Average"),
        ("FreeStorageSpace", "Bytes", "Average"),
        ("DiskQueueDepth", "Count", "Average"),
        ("NetworkReceiveThroughput", "Bytes/Second", "Average"),
        ("NetworkTransmitThroughput", "Bytes/Second", "Average"),
    ]

    results = {}
    for metric_name, unit, stat in metrics_to_fetch:
        try:
            resp = cw.get_metric_statistics(
                Namespace="AWS/RDS",
                MetricName=metric_name,
                Dimensions=[{"Name": "DBInstanceIdentifier", "Value": db_instance_id}],
                StartTime=start_time,
                EndTime=end_time,
                Period=300,  # 5분 단위
                Statistics=[stat],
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
                results[metric_name] = {
                    "value": agg,
                    "unit": unit,
                    "statistic": stat,
                    "period_seconds": 300,
                    "window_minutes": period_minutes,
                    "datapoints": len(datapoints),
                    "timestamp": datapoints[-1]["Timestamp"].isoformat(),
                }
            else:
                results[metric_name] = {"value": None, "status": "no_data", "statistic": stat}
        except Exception as e:
            results[metric_name] = {"error": str(e)}

    return {"instance": db_instance_id, "period_minutes": period_minutes, "metrics": results}


@tool
def get_sqlserver_db_load(
    dbi_resource_id: str,
    period_minutes: int = 30,
) -> dict:
    """
    Database Insights(Performance Insights)에서 DB Load(AAS)와 Wait Events를 조회합니다.

    Args:
        dbi_resource_id: PI에서 사용하는 DBI Resource ID (db-XXXXXXXXXX)
        period_minutes: 조회 기간

    Returns:
        dict: DB Load AAS, Wait Event 분류
    """
    pi = _get_pi_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    try:
        resp = pi.get_resource_metrics(
            ServiceType="RDS",
            Identifier=dbi_resource_id,
            MetricQueries=[
                {"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event_type"}},
            ],
            StartTime=start_time,
            EndTime=end_time,
            PeriodInSeconds=300,
        )

        metric_list = resp.get("MetricList", [])
        wait_events = {}
        overall_series = {}  # [B4-S02] 차원 없는 전체 집계 계열(db.load.avg 자체)

        # PI GetResourceMetrics 응답: MetricList[].{Key:{Metric,Dimensions}, DataPoints[]:{Timestamp,Value}}
        # wait event type 은 Key.Dimensions["db.wait_event_type"] 에, 값은 dp["Value"](단수)에 있다.
        # [B4-S02] GroupBy 요청 시 MetricList 에는 (a) 차원 없는 전체 집계 1건 + (b) wait 별 분해 N건이
        #   함께 온다. 전체 집계 계열을 wait_events 에 넣으면 total 이 이중 계산되어 AAS 가 ~2배가 된다.
        #   → 차원 없는 계열은 overall_series 로 분리하고 wait 분해만 wait_events 에 담는다.
        for metric in metric_list:
            key = metric.get("Key", {})
            dims = key.get("Dimensions", {}) or {}
            wait_type = dims.get("db.wait_event_type")
            target = wait_events if wait_type else overall_series
            bucket_key = wait_type if wait_type else "overall"
            for dp in metric.get("DataPoints", []):
                value = dp.get("Value")
                if value is None:
                    continue
                target.setdefault(bucket_key, []).append(value)

        # 평균 계산
        avg_waits = {}
        for k, v in wait_events.items():
            avg_waits[k] = round(sum(v) / len(v), 3) if v else 0

        # [B4-S02] 전체 집계 계열이 있으면 그 평균을 total 로, 없으면 wait 분해 합을 쓴다.
        overall_vals = overall_series.get("overall") or []
        # [FullScan3x F6] API 성공했으나 datapoint 가 전무(overall 없음 + 모든 wait 리스트 빈)하면 sum=0 → '부하 0'
        #   오보고. 유효 datapoint 가 하나도 없으면 NO_DATA(None)로 반환해 0/정상과 구분한다.
        _has_wait_dp = any(v for v in wait_events.values())
        if overall_vals:
            total_aas = round(sum(overall_vals) / len(overall_vals), 3)
            total_source = "aggregate"
        elif _has_wait_dp:
            total_aas = round(sum(avg_waits.values()), 3)
            total_source = "sum_of_waits"
        else:
            return {
                "dbi_resource_id": dbi_resource_id, "status": "no_data",
                "total_db_load_aas": None, "total_source": None,
                "wait_events": {}, "period_minutes": period_minutes,
                "note": "PI 응답에 유효한 db.load.avg datapoint 없음 — 부하 0 과 구분(값 미확인)",
            }

        return {
            "dbi_resource_id": dbi_resource_id,
            "status": "ok",
            "total_db_load_aas": total_aas,
            "total_source": total_source,
            "wait_events": avg_waits,
            "period_minutes": period_minutes,
        }
    except Exception as e:
        return {"error": str(e), "dbi_resource_id": dbi_resource_id}


@tool
def get_sqlserver_top_sql(
    dbi_resource_id: str,
    limit: int = 10,
    period_minutes: int = 30,
) -> dict:
    """
    Database Insights에서 Top SQL (가장 부하가 큰 쿼리)을 조회합니다.

    Args:
        dbi_resource_id: DBI Resource ID
        limit: 반환할 최대 쿼리 수
        period_minutes: 조회 기간

    Returns:
        dict: Top SQL 목록 (sql_text, load_aas)
    """
    pi = _get_pi_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    try:
        resp = pi.get_resource_metrics(
            ServiceType="RDS",
            Identifier=dbi_resource_id,
            MetricQueries=[
                {"Metric": "db.load.avg", "GroupBy": {"Group": "db.sql", "Limit": limit}},
            ],
            StartTime=start_time,
            EndTime=end_time,
            PeriodInSeconds=300,
        )

        top_sql = []
        for metric in resp.get("MetricList", []):
            key = metric.get("Key", {})
            dimensions = key.get("Dimensions", {})
            sql_id = dimensions.get("db.sql.id", "")
            sql_text = dimensions.get("db.sql.statement", "")

            datapoints = metric.get("DataPoints", [])
            avg_load = 0
            if datapoints:
                values = [dp.get("Value", 0) for dp in datapoints if "Value" in dp]
                avg_load = sum(values) / len(values) if values else 0

            if sql_text or sql_id:
                top_sql.append({
                    "sql_id": sql_id,
                    "sql_text": sql_text[:200],
                    "avg_load_aas": round(avg_load, 4),
                })

        top_sql.sort(key=lambda x: x["avg_load_aas"], reverse=True)
        return {"top_sql": top_sql[:limit], "count": len(top_sql)}
    except Exception as e:
        return {"error": str(e)}


@tool
def get_sqlserver_wait_events(
    dbi_resource_id: str,
    period_minutes: int = 30,
) -> dict:
    """
    Database Insights에서 SQL Server Wait Event 상세를 조회합니다.

    SQL Server 주요 Wait Type 해석:
    - CXPACKET/CXCONSUMER: 병렬 쿼리 동기화 대기
    - SOS_SCHEDULER_YIELD: CPU pressure
    - PAGEIOLATCH_*: 디스크 I/O 대기 (buffer pool miss)
    - LCK_M_*: Lock 대기 (blocking)
    - WRITELOG: 트랜잭션 로그 flush 대기
    - ASYNC_NETWORK_IO: 클라이언트가 결과를 느리게 소비
    - RESOURCE_SEMAPHORE: 메모리 grant 대기

    Args:
        dbi_resource_id: DBI Resource ID
        period_minutes: 조회 기간

    Returns:
        dict: Wait Event별 AAS
    """
    pi = _get_pi_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    try:
        resp = pi.get_resource_metrics(
            ServiceType="RDS",
            Identifier=dbi_resource_id,
            MetricQueries=[
                {"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event", "Limit": 20}},
            ],
            StartTime=start_time,
            EndTime=end_time,
            PeriodInSeconds=300,
        )

        wait_events = []
        for metric in resp.get("MetricList", []):
            key = metric.get("Key", {})
            dimensions = key.get("Dimensions", {})
            wait_event = dimensions.get("db.wait_event.name", "")
            wait_type = dimensions.get("db.wait_event.type", "")

            datapoints = metric.get("DataPoints", [])
            avg_load = 0
            if datapoints:
                values = [dp.get("Value", 0) for dp in datapoints if "Value" in dp]
                avg_load = sum(values) / len(values) if values else 0

            if wait_event:
                wait_events.append({
                    "wait_event": wait_event,
                    "wait_type": wait_type,
                    "avg_load_aas": round(avg_load, 4),
                })

        wait_events.sort(key=lambda x: x["avg_load_aas"], reverse=True)
        return {"wait_events": wait_events, "count": len(wait_events)}
    except Exception as e:
        return {"error": str(e)}
