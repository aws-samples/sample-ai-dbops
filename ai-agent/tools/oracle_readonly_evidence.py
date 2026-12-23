"""
Oracle Native Read-Only Evidence Tools (on-demand, bounded, V$ baseline)

왜 필요한가:
  tools/oracle_diagnostic_tools.py 는 CloudWatch/Database Insights 전용이고(Tier 1),
  Oracle 의 DB Native 경로는 custom-metrics 쪽 YAML(주기 수집 정의)만 존재했다.
  "지금 어떤 세션이 어떤 세션을 블로킹하는가 / 어떤 테이블스페이스·temp·undo 가
  어떻게 차 있는가" 를 사건 시점에 조회할 수 있는 호출 가능한 도구가 없었다.
  이 모듈은 그 공백만 메우며 주기 수집기를 대체하지 않는다.

경계(설계상 고정):
  - 접속 대상은 action_guard 에 결속된 사건 대상뿐이다. 도구 인자로 host/DSN/SQL/대상 변경
    불가. credential 은 resolve_credential("oracle","readonly") 만, fallback 없음.
    Secret host 는 verify_connected_host 로 대상 엔드포인트 화이트리스트와 대조한다.
  - 실행 SQL 은 이 파일에 고정된 V$ SELECT 뿐이다(바인드는 행수 상한 1개).
    AWR/ASH(dba_hist_*, v$active_session_history) 는 **Diagnostics Pack 라이선스**가
    필요하므로 질의하지 않는다. 라이선스 사용 여부를 조회하는 질의도 하지 않는다.
  - 범위는 **접속한 로컬 인스턴스**다. V$ 뷰만 쓰므로 RAC 의 다른 인스턴스는 보이지 않는다
    (GV$ 를 쓰지 않는다). 결과의 scope 필드에 이 사실을 명시한다.
  - 쓰기/DDL/KILL/설정변경 없음. 읽기 전용(SELECT 전용) DB 계정이 전제조건이다.
  - oracledb 는 thin 모드로 지연 로드한다. 미설치는 빈 결과가 아니라 UNSUPPORTED.
  - TLS(tcps) 가 요구되면 서버 인증서 검증(ssl_server_dn_match)과 wallet 경로가 모두
    확인될 때만 접속한다(fail-closed).
  - 비용 보호: tcp_connect_timeout, call_timeout, 행수 상한(limit+1 로 잘림 탐지),
    결과 바이트 상한, 동시 실행 1건, 도구별 쿨다운.
  - 확인되지 않은 값은 0 이 아니라 None 으로 남긴다. raw SQL 본문은 수집하지 않고
    sql_id / prev_sql_id 지문만 반환한다.

출력 계약은 sqlserver_readonly_evidence.py 와 동일한 rows/details/status 구조이며,
섹션별 상태(source_status)와 PARTIAL/TRUNCATED 승격, 메시지 비노출 오류 형식
({"type","code","message_included": false})도 동일하다. 결과에는 scope="local_instance"
가 항상 포함된다.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from datetime import date, datetime, timezone
from decimal import Decimal

import boto3
from strands import tool

from security.action_guard import (GuardError, current_target, resolve_credential,
                                   verify_connected_host)

try:
    from tools import oracle_decision_evidence as decisions
    from tools import oracle_native_details as native_details
except ImportError:  # 단독 로드(오프라인 테스트) 경로 보강
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tools import oracle_decision_evidence as decisions
    from tools import oracle_native_details as native_details

ENGINE = "oracle"
SOURCE = "oracle_native_vdollar"

STATUS_OK = "OK"
STATUS_PARTIAL = "PARTIAL"            # 일부 섹션 실패/미지원 — 정상 OK 로 묻지 않는다
STATUS_TRUNCATED = "TRUNCATED"        # 전 섹션 성공했으나 상한으로 잘렸다
STATUS_BLOCKED = "BLOCKED"
STATUS_UNSUPPORTED = "UNSUPPORTED"
STATUS_PERMISSION_DENIED = "PERMISSION_DENIED"
STATUS_ERROR = "ERROR"
STATUS_BUSY = "BUSY"
STATUS_COOLDOWN = "COOLDOWN"
STATUS_INVALID_INPUT = "INVALID_INPUT"

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
CONNECT_TIMEOUT_SECONDS = 10
QUERY_TIMEOUT_SECONDS = 15
MAX_RESULT_BYTES = 48000
MAX_FIELD_CHARS = 512
SIZE_STAMP_RESERVE = 32               # encoded_bytes 자체 기록분 여유
MAX_BLOB_BYTES = 32
SAFE_INT_LIMIT = 2 ** 53 - 1          # JSON 상호운용 안전 정수 범위
MIN_COOLDOWN_SECONDS = 10
DEFAULT_COOLDOWN_SECONDS = 30

# wait_time_micro / final_blocking_session 은 11gR2 이상에서만 제공된다.
MODERN_SESSION_MIN_MAJOR = 11

# 실행 중 작업영역(V$SQL_WORKAREA_ACTIVE) 상세는 기본 수집하지 않는다. 활성 작업영역 수는
# 부하에 비례해 커질 수 있고 연산자 단위 귀속은 조치 판단보다 분석용이므로, 신뢰된 배포
# 설정과 호출자의 명시적 bool 요청이 **모두** 성립할 때만 1회 추가 질의한다.
WORKAREA_DETAIL_ENV = "AIOPS_ORACLE_WORKAREA_DETAIL_ENABLED"
PROCESS_MEMORY_ENV = "AIOPS_ORACLE_PROCESS_MEMORY_ENABLED"

#: 능력 게이트(capability gate)는 배포 결정이므로 **정확히** 이 문자열만 활성으로 본다.
#: 'TRUE'/'True'/'1'/'yes'/' true' 는 거부한다 — 운영자가 의도한 값인지 추측하지 않는다.
#: _TRUE_TOKENS 의 느슨한 해석은 게이트가 아닌 기존 옵션에만 남겨둔다.
STRICT_GATE_TRUE = "true"


def _gate_enabled(env_name: str) -> bool:
    """게이트 활성 여부. 정규화하지 않고 원문 그대로 비교한다."""
    return os.environ.get(env_name) == STRICT_GATE_TRUE

_TRUE_TOKENS = ("1", "true", "yes", "on")

# 결속된 대상의 engine 값이 비어 있지 않다면 이 집합 안에 있어야 접속한다.
ENGINE_TOKENS = ("oracle", "oracle-ee", "oracle-ee-cdb", "oracle-se2", "oracle-se2-cdb",
                 "rds-oracle", "odb", "oracle-database@aws")

_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._$-]{0,127}$")

# ─────────────────────────────────────────────────────────────────────────────
# 고정 SQL — V$ 전용. AWR/ASH/라이선스 조회 없음.
# ─────────────────────────────────────────────────────────────────────────────
SQL_IDENTITY = """
SELECT i.instance_name, i.instance_number, i.host_name, i.version, i.status,
       i.database_status, i.logins, i.parallel,
       TO_CHAR(i.startup_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS startup_time,
       d.name AS db_name, d.db_unique_name, d.database_role, d.open_mode,
       TO_CHAR(SYSTIMESTAMP, 'YYYY-MM-DD"T"HH24:MI:SSTZH:TZM') AS db_observed_at
  FROM v$instance i, v$database d
""".strip()

SQL_SESSIONS_MODERN = """
SELECT * FROM (
  SELECT s.sid, s.serial# AS serial_no, s.username, s.status, s.state, s.event,
         s.wait_class, s.seconds_in_wait, s.wait_time_micro, s.last_call_et,
         s.sql_id, s.prev_sql_id, s.sql_child_number,
         s.blocking_session, s.blocking_instance, s.blocking_session_status,
         s.final_blocking_session, s.final_blocking_instance, s.final_blocking_session_status,
         s.row_wait_obj# AS row_wait_obj, s.osuser, s.machine, s.program, s.module,
         s.type AS session_type, s.service_name, s.resource_consumer_group,
         TO_CHAR(s.logon_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS logon_time,
         CASE WHEN s.taddr IS NULL THEN 0 ELSE 1 END AS has_open_transaction
    FROM v$session s
   WHERE s.type = 'USER'
     AND s.sid <> SYS_CONTEXT('USERENV', 'SID')
   ORDER BY CASE WHEN s.status = 'ACTIVE' THEN 0 ELSE 1 END,
            s.last_call_et DESC, s.sid
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_SESSIONS_LEGACY = """
SELECT * FROM (
  SELECT s.sid, s.serial# AS serial_no, s.username, s.status, s.state, s.event,
         s.wait_class, s.seconds_in_wait, s.last_call_et,
         s.sql_id, s.prev_sql_id, s.sql_child_number,
         s.blocking_session, s.blocking_instance, s.blocking_session_status,
         s.row_wait_obj# AS row_wait_obj, s.osuser, s.machine, s.program, s.module,
         s.type AS session_type, s.service_name,
         TO_CHAR(s.logon_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS logon_time,
         CASE WHEN s.taddr IS NULL THEN 0 ELSE 1 END AS has_open_transaction
    FROM v$session s
   WHERE s.type = 'USER'
     AND s.sid <> SYS_CONTEXT('USERENV', 'SID')
   ORDER BY CASE WHEN s.status = 'ACTIVE' THEN 0 ELSE 1 END,
            s.last_call_et DESC, s.sid
) WHERE ROWNUM <= :row_limit
""".strip()


# CON_ID exists only on 12c+. Never add it to the 11g SQL unconditionally.
# Unknown version uses the guarded shape; failed identity is not converted to 0.
SQL_SESSIONS_CDB = SQL_SESSIONS_MODERN.replace(
    "SELECT s.sid,", "SELECT s.con_id AS session_con_id, "
    "TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id, s.sid,", 1)
SQL_SESSIONS_CDB_LEGACY = SQL_SESSIONS_LEGACY.replace(
    "SELECT s.sid,", "SELECT s.con_id AS session_con_id, "
    "TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id, s.sid,", 1)

# Optional PGA attribution snapshot. Process bytes are never summed per session:
# shared/pooled processes can map to multiple sessions, including across containers.
SQL_PROCESS_MEMORY_LEGACY = """
SELECT * FROM (
  SELECT p.pid AS process_id, p.serial# AS process_serial_no,
         s.sid, s.serial# AS serial_no, s.server AS server_mode,
         TO_CHAR(s.logon_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS logon_time,
         s.sql_id, s.sql_child_number,
         p.pga_used_mem AS pga_used_bytes, p.pga_alloc_mem AS pga_allocated_bytes,
         p.pga_freeable_mem AS pga_freeable_bytes, p.pga_max_mem AS pga_max_bytes
    FROM v$process p JOIN v$session s ON s.paddr = p.addr
   WHERE s.type = 'USER'
     AND s.sid <> SYS_CONTEXT('USERENV', 'SID')
   ORDER BY p.pga_alloc_mem DESC NULLS LAST, p.pid, s.sid
) WHERE ROWNUM <= :row_limit
""".strip()
SQL_PROCESS_MEMORY_CDB = SQL_PROCESS_MEMORY_LEGACY.replace(
    "SELECT p.pid", "SELECT p.con_id AS process_con_id, s.con_id AS session_con_id, "
    "TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id, p.pid", 1)


SQL_BLOCKERS = """
SELECT * FROM (
  SELECT s.blocking_session AS blocker_sid, s.blocking_instance AS blocker_instance,
         COUNT(*) AS blocked_sessions, MAX(s.seconds_in_wait) AS max_seconds_in_wait,
         MIN(s.event) AS sample_event
    FROM v$session s
   WHERE s.blocking_session IS NOT NULL
     AND s.blocking_session_status = 'VALID'
     AND s.state = 'WAITING'
   GROUP BY s.blocking_session, s.blocking_instance
   ORDER BY COUNT(*) DESC, MAX(s.seconds_in_wait) DESC
) WHERE ROWNUM <= :row_limit
""".strip()

# GAP-FIX 20261025 (후속 native 필드 보완): 기존 세션 근거는 blocking_session /
#   final_blocking_session / row_wait_obj# 까지만 돌려줘 **무엇을 두고** 막혔는지(락 자원
#   상세, 대기 대상 객체명)가 없었다. 아래 두 섹션이 그 공백만 메운다.
#   [V$LOCK] 경합에 관여하는 락만 읽는다(request > 0 또는 block > 0). AE/PS 는 기존 주기
#     수집 정의와 같은 이유로 제외한다(세션/병렬 슬레이브 잡음).
#     ID1/ID2 의 의미는 락 종류마다 다르다 — TM 은 ID1 = object_id 이지만 TX 는
#     ID1 = xidusn/xidslot 인코딩이라 **객체로 해석하면 오해석**이다. 그래서 id1_meaning 을
#     함께 돌려주고 TM 일 때만 tm_object_id 를 채운다.
#     block=2 는 RAC 전역 수준의 '막고 있을 수 있음' 이며 확정이 아니다.
#   [객체명] all_objects 로만 해석한다. 조회 계정이 권한을 가진 객체만 보이므로
#     DBA_OBJECTS 권한을 새로 요구하지 않는다(기존 주기 수집 정의
#     custom-metrics/oracle/standard.yaml#comp_blocked_object_focus 와 같은 전제).
#     보이지 않으면 이름을 추정하지 않고 unresolved_object_not_visible 로 남긴다.
#   [CDB 오해석 금지] all_objects 는 **현재 컨테이너** 범위다. CDB$ROOT 에 접속하면
#     V$SESSION 에 다른 PDB 세션이 보이므로 그 세션의 row_wait_obj# 를 root 의 object_id 로
#     해석하면 전혀 다른 객체가 나온다. 그래서 세션 con_id 와
#     SYS_CONTEXT('USERENV','CON_ID') 가 같을 때만 조인하고, 다르면
#     unresolved_other_container 로 남긴다(fail-closed).
#   row_wait_obj# = -1 은 '행 대기 아님' 센티넬이므로 조인하지 않는다.
#   AWR/ASH 는 여전히 조회하지 않는다.
SQL_LOCK_RESOURCES_MODERN = """
SELECT * FROM (
  SELECT l.sid, l.type AS lock_type, l.id1, l.id2,
         l.lmode AS held_mode, l.request AS requested_mode,
         l.ctime AS mode_held_seconds, l.block AS blocking_others,
         l.con_id AS lock_con_id,
         TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id,
         CASE l.type WHEN 'TM' THEN 'object_id'
                     WHEN 'TX' THEN 'transaction_xidusn_and_slot'
                     ELSE 'lock_type_specific' END AS id1_meaning,
         CASE WHEN l.type = 'TM' THEN l.id1 END AS tm_object_id
    FROM v$lock l
   WHERE l.type NOT IN ('AE', 'PS')
     AND (l.request > 0 OR l.block > 0)
     AND l.sid <> SYS_CONTEXT('USERENV', 'SID')
   ORDER BY CASE WHEN l.request > 0 THEN 0 ELSE 1 END, l.ctime DESC, l.sid
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_LOCK_RESOURCES_LEGACY = """
SELECT * FROM (
  SELECT l.sid, l.type AS lock_type, l.id1, l.id2,
         l.lmode AS held_mode, l.request AS requested_mode,
         l.ctime AS mode_held_seconds, l.block AS blocking_others,
         CASE l.type WHEN 'TM' THEN 'object_id'
                     WHEN 'TX' THEN 'transaction_xidusn_and_slot'
                     ELSE 'lock_type_specific' END AS id1_meaning,
         CASE WHEN l.type = 'TM' THEN l.id1 END AS tm_object_id
    FROM v$lock l
   WHERE l.type NOT IN ('AE', 'PS')
     AND (l.request > 0 OR l.block > 0)
     AND l.sid <> SYS_CONTEXT('USERENV', 'SID')
   ORDER BY CASE WHEN l.request > 0 THEN 0 ELSE 1 END, l.ctime DESC, l.sid
) WHERE ROWNUM <= :row_limit
""".strip()

# row_wait_obj# 는 '지금' TX 행 락을 기다리는 세션에서만 현재 대상이다(대기가 끝나도 직전
# 값이 남는다). 그래서 state='WAITING' + 행 락 경합 event 조건을 조인과 분류에 함께 둔다.
# LIKE 패턴에 콜론을 쓰지 않는 이유: 이 모듈은 바인드가 :row_limit 하나뿐이라는 불변식을
# 검사하므로 문자열 리터럴에도 콜론을 넣지 않는다('enq: TX - row lock contention' 은
# 'ENQ%TX%ROW LOCK CONTENTION%' 로 매칭된다).
SQL_LOCK_OBJECT_TARGETS_MODERN = """
SELECT * FROM (
  SELECT s.sid, s.serial# AS serial_no, s.blocking_session, s.blocking_session_status,
         s.final_blocking_session, s.final_blocking_instance, s.final_blocking_session_status,
         s.event, s.state AS session_state, s.seconds_in_wait,
         s.row_wait_obj# AS row_wait_obj, s.row_wait_file# AS row_wait_file,
         s.row_wait_block# AS row_wait_block, s.row_wait_row# AS row_wait_row,
         s.con_id AS session_con_id,
         TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')) AS query_con_id,
         o.owner AS object_owner, o.object_name, o.object_type,
         CASE WHEN s.row_wait_obj# IS NULL OR s.row_wait_obj# < 0
                   THEN 'no_row_wait_target'
              WHEN NVL(s.state, '') <> 'WAITING'
                OR NVL(UPPER(s.event), '') NOT LIKE 'ENQ%TX%ROW LOCK CONTENTION%'
                   THEN 'stale_row_wait_not_current'
              WHEN NVL(s.con_id, -1) <> TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID'))
                   THEN 'unresolved_other_container'
              WHEN o.object_name IS NULL THEN 'unresolved_object_not_visible'
              ELSE 'resolved_object_id' END AS object_resolution
    FROM v$session s
    LEFT JOIN all_objects o
           ON o.object_id = s.row_wait_obj#
          AND s.row_wait_obj# >= 0
          AND NVL(s.state, '') = 'WAITING'
          AND NVL(UPPER(s.event), '') LIKE 'ENQ%TX%ROW LOCK CONTENTION%'
          AND NVL(s.con_id, -1) = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID'))
   WHERE s.type = 'USER'
     AND s.sid <> SYS_CONTEXT('USERENV', 'SID')
     AND s.blocking_session IS NOT NULL
   ORDER BY s.seconds_in_wait DESC, s.sid
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_LOCK_OBJECT_TARGETS_LEGACY = """
SELECT * FROM (
  SELECT s.sid, s.serial# AS serial_no, s.blocking_session, s.blocking_session_status,
         s.event, s.state AS session_state, s.seconds_in_wait,
         s.row_wait_obj# AS row_wait_obj, s.row_wait_file# AS row_wait_file,
         s.row_wait_block# AS row_wait_block, s.row_wait_row# AS row_wait_row,
         o.owner AS object_owner, o.object_name, o.object_type,
         CASE WHEN s.row_wait_obj# IS NULL OR s.row_wait_obj# < 0
                   THEN 'no_row_wait_target'
              WHEN NVL(s.state, '') <> 'WAITING'
                OR NVL(UPPER(s.event), '') NOT LIKE 'ENQ%TX%ROW LOCK CONTENTION%'
                   THEN 'stale_row_wait_not_current'
              WHEN o.object_name IS NULL THEN 'unresolved_object_not_visible'
              ELSE 'resolved_object_id' END AS object_resolution
    FROM v$session s
    LEFT JOIN all_objects o
           ON o.object_id = s.row_wait_obj#
          AND s.row_wait_obj# >= 0
          AND NVL(s.state, '') = 'WAITING'
          AND NVL(UPPER(s.event), '') LIKE 'ENQ%TX%ROW LOCK CONTENTION%'
   WHERE s.type = 'USER'
     AND s.sid <> SYS_CONTEXT('USERENV', 'SID')
     AND s.blocking_session IS NOT NULL
   ORDER BY s.seconds_in_wait DESC, s.sid
) WHERE ROWNUM <= :row_limit
""".strip()

# con_id 는 12c+ 전용이다. final_blocking_* 의 11g+ 게이트와 혼동하지 않는다.
CDB_AWARE_MIN_MAJOR = 12

LOCK_OBJECT_RESOLUTION_CODES = {
    "resolved_object_id": "row_wait_obj# 가 현재 컨테이너의 all_objects 에서 확인됐다.",
    "unresolved_object_not_visible": "row_wait_obj# 는 있으나 all_objects 에 보이지 않는다 — "
                                     "조회 계정 권한 범위 밖이거나 삭제된 객체. 이름을 "
                                     "추정하지 않는다(DBA_OBJECTS 를 요구하지 않는다).",
    "unresolved_other_container": "세션의 con_id 가 질의 컨테이너와 다르다(CDB$ROOT 접속 등). "
                                  "all_objects 는 현재 컨테이너 범위이므로 해석하면 다른 "
                                  "객체가 되어 조인하지 않는다.",
    "no_row_wait_target": "row_wait_obj# 가 없거나 -1(행 대기 아님) 센티넬이다.",
    "stale_row_wait_not_current": "row_wait_obj# 값은 있으나 세션이 지금 TX 행 락 대기 상태가 "
                                  "아니다(state<>'WAITING' 또는 event 가 행 락 경합이 아님). "
                                  "row_wait_obj# 는 직전 대기 값이 남을 수 있어 현재 조치 "
                                  "대상으로 쓰면 틀린다 — 이름을 붙이지 않는다.",
}

LOCK_ID_SEMANTICS = {
    "object_id": "TM 락의 ID1 은 object_id 다(tm_object_id 로만 노출).",
    "transaction_xidusn_and_slot": "TX 락의 ID1/ID2 는 트랜잭션(xidusn/xidslot+xidsqn) "
                                   "인코딩이다. object_id 로 해석하면 오해석이다.",
    "lock_type_specific": "그 외 락 종류의 ID1/ID2 는 종류별 의미이며 객체 식별자가 아니다.",
    "blocking_others": "V$LOCK.BLOCK — 1 은 다른 세션을 막고 있음, 2 는 RAC 전역 수준에서 "
                       "'막고 있을 수 있음'(확정 아님), 0 은 아님.",
}

SQL_SESSION_WAIT_CLASSES = """
SELECT * FROM (
  SELECT s.wait_class, s.status, COUNT(*) AS sessions
    FROM v$session s
   WHERE s.type = 'USER'
   GROUP BY s.wait_class, s.status
   ORDER BY COUNT(*) DESC
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_TABLESPACE_FILES = """
SELECT * FROM (
  SELECT ts.name AS tablespace_name, COUNT(df.file#) AS data_files,
         SUM(df.bytes) AS bytes_allocated, SUM(df.blocks) AS blocks_allocated,
         MIN(df.block_size) AS block_size,
         SUM(CASE WHEN df.status = 'ONLINE' THEN 1 ELSE 0 END) AS online_files
    FROM v$tablespace ts
    JOIN v$datafile df ON df.ts# = ts.ts#
   GROUP BY ts.name
   ORDER BY SUM(df.bytes) DESC
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_TEMP_SPACE = """
SELECT * FROM (
  SELECT tsh.tablespace_name, COUNT(*) AS temp_files,
         SUM(tsh.bytes_used) AS bytes_used, SUM(tsh.bytes_free) AS bytes_free
    FROM v$temp_space_header tsh
   GROUP BY tsh.tablespace_name
   ORDER BY SUM(tsh.bytes_used) DESC
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_RECOVERY_AREA = """
SELECT * FROM (
  SELECT r.name, r.space_limit, r.space_used, r.space_reclaimable, r.number_of_files
    FROM v$recovery_file_dest r
) WHERE ROWNUM <= :row_limit
""".strip()

# ─────────────────────────────────────────────────────────────────────────────
# OR-EXT-001~006 소비 경로용 고정 SQL (읽기 전용, 행수 상한 바인드 1개)
#   누적 카운터(V$SYS_TIME_MODEL/V$OSSTAT/V$IOSTAT_FUNCTION)는 **기동 후 누적**이므로
#   단일 스냅샷이 곧 '기동~현재' 구간 델타다. 두 출처가 같은 접속·같은 스냅샷이라
#   관측창과 인스턴스 동등성이 성립한다(구간 평균이라 최근 급변은 묻힌다 — notes 에 명시).
# ─────────────────────────────────────────────────────────────────────────────
SQL_INSTANCE_WINDOW = """
SELECT ROUND((SYSDATE - i.startup_time) * 86400) AS uptime_seconds,
       i.instance_name || '#' || TO_CHAR(i.startup_time, 'YYYYMMDDHH24MISS') AS instance_key
  FROM v$instance i
""".strip()

SQL_SYS_TIME_MODEL = """
SELECT * FROM (
  SELECT t.stat_name, t.value
    FROM v$sys_time_model t
   WHERE t.stat_name IN ('DB time','DB CPU','sql execute elapsed time',
                         'parse time elapsed','hard parse elapsed time',
                         'PL/SQL execution elapsed time',
                         'connection management call elapsed time',
                         'failed parse elapsed time')
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_IOSTAT_FUNCTION = """
SELECT * FROM (
  SELECT f.function_name, f.small_read_reqs, f.large_read_reqs,
         f.small_write_reqs, f.large_write_reqs, f.wait_time
    FROM v$iostat_function f
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_OSSTAT = """
SELECT * FROM (
  SELECT o.stat_name, o.value
    FROM v$osstat o
   WHERE o.stat_name IN ('NUM_CPUS','BUSY_TIME','IDLE_TIME','IOWAIT_TIME','LOAD',
                         'PHYSICAL_MEMORY_BYTES','FREE_MEMORY_BYTES',
                         'VM_IN_BYTES','VM_OUT_BYTES')
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_RESOURCE_LIMIT = """
SELECT * FROM (
  SELECT r.resource_name, r.current_utilization, r.max_utilization,
         CASE WHEN TRIM(r.limit_value) = 'UNLIMITED' THEN -1
              ELSE TO_NUMBER(TRIM(r.limit_value)) END AS limit_num
    FROM v$resource_limit r
   WHERE r.resource_name IN ('processes','sessions','transactions',
                             'enqueue_locks','enqueue_resources','dml_locks')
) WHERE ROWNUM <= :row_limit
""".strip()

SQL_ARCHIVE_DEST = """
SELECT * FROM (
  SELECT d.dest_name, NVL(d.target, 'UNKNOWN') AS target,
         NVL(d.status, 'UNKNOWN') AS dest_status,
         CASE WHEN NVL(d.error, 'NONE') = 'NONE' THEN 0 ELSE 1 END AS is_error,
         NVL(REGEXP_SUBSTR(d.error, 'ORA-[0-9]+'), 'NONE') AS err_code,
         NVL(d.log_sequence, -1) AS log_seq
    FROM v$archive_dest_status d
   WHERE NVL(d.status, 'UNKNOWN') <> 'INACTIVE'
) WHERE ROWNUM <= :row_limit
""".strip()

RESOURCE_LIMIT_DECIDED = ("processes", "sessions")

SQL_UNDOSTAT = """
SELECT * FROM (
  SELECT TO_CHAR(u.begin_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS begin_time,
         TO_CHAR(u.end_time, 'YYYY-MM-DD"T"HH24:MI:SS') AS end_time,
         u.undoblks, u.txncount, u.maxquerylen, u.maxconcurrency,
         u.nospaceerrcnt, u.ssolderrcnt, u.tuned_undoretention
    FROM v$undostat u
   ORDER BY u.begin_time DESC
) WHERE ROWNUM <= :row_limit
""".strip()

# ─────────────────────────────────────────────────────────────────────────────
# 동시성 / 쿨다운
#   - 단조 시계(time.monotonic)를 쓴다: 시스템 시각 변경으로 쿨다운이 무력화되지 않게.
#   - 키는 (도구, 대상 DB) 다 — 다른 대상 수집이 서로를 막지 않는다.
#   - 같은 프로세스 내 재수집만 제한한다(분산 동시성 보장이 아니다).
# ─────────────────────────────────────────────────────────────────────────────
_guard_lock = threading.Lock()
_IN_FLIGHT: set = set()
_LAST_RUN: dict = {}


def _cooldown_seconds() -> int:
    raw = os.environ.get("AIOPS_NATIVE_EVIDENCE_COOLDOWN_SEC", "")
    try:
        value = int(str(raw).strip()) if str(raw).strip() else DEFAULT_COOLDOWN_SECONDS
    except ValueError:
        value = DEFAULT_COOLDOWN_SECONDS
    return max(MIN_COOLDOWN_SECONDS, value)


def _slot_key(tool_name: str, db_identifier: str) -> str:
    return f"{tool_name}@{db_identifier}"


def _enter_slot(key: str) -> dict:
    now = time.monotonic()
    cooldown = _cooldown_seconds()
    with _guard_lock:
        if key in _IN_FLIGHT:
            return {"allowed": False, "status": STATUS_BUSY,
                    "reason": f"{key} 수집이 이미 실행 중입니다. 중복 수집을 거부합니다."}
        last = _LAST_RUN.get(key)
        if last is not None and (now - last) < cooldown:
            return {"allowed": False, "status": STATUS_COOLDOWN,
                    "reason": f"{key} 은 최근 {cooldown}s 내 수집되었습니다.",
                    "retry_after_seconds": round(cooldown - (now - last), 1)}
        _IN_FLIGHT.add(key)
        _LAST_RUN[key] = now
        return {"allowed": True, "cooldown_seconds": cooldown}


def _leave_slot(key: str) -> None:
    with _guard_lock:
        _IN_FLIGHT.discard(key)


# ─────────────────────────────────────────────────────────────────────────────
# 값 정규화 / 크기 제한 / 오류 공개 형식
# ─────────────────────────────────────────────────────────────────────────────
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jsonable(value):
    """JSON 안전값으로만 변환한다.

    NaN/Inf, JSON 상호운용 범위를 넘는 정수, 알 수 없는 객체는 **값 미확인(None)** 으로
    남긴다. 임의 객체를 str() 로 노출하면 드라이버 내부 표현(쿼리/접속 정보 포함 가능)이
    결과에 섞일 수 있으므로 하지 않는다.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) <= SAFE_INT_LIMIT else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        as_float = float(value)
        return as_float if math.isfinite(as_float) else None
    if isinstance(value, str):
        return value[:MAX_FIELD_CHARS]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)[:MAX_BLOB_BYTES].hex()
    return None


def _rows_from_cursor(cursor) -> list:
    """컬럼명은 소문자로 정규화한다(드라이버/엔진별 대소문자 차이 흡수)."""
    description = cursor.description or []
    columns = [str(d[0]).lower() for d in description]
    rows = []
    for raw in cursor.fetchall() or []:
        rows.append({col: _jsonable(val) for col, val in zip(columns, raw)})
    return rows


def _validate_limit(limit) -> dict:
    if isinstance(limit, bool) or not isinstance(limit, int):
        return {"ok": False, "reason": "limit 은 정수여야 합니다."}
    if limit < 1:
        return {"ok": False, "reason": "limit 은 1 이상이어야 합니다."}
    if limit > MAX_LIMIT:
        return {"ok": True, "limit": MAX_LIMIT,
                "note": f"limit {limit} 은 상한 {MAX_LIMIT} 으로 제한되었습니다."}
    return {"ok": True, "limit": limit}


# ORA-00942(뷰 없음)·ORA-01031(권한 부족)은 "빈 결과"가 아니라 권한/가시성 문제다.
_PERMISSION_MARKERS = ("ora-00942", "ora-01031", "ora-01045", "insufficient privileges",
                       "table or view does not exist", "permission denied")
# ORA-01013 = 사용자 요청으로 취소(call_timeout 초과 포함), DPY-4011/4024 = 드라이버 타임아웃.
_TIMEOUT_MARKERS = ("ora-01013", "dpy-4011", "dpy-4024", "timeout", "timed out")

ERROR_CODE_PERMISSION = "PERMISSION_DENIED"
ERROR_CODE_TIMEOUT = "TIMEOUT"
ERROR_CODE_QUERY_FAILED = "QUERY_FAILED"
ERROR_CODE_UNSUPPORTED_COLUMN = "UNSUPPORTED_COLUMN"
ERROR_CODE_CONNECT_FAILED = "CONNECT_FAILED"
# 자격증명 조회 실패 오류 코드(코드 문자열이지 비밀값이 아니다).
_CREDENTIAL_LOOKUP_FAILED_CODE = "SECRET_UNAVAILABLE"
ERROR_CODE_SECRET_UNAVAILABLE = _CREDENTIAL_LOOKUP_FAILED_CODE


def _classify_error(exc: BaseException) -> str:
    text = str(exc).lower()
    if any(marker in text for marker in _PERMISSION_MARKERS):
        return ERROR_CODE_PERMISSION
    if any(marker in text for marker in _TIMEOUT_MARKERS):
        return ERROR_CODE_TIMEOUT
    if re.search(r'\bora-00904\b', text):
        return ERROR_CODE_UNSUPPORTED_COLUMN
    return ERROR_CODE_QUERY_FAILED


def _public_error(exc: BaseException, code: str = "") -> dict:
    """공개 결과에는 예외 타입과 정적 분류 코드만 남긴다.

    드라이버 예외 메시지에는 실행 SQL·접속 문자열·사용자명이 섞여 들어올 수 있어
    치환으로 안전을 보장할 수 없다. 따라서 메시지 자체를 결과에 넣지 않는다.
    """
    return {"type": type(exc).__name__, "code": code or _classify_error(exc),
            "message_included": False}


def _status_for_error(code: str) -> str:
    return STATUS_PERMISSION_DENIED if code == ERROR_CODE_PERMISSION else STATUS_ERROR


def _encoded_bytes(payload):
    """strict UTF-8 JSON 바이트 수. 직렬화 불가(NaN 등)면 None."""
    try:
        return len(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError):
        return None


def _shrinkable_sections(result: dict):
    for name, section in sorted((result.get("details") or {}).items()):
        if isinstance(section, dict) and isinstance(section.get("rows"), list):
            yield name, section


def _minimal_result(result: dict, reason: str) -> dict:
    minimal = {"tool": result.get("tool"), "engine": ENGINE, "source": SOURCE,
               "scope": "local_instance",
               "status": result.get("status") or STATUS_ERROR, "rows": [], "details": {},
               "returned_rows": 0, "truncated": True, "size_truncated": True,
               "limit": result.get("limit"),
               "collection_started_at": result.get("collection_started_at"),
               "collection_completed_at": result.get("collection_completed_at"),
               "observed_at": result.get("observed_at"),
               "target": {"db_identifier": (result.get("target") or {}).get("db_identifier")},
               "source_status": dict(result.get("source_status") or {}),
               "notes": [reason]}
    _stamp_encoded_bytes(minimal)
    return minimal


def _stamp_encoded_bytes(result: dict):
    """encoded_bytes 자신을 포함한 strict UTF-8 JSON 크기를 고정점까지 기록한다."""
    result["encoded_bytes"] = 0
    for _ in range(5):
        size = _encoded_bytes(result)
        if size is None:
            return None
        if size == result["encoded_bytes"]:
            return size
        result["encoded_bytes"] = size
    return result.get("encoded_bytes")


def _enforce_size_cap(result: dict) -> dict:
    """결과 **전체**(rows+details+metadata)를 바이트 상한 안으로 줄인다.

    순서: 보조 섹션 rows → 주 rows → details 폐기(상태만 유지) → 최소 결과.
    어떤 단계에서도 상한을 넘은 결과를 그대로 돌려주지 않는다.
    """
    budget = MAX_RESULT_BYTES - SIZE_STAMP_RESERVE
    size = _encoded_bytes(result)
    if size is not None and size <= budget:
        _stamp_encoded_bytes(result)
        return result
    if size is None:
        return _minimal_result(result, "직렬화할 수 없는 값이 있어 최소 결과로 축약했습니다.")

    def over() -> bool:
        current = _encoded_bytes(result)
        return current is None or current > budget

    for _name, section in _shrinkable_sections(result):
        while section["rows"] and over():
            section["rows"].pop()
            section["truncated"] = True
            section["size_truncated"] = True
            result["size_truncated"] = True
    rows = result.get("rows")
    while isinstance(rows, list) and rows and over():
        rows.pop()
        result["truncated"] = True
        result["size_truncated"] = True
    if over():
        result["details"] = {"dropped_for_size": True,
                             "section_status": dict(result.get("source_status") or {})}
        result["truncated"] = True
        result["size_truncated"] = True
    if over():
        return _minimal_result(result, "결과 바이트 상한을 지키기 위해 최소 결과로 축약했습니다.")
    if result.get("size_truncated"):
        result["notes"].append(
            f"결과 바이트 상한({MAX_RESULT_BYTES}B)에 맞추기 위해 수집 결과를 추가로 잘랐습니다.")
    if _stamp_encoded_bytes(result) is None:
        return _minimal_result(result, "직렬화할 수 없는 값이 있어 최소 결과로 축약했습니다.")
    if result["encoded_bytes"] > MAX_RESULT_BYTES:
        return _minimal_result(result, "결과 바이트 상한을 지키기 위해 최소 결과로 축약했습니다.")
    return result


def _base_result(tool_name: str, status: str, started: str, limit=None) -> dict:
    return {"tool": tool_name, "engine": ENGINE, "source": SOURCE, "status": status,
            "rows": [], "details": {}, "returned_rows": 0, "truncated": False,
            "size_truncated": False,
            "limit": limit, "collection_started_at": started,
            "collection_completed_at": _now_iso(), "observed_at": _now_iso(),
            "target": {}, "source_status": {}, "notes": [],
            "scope": "local_instance"}


def _register_section(result: dict, name: str, section: dict) -> dict:
    """섹션을 details 에 넣고 섹션별 수집 상태를 source_status 에 기록한다."""
    result["details"][name] = section
    result["source_status"][name] = section.get("status")
    if section.get("status") == STATUS_OK and isinstance(section.get("rows"), list) \
            and not section["rows"]:
        section["empty"] = True
        section["empty_meaning"] = "정상 빈 결과 — 권한 거부/미지원/잘림이 아님"
    return section


def _promote_status(result: dict) -> dict:
    """부분 실패/잘림이 OK 로 묻히지 않게 최종 상태를 승격한다."""
    statuses = result.get("source_status") or {}
    primary = statuses.get("primary")
    if primary and primary != STATUS_OK:
        result["status"] = primary
        return result
    degraded = {name: value for name, value in statuses.items() if value != STATUS_OK}
    truncated_any = bool(result.get("truncated")) or any(
        section.get("truncated") for _n, section in _shrinkable_sections(result))
    if degraded:
        result["status"] = STATUS_PARTIAL
        result["degraded_sections"] = degraded
    elif truncated_any:
        result["status"] = STATUS_TRUNCATED
    return result


def _finalize(result: dict) -> dict:
    result["collection_completed_at"] = _now_iso()
    result["returned_rows"] = len(result.get("rows") or [])
    result = _enforce_size_cap(result)
    result["returned_rows"] = len(result.get("rows") or [])
    return result

# ─────────────────────────────────────────────────────────────────────────────
# 대상 결속 재검증 — 수집 중 대상이 바뀌면 수집물을 폐기한다
# ─────────────────────────────────────────────────────────────────────────────
class BindingChanged(Exception):
    """수집 중 결속 대상/엔진이 바뀌었다. 지금까지 모은 데이터는 버린다."""

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason


def _engine_token_ok(engine_value) -> bool:
    token = str(engine_value or "").strip().lower()
    return (not token) or token in ENGINE_TOKENS


def _binding_snapshot() -> dict:
    target = current_target() or {}
    return {"db_identifier": target.get("db_identifier"),
            "engine": str(target.get("engine") or "").strip().lower()}


def _assert_binding(ctx) -> None:
    """모든 질의 직전·마지막에 호출. 대상이 바뀌면 BindingChanged."""
    snapshot = _binding_snapshot()
    if snapshot["db_identifier"] != ctx["db_identifier"]:
        raise BindingChanged(
            "TARGET_REBOUND",
            "수집 중 사건 대상이 변경되어 수집 결과를 폐기했습니다 "
            f"(접속 대상={ctx['db_identifier']}).")
    if not _engine_token_ok(snapshot["engine"]):
        raise BindingChanged(
            "ENGINE_MISMATCH",
            f"결속 대상의 엔진({snapshot['engine']})이 Oracle 도구와 일치하지 않습니다.")


# ─────────────────────────────────────────────────────────────────────────────
# 드라이버 / 접속 (oracledb thin)
# ─────────────────────────────────────────────────────────────────────────────
def _import_driver():
    """oracledb 지연 로드. 미설치/로드 실패는 None (호출부가 UNSUPPORTED 로 보고)."""
    try:
        import oracledb
    except Exception:
        return None
    return oracledb


def _secretsmanager_client():
    return boto3.client("secretsmanager")


def _driver_mode(driver) -> str:
    probe = getattr(driver, "is_thin_mode", None)
    if callable(probe):
        try:
            return "thin" if probe() else "thick"
        except Exception:
            return "unknown"
    return "unknown"


def _tls_settings() -> dict:
    """tcps 요구 시 서버 인증서 검증과 wallet 경로가 모두 확인돼야 접속한다(fail-closed)."""
    requested = (os.environ.get("AIOPS_ORACLE_USE_TLS") or "").strip().lower()
    if requested not in _TRUE_TOKENS:
        return {"ok": True, "enabled": False, "protocol": "tcp"}
    wallet = (os.environ.get("AIOPS_ORACLE_WALLET_DIR") or "").strip()
    if not wallet:
        return {"ok": False,
                "reason": "AIOPS_ORACLE_USE_TLS 가 켜져 있으나 AIOPS_ORACLE_WALLET_DIR 이 없습니다. "
                          "서버 인증서를 검증할 수 없어 접속하지 않습니다(fail-closed)."}
    if not os.path.isdir(wallet):
        return {"ok": False,
                "reason": f"wallet 디렉터리를 찾을 수 없어 TLS 검증이 불가합니다: {wallet!r} (fail-closed)."}
    return {"ok": True, "enabled": True, "protocol": "tcps", "wallet_location": wallet,
            "ssl_server_dn_match": True}


def _build_dsn(secret: dict, tls: dict) -> dict:
    host = str(secret.get("host") or "").strip()
    service = str(secret.get("service_name") or secret.get("dbname")
                  or secret.get("database") or "").strip()
    username = secret.get("username") or ""
    password = secret.get("password") or ""
    port = secret.get("port") or 1521
    if not host or not service or not username or not password:
        return {"ok": False,
                "reason": "Secret 에 host/port/service_name(dbname)/username/password 가 필요합니다."}
    if not _HOST_RE.match(host):
        return {"ok": False, "reason": "Secret 의 host 형식이 허용 패턴을 벗어났습니다."}
    if not _SERVICE_RE.match(service):
        return {"ok": False, "reason": "Secret 의 service_name 형식이 허용 패턴을 벗어났습니다."}
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "Secret 의 port 가 정수가 아닙니다."}
    if not 1 <= port_int <= 65535:
        return {"ok": False, "reason": "Secret 의 port 가 범위를 벗어났습니다."}
    prefix = "tcps://" if tls.get("enabled") else ""
    return {"ok": True, "dsn": f"{prefix}{host}:{port_int}/{service}", "host": host,
            "port": port_int, "service_name": service, "username": username,
            "password": password}


def _blocked(tool_name: str, started: str, limit, db_identifier, code: str,
             reason: str) -> dict:
    result = _base_result(tool_name, STATUS_BLOCKED, started, limit)
    result["target"] = {"db_identifier": db_identifier}
    result["guard_code"] = code
    result["reason"] = reason
    return result


def _enforce_call_timeout(conn) -> dict:
    """oracledb call_timeout(ms)을 실제로 적용·확인한다. 실패하면 접속을 쓰지 않는다."""
    expected = QUERY_TIMEOUT_SECONDS * 1000
    try:
        conn.call_timeout = expected
        applied = getattr(conn, "call_timeout", None)
    except Exception as exc:
        return {"ok": False, "error": _public_error(exc, "TIMEOUT_NOT_ENFORCED")}
    if applied != expected:
        return {"ok": False, "applied": applied}
    return {"ok": True, "applied": applied}


def _connect(tool_name: str, started: str, limit: int, db_identifier: str):
    """credential → 드라이버 → Secret → 접속 → 타임아웃 적용. 실패 시 (None, 결과)."""
    snapshot = _binding_snapshot()
    if not _engine_token_ok(snapshot["engine"]):
        return None, _blocked(tool_name, started, limit, db_identifier, "ENGINE_MISMATCH",
                              f"결속 대상의 엔진({snapshot['engine']})이 Oracle 도구와 "
                              "일치하지 않습니다.")
    try:
        cred = resolve_credential(ENGINE, "readonly")
    except GuardError as exc:
        result = _base_result(tool_name, STATUS_BLOCKED, started, limit)
        result["target"] = {"db_identifier": db_identifier}
        result.update({k: v for k, v in exc.to_result(tool_name).items() if k != "status"})
        return None, result
    except Exception as exc:
        result = _base_result(tool_name, STATUS_BLOCKED, started, limit)
        result["target"] = {"db_identifier": db_identifier}
        result["guard_code"] = "CREDENTIAL_RESOLUTION_FAILED"
        result["error"] = _public_error(exc, "CREDENTIAL_RESOLUTION_FAILED")
        return None, result

    driver = _import_driver()
    if driver is None:
        result = _base_result(tool_name, STATUS_UNSUPPORTED, started, limit)
        result["target"] = {"db_identifier": db_identifier}
        result["reason"] = ("oracledb 드라이버가 설치되어 있지 않아 Oracle native 수집을 "
                            "수행할 수 없습니다. 빈 결과가 아니라 미지원입니다.")
        result["requires"] = {"python_package": "oracledb (thin mode)"}
        return None, result

    tls = _tls_settings()
    if not tls["ok"]:
        return None, _blocked(tool_name, started, limit, db_identifier,
                              "TLS_VALIDATION_UNAVAILABLE", tls["reason"])

    try:
        secret_value = _secretsmanager_client().get_secret_value(SecretId=cred["secret_arn"])
        secret = json.loads(secret_value["SecretString"])
        if not isinstance(secret, dict):
            raise ValueError("secret payload is not an object")
    except Exception as exc:
        result = _base_result(tool_name, STATUS_ERROR, started, limit)
        result["target"] = {"db_identifier": db_identifier}
        result["phase"] = "secret_fetch"
        result["error"] = _public_error(exc, ERROR_CODE_SECRET_UNAVAILABLE)
        return None, result

    try:
        verify_connected_host(cred, secret.get("host", ""))
    except GuardError as exc:
        result = _base_result(tool_name, STATUS_BLOCKED, started, limit)
        result["target"] = {"db_identifier": db_identifier}
        result.update({k: v for k, v in exc.to_result(tool_name).items() if k != "status"})
        return None, result

    built = _build_dsn(secret, tls)
    if not built["ok"]:
        return None, _blocked(tool_name, started, limit, db_identifier,
                              "CONNECTION_CONFIG_REJECTED", built["reason"])

    kwargs = {"user": built["username"], "password": built["password"],
              "dsn": built["dsn"], "tcp_connect_timeout": CONNECT_TIMEOUT_SECONDS}
    if tls.get("enabled"):
        kwargs.update({"ssl_server_dn_match": True,
                       "wallet_location": tls["wallet_location"],
                       "config_dir": tls["wallet_location"]})
    try:
        conn = driver.connect(**kwargs)
    except Exception as exc:
        code = _classify_error(exc)
        result = _base_result(tool_name, _status_for_error(code), started, limit)
        result["target"] = {"db_identifier": db_identifier, "host": built["host"],
                            "port": built["port"], "service_name": built["service_name"]}
        result["phase"] = "connect"
        result["error"] = _public_error(exc, code if code == ERROR_CODE_PERMISSION
                                        else ERROR_CODE_CONNECT_FAILED)
        return None, result

    timeout_state = _enforce_call_timeout(conn)
    if not timeout_state["ok"]:
        _close(conn)
        blocked = _blocked(tool_name, started, limit, db_identifier, "TIMEOUT_NOT_ENFORCED",
                           "call_timeout 을 연결에 적용·확인할 수 없어 보호 없는 수집을 "
                           "거부했습니다(fail-closed).")
        blocked["requires"] = {"call_timeout_seconds": QUERY_TIMEOUT_SECONDS}
        if "error" in timeout_state:
            blocked["error"] = timeout_state["error"]
        return None, blocked

    ctx = {"conn": conn, "db_identifier": db_identifier,
           "connection": {"host": built["host"], "port": built["port"],
                          "service_name": built["service_name"],
                          "driver_mode": _driver_mode(driver),
                          "tls_enabled": bool(tls.get("enabled")),
                          "tls_protocol": tls.get("protocol"),
                          "connect_timeout_seconds": CONNECT_TIMEOUT_SECONDS,
                          "call_timeout_seconds": QUERY_TIMEOUT_SECONDS,
                          "call_timeout_enforced": True,
                          "readonly_account_required": True}}
    return ctx, None


def _close(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _query(ctx, sql: str, binds=None) -> dict:
    """고정 SQL 1건 실행(바인드는 행수 상한만). 질의 직전에 대상 결속을 재검증한다."""
    _assert_binding(ctx)
    cursor = None
    try:
        cursor = ctx["conn"].cursor()
        if binds:
            cursor.execute(sql, binds)
        else:
            cursor.execute(sql)
        return {"status": STATUS_OK, "rows": _rows_from_cursor(cursor)}
    except BindingChanged:
        raise
    except Exception as exc:
        code = _classify_error(exc)
        return {"status": _status_for_error(code), "rows": [],
                "error": _public_error(exc, code)}
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass


def _section(ctx, sql: str, limit: int, description: str) -> dict:
    out = _query(ctx, sql, {"row_limit": limit + 1})
    rows = out.get("rows") or []
    section = {"status": out["status"], "rows": rows[:limit], "truncated": len(rows) > limit,
               "limit": limit, "description": description}
    if "error" in out:
        section["error"] = out["error"]
    return section


def _primary(ctx, result: dict, sql: str, limit: int, description: str) -> dict:
    """주 rows 섹션. 상태는 source_status['primary'] 로 승격 판단에 쓰인다."""
    out = _query(ctx, sql, {"row_limit": limit + 1})
    rows = out.get("rows") or []
    result["rows"] = rows[:limit]
    result["truncated"] = len(rows) > limit
    result["source_status"]["primary"] = out["status"]
    result["details"]["primary"] = {"status": out["status"], "limit": limit,
                                    "truncated": result["truncated"],
                                    "description": description,
                                    **({"error": out["error"]} if "error" in out else {}),
                                    **({"empty": True,
                                        "empty_meaning": "정상 빈 결과 — 권한 거부/미지원 아님"}
                                       if out["status"] == STATUS_OK and not rows else {})}
    return out


def _major_version(server: dict):
    match = re.match(r"^(\d+)", str((server or {}).get("version") or ""))
    return int(match.group(1)) if match else None


def _identity_section(ctx) -> dict:
    out = _query(ctx, SQL_IDENTITY)
    server = (out.get("rows") or [{}])[0] if out["status"] == STATUS_OK else {}
    section = {"status": out["status"], "rows": [], "server": server,
               "description": "인스턴스/DB identity 와 startup_time"}
    if "error" in out:
        section["error"] = out["error"]
    return section


def _collect(tool_name: str, limit, collector) -> dict:
    """입력검증 → 대상확인 → 동시성/쿨다운 → 접속 → 고정 SQL → 결속 재검증 → close."""
    started = _now_iso()
    checked = _validate_limit(limit)
    if not checked["ok"]:
        result = _base_result(tool_name, STATUS_INVALID_INPUT, started, None)
        result["reason"] = checked["reason"]
        return _finalize(result)
    effective_limit = checked["limit"]
    limit_note = checked.get("note")

    bound = _binding_snapshot()
    db_identifier = bound["db_identifier"]
    if not db_identifier:
        return _finalize(_blocked(
            tool_name, started, effective_limit, None, "NO_TARGET",
            "사건 대상 DB가 결속되지 않았습니다. bind_target 이후에만 native 수집을 "
            "수행합니다(fallback 없음)."))

    key = _slot_key(tool_name, db_identifier)
    slot = _enter_slot(key)
    if not slot["allowed"]:
        result = _base_result(tool_name, slot["status"], started, effective_limit)
        result["target"] = {"db_identifier": db_identifier}
        result["reason"] = slot["reason"]
        if "retry_after_seconds" in slot:
            result["retry_after_seconds"] = slot["retry_after_seconds"]
        return _finalize(result)

    try:
        ctx, failure = _connect(tool_name, started, effective_limit, db_identifier)
        if failure is not None:
            if limit_note:
                failure["notes"].append(limit_note)
            return _finalize(failure)
        try:
            identity = _identity_section(ctx)
            server = identity.get("server") or {}
            result = _base_result(tool_name, STATUS_OK, started, effective_limit)
            result["target"] = {"db_identifier": ctx["db_identifier"], **ctx["connection"],
                                "instance_identity_status": identity["status"],
                                "instance_name": server.get("instance_name"),
                                "instance_number": server.get("instance_number"),
                                "host_name": server.get("host_name"),
                                "startup_time": server.get("startup_time"),
                                "database_role": server.get("database_role"),
                                "open_mode": server.get("open_mode"),
                                "version": server.get("version")}
            _register_section(result, "instance_identity", identity)
            result["notes"].append(
                "범위는 접속한 로컬 인스턴스다(V$ 전용). RAC 의 다른 인스턴스는 포함되지 않는다.")
            result["notes"].append(
                "AWR/ASH(dba_hist_*, v$active_session_history)는 Diagnostics Pack 라이선스가 "
                "필요하므로 조회하지 않는다.")
            if limit_note:
                result["notes"].append(limit_note)
            if identity["status"] != STATUS_OK:
                result["status"] = identity["status"]
                result["source_status"]["primary"] = identity["status"]
                result["reason"] = ("v$instance/v$database 조회가 실패했습니다. readonly 계정에 "
                                    "V$ 뷰 SELECT 권한이 필요합니다. 빈 결과가 아닙니다.")
                result["requires"] = {"privilege": "SELECT on V$INSTANCE, V$DATABASE "
                                                   "(예: SELECT_CATALOG_ROLE)"}
                return _finalize(result)
            collector(ctx, result, effective_limit, server)
            _assert_binding(ctx)          # 마지막 확인: 수집 구간 전체에서 대상이 유지됐는가
            return _finalize(_promote_status(result))
        finally:
            _close(ctx["conn"])
    except BindingChanged as exc:
        result = _blocked(tool_name, started, effective_limit, db_identifier, exc.code,
                          exc.reason)
        result["discarded_partial_collection"] = True
        return _finalize(result)
    finally:
        _leave_slot(key)

# ─────────────────────────────────────────────────────────────────────────────
# 수집기 본문
# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# 판정 소비(OR-EXT-001~006): 수집한 행을 oracle_decision_evidence 의 순수 함수에 넘긴다.
#   - 여기서 '원인 확정' 을 하지 않는다. 관측 + 조건부 권고만 결과에 담는다.
#   - 섹션 수집이 실패/미지원이면 판정을 만들지 않고 그 사실만 남긴다(0 치환 금지).
# ─────────────────────────────────────────────────────────────────────────────
def _decision_payload(decision: dict) -> dict:
    return {"status": decision.get("status"),
            "cause_confirmed": decision.get("cause_confirmed"),
            "observation": decision.get("observation"),
            "missing_fields": decision.get("missing_fields"),
            "candidate_causes": decision.get("candidate_causes"),
            "findings": [{"code": f.get("code"), "observed": f.get("observed"),
                          "interpretation_limits": f.get("interpretation_limits"),
                          "conditional_recommendation": f.get("conditional_recommendation"),
                          "additional_checks": f.get("additional_checks")}
                         for f in (decision.get("findings") or [])],
            "limits": decision.get("limits"),
            "thresholds_used": decision.get("thresholds_used"),
            "threshold_note": decision.get("threshold_note"),
            "execution_supported": False, "mutation_performed": False}


def _decision_unavailable(section: dict, reason: str) -> dict:
    return {"status": decisions.INSUFFICIENT_EVIDENCE, "cause_confirmed": False,
            "observation": {}, "findings": [], "candidate_causes": [],
            "missing_fields": ["section_status:%s" % (section or {}).get("status")],
            "limits": [reason], "execution_supported": False, "mutation_performed": False}


def _stat_value(rows, stat_name: str):
    for row in rows or []:
        if isinstance(row, dict) and row.get("stat_name") == stat_name:
            value = row.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            return float(value)
    return None


def _instance_window(ctx) -> dict:
    out = _query(ctx, SQL_INSTANCE_WINDOW)
    row = (out.get("rows") or [{}])[0] if out["status"] == STATUS_OK else {}
    return {"status": out["status"], "rows": [], "limit": None, "truncated": False,
            "description": "v$instance 기준 기동 후 경과초와 인스턴스/기동시각 키",
            "uptime_seconds": row.get("uptime_seconds"),
            "instance_key": row.get("instance_key"),
            "window_key": ("since_startup:%s" % row.get("instance_key")
                           if row.get("instance_key") else None),
            **({"error": out["error"]} if "error" in out else {})}


def _load_decisions(ctx, result: dict, limit: int) -> None:
    """OR-EXT-001/002/003/006 소비. 같은 접속·같은 스냅샷에서만 판정에 넘긴다."""
    window = _instance_window(ctx)
    _register_section(result, "instance_window", window)
    time_model = _register_section(result, "sys_time_model", _section(
        ctx, SQL_SYS_TIME_MODEL, limit, "v$sys_time_model 기동 후 누적 마이크로초"))
    iostat = _register_section(result, "iostat_function", _section(
        ctx, SQL_IOSTAT_FUNCTION, limit, "v$iostat_function 기동 후 누적 요청/대기"))
    osstat = _register_section(result, "osstat", _section(
        ctx, SQL_OSSTAT, limit, "v$osstat 기동 후 누적 OS 통계"))
    rlimit = _register_section(result, "resource_limit", _section(
        ctx, SQL_RESOURCE_LIMIT, limit, "v$resource_limit 현재/최고/상한"))

    made = result["details"].setdefault("decisions", {})
    uptime = window.get("uptime_seconds")

    if time_model["status"] == STATUS_OK and time_model["rows"]:
        made["time_model"] = _decision_payload(
            decisions.time_model_decision(time_model["rows"], interval_seconds=uptime))
    else:
        made["time_model"] = _decision_unavailable(
            time_model, "v$sys_time_model 수집이 성공하지 않아 DB time 구성 보고를 만들지 않는다.")

    if iostat["status"] == STATUS_OK and iostat["rows"]:
        made["io_function"] = _decision_payload(
            decisions.io_function_decision(iostat["rows"]))
    else:
        made["io_function"] = _decision_unavailable(
            iostat, "v$iostat_function 수집이 성공하지 않아 IO 집중도 보고를 만들지 않는다.")

    if osstat["status"] == STATUS_OK and time_model["status"] == STATUS_OK \
            and window["status"] == STATUS_OK:
        made["cpu_attribution"] = _decision_payload(decisions.cpu_attribution_decision(
            osstat_busy_centiseconds=_stat_value(osstat["rows"], "BUSY_TIME"),
            osstat_num_cpus=_stat_value(osstat["rows"], "NUM_CPUS"),
            interval_seconds=uptime,
            db_cpu_microseconds=_stat_value(time_model["rows"], "DB CPU"),
            osstat_instance_key=window.get("instance_key"),
            time_model_instance_key=window.get("instance_key"),
            osstat_window_key=window.get("window_key"),
            time_model_window_key=window.get("window_key"),
            load_average=_stat_value(osstat["rows"], "LOAD"),
            swap_in_bytes=_stat_value(osstat["rows"], "VM_IN_BYTES"),
            swap_out_bytes=_stat_value(osstat["rows"], "VM_OUT_BYTES")))
    else:
        made["cpu_attribution"] = _decision_unavailable(
            osstat, "v$osstat/v$sys_time_model/v$instance 중 하나라도 실패해 CPU 귀속 보고를 "
                    "만들지 않는다(서로 다른 시점·인스턴스 값을 섞지 않는다).")

    if rlimit["status"] == STATUS_OK and rlimit["rows"]:
        made["resource_limit"] = {
            name: _decision_payload(decisions.resource_limit_decision(rlimit["rows"], name))
            for name in RESOURCE_LIMIT_DECIDED}
    else:
        made["resource_limit"] = _decision_unavailable(
            rlimit, "v$resource_limit 수집이 성공하지 않아 상한 근접 보고를 만들지 않는다.")

    result["notes"].append(
        "decisions 는 관측 + 조건부 권고다. 원인 확정(cause_confirmed)과 실행 권한을 주지 "
        "않는다(execution_supported=False).")
    result["notes"].append(
        "누적 카운터 기반 보고의 관측창은 '기동~현재' 평균이다. 최근 수분의 급변은 평균에 "
        "묻히므로 사건 시점 판단에는 주기 수집/PI 경로와 함께 본다.")


def _archiver_decision(ctx, result: dict, limit: int) -> None:
    """OR-EXT-004/005 소비. FRA 섹션과 목적지 섹션을 같은 스냅샷에서 함께 넘긴다."""
    dest = _register_section(result, "archive_dest_status", _section(
        ctx, SQL_ARCHIVE_DEST, limit, "v$archive_dest_status 목적지 상태/오류코드(전문 미수집)"))
    fra = (result.get("details") or {}).get("recovery_file_dest") or {}
    made = result["details"].setdefault("decisions", {})
    fra_rows = fra.get("rows") or []
    if dest["status"] == STATUS_OK and fra.get("status") == STATUS_OK and fra_rows:
        made["archiver_block"] = _decision_payload(
            decisions.archiver_block_decision(dest["rows"], fra_rows[0]))
    else:
        made["archiver_block"] = _decision_unavailable(
            dest if dest["status"] != STATUS_OK else fra,
            "v$archive_dest_status 또는 v$recovery_file_dest 수집이 성공하지 않아 아카이빙 "
            "압박 보고를 만들지 않는다.")
    result["notes"].append(
        "아카이브 목적지 오류는 ORA 코드만 쓴다. error 전문은 경로/호스트가 섞일 수 있어 "
        "수집하지 않는다.")


# 레거시 재시도는 '컬럼/뷰가 없다' 류의 실패에서만 의미가 있다. 권한 거부·타임아웃·차단은
# 컬럼 부재가 아니므로 재시도하지 않는다(같은 비용을 두 번 쓰고 상태를 흐린다).
def _can_retry_legacy(section: dict) -> bool:
    """Only the verified missing-column error allows a second bounded query."""
    return (section.get("status") in (STATUS_ERROR, STATUS_UNSUPPORTED)
            and (section.get("error") or {}).get("code") == ERROR_CODE_UNSUPPORTED_COLUMN)



def _section_with_legacy_fallback(ctx, modern_sql: str, legacy_sql: str, limit: int,
                                  description: str, fallback_note: str) -> dict:
    """모던 컬럼 질의가 컬럼 부재로 실패한 경우에만 레거시로 1회 재시도하고 그 사실을 남긴다."""
    section = _section(ctx, modern_sql, limit, description)
    if section["status"] == STATUS_OK:
        return section
    if not _can_retry_legacy(section):
        section["fallback_skipped"] = {
            "from_status": section["status"],
            "reason": ("ORA-00904 컬럼 부재로 확인되지 않은 실패는 재시도하지 않는다. "
                       "원 실패 상태를 유지한다."),
        }
        return section
    first_status, first_error = section["status"], section.get("error")
    fallback = _section(ctx, legacy_sql, limit, description)
    if fallback["status"] != STATUS_OK:
        return section
    fallback["fallback_used"] = fallback_note
    fallback["fallback_from_status"] = first_status
    if first_error is not None:
        fallback["fallback_from_error"] = first_error
    return fallback


def _detail_plan_section(ctx, plan: dict, applied_limit: int) -> dict:
    """계획 1건을 실행한다. CON_ID 변형이 있으면 ORA-00904 1회에 한해 축소 질의로 재시도한다."""
    legacy_sql = plan.get("legacy_sql")
    if legacy_sql:
        return _section_with_legacy_fallback(ctx, plan["sql"], legacy_sql, applied_limit,
                                             plan["description"], plan["fallback_note"])
    return _section(ctx, plan["sql"], applied_limit, plan["description"])


def _register_detail_plans(ctx, result: dict, limit: int, server: dict, plans,
                           contract_key: str) -> dict:
    """native 상세 섹션을 기존 결과의 details 로 연결한다.

    각 섹션은 기존 _section 경로를 그대로 쓰므로 상태/오류/잘림 계약이 같다. 한 섹션의
    실패가 다른 섹션 수집을 멈추지 않으며, 실패를 OK 로 묻지도 않는다(_promote_status).
    """
    major = _major_version(server)
    applied_limit = native_details.detail_limit(limit)
    context = {"major": major, "cdb_aware": native_details.cdb_aware(major),
               "applied_limit": applied_limit, "requested_limit": limit, "sections": {}}
    for plan in plans:
        section = _detail_plan_section(ctx, plan, applied_limit)
        native_details.annotate(plan["name"], section, context)
        context["sections"][plan["name"]] = section
        _register_section(result, plan["name"], section)
    result["details"][contract_key] = native_details.detail_contract(context)
    return context


def _workarea_detail_collector(ctx, result: dict, limit: int, server: dict) -> None:
    """opt-in 작업영역 상세. 실패는 이 섹션 안에 격리하고 다른 섹션을 되돌리지 않는다."""
    major = _major_version(server)
    plan = native_details.workarea_plan(major)
    applied_limit = native_details.detail_limit(limit)
    try:
        section = _detail_plan_section(ctx, plan, applied_limit)
    except BindingChanged:
        raise
    except Exception as exc:  # 선택 섹션의 예외가 기본 섹션 결과를 버리게 하지 않는다
        code = _classify_error(exc)
        section = {"status": _status_for_error(code), "rows": [], "truncated": False,
                   "limit": applied_limit, "description": plan["description"],
                   "error": _public_error(exc, code),
                   "isolated_failure": "optional_section_error_did_not_discard_other_sections"}
    context = {"major": major, "cdb_aware": native_details.cdb_aware(major),
               "applied_limit": applied_limit, "requested_limit": limit, "sections": {}}
    native_details.annotate(plan["name"], section, context)
    section["opt_in"] = {
        "operator_configuration": WORKAREA_DETAIL_ENV + "=" + STRICT_GATE_TRUE,
        "value_match": "exact_string_equality_no_case_or_whitespace_normalization",
        "caller_request": "include_process_memory=true (strict bool)"}
    section["requires"] = {"privilege": "Existing SELECT on V$SQL_WORKAREA_ACTIVE; no grants performed"}
    _register_section(result, plan["name"], section)


def _session_collector(ctx, result: dict, limit: int, server: dict) -> None:
    major = _major_version(server)
    modern = major is None or major >= MODERN_SESSION_MIN_MAJOR
    cdb_aware = major is None or major >= CDB_AWARE_MIN_MAJOR
    primary_sql = (SQL_SESSIONS_CDB if cdb_aware else
                   SQL_SESSIONS_MODERN if modern else SQL_SESSIONS_LEGACY)
    out = _primary(ctx, result, primary_sql, limit, "v$session (자기 세션 제외)")
    if modern and _can_retry_legacy(out):
        # 11g 미만/컬럼 부재 가능성 — 축소 질의로 1회만 재시도하고 그 사실을 남긴다.
        first_error = out.get("error")
        first_status = out["status"]
        fallback_sql = SQL_SESSIONS_CDB_LEGACY if cdb_aware else SQL_SESSIONS_LEGACY
        fallback = _primary(ctx, result, fallback_sql, limit,
                            "v$session legacy 컬럼 집합 (fallback)")
        if fallback["status"] == STATUS_OK:
            modern = False
            result["notes"].append(
                "modern v$session 컬럼(wait_time_micro/final_blocking_session) 질의가 실패해 "
                "legacy 컬럼 집합으로 수집했다. 해당 필드는 미수집(None)이다.")
            primary = result["details"]["primary"]
            primary["fallback_used"] = "legacy_v_session_columns"
            primary["fallback_from_status"] = first_status
            if first_error is not None:
                primary["fallback_from_error"] = first_error
    if out["status"] != STATUS_OK and not _can_retry_legacy(out):
        result["details"]["primary"]["fallback_skipped"] = {
            "from_status": out["status"],
            "reason": "ORA-00904 미확인: 권한/시간상한/연결/일반오류를 미지원으로 바꾸지 않는다."}
    for row in result.get("rows") or []:
        for prefix in ("blocking", "final_blocking"):
            row[prefix + "_identity_valid"] = (
                row.get("state") == "WAITING"
                and row.get(prefix + "_session_status") == "VALID"
                and row.get(prefix + "_session") is not None
                and row.get(prefix + "_instance") is not None)
    result["details"]["session_identity_contract"] = {
        "container_columns_requested": cdb_aware,
        "detected_major_version": major,
        "con_id_semantics": {"0": "entire_CDB_or_non_CDB", "1": "CDB_root", "n>=2": "container_id"},
        "missing_container_meaning": "unknown_not_zero",
        "session_key": ["target.instance_number", "session_con_id", "sid", "serial_no", "logon_time"],
        "sql_key": ["target.instance_number", "session_con_id", "sql_id", "sql_child_number"],
        "action_target_revalidation_required": True,
        "blocker_serial_not_collected": True,
        "execution_supported": False,
        "limits": ["11g에는 CON_ID 컬럼이 없다. 12c+의 0은 root(1)와 다르다.",
                   "blocking/final_blocking identity는 status=VALID·state=WAITING에서만 유효하다.",
                   "RAC 원격 블로커의 instance 번호는 보존하나 원격 세션 자체를 조회하지 않는다.",
                   "세션/블로커/락은 비원자적 표본이며 SID 재사용 가능: 실행 전 대상 재확인 필수."]}
    if not modern:
        _register_section(result, "unavailable_fields", {
            "status": STATUS_UNSUPPORTED, "rows": [], "truncated": False, "limit": limit,
            "description": "v$session 확장 컬럼 미제공",
            "fields": ["wait_time_micro", "final_blocking_session", "final_blocking_instance",
                       "final_blocking_session_status", "resource_consumer_group"],
            "reason": (f"v$session 확장 컬럼은 {MODERN_SESSION_MIN_MAJOR}g 이상에서만 제공된다. "
                       "미지원이며 값 0/NULL 로 바꾸지 않는다."),
            "detected_major_version": major,
            "requires": {"min_major_version": MODERN_SESSION_MIN_MAJOR}})
    _register_section(result, "blockers", _section(
        ctx, SQL_BLOCKERS, limit, "유효한 현재 대기(blocking_session_status=VALID, state=WAITING)의 블로커별 건수"))
    _register_section(result, "wait_class_distribution", _section(
        ctx, SQL_SESSION_WAIT_CLASSES, limit, "USER 세션의 wait_class × status 분포"))
    locks = _register_section(result, "lock_resources", (
        _section_with_legacy_fallback(
            ctx, SQL_LOCK_RESOURCES_MODERN, SQL_LOCK_RESOURCES_LEGACY, limit,
            "경합에 관여하는 V$LOCK 행(요청 중 또는 다른 세션을 막는 락)",
            "legacy_v_lock_columns")
        if cdb_aware else
        _section(ctx, SQL_LOCK_RESOURCES_LEGACY, limit,
                 "경합에 관여하는 V$LOCK 행(요청 중 또는 다른 세션을 막는 락)")))
    # 객체 대상 질의는 레거시로 폴백하지 않는다. 레거시 SQL 에는 컨테이너 경계(con_id)
    # 조건이 없어 12c+ 또는 버전 미확인 환경에서 다른 컨테이너의 동일 object_id 를 엉뚱한
    # 이름으로 바꿔치게 된다. 명시적으로 pre-12 로 확인된 경우에만 레거시를 쓴다.
    if cdb_aware:
        objects_section = _section(
            ctx, SQL_LOCK_OBJECT_TARGETS_MODERN, limit,
            "차단된 세션이 대기하는 행/객체 대상(현재 컨테이너 범위에서만 이름 해석)")
        if objects_section["status"] != STATUS_OK:
            objects_section["fallback_blocked"] = {
                "candidate": "legacy_v_session_object_columns",
                "reason": ("레거시 객체 질의에는 컨테이너 경계 조건이 없다. 버전이 "
                           f"{CDB_AWARE_MIN_MAJOR} 이상이거나 미확인이면 폴백하지 않고 원 "
                           "실패/부분 상태를 유지한다."),
                "detected_major_version": major,
                "requires": {"confirmed_major_version_below": CDB_AWARE_MIN_MAJOR}}
    else:
        objects_section = _section(
            ctx, SQL_LOCK_OBJECT_TARGETS_LEGACY, limit,
            "차단된 세션이 대기하는 행/객체 대상(pre-12 확인됨, 비 CDB 전제)")
    objects = _register_section(result, "lock_object_targets", objects_section)
    for section in (locks, objects):
        if section["status"] == STATUS_PERMISSION_DENIED:
            section["requires"] = {"privilege": "SELECT on V$LOCK / V$SESSION "
                                                "(ALL_OBJECTS 는 PUBLIC 기본 부여, "
                                                "DBA_OBJECTS 는 요구하지 않는다)"}
    result["details"]["lock_object_resolution_codes"] = LOCK_OBJECT_RESOLUTION_CODES
    result["details"]["lock_id_semantics"] = LOCK_ID_SEMANTICS
    # 설계상 범위 밖(정책 미확정)이라 섹션 상태로 승격하지 않고 명시만 한다.
    result["details"]["scope_exclusions"] = {
        "fields": ["masked_sql_body"],
        "already_collected_instead": ["sql_id", "prev_sql_id"],
        "reason": ("V$SQL 의 문장 본문은 마스킹 여부와 무관하게 이 모듈 계약상 수집·반환 "
                   "하지 않는다. 마스킹 규칙의 적정성은 개인정보/보안 "
                   "정책 결정 사항이므로 도구가 임의로 판단하지 않는다. 문장 식별은 "
                   "sql_id/prev_sql_id 로 이미 가능하다."),
        "requires": {"policy_decision": "마스킹 규칙과 본문 노출 승인(미확정)"}}
    result["details"]["time_semantics"] = {
        "logon_time": "DB 서버 시각(타임존 미확인) — UTC 로 변환하지 않음",
        "db_observed_at": server.get("db_observed_at"),
        "startup_time": server.get("startup_time"),
        "snapshot_atomicity": "세션/블로커/분포 섹션은 서로 다른 시점의 스냅샷이다(원자적 아님)"}
    result["notes"].append(
        "raw SQL 본문은 수집하지 않는다. sql_id/prev_sql_id 지문만 반환한다.")
    result["notes"].append("collector 자신의 세션(USERENV SID)은 제외한다.")
    result["notes"].append(
        "lock_object_targets 의 객체 이름은 세션이 **지금** TX 행 락을 기다리는 경우"
        "(state='WAITING' + 행 락 경합 event)에만 붙인다. blocking_session 이 있다는 "
        "사실만으로는 row_wait_obj# 가 현재 대상이라는 근거가 되지 않는다"
        "(stale_row_wait_not_current).")
    result["notes"].append(
        "lock_object_targets 는 레거시 컬럼 집합으로 폴백하지 않는다. 레거시 질의에는 "
        "컨테이너 경계 조건이 없어 12c+/버전 미확인에서 다른 컨테이너 객체로 오해석될 수 "
        "있다 — pre-12 로 확인된 경우에만 레거시를 쓴다.")
    result["notes"].append(
        "lock_resources 는 경합에 관여하는 락만 담는다(요청 중이거나 다른 세션을 막는 락). "
        "락 총량이 아니고, 빈 결과는 '지금 경합 중인 락이 없음' 이다. ID1/ID2 의 의미는 "
        "락 종류마다 다르므로 id1_meaning 을 보지 않고 객체로 해석하면 오해석이다"
        "(TX 락의 ID1 은 트랜잭션 인코딩이다).")
    _register_detail_plans(ctx, result, limit, server,
                           native_details.session_detail_plans(_major_version(server)),
                           "native_detail_contract")
    result["notes"].append(
        "열린 트랜잭션은 건수가 아니라 XID·시작시각·undo 사용량과 세션 식별자까지 돌려준다"
        "(transaction_sessions). undo 블록/레코드 수는 바이트가 아니다.")
    result["notes"].append(
        "세션 커서는 현재값과 누적값을 함께 돌려주고(session_cursor_usage) open_cursors 한도를 "
        "같은 수집의 selected_parameters 에서만 가져온다. 한도를 모르면 비율을 추정하지 않는다.")
    result["notes"].append(
        "selected_parameters 는 고정 허용목록의 수치/열거 파라미터만 담는다. 문자열형 값과 "
        "목록 밖 이름은 돌려주지 않는다(전체 파라미터 덤프가 아니다).")
    result["notes"].append(
        "lock_object_targets 의 객체명은 all_objects(현재 컨테이너, 계정 권한 범위) 로만"
        "해석했다. 세션 con_id 가 질의 컨테이너와 다르면 조인하지 않고 "
        "unresolved_other_container 로 남긴다 — CDB$ROOT 접속 시 다른 PDB 의 object_id 를 "
        "root 이름으로 바꾸면 전혀 다른 객체가 되기 때문이다. row_wait_obj# = -1 은 "
        "행 대기 아님 센티넬이며 0 이나 '없는 객체' 가 아니다.")
    _load_decisions(ctx, result, limit)


def _process_memory_collector(ctx, result: dict, limit: int, server: dict) -> None:
    major = _major_version(server)
    cdb_aware = major is None or major >= CDB_AWARE_MIN_MAJOR
    section = _register_section(result, "process_memory", _section(
        ctx, SQL_PROCESS_MEMORY_CDB if cdb_aware else SQL_PROCESS_MEMORY_LEGACY,
        limit, "선택형 V$PROCESS PGA bytes + 현재 V$SESSION 관계(top-N, local instance)"))
    section["observed_at"] = _now_iso()
    section["measurement_scope"] = "process_not_session_or_query"
    section["sum_across_session_rows_allowed"] = False
    section["snapshot_atomicity"] = "non_atomic_dynamic_views"
    section["process_identity_fields"] = ["target.instance_number", "target.startup_time",
                                          "process_id", "process_serial_no"]
    section["session_identity_fields"] = ["target.instance_number", "sid", "serial_no",
                                          "logon_time"] + (["session_con_id"] if cdb_aware else [])
    section["limitations"] = [
        "프로세스 PGA의 현재 사용/할당/해제가능 바이트와 생애 최대치다. OS RSS나 SQL별 사용량이 아니다.",
        "SHARED/POOLED 등 비전용 프로세스의 여러 세션 행에 같은 프로세스 바이트가 반복될 수 있다. 합산 금지.",
        "현재 sql_id는 메모리를 할당한 원인 SQL이라는 증거가 아니다. 과거 ORA-04030 발생 프로세스도 확정하지 않는다.",
        "행수 상한은 반환량 상한이며 동적 뷰 조인/정렬의 서버 작업량 상한이 아니다. 기존 call_timeout 적용.",
        "top-N 표본/권한 가시성/동시 변화로 전체 PGA나 누락 세션의 사용량을 추론하지 않는다.",
        "원격 RAC 및 background 프로세스는 제외. 실행 전 세션/프로세스 재식별 필요."]
    section["execution_supported"] = False
    section["requires"] = {"privilege": "Existing SELECT on V$PROCESS and V$SESSION; no grants performed",
                            "explicit_opt_in": "include_process_memory=true"}
    if section["status"] != STATUS_OK:
        section["fallback_blocked"] = "No reduced identity retry; retain source error, never replace by zero"
    for row in section["rows"]:
        row["dedicated_server_observed"] = row.get("server_mode") == "DEDICATED"
        row["query_memory_attribution_proven"] = False


def _storage_collector(ctx, result: dict, limit: int, server: dict) -> None:
    _primary(ctx, result, SQL_TABLESPACE_FILES, limit,
             "v$tablespace + v$datafile 기준 테이블스페이스별 할당 바이트")
    _register_section(result, "temp_space", _section(
        ctx, SQL_TEMP_SPACE, limit, "v$temp_space_header 기준 temp 사용/여유 바이트"))
    _register_section(result, "recovery_file_dest", _section(
        ctx, SQL_RECOVERY_AREA, limit, "v$recovery_file_dest(FRA) 한도/사용/회수가능"))
    _register_section(result, "undo", _section(
        ctx, SQL_UNDOSTAT, limit, "v$undostat 최근 구간(undo 블록/트랜잭션/공간오류)"))
    # 정적 범위 경계(설계상 조회하지 않음)이므로 섹션 상태로 승격하지 않는다.
    result["details"]["scope_exclusions"] = {
        "fields": ["autoextensible", "maxbytes", "free_space_by_tablespace"],
        "reason": ("자동확장 여부/최대크기/테이블스페이스 여유공간은 DBA_DATA_FILES, "
                   "DBA_FREE_SPACE 같은 DBA_ 뷰에만 있다. 이 도구는 V$ 기준선만 쓰므로 "
                   "값을 추정하지 않고 미수집으로 남긴다."),
        "requires": {"privilege": "SELECT on DBA_DATA_FILES, DBA_FREE_SPACE"}}
    result["notes"].append(
        "rows 는 '할당된' 데이터파일 크기 합계다. 사용/여유 공간이 아니므로 사용률로 해석하면 안 된다.")
    _register_detail_plans(ctx, result, limit, server,
                           native_details.storage_detail_plans(_major_version(server)),
                           "native_detail_contract")
    result["notes"].append(
        "redo_log_groups 는 그룹/스레드별 바이트·멤버수·아카이브 여부·상태다. 로그 전환 횟수나 "
        "redo 생성량 추세가 아니며 group_bytes 에 멤버 수를 곱하지 않는다.")
    result["notes"].append(
        "dataguard_stats 는 지연 값과 함께 TIME_COMPUTED/DATUM_TIME 을 돌려준다. primary 에서는 "
        "0행이며 이는 미지원이 아니다. DATUM_TIME 이 갱신되지 않는 상태는 2회 이상 표본이 있어야 "
        "말할 수 있으므로 1회 수집으로 단정하지 않는다.")
    _archiver_decision(ctx, result, limit)


# ─────────────────────────────────────────────────────────────────────────────
# 도구 (@tool) — 필수 인자 없음, 대상/SQL 재지정 불가
# ─────────────────────────────────────────────────────────────────────────────
@tool
def get_oracle_session_evidence(limit: int = DEFAULT_LIMIT,
                                include_process_memory: bool = False) -> dict:
    """
    Oracle 사건 시점의 세션 근거를 결속된 대상(로컬 인스턴스)에서 1회 수집합니다(읽기 전용).

    CloudWatch/Database Insights 집계로는 알 수 없는 세션 식별·관계 정보를 보완합니다:
    sid+serial#(세션 동일성), logon_time, username/osuser/machine/program/module(주체),
    status/state/event/wait_class, seconds_in_wait, last_call_et,
    blocking_session·blocking_instance·final_blocking_session·final_blocking_instance(차단 관계),
    12c+ session_con_id/query_con_id(0=전체CDB/비CDB, 1=root, n>=2=컨테이너),
    열린 트랜잭션 유무, sql_id/prev_sql_id(raw SQL 아님).

    Args:
        limit: 반환할 최대 세션 수 (기본 20, 상한 100). 대상/접속/SQL 은 변경할 수 없습니다.
        include_process_memory: 기본 false. true일 때만 PGA 프로세스·세션 관계를
            고정 읽기전용 SQL 1회로 추가 수집. SELECT 권한 필요, 자동 부여 없음.
            운영자 설정 AIOPS_ORACLE_PROCESS_MEMORY_ENABLED=true도 필요(기본 비활성).
            이 설정값은 정확히 "true" 만 활성으로 봅니다("TRUE"/"1"/" true" 는 거부).
            프로세스 바이트는 SQL/세션 사용량이 아니며 행 간 합산하면 안 됩니다.
            이 인자가 true이고 운영자 설정 AIOPS_ORACLE_WORKAREA_DETAIL_ENABLED=true가
            (같은 정확 비교 규칙으로)
            함께 성립할 때만 실행 중 작업영역의 연산자/메모리/temp 귀속
            (V$SQL_WORKAREA_ACTIVE)을 1회 더 수집합니다. 둘 중 하나라도 없으면
            질의하지 않으며, 이 선택 섹션의 실패는 다른 섹션 결과를 버리지 않습니다.

    Returns:
        dict: rows(세션 목록) + details(primary/blockers/wait_class_distribution/
              instance_identity), source_status(섹션별 수집 상태),
              status(OK/PARTIAL/TRUNCATED/...), scope="local_instance".
              AWR/ASH 는 조회하지 않습니다.
    """
    if not isinstance(include_process_memory, bool):
        result = _base_result("get_oracle_session_evidence", STATUS_INVALID_INPUT, _now_iso())
        result["reason"] = "include_process_memory must be a boolean"
        return _finalize(result)
    if include_process_memory and not _gate_enabled(PROCESS_MEMORY_ENV):
        result = _base_result("get_oracle_session_evidence", STATUS_BLOCKED, _now_iso())
        result["reason"] = "Process memory option requires trusted deployment opt-in"
        result["requires"] = {
            "operator_configuration": PROCESS_MEMORY_ENV + "=" + STRICT_GATE_TRUE,
            "value_match": "exact_string_equality_no_case_or_whitespace_normalization"}
        return _finalize(result)

    workarea_enabled = _gate_enabled(WORKAREA_DETAIL_ENV)

    def collector(ctx, result, effective_limit, server):
        _session_collector(ctx, result, effective_limit, server)
        if include_process_memory:
            _process_memory_collector(ctx, result, effective_limit, server)
            if workarea_enabled:
                _workarea_detail_collector(ctx, result, effective_limit, server)

    return _collect("get_oracle_session_evidence", limit, collector)


@tool
def get_oracle_storage_evidence(limit: int = DEFAULT_LIMIT) -> dict:
    """
    Oracle 스토리지 근거(테이블스페이스 할당/temp/FRA/undo)를 1회 수집합니다(읽기 전용).

    rows 는 v$tablespace+v$datafile 기준 테이블스페이스별 할당 바이트이며,
    details 에 temp 사용/여유(v$temp_space_header), FRA 한도·사용(v$recovery_file_dest),
    최근 undo 통계(v$undostat)를 담습니다. DBA_ 뷰가 필요한 자동확장/여유공간은
    추정하지 않고 details.scope_exclusions 로 명시합니다(설계상 범위 밖이므로
    status 를 PARTIAL 로 승격하지 않습니다).

    Args:
        limit: 섹션별 반환 최대 행 수 (기본 20, 상한 100).

    Returns:
        dict: rows(테이블스페이스 할당) + details(temp_space/recovery_file_dest/undo/
              scope_exclusions) + source_status(섹션별 수집 상태).
    """
    return _collect("get_oracle_storage_evidence", limit, _storage_collector)
