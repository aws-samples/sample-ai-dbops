"""
3중 소스 Evidence Chain.

CW(표면 신호) + Prometheus/AMP(엔진 내부) + DB(실시간 쿼리) 교차 검증을 통해
진단 근거를 체계적으로 수집합니다.

엔진별로 다른 Evidence Chain 패턴을 적용합니다:
- PostgreSQL: CW → pg_exporter metrics → pg_stat_* 직접 쿼리
- MySQL: CW → mysqld_exporter metrics → performance_schema 직접 쿼리
- SQL Server: CW → mssql_exporter metrics → DMV 직접 쿼리
- Redis: CW ElastiCache → redis_exporter → INFO/SLOWLOG 직접 쿼리
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

import structlog

from tools.cloudwatch_tools import get_db_instance_metrics, get_metric_statistics
from tools.db_diagnostic_tools import BaseDiagnostics, get_diagnostic_tools
from tools.prometheus_tools import (get_engine_metrics, query_amp, query_amp_canonical,
                                    render_query_template)

logger = structlog.get_logger(__name__)


# ─────────────────────────────────────────────────────────────────────
# Evidence Data Structures
# ─────────────────────────────────────────────────────────────────────


class EvidenceSource(str, Enum):
    """증거 소스 유형."""

    CLOUDWATCH = "cloudwatch"
    PROMETHEUS = "prometheus"
    DB_DIRECT = "db_direct"


class ConfidenceLevel(str, Enum):
    """진단 확신도."""

    HIGH = "high"       # 3중 소스 모두 일치
    MEDIUM = "medium"   # 2개 소스 일치
    LOW = "low"         # 1개 소스만 확인


@dataclass
class Evidence:
    """단일 증거 항목."""

    source: EvidenceSource
    metric_name: str
    value: Any
    threshold: float | None = None
    breached: bool = False
    timestamp: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    # AUDIT A05: OK | NO_DATA | ERROR | UNSUPPORTED | AMBIGUOUS — OK 가 아닌 근거는 판단에서 제외
    status: str = "OK"


def _breach(value: Any, threshold: Any, direction: str = "above") -> bool | None:
    """AUDIT A04 / S07: 임계값과 방향(above/below)이 있을 때만 이상 판정. 없으면 None(판정 불가).

    S07(fail-closed): direction 어휘는 above/below만 허용한다. lower_is_worse/higher_is_worse는
    below/above로 정규화하고, 그 외 미인식 값은 v>th로 오판(fail-open)하지 않고 None(판정 불가)을
    반환 + 경고 로그를 남긴다.
    """
    if value is None or threshold is None:
        return None
    try:
        v, th = float(value), float(threshold)
    except (TypeError, ValueError):
        return None
    norm = {"above": "above", "below": "below",
            "higher_is_worse": "above", "lower_is_worse": "below"}.get(
        (direction or "").strip().lower())
    if norm is None:
        logger.warning("breach_direction_unrecognized", direction=direction)
        return None
    return v < th if norm == "below" else v > th


@dataclass
class EvidenceChain:
    """교차 검증된 증거 체인."""

    instance: str
    engine: str
    symptom: str
    evidences: list[Evidence] = field(default_factory=list)
    confidence: ConfidenceLevel = ConfidenceLevel.LOW
    diagnosis: str = ""
    recommended_actions: list[str] = field(default_factory=list)
    collected_at: str = ""

    def add_evidence(self, evidence: Evidence) -> None:
        """증거 추가."""
        self.evidences.append(evidence)

    def compute_confidence(self) -> ConfidenceLevel:
        """소스별 breach 카운트로 확신도 계산."""
        # AUDIT A05: 상태가 OK 인 근거만 확신도 계산에 사용
        breached_sources = {e.source for e in self.evidences if e.breached and e.status == "OK"}
        if len(breached_sources) >= 3:
            self.confidence = ConfidenceLevel.HIGH
        elif len(breached_sources) >= 2:
            self.confidence = ConfidenceLevel.MEDIUM
        else:
            self.confidence = ConfidenceLevel.LOW
        return self.confidence

    def to_dict(self) -> dict[str, Any]:
        """딕셔너리 변환 (LLM 컨텍스트용)."""
        return {
            "instance": self.instance,
            "engine": self.engine,
            "symptom": self.symptom,
            "confidence": self.confidence.value,
            "diagnosis": self.diagnosis,
            "evidences": [
                {
                    "source": e.source.value,
                    "metric": e.metric_name,
                    "value": e.value,
                    "threshold": e.threshold,
                    "breached": e.breached,
                    "status": e.status,
                    "timestamp": e.timestamp,
                }
                for e in self.evidences
            ],
            "recommended_actions": self.recommended_actions,
            "collected_at": self.collected_at,
        }


# ─────────────────────────────────────────────────────────────────────
# Engine-specific Chain Patterns
# ─────────────────────────────────────────────────────────────────────

# 엔진별 증상 → 검증 패턴 매핑
CHAIN_PATTERNS: dict[str, dict[str, dict[str, Any]]] = {
    "aurora-postgresql": {
        "cpu_spike": {
            "cw_metrics": ["CPUUtilization"],
            "prom_query": 'sum(rate(pg_stat_user_tables_seq_scan{instance="{{instance}}"}[5m]))',
            "prom_threshold": 100.0,   # seq scan/s (환경별 조정)
            "db_check": "get_active_queries",
            "threshold": {"CPUUtilization": 80.0},
        },
        "lock_contention": {
            "cw_metrics": ["DatabaseConnections"],
            "prom_query": 'pg_locks_count{instance="{{instance}}", mode=~".*Exclusive.*"}',
            "prom_threshold": 20,
            "db_check": "get_blocking_tree",
            "threshold": {"DatabaseConnections": 100},
        },
        "bloat": {
            "cw_metrics": ["FreeLocalStorage", "WriteIOPS"],
            "prom_query": 'pg_stat_user_tables_n_dead_tup{instance="{{instance}}"}',
            "prom_threshold": 1000000,
            "db_check": "get_bloat_estimate",
            "threshold": {"dead_ratio_pct": 20.0},
        },
        "replication_lag": {
            "cw_metrics": ["AuroraReplicaLag"],
            "prom_query": 'pg_stat_replication_replay_lag_seconds{instance="{{instance}}"}',
            "prom_threshold": 30,
            "db_check": "get_replication_status",
            "db_count_key": "replica_count",
            "db_threshold": -1,       # 존재 여부만 기록 — 판정은 lag 지표가 담당
            "threshold": {"AuroraReplicaLag": 1000},  # ms
        },
    },
    "aurora-mysql": {
        "cpu_spike": {
            "cw_metrics": ["CPUUtilization"],
            "prom_query": 'rate(mysql_global_status_queries{instance="{{instance}}"}[5m])',
            "prom_threshold": None,    # QPS 자체는 이상 근거 아님 (참고값)
            "db_check": "get_active_queries",
            "threshold": {"CPUUtilization": 80.0},
        },
        "lock_contention": {
            "cw_metrics": ["DatabaseConnections"],
            "prom_query": 'mysql_global_status_innodb_row_lock_current_waits{instance="{{instance}}"}',
            "prom_threshold": 10,
            "db_check": "get_locks",
            "threshold": {"innodb_row_lock_waits": 10},
        },
        "buffer_pool_pressure": {
            "cw_metrics": ["BufferCacheHitRatio", "FreeableMemory"],
            "prom_query": 'rate(mysql_global_status_innodb_buffer_pool_reads{instance="{{instance}}"}[5m])',
            "prom_threshold": 1000,    # 디스크 읽기/s
            "db_check": "get_innodb_status",
            "threshold": {"BufferCacheHitRatio": 95.0},
            "direction": {"BufferCacheHitRatio": "below"},
        },
        "replication_lag": {
            "cw_metrics": ["AuroraReplicaLag"],
            "prom_query": 'max(mysql_slave_status_seconds_behind_master{instance="{{instance}}"} or mysql_replica_status_seconds_behind_source{instance="{{instance}}"})',
            "prom_threshold": 30,
            "db_check": "get_replication_status",
            "threshold": {"AuroraReplicaLag": 1000},
        },
    },
    "sqlserver": {
        "cpu_spike": {
            "cw_metrics": ["CPUUtilization"],
            "prom_query": 'mssql_batch_requests{instance="{{instance}}"}',
            "prom_threshold": None,    # 처리량 자체는 이상 근거 아님
            "db_check": "get_active_queries",
            "threshold": {"CPUUtilization": 80.0},
        },
        "memory_pressure": {
            "cw_metrics": ["FreeableMemory"],
            "prom_query": 'mssql_page_life_expectancy{instance="{{instance}}"}',
            "prom_threshold": 300, "prom_direction": "below",
            "db_check": "get_wait_stats",
            "threshold": {"page_life_expectancy_min": 300},
        },
        "tempdb_contention": {
            "cw_metrics": ["WriteIOPS"],
            "prom_query": '(sqlserver_std_file_io_io_stall_read_ms{instance="{{instance}}", database_name="tempdb"} + sqlserver_std_file_io_io_stall_write_ms{instance="{{instance}}", database_name="tempdb"})',
            "prom_threshold": None,
            "db_check": "get_tempdb_usage",
            "threshold": {"tempdb_usage_pct": 80.0},
        },
    },
    "redis": {
        "memory_pressure": {
            "cw_metrics": ["BytesUsedForCache", "Evictions"],
            "prom_query": 'redis_memory_used_bytes{instance="{{instance}}"}',
            "prom_threshold": None,    # 절대 사용량만으로 이상 판정 안 함 (maxmemory 비율 필요)
            "db_check": "get_memory_info",
            "threshold": {"memory_usage_pct": 80.0},
        },
        "connection_spike": {
            "cw_metrics": ["CurrConnections", "NewConnections"],
            "prom_query": 'redis_connected_clients{instance="{{instance}}"}',
            "prom_threshold": 1000,
            "db_check": "get_client_list",
            "threshold": {"CurrConnections": 1000},
        },
    },
}


# ─────────────────────────────────────────────────────────────────────
# Evidence Collection
# ─────────────────────────────────────────────────────────────────────


def collect_evidence_chain(
    instance: str,
    engine: str,
    symptom: str,
    connection_params: dict[str, Any],
    amp_endpoint: str | None = None,
    region: str = "ap-northeast-2",
    minutes_back: int = 60,
    canonical: bool = True,
) -> EvidenceChain:
    """3중 소스 증거 체인을 수집합니다.

    순서: CW(표면) → Prometheus(엔진) → DB(실시간)

    Args:
        instance: DB 인스턴스 식별자.
        engine: DB 엔진 (aurora-postgresql, aurora-mysql, sqlserver, redis).
        symptom: 증상 유형 (cpu_spike, lock_contention, bloat 등).
        connection_params: DB 연결 파라미터 (readonly).
        amp_endpoint: AMP 엔드포인트 (None이면 config에서 로드).
        region: AWS 리전.
        minutes_back: 조회 기간 (분).
        canonical: True 면 Prometheus 근거를 HA 정규 규약(레플리카 중복 제거 +
            원본 소스 시각 기준 신선도)으로 조회한다. False 면 기존 freeform 경로.

    Returns:
        교차 검증된 EvidenceChain 객체.
    """
    chain = EvidenceChain(
        instance=instance,
        engine=engine,
        symptom=symptom,
        collected_at=datetime.now(timezone.utc).isoformat(),
    )

    # 엔진별 패턴 로드
    engine_patterns = CHAIN_PATTERNS.get(engine, {})
    pattern = engine_patterns.get(symptom)

    if not pattern:
        logger.warning(
            "no_chain_pattern",
            engine=engine,
            symptom=symptom,
            available=list(engine_patterns.keys()),
        )
        chain.diagnosis = f"No evidence chain pattern for {engine}/{symptom}"
        return chain

    # ── 1단계: CloudWatch (표면 신호) ──────────────────────────────
    logger.info("evidence_chain_cw", instance=instance, metrics=pattern["cw_metrics"])

    namespace = "AWS/ElastiCache" if engine == "redis" else "AWS/RDS"

    for metric_name in pattern["cw_metrics"]:
        try:
            cw_result = get_metric_statistics(
                instance_id=instance,
                metric_name=metric_name,
                namespace=namespace,
                minutes_back=minutes_back,
                region=region,
            )
            latest_value, observed_at = None, ""
            dps = sorted(cw_result.get("datapoints") or [], key=lambda d: str(d.get("timestamp") or d.get("Timestamp") or ""))
            if dps:
                latest = dps[-1]
                latest_value = latest.get("Maximum") if latest.get("Maximum") is not None else latest.get("Average")
                observed_at = str(latest.get("timestamp") or latest.get("Timestamp") or "")   # R5   # AUDIT A06: 실제 datapoint 시각

            threshold = pattern.get("threshold", {}).get(metric_name)
            direction = pattern.get("direction", {}).get(metric_name, "above")
            b = _breach(latest_value, threshold, direction)
            chain.add_evidence(
                Evidence(
                    source=EvidenceSource.CLOUDWATCH,
                    metric_name=metric_name,
                    value=latest_value,
                    threshold=threshold,
                    breached=bool(b),
                    timestamp=observed_at,
                    status=("NO_DATA" if latest_value is None else ("OK" if b is not None else "NO_THRESHOLD")),
                    details={"direction": direction,
                             "query_window_end": (cw_result.get("time_range") or {}).get("end", "")},
                )
            )
        except Exception as e:
            logger.warning("cw_evidence_error", metric=metric_name, error=str(e))
            chain.add_evidence(Evidence(source=EvidenceSource.CLOUDWATCH, metric_name=metric_name,
                                        value=None, status="ERROR", details={"error": str(e)}))

    # ── 2단계: Prometheus (엔진 내부) ─────────────────────────────
    # 치환은 `render_query_template` 만 한다(라벨 값 이스케이프 포함). 여기서 미리
    # replace 하면 인용부호/백슬래시가 든 instance 가 그대로 PromQL 에 박힌다.
    prom_template = pattern.get("prom_query", "")
    prom_query = render_query_template(prom_template, instance) if prom_template else ""

    if prom_template:
        try:
            observed_at_iso, canonical_info, extra_details = "", None, {}
            if canonical:
                # HA-01: 두 익스포터가 같은 DB 를 중복 수집해도 하나의 논리값으로 읽고,
                # 신선도는 평가 시각이 아니라 원본 샘플 시각으로 판단한다.
                prom_result = query_amp_canonical(
                    promql_template=prom_template,
                    instance=instance,
                    amp_endpoint=amp_endpoint,
                    region=region,
                )
                status = prom_result.get("status", "ERROR")
                prom_value = prom_result.get("value")
                labels = prom_result.get("labels") or {}
                series_count = prom_result.get("series_count", 0)
                observed_at_iso = prom_result.get("observed_at_iso") or ""
                canonical_info = prom_result.get("canonical")
                extra_details = {
                    "canonical": canonical_info,
                    "observed_at": prom_result.get("observed_at"),
                    "age_seconds": prom_result.get("age_seconds"),
                    "reason": prom_result.get("reason"),
                    "note": prom_result.get("note"),
                    "executed_query": prom_result.get("query"),
                    "observed_at_query": prom_result.get("observed_at_query"),
                    # 모호한 경우 후보 시계열을 보존한다 — 첫 값을 고르지 않는다.
                    "series": prom_result.get("series"),
                }
            else:
                prom_result = query_amp(
                    promql=prom_query,
                    amp_endpoint=amp_endpoint,
                    region=region,
                )
                prom_value, status, labels = None, "OK", {}
                series = prom_result.get("result") or []
                series_count = len(series)
                if prom_result.get("error"):
                    status = "ERROR"      # AUDIT A05: endpoint 미설정/오류를 '이상 없음'으로 흘리지 않음
                elif not series:
                    status = "NO_DATA"
                elif len(series) > 1:
                    status = "AMBIGUOUS"  # AUDIT M04: 여러 시계열 중 첫 값을 대상 값으로 오인하지 않음
                else:
                    value_pair = series[0].get("value", [None, None])
                    prom_value = float(value_pair[1]) if value_pair[1] not in (None, "") else None
                    labels = series[0].get("metric", {})
            if status == "MULTI_SERIES":
                # 기존 계약(A05/M04)의 상태 집합을 유지한다.
                status = "AMBIGUOUS"
            th = pattern.get("prom_threshold")
            direction = pattern.get("prom_direction", "above")
            b = _breach(prom_value, th, direction) if status == "OK" else None
            if status == "OK" and b is None:
                status = "NO_THRESHOLD"   # AUDIT A04: 값이 존재한다는 사실(>0)만으로 이상 판정하지 않음
            chain.add_evidence(
                Evidence(
                    source=EvidenceSource.PROMETHEUS,
                    metric_name=prom_query.split("{")[0] if "{" in prom_query else prom_query,
                    value=prom_value,
                    threshold=th,
                    breached=bool(b),
                    status=status,
                    timestamp=observed_at_iso,   # HA-01: 원본 소스 시각 (평가 시각이 아니다)
                    details={"query": prom_query, "labels": labels, "series_count": series_count,
                             "error": prom_result.get("error"),
                             **{k: v for k, v in extra_details.items() if v not in (None, "")}},
                )
            )
        except Exception as e:
            logger.warning("prom_evidence_error", query=prom_query, error=str(e))
            chain.add_evidence(Evidence(source=EvidenceSource.PROMETHEUS, metric_name=prom_query[:80],
                                        value=None, status="ERROR", details={"error": str(e)}))

    # ── 3단계: DB 직접 쿼리 (실시간) ─────────────────────────────
    db_check = pattern.get("db_check")

    if db_check:
        try:
            diag = get_diagnostic_tools(engine, instance, connection_params)
            # 동적 메서드 호출
            check_method = getattr(diag, db_check, None)
            if check_method:
                # 일부 메서드는 파라미터가 필요 — 기본값 사용
                db_result = check_method()
                # AUDIT A04/A05: dict 키 개수를 값으로 쓰지 않는다. 미구현/오류/결측을 분리한다.
                status, db_value = "OK", None
                if isinstance(db_result, dict) and (db_result.get("implemented") is False
                                                    or db_result.get("status") in ("UNSUPPORTED", "NOT_IMPLEMENTED")):
                    status = "UNSUPPORTED"
                elif isinstance(db_result, dict) and db_result.get("status") == "NO_DATA":
                    status = "NO_DATA"   # R3: 관측값 없는 응답을 정상 근거로 인정하지 않음
                elif isinstance(db_result, dict) and (db_result.get("error") or db_result.get("status") in ("ERROR", "BLOCKED")):
                    status = "ERROR"
                elif isinstance(db_result, dict) and db_result.get("status") == "OK" and "count" in db_result:
                    # AUDIT A03: 어댑터 공통 계약 — count 를 그대로 사용 (replica 등은 db_count_key 우선)
                    ck = pattern.get("db_count_key")
                    db_value = db_result.get(ck) if ck and ck in db_result else db_result.get("count")
                elif hasattr(db_result, "row_count"):
                    db_value = getattr(db_result, "row_count", None)
                elif isinstance(db_result, dict):
                    count_key = pattern.get("db_count_key")
                    if count_key and count_key in db_result:
                        db_value = db_result.get(count_key)
                    else:
                        for k in ("rows", "results", "replicas", "blocking", "locks", "sessions"):
                            if isinstance(db_result.get(k), list):
                                db_value = len(db_result[k]); break
                        else:
                            if "row_count" in db_result:
                                db_value = db_result.get("row_count")
                            else:
                                status = "UNSUPPORTED"   # 해석 규칙 없는 구조는 근거로 쓰지 않음
                elif isinstance(db_result, list):
                    db_value = len(db_result)
                else:
                    status = "UNSUPPORTED"
                th = pattern.get("db_threshold", 0)
                # R7-DIAG-024: replica_count 는 복제본 존재 여부(참고)일 뿐 지연 판정 근거가 아니다.
                #   확정 소스로 세지 않도록 NO_DATA(참고 정보)로 처리하고 지연 판정은 lag 지표(prom/cw)에 맡긴다.
                if pattern.get("db_count_key") == "replica_count":
                    b = None
                    status = "NO_DATA"
                else:
                    b = _breach(db_value, th, "above") if status == "OK" else None
                    if status == "OK" and db_value is None:
                        status = "NO_DATA"
                chain.add_evidence(
                    Evidence(
                        source=EvidenceSource.DB_DIRECT,
                        metric_name=db_check,
                        value=db_value,
                        threshold=th,
                        breached=bool(b),
                        status=status,
                        details={"count": db_value},
                    )
                )
            else:
                chain.add_evidence(Evidence(source=EvidenceSource.DB_DIRECT, metric_name=db_check,
                                            value=None, status="UNSUPPORTED",
                                            details={"reason": f"adapter 에 {db_check} 없음"}))
        except Exception as e:
            logger.warning("db_evidence_error", check=db_check, error=str(e))
            chain.add_evidence(Evidence(source=EvidenceSource.DB_DIRECT, metric_name=db_check,
                                        value=None, status="ERROR", details={"error": str(e)}))

    # ── 확신도 계산 ─────────────────────────────────────────────────
    chain.compute_confidence()

    logger.info(
        "evidence_chain_collected",
        instance=instance,
        engine=engine,
        symptom=symptom,
        confidence=chain.confidence.value,
        evidence_count=len(chain.evidences),
    )

    return chain


def cross_validate(chain: EvidenceChain) -> dict[str, Any]:
    """증거 체인의 교차 검증 결과를 요약합니다.

    Args:
        chain: 수집된 EvidenceChain.

    Returns:
        교차 검증 요약 딕셔너리.
    """
    # AUDIT A05: OK 상태 근거만 checked 로 센다. 결측/오류/미구현은 별도 표시하고 합의 계산에서 제외.
    source_status: dict[str, bool] = {}
    unavailable: dict[str, list[str]] = {}

    for evidence in chain.evidences:
        source_key = evidence.source.value
        if evidence.status != "OK":
            unavailable.setdefault(source_key, []).append(f"{evidence.metric_name}:{evidence.status}")
            continue
        source_status[source_key] = source_status.get(source_key, False) or evidence.breached

    agreement_count = sum(1 for v in source_status.values() if v)
    total_sources = len(source_status)
    min_sources = 2
    return {
        "symptom": chain.symptom,
        "sources_checked": total_sources,
        "sources_confirming": agreement_count,
        "sources_unavailable": unavailable,
        "confidence": chain.confidence.value,
        "source_status": source_status,
        "all_agree": agreement_count == total_sources and total_sources >= min_sources,
        "sufficient_evidence": total_sources >= min_sources,
        "note": ("근거 소스가 부족해 원인 확정·조치 승격 불가" if total_sources < min_sources else ""),
    }
