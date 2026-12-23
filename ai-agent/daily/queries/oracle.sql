-- 데일리 카탈로그 쿼리 (RDS Oracle / Oracle Database@AWS) — 읽기 전용, 업무 데이터 미수집.
-- 파라미터는 v$parameter 딕셔너리만 사용한다. 비밀번호/검증자 컬럼은 수집하지 않는다.
-- 스키마 스코프 쿼리는 :owner 바인드만 쓰고 식별자를 문자열로 조립하지 않는다.
-- 12c 이전에서 *_VC 컬럼이 없으면 해당 스코프는 incomplete 로 남긴다(삭제 판정 금지).
-- [FullScan3x B2-D08] source_lines 는 dba_source 를 수집 대상 루틴 타입(PROCEDURE/FUNCTION/
--   PACKAGE/PACKAGE BODY/TYPE/TYPE BODY/TRIGGER)으로 제한한다 — owner 전량 조회 시 패키지 몇 개로도
--   수만 행이 되어 max_rows 를 소진, 스키마 스코프가 상시 incomplete 가 되기 때문.

-- name: parameters
SELECT name, value, display_value, isdefault, ismodified, isadjusted
  FROM v$parameter
 ORDER BY name

-- name: system_parameters
SELECT name, value, display_value, isdefault, ismodified, isadjusted
  FROM v$system_parameter
 ORDER BY name

-- name: users
SELECT username, account_status, default_tablespace, temporary_tablespace, profile,
       authentication_type, oracle_maintained, common, editions_enabled
  FROM dba_users
 ORDER BY username

-- name: sys_privileges
SELECT grantee, privilege, admin_option, common
  FROM dba_sys_privs
 ORDER BY grantee, privilege

-- name: role_privileges
SELECT grantee, granted_role, admin_option, default_role, common
  FROM dba_role_privs
 ORDER BY grantee, granted_role

-- name: profiles
SELECT profile, resource_name, resource_type, limit
  FROM dba_profiles
 ORDER BY profile, resource_name

-- name: schema_objects
SELECT object_name, subobject_name, object_type, status, temporary, generated, secondary
  FROM dba_objects
 WHERE owner = :owner
   -- [FullScan3x B2-D08] 수집기(collectors.py)가 실제 쓰는 8종만 조회한다. 과거엔 TABLE/VIEW/INDEX/
   --   TABLE PARTITION/LOB/TRIGGER 까지 가져와 파이썬에서 버렸고, 그 버려지는 행이 max_rows_per_query 를
   --   소진해 스키마 스코프 전체가 incomplete 가 됐다. (파이썬 화이트리스트는 회귀 방어용으로 유지)
   AND object_type IN ('PROCEDURE', 'FUNCTION', 'PACKAGE', 'PACKAGE BODY', 'TYPE',
                       'SYNONYM', 'MATERIALIZED VIEW', 'QUEUE')
 ORDER BY object_type, object_name

-- name: tables
SELECT table_name, tablespace_name, partitioned, temporary, logging, compression,
       compress_for, iot_type, cluster_name, status, read_only
  FROM dba_tables
 WHERE owner = :owner
 ORDER BY table_name

-- name: tab_columns
SELECT table_name, column_name, column_id, data_type, data_length, data_precision, data_scale,
       nullable, character_set_name, virtual_column, identity_column, default_on_null,
       hidden_column, data_default
  FROM dba_tab_cols
 WHERE owner = :owner
 ORDER BY table_name, column_id

-- name: indexes
SELECT index_name, table_name, index_type, uniqueness, compression, partitioned, status,
       tablespace_name, visibility, funcidx_status
  FROM dba_indexes
 WHERE owner = :owner
 ORDER BY index_name

-- name: index_columns
SELECT index_name, table_name, column_name, column_position, descend
  FROM dba_ind_columns
 WHERE index_owner = :owner
 ORDER BY index_name, column_position

-- name: constraints
SELECT constraint_name, table_name, constraint_type, status, validated, deferrable, deferred,
       r_owner, r_constraint_name, delete_rule, search_condition_vc
  FROM dba_constraints
 WHERE owner = :owner
 ORDER BY table_name, constraint_name

-- name: views
SELECT view_name, read_only, text_vc
  FROM dba_views
 WHERE owner = :owner
 ORDER BY view_name

-- name: sequences
SELECT sequence_name, min_value, max_value, increment_by, cycle_flag, order_flag, cache_size
  FROM dba_sequences
 WHERE sequence_owner = :owner
 ORDER BY sequence_name

-- name: triggers
SELECT trigger_name, trigger_type, triggering_event, table_owner, table_name, base_object_type,
       status, action_type, when_clause
  FROM dba_triggers
 WHERE owner = :owner
 ORDER BY trigger_name

-- name: tab_privileges
SELECT grantee, owner, table_name, grantor, privilege, grantable, hierarchy
  FROM dba_tab_privs
 WHERE owner = :owner
 ORDER BY grantee, table_name, privilege

-- name: source_lines
SELECT name, type, line, text
  FROM dba_source
 WHERE owner = :owner
   AND type IN ('PROCEDURE', 'FUNCTION', 'PACKAGE', 'PACKAGE BODY', 'TYPE', 'TYPE BODY', 'TRIGGER')
 ORDER BY name, type, line

-- name: visibility
SELECT privilege AS grant_name FROM session_privs
 UNION
SELECT role AS grant_name FROM session_roles

-- name: role_probe
SELECT d.dbid, d.db_unique_name, d.database_role, d.open_mode, i.instance_name, i.instance_number
  FROM v$database d CROSS JOIN v$instance i
