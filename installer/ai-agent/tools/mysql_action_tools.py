"""
MySQL Action Tools (쓰기 가능) — Aurora MySQL / RDS MySQL 공용

Aurora MySQL 및 RDS MySQL 모두에서 동작합니다.
Online DDL (ALGORITHM=INPLACE, LOCK=NONE)은 MySQL 5.6+ / Aurora MySQL 모두 지원.
OPTIMIZE TABLE은 InnoDB 환경에서 ALTER TABLE ... FORCE로 동작합니다 (Aurora/RDS 동일).
모든 Action은 Policy Engine의 승인을 거쳐야 합니다.

보안:
- action_secret_arn 사용 (별도 credential)
- Policy Engine 승인 후에만 실행
- CREATE INDEX ... ALGORITHM=INPLACE (online DDL)
- KILL은 blocking query에만 허용
"""

import json
import os
import re
from typing import Optional

import boto3
import pymysql
import yaml
from strands import tool

from security.sql_validator import validate_identifier_mysql  # [FullScan3x B6-M5] MySQL 식별자 검증기(64자/backtick) 사용
from security.action_guard import GuardError, require_action_allowed, resolve_credential, verify_connected_host, _release_action_lock


def _interpret_table_op_rows(rows):
    """[AGT-001] ANALYZE/OPTIMIZE TABLE 결과행(Table, Op, Msg_type, Msg_text)을 해석한다.

    MySQL 은 ANALYZE/OPTIMIZE TABLE 성공/실패를 예외가 아니라 결과행의 Msg_type 으로 알린다.
    (status / note / warning / error). 결과 해석 실패로 DB 작업을 '실패'로 오인해 재시도하지
    않도록, 실제 Msg_type 을 기준으로 상태를 분류한다. dict/tuple 행을 모두 지원한다.

    Returns: (status, messages)
      status: 'success'            — 모든 행이 status/note (정상, note/warning 동반 포함)
              'error'              — error Msg_type 이 하나라도 있음
              'unknown'            — 행이 없거나 Msg_type 을 해석할 수 없음(해석 불가)
      messages: [{"table","op","type","text"}] 요약 목록
    """
    if not rows:
        return "unknown", []
    msgs = []
    had_error = False
    had_known = False
    for row in rows:
        if isinstance(row, dict):
            # 컬럼명 대소문자/키 변형 방어
            lower = {str(k).lower(): v for k, v in row.items()}
            table = lower.get("table")
            op = lower.get("op")
            mtype = lower.get("msg_type")
            mtext = lower.get("msg_text")
        elif isinstance(row, (list, tuple)) and len(row) >= 4:
            table, op, mtype, mtext = row[0], row[1], row[2], row[3]
        else:
            # 형태 불명 — 해석 불가로 기록만
            msgs.append({"table": None, "op": None, "type": None, "text": str(row)})
            continue
        mtype_norm = str(mtype).strip().lower() if mtype is not None else ""
        if mtype_norm:
            had_known = True
        if mtype_norm == "error":
            had_error = True
        msgs.append({"table": table, "op": op, "type": mtype, "text": mtext})
    if had_error:
        return "error", msgs
    if had_known:
        return "success", msgs
    return "unknown", msgs



# 테이블 단위 유지보수 명령 골격 — 이 고정 목록에서만 고른다.
_MYSQL_TABLE_OPERATIONS = {"ANALYZE": "ANALYZE TABLE", "OPTIMIZE": "OPTIMIZE TABLE"}


def _quote_mysql_identifier(name: str) -> str:
    """validate_identifier_mysql 를 통과한 식별자를 백틱으로 인용한다(백틱은 `` 로 이스케이프)."""
    validate_identifier_mysql(name)
    return "`" + name.replace("`", "``") + "`"


def _mysql_table_operation_sql(operation: str, schema_name: str, table_name: str) -> str:
    """'ANALYZE|OPTIMIZE TABLE `schema`.`table`' 문."""
    return (_MYSQL_TABLE_OPERATIONS[operation] + " "
            + _quote_mysql_identifier(schema_name) + "." + _quote_mysql_identifier(table_name))


def _mysql_kill_sql(thread_id: int) -> str:
    """'KILL <thread_id>' 문. 호출자와 같은 조건(양의 int)만 받는다."""
    if not isinstance(thread_id, int) or thread_id <= 0:
        raise ValueError("thread_id must be a positive integer")
    return "KILL " + str(thread_id)


def _get_mysql_action_connection():
    """
    MySQL Action 전용 연결을 생성합니다.
    action credential (DML/DDL 가능)을 사용합니다.
    """
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "db_config.yaml"), "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    # AUDIT A02: 고정 Secret 대신 사건 대상 DB에 결속된 credential
    _cred = resolve_credential("mysql", "action")
    secret_arn = _cred["secret_arn"]

    sm_client = boto3.client("secretsmanager")
    secret_value = sm_client.get_secret_value(SecretId=secret_arn)
    secret = json.loads(secret_value["SecretString"])

    verify_connected_host(_cred, secret.get("host", ""))

    conn = pymysql.connect(
        host=secret["host"],
        port=secret.get("port", 3306),
        user=secret["username"],
        password=secret["password"],
        database=secret.get("dbname", "mysql"),
        connect_timeout=10,
        read_timeout=300,  # DDL은 시간이 걸릴 수 있음
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )

    return conn


@tool
def create_index_online(
    schema_name: str,
    table_name: str,
    index_name: str,
    columns: str,
    unique: bool = False,
    approval_id: str = "",
) -> dict:
    """
    MySQL에서 Online DDL로 인덱스를 생성합니다.
    Aurora MySQL, RDS MySQL 모두 지원합니다.
    ALGORITHM=INPLACE, LOCK=NONE으로 DML 차단 없이 실행합니다.

    ⚠️ Policy Engine 승인 필요 (MEDIUM risk)

    Args:
        schema_name: 스키마(데이터베이스) 이름
        table_name: 테이블 이름
        index_name: 생성할 인덱스 이름
        columns: 인덱스 컬럼 (예: "email", "last_name, first_name")
        unique: UNIQUE 인덱스 여부

    Returns:
        dict: 실행 결과 (status, elapsed_time)
    """
    # 식별자 검증
    validate_identifier_mysql(schema_name)
    validate_identifier_mysql(table_name)
    validate_identifier_mysql(index_name)
    # columns 검증 (각 컬럼명 + prefix length 형식) 후, 검증된 값만으로 재조합.
    # 원본 columns 문자열을 그대로 f-string에 넣으면 검증 우회 시 주입 위험이 있으므로
    # 컬럼명은 backtick으로 quote하고 prefix length는 정규식으로 확인된 값만 사용한다.
    safe_col_parts = []
    for col in columns.split(","):
        col_clean = col.strip()
        match = re.match(r'^([A-Za-z_][A-Za-z0-9_$]*)(\(\d+\))?$', col_clean)
        if not match:
            raise ValueError(f"Invalid column specification: {col_clean}. Expected format: column_name or column_name(prefix_length)")
        col_name = match.group(1)
        validate_identifier_mysql(col_name)
        prefix = match.group(2) or ""      # 예: "(10)" — 정규식으로 숫자만 허용됨
        safe_col_parts.append(f"`{col_name}`{prefix}")
    safe_columns = ", ".join(safe_col_parts)
    # [AGT-011] params_hash 는 승인 요청/실행이 동일 정규화여야 한다. 문자열 columns 를
    #   list(columns)(문자 단위 분해)로 넣으면 해시가 영구 불일치하므로 정규화 리스트를 쓴다.
    columns_normalized = [c.strip() for c in columns.split(",")] if isinstance(columns, str) else list(columns)

    unique_clause = "UNIQUE" if unique else ""
    ddl = (
        f"CREATE {unique_clause} INDEX `{index_name}` "
        f"ON `{schema_name}`.`{table_name}` ({safe_columns}) "
        f"ALGORITHM=INPLACE LOCK=NONE"   # CREATE INDEX 는 두 옵션을 공백으로 나눈다 (쉼표는 ALTER TABLE 문법)
    )

    # AUDIT S01: 서버 측 조치 게이트 — report_only/정책/승인/대상/중복을 DB 연결 전에 강제
    try:
        _gate = require_action_allowed("mysql", "ALTER_ADD_INDEX_INPLACE", {"schema": schema_name, "table": table_name, "index_name": index_name, "columns": columns_normalized, "unique": unique}, approval_id=approval_id)
    except GuardError as _ge:
        return _ge.to_result("ALTER_ADD_INDEX_INPLACE")

    # [FullScan3x B5-01] 연결 실패(조치 SQL 미실행 확정)에서는 실행 잠금을 해제해 쿨다운(기본 900s)
    #   오점유를 막는다. 소유 토큰이 일치할 때만 해제. 실제 조치 SQL 이후의 오류는 '결과 불명'이라 해제 안 함.
    _lock_tok = _gate.get("lock_token", "")
    _tgt_id = _gate.get("db_identifier", "")
    try:
        conn = _get_mysql_action_connection()
    except Exception as _conn_err:
        _release_action_lock("ALTER_ADD_INDEX_INPLACE", _tgt_id, _lock_tok)
        return {"status": "ERROR", "action": "create_index_online",
                "reason": f"DB 연결 실패로 조치 미실행: {_conn_err}"}
    try:
        with conn.cursor() as cursor:
            cursor.execute(ddl)
            return {
                "status": "success",
                "action": "create_index_online",
                "ddl": ddl,
                "message": f"인덱스 {index_name}이(가) {schema_name}.{table_name}에 생성되었습니다.",
            }
    except pymysql.err.MySQLError as e:   # 문법·권한 오류(ProgrammingError)도 결과로 돌려준다
        return {
            "status": "error",
            "action": "create_index_online",
            "error_code": e.args[0],
            "error_message": str(e.args[1]) if len(e.args) > 1 else str(e),
            "ddl": ddl,
        }
    finally:
        conn.close()


@tool
def analyze_table(schema_name: str, table_name: str, approval_id: str = "") -> dict:
    """
    테이블의 인덱스 통계를 갱신합니다.
    ANALYZE TABLE은 읽기 잠금만 획득하며 빠르게 완료됩니다.

    ⚠️ Policy Engine 승인 필요 (LOW risk)

    Args:
        schema_name: 스키마 이름
        table_name: 테이블 이름

    Returns:
        dict: ANALYZE 결과
    """
    validate_identifier_mysql(schema_name)
    validate_identifier_mysql(table_name)

    # AUDIT S01: 서버 측 조치 게이트 — report_only/정책/승인/대상/중복을 DB 연결 전에 강제
    try:
        _gate = require_action_allowed("mysql", "ANALYZE_TABLE", {"schema": schema_name, "table": table_name}, approval_id=approval_id)
    except GuardError as _ge:
        return _ge.to_result("ANALYZE_TABLE")

    # [FullScan3x B5-01] 연결 실패 시 실행 잠금 해제(조치 미실행 확정).
    _lock_tok = _gate.get("lock_token", "")
    _tgt_id = _gate.get("db_identifier", "")
    try:
        conn = _get_mysql_action_connection()
    except Exception as _conn_err:
        _release_action_lock("ANALYZE_TABLE", _tgt_id, _lock_tok)
        return {"status": "ERROR", "action": "analyze_table",
                "reason": f"DB 연결 실패로 조치 미실행: {_conn_err}"}
    try:
        with conn.cursor() as cursor:
            cursor.execute(_mysql_table_operation_sql("ANALYZE", schema_name, table_name))
            rows = cursor.fetchall()  # R7-DIAG-009: 모든 결과행을 읽고 Msg_type 해석
            _st, _msgs = _interpret_table_op_rows(rows)
            return {
                "status": _st,
                "action": "analyze_table",
                "table": f"{schema_name}.{table_name}",
                "result": rows,
                "messages": _msgs,
            }
    finally:
        conn.close()


@tool
def kill_blocking_query(thread_id: int, reason: str, approval_id: str = "") -> dict:
    """
    Blocking 쿼리를 강제 종료합니다.
    get_locking_details()에서 확인된 blocking 트랜잭션에만 사용합니다.

    ⚠️ Policy Engine 승인 필요 (HIGH risk)
    ⚠️ 반드시 get_locking_details()로 확인 후 사용

    Args:
        thread_id: KILL 대상 MySQL thread ID
        reason: 종료 사유 (로깅용)

    Returns:
        dict: KILL 결과
    """
    if not isinstance(thread_id, int) or thread_id <= 0:
        return {"status": "error", "message": "유효하지 않은 thread_id"}

    # AUDIT S01: 서버 측 조치 게이트 — report_only/정책/승인/대상/중복을 DB 연결 전에 강제
    try:
        _gate = require_action_allowed("mysql", "KILL_SESSION", {"thread_id": thread_id}, approval_id=approval_id)
    except GuardError as _ge:
        return _ge.to_result("KILL_SESSION")

    # [FullScan3x B5-01] 연결 실패 시 실행 잠금 해제(조치 미실행 확정).
    _lock_tok = _gate.get("lock_token", "")
    _tgt_id = _gate.get("db_identifier", "")
    try:
        conn = _get_mysql_action_connection()
    except Exception as _conn_err:
        _release_action_lock("KILL_SESSION", _tgt_id, _lock_tok)
        return {"status": "ERROR", "action": "kill_blocking_query",
                "reason": f"DB 연결 실패로 조치 미실행: {_conn_err}"}
    try:
        with conn.cursor() as cursor:
            # 대상 확인 (실제 blocking 중인지 re-check)
            cursor.execute("""
                SELECT trx_id, trx_state, trx_started, trx_query,
                       trx_mysql_thread_id
                FROM information_schema.INNODB_TRX
                WHERE trx_mysql_thread_id = %s
            """, (thread_id,))
            trx = cursor.fetchone()

            if not trx:
                # [FullScan3x B5-01] KILL SQL 미실행 확정(활성 트랜잭션 없음) → 잠금 해제.
                _release_action_lock("KILL_SESSION", _tgt_id, _lock_tok)
                return {
                    "status": "skipped",
                    "message": f"Thread {thread_id}에 활성 트랜잭션이 없습니다. 이미 종료되었을 수 있습니다.",
                }

            # R7-DIAG-007: KILL 직전에 이 thread 가 실제로 다른 세션을 blocking 중인지 재확인.
            #   performance_schema.data_lock_waits 의 BLOCKING_ENGINE_TRANSACTION_ID 를
            #   INNODB_TRX 와 결합해 blocking thread 집합을 구하고, 대상이 그 집합에 없으면 skip.
            cursor.execute("""
                SELECT COUNT(*) AS cnt
                FROM performance_schema.data_lock_waits dlw
                JOIN information_schema.INNODB_TRX bt
                  ON bt.trx_id = dlw.BLOCKING_ENGINE_TRANSACTION_ID
                WHERE bt.trx_mysql_thread_id = %s
            """, (thread_id,))
            _blk = cursor.fetchone()
            _blk_cnt = (_blk.get("cnt") if isinstance(_blk, dict) else (_blk[0] if _blk else 0)) or 0
            if int(_blk_cnt) == 0:
                # [FullScan3x B5-01] KILL SQL 미실행 확정(현재 blocking 아님) → 잠금 해제.
                _release_action_lock("KILL_SESSION", _tgt_id, _lock_tok)
                return {
                    "status": "skipped",
                    "message": f"Thread {thread_id}는 현재 다른 세션을 blocking 하고 있지 않습니다. KILL 하지 않습니다.",
                    "thread_id": thread_id,
                }

            # KILL 실행
            cursor.execute(_mysql_kill_sql(thread_id))
            return {
                "status": "success",
                "action": "kill_blocking_query",
                "thread_id": thread_id,
                "reason": reason,
                "killed_trx": {
                    "trx_id": trx["trx_id"],
                    "trx_state": trx["trx_state"],
                    "trx_started": str(trx["trx_started"]),
                    "trx_query": trx["trx_query"],
                },
            }
    except pymysql.err.OperationalError as e:
        return {
            "status": "error",
            "action": "kill_blocking_query",
            "thread_id": thread_id,
            "error_code": e.args[0],
            "error_message": str(e.args[1]),
        }
    finally:
        conn.close()


@tool
def optimize_table(schema_name: str, table_name: str, approval_id: str = "") -> dict:
    """
    InnoDB 테이블의 단편화를 정리합니다 (OPTIMIZE TABLE).
    Aurora MySQL에서는 ALTER TABLE ... FORCE와 동일하게 동작합니다.

    ⚠️ Policy Engine 승인 필요 (HIGH risk — 테이블 크기에 따라 시간 소요)
    ⚠️ 대형 테이블에서는 서비스 영향 가능

    Args:
        schema_name: 스키마 이름
        table_name: 테이블 이름

    Returns:
        dict: OPTIMIZE 결과
    """
    validate_identifier_mysql(schema_name)
    validate_identifier_mysql(table_name)

    # AUDIT S01: 서버 측 조치 게이트 — report_only/정책/승인/대상/중복을 DB 연결 전에 강제
    try:
        _gate = require_action_allowed("mysql", "OPTIMIZE_TABLE", {"schema": schema_name, "table": table_name}, approval_id=approval_id)
    except GuardError as _ge:
        return _ge.to_result("OPTIMIZE_TABLE")

    # [FullScan3x B5-01] 연결 실패 시 실행 잠금 해제(조치 미실행 확정).
    _lock_tok = _gate.get("lock_token", "")
    _tgt_id = _gate.get("db_identifier", "")
    try:
        conn = _get_mysql_action_connection()
    except Exception as _conn_err:
        _release_action_lock("OPTIMIZE_TABLE", _tgt_id, _lock_tok)
        return {"status": "ERROR", "action": "optimize_table",
                "reason": f"DB 연결 실패로 조치 미실행: {_conn_err}"}
    try:
        with conn.cursor() as cursor:
            cursor.execute(_mysql_table_operation_sql("OPTIMIZE", schema_name, table_name))
            rows = cursor.fetchall()  # R7-DIAG-009: 모든 결과행을 읽고 Msg_type 해석
            _st, _msgs = _interpret_table_op_rows(rows)
            return {
                "status": _st,
                "action": "optimize_table",
                "table": f"{schema_name}.{table_name}",
                "result": rows,
                "messages": _msgs,
                "warning": "Aurora MySQL에서 OPTIMIZE TABLE은 ALTER TABLE ... FORCE로 실행됩니다.",
            }
    finally:
        conn.close()
