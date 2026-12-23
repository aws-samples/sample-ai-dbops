"""
MySQL HLL/purge 세션·SQL 귀속 증거 — 순수 함수 (DB 연결 없음)

목적:
  History List Length(HLL) 증가 및 purge 정체 사건에서 "오래 열린 트랜잭션 후보"와
  "그 트랜잭션에서 관측된 SQL"을 분리해 제시하기 위한 순수 로직을 제공한다.
  DB/AWS 접속, 세션 종료(KILL), DDL, 설정 변경은 이 모듈에 없다.

설계 원칙 (advanced-review 05_hll_vacuum_session_attribution_ko.md 6.1~6.3):
  - "오래 열린 트랜잭션"은 후보(CANDIDATE)일 뿐 Read View 보유자/purge blocker 확정이 아니다.
  - 스냅샷을 연 최초 SQL은 history 로 복원되지 않는다. 항상 UNKNOWN + 이유를 반환한다.
  - 결과 부재/권한 부족/이력 유실은 빈 값·0·정상으로 치환하지 않고 상태 코드로 노출한다.
  - SQL 본문은 리터럴 제거(redaction) 성공 시에만 반환한다. 실패 시 원문을 반환하지 않는다.

redaction 범위 한계(명시):
  - 제거 대상은 **리터럴(문자열/숫자/hex/bit)과 backtick 로 인용된 식별자**다.
  - 인용되지 않은 식별자(테이블·컬럼·스키마·별칭)는 진단에 필요하므로 남는다. 즉 이 함수는
    "SQL 모양의 리터럴"만 제거하며 **식별자에 담긴 정보(테넌트명 등)의 비노출을 보장하지
    않는다.** 외부 공유·티켓 첨부가 필요하면 SQL 본문 대신 DIGEST 를 쓰고, 식별자 노출을
    허용할 수 있는 경로인지 호출자가 판단해야 한다.
"""

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

# ─────────────────────────────────────────────────────────────────────────────
# 경계 상수 — 수집량 상한. FETCH_LIMIT = REPORT_LIMIT + 1 로 잘림(truncation)을 탐지한다.
# ─────────────────────────────────────────────────────────────────────────────

CANDIDATE_REPORT_LIMIT = 20
CANDIDATE_FETCH_LIMIT = 21
HISTORY_REPORT_LIMIT = 20
HISTORY_FETCH_LIMIT = 21
SQL_TEXT_MAX_LEN = 512
MIN_COOLDOWN_SECONDS = 30

# 상태 코드 — 0/정상으로 뭉개지 않기 위한 명시적 집합.
STATUS_OK = "OK"
STATUS_NOT_OBSERVED = "NOT_OBSERVED"
STATUS_REDACTED = "REDACTED"
STATUS_REDACTION_FAILED = "REDACTION_FAILED"
STATUS_PERMISSION_DENIED = "PERMISSION_DENIED"
STATUS_NOT_INSTRUMENTED = "NOT_INSTRUMENTED"
STATUS_HISTORY_LOST = "HISTORY_LOST"
STATUS_NOT_SUPPORTED = "NOT_SUPPORTED"
STATUS_TRUNCATED = "TRUNCATED"
STATUS_ERROR = "ERROR"

EVIDENCE_CANDIDATE = "CANDIDATE"
EVIDENCE_READ_VIEW_OBSERVED = "READ_VIEW_OBSERVED"
EVIDENCE_UNKNOWN_PARTIAL = "UNKNOWN_PARTIAL"


# ─────────────────────────────────────────────────────────────────────────────
# SQL 리터럴 제거 (fail-closed)
# ─────────────────────────────────────────────────────────────────────────────

_COMMENT_BLOCK_RE = re.compile(r"/\*.*?(?:\*/|$)", re.S)
_COMMENT_LINE_RE = re.compile(r"(?:--[ \t][^\n]*|#[^\n]*)")
_SQ_LITERAL_RE = re.compile(r"'(?:''|\\.|[^'\\])*'", re.S)
_DQ_LITERAL_RE = re.compile(r'"(?:""|\\.|[^"\\])*"', re.S)
_HEX_LITERAL_RE = re.compile(r"\b0[xX][0-9a-fA-F]+\b")
_BIT_LITERAL_RE = re.compile(r"\b0[bB][01]+\b")
# 식별자 내부 숫자(t1, col_2)는 건드리지 않고 독립 숫자 리터럴만 치환한다.
_NUMBER_RE = re.compile(r"(?<![A-Za-z_0-9$.`])\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
# backtick 인용 식별자 — 이름 자체가 민감할 수 있어 기본적으로 마스킹한다.
_BACKTICK_IDENT_RE = re.compile(r"`(?:``|[^`])*`")
_BACKTICK_MASK = "`?`"
# redaction 이후 남아 있으면 안 되는 흔적 — 하나라도 남으면 원문을 버린다.
_RESIDUAL_RE = re.compile(r"['\"]|/\*|\b0[xX][0-9a-fA-F]+\b")

_REDACT_PLACEHOLDER = "?"


def redact_sql(sql_text: Optional[str], max_len: int = SQL_TEXT_MAX_LEN,
               mask_backtick_identifiers: bool = True) -> Dict[str, Any]:
    """SQL 문자열에서 리터럴(및 기본값으로 backtick 식별자)을 제거한다.

    실패하면 원문을 절대 반환하지 않는다(fail-closed).

    Args:
        sql_text: 관측된 SQL. None/빈 문자열은 NOT_OBSERVED 로 구분한다.
        max_len: 반환 길이 상한.
        mask_backtick_identifiers: `tenant_42` 같은 인용 식별자를 `?` 로 마스킹한다.
            False 로 내리면 식별자가 그대로 노출되므로 호출자가 노출 허용을 판단해야 한다.

    Returns:
        {"status": REDACTED|NOT_OBSERVED|REDACTION_FAILED, "sql": str|None,
         "truncated": bool, "reason": str|None}

    한계: 인용되지 않은 식별자는 남는다. 이 함수는 리터럴·인용 식별자만 제거하며
    식별자에 담긴 정보의 비노출을 보장하지 않는다(모듈 docstring 참조).

    NOT_OBSERVED 는 "SQL 을 실행하지 않았다"는 뜻이 아니다. idle 또는 미관측이다.
    """
    if sql_text is None:
        return {"status": STATUS_NOT_OBSERVED, "sql": None, "truncated": False,
                "reason": "NULL — idle 이거나 미관측. 'SQL 미실행' 증거가 아니다."}
    if not isinstance(sql_text, str):
        return {"status": STATUS_REDACTION_FAILED, "sql": None, "truncated": False,
                "reason": f"지원하지 않는 타입: {type(sql_text).__name__}"}
    if sql_text.strip() == "":
        return {"status": STATUS_NOT_OBSERVED, "sql": None, "truncated": False,
                "reason": "빈 문자열 — 미관측"}

    try:
        redacted = _COMMENT_BLOCK_RE.sub(" ", sql_text)
        redacted = _COMMENT_LINE_RE.sub(" ", redacted)
        if mask_backtick_identifiers:
            redacted = _BACKTICK_IDENT_RE.sub(_BACKTICK_MASK, redacted)
        redacted = _SQ_LITERAL_RE.sub(_REDACT_PLACEHOLDER, redacted)
        redacted = _DQ_LITERAL_RE.sub(_REDACT_PLACEHOLDER, redacted)
        redacted = _HEX_LITERAL_RE.sub(_REDACT_PLACEHOLDER, redacted)
        redacted = _BIT_LITERAL_RE.sub(_REDACT_PLACEHOLDER, redacted)
        redacted = _NUMBER_RE.sub(_REDACT_PLACEHOLDER, redacted)
        redacted = re.sub(r"[ \t]+", " ", redacted).strip()
    except Exception as exc:  # noqa: BLE001 - redaction 실패는 원문 노출 금지로 처리
        return {"status": STATUS_REDACTION_FAILED, "sql": None, "truncated": False,
                "reason": f"redaction 예외: {type(exc).__name__}"}

    residual = _RESIDUAL_RE.search(redacted)
    if residual:
        return {"status": STATUS_REDACTION_FAILED, "sql": None, "truncated": False,
                "reason": f"미제거 리터럴 흔적 발견({residual.group(0)!r}) — 원문 비노출"}

    if mask_backtick_identifiers:
        # 마스킹되지 않은 backtick 식별자 또는 짝이 맞지 않는 backtick → fail-closed.
        if redacted.count("`") % 2 != 0:
            return {"status": STATUS_REDACTION_FAILED, "sql": None, "truncated": False,
                    "reason": "backtick 짝 불일치 — 식별자 경계 판정 불가, 원문 비노출"}
        for match in _BACKTICK_IDENT_RE.finditer(redacted):
            if match.group(0) != _BACKTICK_MASK:
                return {"status": STATUS_REDACTION_FAILED, "sql": None, "truncated": False,
                        "reason": "미마스킹 backtick 식별자 발견 — 원문 비노출"}
    if redacted == "":
        return {"status": STATUS_NOT_OBSERVED, "sql": None, "truncated": False,
                "reason": "redaction 후 잔여 구문 없음"}

    truncated = len(redacted) > max_len
    if truncated:
        redacted = redacted[:max_len]
    return {"status": STATUS_REDACTED, "sql": redacted, "truncated": truncated, "reason": None}


# ─────────────────────────────────────────────────────────────────────────────
# 읽기 전용 쿼리 빌더 (파라미터 없는 고정 SQL — 식별자 보간 없음)
# ─────────────────────────────────────────────────────────────────────────────

def _render_sql(template: str, **fragments: Any) -> str:
    """고정 SQL 템플릿의 {name} 자리를 모듈 상수(int)·허용목록 식별자(str)로 채운다.

    호출자 입력 값은 여기로 넣지 않는다. 중괄호 규칙은 f-string 과 같다.
    """
    for name, value in fragments.items():
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError("SQL fragment %r must be an int or an allowlisted str" % name)
    return template.format(**fragments)


def build_candidate_query() -> str:
    """오래 열린 트랜잭션 후보 조회 SQL (읽기 전용, CANDIDATE_FETCH_LIMIT 로 상한).

    trx_query IS NOT NULL 로 idle 트랜잭션을 제외하지 않는다 — idle 홀더가 핵심 후보다.
    """
    return _render_sql("""
        SELECT /*+ MAX_EXECUTION_TIME(2000) */
            NOW(6) AS observed_at,
            t.trx_mysql_thread_id AS connection_id,
            th.THREAD_ID AS ps_thread_id,
            t.trx_id,
            t.trx_started,
            t.trx_state,
            t.trx_isolation_level,
            TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) AS trx_age_seconds,
            t.trx_is_read_only,
            t.trx_rows_modified,
            t.trx_rows_locked,
            th.PROCESSLIST_USER,
            th.PROCESSLIST_HOST,
            th.PROCESSLIST_DB,
            th.PROCESSLIST_COMMAND,
            th.PROCESSLIST_STATE,
            t.trx_query AS current_trx_sql,
            th.PROCESSLIST_INFO AS current_process_sql
        FROM information_schema.innodb_trx t
        LEFT JOIN performance_schema.threads th
            ON th.PROCESSLIST_ID = t.trx_mysql_thread_id
        WHERE t.trx_mysql_thread_id <> CONNECTION_ID()
        ORDER BY t.trx_started ASC
        LIMIT {CANDIDATE_FETCH_LIMIT}
    """, CANDIDATE_FETCH_LIMIT=CANDIDATE_FETCH_LIMIT)


def build_transaction_event_query() -> str:
    """후보 THREAD_ID 의 현재 트랜잭션 이벤트 조회 SQL (statement 연결 검증용)."""
    return """
        SELECT /*+ MAX_EXECUTION_TIME(2000) */
            THREAD_ID, EVENT_ID, STATE, TIMER_START, TRX_ID
        FROM performance_schema.events_transactions_current
        WHERE THREAD_ID = %s
        LIMIT 1
    """


def build_statement_history_query(table: str = "events_statements_history") -> str:
    """후보 THREAD_ID 의 statement 이력 조회 SQL (HISTORY_FETCH_LIMIT 로 상한).

    table 은 허용 목록으로만 제한한다(식별자 보간 경로 차단).
    """
    allowed = {"events_statements_current", "events_statements_history",
               "events_statements_history_long"}
    if table not in allowed:
        raise ValueError(f"허용되지 않은 P_S 이력 테이블: {table!r}")
    return _render_sql("""
        SELECT /*+ MAX_EXECUTION_TIME(2000) */
            THREAD_ID, EVENT_ID, END_EVENT_ID, EVENT_NAME,
            NESTING_EVENT_ID, NESTING_EVENT_TYPE,
            TIMER_START, TIMER_WAIT, CURRENT_SCHEMA,
            ROWS_EXAMINED, ROWS_SENT, SQL_TEXT, DIGEST_TEXT
        FROM performance_schema.{table}
        WHERE THREAD_ID = %s
        ORDER BY EVENT_ID DESC
        LIMIT {HISTORY_FETCH_LIMIT}
    """, table=table, HISTORY_FETCH_LIMIT=HISTORY_FETCH_LIMIT)


# ─────────────────────────────────────────────────────────────────────────────
# 후보 정규화
# ─────────────────────────────────────────────────────────────────────────────

def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_candidates(rows: Optional[Iterable[Dict[str, Any]]],
                         report_limit: int = CANDIDATE_REPORT_LIMIT) -> Dict[str, Any]:
    """innodb_trx + threads 조회 결과를 후보 목록으로 정규화한다.

    - 상위 report_limit 개만 반환하고, 그보다 많이 조회되면 truncated=True 로 알린다.
    - SQL 은 redact_sql 을 통과한 것만 노출한다.
    - 모든 항목의 evidence_level 은 CANDIDATE 다. Read View 보유 확정이 아니다.
    """
    if rows is None:
        return {"status": STATUS_ERROR, "candidates": [], "returned": 0,
                "truncated": False,
                "note": "조회 결과 없음(None) — 빈 목록을 '후보 없음'으로 해석하지 말 것"}

    rows = list(rows)
    truncated = len(rows) > report_limit
    candidates: List[Dict[str, Any]] = []
    for row in rows[:report_limit]:
        trx_sql = redact_sql(row.get("current_trx_sql"))
        proc_sql = redact_sql(row.get("current_process_sql"))
        candidates.append({
            "connection_id": row.get("connection_id"),
            "ps_thread_id": row.get("ps_thread_id"),
            "trx_id": row.get("trx_id"),
            "trx_started": row.get("trx_started"),
            "trx_state": row.get("trx_state"),
            "trx_isolation_level": row.get("trx_isolation_level"),
            "trx_age_seconds": _as_int(row.get("trx_age_seconds")),
            "trx_is_read_only": row.get("trx_is_read_only"),
            "trx_rows_modified": row.get("trx_rows_modified"),
            "trx_rows_locked": row.get("trx_rows_locked"),
            "user": row.get("PROCESSLIST_USER"),
            "host": row.get("PROCESSLIST_HOST"),
            "db": row.get("PROCESSLIST_DB"),
            "command": row.get("PROCESSLIST_COMMAND"),
            "state": row.get("PROCESSLIST_STATE"),
            "current_trx_sql": trx_sql,
            "current_process_sql": proc_sql,
            "evidence_level": EVIDENCE_CANDIDATE,
            "read_view_observed": False,
            "purge_blocker_determination": "NOT_DETERMINED",
        })

    return {
        "status": STATUS_OK if candidates else STATUS_NOT_OBSERVED,
        "candidates": candidates,
        "returned": len(candidates),
        "truncated": truncated,
        "note": ("오래 열린 트랜잭션은 후보다. HLL 기여도/Read View 보유/단일 purge blocker 를 "
                 "이 목록만으로 확정하지 않는다. trx_rows_locked=0 도 무해 증거가 아니다."),
    }


# ─────────────────────────────────────────────────────────────────────────────
# statement 이력 ↔ 현재 트랜잭션 연계 (검증된 경우에만)
# ─────────────────────────────────────────────────────────────────────────────

def attribute_statement_history(
    thread_id: Any,
    transaction_event: Optional[Dict[str, Any]],
    statement_rows: Optional[Iterable[Dict[str, Any]]],
    history_available: bool = True,
    report_limit: int = HISTORY_REPORT_LIMIT,
) -> Dict[str, Any]:
    """후보 스레드의 statement 이력을 현재 트랜잭션에 귀속한다.

    귀속은 P_S statement 의 NESTING_EVENT_TYPE='TRANSACTION' 이고
    NESTING_EVENT_ID 가 events_transactions_current.EVENT_ID 와 일치할 때만
    VERIFIED_CURRENT_TRANSACTION 으로 표시한다. 그 외는 UNVERIFIED_LINK 로
    남기며(이전 트랜잭션 SQL 혼입 가능) 현재 트랜잭션 SQL이라고 주장하지 않는다.

    snapshot_opening_sql 은 어떤 경우에도 UNKNOWN 이다 — 이력에서 최초 일관 읽기
    문장을 복원했다고 날조하지 않는다.
    """
    result: Dict[str, Any] = {
        "thread_id": thread_id,
        "transaction_event_id": None,
        "link_status": None,
        "statements": [],
        "returned": 0,
        "truncated": False,
        "verified_current_transaction_count": 0,
        "snapshot_opening_sql": "UNKNOWN",
        "snapshot_opening_sql_reason": None,
    }

    if not history_available:
        result["link_status"] = STATUS_NOT_INSTRUMENTED
        result["snapshot_opening_sql_reason"] = (
            "statement history consumer 미활성/미계측 — 진단이 자동으로 켜지 않는다")
        return result

    if statement_rows is None:
        result["link_status"] = STATUS_HISTORY_LOST
        result["snapshot_opening_sql_reason"] = "이력 조회 결과 없음(None) — 유실/권한 가능"
        return result

    rows = list(statement_rows)
    result["truncated"] = len(rows) > report_limit
    rows = rows[:report_limit]

    trx_event_id = None
    if transaction_event:
        trx_event_id = _as_int(transaction_event.get("EVENT_ID"))
    result["transaction_event_id"] = trx_event_id

    statements: List[Dict[str, Any]] = []
    verified = 0
    for row in rows:
        nesting_type = (row.get("NESTING_EVENT_TYPE") or "")
        nesting_id = _as_int(row.get("NESTING_EVENT_ID"))
        linked = (
            trx_event_id is not None
            and str(nesting_type).upper() == "TRANSACTION"
            and nesting_id is not None
            and nesting_id == trx_event_id
        )
        if linked:
            verified += 1
        statements.append({
            "event_id": _as_int(row.get("EVENT_ID")),
            "event_name": row.get("EVENT_NAME"),
            "nesting_event_id": nesting_id,
            "nesting_event_type": row.get("NESTING_EVENT_TYPE"),
            "current_schema": row.get("CURRENT_SCHEMA"),
            "rows_examined": row.get("ROWS_EXAMINED"),
            "rows_sent": row.get("ROWS_SENT"),
            "sql": redact_sql(row.get("SQL_TEXT")),
            "digest": redact_sql(row.get("DIGEST_TEXT")),
            "attribution": ("VERIFIED_CURRENT_TRANSACTION" if linked else "UNVERIFIED_LINK"),
        })

    result["statements"] = statements
    result["returned"] = len(statements)
    result["verified_current_transaction_count"] = verified

    if not statements:
        result["link_status"] = STATUS_HISTORY_LOST
        result["snapshot_opening_sql_reason"] = (
            "이력 버퍼가 비어 있음 — 덮어쓰기/스레드 종료/미계측 가능. '실행 SQL 없음'이 아니다")
        return result

    if trx_event_id is None:
        result["link_status"] = "NO_TRANSACTION_EVENT"
        result["snapshot_opening_sql_reason"] = (
            "events_transactions_current 미제공 — 이력을 현재 트랜잭션에 귀속할 수 없음")
        return result

    result["link_status"] = ("VERIFIED_CURRENT_TRANSACTION" if verified else "UNVERIFIED_LINK")
    result["snapshot_opening_sql_reason"] = (
        "현재/마지막 관측 SQL 은 스냅샷을 연 최초 문장이라는 보장이 없고, 이력은 "
        "bounded buffer 라 최초 문장이 남아 있다는 증거도 없다(EARLIEST_LINKED_STATEMENT_NOT_PROOF)")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# (opt-in) SHOW ENGINE INNODB STATUS Read View 관측 파서
# ─────────────────────────────────────────────────────────────────────────────

_TRX_HEADER_RE = re.compile(r"^---TRANSACTION\s+([0-9A-Fa-f]+),\s*(.*)$")
_ACTIVE_SEC_RE = re.compile(r"ACTIVE\s+(\d+)\s*sec")
_THREAD_ID_RE = re.compile(r"MySQL thread id\s+(\d+)", re.IGNORECASE)
_READ_VIEW_RE = re.compile(r"Trx read view", re.IGNORECASE)


def parse_innodb_status_read_views(status_text: Optional[str]) -> Dict[str, Any]:
    """SHOW ENGINE INNODB STATUS 출력에서 트랜잭션별 Read View 관측 여부만 추출한다.

    한계(의도적으로 결과에 남긴다):
      - 출력의 트랜잭션 순회는 RW 목록 기반이라 autocommit non-locking read-only 는 누락된다.
      - 출력 잘림/버전·포크별 포맷 차이로 블록이 빠질 수 있다.
      - Read View 가 '보이지 않는다'는 것은 후보가 무해하다는 증거가 아니다.
      - 표시되는 visibility limit 은 purge 의 low_limit_no 와 같은 값이 아니다.
    """
    if status_text is None:
        return {"status": STATUS_NOT_OBSERVED, "transactions": [], "complete_output": False,
                "note": "출력 미수집(opt-in 미사용 또는 권한 부족)"}
    if not isinstance(status_text, str) or status_text.strip() == "":
        return {"status": STATUS_NOT_SUPPORTED, "transactions": [], "complete_output": False,
                "note": "빈 출력 — 파싱 불가"}

    complete = "END OF INNODB MONITOR OUTPUT" in status_text
    truncated_marker = "TRUNCATED" in status_text.upper()

    transactions: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in status_text.splitlines():
        header = _TRX_HEADER_RE.match(line.strip())
        if header:
            if current is not None:
                transactions.append(current)
            active = _ACTIVE_SEC_RE.search(header.group(2) or "")
            current = {
                "trx_id": header.group(1),
                "active_seconds": _as_int(active.group(1)) if active else None,
                "mysql_thread_id": None,
                "read_view_observed": False,
                "evidence_level": EVIDENCE_CANDIDATE,
                "purge_blocker_determination": "NOT_DETERMINED",
            }
            continue
        if current is None:
            continue
        thread = _THREAD_ID_RE.search(line)
        if thread:
            current["mysql_thread_id"] = _as_int(thread.group(1))
        if _READ_VIEW_RE.search(line):
            current["read_view_observed"] = True
            current["evidence_level"] = EVIDENCE_READ_VIEW_OBSERVED
    if current is not None:
        transactions.append(current)

    if not transactions:
        status = STATUS_NOT_SUPPORTED if not complete else STATUS_NOT_OBSERVED
    elif not complete or truncated_marker:
        status = STATUS_TRUNCATED
    else:
        status = STATUS_OK

    return {
        "status": status,
        "transactions": transactions,
        "complete_output": complete and not truncated_marker,
        "note": ("Read View 미표시는 무해 증거가 아니며, 표시된 visibility limit 은 "
                 "purge 경계(low_limit_no)와 동일 값이 아니다. 최장 트랜잭션=blocker 로 "
                 "단정하지 않는다."),
    }


# ─────────────────────────────────────────────────────────────────────────────
# 사건당 재수집 쿨다운 (단일 프로세스 메모리 기준)
# ─────────────────────────────────────────────────────────────────────────────

def check_incident_cooldown(incident_id: str,
                            now_epoch: float,
                            last_run_epochs: Dict[str, float],
                            min_interval_seconds: float = MIN_COOLDOWN_SECONDS) -> Dict[str, Any]:
    """같은 사건에 대한 재수집이 최소 간격을 지켰는지 판정한다(순수 함수).

    범위 한계: 호출자가 넘긴 in-memory 기록만 본다. 프로세스/호스트가 여러 개면
    각자 자기 기록만 보므로 **동시 실행 방지(concurrency guard)가 아니다.**
    분산 락이나 인스턴스당 동시 1회 보장은 구현되어 있지 않다.
    """
    if not incident_id or not isinstance(incident_id, str):
        return {"allowed": False, "reason": "INVALID_INCIDENT_ID",
                "retry_after_seconds": None,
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
# 증거 수준 종합
# ─────────────────────────────────────────────────────────────────────────────

LIKELY_BLOCKER_MIN_AGE_SECONDS = 300           # HC-MY-LONG-TRX 임계와 같다
_SNAPSHOT_ISOLATION = {"REPEATABLE READ", "SERIALIZABLE"}


def assess_blocker_likelihood(candidates_result: Dict[str, Any],
                              innodb_status_result: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """가장 오래 열린 후보가 purge 를 막을 '가능성이 높은지' 판정한다 (확정 아님).

    purge_blocker_determination 은 설계상 항상 NOT_DETERMINED 다(Read View 보유자를 SQL 로 확정할 수 없음).
    그 값만 보고 검증이 'CONFIRMED 가 아니므로 반증'으로 처리해 정답 가설을 버린 회귀(v5 MY09)가 있어,
    관측 가능한 조건으로 LIKELY / NOT_LIKELY_IN_SAMPLE 을 따로 준다.

    LIKELY 조건 (모두 충족):
      - 후보 중 가장 오래된 트랜잭션(trx_started ASC 첫 행)의 age >= LIKELY_BLOCKER_MIN_AGE_SECONDS
      - 격리수준이 REPEATABLE READ 또는 SERIALIZABLE (트랜잭션 내내 같은 스냅샷 유지)
    선후(trx_started 가 HLL 증가 시작보다 이른지)는 이 함수가 보지 않는다 — 호출자가 onset 과 비교한다.
    """
    cands = (candidates_result or {}).get("candidates") or []
    if (candidates_result or {}).get("status") != STATUS_OK or not cands:
        return {"status": "NOT_ASSESSED", "basis": [],
                "note": "후보 조회 결과가 없음 — 블로커가 없다는 뜻이 아니다"}
    oldest = cands[0]
    age = oldest.get("trx_age_seconds")
    iso = str(oldest.get("trx_isolation_level") or "").upper().replace("-", " ")
    basis = [f"age={age}s", f"isolation={iso or 'UNKNOWN'}",
             f"rows_modified={oldest.get('trx_rows_modified')}"]
    read_view = False
    for t in (innodb_status_result or {}).get("transactions") or []:
        if t.get("read_view_observed") and t.get("mysql_thread_id") == oldest.get("connection_id"):
            read_view = True
            basis.append("innodb_status: Trx read view 관측")
    likely = age is not None and age >= LIKELY_BLOCKER_MIN_AGE_SECONDS and (iso in _SNAPSHOT_ISOLATION or read_view)
    return {
        "status": "LIKELY" if likely else "NOT_LIKELY_IN_SAMPLE",
        "connection_id": oldest.get("connection_id"),
        "trx_id": oldest.get("trx_id"),
        "trx_started": str(oldest.get("trx_started")) if oldest.get("trx_started") is not None else None,
        "basis": basis,
        "note": ("확정이 아니다. LIKELY 는 '가장 오래 열린 스냅샷 트랜잭션이 purge 를 막고 있을 가능성이 높음'이다. "
                 "trx_started 가 HLL 증가 시작보다 이른지, 같은 계정·쿼리로 반복되는지 함께 확인할 것. "
                 "NOT_LIKELY_IN_SAMPLE 은 지금 표본 기준이며 반증이 아니다. Aurora reader 의 장기 읽기는 이 표본에 없다."),
    }


def summarize_evidence(candidates_result: Dict[str, Any],
                       history_results: Optional[List[Dict[str, Any]]] = None,
                       innodb_status_result: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """후보/이력/Read View 관측을 합쳐 사건 수준의 증거 등급을 만든다."""
    history_results = history_results or []
    limitations: List[str] = []

    if candidates_result.get("status") not in (STATUS_OK,):
        limitations.append(f"candidates:{candidates_result.get('status')}")
    if candidates_result.get("truncated"):
        limitations.append(f"candidates:TRUNCATED(>{CANDIDATE_REPORT_LIMIT})")
    for h in history_results:
        if h.get("link_status") not in ("VERIFIED_CURRENT_TRANSACTION",):
            limitations.append(f"history[{h.get('thread_id')}]:{h.get('link_status')}")
        if h.get("truncated"):
            limitations.append(f"history[{h.get('thread_id')}]:TRUNCATED")

    read_view_observed = False
    if innodb_status_result:
        if innodb_status_result.get("status") in (STATUS_OK, STATUS_TRUNCATED):
            read_view_observed = any(t.get("read_view_observed")
                                     for t in innodb_status_result.get("transactions", []))
        if innodb_status_result.get("status") != STATUS_OK:
            limitations.append(f"innodb_status:{innodb_status_result.get('status')}")
    else:
        limitations.append("innodb_status:NOT_COLLECTED(opt-in)")

    if read_view_observed:
        level = EVIDENCE_READ_VIEW_OBSERVED
    elif candidates_result.get("returned"):
        level = EVIDENCE_CANDIDATE
    else:
        level = EVIDENCE_UNKNOWN_PARTIAL

    return {
        "evidence_level": level,
        "read_view_observed": read_view_observed,
        "purge_blocker_determination": "NOT_DETERMINED",
        "blocker_assessment": assess_blocker_likelihood(candidates_result, innodb_status_result),
        "snapshot_opening_sql": "UNKNOWN",
        "limitations": limitations,
        "partial": bool(limitations),
        "note": ("증거 등급은 CANDIDATE < READ_VIEW_OBSERVED 이며 어느 등급도 '유일한 "
                 "purge blocker 확정'이 아니다. Aurora 는 reader 장기 읽기를 함께 "
                 "확인하지 않으면 cluster 진단이 PARTIAL 이다."),
    }
