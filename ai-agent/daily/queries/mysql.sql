-- 데일리 카탈로그 쿼리 (MySQL / Aurora MySQL) — 읽기 전용, 업무 데이터 미수집.
-- 변동성 큰 컬럼(행수, 데이터 크기, 통계 갱신시각)은 매일 변경 통지를 유발하므로 제외한다.

-- name: parameters
SHOW GLOBAL VARIABLES

-- name: users
SELECT user, host, plugin, account_locked, password_expired, password_lifetime,
       password_require_current, max_questions, max_updates, max_connections, max_user_connections
  FROM mysql.user
 ORDER BY user, host

-- name: user_privileges
SELECT grantee, privilege_type, is_grantable
  FROM information_schema.user_privileges
 ORDER BY grantee, privilege_type

-- name: schema_privileges
SELECT grantee, table_schema, privilege_type, is_grantable
  FROM information_schema.schema_privileges
 WHERE table_schema = %s
 ORDER BY grantee, privilege_type

-- name: table_privileges
SELECT grantee, table_schema, table_name, privilege_type, is_grantable
  FROM information_schema.table_privileges
 WHERE table_schema = %s
 ORDER BY grantee, table_name, privilege_type

-- name: schemata
SELECT schema_name, default_character_set_name, default_collation_name
  FROM information_schema.schemata
 WHERE schema_name = %s

-- name: tables
SELECT table_name, table_type, engine, row_format, table_collation, create_options
  FROM information_schema.tables
 WHERE table_schema = %s
 ORDER BY table_name

-- name: columns
SELECT table_name, column_name, ordinal_position, column_type, is_nullable, column_default,
       character_set_name, collation_name, extra, generation_expression
  FROM information_schema.columns
 WHERE table_schema = %s
 ORDER BY table_name, ordinal_position

-- name: statistics
SELECT table_name, index_name, seq_in_index, column_name, non_unique, index_type,
       nullable, collation, sub_part, expression
  FROM information_schema.statistics
 WHERE table_schema = %s
 ORDER BY table_name, index_name, seq_in_index

-- name: table_constraints
SELECT table_name, constraint_name, constraint_type, enforced
  FROM information_schema.table_constraints
 WHERE table_schema = %s
 ORDER BY table_name, constraint_name

-- name: referential_constraints
SELECT constraint_name, table_name, referenced_table_name, unique_constraint_name,
       match_option, update_rule, delete_rule
  FROM information_schema.referential_constraints
 WHERE constraint_schema = %s
 ORDER BY table_name, constraint_name

-- name: views
SELECT table_name, check_option, is_updatable, definer, security_type,
       character_set_client, collation_connection, view_definition
  FROM information_schema.views
 WHERE table_schema = %s
 ORDER BY table_name

-- name: routines
SELECT routine_name, routine_type, data_type, is_deterministic, sql_data_access,
       security_type, definer, parameter_style, routine_definition
  FROM information_schema.routines
 WHERE routine_schema = %s
 ORDER BY routine_type, routine_name

-- name: triggers
SELECT trigger_name, event_object_table, action_timing, event_manipulation,
       action_orientation, definer, action_statement
  FROM information_schema.triggers
 WHERE trigger_schema = %s
 ORDER BY event_object_table, trigger_name

-- name: events
SELECT event_name, event_type, execute_at, interval_value, interval_field,
       status, on_completion, definer, event_definition
  FROM information_schema.events
 WHERE event_schema = %s
 ORDER BY event_name

-- name: partitions
SELECT table_name, partition_name, subpartition_name, partition_method, subpartition_method,
       partition_expression, subpartition_expression, partition_description, partition_ordinal_position
  FROM information_schema.partitions
 WHERE table_schema = %s AND partition_name IS NOT NULL
 ORDER BY table_name, partition_ordinal_position

-- name: visibility
SHOW GRANTS FOR CURRENT_USER

-- name: identity
SELECT @@server_uuid AS server_uuid, @@hostname AS hostname, @@port AS port

-- name: aurora_identity
SELECT @@aurora_server_id AS aurora_server_id, @@innodb_read_only AS innodb_read_only

-- name: aurora_writer
SELECT server_id, session_id
  FROM information_schema.replica_host_status
 WHERE server_id = %s

-- name: group_replication_member
SELECT member_id, member_role, member_state
  FROM performance_schema.replication_group_members
 WHERE member_id = @@server_uuid

-- name: group_replication_mode
SELECT variable_value
  FROM performance_schema.global_variables
 WHERE variable_name = 'group_replication_single_primary_mode'

-- name: replication_channels
SELECT c.channel_name, s.service_state
  FROM performance_schema.replication_connection_configuration c
  LEFT JOIN performance_schema.replication_connection_status s ON s.channel_name = c.channel_name
 WHERE c.channel_name NOT LIKE 'group_replication%'
