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
    return boto3.client("pi", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=_client_config())

def _get_cw_client():
    return boto3.client("cloudwatch", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=_client_config())

def _get_rds_client():
    return boto3.client("rds", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=_client_config())

def _get_odb_client():
    return boto3.client("odb", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=_client_config())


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

    # O-T1(2026-10-25): pluggable_dbs 는 이 코드가 한 번도 채우지 않는다 — boto3 odb 클라이언트에
    #   PDB 열거 API(list_pluggable_databases 류)가 없기 때문이다. 빈 리스트를 그대로 두면
    #   'PDB 가 0개' 로 오독되므로 조회 시도 여부를 명시한다(없는 기능을 구현했다고 하지 않는다).
    pdb_api = [op for op in dir(odb)
               if "pluggable" in op.lower() and op.startswith("list_")]
    if pdb_api:
        results["pluggable_dbs_status"] = "api_available_not_called"
        results["pluggable_dbs_api_candidates"] = sorted(pdb_api)
    else:
        results["pluggable_dbs_status"] = "provider_unavailable"
    results["pluggable_dbs_note"] = (
        "boto3 odb 클라이언트에 PDB 열거 API 가 없어 조회하지 않았다. "
        "0 은 '없음' 이 아니라 '미조회' 다 — PDB 메트릭은 pluggable_db_id 를 알고 있을 때 "
        "get_odb_database_metrics(pluggable_db_id=...) 로 조회한다.")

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

    # O-T1(2026-10-25): 과거엔 odb 전체 구성요소 합(total)을 'vm_cluster_count' 라는 이름으로
    #   보고해 VM 클러스터 수가 실제보다 크게 보였다. 구성요소별로 분리하고 미조회 상태를 함께 싣는다.
    return {
        "rds_oracle": rds_result,
        "odb": odb_result,
        "summary": {
            "rds_oracle_count": rds_result.get("count", 0),
            "odb_vm_cluster_count": len(odb_result.get("vm_clusters", [])),
            "odb_container_db_count": len(odb_result.get("container_dbs", [])),
            "odb_component_total": odb_result.get("total", 0),
            "odb_pluggable_dbs_status": odb_result.get("pluggable_dbs_status", "unknown"),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# CloudWatch Metrics (RDS Oracle — AWS/RDS 네임스페이스)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_oracle_cloudwatch_metrics(db_instance_id: str, period_minutes: int = 30) -> dict:
    """RDS Oracle의 CloudWatch 핵심 메트릭을 조회합니다 (AWS/RDS 네임스페이스)."""
    cw = _get_cw_client()
    try:
        start_time, end_time, period_minutes = _window(period_minutes)
    except ValueError as e:
        # O-T1(2026-10-25): 범위를 벗어난 창을 조용히 보정하면 "30분을 봤다" 는 오해가 남는다.
        return {"status": "invalid_input", "error": str(e)}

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
        # O-T1(2026-10-25): OR-071~075 축 보강.
        #   네트워크 처리량이 없으면 '애플리케이션 전송 지연' 과 'DB 내부 지연' 을 가를 수 없고,
        #   SwapUsage 가 없으면 FreeableMemory 만으로 메모리 압박의 '결과' 를 볼 수 없다.
        #   ReplicaLag 는 read replica 가 없는 인스턴스에서 no_data 로 나오는 것이 정상이다
        #   (no_data 는 '지연 0' 이 아니라 '해당 구성 아님/값 없음' 으로 보고된다).
        ("NetworkReceiveThroughput", "Bytes/Second", "Average"),
        ("NetworkTransmitThroughput", "Bytes/Second", "Average"),
        ("SwapUsage", "Bytes", "Average"),
        ("ReplicaLag", "Seconds", "Maximum"),
    ]

    results = {}
    dimensions = [{"Name": "DBInstanceIdentifier", "Value": db_instance_id}]
    for metric_name, unit, stat in metrics_to_fetch:
        # O-T1(2026-10-25): 세 CW 루프가 같은 집계/결측/실패 규약을 쓰도록 _cw_metric 로 통일.
        results[metric_name] = _cw_metric(
            cw, "AWS/RDS", metric_name, dimensions, stat, unit,
            start_time, end_time, period_minutes)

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
    try:
        start_time, end_time, period_minutes = _window(period_minutes)
    except ValueError as e:
        # O-T1(2026-10-25): 범위를 벗어난 창을 조용히 보정하면 "30분을 봤다" 는 오해가 남는다.
        return {"status": "invalid_input", "error": str(e)}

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
    dimensions = [{"Name": "vmClusterId", "Value": vm_cluster_id}]
    for metric_name, unit, stat in metrics_to_fetch:
        # O-T1(2026-10-25): 세 CW 루프가 같은 집계/결측/실패 규약을 쓰도록 _cw_metric 로 통일.
        results[metric_name] = _cw_metric(
            cw, "AWS/ODB", metric_name, dimensions, stat, unit,
            start_time, end_time, period_minutes)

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
    try:
        start_time, end_time, period_minutes = _window(period_minutes)
    except ValueError as e:
        # O-T1(2026-10-25): 범위를 벗어난 창을 조용히 보정하면 "30분을 봤다" 는 오해가 남는다.
        return {"status": "invalid_input", "error": str(e)}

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
    dimensions = [{"Name": dimension_name, "Value": dimension_value}]
    for metric_name, unit, stat in metrics_to_fetch:
        # O-T1(2026-10-25): 세 CW 루프가 같은 집계/결측/실패 규약을 쓰도록 _cw_metric 로 통일.
        results[metric_name] = _cw_metric(
            cw, "AWS/ODB", metric_name, dimensions, stat, unit,
            start_time, end_time, period_minutes)

    return {"source": "odb", "dimension": {dimension_name: dimension_value},
            "namespace": "AWS/ODB", "period_minutes": period_minutes, "metrics": results}


# ─────────────────────────────────────────────────────────────────────────────
# Database Insights (RDS Oracle만 — ODB는 PI 미지원일 수 있음)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_oracle_db_load(dbi_resource_id: str, period_minutes: int = 30) -> dict:
    """Database Insights에서 DB Load(AAS)와 Wait Events를 조회합니다 (RDS Oracle)."""
    bad = _check_identifier(dbi_resource_id, "dbi_resource_id")
    if bad:
        return bad
    try:
        start_time, end_time, period_minutes = _window(period_minutes)
    except ValueError as e:
        # O-T1(2026-10-25): 범위를 벗어난 창을 조용히 보정하면 "30분을 봤다" 는 오해가 남는다.
        return _invalid(str(e), dbi_resource_id=dbi_resource_id)

    try:
        pi = _get_pi_client()
        resp = _pi_fetch(pi, dict(
            ServiceType="RDS", Identifier=dbi_resource_id,
            MetricQueries=[{"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event_type"}}],
            StartTime=start_time, EndTime=end_time, PeriodInSeconds=300,
        ))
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
                # finite(): PI 가 NaN/Inf 를 보내면 평균/합계 전체가 오염된다.
                value = finite(dp.get("Value"))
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
                    "page_truncated": bool(resp.get("NextToken")),
                    "note": "PI 응답에 유효한 db.load.avg datapoint 없음 — 부하 0 과 구분(값 미확인)"}

        return {"source": "rds_oracle_pi", "dbi_resource_id": dbi_resource_id,
                "status": "ok",
                "total_db_load_aas": round(total_aas, 3),
                "total_source": total_source,
                "wait_events": avg_waits, "period_minutes": period_minutes,
                # NextToken 이 남았다면 wait 분해가 일부뿐이다 — sum_of_waits total 은 하한이다.
                "page_truncated": bool(resp.get("NextToken"))}
    except Exception as e:
        # 분류되지 않은 {"error": ...} 는 권한거부/스로틀/없음을 한 덩어리로 만든다.
        return _error(e, dbi_resource_id=dbi_resource_id,
                      total_db_load_aas=None, wait_events={})


@tool
def get_oracle_top_sql(dbi_resource_id: str, limit: int = 10, period_minutes: int = 30) -> dict:
    """Database Insights에서 Top SQL을 조회합니다 (RDS Oracle)."""
    bad = _check_identifier(dbi_resource_id, "dbi_resource_id") or _check_limit(limit)
    if bad:
        return bad
    try:
        start_time, end_time, period_minutes = _window(period_minutes)
    except ValueError as e:
        # O-T1(2026-10-25): 범위를 벗어난 창을 조용히 보정하면 "30분을 봤다" 는 오해가 남는다.
        return _invalid(str(e), dbi_resource_id=dbi_resource_id)

    try:
        pi = _get_pi_client()
        resp = _pi_fetch(pi, dict(
            ServiceType="RDS", Identifier=dbi_resource_id,
            MetricQueries=[{"Metric": "db.load.avg", "GroupBy": {"Group": "db.sql", "Limit": limit}}],
            StartTime=start_time, EndTime=end_time, PeriodInSeconds=300,
        ))
        top_sql = []
        for metric in resp.get("MetricList", []):
            key = metric.get("Key", {})
            dimensions = key.get("Dimensions", {})
            sql_id = dimensions.get("db.sql.id", "")
            sql_text = dimensions.get("db.sql.statement", "")
            datapoints = metric.get("DataPoints", [])
            values = [dp.get("Value") for dp in datapoints if "Value" in dp]
            # O-T1(2026-10-25): datapoint 가 없을 때 0 을 넣으면 '부하 0 인 SQL' 로 보고되어
            #   정렬에서도 실제 0 과 섞인다. 모름은 None 으로 남기고 정렬에서 뒤로 보낸다.
            avg_load = _avg(values)
            if not (sql_text or sql_id):
                continue
            # O-T1(2026-10-25): PI 가 돌려주는 statement 는 원문이라 바인드 리터럴에 PII 가
            #   섞일 수 있다. 기본적으로 마스킹해 싣고 절단 여부를 공시한다(200자 무음 절단 금지).
            masked, flags = _mask_sql(sql_text) if sql_text else (None, None)
            entry = {"sql_id": sql_id,
                     "sql_text_masked": masked,
                     "avg_load_aas": avg_load,
                     "datapoints": len(values)}
            if avg_load is None:
                entry["status"] = "no_data"
            if flags:
                entry["sql_text_flags"] = flags
            top_sql.append(entry)

        top_sql.sort(key=lambda x: (x["avg_load_aas"] is not None,
                                    x["avg_load_aas"] or 0), reverse=True)
        return {"status": "ok" if top_sql else "no_data",
                "dbi_resource_id": dbi_resource_id,
                "period_minutes": period_minutes,
                "requested_limit": limit,
                "truncated_by_pi_limit": len(top_sql) >= limit,
                "page_truncated": bool(resp.get("NextToken")),
                "sql_text_masking": "literals and numbers replaced with ?",
                "top_sql": top_sql[:limit], "count": len(top_sql)}
    except Exception as e:
        return _error(e, dbi_resource_id=dbi_resource_id)


@tool
def get_oracle_wait_events(dbi_resource_id: str, period_minutes: int = 30) -> dict:
    """Database Insights에서 Oracle Wait Event 상세를 조회합니다 (RDS Oracle)."""
    bad = _check_identifier(dbi_resource_id, "dbi_resource_id")
    if bad:
        return bad
    try:
        start_time, end_time, period_minutes = _window(period_minutes)
    except ValueError as e:
        # O-T1(2026-10-25): 범위를 벗어난 창을 조용히 보정하면 "30분을 봤다" 는 오해가 남는다.
        return _invalid(str(e), dbi_resource_id=dbi_resource_id)

    try:
        pi = _get_pi_client()
        resp = _pi_fetch(pi, dict(
            ServiceType="RDS", Identifier=dbi_resource_id,
            MetricQueries=[{"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event", "Limit": 20}}],
            StartTime=start_time, EndTime=end_time, PeriodInSeconds=300,
        ))
        wait_events = []
        for metric in resp.get("MetricList", []):
            key = metric.get("Key", {})
            dimensions = key.get("Dimensions", {})
            wait_event = dimensions.get("db.wait_event.name", "")
            wait_type = dimensions.get("db.wait_event.type", "")
            datapoints = metric.get("DataPoints", [])
            values = [dp.get("Value") for dp in datapoints if "Value" in dp]
            # O-T1(2026-10-25): 모름(datapoint 0건)을 0 으로 바꾸지 않는다 — 대기 0 과 구분.
            avg_load = _avg(values)
            if not wait_event:
                continue
            entry = {"wait_event": wait_event, "wait_class": wait_type or "UNKNOWN",
                     "avg_load_aas": avg_load, "datapoints": len(values)}
            if avg_load is None:
                entry["status"] = "no_data"
            wait_events.append(entry)

        wait_events.sort(key=lambda x: (x["avg_load_aas"] is not None,
                                        x["avg_load_aas"] or 0), reverse=True)
        return {"status": "ok" if wait_events else "no_data",
                "dbi_resource_id": dbi_resource_id,
                "period_minutes": period_minutes,
                "requested_limit": 20,
                "truncated_by_pi_limit": len(wait_events) >= 20,
                "page_truncated": bool(resp.get("NextToken")),
                "wait_events": wait_events, "count": len(wait_events)}
    except Exception as e:
        return _error(e, dbi_resource_id=dbi_resource_id)


# ---- residual 복구 병합 (add-only, 기존 정의 미변경) ----

import re

import sys

from botocore.config import Config

try:
    from tools.cloudwatch_integrity import (bounded_identifier, fetch_pi_pages, finite,
                                             normalize_datapoints, validate_window)
except ImportError:  # tools 패키지 경로가 없는 단독 로드(오프라인 테스트) 경로 보강
    # 패키지 경유로 재시도하면 tools/__init__ 전체 초기화(또는 선점된 tools 스텁)에 다시
    # 걸려 단독 로드가 실패한다. 필요한 것은 같은 디렉터리의 순수 헬퍼뿐이므로 평면 import.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from cloudwatch_integrity import (bounded_identifier, fetch_pi_pages, finite,
                                      normalize_datapoints, validate_window)

CONNECT_TIMEOUT_SECONDS = 5

OS_METRICS_LOOKBACK_SECONDS = 900

OS_METRICS_EVENT_LIMIT = 20

READ_TIMEOUT_SECONDS = 25

MAX_RETRY_ATTEMPTS = 3

def _client_config():
    return Config(connect_timeout=CONNECT_TIMEOUT_SECONDS,
                  read_timeout=READ_TIMEOUT_SECONDS,
                  retries={"max_attempts": MAX_RETRY_ATTEMPTS, "mode": "standard"})

def _get_logs_client():
    # O-T1(2026-10-25): Enhanced Monitoring(RDSOSMetrics) 조회용 — CloudWatch Logs.
    return boto3.client("logs", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=_client_config())

MAX_PERIOD_MINUTES = 1440  # PI/CloudWatch 호출 1건으로 다룰 상한(24시간)

CW_PERIOD_SECONDS = 300    # CloudWatch 집계 간격(5분)

_RETRYABLE_ERROR_CLASSES = {"ThrottlingException", "TooManyRequestsException",
                            "RequestLimitExceeded", "ServiceUnavailable",
                            "InternalFailure", "InternalServerError"}

_PERMISSION_ERROR_CLASSES = {"AccessDenied", "AccessDeniedException",
                             "UnauthorizedOperation", "AuthorizationErrorException"}

def _window(period_minutes):
    """(start, end, period_minutes) 를 돌려주고 입력을 검증한다.

    검증 실패를 조용히 보정하지 않고 ValueError 로 올린다 — 호출자가 '30분을 봤다'고
    오해하는 것이 가장 위험하다.
    """
    if not isinstance(period_minutes, int) or isinstance(period_minutes, bool):
        raise ValueError(f"period_minutes 는 정수여야 합니다: {period_minutes!r}")
    if period_minutes < 1 or period_minutes > MAX_PERIOD_MINUTES:
        raise ValueError(
            f"period_minutes 는 1..{MAX_PERIOD_MINUTES} 범위여야 합니다: {period_minutes}")
    # 창 규칙은 cloudwatch_integrity 와 공유한다 — CloudWatch/PI 도구가 서로 다른
    # 창 규칙을 쓰면 같은 기간을 물어도 다른 구간을 보고하게 된다.
    validate_window(period_minutes, CW_PERIOD_SECONDS)
    end = datetime.now(timezone.utc)
    return end - timedelta(minutes=period_minutes), end, period_minutes

def _error(e, **extra):
    """예외를 '분류된' 실패로 변환한다.

    권한거부/스로틀/그 외를 구분해야 AI 가 '데이터 없음(정상)' 과 '못 봤음' 을 섞지 않는다.
    """
    name = type(e).__name__
    code = ""
    response = getattr(e, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", "") or "")
    label = code or name
    out = {
        "status": "error",
        "error_class": name,
        "error_code": code,
        "error": str(e),
        "retryable": label in _RETRYABLE_ERROR_CLASSES,
        "permission_denied": label in _PERMISSION_ERROR_CLASSES,
    }
    out.update(extra)
    return out

_SQL_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")

_SQL_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_])")

SQL_TEXT_MAX_CHARS = 4000

def _mask_sql(text):
    """SQL 원문에서 리터럴/숫자를 가린 뒤 길이를 제한한다.

    반환: (masked_text, flags) — flags 는 masked/truncated 여부를 공시한다.
    PII 는 주로 WHERE 절 리터럴에 들어오므로 기본적으로 모두 가린다.
    """
    if text is None:
        return None, {"masked": False, "truncated": False, "original_chars": 0}
    original = str(text)
    masked = _SQL_LITERAL_RE.sub("'?'", original)
    masked = _SQL_NUMBER_RE.sub("?", masked)
    truncated = len(masked) > SQL_TEXT_MAX_CHARS
    if truncated:
        masked = masked[:SQL_TEXT_MAX_CHARS]
    return masked, {"masked": True, "truncated": truncated,
                    "original_chars": len(original)}

@tool
def get_oracle_pi_capability(dbi_resource_id: str) -> dict:
    """해당 인스턴스에서 Database Insights(PI)로 실제 조회 가능한 메트릭/차원을 확인합니다.

    PI 가 비활성이거나 권한이 없을 때 '값이 0/정상' 으로 오독하지 않도록, 진단 전에
    가용성 자체를 먼저 확정하는 용도입니다 (RDS Oracle).
    """
    if not dbi_resource_id:
        return {"status": "invalid_input", "error": "dbi_resource_id 가 필요합니다."}
    pi = _get_pi_client()
    out = {"status": "ok", "dbi_resource_id": dbi_resource_id,
           "metrics": None, "dimensions": None}
    try:
        resp = pi.list_available_resource_metrics(
            ServiceType="RDS", Identifier=dbi_resource_id,
            MetricTypes=["os", "db"],
        )
        out["metrics"] = sorted({m.get("Metric", "") for m in resp.get("Metrics", [])
                                 if m.get("Metric")})
        out["metrics_truncated"] = bool(resp.get("NextToken"))
    except Exception as e:
        out["metrics_error"] = _error(e)
        out["status"] = "partial"
    try:
        resp = pi.list_available_resource_dimensions(
            ServiceType="RDS", Identifier=dbi_resource_id,
            Metrics=["db.load.avg"],
        )
        dims = []
        for item in resp.get("MetricDimensions", []):
            for group in item.get("Groups", []):
                dims.append({
                    "group": group.get("Group", ""),
                    "dimensions": sorted(d.get("Identifier", "")
                                         for d in group.get("Dimensions", [])),
                })
        out["dimensions"] = dims
        out["dimensions_truncated"] = bool(resp.get("NextToken"))
    except Exception as e:
        out["dimensions_error"] = _error(e)
        out["status"] = "partial"
    if out["metrics"] is None and out["dimensions"] is None:
        out["status"] = "unavailable"
        out["note"] = ("PI 메트릭/차원 목록을 모두 조회하지 못했다 — Performance Insights 비활성 또는 "
                       "pi:ListAvailableResourceMetrics/Dimensions 권한 부재. "
                       "'부하 없음' 으로 해석하면 안 된다.")
    return out

@tool
def get_oracle_sql_full_text(dbi_resource_id: str, sql_id: str) -> dict:
    """Database Insights 에서 특정 sql_id 의 SQL 전문을 조회합니다 (마스킹 후 반환).

    수집기(Prometheus)는 sql_id 만 라벨로 노출하므로, 원문은 사건 발생 시 이 도구로만
    가져옵니다. 리터럴/숫자는 모두 '?' 로 가려지며 절단 여부를 함께 보고합니다.
    """
    if not dbi_resource_id or not sql_id:
        return {"status": "invalid_input",
                "error": "dbi_resource_id 와 sql_id 가 모두 필요합니다."}
    pi = _get_pi_client()
    try:
        resp = pi.get_dimension_key_details(
            ServiceType="RDS", Identifier=dbi_resource_id,
            Group="db.sql", GroupIdentifier=sql_id,
            RequestedDimensions=["statement"],
        )
    except Exception as e:
        return _error(e, dbi_resource_id=dbi_resource_id, sql_id=sql_id)

    details = resp.get("Dimensions", []) or []
    for dim in details:
        # PI Status: AVAILABLE / PROCESSING / UNAVAILABLE — PROCESSING 을 '없음' 으로
        # 보고하면 재시도 기회를 잃는다. 상태를 그대로 전달한다.
        status = dim.get("Status", "UNKNOWN")
        value = dim.get("Value")
        if status != "AVAILABLE" or value is None:
            return {"status": "not_available", "pi_status": status,
                    "dbi_resource_id": dbi_resource_id, "sql_id": sql_id,
                    "sql_text_masked": None,
                    "note": ("PI 가 아직 전문을 제공하지 않았다(PROCESSING 이면 잠시 후 재시도, "
                             "UNAVAILABLE 이면 보존 기간 경과 또는 수집 대상 아님).")}
        masked, flags = _mask_sql(value)
        return {"status": "ok", "dbi_resource_id": dbi_resource_id, "sql_id": sql_id,
                "pi_status": status, "sql_text_masked": masked,
                "sql_text_flags": flags,
                "masking": "literals and numbers replaced with ?"}
    return {"status": "no_data", "dbi_resource_id": dbi_resource_id, "sql_id": sql_id,
            "sql_text_masked": None,
            "note": "PI 응답에 statement 차원이 없었다 — sql_id 오타 또는 보존 기간 경과."}

@tool
def get_oracle_load_attribution(
    dbi_resource_id: str,
    group: Literal["db.sql", "db.wait_event", "db.user", "db.session_type"] = "db.wait_event",
    partition_by_wait: bool = True,
    limit: int = 10,
    period_minutes: int = 30,
) -> dict:
    """DB Load(AAS)를 선택한 축으로 귀속시키고, 각 항목을 대기 이벤트로 분해합니다.

    get_oracle_db_load/top_sql 은 단일 축 집계만 보여주므로 'Top SQL 이 왜 느린지'(어떤 대기
    때문인지)를 한 번에 알 수 없습니다. describe_dimension_keys 의 PartitionBy 로 두 축을
    교차시켜 그 공백을 메웁니다 (RDS Oracle).
    """
    if not dbi_resource_id:
        return {"status": "invalid_input", "error": "dbi_resource_id 가 필요합니다."}
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 25:
        return {"status": "invalid_input", "error": f"limit 은 1..25 여야 합니다: {limit!r}"}
    try:
        start_time, end_time, period_minutes = _window(period_minutes)
    except ValueError as e:
        return {"status": "invalid_input", "error": str(e)}

    pi = _get_pi_client()
    params = {
        "ServiceType": "RDS", "Identifier": dbi_resource_id,
        "StartTime": start_time, "EndTime": end_time,
        "Metric": "db.load.avg",
        "GroupBy": {"Group": group, "Limit": limit},
        "PeriodInSeconds": 300,
    }
    if partition_by_wait and group != "db.wait_event":
        params["PartitionBy"] = {"Group": "db.wait_event", "Limit": 10}
    try:
        resp = pi.describe_dimension_keys(**params)
    except Exception as e:
        return _error(e, dbi_resource_id=dbi_resource_id, group=group)

    partition_names = list(resp.get("PartitionKeys", []) or [])
    partition_labels = [p.get("Dimensions", {}).get("db.wait_event.name", "")
                        for p in partition_names]
    keys = []
    for item in resp.get("Keys", []) or []:
        dims = item.get("Dimensions", {}) or {}
        raw_text = dims.get("db.sql.statement")
        entry = {"dimensions": {k: v for k, v in dims.items()
                                if k != "db.sql.statement"},
                 "total_load_aas": item.get("Total")}
        if raw_text:
            masked, flags = _mask_sql(raw_text)
            entry["sql_text_masked"] = masked
            entry["sql_text_flags"] = flags
        partitions = item.get("Partitions") or []
        if partitions:
            entry["by_wait_event"] = [
                {"wait_event": partition_labels[i] if i < len(partition_labels) else "UNKNOWN",
                 "load_aas": value}
                for i, value in enumerate(partitions) if value
            ]
        keys.append(entry)

    # AlignedStartTime/AlignedEndTime 은 PI 가 실제로 집계한 구간이며 요청 창과 다를 수 있다.
    #   이 값을 숨기면 '요청한 30분' 으로 오해한 채 결론이 나간다.
    return {
        "status": "ok" if keys else "no_data",
        "dbi_resource_id": dbi_resource_id,
        "group": group,
        "requested_period_minutes": period_minutes,
        "aligned_start_time": (resp.get("AlignedStartTime").isoformat()
                               if resp.get("AlignedStartTime") else None),
        "aligned_end_time": (resp.get("AlignedEndTime").isoformat()
                             if resp.get("AlignedEndTime") else None),
        "total_load_aas": resp.get("Total"),
        "requested_limit": limit,
        "truncated": bool(resp.get("NextToken")) or len(keys) >= limit,
        "partitioned_by": "db.wait_event" if "PartitionBy" in params else None,
        "sql_text_masking": "literals and numbers replaced with ?",
        "keys": keys, "count": len(keys),
    }

@tool
def get_oracle_os_process_list(dbi_resource_id: str, top_n: int = 10) -> dict:
    """Enhanced Monitoring(RDSOSMetrics) 로그에서 OS 프로세스 목록 스냅샷을 가져옵니다.

    CloudWatch 메트릭은 인스턴스 합계만 제공해 'CPU 를 쓰는 주체가 Oracle 서버 프로세스인지
    백업/에이전트인지' 를 가릴 수 없습니다. 이 도구는 그 한 축만 온디맨드로 채웁니다 (RDS Oracle).

    전제: Enhanced Monitoring 활성 + logs:FilterLogEvents 권한(기존 정책에 이미 부여됨).
    둘 중 하나라도 없으면 'unavailable' 로 보고하며 0 으로 대체하지 않습니다.
    """
    if not dbi_resource_id:
        return {"status": "invalid_input", "error": "dbi_resource_id 가 필요합니다."}
    if not isinstance(top_n, int) or isinstance(top_n, bool) or not 1 <= top_n <= 50:
        return {"status": "invalid_input", "error": f"top_n 은 1..50 여야 합니다: {top_n!r}"}
    logs = _get_logs_client()
    start_ms = int((datetime.now(timezone.utc).timestamp() - OS_METRICS_LOOKBACK_SECONDS) * 1000)
    try:
        # logs:GetLogEvents 는 정책에서 의도적으로 제외돼 있다. 이미 허용된
        # logs:FilterLogEvents 로 동등한 유계 조회를 한다(스트림 고정 + 시간창 + 건수 상한).
        resp = logs.filter_log_events(
            logGroupName="RDSOSMetrics", logStreamNames=[dbi_resource_id],
            startTime=start_ms, limit=OS_METRICS_EVENT_LIMIT,
        )
    except Exception as e:
        err = _error(e, dbi_resource_id=dbi_resource_id)
        err["note"] = ("RDSOSMetrics 로그 조회 실패 — Enhanced Monitoring 미활성, 스트림 이름 불일치"
                       "(DbiResourceId 를 사용해야 한다), 또는 logs:FilterLogEvents 권한 부재.")
        return err

    events = [e for e in (resp.get("events") or []) if isinstance(e, dict)]
    if not events:
        return {"status": "no_data", "dbi_resource_id": dbi_resource_id,
                "lookback_seconds": OS_METRICS_LOOKBACK_SECONDS,
                "note": ("최근 %d초 창의 RDSOSMetrics 이벤트가 없다 — Enhanced Monitoring 활성 "
                         "여부와 granularity 를 확인한다. 0 으로 대체하지 않는다."
                         % OS_METRICS_LOOKBACK_SECONDS)}
    # filter_log_events 는 시간순 보장이 없으므로 timestamp 최대값을 고른다.
    latest = max(events, key=lambda e: e.get("timestamp") or 0)
    try:
        payload = json.loads(latest.get("message", "{}"))
    except (ValueError, TypeError) as e:
        return {"status": "parse_error", "error_class": type(e).__name__,
                "error": str(e), "dbi_resource_id": dbi_resource_id}

    processes = payload.get("processList") or []
    if not isinstance(processes, list):
        processes = []
    ranked = sorted(processes, key=lambda p: p.get("cpuUsedPc") or 0, reverse=True)
    top = [{"name": p.get("name", "UNKNOWN"),
            "cpu_used_pct": p.get("cpuUsedPc"),
            "memory_used_pct": p.get("memoryUsedPc"),
            "rss_kb": p.get("rss"),
            "vss_kb": p.get("vss"),
            "parent_id": p.get("parentID")}
           for p in ranked[:top_n]]
    return {
        "status": "ok",
        "dbi_resource_id": dbi_resource_id,
        "lookback_seconds": OS_METRICS_LOOKBACK_SECONDS,
        "events_scanned": len(events),
        "selected_event_timestamp_ms": latest.get("timestamp"),
        "events_truncated": len(events) >= OS_METRICS_EVENT_LIMIT,
        "snapshot_timestamp": payload.get("timestamp"),
        "uptime": payload.get("uptime"),
        "num_vcpus": payload.get("numVCPUs"),
        "process_count": len(processes),
        "returned": len(top),
        "truncated": len(processes) > len(top),
        "top_processes": top,
        "note": ("단일 시점 스냅샷이며 구간 평균이 아니다. processList 는 Enhanced Monitoring "
                 "granularity 주기(기본 60초)로만 갱신된다."),
    }


# ---- P1 계약 복구 (2026-11-05): 2026-10-25 승인본(collector-completeness) 의
#      공유 헬퍼만 add-only 로 복원한다. 결측을 0 으로 접지 않기 위한 전제이며,
#      기존 정의는 이름 단위로만 교체했다(파일 전체 덮어쓰기 아님).

# O-T2(2026-10-25): PI 는 NextToken 으로 결과를 쪼갠다. 과거엔 1회 호출 결과만 보고
#   page_truncated 를 표시한 뒤 중단해, 상위 기여 SQL/대기가 잘려도 "상위 N 에 없으니
#   원인이 아니다" 라는 잘못된 배제가 가능했다. 첫 호출은 직접 해서 응답 envelope
#   (AlignedStartTime/AlignedEndTime)을 보존하고, NextToken 이 있을 때만 공유 헬퍼
#   fetch_pi_pages 로 유계 추가 수집한다. 반환은 단일 응답과 같은 모양이라 호출부는
#   그대로 쓰고, NextToken 은 "상한에 걸려 실제로 잘렸을 때만" 남는다.
MAX_PI_PAGES = 5
MAX_PI_ROWS = 200



class _PiPageCounter:
    """fetch_pi_pages 가 실제로 호출한 페이지 수를 세기 위한 읽기 전용 위임 래퍼.

    [LeadReview 2026-10-25] pages_scanned 를 len(issues) 로 추정하던 계산은 거짓이었다
    (issues 는 사유 목록이고 페이지 수가 아니다). 호출 자체를 세어 보고한다.
    """

    def __init__(self, client):
        self._client = client
        self.calls = 0

    def get_resource_metrics(self, **kwargs):
        self.calls += 1
        return self._client.get_resource_metrics(**kwargs)


def _avg(values):
    """유한값이 하나도 없으면 0 이 아니라 None(모름)을 돌려준다.

    finite() 로 NaN/Inf 를 떨어낸다 — 하나만 섞여도 평균 전체가 오염된다.
    """
    vals = [v for v in (finite(v) for v in values) if v is not None]
    if not vals:
        return None
    return round(sum(vals) / len(vals), 4)


def _invalid(reason, **extra):
    out = {"status": "invalid_input", "error": reason}
    out.update(extra)
    return out


def _check_identifier(value, field):
    """빈/비문자열/과도한 길이의 식별자는 AWS 호출 전에 거부한다.

    빈 식별자로 호출하면 서비스가 ValidationException 을 내는데, 그 실패는
    '대상이 없다' 와 구분되지 않아 결국 "부하 0" 으로 읽히게 된다.
    """
    if not bounded_identifier(value):
        return _invalid(f"{field} 는 1..256자 문자열이어야 합니다: {value!r}")
    return None


def _check_limit(value, field="limit", maximum=50):
    if type(value) is not int or not 1 <= value <= maximum:
        return _invalid(f"{field} 는 1..{maximum} 범위 정수여야 합니다: {value!r}")
    return None


def _metric_key(metric):
    """MetricList 항목의 안정적 중복 제거 키(비정형 Key 는 repr 로 접는다)."""
    key = metric.get("Key") if isinstance(metric, dict) else None
    try:
        return json.dumps(key, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(key)


def _pi_fetch(pi, kwargs):
    """get_resource_metrics 를 유계 페이지네이션으로 수집해 단일 응답 모양으로 돌려준다."""
    resp = pi.get_resource_metrics(**kwargs)
    if not isinstance(resp, dict):
        raise ValueError("INVALID_PI_RESPONSE")
    first_page = [m for m in (resp.get("MetricList") or []) if isinstance(m, dict)]
    rows = first_page[:MAX_PI_ROWS]
    dropped_first_page = len(first_page) > len(rows)
    merged = {"MetricList": rows,
              "AlignedStartTime": resp.get("AlignedStartTime"),
              "AlignedEndTime": resp.get("AlignedEndTime"),
              "pages_scanned": 1,
              "page_issues": []}
    token = resp.get("NextToken")
    if dropped_first_page or (token and len(rows) >= MAX_PI_ROWS):
        # [LeadReview 2026-10-25] 첫 페이지만으로 행 상한에 닿은 경우를 조용히 버리면
        # 잘린 결과가 전수처럼 보였다. 행을 버렸거나 남은 토큰이 있으면 잘림으로 공시한다.
        merged["page_issues"] = ["RESULT_CAP"]
        merged["NextToken"] = "TRUNCATED"
        return merged
    if not token:
        return merged
    follow = dict(kwargs)
    follow["NextToken"] = token
    counter = _PiPageCounter(pi)
    # 남은 예산만 추가로 읽는다. 상한을 MAX_PI_ROWS 로 다시 주면 1페이지 분량만큼
    # 총량이 상한을 넘어, 버려진 행이 공시 없이 사라졌다.
    extra, issues = fetch_pi_pages(counter, "get_resource_metrics", follow, "MetricList",
                                   max_pages=MAX_PI_PAGES - 1,
                                   max_items=MAX_PI_ROWS - len(rows))
    issues = list(issues)
    seen = {_metric_key(m) for m in rows}
    for metric in extra:
        if not isinstance(metric, dict):
            continue
        if len(rows) >= MAX_PI_ROWS:
            if "RESULT_CAP" not in issues:
                issues.append("RESULT_CAP")
            break
        mkey = _metric_key(metric)
        if mkey in seen:
            continue
        seen.add(mkey)
        rows.append(metric)
    merged["page_issues"] = issues
    merged["pages_scanned"] = 1 + counter.calls
    if issues:
        # fetch_pi_pages 는 토큰을 끝까지 소진했을 때만 issues 가 빈다. 상한(PAGE_CAP/
        # RESULT_CAP)이든 토큰 이상(REPEATED_OR_INVALID_PAGE_TOKEN)이든 페이지 실패
        # (PAGE_FETCH_FAILED)든, 남은 결과를 못 읽었다는 뜻이므로 모두 잘림으로 공시한다.
        # 서명 토큰 원문은 노출하지 않는다.
        merged["NextToken"] = "TRUNCATED"
    return merged


def _cw_aggregate(points, stat):
    """정규화된 datapoint 를 통계 의미대로 집계한다(Sum=합산, Max/Min=창 집계, 그 외 평균).

    [FullScan3x B4-S08] 과거엔 datapoints[-1] 로 '마지막 5분 버킷' 만 보고 창 값처럼
    광고해 급증이 1/6 로 축소됐다. 유효값이 없으면 None — 결측을 0 으로 접지 않는다.
    """
    vals = [v for v in (finite(p.get(stat)) for p in points) if v is not None]
    if not vals:
        return None
    if stat == "Sum":
        return round(sum(vals), 4)
    if stat == "Maximum":
        return round(max(vals), 4)
    if stat == "Minimum":
        return round(min(vals), 4)
    return round(sum(vals) / len(vals), 4)


def _cw_metric(cw, namespace, metric_name, dimensions, stat, unit,
               start, end, period_minutes):
    """CloudWatch 메트릭 1건을 '정규화 후' 집계한 항목으로 돌려준다.

    창 밖/중복/비유한 datapoint 를 걸러낸 뒤에만 집계하고, 걸러낸 사유를
    integrity_issues 로 공시한다 — 조용히 버리면 평균이 왜 달라졌는지 알 수 없다.
    실패는 _error 로 분류한다(권한거부를 '0' 으로 읽지 않기 위함).
    """
    try:
        resp = cw.get_metric_statistics(
            Namespace=namespace, MetricName=metric_name, Dimensions=dimensions,
            StartTime=start, EndTime=end,
            Period=CW_PERIOD_SECONDS, Statistics=[stat],
        )
    except Exception as e:
        return _error(e, metric=metric_name, statistic=stat)
    rows = resp.get("Datapoints") if isinstance(resp, dict) else None
    points, issues = normalize_datapoints(rows, [stat], start, end)
    agg = _cw_aggregate(points, stat)
    if agg is None:
        entry = {"value": None, "status": "no_data", "statistic": stat}
    else:
        entry = {"value": agg, "unit": unit, "statistic": stat,
                 "period_seconds": CW_PERIOD_SECONDS,
                 "window_minutes": period_minutes,
                 "datapoints": len(points),
                 "timestamp": points[-1]["timestamp"]}
    if issues:
        entry["integrity_issues"] = issues
    return entry
