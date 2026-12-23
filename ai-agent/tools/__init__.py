"""
DB Operations Agent Tools

AgentCore Harness에서 사용하는 Tool 모음.
각 Tool은 @tool 데코레이터로 정의되며, Harness가 자동으로 인식합니다.

모듈 구성:
- cloudwatch_tools: CloudWatch Database Insights API
- db_diagnostic_tools: DB 직접 연결 진단 (읽기 전용)
- db_action_tools: DB Action (쓰기, 보안 검증 포함)
- evidence_chain: Evidence Chain 구축 로직
- baseline_verify: Before/After 검증 로직
- approval: Human Approval (HITL) 로직
- workshop_diagnostic_tools: Workshop 11~14 케이스 진단 (canonical collector SQL 재사용, 읽기 전용)
"""

# 지연 export (PEP 562)
#
# 이전에는 이 __init__ 이 모든 tool 모듈을 즉시 import 했다. 그래서 `tools` 패키지를
# 건드리는 것만으로 엔진 드라이버(psycopg2/pymysql/boto3/numpy/requests)와 쓰기(action)
# 모듈까지 전부 적재되어, registry 의 "지연 import·엔진 격리" 전제가 패키지 수준에서
# 깨졌다(한 엔진 진단이 다른 엔진 드라이버 설치를 요구하고, 읽기 전용 경로가 action
# 모듈을 끌어옴). 아래 매핑은 **이름 → 선언 모듈** 만 기록하고, 실제 import 는 그 이름을
# 처음 꺼낼 때 한 번 일어난다.
#
# 보존: 공개 이름(__all__)과 그 의미는 그대로다 — `from tools import get_locks` 같은
# 기존 호출부는 동일하게 동작한다. 지연 해석은 보안 가드를 우회하지 않는다. 각 tool
# 모듈의 모듈 수준 import 와 security.action_guard 검사는 그 모듈이 실제로 해석될 때
# 그대로 실행되며, 이 파일은 어떤 tool 함수도 호출하지 않는다.

_LAZY_EXPORTS = {
    # tools.cloudwatch_tools
    "get_database_insight_metrics":     "tools.cloudwatch_tools",
    "get_os_metrics":                   "tools.cloudwatch_tools",
    "get_top_sql":                      "tools.cloudwatch_tools",
    "get_wait_events":                  "tools.cloudwatch_tools",
    # tools.db_action_tools
    "create_index":                     "tools.db_action_tools",
    "kill_session":                     "tools.db_action_tools",
    "reindex_concurrently":             "tools.db_action_tools",
    "run_analyze":                      "tools.db_action_tools",
    "run_vacuum":                       "tools.db_action_tools",
    # tools.db_diagnostic_tools
    "bind_investigation_target":        "tools.db_diagnostic_tools",
    "explain_analyze_query":            "tools.db_diagnostic_tools",
    "explain_query":                    "tools.db_diagnostic_tools",
    "get_autovacuum_status":            "tools.db_diagnostic_tools",
    "get_index_bloat":                  "tools.db_diagnostic_tools",
    "get_locks":                        "tools.db_diagnostic_tools",
    "get_pg_stat_activity":             "tools.db_diagnostic_tools",
    "get_pg_stat_statements":           "tools.db_diagnostic_tools",
    "get_pg_vacuum_horizon_sessions":   "tools.db_diagnostic_tools",
    "get_relation_statistics":          "tools.db_diagnostic_tools",
    "get_replication_status":           "tools.db_diagnostic_tools",
    "get_table_bloat":                  "tools.db_diagnostic_tools",
    "get_transaction_id_age":           "tools.db_diagnostic_tools",
    "get_unused_indexes":               "tools.db_diagnostic_tools",
    "get_wal_status":                   "tools.db_diagnostic_tools",
    # tools.mysql_diagnostic_tools
    "get_mysql_purge_session_evidence": "tools.mysql_diagnostic_tools",
    "get_metadata_lock_detail":         "tools.mysql_diagnostic_tools",
    # tools.evidence_chain
    "build_evidence_chain":             "tools.evidence_chain",
    "collect_and_correlate":            "tools.evidence_chain",
    # tools.baseline_verify
    "capture_baseline":                 "tools.baseline_verify",
    "verify_improvement":               "tools.baseline_verify",
    # tools.approval
    "request_approval":                 "tools.approval",
    "check_approval_status":            "tools.approval",
    # tools.workshop_diagnostic_tools
    "diagnose_workshop_case":           "tools.workshop_diagnostic_tools",
    "list_workshop_diagnostic_cases":   "tools.workshop_diagnostic_tools",
}


def __getattr__(name):
    """선언된 공개 이름만 그 이름이 속한 모듈에서 지연 해석한다(fail-closed)."""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    import importlib

    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value  # 동일 객체 재사용(반복 조회 때 재import 없음)
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY_EXPORTS))


__all__ = [
    # CloudWatch
    "get_database_insight_metrics",
    "get_top_sql",
    "get_wait_events",
    "get_os_metrics",
    # DB Diagnostic (read-only)
    "bind_investigation_target",
    "get_pg_stat_statements",
    "get_pg_stat_activity",
    "get_pg_vacuum_horizon_sessions",
    "get_mysql_purge_session_evidence",
    "get_metadata_lock_detail",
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
    # DB Action (write)
    "create_index",
    "run_analyze",
    "run_vacuum",
    "reindex_concurrently",
    "kill_session",
    # Orchestration
    "build_evidence_chain",
    "collect_and_correlate",
    "capture_baseline",
    "verify_improvement",
    "request_approval",
    "check_approval_status",  # [AGT-002] @tool 집계 export
    # Workshop 11~14 Diagnostic (read-only)
    "list_workshop_diagnostic_cases",
    "diagnose_workshop_case",
]
