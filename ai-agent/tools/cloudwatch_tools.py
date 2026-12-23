import re
"""
CloudWatch Database Insights Tools

CloudWatch 및 Performance Insights API를 통해 Aurora PostgreSQL 메트릭을 수집합니다.
읽기 전용이며, AWS API 호출만 수행합니다.
"""

from datetime import datetime, timedelta, timezone
from typing import Literal

import os
from botocore.config import Config as BotoConfig
import boto3  # R7-DIAG-010: region 빈 문자열 → None 정규화(boto3 기본 리전 사용)
from strands import tool

try:
    from tools.cloudwatch_integrity import (fetch_pi_pages, finite,
                                             normalize_datapoints, validate_window)
    from tools import time_window as tw
except ImportError:  # 단독 로드(오프라인 테스트): 같은 디렉터리의 순수 헬퍼만 평면 import
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from cloudwatch_integrity import (fetch_pi_pages, finite,
                                      normalize_datapoints, validate_window)
    import time_window as tw


def _aws_client_config():
    """Bound SDK connection/read waits and retries, not total diagnosis duration.

    Each attempt has 3s connect / 8s socket-read timeouts and at most 2 total
    attempts. DNS, credential resolution, retry backoff and multiple API calls
    mean these settings are not a hard end-to-end deadline.
    """
    return BotoConfig(connect_timeout=3, read_timeout=8,
                      retries={"total_max_attempts": 2, "mode": "standard"})


def _range(start_time: str, end_time: str, default_minutes: int):
    """(start, end, error). 구간이 잘못되면 error 문자열 (도구는 예외 대신 error 결과를 돌려준다)."""
    try:
        s, e = tw.resolve(start_time, end_time, default_minutes)
        return s, e, None
    except ValueError as exc:
        return None, None, str(exc)


def _resolve_cw_dim(db_identifier):
    """R7-DIAG-016: Aurora 클러스터면 DBClusterIdentifier, 아니면 DBInstanceIdentifier."""
    try:
        import os as _os
        _rds = boto3.client("rds", region_name=_os.environ.get("AWS_REGION", "ap-northeast-2"), config=_aws_client_config())
        _rds.describe_db_clusters(DBClusterIdentifier=db_identifier)
        return "DBClusterIdentifier"
    except Exception:
        return "DBInstanceIdentifier"

def _get_pi_client(region: str = None):
    """Performance Insights 클라이언트 생성."""
    return boto3.client("pi", region_name=(region or None) or os.getenv("AWS_REGION", "ap-northeast-2"), config=_aws_client_config())


def _get_cw_client(region: str = None):
    """CloudWatch 클라이언트 생성."""
    return boto3.client("cloudwatch", region_name=(region or None) or os.getenv("AWS_REGION", "ap-northeast-2"), config=_aws_client_config())



def _pi_identifier(db_identifier: str) -> str:
    """Performance Insights Identifier = DbiResourceId (db-XXXX). 이름에 'db-' 를 붙이는 방식은 잘못됨.

    인스턴스 → 클러스터(Writer 인스턴스) 순으로 조회. 이미 db- 로 시작하는 리소스 ID면 그대로 사용.
    """
    if re.match(r"^db-[A-Z0-9]{10,}$", db_identifier or ""):
        return db_identifier
    rds = boto3.client("rds", region_name=os.environ.get("AWS_REGION", "ap-northeast-2"), config=_aws_client_config())
    try:
        return rds.describe_db_instances(DBInstanceIdentifier=db_identifier)["DBInstances"][0]["DbiResourceId"]
    except Exception:
        pass
    cl = rds.describe_db_clusters(DBClusterIdentifier=db_identifier)["DBClusters"][0]
    writer = next((m["DBInstanceIdentifier"] for m in cl.get("DBClusterMembers", []) if m.get("IsClusterWriter")), None)
    if not writer:
        raise ValueError(f"클러스터 {db_identifier} 의 writer 인스턴스를 찾을 수 없음")
    return rds.describe_db_instances(DBInstanceIdentifier=writer)["DBInstances"][0]["DbiResourceId"]

@tool
def get_database_insight_metrics(
    db_identifier: str,
    metric_group: Literal["db_load", "cpu", "connections", "throughput"] = "db_load",
    period_minutes: int = 15,
    start_time: str = "",
    end_time: str = "",
) -> dict:
    """
    CloudWatch Database Insights에서 핵심 메트릭을 조회합니다.

    Evidence Chain의 'Metric Context' 단계에서 사용합니다.
    DB Load (AAS), CPU 사용률, 활성 연결 수, 처리량 등을 조회합니다.

    Args:
        db_identifier: Aurora 클러스터 또는 인스턴스 식별자
            (예: "my-aurora-cluster")
        metric_group: 조회할 메트릭 그룹
            - "db_load": DB Load (Average Active Sessions)
            - "cpu": CPU 사용률 (%)
            - "connections": 활성 연결 수
            - "throughput": 읽기/쓰기 처리량 (IOPS)
        period_minutes: 조회 기간 (분, 기본 15분). start_time 을 주면 무시
        start_time: 조회 시작 (ISO 8601 UTC, 예: 2026-11-09T12:00:00Z). 조사 중에는 incident_window.start
        end_time: 조회 끝 (ISO 8601 UTC). 비우면 지금

    Returns:
        메트릭 데이터와 통계를 포함하는 딕셔너리:
        {
            "metric_group": "db_load",
            "period": {"start": "...", "end": "..."},
            "datapoints": [{"timestamp": "...", "value": 2.5}],
            "statistics": {"avg": 2.5, "max": 8.1, "min": 0.3, "latest": 2.5, "count": 3},
            "issues": ["UNCONSUMED_PAGE", ...],
            "status": "OK" | "PARTIAL" | "NO_DATA"
        }

        값이 없는 구간은 0 으로 채우지 않고 행 자체를 만들지 않으며, 그 사유는 issues 로
        올라간다. 수집이 전혀 없으면 status 는 NO_DATA 다(정상 0 이 아니다).
    """
    # 창 검증은 클라이언트 생성 이전이다 — 잘못된 기간으로 API 를 먼저 때리면
    # 호출자는 '요청한 기간을 봤다'고 오해한 채 부분 결과를 받는다.
    # 명시 구간(start_time)은 time_window 계약(7일·15일·미래 거부)과 period_for(≤500점)가 검증한다.
    if not start_time:
        validate_window(period_minutes, 60)
    start_time, end_time, err = _range(start_time, end_time, period_minutes)
    if err:
        return {"error": err, "metric_group": metric_group}
    period_minutes = int((end_time - start_time).total_seconds() // 60)
    step = tw.period_for(start_time, end_time)
    pi_client = _get_pi_client()
    cw_client = _get_cw_client()

    # 메트릭 그룹별 쿼리 구성
    metric_queries = {
        "db_load": {
            "service": "pi",
            "metric": "db.load.avg",
            "description": "Average Active Sessions (AAS)",
        },
        "cpu": {
            "service": "cloudwatch",
            "namespace": "AWS/RDS",
            "metric_name": "CPUUtilization",
            "stat": "Average",
            "description": "CPU Utilization (%)",
        },
        "connections": {
            "service": "cloudwatch",
            "namespace": "AWS/RDS",
            "metric_name": "DatabaseConnections",
            "stat": "Average",
            "description": "Active Database Connections",
        },
        "throughput": {
            "service": "cloudwatch",
            "namespace": "AWS/RDS",
            "metric_name": "ReadIOPS",
            "stat": "Average",
            "description": "Read IOPS",
        },
    }

    query_config = metric_queries[metric_group]
    issues = []

    if query_config["service"] == "pi":
        # Performance Insights API 사용
        response = pi_client.get_resource_metrics(
            ServiceType="RDS",
            Identifier=_pi_identifier(db_identifier),
            MetricQueries=[
                {
                    "Metric": query_config["metric"],
                }
            ],
            StartTime=start_time,
            EndTime=end_time,
            PeriodInSeconds=min(p for p in (60, 300, 3600, 86400) if p >= step) if step <= 86400 else 86400,
        )

        # [FullScan3x B5-10] 기본값 [{}] 는 키가 '없을 때만' 적용된다. PI 가 MetricList: [](데이터 없음,
        #   PI 활성 직후 흔함)를 주면 [0] 에서 IndexError 가 도구 밖으로 전파됐다. `or [{}]` 로 빈 리스트도 방어.
        metric_list = response.get("MetricList") or [{}]
        if response.get("NextToken"):
            # 다음 페이지를 읽지 않았다는 사실을 남긴다. 남은 페이지를 조용히 버리면
            # 부분 구간이 '전 구간'으로 읽힌다.
            issues.append("UNCONSUMED_PAGE")
        if len(metric_list) > 1:
            issues.append("UNCONSUMED_METRIC_SERIES")
        # PI 는 버킷을 창 끝 시각으로 라벨링하기도 한다. 끝을 배타로 두면 최신 1구간이
        # 조용히 탈락하고 결과가 PARTIAL 로 바뀐다 — 요청한 끝 시각까지 포함해 읽는다.
        rows, row_issues = normalize_datapoints(
            metric_list[0].get("DataPoints", []), ["Value"], start_time, end_time,
            end_inclusive=True)
        issues.extend(row_issues)
        # 값이 없는 구간은 0 이 아니라 '없음' 이다 — 행을 만들지 않는다.
        datapoints = [{"timestamp": row["timestamp"], "value": row["Value"]} for row in rows]

    else:
        # CloudWatch API 사용
        response = cw_client.get_metric_statistics(
            Namespace=query_config["namespace"],
            MetricName=query_config["metric_name"],
            Dimensions=[
                {"Name": _resolve_cw_dim(db_identifier), "Value": db_identifier},  # R7-DIAG-016
            ],
            StartTime=start_time,
            EndTime=end_time,
            Period=step,
            Statistics=[query_config["stat"]],
        )

        stat = query_config["stat"]
        rows, row_issues = normalize_datapoints(
            response.get("Datapoints", []), [stat], start_time, end_time)
        issues.extend(row_issues)
        datapoints = [{"timestamp": row["timestamp"], "value": row[stat]} for row in rows]

    # 통계 계산
    values = [dp["value"] for dp in datapoints]
    statistics = {}
    if values:
        statistics = {
            "avg": round(sum(values) / len(values), 2),
            "max": round(max(values), 2),
            "min": round(min(values), 2),
            "latest": round(values[-1], 2) if values else None,
            "count": len(values),
        }

    return {
        "metric_group": metric_group,
        "description": query_config["description"],
        "db_identifier": db_identifier,
        "period": {
            "start": start_time.isoformat(),
            "end": end_time.isoformat(),
            "minutes": period_minutes,
        },
        "datapoints": datapoints,
        "statistics": statistics,
        "issues": sorted(set(issues)),
        "status": "PARTIAL" if issues else ("OK" if datapoints else "NO_DATA"),
    }


@tool
def get_top_sql(
    db_identifier: str,
    sort_by: Literal["execution_time", "calls", "rows", "shared_blks_hit"] = "execution_time",
    limit: int = 10,
    start_time: str = "",
    end_time: str = "",
) -> dict:
    """
    Performance Insights에서 Top SQL을 조회합니다.

    Evidence Chain의 'Top SQL' 단계에서 사용합니다.
    DB Load에 가장 많이 기여하는 SQL 문을 식별합니다.

    Args:
        db_identifier: Aurora 클러스터 식별자
        sort_by: 정렬 기준
            - "execution_time": 총 실행 시간 (기본값)
            - "calls": 호출 횟수
            - "rows": 반환/영향 행 수
            - "shared_blks_hit": 버퍼 히트 수
        limit: 반환할 SQL 수 (기본 10, 최대 25)
        start_time: 조회 시작 (ISO 8601 UTC). 비우면 최근 15분. 조사 중에는 incident_window.start
        end_time: 조회 끝 (ISO 8601 UTC). 비우면 지금

    Returns:
        Top SQL 목록:
        {
            "sort_by": "execution_time",
            "sql_count": 1,
            "sql_list": [
                {
                    "sql_id": "abc123",
                    "sql_text": None,                       # 본문 비노출
                    "sql_text_scope": "WITHHELD_USE_SQL_ID_IN_PI",
                    "db_user": "N/A",
                    "metric": "db.load.avg",                # PI 순위 지표(sort_by 와 무관)
                    "metric_value": 1.23,
                    "load_contribution": 1.23,              # metric 이 db.load.avg 일 때만 값
                    "partitions": {}
                }
            ],
            "issues": [...],
            "status": "OK" | "PARTIAL" | "NO_DATA"
        }
    """
    start_time, end_time, err = _range(start_time, end_time, 15)
    if err:
        return {"error": err, "db_identifier": db_identifier}
    pi_client = _get_pi_client()

    # DescribeDimensionKeys 의 Metric 은 db.load.avg 같은 부하 지표만 받는다 (db.sql_tokenized.stats.* 는
    # GetResourceMetrics 전용, 넣으면 InvalidArgumentException). 엔진과 상관없이 부하 기여 순으로 정렬하고,
    # sort_by 는 응답에 그대로 남긴다 — 행의 metric 라벨이 실제 순위 지표를 밝힌다
    metric = "db.load.avg"
    keys, issues = fetch_pi_pages(
        pi_client,
        "describe_dimension_keys",
        {
            "ServiceType": "RDS",
            "Identifier": _pi_identifier(db_identifier),
            "StartTime": start_time,
            "EndTime": end_time,
            "Metric": metric,
            "GroupBy": {"Group": "db.sql_tokenized", "Limit": min(limit, 25)},
        },
        "Keys",
    )

    sql_list = []
    for key in keys:
        dimensions = key.get("Dimensions", {}) if isinstance(key, dict) else {}
        if not isinstance(dimensions, dict):
            dimensions = {}
        value = finite(key.get("Total")) if isinstance(key, dict) else None
        if value is None:
            issues.append("MISSING_OR_INVALID_STATISTIC")
        sql_list.append(
            {
                "sql_id": dimensions.get("db.sql_tokenized.id", "unknown"),
                # db.sql_tokenized.statement 는 토큰화본이어도 질의 본문이다. 진단 식별은
                # sql_id 로 하고 본문은 도구 출력에 담지 않는다.
                "sql_text": None,
                "sql_text_scope": "WITHHELD_USE_SQL_ID_IN_PI",
                "db_user": dimensions.get("db.sql_tokenized.db_id", "N/A"),
                "metric": metric,
                "metric_value": round(value, 4) if value is not None else None,
                # Total 은 정렬 기준 메트릭(호출수/시간 등)의 값이다. db.load.avg 가 아니면
                # 부하 기여도가 아니므로 그렇게 라벨링하지 않는다.
                "load_contribution": round(value, 4) if (
                    value is not None and metric == "db.load.avg") else None,
                "partitions": key.get("Partitions", {}) if isinstance(key, dict) else {},
            }
        )

    return {
        "db_identifier": db_identifier,
        "sort_by": sort_by,
        "period": {
            "start": start_time.isoformat(),
            "end": end_time.isoformat(),
        },
        "sql_count": len(sql_list),
        "sql_list": sql_list,
        "issues": sorted(set(issues)),
        "status": "PARTIAL" if issues else ("OK" if sql_list else "NO_DATA"),
    }


@tool
def get_wait_events(
    db_identifier: str,
    period_minutes: int = 15,
    start_time: str = "",
    end_time: str = "",
) -> dict:
    """
    반환된 Top N Wait Event 안에서의 비율을 조회합니다(분모는 observed_top_waits_aas, 전체 DB 비율 아님).

    Evidence Chain의 'Wait Event' 단계에서 사용합니다.
    데이터베이스가 무엇을 대기하고 있는지 카테고리별로 분석합니다.

    Args:
        db_identifier: Aurora 클러스터 식별자
        period_minutes: 조회 기간 (분). start_time 을 주면 무시
        start_time: 조회 시작 (ISO 8601 UTC). 조사 중에는 incident_window.start
        end_time: 조회 끝 (ISO 8601 UTC). 비우면 지금

    Returns:
        Wait event 분류(상위 N 개만):
        {
            "observed_top_waits_aas": 4.3,   # 돌려받은 상위 이벤트 AAS 합
            "total_waits_aas": None,         # 전체 DB 대기 AAS 는 이 API 로 알 수 없다
            "categories": [
                {"wait_event": "DataFileRead", "wait_type": "IO", "aas": 3.1,
                 "pct": 72.1, "pct_scope": "RETURNED_TOP_WAIT_EVENTS_ONLY"},
                ...
            ],
            "issues": [...],
            "status": "OK" | "PARTIAL" | "NO_DATA"
        }

        pct 의 분모는 observed_top_waits_aas 다. 전체 대기 대비 비율로 읽으면 안 된다.
    """
    if not start_time:
        validate_window(period_minutes, 60)
    start_time, end_time, err = _range(start_time, end_time, period_minutes)
    if err:
        return {"error": err, "db_identifier": db_identifier}
    period_minutes = int((end_time - start_time).total_seconds() // 60)
    pi_client = _get_pi_client()

    # Wait Event별 DB Load 조회
    keys, issues = fetch_pi_pages(
        pi_client,
        "describe_dimension_keys",
        {
            "ServiceType": "RDS",
            "Identifier": _pi_identifier(db_identifier),
            "StartTime": start_time,
            "EndTime": end_time,
            "Metric": "db.load.avg",
            "GroupBy": {"Group": "db.wait_event", "Limit": 20},
        },
        "Keys",
    )

    categories = []
    observed_aas = 0.0

    for key in keys:
        dimensions = key.get("Dimensions", {}) if isinstance(key, dict) else {}
        if not isinstance(dimensions, dict):
            dimensions = {}
        aas_value = finite(key.get("Total")) if isinstance(key, dict) else None
        if aas_value is None:
            issues.append("MISSING_OR_INVALID_STATISTIC")
        else:
            observed_aas += aas_value
        categories.append(
            {
                "wait_event": dimensions.get("db.wait_event.name", "unknown"),
                "wait_type": dimensions.get("db.wait_event.type", "unknown"),
                "aas": round(aas_value, 3) if aas_value is not None else None,
            }
        )

    # 비율의 분모는 '돌려받은 상위 대기 이벤트의 합' 이다. DB 전체 Load 가 아니다.
    for cat in categories:
        cat["pct"] = round(cat["aas"] / observed_aas * 100, 1) if (
            cat["aas"] is not None and observed_aas > 0) else None
        cat["pct_scope"] = "RETURNED_TOP_WAIT_EVENTS_ONLY"

    # AAS 기준 내림차순 정렬 (값 없음은 뒤로)
    categories.sort(key=lambda x: x["aas"] if x["aas"] is not None else -1.0, reverse=True)

    return {
        "db_identifier": db_identifier,
        "period": {
            "start": start_time.isoformat(),
            "end": end_time.isoformat(),
            "minutes": period_minutes,
        },
        # describe_dimension_keys 는 상위 N 개만 돌려준다. 그 합은 DB 전체 대기 Load 가
        # 아니므로, 전체값은 '모른다(None)' 로 두고 관측 합을 따로 보고한다.
        "observed_top_waits_aas": round(observed_aas, 2),
        "total_waits_aas": None,
        "categories": categories,
        "issues": sorted(set(issues)),
        "status": "PARTIAL" if issues else ("OK" if categories else "NO_DATA"),
    }


@tool
def get_os_metrics(
    db_identifier: str,
    start_time: str = "",
    end_time: str = "",
) -> dict:
    """
    CloudWatch AWS/RDS에서 OS 관련 메트릭을 평면 키로 조회합니다(Enhanced Monitoring 로그 아님).

    RDSOSMetrics 로그 그룹이나 Enhanced Monitoring 원시 항목(OS 프로세스·파일시스템
    등)은 읽지 않습니다. CloudWatch get_metric_statistics 로 최근 5분·Period 60s 의
    Average 를 읽어 가장 최근 데이터포인트만 평면 키로 돌려줍니다. 값이 없는 메트릭은
    0 으로 적지 않고 키 자체를 만들지 않습니다.

    Args:
        db_identifier: Aurora 클러스터 식별자
        start_time: 조회 시작 (ISO 8601 UTC). 비우면 최근 5분. 주면 구간 최댓값(os_metrics_max)도 돌려줌
        end_time: 조회 끝 (ISO 8601 UTC). 비우면 지금

    Returns:
        OS 관련 메트릭(평면 키):
        {
            "db_identifier": "aurora-prod",
            "timestamp": "2026-11-05T03:00:00+00:00",
            "os_metrics": {
                "cpu_utilization_pct": 85.2,          # AWS/RDS CPUUtilization (%)
                "freeablememory": 1024.0,             # MB
                "swapusage": 0.0,                     # MB
                "readiops": 5000.0,
                "writeiops": 1200.0,
                "networkreceivethroughput": 100.0,    # MB/s
                "networktransmitthroughput": 50.0     # MB/s
            }
        }
    """
    windowed = bool(start_time)
    start_time, end_time, err = _range(start_time, end_time, 5)
    if err:
        return {"error": err, "db_identifier": db_identifier}
    step = tw.period_for(start_time, end_time)
    cw_client = _get_cw_client()

    # Enhanced Monitoring 메트릭 조회
    os_metrics = {}
    os_metrics_max = {}
    # (지표, 결과 키, 나눌 값, 반올림 자리). bytes 는 MB(또는 MB/s) 로 바꾼다
    specs = [("CPUUtilization", "cpu_utilization_pct", 1, 1),
             ("FreeableMemory", "freeablememory", 1024 * 1024, 1), ("SwapUsage", "swapusage", 1024 * 1024, 1),
             ("ReadIOPS", "readiops", 1, 0), ("WriteIOPS", "writeiops", 1, 0),
             ("NetworkReceiveThroughput", "networkreceivethroughput", 1024 * 1024, 2),
             ("NetworkTransmitThroughput", "networktransmitthroughput", 1024 * 1024, 2)]
    dim = _resolve_cw_dim(db_identifier)  # R7-DIAG-016
    for metric_name, key, div, nd in specs:
        response = cw_client.get_metric_statistics(
            Namespace="AWS/RDS",
            MetricName=metric_name,
            Dimensions=[{"Name": dim, "Value": db_identifier}],
            StartTime=start_time,
            EndTime=end_time,
            Period=step,
            Statistics=["Average", "Maximum"],
        )
        datapoints = sorted(response.get("Datapoints", []), key=lambda x: x["Timestamp"])
        if datapoints:
            avg = finite(datapoints[-1].get("Average"))
            if avg is not None:  # 값이 없으면 0 으로 적지 않고 키를 만들지 않는다
                os_metrics[key] = round(avg / div, nd)
            if windowed:  # 구간 안 최댓값 — 유한값만, 없으면 키를 만들지 않는다
                peaks = [v for v in (finite(d.get("Maximum", d.get("Average"))) for d in datapoints)
                         if v is not None]
                if peaks:
                    os_metrics_max[key] = round(max(peaks) / div, nd)

    out = {
        "db_identifier": db_identifier,
        "timestamp": end_time.isoformat(),
        "os_metrics": os_metrics,
    }
    if windowed:
        out["period"] = {"start": start_time.isoformat(), "end": end_time.isoformat()}
        out["os_metrics_max"] = os_metrics_max
    return out
