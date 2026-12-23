-- 데일리 카탈로그 쿼리 (PostgreSQL / Aurora PostgreSQL) — 읽기 전용, 업무 데이터 미수집.
-- pg_settings 는 인스턴스 전역이므로 instance 스코프에서 1회만 수집한다.
-- 변동성 큰 통계(행수/사이즈/last_analyze)는 제외한다.

-- name: parameters
SELECT name, setting, unit, source, boot_val, reset_val, pending_restart, context
  FROM pg_settings
 ORDER BY name

-- name: roles
SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,
       rolreplication, rolbypassrls, rolconnlimit, rolvaliduntil
  FROM pg_roles
 ORDER BY rolname

-- name: role_members
SELECT r.rolname AS role_name, m.rolname AS member_name, am.admin_option
  FROM pg_auth_members am
  JOIN pg_roles r ON r.oid = am.roleid
  JOIN pg_roles m ON m.oid = am.member
 ORDER BY r.rolname, m.rolname

-- name: databases
SELECT d.datname, pg_encoding_to_char(d.encoding) AS encoding, d.datcollate, d.datctype,
       d.datallowconn, d.datconnlimit, d.datistemplate, r.rolname AS owner
  FROM pg_database d
  JOIN pg_roles r ON r.oid = d.datdba
 ORDER BY d.datname

-- name: extensions
SELECT e.extname, e.extversion, n.nspname AS schema_name, e.extrelocatable
  FROM pg_extension e
  JOIN pg_namespace n ON n.oid = e.extnamespace
 ORDER BY e.extname

-- name: schemas
SELECT n.nspname, r.rolname AS owner, n.nspacl::text AS acl
  FROM pg_namespace n
  JOIN pg_roles r ON r.oid = n.nspowner
 WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND n.nspname NOT LIKE 'pg_toast%'
   AND n.nspname NOT LIKE 'pg_temp%'
 ORDER BY n.nspname

-- name: relations
SELECT n.nspname, c.relname, c.relkind, c.relpersistence, c.relrowsecurity, c.relreplident,
       c.relispartition, am.amname AS access_method, r.rolname AS owner, c.reloptions::text AS options,
       c.relacl::text AS acl
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  JOIN pg_roles r ON r.oid = c.relowner
  LEFT JOIN pg_am am ON am.oid = c.relam
 WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND n.nspname NOT LIKE 'pg_toast%'
   AND n.nspname NOT LIKE 'pg_temp%'
 ORDER BY n.nspname, c.relname

-- name: columns
SELECT n.nspname, c.relname, a.attname, a.attnum, format_type(a.atttypid, a.atttypmod) AS data_type,
       a.attnotnull, a.attidentity, a.attgenerated, a.attstorage, a.attcompression,
       col.collname AS collation_name, pg_get_expr(ad.adbin, ad.adrelid) AS column_default
  FROM pg_attribute a
  JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
  LEFT JOIN pg_collation col ON col.oid = a.attcollation
 WHERE a.attnum > 0 AND NOT a.attisdropped
   AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND n.nspname NOT LIKE 'pg_toast%'
   AND n.nspname NOT LIKE 'pg_temp%'
 ORDER BY n.nspname, c.relname, a.attnum

-- name: indexes
SELECT schemaname, tablename, indexname, tablespace, indexdef
  FROM pg_indexes
 WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
 ORDER BY schemaname, tablename, indexname

-- name: constraints
SELECT n.nspname, c.relname, con.conname, con.contype, con.condeferrable, con.convalidated,
       pg_get_constraintdef(con.oid) AS definition
  FROM pg_constraint con
  JOIN pg_class c ON c.oid = con.conrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
 ORDER BY n.nspname, c.relname, con.conname

-- name: views
SELECT n.nspname, c.relname, c.relkind, pg_get_viewdef(c.oid, true) AS definition
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('v', 'm')
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
 ORDER BY n.nspname, c.relname

-- name: routines
SELECT n.nspname, p.proname, pg_get_function_identity_arguments(p.oid) AS arguments,
       l.lanname AS language, p.prokind, p.provolatile, p.proparallel, p.prosecdef,
       p.proconfig::text AS config, p.prosrc AS definition
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
  LEFT JOIN pg_language l ON l.oid = p.prolang
 WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
 ORDER BY n.nspname, p.proname, arguments

-- name: triggers
SELECT n.nspname, c.relname, t.tgname, t.tgenabled, pg_get_triggerdef(t.oid, true) AS definition
  FROM pg_trigger t
  JOIN pg_class c ON c.oid = t.tgrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE NOT t.tgisinternal
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
 ORDER BY n.nspname, c.relname, t.tgname

-- name: publications
SELECT pubname, puballtables, pubinsert, pubupdate, pubdelete, pubtruncate
  FROM pg_publication
 ORDER BY pubname

-- name: visibility
SELECT current_user AS role_name,
       (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS is_superuser,
       pg_has_role(current_user, 'pg_read_all_settings', 'member') AS read_all_settings,
       pg_has_role(current_user, 'pg_read_all_stats', 'member') AS read_all_stats,
       has_database_privilege(current_database(), 'CONNECT') AS can_connect

-- name: role_probe
SELECT pg_is_in_recovery() AS in_recovery,
       host(inet_server_addr()) AS server_addr,
       inet_server_port() AS server_port

-- name: system_identifier
SELECT system_identifier::text AS system_identifier FROM pg_control_system()

-- name: aurora_identity
SELECT aurora_db_instance_identifier() AS instance_id

-- name: aurora_writer
SELECT server_id, session_id
  FROM aurora_replica_status()
 WHERE server_id = %s
