-- 데일리 카탈로그 쿼리 (RDS SQL Server) — 읽기 전용, 업무 데이터 미수집.
-- {db} 는 collectors 가 검증한 카탈로그 이름으로만 치환한다(세 부분 이름, USE 없음).
-- sys.sql_logins 의 password_hash 는 수집하지 않는다.

-- name: parameters
SELECT name, value, value_in_use, minimum, maximum, is_dynamic, is_advanced
  FROM sys.configurations
 ORDER BY name

-- name: server_principals
SELECT name, type_desc, is_disabled, default_database_name, default_language_name
  FROM sys.server_principals
 WHERE type IN ('S', 'U', 'G', 'R', 'E', 'X')
 ORDER BY name

-- name: server_role_members
SELECT r.name AS role_name, m.name AS member_name
  FROM sys.server_role_members rm
  JOIN sys.server_principals r ON r.principal_id = rm.role_principal_id
  JOIN sys.server_principals m ON m.principal_id = rm.member_principal_id
 ORDER BY r.name, m.name

-- name: server_permissions
SELECT pr.name AS grantee, pe.class_desc, pe.permission_name, pe.state_desc
  FROM sys.server_permissions pe
  JOIN sys.server_principals pr ON pr.principal_id = pe.grantee_principal_id
 ORDER BY pr.name, pe.permission_name

-- name: databases
SELECT name, state_desc, recovery_model_desc, compatibility_level, collation_name,
       is_read_committed_snapshot_on, snapshot_isolation_state_desc, is_auto_create_stats_on,
       is_auto_update_stats_on, is_auto_shrink_on, page_verify_option_desc, is_encrypted,
       is_query_store_on, delayed_durability_desc
  FROM sys.databases
 ORDER BY name

-- name: db_objects
SELECT s.name AS schema_name, o.name AS object_name, o.type_desc
  FROM [{db}].sys.objects o
  JOIN [{db}].sys.schemas s ON s.schema_id = o.schema_id
 WHERE o.is_ms_shipped = 0
 ORDER BY s.name, o.name

-- name: db_columns
SELECT s.name AS schema_name, o.name AS object_name, c.name AS column_name, c.column_id,
       ty.name AS type_name, c.max_length, c.precision, c.scale, c.is_nullable, c.is_identity,
       c.is_computed, c.collation_name, dc.definition AS default_definition
  FROM [{db}].sys.columns c
  JOIN [{db}].sys.objects o ON o.object_id = c.object_id
  JOIN [{db}].sys.schemas s ON s.schema_id = o.schema_id
  JOIN [{db}].sys.types ty ON ty.user_type_id = c.user_type_id
  LEFT JOIN [{db}].sys.default_constraints dc ON dc.object_id = c.default_object_id
 WHERE o.is_ms_shipped = 0
 ORDER BY s.name, o.name, c.column_id

-- name: db_indexes
SELECT s.name AS schema_name, o.name AS object_name, i.name AS index_name, i.type_desc,
       i.is_unique, i.is_primary_key, i.is_unique_constraint, i.has_filter, i.filter_definition,
       i.fill_factor, i.is_padded, i.is_disabled
  FROM [{db}].sys.indexes i
  JOIN [{db}].sys.objects o ON o.object_id = i.object_id
  JOIN [{db}].sys.schemas s ON s.schema_id = o.schema_id
 WHERE o.is_ms_shipped = 0 AND i.name IS NOT NULL
 ORDER BY s.name, o.name, i.name

-- name: db_index_columns
SELECT s.name AS schema_name, o.name AS object_name, i.name AS index_name,
       c.name AS column_name, ic.key_ordinal, ic.is_descending_key, ic.is_included_column
  FROM [{db}].sys.index_columns ic
  JOIN [{db}].sys.indexes i ON i.object_id = ic.object_id AND i.index_id = ic.index_id
  JOIN [{db}].sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
  JOIN [{db}].sys.objects o ON o.object_id = i.object_id
  JOIN [{db}].sys.schemas s ON s.schema_id = o.schema_id
 WHERE o.is_ms_shipped = 0 AND i.name IS NOT NULL
 ORDER BY s.name, o.name, i.name, ic.key_ordinal

-- name: db_modules
SELECT s.name AS schema_name, o.name AS object_name, o.type_desc, m.uses_ansi_nulls,
       m.uses_quoted_identifier, m.is_schema_bound, m.definition
  FROM [{db}].sys.sql_modules m
  JOIN [{db}].sys.objects o ON o.object_id = m.object_id
  JOIN [{db}].sys.schemas s ON s.schema_id = o.schema_id
 WHERE o.is_ms_shipped = 0
 ORDER BY s.name, o.name

-- name: db_foreign_keys
SELECT s.name AS schema_name, o.name AS object_name, fk.name AS fk_name,
       rs.name AS referenced_schema, ro.name AS referenced_object,
       fk.delete_referential_action_desc, fk.update_referential_action_desc,
       fk.is_disabled, fk.is_not_trusted
  FROM [{db}].sys.foreign_keys fk
  JOIN [{db}].sys.objects o ON o.object_id = fk.parent_object_id
  JOIN [{db}].sys.schemas s ON s.schema_id = o.schema_id
  JOIN [{db}].sys.objects ro ON ro.object_id = fk.referenced_object_id
  JOIN [{db}].sys.schemas rs ON rs.schema_id = ro.schema_id
 ORDER BY s.name, o.name, fk.name

-- name: db_principals
SELECT name, type_desc, default_schema_name, authentication_type_desc
  FROM [{db}].sys.database_principals
 WHERE is_fixed_role = 0 AND name NOT IN ('public')
 ORDER BY name

-- name: db_role_members
SELECT r.name AS role_name, m.name AS member_name
  FROM [{db}].sys.database_role_members rm
  JOIN [{db}].sys.database_principals r ON r.principal_id = rm.role_principal_id
  JOIN [{db}].sys.database_principals m ON m.principal_id = rm.member_principal_id
 ORDER BY r.name, m.name

-- name: db_permissions
SELECT pr.name AS grantee, pe.class_desc, pe.permission_name, pe.state_desc,
       pe.major_id, pe.minor_id
  FROM [{db}].sys.database_permissions pe
  JOIN [{db}].sys.database_principals pr ON pr.principal_id = pe.grantee_principal_id
 ORDER BY pr.name, pe.class_desc, pe.permission_name

-- name: visibility
SELECT IS_SRVROLEMEMBER('sysadmin') AS is_sysadmin,
       HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW ANY DATABASE') AS view_any_database,
       HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW ANY DEFINITION') AS view_any_definition,
       HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW SERVER STATE') AS view_server_state

-- name: identity
SELECT @@SERVERNAME AS server_name,
       CAST(SERVERPROPERTY('ComputerNamePhysicalNetBIOS') AS nvarchar(256)) AS physical_host,
       CAST(SERVERPROPERTY('IsHadrEnabled') AS int) AS hadr_enabled

-- name: database_role
SELECT d.name, d.state_desc, d.replica_id, m.mirroring_guid, m.mirroring_role_desc,
       (SELECT TOP 1 ars.role_desc
          FROM sys.dm_hadr_availability_replica_states ars
         WHERE ars.replica_id = d.replica_id AND ars.is_local = 1) AS hadr_role
  FROM sys.databases d
  LEFT JOIN sys.database_mirroring m ON m.database_id = d.database_id
 WHERE d.name = ?
