#!/usr/bin/env bash
# files/cleanup-db-users.sh 의 PostgreSQL 경로를 로컬 임시 PostgreSQL 서버에서 실제 SQL 로 실행한다.
#
#   PG_BIN=<initdb·pg_ctl·psql 폴더> PGREAL_DIR=<빈 작업 폴더> bash pgreal.sh start
#   ... bash pgreal.sh scenario <happy|unexpected|external|noadmin|exporter|exporter_global>
#   ... bash pgreal.sh rerun
#   ... bash pgreal.sh stop
#
# 대상은 127.0.0.1 의 임시 서버뿐이다. aws·jq 는 가짜 함수이고 mysql·sqlcmd 는 실행되면 실패한다.
# 마스터는 슈퍼유저가 아닌 CREATEROLE 계정(dbadmin)이다. 암호는 모두 시험용 고정값이다.
set -uo pipefail
: "${PG_BIN:?PG_BIN 에 PostgreSQL 실행 파일 폴더를 지정하세요}"
: "${PGREAL_DIR:?PGREAL_DIR 에 임시 작업 폴더를 지정하세요}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SCRIPT=${CLEANUP_SCRIPT:-$HERE/../../files/cleanup-db-users.sh}
D=$PGREAL_DIR
B=$PG_BIN
PORT=${PGREAL_PORT:-5432}
X=
[ -e "$B/psql.exe" ] && X=.exe
MASTER_PW=fixture-password-not-real
export PGCONNECT_TIMEOUT=5
su_sql() { PGPASSWORD="$(cat "$D/su.pw")" "$B/psql$X" --no-psqlrc -v ON_ERROR_STOP=1 -h 127.0.0.1 -p "$PORT" -U postgres -d postgres -qAt "$@" | tr -d '\r'; }
as_sql() { local user=$1 pw=$2; shift 2; PGPASSWORD="$pw" "$B/psql$X" --no-psqlrc -v ON_ERROR_STOP=1 -h 127.0.0.1 -p "$PORT" -U "$user" -d postgres -qAt "$@" | tr -d '\r'; }

start() {
  mkdir -p "$D"
  rm -rf "$D/data"
  head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$D/su.pw"
  "$B/initdb$X" -D "$D/data" -U postgres --pwfile="$D/su.pw" -A scram-sha-256 -E UTF8 --locale=C >"$D/initdb.log" 2>&1 || { echo INITDB_FAIL; tail -5 "$D/initdb.log"; exit 1; }
  "$B/pg_ctl$X" -D "$D/data" -l "$D/pg.log" -o "-c listen_addresses=127.0.0.1 -c port=$PORT" -w start </dev/null >"$D/pg_ctl.log" 2>&1 || { echo START_FAIL; tail -5 "$D/pg.log"; exit 1; }
  su_sql -c "SHOW server_version_num;"
}
stop() { "$B/pg_ctl$X" -D "$D/data" -m fast -w stop </dev/null >>"$D/pg_ctl.log" 2>&1; }

fixtures() {   # $1 = 추가 시나리오
  su_sql -c "DROP SCHEMA IF EXISTS workshop_07 CASCADE;" >/dev/null 2>&1
  for r in monitor workshop_loadgen ai_ro ai_act exporter; do
    su_sql -c "DO \$\$BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='$r') THEN EXECUTE 'DROP OWNED BY $r'; EXECUTE 'DROP ROLE $r'; END IF; END\$\$;" >/dev/null
  done
  su_sql -c "DO \$\$BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='dbadmin') THEN CREATE ROLE dbadmin LOGIN CREATEROLE CREATEDB PASSWORD '$MASTER_PW'; END IF; END\$\$;
    GRANT pg_monitor, pg_read_all_data, pg_maintain, pg_signal_backend TO dbadmin WITH ADMIN OPTION;
    GRANT CREATE ON DATABASE postgres TO dbadmin;
    CREATE TABLE IF NOT EXISTS public.keep_me (id int); ALTER TABLE public.keep_me OWNER TO dbadmin;" >/dev/null
  # 마스터(dbadmin)가 mkuser·bootstrap·pg-loadgen-init 과 같은 방식으로 만든다
  as_sql dbadmin "$MASTER_PW" -c "CREATE ROLE monitor LOGIN PASSWORD 'm0nitor-local'; GRANT pg_monitor TO monitor;
    CREATE ROLE ai_ro LOGIN PASSWORD 'ro-local'; GRANT pg_monitor TO ai_ro; GRANT pg_read_all_data TO ai_ro;
    ALTER ROLE ai_ro SET default_transaction_read_only = on; ALTER ROLE ai_ro CONNECTION LIMIT 10;
    CREATE ROLE ai_act LOGIN PASSWORD 'act-local'; GRANT pg_monitor, pg_maintain, pg_signal_backend, pg_read_all_data TO ai_act;
    CREATE ROLE workshop_loadgen LOGIN PASSWORD 'loadgen-local';
    CREATE SCHEMA workshop_07; GRANT USAGE, CREATE ON SCHEMA workshop_07 TO workshop_loadgen; GRANT USAGE ON SCHEMA workshop_07 TO ai_act;" >/dev/null || { echo FIXTURE_FAIL; return 1; }
  case "${1:-}" in
    exporter|exporter_global) as_sql dbadmin "$MASTER_PW" -c "CREATE ROLE exporter LOGIN PASSWORD 'exp-local'; GRANT USAGE ON SCHEMA workshop_07 TO exporter;" >/dev/null ;;
  esac
  as_sql workshop_loadgen loadgen-local -c "SET search_path TO workshop_07; CREATE TABLE accounts (id bigint NOT NULL PRIMARY KEY, balance numeric(12,2) NOT NULL); INSERT INTO accounts VALUES (1, 1000), (2, 1000);" >/dev/null || { echo LOADGEN_FAIL; return 1; }
  case "${1:-}" in
    exporter) as_sql workshop_loadgen loadgen-local -c "ALTER DEFAULT PRIVILEGES IN SCHEMA workshop_07 GRANT SELECT ON TABLES TO exporter; GRANT SELECT ON ALL TABLES IN SCHEMA workshop_07 TO exporter;" >/dev/null ;;
    exporter_global) as_sql workshop_loadgen loadgen-local -c "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO exporter;" >/dev/null ;;
    unexpected) as_sql workshop_loadgen loadgen-local -c "CREATE TABLE workshop_07.extra (id int);" >/dev/null ;;
    external) su_sql -c "CREATE TABLE public.ai_owned (id int); ALTER TABLE public.ai_owned OWNER TO ai_act;" >/dev/null ;;
    noadmin) su_sql -c "DROP ROLE ai_ro; CREATE ROLE ai_ro LOGIN PASSWORD 'ro-local'; GRANT pg_monitor TO ai_ro;" >/dev/null ;;
  esac
  [ "${1:-}" = external ] || su_sql -c "DROP TABLE IF EXISTS public.ai_owned;" >/dev/null
}

state() {
  printf 'roles=%s schema=%s keep_me=%s dbadmin=%s\n' \
    "$(su_sql -c "SELECT coalesce(string_agg(rolname, ',' ORDER BY rolname), '-') FROM pg_roles WHERE rolname IN ('monitor','workshop_loadgen','ai_ro','ai_act');")" \
    "$(su_sql -c "SELECT count(*) FROM pg_namespace WHERE nspname='workshop_07';")" \
    "$(su_sql -c "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename='keep_me';")" \
    "$(su_sql -c "SELECT count(*) FROM pg_roles WHERE rolname='dbadmin';")"
}

run_cleanup() {   # $1 = DBOPS_DELETE, $2 = 확인 입력
  ( aws() { case "$*" in *describe-db-clusters*) echo 127.0.0.1 ;; *get-secret-value*) echo '{}' ;; *) return 86 ;; esac; }
    jq() { case "$*" in *username*) echo dbadmin ;; *password*) echo "$MASTER_PW" ;; *) return 86 ;; esac; }
    psql() {   # 도우미는 -p 5432 로 접속한다. 임시 서버 포트로 바꿔 준다.
      local a=()
      while [ $# -gt 0 ]; do
        if [ "$1" = -p ] && [ "${2:-}" = 5432 ]; then a+=(-p "$PORT"); shift 2; else a+=("$1"); shift; fi
      done
      "$B/psql$X" "${a[@]}" | tr -d '\r'
    }
    dbops-mysql() { echo "dbops-mysql must not run" >&2; return 86; }
    sqlcmd() { echo "sqlcmd must not run" >&2; return 86; }
    export -f aws jq psql dbops-mysql sqlcmd
    export B X PORT MASTER_PW DBOPS_REGION=ap-northeast-2 DBOPS_PG_CLUSTER=labdb-pg DBOPS_PG_SECRET=labdb/postgresql/master \
      DBOPS_MYSQL_CLUSTER= DBOPS_MYSQL_SECRET= DBOPS_SQL_INSTANCE= DBOPS_SQL_SECRET= DBOPS_RO_USER=ai_ro DBOPS_ACT_USER=ai_act DBOPS_DELETE="$1"
    printf '%s\n' "$2" | bash "$SCRIPT" ) > "$D/out.txt" 2> "$D/err.txt"
  echo "rc=$?"
  echo "--- stdout"; cat "$D/out.txt"; echo "--- stderr"; cat "$D/err.txt"
  grep -c "$MASTER_PW" "$D/out.txt" "$D/err.txt" | sed 's/^/secret_hits /'
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  scenario)
    echo "=== scenario ${2:-happy}"
    fixtures "${2:-}" || exit 1
    echo "before: $(state)"
    echo "## list only"; run_cleanup 0 ""
    echo "after list: $(state)"
    echo "## delete"; run_cleanup 1 DELETE-DBOPS-USERS
    echo "after delete: $(state)"
    ;;
  rerun) echo "## rerun delete"; run_cleanup 1 DELETE-DBOPS-USERS; echo "after rerun: $(state)" ;;
  *) echo "usage: pgreal.sh start|scenario <name>|rerun|stop" >&2; exit 2 ;;
esac
