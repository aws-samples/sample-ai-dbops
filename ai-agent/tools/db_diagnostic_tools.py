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
import math
import os
import json
import re
import time
from typing import Literal

import boto3
import psycopg2
import psycopg2.extras
import psycopg2.sql
import yaml
from strands import tool

from security.sql_validator import check_sql_injection, validate_identifier, validate_single_read_query
from security.action_guard import GuardError, bind_target, open_login, require_approval, resolve_credential, verify_connected_host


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


def _pg_search_path_stmt(schema: str):
    """'SET search_path TO <식별자>' 를 psycopg2.sql.Identifier 로 인용해 만든다."""
    if not _SCHEMA_RE.match(schema or ""):
        raise ValueError("schema must be an identifier")
    return psycopg2.sql.SQL("SET search_path TO {}").format(psycopg2.sql.Identifier(schema))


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

    # Secrets Manager에서 자격증명 조회 + 주소 확인 (에이전트 계정 시크릿 또는 대상 목록의 모니터링 계정)
    secret = open_login(_cred, 5432, "postgres")

    # DB 연결 생성
    conn = psycopg2.connect(
        host=secret["host"],
        port=secret["port"],
        dbname=secret["dbname"],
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
        FROM pg_stat_statements
        -- [FullScan3x B4-S11] OID 하드코딩(10)은 보장값이 아니고 실제 제외 대상(rdsadmin)과 불일치.
        --   역할 이름 기반으로 시스템 계정을 제외한다(P 구현 포팅).
        WHERE userid NOT IN (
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
        stats_reset = None
        try:  # pg_stat_statements 1.9+(PG14+). 없으면 누적 시작 시각을 모른다
            with conn.cursor() as cur:
                cur.execute("SELECT stats_reset FROM pg_stat_statements_info")
                r = cur.fetchone()
                stats_reset = r[0].isoformat() if r and r[0] else None
        except Exception:
            conn.rollback()
    finally:
        conn.close()

    return {
        "sort_by": sort_by,
        "count": len(rows),
        "statements": [dict(row) for row in rows],
        # 이 값은 조사 구간이 아니라 통계 리셋 이후 누적이다 → 구간 근거는 get_window_top_sql / get_top_sql(start_time)
        "cumulative_since": stats_reset,
        "window_note": "누적값(통계 리셋 이후). 조사 구간에 부하를 만든 SQL 근거로 쓰려면 get_window_top_sql 사용",
    }


@tool
def get_pg_stat_activity(include_background: bool = False) -> dict:
    """
    현재 실행 중인 쿼리와 세션 상태를 조회합니다 (읽기 전용, statement_timeout 30s·SQL 300자 절단 적용; 행 수 상한 없음).

    Evidence Chain에서 현재 활성 워크로드를 파악하는 데 사용합니다.
    특히 Lock 문제나 Long-running query 탐지에 유용합니다.

    Args:
        include_background: True 면 client backend 외 백그라운드 워커(autovacuum
            launcher/worker, walsender 등)까지 포함한다. 기본 False — 기존 동작인
            client backend 전용 범위를 유지한다.

    Returns:
        활성 세션 목록:
        {
            "scope": "client backend only",
            "total_connections": 45,
            "active_queries": 12,
            "idle_in_transaction": 3,
            "sessions": [...]
        }
    """
    try:
        include_background = _require_bool("include_background", include_background)
    except _InvalidInput as exc:
        return _invalid_input_result(exc, {
            "scope": None,
            "total_connections": None,
            "state_summary": {},
            "active_queries": None,
            "idle_in_transaction": None,
            "sessions": [],
        })

    # 수집 범위는 검증된 bool 로만 바뀐다. 'false' 같은 문자열 truthiness 로
    # 백그라운드 워커가 섞이면 'client backend 만' 전제의 집계가 틀어진다.
    scope_clause = "" if include_background else "\n          AND backend_type = 'client backend'"
    query = _fill_sql_template("""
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
        WHERE pid != pg_backend_pid(){scope_clause}
        ORDER BY
            CASE state
                WHEN 'active' THEN 1
                WHEN 'idle in transaction' THEN 2
                ELSE 3
            END,
            query_start ASC NULLS LAST
    """, scope_clause=scope_clause)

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
        "scope": "all backends" if include_background else "client backend only",
        "total_connections": len(rows),
        "state_summary": state_counts,
        "active_queries": state_counts.get("active", 0),
        "idle_in_transaction": state_counts.get("idle in transaction", 0),
        "sessions": [dict(row) for row in rows],
    }


@tool
def get_locks() -> dict:
    """
    현재 Lock 현황과 Blocking Chain을 조회합니다 (읽기 전용, statement_timeout 30s·SQL 200자 절단 적용; 행 수 상한 없음).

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

    Dead tuple 비율이 높은 테이블을 식별합니다. 테이블별 reloptions 와 autovacuum_enabled
    (테이블 옵션으로 autovacuum 이 꺼져 있는지)도 함께 반환합니다.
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
                s.schemaname,
                s.relname AS table_name,
                n_live_tup,
                n_dead_tup,
                -- [FullScan3x B4-S18] 전행 dead(n_live_tup=0, n_dead_tup>0) 테이블이 dead_pct=0 으로 계산돼
                --   필터에서 탈락하던 문제. 분모(live+dead)>0 기준으로 교정(전행 dead → 100 퍼센트).
                CASE WHEN (n_live_tup + n_dead_tup) > 0
                     THEN round(n_dead_tup * 100.0 / (n_live_tup + n_dead_tup), 1)
                     ELSE 0 END AS dead_pct,
                last_vacuum,
                last_autovacuum,
                last_analyze,
                last_autoanalyze,
                pg_size_pretty(pg_total_relation_size(
                    quote_ident(s.schemaname) || '.' || quote_ident(s.relname)
                )) AS total_size,
                -- 테이블 단위 저장 옵션. autovacuum_enabled=false 면 dead tuple 이 쌓이는 '원인'이다
                --   (UPDATE 부하는 계기일 뿐). 이 열이 없으면 원인과 계기를 구분할 수 없었다 (PG09 lab sweep)
                c.reloptions::text AS reloptions,
                NOT coalesce((c.reloptions::text ~* 'autovacuum_enabled=(false|off|no|0)([,}]|$)'), false) AS autovacuum_enabled
            FROM pg_stat_user_tables s
            LEFT JOIN pg_class c ON c.oid = s.relid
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

    tables = [dict(row) for row in rows]
    out = {
        "min_bloat_pct_filter": min_bloat_pct,
        "tables_found": len(tables),
        "tables": tables,
    }
    disabled = [f"{t['schemaname']}.{t['table_name']}" for t in tables if t.get("autovacuum_enabled") is False]
    if disabled:
        out["autovacuum_disabled_tables"] = disabled
        out["note"] = ("autovacuum_enabled=false 인 테이블은 dead tuple 이 자동 정리되지 않는다. "
                       "쓰기 부하는 계기, 테이블 옵션이 근본 원인일 수 있다")
    return out


@tool
def get_index_bloat(min_bloat_pct: int = 30, physical_scan: bool = False,
                    target_index_oid: int = 0, max_index_bytes: int = 67108864,
                    duration_ms: int = 2000, lock_timeout_ms: int = 250) -> dict:
    """카탈로그 후보를 나열한다. 물리 B-tree leaf 밀도는 명시적·제한적 opt-in 에서만 읽는다.

    기본 경로는 pg_class/pg_stat_user_indexes 크기·사용량 후보일 뿐 실측 bloat 가 아니고,
    REINDEX 권고도 아니다. min_bloat_pct 는 leaf 여유공간 비율에만 비교되며 회수 가능
    바이트가 아니다. 기본값으로는 어떤 인덱스 페이지도 물리 스캔하지 않는다.

    Args:
        min_bloat_pct: leaf 여유공간 임계값(0..100, 기본 30). 물리 스캔 시에만 비교된다.
        physical_scan: True 면 단일 B-tree 인덱스 1개에 대해 pgstatindex 를 읽는다.
            운영자 환경설정(AIOPS_PG_INDEX_PHYSICAL_SCAN_ENABLED=true)과 호출 승인이
            모두 있어야 한다. 기본 False.
        target_index_oid: 물리 스캔 대상 인덱스 OID(물리 스캔 시 필수, 1개만).
        max_index_bytes: 물리 스캔 사전 크기 상한(기본 64MiB, 최대 256MiB).
        duration_ms: 서버측 statement_timeout(기본 2000ms, 최대 5000ms).
        lock_timeout_ms: 서버측 lock_timeout(기본 250ms, 최대 1000ms).

    Returns:
        카탈로그 후보 목록과 수집 상태. 물리 스캔을 요청·허가한 경우에만 density 포함.
    """
    try:
        min_bloat_pct = _require_int("min_bloat_pct", min_bloat_pct, 0, 100)
        physical_scan = _require_bool("physical_scan", physical_scan)
        target_index_oid = _require_int("target_index_oid", target_index_oid, 0, 4294967295)
        max_index_bytes = _require_int("max_index_bytes", max_index_bytes, 1, 268435456)
        duration_ms = _require_int("duration_ms", duration_ms, 1, 5000)
        lock_timeout_ms = _require_int("lock_timeout_ms", lock_timeout_ms, 1, 1000)
    except _InvalidInput as exc:
        return _invalid_input_result(exc, {"method": None, "indexes_found": None, "indexes": []})
    if physical_scan and not target_index_oid:
        return {"collection_status": "INVALID_INPUT", "invalid_field": "target_index_oid",
                "method": None, "indexes_found": None, "indexes": []}
    if physical_scan and os.environ.get("AIOPS_PG_INDEX_PHYSICAL_SCAN_ENABLED", "") != "true":
        return {"collection_status": "BLOCKED", "error_code": "PHYSICAL_SCAN_NOT_ENABLED",
                "physical_scan_status": "TRUSTED_OPERATOR_ENABLE_REQUIRED",
                "method": None, "indexes_found": None, "indexes": []}
    query = """
        SELECT s.schemaname, s.relname AS tablename, s.indexrelname AS index_name,
               s.indexrelid AS index_oid, s.relid AS table_oid,
               (SELECT oid FROM pg_database WHERE datname = current_database()) AS dbid,
               pg_relation_size(s.indexrelid) AS index_size_bytes,
               pg_size_pretty(pg_relation_size(s.indexrelid)) AS index_size,
               s.idx_scan, s.idx_tup_read, s.idx_tup_fetch,
               am.amname AS access_method, c.relkind, i.indisvalid, i.indisready,
               clock_timestamp() AS observed_at
        FROM pg_stat_user_indexes s
        JOIN pg_class c ON c.oid = s.indexrelid
        JOIN pg_am am ON am.oid = c.relam
        JOIN pg_index i ON i.indexrelid = s.indexrelid
        WHERE (%s = 0 OR s.indexrelid = %s::oid)
          AND (%s <> 0 OR pg_relation_size(s.indexrelid) > 1048576)
        ORDER BY pg_relation_size(s.indexrelid) DESC, s.indexrelid
        LIMIT 21
    """
    result = {"method": "catalog_candidates", "min_bloat_pct": min_bloat_pct,
              "min_bloat_pct_applied": False, "physical_scan_requested": physical_scan,
              "physical_scan_status": "NOT_REQUESTED", "indexes_found": None, "indexes": [],
              "reclaimable_bloat_bytes": None,
              "budgets": {"target_index_oid": target_index_oid, "max_index_bytes": max_index_bytes,
                          "duration_ms": duration_ms, "lock_timeout_ms": lock_timeout_ms},
              "note": "Catalog size/usage is not measured bloat. Leaf free space includes fillfactor "
                      "and normal page occupancy; it is not reclaimable bytes or a rebuild verdict. "
                      "Size is a preflight bound, not a hard I/O byte cap under concurrent growth. "
                      "Statement and lock timeouts cover catalog and physical phases separately; "
                      "at most one target is physically scanned."}
    try:
        conn = _get_db_connection("readonly")
    except Exception as exc:  # noqa: BLE001 — 연결 실패를 '0건 정상'으로 바꾸지 않는다
        return dict(result, collection_status="ERROR",
                    error_code="CONNECTION_FAILED", source_status={"connection": _error_tag(exc)})
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            timeout_status = _set_statement_timeout(cur, duration_ms)
            result["statement_timeout_status"] = timeout_status
            if not _timeout_enforced(timeout_status):
                return dict(result, collection_status="BLOCKED", error=_timeout_blocked(timeout_status))
            try:
                cur.execute(_pg_timeout_sql("lock_timeout", lock_timeout_ms))
            except Exception as exc:  # noqa: BLE001
                return dict(result, collection_status="BLOCKED",
                            physical_scan_status="LOCK_BUDGET_NOT_SET: " + _error_tag(exc))
            rows, status = _read_rows(cur, "index_candidates", query,
                                      (target_index_oid, target_index_oid, target_index_oid))
            result["source_status"] = {"catalog": status}
            if status != "OK":
                return dict(result, collection_status="PARTIAL")
            result.update(indexes=rows[:20], indexes_found=len(rows[:20]), truncated=len(rows) > 20,
                          collection_status="TRUNCATED" if len(rows) > 20 else "OK")
            if not physical_scan:
                return result
            target = rows[0] if len(rows) == 1 else None
            if (not target or target.get("index_oid") != target_index_oid
                    or target.get("access_method") != "btree" or target.get("relkind") != "i"
                    or target.get("indisvalid") is not True or target.get("indisready") is not True
                    or target.get("index_size_bytes") is None
                    or not 0 <= target["index_size_bytes"] <= max_index_bytes):
                return dict(result, collection_status="BLOCKED",
                            physical_scan_status="INELIGIBLE_OR_OVER_BUDGET")
            density_query = """
                SELECT avg_leaf_density, leaf_fragmentation, leaf_pages, empty_pages, deleted_pages,
                       clock_timestamp() AS observed_at
                FROM pgstatindex(%s::regclass)
            """
            density, status = _read_rows(cur, "index_density", density_query, (target_index_oid,))
            result["source_status"]["density"] = status
            result["physical_scan_status"] = status
            if status != "OK" or not density or density[0].get("avg_leaf_density") is None:
                return dict(result, collection_status="PARTIAL", physical_scan_status=(
                    status if status != "OK" else "UNOBSERVED_DENSITY"))
            measured = density[0]
            measured["leaf_free_pct"] = round(100 - measured["avg_leaf_density"], 1)
            measured["meets_leaf_free_threshold"] = measured["leaf_free_pct"] >= min_bloat_pct
            result["density"] = dict(measured, index_oid=target_index_oid)
            result["method"] = "pgstatindex_leaf_density"
            result["leaf_free_threshold_pct"] = min_bloat_pct
            return result
    finally:
        conn.close()


def _collect_unused_indexes(min_age_days: int = 30) -> dict:
    """
    미사용 인덱스 조회 본문 — get_unused_indexes 와 get_pg_unused_indexes 가 공유한다.

    @tool 로 감싼 객체를 호출하지 않고 이 평평한 함수를 공유한다(데코레이터가 돌려주는
    객체의 호출 형태에 의존하지 않기 위함). SQL·상한·반환 모양은 기존과 같다.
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
        "note": "Indexes with zero scans since last stats reset",
        # min_age_days 는 위 SQL 의 필터가 아니다. 경과 판단은 stats_reset_time 과
        # 비교해야 하므로 '요청값'과 '적용 여부'를 그대로 공시한다.
        "min_age_days_requested": min_age_days,
        "min_age_days_applied": False,
        "age_basis": "stats_reset_time",
        "stats_reset_time": str(reset_time["reset_time"]) if reset_time and reset_time.get("reset_time") else "unknown",
        "unused_indexes_found": len(rows),
        "total_wasted_size": f"{wasted_bytes / (1024*1024):.1f} MB",  # 보호 인덱스 제외
        "protected_indexes_found": sum(1 for r in indexes if r["protected"]),
        "protected_size": f"{protected_bytes / (1024*1024):.1f} MB",
        "indexes": indexes,
    }


@tool
def get_unused_indexes(min_age_days: int = 30) -> dict:
    """
    사용되지 않는 인덱스를 식별합니다.

    idx_scan이 0인 인덱스를 찾습니다 (조회 SQL 에 경과일 조건은 없습니다).
    불필요한 인덱스는 쓰기 성능과 VACUUM 성능을 저하시킵니다.

    Args:
        min_age_days: 최소 경과 일수 (기본 30일). 조회 SQL 에는 경과일 필터가 없어
            그대로 적용되지 않습니다 — 반환의 min_age_days_applied 는 False 이고,
            경과 판단은 stats_reset_time 과 비교해야 합니다.

    Returns:
        미사용 인덱스 목록 (상위 30건, idx_scan=0 이고 64KB 초과)
    """
    return _collect_unused_indexes(min_age_days)


@tool
def get_pg_unused_indexes(min_age_days: int = 30) -> dict:
    """
    PostgreSQL 미사용 인덱스를 식별합니다 (get_unused_indexes 와 같은 조회의 PostgreSQL 전용 이름).

    MySQL 쪽 동명 도구와 평평한 이름이 겹쳐 PostgreSQL 도구가 선언 경로에서 가려지던
    문제를 이름으로 분리합니다. 조회·상한·반환은 get_unused_indexes 와 동일하며 새 SQL
    이나 DB 함수는 쓰지 않습니다(idx_scan=0, 64KB 초과, 상위 30건).

    Args:
        min_age_days: 최소 경과 일수 (기본 30일). 조회 SQL 에는 경과일 필터가 없어
            그대로 적용되지 않습니다 — 반환의 min_age_days_applied 는 False 이고,
            경과 판단은 stats_reset_time 과 비교해야 합니다.

    Returns:
        미사용 인덱스 목록 (get_unused_indexes 와 동일한 모양)
    """
    return _collect_unused_indexes(min_age_days)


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
    테이블 옵션(reloptions)으로 autovacuum 이 꺼진 테이블(autovacuum_disabled_tables)도 반환합니다.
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
            s.schemaname,
            s.relname,
            n_dead_tup,
            n_live_tup,
            last_autovacuum,
            EXTRACT(EPOCH FROM (now() - last_autovacuum))::int AS seconds_since_last_av,
            c.reloptions::text AS reloptions,
            NOT coalesce((c.reloptions::text ~* 'autovacuum_enabled=(false|off|no|0)([,}]|$)'), false) AS autovacuum_enabled
        FROM pg_stat_user_tables s
        LEFT JOIN pg_class c ON c.oid = s.relid
        WHERE n_dead_tup > 0
        ORDER BY n_dead_tup DESC
        LIMIT 20
    """

    # 테이블 옵션으로 autovacuum 을 끈 테이블 (전역 설정 autovacuum=on 이어도 이 테이블은 정리되지 않음)
    disabled_query = """
        SELECT s.schemaname, s.relname, s.n_dead_tup, s.n_live_tup, s.last_autovacuum,
               c.reloptions::text AS reloptions
        FROM pg_stat_user_tables s
        JOIN pg_class c ON c.oid = s.relid
        WHERE (c.reloptions::text ~* 'autovacuum_enabled=(false|off|no|0)([,}]|$)')
        ORDER BY s.n_dead_tup DESC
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

            cur.execute(disabled_query)
            disabled = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    return {
        "active_workers": len(workers),
        "max_workers": int(settings.get("autovacuum_max_workers", 3)),
        "workers": workers,
        "settings": settings,
        "backlog_tables": len(backlog),
        "backlog": backlog,
        "autovacuum_disabled_tables": disabled,
        **({"note": f"테이블 옵션 autovacuum_enabled=false {len(disabled)}개 — 전역 autovacuum 이 on 이어도 "
                    "이 테이블은 자동 정리되지 않는다 (dead tuple 누적의 근본 원인 후보)"} if disabled else {}),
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
            age(c.relfrozenxid) AS xid_age,  -- R7-DIAG-003: relid=oid 로 단순화 + alias 로 모호성 제거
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


# WAL 상태 조회 상한(설계값, 부하 측정값 아님):
#   복구 상태·LSN·waldir·설정·pg_stat_wal 다섯 번.
_WAL_STATUS_MAX_QUERIES = 5


def _rollback_after_failed_probe(conn) -> None:
    """
    실패한 프로브 뒤에 같은 연결로 계속 조회하기 위해 트랜잭션을 되돌린다.

    autocommit 연결은 실패한 statement 가 서버에 트랜잭션을 남기지 않으므로 할 일이
    없다. autocommit 이 아니면 서버 트랜잭션이 aborted(25P02) 로 남아 이후 모든 조회가
    'current transaction is aborted' 로 거부된다 — 이 연결은 이 도구가 직접 연 읽기
    전용 연결이어서 되돌려도 잃을 작업이 없다(그래서 SAVEPOINT 가 필요하지 않다).
    """
    if getattr(conn, "autocommit", False):
        return
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 — 복구 실패도 다음 조회의 상태로 드러난다
        pass


@tool
def get_wal_status() -> dict:
    """
    WAL (Write-Ahead Log) 상태를 조회합니다. 측정되지 않은 항목은 0 이 아니라 None 과 사유 코드로 공시합니다.

    WAL 파일 수/총 크기는 pg_ls_waldir() 를 허용하는 인스턴스에서만 측정됩니다
    (Aurora PostgreSQL 은 미지원이고, 권한이 없으면 RDS/EC2 에서도 실패합니다). 실패하면
    wal_files_count / wal_total_bytes / wal_total_size_mb 를 None 으로 두고 sources·
    unavailable 에 사유를 남깁니다 — 실제로 측정된 0 만 0 으로 보고합니다.

    total_wal_generated / total_wal_lsn_offset_bytes 는 생성'률'이 아니라 현재 LSN 의
    '0/0' 기준 누적 오프셋 단일 표본입니다. 률은 두 시점 표본이 있어야 계산되므로
    wal_generation_rate_bytes_per_sec 는 항상 None 이고 사유를 함께 돌려줍니다.

    standby(Aurora reader 포함)에서는 pg_current_wal_lsn() 이 실패하므로
    pg_is_in_recovery() 결과에 따라 pg_last_wal_replay_lsn() 을 쓰고, 어느 함수로 읽었는지
    lsn_source 로 공시합니다. pg_walfile_name() 은 복구 중 실행이 금지되므로
    (PG17 xlogfuncs.c pg_walfile_name: RecoveryInProgress() -> sqlstate 55000) standby 에서는
    호출하지 않고 current_wal_file 을 None + current_wal_file_unavailable 사유로 둡니다 —
    파일명을 추정하지 않으며 LSN 과 누적 오프셋은 그대로 보존됩니다. replay LSN 이 아직
    없으면(NULL) current_lsn_unavailable 로 미관측을 공시합니다.
    조회는 다섯 번(복구 상태·LSN·waldir·설정·pg_stat_wal)으로 상한됩니다.

    pg_stat_wal (PG14+ 뷰)은 WAL 생성량·버퍼 포화 카운터를 더합니다. 뷰가 없는 PG13 이하,
    pg_stat_get_wal() 을 지원하지 않는 Aurora PostgreSQL, 권한이 없는 경우에는 조회가 실패하므로
    pg_stat_wal 을 None 으로 두고 pg_stat_wal_unavailable·optional_sources 에 사유를 남깁니다
    (0 으로 바꾸지 않습니다). 이 조회는 플랫폼마다 가용성이 달라 핵심 네 소스의 status 계약
    (OK/PARTIAL/NO_DATA)에는 넣지 않고 optional_sources/optional_unavailable 로 분리해 공시합니다.
    WAL 조회 실패만으로 writer/reader 를 판정하지 않습니다. role_evidence 는 별도로 성공한
    pg_is_in_recovery() 결과이며, Aurora 의 현재 writer 는 DescribeDBClusters 와 대조합니다.
    LSN 조회에는 pg_walfile_name() 도 포함될 수 있으므로 SQLSTATE 55000 은 어느 함수가
    실패했는지 구분하지 못합니다. Aurora 기능 호환성 문제 가능성을 함께 남깁니다.

    Returns:
        WAL 상태 정보:
        {
            "wal_info": {
                "in_recovery": False,
                "lsn_source": "pg_current_wal_lsn",
                "current_lsn": "1/A2B3C4D8",
                "current_wal_file": "000000010000000100000A2B",
                # standby 는 "current_wal_file": None 과
                # "current_wal_file_unavailable": "STANDBY_RECOVERY_PG_WALFILE_NAME_FORBIDDEN_55000",
                # replay LSN 미관측이면 "current_lsn_unavailable" 이 함께 붙는다.
                "total_wal_lsn_offset_bytes": 7042177752,
                "total_wal_generated": "6559 MB",
                "total_wal_generated_scope": "CUMULATIVE_LSN_OFFSET_SINGLE_SAMPLE",
                "wal_generation_rate_bytes_per_sec": None,
                "wal_generation_rate_unavailable": "SINGLE_LSN_SAMPLE_NO_RATE",
                "wal_files_count": None,      # pg_ls_waldir() 미지원/권한 없음 → 0 아님
                "wal_total_bytes": None,
                "wal_total_size_mb": None,
                "pg_stat_wal": {"wal_records": 1, "wal_fpi": 2, "wal_bytes": 3,
                                "wal_buffers_full": 0, "stats_reset": "..."} | None,
                # 미지원/권한 없음일 때만: "pg_stat_wal_unavailable": "PG_STAT_WAL_QUERY_FAILED"
            },
            "settings": {"wal_level": "logical", ...} | None,
            "sources": {"recovery_state": "OK", "wal_lsn": "OK",
                        "wal_directory": "UNAVAILABLE: pg_ls_waldir: ...", "settings": "OK"},
            "unavailable": {"wal_directory": "UNAVAILABLE: pg_ls_waldir: ..."},
            # pg_stat_wal 은 핵심 상태와 분리해 공시한다(가용성이 버전·엔진에 따라 다름)
            "optional_sources": {"pg_stat_wal": "OK" | "UNAVAILABLE: pg_stat_wal: ..."},
            "optional_unavailable": {"pg_stat_wal": "UNAVAILABLE: pg_stat_wal: ..."},
            "queries_executed": 5,
            "max_queries": 5,
            "status": "OK" | "PARTIAL" | "NO_DATA"
        }
    """
    recovery_query = "SELECT pg_is_in_recovery() AS in_recovery"

    # 함수명은 아래 두 리터럴에서만 온다(호출자 입력이 아니다). 한 행의 LSN 과 누적
    # 오프셋이 같은 표본이어야 하므로 LSN 함수를 세 번 호출하지 않고 OFFSET 0 서브셀렉트
    # (subquery pullup 방지)로 한 번만 읽는다 — 이 계약의 '단일 표본' 과 맞춘다.
    # pg_walfile_name() 은 복구 중 실행이 금지되어(PG17 xlogfuncs.c: RecoveryInProgress()
    # -> sqlstate 55000) standby 에서는 SQL 에 넣지 않는다. 파일명을 추정하지 않고 NULL 로
    # 두며 LSN·누적 오프셋 행 전체가 실패하지 않게 한다.
    def _lsn_query(lsn_function: str, include_wal_file: bool) -> str:
        wal_file_expr = "pg_walfile_name(s.lsn)" if include_wal_file else "NULL::text"
        return _fill_sql_template("""
        SELECT
            s.lsn AS current_lsn,
            {wal_file} AS current_wal_file,
            pg_wal_lsn_diff(s.lsn, '0/0'::pg_lsn)::bigint AS total_wal_lsn_offset_bytes,
            pg_size_pretty(pg_wal_lsn_diff(s.lsn, '0/0'::pg_lsn)) AS total_wal_generated
        FROM (SELECT {fn}() AS lsn OFFSET 0) AS s
        """, fn=lsn_function, wal_file=wal_file_expr)

    # pg_ls_waldir() 는 Aurora PostgreSQL 에서 지원되지 않는다(함수 부재/권한 거부).
    waldir_query = """
        SELECT
            count(*) AS wal_files_count,
            sum(size)::bigint AS wal_total_bytes
        FROM pg_ls_waldir()
    """

    settings_query = """
        SELECT name, setting, unit
        FROM pg_settings
        WHERE name IN ('wal_level', 'max_wal_size', 'min_wal_size',
                       'checkpoint_completion_target', 'checkpoint_timeout')
        ORDER BY name
    """

    # pg_stat_wal (PG14+): WAL 생성량·FPI·버퍼 포화 카운터. PG18 에서 제거된
    #   wal_write/wal_sync(_time) 컬럼은 고르지 않는다(PG18 release notes: "Remove read/sync
    #   columns from pg_stat_wal"). 뷰가 없거나(PG13 이하) pg_stat_get_wal() 미지원(Aurora)
    #   이면 이 조회만 실패하고, 실패는 사유 상태로 남는다.
    stat_wal_query = """
        SELECT wal_records, wal_fpi, wal_bytes, wal_buffers_full, stats_reset
        FROM pg_stat_wal
    """

    conn = _get_db_connection("readonly")
    wal_info: dict = {}
    sources: dict = {}
    optional_sources: dict = {}
    settings = None
    queries = 0
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            rows, sources["recovery_state"] = _read_rows(cur, "pg_is_in_recovery", recovery_query)
            queries += 1
            in_recovery = None
            if rows is None:
                _rollback_after_failed_probe(conn)
            elif rows:
                flag = rows[0].get("in_recovery")
                in_recovery = flag if isinstance(flag, bool) else None
            # 복구 상태를 모르면 primary 함수로 읽고, 실패는 상태로 남긴다(추측 0 없음).
            lsn_function = "pg_last_wal_replay_lsn" if in_recovery else "pg_current_wal_lsn"
            wal_info["in_recovery"] = in_recovery
            wal_info["lsn_source"] = lsn_function

            include_wal_file = not in_recovery
            rows, sources["wal_lsn"] = _read_rows(
                cur, lsn_function, _lsn_query(lsn_function, include_wal_file))
            queries += 1
            if rows is None:
                _rollback_after_failed_probe(conn)
            row = rows[0] if rows else {}
            for key in ("current_lsn", "current_wal_file",
                        "total_wal_lsn_offset_bytes", "total_wal_generated"):
                wal_info[key] = row.get(key)
            if not include_wal_file:
                # 복구 중에는 파일명 함수를 부르지 않았다 — 없는 값을 추정하지 않는다.
                wal_info["current_wal_file_unavailable"] = (
                    "STANDBY_RECOVERY_PG_WALFILE_NAME_FORBIDDEN_55000")
            if sources["wal_lsn"] == "OK" and wal_info.get("current_lsn") is None:
                wal_info["current_lsn_unavailable"] = (
                    "STANDBY_REPLAY_LSN_NOT_OBSERVED_NULL" if in_recovery
                    else "LSN_NULL_FROM_SOURCE")

            rows, sources["wal_directory"] = _read_rows(cur, "pg_ls_waldir", waldir_query)
            queries += 1
            if rows is None:
                # 실패한 프로브 뒤에 같은 연결로 설정을 더 읽는다 — autocommit 이 아니면
                # 서버 트랜잭션이 aborted 로 남아 아래 설정 조회까지 거부된다.
                _rollback_after_failed_probe(conn)
            row = rows[0] if rows else {}
            wal_info["wal_files_count"] = row.get("wal_files_count")
            wal_info["wal_total_bytes"] = row.get("wal_total_bytes")

            rows, sources["settings"] = _read_rows(cur, "pg_settings", settings_query)
            queries += 1
            if rows is None:
                _rollback_after_failed_probe(conn)
            else:
                settings = {row["name"]: "{} {}".format(row.get("setting"), row.get("unit") or "").strip()
                            for row in rows if row.get("name")}

            # 다섯 번째 조회. 실패는 값 0 이 아니라 None + 사유로 남긴다 — 버전/엔진/권한에
            #   따라 없는 소스를 '0 건'으로 적으면 뒤의 판정이 그것을 실측으로 쓴다.
            rows, optional_sources["pg_stat_wal"] = _read_rows(cur, "pg_stat_wal", stat_wal_query)
            queries += 1
            if rows is None:
                _rollback_after_failed_probe(conn)
                wal_info["pg_stat_wal"] = None
                wal_info["pg_stat_wal_unavailable"] = "PG_STAT_WAL_QUERY_FAILED"
            elif not rows:
                # 조회는 성공했지만 행이 없다 — 읽은 값이 없으므로 OK 로 남기지 않는다.
                optional_sources["pg_stat_wal"] = "UNAVAILABLE: pg_stat_wal: NO_ROW_OBSERVED"
                wal_info["pg_stat_wal"] = None
                wal_info["pg_stat_wal_unavailable"] = "PG_STAT_WAL_NO_ROW_OBSERVED"
            else:
                wal_info["pg_stat_wal"] = {
                    key: rows[0].get(key) for key in
                    ("wal_records", "wal_fpi", "wal_bytes", "wal_buffers_full", "stats_reset")}
    finally:
        conn.close()

    # 측정값이 아닌 것(None/비수치/bool)은 0 MB 로 바꾸지 않는다. '소스 부재'를 0 사용량
    # 으로 적으면 뒤의 판정이 그것을 실측으로 쓴다. 실제로 측정된 0 은 0 으로 남는다.
    wal_bytes = wal_info.get("wal_total_bytes")
    if isinstance(wal_bytes, bool) or not isinstance(wal_bytes, (int, float)):
        wal_info["wal_total_size_mb"] = None
    else:
        wal_info["wal_total_size_mb"] = round(wal_bytes / (1024 * 1024), 1)

    # 누적 오프셋과 생성률을 다른 키로 분리한다 — 단일 표본으로는 률을 만들 수 없다.
    wal_info["total_wal_generated_scope"] = "CUMULATIVE_LSN_OFFSET_SINGLE_SAMPLE"
    wal_info["wal_generation_rate_bytes_per_sec"] = None
    wal_info["wal_generation_rate_unavailable"] = "SINGLE_LSN_SAMPLE_NO_RATE"

    unavailable = {name: state for name, state in sources.items() if state != "OK"}
    if not unavailable:
        status = "OK"
    elif len(unavailable) == len(sources):
        status = "NO_DATA"
    else:
        status = "PARTIAL"

    # pg_stat_wal 은 핵심 네 소스와 분리해 공시한다 — 가용성이 PG 버전·Aurora 지원 여부에
    # 따라 갈리므로 status(OK/PARTIAL/NO_DATA) 계약을 이 조회로 바꾸지 않는다.
    optional_unavailable = {name: state for name, state in optional_sources.items() if state != "OK"}
    role_evidence = {
        "source": "pg_is_in_recovery",
        "in_recovery": wal_info.get("in_recovery"),
        "status": sources.get("recovery_state"),
        "note": (
            "Use the observed pg_is_in_recovery value and, for Aurora, the current "
            "DescribeDBClusters writer. A failed WAL probe is not evidence of a reader "
            "or of a writer/reader routing error."
        ),
    }
    compatibility_notes = []
    if sources.get("wal_lsn", "OK") != "OK":
        wal_info["current_lsn_unavailable"] = "WAL_PROBE_QUERY_FAILED"
        compatibility_notes.append(
            "The LSN probe combines the selected LSN function with pg_wal_lsn_diff, "
            "pg_size_pretty and, outside recovery, pg_walfile_name. Its error does not "
            "identify which function failed. Aurora may not support every WAL function; "
            "SQLSTATE 55000 alone must not be interpreted as recovery or a reader. "
            "Missing LSN data remains unknown."
        )

    return {
        "wal_info": wal_info,
        "role_evidence": role_evidence,
        "compatibility_notes": compatibility_notes,
        "settings": settings,
        "sources": sources,
        "unavailable": unavailable,
        "optional_sources": optional_sources,
        "optional_unavailable": optional_unavailable,
        "queries_executed": queries,
        "max_queries": _WAL_STATUS_MAX_QUERIES,
        "status": status,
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
    """
    datetime/Decimal 등을 JSON 안전 값으로 변환 (증거 JSON 용).

    NaN/Inf 와 JSON 범위를 넘는 거대 정수는 '측정값'이 아니라 '모르는 값'이므로
    None 으로 둔다. 0 으로 바꾸거나 str() 로 흘리면 뒤의 판정이 그것을 값으로 쓰고
    (예: 최대 경과시간 0 → 정상), 직렬화 단계에서 NaN 이 JSON 을 깨뜨린다.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if value.bit_length() <= 256 else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime.datetime) or isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        try:
            number = float(value)
        except (ValueError, OverflowError, decimal.InvalidOperation):
            return None
        return number if math.isfinite(number) else None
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


# 세션 목록·pg_stat_statements 의 쿼리 문자열은 "SET search_path TO <스키마>; SELECT ..." 처럼 앞에 스키마 설정이
# 붙어 오는 경우가 많다. 에이전트가 그대로 넘기면 다중 문장으로 거부되므로, 맨 앞의 search_path 설정 하나만 떼어
# 스키마 인자로 바꾼다. 스키마 이름은 식별자 형식만 허용하고 SQL 에는 psycopg2.sql.Identifier 로만 넣는다
_SEARCH_PATH_PREFIX = re.compile(r"^\s*SET\s+(?:SESSION\s+|LOCAL\s+)?search_path\s*(?:TO|=)\s*"
                                 r"\"?([A-Za-z_][A-Za-z0-9_]{0,62})\"?\s*;\s*", re.IGNORECASE)
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def split_search_path(sql: str, schema: str = "") -> tuple[str, str]:
    """(본문 SQL, 스키마). 앞의 'SET search_path TO x;' 를 떼어 스키마로. 명시한 schema 인자가 우선."""
    m = _SEARCH_PATH_PREFIX.match(sql or "")
    if m:
        sql = sql[m.end():]
        schema = schema or m.group(1)
    return sql, schema


@tool
def explain_query(sql: str, schema: str = "") -> dict:
    """
    EXPLAIN (plan only)을 실행합니다. 쿼리를 실행하지 않습니다.

    Evidence Chain의 'Execution Plan' 단계에서 사용합니다.
    실행 계획을 분석하여 Seq Scan, Sort, Hash Join 등 비효율을 찾습니다.

    주의: 이 도구는 쿼리를 실행하지 않으므로 자동 허용됩니다.
    실제 실행 통계가 필요하면 explain_analyze_query를 사용하세요 (승인 필요).

    Args:
        sql: 분석할 SQL 문 (SELECT만 허용). 앞에 붙은 'SET search_path TO <스키마>;' 하나는 schema 로 처리
        schema: 테이블 이름을 찾을 스키마 (선택, 예: workshop_01)

    Returns:
        실행 계획 (JSON 형태)
    """
    sql, schema = split_search_path(sql, schema)
    if schema and not _SCHEMA_RE.match(schema):
        return {"error": "schema 는 식별자 형식이어야 합니다 (영문·숫자·밑줄)"}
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
            if schema:
                # 연결은 호출마다 새로 열고 닫으므로 세션 설정이 다른 호출에 남지 않는다 (autocommit 이라 SET LOCAL 은 무효)
                cur.execute(_pg_search_path_stmt(schema))
            cur.execute(explain_sql)
            plan = cur.fetchone()[0]
    except psycopg2.Error as e:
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
        **({"schema": schema} if schema else {}),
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


# ---- residual 복구 병합 (add-only, 기존 정의 미변경) ----

import hashlib

import math

try:
    from tools import pg_native_bounded as _pg_native
except ImportError:
    import pg_native_bounded as _pg_native

@tool
def get_pg_relation_catalog_evidence(target_relation_oid: int) -> dict:
    """Read bounded vacuum/index/sequence catalog facts for one current-database relation OID."""
    try:
        target_relation_oid = _require_int("target_relation_oid", target_relation_oid, 1, 4294967295)
    except _InvalidInput as exc:
        return _invalid_input_result(exc, {"target": None, "sources": {}})
    try:
        conn = _get_db_connection("readonly")
    except Exception as exc:
        return {"collection_status": "ERROR", "error_code": "CONNECTION_FAILED",
                "source_status": {"connection": _error_tag(exc)}}
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            timeout_status = _set_statement_timeout(cur, _PG_DIAG_TIMEOUT_MS)
            if not _timeout_enforced(timeout_status):
                return {"collection_status": "BLOCKED", "statement_timeout_status": timeout_status}
            try:
                cur.execute("SET lock_timeout = 250")
            except Exception as exc:
                return {"collection_status": "BLOCKED", "error_code": "LOCK_BUDGET_NOT_SET",
                        "source_status": {"lock_timeout": _error_tag(exc)}}
            try:
                from tools import pg_native_relation_context
            except ImportError:
                import pg_native_relation_context
            result = pg_native_relation_context.collect(cur, target_relation_oid, _read_rows)
            result["statement_timeout_status"] = timeout_status
            result["budgets"] = {"statement_timeout_ms": _PG_DIAG_TIMEOUT_MS,
                                 "lock_timeout_ms": 250, "selected_relation_count": 1}
            return result
    finally:
        conn.close()

_PG_DIAG_TIMEOUT_MS = 5000              # 세션/락 조회 DB 측 statement timeout

_PG_PLAN_TIMEOUT_MS = 3000              # EXPLAIN(GENERIC_PLAN) DB 측 statement timeout

_PG_PLAN_SQL_CHARS = 2048               # 마스킹된 쿼리 텍스트 최대 길이

_PG_PLAN_MIN_VERSION_NUM = 160000       # GENERIC_PLAN 은 PG16+

_PG_PLAN_EXPR_KEYS = (
    "Filter", "Index Cond", "Recheck Cond", "Join Filter", "Hash Cond", "Merge Cond",
    "TID Cond", "One-Time Filter", "Output", "Sort Key", "Group Key", "Presorted Key",
    "Function Call", "Table Function Call", "Conflict Filter", "Cache Key", "Repeatable Seed",
    "Run Condition", "Order By", "Partial Mode", "Params Evaluated", "Subplans Removed",
)

def _set_statement_timeout(cur, timeout_ms):
    """
    DB 측 statement_timeout 을 건다. 적용 여부를 상태로 그대로 돌려준다.

    파라미터 그룹/권한 정책에 따라 read-only 세션의 SET 이 거부될 수 있다. 그 사실을
    '제한 적용됨'으로 포장하면 비용 보호가 있다고 오해하게 되므로 상태를 숨기지 않는다.
    호출자는 _timeout_enforced() 로 확인하고, 적용되지 않으면 조회를 하지 않는다
    (fail-closed — 아래 _timeout_blocked 참고).
    """
    try:
        cur.execute(_pg_timeout_sql("statement_timeout", timeout_ms))
        return "OK"
    except Exception as exc:  # noqa: BLE001
        return "NOT_SET: {}".format(_error_tag(exc))

def _timeout_enforced(timeout_status):
    """서버측 시간 상한이 실제로 걸렸는가. 'NOT_SET' 은 보호가 없는 상태다."""
    return timeout_status == "OK"

def _timeout_blocked(timeout_status):
    """
    fail-closed 상태 문자열.

    클라이언트 타임아웃은 이미 서버에서 돌고 있는 쿼리를 멈추지 못한다. 따라서
    서버측 상한을 못 걸면 '수집했지만 보호 없음'이 아니라 '수집하지 않음'으로 끝낸다.
    """
    return "BLOCKED: statement_timeout_not_enforced ({})".format(timeout_status)

class _InvalidInput(Exception):
    """호출 인자가 수집 범위를 바꾸는데 타입/범위가 보장되지 않을 때."""

    def __init__(self, field, reason):
        super().__init__("{}: {}".format(field, reason))
        self.field = field
        self.reason = reason

def _require_bool(name, value):
    """bool 만 허용. 문자열/숫자 truthiness 로 수집 범위가 조용히 바뀌는 것을 막는다."""
    if value is True or value is False:
        return value
    raise _InvalidInput(name, "bool 만 허용한다('false' 같은 문자열의 truthiness 로 "
                              "수집 범위를 바꾸지 않는다)")

def _require_int(name, value, minimum, maximum):
    """유한 정수만 허용. NaN/Inf/bool/소수/문자열은 거부한다."""
    if isinstance(value, bool):
        raise _InvalidInput(name, "bool 은 정수 인자로 허용하지 않는다")
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise _InvalidInput(name, "유한한 정수만 허용한다(NaN/Inf/소수 거부)")
        number = int(value)
    else:
        raise _InvalidInput(name, "정수만 허용한다")
    if number < minimum or number > maximum:
        raise _InvalidInput(name, "허용 범위 {}..{}".format(minimum, maximum))
    return number

def _require_text(name, value, max_chars):
    """문자열만 허용하고 길이 상한을 둔다. None/빈 값은 빈 문자열로 통일한다."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _InvalidInput(name, "문자열만 허용한다")
    if len(value) > max_chars:
        raise _InvalidInput(name, "최대 {}자".format(max_chars))
    return value

def _invalid_input_result(exc, extra=None):
    """입력 거부를 '0건 정상'이 아니라 INVALID_INPUT 으로 돌려준다."""
    result = {
        "collection_status": "INVALID_INPUT",
        "error": "{}: {}".format(exc.field, exc.reason),
        "invalid_field": exc.field,
        "observed_at": _jsonable(datetime.datetime.now(datetime.timezone.utc)),
    }
    if extra:
        result.update(extra)
    return result

def _sanitize_plan(node):
    """
    실행계획 JSON 에서 식 문자열을 마스킹한다 (리터럴 유출 방지, fail-closed).

    GENERIC_PLAN 은 파라미터를 $n 으로 두지만, 질의문에 직접 적힌 상수는 계획의 Filter/
    Index Cond 에 그대로 나타난다. 숫자 비용/행 추정치는 그대로 둔다(민감정보 아님).
    """
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key in _PG_PLAN_EXPR_KEYS:
                if isinstance(value, str):
                    out[key] = _mask_sql_literals(value, _PG_PLAN_SQL_CHARS)
                elif isinstance(value, list):
                    out[key] = [_mask_sql_literals(v, _PG_PLAN_SQL_CHARS) if isinstance(v, str)
                                else _sanitize_plan(v) for v in value]
                else:
                    out[key] = _sanitize_plan(value)
            else:
                out[key] = _sanitize_plan(value)
        return out
    if isinstance(node, list):
        return [_sanitize_plan(v) for v in node]
    return _jsonable(node)

def _read_plan_rows(cur, query):
    """
    EXPLAIN (FORMAT JSON) 결과만 따로 읽는다.

    _read_rows 는 증거 JSON 용으로 모든 값을 _jsonable 로 정규화하는데, 그 과정에서
    json 타입(dict/list)이 str() 로 바뀌어 계획을 다시 해석할 수 없게 된다. 계획은
    구조 그대로 받아 마스킹/지문 계산에 써야 하므로 원형을 유지한 채 읽는다.
    """
    try:
        cur.execute(query)
        return [dict(r) for r in cur.fetchall()], "OK"
    except Exception as exc:  # noqa: BLE001 — 상태로 보고하기 위해 포괄 처리
        return None, "UNAVAILABLE: EXPLAIN(GENERIC_PLAN): {}".format(_error_tag(exc))

def _plan_shape(node, acc=None, depth=0):
    """계획의 '형태'만 추출: (노드타입, 대상관계/인덱스) 경로 + 스캔 유형 카운트."""
    if acc is None:
        acc = {"path": [], "node_counts": {}, "relations": set(), "max_depth": 0}
    if isinstance(node, dict):
        ntype = node.get("Node Type")
        if ntype:
            acc["path"].append("{}:{}".format(depth, ntype))
            acc["node_counts"][ntype] = acc["node_counts"].get(ntype, 0) + 1
            acc["max_depth"] = max(acc["max_depth"], depth)
            for key in ("Relation Name", "Index Name"):
                if node.get(key):
                    acc["relations"].add(str(node[key]))
        for key, value in node.items():
            if key in ("Plans", "Plan"):
                _plan_shape(value, acc, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _plan_shape(item, acc, depth)
    return acc

@tool
def get_pg_generic_plan_evidence(queryid: str = "", sql: str = "", dbid: int = 0,
                                 userid: int = 0, toplevel: str = "") -> dict:
    """
    Top SQL 의 실행계획을 '실행 없이' 캡처합니다 (EXPLAIN GENERIC_PLAN, PG16+, 읽기 전용).

    2026-10-25 보완 (PG-014/PG-057/PG-060):
    pg_stat_statements 의 정규화 쿼리는 $1 파라미터를 포함해 일반 EXPLAIN 이 실패한다.
    PG16 의 GENERIC_PLAN 은 파라미터 바인딩 없이 계획만 만들어 주므로, 상시 집계만 있던
    Top SQL 에 '어떤 계획이 선택되는가'라는 근거를 붙일 수 있다. 쿼리를 실행하지 않으므로
    EXPLAIN ANALYZE 와 달리 승인 대상이 아니다.

    확정하지 않는 것:
    - GENERIC_PLAN 은 파라미터 값에 따라 달라지는 custom plan 이 아니다. 실제 느린 실행이
      이 계획이었다고 단정할 수 없다(플랜 이력 보존은 미구현 — 저장소 배선 필요).
    - 계획만으로 원인·수정 비용을 확정하지 않는다. 인덱스 생성/변경 권고는 별도 승인 경로다.

    Args:
        queryid: pg_stat_statements.queryid (문자열로 전달; 64bit 값 정밀도 보호).
            지정하면 해당 항목의 정규화 쿼리 텍스트로 계획을 만든다.
        sql: queryid 대신 직접 분석할 단일 읽기 전용 SQL. 둘 다 비면 오류를 돌려준다.

    Returns:
        계획 증거 JSON (마스킹된 쿼리 텍스트, 마스킹된 계획, 계획 지문, 노드 요약, 수집 상태)
    """
    started = time.time()
    result = {
        "observed_at": _jsonable(datetime.datetime.now(datetime.timezone.utc)),
        "collection_status": "UNKNOWN",
        "queryid": str(queryid) if queryid else None,
        "statement_source": "pg_stat_statements" if queryid else ("caller" if sql else None),
        "statement_masked": None,
        "statement_stats": None,
        "plan": None,
        "plan_fingerprint": None,
        "fingerprint_scope": "shape_only_not_context_or_performance_equivalence",
        "diagnostic_context": None,
        "observation_window": None,
        "plan_node_counts": None,
        "plan_relations": None,
        "plan_max_depth": None,
        "server_version_num": None,
        "generic_plan_supported": None,
        "executed_query": False,
        "limits": {
            "statement_timeout_ms": _PG_PLAN_TIMEOUT_MS,
            "statement_timeout_status": "NOT_COLLECTED",
            "sql_chars": _PG_PLAN_SQL_CHARS,
            "sql_handling": ("쿼리 텍스트와 계획 내 식은 마스킹해 반환하며 원문은 반환하지 않는다"),
            "note": "설계 제한값이며 부하 측정값이 아니다",
        },
        "source_status": {},
        "remaining_limitations": [
            "GENERIC_PLAN 은 파라미터 비의존 계획이며 실제 실행 계획(custom plan)과 다를 수 있다",
            "Plan history is not persisted; compare composite identity and context, never queryid/shape alone",
            "Diagnostic role/search_path/settings may differ from workload; no role impersonation is performed",
            "Counters are cumulative; reset age does not establish a per-query observation window",
            "PG16 미만에서는 GENERIC_PLAN 자체가 없어 이 경로는 NOT_SUPPORTED 로 끝난다",
        ],
        "safety": {"mode": "report_only", "performed_writes": False},
    }

    try:
        queryid = _require_text("queryid", queryid, 32)
        sql = _require_text("sql", sql, 100000)
        dbid = _require_int("dbid", dbid, 0, 4294967295)
        userid = _require_int("userid", userid, 0, 4294967295)
        toplevel = _require_text("toplevel", toplevel, 5)
    except _InvalidInput as exc:
        result["collection_status"] = "INVALID_INPUT"
        result["error"] = "{}: {}".format(exc.field, exc.reason)
        result["invalid_field"] = exc.field
        return result

    if toplevel not in ("", "true", "false") or (queryid and sql):
        result["collection_status"] = "INVALID_INPUT"
        result["error"] = "Choose queryid or sql; toplevel must be empty, true or false"
        return result

    if not queryid and not sql:
        result["collection_status"] = "INVALID_INPUT"
        result["error"] = "queryid 또는 sql 중 하나는 필요하다"
        return result

    if queryid:
        qid = str(queryid).strip()
        # queryid 는 숫자(음수 가능)만 허용 — 조회 파라미터로만 쓰되 입력 자체를 먼저 검증한다.
        if not re.fullmatch(r"-?\d{1,20}", qid):
            result["collection_status"] = "INVALID_INPUT"
            result["error"] = "queryid 형식 오류(부호 있는 정수 문자열만 허용)"
            return result

    conn = None
    try:
        conn = _get_db_connection("readonly")
    except Exception as exc:  # noqa: BLE001
        result["source_status"]["connection"] = "ERROR: {}".format(_error_tag(exc))
        result["collection_status"] = "ERROR"
        result["error_code"] = "CONNECTION_FAILED"
        return result

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            timeout_status = _set_statement_timeout(cur, _PG_PLAN_TIMEOUT_MS)
            result["limits"]["statement_timeout_status"] = timeout_status
            if not _timeout_enforced(timeout_status):
                # fail-closed: 계획 생성(GENERIC_PLAN)도 서버측 시간 상한 없이 실행하지 않는다.
                result["collection_status"] = "BLOCKED"
                result["error"] = _timeout_blocked(timeout_status)
                return result

            ver_rows, ver_status = _read_rows(
                cur, "server_version_num",
                "SELECT current_setting('server_version_num')::int AS v")
            result["source_status"]["server_version_num"] = ver_status
            version_num = (ver_rows[0].get("v") if ver_rows else None)
            result["server_version_num"] = version_num
            if version_num is None:
                result["generic_plan_supported"] = None
            else:
                result["generic_plan_supported"] = version_num >= _PG_PLAN_MIN_VERSION_NUM

            context_rows, context_status = _read_rows(cur, "plan_context", """
                SELECT (SELECT oid FROM pg_database WHERE datname = current_database()) AS dbid,
                       current_database() AS database_name, current_user AS diagnostic_role,
                       current_setting('search_path') AS search_path,
                       current_setting('work_mem') AS work_mem,
                       current_setting('plan_cache_mode', true) AS plan_cache_mode,
                       current_setting('enable_seqscan') AS enable_seqscan,
                       current_setting('enable_indexscan') AS enable_indexscan,
                       current_setting('random_page_cost') AS random_page_cost,
                       current_setting('effective_cache_size') AS effective_cache_size,
                       clock_timestamp() AS observed_at
            """)
            result["source_status"]["diagnostic_context"] = context_status
            result["diagnostic_context"] = context_rows[0] if context_rows else None
            statement = sql
            if queryid:
                ext_rows, ext_status = _read_rows(
                    cur, "pg_extension(pg_stat_statements)",
                    "SELECT 1 AS present FROM pg_extension WHERE extname = 'pg_stat_statements'")
                result["source_status"]["pg_stat_statements_extension"] = ext_status
                if ext_rows is not None and not ext_rows:
                    result["collection_status"] = "NOT_AVAILABLE"
                    result["error"] = "pg_stat_statements extension is not installed"
                    return result
                rows, stat_status = _read_rows(
                    cur, "pg_stat_statements",
                    """
                    SELECT queryid::text AS queryid, dbid, userid,
                           (to_jsonb(pss)->>'toplevel')::boolean AS toplevel,
                           query AS statement, calls,
                           total_exec_time AS total_exec_time_ms,
                           mean_exec_time AS mean_exec_time_ms, rows,
                           clock_timestamp() AS observed_at
                    FROM pg_stat_statements pss
                    WHERE queryid::text = %s
                      AND (%s = 0 OR dbid = %s::oid)
                      AND (%s = 0 OR userid = %s::oid)
                      AND (%s = '' OR to_jsonb(pss)->>'toplevel' = %s)
                    ORDER BY total_exec_time DESC
                    LIMIT 2
                    """, (str(queryid).strip(), dbid, dbid, userid, userid, toplevel, toplevel))
                result["source_status"]["pg_stat_statements"] = stat_status
                if rows is None:
                    result["collection_status"] = "UNKNOWN"
                    return result
                if not rows:
                    result["collection_status"] = "NO_DATA"
                    result["error"] = "queryid not found in pg_stat_statements (리셋/미집계 가능)"
                    return result
                if len(rows) != 1:
                    result["collection_status"] = "BLOCKED"
                    result["error"] = "AMBIGUOUS_QUERY_ID: specify dbid, userid and toplevel"
                    return result
                row = dict(rows[0])
                context = result["diagnostic_context"] or {}
                if row.get("dbid") is None or context.get("dbid") != row["dbid"]:
                    result["collection_status"] = "BLOCKED"
                    result["error"] = "QUERY_DATABASE_NOT_CONFIRMED: bind a connection to the query database"
                    return result
                result["query_identity"] = {k: row.get(k) for k in ("dbid", "userid", "queryid", "toplevel")}
                result["workload_defaults"] = _pg_native._identity_context.workload_defaults(
                    cur, row.get("dbid"), row.get("userid"), _read_rows)
                statement = row.pop("statement", None)
                result["statement_stats"] = {k: _jsonable(v) for k, v in row.items()}

            if not statement:
                result["collection_status"] = "NO_DATA"
                result["error"] = "분석할 쿼리 텍스트가 없다(권한에 따라 query 가 가려질 수 있다)"
                return result

            result["statement_masked"] = _mask_sql_literals(statement, _PG_PLAN_SQL_CHARS)

            try:
                check_sql_injection(statement)
            except ValueError:
                result["collection_status"] = "REJECTED"
                result["error"] = "SQL 안전성 검증 실패 — 계획을 생성하지 않았다"
                return result
            verdict = validate_single_read_query(statement)
            if not verdict.get("safe"):
                result["collection_status"] = "REJECTED"
                result["error"] = "단일 읽기 전용 SELECT/WITH 만 계획 생성 대상이다"
                result["reason"] = verdict.get("reason")
                return result

            if result["generic_plan_supported"] is not True:
                result["collection_status"] = "NOT_SUPPORTED"
                result["error"] = ("EXPLAIN (GENERIC_PLAN) 은 PG16+ 전용이다 "
                                   "(버전 미확인 시에도 실행하지 않는다)")
                return result

            # GENERIC_PLAN: 파라미터 바인딩 없이 계획만 생성한다 (ANALYZE 아님 = 실행 없음).
            plan_rows, plan_status = _read_plan_rows(
                cur, "EXPLAIN (FORMAT JSON, GENERIC_PLAN, COSTS) " + statement)
            result["source_status"]["explain"] = plan_status
            if plan_rows is None:
                result["collection_status"] = "UNKNOWN"
                return result
            raw_plan = None
            if plan_rows:
                first = dict(plan_rows[0])
                raw_plan = next(iter(first.values()), None)
            if raw_plan is None:
                result["collection_status"] = "NO_DATA"
                return result
            if isinstance(raw_plan, str):
                try:
                    raw_plan = json.loads(raw_plan)
                except Exception:  # noqa: BLE001
                    result["collection_status"] = "UNKNOWN"
                    result["error"] = "계획 JSON 파싱 실패"
                    return result

            shape = _plan_shape(raw_plan)
            result["plan"] = _sanitize_plan(raw_plan)
            result["plan_node_counts"] = shape["node_counts"]
            result["plan_relations"] = sorted(shape["relations"])
            result["plan_max_depth"] = shape["max_depth"]
            result["plan_fingerprint"] = hashlib.sha256(
                "|".join(shape["path"] + sorted(shape["relations"])).encode("utf-8")
            ).hexdigest()
            result["collection_status"] = ("OK" if result["diagnostic_context"]
                                           and result.get("workload_defaults", {"status": "OK"})["status"] == "OK"
                                           else "PARTIAL")
    finally:
        conn.close()
        result["collection_duration_ms"] = int((time.time() - started) * 1000)

    return result
