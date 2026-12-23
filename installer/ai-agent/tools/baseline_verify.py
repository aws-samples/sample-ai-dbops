"""
3중 소스 Before/After 검증 도구.

액션 실행 전후로 CW + Prometheus + DB 직접 쿼리를 동시 수집하여
개선 효과를 정량적으로 측정합니다.

사용 흐름:
1. capture_baseline("before") → 3중 소스 스냅샷 저장
2. 액션 실행
3. capture_baseline("after") → 3중 소스 스냅샷 저장
4. compare_baselines() → 개선율 계산
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import structlog

from tools.cloudwatch_tools import get_metric_statistics
from tools.db_diagnostic_tools import get_diagnostic_tools
from tools.prometheus_tools import query_amp, query_amp_canonical

logger = structlog.get_logger(__name__)


# ─────────────────────────────────────────────────────────────────────
# Data Structures
# ─────────────────────────────────────────────────────────────────────


@dataclass
class SourceSnapshot:
    """단일 소스의 스냅샷."""

    source: str  # "cloudwatch" | "prometheus" | "db_direct"
    metrics: dict[str, float | None]
    collected_at: str
    details: dict[str, Any] = field(default_factory=dict)
    # HA-01: 메트릭별 원본 소스 시각(유닉스초). collected_at(수집 시각)과 구분한다.
    observed_at: dict[str, float | None] = field(default_factory=dict)


@dataclass
class Baseline:
    """3중 소스 베이스라인 스냅샷."""

    phase: str  # "before" | "after"
    instance: str
    engine: str
    snapshots: list[SourceSnapshot] = field(default_factory=list)
    timestamp: str = ""

    def get_metric(self, source: str, metric_name: str) -> float | None:
        """특정 소스의 특정 메트릭 값 조회."""
        for snap in self.snapshots:
            if snap.source == source and metric_name in snap.metrics:
                return snap.metrics[metric_name]
        return None


@dataclass
class BaselineComparison:
    """Before/After 비교 결과."""

    instance: str
    engine: str
    before_timestamp: str
    after_timestamp: str
    improvements: list[dict[str, Any]] = field(default_factory=list)
    regressions: list[dict[str, Any]] = field(default_factory=list)
    unchanged: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """LLM 컨텍스트용 딕셔너리 변환."""
        return {
            "instance": self.instance,
            "engine": self.engine,
            "before_timestamp": self.before_timestamp,
            "after_timestamp": self.after_timestamp,
            "improvements": self.improvements,
            "regressions": self.regressions,
            "unchanged_count": len(self.unchanged),
            "summary": self.summary,
        }


# ─────────────────────────────────────────────────────────────────────
# 엔진별 수집 대상 메트릭
# ─────────────────────────────────────────────────────────────────────

# CW 메트릭 (표면)
CW_METRICS_BY_ENGINE: dict[str, list[str]] = {
    "aurora-postgresql": [
        "CPUUtilization",
        "FreeableMemory",
        "ReadIOPS",
        "WriteIOPS",
        "DatabaseConnections",
        "BufferCacheHitRatio",
    ],
    "aurora-mysql": [
        "CPUUtilization",
        "FreeableMemory",
        "ReadIOPS",
        "WriteIOPS",
        "DatabaseConnections",
        "BufferCacheHitRatio",
    ],
    "sqlserver": [
        "CPUUtilization",
        "FreeableMemory",
        "ReadIOPS",
        "WriteIOPS",
        "DatabaseConnections",
    ],
    "redis": [
        "CPUUtilization",
        "FreeableMemory",
        "CurrConnections",
        "CacheHitRate",
        "Evictions",
    ],
}

# Prometheus PromQL (엔진 내부)
PROM_QUERIES_BY_ENGINE: dict[str, dict[str, str]] = {
    "aurora-postgresql": {
        "seq_scan_rate": 'sum(rate(pg_stat_user_tables_seq_scan{instance="{{instance}}"}[5m]))',
        "dead_tuples": 'sum(pg_stat_user_tables_n_dead_tup{instance="{{instance}}"})',
        "cache_hit_ratio": 'pg_stat_database_blks_hit{instance="{{instance}}"} / (pg_stat_database_blks_hit{instance="{{instance}}"} + pg_stat_database_blks_read{instance="{{instance}}"})',
    },
    "aurora-mysql": {
        "innodb_buffer_pool_hit": '(1 - rate(mysql_global_status_innodb_buffer_pool_reads{instance="{{instance}}"}[5m]) / clamp_min(rate(mysql_global_status_innodb_buffer_pool_read_requests{instance="{{instance}}"}[5m]), 1)) * 100',  # AUDIT M05: 표준식 + 최근 5분
        "threads_running": 'mysql_global_status_threads_running{instance="{{instance}}"}',
        "lock_waits": 'mysql_global_status_innodb_row_lock_current_waits{instance="{{instance}}"}',
    },
    "sqlserver": {
        "page_life_expectancy": 'mssql_page_life_expectancy{instance="{{instance}}"}',
        "batch_requests_rate": 'mssql_batch_requests{instance="{{instance}}"}',
    },
    "redis": {
        "memory_used": 'redis_memory_used_bytes{instance="{{instance}}"}',
        "connected_clients": 'redis_connected_clients{instance="{{instance}}"}',
        "ops_per_sec": 'rate(redis_commands_processed_total{instance="{{instance}}"}[5m])',
    },
}

# DB 직접 쿼리 메트릭 (엔진별)
# ⚠️ 현재 db_diagnostic_tools.get_diagnostic_tools() 는 PostgreSQL 어댑터
#    (PostgresDiagnostics)만 실제 구현한다. aurora-mysql/sqlserver/redis 는
#    BaseDiagnostics(안전 미구현 응답, {"implemented": False})를 반환하므로
#    아래 check 들은 해당 엔진에서 수집되지 않는다(크래시 없음, 값만 비어있음).
#    → MySQL/SQL Server/Redis 전용 diagnostic 어댑터 구현은 후속 개발 과제.
DB_CHECKS_BY_ENGINE: dict[str, list[str]] = {
    "aurora-postgresql": ["get_active_queries", "get_locks"],
    "aurora-mysql": ["get_active_queries", "get_locks"],      # MySQLDiagnostics (AUDIT A03)
    "sqlserver": [],                                          # DB 직접 진단 없음 → CW/Prometheus 로 비교
    "redis": [],                                              # DB 직접 진단 없음 → CW/Prometheus 로 비교
}


# ─────────────────────────────────────────────────────────────────────
# Baseline Capture
# ─────────────────────────────────────────────────────────────────────


def capture_baseline(
    phase: str,
    instance: str,
    engine: str,
    connection_params: dict[str, Any],
    amp_endpoint: str | None = None,
    region: str = "",
    canonical: bool = True,
) -> Baseline:
    """3중 소스 베이스라인 스냅샷을 수집합니다.

    Args:
        phase: "before" 또는 "after".
        instance: DB 인스턴스 식별자.
        engine: DB 엔진.
        connection_params: DB 연결 파라미터 (readonly).
        amp_endpoint: AMP 엔드포인트.
        region: AWS 리전.
        canonical: True 면 Prometheus 값을 HA 정규 규약(레플리카 중복 제거 +
            원본 소스 시각 기준 신선도)으로 수집한다. False 면 기존 freeform 경로.

    Returns:
        수집된 Baseline 객체.
    """
    baseline = Baseline(
        phase=phase,
        instance=instance,
        engine=engine,
        timestamp=datetime.now(timezone.utc).isoformat(),
    )

    # ── 1. CloudWatch 수집 ──────────────────────────────────────────
    cw_metrics: dict[str, float | None] = {}
    namespace = "AWS/ElastiCache" if engine == "redis" else "AWS/RDS"

    for metric_name in CW_METRICS_BY_ENGINE.get(engine, []):
        try:
            result = get_metric_statistics(
                instance_id=instance,
                metric_name=metric_name,
                namespace=namespace,
                minutes_back=5,  # 최근 5분만
                region=region,
            )
            if result.get("datapoints"):
                latest = result["datapoints"][-1]
                cw_metrics[metric_name] = latest.get("Average")
            else:
                cw_metrics[metric_name] = None
        except Exception as e:
            logger.warning("baseline_cw_error", metric=metric_name, error=str(e))
            cw_metrics[metric_name] = None

    baseline.snapshots.append(
        SourceSnapshot(
            source="cloudwatch",
            metrics=cw_metrics,
            collected_at=datetime.now(timezone.utc).isoformat(),
        )
    )

    # ── 2. Prometheus 수집 ──────────────────────────────────────────
    prom_metrics: dict[str, float | None] = {}
    prom_queries = PROM_QUERIES_BY_ENGINE.get(engine, {})

    prom_observed_at: dict[str, float | None] = {}
    prom_details: dict[str, Any] = {}

    for metric_name, promql_template in prom_queries.items():
        promql = promql_template.replace("{{instance}}", instance)
        try:
            if canonical:
                # HA-01: 두 익스포터의 중복 수집을 하나의 논리값으로 읽고, 낡은/확인 불가
                # 소스 시각은 값으로 쓰지 않는다(0 으로 채우지 않는다).
                result = query_amp_canonical(
                    promql_template=promql_template,
                    instance=instance,
                    amp_endpoint=amp_endpoint,
                    region=region,
                )
                status = result.get("status")
                prom_observed_at[metric_name] = result.get("observed_at")
                if status == "OK":
                    prom_metrics[metric_name] = result.get("value")
                else:
                    # AMBIGUOUS/MULTI_SERIES/NO_DATA/ERROR 는 before/after 비교에서 제외
                    if status in ("AMBIGUOUS", "MULTI_SERIES"):
                        logger.warning("baseline_prom_ambiguous", metric=metric_name,
                                       series=result.get("series_count"))
                    prom_metrics[metric_name] = None
                prom_details[metric_name] = {
                    "status": status,
                    "query": result.get("query"),
                    "reason": result.get("reason"),
                    "age_seconds": result.get("age_seconds"),
                }
                continue

            result = query_amp(
                promql=promql,
                amp_endpoint=amp_endpoint,
                region=region,
            )
            series = result.get("result") or []
            if len(series) == 1:
                value_pair = series[0].get("value", [None, None])
                prom_metrics[metric_name] = float(value_pair[1]) if value_pair[1] not in (None, "") else None
            elif len(series) > 1:
                # R3: 여러 시계열 중 첫 값을 대상 값으로 쓰지 않음 (비교 제외)
                logger.warning("baseline_prom_ambiguous", metric=metric_name, series=len(series))
                prom_metrics[metric_name] = None
            else:
                prom_metrics[metric_name] = None
        except Exception as e:
            logger.warning("baseline_prom_error", metric=metric_name, error=str(e))
            prom_metrics[metric_name] = None
            prom_observed_at[metric_name] = None

    baseline.snapshots.append(
        SourceSnapshot(
            source="prometheus",
            metrics=prom_metrics,
            collected_at=datetime.now(timezone.utc).isoformat(),
            details={"canonical": canonical, "per_metric": prom_details} if canonical else {},
            observed_at=prom_observed_at,
        )
    )

    # ── 3. DB 직접 쿼리 수집 ────────────────────────────────────────
    db_metrics: dict[str, float | None] = {}

    try:
        diag = get_diagnostic_tools(engine, instance, connection_params)
        checks = DB_CHECKS_BY_ENGINE.get(engine, [])

        for check_name in checks:
            check_method = getattr(diag, check_name, None)
            if check_method:
                try:
                    result = check_method()
                    # S-14: result 는 객체(.row_count)/dict/list 중 하나 — 안전하게 행 수 계산
                    if hasattr(result, 'row_count'):
                        db_metrics[check_name] = float(getattr(result, 'row_count', 0) or 0)
                    elif isinstance(result, dict) and result.get("status") in ("UNSUPPORTED", "ERROR", "NO_DATA"):
                        db_metrics[check_name] = None   # AUDIT A03: 미지원/오류는 비교 대상에서 제외
                    elif isinstance(result, dict) and result.get("status") == "OK" and result.get("count") is not None:
                        db_metrics[check_name] = float(result["count"])
                    elif isinstance(result, dict):
                        _rows = result.get('rows') or result.get('results')
                        if isinstance(_rows, list):
                            db_metrics[check_name] = float(len(_rows))
                        elif isinstance(result.get('row_count'), (int, float)):
                            db_metrics[check_name] = float(result['row_count'])
                        else:
                            db_metrics[check_name] = None
                    elif isinstance(result, list):
                        db_metrics[check_name] = float(len(result))
                    else:
                        db_metrics[check_name] = None
                except Exception as e:
                    logger.warning("baseline_db_check_error", check=check_name, error=str(e))
                    db_metrics[check_name] = None
    except Exception as e:
        logger.warning("baseline_db_connect_error", error=str(e))

    baseline.snapshots.append(
        SourceSnapshot(
            source="db_direct",
            metrics=db_metrics,
            collected_at=datetime.now(timezone.utc).isoformat(),
        )
    )

    logger.info(
        "baseline_captured",
        phase=phase,
        instance=instance,
        engine=engine,
        cw_count=len(cw_metrics),
        prom_count=len(prom_metrics),
        db_count=len(db_metrics),
    )

    return baseline


# ─────────────────────────────────────────────────────────────────────
# Baseline Comparison
# ─────────────────────────────────────────────────────────────────────

# 메트릭별 "낮을수록 좋은" vs "높을수록 좋은" 분류
LOWER_IS_BETTER = {
    "CPUUtilization",
    "ReadIOPS",
    "WriteIOPS",
    "Evictions",
    "seq_scan_rate",
    "dead_tuples",
    "lock_waits",
    "threads_running",
    "memory_used",
    "get_active_queries",
    "get_locks",
    "get_slowlog",
}

HIGHER_IS_BETTER = {
    "FreeableMemory",
    "BufferCacheHitRatio",
    "CacheHitRate",
    "cache_hit_ratio",
    "innodb_buffer_pool_hit",
    "page_life_expectancy",
}


def compare_baselines(before: Baseline, after: Baseline) -> BaselineComparison:
    """Before/After 베이스라인을 비교하여 개선율을 계산합니다.

    Args:
        before: 액션 실행 전 베이스라인.
        after: 액션 실행 후 베이스라인.

    Returns:
        비교 결과 (improvements, regressions, summary).
    """
    comparison = BaselineComparison(
        instance=before.instance,
        engine=before.engine,
        before_timestamp=before.timestamp,
        after_timestamp=after.timestamp,
    )
    # AUDIT A08: 대상·엔진·시간 순서가 맞지 않으면 비교하지 않는다
    mismatch = []
    if getattr(after, "instance", None) != before.instance:
        mismatch.append(f"instance {before.instance} != {getattr(after, 'instance', None)}")
    if getattr(after, "engine", None) != before.engine:
        mismatch.append(f"engine {before.engine} != {getattr(after, 'engine', None)}")
    if str(after.timestamp) <= str(before.timestamp):
        mismatch.append("after 시각이 before 보다 늦지 않음")
    if mismatch:
        comparison.summary = {"total_metrics_compared": 0, "improvements_count": 0, "regressions_count": 0,
                              "unchanged_count": 0, "overall_status": "TARGET_MISMATCH", "mismatch": mismatch}
        return comparison

    # 모든 소스에서 메트릭 비교
    for source in ["cloudwatch", "prometheus", "db_direct"]:
        before_snap = next((s for s in before.snapshots if s.source == source), None)
        after_snap = next((s for s in after.snapshots if s.source == source), None)

        if not before_snap or not after_snap:
            continue

        for metric_name in before_snap.metrics:
            before_val = before_snap.metrics.get(metric_name)
            after_val = after_snap.metrics.get(metric_name)

            if before_val is None or after_val is None:
                continue

            if before_val == 0:
                change_pct = 0.0 if after_val == 0 else 100.0
            else:
                change_pct = ((after_val - before_val) / abs(before_val)) * 100

            metric_entry = {
                "source": source,
                "metric": metric_name,
                "before": before_val,
                "after": after_val,
                "change_pct": round(change_pct, 2),
            }

            # 개선/악화 분류
            if metric_name in LOWER_IS_BETTER:
                if change_pct < -5:
                    comparison.improvements.append(metric_entry)
                elif change_pct > 5:
                    comparison.regressions.append(metric_entry)
                else:
                    comparison.unchanged.append(metric_entry)
            elif metric_name in HIGHER_IS_BETTER:
                if change_pct > 5:
                    comparison.improvements.append(metric_entry)
                elif change_pct < -5:
                    comparison.regressions.append(metric_entry)
                else:
                    comparison.unchanged.append(metric_entry)
            else:
                # 분류 불가한 메트릭은 변화량만 기록
                comparison.unchanged.append(metric_entry)

    # 요약
    comparison.summary = {
        "total_metrics_compared": (
            len(comparison.improvements)
            + len(comparison.regressions)
            + len(comparison.unchanged)
        ),
        "improvements_count": len(comparison.improvements),
        "regressions_count": len(comparison.regressions),
        "unchanged_count": len(comparison.unchanged),
        "overall_status": _determine_overall_status(comparison),
    }

    logger.info(
        "baseline_compared",
        instance=before.instance,
        improvements=len(comparison.improvements),
        regressions=len(comparison.regressions),
    )

    return comparison


# 처리량 지표: 감소가 '개선'이 아니라 트래픽 감소/장애일 수 있음 → 단독 개선 근거에서 제외
THROUGHPUT_LIKE = {"ReadIOPS", "WriteIOPS", "threads_running", "get_active_queries", "CPUUtilization"}


def _determine_overall_status(comparison: BaselineComparison) -> str:
    """전체 상태 판정.

    AUDIT A08: 비교 가능한 지표가 없으면 NO_CHANGE 가 아니라 INSUFFICIENT_DATA.
    CPU/IOPS/활성세션 감소만으로는 개선을 확정하지 않는다(트래픽 감소·서비스 장애 가능).
    """
    total = len(comparison.improvements) + len(comparison.regressions) + len(comparison.unchanged)
    if total == 0:
        return "INSUFFICIENT_DATA"
    if comparison.improvements and all(m["metric"] in THROUGHPUT_LIKE for m in comparison.improvements) \
            and not comparison.regressions:
        return "IMPROVED_UNCONFIRMED"   # 지연/오류/대기 지표로 재확인 필요
    if comparison.regressions:
        if len(comparison.regressions) > len(comparison.improvements):
            return "DEGRADED"
        return "MIXED"
    if comparison.improvements:
        return "IMPROVED"
    return "NO_CHANGE"
