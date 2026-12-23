"""
SQL Server Native Read-Only Evidence Tools (on-demand, bounded)

왜 필요한가:
  tools/sqlserver_diagnostic_tools.py 는 CloudWatch/Database Insights 전용이고(Tier 1),
  SQL Server 의 DB Native 경로는 custom-metrics 쪽 SQL 스크립트(주기 수집)만 존재했다.
  그 결과 "지금 누가 누구를 블로킹하는가 / 어떤 wait 가 쌓였는가 / tempdb 를 누가 쓰는가"
  처럼 사건 시점의 관계·대상 정보를 에이전트가 호출할 수 있는 도구가 없었다.
  AAS/wait 집계(CW·PI)는 "무엇이 느린지"는 알려주지만 세션 간 관계를 알려주지 않는다.
  이 모듈은 그 공백만 메우는 온디맨드 근거 수집 도구이며 주기 수집기를 대체하지 않는다.

경계(설계상 고정):
  - 접속 대상은 action_guard 에 결속된 사건 대상뿐이다. 도구 인자로 host/DSN/SQL/대상 변경
    불가. credential 은 resolve_credential("sqlserver","readonly") 만, fallback 없음.
    Secret 의 host 는 verify_connected_host 로 대상 엔드포인트 화이트리스트와 대조한다.
  - 실행 SQL 은 이 파일에 고정된 카탈로그/DMV SELECT 뿐이다. 사용자·모델 입력 SQL 없음.
  - 쓰기/DDL/KILL/설정변경 없음. 읽기 전용 DB 계정이 전제조건이며, 이 모듈은
    ApplicationIntent=ReadOnly 같은 접속 옵션을 "읽기 전용 강제"로 주장하지 않는다
    (ApplicationIntent 는 AG 라우팅 힌트일 뿐 권한 경계가 아니다).
  - TLS 는 fail-closed: Encrypt=yes + 서버 인증서 검증 필수. 검증 비활성 요청이 환경에
    들어오면 접속하지 않고 BLOCKED 로 끝난다.
  - 드라이버(pyodbc) 미설치는 조용한 빈 결과가 아니라 UNSUPPORTED 로 명시한다.
  - 비용 보호: 로그인/쿼리 타임아웃, 행수 상한(limit+1 로 잘림 탐지), 결과 바이트 상한,
    동시 실행 1건, 도구별 쿨다운.
  - 값이 확인되지 않은 필드는 0 이 아니라 None 으로 남긴다. raw SQL 본문은 반환하지 않고
    query_hash / query_plan_hash 지문만 반환한다.

출력 계약(어댑터 정규화 대상):
  {"status", "tool", "engine", "source", "rows": [...], "details": {...},
   "source_status": {섹션→상태}, "returned_rows", "truncated", "size_truncated",
   "encoded_bytes", "limit", "observed_at", "collection_started_at",
   "collection_completed_at", "target", "notes", ...}
  status: OK / PARTIAL / TRUNCATED / BLOCKED / UNSUPPORTED / PERMISSION_DENIED /
          ERROR / BUSY / COOLDOWN / INVALID_INPUT.
  rows 는 항상 list 이며 전체 건수를 추정해 넣지 않는다.
  섹션(주 rows 포함) 단위 상태는 source_status 에 모두 남고, 하나라도 OK 가 아니면
  최종 status 는 PARTIAL(주 rows 실패 시 그 상태)로 승격된다. 상한으로만 잘린 경우는
  TRUNCATED 다. 정상 빈 결과는 섹션의 empty/empty_meaning 으로 구분한다.
  오류는 {"type","code","message_included": false} 형태로만 공개하며 드라이버 예외
  메시지(실행 SQL·접속 정보 포함 가능)는 결과에 넣지 않는다.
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

ENGINE = "sqlserver"
SOURCE = "sqlserver_native_dmv"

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

# ODBC 드라이버는 고정 허용 목록만 사용한다(연결 문자열에 임의 값이 들어가지 못하게).
ODBC_DRIVER_ALLOWLIST = ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server")
DEFAULT_ODBC_DRIVER = ODBC_DRIVER_ALLOWLIST[0]

_TRUE_TOKENS = ("1", "true", "yes", "on")

# 결속된 대상의 engine 값이 비어 있지 않다면 이 집합 안에 있어야 접속한다.
ENGINE_TOKENS = ("sqlserver", "mssql", "sqlserver-se", "sqlserver-ee", "sqlserver-ex",
                 "sqlserver-web", "rds-sqlserver", "microsoft sql server")

# dm_os_wait_stats 에서 유휴/백그라운드 대기는 상위 정렬을 지배하므로 고정 제외한다.
BENIGN_WAIT_TYPES = (
    "SLEEP_TASK", "BROKER_TASK_STOP", "BROKER_TO_FLUSH", "BROKER_EVENTHANDLER",
    "CHECKPOINT_QUEUE", "CLR_AUTO_EVENT", "CLR_MANUAL_EVENT", "CLR_SEMAPHORE",
    "DBMIRROR_DBM_EVENT", "DBMIRROR_EVENTS_QUEUE", "DBMIRRORING_CMD",
    "DIRTY_PAGE_POLL", "DISPATCHER_QUEUE_SEMAPHORE", "FT_IFTS_SCHEDULER_IDLE_WAIT",
    "HADR_CLUSAPI_CALL", "HADR_FILESTREAM_IOMGR_IOCOMPLETION", "HADR_LOGCAPTURE_WAIT",
    "HADR_TIMER_TASK", "HADR_WORK_QUEUE", "LAZYWRITER_SLEEP", "LOGMGR_QUEUE",
    "ONDEMAND_TASK_QUEUE", "PWAIT_ALL_COMPONENTS_INITIALIZED", "QDS_ASYNC_QUEUE",
    "QDS_SHUTDOWN_QUEUE", "REQUEST_FOR_DEADLOCK_SEARCH", "SLEEP_BPOOL_FLUSH",
    "SLEEP_DBSTARTUP", "SLEEP_SYSTEMTASK", "SP_SERVER_DIAGNOSTICS_SLEEP",
    "SQLTRACE_INCREMENTAL_FLUSH_SLEEP", "WAITFOR", "XE_DISPATCHER_WAIT",
    "XE_TIMER_EVENT",
)
_BENIGN_PREDICATE = ", ".join("'%s'" % w for w in BENIGN_WAIT_TYPES)

SESSION_WAIT_STATS_MIN_MAJOR = 13  # sys.dm_exec_session_wait_stats = SQL Server 2016+

# ─────────────────────────────────────────────────────────────────────────────
# 고정 SQL (파라미터는 행수 상한뿐)
#   집계는 BIGINT 로 캐스팅한다 — 페이지 수/대기 ms 합산은 INT 범위를 넘길 수 있고
#   SQL Server 는 그 경우 오류(8115)를 내므로 수집이 통째로 실패한다.
# ─────────────────────────────────────────────────────────────────────────────
SQL_SERVER_IDENTITY = """
SELECT CAST(SERVERPROPERTY('ServerName') AS NVARCHAR(256))      AS server_name,
       CAST(SERVERPROPERTY('ProductVersion') AS NVARCHAR(64))   AS product_version,
       CAST(SERVERPROPERTY('ProductLevel') AS NVARCHAR(64))     AS product_level,
       CAST(SERVERPROPERTY('EngineEdition') AS INT)             AS engine_edition,
       CAST(SERVERPROPERTY('IsHadrEnabled') AS INT)             AS is_hadr_enabled,
       si.sqlserver_start_time                                  AS sqlserver_start_time,
       SYSUTCDATETIME()                                         AS server_utc_now,
       @@SPID                                                   AS collector_spid
  FROM sys.dm_os_sys_info AS si
""".strip()

SQL_SESSIONS = """
SELECT TOP (?)
       s.session_id, s.login_time, s.login_name, s.host_name, s.program_name,
       s.status AS session_status, s.open_transaction_count, s.is_user_process,
       s.last_request_start_time, s.last_request_end_time, s.cpu_time AS session_cpu_ms,
       s.memory_usage AS session_memory_pages,
       -- GAP-FIX 20261025: last_request_end_time 만 돌려주면 소비자가 유휴 시간을 직접
       --   계산해야 하고, sys_info 의 server_utc_now(UTC) 와 세션 시각(서버 로컬)을 섞어
       --   시차만큼 틀린다. 같은 스냅샷 안에서 로컬 기준으로 계산해 돌려준다.
       --   활성 요청이 있거나 last_request_end_time 이 없으면 -1 센티넬(0 아님).
       COALESCE(CASE WHEN r.session_id IS NULL AND s.last_request_end_time IS NOT NULL
                     THEN DATEDIFF(SECOND, s.last_request_end_time, GETDATE()) END, -1)
                                                  AS idle_seconds,
       CASE WHEN r.session_id IS NULL AND s.open_transaction_count > 0
            THEN 1 ELSE 0 END                     AS is_idle_with_open_tran,
       r.request_id, r.start_time AS request_start_time, r.status AS request_status,
       r.command, r.wait_type, r.last_wait_type, r.wait_time AS wait_time_ms,
       r.wait_resource, r.blocking_session_id, r.cpu_time AS request_cpu_ms,
       r.total_elapsed_time AS request_elapsed_ms, r.logical_reads, r.reads, r.writes,
       r.open_transaction_count AS request_open_transaction_count,
       r.transaction_isolation_level,
       CONVERT(VARCHAR(34), r.query_hash, 1)      AS query_hash,
       CONVERT(VARCHAR(34), r.query_plan_hash, 1) AS query_plan_hash,
       st.transaction_id, st.is_user_transaction
  FROM sys.dm_exec_sessions AS s
  LEFT JOIN sys.dm_exec_requests AS r ON r.session_id = s.session_id
  LEFT JOIN sys.dm_tran_session_transactions AS st ON st.session_id = s.session_id
 WHERE s.session_id <> @@SPID
 ORDER BY CASE WHEN r.session_id IS NULL THEN 1 ELSE 0 END,
          r.total_elapsed_time DESC, s.session_id
""".strip()

# blocking_session_id 음수는 세션 ID 가 아니라 특수 소유자 코드다(-2 고아 분산 트랜잭션,
#   -3 지연 복구 트랜잭션, -4 latch 소유자 미해결, -5 미해결 소유자). 세션으로 오판하지
#   않도록 is_special_owner_code 를 함께 돌려준다.
SQL_BLOCKERS = """
SELECT TOP (?)
       r.blocking_session_id      AS blocker_session_id,
       CASE WHEN r.blocking_session_id < 0 THEN 1 ELSE 0 END AS is_special_owner_code,
       COUNT_BIG(*)               AS blocked_requests,
       MAX(CAST(r.wait_time AS BIGINT)) AS max_wait_time_ms,
       MIN(r.wait_type)           AS sample_wait_type
  FROM sys.dm_exec_requests AS r
 WHERE r.blocking_session_id <> 0
 GROUP BY r.blocking_session_id
 ORDER BY COUNT_BIG(*) DESC, MAX(CAST(r.wait_time AS BIGINT)) DESC
""".strip()

BLOCKING_OWNER_CODES = {
    "-2": "고아 분산 트랜잭션(orphaned distributed transaction)",
    "-3": "지연 복구 트랜잭션(deferred recovery transaction)",
    "-4": "latch 소유자 세션을 확인할 수 없음",
    "-5": "소유자 세션을 확인할 수 없음",
}

# GAP-FIX 20261025 (후속 native 필드 보완): 기존 세션 근거는 blocking_session_id 까지만
#   돌려줘 "누가 누구를 막는가" 는 알 수 있어도 **무엇을 두고** 막혔는지(대상 객체/자원)를
#   알 수 없었다. 그 결과 lock 케이스에서 조치 대상 테이블을 사람이 다시 찾아야 했다.
#   아래 섹션은 **대기 중인 락 요청만**(request_status <> 'GRANT') 돌려주고 승인된 락은
#   결과에서 제외한다. waiter → blocker 관계와 락 자원 식별자를 함께 담는다.
#   [부하] 대기 중 락은 보통 소수여서 **반환 행수**가 작다. 다만 필터는 반환 제외이지
#     엔진이 락 구조를 훑지 않는다는 뜻이 아니다(아래 [비용] 항목과 같은 입장).
#     self-join 은 하지 않는다. dm_os_waiting_tasks 조인은 공식 조인 키
#     (dm_os_waiting_tasks.resource_address = dm_tran_locks.lock_owner_address) 를 쓴다.
#   [DB 식별] resource_database_id 는 **락 자원이 속한 DB** 다. 접속 DB(master)와 다를 수
#     있으므로 이름 해석도 그 DB id 로만 한다(OBJECT_NAME(object_id, database_id)).
#     접속 DB 기준으로 해석하면 다른 DB 의 동일 object_id 를 엉뚱한 이름으로 바꿔치게 된다.
#   [오해석 금지] KEY/PAGE/RID/HOBT/ALLOCATION_UNIT/EXTENT 의
#     resource_associated_entity_id 는 object_id 가 아니라 hobt_id/partition_id/AU id 이고,
#     이를 객체로 바꾸려면 **그 DB 안의** sys.partitions 를 읽어야 한다.
# GAP-FIX 20261025-3 (N1 락 자원 리졸버, 승인 범위): 위 공백 때문에 lock 케이스에서 행/페이지/
#   키 수준 대기는 조치 대상 객체를 사람이 다시 찾아야 했다. 이번에 **접속 DB 자원에 한해서만**
#   리졸브한다.
#   [리졸브 조건] resource_database_id = DB_ID() 일 때만, 그리고 KEY/PAGE/RID/HOBT(hobt_id) 와
#     ALLOCATION_UNIT(allocation_unit_id) 만 해석한다. 접속 DB 밖은
#     unresolved_other_database_catalog 로 남기고 접속 DB 카탈로그에 대입하지 않는다
#     (같은 id 가 다른 DB 에서 다른 객체를 가리키므로 오귀속된다).
#   [EXTENT 제외] 공식 Resource details 표에서 EXTENT 의 associated_entity_id 는
#     'Not applicable' 이다. 값이 있어도 카탈로그 키가 아니므로 리졸브 대상에서 원천 제외하고
#     not_resolvable_extent_id_not_applicable 로만 표기한다(오귀속 금지).
#   [PAGE/RID 한계] 공식 문서상 PAGE/RID 의 HoBt ID 는 '항상 제공되지는 않는다'(호출자 제공).
#     id 가 없거나 0 이면 unresolved_hobt_id_not_supplied — 해석 실패가 아니라 미제공이다.
#   [노출 필드] 안전한 식별 정보만 돌려준다: 컨테이너 종류(hobt/allocation_unit),
#     allocation unit type_desc, index_id, partition_number, 객체 schema/name/type_desc,
#     is_ms_shipped. 모두 실제 카탈로그 컬럼이며 파생 점수·추정값은 만들지 않는다.
#   [unknown 유지] 매칭 행이 없거나 메타데이터 가시성/권한으로 이름이 보이지 않거나 조회가
#     실패하면 resolved_* 는 NULL 로 남기고 unresolved_catalog_lookup_unavailable 로 표기한다
#     (0/빈문자 치환 금지, 이름 추정 금지).
#   [권한/부하] sys.partitions / sys.allocation_units / sys.objects 는 public 역할이라 신규 권한이
#     없다. 대기 중 락 행수만큼(보통 소수) id 동등 조건 조회이며 전역 스캔·통계 갱신은 없다.
#   [공식 근거 2026-10-25]
#     https://learn.microsoft.com/sql/relational-databases/system-dynamic-management-views/sys-dm-tran-locks-transact-sql
#     https://learn.microsoft.com/sql/relational-databases/system-catalog-views/sys-partitions-transact-sql
#     https://learn.microsoft.com/sql/relational-databases/system-catalog-views/sys-allocation-units-transact-sql
#   [식별자 표기] associated_entity_id / waiter_transaction_id 는 **문자열**로 돌려준다.
#     hobt_id 는 2^53 을 넘는 값이 정상이고(예: 72057594043039744) 이 모듈의 JSON 안전
#     정수 범위를 넘으면 값이 None(미확인)으로 떨어져 식별자가 사라진다. 식별자는 연산
#     대상이 아니므로 자리수 손실 없이 문자열로 보존한다(측정값은 그대로 수치다).
#   [권한] 추가 권한을 요구하지 않는다. dm_tran_locks 는 기존 세션 증거와 같은 서버
#     수준 DMV 권한 범위이고, OBJECT_NAME 은 권한이 없으면 NULL 을 돌려주므로 그때는
#     unresolved_object_not_visible 로 구분해 남긴다(0/이름 추정 아님).
#   [권한 표기 한계] 이 모듈은 기존 정책대로 VIEW SERVER STATE 를 표기한다. SQL Server
#     2022+ 에서는 세분화된 VIEW SERVER PERFORMANCE STATE 가 적용되는 구성이 있어 표기와
#     실제 적용 권한이 다를 수 있다. 버전별 판별은 하지 않고 한계만 남기며, 권한을 추가로
#     요구하지 않는다(부족하면 PERMISSION_DENIED 로 드러낸다).
#   [비용] TOP/WHERE 는 반환 행수만 상한한다. 락 구조 내부 읽기 비용까지 상한된다는
#     주장은 하지 않는다.
SQL_LOCK_WAIT_TARGETS = """
SELECT TOP (?)
       l.request_session_id                     AS waiter_session_id,
       wt.blocking_session_id                   AS blocker_session_id,
       CASE WHEN wt.blocking_session_id < 0 THEN 1 ELSE 0 END AS is_special_owner_code,
       l.request_owner_type,
       CASE WHEN l.request_owner_type = 'TRANSACTION'
            THEN CAST(l.request_owner_id AS VARCHAR(32)) END
                                                AS waiter_transaction_id,
       l.resource_type, l.resource_subtype,
       l.resource_database_id                   AS resource_database_id,
       DB_NAME(l.resource_database_id)          AS resource_database_name,
       CASE WHEN l.resource_database_id = DB_ID() THEN 1 ELSE 0 END
                                                AS is_connected_database,
       CAST(l.resource_associated_entity_id AS VARCHAR(32))
                                                AS associated_entity_id,
       l.request_mode, l.request_status,
       CAST(wt.wait_duration_ms AS BIGINT)      AS wait_duration_ms,
       wt.wait_type,
       onm.object_schema_name, onm.object_name,
       lr.container_kind                        AS resolved_container_kind,
       lr.allocation_unit_type_desc             AS resolved_allocation_unit_type_desc,
       lr.index_id                              AS resolved_index_id,
       lr.partition_number                      AS resolved_partition_number,
       ro.schema_name                            AS resolved_object_schema_name,
       ro.object_name                            AS resolved_object_name,
       ro.type_desc                              AS resolved_object_type_desc,
       ro.is_ms_shipped                          AS resolved_object_is_ms_shipped,
       CASE WHEN l.resource_type = 'OBJECT' AND onm.object_name IS NOT NULL
                 THEN 'resolved_object_id'
            WHEN l.resource_type = 'OBJECT' THEN 'unresolved_object_not_visible'
            WHEN l.resource_type = 'EXTENT' THEN 'not_resolvable_extent_id_not_applicable'
            WHEN l.resource_type IN ('KEY', 'PAGE', 'RID', 'HOBT', 'ALLOCATION_UNIT')
                 AND l.resource_database_id <> DB_ID()
                 THEN 'unresolved_other_database_catalog'
            WHEN l.resource_type IN ('PAGE', 'RID')
                 AND (l.resource_associated_entity_id IS NULL
                      OR l.resource_associated_entity_id = 0)
                 THEN 'unresolved_hobt_id_not_supplied'
            WHEN l.resource_type IN ('KEY', 'PAGE', 'RID', 'HOBT', 'ALLOCATION_UNIT')
                 AND ro.object_name IS NOT NULL
                 THEN 'resolved_via_current_database_catalog'
            WHEN l.resource_type IN ('KEY', 'PAGE', 'RID', 'HOBT', 'ALLOCATION_UNIT')
                 THEN 'unresolved_catalog_lookup_unavailable'
            WHEN l.resource_type IN ('OIB', 'XACT')
                 THEN 'unresolved_out_of_approved_scope'
            ELSE 'not_object_scoped' END        AS object_resolution
  FROM sys.dm_tran_locks AS l
  LEFT JOIN sys.dm_os_waiting_tasks AS wt
         ON wt.resource_address = l.lock_owner_address
  CROSS APPLY (SELECT CASE WHEN l.resource_type = 'OBJECT'
                             AND l.resource_database_id > 0
                             AND l.resource_associated_entity_id > 0
                           THEN OBJECT_NAME(l.resource_associated_entity_id,
                                            l.resource_database_id) END AS object_name,
                      CASE WHEN l.resource_type = 'OBJECT'
                             AND l.resource_database_id > 0
                             AND l.resource_associated_entity_id > 0
                           THEN OBJECT_SCHEMA_NAME(l.resource_associated_entity_id,
                                                   l.resource_database_id)
                           END AS object_schema_name) AS onm
  OUTER APPLY (SELECT TOP (1) u.container_kind, u.allocation_unit_type_desc,
                      u.object_id, u.index_id, u.partition_number
                 FROM (SELECT 'hobt' AS container_kind,
                              CAST(NULL AS NVARCHAR(60)) AS allocation_unit_type_desc,
                              p.object_id, p.index_id, p.partition_number
                         FROM sys.partitions AS p
                        WHERE l.resource_type IN ('KEY', 'PAGE', 'RID', 'HOBT')
                          AND l.resource_database_id = DB_ID()
                          AND l.resource_associated_entity_id > 0
                          AND p.hobt_id = l.resource_associated_entity_id
                       UNION ALL
                       SELECT 'allocation_unit', au.type_desc,
                              p2.object_id, p2.index_id, p2.partition_number
                         FROM sys.allocation_units AS au
                         JOIN sys.partitions AS p2
                           ON (au.type IN (1, 3) AND au.container_id = p2.hobt_id)
                           OR (au.type = 2 AND au.container_id = p2.partition_id)
                        WHERE l.resource_type = 'ALLOCATION_UNIT'
                          AND l.resource_database_id = DB_ID()
                          AND l.resource_associated_entity_id > 0
                          AND au.allocation_unit_id
                              = l.resource_associated_entity_id) AS u) AS lr
  OUTER APPLY (SELECT TOP (1) o.name AS object_name, SCHEMA_NAME(o.schema_id) AS schema_name,
                      o.type_desc, CAST(o.is_ms_shipped AS INT) AS is_ms_shipped,
                      o.object_id
                 FROM sys.objects AS o
                WHERE lr.object_id IS NOT NULL
                  AND o.object_id = lr.object_id) AS ro
 WHERE l.request_status <> 'GRANT'
   AND l.request_session_id <> @@SPID
 ORDER BY CAST(wt.wait_duration_ms AS BIGINT) DESC, l.request_session_id
""".strip()

LOCK_OBJECT_RESOLUTION_CODES = {
    "resolved_object_id": "resource_associated_entity_id 가 object_id 이고 그 DB 에서 이름이 "
                          "확인됐다(OBJECT_NAME(object_id, resource_database_id)).",
    "unresolved_object_not_visible": "OBJECT 락이지만 이름이 NULL 이다 — 조회 계정 권한 부족 "
                                     "또는 객체 삭제. 이 경우에도 "
                                     "associated_entity_id 는 object_id 가 맞다(이름만 "
                                     "확인되지 않았다). 이름을 추정하지 않는다.",
    "resolved_via_current_database_catalog": "KEY/PAGE/RID/HOBT 의 hobt_id 또는 "
                                             "ALLOCATION_UNIT 의 allocation_unit_id 를 "
                                             "**접속 DB(resource_database_id = DB_ID())** 의 "
                                             "sys.partitions / sys.allocation_units 로 "
                                             "해석해 컨테이너(index_id/partition_number)와 "
                                             "객체(schema/name/type_desc)를 확인했다. "
                                             "associated_entity_id 자체는 여전히 object_id 가 "
                                             "아니다 — resolved_* 필드만 객체 식별자다.",
    "unresolved_other_database_catalog": "락 자원이 접속 DB 가 아닌 DB 에 있다"
                                         "(resource_database_id <> DB_ID()). 그 DB 안의 "
                                         "sys.partitions 가 필요하지만 이 도구는 접속 DB 밖의 "
                                         "DB 범위 카탈로그를 읽지 않는다. 접속 DB 의 "
                                         "sys.partitions 로 대입하면 동일 id 가 다른 객체를 "
                                         "가리켜 오귀속된다 — 추정하지 않는다.",
    "unresolved_hobt_id_not_supplied": "PAGE/RID 는 공식 문서상 HoBt ID 가 "
                                       "'항상 제공되지는 않는다'(호출자가 줄 때만 채워진다). "
                                       "id 가 없거나 0 이면 미제공이며 해석 실패가 아니다. "
                                       "이 경우 resource_description(파일:페이지)만 남고 "
                                       "객체는 특정되지 않는다 — 추정하지 않는다.",
    "unresolved_catalog_lookup_unavailable": "접속 DB 안에서 조회했지만 매칭 행이나 객체 "
                                             "이름을 얻지 못했다 — 메타데이터 가시성/권한 부족, "
                                             "객체 삭제, deferred drop(container_id=0), "
                                             "컬럼스토어 delta store 처럼 sys.partitions.hobt_id "
                                             "가 아닌 컨테이너가 모두 여기로 떨어진다. "
                                             "unknown 으로 남기며 이름을 추정하지 않는다.",
    "not_resolvable_extent_id_not_applicable": "EXTENT 는 공식 문서상 "
                                               "resource_associated_entity_id 가 "
                                               "'Not applicable' 이다. 값이 들어 있어도 "
                                               "hobt_id/partition_id/AU id 가 아니므로 "
                                               "카탈로그에 대입하면 무관한 객체로 오귀속된다. "
                                               "이 도구는 EXTENT 를 리졸브 대상에서 원천 제외한다.",
    "unresolved_out_of_approved_scope": "OIB(온라인 인덱스 재빌드)와 XACT(최적화된 잠금)는 "
                                        "공식 문서상 HoBt ID 가 들어올 수 있으나 이번 승인 "
                                        "범위가 아니라 해석하지 않는다. "
                                        "'객체 단위 자원이 아님'(not_object_scoped)과 구분되는 "
                                        "미해석 상태다.",
    "not_object_scoped": "DATABASE/FILE/METADATA/APPLICATION 등 객체 단위 자원이 아니다.",
    "_retired_code_unresolved_db_scoped_catalog": "이전 버전이 쓰던 단일 코드. 이제 "
                                                  "unresolved_other_database_catalog / "
                                                  "unresolved_hobt_id_not_supplied / "
                                                  "unresolved_catalog_lookup_unavailable / "
                                                  "not_resolvable_extent_id_not_applicable 로 "
                                                  "세분화돼 더 이상 발생하지 않는다.",
    "_resolved_fields": "resolved_container_kind(hobt|allocation_unit), "
                        "resolved_allocation_unit_type_desc(IN_ROW_DATA/LOB_DATA/"
                        "ROW_OVERFLOW_DATA), resolved_index_id, resolved_partition_number, "
                        "resolved_object_schema_name, resolved_object_name, "
                        "resolved_object_type_desc, resolved_object_is_ms_shipped. "
                        "object_resolution='resolved_via_current_database_catalog' 가 아니면 "
                        "이 필드들은 전부 NULL(미확인)이며 0/빈문자로 치환하지 않는다.",
    "_id_semantics_official": "공식 sys.dm_tran_locks Resource details 표(2026-10-25 확인): "
                              "OBJECT=object_id, KEY/HOBT=HoBt ID, PAGE/RID=HoBt ID(항상 "
                              "제공되지는 않음), ALLOCATION_UNIT=allocation_unit_id, "
                              "EXTENT/DATABASE/FILE/APPLICATION/METADATA=Not applicable, "
                              "OIB=HoBt ID, XACT=0 또는 하위 HoBt ID. "
                              "sys.allocation_units.container_id 는 type 1·3 = "
                              "sys.partitions.hobt_id, type 2 = sys.partitions.partition_id "
                              "(컬럼스토어의 type 1·3 은 delta_store_hobt_id).",
    "_permission_note": "sys.partitions / sys.allocation_units / sys.objects 는 public 역할 "
                        "이며 메타데이터 가시성 구성이 적용된다 → 신규 권한을 요구하지 않고, "
                        "보이지 않으면 unresolved_catalog_lookup_unavailable 로 남는다.",
    "_id_semantics_by_resource_type": "associated_entity_id 의 의미는 resource_type 으로 "
                                      "갈린다. OBJECT 면 resolution 과 무관하게 object_id "
                                      "이고, KEY/PAGE/RID/HOBT/ALLOCATION_UNIT/EXTENT 면 "
                                      "object_id 가 아니다. resolution 값만으로 "
                                      "'object_id 아님' 을 판단하면 틀린다.",
    "_id_format": "associated_entity_id / waiter_transaction_id 는 자리수 손실을 막기 위해 "
                  "문자열이다(hobt_id 는 2^53 을 넘을 수 있다). 수치 비교 대상이 아니다.",
}

SQL_CUMULATIVE_WAITS = """
SELECT TOP (?)
       ws.wait_type,
       CAST(ws.waiting_tasks_count AS BIGINT) AS waiting_tasks_count,
       CAST(ws.wait_time_ms AS BIGINT)        AS wait_time_ms,
       CAST(ws.max_wait_time_ms AS BIGINT)    AS max_wait_time_ms,
       CAST(ws.signal_wait_time_ms AS BIGINT) AS signal_wait_time_ms,
       (CAST(ws.wait_time_ms AS BIGINT) - CAST(ws.signal_wait_time_ms AS BIGINT))
                                              AS resource_wait_time_ms
  FROM sys.dm_os_wait_stats AS ws
 WHERE ws.wait_time_ms > 0
   AND ws.wait_type NOT IN (%s)
 ORDER BY CAST(ws.wait_time_ms AS BIGINT) DESC
""".strip() % _BENIGN_PREDICATE

# GAP-FIX 20261025 (2회차 교정, 공식 근거 재확인):
#   기존엔 wait_type 별 집계만 돌려줘 PAGELATCH 경합이 할당 비트맵
#   (PFS/GAM/SGAM)인지 데이터 페이지인지 구분할 수 없어 조치 방향을
#   고를 수 없었다. 아래 기준은 공식 근거만 사용한다.
#   [공식] resource_description 은 Latch resource owner 형식
#     '<db-id>:<file-id>:<page-in-file>' (sys.dm_os_waiting_tasks). dm_exec_requests
#     의 wait_resource 는 다른 표현이므로 여기에 섞지 않는다.
#   [공식] PFS 페이지는 page 1, 8088, 16176 ... 이고 "8088 로 나눠지면 PFS"
#     이다. 이전 구현의 (page-1) % 8088 = 0 은 오류여서 제거했다.
#   [보류] GAM/SGAM 은 공식으로 첫 쌍이 page 2 / 3 이라는 사실만 확정이고
#     반복 간격은 "약 64,000 extent / 약 4 GiB" 로만 서술된다. 정확한
#     페이지 번호식이 공식 문서에 없으므로 2/3 이후 반복 지점은 추정식을
#     만들지 않고 other_page_tasks(유형 미확인)로 남긴다.
#   [db 구분] 모든 DB 를 합산한 버킷은 user DB 경합을 tempdb 조치로
#     오인하게 만든다. 그래서 tempdb_*(db_id=2) 와 otherdb_* 를 분리한다.
#   [형식 엄격 검사] 콜론 정확히 2개, '.' 미포함, 3파트 모두 정수,
#     db_id>=1, file_id>=1, page_id>=0 을 모두 충족할 때만 분류한다. 4파트/
#     여분 필드/음수/빈 파트/문자열은 malformed_page_resource_tasks 로 센다
#     (추정 분류 금지, fail-closed). 원본 문자열·세션 식별자는 노출하지 않고
#     추가 DMV 읽기도 0건이다.
SQL_CURRENT_WAITS = """
SELECT TOP (?)
       wt.wait_type,
       COUNT_BIG(*) AS waiting_tasks,
       SUM(CAST(wt.wait_duration_ms AS BIGINT)) AS total_wait_duration_ms,
       MAX(CAST(wt.wait_duration_ms AS BIGINT)) AS max_wait_duration_ms,
       SUM(CASE WHEN wt.blocking_session_id IS NOT NULL THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS blocked_tasks,
       SUM(CASE WHEN pg.scope = 'tempdb' THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS tempdb_page_latch_tasks,
       SUM(CASE WHEN pg.scope = 'otherdb' THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS otherdb_page_latch_tasks,
       SUM(CASE WHEN pg.scope = 'tempdb' AND pg.page_kind = 'pfs' THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS tempdb_pfs_page_tasks,
       SUM(CASE WHEN pg.scope = 'tempdb' AND pg.page_kind = 'gam_first' THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS tempdb_gam_first_page_tasks,
       SUM(CASE WHEN pg.scope = 'tempdb' AND pg.page_kind = 'sgam_first' THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS tempdb_sgam_first_page_tasks,
       SUM(CASE WHEN pg.scope = 'tempdb' AND pg.page_kind = 'other' THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS tempdb_other_page_tasks,
       SUM(CASE WHEN pg.scope = 'otherdb' AND pg.page_kind = 'pfs' THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS otherdb_pfs_page_tasks,
       SUM(CASE WHEN pg.scope = 'malformed' THEN CAST(1 AS BIGINT)
                ELSE CAST(0 AS BIGINT) END) AS malformed_page_resource_tasks,
       COUNT(DISTINCT CASE WHEN pg.scope = 'tempdb' THEN pg.file_id END)
                                              AS tempdb_distinct_page_file_count
  FROM sys.dm_os_waiting_tasks AS wt
 CROSS APPLY (SELECT CASE WHEN wt.wait_type LIKE 'PAGELATCH%'
                           AND wt.resource_description IS NOT NULL
                           AND CHARINDEX('.', wt.resource_description) = 0
                           AND LEN(wt.resource_description)
                               - LEN(REPLACE(wt.resource_description, ':', '')) = 2
                          THEN REPLACE(wt.resource_description, ':', '.') END AS dotted) AS rd
 CROSS APPLY (SELECT TRY_CONVERT(INT,    PARSENAME(rd.dotted, 3)) AS db_id,
                     TRY_CONVERT(INT,    PARSENAME(rd.dotted, 2)) AS file_id,
                     TRY_CONVERT(BIGINT, PARSENAME(rd.dotted, 1)) AS page_id) AS raw
 CROSS APPLY (SELECT
       CASE WHEN wt.wait_type NOT LIKE 'PAGELATCH%' THEN 'nonlatch'
            WHEN raw.db_id IS NULL OR raw.file_id IS NULL OR raw.page_id IS NULL
              OR raw.db_id < 1 OR raw.file_id < 1 OR raw.page_id < 0 THEN 'malformed'
            WHEN raw.db_id = 2 THEN 'tempdb'
            ELSE 'otherdb' END                                      AS scope,
       CASE WHEN raw.page_id IS NULL OR raw.page_id < 0 THEN NULL
            WHEN raw.page_id = 1 OR (raw.page_id > 0 AND raw.page_id % 8088 = 0) THEN 'pfs'
            WHEN raw.page_id = 2 THEN 'gam_first'
            WHEN raw.page_id = 3 THEN 'sgam_first'
            ELSE 'other' END                                        AS page_kind,
       raw.file_id                                                  AS file_id) AS pg
 GROUP BY wt.wait_type
 ORDER BY SUM(CAST(wt.wait_duration_ms AS BIGINT)) DESC
""".strip()

SQL_SESSION_WAIT_STATS = """
SELECT TOP (?)
       sws.session_id, sws.wait_type,
       CAST(sws.waiting_tasks_count AS BIGINT) AS waiting_tasks_count,
       CAST(sws.wait_time_ms AS BIGINT)        AS wait_time_ms,
       CAST(sws.max_wait_time_ms AS BIGINT)    AS max_wait_time_ms,
       CAST(sws.signal_wait_time_ms AS BIGINT) AS signal_wait_time_ms
  FROM sys.dm_exec_session_wait_stats AS sws
 WHERE sws.wait_time_ms > 0
 ORDER BY CAST(sws.wait_time_ms AS BIGINT) DESC
""".strip()

SQL_TEMPDB_SPACE = """
SELECT SUM(CAST(fsu.unallocated_extent_page_count AS BIGINT)) * 8       AS unallocated_kb,
       SUM(CAST(fsu.user_object_reserved_page_count AS BIGINT)) * 8     AS user_object_reserved_kb,
       SUM(CAST(fsu.internal_object_reserved_page_count AS BIGINT)) * 8 AS internal_object_reserved_kb,
       SUM(CAST(fsu.version_store_reserved_page_count AS BIGINT)) * 8   AS version_store_reserved_kb,
       SUM(CAST(fsu.mixed_extent_page_count AS BIGINT)) * 8             AS mixed_extent_kb,
       SUM(CAST(fsu.total_page_count AS BIGINT)) * 8                    AS total_kb
  FROM tempdb.sys.dm_db_file_space_usage AS fsu
""".strip()

SQL_TEMPDB_SESSIONS = """
SELECT TOP (?)
       ssu.session_id,
       (CAST(ssu.user_objects_alloc_page_count AS BIGINT)
        - CAST(ssu.user_objects_dealloc_page_count AS BIGINT)) * 8    AS user_objects_net_kb,
       (CAST(ssu.internal_objects_alloc_page_count AS BIGINT)
        - CAST(ssu.internal_objects_dealloc_page_count AS BIGINT)) * 8 AS internal_objects_net_kb,
       CAST(ssu.user_objects_alloc_page_count AS BIGINT) * 8          AS user_objects_alloc_kb,
       CAST(ssu.internal_objects_alloc_page_count AS BIGINT) * 8      AS internal_objects_alloc_kb,
       s.login_name, s.host_name, s.program_name, s.login_time,
       s.status AS session_status, s.open_transaction_count,
       r.request_id, r.command, r.wait_type, r.blocking_session_id,
       r.start_time AS request_start_time,
       CONVERT(VARCHAR(34), r.query_hash, 1) AS query_hash
  FROM tempdb.sys.dm_db_session_space_usage AS ssu
  LEFT JOIN sys.dm_exec_sessions AS s ON s.session_id = ssu.session_id
  LEFT JOIN sys.dm_exec_requests AS r ON r.session_id = ssu.session_id
 WHERE ssu.session_id <> @@SPID
   AND (CAST(ssu.user_objects_alloc_page_count AS BIGINT)
        + CAST(ssu.internal_objects_alloc_page_count AS BIGINT)) > 0
 ORDER BY (CAST(ssu.user_objects_alloc_page_count AS BIGINT)
           + CAST(ssu.internal_objects_alloc_page_count AS BIGINT)) DESC
""".strip()

SQL_TEMPDB_FILES = """
SELECT TOP (?)
       df.file_id, df.type_desc, CAST(df.size AS BIGINT) * 8 AS size_kb, df.growth,
       df.is_percent_growth, df.max_size
  FROM tempdb.sys.database_files AS df
 ORDER BY df.file_id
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


_PERMISSION_MARKERS = ("view server state", "view database state", "permission was denied",
                       "permission denied", "insufficient privilege",
                       "does not have permission")
_TIMEOUT_MARKERS = ("timeout", "timed out", "query was canceled", "operation canceled")

ERROR_CODE_PERMISSION = "PERMISSION_DENIED"
ERROR_CODE_TIMEOUT = "TIMEOUT"
ERROR_CODE_QUERY_FAILED = "QUERY_FAILED"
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
            "target": {}, "source_status": {}, "notes": []}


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
            f"결속 대상의 엔진({snapshot['engine']})이 SQL Server 도구와 일치하지 않습니다.")


# ─────────────────────────────────────────────────────────────────────────────
# 드라이버 / 접속
# ─────────────────────────────────────────────────────────────────────────────
def _import_driver():
    """pyodbc 지연 로드. 미설치/로드 실패는 None (호출부가 UNSUPPORTED 로 보고)."""
    try:
        import pyodbc
    except Exception:
        return None
    return pyodbc


def _secretsmanager_client():
    return boto3.client("secretsmanager")


def _odbc_driver_name() -> dict:
    name = (os.environ.get("AIOPS_SQLSERVER_ODBC_DRIVER") or DEFAULT_ODBC_DRIVER).strip()
    if name not in ODBC_DRIVER_ALLOWLIST:
        return {"ok": False,
                "reason": f"허용되지 않은 ODBC 드라이버 설정입니다: {name!r}. "
                          f"허용 목록: {list(ODBC_DRIVER_ALLOWLIST)}"}
    return {"ok": True, "driver": name}


def _tls_requirements() -> dict:
    """TLS 는 fail-closed. 인증서 검증 비활성 요청이 있으면 접속하지 않는다."""
    trust = (os.environ.get("AIOPS_SQLSERVER_TRUST_SERVER_CERT") or "").strip().lower()
    if trust in _TRUE_TOKENS:
        return {"ok": False,
                "reason": "AIOPS_SQLSERVER_TRUST_SERVER_CERT 가 켜져 있습니다. "
                          "서버 인증서 검증 없이 접속하지 않습니다(fail-closed)."}
    encrypt = (os.environ.get("AIOPS_SQLSERVER_ENCRYPT") or "yes").strip().lower()
    if encrypt not in ("yes", "mandatory", "strict", "true", "1", "on"):
        return {"ok": False,
                "reason": f"AIOPS_SQLSERVER_ENCRYPT={encrypt!r} 는 암호화를 낮춥니다. "
                          "Encrypt=yes 만 허용합니다(fail-closed)."}
    return {"ok": True, "encrypt": "yes", "trust_server_certificate": "no"}


_UNSAFE_FIELD_RE = re.compile(r"[\x00-\x1f]")


def _odbc_field(value) -> dict:
    """ODBC 연결 문자열 값 escape. 제어문자는 거부한다."""
    text = "" if value is None else str(value)
    if _UNSAFE_FIELD_RE.search(text):
        return {"ok": False, "reason": "연결 정보에 제어문자가 포함되어 접속을 거부합니다."}
    if text == "" or text.strip() != text or any(ch in text for ch in ";={}"):
        return {"ok": True, "value": "{" + text.replace("}", "}}") + "}"}
    return {"ok": True, "value": text}


def _build_connection_string(driver_name: str, secret: dict, tls: dict) -> dict:
    host = secret.get("host") or ""
    port = secret.get("port") or 1433
    database = secret.get("dbname") or secret.get("database") or "master"
    username = secret.get("username") or ""
    password = secret.get("password") or ""
    if not host or not username or not password:
        return {"ok": False, "reason": "Secret 에 host/username/password 가 모두 있어야 합니다."}
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "Secret 의 port 가 정수가 아닙니다."}
    # DRIVER 는 공백을 포함하므로 항상 중괄호로 감싼다(pyodbc 권장 표기).
    fields = [("DRIVER", "{" + driver_name.replace("}", "}}") + "}", True),
              ("SERVER", f"{host},{port_int}"),
              ("DATABASE", database), ("UID", username), ("PWD", password),
              ("Encrypt", tls["encrypt"]),
              ("TrustServerCertificate", tls["trust_server_certificate"]),
              ("Connection Timeout", str(CONNECT_TIMEOUT_SECONDS)),
              ("APP", "aiops-native-evidence")]
    parts = []
    for field in fields:
        key, raw = field[0], field[1]
        if len(field) > 2 and field[2]:
            if _UNSAFE_FIELD_RE.search(str(raw)):
                return {"ok": False,
                        "reason": "연결 정보에 제어문자가 포함되어 접속을 거부합니다."}
            parts.append(f"{key}={raw}")
            continue
        escaped = _odbc_field(raw)
        if not escaped["ok"]:
            return escaped
        parts.append(f"{key}={escaped['value']}")
    return {"ok": True, "connection_string": ";".join(parts) + ";",
            "host": host, "port": port_int, "database": database, "username": username,
            "password": password}


def _blocked(tool_name: str, started: str, limit, db_identifier, code: str,
             reason: str) -> dict:
    result = _base_result(tool_name, STATUS_BLOCKED, started, limit)
    result["target"] = {"db_identifier": db_identifier}
    result["guard_code"] = code
    result["reason"] = reason
    return result


def _enforce_query_timeout(conn) -> dict:
    """pyodbc 쿼리 타임아웃을 실제로 적용·확인한다.

    설정이 실패하거나 반영되지 않으면 보호 없는 연결을 쓰지 않는다(연결 종료 + 차단).
    """
    try:
        conn.timeout = QUERY_TIMEOUT_SECONDS
        applied = getattr(conn, "timeout", None)
    except Exception as exc:
        return {"ok": False, "error": _public_error(exc, "TIMEOUT_NOT_ENFORCED")}
    if applied != QUERY_TIMEOUT_SECONDS:
        return {"ok": False, "applied": applied}
    return {"ok": True, "applied": applied}


def _connect(tool_name: str, started: str, limit: int, db_identifier: str):
    """credential → 드라이버 → Secret → 접속 → 타임아웃 적용. 실패 시 (None, 결과)."""
    snapshot = _binding_snapshot()
    if not _engine_token_ok(snapshot["engine"]):
        return None, _blocked(tool_name, started, limit, db_identifier, "ENGINE_MISMATCH",
                              f"결속 대상의 엔진({snapshot['engine']})이 SQL Server 도구와 "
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
        result["reason"] = ("pyodbc 드라이버가 설치되어 있지 않아 SQL Server native 수집을 "
                            "수행할 수 없습니다. 빈 결과가 아니라 미지원입니다.")
        result["requires"] = {"python_package": "pyodbc",
                              "odbc_driver": list(ODBC_DRIVER_ALLOWLIST)}
        return None, result

    driver_cfg = _odbc_driver_name()
    tls = _tls_requirements()
    for check in (driver_cfg, tls):
        if not check["ok"]:
            return None, _blocked(tool_name, started, limit, db_identifier,
                                  "CONNECTION_CONFIG_REJECTED", check["reason"])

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

    built = _build_connection_string(driver_cfg["driver"], secret, tls)
    if not built["ok"]:
        return None, _blocked(tool_name, started, limit, db_identifier,
                              "CONNECTION_CONFIG_REJECTED", built["reason"])

    try:
        conn = driver.connect(built["connection_string"], timeout=CONNECT_TIMEOUT_SECONDS)
    except Exception as exc:
        code = _classify_error(exc)
        result = _base_result(tool_name, _status_for_error(code), started, limit)
        result["target"] = {"db_identifier": db_identifier, "host": built["host"],
                            "port": built["port"], "database": built["database"]}
        result["phase"] = "connect"
        result["error"] = _public_error(exc, code if code == ERROR_CODE_PERMISSION
                                        else ERROR_CODE_CONNECT_FAILED)
        return None, result

    timeout_state = _enforce_query_timeout(conn)
    if not timeout_state["ok"]:
        _close(conn)
        blocked = _blocked(tool_name, started, limit, db_identifier,
                           "TIMEOUT_NOT_ENFORCED",
                           "쿼리 타임아웃을 연결에 적용·확인할 수 없어 보호 없는 수집을 "
                           "거부했습니다(fail-closed).")
        blocked["requires"] = {"query_timeout_seconds": QUERY_TIMEOUT_SECONDS}
        if "error" in timeout_state:
            blocked["error"] = timeout_state["error"]
        return None, blocked

    ctx = {"conn": conn, "db_identifier": db_identifier,
           "connection": {"host": built["host"], "port": built["port"],
                          "database": built["database"],
                          "odbc_driver": driver_cfg["driver"],
                          "encrypt": tls["encrypt"],
                          "trust_server_certificate": tls["trust_server_certificate"],
                          "connect_timeout_seconds": CONNECT_TIMEOUT_SECONDS,
                          "query_timeout_seconds": QUERY_TIMEOUT_SECONDS,
                          "query_timeout_enforced": True,
                          "readonly_account_required": True,
                          "application_intent_enforcement": False}}
    return ctx, None


def _close(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass

def _query(ctx, sql: str, params=()) -> dict:
    """고정 SQL 1건 실행. 질의 직전에 대상 결속을 재검증한다."""
    _assert_binding(ctx)
    cursor = None
    try:
        cursor = ctx["conn"].cursor()
        if params:
            cursor.execute(sql, params)
        else:
            cursor.execute(sql)
        return {"status": STATUS_OK, "rows": _rows_from_cursor(cursor)}
    except BindingChanged:
        raise
    except Exception as exc:
        code = _classify_error(exc)
        return {"status": _status_for_error(code), "rows": [], "error": _public_error(exc, code)}
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass


def _section(ctx, sql: str, limit: int, description: str) -> dict:
    """limit+1 로 조회해 잘림을 탐지하는 보조 섹션."""
    out = _query(ctx, sql, (limit + 1,))
    rows = out.get("rows") or []
    section = {"status": out["status"], "rows": rows[:limit], "truncated": len(rows) > limit,
               "limit": limit, "description": description}
    if "error" in out:
        section["error"] = out["error"]
    return section


def _primary(ctx, result: dict, sql: str, limit: int, description: str) -> dict:
    """주 rows 섹션. 상태는 source_status['primary'] 로 승격 판단에 쓰인다."""
    out = _query(ctx, sql, (limit + 1,))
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
    match = re.match(r"^(\d+)", str((server or {}).get("product_version") or ""))
    return int(match.group(1)) if match else None


def _identity_section(ctx) -> dict:
    out = _query(ctx, SQL_SERVER_IDENTITY)
    server = (out.get("rows") or [{}])[0] if out["status"] == STATUS_OK else {}
    section = {"status": out["status"], "rows": [], "server": server,
               "description": "서버 identity / 인스턴스 시작시각"}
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
        result = _blocked(tool_name, started, effective_limit, None, "NO_TARGET",
                          "사건 대상 DB가 결속되지 않았습니다. bind_target 이후에만 native "
                          "수집을 수행합니다(fallback 없음).")
        return _finalize(result)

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
            result = _base_result(tool_name, STATUS_OK, started, effective_limit)
            result["target"] = {"db_identifier": ctx["db_identifier"], **ctx["connection"],
                                "server_identity_status": identity["status"],
                                "server": identity.get("server") or {}}
            _register_section(result, "server_identity", identity)
            if limit_note:
                result["notes"].append(limit_note)
            if identity["status"] != STATUS_OK:
                result["status"] = identity["status"]
                result["source_status"]["primary"] = identity["status"]
                result["reason"] = ("서버 식별/시작시각 DMV 조회가 실패했습니다. "
                                    "VIEW SERVER STATE 권한이 필요합니다. 빈 결과가 아닙니다.")
                result["requires"] = {"permission": "VIEW SERVER STATE"}
                return _finalize(result)
            collector(ctx, result, effective_limit, identity.get("server") or {})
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
def _session_collector(ctx, result: dict, limit: int, server: dict) -> None:
    _primary(ctx, result, SQL_SESSIONS, limit, "세션 + 현재 요청(자기 세션 제외)")
    _register_section(result, "blockers", _section(
        ctx, SQL_BLOCKERS, limit, "blocking_session_id 별 대기 요청 수(관측된 실제 건수)"))
    lock_targets = _register_section(result, "lock_wait_targets", _section(
        ctx, SQL_LOCK_WAIT_TARGETS, limit,
        "대기 중인 락 요청의 waiter→blocker 관계와 락 자원/객체 식별자"))
    if lock_targets["status"] == STATUS_PERMISSION_DENIED:
        lock_targets["requires"] = {
            "permission": "VIEW SERVER STATE",
            "version_note": ("SQL Server 2022+ 구성에서는 VIEW SERVER PERFORMANCE STATE "
                             "가 적용될 수 있다. 버전 판별 없이 기존 정책 표기를 유지하며 "
                             "권한을 추가로 요구하지 않는다."),
        }
    result["details"]["lock_object_resolution_codes"] = LOCK_OBJECT_RESOLUTION_CODES
    # 설계상 범위 밖(정책 미확정)이라 섹션 상태로 승격하지 않고 명시만 한다.
    result["details"]["scope_exclusions"] = {
        "fields": ["masked_sql_body"],
        "already_collected_instead": ["query_hash", "query_plan_hash"],
        "reason": ("SQL 문 본문은 마스킹 여부와 무관하게 이 모듈 계약상 수집·반환하지 "
                   "않는다(원문 노출 금지). 마스킹 규칙의 적정성은 개인정보/보안 정책 "
                   "결정 사항이므로 도구가 임의로 판단하지 않는다. 실행계획 식별자는 "
                   "query_plan_hash 로 이미 수집되므로 추가 수집 대상이 아니다."),
        "requires": {"policy_decision": "마스킹 규칙과 본문 노출 승인(미확정)"}}
    result["details"]["blocking_owner_codes"] = BLOCKING_OWNER_CODES
    result["details"]["time_semantics"] = {
        "login_time": "SQL Server 인스턴스 로컬 시각(타임존 미확인) — UTC 로 변환하지 않음",
        "server_utc_now": server.get("server_utc_now"),
        "sqlserver_start_time": server.get("sqlserver_start_time"),
        "snapshot_atomicity": "세션/블로커 섹션은 서로 다른 시점의 스냅샷이다(원자적 아님)"}
    result["notes"].append(
        "raw SQL 본문은 수집하지 않는다. query_hash/query_plan_hash 지문만 반환한다.")
    result["notes"].append("collector 자신의 세션(@@SPID)은 제외한다.")
    result["notes"].append(
        "blocking_session_id 가 음수면 세션 ID 가 아니라 특수 소유자 코드다"
        "(blocking_owner_codes 참조) — 세션으로 조회하면 오판이다.")
    result["notes"].append(
        "lock_wait_targets 는 대기 중인 락 요청(request_status <> 'GRANT')만 담고 승인된 "
        "락은 결과에서 제외한다(반환 제외일 뿐 내부 읽기 생략이 아니다). 따라서 "
        "'락 총량' 으로 해석하면 안 되고, 빈 결과는 "
        "'지금 대기 중인 락 요청이 없음' 이다(락이 없다는 뜻이 아니다).")
    result["notes"].append(
        "lock_wait_targets 의 resource_database_id 는 **락 자원이 속한 DB** 다. 접속 DB "
        "(is_connected_database=0 이면 다른 DB)와 혼동하면 조치 대상을 틀린다. 객체 이름은 "
        "그 DB id 로만 해석했다.")
    result["notes"].append(
        "associated_entity_id 의 의미는 object_resolution 이 아니라 resource_type 으로 "
        "갈린다. resource_type='OBJECT' 이면 unresolved_object_not_visible 이어도 "
        "associated_entity_id 는 object_id 다(권한/삭제로 이름만 미확인). "
        "KEY/PAGE/RID/HOBT/ALLOCATION_UNIT/EXTENT 는 object_id 가 아니므로 접속 DB 의 "
        "sys.partitions 로 대입하지 말 것(lock_object_resolution_codes 참조).")
    result["notes"].append(
        "KEY/PAGE/RID/HOBT/ALLOCATION_UNIT 은 **접속 DB 자원일 때만**(DB_ID() 일치) 접속 DB "
        "카탈로그로 리졸브해 resolved_* 필드를 채운다. 다른 DB 자원은 "
        "unresolved_other_database_catalog 로 남기고 대입하지 않는다. EXTENT 는 공식적으로 "
        "associated_entity_id 가 'Not applicable' 이라 리졸브 대상이 아니며 값이 있어도 "
        "객체로 귀속시키지 않는다. PAGE/RID 는 HoBt ID 가 항상 제공되지 않으므로 미제공과 "
        "해석 실패를 코드로 구분한다(lock_object_resolution_codes 참조).")
    result["notes"].append(
        "object_resolution 이 'resolved_via_current_database_catalog' 가 아니면 resolved_* "
        "필드는 전부 NULL(미확인)이다 — 0 이나 빈 문자열로 읽지 말고 '확인하지 못함' 으로 "
        "처리한다. associated_entity_id 는 리졸브 성공 여부와 무관하게 여전히 object_id 가 "
        "아니다.")
    result["notes"].append(
        "TOP/WHERE 는 **반환 행수**만 상한한다. request_status <> 'GRANT' 는 승인된 락을 "
        "결과로 돌려주지 않는다는 뜻이고, 엔진이 락 구조를 내부적으로 훑지 않는다는 보장은 "
        "아니다. 락이 많은 인스턴스에서는 DMV 내부 읽기 비용이 남으므로 "
        "'비용이 상한된다' 고 해석하면 안 된다(on-demand 호출 전용이다).")


# GAP-FIX 20261025 (2회차 교정): PAGELATCH 버킷을 바로 조치로 번역하면 근거 없는
#   비율 임계(예: 0.5/0.2)나 배타 분기를 만들게 된다. 그래서 판정은 이 helper 한
#   곳에서만 하고, 임계값 없이 fail-closed 로 후보만 돌려준다.
#   - malformed > 0 이면 분류 전제가 깨졌으므로 무조건 보류(insufficient_evidence).
#   - tempdb(db_id=2) 버킷이 0 이면 tempdb 조치 후보를 만들지 않는다.
#   - 할당 페이지(PFS/GAM 첫 쌍/SGAM 첫 쌍)와 유형 미확인 페이지가 함께 있으면
#     어느 쪽이 우세하다고 단정하지 않고 두 후보를 모두 올린다.
#   - 어떤 경우에도 "확정 원인"을 반환하지 않는다. 1회 스냅샷이기 때문이다.
PAGE_LATCH_VERDICT_INSUFFICIENT = "insufficient_evidence"
PAGE_LATCH_VERDICT_NONE = "no_page_latch_wait_observed"
PAGE_LATCH_VERDICT_NON_TEMPDB = "candidate_non_tempdb_page_contention"
PAGE_LATCH_VERDICT_TEMPDB_ALLOC = "candidate_tempdb_allocation_page_contention"
PAGE_LATCH_VERDICT_TEMPDB_UNCONFIRMED = "candidate_tempdb_page_contention_type_unconfirmed"
PAGE_LATCH_VERDICT_TEMPDB_MIXED = "candidate_tempdb_allocation_and_unconfirmed"

_PAGE_LATCH_SUM_FIELDS = (
    "tempdb_page_latch_tasks", "otherdb_page_latch_tasks",
    "tempdb_pfs_page_tasks", "tempdb_gam_first_page_tasks",
    "tempdb_sgam_first_page_tasks", "tempdb_other_page_tasks",
    "otherdb_pfs_page_tasks", "malformed_page_resource_tasks")


def _nonneg_int(value):
    """버킷 값이 정수가 아니거나 음수면 None(미확인) — 0 으로 바꾸지 않는다."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    ivalue = int(value)
    if ivalue != value or ivalue < 0:
        return None
    return ivalue


def assess_page_latch(rows) -> dict:
    """current_waits 행에서 PAGELATCH 페이지 경합 후보를 fail-closed 로 판정한다."""
    assessment = {"verdict": PAGE_LATCH_VERDICT_INSUFFICIENT, "candidates": [],
                  "reasons": [], "counts": {}, "unreliable_fields": [],
                  "evidence_scope": "single_snapshot"}
    latch_rows = [r for r in (rows or [])
                  if isinstance(r, dict)
                  and str(r.get("wait_type") or "").upper().startswith("PAGELATCH")]
    if not latch_rows:
        assessment["verdict"] = PAGE_LATCH_VERDICT_NONE
        assessment["reasons"].append("PAGELATCH 로 시작하는 wait_type 행이 없다.")
        return assessment
    counts = {}
    for field in _PAGE_LATCH_SUM_FIELDS:
        total = 0
        for row in latch_rows:
            if field not in row:
                total = None
                break
            value = _nonneg_int(row.get(field))
            if value is None:
                total = None
                break
            total += value
        counts[field] = total
        if total is None:
            assessment["unreliable_fields"].append(field)
    assessment["counts"] = counts
    if assessment["unreliable_fields"]:
        assessment["reasons"].append(
            "버킷 값이 없거나 정수/음수 검증을 통과하지 못했다 — 0 으로 보지 않고 보류한다.")
        return assessment
    if counts["malformed_page_resource_tasks"] > 0:
        assessment["reasons"].append(
            "malformed_page_resource_tasks > 0 — resource_description 형식 전제가 "
            "깨졌으므로 페이지 분류를 근거로 쓸 수 없다.")
        return assessment
    tempdb = counts["tempdb_page_latch_tasks"]
    otherdb = counts["otherdb_page_latch_tasks"]
    if tempdb == 0 and otherdb == 0:
        assessment["reasons"].append(
            "PAGELATCH 행은 있으나 db 범위를 확인한 대기가 0 이다(분류 가능한 "
            "resource_description 이 없었다).")
        return assessment
    if tempdb == 0:
        assessment["verdict"] = PAGE_LATCH_VERDICT_NON_TEMPDB
        assessment["candidates"].append("user_db_page_contention")
        assessment["reasons"].append(
            "tempdb(db_id=2) 페이지 대기가 0 이고 다른 DB 에서만 관측됐다 — "
            "tempdb 파일 증설 등 tempdb 조치의 근거가 아니다.")
        return assessment
    alloc = (counts["tempdb_pfs_page_tasks"] + counts["tempdb_gam_first_page_tasks"]
             + counts["tempdb_sgam_first_page_tasks"])
    unconfirmed = counts["tempdb_other_page_tasks"]
    if alloc > 0:
        assessment["candidates"].append("tempdb_allocation_page_contention")
    if unconfirmed > 0:
        assessment["candidates"].append("tempdb_page_contention_type_unconfirmed")
    if alloc > 0 and unconfirmed > 0:
        assessment["verdict"] = PAGE_LATCH_VERDICT_TEMPDB_MIXED
        assessment["reasons"].append(
            "tempdb 에서 확정 할당 페이지와 유형 미확인 페이지가 함께 관측됐다 — "
            "어느 쪽이 우세한지 단정하지 않고 두 후보를 모두 올린다.")
    elif alloc > 0:
        assessment["verdict"] = PAGE_LATCH_VERDICT_TEMPDB_ALLOC
        assessment["reasons"].append(
            "tempdb 에서 공식 확정 할당 페이지(PFS 또는 첫 GAM/SGAM) 대기만 관측됐다.")
    else:
        assessment["verdict"] = PAGE_LATCH_VERDICT_TEMPDB_UNCONFIRMED
        assessment["reasons"].append(
            "tempdb 페이지 대기가 있으나 공식 확정 유형에 해당하지 않는다 — GAM/SGAM "
            "반복 지점일 수도 있어 데이터 페이지 경합이라고 단정하지 않는다.")
    if otherdb > 0:
        assessment["reasons"].append(
            "같은 스냅샷에 다른 DB 페이지 대기도 있다 — tempdb 조치 근거에 합산하지 말 것.")
    assessment["reasons"].append(
        "1회 스냅샷이므로 원인 확정이 아니라 후보다. 조치 전 재샘플링이 필요하다.")
    return assessment


def _wait_collector(ctx, result: dict, limit: int, server: dict) -> None:
    _primary(ctx, result, SQL_CUMULATIVE_WAITS, limit,
             "dm_os_wait_stats 누적 상위 대기(유휴 대기 제외)")
    _register_section(result, "current_waits", _section(
        ctx, SQL_CURRENT_WAITS, limit, "dm_os_waiting_tasks 기준 현재 대기(시점 스냅샷)"))
    major = _major_version(server)
    if major is not None and major >= SESSION_WAIT_STATS_MIN_MAJOR:
        _register_section(result, "session_wait_stats", _section(
            ctx, SQL_SESSION_WAIT_STATS, limit,
            "세션별 누적 대기(dm_exec_session_wait_stats)"))
    else:
        _register_section(result, "session_wait_stats", {
            "status": STATUS_UNSUPPORTED, "rows": [], "truncated": False, "limit": limit,
            "description": "세션별 누적 대기(dm_exec_session_wait_stats)",
            "reason": ("sys.dm_exec_session_wait_stats 는 SQL Server 2016(major 13)+ 에서만 "
                       "제공된다. 미지원이며 값 0 이 아니다."),
            "detected_major_version": major,
            "requires": {"min_product_major_version": SESSION_WAIT_STATS_MIN_MAJOR}})
    result["details"]["excluded_wait_types"] = list(BENIGN_WAIT_TYPES)
    current = (result.get("details") or {}).get("current_waits") or {}
    if current.get("status") == STATUS_OK:
        result["details"]["page_latch_assessment"] = assess_page_latch(current.get("rows"))
    else:
        result["details"]["page_latch_assessment"] = {
            "verdict": PAGE_LATCH_VERDICT_INSUFFICIENT, "candidates": [], "counts": {},
            "unreliable_fields": [], "evidence_scope": "single_snapshot",
            "reasons": ["current_waits 섹션이 ok 가 아니므로 페이지 분류를 판정하지 않는다."]}
    result["notes"].append(
        "dm_os_wait_stats 는 인스턴스 시작 또는 수동 초기화 이후 누적값이다. "
        "이 도구는 delta 를 계산하지 않으므로 sqlserver_start_time 과 함께 해석해야 한다.")
    result["notes"].append(
        "current_waits 의 페이지 버킷은 PAGELATCH 대기의 resource_description "
        "'<db-id>:<file-id>:<page-in-file>'(Latch resource owner 공식 형식) 를 엄격 검사 후 "
        "분류한 것이다. dm_exec_requests.wait_resource 와는 형식이 다르니 혼동하지 말 것. "
        "tempdb_* 는 db_id=2, otherdb_* 는 그 이외 DB 다. tempdb 파일 증설 같은 tempdb "
        "조치는 tempdb_* 버킷에만 근거를 두어야 하고 otherdb_* 는 사용하지 말 것. "
        "page_kind 분류는 PFS(page 1 또는 8088 배수)만 공식 확정이고, GAM/SGAM 은 첫 쌍 "
        "page 2/3 만 확정이다. 반복 간격의 정확한 페이지 번호식은 공식 문서에 없어 "
        "2/3 이후 반복 지점은 other_page_tasks 로 남아 있다(유형 미확인, 데이터 페이지라고 "
        "단정하지 말 것). malformed_page_resource_tasks > 0 이면 분류 전제가 깨진 것이니 "
        "버킷을 근거로 삼지 말고 보류해야 하며 0 으로 해석하지 말 것.")


def _tempdb_collector(ctx, result: dict, limit: int, server: dict) -> None:
    _primary(ctx, result, SQL_TEMPDB_SESSIONS, limit, "세션별 tempdb 할당 상위 소비자")
    space = _query(ctx, SQL_TEMPDB_SPACE)
    summary = {"status": space["status"], "rows": space.get("rows") or [],
               "description": "tempdb 인스턴스 단위 공간(미할당/예약/version store)",
               "summary": (space.get("rows") or [{}])[0] if space["status"] == STATUS_OK else {}}
    if "error" in space:
        summary["error"] = space["error"]
    _register_section(result, "tempdb_space", summary)
    _register_section(result, "tempdb_files", _section(
        ctx, SQL_TEMPDB_FILES, limit, "tempdb 데이터/로그 파일 구성"))
    result["notes"].append(
        "세션별 수치는 할당/해제 페이지 누적 기반이며 version store 는 세션에 귀속되지 않는다 "
        "(인스턴스 단위 tempdb_space.summary.version_store_reserved_kb 로만 확인 가능).")


# ─────────────────────────────────────────────────────────────────────────────
# 도구 (@tool) — 필수 인자 없음, 대상/SQL 재지정 불가
# ─────────────────────────────────────────────────────────────────────────────
@tool
def get_sqlserver_session_evidence(limit: int = DEFAULT_LIMIT) -> dict:
    """
    SQL Server 사건 시점의 세션/요청 근거를 결속된 대상에서 1회 수집합니다(읽기 전용).

    CloudWatch/PI 의 집계(AAS·wait 분포)로는 알 수 없는 세션 식별·관계 정보를 보완합니다:
    session_id + login_time(세션 동일성), login_name/host_name/program_name(주체),
    열린 트랜잭션 수, 요청 시작시각·경과시간, wait_type/wait_resource,
    blocking_session_id 와 블로커별 피차단 요청 수.
    idle_seconds / is_idle_with_open_tran 은 '활성 요청이 없는 세션이 열린 트랜잭션을
    얼마나 오래 쥐고 있는가' 를 같은 스냅샷의 서버 로컬 시각으로 계산한 값입니다
    (활성 요청 보유 또는 last_request_end_time 결측이면 idle_seconds = -1 센티넬이며
    0 이 아닙니다). '즉시 종료 검토' 와 '느린 쿼리 대기' 를 구분하는 근거입니다.

    details.lock_wait_targets 는 대기 중인 락 요청만 돌려주고(승인된 락은 결과에서 제외)
    waiter_session_id → blocker_session_id 관계와 락 자원 식별자(resource_type,
    resource_database_id/이름, associated_entity_id, request_mode/status, 트랜잭션 id)를
    돌려줍니다. 객체 이름은 **락 자원이 속한 DB** 기준으로만 해석하며, 식별자가 object_id
    가 아닌 자원(KEY/PAGE/RID/HOBT 등)은 이름을 추정하지 않고 object_resolution 에
    unresolved_db_scoped_catalog 로 남깁니다.

    Args:
        limit: 반환할 최대 세션 수 (기본 20, 상한 100). 대상/접속/SQL 은 변경할 수 없습니다.

    Returns:
        dict: rows(세션 목록) + details(primary/blockers/lock_wait_targets/server_identity/
              time_semantics),
              source_status(섹션별 수집 상태), status(OK/PARTIAL/TRUNCATED/...),
              truncated, observed_at. raw SQL 본문은 포함하지 않습니다.
    """
    return _collect("get_sqlserver_session_evidence", limit, _session_collector)


@tool
def get_sqlserver_wait_evidence(limit: int = DEFAULT_LIMIT) -> dict:
    """
    SQL Server 대기(wait) 근거를 결속된 대상에서 1회 수집합니다(읽기 전용).

    rows 는 dm_os_wait_stats 누적 상위 대기(유휴 대기 고정 제외)이며,
    details.current_waits 는 dm_os_waiting_tasks 기준 현재 대기 스냅샷,
    details.session_wait_stats 는 SQL Server 2016+ 에서만 세션별 누적 대기를 담습니다
    (미지원 버전은 UNSUPPORTED 로 명시하며 0 으로 바꾸지 않습니다 — 이때 전체 status 는
    PARTIAL 로 승격됩니다).

    Args:
        limit: 반환할 최대 대기 유형 수 (기본 20, 상한 100).

    Returns:
        dict: rows(누적 대기) + details(current_waits/session_wait_stats/제외 목록),
              source_status, sqlserver_start_time 기준 누적 구간 정보.
    """
    return _collect("get_sqlserver_wait_evidence", limit, _wait_collector)


@tool
def get_sqlserver_tempdb_evidence(limit: int = DEFAULT_LIMIT) -> dict:
    """
    SQL Server tempdb 사용 근거를 결속된 대상에서 1회 수집합니다(읽기 전용).

    CloudWatch TempDb* 메트릭은 총량만 알려주므로 "누가 쓰고 있는가"를 알 수 없습니다.
    rows 는 세션별 tempdb 할당(사용자/내부 객체) 상위 소비자이며,
    details.tempdb_space 는 인스턴스 단위 미할당/예약/version store 공간,
    details.tempdb_files 는 파일 구성입니다.

    Args:
        limit: 섹션별 반환 최대 행 수 (기본 20, 상한 100).

    Returns:
        dict: rows(세션별 tempdb 소비) + details(tempdb_space/tempdb_files) + source_status.
    """
    return _collect("get_sqlserver_tempdb_evidence", limit, _tempdb_collector)
