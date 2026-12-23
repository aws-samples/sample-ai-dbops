"""
AI DBOps Production — Tool Package.

3중 데이터 소스 (CloudWatch + Prometheus/AMP + DB Direct) 기반
멀티 엔진 DB 운영 도구 모음.

지원 엔진: Aurora PostgreSQL, Aurora MySQL, RDS SQL Server, ElastiCache Redis
"""

from tools.cloudwatch_tools import (
    get_db_instance_metrics,
    get_metric_statistics,
    get_performance_insights,
)
from tools.prometheus_tools import (
    compress_timeseries,
    get_engine_metrics,
    query_amp,
    query_amp_range,
)
from tools.db_diagnostic_tools import (
    bind_investigation_target,
    explain_analyze_query,
    explain_query,
    get_autovacuum_status,
    get_index_bloat,
    get_locks,
    get_pg_stat_activity,
    get_pg_stat_statements,
    get_pg_vacuum_horizon_sessions,
    get_relation_statistics,
    get_replication_status,
    get_table_bloat,
    get_transaction_id_age,
    get_unused_indexes,
    get_wal_status,
)
from tools.db_action_tools import (
    create_index,
    kill_session,
    reindex_concurrently,
    run_analyze,
    run_vacuum,
)
from tools.mysql_diagnostic_tools import get_mysql_purge_session_evidence
from tools.evidence_chain import collect_evidence_chain, cross_validate
from tools.baseline_verify import capture_baseline, compare_baselines
from tools.approval import ApprovalManager, ApprovalRequest, ApprovalStatus, request_approval, check_approval_status

__all__ = [
    # CloudWatch
    "get_metric_statistics",
    "get_db_instance_metrics",
    "get_performance_insights",
    # Prometheus/AMP
    "query_amp",
    "query_amp_range",
    "get_engine_metrics",
    "compress_timeseries",
    # DB Diagnostic
    "bind_investigation_target",
    "get_pg_stat_statements",
    "get_pg_stat_activity",
    "get_pg_vacuum_horizon_sessions",
    "get_mysql_purge_session_evidence",
    "get_locks",
    "get_table_bloat",
    "get_index_bloat",
    "get_unused_indexes",
    "get_relation_statistics",
    "get_autovacuum_status",
    "get_replication_status",
    "get_transaction_id_age",
    "get_wal_status",
    "explain_query",
    "explain_analyze_query",
    # DB Action
    "create_index",
    "run_analyze",
    "run_vacuum",
    "reindex_concurrently",
    "kill_session",
    # Evidence Chain
    "collect_evidence_chain",
    "cross_validate",
    # Baseline/Verify
    "capture_baseline",
    "compare_baselines",
    # Approval (HITL)
    "ApprovalManager",
    "request_approval",       # [AGT-002] @tool 집계 export
    "check_approval_status",  # [AGT-002] @tool 집계 export
    "ApprovalRequest",
    "ApprovalStatus",
]
