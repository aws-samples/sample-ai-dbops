"""
Gateway 에 노출할 진단 도구 목록 (단일 진실 원천).

- build.py 가 이 목록으로 도구 스키마(JSON)를 만들고
- handler.py 가 이 목록으로 요청을 라우팅·검증합니다.

이 Gateway 는 읽기 전용 진단 도구만 노출합니다. 조치(쓰기) 도구는 Gateway 에 두지 않고
승인 후 Step Functions Executor 가 고정 템플릿으로만 실행합니다 (D2/D3).

노출하지 않는 도구와 이유
  - bind_investigation_target      : handler 가 호출마다 대상 결속을 직접 수행
  - explain_analyze_query          : 쿼리를 실제 실행하므로 승인 대상
  - request_approval / check_approval_status : 승인은 Step Functions 가 담당
  - create_index, run_vacuum 등 조치 도구     : Executor 전용
  - verify_improvement             : Verifier 단계 전용 (대기 포함)
  - build_evidence_chain 등 evidence_chain 내부 함수, collect_and_correlate : 조사 단계는 Harness 가 직접 수행
  - diagnose_workshop_case / list_workshop_diagnostic_cases : 시나리오 번호로 정답을 조회하는 도구라
                                     조사 평가를 왜곡함 (FR-CON 랩 탭의 "정답 비노출" 원칙)
  - oracle_* : Workshop 에 Oracle 배포 경로 없음
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolSpec:
    module: str          # import 경로
    func: str            # 함수 이름
    engine: str = ""     # DB 직접 접속 도구의 엔진 (postgresql | mysql). 비면 AWS API 도구
    label: str = ""      # 스키마 설명 앞에 붙는 분류 표시


_CW = "tools.cloudwatch_tools"
_PG = "tools.db_diagnostic_tools"
_MY = "tools.mysql_diagnostic_tools"
_MS = "tools.sqlserver_diagnostic_tools"
_EC = "tools.elasticache_diagnostic_tools"
_DD = "tools.dynamodb_diagnostic_tools"
_LOG = "tools.log_analysis_tools"
_BL = "tools.baseline_verify"
_AMP = "gw_amp"


def _pg(func: str) -> ToolSpec:
    return ToolSpec(_PG, func, "postgresql", "[PostgreSQL 직접 조회]")


def _my(func: str) -> ToolSpec:
    return ToolSpec(_MY, func, "mysql", "[MySQL 직접 조회]")


# 노출 이름 → 구현. 노출 이름은 엔진 간 충돌이 없도록 정한다.
TOOLS: dict[str, ToolSpec] = {
    # ── CloudWatch / Performance Insights (PostgreSQL · MySQL: Aurora 와 RDS) ──
    "get_database_insight_metrics": ToolSpec(_CW, "get_database_insight_metrics", label="[CloudWatch]"),
    "get_top_sql": ToolSpec(_CW, "get_top_sql", label="[Performance Insights]"),
    "get_wait_events": ToolSpec(_CW, "get_wait_events", label="[Performance Insights]"),
    "get_os_metrics": ToolSpec(_CW, "get_os_metrics", label="[CloudWatch]"),
    "capture_baseline": ToolSpec(_BL, "capture_baseline", label="[CloudWatch/PI]"),
    # ── PostgreSQL 직접 조회 (Aurora · RDS. 에이전트 읽기 계정 또는 모니터링 계정) ──
    "get_pg_stat_statements": _pg("get_pg_stat_statements"),
    "get_pg_stat_activity": _pg("get_pg_stat_activity"),
    "get_pg_locks": _pg("get_locks"),
    "get_pg_table_bloat": _pg("get_table_bloat"),
    "get_pg_index_bloat": _pg("get_index_bloat"),
    "get_pg_unused_indexes": _pg("get_unused_indexes"),
    "get_pg_relation_statistics": _pg("get_relation_statistics"),
    "get_pg_autovacuum_status": _pg("get_autovacuum_status"),
    "get_pg_replication_status": _pg("get_replication_status"),
    "get_pg_transaction_id_age": _pg("get_transaction_id_age"),
    "get_pg_wal_status": _pg("get_wal_status"),
    "get_pg_vacuum_horizon_sessions": _pg("get_pg_vacuum_horizon_sessions"),
    "explain_pg_query": _pg("explain_query"),
    # ── MySQL 직접 조회 (Aurora · RDS. 에이전트 읽기 계정 또는 모니터링 계정) ──
    "list_mysql_instances": ToolSpec(_MY, "list_mysql_instances", label="[RDS API]"),
    "get_mysql_largest_tables": _my("get_largest_tables"),
    "get_mysql_unused_indexes": _my("get_unused_indexes"),
    "get_mysql_redundant_indexes": _my("get_redundant_indexes"),
    "get_mysql_index_stats": _my("get_index_stats"),
    "get_mysql_index_table_bloat": _my("get_index_table_bloat"),
    "get_mysql_top_queries": _my("get_top_queries"),
    "get_mysql_locking_details": _my("get_locking_details"),
    # MDL 은 data_locks 에 나타나지 않는다. 보유자·DDL·대기자 확인은 이 도구로만 한다
    "get_mysql_metadata_lock_detail": _my("get_metadata_lock_detail"),
    "get_mysql_tables_without_primary_keys": _my("get_tables_without_primary_keys"),
    "get_mysql_innodb_status_summary": _my("get_innodb_status_summary"),
    "get_mysql_purge_session_evidence": _my("get_mysql_purge_session_evidence"),
    # ── RDS SQL Server (CloudWatch / PI) ──
    "list_rds_sqlserver_instances": ToolSpec(_MS, "list_rds_sqlserver_instances", label="[RDS API]"),
    "get_sqlserver_cloudwatch_metrics": ToolSpec(_MS, "get_sqlserver_cloudwatch_metrics", label="[CloudWatch]"),
    "get_sqlserver_db_load": ToolSpec(_MS, "get_sqlserver_db_load", label="[Performance Insights]"),
    "get_sqlserver_top_sql": ToolSpec(_MS, "get_sqlserver_top_sql", label="[Performance Insights]"),
    "get_sqlserver_wait_events": ToolSpec(_MS, "get_sqlserver_wait_events", label="[Performance Insights]"),
    # ── ElastiCache Valkey (CloudWatch / ElastiCache API) ──
    "list_elasticache_clusters": ToolSpec(_EC, "list_elasticache_clusters", label="[ElastiCache API]"),
    "get_elasticache_cloudwatch_metrics": ToolSpec(_EC, "get_elasticache_cloudwatch_metrics", label="[CloudWatch]"),
    "get_elasticache_node_metrics": ToolSpec(_EC, "get_elasticache_node_metrics", label="[CloudWatch]"),
    # ── DynamoDB (상태 확인) ──
    "list_dynamodb_tables": ToolSpec(_DD, "list_dynamodb_tables", label="[DynamoDB API]"),
    "get_dynamodb_table_metrics": ToolSpec(_DD, "get_dynamodb_table_metrics", label="[CloudWatch]"),
    "get_dynamodb_account_metrics": ToolSpec(_DD, "get_dynamodb_account_metrics", label="[CloudWatch]"),
    "get_dynamodb_gsi_metrics": ToolSpec(_DD, "get_dynamodb_gsi_metrics", label="[CloudWatch]"),
    # ── CloudWatch Logs (로그 내보내기가 켜진 경우에만 결과가 있음) ──
    "get_postgresql_error_log": ToolSpec(_LOG, "get_postgresql_error_log", label="[CloudWatch Logs]"),
    "get_postgresql_slow_query_log": ToolSpec(_LOG, "get_postgresql_slow_query_log", label="[CloudWatch Logs]"),
    "get_postgresql_lock_log": ToolSpec(_LOG, "get_postgresql_lock_log", label="[CloudWatch Logs]"),
    "get_mysql_error_log": ToolSpec(_LOG, "get_mysql_error_log", label="[CloudWatch Logs]"),
    "get_mysql_slow_query_log": ToolSpec(_LOG, "get_mysql_slow_query_log", label="[CloudWatch Logs]"),
    "get_sqlserver_error_log": ToolSpec(_LOG, "get_sqlserver_error_log", label="[CloudWatch Logs]"),
    "get_elasticache_slow_log": ToolSpec(_LOG, "get_elasticache_slow_log", label="[CloudWatch Logs]"),
    "get_elasticache_engine_log": ToolSpec(_LOG, "get_elasticache_engine_log", label="[CloudWatch Logs]"),
    "analyze_log_error_trend": ToolSpec(_LOG, "analyze_log_error_trend", label="[CloudWatch Logs]"),
    # ── Amazon Managed Prometheus (EKS exporter 수집 메트릭) ──
    "query_prometheus": ToolSpec(_AMP, "query_prometheus", label="[AMP PromQL]"),
    "get_window_top_sql": ToolSpec(_AMP, "get_window_top_sql", label="[AMP 구간 Top SQL]"),
    "get_prometheus_engine_metrics": ToolSpec(_AMP, "get_prometheus_engine_metrics", label="[AMP PromQL]"),
}

# 대상 리소스를 가리키는 인자 → handler 가 허용 목록(allowed_resources.json)과 대조
SCOPE_ARGS = (
    "db_identifier", "cluster_or_instance_id", "db_instance_id", "dbi_resource_id",
    "cache_cluster_id", "replication_group_id",
)

# 모델이 지정하면 안 되는 인자 (스키마에서 숨기고, 들어오면 거부)
HIDDEN_ARGS = ("region", "amp_endpoint", "approval_token", "account_id", "region_label")

# analyze_log_error_trend 의 log_group 허용 접두사 (IAM 정책과 동일하게 유지)
ALLOWED_LOG_GROUP_PREFIXES = ("/aws/rds/", "/aws/elasticache/")

# 이 저장소 tools 에만 있는(Gateway 선언 이후 추가된) 선택 인자.
#   Gateway 가 노출하는 공개 인자 범위는 선언 시점 그대로 유지하고, 추가 인자는 모델에 보이지 않게
#   둔다 — 서버 기본값(안전측)과 opt-in 이 모델 판단으로 뒤집히지 않게 하기 위함이다. 기본값이 있는
#   선택 인자만 들어가므로 숨겨도 호출은 그대로 성립한다. 공개가 필요해지면 이 표에서 빼면 된다.
LOCAL_ONLY_ARGS: dict[str, tuple[str, ...]] = {
    "get_pg_stat_activity": ("include_background",),
    "get_pg_index_bloat": ("duration_ms", "lock_timeout_ms", "max_index_bytes",
                           "physical_scan", "target_index_oid"),
    "list_elasticache_clusters": ("include_serverless", "include_standalone"),
    "get_elasticache_cloudwatch_metrics": ("metric_groups", "resolve_dimensions"),
    "get_elasticache_node_metrics": ("max_nodes", "metric_groups"),
    "list_dynamodb_tables": ("include_ttl", "max_tables"),
    "get_dynamodb_table_metrics": ("include_autoscaling_config", "include_kinesis_destination",
                                   "include_table_context"),
    "get_dynamodb_account_metrics": ("include_limits",),
    "get_dynamodb_gsi_metrics": ("max_indexes",),
}


def hidden_args(exposed: str) -> tuple[str, ...]:
    """도구별 숨김 인자 (공통 HIDDEN_ARGS + 그 도구의 로컬 추가 인자)."""
    return HIDDEN_ARGS + LOCAL_ONLY_ARGS.get(exposed, ())
