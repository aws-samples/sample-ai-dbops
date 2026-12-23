"""
MySQL 메타데이터 락(MDL) 상세 증거 — 순수 함수 (DB 연결 없음)

목적:
  MY-TS-004(MDL 대기로 DDL/DML 충돌)에서 기존 경로가 "대기 건수/타입 분포 + 세션 활동으로
  후보 좁히기" 까지만 가능했던 공백을 메운다. 이 모듈은 metadata_locks ↔ threads ↔
  트랜잭션 identity 를 한 스냅샷에서 연결해 **대기자/보유자 후보 쌍**을 만든다.

이 모듈이 하지 않는 것(설계상 금지):
  - 같은 객체에 GRANTED 가 하나, PENDING 이 하나 있다는 사실만으로 blocker 를 확정하지 않는다.
    MDL 은 락 타입 호환성과 **요청 순서**로 결정되므로, 대기자의 실제 원인은
      (a) 호환되지 않는 GRANTED 보유자이거나,
      (b) 자기보다 앞서 들어온 **또 다른 PENDING**(특히 EXCLUSIVE)일 수 있다.
    performance_schema.metadata_locks 에는 대기 큐 순서가 없으므로 어느 쪽인지 단정할 수 없다.
  - KILL/DDL/설정 변경을 하지 않는다. sys.schema_table_lock_waits 가 제공하는
    sql_kill_blocking_query / sql_kill_blocking_connection 컬럼은 **의도적으로 버린다**
    (진단 응답에 실행 가능한 KILL 문을 담지 않는다).
  - 후보(CANDIDATE)를 확정(CONFIRMED)으로 승격하지 않는다. 승격 경로 자체가 없다.

계측·권한 전제(0 으로 뭉개지 않는다):
  - performance_schema.metadata_locks 는 setup_instruments 의
    'wait/lock/metadata/sql/mdl' 이 ENABLED 여야 행이 생긴다. 꺼져 있으면 테이블이
    **빈 상태로 조회 성공**하므로 "경합 없음" 과 구분되지 않는다 →
    check_instrumentation() 결과 없이 판정하면 안 된다(NOT_INSTRUMENTED).
  - performance_schema / sys 조회 권한이 없으면 PERMISSION_DENIED 로 노출한다.

관측 시점:
  한 번의 호출에서도 metadata_locks / threads / innodb_trx 는 서로 다른 순간을 본다.
  모든 결과에 observed_at 과 snapshot_atomic=False 를 남긴다.

스키마 근거(공식 문서 원문 확인, 2026-10-25):
  - performance_schema.metadata_locks 컬럼(확인):
      OBJECT_TYPE, OBJECT_SCHEMA, OBJECT_NAME, OBJECT_INSTANCE_BEGIN, LOCK_TYPE,
      LOCK_DURATION, LOCK_STATUS, SOURCE, OWNER_THREAD_ID, OWNER_EVENT_ID.
    LOCK_TYPE / LOCK_DURATION / LOCK_STATUS 의 허용값은 아래 _OFFICIAL_* 집합과 같다.
    출처: https://docs.oracle.com/cd/E17952_01/mysql-8.4-en/performance-schema-metadata-locks-table.html
    (dev.mysql.com 은 HTTP 403 으로 직접 조회 불가 → 동일 매뉴얼의 docs.oracle.com 미러를 읽었다.)
    같은 문서에서 'wait/lock/metadata/sql/mdl' instrument 는 8.4 기준 **기본 ENABLED** 다.
    다만 5.7 계열의 기본값은 이번에 원문으로 확인하지 못했으므로(해당 버전 매뉴얼 미열람)
    이 모듈은 버전 추정을 하지 않고 setup_instruments 를 매번 직접 읽는다.
  - sys.schema_table_lock_waits 컬럼(뷰 정의 원문 확인):
      object_schema, object_name, waiting_thread_id, waiting_pid, waiting_account,
      waiting_lock_type, waiting_lock_duration, waiting_query, waiting_query_secs,
      waiting_query_rows_affected, waiting_query_rows_examined, blocking_thread_id,
      blocking_pid, blocking_account, blocking_lock_type, blocking_lock_duration,
      sql_kill_blocking_query, sql_kill_blocking_connection.
    출처: https://raw.githubusercontent.com/mysql/mysql-sys/master/views/p_s/schema_table_lock_waits.sql
    이 뷰는 ALGORITHM=TEMPTABLE, SQL SECURITY INVOKER 이며 OBJECT_TYPE='TABLE' 한정이다.
    존재 여부는 information_schema.VIEWS 로 확인한 뒤에만 사용한다(없으면 NOT_SUPPORTED).
  - 미확인으로 남긴 것: 5.7 의 MDL instrument 기본값, lock_wait_timeout 기본값의 정확한 수치.
    두 값 모두 이 모듈의 판정 로직에 들어가지 않는다(전자는 런타임 조회, 후자는 서술 제외).
"""

import math
from typing import Any, Dict, Iterable, List, Optional

try:
    from .mysql_purge_session_evidence import redact_sql
except ImportError:                                   # 단독 실행/테스트 경로
    from mysql_purge_session_evidence import redact_sql

MDL_INSTRUMENT = "wait/lock/metadata/sql/mdl"

LOCK_ROW_FETCH_LIMIT = 201
LOCK_ROW_REPORT_LIMIT = 200
PAIR_REPORT_LIMIT = 50
# 공용 transport cap(96 KiB)과 맞춘다 — 도구 응답이 상위 전송 한계를 넘기지 않게 한다.
RESPONSE_BYTE_CAP = 98304
QUERY_TIMEOUT_MS = 2000
MIN_COOLDOWN_SECONDS = 30

STATUS_OK = "OK"
STATUS_NOT_OBSERVED = "NOT_OBSERVED"
STATUS_NOT_INSTRUMENTED = "NOT_INSTRUMENTED"
STATUS_PERMISSION_DENIED = "PERMISSION_DENIED"
STATUS_NOT_SUPPORTED = "NOT_SUPPORTED"
STATUS_TRUNCATED = "TRUNCATED"
STATUS_ERROR = "ERROR"

EVIDENCE_CANDIDATE = "CANDIDATE"
EVIDENCE_UNKNOWN_PARTIAL = "UNKNOWN_PARTIAL"

BLOCKER_NOT_DETERMINED = "NOT_DETERMINED"

# 공식 매뉴얼의 허용값 전체(위 docstring 출처). 이 집합 밖의 값이 오면 버전/빌드 차이로
# 보고 unknown 으로 표시한다 — 조용히 버리지 않는다.
_OFFICIAL_LOCK_TYPES = {
    "INTENTION_EXCLUSIVE", "SHARED", "SHARED_HIGH_PRIO", "SHARED_READ", "SHARED_WRITE",
    "SHARED_UPGRADABLE", "SHARED_NO_WRITE", "SHARED_NO_READ_WRITE", "EXCLUSIVE",
}
_OFFICIAL_LOCK_DURATIONS = {"STATEMENT", "TRANSACTION", "EXPLICIT"}
_OFFICIAL_LOCK_STATUSES = {
    "PENDING", "GRANTED", "VICTIM", "TIMEOUT", "KILLED",
    "PRE_ACQUIRE_NOTIFY", "POST_RELEASE_NOTIFY",
}
# 쌍 생성에 쓰는 두 상태. 나머지 공식 상태(VICTIM/TIMEOUT/KILLED/*_NOTIFY)는 과도 상태이며
# 쌍으로 묶지 않지만 other_status_rows 로 반드시 노출한다(드롭 금지).
_PAIRING_LOCK_STATUSES = {"GRANTED", "PENDING"}

# 호환성 판정을 "알 수 있는 것" 으로만 제한한다. MDL 타입 전체 호환 행렬을 이 모듈이
# 재현하지 않는다 — 틀린 행렬로 blocker 를 확정하는 것이 더 위험하다.
# 아래 두 집합은 공식 LOCK_TYPE 허용값의 부분집합이며, 분류되지 않은
# INTENTION_EXCLUSIVE / SHARED / SHARED_WRITE 는 COMPATIBILITY_UNKNOWN 으로 남긴다.
_READ_ONLY_MDL_TYPES = {"SHARED_READ", "SHARED_HIGH_PRIO"}
_EXCLUSIVE_MDL_TYPES = {"EXCLUSIVE", "SHARED_NO_WRITE", "SHARED_NO_READ_WRITE",
                        "SHARED_UPGRADABLE"}
assert _READ_ONLY_MDL_TYPES <= _OFFICIAL_LOCK_TYPES
assert _EXCLUSIVE_MDL_TYPES <= _OFFICIAL_LOCK_TYPES


# 손상된 입력(bool/NaN/Inf/비정상 크기)을 측정값으로 받아들이지 않기 위한 상한.
_INT_SANE_ABS_MAX = 2 * 18446744073709551615


def _as_int(value: Any) -> Optional[int]:
    """정수 변환. bool / NaN / ±Inf / 비정상적으로 큰 값은 None 으로 거부한다.

    int(float('inf')) 은 OverflowError, int(float('nan')) 은 ValueError 를 던진다.
    예외를 호출부로 전파하면 수집 전체가 죽으므로 여기서 fail-closed 로 막는다.
    """
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return None
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if abs(result) > _INT_SANE_ABS_MAX:
        return None
    return result


def _obj_key(row: Dict[str, Any]) -> str:
    return "{}|{}|{}".format(row.get("object_type") or "",
                             row.get("object_schema") or "",
                             row.get("object_name") or "")


# ─────────────────────────────────────────────────────────────────────────────
# 읽기 전용 쿼리 빌더 — 파라미터는 %s 바인드만, 식별자 보간 없음
# ─────────────────────────────────────────────────────────────────────────────

def _render_sql(template: str, **fragments: Any) -> str:
    """고정 SQL 템플릿의 {name} 자리를 모듈 상수(int)·고정 컬럼 조각(str)으로 채운다.

    호출자 입력 값은 여기로 넣지 않고 %s 로 바인딩한다. 중괄호 규칙은 str.format 과 같다.
    """
    for name, value in fragments.items():
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError("SQL fragment %r must be an int or a fixed str" % name)
    return template.format(**fragments)


def build_instrumentation_query() -> str:
    """MDL instrument 활성 여부 조회. 빈 metadata_locks 를 '경합 없음' 으로 읽지 않기 위한 전제."""
    return _render_sql("""
        SELECT /*+ MAX_EXECUTION_TIME({timeout}) */
            NAME, ENABLED, TIMED
        FROM performance_schema.setup_instruments
        WHERE NAME = %s
    """, timeout=QUERY_TIMEOUT_MS)


def build_sys_view_presence_query() -> str:
    """sys.schema_table_lock_waits 존재 확인(검증 경로 사용 가능 여부)."""
    return _render_sql("""
        SELECT /*+ MAX_EXECUTION_TIME({timeout}) */
            TABLE_NAME
        FROM information_schema.VIEWS
        WHERE TABLE_SCHEMA = 'sys' AND TABLE_NAME = 'schema_table_lock_waits'
    """, timeout=QUERY_TIMEOUT_MS)


def build_mdl_rows_query(include_sql: bool = False) -> str:
    """경합 중인 객체(PENDING 이 하나 이상 있는 객체)에 걸린 MDL 행 + 보유 스레드 identity.

    범위를 'PENDING 이 존재하는 객체' 로 좁혀 전체 MDL 덤프를 피한다(행 상한도 함께 적용).
    트랜잭션 identity 는 innodb_trx 로 붙이되, MDL 보유자가 InnoDB 트랜잭션을 열고 있지
    않을 수도 있으므로 LEFT JOIN 이며 NULL 은 '트랜잭션 없음' 이 아니라 '미관측' 이다.

    include_sql=False(기본)에서는 SQL 본문 컬럼(PROCESSLIST_INFO / trx_query)을 **조회
    자체에서 제외**한다. 기본 경로가 원문 SQL 을 서버에서 가져오지 않게 하기 위함이다
    (가져온 뒤 마스킹하는 방식이 아니다).
    """
    sql_columns = """,
            th.PROCESSLIST_INFO          AS processlist_sql,
            trx.trx_query                AS trx_sql""" if include_sql else ""
    return _render_sql("""
        SELECT /*+ MAX_EXECUTION_TIME({timeout}) */
            NOW(6)                       AS observed_at,
            ml.OBJECT_TYPE               AS object_type,
            ml.OBJECT_SCHEMA             AS object_schema,
            ml.OBJECT_NAME               AS object_name,
            ml.OBJECT_INSTANCE_BEGIN     AS object_instance_begin,
            ml.LOCK_TYPE                 AS lock_type,
            ml.LOCK_DURATION             AS lock_duration,
            ml.LOCK_STATUS               AS lock_status,
            ml.OWNER_THREAD_ID           AS owner_thread_id,
            th.PROCESSLIST_ID            AS processlist_id,
            th.PROCESSLIST_USER          AS processlist_user,
            th.PROCESSLIST_HOST          AS processlist_host,
            th.PROCESSLIST_DB            AS processlist_db,
            th.PROCESSLIST_COMMAND       AS processlist_command,
            th.PROCESSLIST_STATE         AS processlist_state,
            th.PROCESSLIST_TIME          AS processlist_time_seconds,
            trx.trx_id                   AS trx_id,
            trx.trx_state                AS trx_state,
            trx.trx_started              AS trx_started,
            TIMESTAMPDIFF(SECOND, trx.trx_started, NOW()) AS trx_age_seconds,
            trx.trx_rows_locked          AS trx_rows_locked,
            trx.trx_rows_modified        AS trx_rows_modified{sql_columns}
        FROM performance_schema.metadata_locks ml
        LEFT JOIN performance_schema.threads th
               ON th.THREAD_ID = ml.OWNER_THREAD_ID
        LEFT JOIN information_schema.innodb_trx trx
               ON trx.trx_mysql_thread_id = th.PROCESSLIST_ID
        WHERE EXISTS (
            SELECT 1 FROM performance_schema.metadata_locks p
             WHERE p.LOCK_STATUS = 'PENDING'
               AND p.OBJECT_TYPE = ml.OBJECT_TYPE
               AND COALESCE(p.OBJECT_SCHEMA, '') = COALESCE(ml.OBJECT_SCHEMA, '')
               AND COALESCE(p.OBJECT_NAME, '')   = COALESCE(ml.OBJECT_NAME, '')
        )
          AND (ml.OWNER_THREAD_ID IS NULL OR ml.OWNER_THREAD_ID <> %s)
        ORDER BY ml.OBJECT_SCHEMA, ml.OBJECT_NAME, ml.LOCK_STATUS, ml.OWNER_THREAD_ID
        LIMIT {limit}
    """, timeout=QUERY_TIMEOUT_MS, limit=LOCK_ROW_FETCH_LIMIT,
        sql_columns=sql_columns)


def build_sys_table_lock_waits_query() -> str:
    """sys.schema_table_lock_waits 검증 경로.

    sql_kill_* 컬럼은 선택하지 않는다 — 진단 응답에 실행 가능한 KILL 문을 담지 않는다.
    이 뷰는 OBJECT_TYPE='TABLE' 만 다루므로 SCHEMA/FUNCTION/GLOBAL MDL 경합은 보이지 않는다.
    """
    return _render_sql("""
        SELECT /*+ MAX_EXECUTION_TIME({timeout}) */
            object_schema, object_name,
            waiting_thread_id, waiting_pid, waiting_lock_type, waiting_lock_duration,
            waiting_query_secs,
            blocking_thread_id, blocking_pid, blocking_lock_type, blocking_lock_duration
        FROM sys.schema_table_lock_waits
        LIMIT {limit}
    """, timeout=QUERY_TIMEOUT_MS, limit=PAIR_REPORT_LIMIT + 1)


# ─────────────────────────────────────────────────────────────────────────────
# 전제 조건 판정
# ─────────────────────────────────────────────────────────────────────────────

def check_instrumentation(rows: Optional[Iterable[Dict[str, Any]]]) -> Dict[str, Any]:
    """setup_instruments 조회 결과로 MDL 계측 활성 여부를 판정한다.

    rows=None 은 '조회 실패' 이며 '계측 꺼짐' 이 아니다. 둘을 다른 상태로 돌려준다.
    """
    if rows is None:
        return {"status": STATUS_PERMISSION_DENIED, "instrument": MDL_INSTRUMENT,
                "enabled": None, "timed": None,
                "reason": "setup_instruments 조회 실패(권한/연결) — 계측 꺼짐과 구분해야 한다"}
    rows = list(rows)
    if not rows:
        return {"status": STATUS_NOT_SUPPORTED, "instrument": MDL_INSTRUMENT,
                "enabled": None, "timed": None,
                "reason": "instrument 행 자체가 없다 — 이 서버 빌드/버전에서 미지원 가능"}
    row = rows[0]
    enabled = str(row.get("ENABLED", "")).upper() == "YES"
    timed = str(row.get("TIMED", "")).upper() == "YES"
    return {
        "status": STATUS_OK if enabled else STATUS_NOT_INSTRUMENTED,
        "instrument": MDL_INSTRUMENT,
        "enabled": enabled,
        "timed": timed,
        "reason": None if enabled else
                  ("instrument 가 꺼져 있으면 metadata_locks 는 빈 결과로 '조회 성공' 한다. "
                   "빈 결과를 '경합 없음' 으로 읽으면 오판이다."),
    }


def check_bind_target(requested_target: Any, bound_target: Any) -> Dict[str, Any]:
    """진단 대상이 호출자가 바인드한 대상과 같은지 확인(기존 bind-target guard 계약).

    문자열 동일성만 본다. 같은 엔드포인트의 다른 인스턴스/리더를 구분하지 못하므로
    동일성 통과가 '대상 재검증 완료' 를 뜻하지 않는다는 점을 결과에 남긴다.
    """
    if not requested_target or not bound_target:
        return {"allowed": False, "reason": "TARGET_MISSING",
                "scope": "문자열 동일성만 검사"}
    if str(requested_target) != str(bound_target):
        return {"allowed": False, "reason": "TARGET_MISMATCH",
                "scope": "문자열 동일성만 검사"}
    return {"allowed": True, "reason": "TARGET_MATCH",
            "scope": "문자열 동일성만 검사 — 리더/라이터 구분이나 대상 재검증을 대체하지 않는다"}


def check_cooldown(incident_id: str, now_epoch: float,
                   last_run_epochs: Dict[str, float],
                   min_interval_seconds: float = MIN_COOLDOWN_SECONDS) -> Dict[str, Any]:
    """같은 사건에 대한 재조회 쿨다운(순수 함수, in-process 기록만 본다)."""
    if not incident_id or not isinstance(incident_id, str):
        return {"allowed": False, "reason": "INVALID_INCIDENT_ID", "retry_after_seconds": None,
                "scope": "in-process only; 동시 실행 방지 아님"}
    last = last_run_epochs.get(incident_id)
    if last is None:
        return {"allowed": True, "reason": "FIRST_RUN", "retry_after_seconds": 0,
                "scope": "in-process only; 동시 실행 방지 아님"}
    elapsed = now_epoch - last
    if elapsed < 0:
        return {"allowed": False, "reason": "CLOCK_SKEW",
                "retry_after_seconds": min_interval_seconds,
                "scope": "in-process only; 동시 실행 방지 아님"}
    if elapsed < min_interval_seconds:
        return {"allowed": False, "reason": "COOLDOWN_ACTIVE",
                "retry_after_seconds": round(min_interval_seconds - elapsed, 3),
                "scope": "in-process only; 동시 실행 방지 아님"}
    return {"allowed": True, "reason": "COOLDOWN_ELAPSED", "retry_after_seconds": 0,
            "scope": "in-process only; 동시 실행 방지 아님"}


# ─────────────────────────────────────────────────────────────────────────────
# 행 정규화 + 대기자/보유자 후보 쌍
# ─────────────────────────────────────────────────────────────────────────────

def normalize_lock_rows(rows: Optional[Iterable[Dict[str, Any]]],
                        include_sql: bool = False,
                        report_limit: int = LOCK_ROW_REPORT_LIMIT) -> Dict[str, Any]:
    """metadata_locks 조인 결과를 정규화한다.

    include_sql=False(기본)에서는 SQL 본문을 아예 담지 않는다. True 로 올려도
    redact_sql 을 통과한 결과만 담고, 실패 시 원문을 반환하지 않는다(fail-closed).
    """
    if rows is None:
        return {"status": STATUS_ERROR, "locks": [], "returned": 0, "truncated": False,
                "note": "조회 결과 없음(None) — 빈 목록을 '경합 없음' 으로 해석하지 말 것"}
    rows = list(rows)
    truncated = len(rows) > report_limit
    locks: List[Dict[str, Any]] = []
    for row in rows[:report_limit]:
        item = {
            "object_type": row.get("object_type"),
            "object_schema": row.get("object_schema"),
            "object_name": row.get("object_name"),
            "object_instance_begin": row.get("object_instance_begin"),
            "lock_type": row.get("lock_type"),
            "lock_duration": row.get("lock_duration"),
            "lock_status": row.get("lock_status"),
            "owner_thread_id": _as_int(row.get("owner_thread_id")),
            "processlist_id": _as_int(row.get("processlist_id")),
            "user": row.get("processlist_user"),
            "host": row.get("processlist_host"),
            "db": row.get("processlist_db"),
            "command": row.get("processlist_command"),
            "state": row.get("processlist_state"),
            "session_time_seconds": _as_int(row.get("processlist_time_seconds")),
            "trx_id": row.get("trx_id"),
            "trx_state": row.get("trx_state"),
            "trx_age_seconds": _as_int(row.get("trx_age_seconds")),
            "trx_rows_locked": row.get("trx_rows_locked"),
            "trx_rows_modified": row.get("trx_rows_modified"),
            "trx_identity_observed": row.get("trx_id") is not None,
            "lock_type_known": str(row.get("lock_type") or "").upper() in _OFFICIAL_LOCK_TYPES,
            "lock_status_known": str(row.get("lock_status") or "").upper() in _OFFICIAL_LOCK_STATUSES,
            "lock_duration_known": (str(row.get("lock_duration") or "").upper()
                                    in _OFFICIAL_LOCK_DURATIONS),
            "age_semantics": ("session_time_seconds 는 현재 명령의 경과시간이며 MDL 보유 "
                              "시간이 아니다. trx_age_seconds 는 트랜잭션 시작 이후 경과다."),
        }
        if include_sql:
            item["session_sql"] = redact_sql(row.get("processlist_sql"))
            item["trx_sql"] = redact_sql(row.get("trx_sql"))
        locks.append(item)
    return {
        "status": STATUS_TRUNCATED if truncated else (STATUS_OK if locks else STATUS_NOT_OBSERVED),
        "locks": locks,
        "returned": len(locks),
        "truncated": truncated,
        "sql_included": bool(include_sql),
        "note": ("PENDING 이 있는 객체로 범위를 좁힌 스냅샷이다. trx_* 가 NULL 인 것은 "
                 "'트랜잭션 없음' 이 아니라 미관측(InnoDB 트랜잭션을 열지 않은 DDL 포함)이다."),
    }


def pair_waiters_with_holders(locks: Iterable[Dict[str, Any]],
                              report_limit: int = PAIR_REPORT_LIMIT) -> Dict[str, Any]:
    """같은 객체의 PENDING(대기자)과 GRANTED(보유 후보)를 쌍으로 묶는다.

    모든 쌍은 blocker_determination=NOT_DETERMINED 다. 이유를 쌍마다 명시한다:
      - MDL 대기 큐 순서가 performance_schema 에 없다.
      - 같은 객체에 또 다른 PENDING(특히 EXCLUSIVE 계열)이 있으면 대기자의 실제 선행자는
        GRANTED 보유자가 아니라 그 PENDING 일 수 있다 → pending_ahead_candidates 로 알린다.
      - 읽기 계열 타입끼리는 호환되어 공존할 수 있으므로 'GRANTED 가 있다 = 막고 있다' 가 아니다.
    """
    locks = list(locks)
    by_obj: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    other_status_rows: List[Dict[str, Any]] = []
    for lk in locks:
        key = _obj_key(lk)
        bucket = by_obj.setdefault(key, {"granted": [], "pending": []})
        status = str(lk.get("lock_status") or "").upper()
        if status == "GRANTED":
            bucket["granted"].append(lk)
        elif status == "PENDING":
            bucket["pending"].append(lk)
        else:
            # VICTIM/TIMEOUT/KILLED/PRE_ACQUIRE_NOTIFY/POST_RELEASE_NOTIFY 및 미지의 값.
            # 쌍으로 묶을 수 없지만 "경합 흔적" 자체이므로 버리지 않고 올린다.
            other_status_rows.append({
                "object_type": lk.get("object_type"),
                "object_schema": lk.get("object_schema"),
                "object_name": lk.get("object_name"),
                "owner_thread_id": lk.get("owner_thread_id"),
                "processlist_id": lk.get("processlist_id"),
                "lock_type": lk.get("lock_type"),
                "lock_duration": lk.get("lock_duration"),
                "lock_status": lk.get("lock_status"),
                "lock_status_known": status in _OFFICIAL_LOCK_STATUSES,
            })

    pairs: List[Dict[str, Any]] = []
    for key, bucket in sorted(by_obj.items()):
        pending_exclusive = [p for p in bucket["pending"]
                             if str(p.get("lock_type") or "").upper() in _EXCLUSIVE_MDL_TYPES]
        for waiter in bucket["pending"]:
            w_type = str(waiter.get("lock_type") or "").upper()
            others_pending = [p for p in bucket["pending"]
                              if p.get("owner_thread_id") != waiter.get("owner_thread_id")]
            for holder in bucket["granted"]:
                h_type = str(holder.get("lock_type") or "").upper()
                if h_type in _READ_ONLY_MDL_TYPES and w_type in _READ_ONLY_MDL_TYPES:
                    relation = "COMPATIBLE_TYPES_LIKELY_NOT_BLOCKING"
                elif h_type in _EXCLUSIVE_MDL_TYPES or w_type in _EXCLUSIVE_MDL_TYPES:
                    relation = "INCOMPATIBLE_TYPE_POSSIBLE_BLOCKER"
                else:
                    relation = "COMPATIBILITY_UNKNOWN"
                pairs.append({
                    "object_type": waiter.get("object_type"),
                    "object_schema": waiter.get("object_schema"),
                    "object_name": waiter.get("object_name"),
                    "waiter": {k: waiter.get(k) for k in
                               ("owner_thread_id", "processlist_id", "lock_type",
                                "lock_duration", "session_time_seconds", "trx_id",
                                "trx_state", "trx_age_seconds", "state", "user", "host", "db")},
                    "holder_candidate": {k: holder.get(k) for k in
                                         ("owner_thread_id", "processlist_id", "lock_type",
                                          "lock_duration", "session_time_seconds", "trx_id",
                                          "trx_state", "trx_age_seconds", "state",
                                          "user", "host", "db")},
                    "type_relation": relation,
                    "pending_ahead_candidates": [
                        {"owner_thread_id": p.get("owner_thread_id"),
                         "processlist_id": p.get("processlist_id"),
                         "lock_type": p.get("lock_type")} for p in others_pending],
                    "pending_exclusive_present": bool(pending_exclusive),
                    "evidence_level": EVIDENCE_CANDIDATE,
                    "blocker_determination": BLOCKER_NOT_DETERMINED,
                    "not_determined_reasons": [
                        "performance_schema.metadata_locks 에 MDL 대기 큐 순서가 없다",
                        ("같은 객체에 다른 PENDING 요청이 있어 실제 선행자가 GRANTED 보유자가 "
                         "아닐 수 있다" if others_pending else
                         "같은 객체에 다른 PENDING 은 관측되지 않았다(스냅샷 한정)"),
                        ("읽기 계열 타입끼리는 호환되어 공존 가능하므로 GRANTED 존재가 차단 증거가 "
                         "아니다" if relation == "COMPATIBLE_TYPES_LIKELY_NOT_BLOCKING" else
                         "타입 호환 행렬 전체를 이 모듈이 재현하지 않는다"),
                    ],
                })
    truncated = len(pairs) > report_limit
    return {
        "status": STATUS_TRUNCATED if truncated else (STATUS_OK if pairs else STATUS_NOT_OBSERVED),
        "pairs": pairs[:report_limit],
        "returned": min(len(pairs), report_limit),
        "truncated": truncated,
        "objects_in_contention": len([k for k, b in by_obj.items() if b["pending"]]),
        "other_status_rows": other_status_rows[:report_limit],
        "other_status_count": len(other_status_rows),
        "other_status_truncated": len(other_status_rows) > report_limit,
        "note": ("모든 쌍은 후보다. blocker 확정 경로는 이 모듈에 없다. 확정에는 대기 큐 순서 "
                 "또는 sys.schema_table_lock_waits 같은 별도 검증 경로가 필요하고, 그 뷰도 "
                 "OBJECT_TYPE='TABLE' 로 한정된다. GRANTED/PENDING 이 아닌 공식 상태"
                 "(VICTIM/TIMEOUT/KILLED/*_NOTIFY)와 미지의 상태값은 쌍에서 제외되지만 "
                 "other_status_rows 로 그대로 노출한다 — 0 으로 뭉개지 않는다."),
    }


def correlate_sys_view(pairs_result: Dict[str, Any],
                       sys_rows: Optional[Iterable[Dict[str, Any]]],
                       sys_view_present: Optional[bool] = None) -> Dict[str, Any]:
    """sys.schema_table_lock_waits 결과로 후보 쌍을 '교차 관측' 표시한다(확정 아님).

    sys 뷰도 같은 metadata_locks 를 읽는 파생 뷰이므로, 일치는 '두 경로가 같은 스냅샷을
    같게 해석했다' 는 뜻이고 대기 큐 순서를 증명하지 않는다. 그래서 상태는
    CROSS_OBSERVED 로만 올리고 blocker_determination 은 그대로 NOT_DETERMINED 다.
    """
    if sys_view_present is False:
        return {"status": STATUS_NOT_SUPPORTED, "cross_observed": 0,
                "pairs": pairs_result.get("pairs", []),
                "note": "sys.schema_table_lock_waits 없음 — 교차 검증 경로 미사용"}
    if sys_rows is None:
        return {"status": STATUS_PERMISSION_DENIED, "cross_observed": 0,
                "pairs": pairs_result.get("pairs", []),
                "note": "sys 뷰 조회 실패(권한/연결) — 교차 관측 없음과 구분해야 한다"}
    index = set()
    for row in sys_rows:
        index.add((str(row.get("object_schema") or ""), str(row.get("object_name") or ""),
                   _as_int(row.get("waiting_thread_id")), _as_int(row.get("blocking_thread_id"))))
    cross = 0
    pairs = []
    for pair in pairs_result.get("pairs", []):
        key = (str(pair.get("object_schema") or ""), str(pair.get("object_name") or ""),
               pair.get("waiter", {}).get("owner_thread_id"),
               pair.get("holder_candidate", {}).get("owner_thread_id"))
        observed = key in index
        if observed:
            cross += 1
        item = dict(pair)
        item["sys_view_cross_observed"] = observed
        item["blocker_determination"] = BLOCKER_NOT_DETERMINED
        pairs.append(item)
    return {
        "status": STATUS_OK if index else STATUS_NOT_OBSERVED,
        "cross_observed": cross,
        "pairs": pairs,
        "note": ("sys.schema_table_lock_waits 는 같은 metadata_locks 를 읽는 파생 뷰다. "
                 "일치는 교차 관측이며 대기 큐 순서·blocker 확정 증거가 아니다. "
                 "sql_kill_* 컬럼은 수집하지 않는다."),
    }


# ─────────────────────────────────────────────────────────────────────────────
# 응답 조립
# ─────────────────────────────────────────────────────────────────────────────

def _byte_size(obj: Any) -> int:
    import json
    return len(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))


def build_report(observed_at: Any,
                 instrumentation: Dict[str, Any],
                 locks_result: Dict[str, Any],
                 pairs_result: Dict[str, Any],
                 sys_result: Optional[Dict[str, Any]] = None,
                 byte_cap: int = RESPONSE_BYTE_CAP) -> Dict[str, Any]:
    """MDL 상세 증거 응답을 조립한다. 한계는 지우지 않고 limitations 로 올린다."""
    limitations: List[str] = []
    if instrumentation.get("status") != STATUS_OK:
        limitations.append("instrumentation:" + str(instrumentation.get("status")))
    if locks_result.get("status") not in (STATUS_OK,):
        limitations.append("locks:" + str(locks_result.get("status")))
    if locks_result.get("truncated"):
        limitations.append("locks:TRUNCATED(>{})".format(LOCK_ROW_REPORT_LIMIT))
    if pairs_result.get("truncated"):
        limitations.append("pairs:TRUNCATED(>{})".format(PAIR_REPORT_LIMIT))
    if pairs_result.get("other_status_count"):
        limitations.append("locks:NON_PAIRABLE_STATUS({})".format(
            pairs_result.get("other_status_count")))
    if sys_result is None:
        limitations.append("sys_view:NOT_USED")
    elif sys_result.get("status") != STATUS_OK:
        limitations.append("sys_view:" + str(sys_result.get("status")))

    if instrumentation.get("status") == STATUS_NOT_INSTRUMENTED:
        level = EVIDENCE_UNKNOWN_PARTIAL
    elif pairs_result.get("returned"):
        level = EVIDENCE_CANDIDATE
    else:
        level = EVIDENCE_UNKNOWN_PARTIAL

    report = {
        "observed_at": observed_at,
        "snapshot_atomic": False,
        "instrumentation": instrumentation,
        "locks": locks_result,
        "pairs": sys_result["pairs"] if sys_result and sys_result.get("pairs") is not None
                 else pairs_result.get("pairs", []),
        "pairs_status": pairs_result.get("status"),
        "objects_in_contention": pairs_result.get("objects_in_contention", 0),
        "other_status_rows": pairs_result.get("other_status_rows", []),
        "other_status_count": pairs_result.get("other_status_count", 0),
        "sys_view": {k: sys_result[k] for k in ("status", "cross_observed", "note")}
                    if sys_result else None,
        "evidence_level": level,
        "blocker_determination": BLOCKER_NOT_DETERMINED,
        "limitations": limitations,
        "partial": bool(limitations),
        "response_truncated_by_byte_cap": False,
        "note": ("MDL 대기는 error log 에 남지 않으며 wait_timeout 으로 드러나지도 않는다 — "
                 "wait_timeout 은 idle 연결 종료 타이머이고 MDL 대기는 lock_wait_timeout "
                 "소관이다(기본값이 매우 커서 사실상 무한 대기처럼 보인다). 그래서 이 "
                 "스냅샷 증거가 필요하다. 모든 항목은 후보이며 확정 승격 경로가 없다."),
    }
    if _byte_size(report) > byte_cap:
        report["pairs"] = report["pairs"][:5]
        report["locks"] = {k: locks_result.get(k) for k in
                           ("status", "returned", "truncated", "note")}
        report["other_status_rows"] = report["other_status_rows"][:5]
        report["response_truncated_by_byte_cap"] = True
        report["limitations"] = limitations + ["response:BYTE_CAP_TRUNCATED"]
        report["partial"] = True
    return report
