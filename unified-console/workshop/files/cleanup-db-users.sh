#!/usr/bin/env bash
set -euo pipefail
set +x

: "${DBOPS_REGION:?리전을 입력하세요}"
if [ -z "${DBOPS_PG_CLUSTER:-}${DBOPS_MYSQL_CLUSTER:-}${DBOPS_SQL_INSTANCE:-}" ]; then
  echo '정리할 PostgreSQL·MySQL·SQL Server DB를 하나 이상 입력하세요.' >&2
  exit 1
fi
for engine in PG MYSQL SQL; do
  case "$engine" in
    PG) id=${DBOPS_PG_CLUSTER:-}; secret=${DBOPS_PG_SECRET:-} ;;
    MYSQL) id=${DBOPS_MYSQL_CLUSTER:-}; secret=${DBOPS_MYSQL_SECRET:-} ;;
    SQL) id=${DBOPS_SQL_INSTANCE:-}; secret=${DBOPS_SQL_SECRET:-} ;;
  esac
  [ -z "$id" ] || [ -n "$secret" ] || { echo '선택한 DB의 마스터 시크릿 이름을 입력하세요.' >&2; exit 1; }
done
if [ -n "${DBOPS_PG_CLUSTER:-}${DBOPS_MYSQL_CLUSTER:-}" ]; then
  if [ -n "${DBOPS_RO_USER:-}${DBOPS_ACT_USER:-}" ]; then
    : "${DBOPS_RO_USER:?4-2의 읽기 전용 계정 이름을 입력하세요}"
    : "${DBOPS_ACT_USER:?4-2의 조치 계정 이름을 입력하세요}"
    for role in "$DBOPS_RO_USER" "$DBOPS_ACT_USER"; do
      case "$role" in ''|[!a-z]*|*[!a-z0-9_]*) echo '계정 이름은 소문자·숫자·밑줄만 허용합니다.' >&2; exit 1 ;; esac
      case "$role" in admin|root|postgres|rds*|pg_*|monitor|workshop_loadgen)
        echo '관리자·시스템·모니터링 계정 이름은 AI 계정으로 사용할 수 없습니다.' >&2; exit 1 ;;
      esac
    done
    [ "$DBOPS_RO_USER" != "$DBOPS_ACT_USER" ] || { echo '두 AI 계정 이름은 달라야 합니다.' >&2; exit 1; }
  fi
fi
for id in "${DBOPS_PG_CLUSTER:-}" "${DBOPS_MYSQL_CLUSTER:-}" "${DBOPS_SQL_INSTANCE:-}"; do
  case "$id" in *[!a-zA-Z0-9_-]*) echo 'DB 식별자를 확인하세요.' >&2; exit 1 ;; esac
done

load_credentials() {
  secret_json=$(aws secretsmanager get-secret-value --region "$DBOPS_REGION" --secret-id "$1" --query SecretString --output text)
  DB_USER=$(printf '%s' "$secret_json" | jq -er '.username | strings | select(length > 0)')
  DB_PASSWORD=$(printf '%s' "$secret_json" | jq -er '.password | strings | select(length > 0)')
  unset secret_json
  case "$DB_USER" in monitor|workshop_loadgen) echo '마스터 계정이 정리 대상과 겹칩니다.' >&2; exit 1 ;; esac
  if [ -n "${DBOPS_RO_USER:-}" ] && [ -n "${DBOPS_PG_CLUSTER:-}${DBOPS_MYSQL_CLUSTER:-}" ]; then
    [ "$DB_USER" != "$DBOPS_RO_USER" ] && [ "$DB_USER" != "$DBOPS_ACT_USER" ] || {
      echo '마스터 계정이 AI 정리 대상과 겹칩니다.' >&2; exit 1;
    }
  fi
}
trap 'unset PGPASSWORD MYSQL_PWD SQLCMDPASSWORD DB_PASSWORD PG_PASSWORD MYSQL_PASSWORD SQL_PASSWORD' EXIT

if [ -n "${DBOPS_PG_CLUSTER:-}" ]; then
  PG_HOST=$(aws rds describe-db-clusters --region "$DBOPS_REGION" --db-cluster-identifier "$DBOPS_PG_CLUSTER" --query 'DBClusters[0].Endpoint' --output text)
  [ -n "$PG_HOST" ] && [ "$PG_HOST" != None ] || { echo 'PostgreSQL 주소를 찾지 못했습니다.' >&2; exit 1; }
  load_credentials "$DBOPS_PG_SECRET"
  PG_USER=$DB_USER PG_PASSWORD=$DB_PASSWORD
  export PGPASSWORD=$PG_PASSWORD
fi
if [ -n "${DBOPS_MYSQL_CLUSTER:-}" ]; then
  MYSQL_HOST=$(aws rds describe-db-clusters --region "$DBOPS_REGION" --db-cluster-identifier "$DBOPS_MYSQL_CLUSTER" --query 'DBClusters[0].Endpoint' --output text)
  [ -n "$MYSQL_HOST" ] && [ "$MYSQL_HOST" != None ] || { echo 'MySQL 주소를 찾지 못했습니다.' >&2; exit 1; }
  load_credentials "$DBOPS_MYSQL_SECRET"
  MYSQL_USER=$DB_USER MYSQL_PASSWORD=$DB_PASSWORD
  export MYSQL_PWD=$MYSQL_PASSWORD
fi
if [ -n "${DBOPS_SQL_INSTANCE:-}" ]; then
  SQL_HOST=$(aws rds describe-db-instances --region "$DBOPS_REGION" --db-instance-identifier "$DBOPS_SQL_INSTANCE" --query 'DBInstances[0].Endpoint.Address' --output text)
  [ -n "$SQL_HOST" ] && [ "$SQL_HOST" != None ] || { echo 'SQL Server 주소를 찾지 못했습니다.' >&2; exit 1; }
  load_credentials "$DBOPS_SQL_SECRET"
  SQL_USER=$DB_USER SQL_PASSWORD=$DB_PASSWORD
  export SQLCMDPASSWORD=$SQL_PASSWORD
fi
unset DB_USER DB_PASSWORD

pg() { psql --no-psqlrc -v ON_ERROR_STOP=1 -h "$PG_HOST" -p 5432 -U "$PG_USER" -d postgres "$@"; }
my() { dbops-mysql --host="$MYSQL_HOST" --port=3306 --user="$MYSQL_USER" --protocol=TCP --batch --skip-column-names "$@"; }
sql() { sqlcmd -S "$SQL_HOST,1433" -U "$SQL_USER" -C -l 10 -b -W -h -1 "$@"; }

if [ -n "${DBOPS_PG_CLUSTER:-}" ]; then
  printf 'PostgreSQL %s: 지울 후보 역할과 실습 스키마·테이블\n' "$DBOPS_PG_CLUSTER"
  pg -tAc "SELECT rolname FROM pg_roles WHERE rolname IN ('monitor', 'workshop_loadgen'${DBOPS_RO_USER:+, '$DBOPS_RO_USER', '$DBOPS_ACT_USER'}) ORDER BY rolname;"
  pg -tAc "SELECT schema_name FROM information_schema.schemata WHERE schema_name = 'workshop_07';"
  pg -tAc "SELECT tablename FROM pg_tables WHERE schemaname = 'workshop_07';"
fi
if [ -n "${DBOPS_MYSQL_CLUSTER:-}" ]; then
  printf 'MySQL %s: 지울 후보 사용자(호스트 %%만)\n' "$DBOPS_MYSQL_CLUSTER"
  my_users="'monitor'@'%'"
  if [ -n "${DBOPS_RO_USER:-}" ]; then my_users="$my_users, '$DBOPS_RO_USER'@'%', '$DBOPS_ACT_USER'@'%'"; fi
  my -e "SELECT User, Host FROM mysql.user WHERE Host = '%' AND User IN ('monitor'${DBOPS_RO_USER:+, '$DBOPS_RO_USER', '$DBOPS_ACT_USER'});"
fi
pg_preflight() {
  unexpected=$(pg -tAc "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid WHERE n.nspname = 'workshop_07' AND c.relkind IN ('r','p','v','m','S','f') AND c.relname <> 'accounts';")
  [ "$unexpected" = 0 ] || { echo '실습 스키마에 예상 외 객체가 있어 삭제 전에 중단합니다.' >&2; exit 1; }
  pg_roles=()
  pg_version=$(pg -tAc 'SHOW server_version_num;')
  case "$pg_version" in ''|*[!0-9]*) echo 'PostgreSQL 서버 버전을 확인할 수 없어 중단합니다.' >&2; exit 1 ;; esac
  for role in monitor workshop_loadgen ${DBOPS_RO_USER:+"$DBOPS_RO_USER"} ${DBOPS_ACT_USER:+"$DBOPS_ACT_USER"}; do
    count=$(pg -tAc "SELECT count(*) FROM pg_roles WHERE rolname = '$role';")
    [ "$count" = 0 ] && continue
    [ "$count" = 1 ] || { echo '역할 조회 결과가 올바르지 않아 중단합니다.' >&2; exit 1; }
    external=$(pg -tAc "SELECT count(*) FROM pg_shdepend d WHERE d.refclassid = 'pg_authid'::regclass AND d.refobjid = (SELECT oid FROM pg_roles WHERE rolname = '$role') AND d.deptype = 'o' AND NOT (d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) AND ((d.classid = 'pg_class'::regclass AND d.objid IN (SELECT c.oid FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid WHERE n.nspname = 'workshop_07')) OR (d.classid = 'pg_default_acl'::regclass AND d.objid IN (SELECT a.oid FROM pg_default_acl a JOIN pg_namespace n ON a.defaclnamespace = n.oid WHERE n.nspname = 'workshop_07'))));")
    [ "$external" = 0 ] || { echo "$role 소유 객체가 실습 스키마 밖에 남아 있습니다. DB 소유자에게 확인하세요." >&2; exit 1; }
    if [ "$pg_version" -ge 160000 ]; then
      can_manage=$(pg -tAc "SELECT pg_has_role(current_user, '$role', 'MEMBER WITH ADMIN OPTION');")
    else
      can_manage=$(pg -tAc "SELECT (SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user) AND NOT rolsuper FROM pg_roles WHERE rolname = '$role';")
    fi
    [ "$can_manage" = t ] || { echo "$role 역할의 소유 객체를 정리할 권한이 없어 변경 전에 중단합니다. DB 소유자에게 확인하세요." >&2; exit 1; }
    pg_roles+=("$role")
  done
}
mysql_preflight() {
  definers=$(my -e "SELECT COUNT(*) FROM (
    SELECT DEFINER FROM information_schema.ROUTINES
    UNION ALL SELECT DEFINER FROM information_schema.VIEWS
    UNION ALL SELECT DEFINER FROM information_schema.TRIGGERS
    UNION ALL SELECT DEFINER FROM information_schema.EVENTS
  ) AS owned WHERE DEFINER IN ('monitor@%'${DBOPS_RO_USER:+, '$DBOPS_RO_USER@%', '$DBOPS_ACT_USER@%'});")
  [ "$definers" = 0 ] || { echo 'MySQL 삭제 대상이 DEFINER로 쓰인 뷰·루틴·트리거·이벤트가 있거나 확인에 실패했습니다. 변경 전에 중단합니다.' >&2; exit 1; }
}
sql_server_preflight() {
  sessions=$(sql -Q "SET NOCOUNT ON; SELECT COUNT(*) FROM sys.dm_exec_sessions WHERE login_name = N'monitor';")
  [ "$sessions" = 0 ] || { echo "SQL Server monitor 접속 세션 $sessions: 자동 종료하지 않습니다. 변경 전에 중단합니다." >&2; exit 1; }
  safe=$(sql -Q "SET NOCOUNT ON;
    IF EXISTS (SELECT 1 FROM sys.databases WHERE database_id > 4 AND name <> N'rdsadmin' AND state_desc <> 'ONLINE')
      THROW 51001, '오프라인 사용자 DB에서 monitor 사용자를 확인할 수 없습니다. 삭제를 중단합니다.', 1;
    DECLARE @db sysname, @check nvarchar(max), @found int;
    DECLARE dbs CURSOR LOCAL FAST_FORWARD FOR
      SELECT name FROM sys.databases WHERE database_id > 4 AND name <> N'rdsadmin' AND state_desc = 'ONLINE' AND is_read_only = 1;
    OPEN dbs;
    FETCH NEXT FROM dbs INTO @db;
    WHILE @@FETCH_STATUS = 0
    BEGIN
      SET @found = 0;
      SET @check = N'USE ' + QUOTENAME(@db) + N'; SELECT @count = COUNT(*) FROM sys.database_principals WHERE name = N''monitor'';';
      EXEC sys.sp_executesql @check, N'@count int OUTPUT', @count = @found OUTPUT;
      IF @found <> 0 THROW 51002, '읽기 전용 DB에 monitor 사용자가 남아 있습니다. 삭제를 중단합니다.', 1;
      FETCH NEXT FROM dbs INTO @db;
    END
    CLOSE dbs;
    DEALLOCATE dbs;
    SELECT 0;")
  [ "$safe" = 0 ] || { echo 'SQL Server 읽기 전용·오프라인 DB 사전 확인에 실패했습니다. 변경 전에 중단합니다.' >&2; exit 1; }
}
if [ -n "${DBOPS_SQL_INSTANCE:-}" ]; then
  printf 'SQL Server %s: monitor 로그인·접속 세션과 사용자 DB 목록\n' "$DBOPS_SQL_INSTANCE"
  sql -Q "SET NOCOUNT ON; SELECT name FROM sys.server_principals WHERE name = N'monitor'; SELECT name FROM sys.databases WHERE database_id > 4 AND name <> N'rdsadmin' AND state_desc = 'ONLINE' AND is_read_only = 0;"
  echo '각 사용자 DB의 monitor 사용자가 있으면 삭제합니다. 다른 DB 계정은 건드리지 않습니다.'
fi

if [ -n "${DBOPS_PG_CLUSTER:-}" ]; then pg_preflight; fi
if [ -n "${DBOPS_MYSQL_CLUSTER:-}" ]; then mysql_preflight; fi
if [ -n "${DBOPS_SQL_INSTANCE:-}" ]; then sql_server_preflight; fi

if [ "${DBOPS_DELETE:-}" != 1 ]; then
  echo '목록만 표시했습니다. 실습 전용 계정·테이블·스키마인지 확인한 뒤 DBOPS_DELETE=1로 다시 실행하세요.'
  exit 0
fi
printf '%s' '위 목록의 워크샵 계정·객체만 지우려면 DELETE-DBOPS-USERS 입력: '
IFS= read -r confirmation || exit 1
[ "$confirmation" = DELETE-DBOPS-USERS ] || { echo '취소했습니다. DB를 변경하지 않았습니다.'; exit 1; }

if [ -n "${DBOPS_PG_CLUSTER:-}" ]; then pg_preflight; fi
if [ -n "${DBOPS_MYSQL_CLUSTER:-}" ]; then mysql_preflight; fi
if [ -n "${DBOPS_SQL_INSTANCE:-}" ]; then sql_server_preflight; fi

if [ -n "${DBOPS_SQL_INSTANCE:-}" ]; then
  sql -Q "SET NOCOUNT ON; SET XACT_ABORT ON;
BEGIN TRY
  DECLARE @db sysname, @command nvarchar(max);
  DECLARE dbs CURSOR LOCAL FAST_FORWARD FOR SELECT name FROM sys.databases WHERE database_id > 4 AND name <> N'rdsadmin' AND state_desc = 'ONLINE' AND is_read_only = 0;
  OPEN dbs;
  FETCH NEXT FROM dbs INTO @db;
  WHILE @@FETCH_STATUS = 0
  BEGIN
    SET @command = N'USE ' + QUOTENAME(@db) + N'; IF EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N''monitor'') DROP USER [monitor];';
    EXEC sys.sp_executesql @command;
    FETCH NEXT FROM dbs INTO @db;
  END
  CLOSE dbs;
  DEALLOCATE dbs;
END TRY
BEGIN CATCH
  THROW;
END CATCH"
  sql -Q "SET NOCOUNT ON;
    IF EXISTS (SELECT 1 FROM sys.dm_exec_sessions WHERE login_name = N'monitor')
      THROW 51003, 'monitor 세션이 남아 있어 로그인을 지우지 않습니다.', 1;
    IF EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'monitor') DROP LOGIN [monitor];"
fi
if [ -n "${DBOPS_PG_CLUSTER:-}" ]; then
  pg -c 'BEGIN; DROP TABLE IF EXISTS workshop_07.accounts; DROP SCHEMA IF EXISTS workshop_07; COMMIT;'
  for role in "${pg_roles[@]}"; do
    pg -c "BEGIN; GRANT \"$role\" TO CURRENT_USER; REASSIGN OWNED BY \"$role\" TO CURRENT_USER; DROP OWNED BY \"$role\"; DROP ROLE \"$role\"; COMMIT;"
  done
fi
if [ -n "${DBOPS_MYSQL_CLUSTER:-}" ]; then my -e "DROP USER IF EXISTS $my_users;"; fi
echo '선택한 DB의 워크샵 계정·객체 정리를 마쳤습니다. 조회하여 남은 항목을 확인하세요.'
