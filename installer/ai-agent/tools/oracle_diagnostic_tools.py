"""
Oracle Diagnostic Tools (CloudWatch / Database Insights 전용)

RDS Oracle 및 Oracle Database@AWS(ODB) 모두 지원합니다.
DB에 직접 연결하지 않습니다 (Tier 1 전용).

두 서비스의 차이:
- RDS Oracle: CloudWatch Namespace = AWS/RDS, Dimension = DBInstanceIdentifier
- ODB: CloudWatch Namespace = AWS/ODB, Dimension = vmClusterId / containerDatabaseId / pluggableDatabaseId

네트워크 구조 차이:
- RDS Oracle: AWS VPC 내에 직접 위치 → EKS에서 직접 접근 가능
- ODB: OCI child site(Exadata) + ODB network(별도 서브넷) + ODB peering으로 AWS VPC와 연결
       → EKS에서 접근하려면 ODB peering + ODB network Client subnet 라우팅 필요
       → Exporter 배포 시 네트워크 경로 확인 필수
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

def _get_odb_client():
    return boto3.client("odb", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


# ─────────────────────────────────────────────────────────────────────────────
# Instance Discovery (RDS Oracle + ODB)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def list_rds_oracle_instances() -> dict:
    """현재 리전의 RDS Oracle 인스턴스 목록을 조회합니다."""
    rds = _get_rds_client()
    paginator = rds.get_paginator("describe_db_instances")
    instances = []
    for page in paginator.paginate():
        for db in page["DBInstances"]:
            if "oracle" in db.get("Engine", ""):
                instances.append({
                    "type": "rds_oracle",
                    "identifier": db["DBInstanceIdentifier"],
                    "status": db["DBInstanceStatus"],
                    "engine": db["Engine"],
                    "engine_version": db["EngineVersion"],
                    "instance_class": db["DBInstanceClass"],
                    "endpoint": db.get("Endpoint", {}).get("Address", ""),
                    "port": db.get("Endpoint", {}).get("Port", 1521),
                    "multi_az": db.get("MultiAZ", False),
                    "license_model": db.get("LicenseModel", ""),
                    "storage_type": db.get("StorageType", ""),
                    "allocated_storage_gb": db.get("AllocatedStorage", 0),
                    "cloudwatch_namespace": "AWS/RDS",
                    "cloudwatch_dimension": "DBInstanceIdentifier",
                })
    return {"instances": instances, "count": len(instances)}


@tool
def list_odb_instances() -> dict:
    """
    현재 리전의 Oracle Database@AWS (ODB) 인스턴스 목록을 조회합니다.

    ODB는 VM Cluster → Container Database(CDB) → Pluggable Database(PDB) 계층 구조입니다.
    CloudWatch 네임스페이스: AWS/ODB

    네트워크 구조:
    - AWS VPC ↔ ODB peering ↔ ODB network (Client subnet + Backup subnet)
    - OCI child site 내 Exadata databases
    - EKS에서 접근하려면 ODB peering 경로 필요
    """
    odb = _get_odb_client()
    results = {"vm_clusters": [], "container_dbs": [], "pluggable_dbs": []}

    try:
        # VM Clusters
        vm_resp = odb.list_cloud_vm_clusters()
        for vm in vm_resp.get("cloudVmClusters", []):
            results["vm_clusters"].append({
                "type": "odb_vm_cluster",
                "id": vm.get("cloudVmClusterId", ""),
                "display_name": vm.get("displayName", ""),
                "status": vm.get("status", ""),
                "shape": vm.get("shape", ""),
                "cpu_core_count": vm.get("cpuCoreCount", 0),
                "node_count": vm.get("nodeCount", 0),
                "oci_url": vm.get("ociUrl", ""),
                "cloudwatch_namespace": "AWS/ODB",
                "cloudwatch_dimension": "vmClusterId",
                # 네트워크 정보
                "odb_network_id": vm.get("odbNetworkId", ""),
            })

        # Container Databases
        # [FullScan3x B4-S09] boto3 odb 모델은 camelCase(cloudAutonomousVmClusters/displayName/
        #   lifecycleState) 라 과거 snake_case 조건은 항상 거짓이었고, except: pass 가 권한부족·엔드포인트
        #   미지원까지 흔적 없이 삼켰다. camelCase 로 고정하고 실패는 status 로 공시(조용한 빈 결과 금지).
        try:
            cdb_resp = odb.list_cloud_autonomous_vm_clusters()
            for cluster in cdb_resp.get("cloudAutonomousVmClusters", []):
                results["container_dbs"].append({
                    "id": cluster.get("cloudAutonomousVmClusterId", ""),
                    "display_name": cluster.get("displayName", ""),
                    "lifecycle_state": cluster.get("lifecycleState", ""),
                })
            results["container_dbs_status"] = "ok"
        except Exception as e:
            results["container_dbs_status"] = "error"
            results["container_dbs_error_class"] = type(e).__name__
    except Exception as e:
        results["discovery_note"] = f"ODB API 호출 중 일부 실패: {str(e)}. 권한 확인 필요."

    # [FullScan3x B4-S09] total 을 전체 구성요소 합으로 재정의(과거엔 vm_clusters 만 세어 container_dbs 누락).
    results["total"] = (len(results["vm_clusters"]) + len(results["container_dbs"])
                        + len(results["pluggable_dbs"]))
    return results


@tool
def list_all_oracle_instances() -> dict:
    """
    RDS Oracle + ODB 모두를 한번에 조회합니다.
    AI Agent가 Oracle 환경 전체를 파악할 때 사용합니다.
    """
    rds_result = list_rds_oracle_instances()
    odb_result = list_odb_instances()

    return {
        "rds_oracle": rds_result,
        "odb": odb_result,
        "summary": {
            "rds_oracle_count": rds_result.get("count", 0),
            "odb_vm_cluster_count": odb_result.get("total", 0),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# CloudWatch Metrics (RDS Oracle — AWS/RDS 네임스페이스)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_oracle_cloudwatch_metrics(db_instance_id: str, period_minutes: int = 30) -> dict:
    """RDS Oracle의 CloudWatch 핵심 메트릭을 조회합니다 (AWS/RDS 네임스페이스)."""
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
    ]

    results = {}
    for metric_name, unit, stat in metrics_to_fetch:
        try:
            resp = cw.get_metric_statistics(
                Namespace="AWS/RDS",
                MetricName=metric_name,
                Dimensions=[{"Name": "DBInstanceIdentifier", "Value": db_instance_id}],
                StartTime=start_time, EndTime=end_time,
                Period=300, Statistics=[stat],
            )
            datapoints = sorted(resp["Datapoints"], key=lambda x: x["Timestamp"])
            # [FullScan3x B4-S08] Sum 통계는 창 전체를 합산(과거엔 datapoints[-1] 로 '마지막 5분 버킷'만 보고
            #   period_minutes 창 값처럼 광고 → 급증 1/6 축소). Avg/Max 는 창 집계. 0건도 키를 채워 결측≠0 공시.
            if datapoints:
                if stat == "Sum":
                    agg = round(sum(d[stat] for d in datapoints), 4)
                elif stat == "Maximum":
                    agg = round(max(d[stat] for d in datapoints), 4)
                elif stat == "Minimum":
                    agg = round(min(d[stat] for d in datapoints), 4)
                else:  # Average 등
                    agg = round(sum(d[stat] for d in datapoints) / len(datapoints), 4)
                results[metric_name] = {"value": agg, "unit": unit, "statistic": stat,
                                        "period_seconds": 300, "window_minutes": period_minutes,
                                        "datapoints": len(datapoints),
                                        "timestamp": datapoints[-1]["Timestamp"].isoformat()}
            else:
                results[metric_name] = {"value": None, "status": "no_data", "statistic": stat}
        except Exception as e:
            results[metric_name] = {"error": str(e)}

    return {"source": "rds_oracle", "instance": db_instance_id, "namespace": "AWS/RDS",
            "period_minutes": period_minutes, "metrics": results}


# ─────────────────────────────────────────────────────────────────────────────
# CloudWatch Metrics (ODB — AWS/ODB 네임스페이스)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_odb_vm_cluster_metrics(vm_cluster_id: str, period_minutes: int = 30) -> dict:
    """
    Oracle Database@AWS VM Cluster의 CloudWatch 메트릭을 조회합니다 (AWS/ODB 네임스페이스).

    VM Cluster 레벨 메트릭:
    - CpuUtilization, MemoryUtilization, LoadAverage
    - ASMDiskgroupUtilization, FilesystemUtilization
    - SwapUtilization, NodeStatus, OcpusAllocated
    """
    cw = _get_cw_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    metrics_to_fetch = [
        ("CpuUtilization", "Percent", "Average"),
        ("MemoryUtilization", "Percent", "Average"),
        ("LoadAverage", "None", "Average"),
        ("ASMDiskgroupUtilization", "Percent", "Average"),
        ("FilesystemUtilization", "Percent", "Average"),
        ("SwapUtilization", "Percent", "Average"),
        ("NodeStatus", "None", "Average"),
        ("OcpusAllocated", "Count", "Average"),
    ]

    results = {}
    for metric_name, unit, stat in metrics_to_fetch:
        try:
            resp = cw.get_metric_statistics(
                Namespace="AWS/ODB",
                MetricName=metric_name,
                Dimensions=[{"Name": "vmClusterId", "Value": vm_cluster_id}],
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

    return {"source": "odb", "vm_cluster_id": vm_cluster_id, "namespace": "AWS/ODB",
            "period_minutes": period_minutes, "metrics": results}


@tool
def get_odb_database_metrics(
    container_db_id: str = "",
    pluggable_db_id: str = "",
    period_minutes: int = 30,
) -> dict:
    """
    Oracle Database@AWS Container DB 또는 Pluggable DB의 CloudWatch 메트릭을 조회합니다.

    Container DB 메트릭: CpuUtilization, BlockChanges, CurrentLogons, ExecuteCount,
                         ParseCount, StorageAllocated/Used/Utilization, TransactionCount, UserCalls

    Pluggable DB 메트릭: CpuCount, ExecuteCount, IOPS, MemoryUsage, OcpusAllocated,
                         ParseCount, StorageAllocated/Used/Utilization, TransactionCount
    """
    cw = _get_cw_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    if container_db_id:
        dimension_name = "containerDatabaseId"
        dimension_value = container_db_id
        metrics_to_fetch = [
            ("CpuUtilization", "Percent", "Average"),
            ("BlockChanges", "Count/Second", "Average"),
            ("CurrentLogons", "Count", "Average"),
            ("ExecuteCount", "Count", "Sum"),
            ("ParseCount", "Count", "Sum"),
            ("StorageAllocated", "Gigabytes", "Average"),
            ("StorageUsed", "Gigabytes", "Average"),
            ("StorageUtilization", "Percent", "Average"),
            ("TransactionCount", "Count", "Sum"),
            ("UserCalls", "Count", "Sum"),
        ]
    elif pluggable_db_id:
        dimension_name = "pluggableDatabaseId"
        dimension_value = pluggable_db_id
        metrics_to_fetch = [
            ("CpuCount", "Count", "Average"),
            ("ExecuteCount", "Count", "Sum"),
            ("IOPS", "Count/Second", "Average"),
            ("MemoryUsage", "Bytes", "Average"),
            ("OcpusAllocated", "Count", "Average"),
            ("ParseCount", "Count", "Sum"),
            ("StorageAllocated", "Gigabytes", "Average"),
            ("StorageUsed", "Gigabytes", "Average"),
            ("StorageUtilization", "Percent", "Average"),
            ("TransactionCount", "Count", "Sum"),
        ]
    else:
        return {"error": "container_db_id 또는 pluggable_db_id 중 하나를 지정해야 합니다."}

    results = {}
    for metric_name, unit, stat in metrics_to_fetch:
        try:
            resp = cw.get_metric_statistics(
                Namespace="AWS/ODB",
                MetricName=metric_name,
                Dimensions=[{"Name": dimension_name, "Value": dimension_value}],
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

    return {"source": "odb", "dimension": {dimension_name: dimension_value},
            "namespace": "AWS/ODB", "period_minutes": period_minutes, "metrics": results}


# ─────────────────────────────────────────────────────────────────────────────
# Database Insights (RDS Oracle만 — ODB는 PI 미지원일 수 있음)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_oracle_db_load(dbi_resource_id: str, period_minutes: int = 30) -> dict:
    """Database Insights에서 DB Load(AAS)와 Wait Events를 조회합니다 (RDS Oracle)."""
    pi = _get_pi_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    try:
        resp = pi.get_resource_metrics(
            ServiceType="RDS", Identifier=dbi_resource_id,
            MetricQueries=[{"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event_type"}}],
            StartTime=start_time, EndTime=end_time, PeriodInSeconds=300,
        )
        metric_list = resp.get("MetricList", [])
        wait_events = {}
        overall_series = {}  # [B4-S02] 차원 없는 전체 집계 계열(db.load.avg 자체)
        # PI 응답: MetricList[].{Key:{Metric,Dimensions}, DataPoints[]:{Timestamp,Value}}
        # wait event type 은 Key.Dimensions["db.wait_event_type"], 값은 dp["Value"](단수).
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

        avg_waits = {k: round(sum(v) / len(v), 3) for k, v in wait_events.items() if v}
        # [B4-S02] 전체 집계 계열이 있으면 그 평균을 total 로, 없으면 wait 분해 합을 쓴다.
        overall_vals = overall_series.get("overall") or []
        # [FullScan3x F6] API 는 성공했지만 MetricList 가 비어(전체·wait 모두 datapoint 없음) sum({})=0 이면
        #   '부하 0' 으로 오보고된다. 유효 datapoint 가 하나도 없으면 NO_DATA(None)로 반환해 AI 가 0/정상으로
        #   합치지 않고 insufficient evidence 로 다루게 한다(성공한 실제 0 관측과도 구분).
        if overall_vals:
            total_aas = round(sum(overall_vals) / len(overall_vals), 3)
            total_source = "aggregate"
        elif avg_waits:
            total_aas = round(sum(avg_waits.values()), 3)
            total_source = "sum_of_waits"
        else:
            return {"source": "rds_oracle_pi", "dbi_resource_id": dbi_resource_id,
                    "status": "no_data", "total_db_load_aas": None, "total_source": None,
                    "wait_events": {}, "period_minutes": period_minutes,
                    "note": "PI 응답에 유효한 db.load.avg datapoint 없음 — 부하 0 과 구분(값 미확인)"}

        return {"source": "rds_oracle_pi", "dbi_resource_id": dbi_resource_id,
                "status": "ok",
                "total_db_load_aas": round(total_aas, 3),
                "total_source": total_source,
                "wait_events": avg_waits, "period_minutes": period_minutes}
    except Exception as e:
        return {"error": str(e), "dbi_resource_id": dbi_resource_id}


@tool
def get_oracle_top_sql(dbi_resource_id: str, limit: int = 10, period_minutes: int = 30) -> dict:
    """Database Insights에서 Top SQL을 조회합니다 (RDS Oracle)."""
    pi = _get_pi_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    try:
        resp = pi.get_resource_metrics(
            ServiceType="RDS", Identifier=dbi_resource_id,
            MetricQueries=[{"Metric": "db.load.avg", "GroupBy": {"Group": "db.sql", "Limit": limit}}],
            StartTime=start_time, EndTime=end_time, PeriodInSeconds=300,
        )
        top_sql = []
        for metric in resp.get("MetricList", []):
            key = metric.get("Key", {})
            dimensions = key.get("Dimensions", {})
            sql_id = dimensions.get("db.sql.id", "")
            sql_text = dimensions.get("db.sql.statement", "")
            datapoints = metric.get("DataPoints", [])
            values = [dp.get("Value", 0) for dp in datapoints if "Value" in dp]
            avg_load = sum(values) / len(values) if values else 0
            if sql_text or sql_id:
                top_sql.append({"sql_id": sql_id, "sql_text": sql_text[:200], "avg_load_aas": round(avg_load, 4)})

        top_sql.sort(key=lambda x: x["avg_load_aas"], reverse=True)
        return {"top_sql": top_sql[:limit], "count": len(top_sql)}
    except Exception as e:
        return {"error": str(e)}


@tool
def get_oracle_wait_events(dbi_resource_id: str, period_minutes: int = 30) -> dict:
    """Database Insights에서 Oracle Wait Event 상세를 조회합니다 (RDS Oracle)."""
    pi = _get_pi_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    try:
        resp = pi.get_resource_metrics(
            ServiceType="RDS", Identifier=dbi_resource_id,
            MetricQueries=[{"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event", "Limit": 20}}],
            StartTime=start_time, EndTime=end_time, PeriodInSeconds=300,
        )
        wait_events = []
        for metric in resp.get("MetricList", []):
            key = metric.get("Key", {})
            dimensions = key.get("Dimensions", {})
            wait_event = dimensions.get("db.wait_event.name", "")
            wait_type = dimensions.get("db.wait_event.type", "")
            datapoints = metric.get("DataPoints", [])
            values = [dp.get("Value", 0) for dp in datapoints if "Value" in dp]
            avg_load = sum(values) / len(values) if values else 0
            if wait_event:
                wait_events.append({"wait_event": wait_event, "wait_class": wait_type, "avg_load_aas": round(avg_load, 4)})

        wait_events.sort(key=lambda x: x["avg_load_aas"], reverse=True)
        return {"wait_events": wait_events, "count": len(wait_events)}
    except Exception as e:
        return {"error": str(e)}
