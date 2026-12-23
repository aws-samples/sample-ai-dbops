"""
PostgreSQL Action Tools (쓰기 작업) — Aurora PostgreSQL / RDS PostgreSQL 공용

Aurora PostgreSQL 및 RDS PostgreSQL 모두에서 동작합니다.
CREATE INDEX CONCURRENTLY, VACUUM, ANALYZE, REINDEX CONCURRENTLY 등은
Aurora/RDS/EC2 PostgreSQL 모두 동일하게 지원됩니다.

action_secret_arn을 사용하여 제한된 쓰기 권한으로 실행됩니다.

보안:
- psycopg2.sql.Identifier 사용 (f-string SQL 조합 금지)
- 사전 검증: 존재 여부, 중복 확인
- VACUUM FULL, KILL_SESSION은 REQUIRES_APPROVAL 반환
"""

import os
import json
from typing import Optional

import boto3
import psycopg2
import psycopg2.extras
import psycopg2.sql as sql
import yaml
from strands import tool

from security.sql_validator import validate_identifier
from security.action_guard import GuardError, require_action_allowed, resolve_credential, verify_connected_host, _release_action_lock, _extend_action_lock
from security.action_report import post_action_report  # 자동 조치 사후 상세 리포트(로컬 durable)


# 테이블 단위 유지보수 명령 — 명령 골격은 이 고정 목록에서만 고르고 식별자는 sql.Identifier 로 인용한다.
_TABLE_MAINTENANCE_SQL = {
    "ANALYZE": "ANALYZE {schema}.{table}",
    "VACUUM_ANALYZE": "VACUUM ANALYZE {schema}.{table}",
}


def _table_maintenance_stmt(action: str, schema: str, table: str) -> sql.Composed:
    """ANALYZE / VACUUM ANALYZE 문. 식별자는 validate_identifier 후 sql.Identifier 로만 넣는다."""
    validate_identifier(schema)
    validate_identifier(table)
    return sql.SQL(_TABLE_MAINTENANCE_SQL[action]).format(
        schema=sql.Identifier(schema),
        table=sql.Identifier(table),
    )


def _reindex_concurrently_stmt(index_name: str, schema: str = "") -> sql.Composed:
    """REINDEX INDEX CONCURRENTLY 문. 식별자는 validate_identifier 후 sql.Identifier 로만 넣는다."""
    validate_identifier(index_name)
    if schema:
        validate_identifier(schema)
    return sql.SQL("REINDEX INDEX CONCURRENTLY {idx}").format(
        idx=sql.Identifier(schema, index_name) if schema else sql.Identifier(index_name),
    )


def _get_action_connection() -> psycopg2.extensions.connection:
    """
    Action용 DB 연결을 생성합니다.

    Returns:
        psycopg2 connection (autocommit 모드)
    """
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "db_config.yaml"), "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    # AUDIT A02: 고정 Secret 대신 사건 대상 DB에 결속된 credential
    _cred = resolve_credential("postgresql", "action")
    secret_arn = _cred["secret_arn"]
    conn_config = config["connection"]

    # Secrets Manager에서 자격증명 조회
    sm_client = boto3.client("secretsmanager")
    secret_value = sm_client.get_secret_value(SecretId=secret_arn)
    secret = json.loads(secret_value["SecretString"])

    verify_connected_host(_cred, secret.get("host", ""))

    conn = psycopg2.connect(
        host=secret["host"],
        port=secret.get("port", 5432),
        dbname=_cred.get("dbname") or secret.get("dbname", "postgres"),     # 대상에 정한 데이터베이스가 먼저다
        user=secret["username"],
        password=secret["password"],
        connect_timeout=conn_config.get("connect_timeout_sec", 5),
        options=f"-c statement_timeout={conn_config.get('statement_timeout_ms', 10000)}",
    )

    # Action은 autocommit 필요 (CREATE INDEX CONCURRENTLY, VACUUM 등)
    conn.set_session(autocommit=True)
    return conn


# 유지보수 조치(ANALYZE/VACUUM/CREATE INDEX CONCURRENTLY/REINDEX CONCURRENTLY)의 statement_timeout.
#   - 진단 조회의 10초(db_config connection.statement_timeout_ms)·30초(진단 모듈)와 분리된 값이다.
#     큰 테이블에서는 10초를 넘겨 조치가 취소되고 INVALID 인덱스가 남는다.
#   - 0(무제한)으로 두면 Executor Lambda 상한(900초)을 넘겨 '결과 불명'이 된다 — 항상 유한값을 쓴다.
#   - 값의 출처는 Executor Lambda 환경변수 ACTION_STATEMENT_TIMEOUT_MS 다
#     (executor/template.yaml:92 ACTION_STATEMENT_TIMEOUT_MS: "600000", 같은 파일 Timeout: 900).
#     기존에 선언만 돼 있고 tools 가 읽지 않던 변수를 여기서 실제로 읽는다 — 템플릿에서 값을
#     바꾸면 네 조치에 그대로 전달된다.
#   - 기본 600000ms(10분)는 템플릿 선언값과 같고 Lambda 900초 안에서 정리·재시도 여유를 남긴다
#     (설계값, 측정값 아님).
MAINTENANCE_TIMEOUT_MS = 600_000
# 환경변수로만 조정 가능한 유한 범위. 범위 밖/비정수는 기본값으로 되돌린다(무제한 불가).
#   변수명은 피어 템플릿 선언명을 그대로 쓴다 — 새 이름을 만들지 않는다.
MAINTENANCE_TIMEOUT_ENV = "ACTION_STATEMENT_TIMEOUT_MS"
MAINTENANCE_TIMEOUT_MIN_MS = 1_000
MAINTENANCE_TIMEOUT_MAX_MS = 780_000


def _maintenance_timeout_ms() -> int:
    """유지보수 조치에 적용할 statement_timeout(ms). 항상 유한값을 돌려준다."""
    raw = os.environ.get(MAINTENANCE_TIMEOUT_ENV, "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return MAINTENANCE_TIMEOUT_MS
    if MAINTENANCE_TIMEOUT_MIN_MS <= value <= MAINTENANCE_TIMEOUT_MAX_MS:
        return value
    return MAINTENANCE_TIMEOUT_MS


def _set_maintenance_timeout(cur) -> int:
    """조치 SQL 직전에 유지보수 timeout 을 적용하고 적용값을 돌려준다."""
    timeout_ms = _maintenance_timeout_ms()
    cur.execute("SET statement_timeout = %s", (timeout_ms,))
    return timeout_ms


def _lease_seconds(timeout_ms: int) -> int:
    """적용된 statement_timeout(ms) 을 잠금 lease 가 덮어야 하는 초로 올림 변환한다."""
    return -(-int(timeout_ms) // 1000)


def _check_index_exists(cur, schema: str, index_name: str):
    """인덱스 존재 여부. R4: 실패한 CONCURRENTLY 가 남긴 INVALID 인덱스를 정상으로 보지 않는다.

    Returns: None(없음) | "VALID" | "INVALID"
    """
    cur.execute(
        """
        SELECT i.indisvalid
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname = %s
        """,
        (schema, index_name),
    )
    row = cur.fetchone()
    if row is None:
        return None
    valid = row[0] if not isinstance(row, dict) else row.get("indisvalid")
    return "VALID" if valid else "INVALID"


def _check_columns_exist(cur, schema: str, table: str, columns: list[str]) -> list[str]:
    """컬럼 존재 여부를 확인하고 누락된 컬럼 목록을 반환합니다."""
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        """,
        (schema, table),
    )
    # R5: RealDictCursor(dict 행)·tuple 행 모두 지원
    existing_columns = {(row["column_name"] if isinstance(row, dict) else row[0]) for row in cur.fetchall()}
    missing = [col for col in columns if col not in existing_columns]
    return missing


def _check_similar_indexes(cur, schema: str, table: str, columns: list[str]) -> list[dict]:
    """유사한 인덱스가 이미 있는지 확인합니다."""
    cur.execute(
        """
        SELECT
            indexname,
            indexdef
        FROM pg_indexes
        WHERE schemaname = %s AND tablename = %s
        """,
        (schema, table),
    )
    similar = []
    target_cols_set = set(columns)
    for row in cur.fetchall():
        # 인덱스 정의에서 컬럼이 포함되어 있는지 간단 검사
        # R5: RealDictCursor(dict 행)·tuple 행 모두 지원
        iname = row["indexname"] if isinstance(row, dict) else row[0]
        idef = row["indexdef"] if isinstance(row, dict) else row[1]
        indexdef = idef.lower()
        matches = sum(1 for col in columns if col.lower() in indexdef)
        if matches > 0:
            similar.append({
                "index_name": iname,
                "index_def": idef,
                "column_overlap": matches,
            })
    return similar


@tool
@post_action_report
def create_index(
    schema: str,
    table: str,
    columns: list[str],
    index_name: str,
    concurrently: bool = True,
    approval_id: str = "",
) -> dict:
    """
    인덱스를 생성합니다.

    psycopg2.sql.Identifier를 사용하여 안전하게 SQL을 구성합니다.
    사전 검증을 수행합니다: 인덱스 중복, 컬럼 존재, 유사 인덱스 확인.

    Args:
        schema: 스키마명 (예: "public")
        table: 테이블명 (예: "orders")
        columns: 인덱스 대상 컬럼 리스트 (예: ["customer_id", "created_at"])
        index_name: 생성할 인덱스명 (예: "idx_orders_customer_created")
        concurrently: CONCURRENTLY 옵션 사용 여부 (기본 True, 락 최소화)

    Returns:
        생성 결과:
        {
            "status": "SUCCESS" | "SKIPPED" | "ERROR",
            "index_name": "idx_orders_customer_created",
            "sql_executed": "CREATE INDEX CONCURRENTLY ...",
            "message": "..."
        }
    """
    # Identifier 검증
    validate_identifier(schema)
    validate_identifier(table)
    validate_identifier(index_name)
    for col in columns:
        validate_identifier(col)

    # AUDIT S01: 서버 측 조치 게이트 — report_only/정책/승인/대상/중복을 DB 연결 전에 강제
    try:
        _gate = require_action_allowed("postgresql", ("CREATE_INDEX_CONCURRENTLY" if concurrently else "CREATE_INDEX"), {"schema": schema, "table": table, "columns": list(columns), "index_name": index_name, "concurrently": concurrently}, approval_id=approval_id)
    except GuardError as _ge:
        return _ge.to_result("CREATE_INDEX_CONCURRENTLY" if concurrently else "CREATE_INDEX")

    # [PY-C6] 조치 SQL 미실행이 확정된 경로(연결 실패/사전검증 조기 반환)에서는 실행 잠금을 해제해
    #   쿨다운(기본 900s) 오점유를 막는다. 소유 토큰(lock_token)이 일치할 때만 해제한다.
    #   실제 조치 SQL(cur.execute(create_stmt)) 이후의 psycopg2.Error 는 '결과 불명'이므로 해제하지 않는다.
    _act = "CREATE_INDEX_CONCURRENTLY" if concurrently else "CREATE_INDEX"
    _lock_tok = _gate.get("lock_token", "")
    _tgt_id = _gate.get("db_identifier", "")
    try:
        conn = _get_action_connection()
    except Exception as _conn_err:
        _release_action_lock(_act, _tgt_id, _lock_tok)  # 연결 실패 = 조치 SQL 미실행 확정
        return {"status": "ERROR", "index_name": index_name,
                "reason": f"DB 연결 실패로 조치 미실행: {_conn_err}"}
    # 실제로 SET 이 성공한 값만 보고한다(SET 전에 실패하면 미적용 = None).
    timeout_ms = None
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # 사전 검증 1: 인덱스 이미 존재?
            _ix = _check_index_exists(cur, schema, index_name)
            if _ix == "INVALID":
                _release_action_lock(_act, _tgt_id, _lock_tok)  # 미실행 확정
                return {
                    "status": "INVALID_INDEX_EXISTS",
                    "index_name": index_name,
                    "reason": (f"Index '{index_name}' exists but is INVALID (이전 CONCURRENTLY 실패 잔존). "
                               f"'DROP INDEX CONCURRENTLY {schema}.{index_name}' 후 재시도 필요 — 승인 대상 조치"),
                }
            if _ix == "VALID":
                _release_action_lock(_act, _tgt_id, _lock_tok)  # 미실행 확정
                return {
                    "status": "SKIPPED",
                    "index_name": index_name,
                    "reason": f"Index '{index_name}' already exists in schema '{schema}'",
                }

            # 사전 검증 2: 컬럼 존재?
            missing_cols = _check_columns_exist(cur, schema, table, columns)
            if missing_cols:
                _release_action_lock(_act, _tgt_id, _lock_tok)  # 미실행 확정
                return {
                    "status": "ERROR",
                    "index_name": index_name,
                    "reason": f"Columns not found in {schema}.{table}: {missing_cols}",
                }

            # 사전 검증 3: 유사 인덱스?
            similar = _check_similar_indexes(cur, schema, table, columns)

            # SQL 구성 (psycopg2.sql.Identifier 사용)
            col_identifiers = sql.SQL(", ").join(
                [sql.Identifier(col) for col in columns]
            )

            if concurrently:
                create_stmt = sql.SQL(
                    "CREATE INDEX CONCURRENTLY {idx} ON {schema}.{table} ({columns})"
                ).format(
                    idx=sql.Identifier(index_name),
                    schema=sql.Identifier(schema),
                    table=sql.Identifier(table),
                    columns=col_identifiers,
                )
            else:
                create_stmt = sql.SQL(
                    "CREATE INDEX {idx} ON {schema}.{table} ({columns})"
                ).format(
                    idx=sql.Identifier(index_name),
                    schema=sql.Identifier(schema),
                    table=sql.Identifier(table),
                    columns=col_identifiers,
                )

            # 실행
            sql_text = create_stmt.as_string(conn)
            # R4: CONCURRENTLY 는 수십 분 걸릴 수 있어 기본 10초로는 취소된다. 다만 무제한(0)은
            #   Executor Lambda 상한(900초)을 넘겨 '결과 불명'을 만들므로 유한한 유지보수
            #   timeout 을 적용한다 — 취소되면 INVALID 인덱스가 남으므로 아래에서 사유로 알린다.
            if concurrently:
                timeout_ms = _set_maintenance_timeout(cur)
                # [R8-LOCK-004] SET 이 성공한 뒤, 적용된 timeout + 정리 여유를 덮도록 조치 잠금을
                #   한 번 연장한다(cooldown 설정은 바꾸지 않는다). 소유자·해시·미만료·축소금지
                #   조건이 실패하거나 응답이 불명이면 조치 SQL 을 보내지 않고 잠금도 해제하지 않는다.
                #   GuardError 는 psycopg2.Error 가 아니라 아래 except 에 걸리지 않지만, 여기서
                #   결과로 되돌리므로 finally 의 conn.close() 는 그대로 실행된다.
                try:
                    _lease = _extend_action_lock(_act, _tgt_id, _lock_tok,
                                                 _gate.get("params_hash", ""), _lease_seconds(timeout_ms))
                except GuardError as _lge:
                    return _lge.to_result(_act)
            cur.execute(create_stmt)

            result = {
                "status": "SUCCESS",
                "index_name": index_name,
                "schema": schema,
                "table": table,
                "columns": columns,
                "concurrently": concurrently,
                "sql_executed": sql_text,
            }
            if timeout_ms is not None:
                result["statement_timeout_ms"] = timeout_ms
                result["lock_lease_remaining_sec"] = _lease["lease_remaining_sec"]
                result["lock_lease_extended"] = _lease["extended"]

            if similar:
                result["warning_similar_indexes"] = similar

            return result

    except psycopg2.Error as e:
        failure = {
            "status": "ERROR",
            "index_name": index_name,
            "error": str(e),
            "error_code": e.pgcode if hasattr(e, "pgcode") else None,
        }
        # 57014 = query_canceled. 원인은 statement_timeout 뿐 아니라 pg_cancel_backend·운영자
        #   취소도 포함되므로 원인을 단정하지 않는다. CONCURRENTLY 취소는 INVALID 인덱스를 남길
        #   수 있어 자동 재시도 대상이 아니다(조치 잠금도 해제하지 않는다 — 결과 불명).
        if concurrently and failure["error_code"] == "57014":
            failure["cancel_cause"] = "QUERY_CANCELED_CAUSE_UNDETERMINED"
            failure["statement_timeout_ms_applied"] = timeout_ms   # SET 성공값, 미적용이면 None
            failure["invalid_index_possible"] = True
            failure["next_step"] = (
                f"먼저 pg_index.indisvalid 로 {schema}.{index_name} 이 실제 INVALID 인지와 대상이 "
                f"이 조치가 만든 인덱스인지 확인한다. 확인된 INVALID 에 한해 승인을 받아 정리하고, "
                f"유효(VALID) 인덱스는 삭제하지 않는다. 자동 재시도 금지 — 조치 결과가 불명이다.")
        return failure
    finally:
        conn.close()


@tool
@post_action_report
def run_analyze(schema: str, table: str, approval_id: str = "") -> dict:
    """
    테이블에 ANALYZE를 실행하여 통계를 갱신합니다.

    옵티마이저가 최적의 실행 계획을 수립할 수 있도록
    테이블 통계를 최신으로 갱신합니다.
    이 작업은 읽기 전용 잠금만 획득하므로 안전합니다.

    Args:
        schema: 스키마명
        table: 테이블명

    Returns:
        실행 결과
    """
    validate_identifier(schema)
    validate_identifier(table)

    # AUDIT S01: 서버 측 조치 게이트 — report_only/정책/승인/대상/중복을 DB 연결 전에 강제
    try:
        _gate = require_action_allowed("postgresql", "ANALYZE", {"schema": schema, "table": table}, approval_id=approval_id)
    except GuardError as _ge:
        return _ge.to_result("ANALYZE")

    # [PY-C6] 연결 실패(조치 SQL 미실행 확정)에서는 실행 잠금을 해제한다.
    #   조치 SQL 실행 이후의 psycopg2.Error 는 '결과 불명'이라 해제하지 않는다(재시도 금지).
    _lock_tok = _gate.get("lock_token", "")
    _tgt_id = _gate.get("db_identifier", "")
    try:
        conn = _get_action_connection()
    except Exception as _conn_err:
        _release_action_lock("ANALYZE", _tgt_id, _lock_tok)
        return {"status": "ERROR", "reason": f"DB 연결 실패로 조치 미실행: {_conn_err}"}
    timeout_ms = None   # 실제 SET 성공값만 보고한다
    try:
        with conn.cursor() as cur:
            # 큰 테이블의 ANALYZE 는 연결 기본 10초를 넘긴다 — 유지보수 timeout 을 적용한다.
            timeout_ms = _set_maintenance_timeout(cur)
            # [R8-LOCK-004] SET 이 성공한 뒤, 적용된 timeout + 정리 여유를 덮도록 조치 잠금을
            #   한 번 연장한다(cooldown 설정은 바꾸지 않는다). 소유자·해시·미만료·축소금지
            #   조건이 실패하거나 응답이 불명이면 조치 SQL 을 보내지 않고 잠금도 해제하지 않는다.
            #   GuardError 는 psycopg2.Error 가 아니라 아래 except 에 걸리지 않지만, 여기서
            #   결과로 되돌리므로 finally 의 conn.close() 는 그대로 실행된다.
            try:
                _lease = _extend_action_lock("ANALYZE", _tgt_id, _lock_tok,
                                             _gate.get("params_hash", ""), _lease_seconds(timeout_ms))
            except GuardError as _lge:
                return _lge.to_result("ANALYZE")
            stmt = _table_maintenance_stmt("ANALYZE", schema, table)
            sql_text = stmt.as_string(conn)
            cur.execute(stmt)

            return {
                "status": "SUCCESS",
                "action": "ANALYZE",
                "schema": schema,
                "table": table,
                "sql_executed": sql_text,
                "statement_timeout_ms": timeout_ms,
                "lock_lease_remaining_sec": _lease["lease_remaining_sec"],
                "lock_lease_extended": _lease["extended"],
                "message": f"Statistics updated for {schema}.{table}",
            }

    except psycopg2.Error as e:
        failure = {
            "status": "ERROR",
            "action": "ANALYZE",
            "error": str(e),
        }
        if getattr(e, "pgcode", None) == "57014":
            # 취소 원인은 timeout·pg_cancel_backend·운영자 취소 중 어느 것인지 단정할 수 없다.
            failure["cancel_cause"] = "QUERY_CANCELED_CAUSE_UNDETERMINED"
            failure["statement_timeout_ms_applied"] = timeout_ms
            failure["next_step"] = ("조치가 취소됐다. 결과가 불명이므로 자동 재시도 대신 통계 갱신 "
                                    "여부(pg_stat_user_tables.last_analyze)를 확인한 뒤 다시 요청해야 한다.")
        return failure
    finally:
        conn.close()


@tool
@post_action_report
def run_vacuum(schema: str, table: str, full: bool = False, approval_id: str = "") -> dict:
    """
    테이블에 VACUUM을 실행합니다.

    Dead tuples를 정리하고 공간을 회수합니다.
    full=True는 테이블을 잠그므로 REQUIRES_APPROVAL을 반환합니다.

    Args:
        schema: 스키마명
        table: 테이블명
        full: VACUUM FULL 사용 여부 (True → 승인 필요)

    Returns:
        실행 결과 또는 승인 요청
    """
    validate_identifier(schema)
    validate_identifier(table)

    # VACUUM FULL은 배타적 잠금 → 승인 필요
    if full:
        return {
            "status": "REQUIRES_APPROVAL",
            "action": "VACUUM_FULL",
            "schema": schema,
            "table": table,
            "reason": "VACUUM FULL acquires an ACCESS EXCLUSIVE lock, blocking all reads and writes. "
                      "This can cause downtime. Use only during maintenance windows.",
            "suggested_alternative": "VACUUM (without FULL) for non-blocking dead tuple cleanup",
        }

    # AUDIT S01: 서버 측 조치 게이트 — report_only/정책/승인/대상/중복을 DB 연결 전에 강제
    try:
        _gate = require_action_allowed("postgresql", "VACUUM_ANALYZE", {"schema": schema, "table": table}, approval_id=approval_id)
    except GuardError as _ge:
        return _ge.to_result("VACUUM_ANALYZE")

    # [PY-C6] 연결 실패(조치 SQL 미실행 확정)에서는 실행 잠금을 해제한다.
    #   조치 SQL 실행 이후의 psycopg2.Error 는 '결과 불명'이라 해제하지 않는다(재시도 금지).
    _lock_tok = _gate.get("lock_token", "")
    _tgt_id = _gate.get("db_identifier", "")
    try:
        conn = _get_action_connection()
    except Exception as _conn_err:
        _release_action_lock("VACUUM_ANALYZE", _tgt_id, _lock_tok)
        return {"status": "ERROR", "reason": f"DB 연결 실패로 조치 미실행: {_conn_err}"}
    timeout_ms = None   # 실제 SET 성공값만 보고한다
    try:
        with conn.cursor() as cur:
            # 2026-11-02 E2E: 3GB 테이블 VACUUM 이 기본 10초에 취소됐다 — 유지보수 timeout 적용.
            timeout_ms = _set_maintenance_timeout(cur)
            # [R8-LOCK-004] SET 이 성공한 뒤, 적용된 timeout + 정리 여유를 덮도록 조치 잠금을
            #   한 번 연장한다(cooldown 설정은 바꾸지 않는다). 소유자·해시·미만료·축소금지
            #   조건이 실패하거나 응답이 불명이면 조치 SQL 을 보내지 않고 잠금도 해제하지 않는다.
            #   GuardError 는 psycopg2.Error 가 아니라 아래 except 에 걸리지 않지만, 여기서
            #   결과로 되돌리므로 finally 의 conn.close() 는 그대로 실행된다.
            try:
                _lease = _extend_action_lock("VACUUM_ANALYZE", _tgt_id, _lock_tok,
                                             _gate.get("params_hash", ""), _lease_seconds(timeout_ms))
            except GuardError as _lge:
                return _lge.to_result("VACUUM_ANALYZE")
            stmt = _table_maintenance_stmt("VACUUM_ANALYZE", schema, table)
            sql_text = stmt.as_string(conn)
            cur.execute(stmt)

            return {
                "status": "SUCCESS",
                "action": "VACUUM_ANALYZE",
                "schema": schema,
                "table": table,
                "sql_executed": sql_text,
                "statement_timeout_ms": timeout_ms,
                "lock_lease_remaining_sec": _lease["lease_remaining_sec"],
                "lock_lease_extended": _lease["extended"],
                "message": f"VACUUM ANALYZE completed for {schema}.{table}",
            }

    except psycopg2.Error as e:
        failure = {
            "status": "ERROR",
            "action": "VACUUM",
            "error": str(e),
        }
        if getattr(e, "pgcode", None) == "57014":
            failure["cancel_cause"] = "QUERY_CANCELED_CAUSE_UNDETERMINED"
            failure["statement_timeout_ms_applied"] = timeout_ms
            failure["next_step"] = ("조치가 취소됐다. 부분 정리 상태일 수 있으므로 자동 재시도 대신 "
                                    "dead tuple 추이(pg_stat_user_tables)를 확인한 뒤 다시 요청해야 한다.")
        return failure
    finally:
        conn.close()


@tool
@post_action_report
def reindex_concurrently(index_name: str, approval_id: str = "", schema: str = "") -> dict:
    """
    인덱스를 CONCURRENTLY로 재구성합니다.

    인덱스 bloat이 심한 경우 사용합니다.
    REINDEX CONCURRENTLY는 PostgreSQL 12+에서 지원됩니다.

    Args:
        index_name: 재구성할 인덱스명
        schema: 인덱스가 있는 스키마. 실행기가 카탈로그에서 확인한 값을 넘긴다. 비우면 search_path 로 찾는다.
            승인된 인자(index_name)에는 들어가지 않는다 — 같은 이름의 인덱스가 하나뿐일 때만 실행기가 채운다.

    Returns:
        실행 결과
    """
    validate_identifier(index_name)
    if schema:
        validate_identifier(schema)

    # AUDIT S01: 서버 측 조치 게이트 — report_only/정책/승인/대상/중복을 DB 연결 전에 강제
    try:
        _gate = require_action_allowed("postgresql", "REINDEX_CONCURRENTLY", {"index_name": index_name}, approval_id=approval_id)
    except GuardError as _ge:
        return _ge.to_result("REINDEX_CONCURRENTLY")

    # [PY-C6] 연결 실패(조치 SQL 미실행 확정)에서는 실행 잠금을 해제한다.
    #   조치 SQL 실행 이후의 psycopg2.Error 는 '결과 불명'이라 해제하지 않는다(재시도 금지).
    _lock_tok = _gate.get("lock_token", "")
    _tgt_id = _gate.get("db_identifier", "")
    try:
        conn = _get_action_connection()
    except Exception as _conn_err:
        _release_action_lock("REINDEX_CONCURRENTLY", _tgt_id, _lock_tok)
        return {"status": "ERROR", "reason": f"DB 연결 실패로 조치 미실행: {_conn_err}"}
    timeout_ms = None   # 실제 SET 성공값만 보고한다
    try:
        with conn.cursor() as cur:
            # 스키마를 붙이지 않으면 search_path 밖(예: workshop_07)의 인덱스는 "relation does not exist" 로 실패한다.
            stmt = _reindex_concurrently_stmt(index_name, schema)
            sql_text = stmt.as_string(conn)
            # R5: REINDEX CONCURRENTLY 도 장시간이라 기본 10초로는 취소된다. 무제한(0) 대신
            #   유한한 유지보수 timeout 을 적용해 Executor Lambda 상한(900초) 안에서 끝낸다.
            # R6 주의: 실행이 조치 잠금 cooldown(기본 900초)을 초과하면 동일 대상 재요청이
            #   ttl_expire 경과로 잠금을 다시 얻을 수 있다. 장시간 작업은 승인 TTL·cooldown 을
            #   작업 예상시간 이상으로 설정하거나 완료 확인 후 재시도해야 한다.
            timeout_ms = _set_maintenance_timeout(cur)
            # [R8-LOCK-004] SET 이 성공한 뒤, 적용된 timeout + 정리 여유를 덮도록 조치 잠금을
            #   한 번 연장한다(cooldown 설정은 바꾸지 않는다). 소유자·해시·미만료·축소금지
            #   조건이 실패하거나 응답이 불명이면 조치 SQL 을 보내지 않고 잠금도 해제하지 않는다.
            #   GuardError 는 psycopg2.Error 가 아니라 아래 except 에 걸리지 않지만, 여기서
            #   결과로 되돌리므로 finally 의 conn.close() 는 그대로 실행된다.
            try:
                _lease = _extend_action_lock("REINDEX_CONCURRENTLY", _tgt_id, _lock_tok,
                                             _gate.get("params_hash", ""), _lease_seconds(timeout_ms))
            except GuardError as _lge:
                return _lge.to_result("REINDEX_CONCURRENTLY")
            cur.execute(stmt)

            return {
                "status": "SUCCESS",
                "action": "REINDEX_CONCURRENTLY",
                "index_name": index_name,
                "sql_executed": sql_text,
                "statement_timeout_ms": timeout_ms,
                "lock_lease_remaining_sec": _lease["lease_remaining_sec"],
                "lock_lease_extended": _lease["extended"],
                "message": f"Index '{index_name}' rebuilt concurrently",
            }

    except psycopg2.Error as e:
        failure = {
            "status": "ERROR",
            "action": "REINDEX_CONCURRENTLY",
            "index_name": index_name,
            "error": str(e),
        }
        if getattr(e, "pgcode", None) == "57014":
            failure["cancel_cause"] = "QUERY_CANCELED_CAUSE_UNDETERMINED"
            failure["statement_timeout_ms_applied"] = timeout_ms
            failure["invalid_index_possible"] = True
            failure["next_step"] = (
                "조치가 취소됐다. REINDEX CONCURRENTLY 는 취소 시점에 따라 _ccnew(신규 미완성) 또는 "
                "_ccold(원본 교체 잔존) 인덱스를 남길 수 있다. pg_index.indisvalid·indisready 와 "
                "인덱스 이름으로 잔존물과 유효본을 구분한 뒤, 확인된 잔존물만 승인을 받아 정리하고 "
                "유효한 원본 인덱스는 삭제하지 않는다. 자동 재시도 금지 — 조치 결과가 불명이다.")
        return failure
    finally:
        conn.close()


@tool
def kill_session(pid: int) -> dict:
    """
    PostgreSQL 세션을 종료합니다.

    Blocking session이나 runaway query를 종료할 때 사용합니다.
    이 작업은 항상 REQUIRES_APPROVAL을 반환합니다.

    Args:
        pid: 종료할 PostgreSQL backend PID

    Returns:
        승인 요청 (REQUIRES_APPROVAL)
    """
    if not isinstance(pid, int) or pid <= 0:
        return {
            "status": "ERROR",
            "action": "KILL_SESSION",
            "reason": f"Invalid PID: {pid}. Must be a positive integer.",
        }

    return {
        "status": "REQUIRES_APPROVAL",
        "action": "KILL_SESSION",
        "target_pid": pid,
        "reason": "Terminating a backend session may cause transaction rollback "
                  "and affect connected applications. Requires human approval.",
        "approval_actions": {
            "cancel": f"SELECT pg_cancel_backend({pid})  -- cancel current query only",
            "terminate": f"SELECT pg_terminate_backend({pid})  -- terminate entire session",
        },
    }
