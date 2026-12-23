"""
PostgreSQL Diagnostic Tools (읽기 전용) — Aurora PostgreSQL / RDS PostgreSQL 공용

Aurora PostgreSQL 및 RDS PostgreSQL 모두 지원합니다.
모든 연결은 readonly_secret_arn을 사용하며, read-only 트랜잭션으로 실행됩니다.

지원 대상:
- Aurora PostgreSQL, RDS PostgreSQL, EC2 자체 설치형 PostgreSQL

보안:
- conn.set_session(readonly=True) 강제
- SELECT 및 시스템 카탈로그 조회만 허용
- EXPLAIN ANALYZE는 실제 실행이므로 별도 승인 필요
"""

import datetime
import decimal
import os
import json
import re
import time
from typing import Literal

import boto3
import psycopg2
import psycopg2.extras
import yaml
from strands import tool

from security.sql_validator import check_sql_injection, validate_identifier, validate_single_read_query
from security.action_guard import GuardError, bind_target, require_approval, resolve_credential, verify_connected_host


# ─────────────────────────────────────────────────────────────────────────────
# SQL 조립 헬퍼 — 값 바인딩(%s)으로 넣을 수 없는 자리만 여기서 채운다
# ─────────────────────────────────────────────────────────────────────────────
# 빈 문자열 기본값(승인 토큰 등). 비밀값이 아니라 "값 없음" 표시다.
_EMPTY = ""

# SET 으로 바꾸는 세션 타임아웃은 이 두 이름만 허용한다.
_PG_TIMEOUT_SETTINGS = frozenset({"statement_timeout", "lock_timeout"})

# EXPLAIN 옵션은 호출자 입력이 아니라 이 고정 목록에서만 고른다.
_EXPLAIN_OPTIONS = {
    "plan": "(FORMAT JSON, COSTS, VERBOSE, BUFFERS)",
    "analyze": "(ANALYZE, FORMAT JSON, COSTS, VERBOSE, BUFFERS, TIMING)",
}


def _fill_sql_template(template: str, **fragments) -> str:
    """고정 SQL 템플릿의 {name} 자리를 내부에서 정한 조각으로 채운다.

    조각은 int(bool 제외) 이거나 코드 안 허용목록/상수에서 고른 str 이어야 한다.
    호출자 입력 값은 여기로 넣지 않고 드라이버 파라미터(%s)로 바인딩한다.
    중괄호 이스케이프 규칙은 f-string 과 같다({{ }}).
    """
    for name, value in fragments.items():
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError("SQL fragment {!r} must be an int or an allowlisted str".format(name))
    return template.format(**fragments)


def _pg_timeout_sql(setting: str, milliseconds) -> str:
    """'SET <statement_timeout|lock_timeout> = <정수 ms>' 문장. 값은 int() 로 정수화한다."""
    if setting not in _PG_TIMEOUT_SETTINGS:
        raise ValueError("unsupported timeout setting: {!r}".format(setting))
    return "SET {} = {}".format(setting, int(milliseconds))


def _explain_statement(mode: str, read_query: str) -> str:
    """검증된 단일 읽기 전용 SELECT/WITH 앞에 고정 EXPLAIN 옵션을 붙인다.

    호출자는 이미 validate_single_read_query 를 통과시켰다. 여기서 한 번 더 확인해
    검증 없이 EXPLAIN 문장이 만들어지는 경로가 생기지 않게 한다.
    """
    options = _EXPLAIN_OPTIONS[mode]
    if not validate_single_read_query(read_query)["safe"]:
        raise ValueError("EXPLAIN target must be a single read-only SELECT/WITH query")
    return "EXPLAIN " + options + " " + read_query


def _get_db_connection(credential_type: str = "readonly") -> psycopg2.extensions.connection:
    """
    DB 연결을 생성합니다.

    Args:
        credential_type: "readonly" 또는 "action"

    Returns:
        psycopg2 connection (readonly 모드)
    """
    # 설정 파일 로드
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "db_config.yaml"), "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    # AUDIT A02: 사건 대상 DB에 결속된 credential (targets 매핑, fallback 없음)
    _cred = resolve_credential("postgresql", credential_type)
    secret_arn = _cred["secret_arn"]

    # Secrets Manager에서 자격증명 조회
    sm_client = boto3.client("secretsmanager")
    secret_value = sm_client.get_secret_value(SecretId=secret_arn)
    secret = json.loads(secret_value["SecretString"])

    # DB 연결 생성
    verify_connected_host(_cred, secret.get("host", ""))

    conn = psycopg2.connect(
        host=secret["host"],
        port=secret.get("port", 5432),
        dbname=secret.get("dbname", "postgres"),
        user=secret["username"],
        password=secret["password"],
        connect_timeout=10,
        options="-c statement_timeout=30000",  # 30초 쿼리 타임아웃
    )

    # 읽기 전용 모드 강제 (diagnostic tools)
    if credential_type == "readonly":
        conn.set_session(readonly=True, autocommit=True)
    else:
        conn.set_session(autocommit=True)

    return conn


@tool
def get_pg_stat_statements(
    sort_by: Literal["total_exec_time", "calls", "mean_exec_time", "rows"] = "total_exec_time",
    limit: int = 10,
) -> dict:
    """
    pg_stat_statements에서 SQL 통계를 조회합니다.

    Evidence Chain의 'Top SQL' 단계에서 CloudWatch PI와 함께 사용합니다.
    로컬 DB 레벨에서 정확한 실행 통계를 제공합니다.

    Args:
        sort_by: 정렬 기준
            - "total_exec_time": 총 실행 시간 (기본값)
            - "calls": 호출 횟수
            - "mean_exec_time": 평균 실행 시간
            - "rows": 반환 행 수
        limit: 반환할 SQL 수 (최대 20)

    Returns:
        pg_stat_statements 결과 목록
    """
    allowed_sort = {
        "total_exec_time": "total_exec_time DESC",
        "calls": "calls DESC",
        "mean_exec_time": "mean_exec_time DESC",
        "rows": "rows DESC",
    }

    order_clause = allowed_sort[sort_by]
    safe_limit = min(max(1, limit), 20)

    query = _fill_sql_template("""
        SELECT
            queryid,
            LEFT(query, 200) AS query_text,
            calls,
            round(total_exec_time::numeric, 2) AS total_exec_time_ms,
            round(mean_exec_time::numeric, 2) AS mean_exec_time_ms,
            round(min_exec_time::numeric, 2) AS min_exec_time_ms,
            round(max_exec_time::numeric, 2) AS max_exec_time_ms,
            rows,
            shared_blks_hit,
            shared_blks_read,
            CASE WHEN shared_blks_hit + shared_blks_read > 0
                 THEN round(shared_blks_hit * 100.0 / (shared_blks_hit + shared_blks_read), 1)
                 ELSE 0 END AS cache_hit_pct
        FROM pg_stat_statements pss
        WHERE userid NOT IN (
            -- OID 하드코딩(10) 대신 역할 이름으로 시스템 계정 제외
            SELECT oid FROM pg_roles WHERE rolname IN ('rdsadmin', 'rds_superuser')
        )
        ORDER BY {order_clause}
        LIMIT %s
    """, order_clause=order_clause)

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor() as _ext_cur:
            _ext_cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")
            if _ext_cur.fetchone() is None:
                conn.close()
                return {
                    "error": "pg_stat_statements extension is not installed",
                    "hint": "CREATE EXTENSION pg_stat_statements; then add to shared_preload_libraries and restart",
                    "rows": [],
                }
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query, (safe_limit,))
            rows = cur.fetchall()
    finally:
        conn.close()

    return {
        "sort_by": sort_by,
        "count": len(rows),
        "statements": [dict(row) for row in rows],
    }


@tool
def get_pg_stat_activity() -> dict:
    """
    현재 실행 중인 쿼리와 세션 상태를 조회합니다.

    Evidence Chain에서 현재 활성 워크로드를 파악하는 데 사용합니다.
    특히 Lock 문제나 Long-running query 탐지에 유용합니다.

    Returns:
        활성 세션 목록:
        {
            "total_connections": 45,
            "active_queries": 12,
            "idle_in_transaction": 3,
            "sessions": [...]
        }
    """
    query = """
        SELECT
            pid,
            usename,
            datname,
            state,
            wait_event_type,
            wait_event,
            LEFT(query, 300) AS query_text,
            query_start,
            EXTRACT(EPOCH FROM (now() - query_start))::int AS running_seconds,
            xact_start,
            EXTRACT(EPOCH FROM (now() - xact_start))::int AS xact_seconds,
            backend_type
        FROM pg_stat_activity
        WHERE pid != pg_backend_pid()
          AND backend_type = 'client backend'
        ORDER BY
            CASE state
                WHEN 'active' THEN 1
                WHEN 'idle in transaction' THEN 2
                ELSE 3
            END,
            query_start ASC NULLS LAST
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query)
            rows = cur.fetchall()
    finally:
        conn.close()

    # 상태별 집계
    state_counts = {}
    for row in rows:
        state = row.get("state", "unknown")
        state_counts[state] = state_counts.get(state, 0) + 1

    return {
        "total_connections": len(rows),
        "state_summary": state_counts,
        "active_queries": state_counts.get("active", 0),
        "idle_in_transaction": state_counts.get("idle in transaction", 0),
        "sessions": [dict(row) for row in rows],
    }


@tool
def get_locks() -> dict:
    """
    현재 Lock 현황과 Blocking Chain을 조회합니다.

    Lock contention이 의심될 때 사용합니다.
    Blocking session과 Waiting session의 관계를 식별합니다.

    Returns:
        Lock 정보:
        {
            "blocking_chains": [...],
            "total_locks": 150,
            "waiting_locks": 5
        }
    """
    # Blocking chain 조회
    # R7-DIAG-004: self-join 은 lock 속성이 같은 비-blocker 세션까지 연결한다.
    #   pg_blocking_pids() 로 실제 blocker 만 조회한다(granted 여부·lock 호환성 커널 판정).
    blocking_query = """
        SELECT
            blocked.pid AS blocked_pid,
            blocked.usename AS blocked_user,
            LEFT(blocked.query, 200) AS blocked_query,
            EXTRACT(EPOCH FROM (now() - blocked.query_start))::int AS blocked_seconds,
            blocker.pid AS blocking_pid,
            blocker.usename AS blocking_user,
            LEFT(blocker.query, 200) AS blocking_query,
            blocker.state AS blocking_state,
            EXTRACT(EPOCH FROM (now() - blocker.query_start))::int AS blocking_seconds
        FROM pg_stat_activity blocked
        JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS bp(pid) ON true
        JOIN pg_stat_activity blocker ON blocker.pid = bp.pid
        WHERE cardinality(pg_blocking_pids(blocked.pid)) > 0
        ORDER BY blocked_seconds DESC
    """

    # Lock 통계
    stats_query = """
        SELECT
            locktype,
            mode,
            granted,
            count(*) AS cnt
        FROM pg_locks
        GROUP BY locktype, mode, granted
        ORDER BY cnt DESC
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(blocking_query)
            blocking_chains = [dict(row) for row in cur.fetchall()]

            cur.execute(stats_query)
            lock_stats = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    total_locks = sum(s["cnt"] for s in lock_stats)
    waiting_locks = sum(s["cnt"] for s in lock_stats if not s["granted"])

    return {
        "total_locks": total_locks,
        "waiting_locks": waiting_locks,
        "blocking_chains": blocking_chains,
        "lock_statistics": lock_stats,
    }


@tool
def get_table_bloat(min_bloat_pct: int = 20) -> dict:
    """
    테이블 bloat(팽창) 분석을 수행합니다.

    Dead tuple 비율이 높은 테이블을 식별합니다.
    VACUUM이 필요한 테이블을 판단하는 데 사용합니다.

    Args:
        min_bloat_pct: 최소 bloat 비율 필터 (기본 20%)

    Returns:
        Bloat이 높은 테이블 목록
    """
    # (Dead code removed — duplicate query definition)
    query = """
        SELECT * FROM (
            SELECT
                schemaname,
                relname AS table_name,
                n_live_tup,
                n_dead_tup,
                -- [FullScan3x B4-S18] 전행 dead(n_live_tup=0, n_dead_tup>0) 테이블이 dead_pct=0 으로 계산돼
                --   필터에서 탈락하던 문제. 분모(live+dead)>0 기준으로 교정(전행 dead → 100%).
                CASE WHEN (n_live_tup + n_dead_tup) > 0
                     THEN round(n_dead_tup * 100.0 / (n_live_tup + n_dead_tup), 1)
                     ELSE 0 END AS dead_pct,
                last_vacuum,
                last_autovacuum,
                last_analyze,
                last_autoanalyze,
                pg_size_pretty(pg_total_relation_size(
                    quote_ident(schemaname) || '.' || quote_ident(relname)
                )) AS total_size
            FROM pg_stat_user_tables
            WHERE n_live_tup + n_dead_tup > 1000
        ) t
        WHERE dead_pct >= %s
        ORDER BY dead_pct DESC
        LIMIT 20
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query, (min_bloat_pct,))
            rows = cur.fetchall()
    finally:
        conn.close()

    return {
        "min_bloat_pct_filter": min_bloat_pct,
        "tables_found": len(rows),
        "tables": [dict(row) for row in rows],
    }


@tool
def get_index_bloat(min_bloat_pct: int = 30) -> dict:
    """
    인덱스 bloat 분석을 수행합니다.

    비효율적으로 팽창한 인덱스를 식별합니다.
    REINDEX가 필요한 인덱스를 판단하는 데 사용합니다.

    Args:
        min_bloat_pct: 최소 bloat 비율 필터 (기본 30%)

    Returns:
        Bloat이 높은 인덱스 목록
    """
    # pgstattuple 확장이 있으면 실제 bloat 비율로 min_bloat_pct 필터링,
    # 없으면 크기(>1MB) 기준 추정으로 폴백한다. (min_bloat_pct를 실제 사용)
    query_pgstattuple = """
        SELECT
            n.nspname AS schemaname,
            c.relname AS index_name,
            pg_size_pretty(pg_relation_size(c.oid)) AS index_size,
            pg_relation_size(c.oid) AS index_size_bytes,
            round((100 - (s.avg_leaf_density))::numeric, 1) AS bloat_pct
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN LATERAL pgstatindex(c.oid) s ON true
        -- [FullScan3x B4-S12] pgstatindex 는 btree 전용. relam/스키마 제한이 없으면 GIN/GiST/BRIN/hash 가
        --   하나라도 걸릴 때 LATERAL 로 결과 집합 전체가 실패하고 size_estimate 로 조용히 폴백(실측 사실상 사멸).
        WHERE c.relkind = 'i'
          AND c.relam = (SELECT oid FROM pg_am WHERE amname = 'btree')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
          AND pg_relation_size(c.oid) > 1048576  -- > 1MB
          AND (100 - s.avg_leaf_density) >= %s
        ORDER BY bloat_pct DESC
        LIMIT 20
    """

    query_estimate = """
        SELECT
            schemaname,
            relname AS tablename,  -- R7-DIAG-001: pg_stat_user_indexes 에는 tablename 이 없고 relname 사용
            indexrelname AS index_name,
            pg_size_pretty(pg_relation_size(indexrelid)) AS index_size,
            pg_relation_size(indexrelid) AS index_size_bytes,
            idx_scan,
            idx_tup_read,
            idx_tup_fetch
        FROM pg_stat_user_indexes
        WHERE pg_relation_size(indexrelid) > 1048576  -- > 1MB
        ORDER BY pg_relation_size(indexrelid) DESC
        LIMIT 20
    """

    conn = _get_db_connection("readonly")
    used_method = "pgstatindex"
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            try:
                cur.execute(query_pgstattuple, (min_bloat_pct,))
                rows = cur.fetchall()
            except psycopg2.Error:
                # pgstattuple 확장이 없으면 크기 기준 추정으로 폴백
                conn.rollback()
                used_method = "size_estimate"
                cur.execute(query_estimate)
                rows = cur.fetchall()
    finally:
        conn.close()

    return {
        "note": (
            f"Index bloat via pgstatindex (min_bloat_pct={min_bloat_pct}% filter applied)"
            if used_method == "pgstatindex"
            else "pgstattuple/pgstatindex unavailable — fell back to size-based estimate "
                 f"(min_bloat_pct={min_bloat_pct} NOT applied; install pgstattuple for accurate bloat)"
        ),
        "method": used_method,
        "min_bloat_pct": min_bloat_pct,
        "indexes_found": len(rows),
        "indexes": [dict(row) for row in rows],
    }


@tool
def get_unused_indexes(min_age_days: int = 30) -> dict:
    """
    사용되지 않는 인덱스를 식별합니다.

    idx_scan이 0이고 일정 기간 이상 된 인덱스를 찾습니다.
    불필요한 인덱스는 쓰기 성능과 VACUUM 성능을 저하시킵니다.

    Args:
        min_age_days: 최소 경과 일수 (기본 30일)

    Returns:
        미사용 인덱스 목록
    """
    query = """
        SELECT
            s.schemaname,
            s.relname AS tablename,  -- FullScan3x B4-S01: pg_stat_user_indexes 에는 tablename 이 없고 relname 사용(get_index_bloat 와 동일 교정)
            s.indexrelname AS index_name,
            s.idx_scan,
            s.idx_tup_read,
            pg_size_pretty(pg_relation_size(s.indexrelid)) AS index_size,
            pg_relation_size(s.indexrelid) AS index_size_bytes,
            i.indisprimary AS is_primary,
            i.indisunique AS is_unique,
            i.indisreplident AS is_replica_identity
        FROM pg_stat_user_indexes s
        JOIN pg_index i ON i.indexrelid = s.indexrelid
        WHERE s.idx_scan = 0
          AND pg_relation_size(s.indexrelid) > 65536  -- > 64KB (의미 있는 크기)
        ORDER BY pg_relation_size(s.indexrelid) DESC
        LIMIT 30
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query)
            rows = cur.fetchall()

            # pg_stat_reset 이후 경과일 확인
            # R7-DIAG-002: RealDictCursor 결과는 dict → 명시적 alias 로 조회 후 키로 접근
            cur.execute("SELECT pg_stat_get_db_stat_reset_time(oid) AS reset_time FROM pg_database WHERE datname = current_database()")
            reset_time = cur.fetchone()
    finally:
        conn.close()

    # PK·UNIQUE(독립 UNIQUE 포함)·REPLICA IDENTITY 인덱스는 idx_scan=0 이어도 삭제 후보가 아니다.
    # 제약·복제 식별을 깨므로 보호 표시를 하고 낭비 크기(total_wasted_size)에서 뺀다.
    indexes = [dict(row) for row in rows]
    protected_bytes = wasted_bytes = 0
    for r in indexes:
        reasons = [name for flag, name in (("is_primary", "primary_key"), ("is_unique", "unique"),
                                           ("is_replica_identity", "replica_identity")) if r.get(flag)]
        r["protected"] = bool(reasons)
        r["protection_reasons"] = reasons
        r["drop_candidate"] = not reasons
        size = r.get("index_size_bytes") or 0
        if reasons:
            protected_bytes += size
        else:
            wasted_bytes += size

    return {
        "note": f"Indexes with zero scans since last stats reset",
        "stats_reset_time": str(reset_time["reset_time"]) if reset_time and reset_time.get("reset_time") else "unknown",
        "unused_indexes_found": len(rows),
        "total_wasted_size": f"{wasted_bytes / (1024*1024):.1f} MB",  # 보호 인덱스 제외
        "protected_indexes_found": sum(1 for r in indexes if r["protected"]),
        "protected_size": f"{protected_bytes / (1024*1024):.1f} MB",
        "indexes": indexes,
    }


@tool
def get_relation_statistics(table_name: str) -> dict:
    """
    특정 테이블의 상세 통계를 조회합니다.

    n_live_tup, n_dead_tup, last_vacuum, last_analyze 등
    테이블 수준의 상세 상태를 확인합니다.

    Args:
        table_name: 테이블명 (schema.table 또는 table만 가능)

    Returns:
        테이블 통계 딕셔너리
    """
    # schema.table 분리
    parts = table_name.split(".")
    if len(parts) == 2:
        schema = parts[0]
        table = parts[1]
    else:
        schema = "public"
        table = parts[0]

    # Identifier 검증
    validate_identifier(schema)
    validate_identifier(table)

    query = """
        SELECT
            schemaname,
            relname,
            n_live_tup,
            n_dead_tup,
            n_tup_ins,
            n_tup_upd,
            n_tup_del,
            n_tup_hot_upd,
            n_mod_since_analyze,
            last_vacuum,
            last_autovacuum,
            last_analyze,
            last_autoanalyze,
            vacuum_count,
            autovacuum_count,
            analyze_count,
            autoanalyze_count,
            seq_scan,
            seq_tup_read,
            idx_scan,
            idx_tup_fetch,
            pg_size_pretty(pg_total_relation_size(
                quote_ident(schemaname) || '.' || quote_ident(relname)
            )) AS total_size,
            pg_size_pretty(pg_relation_size(
                quote_ident(schemaname) || '.' || quote_ident(relname)
            )) AS table_size,
            pg_size_pretty(pg_indexes_size(
                (quote_ident(schemaname) || '.' || quote_ident(relname))::regclass
            )) AS indexes_size
        FROM pg_stat_user_tables
        WHERE schemaname = %s AND relname = %s
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query, (schema, table))
            row = cur.fetchone()
    finally:
        conn.close()

    if not row:
        return {"error": f"Table {schema}.{table} not found in pg_stat_user_tables"}

    result = dict(row)

    # Bloat 비율 계산
    live = result.get("n_live_tup", 0)
    dead = result.get("n_dead_tup", 0)
    if live + dead > 0:
        result["dead_tuple_pct"] = round(dead * 100.0 / (live + dead), 1)
    else:
        result["dead_tuple_pct"] = 0.0

    # Seq scan 비율
    seq = result.get("seq_scan", 0)
    idx = result.get("idx_scan", 0)
    if seq + idx > 0:
        result["seq_scan_pct"] = round(seq * 100.0 / (seq + idx), 1)
    else:
        result["seq_scan_pct"] = 0.0

    return result


@tool
def get_autovacuum_status() -> dict:
    """
    Autovacuum 워커 상태와 백로그를 조회합니다.

    현재 실행 중인 autovacuum 워커와 대기 중인 테이블을 확인합니다.
    Autovacuum이 테이블을 따라잡지 못하는 상황을 탐지합니다.

    Returns:
        Autovacuum 상태 정보
    """
    # 현재 autovacuum 워커
    workers_query = """
        SELECT
            pid,
            datname,
            LEFT(query, 200) AS query_text,
            query_start,
            EXTRACT(EPOCH FROM (now() - query_start))::int AS running_seconds,
            wait_event_type,
            wait_event
        FROM pg_stat_activity
        WHERE backend_type = 'autovacuum worker'
        ORDER BY query_start
    """

    # Autovacuum 설정
    settings_query = """
        SELECT name, setting, unit
        FROM pg_settings
        WHERE name LIKE 'autovacuum%'
        ORDER BY name
    """

    # Vacuum이 필요한 테이블 (threshold 초과)
    backlog_query = """
        SELECT
            schemaname,
            relname,
            n_dead_tup,
            n_live_tup,
            last_autovacuum,
            EXTRACT(EPOCH FROM (now() - last_autovacuum))::int AS seconds_since_last_av
        FROM pg_stat_user_tables
        WHERE n_dead_tup > 0
        ORDER BY n_dead_tup DESC
        LIMIT 20
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(workers_query)
            workers = [dict(row) for row in cur.fetchall()]

            cur.execute(settings_query)
            settings = {row["name"]: row["setting"] for row in cur.fetchall()}

            cur.execute(backlog_query)
            backlog = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    return {
        "active_workers": len(workers),
        "max_workers": int(settings.get("autovacuum_max_workers", 3)),
        "workers": workers,
        "settings": settings,
        "backlog_tables": len(backlog),
        "backlog": backlog,
    }


@tool
def get_replication_status() -> dict:
    """
    Replication 상태 (Replica lag 등)를 조회합니다.

    Writer → Reader 간 복제 지연을 확인합니다.
    Aurora에서는 storage-level 복제이므로 lag이 매우 작아야 합니다.

    Returns:
        Replication 상태 정보
    """
    query = """
        SELECT
            pid,
            usename,
            application_name,
            client_addr,
            state,
            sent_lsn,
            write_lsn,
            flush_lsn,
            replay_lsn,
            pg_wal_lsn_diff(sent_lsn, replay_lsn) AS replay_lag_bytes,
            write_lag,
            flush_lag,
            replay_lag
        FROM pg_stat_replication
        ORDER BY application_name
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query)
            replicas = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    return {
        "replica_count": len(replicas),
        "replicas": replicas,
    }


@tool
def get_transaction_id_age() -> dict:
    """
    Transaction ID 나이를 확인합니다 (Wraparound 위험도).

    PostgreSQL의 XID는 32비트이므로 약 21억 트랜잭션 후 wraparound 발생.
    age가 높으면 긴급 VACUUM FREEZE가 필요합니다.

    Returns:
        XID age 정보 (위험도 포함)
    """
    query = """
        SELECT
            datname,
            age(datfrozenxid) AS xid_age,
            round(age(datfrozenxid) * 100.0 / 2147483647, 2) AS pct_to_wraparound
        FROM pg_database
        WHERE datname NOT IN ('template0', 'template1', 'rdsadmin')
        ORDER BY age(datfrozenxid) DESC
    """

    table_query = """
        SELECT
            st.schemaname,
            st.relname,
            age(c.relfrozenxid) AS xid_age,  -- R7-DIAG-003: relname/relfrozenxid 를 alias 로 명확히 한정
            round(age(c.relfrozenxid) * 100.0 / 2147483647, 2) AS pct_to_wraparound,
            pg_size_pretty(pg_total_relation_size(
                quote_ident(st.schemaname) || '.' || quote_ident(st.relname)
            )) AS total_size
        FROM pg_stat_user_tables st
        JOIN pg_class c ON c.oid = st.relid
        ORDER BY age(c.relfrozenxid) DESC
        LIMIT 10
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query)
            databases = [dict(row) for row in cur.fetchall()]

            cur.execute(table_query)
            tables = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    # 위험도 판단
    max_pct = max((d.get("pct_to_wraparound", 0) for d in databases), default=0)
    if max_pct >= 75:
        risk_level = "CRITICAL"
    elif max_pct >= 50:
        risk_level = "HIGH"
    elif max_pct >= 25:
        risk_level = "MEDIUM"
    else:
        risk_level = "LOW"

    return {
        "risk_level": risk_level,
        "max_pct_to_wraparound": float(max_pct),
        "databases": databases,
        "top_tables_by_age": tables,
        "note": "CRITICAL if >75%, aggressive VACUUM FREEZE needed",
    }


@tool
def get_wal_status() -> dict:
    """
    WAL (Write-Ahead Log) 상태를 조회합니다.

    WAL 생성률, 보존량, 디스크 사용량을 확인합니다.
    WAL 관련 wait event가 높을 때 참고합니다.

    Returns:
        WAL 상태 정보
    """
    # 기본 WAL 정보 (Aurora/RDS/EC2 모두 호환)
    base_query = """
        SELECT
            pg_current_wal_lsn() AS current_lsn,
            pg_walfile_name(pg_current_wal_lsn()) AS current_wal_file,
            pg_size_pretty(pg_wal_lsn_diff(
                pg_current_wal_lsn(),
                '0/0'::pg_lsn
            )) AS total_wal_generated
    """

    # pg_ls_waldir()는 Aurora PostgreSQL에서 지원되지 않음
    # 표준 PostgreSQL/RDS에서만 WAL 파일 수/크기 조회 가능
    waldir_query = """
        SELECT
            count(*) AS wal_files_count,
            sum(size) AS wal_total_bytes
        FROM pg_ls_waldir()
    """

    settings_query = """
        SELECT name, setting, unit
        FROM pg_settings
        WHERE name IN ('wal_level', 'max_wal_size', 'min_wal_size',
                       'checkpoint_completion_target', 'checkpoint_timeout')
        ORDER BY name
    """

    conn = _get_db_connection("readonly")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(base_query)
            wal_info = dict(cur.fetchone())

            # pg_ls_waldir() — Aurora에서는 실패하므로 fallback 처리
            try:
                cur.execute(waldir_query)
                waldir_row = cur.fetchone()
                wal_info["wal_files_count"] = waldir_row["wal_files_count"]
                wal_info["wal_total_bytes"] = waldir_row["wal_total_bytes"]
            except Exception:
                # Aurora PostgreSQL — WAL 파일에 직접 접근 불가
                wal_info["wal_files_count"] = None
                wal_info["wal_total_bytes"] = None

            cur.execute(settings_query)
            settings = {row["name"]: f"{row['setting']} {row['unit'] or ''}" for row in cur.fetchall()}
    finally:
        conn.close()

    # WAL 총 크기를 사람이 읽기 쉬운 형태로
    wal_bytes = wal_info.get("wal_total_bytes") or 0
    wal_info["wal_total_size_mb"] = round(wal_bytes / (1024 * 1024), 1)

    return {
        "wal_info": wal_info,
        "settings": settings,
    }



# ─────────────────────────────────────────────────────────────────────────────
# PG-HLL-01(2026-10-16): VACUUM horizon 보유 후보 세션 상세 (on-demand, read-only)
#
# 메트릭(pg_std_vacuum_horizon / pg_std_vacuum_horizon_session_cohort)은 source·cohort
# 집계만 가지므로 "어느 세션이 정리 범위를 붙잡는가"를 확정할 수 없다. 이 도구는 사건
# 발생 시 1회성으로 제한된 수의 세션과 비세션 보유자를 읽어 증거 JSON을 만든다.
# 원칙:
#   - 읽기 전용. KILL/cancel/VACUUM/설정 변경/슬롯 삭제를 하지 않는다.
#   - SQL 리터럴은 마스킹하고 원문은 반환하지 않는다(길이 제한은 마스킹이 아니다).
#   - 상한(20)에 걸리면 TRUNCATED 로 표기하고 유일 원인을 단정하지 않는다.
#   - 권한/미지원/미관측을 0 또는 "보유자 없음"으로 치환하지 않는다.
# ─────────────────────────────────────────────────────────────────────────────

_PG_HORIZON_SESSION_LIMIT = 20          # PID 후보 상한 (설계 제한값, 부하 측정값 아님)
_PG_HORIZON_SQL_CHARS = 512             # 표시 SQL 최대 길이
_PG_HORIZON_TIMEOUT_MS = 2000           # DB statement timeout 초기 목표

_SQL_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")
_SQL_DOLLAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$.*?\$\1?\$", re.DOTALL)
_SQL_IDENT_RE = re.compile(r'"(?:[^"]|"")*"')
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
# 잔여 dollar 구분자 탐지: $tag$ 형태가 남아 있으면 인용이 끝나지 않았다는 뜻.
_SQL_DOLLAR_LEFTOVER_RE = re.compile(r"\$[A-Za-z0-9_]*\$")
_SQL_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


def _mask_sql_literals(sql, max_chars=_PG_HORIZON_SQL_CHARS):
    """
    SQL 문자열/숫자 리터럴을 마스킹한다 (민감정보 유출 방지).

    None 은 None 으로 유지한다 — 빈 문자열로 치환하면 "SQL 을 실행하지 않았다"는
    잘못된 인상을 준다(idle 또는 미관측과 구분할 수 없게 된다).
    """
    if sql is None:
        return None
    # fail-closed: 마스킹이 실패하면 원문을 절대 반환하지 않는다.
    try:
        # 순서: 블록주석 → 줄주석 → dollar-quoted → 문자열 → 인용 식별자 → 숫자.
        # 치환 토큰에는 원래 구분자(/* */, $, 따옴표)를 남기지 않는다 —
        # 그래야 뒤의 '잔여 구분자' 검사가 끝나지 않은 구문만 정확히 걸러낸다.
        masked = _SQL_BLOCK_COMMENT_RE.sub(" ?block_comment? ", str(sql))
        masked = _SQL_LINE_COMMENT_RE.sub(" ?line_comment?", masked)
        masked = _SQL_DOLLAR_RE.sub(" ?dollar_quoted? ", masked)
        masked = _SQL_LITERAL_RE.sub("?", masked)
        masked = _SQL_IDENT_RE.sub("?", masked)
        # fail-closed 1: 끝나지 않은/비표준 dollar 구분자가 남아 있으면 통째로 가린다.
        #   정상 파라미터 placeholder($1, $2)는 쌍을 이루지 않아 걸리지 않는다.
        if _SQL_DOLLAR_LEFTOVER_RE.search(masked):
            return "REDACTED: unbalanced_dollar_quote"
        masked = _SQL_NUMBER_RE.sub("?", masked)
    except Exception:  # noqa: BLE001
        return "REDACTED: masking_failed"
    # fail-closed 2: 따옴표나 주석 구분자가 남아 있으면(인용 불균형, 잘린 문장) 가린다.
    if "'" in masked or '"' in masked or "/*" in masked or "*/" in masked:
        return "REDACTED: unbalanced_literal"
    if len(masked) > max_chars:
        masked = masked[:max_chars]
    return masked


def _jsonable(value):
    """datetime/Decimal 등을 JSON 안전 값으로 변환 (증거 JSON 용)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime.datetime) or isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return str(value)


class _SkipCollection(Exception):
    """내부 전용: DB 연결 실패 시 수집 본문을 건너뛰기 위한 신호."""


_NATIVE_ENUM_RE = re.compile(r"^[A-Za-z][A-Za-z _/-]{0,63}$")


def _native_row_projection(row):
    """
    네이티브 진단 1행을 '타입이 확인된 필드'만 남기고 투영한다.

    정규식 마스킹은 인용되지 않은 자유 텍스트 속 비밀값을 제거한다고 보장할 수 없다.
    또한 이 함수의 결과 스키마는 아직 실 DB 에서 확인되지 않았다. 따라서
    숫자/불리언/NULL 과 열거형으로 보이는 blocker_type 만 통과시키고,
    자유 텍스트(SQL, suggested_action 본문 등)는 값 없이 키 이름만 보고한다.
    """
    typed, omitted = {}, []
    for key, value in dict(row).items():
        name = str(key)
        if value is None or isinstance(value, bool) or isinstance(value, (int, float)):
            typed[name] = value
        elif isinstance(value, decimal.Decimal):
            typed[name] = float(value)
        elif name == "blocker_type" and isinstance(value, str) and _NATIVE_ENUM_RE.match(value):
            typed[name] = value
        else:
            omitted.append(name)
    projection = {
        "typed_fields": typed,
        "omitted_fields": sorted(omitted),
        "omission_reason": (
            "freeform text may contain SQL/values and the function result schema is "
            "not yet verified on a live DB; values are omitted rather than masked"
        ),
    }
    if "suggested_action" in projection["omitted_fields"]:
        projection["suggested_action_present"] = True
    return projection


def _holding_cohort(row):
    """세션 1건의 보유 증거 종류. backend_xmin=NULL + backend_xid≠NULL 을 버리지 않는다."""
    has_xmin = row.get("backend_xmin") is not None
    has_xid = row.get("backend_xid") is not None
    if has_xmin and has_xid:
        return "xmin_and_xid"
    if has_xid:
        return "xid_only"
    if has_xmin:
        return "xmin_only"
    return "no_holding_evidence"


_PG_HORIZON_SESSION_QUERY = """
    SELECT clock_timestamp() AS observed_at,
           datname, pid, backend_start, xact_start,
           usename, application_name, client_addr::text AS client_addr,
           backend_type, state, wait_event_type, wait_event,
           backend_xid::text AS backend_xid,
           age(backend_xid) AS backend_xid_age,
           backend_xmin::text AS backend_xmin,
           age(backend_xmin) AS backend_xmin_age,
           EXTRACT(EPOCH FROM (clock_timestamp() - xact_start)) AS xact_age_seconds,
           query_start, state_change, LEFT(query, 512) AS observed_sql,
           CASE WHEN state = 'active' THEN 'current'
                WHEN state IS NULL OR state = 'disabled' OR query IS NULL THEN 'unknown'
                ELSE 'last_observed' END AS observed_sql_kind
    FROM pg_stat_activity
    WHERE pid <> pg_backend_pid()
      AND (xact_start IS NOT NULL OR backend_xid IS NOT NULL OR backend_xmin IS NOT NULL)
    -- 정렬: 한 축만 채워진 세션(xid_only / xmin_only)이 뒤로 밀리지 않도록
    --   COALESCE 로 -1 을 깔아 보유 증거 없는 세션만 마지막으로 보낸다.
    --   (GREATEST 의 NULL 처리 동작에 의존하지 않는다.)
    ORDER BY GREATEST(COALESCE(age(backend_xid), -1), COALESCE(age(backend_xmin), -1)) DESC,
             xact_start ASC NULLS LAST
    LIMIT %s
"""

_PG_SLOT_QUERY = """
    SELECT slot_name, slot_type, database, active,
           xmin::text AS xmin, age(xmin) AS xmin_age,
           catalog_xmin::text AS catalog_xmin, age(catalog_xmin) AS catalog_xmin_age,
           restart_lsn::text AS restart_lsn
    FROM pg_replication_slots
    ORDER BY GREATEST(age(xmin), age(catalog_xmin)) DESC NULLS LAST
    LIMIT 20
"""

_PG_PREPARED_QUERY = """
    SELECT gid, database, owner, prepared,
           transaction::text AS transaction_xid, age(transaction) AS transaction_xid_age
    FROM pg_prepared_xacts
    ORDER BY age(transaction) DESC NULLS LAST
    LIMIT 20
"""

_PG_REPLICATION_FEEDBACK_QUERY = """
    SELECT application_name, client_addr::text AS client_addr, state, sync_state,
           backend_xmin::text AS backend_xmin, age(backend_xmin) AS backend_xmin_age
    FROM pg_stat_replication
    ORDER BY age(backend_xmin) DESC NULLS LAST
    LIMIT 20
"""

# 함수 존재 확인은 진단 실행/확장 설치와 구분한다 (설치·업그레이드는 범위 밖).
_PG_NATIVE_DIAG_EXISTS_QUERY = """
    SELECT n.nspname, p.proname,
           pg_get_function_identity_arguments(p.oid) AS arguments
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'rds_tools' AND p.proname = 'postgres_get_av_diag'
"""

_PG_NATIVE_DIAG_CALL = "SELECT * FROM rds_tools.postgres_get_av_diag()"


def _error_tag(exc):
    """
    예외를 민감정보 없는 한 줄 태그로 바꾼다.

    DB 에러 메시지는 실패한 SQL 전문이나 값(리터럴)을 포함할 수 있으므로 원문은
    반환하지 않고 예외 클래스명과 SQLSTATE 만 남긴다 (fail-closed).
    """
    tag = type(exc).__name__
    sqlstate = getattr(exc, "pgcode", None)
    if isinstance(sqlstate, str) and sqlstate.isalnum() and len(sqlstate) <= 5:
        return "{} sqlstate={}".format(tag, sqlstate)
    return tag


def _read_rows(cur, label, query, params=None):
    """
    보조 조회를 실행하고 (rows, status) 를 돌려준다.

    실패를 빈 결과로 바꾸지 않는다 — 권한/미지원은 그 사실 그대로 상태로 남긴다.
    """
    try:
        cur.execute(query, params) if params else cur.execute(query)
        return [{k: _jsonable(v) for k, v in dict(r).items()} for r in cur.fetchall()], "OK"
    except Exception as exc:  # noqa: BLE001 — 상태로 보고하기 위해 포괄 처리
        return None, "UNAVAILABLE: {}: {}".format(label, _error_tag(exc))


@tool
def get_pg_vacuum_horizon_sessions(run_native_diag: bool = False) -> dict:
    """
    VACUUM horizon(정리 가능 범위)을 붙잡는 '후보' 세션과 비세션 보유자를 조회합니다.

    사건 감지(dead tuple / horizon / HLL 추세) 후 1회성으로 호출하는 읽기 전용
    상세 도구입니다. backend_xmin 과 backend_xid 를 PID·트랜잭션 시작시각에 연결하고,
    현재/마지막 관측 SQL 을 마스킹해 제공합니다.

    확정하지 않는 것:
    - 특정 PID 하나를 유일한 원인으로 지목하지 않습니다 (보유자는 여러 개일 수 있고
      상한 20에 걸리면 목록이 불완전합니다).
    - 현재/마지막 SQL 은 최초 스냅샷 획득 문장이 아닐 수 있습니다
      (snapshot_opening_sql 은 항상 UNKNOWN 으로 반환됩니다).
    - 권한 부족·미지원·미관측을 "보유자 없음"으로 바꾸지 않습니다.

    Args:
        run_native_diag: True 이면 rds_tools.postgres_get_av_diag() 가 존재할 때만
            호출합니다. 기본 False — 이 경로는 아직 실 DB 에서 검증되지 않았으므로
            기본 동작은 '존재 확인까지'입니다. 호출하더라도 원본 행/NOTICE 본문은
            반환하지 않고(OMITTED_SENSITIVE) 행 수와 타입이 확인된 필드만 투영합니다.
            suggested_action 본문은 생략되며(존재 여부만 표기) 어떤 경우에도
            자동 실행 대상이 아닙니다.

    Returns:
        증거 JSON (세션 후보, 비세션 보유자, 수집 상태, 귀속 수준, 읽기 전용 후속 제안)
    """
    started = time.time()
    fetch_limit = _PG_HORIZON_SESSION_LIMIT + 1  # 20+1: 상한 초과(TRUNCATED) 탐지용

    sessions_status = "OK"
    timeout_status = "NOT_COLLECTED"
    rows = []
    slots = prepared = feedback = None
    slots_status = prepared_status = feedback_status = "NOT_COLLECTED"
    native = {
        "function": "rds_tools.postgres_get_av_diag",
        "exists": None,
        "existence_check_status": "NOT_COLLECTED",
        "executed": False,
        "execution_status": "NOT_EXECUTED",
        "schema_verified": False,
        "row_count": None,
        "row_projection": None,
        "rows": None,
        "rows_status": "NOT_COLLECTED",
        "notices": None,
        "notices_count": None,
        "notices_status": "NOT_COLLECTED",
        "manual_sql": _PG_NATIVE_DIAG_CALL,
        "note": (
            "AWS RDS/Aurora PostgreSQL 기본 제공 함수. 지원 마이너 버전·rds_tools 설치·"
            "실행 권한이 모두 필요하며, aggressive vacuum 임계(기본 5억 XID) 미달 시 "
            "NOTICE 만 나올 수 있다. 임계 미달을 '진단 능력 없음'으로 평가하지 않는다. "
            "suggested_action 은 설명용 데이터이며 자동 실행하지 않는다."
        ),
    }

    # 연결 실패를 예외로 던지지 않고 상태로 돌려준다 (호출자가 증거 JSON 을 잃지 않게).
    #   에러 본문은 접속정보/SQL 을 포함할 수 있어 클래스명/SQLSTATE 만 남긴다.
    conn = None
    connection_status = "OK"
    try:
        conn = _get_db_connection("readonly")
    except Exception as exc:  # noqa: BLE001
        connection_status = "ERROR: {}".format(_error_tag(exc))
        sessions_status = "UNAVAILABLE: connection: {}".format(_error_tag(exc))

    try:
        if conn is None:
            raise _SkipCollection()
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # 클라이언트 deadline 과 별개로 DB 측 statement timeout 을 함께 건다.
            # read-only 세션에서도 SET statement_timeout 은 보통 허용되지만 엔진/파라미터
            # 그룹 정책에 따라 거부될 수 있다. 수집을 중단하지 않고 상태로 남긴다.
            # 이 경로는 아직 모킹 테스트만 있으며 실 DB 동작은 미확인이다.
            timeout_status = "OK"
            try:
                cur.execute(_pg_timeout_sql("statement_timeout", _PG_HORIZON_TIMEOUT_MS))
            except Exception as exc:  # noqa: BLE001
                timeout_status = "NOT_SET: {}".format(_error_tag(exc))

            raw_rows, sess_stat = _read_rows(cur, "pg_stat_activity",
                                             _PG_HORIZON_SESSION_QUERY, (fetch_limit,))
            if raw_rows is None:
                rows = []
                sessions_status = sess_stat
            else:
                rows = raw_rows

            slots, slots_status = _read_rows(cur, "pg_replication_slots", _PG_SLOT_QUERY)
            prepared, prepared_status = _read_rows(cur, "pg_prepared_xacts", _PG_PREPARED_QUERY)
            feedback, feedback_status = _read_rows(cur, "pg_stat_replication",
                                                   _PG_REPLICATION_FEEDBACK_QUERY)

            native_rows, native_exists_status = _read_rows(
                cur, "pg_proc(rds_tools.postgres_get_av_diag)", _PG_NATIVE_DIAG_EXISTS_QUERY)
            native["existence_check_status"] = native_exists_status
            if native_rows is None:
                native["exists"] = None
            else:
                native["exists"] = len(native_rows) > 0
                native["signatures"] = native_rows

            if not native["exists"]:
                native["execution_status"] = (
                    "NOT_AVAILABLE: rds_tools.postgres_get_av_diag not found"
                    if native["exists"] is False else
                    "NOT_AVAILABLE: existence check unavailable (permission/version unknown)"
                )
            elif not run_native_diag:
                native["execution_status"] = (
                    "NOT_RUN: opt-in required (run_native_diag=True); "
                    "function exists but this call path is not yet verified on a live DB"
                )
            else:
                native_result, native_call_status = _read_rows(
                    cur, "rds_tools.postgres_get_av_diag()", _PG_NATIVE_DIAG_CALL)
                if native_result is None:
                    native["execution_status"] = "NOT_RUN: {}".format(native_call_status)
                else:
                    native["executed"] = True
                    native["execution_status"] = "OK"
                    # 네이티브 반환에는 blocker 의 SQL 과 자유 텍스트가 그대로 들어올 수 있고
                    #   결과 스키마도 아직 실 DB 에서 확인되지 않았다. 마스킹으로 안전하다고
                    #   주장하지 않고, 타입이 확인된 필드만 투영해 내보낸다.
                    native["row_count"] = len(native_result)
                    native["row_projection"] = [_native_row_projection(r) for r in native_result]
                    native["rows"] = None
                    native["rows_status"] = (
                        "OMITTED_SENSITIVE: raw rows not returned (freeform text / "
                        "unverified schema). 전체 원문은 승인된 수동 확인에서만 본다."
                    )
                # NOTICE 는 자유 텍스트이며 SQL/값을 포함할 수 있어 본문을 내보내지 않는다.
                try:
                    native["notices_count"] = len(list(conn.notices))
                except Exception:  # noqa: BLE001
                    native["notices_count"] = None
                native["notices"] = None
                native["notices_status"] = (
                    "OMITTED_SENSITIVE: NOTICE text may contain SQL/values; count only"
                )
    except _SkipCollection:
        pass
    finally:
        if conn is not None:
            conn.close()

    truncated = len(rows) > _PG_HORIZON_SESSION_LIMIT
    rows = rows[:_PG_HORIZON_SESSION_LIMIT]

    candidates = []
    cohort_summary = {}
    for row in rows:
        row = dict(row)
        cohort = _holding_cohort(row)
        cohort_summary[cohort] = cohort_summary.get(cohort, 0) + 1
        candidates.append({
            # identity: PID 재사용/재연결 오귀속 방지를 위해 backend_start 를 함께 둔다
            "pid": row.get("pid"),
            "backend_start": _jsonable(row.get("backend_start")),
            "identity_key": "{}@{}".format(row.get("pid"), _jsonable(row.get("backend_start"))),
            "database": row.get("datname"),
            "usename": row.get("usename"),
            "application_name": row.get("application_name"),
            "client_addr": row.get("client_addr"),
            "backend_type": row.get("backend_type"),
            "state": row.get("state"),
            "wait_event_type": row.get("wait_event_type"),
            "wait_event": row.get("wait_event"),
            "xact_start": _jsonable(row.get("xact_start")),
            "xact_age_seconds": _jsonable(row.get("xact_age_seconds")),
            "query_start": _jsonable(row.get("query_start")),
            "state_change": _jsonable(row.get("state_change")),
            "backend_xmin": row.get("backend_xmin"),
            "backend_xmin_age": _jsonable(row.get("backend_xmin_age")),
            "backend_xid": row.get("backend_xid"),
            "backend_xid_age": _jsonable(row.get("backend_xid_age")),
            "holding_cohort": cohort,
            "holding_evidence_in_sample": cohort != "no_holding_evidence",
            "observed_sql_masked": _mask_sql_literals(row.get("observed_sql")),
            "observed_sql_kind": row.get("observed_sql_kind"),
        })

    holders_in_sample = sum(c for k, c in cohort_summary.items() if k != "no_holding_evidence")
    sources_degraded = [
        name for name, status in (
            ("connection", connection_status),
            ("pg_stat_activity", sessions_status),
            ("pg_replication_slots", slots_status),
            ("pg_prepared_xacts", prepared_status),
            ("pg_stat_replication", feedback_status),
        ) if status != "OK"
    ]

    if sessions_status != "OK":
        level = "UNKNOWN"
    elif truncated:
        level = "CANDIDATES_TRUNCATED"
    elif holders_in_sample > 0:
        level = "CANDIDATE_PARTIAL" if sources_degraded else "CANDIDATE"
    elif sources_degraded:
        level = "PARTIAL"
    else:
        level = "NO_HOLDING_EVIDENCE_IN_SAMPLE"

    collection_status = "OK"
    if sessions_status != "OK":
        collection_status = "UNKNOWN"
    elif truncated:
        collection_status = "TRUNCATED"
    elif sources_degraded:
        collection_status = "PARTIAL"

    return {
        "observed_at": _jsonable(rows[0].get("observed_at")) if rows else _jsonable(
            datetime.datetime.now(datetime.timezone.utc)),
        "collection_status": collection_status,
        "collection_duration_ms": int((time.time() - started) * 1000),
        "limits": {
            "max_sessions_reported": _PG_HORIZON_SESSION_LIMIT,
            "rows_fetched_for_truncation_check": fetch_limit,
            "statement_timeout_ms": _PG_HORIZON_TIMEOUT_MS,
            "statement_timeout_status": timeout_status,
            "sql_chars": _PG_HORIZON_SQL_CHARS,
            "sql_handling": (
                "quoted literals / comments / quoted identifiers / numbers are masked by "
                "regex and raw SQL is never returned; this is best-effort redaction and "
                "does NOT guarantee removal of unquoted secrets, so masked SQL is still "
                "treated as sensitive evidence (공유 전 사람 검토 필요)"
            ),
            "note": "설계 제한값이며 부하 측정값이 아니다",
        },
        "session_candidate_count": len(candidates),
        "truncated": truncated,
        "session_candidates": candidates,
        "cohort_summary": cohort_summary,
        "source_status": {
            "connection": connection_status,
            "pg_stat_activity": sessions_status,
            "pg_replication_slots": slots_status,
            "pg_prepared_xacts": prepared_status,
            "pg_stat_replication": feedback_status,
        },
        "non_session_holders": {
            "replication_slots": slots,
            "prepared_xacts": prepared,
            "replication_feedback": feedback,
        },
        "native_diagnostic": native,
        "snapshot_opening_sql": {
            "status": "UNKNOWN",
            "reason": "HISTORY_NOT_AVAILABLE",
            "note": (
                "pg_stat_activity.query 는 active 면 실행 중 문장, 아니면 마지막 문장이다. "
                "최초 스냅샷 획득 문장은 현재 뷰만으로 복구할 수 없다(앱 trace/log 또는 "
                "사전 승인된 추적 필요)."
            ),
        },
        "attribution": {
            "level": level,
            "holding_evidence_sessions": holders_in_sample,
            "degraded_sources": sources_degraded,
            "note": (
                "여기 나온 세션은 '후보'다. 보유자는 동시에 여럿일 수 있고, 슬롯/prepared "
                "transaction/standby feedback 등 비세션 보유자도 함께 고려해야 한다. "
                "가장 오래된 xact_start 의 PID 를 원인으로 선택하는 것은 오귀속이다. "
                "두 XID 필드가 NULL 이라는 것은 이 표본에서 보유 근거가 없다는 뜻이며 "
                "'문제 없음'이나 '과거에도 보유하지 않음'을 의미하지 않는다. "
                "권한 부족(pg_read_all_stats 등)은 '보유자 없음'이 아니다."
            ),
        },
        "suggested_read_only_followups": [
            "같은 시간창의 대상 테이블 pg_stat_user_tables(n_dead_tup, last_autovacuum)과 "
            "pg_stat_progress_vacuum 을 함께 확인한다 (get_autovacuum_status / get_table_bloat).",
            "pg_std_vacuum_horizon 및 pg_std_vacuum_horizon_session_cohort 의 동일 시간창 추세와 "
            "이 표본을 대조한다 (값 하나로 단정하지 않는다).",
            "후보가 여러 DB 에 걸쳐 있으면 shared/catalog relation 영향 범위를 분리해 판단한다.",
            "native 함수가 존재하면 run_native_diag=True 로 같은 시간창에서 1회 확인한다 "
            "(반환은 구조화된 메타데이터만; SQL·NOTICE 원문은 미반환. suggested_action 자동 실행 금지).",
        ],
        "safety": {
            "mode": "report_only",
            "performed_writes": False,
            "note": (
                "이 도구는 읽기 전용이다. 세션 종료/cancel/COMMIT·ROLLBACK 주입/VACUUM/설정 변경/"
                "슬롯 삭제는 하지 않는다. query cancel 과 idle-in-transaction 종료는 다른 조치이며, "
                "쓰기 세션 종료는 롤백 비용·업무 영향이 있어 소유자 확인과 별도 승인이 필요하다."
            ),
        },
    }


@tool
def bind_investigation_target(db_identifier: str, engine: str = "", grade: str = "silver",
                              incident_id: str = "") -> dict:
    """
    진단 시작 시 반드시 1회 호출: 이 세션의 대상 DB를 고정한다 (AUDIT A02).

    이후 모든 DB 직접 조회·조치는 이 대상의 credential 로만 접속하며,
    다른 DB 식별자로의 전환·접속은 거부된다.

    Args:
        db_identifier: 알람/점검 대상 DB 식별자 (Lambda 가 전달한 값 그대로)
        engine: postgresql | mysql
        grade: gold | silver | bronze
        incident_id: 사건 ID (선택)
    """
    try:
        return {"status": "BOUND", **bind_target(db_identifier, engine, grade, incident_id)}
    except GuardError as _ge:
        return _ge.to_result("BIND_TARGET")


@tool
def explain_query(sql: str) -> dict:
    """
    EXPLAIN (plan only)을 실행합니다. 쿼리를 실행하지 않습니다.

    Evidence Chain의 'Execution Plan' 단계에서 사용합니다.
    실행 계획을 분석하여 Seq Scan, Sort, Hash Join 등 비효율을 찾습니다.

    주의: 이 도구는 쿼리를 실행하지 않으므로 자동 허용됩니다.
    실제 실행 통계가 필요하면 explain_analyze_query를 사용하세요 (승인 필요).

    Args:
        sql: 분석할 SQL 문 (SELECT만 허용)

    Returns:
        실행 계획 (JSON 형태)
    """
    # SQL 안전성 검증
    try:
        check_sql_injection(sql)
    except ValueError as e:
        return {"error": f"SQL injection detected: {str(e)}"}

    # [PY-C1/C2] 단일 읽기 전용 쿼리 검증 (주 방어). 다중문장/달러인용/DML CTE/부작용 거부.
    _vr = validate_single_read_query(sql)
    if not _vr["safe"]:
        return {"error": "Only a single read-only SELECT/WITH query is allowed for EXPLAIN", "reason": _vr["reason"]}

    explain_sql = _explain_statement("plan", sql)

    # [PY-C13] 연결 단계까지 예외 처리 + 오류 원문/SQL 비노출(정형 오류코드 + 비민감 메시지만).
    conn = None
    try:
        conn = _get_db_connection("readonly")
        with conn.cursor() as cur:
            cur.execute(explain_sql)
            plan = cur.fetchone()[0]
    except psycopg2.Error as e:
        # SQLSTATE(pgcode)만 비민감 식별자로 노출. 예외 메시지(쿼리/리터럴 포함 가능)·입력 SQL 은 반환하지 않는다.
        return {"error_code": "EXPLAIN_FAILED",
                "error": "EXPLAIN 실행 실패(상세는 서버 로그 참조)",
                "sqlstate": getattr(e, "pgcode", None)}
    except Exception:
        return {"error_code": "EXPLAIN_CONN_FAILED", "error": "DB 연결/실행 중 오류"}
    finally:
        if conn is not None:
            conn.close()

    return {
        "plan": plan,
        "note": "This is EXPLAIN only (no execution). Use explain_analyze_query for actual runtime stats.",
    }


@tool
def explain_analyze_query(sql: str, approval_token: str = _EMPTY) -> dict:
    """
    EXPLAIN ANALYZE를 실행합니다. 실제로 쿼리가 실행됩니다.

    ⚠️ 승인 필요: 이 도구는 실제로 SQL을 실행하므로 Human Approval이 필요합니다.
    statement_timeout = 10초가 강제 적용됩니다.

    실제 실행 시간, 실제 행 수, 버퍼 사용량 등 런타임 통계를 제공합니다.
    EXPLAIN만으로 부족할 때 (예: 추정 vs 실제 행 수 차이가 클 때) 사용합니다.

    Args:
        sql: 분석할 SQL 문 (SELECT만 허용)
        approval_token: Human Approval 토큰 (approval.py에서 발급)

    Returns:
        EXPLAIN ANALYZE 결과 (실제 실행 통계 포함)
    """
    # [B8 재검토 지적3] SQL 안전성 검증을 승인 소비보다 먼저 수행한다.
    #   승인(require_approval)은 1회성으로 소비되므로, 잘못된 SQL로 인한 거부가 승인을
    #   먼저 태워버리면 운영자가 재승인을 받아야 한다. 검증 → 승인 순서로 바로잡는다.
    try:
        check_sql_injection(sql)
    except ValueError as e:
        return {"error": f"SQL injection detected: {str(e)}"}
    _vr0 = validate_single_read_query(sql)
    if not _vr0["safe"]:
        return {"error": "Only a single read-only SELECT/WITH query is allowed", "reason": _vr0["reason"]}

    # AUDIT S02: 토큰 문자열 존재 여부가 아니라 실제 승인 레코드를 조회·결속·1회 소비한다.
    #   승인 레코드는 대상 DB · EXPLAIN_ANALYZE · SQL 해시(params_hash)와 일치하고 TTL 이내여야 한다.
    try:
        require_approval("postgresql", "EXPLAIN_ANALYZE", {"sql": sql}, approval_id=approval_token)
    except GuardError as _ge:
        _r = _ge.to_result("EXPLAIN_ANALYZE")
        _r["how_to"] = ("request_approval(action='EXPLAIN_ANALYZE', target=<db_identifier>, "
                        "params={'sql': <동일 SQL>}) 로 승인 요청 후, 승인된 request_id 를 approval_token 으로 전달")
        return _r

    # statement_timeout 10초 강제
    explain_sql = _explain_statement("analyze", sql)

    # [PY-C13] 연결 단계까지 예외 처리 + 오류 원문/SQL 비노출.
    conn = None
    try:
        conn = _get_db_connection("readonly")
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = '10s'")
            cur.execute(explain_sql)
            plan = cur.fetchone()[0]
    except psycopg2.Error as e:
        return {"error_code": "EXPLAIN_ANALYZE_FAILED",
                "error": "EXPLAIN ANALYZE 실행 실패(상세는 서버 로그 참조)",
                "sqlstate": getattr(e, "pgcode", None)}
    except Exception:
        return {"error_code": "EXPLAIN_ANALYZE_CONN_FAILED", "error": "DB 연결/실행 중 오류"}
    finally:
        if conn is not None:
            conn.close()

    return {
        "plan": plan,
        "executed": True,
        "timeout_limit": "10s",
        "note": "Query was actually executed with ANALYZE. Runtime stats are real.",
    }


# ─────────────────────────────────────────────────────────────────────
# S-13/S-21: get_diagnostic_tools 팩토리 + BaseDiagnostics
#   baseline_verify.py / evidence_chain.py 가 getattr(diag, check_name)() 패턴으로
#   호출한다. 아래는 ImportError/AttributeError 를 방지하는 어댑터 구현.
#   - PostgreSQL: 기존 @tool 모듈 함수를 메서드로 노출 (별칭 포함)
#   - MySQL: mysql_diagnostic_tools 연결 / SQL Server·Redis: 직접 진단 없음 → UNSUPPORTED 명시 (AUDIT A03)
# ─────────────────────────────────────────────────────────────────────

def _call_tool(fn, *args, **kwargs):
    """strands @tool 로 감싼 함수든 일반 함수든 안전하게 호출."""
    target = getattr(fn, "func", None) or getattr(fn, "__wrapped__", None) or fn
    try:
        return target(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e), "rows": []}


class BaseDiagnostics:
    """엔진별 진단 어댑터 기본 클래스 (AUDIT A03).

    evidence_chain / baseline_verify 가 getattr(self, check_name)() 로 호출한다.
    공통 반환 계약:
      {"implemented": True|False, "status": "OK"|"UNSUPPORTED"|"ERROR",
       "count": <정수 또는 None>, "rows": [...], "source": "<실제 호출한 도구>"}
    정의되지 않은 check 는 UNSUPPORTED 로 명시 반환하며, 근거 판정에서 제외된다.
    """

    def __init__(self, engine: str, instance: str, connection_params: dict | None = None):
        self.engine = engine
        self.instance = instance
        self.connection_params = connection_params or {}

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)

        def _unimplemented(*_a, **_k):
            return {"implemented": False, "status": "UNSUPPORTED", "count": None, "rows": [],
                    "error": f"diagnostic '{name}' not available for engine '{self.engine}' "
                             f"(DB 직접 진단 도구 없음 — CloudWatch/Prometheus 근거 사용)"}
        return _unimplemented


def _result(raw, rows_key: str, source: str) -> dict:
    """도구 결과를 공통 계약으로 정규화. 오류는 ERROR, 정상은 rows/count 명시."""
    if isinstance(raw, dict) and raw.get("status") == "BLOCKED":
        return {"implemented": True, "status": "ERROR", "count": None, "rows": [],
                "error": raw.get("reason"), "source": source}
    if isinstance(raw, dict) and raw.get("error") and not raw.get(rows_key):
        return {"implemented": True, "status": "ERROR", "count": None, "rows": [],
                "error": raw["error"], "source": source}
    rows = raw.get(rows_key) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        # R3: 기대한 결과 키가 없으면 '0건 정상'이 아니라 관측값 없음
        return {"implemented": True, "status": "NO_DATA", "count": None, "rows": [], "source": source}
    return {"implemented": True, "status": "OK", "count": len(rows), "rows": rows[:50], "source": source}


class PostgresDiagnostics(BaseDiagnostics):
    """PostgreSQL/Aurora PostgreSQL 진단 — 기존 도구 매핑."""

    def get_active_queries(self):
        return _result(_call_tool(get_pg_stat_activity), "sessions", "get_pg_stat_activity")

    def get_locks(self):
        return _result(_call_tool(get_locks), "blocking_chains", "get_locks")

    # AUDIT A03: 패턴 이름 불일치 해소 (get_blocking_tree / get_bloat_estimate)
    def get_blocking_tree(self):
        return self.get_locks()

    def get_replication_status(self):
        r = _call_tool(get_replication_status)
        out = _result(r, "replicas", "get_replication_status")
        out["replica_count"] = out["count"]
        return out

    def get_table_bloat(self):
        return _result(_call_tool(get_table_bloat), "tables", "get_table_bloat")

    def get_bloat_estimate(self):
        return self.get_table_bloat()

    def get_autovacuum_status(self):
        return _result(_call_tool(get_autovacuum_status), "backlog", "get_autovacuum_status")

    def get_pg_stat_statements(self):
        return _result(_call_tool(get_pg_stat_statements), "statements", "get_pg_stat_statements")


class MySQLDiagnostics(BaseDiagnostics):
    """MySQL/Aurora MySQL 진단 — mysql_diagnostic_tools 매핑 (AUDIT A03)."""

    def _mod(self):
        from tools import mysql_diagnostic_tools as m  # 지연 import (pymysql 미설치 환경 보호)
        return m

    def get_active_queries(self):
        return _result(_call_tool(self._mod().get_top_queries), "top_queries", "get_top_queries")

    def get_locks(self):
        return _result(_call_tool(self._mod().get_locking_details), "lock_waits", "get_locking_details")

    def get_blocking_tree(self):
        return self.get_locks()

    def get_innodb_status(self):
        r = _call_tool(self._mod().get_innodb_status_summary)
        if isinstance(r, dict) and r.get("error"):
            return {"implemented": True, "status": "ERROR", "count": None, "rows": [], "error": r["error"],
                    "source": "get_innodb_status_summary"}
        return {"implemented": True, "status": "OK", "count": None, "rows": [r] if r else [],
                "summary": r, "source": "get_innodb_status_summary"}


class SQLServerDiagnostics(BaseDiagnostics):
    """SQL Server — DB 직접 접속 도구 없음. CloudWatch Database Insights 근거로 대체 (UNSUPPORTED 명시)."""


class RedisDiagnostics(BaseDiagnostics):
    """ElastiCache Redis/Valkey — DB 직접 명령 도구 없음. CloudWatch + redis_exporter 근거 사용 (UNSUPPORTED 명시)."""


def _get_diagnostic_tools_impl(engine: str, instance: str, connection_params: dict | None = None) -> BaseDiagnostics:
    """엔진별 진단 어댑터 팩토리 (AUDIT A03).

    - PostgreSQL, MySQL: DB 직접 진단 어댑터 (action_guard 대상 결속 적용)
    - SQL Server, Redis/Valkey: 직접 진단 없음 → 모든 check 가 UNSUPPORTED 로 명시 반환
    """
    eng = (engine or "").lower()
    if eng in ("postgresql", "aurora-postgresql", "aurora_postgresql", "postgres"):
        return PostgresDiagnostics(engine, instance, connection_params)
    if eng in ("mysql", "aurora-mysql", "aurora_mysql", "mariadb"):
        return MySQLDiagnostics(engine, instance, connection_params)
    if eng in ("sqlserver", "rds-sqlserver", "rds_sqlserver", "mssql"):
        return SQLServerDiagnostics(engine, instance, connection_params)
    if eng in ("redis", "valkey", "elasticache", "elasticache_redis"):
        return RedisDiagnostics(engine, instance, connection_params)
    return BaseDiagnostics(engine, instance, connection_params)


class _TargetMismatchDiagnostics(BaseDiagnostics):
    """R3: 요청 DB 와 세션 결속 DB 가 다르면 모든 진단을 ERROR 로 반환 (근거 혼입 방지)."""

    def __init__(self, engine, instance, bound):
        super().__init__(engine, instance)
        self.bound = bound

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)

        def _mismatch(*_a, **_k):
            return {"implemented": True, "status": "ERROR", "count": None, "rows": [],
                    "error": f"TARGET_MISMATCH: 요청 대상 '{self.instance}' ≠ 결속 대상 '{self.bound}'"}
        return _mismatch


def get_diagnostic_tools(engine: str, instance: str, connection_params: dict | None = None) -> BaseDiagnostics:
    """진단 어댑터 팩토리. DB 직접 조회는 결속된 대상 credential 로만 접속하므로 요청 대상과 일치해야 한다."""
    try:
        from security.action_guard import current_target
        bound = (current_target() or {}).get("db_identifier")
    except Exception:
        bound = None
    if bound and instance and bound != instance:
        return _TargetMismatchDiagnostics(engine, instance, bound)
    return _get_diagnostic_tools_impl(engine, instance, connection_params)
