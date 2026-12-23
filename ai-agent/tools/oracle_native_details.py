"""
Oracle Native 상세 공백 보완 (V$ 전용, 경계 고정, 저부하 기본 / 고부하 opt-in)

왜 별도 모듈인가:
  tools/oracle_readonly_evidence.py 의 기존 섹션은 "누가 누구를 막는가 / 무엇이 차 있는가"
  까지는 돌려주지만, 다음 다섯 가지는 **수집 자체가 없었다**. 이 모듈은 그 공백만 메우고
  기존 섹션·기존 호출 계약(rows/details/source_status)을 바꾸지 않는다. 새 @tool 을 만들지
  않고 기존 get_oracle_session_evidence / get_oracle_storage_evidence 의 details 섹션으로만
  연결한다(도구 수를 늘리지 않는다는 기존 방침).

기존 수집 경로와의 중복 검사 결과(2026-10-25, repos/PRODUCTION·WORKSHOP 전 소스 대조):
  - ai-agent/tools/*.py 에는 V$TRANSACTION / V$SESSTAT / V$STATNAME / V$PARAMETER /
    V$PGASTAT / V$LOG / V$DATAGUARD_STATS / V$SQL_WORKAREA_ACTIVE 질의가 **하나도 없다**
    (ai-agent/daily/collectors.py 의 v$parameter 언급은 주석뿐이다). 즉 에이전트가 사건
    시점에 부를 수 있는 경로에서는 전부 미수집이었다.
  - custom-metrics 쪽 주기 수집 YAML(리드 소관, 이 작업에서 편집하지 않음)에는 **집계만**
    있다. 아래는 그 집계가 못 돌려주는 부분만 담는다. 중복 수집이 아니다:
      * standard.yaml#gapc_active_transactions : V$TRANSACTION 의 COUNT/MAX(used_ublk)/
        장시간건수. 같은 파일 주석이 "세션 매핑 없음" 을 명시한다 → **어느 세션의 어느
        트랜잭션인지**가 없어 조치 대상을 고를 수 없었다.
      * standard.yaml#std_pga_stats : V$PGASTAT 중 auto target/allocated/inuse/freeable.
        같은 파일 주석이 "구성값(PGA_AGGREGATE_TARGET/LIMIT)이 아님" 을 명시한다 →
        **구성 한도 대비 어디까지 왔는가**와 작업영역 상한/과할당 누적이 없었다.
      * standard.yaml#gapc_session_cursor_usage : sid + 'opened cursors current' +
        open_cursors 한도. sid 는 재사용되는 값이라 **세션 동일성이 없고**, 누적
        ('opened cursors cumulative')이 없어 '지금 많다' 와 '계속 새로 열고 있다' 를
        구분할 수 없었다.
      * sqlserver-oracle-gap-expansion.md#OR-2 가 요구한 V$LOG 집계는 그룹 수 합계다 →
        **어느 그룹/스레드가 몇 바이트로 어떤 상태인지**가 없었다.
      * deep.yaml#deep_dataguard_lag : V$DATAGUARD_STATS 의 lag 값만 초로 환산한다 →
        TIME_COMPUTED/DATUM_TIME 이 없어 **'지연 0' 과 '값이 갱신되지 않음(수신 중단)'
        을 구분할 수 없었다**. 공식 문서가 바로 이 구분을 DATUM_TIME 으로 하라고 적는다.
      * V$SQL_WORKAREA_ACTIVE 는 어떤 YAML·도구에도 없다(완전 미수집).

공식 문서 근거(열 존재/의미/버전 확인에 사용. 실 DB 로는 검증하지 않았다 — live_verified=false):
  V$TRANSACTION   19c refrn/V-TRANSACTION.html, 11.2 e40402/dynviews_3114.htm
                  (XIDUSN/XIDSLOT/XIDSQN, STATUS, START_TIME VARCHAR2(20)=문자열,
                   START_DATE DATE, SES_ADDR, USED_UBLK, USED_UREC / CON_ID 는 12c+)
  V$PARAMETER     19c refrn/V-PARAMETER.html (TYPE 1=Boolean 2=String 3=Integer
                   4=Parameter file 5=Reserved 6=Big integer, DISPLAY_VALUE, ISDEFAULT,
                   ISMODIFIED, ISSYS_MODIFIABLE)
  V$PGASTAT       19c refrn/V-PGASTAT.html ('aggregate PGA target parameter' = 구성값,
                   'global memory bound' = 자동모드 작업영역 최대크기,
                   'over allocation count' = 과할당 누적)
  V$SESSTAT       19c refrn/V-SESSTAT.html (SID/STATISTIC#/VALUE)
  V$LOG           19c refrn/V-LOG.html (GROUP#/THREAD#/SEQUENCE#/BYTES/BLOCKSIZE/MEMBERS/
                   ARCHIVED/STATUS UNUSED|CURRENT|ACTIVE|CLEARING|CLEARING_CURRENT|INACTIVE)
  V$DATAGUARD_STATS 19c refrn/V-DATAGUARD_STATS.html, 11.2 e40402/dynviews_1104.htm
                   (TIME_COMPUTED/DATUM_TIME VARCHAR2(30), primary 에서는 0행,
                    DATUM_TIME 이 바뀌지 않으면 primary 로부터 수신 안 되는 상태)
  V$SQL_WORKAREA_ACTIVE 19c refrn/V-SQL_WORKAREA_ACTIVE.html (SQL_ID/OPERATION_TYPE/
                   OPERATION_ID/POLICY/SID/QCSID/QCINST_ID/ACTIVE_TIME/WORK_AREA_SIZE/
                   EXPECTED_SIZE/ACTUAL_MEM_USED/MAX_MEM_USED/NUMBER_PASSES/TEMPSEG_SIZE/
                   TABLESPACE)

경계(기존 모듈과 동일하게 고정):
  - AWR/ASH(dba_hist_*, v$active_session_history) 조회 없음. 권한 확대 요구 없음
    (기존 V$ SELECT 권한 범위. 없으면 PERMISSION_DENIED 로 남기고 0 으로 바꾸지 않는다).
  - SQL 본문 수집 없음. sql_id 지문까지만.
  - V$PARAMETER 는 **고정 허용목록의 수치/열거 파라미터만** 읽는다. 목록 밖 이름은
    SQL 단계에서 들어오지 않고, 그래도 들어오면 파이썬 단계에서 값을 버린다.
    문자열형(TYPE 2/4/5)은 이름/형만 남기고 값을 돌려주지 않는다(경로·접속문자열 등
    민감값이 섞일 수 있다).
  - 행수 상한은 **반환량 상한**이다. 서버 작업량 상한이 아니다. V$SESSTAT 조인은
    세션수×통계수 규모의 고정표 스캔이므로 행수가 적은 것과 저부하는 다른 말이다.
    서버 작업량은 기존 call_timeout 으로만 묶인다.
  - 컨테이너 식별(CON_ID)은 12c+ 에서만 요청한다. 11g 는 열 자체가 없으므로 미수집이며
    0(=전체 CDB) 으로 치환하지 않는다. 미확인은 unknown 으로 남긴다.
"""
from __future__ import annotations

#: 기본 경로에 추가되는 섹션의 행수 상한. 호출자 limit 보다 작게 묶어 기본 호출의
#: 추가 반환량을 제한한다(서버 작업량 상한이 아니다 — 위 경계 참고).
DETAIL_ROW_CAP = 10

#: 12c+ 에서만 존재하는 열을 요청할 최소 메이저 버전. 기존 모듈과 같은 기준값이다.
CDB_MIN_MAJOR = 12

STRING_PARAM_TYPES = (2, 4, 5)   # String / Parameter file / Reserved → 값 비노출
NUMERIC_PARAM_TYPES = (1, 3, 6)  # Boolean / Integer / Big integer → 값 노출

#: 수집 허용 파라미터. 각 항목은 "이 값이 없으면 판단할 수 없는 질문" 과 1:1 이다.
#: 문자열/경로/식별자 계열은 넣지 않는다.
ALLOWED_PARAMETERS = (
    "pga_aggregate_target",     # 구성된 PGA 목표. std_pga_stats 의 auto target 과 다른 값
    "pga_aggregate_limit",      # 12c+ 하드 상한. 초과 시 세션 종료 → ORA-04036 판단 근거
    "open_cursors",             # 세션별 커서 한도. ORA-01000 근접도 판단 근거
    "session_cached_cursors",   # 커서 캐시. '열린 커서' 해석을 바꾼다
    "cursor_sharing",           # 열거형(EXACT/FORCE). 파싱 폭증 해석을 바꾼다
    "sessions",                 # 세션 한도. ORA-00018 근접도
    "processes",                # 프로세스 한도. ORA-00020 근접도
    "transactions",             # 트랜잭션 한도
    "undo_retention",           # undo 보존 목표. ORA-01555 판단 맥락
    "workarea_size_policy",     # 열거형(AUTO/MANUAL). PGA 지표 해석 전제
    "memory_target",            # AMM 사용 여부/규모
    "memory_max_target",
    "sga_target",
    "sga_max_size",
    "db_block_size",            # 블록 수 기반 바이트 환산의 전제
    "resumable_timeout",        # 공간부족 시 중단/대기 동작
)

_PARAM_IN_LIST = ", ".join("'%s'" % name for name in ALLOWED_PARAMETERS)

#: V$PGASTAT 중 기존 주기 수집(std_pga_stats)에 없는 이름만 읽는다.
PGASTAT_NAMES = ("aggregate PGA target parameter", "global memory bound",
                 "over allocation count", "maximum PGA allocated")
_PGASTAT_IN_LIST = ", ".join("'%s'" % name for name in PGASTAT_NAMES)

LOG_STATUS_SEMANTICS = {
    "UNUSED": "한 번도 기록되지 않음(추가 직후 또는 RESETLOGS 직후)",
    "CURRENT": "현재 기록 중인 로그(활성)",
    "ACTIVE": "현재 로그는 아니지만 crash recovery 에 필요. 아카이브 여부는 별개",
    "CLEARING": "CLEAR LOGFILE 로 재생성 중. 완료되면 UNUSED",
    "CLEARING_CURRENT": "닫힌 스레드의 현재 로그를 비우는 중. 전환 실패 시 이 상태로 머문다",
    "INACTIVE": "인스턴스 복구에 더 이상 필요하지 않음. 미디어 복구에는 쓰일 수 있다",
}

# ─────────────────────────────────────────────────────────────────────────────
# 고정 SQL — V$ 전용, 바인드는 행수 상한 1개뿐
# ─────────────────────────────────────────────────────────────────────────────

# 1) 열린 트랜잭션 ↔ 세션. 기존 세션 섹션의 has_open_transaction(0/1) 을
#    "언제 시작한 / 어느 XID / undo 를 얼마나 쓰는" 트랜잭션인지로 바꾼다.
#    START_TIME 은 VARCHAR2 이므로 그대로 돌려주고, 정렬·나이 계산은 DATE 인 START_DATE 로만 한다.
SQL_TXN_SESSIONS_LEGACY = """
SELECT * FROM (
  SELECT t.xidusn, t.xidslot, t.xidsqn, t.status AS txn_status,
         t.start_time AS txn_start_time_text,
         TO_CHAR(t.start_date, 'YYYY-MM-DD"T"HH24:MI:SS') AS txn_start_date,
         ROUND((SYSDATE - t.start_date) * 86400) AS txn_age_seconds,
         t.used_ublk AS undo_blocks_used, t.used_urec AS undo_records_used,
         se.sid, se.serial# AS serial_no, se.username, se.status AS session_status,
         se.state AS session_state, se.event, se.sql_id, se.sql_child_number,
         se.last_call_et, se.machine, se.program, se.module,
         TO_CHAR(se.logon_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS logon_time
    FROM v$transaction t JOIN v$session se ON se.saddr = t.ses_addr
   WHERE se.type = 'USER'
   ORDER BY t.start_date ASC, t.xidusn, t.xidslot
) WHERE ROWNUM <= :row_limit
""".strip()
SQL_TXN_SESSIONS_CDB = SQL_TXN_SESSIONS_LEGACY.replace(
    "SELECT t.xidusn,", "SELECT t.con_id AS txn_con_id, se.con_id AS session_con_id, "
    "TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id, t.xidusn,", 1)

# 2) 허용목록 파라미터. 이름은 SQL 에 고정되어 호출자가 바꿀 수 없다.
SQL_SELECTED_PARAMETERS_LEGACY = ("""
SELECT * FROM (
  SELECT p.name, p.type AS param_type, p.value, p.display_value,
         p.isdefault AS is_default, p.ismodified AS is_modified,
         p.issys_modifiable AS is_sys_modifiable
    FROM v$parameter p
   WHERE p.name IN (__NAMES__)
   ORDER BY p.name
) WHERE ROWNUM <= :row_limit
""".strip().replace("__NAMES__", _PARAM_IN_LIST))
SQL_SELECTED_PARAMETERS_CDB = SQL_SELECTED_PARAMETERS_LEGACY.replace(
    "SELECT p.name,", "SELECT p.con_id AS param_con_id, "
    "TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id, p.name,", 1)

# 3) PGA 전역 경계값. 이름 목록이 고정이고 행수가 소수다.
SQL_PGA_BOUNDS = ("""
SELECT * FROM (
  SELECT g.name, g.value, g.unit
    FROM v$pgastat g
   WHERE g.name IN (__NAMES__)
   ORDER BY g.name
) WHERE ROWNUM <= :row_limit
""".strip().replace("__NAMES__", _PGASTAT_IN_LIST))

# 4) 세션별 열린 커서 현재/누적 + 안정 식별자(sid 단독은 재사용되는 값이다).
#    V$SESSTAT 은 세션수×통계수 규모의 고정표다 — 행수 상한은 반환량만 묶는다.
SQL_SESSION_CURSORS_LEGACY = """
SELECT * FROM (
  SELECT se.sid, se.serial# AS serial_no, se.username,
         TO_CHAR(se.logon_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS logon_time,
         se.status AS session_status, se.program, se.module,
         MAX(CASE WHEN sn.name = 'opened cursors current' THEN st.value END)
           AS opened_cursors_current,
         MAX(CASE WHEN sn.name = 'opened cursors cumulative' THEN st.value END)
           AS opened_cursors_cumulative
    FROM v$sesstat st
    JOIN v$statname sn ON sn.statistic# = st.statistic#
    JOIN v$session se ON se.sid = st.sid
   WHERE sn.name IN ('opened cursors current', 'opened cursors cumulative')
     AND se.type = 'USER'
     AND se.sid <> SYS_CONTEXT('USERENV', 'SID')
   GROUP BY se.sid, se.serial#, se.username, TO_CHAR(se.logon_time, 'YYYY-MM-DD"T"HH24:MI:SS'),
            se.status, se.program, se.module
   ORDER BY MAX(CASE WHEN sn.name = 'opened cursors current' THEN st.value END)
              DESC NULLS LAST, se.sid
) WHERE ROWNUM <= :row_limit
""".strip()
# CON_ID 변형은 치환이 아니라 별도 문장이다. 집계 문장에서 SYS_CONTEXT 를 SELECT 목록에
# 두면 GROUP BY 요건과 얽히므로, 컨테이너 열은 그룹 키로만 넣고 질의 컨테이너는 바깥에서 붙인다.
SQL_SESSION_CURSORS_CDB = """
SELECT g.*, TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id FROM (
  SELECT se.con_id AS session_con_id, se.sid, se.serial# AS serial_no, se.username,
         TO_CHAR(se.logon_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS logon_time,
         se.status AS session_status, se.program, se.module,
         MAX(CASE WHEN sn.name = 'opened cursors current' THEN st.value END)
           AS opened_cursors_current,
         MAX(CASE WHEN sn.name = 'opened cursors cumulative' THEN st.value END)
           AS opened_cursors_cumulative
    FROM v$sesstat st
    JOIN v$statname sn ON sn.statistic# = st.statistic#
    JOIN v$session se ON se.sid = st.sid
   WHERE sn.name IN ('opened cursors current', 'opened cursors cumulative')
     AND se.type = 'USER'
     AND se.sid <> SYS_CONTEXT('USERENV', 'SID')
   GROUP BY se.con_id, se.sid, se.serial#, se.username,
            TO_CHAR(se.logon_time, 'YYYY-MM-DD"T"HH24:MI:SS'),
            se.status, se.program, se.module
   ORDER BY MAX(CASE WHEN sn.name = 'opened cursors current' THEN st.value END)
              DESC NULLS LAST, se.sid
) g WHERE ROWNUM <= :row_limit
""".strip()

# 5) redo 로그 그룹/스레드별 바이트·상태. 그룹 수는 보통 3~10 개다.
SQL_REDO_LOG_GROUPS = """
SELECT * FROM (
  SELECT l.group# AS log_group, l.thread# AS thread_no, l.sequence# AS sequence_no,
         l.bytes AS group_bytes, l.blocksize AS block_size, l.members,
         l.archived, l.status,
         TO_CHAR(l.first_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS first_time
    FROM v$log l
   ORDER BY l.thread#, l.group#
) WHERE ROWNUM <= :row_limit
""".strip()

# 6) Data Guard 지표 + 계산시각/데이터시각. 이름으로 걸러내지 않는다 —
#    NAME 표기가 릴리스에 따라 대/소문자로 문서화되어 있어 필터가 버전 의존 버그가 된다
#    (11.2 문서는 'APPLY LAG', 19c 문서는 'apply lag'). 행수가 소수라 전체를 상한으로만 묶는다.
SQL_DATAGUARD_STATS = """
SELECT * FROM (
  SELECT d.name, d.value, d.unit, d.time_computed, d.datum_time
    FROM v$dataguard_stats d
   ORDER BY d.name
) WHERE ROWNUM <= :row_limit
""".strip()

# 7) opt-in 전용: 실행 중 작업영역의 연산자/메모리/temp 귀속.
SQL_WORKAREA_ACTIVE_LEGACY = """
SELECT * FROM (
  SELECT w.sql_id, w.operation_type, w.operation_id, w.policy,
         w.sid, w.qcsid, w.qcinst_id, w.active_time,
         w.work_area_size AS work_area_size_bytes,
         w.expected_size AS expected_size_bytes,
         w.actual_mem_used AS actual_mem_used_bytes,
         w.max_mem_used AS max_mem_used_bytes,
         w.number_passes, w.tempseg_size AS tempseg_size_bytes, w.tablespace
    FROM v$sql_workarea_active w
   ORDER BY w.actual_mem_used DESC NULLS LAST, w.sid, w.operation_id
) WHERE ROWNUM <= :row_limit
""".strip()
SQL_WORKAREA_ACTIVE_CDB = SQL_WORKAREA_ACTIVE_LEGACY.replace(
    "SELECT w.sql_id,", "SELECT w.con_id AS workarea_con_id, "
    "TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id, w.sql_id,", 1)


# ─────────────────────────────────────────────────────────────────────────────
# 수집 계획 — 버전에 따라 실행할 SQL 을 확정한다
# ─────────────────────────────────────────────────────────────────────────────
def detail_limit(limit) -> int:
    """기본 경로 추가 섹션의 행수 상한. 호출자 limit 을 넘지 않고 DETAIL_ROW_CAP 로 묶는다."""
    try:
        requested = int(limit)
    except (TypeError, ValueError):
        return 1
    return max(1, min(requested, DETAIL_ROW_CAP))


def cdb_aware(major) -> bool:
    """버전 미확인이면 12c+ 모양을 먼저 시도한다(기존 모듈과 같은 판단)."""
    return major is None or major >= CDB_MIN_MAJOR


def _plan(name, sql, description, legacy_sql=None, fallback_note=None) -> dict:
    out = {"name": name, "sql": sql, "description": description}
    if legacy_sql is not None:
        out["legacy_sql"] = legacy_sql
        out["fallback_note"] = fallback_note
    return out


def session_detail_plans(major) -> tuple:
    """세션 호출에 붙는 기본 섹션. selected_parameters 를 커서 섹션보다 먼저 둔다
    (커서 한도 비교가 그 결과를 쓴다)."""
    modern = cdb_aware(major)
    return (
        _plan("selected_parameters",
              SQL_SELECTED_PARAMETERS_CDB if modern else SQL_SELECTED_PARAMETERS_LEGACY,
              "허용목록 수치/열거 파라미터(V$PARAMETER)",
              SQL_SELECTED_PARAMETERS_LEGACY if modern else None,
              "legacy_v_parameter_columns"),
        _plan("pga_memory_bounds", SQL_PGA_BOUNDS,
              "V$PGASTAT 전역 작업영역 상한/과할당 누적/구성 목표"),
        _plan("transaction_sessions",
              SQL_TXN_SESSIONS_CDB if modern else SQL_TXN_SESSIONS_LEGACY,
              "열린 트랜잭션 ↔ 세션(XID/시작시각/undo 사용량)",
              SQL_TXN_SESSIONS_LEGACY if modern else None,
              "legacy_v_transaction_columns"),
        _plan("session_cursor_usage",
              SQL_SESSION_CURSORS_CDB if modern else SQL_SESSION_CURSORS_LEGACY,
              "세션별 열린 커서 현재/누적 + 안정 식별자",
              SQL_SESSION_CURSORS_LEGACY if modern else None,
              "legacy_v_sesstat_columns"),
    )


def storage_detail_plans(major) -> tuple:
    """스토리지 호출에 붙는 기본 섹션. 두 뷰 모두 열이 버전 간 동일해 폴백이 필요 없다."""
    return (
        _plan("redo_log_groups", SQL_REDO_LOG_GROUPS,
              "V$LOG 그룹/스레드별 바이트·멤버수·아카이브 여부·상태"),
        _plan("dataguard_stats", SQL_DATAGUARD_STATS,
              "V$DATAGUARD_STATS 지표 + TIME_COMPUTED/DATUM_TIME(값 신선도)"),
    )


def workarea_plan(major) -> dict:
    """opt-in 전용 섹션(기본 비활성)."""
    modern = cdb_aware(major)
    return _plan("workarea_active",
                 SQL_WORKAREA_ACTIVE_CDB if modern else SQL_WORKAREA_ACTIVE_LEGACY,
                 "실행 중 작업영역의 연산자/메모리/temp 귀속(opt-in)",
                 SQL_WORKAREA_ACTIVE_LEGACY if modern else None,
                 "legacy_v_sql_workarea_active_columns")


# ─────────────────────────────────────────────────────────────────────────────
# 주석 부여 — 값은 만들지 않고 "이 값으로 할 수 있는 말/못 하는 말" 만 붙인다
# ─────────────────────────────────────────────────────────────────────────────
def _as_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _pass_count(value):
    """NUMBER_PASSES 는 유한 비음수 정수만 유효하다. 그 밖은 unknown(None).

    음수·소수·NaN/Inf·bool 은 측정값으로 받아들이지 않는다. invalid 를 0 으로 흘리면
    '정상(optimal)' 로 확정해 버리므로 판정하지 않고 unknown 으로 남긴다.
    """
    number = _as_number(value)
    if number is None:
        return None
    if isinstance(number, float):
        if number != number or number in (float("inf"), float("-inf")):
            return None
        if not number.is_integer():
            return None
        number = int(number)
    if number < 0:
        return None
    return int(number)


def _annotate_parameters(section, context) -> None:
    section["allowed_parameters"] = list(ALLOWED_PARAMETERS)
    section["value_exposure_rule"] = (
        "TYPE 1/3/6(Boolean/Integer/Big integer) 만 값을 돌려준다. "
        "TYPE 2/4/5(String/Parameter file/Reserved) 는 이름·형만 남긴다.")
    section["limitations"] = [
        "허용목록 밖 파라미터는 질의하지 않는다. 전체 파라미터 덤프가 아니다.",
        "ISDEFAULT/ISMODIFIED 는 '현재 인스턴스에서 바뀌었는가' 이며 spfile 내용이 아니다.",
        "값은 설정값이다. 현재 사용량·소진율이 아니다.",
    ]
    for row in section.get("rows") or []:
        name = row.get("name")
        param_type = _as_number(row.get("param_type"))
        allowed_name = name in ALLOWED_PARAMETERS
        numeric = param_type in NUMERIC_PARAM_TYPES
        row["name_in_allowlist"] = bool(allowed_name)
        row["value_exposed"] = bool(allowed_name and numeric)
        if row["value_exposed"]:
            continue
        row["value"] = None
        row["display_value"] = None
        row["value_withheld_reason"] = (
            "name_not_in_allowlist" if not allowed_name else
            "non_numeric_parameter_type" if param_type is not None else
            "parameter_type_unknown")


def _annotate_pga_bounds(section, context) -> None:
    section["requested_names"] = list(PGASTAT_NAMES)
    section["semantics"] = {
        "aggregate PGA target parameter": "구성된 PGA_AGGREGATE_TARGET 값. 0 이면 자동 PGA 관리 비활성",
        "global memory bound": "자동 모드 작업영역 1개의 현재 최대 크기. 부하에 따라 계속 조정된다",
        "over allocation count": "인스턴스 시작 이후 과할당 누적 횟수(카운터, 현재 상태 아님)",
        "maximum PGA allocated": "인스턴스 시작 이후 PGA 할당 최대치(생애 최대, 현재값 아님)",
    }
    section["limitations"] = [
        "기존 주기 수집(std_pga_stats)의 auto target/allocated/inuse 와 다른 이름이다. 같은 계열로 합산하지 않는다.",
        "over allocation count 는 누적 카운터다. 증가분은 두 시점 비교로만 말할 수 있고 이 1회 수집으로는 말할 수 없다.",
        "행이 없으면 해당 이름이 이 버전/구성에 없다는 뜻이며 0 이 아니다.",
    ]
    section["not_proof_of"] = ["현재 PGA 부족", "PGA_AGGREGATE_TARGET 상향 필요"]


def _annotate_transaction_sessions(section, context) -> None:
    section["transaction_key"] = ["xidusn", "xidslot", "xidsqn"]
    section["session_identity_fields"] = (
        ["sid", "serial_no", "logon_time"]
        + (["session_con_id"] if context.get("cdb_aware") else []))
    section["age_source"] = "db_clock_sysdate_minus_start_date"
    section["limitations"] = [
        "V$TRANSACTION 은 **열린** 트랜잭션만 담는다. 빈 결과는 '지금 열린 트랜잭션 없음' 이다.",
        "undo_blocks_used/undo_records_used 는 블록/레코드 수다. 바이트가 아니다"
        " (바이트 환산은 db_block_size 를 곱해야 하며 이 모듈은 환산하지 않는다).",
        "txn_start_time_text 는 DB 가 돌려주는 문자열(VARCHAR2)이며 타임존이 없다. 정렬·나이는 start_date 로만 했다.",
        "오래 열려 있다는 사실은 업무 의도일 수도 있다. 종료 대상 판정 근거가 아니다.",
        "세션/트랜잭션은 비원자적 표본이고 SID 는 재사용된다. 조치 전 대상 재확인 필수.",
    ]
    section["not_proof_of"] = ["ORA-01555 발생", "세션 종료 필요", "락 보유 확정"]
    section["execution_supported"] = False
    for row in section.get("rows") or []:
        row["session_identity_complete"] = all(
            row.get(field) is not None for field in ("sid", "serial_no", "logon_time"))
        row["undo_blocks_are_not_bytes"] = True


def _annotate_session_cursors(section, context) -> None:
    section["session_identity_fields"] = (
        ["sid", "serial_no", "logon_time"]
        + (["session_con_id"] if context.get("cdb_aware") else []))
    section["server_work_scope"] = "v_sesstat_fixed_table_scan_sessions_x_statistics"
    section["limitations"] = [
        "'opened cursors current' 는 V$SESSTAT 기준이며 V$OPEN_CURSOR 의 캐시된 닫힌 커서 항목과 다르다.",
        "current 와 cumulative 는 단위가 다르다(현재 개수 vs 시작 이후 누적). 한 계열로 섞지 않는다.",
        "행수 상한은 반환량 상한이다. 서버 작업량은 세션수×통계수 고정표 스캔이며 call_timeout 으로만 묶인다.",
        "상위 N 표본이므로 전체 세션의 커서 총량을 추론하지 않는다.",
    ]
    section["not_proof_of"] = ["커서 누수 확정", "ORA-01000 발생"]
    params = ((context.get("sections") or {}).get("selected_parameters") or {})
    limit_value = None
    for row in params.get("rows") or []:
        if row.get("name") == "open_cursors" and row.get("value_exposed"):
            limit_value = _as_number(row.get("value"))
            if limit_value is None:
                try:
                    limit_value = int(str(row.get("value")).strip())
                except (TypeError, ValueError):
                    limit_value = None
            break
    section["open_cursors_limit"] = limit_value
    section["limit_comparison_supported"] = bool(
        isinstance(limit_value, (int, float)) and limit_value > 0)
    if not section["limit_comparison_supported"]:
        section["limit_comparison_blocked_reason"] = (
            "open_cursors 값을 같은 수집에서 확인하지 못했다. 한도 대비 비율을 추정하지 않는다.")
    for row in section.get("rows") or []:
        current = _as_number(row.get("opened_cursors_current"))
        if section["limit_comparison_supported"] and current is not None:
            row["cursors_to_limit_ratio"] = round(float(current) / float(limit_value), 4)
        else:
            row["cursors_to_limit_ratio"] = None
            row["cursors_to_limit_ratio_absent_reason"] = (
                "limit_unknown" if not section["limit_comparison_supported"]
                else "current_value_absent")
        row["session_identity_complete"] = all(
            row.get(field) is not None for field in ("sid", "serial_no", "logon_time"))


def _annotate_redo_log_groups(section, context) -> None:
    section["status_semantics"] = dict(LOG_STATUS_SEMANTICS)
    section["limitations"] = [
        "group_bytes 는 그룹 1개의 크기다. 멤버 수를 곱한 디스크 점유가 아니다.",
        "archived='NO' 는 아카이브 미완료 사실이며 그 자체로 아카이버 장애를 뜻하지 않는다.",
        "ACTIVE/CURRENT 개수는 전환 지연의 원인을 확정하지 않는다. 아카이브 대상/FRA 상태와 함께 봐야 한다.",
        "V$LOG 는 로그 그룹 구성이며 로그 전환 횟수·생성량 추세가 아니다.",
    ]
    section["not_proof_of"] = ["로그 전환 스톨 확정", "redo 크기 변경 필요"]
    for row in section.get("rows") or []:
        archived = row.get("archived")
        row["archived_flag_observed"] = archived if archived in ("YES", "NO") else None
        status = row.get("status")
        row["status_known"] = status in LOG_STATUS_SEMANTICS


def _annotate_dataguard_stats(section, context) -> None:
    section["freshness_fields"] = ["time_computed", "datum_time"]
    section["name_filter_applied"] = False
    section["limitations"] = [
        "primary 에서는 0행이다. 빈 결과는 '미지원' 이 아니라 '이 역할에서는 해당 없음' 이다.",
        "value 는 문자열(간격 표기)이다. 초 환산은 하지 않는다 — 단위는 unit 으로 함께 돌려준다.",
        "DATUM_TIME 이 여러 번 조회해도 바뀌지 않으면 primary 로부터 수신되지 않는 상태다"
        "(공식 문서 기준). 1회 수집으로는 '바뀌지 않음' 을 말할 수 없다.",
        "NAME 표기는 릴리스에 따라 대/소문자가 다르게 문서화되어 있어 이름으로 필터하지 않았다.",
    ]
    section["not_proof_of"] = ["복제 중단 확정", "standby 정상 확정"]
    for row in section.get("rows") or []:
        row["value_is_text"] = True
        row["datum_time_present"] = bool(row.get("datum_time"))
        row["staleness_requires_second_sample"] = True


def _session_id(value):
    """SID/QCSID 는 유한 양의 정수만 유효하다. 그 밖은 unknown(None).

    bool/소수/NaN/Inf/0 이하/문자열은 세션 식별자로 받지 않는다.
    """
    number = _as_number(value)
    if number is None:
        return None
    if isinstance(number, float):
        if number != number or number in (float("inf"), float("-inf")):
            return None
        if not number.is_integer():
            return None
        number = int(number)
    return int(number) if number > 0 else None


def _annotate_workarea_active(section, context) -> None:
    section["measurement_scope"] = "active_work_area_operator_not_session_total"
    section["session_link_fields"] = ["sid", "qcsid", "qcinst_id"]
    section["limitations"] = [
        "실행 중 작업영역만 보인다. 완료된 연산자와 과거 사용량은 없다.",
        "한 SQL 이 여러 연산자 행을 만든다. 행 간 합산은 SQL 총 사용량이 아니다.",
        "tempseg_size_bytes 는 현재 temp 세그먼트 크기이며 temp 테이블스페이스 전체 사용량이 아니다.",
        "number_passes 는 0=optimal(메모리 내), 1=one-pass, >1=multi-pass 다. "
        "spill 과 multi-pass 를 같은 신호로 묶지 않는다 — 1 은 one-pass 이고 multi-pass 가 아니다.",
        "spill/multi-pass 관측은 실행 사실이며 그 자체로 즉시 조치 사유가 아니다.",
        "QCSID 는 serial cursor 에서도 SID 와 같은 값으로 채워진다(공식 문서). "
        "따라서 QCSID 가 비어 있지 않다는 사실만으로 병렬 슬레이브라고 볼 수 없고 "
        "QCSID != SID 일 때만 슬레이브 행으로 본다.",
        "qcinst_id 는 coordinator 가 있는 인스턴스 번호 표기일 뿐이며 원격 인스턴스 세션은 "
        "조회하지 않는다. coordinator 세션의 상세를 여기서 해석하지 않는다.",
        "sql_id 만 돌려준다. SQL 본문은 수집하지 않는다.",
        "행수 상한은 반환량 상한이다. 활성 작업영역 수는 부하에 따라 커질 수 있다.",
    ]
    section["not_proof_of"] = ["PGA 부족 확정", "해당 SQL 이 temp 고갈 원인임"]
    section["execution_supported"] = False
    section["parallel_attribution_semantics"] = {
        "qcsid_equals_sid": "serial cursor — 병렬 슬레이브가 아니다(parallel_slave_row=false)",
        "qcsid_differs_from_sid": "병렬 실행의 슬레이브 행(parallel_slave_row=true)",
        "either_unknown": "sid 또는 qcsid 가 유효하지 않으면 unknown(None). false 로 단정하지 않는다",
        "qcinst_id": "coordinator 인스턴스 번호 표기. 이 도구는 coordinator 세션을 조회하지 않는다",
    }
    section["number_passes_semantics"] = {
        "0": "optimal — 작업영역 안에서 처리, temp 로 내려가지 않음",
        "1": "one-pass — temp 를 한 번 경유. multi-pass 가 아니다",
        ">1": "multi-pass — temp 를 여러 번 경유",
        "null": "unknown — 0 으로 바꾸지 않는다",
        "invalid": "음수/소수/NaN/Inf/bool 은 측정값으로 받지 않고 unknown 으로 둔다"
                   "(pass_count_valid=false). optimal 로 확정하지 않는다",
    }
    for row in section.get("rows") or []:
        # 0=optimal, 1=one-pass, >1=multi-pass. spill 과 multi-pass 는 다른 판정이고,
        # 유효하지 않은 값(음수/소수/NaN/Inf/bool)은 0 으로 흘리지 않고 unknown 으로 둔다.
        passes = _pass_count(row.get("number_passes"))
        row["pass_count_valid"] = passes is not None
        row["spill_observed"] = None if passes is None else passes > 0
        row["multipass_observed"] = None if passes is None else passes > 1
        row["pass_class"] = (None if passes is None else
                             "optimal" if passes == 0 else
                             "one_pass" if passes == 1 else "multi_pass")
        # QCSID 는 serial cursor 에서 SID 와 동일하게 채워진다. nonnull 만으로 판정하면
        # SID=10/QCSID=10 인 serial 행이 병렬 슬레이브로 오표기된다.
        sid = _session_id(row.get("sid"))
        qcsid = _session_id(row.get("qcsid"))
        row["session_ids_valid"] = sid is not None and qcsid is not None
        row["parallel_slave_row"] = None if not row["session_ids_valid"] else qcsid != sid
        row["statement_body_collected"] = False


_ANNOTATORS = {
    "selected_parameters": _annotate_parameters,
    "pga_memory_bounds": _annotate_pga_bounds,
    "transaction_sessions": _annotate_transaction_sessions,
    "session_cursor_usage": _annotate_session_cursors,
    "redo_log_groups": _annotate_redo_log_groups,
    "dataguard_stats": _annotate_dataguard_stats,
    "workarea_active": _annotate_workarea_active,
}


def annotate(name: str, section: dict, context: dict) -> dict:
    """섹션에 의미/한계를 붙인다. 실패 섹션의 상태·오류는 건드리지 않는다."""
    annotator = _ANNOTATORS.get(name)
    if annotator is None or not isinstance(section, dict):
        return section
    section["detail_block"] = name
    section["container_columns_requested"] = bool(context.get("cdb_aware"))
    section["detected_major_version"] = context.get("major")
    section["applied_row_limit"] = context.get("applied_limit")
    section["requested_row_limit"] = context.get("requested_limit")
    section["row_limit_is_return_bound_only"] = True
    if not isinstance(section.get("rows"), list):
        section["rows"] = []
    annotator(section, context)
    return section


def detail_contract(context: dict) -> dict:
    """추가 섹션 전체에 공통으로 걸리는 계약. 섹션마다 중복해 싣지 않는다."""
    return {
        "purpose": ("기존 집계·기본 섹션이 돌려주지 않던 식별자·구성 한도·신선도를 보완한다. "
                    "주기 수집기를 대체하지 않는다."),
        "detected_major_version": context.get("major"),
        "container_columns_requested": bool(context.get("cdb_aware")),
        "container_min_major_version": CDB_MIN_MAJOR,
        "missing_container_meaning": "unknown_not_zero",
        "applied_row_limit": context.get("applied_limit"),
        "detail_row_cap": DETAIL_ROW_CAP,
        "row_limit_semantics": ("반환 행수 상한이다. 서버 작업량 상한이 아니다 — 행수가 적은 것과 "
                                "DB 작업이 적은 것은 다른 말이며, 작업량은 call_timeout 으로만 묶인다."),
        "privilege": "기존 V$ 읽기 전용 범위. 권한 부여/확대를 수행하지 않는다.",
        "excluded_by_design": {
            "awr_ash": "dba_hist_*/v$active_session_history 는 질의하지 않는다(Diagnostics Pack).",
            "statement_body": "SQL 본문은 수집하지 않는다. sql_id 지문까지만.",
            "parameter_values": "허용목록 밖 파라미터와 문자열형 값은 돌려주지 않는다.",
        },
        "snapshot_atomicity": "non_atomic_dynamic_views",
        "action_target_revalidation_required": True,
        "live_verified": False,
    }
