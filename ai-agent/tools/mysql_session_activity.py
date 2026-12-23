"""
MySQL 세션 활동 수집 (읽기 전용, 순수 함수 — DB 연결·AWS 호출 없음)

목적
----
MY-001(세션/연결 상태), MY-004(세션 단위 대기), MY-007(세션별 실행 중 SQL)의
수집 공백을 메운다. 기존 수집 경로는 global_status 의 Threads_connected /
Threads_running 과 같은 "인스턴스 합계"만 제공하므로, 어떤 세션이 무엇을
기다리는지, 무엇을 실행 중인지 판정할 수 없다. 이 모듈은 그 판정에 필요한
performance_schema 조회 SQL 과 결과 정규화만 담당한다.

근거(MySQL 8.4 Reference Manual)
--------------------------------
- 29.12.21.7 performance_schema.threads: PROCESSLIST_* 컬럼과 INSTRUMENTED 플래그.
  PROCESSLIST_TIME 은 "현재 상태의 경과 초"이며 문장 실행 시간과 동일하지 않다.
- 29.12.6.1 events_statements_current: 스레드별 "현재 또는 가장 최근" 문장 1행.
  END_EVENT_ID IS NULL 이면 실행 중, NOT NULL 이면 이미 끝난 문장이다.
- 29.12.4.1 events_waits_current: END_EVENT_ID IS NULL 인 행만 진행 중 대기다.
  EVENT_NAME='idle' 은 대기가 아니라 유휴다.
- 29.12.20.1/.2 setup_consumers / setup_instruments: 소비자나 계측이 꺼져 있으면
  위 테이블은 "비어 있음"을 반환한다. 이 빈 결과는 "대기/문장이 없다"는 증거가
  아니다 — 이 모듈은 그 둘을 NOT_INSTRUMENTED 로 분리한다.
- 17.15.2.1 information_schema.innodb_trx: trx_mysql_thread_id 로 세션에 연결한다.
- 29.12.2.3 setup_instruments (docs.oracle.com/cd/E17952_01/mysql-8.4-en/
  performance-schema-setup-instruments-table.html, 2026-10-25 확인):
  * TIMED 는 YES/NO/NULL 이며 "NULL 은 그 계측이 타이밍을 지원하지 않는다"는 뜻이다.
    메모리 연산은 타이밍되지 않으므로 memory/% 의 TIMED 는 NULL 이다. 따라서
    TIMED 비율은 TIMED IS NOT NULL 인 계측만 분모로 삼아야 한다.
  * ENABLED 되었더라도 TIMED 가 아니면 TIMER_START/END/WAIT 가 NULL 이 된다 —
    "대기가 있다"는 판정과 "대기 시간을 안다"는 판정은 분리해야 한다.
  * PROPERTIES 에 global_statistics 가 있는 계측은 전역 요약만 만들고 스레드/계정
    단위 요약이 없다. memory_summary_by_thread_by_event_name 에 애초에 나타나지
    않으므로 스레드별 메모리 커버리지 분모에서 제외한다.
- 29.12.20.10 Memory Summary Tables / Memory Instrumentation Behavior
  (docs.oracle.com/cd/E17952_01/mysql-8.4-en/performance-schema-memory-summary-tables.html,
  2026-10-25 확인): 메모리 계측은 기본 활성이다. 다만 (a) 스레드가 계측되지
  않았거나 계측이 꺼져 있으면 그 할당은 계측되지 않고, (b) memory/performance_schema/%
  는 전역 요약에만 나타나며, (c) 요약 테이블에는 타이밍 컬럼이 없다.
  HIGH_NUMBER_OF_BYTES_USED 는 최고수위(high water mark)이고 현재값이 아니다.

한계(날조하지 않는 것)
----------------------
- 샘플 1회 관측이다. 관측 시점에 없던 대기/문장은 "발생하지 않았다"가 아니다.
- events_statements_current 의 SQL_TEXT 는 redact 후에만 노출한다(fail-closed).
- 비인용 식별자는 redact 로 제거되지 않는다(mysql_purge_session_evidence 참조).
- 계측 probe 는 계열별로 분리해 판정한다. wait/%, statement/%, memory/% 는 소비자와
  계측 활성 상태가 서로 다르므로 "하나의 평균 비율"로는 어떤 빈 결과도 해석할 수
  없다. 이 모듈은 wait_interpretable / statement_interpretable / memory_interpretable
  을 따로 돌려준다.
- 대기/메모리 조회는 '요청했는데 실패'와 '요청하지 않음'과 '요청했고 결과가 없음'을
  구분한다. 호출자가 요청여부를 선언하지 않으면 OK 로 승격하지 않는다(fail-closed).
- performance_schema.threads.INSTRUMENTED='NO' 인 스레드는 소비자/계측이 전역으로
  켜져 있어도 이벤트를 만들지 않는다. 세션 단위 판정은 이 플래그를 함께 본다.
- 아직 확인하지 못한 것: 특정 RDS/Aurora 파라미터 그룹 기본값에서 어떤 계측 계열이
  꺼져 있는지. 그래서 이 모듈은 기본값을 가정하지 않고 매 수집 시 probe 한다.
- 트랜잭션 ↔ 문장 귀속은 하지 않는다. 그 귀속은 NESTING_EVENT_ID 검증이 필요하며
  mysql_purge_session_evidence.attribute_statement_history 가 담당한다.
"""

import math
from typing import Any, Dict, Iterable, List, Optional

# redact 는 단일 구현만 사용한다(중복 구현 금지). 임포트 실패 시 원문 노출을
# 피하기 위해 모듈 적재 자체를 실패시킨다 — fail-closed.
try:  # 런타임: ai-agent 가 sys.path 루트
    from tools.mysql_purge_session_evidence import (
        STATUS_ERROR,
        STATUS_NOT_INSTRUMENTED,
        STATUS_NOT_OBSERVED,
        STATUS_OK,
        redact_sql,
    )
except ImportError:  # 오프라인 테스트: tools/ 가 직접 sys.path 에 있음
    from mysql_purge_session_evidence import (  # type: ignore[no-redef]
        STATUS_ERROR,
        STATUS_NOT_INSTRUMENTED,
        STATUS_NOT_OBSERVED,
        STATUS_OK,
        redact_sql,
    )

SESSION_REPORT_LIMIT = 50
SESSION_FETCH_LIMIT = SESSION_REPORT_LIMIT + 1
WAIT_THREAD_LIMIT = SESSION_REPORT_LIMIT
STATEMENT_TIMEOUT_MS = 2000

PHASE_IN_PROGRESS = "STATEMENT_IN_PROGRESS"
PHASE_LAST_COMPLETED = "LAST_COMPLETED_STATEMENT"
PHASE_NOT_OBSERVED = "NO_STATEMENT_ROW"

# 필수 소비자: 하나라도 꺼져 있으면 statement/wait 결과의 빈 값은 해석 불가다.
REQUIRED_CONSUMERS = (
    "global_instrumentation",
    "thread_instrumentation",
    "events_statements_current",
    "events_waits_current",
)

# 계열별 필요 소비자. 메모리 요약 테이블은 events_*_current 소비자와 무관하고
# 전역/스레드 계측에만 의존한다(29.12.20.10 Memory Instrumentation Behavior).
INSTRUMENT_FAMILIES = ("wait", "statement", "memory")
FAMILY_CONSUMERS = {
    "wait": ("global_instrumentation", "thread_instrumentation", "events_waits_current"),
    "statement": ("global_instrumentation", "thread_instrumentation",
                  "events_statements_current"),
    "memory": ("global_instrumentation", "thread_instrumentation"),
}

_INSTRUMENT_ROW_PREFIX = "__instruments__"
_THREADS_ROW_NAME = "__threads__"
_LEGACY_INSTRUMENT_ROW = "__instruments__"  # 구 probe 의 wait+memory 혼합 1행

# 공유 상태 집합(mysql_purge_session_evidence)에 없는, 이 모듈 전용 상태.
STATUS_PARTIAL = "PARTIAL"
STATUS_NOT_REQUESTED = "NOT_REQUESTED"

# 보조 조회(wait/memory)의 수집 상태. '실패'와 '미요청'과 '미선언'을 섞지 않는다.
FETCH_FETCHED = "FETCHED"
FETCH_FAILED = "FAILED"
FETCH_NOT_REQUESTED = "NOT_REQUESTED"
FETCH_UNDECLARED = "REQUEST_NOT_DECLARED"

_PICOSECONDS_PER_SECOND = 1_000_000_000_000


# 손상된 입력(bool/NaN/Inf/비정상 크기)을 측정값으로 받아들이지 않기 위한 상한.
_INT_SANE_ABS_MAX = 2 * 18446744073709551615


def _render_sql(template: str, **fragments: Any) -> str:
    """고정 SQL 템플릿의 {name} 자리를 모듈 상수(int)·'%s' 자리표시자 목록(str)으로 채운다.

    호출자 입력 값은 여기로 넣지 않고 %s 로 바인딩한다. 중괄호 규칙은 str.format 과 같다.
    """
    for name, value in fragments.items():
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError("SQL fragment %r must be an int or a fixed str" % name)
    return template.format(**fragments)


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


def _picoseconds_to_seconds(value: Any, digits: int = 6) -> Optional[float]:
    raw = _as_int(value)
    if raw is None or raw < 0:
        return None
    return round(raw / _PICOSECONDS_PER_SECOND, digits)


# ─────────────────────────────────────────────────────────────────────────────
# 읽기 전용 쿼리 빌더
#   - 식별자 보간 없음. 값은 모두 드라이버 파라미터(%s)로만 전달한다.
#   - 모든 조회에 MAX_EXECUTION_TIME 힌트를 둔다(세션 상한과 별개의 2차 방어).
# ─────────────────────────────────────────────────────────────────────────────

def build_instrumentation_probe_query() -> str:
    """세션 수집 결과를 해석할 수 있는지 계열별로 판정하는 SQL (파라미터 없음).

    반환 행
    -------
    - 소비자 1행/소비자 (name=소비자명, enabled='YES'/'NO')
    - 계측 계열 1행 (name='__instruments__wait' / '...statement' / '...memory'),
      enabled_ratio_pct = ENABLED='YES' 비율, timed_ratio_pct = TIMED='YES' 비율
      (분모는 TIMED IS NOT NULL 인 계측만 — memory/% 는 TIMED 가 NULL 이라 NULL),
      instrument_count = 해당 계열 계측 수
    - 스레드 계측 1행 (name='__threads__'), enabled_ratio_pct = INSTRUMENTED='YES'
      비율, instrument_count = 대상 스레드 수

    계열을 분리하는 이유: wait/statement/memory 의 소비자와 계측 활성 상태는 서로
    다르다. 하나의 평균 비율로는 어떤 빈 결과도 해석할 수 없다.
    memory/% 중 PROPERTIES 에 global_statistics 가 있는 계측은 스레드별 요약을
    만들지 않으므로(29.12.2.3) 스레드 커버리지 분모에서 제외한다.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */ NAME AS name, ENABLED AS enabled, "
        "NULL AS enabled_ratio_pct, NULL AS timed_ratio_pct, NULL AS instrument_count "
        "FROM performance_schema.setup_consumers "
        "WHERE NAME IN ('global_instrumentation','thread_instrumentation',"
        "'events_statements_current','events_waits_current') "
        "UNION ALL "
        "SELECT CONCAT('{prefix}', CASE "
        "WHEN NAME LIKE 'wait/%' THEN 'wait' "
        "WHEN NAME LIKE 'statement/%' THEN 'statement' "
        "ELSE 'memory' END) AS name, NULL AS enabled, "
        "ROUND(100.0 * SUM(ENABLED = 'YES') / NULLIF(COUNT(*), 0), 2) AS enabled_ratio_pct, "
        "ROUND(100.0 * SUM(TIMED = 'YES') / NULLIF(SUM(TIMED IS NOT NULL), 0), 2) "
        "AS timed_ratio_pct, "
        "COUNT(*) AS instrument_count "
        "FROM performance_schema.setup_instruments "
        "WHERE NAME LIKE 'wait/%' OR NAME LIKE 'statement/%' "
        "OR (NAME LIKE 'memory/%' AND FIND_IN_SET('global_statistics', PROPERTIES) = 0) "
        "GROUP BY name "
        "UNION ALL "
        "SELECT '{threads}' AS name, NULL AS enabled, "
        "ROUND(100.0 * SUM(INSTRUMENTED = 'YES') / NULLIF(COUNT(*), 0), 2) "
        "AS enabled_ratio_pct, NULL AS timed_ratio_pct, COUNT(*) AS instrument_count "
        "FROM performance_schema.threads WHERE PROCESSLIST_ID IS NOT NULL",
        timeout=STATEMENT_TIMEOUT_MS, prefix=_INSTRUMENT_ROW_PREFIX,
        threads=_THREADS_ROW_NAME)


def build_session_activity_query() -> str:
    """세션별 상태 + 현재/최근 문장 + 열린 트랜잭션 조회 SQL.

    파라미터 순서: (min_duration_seconds:int, fetch_limit:int)
    - min_duration_seconds 는 PROCESSLIST_TIME 하한이다. PROCESSLIST_TIME 은
      '현재 상태의 경과 초'이므로 문장 실행 시간의 하한으로만 쓴다.
    - 자기 세션(CONNECTION_ID())은 제외한다 — 진단 자신을 결과로 보고하지 않는다.
    - 유휴 세션도 트랜잭션이 열려 있으면 남긴다(idle in transaction 판정에 필요).
    - fetch_limit 은 보고 상한+1 로 호출해 truncation 을 탐지한다.
    - 최상위 문장은 NESTING_EVENT_LEVEL=0 이다. 트랜잭션 부모 ID가 있을 수
      있으므로 NESTING_EVENT_ID IS NULL 조건으로 고르면 정상 문장을 누락한다.
      MySQL 8.4 Reference Manual: events_statements_current, NESTING_EVENT_* columns.
    """
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    NOW(6) AS observed_at,\n"
        "    t.THREAD_ID AS ps_thread_id,\n"
        "    t.PROCESSLIST_ID AS connection_id,\n"
        "    t.PROCESSLIST_USER AS user,\n"
        "    t.PROCESSLIST_HOST AS host,\n"
        "    t.PROCESSLIST_DB AS db,\n"
        "    t.PROCESSLIST_COMMAND AS command,\n"
        "    t.PROCESSLIST_TIME AS state_time_seconds,\n"
        "    t.PROCESSLIST_STATE AS state,\n"
        "    t.INSTRUMENTED AS instrumented,\n"
        "    s.EVENT_ID AS statement_event_id,\n"
        "    s.END_EVENT_ID AS statement_end_event_id,\n"
        "    s.DIGEST AS statement_digest,\n"
        "    s.CURRENT_SCHEMA AS statement_schema,\n"
        "    s.TIMER_WAIT AS statement_timer_wait_ps,\n"
        "    s.LOCK_TIME AS statement_lock_time_ps,\n"
        "    s.ROWS_EXAMINED AS statement_rows_examined,\n"
        "    s.ROWS_SENT AS statement_rows_sent,\n"
        "    s.NO_INDEX_USED AS statement_no_index_used,\n"
        "    s.NO_GOOD_INDEX_USED AS statement_no_good_index_used,\n"
        "    s.SQL_TEXT AS statement_sql,\n"
        "    x.trx_id AS trx_id,\n"
        "    x.trx_state AS trx_state,\n"
        "    x.trx_started AS trx_started,\n"
        "    TIMESTAMPDIFF(SECOND, x.trx_started, NOW()) AS trx_age_seconds,\n"
        "    x.trx_rows_locked AS trx_rows_locked,\n"
        "    x.trx_rows_modified AS trx_rows_modified\n"
        "FROM performance_schema.threads t\n"
        "LEFT JOIN performance_schema.events_statements_current s\n"
        "    ON s.THREAD_ID = t.THREAD_ID AND s.NESTING_EVENT_LEVEL = 0\n"
        "LEFT JOIN information_schema.innodb_trx x\n"
        "    ON x.trx_mysql_thread_id = t.PROCESSLIST_ID\n"
        "WHERE t.PROCESSLIST_ID IS NOT NULL\n"
        "  AND t.PROCESSLIST_ID <> CONNECTION_ID()\n"
        "  AND (t.PROCESSLIST_TIME >= %s OR x.trx_id IS NOT NULL)\n"
        "ORDER BY (x.trx_id IS NOT NULL) DESC, t.PROCESSLIST_TIME DESC\n"
        "LIMIT %s",
        timeout=STATEMENT_TIMEOUT_MS)


def build_session_wait_query(thread_count: int) -> str:
    """지정 스레드들의 진행 중 대기 1건씩 조회 SQL.

    파라미터 순서: thread_id * thread_count
    END_EVENT_ID IS NULL 인 행만 진행 중 대기다. idle 은 대기가 아니라 유휴다.
    """
    count = _as_int(thread_count)
    if count is None or count < 1 or count > WAIT_THREAD_LIMIT:
        raise ValueError(
            f"thread_count must be 1..{WAIT_THREAD_LIMIT} (got {thread_count!r})"
        )
    placeholders = ", ".join(["%s"] * count)
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    THREAD_ID AS ps_thread_id,\n"
        "    EVENT_NAME AS wait_event_name,\n"
        "    OPERATION AS wait_operation,\n"
        "    OBJECT_SCHEMA AS wait_object_schema,\n"
        "    OBJECT_NAME AS wait_object_name,\n"
        "    INDEX_NAME AS wait_index_name,\n"
        "    TIMER_WAIT AS wait_timer_wait_ps,\n"
        "    NUMBER_OF_BYTES AS wait_bytes\n"
        "FROM performance_schema.events_waits_current\n"
        "WHERE THREAD_ID IN ({placeholders})\n"
        "  AND END_EVENT_ID IS NULL\n"
        "  AND EVENT_NAME <> 'idle'",
        timeout=STATEMENT_TIMEOUT_MS, placeholders=placeholders)


def build_session_memory_query(thread_count: int) -> str:
    """지정 스레드들의 현재 메모리 사용량 조회 SQL (opt-in).

    memory/% 계측은 기본적으로 일부만 켜져 있다. 합계가 0 이거나 행이 없으면
    '메모리를 쓰지 않았다'가 아니라 '계측되지 않았다'로 해석해야 한다.
    파라미터 순서: thread_id * thread_count
    """
    count = _as_int(thread_count)
    if count is None or count < 1 or count > WAIT_THREAD_LIMIT:
        raise ValueError(
            f"thread_count must be 1..{WAIT_THREAD_LIMIT} (got {thread_count!r})"
        )
    placeholders = ", ".join(["%s"] * count)
    return _render_sql(
        "SELECT /*+ MAX_EXECUTION_TIME({timeout}) */\n"
        "    THREAD_ID AS ps_thread_id,\n"
        "    SUM(CURRENT_NUMBER_OF_BYTES_USED) AS current_bytes_used,\n"
        "    MAX(HIGH_NUMBER_OF_BYTES_USED) AS high_bytes_used,\n"
        "    SUM(CURRENT_COUNT_USED) AS current_allocations\n"
        "FROM performance_schema.memory_summary_by_thread_by_event_name\n"
        "WHERE THREAD_ID IN ({placeholders})\n"
        "GROUP BY THREAD_ID",
        timeout=STATEMENT_TIMEOUT_MS, placeholders=placeholders)


# ─────────────────────────────────────────────────────────────────────────────
# 결과 정규화
# ─────────────────────────────────────────────────────────────────────────────

def _as_ratio(value: Any) -> Optional[float]:
    """비율(0~100) 변환. 변환 불가/비유한 값은 '모른다'(None)로 둔다."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, 2)


def _empty_coverage() -> Dict[str, Dict[str, Any]]:
    return {
        family: {"enabled_pct": None, "timed_pct": None, "instrument_count": None,
                 "timing_supported": None if family != "memory" else False,
                 "coverage_state": "UNKNOWN"}
        for family in INSTRUMENT_FAMILIES
    }


def _family_from_probe_name(name: Any) -> Optional[str]:
    if not isinstance(name, str) or not name.startswith(_INSTRUMENT_ROW_PREFIX):
        return None
    family = name[len(_INSTRUMENT_ROW_PREFIX):]
    return family if family in INSTRUMENT_FAMILIES else None


def normalize_instrumentation(rows: Optional[Iterable[Dict[str, Any]]]) -> Dict[str, Any]:
    """계측 probe 결과를 '어떤 계열의 빈 결과를 해석할 수 있는가'로 정규화한다.

    계열(wait/statement/memory)마다 소비자와 계측 활성 상태가 다르므로 판정도
    계열별로 분리한다. 하나라도 섞어 평균을 내면 "대기는 못 보는데 메모리는
    켜져 있어서 비율이 올라간" 상태를 해석 가능으로 오판한다.
    """
    if rows is None:
        return {
            "status": STATUS_ERROR,
            "consumers": {},
            "disabled_consumers": [],
            "missing_consumers": list(REQUIRED_CONSUMERS),
            "instrument_coverage": _empty_coverage(),
            "thread_instrumented_pct": None,
            "threads_seen": None,
            "probe_shape": "NO_ROWS",
            "wait_interpretable": False,
            "statement_interpretable": False,
            "memory_interpretable": False,
            "wait_partial": False,
            "statement_partial": False,
            "memory_partial": False,
            "family_partial": {family: False for family in INSTRUMENT_FAMILIES},
            "interpretable": False,
            "family_notes": {
                family: "계측 probe 실패 — 빈 결과를 '이벤트 없음'으로 해석 금지"
                for family in INSTRUMENT_FAMILIES
            },
            "note": "계측 probe 결과 없음(None) — 빈 수집 결과를 '이벤트 없음'으로 해석 금지",
        }

    consumers: Dict[str, Optional[bool]] = {name: None for name in REQUIRED_CONSUMERS}
    coverage = _empty_coverage()
    thread_pct: Optional[float] = None
    threads_seen: Optional[int] = None
    legacy_rows = 0
    for row in rows:
        name = row.get("name")
        family = _family_from_probe_name(name)
        if family is not None:
            coverage[family] = {
                "enabled_pct": _as_ratio(row.get("enabled_ratio_pct")),
                "timed_pct": _as_ratio(row.get("timed_ratio_pct")),
                "instrument_count": _as_int(row.get("instrument_count")),
                # memory/% 는 TIMED 가 NULL 이다(29.12.2.3) — 타이밍 미지원이 정상.
                "timing_supported": _as_ratio(row.get("timed_ratio_pct")) is not None,
            }
            continue
        if name == _LEGACY_INSTRUMENT_ROW:
            # 구 probe 의 wait+memory 혼합 1행. 어떤 계열도 이 값으로 판정하지 않는다.
            legacy_rows += 1
            continue
        if name == _THREADS_ROW_NAME:
            thread_pct = _as_ratio(row.get("enabled_ratio_pct"))
            threads_seen = _as_int(row.get("instrument_count"))
            continue
        if name in consumers:
            consumers[name] = str(row.get("enabled", "")).upper() == "YES"

    missing = [name for name, enabled in consumers.items() if enabled is None]
    disabled = [name for name, enabled in consumers.items() if enabled is False]

    family_interpretable: Dict[str, bool] = {}
    family_partial: Dict[str, bool] = {}
    family_notes: Dict[str, str] = {}
    for family in INSTRUMENT_FAMILIES:
        needed = FAMILY_CONSUMERS[family]
        off = [name for name in needed if consumers.get(name) is False]
        unknown = [name for name in needed if consumers.get(name) is None]
        enabled_pct = coverage[family]["enabled_pct"]
        # enabled_pct 는 0..100 백분율이다. 부분 계측(0<pct<100)을 '전부 켜짐'과
        # 같은 판정으로 올리면 1% 만 켜진 서버에서 미계측 99% 를 '이벤트 없음'
        # 으로 오판한다. 부재 판정은 100% 일 때만 허용한다.
        if enabled_pct is None:
            coverage_state = "UNKNOWN"
        elif enabled_pct <= 0:
            coverage_state = "NONE"
        elif enabled_pct >= 100:
            coverage_state = "FULL"
        else:
            coverage_state = "PARTIAL"
        coverage[family]["coverage_state"] = coverage_state
        family_partial[family] = (coverage_state == "PARTIAL"
                                  and not off and not unknown)
        if off or unknown:
            family_interpretable[family] = False
            family_notes[family] = (
                f"{family} 소비자 미충족 — 빈 결과는 '없음'이 아니라 '미계측'이다. "
                f"disabled={off or None}, unknown={unknown or None}"
            )
        elif coverage_state == "UNKNOWN":
            family_interpretable[family] = False
            family_notes[family] = (
                f"{family} 계측 활성 비율을 알 수 없음(probe 행 부재) — 해석 보류"
            )
        elif coverage_state == "NONE":
            family_interpretable[family] = False
            family_notes[family] = (
                f"{family} 계측이 전부 꺼져 있음(enabled_pct={enabled_pct}%) — "
                "빈 결과는 '미계측'이다"
            )
        elif coverage_state == "PARTIAL":
            family_interpretable[family] = False
            family_notes[family] = (
                f"{family} 계측이 부분 적용임(enabled_pct={enabled_pct}%, 100% 아님) — "
                "켜진 계측기에서 관측된 행은 그대로 유효하지만, 빈 결과를 "
                "'없음'으로 단정할 수 없다(미계측 계측기 구간이 남아 있다)"
            )
        else:
            family_interpretable[family] = True
            timed = coverage[family]["timed_pct"]
            if family == "memory":
                family_notes[family] = (
                    "memory 계측 활성 — 단 global_statistics 계측은 스레드별 요약이 "
                    "없어 합계는 전체 사용량이 아니다. 타이밍은 지원되지 않는다."
                )
            elif timed is None or timed <= 0:
                family_notes[family] = (
                    f"{family} 계측은 켜져 있으나 TIMED 비율={timed} — 이벤트 발생은 "
                    "판정 가능하지만 소요 시간은 NULL 일 수 있다"
                )
            else:
                family_notes[family] = (
                    f"{family} 계측 활성(enabled_pct={enabled_pct}%, timed_pct={timed}%) — "
                    "빈 결과를 '관측 시점에 이벤트 없음'으로 해석 가능"
                )

    if legacy_rows:
        probe_shape = "LEGACY_CONFLATED"
    elif all(coverage[f]["enabled_pct"] is not None for f in INSTRUMENT_FAMILIES):
        probe_shape = "PER_FAMILY"
    else:
        probe_shape = "PARTIAL_FAMILIES"

    # statement/wait 둘 다 해석 가능할 때만 전체 해석 가능으로 본다(보수적).
    interpretable = (family_interpretable["wait"]
                     and family_interpretable["statement"])
    if all(family_interpretable.values()):
        status = STATUS_OK
    elif not any(family_interpretable.values()) and not any(family_partial.values()):
        status = STATUS_NOT_INSTRUMENTED
    else:
        status = STATUS_PARTIAL

    note_parts = [f"probe_shape={probe_shape}"]
    if legacy_rows:
        note_parts.append(
            "구 probe 의 wait+memory 혼합 비율 행이 들어왔다 — 계열 판정에 쓰지 않았다")
    if thread_pct is not None and thread_pct < 100:
        note_parts.append(
            f"스레드 계측 비율={thread_pct}% — INSTRUMENTED='NO' 스레드는 전역 계측과 "
            "무관하게 이벤트를 만들지 않는다")
    partial_families = [f for f, is_partial in family_partial.items() if is_partial]
    if partial_families:
        note_parts.append(
            f"부분 계측 계열={partial_families} — 0<enabled_pct<100 이므로 해당 "
            "계열의 빈 결과는 부재 판정에 쓸 수 없다")

    return {
        "status": status,
        "consumers": consumers,
        "disabled_consumers": disabled,
        "missing_consumers": missing,
        "instrument_coverage": coverage,
        "thread_instrumented_pct": thread_pct,
        "threads_seen": threads_seen,
        "probe_shape": probe_shape,
        "wait_interpretable": family_interpretable["wait"],
        "statement_interpretable": family_interpretable["statement"],
        "memory_interpretable": family_interpretable["memory"],
        "wait_partial": family_partial["wait"],
        "statement_partial": family_partial["statement"],
        "memory_partial": family_partial["memory"],
        "family_partial": family_partial,
        "interpretable": interpretable,
        "family_notes": family_notes,
        "note": "; ".join(note_parts),
    }


def _instrumented_flag(value: Any) -> Optional[bool]:
    """performance_schema.threads.INSTRUMENTED 를 3상태로 읽는다.

    YES/NO 만 단정하고, NULL·빈값·예상 밖 문자열은 None(불명)이다. 불명을 False
    로 접으면 "이 스레드는 INSTRUMENTED='NO' 다"라는 없는 관측을 만들어낸다.
    """
    if value is None:
        return None
    text = str(value).strip().upper()
    if text == "YES":
        return True
    if text == "NO":
        return False
    return None


def _statement_phase(row: Dict[str, Any]) -> str:
    if row.get("statement_event_id") is None:
        return PHASE_NOT_OBSERVED
    if row.get("statement_end_event_id") is None:
        return PHASE_IN_PROGRESS
    return PHASE_LAST_COMPLETED


def _index_by_thread(rows: Optional[Iterable[Dict[str, Any]]]) -> Dict[Any, List[Dict[str, Any]]]:
    indexed: Dict[Any, List[Dict[str, Any]]] = {}
    if rows is None:
        return indexed
    for row in rows:
        indexed.setdefault(row.get("ps_thread_id"), []).append(row)
    return indexed


def _fetch_state(rows: Any, requested: Optional[bool]) -> str:
    """보조 조회의 상태. '실패'와 '미요청'과 '미선언'을 섞지 않는다.

    호출자가 요청여부를 선언하지 않으면(None) 결과가 없는 이유를 알 수 없으므로
    OK 로 승격하지 않고 REQUEST_NOT_DECLARED 로 남긴다 — fail-closed.
    """
    if rows is not None:
        return FETCH_FETCHED
    if requested is True:
        return FETCH_FAILED
    if requested is False:
        return FETCH_NOT_REQUESTED
    return FETCH_UNDECLARED


_FETCH_NOTES = {
    FETCH_FAILED: "조회를 요청했으나 실패 — 빈 결과를 '없음'으로 해석 금지",
    FETCH_NOT_REQUESTED: "조회를 요청하지 않음 — 0/없음이 아니라 미수집이다",
    FETCH_UNDECLARED: ("요청여부가 선언되지 않아 실패와 미요청을 구분할 수 없음 — "
                       "'없음'으로 해석 금지"),
}


def normalize_sessions(
    rows: Optional[Iterable[Dict[str, Any]]],
    instrumentation: Optional[Dict[str, Any]] = None,
    wait_rows: Optional[Iterable[Dict[str, Any]]] = None,
    memory_rows: Optional[Iterable[Dict[str, Any]]] = None,
    report_limit: int = SESSION_REPORT_LIMIT,
    waits_requested: Optional[bool] = None,
    memory_requested: Optional[bool] = None,
) -> Dict[str, Any]:
    """세션 활동 조회 결과를 세션 목록으로 정규화한다.

    - 상위 report_limit 개만 반환하고 그보다 많으면 truncated=True 로 알린다.
    - SQL 은 redact_sql 을 통과한 것만 노출한다.
    - 실행 중 문장과 '가장 최근에 끝난 문장'을 phase 로 구분한다. 후자의 지표를
      현재 실행 중인 부하로 보고하지 않는다.
    - state_time_seconds 는 현재 상태의 경과 초다. 문장 실행 시간이 아니다.
    - wait/memory 는 계열별 계측 해석 가능성과 스레드별 INSTRUMENTED 를 함께 보고
      '요청했는데 실패 / 요청하지 않음 / 요청했고 관측 없음'을 구분한다.
      waits_requested / memory_requested 를 넘기지 않으면 OK 로 승격하지 않는다.
    """
    if rows is None:
        return {
            "status": STATUS_ERROR,
            "observed_at": None,
            "sessions": [],
            "returned": 0,
            "truncated": False,
            "instrumentation": instrumentation,
            "note": "조회 결과 없음(None) — 빈 목록을 '활동 없음'으로 해석하지 말 것",
        }

    rows = list(rows)
    truncated = len(rows) > report_limit
    waits = _index_by_thread(wait_rows)
    memory = _index_by_thread(memory_rows)
    probe = instrumentation or {}
    # 구 probe 결과(계열 분리 전)는 interpretable 하나만 갖는다. 그 경우에도
    # 계열별 판정을 임의로 True 로 올리지 않는다.
    wait_interpretable = bool(probe.get("wait_interpretable",
                                        probe.get("interpretable", False)))
    statement_interpretable = bool(probe.get("statement_interpretable",
                                             probe.get("interpretable", False)))
    memory_interpretable = bool(probe.get("memory_interpretable", False))
    # 부분 계측(0<enabled_pct<100)은 '미계측'도 '전부 켜짐'도 아니다. 관측된 행은
    # 그대로 보고하고, 빈 결과만 부재 판정에서 제외한다.
    wait_partial = bool(probe.get("wait_partial", False))
    statement_partial = bool(probe.get("statement_partial", False))
    memory_partial = bool(probe.get("memory_partial", False))
    interpretable = wait_interpretable and statement_interpretable
    wait_fetch = _fetch_state(wait_rows, waits_requested)
    memory_fetch = _fetch_state(memory_rows, memory_requested)

    sessions: List[Dict[str, Any]] = []
    observed_at = None
    for row in rows[:report_limit]:
        observed_at = observed_at or row.get("observed_at")
        phase = _statement_phase(row)
        sql = redact_sql(row.get("statement_sql"))
        thread_id = row.get("ps_thread_id")
        wait_list = sorted(
            waits.get(thread_id, []),
            key=lambda w: _as_int(w.get("wait_timer_wait_ps")) or -1,
            reverse=True,
        )
        trx_id = row.get("trx_id")
        command = (row.get("command") or "").strip()

        session: Dict[str, Any] = {
            "ps_thread_id": thread_id,
            "connection_id": row.get("connection_id"),
            "user": row.get("user"),
            "host": row.get("host"),
            "db": row.get("db"),
            "command": row.get("command"),
            "state": row.get("state"),
            "state_time_seconds": _as_int(row.get("state_time_seconds")),
            "state_time_is_statement_duration": False,
            # YES/NO 만 단정하고, 값이 없거나 해석 불가면 None(불명)으로 둔다.
            # 과거에는 불명을 False 로 접어 "INSTRUMENTED='NO' 다"라고 단정했다.
            "instrumented": _instrumented_flag(row.get("instrumented")),
            "statement_phase": phase,
            "statement_digest": row.get("statement_digest"),
            "statement_schema": row.get("statement_schema"),
            "statement_duration_seconds": _picoseconds_to_seconds(row.get("statement_timer_wait_ps")),
            "statement_lock_seconds": _picoseconds_to_seconds(row.get("statement_lock_time_ps")),
            "statement_rows_examined": _as_int(row.get("statement_rows_examined")),
            "statement_rows_sent": _as_int(row.get("statement_rows_sent")),
            "statement_no_index_used": _as_int(row.get("statement_no_index_used")),
            "statement_no_good_index_used": _as_int(row.get("statement_no_good_index_used")),
            "statement_sql": sql,
            "trx_id": trx_id,
            "trx_state": row.get("trx_state"),
            "trx_age_seconds": _as_int(row.get("trx_age_seconds")),
            "trx_rows_locked": _as_int(row.get("trx_rows_locked")),
            "trx_rows_modified": _as_int(row.get("trx_rows_modified")),
            "idle_in_transaction": bool(trx_id) and command.lower() == "sleep",
            "current_waits": [
                {
                    "event_name": w.get("wait_event_name"),
                    "operation": w.get("wait_operation"),
                    "object_schema": w.get("wait_object_schema"),
                    "object_name": w.get("wait_object_name"),
                    "index_name": w.get("wait_index_name"),
                    "wait_seconds_so_far": _picoseconds_to_seconds(w.get("wait_timer_wait_ps")),
                    "bytes": _as_int(w.get("wait_bytes")),
                }
                for w in wait_list
            ],
        }

        thread_instrumented = session["instrumented"]
        session["wait_fetch_state"] = wait_fetch
        if session["current_waits"]:
            session["wait_status"] = STATUS_OK
            session["wait_note"] = "샘플 1회 관측 — 누적 대기 시간이 아니다"
        elif wait_fetch != FETCH_FETCHED:
            session["wait_status"] = (STATUS_ERROR if wait_fetch == FETCH_FAILED
                                      else STATUS_NOT_REQUESTED
                                      if wait_fetch == FETCH_NOT_REQUESTED
                                      else STATUS_NOT_OBSERVED)
            session["wait_note"] = _FETCH_NOTES[wait_fetch]
        elif thread_instrumented is False:
            session["wait_status"] = STATUS_NOT_INSTRUMENTED
            session["wait_note"] = (
                "이 스레드는 INSTRUMENTED='NO' 다 — 전역 계측과 무관하게 이벤트를 "
                "만들지 않으므로 '대기 없음'으로 단정 불가")
        elif thread_instrumented is None:
            session["wait_status"] = STATUS_PARTIAL
            session["wait_note"] = (
                "이 스레드의 계측 여부(INSTRUMENTED)를 수집하지 못했다 — 불명이므로 "
                "'대기 없음'으로도 '미계측'으로도 단정 불가")
        elif wait_partial:
            session["wait_status"] = STATUS_PARTIAL
            session["wait_note"] = (
                "대기 미관측 — wait 계측이 부분 적용(0<enabled_pct<100)이라 부재 판정 "
                "불가. 꺼진 계측기의 대기는 애초에 행을 만들지 않는다")
        elif not wait_interpretable:
            session["wait_status"] = STATUS_NOT_INSTRUMENTED
            session["wait_note"] = (
                "대기 미관측 — wait 계열 계측 미충족이라 '대기 없음'으로 단정 불가")
        else:
            session["wait_status"] = STATUS_OK
            session["wait_note"] = "관측 시점에 진행 중 대기 없음(이력 아님)"

        mem_rows = memory.get(thread_id, [])
        session["memory"] = {
            "fetch_state": memory_fetch,
            "current_bytes_used": None,
            "high_bytes_used": None,
            "current_allocations": None,
        }
        if mem_rows:
            mem = mem_rows[0]
            session["memory"].update({
                "status": STATUS_OK,
                "current_bytes_used": _as_int(mem.get("current_bytes_used")),
                "high_bytes_used": _as_int(mem.get("high_bytes_used")),
                "current_allocations": _as_int(mem.get("current_allocations")),
                "note": ("스레드별 요약을 만드는 memory/% 계측의 합계다. PROPERTIES 에 "
                         "global_statistics 가 있는 계측(예: memory/performance_schema/%)은 "
                         "전역 요약만 있어 포함되지 않으므로 전체 사용량이 아니다. "
                         "high_bytes_used 는 최고수위이고 현재값이 아니다."),
            })
        elif memory_fetch != FETCH_FETCHED:
            session["memory"].update({
                "status": (STATUS_ERROR if memory_fetch == FETCH_FAILED
                           else STATUS_NOT_REQUESTED
                           if memory_fetch == FETCH_NOT_REQUESTED
                           else STATUS_NOT_OBSERVED),
                "note": _FETCH_NOTES[memory_fetch] + " (0 바이트로 해석 금지)",
            })
        elif thread_instrumented is False:
            session["memory"].update({
                "status": STATUS_NOT_INSTRUMENTED,
                "note": ("이 스레드는 INSTRUMENTED='NO' 라 할당이 계측되지 않는다 — "
                         "0 으로 해석 금지"),
            })
        elif thread_instrumented is None:
            session["memory"].update({
                "status": STATUS_PARTIAL,
                "note": ("이 스레드의 INSTRUMENTED 값을 수집하지 못했다 — 계측 여부 "
                         "불명이므로 0 으로도, 미계측으로도 단정 금지"),
            })
        elif memory_partial:
            session["memory"].update({
                "status": STATUS_PARTIAL,
                "note": ("memory 계측이 부분 적용(0<enabled_pct<100) — 요약 행 부재를"
                         " 0 바이트나 '할당 없음'으로 단정 금지"),
            })
        elif not memory_interpretable:
            session["memory"].update({
                "status": STATUS_NOT_INSTRUMENTED,
                "note": "memory 계열 계측 미충족 — 0 으로 해석 금지",
            })
        else:
            session["memory"].update({
                "status": STATUS_NOT_OBSERVED,
                "note": ("계측은 켜져 있으나 이 스레드의 요약 행이 없음 — 스레드별 요약을 "
                         "만드는 계측에서 아직 할당이 없었다는 뜻이다"),
            })

        if phase != PHASE_NOT_OBSERVED:
            session["statement_status"] = STATUS_OK
        elif thread_instrumented is False:
            session["statement_status"] = STATUS_NOT_INSTRUMENTED
        elif thread_instrumented is None or statement_partial:
            session["statement_status"] = STATUS_PARTIAL
        elif not statement_interpretable:
            session["statement_status"] = STATUS_NOT_INSTRUMENTED
        else:
            session["statement_status"] = STATUS_NOT_OBSERVED

        sessions.append(session)

    degraded = [state for state in (wait_fetch, memory_fetch)
                if state in (FETCH_FAILED, FETCH_UNDECLARED)]
    unknown_instrumented = sum(1 for s in sessions if s["instrumented"] is None)
    if not sessions:
        status = STATUS_NOT_OBSERVED
    elif (degraded or wait_partial or statement_partial or memory_partial
          or unknown_instrumented):
        status = STATUS_PARTIAL
    else:
        status = STATUS_OK

    return {
        "status": status,
        "observed_at": observed_at,
        "sessions": sessions,
        "returned": len(sessions),
        "truncated": truncated,
        "instrumentation": instrumentation,
        "wait_collection": {"fetch_state": wait_fetch,
                            "interpretable": wait_interpretable,
                            "partial_coverage": wait_partial},
        "memory_collection": {"fetch_state": memory_fetch,
                              "interpretable": memory_interpretable,
                              "partial_coverage": memory_partial},
        "statement_collection": {"interpretable": statement_interpretable,
                                 "partial_coverage": statement_partial},
        "sessions_with_unknown_instrumentation": unknown_instrumented,
        "note": (
            "세션 활동 1회 샘플이다. state_time_seconds 는 현재 상태 경과 초이며 "
            f"문장 실행 시간이 아니다. statement_phase={PHASE_LAST_COMPLETED} 인 지표는 "
            "이미 끝난 문장의 값이므로 현재 부하로 보고하지 않는다. "
            f"wait_fetch={wait_fetch}, memory_fetch={memory_fetch}."
        ),
    }
