"""
엔진별 Health Check 정의 (FR-HC-01, LLM 없음).

종류
  cloudwatch : CloudWatch GetMetricData 1분 원본 (namespace/metric/stat/dims). promql 과 같은 판정·기준선
  promql : AMP PromQL. 현재값 + 직전 1시간 평균 + 전주 같은 시각(15분 평균) 기준선을 함께 조회
  tool   : 진단 도구 1회 호출 후 parser 로 판정 (PI, 로그, DB 카탈로그 등)

치환자 (healthcheck.render 에서 채움)
  {L} exporter 라벨 선택자 (예: db_instance="integrated-db-monitoring-postgresql-writer")
  {W} 현재 writer 인스턴스 ID (CloudWatch 차원)    {C} 대상 클러스터/인스턴스 ID
  {CACHE} Valkey 노드 ID 정규식                       {DBI} DbiResourceId (PI)

판정
  abnormal = (">=", x) 또는 ("<", x)   : 절대 임계
  ratio    = (배수, 하한)              : 직전 1시간 평균 대비 배수 이상이고 현재값이 하한 이상이면 ABNORMAL
  info     = True                      : 판정 없이 정보만 (OK 로 표시)

가리키는 대상 (promql)
  subject = (PromQL, (라벨 …))         : 값이 비정상일 때 한 번 더 조회해, 가장 나쁜 시계열의 라벨을 결과에 싣는다
                                         (예: 어느 데이터베이스의 어느 테이블인지). 에이전트가 그 데이터베이스로 조회한다
임계값은 Workshop 기본값입니다. 서버 등급(gold/silver/bronze/none)별 덮어쓰기는 workflow/grade_thresholds.json
(빌드 시 검증 후 패키지 config/ 에 포함)에서 한다. 등급은 build.py 가 대상 태그·이름 규칙으로 정한다.

등급과 수집 tier (custom-metrics/monitoring-config.yaml grades)
  gold = realtime + standard + deep,  silver = realtime + standard,  bronze = realtime,  none = 없음
  standard(_std_)·deep(_deep_) 지표를 쓰는 점검은 그 tier 를 수집하지 않는 등급이면 조회하지 않고
  UNKNOWN(not_collected) 으로 둔다. realtime 은 판단하지 않는다 (none 등급도 엔진에 따라 최소 수집이 있음).
"""

import re

GRADE_TIERS = {"gold": {"realtime", "standard", "deep"}, "silver": {"realtime", "standard"},
               "bronze": {"realtime"}, "none": set()}
_TIER_RE = (("deep", re.compile(r"\b(pg|mysql|sqlserver)_deep_")), ("standard", re.compile(r"\b(pg|mysql|sqlserver)_std_")))


def required_tier(check: dict) -> str | None:
    """점검 식이 쓰는 커스텀 지표 tier (standard/deep). 없으면 None."""
    expr = check.get("expr", "")
    return next((tier for tier, rx in _TIER_RE if rx.search(expr)), None)


def apply_grade(check: dict, grade: str, overrides: dict) -> dict:
    """등급별 임계값 덮어쓰기를 적용한 점검 정의 (원본은 바꾸지 않음)."""
    o = (overrides.get(grade) or {}).get(check["id"]) or {}
    if not o:
        return check
    out = dict(check)
    for k in ("abnormal", "ratio"):
        if k in o:
            out[k] = tuple(o[k])
    out["threshold_source"] = f"grade:{grade}"
    return out

# CloudWatch 원본 직접 조회 (kind=cloudwatch). AMP 의 aws_rds_* 는 YACE 경유라 약 10분 늦어
#   장애 직후 Health Check 가 CPU 급등·복제 지연을 놓쳤다 (PG01 lab sweep). Valkey 는 노드 정규식 차원이라 AMP 유지.
_CW_CPU_W = {"kind": "cloudwatch", "namespace": "AWS/RDS", "metric": "CPUUtilization", "stat": "Average",
             "dims": {"DBInstanceIdentifier": "{W}"}}
_CW_REPL_C = {"kind": "cloudwatch", "namespace": "AWS/RDS", "metric": "AuroraReplicaLagMaximum", "stat": "Maximum",
              "dims": {"DBClusterIdentifier": "{C}"}}

# 공통: HA exporter 는 같은 대상을 여러 pod 가 수집하므로 max 로 접는다.
#       누적 counter 는 pod 별 합 → rate → max 순서로 계산한다.

PG = [
    {"id": "HC-COLLECTOR", "title": "exporter 수집 상태", "kind": "collector", "expr": "pg_up{{{L}}}"},
    {"id": "HC-PG-CPU", "title": "writer CPU 사용률(CloudWatch)", "unit": "%",
     **_CW_CPU_W, "abnormal": (">=", 80), "ratio": (2.5, 40)},
    {"id": "HC-PG-ACTIVE", "title": "active 세션 수", "kind": "promql", "unit": "sessions",
     "expr": "max(pg_rt_sessions_summary_active_sessions{{{L}}})", "abnormal": (">=", 20), "ratio": (3, 8)},
    {"id": "HC-PG-CONN", "title": "연결 사용률(total/max_connections)", "kind": "promql", "unit": "ratio",
     "expr": "max(pg_rt_sessions_summary_total_sessions{{{L}}}) / max(pg_settings_max_connections{{{L}}})",
     "abnormal": (">=", 0.8), "ratio": (3, 0.3)},
    {"id": "HC-PG-IDLE-TX", "title": "idle in transaction 세션 수", "kind": "promql", "unit": "sessions",
     "expr": "max(pg_rt_sessions_summary_idle_in_transaction{{{L}}})", "abnormal": (">=", 3)},
    {"id": "HC-PG-LONG-XACT", "title": "최장 트랜잭션 경과", "kind": "promql", "unit": "s",
     "expr": "max(pg_rt_sessions_summary_max_xact_duration_seconds{{{L}}})", "abnormal": (">=", 300)},
    {"id": "HC-PG-LONG-QUERY", "title": "최장 실행 쿼리 경과", "kind": "promql", "unit": "s",
     "expr": "max(pg_rt_sessions_summary_max_query_duration_seconds{{{L}}})", "abnormal": (">=", 60)},
    {"id": "HC-PG-BLOCKING", "title": "lock 대기(blocked) 세션 수", "kind": "promql", "unit": "sessions",
     "expr": "max(pg_rt_blocking_sessions_blocked_sessions{{{L}}})", "abnormal": (">=", 1)},
    {"id": "HC-PG-DEADLOCK", "title": "최근 15분 deadlock 수", "kind": "promql", "unit": "count",
     "expr": "max(sum by (pod) (increase(pg_rt_database_counters_deadlocks{{{L}}}[15m])))", "abnormal": (">=", 1)},
    # 누적값(pg_rt_database_counters_cache_hit_ratio)은 과거 디스크 읽기 때문에 장애가 끝나도 회복되지 않는다
    #   → 최근 5분 변화량으로 계산. 유휴 상태(0/0)에서 ABNORMAL 이 되지 않도록 분자·분모에 1 을 더한다.
    # 업무 테이블은 보통 postgres 가 아닌 데이터베이스에 있다: 데이터베이스마다 계산해 가장 낮은 값을 본다
    #   (2026-12-05 까지는 postgres 데이터베이스만 봤다. template · rdsadmin 과 이름 없는 공유 객체 행은 뺀다).
    {"id": "HC-PG-CACHE", "title": "buffer cache hit ratio 최근 5분 (데이터베이스별 최솟값)", "kind": "promql", "unit": "ratio",
     "expr": 'min((sum by (pod, datname) (rate(pg_stat_database_blks_hit{{{L},datname!~"|template[01]|rdsadmin"}}[5m])) + 1)'
             ' / (sum by (pod, datname) (rate(pg_stat_database_blks_hit{{{L},datname!~"|template[01]|rdsadmin"}}[5m]))'
             ' + sum by (pod, datname) (rate(pg_stat_database_blks_read{{{L},datname!~"|template[01]|rdsadmin"}}[5m])) + 1))',
     "abnormal": ("<", 0.95),
     "subject": ('bottomk(1, (sum by (datname) (rate(pg_stat_database_blks_hit{{{L},datname!~"|template[01]|rdsadmin"}}[5m])) + 1)'
                 ' / (sum by (datname) (rate(pg_stat_database_blks_hit{{{L},datname!~"|template[01]|rdsadmin"}}[5m]))'
                 ' + sum by (datname) (rate(pg_stat_database_blks_read{{{L},datname!~"|template[01]|rdsadmin"}}[5m])) + 1))',
                 ("datname",))},
    # dead tuple 이 10만 건 이상인 테이블 중 최대 dead 비율 (n_dead / (n_live + n_dead)). 조치(VACUUM) 효과 검증에도 쓴다.
    #   테이블은 서버의 모든 데이터베이스에서 온다 (수집기 쿼리 pg_stat_user_tables): 이름이 같은 테이블이 다른
    #   데이터베이스에도 있을 수 있어 datname 까지 묶는다.
    {"id": "HC-PG-DEADTUP", "title": "dead tuple 비율 최대 테이블", "kind": "promql", "unit": "ratio",
     "expr": 'max((max by (datname, schemaname, relname) (pg_stat_user_tables_n_dead_tup{{{L}}})'
             ' / clamp_min(max by (datname, schemaname, relname) (pg_stat_user_tables_n_live_tup{{{L}}})'
             ' + max by (datname, schemaname, relname) (pg_stat_user_tables_n_dead_tup{{{L}}}), 1))'
             ' and max by (datname, schemaname, relname) (pg_stat_user_tables_n_dead_tup{{{L}}}) > 100000)'
             # 10만 건을 넘는 테이블이 없으면 결과가 비어 '데이터 없음'이 된다 → 0 으로 본다.
             #   테이블 통계 지표 자체가 없을 때(수집 실패)는 그대로 비워 UNKNOWN 이 되게 0*live 로 잇는다.
             ' or on() (0 * max(pg_stat_user_tables_n_live_tup{{{L}}}))',
     "abnormal": (">=", 0.2),
     "subject": ('topk(1, (max by (datname, schemaname, relname) (pg_stat_user_tables_n_dead_tup{{{L}}})'
                 ' / clamp_min(max by (datname, schemaname, relname) (pg_stat_user_tables_n_live_tup{{{L}}})'
                 ' + max by (datname, schemaname, relname) (pg_stat_user_tables_n_dead_tup{{{L}}}), 1))'
                 ' and max by (datname, schemaname, relname) (pg_stat_user_tables_n_dead_tup{{{L}}}) > 100000)',
                 ("datname", "schemaname", "relname"))},
    {"id": "HC-PG-TEMP", "title": "temp 파일 쓰기량", "kind": "promql", "unit": "bytes/s",
     "expr": "max(sum by (pod) (rate(pg_std_io_timing_temp_bytes{{{L}}}[5m])))", "ratio": (5, 1048576)},
    {"id": "HC-PG-AUTOVAC", "title": "autovacuum 워커 포화율", "kind": "promql", "unit": "ratio",
     "expr": "max(pg_std_autovacuum_worker_queue_worker_saturation_ratio{{{L}}})", "abnormal": (">=", 1)},
    {"id": "HC-PG-XID", "title": "vacuum horizon 최대 XID age", "kind": "promql", "unit": "xids",
     "expr": "max(pg_std_vacuum_horizon_max_xid_age{{{L}}})", "abnormal": (">=", 200000000)},
    {"id": "HC-PG-REPL", "title": "reader 복제 지연 최대(CloudWatch)", "unit": "ms",
     **_CW_REPL_C, "abnormal": (">=", 1000)},
    {"id": "HC-PG-TOPSQL", "title": "Top SQL (Performance Insights)", "kind": "tool", "tool": "get_top_sql",
     "args": {"db_identifier": "{W}", "limit": 5, "start_time": "{WS}"}, "parser": "pi"},
    {"id": "HC-PG-LOG", "title": "DB 에러 로그 (CloudWatch Logs)", "kind": "tool", "tool": "get_postgresql_error_log",
     "args": {"cluster_or_instance_id": "{C}", "period_minutes": 60}, "parser": "log"},
]

MYSQL = [
    {"id": "HC-COLLECTOR", "title": "exporter 수집 상태", "kind": "collector", "expr": "mysql_up{{{L}}}"},
    {"id": "HC-MY-CPU", "title": "writer CPU 사용률(CloudWatch)", "unit": "%",
     **_CW_CPU_W, "abnormal": (">=", 80), "ratio": (2.5, 40)},
    {"id": "HC-MY-RUNNING", "title": "Threads_running", "kind": "promql", "unit": "threads",
     "expr": "max(mysql_global_status_threads_running{{{L}}})", "abnormal": (">=", 32), "ratio": (3, 8)},
    {"id": "HC-MY-CONN", "title": "연결 사용률(Threads_connected/max_connections)", "kind": "promql", "unit": "ratio",
     "expr": "max(mysql_global_status_threads_connected{{{L}}}) / max(mysql_global_variables_max_connections{{{L}}})",
     "abnormal": (">=", 0.8), "ratio": (3, 0.3)},
    {"id": "HC-MY-ROWLOCK", "title": "row lock 대기 중 트랜잭션", "kind": "promql", "unit": "waits",
     "expr": "max(mysql_global_status_innodb_row_lock_current_waits{{{L}}})", "abnormal": (">=", 1)},
    {"id": "HC-MY-LOCKCHAIN", "title": "lock 대기 체인 차단 세션 수", "kind": "promql", "unit": "blockers",
     "expr": "max(mysql_rt_lock_wait_edges_distinct_blockers{{{L}}})", "abnormal": (">=", 1)},
    {"id": "HC-MY-MDL", "title": "metadata lock 대기", "kind": "promql", "unit": "pending",
     "expr": "max(mysql_rt_metadata_lock_pending_pending_count{{{L}}})", "abnormal": (">=", 1)},
    {"id": "HC-MY-HLL", "title": "History List Length", "kind": "promql", "unit": "undo",
     "expr": "max(mysql_std_innodb_undo_history_history_length{{{L}}})", "abnormal": (">=", 100000), "ratio": (5, 10000)},
    {"id": "HC-MY-LONG-TRX", "title": "최장 열린 트랜잭션 경과", "kind": "promql", "unit": "s",
     # 수집 쿼리가 GROUP BY 라 열린 트랜잭션이 없으면 시계열이 없다. exporter 가 응답 중일 때만 0 으로 본다
     "expr": "max(mysql_std_open_trx_age_aggregate_max_trx_age_seconds{{{L}}}) or (max(mysql_up{{{L}}}) * 0)",
     "abnormal": (">=", 300)},
    {"id": "HC-MY-TMPDISK", "title": "디스크 임시 테이블 생성률", "kind": "promql", "unit": "/s",
     # 2026-11-13: (5, 1) → (1.8, 0.1). v5 MY06·MY12 에서 디스크 임시테이블이 실제로 늘었는데(0.11/s, 기준 0.06 의 1.9배)
     # 5배·1/s 를 못 넘어 OK 로 남았고, 가설이 임시테이블 쪽을 보지 않았다. 하한 0.1/s 로 잡음 수준 변동은 거른다.
     "expr": "max(rate(mysql_global_status_created_tmp_disk_tables{{{L}}}[5m]))", "ratio": (1.8, 0.1)},
    {"id": "HC-MY-REPL", "title": "reader 복제 지연 최대(CloudWatch)", "unit": "ms",
     **_CW_REPL_C, "abnormal": (">=", 1000)},
    {"id": "HC-MY-TOPSQL", "title": "Top digest (performance_schema)", "kind": "tool", "tool": "get_mysql_top_queries",
     "args": {"db_identifier": "{C}", "limit": 5}, "parser": "info"},
    {"id": "HC-MY-PI", "title": "DB Load (Performance Insights)", "kind": "tool", "tool": "get_top_sql",
     "args": {"db_identifier": "{W}", "limit": 5, "start_time": "{WS}"}, "parser": "pi"},
    {"id": "HC-MY-LOG", "title": "DB 에러 로그 (CloudWatch Logs)", "kind": "tool", "tool": "get_mysql_error_log",
     "args": {"cluster_or_instance_id": "{C}", "period_minutes": 60}, "parser": "log"},
]

SQLSERVER = [
    {"id": "HC-COLLECTOR", "title": "exporter 수집 상태", "kind": "collector", "expr": "mssql_up{{{L}}}"},
    {"id": "HC-SS-CPU", "title": "CPU 사용률(CloudWatch)", "unit": "%",
     "kind": "cloudwatch", "namespace": "AWS/RDS", "metric": "CPUUtilization", "stat": "Average",
     "dims": {"DBInstanceIdentifier": "{C}"}, "abnormal": (">=", 80), "ratio": (2.5, 40)},
    {"id": "HC-SS-BLOCKING", "title": "blocking 체인 최대 깊이", "kind": "promql", "unit": "depth",
     "expr": "max(sqlserver_rt_blocking_chain_max_chain_depth{{{L}}})", "abnormal": (">=", 1)},
    {"id": "HC-SS-LONGREQ", "title": "장시간 실행 요청 수", "kind": "promql", "unit": "requests",
     "expr": "max(sqlserver_rt_long_running_requests_long_running_count{{{L}}})", "abnormal": (">=", 1)},
    {"id": "HC-SS-PLE", "title": "Page Life Expectancy", "kind": "promql", "unit": "s",
     "expr": "max(sqlserver_rt_page_life_expectancy_cntr_value{{{L}}})", "abnormal": ("<", 300)},
    {"id": "HC-SS-GRANTS", "title": "memory grants pending", "kind": "promql", "unit": "grants",
     "expr": "max(sqlserver_rt_memory_grants_pending_cntr_value{{{L}}})", "abnormal": (">=", 1)},
    {"id": "HC-SS-TEMPDB", "title": "tempdb latch 대기 작업", "kind": "promql", "unit": "tasks",
     "expr": "max(sqlserver_rt_tempdb_contention_pagelatch_waiting_tasks{{{L}}})", "abnormal": (">=", 5)},
    {"id": "HC-SS-CONN", "title": "연결 수", "kind": "promql", "unit": "connections",
     "expr": "max(sqlserver_rt_connections_connection_count{{{L}}})", "ratio": (3, 50)},
    {"id": "HC-SS-PI", "title": "DB Load (Performance Insights)", "kind": "tool", "tool": "get_sqlserver_db_load",
     "args": {"dbi_resource_id": "{DBI}"}, "parser": "pi"},
    {"id": "HC-SS-LOG", "title": "에러 로그 (CloudWatch Logs)", "kind": "tool", "tool": "get_sqlserver_error_log",
     "args": {"db_instance_id": "{C}", "period_minutes": 60}, "parser": "log"},
]

VALKEY = [
    {"id": "HC-COLLECTOR", "title": "exporter 수집 상태", "kind": "collector", "expr": 'redis_up{{{L}}}'},
    {"id": "HC-VK-CPU", "title": "Engine CPU 최대(CloudWatch)", "kind": "promql", "unit": "%",
     "expr": 'max(aws_elasticache_engine_cpuutilization_average{{dimension_CacheClusterId=~"{CACHE}"}})',
     "abnormal": (">=", 80), "ratio": (2.5, 30)},
    {"id": "HC-VK-MEM", "title": "메모리 사용률(used/maxmemory)", "kind": "promql", "unit": "ratio",
     "expr": 'max(redis_memory_used_bytes{{{L}}} / redis_memory_max_bytes{{{L}}})',
     "abnormal": (">=", 0.85)},
    {"id": "HC-VK-EVICT", "title": "최근 15분 evicted keys", "kind": "promql", "unit": "keys",
     "expr": 'max(increase(redis_evicted_keys_total{{{L}}}[15m]))', "abnormal": (">=", 1)},
    {"id": "HC-VK-CLIENTS", "title": "연결 클라이언트 수", "kind": "promql", "unit": "clients",
     "expr": 'max(redis_connected_clients{{{L}}})', "ratio": (3, 100)},
    {"id": "HC-VK-BLOCKED", "title": "blocked 클라이언트 수", "kind": "promql", "unit": "clients",
     "expr": 'max(redis_blocked_clients{{{L}}})', "abnormal": (">=", 10)},
    {"id": "HC-VK-REJECT", "title": "최근 15분 거부된 연결", "kind": "promql", "unit": "connections",
     "expr": 'max(increase(redis_rejected_connections_total{{{L}}}[15m]))', "abnormal": (">=", 1)},
    {"id": "HC-VK-SLOWLOG", "title": "slowlog 길이", "kind": "promql", "unit": "entries",
     "expr": 'max(redis_slowlog_length{{{L}}})', "ratio": (3, 10)},
    {"id": "HC-VK-REPL", "title": "복제 지연(CloudWatch)", "kind": "promql", "unit": "s",
     "expr": 'max(aws_elasticache_replication_lag_maximum{{dimension_CacheClusterId=~"{CACHE}"}})', "abnormal": (">=", 5)},
]

# 애플리케이션 서비스 (engine=application, 대상 svc-<service>). CloudWatch Application Signals 1분 지표.
#   치환자 {ENV} = Application Signals 환경(eks:<cluster>/<namespace>), {SVC} = 서비스 이름 (intake 가 채움)
#   Fault 는 정상 요청에도 0 으로 기록된다고 보고 Average = 5xx 비율, Sum = 5xx 건수로 쓴다
#   (같은 계정의 다른 서비스에서 확인한 동작. 샘플 서비스에서는 배포 후 다시 확인한다). 요청 수 = Latency 의 SampleCount.
#   절대 임계 3개(p99, 5xx 비율, 5xx 건수)는 기준선 없이 판정한다. ratio 는 직전 1시간이 깨끗할 때만 믿을 수 있다.
#   임계값은 실측 전 초기값이다. 샘플 서비스로 측정한 뒤(보정) 그 결과로만 바꾼다.
_APP_SIGNALS = {"kind": "cloudwatch", "namespace": "ApplicationSignals",
                "dims": {"Environment": "{ENV}", "Service": "{SVC}"}}

APPLICATION = [
    {"id": "HC-APP-REQUESTS", "title": "요청 수(분당)", "unit": "req/min",
     **_APP_SIGNALS, "metric": "Latency", "stat": "SampleCount", "ratio": (3, 600)},
    {"id": "HC-APP-LATENCY-P99", "title": "응답 시간 p99", "unit": "ms",
     **_APP_SIGNALS, "metric": "Latency", "stat": "p99", "abnormal": (">=", 1000), "ratio": (3, 300)},
    {"id": "HC-APP-LATENCY-AVG", "title": "응답 시간 평균", "unit": "ms",
     **_APP_SIGNALS, "metric": "Latency", "stat": "Average", "ratio": (3, 100)},
    {"id": "HC-APP-FAULT-RATE", "title": "5xx 장애 비율", "unit": "ratio",
     **_APP_SIGNALS, "metric": "Fault", "stat": "Average", "abnormal": (">=", 0.05)},
    {"id": "HC-APP-FAULT", "title": "5xx 장애 수(분당)", "unit": "count",
     **_APP_SIGNALS, "metric": "Fault", "stat": "Sum", "abnormal": (">=", 5), "ratio": (3, 3)},
    {"id": "HC-APP-ERROR", "title": "4xx 오류 수(분당)", "unit": "count",
     **_APP_SIGNALS, "metric": "Error", "stat": "Sum", "ratio": (3, 20)},
]

CHECKS = {"postgresql": PG, "mysql": MYSQL, "sqlserver": SQLSERVER, "valkey": VALKEY, "application": APPLICATION}


_ERROR_LOG_TOOLS = ("get_postgresql_error_log", "get_mysql_error_log")
_AURORA_REPL_CHECKS = ("HC-PG-REPL", "HC-MY-REPL")
# 클러스터가 아닌 RDS 인스턴스의 읽기 복제본: Aurora 전용 지표(AuroraReplicaLagMaximum) 대신 인스턴스의 ReplicaLag(초).
#   비동기 복제라 몇 초의 지연은 흔하다 → 30초 이상을 이상으로 본다 (실측으로 정한 값이 아니다).
_CW_REPLICA_LAG = {"kind": "cloudwatch", "namespace": "AWS/RDS", "metric": "ReplicaLag", "stat": "Maximum",
                   "dims": {"DBInstanceIdentifier": "{W}"}, "unit": "s", "abnormal": (">=", 30),
                   "title": "원본 대비 복제 지연(CloudWatch)"}


def for_target(engine: str, kind: str | None = None, role: str | None = None) -> list[dict]:
    """대상에 맞춘 점검 목록. Aurora 클러스터 · SQL Server · Valkey · 애플리케이션은 CHECKS 그대로다.

    클러스터가 아닌 RDS 인스턴스(MySQL · PostgreSQL)는 두 가지가 다르다.
      - 복제 지연: reader 가 없으므로 Aurora 지표를 보지 않는다. 읽기 복제본일 때만 ReplicaLag 를 본다 (점검 ID 는 따로 둔다:
        등급별 임계값 덮어쓰기는 밀리초 단위의 Aurora 점검용이다).
      - 에러 로그: 인스턴스 로그 그룹(/aws/rds/instance/<id>/…)을 본다.
    """
    checks = CHECKS.get(engine, [])
    if kind != "rds_instance" or engine not in ("postgresql", "mysql"):
        return checks
    out = []
    for check in checks:
        if check["id"] in _AURORA_REPL_CHECKS:
            if role == "replica":
                out.append({"id": check["id"].replace("-REPL", "-RLAG"), **_CW_REPLICA_LAG})
            continue
        if check.get("tool") in _ERROR_LOG_TOOLS:
            check = {**check, "args": {**check["args"], "is_cluster": False}}
        out.append(check)
    return out
