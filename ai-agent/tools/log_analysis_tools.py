"""
DB Log Analysis Tools (CloudWatch Logs 기반)

AWS DB 서비스에서 CloudWatch Logs로 전송되는 DB 로그를 분석합니다.
DB에 직접 접속하지 않습니다 — CloudWatch Logs Insights API 사용.

지원 로그:
- Aurora/RDS MySQL: error, slowquery, general, audit
- Aurora/RDS PostgreSQL: postgresql (에러/슬로우 통합)
- RDS SQL Server: error, agent (Agent Job 로그)
- RDS Oracle: alert, audit, trace, listener
- ElastiCache Valkey/Redis: slow-log, engine-log

참고: 각 로그는 DB 파라미터 그룹에서 활성화 + RDS 콘솔에서 CloudWatch 내보내기 설정이 선행되어야 함.
"""

import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

import time
import boto3
from strands import tool


def _get_logs_client():
    return boto3.client("logs", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


# ─────────────────────────────────────────────────────────────────────────────
# 공통: CloudWatch Logs Insights 쿼리 실행
# ─────────────────────────────────────────────────────────────────────────────

def _rds_log_scope(identifier: str, is_cluster: bool) -> str:
    """RDS 로그 그룹의 범위: cluster (/aws/rds/cluster/<id>/…) 또는 instance (/aws/rds/instance/<id>/…).

    호출한 쪽이 인스턴스라고 하면 instance 다. 그렇지 않아도, 실행 중에 읽는 대상 목록이 이 식별자를 클러스터가 아닌
    RDS 인스턴스로 알고 있으면 instance 로 본다 — 모델이 is_cluster 를 맞게 주지 않아도 로그를 찾게 한다.
    대상 목록 설정이 없으면 예전과 같다 (is_cluster 그대로).
    """
    if not is_cluster:
        return "instance"
    try:
        from security import target_registry

        entry = target_registry.load()["targets"].get(identifier) if target_registry.configured() else None
    except Exception:
        entry = None
    return "instance" if entry and entry.get("kind") == "rds_instance" else "cluster"


def _run_logs_insight_query(log_group: str, query: str, period_minutes: int = 60, limit: int = 50) -> dict:
    """CloudWatch Logs Insights 쿼리를 실행하고 결과를 반환합니다."""
    logs = _get_logs_client()
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=period_minutes)

    try:
        # 로그 그룹 존재 여부 확인
        resp = logs.describe_log_groups(logGroupNamePrefix=log_group, limit=1)
        if not resp.get("logGroups"):
            return {"error": f"로그 그룹 '{log_group}'이 존재하지 않습니다. CloudWatch 로그 내보내기 설정을 확인하세요.", "log_group": log_group}

        # Insights 쿼리 시작
        start_resp = logs.start_query(
            logGroupName=log_group,
            startTime=int(start_time.timestamp()),
            endTime=int(end_time.timestamp()),
            queryString=query,
            limit=limit,
        )
        query_id = start_resp["queryId"]

        # 결과 대기 (최대 30초)
        for _ in range(30):
            result = logs.get_query_results(queryId=query_id)
            if result["status"] in ("Complete", "Failed", "Cancelled"):
                break
            time.sleep(1)

        if result["status"] != "Complete":
            return {"error": f"쿼리 상태: {result['status']}", "query_id": query_id}

        # 결과 파싱
        rows = []
        for row in result.get("results", []):
            parsed = {field["field"]: field["value"] for field in row if not field["field"].startswith("@")}
            # @timestamp는 유지
            for field in row:
                if field["field"] == "@timestamp":
                    parsed["timestamp"] = field["value"]
                elif field["field"] == "@message":
                    parsed["message"] = field["value"]   # R3: 로그 본문 보존
            rows.append(parsed)

        return {
            "log_group": log_group,
            "period_minutes": period_minutes,
            "results": rows,
            "count": len(rows),
            "stats": result.get("statistics", {}),
        }
    except logs.exceptions.ResourceNotFoundException:
        return {"error": f"로그 그룹 '{log_group}'을 찾을 수 없습니다.", "log_group": log_group}
    except Exception as e:
        return {"error": str(e), "log_group": log_group}


# MySQL 슬로우 로그는 문장이 끝날 때 기록되므로 '# Time:'/@timestamp 는 종료 시각이다.
# 시작 시각을 따로 계산해 싣는다(종료 시각을 시작으로 읽으면 실행 구간을 잘못 짚는다).
_MYSQL_LOG_TIME = re.compile(r"^# Time: (\S+)", re.M)
# Logs Insights 한 번에 가져오는 최대 행 수(쿼리의 limit 과 같아야 한다).
_SLOW_LOG_LIMIT = 30


def _log_time(value) -> Optional[datetime]:
    text = str(value or "").strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _iso_ms(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _finite_seconds(value) -> Optional[float]:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _annotate_mysql_slow_rows(result: dict, min_query_time_sec) -> dict:
    """행에 started_at(=ended_at-Query_time)/ended_at 을 더하고 min_query_time_sec 미만 행을 뺀다.

    기존 키와 값은 바꾸지 않는다. 필터는 Logs Insights 가 돌려준 상위 30건에 대해서만 적용된다
    (parse 로 뽑은 query_time 이 문자열이라 쿼리 안 숫자 비교 문법을 오프라인에서 검증할 수 없음).
    """
    rows = result.get("results")
    if not isinstance(rows, list):
        return result
    floor = _finite_seconds(min_query_time_sec) or 0.0
    kept, dropped = [], 0
    for row in rows:
        if not isinstance(row, dict):
            kept.append(row)
            continue
        query_time = _finite_seconds(row.get("query_time"))
        if query_time is not None and query_time < floor:
            dropped += 1
            continue
        logged = _MYSQL_LOG_TIME.search(str(row.get("message") or ""))
        ended = _log_time(logged.group(1)) if logged else None
        if ended is None:
            ended = _log_time(row.get("timestamp"))
        if ended is not None:
            row["ended_at"] = _iso_ms(ended)
            if query_time is not None:
                try:
                    row["started_at"] = _iso_ms(ended - timedelta(seconds=query_time))
                except OverflowError:
                    pass
        kept.append(row)
    result["results"], result["count"] = kept, len(kept)
    result["min_query_time_sec"] = floor
    result["dropped_below_min_query_time"] = dropped
    # 상위 30건이 모두 차면 floor 미만 행 때문에 floor 이상 행이 더 있어도 잘렸을 수 있다.
    result["result_limited_before_min_filter"] = len(rows) >= _SLOW_LOG_LIMIT
    return result


# ─────────────────────────────────────────────────────────────────────────────
# MySQL (Aurora / RDS) 로그 분석
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_mysql_error_log(
    cluster_or_instance_id: str,
    period_minutes: int = 60,
    is_cluster: bool = True,
    severity_filter: str = "ERROR",
) -> dict:
    """
    Aurora/RDS MySQL 에러 로그를 분석합니다.

    Args:
        cluster_or_instance_id: 클러스터(Aurora) 또는 인스턴스(RDS) 식별자
        period_minutes: 조회 기간 (분)
        is_cluster: True=Aurora 클러스터, False=RDS 인스턴스
        severity_filter: "ERROR", "WARNING", "Note" 또는 "" (전체)

    로그 그룹:
        Aurora: /aws/rds/cluster/{클러스터명}/error
        RDS:    /aws/rds/instance/{인스턴스명}/error
    """
    prefix = _rds_log_scope(cluster_or_instance_id, is_cluster)
    log_group = f"/aws/rds/{prefix}/{cluster_or_instance_id}/error"

    if severity_filter:
        query = f"""
            fields @timestamp, @message
            | filter @message like /{severity_filter}/
            | sort @timestamp desc
            | limit 50
        """
    else:
        query = """
            fields @timestamp, @message
            | sort @timestamp desc
            | limit 50
        """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "mysql_error"
    result["severity_filter"] = severity_filter
    return result


@tool
def get_mysql_slow_query_log(
    cluster_or_instance_id: str,
    period_minutes: int = 60,
    is_cluster: bool = True,
    min_query_time_sec: float = 1.0,
) -> dict:
    """
    Aurora/RDS MySQL 슬로우 쿼리 로그를 분석합니다.
    쿼리 실행 시간 기준 상위 쿼리를 식별합니다.

    활성화 필요: slow_query_log=1, long_query_time=N (파라미터 그룹)

    timestamp/ended_at 은 문장 종료 시각, started_at 은 ended_at - Query_time 이다.
    min_query_time_sec 미만 행은 상위 30건을 가져온 뒤 결과에서 뺀다(결과에 건수·한계 표시).

    로그 그룹:
        Aurora: /aws/rds/cluster/{클러스터명}/slowquery
        RDS:    /aws/rds/instance/{인스턴스명}/slowquery
    """
    prefix = _rds_log_scope(cluster_or_instance_id, is_cluster)
    log_group = f"/aws/rds/{prefix}/{cluster_or_instance_id}/slowquery"

    query = f"""
        fields @timestamp, @message
        | filter @message like /Query_time/
        | parse @message "Query_time: * Lock_time: * Rows_sent: * Rows_examined: *" as query_time, lock_time, rows_sent, rows_examined
        | sort query_time desc
        | limit 30
    """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "mysql_slowquery"
    return _annotate_mysql_slow_rows(result, min_query_time_sec)


@tool
def get_mysql_audit_log(
    cluster_or_instance_id: str,
    period_minutes: int = 60,
    is_cluster: bool = True,
    event_filter: str = "",
) -> dict:
    """
    Aurora/RDS MySQL 감사(Audit) 로그를 분석합니다.
    로그인 실패, DDL 변경, 권한 변경 등을 추적합니다.

    활성화 필요: server_audit_logging=1 (Aurora), mariadb_audit_plugin (RDS)

    로그 그룹: /aws/rds/{cluster|instance}/{이름}/audit
    """
    prefix = _rds_log_scope(cluster_or_instance_id, is_cluster)
    log_group = f"/aws/rds/{prefix}/{cluster_or_instance_id}/audit"

    if event_filter:
        query = f"""
            fields @timestamp, @message
            | filter @message like /{event_filter}/
            | sort @timestamp desc
            | limit 50
        """
    else:
        query = """
            fields @timestamp, @message
            | filter @message like /FAILED/ or @message like /DROP/ or @message like /ALTER/ or @message like /GRANT/
            | sort @timestamp desc
            | limit 50
        """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "mysql_audit"
    return result


# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL (Aurora / RDS) 로그 분석
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_postgresql_error_log(
    cluster_or_instance_id: str,
    period_minutes: int = 60,
    is_cluster: bool = True,
    severity: str = "ERROR",
) -> dict:
    """
    Aurora/RDS PostgreSQL 에러 로그를 분석합니다.

    PostgreSQL은 에러/슬로우/일반 로그가 하나의 로그 그룹에 통합됩니다.
    severity로 필터링: ERROR, WARNING, FATAL, PANIC, LOG

    활성화 필요: log_min_messages (파라미터 그룹)
    로그 그룹: /aws/rds/{cluster|instance}/{이름}/postgresql
    """
    prefix = _rds_log_scope(cluster_or_instance_id, is_cluster)
    log_group = f"/aws/rds/{prefix}/{cluster_or_instance_id}/postgresql"

    query = f"""
        fields @timestamp, @message
        | filter @message like /{severity}/
        | sort @timestamp desc
        | limit 50
    """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "postgresql_error"
    result["severity"] = severity
    return result


@tool
def get_postgresql_slow_query_log(
    cluster_or_instance_id: str,
    period_minutes: int = 60,
    is_cluster: bool = True,
) -> dict:
    """
    Aurora/RDS PostgreSQL 슬로우 쿼리 로그를 분석합니다.
    log_min_duration_statement 설정값 이상 걸린 쿼리를 추출합니다.

    활성화 필요: log_min_duration_statement = N (ms, 예: 1000 = 1초 이상)
    로그 그룹: /aws/rds/{cluster|instance}/{이름}/postgresql
    """
    prefix = _rds_log_scope(cluster_or_instance_id, is_cluster)
    log_group = f"/aws/rds/{prefix}/{cluster_or_instance_id}/postgresql"

    query = """
        fields @timestamp, @message
        | filter @message like /duration:/
        | parse @message "duration: * ms" as duration_ms
        | sort duration_ms desc
        | limit 30
    """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "postgresql_slowquery"
    return result


@tool
def get_postgresql_lock_log(
    cluster_or_instance_id: str,
    period_minutes: int = 60,
    is_cluster: bool = True,
) -> dict:
    """
    Aurora/RDS PostgreSQL Lock 대기 로그를 분석합니다.
    log_lock_waits=on 설정 시 deadlock_timeout 초과 lock 대기가 기록됩니다.

    활성화 필요: log_lock_waits=1 (파라미터 그룹)
    """
    prefix = _rds_log_scope(cluster_or_instance_id, is_cluster)
    log_group = f"/aws/rds/{prefix}/{cluster_or_instance_id}/postgresql"

    query = """
        fields @timestamp, @message
        | filter @message like /lock/ or @message like /deadlock/ or @message like /Lock/
        | sort @timestamp desc
        | limit 30
    """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "postgresql_lock"
    return result


# ─────────────────────────────────────────────────────────────────────────────
# SQL Server (RDS) 로그 분석
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_sqlserver_error_log(
    db_instance_id: str,
    period_minutes: int = 60,
    severity_filter: str = "Error",
) -> dict:
    """
    RDS SQL Server 에러 로그를 분석합니다.

    로그 그룹: /aws/rds/instance/{인스턴스명}/error
    """
    log_group = f"/aws/rds/instance/{db_instance_id}/error"

    query = f"""
        fields @timestamp, @message
        | filter @message like /{severity_filter}/ or @message like /Severity: 1[6-9]/ or @message like /Severity: 2/
        | sort @timestamp desc
        | limit 50
    """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "sqlserver_error"
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Oracle (RDS) 로그 분석
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_oracle_alert_log(
    db_instance_id: str,
    period_minutes: int = 60,
    severity_filter: str = "ORA-",
) -> dict:
    """
    RDS Oracle Alert 로그를 분석합니다.
    ORA- 에러, 경고, 인스턴스 이벤트를 추적합니다.

    로그 그룹: /aws/rds/instance/{인스턴스명}/alert
    """
    log_group = f"/aws/rds/instance/{db_instance_id}/alert"

    query = f"""
        fields @timestamp, @message
        | filter @message like /{severity_filter}/
        | sort @timestamp desc
        | limit 50
    """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "oracle_alert"
    return result


# ─────────────────────────────────────────────────────────────────────────────
# ElastiCache (Valkey/Redis) 로그 분석
# ─────────────────────────────────────────────────────────────────────────────

@tool
def get_elasticache_slow_log(
    replication_group_id: str,
    period_minutes: int = 60,
) -> dict:
    """
    ElastiCache Valkey/Redis 슬로우 로그를 분석합니다.
    설정 임계값(slowlog-log-slower-than) 초과 명령어를 추적합니다.

    활성화: ElastiCache 콘솔 → 클러스터 수정 → Logs → Slow Log → CloudWatch

    로그 그룹: /aws/elasticache/{replication-group-id}/slow-log
    """
    log_group = f"/aws/elasticache/{replication_group_id}/slow-log"

    query = """
        fields @timestamp, @message
        | sort @timestamp desc
        | limit 50
    """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "elasticache_slowlog"
    return result


@tool
def get_elasticache_engine_log(
    replication_group_id: str,
    period_minutes: int = 60,
    severity_filter: str = "",
) -> dict:
    """
    ElastiCache Valkey/Redis 엔진 로그를 분석합니다.
    에러, 재시작, failover 등 엔진 이벤트를 추적합니다.

    활성화: ElastiCache 콘솔 → 클러스터 수정 → Logs → Engine Log → CloudWatch

    로그 그룹: /aws/elasticache/{replication-group-id}/engine-log
    """
    log_group = f"/aws/elasticache/{replication_group_id}/engine-log"

    if severity_filter:
        query = f"""
            fields @timestamp, @message
            | filter @message like /{severity_filter}/
            | sort @timestamp desc
            | limit 50
        """
    else:
        query = """
            fields @timestamp, @message
            | filter @message like /WARNING/ or @message like /ERROR/ or @message like /FATAL/ or @message like /failover/ or @message like /restart/
            | sort @timestamp desc
            | limit 50
        """

    result = _run_logs_insight_query(log_group, query, period_minutes)
    result["log_type"] = "elasticache_engine"
    return result


# ─────────────────────────────────────────────────────────────────────────────
# 범용: 로그 패턴 분석 (에러 빈도 추세)
# ─────────────────────────────────────────────────────────────────────────────

@tool
def analyze_log_error_trend(
    log_group: str,
    error_pattern: str = "ERROR",
    period_minutes: int = 360,
    bin_minutes: int = 30,
) -> dict:
    """
    특정 로그 그룹에서 에러 발생 추세를 시간대별로 분석합니다.
    에러 급증 시점을 식별하여 장애 타임라인 파악에 활용합니다.

    Args:
        log_group: CloudWatch 로그 그룹 경로
        error_pattern: 검색할 에러 패턴 (regex)
        period_minutes: 전체 조회 기간 (기본 6시간)
        bin_minutes: 집계 간격 (기본 30분)
    """
    query = f"""
        fields @timestamp, @message
        | filter @message like /{error_pattern}/
        | stats count(*) as error_count by bin({bin_minutes}m)
        | sort bin asc
    """

    result = _run_logs_insight_query(log_group, query, period_minutes, limit=100)
    result["log_type"] = "error_trend"
    result["error_pattern"] = error_pattern
    result["bin_minutes"] = bin_minutes
    return result
