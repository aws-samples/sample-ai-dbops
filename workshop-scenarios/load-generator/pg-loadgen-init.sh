#!/usr/bin/env bash
# Runs once as the DB admin; only this initContainer sees PG admin credentials.
set -euo pipefail
: "${PG_LOADGEN_PASSWORD:?}"
# 선택 케이스는 루프 전에 한 번에 검증·정규화한다. 미설정/빈 값은 스키마 0개로 조용히
# 성공하지 않고 거부한다(fail closed). 문법은 loadgen-common.sh 의 parse_cases 와 같다.
: "${WORKSHOP_ENABLED_CASES:?WORKSHOP_ENABLED_CASES must be set (07, all, none)}"
SELECTED_CASES=()
parse_selected_cases() {
  local raw="$WORKSHOP_ENABLED_CASES" token number tokens=()
  SELECTED_CASES=()
  if [[ "$raw" == all ]]; then
    SELECTED_CASES=(07)
    return 0
  fi
  [[ "$raw" == none ]] && return 0
  read -r -a tokens <<< "${raw//,/ }"
  ((${#tokens[@]})) || { echo 'empty case selection' >&2; return 1; }
  for token in "${tokens[@]}"; do
    [[ "$token" =~ ^0?7$ ]] || { echo "invalid case: $token (07, all, none)" >&2; return 1; }
    printf -v number '%02d' "$((10#$token))"
    [[ " ${SELECTED_CASES[*]-} " == *" $number "* ]] || SELECTED_CASES+=("$number")
  done
}
parse_selected_cases
# 상태 파일 경로를 외부에서 바꿀 수 있게 한다(컨테이너 밖 단독 admin 준비 실행 지원).
WORKSHOP_STATE_DIR="${WORKSHOP_STATE_DIR:-/workshop-state}"
mkdir -p "$WORKSHOP_STATE_DIR"
[[ "$PG_LOADGEN_PASSWORD" =~ ^[a-f0-9]{48}$ ]] || { echo 'invalid generated loadgen password' >&2; exit 1; }
PSQL() { psql --no-psqlrc -v ON_ERROR_STOP=1 -qAt "$@"; }
# Reject inherited elevated roles or unrecognized outbound grants; PG16+ creator ADMIN is expected.
role_risk="$(PSQL -c "SELECT count(*) FROM pg_roles r WHERE r.rolname='workshop_loadgen' AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid) OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.roleid=r.oid AND m.member <> (SELECT oid FROM pg_roles WHERE rolname=current_user)));")"
[[ "$role_risk" == 0 ]] || { echo 'workshop_loadgen has unexpected privileges' >&2; exit 1; }
# Generated hex is validated above; never pass it in a process argv.
PSQL -f - >/dev/null <<SQL
SELECT 'CREATE ROLE workshop_loadgen LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='workshop_loadgen') \gexec
ALTER ROLE workshop_loadgen LOGIN PASSWORD '${PG_LOADGEN_PASSWORD}';
-- The 90s pg_sleep of the lock holder cannot use a role-wide timeout.
ALTER ROLE workshop_loadgen RESET statement_timeout;
ALTER ROLE workshop_loadgen RESET idle_in_transaction_session_timeout;
SQL
# Admin creates only selected schemas; new tables are owned by loadgen on first bootstrap.
# Existing tables created by another role may require manual fixture reset/ownership repair.
# No schema grants outside explicitly selected workshop schemas.
exporter_present="$(PSQL -c "SELECT count(*) FROM pg_roles WHERE rolname='exporter';")"
[[ "$exporter_present" == 0 || "$exporter_present" == 1 ]] || { echo 'exporter role lookup failed' >&2; exit 1; }
# 에이전트 조치 계정(bootstrap 이 만든 dbagent_action)은 스키마 USAGE 가 있어야 이름으로 VACUUM/ANALYZE 할 수 있다.
#   bootstrap 은 그 시점에 있던 workshop_* 에만 USAGE 를 주므로, 여기서 새로 만든 스키마에는 권한이 없어
#   승인된 VACUUM 이 "permission denied for schema" 로 실패한다. 객체 권한은 주지 않는다(pg_maintain 으로 충분).
action_present="$(PSQL -c "SELECT count(*) FROM pg_roles WHERE rolname='dbagent_action';")"
[[ "$action_present" == 0 || "$action_present" == 1 ]] || { echo 'dbagent_action role lookup failed' >&2; exit 1; }
# 관리자는 스키마 생성/소유 권한과 exporter 의 스키마 USAGE 까지만 처리한다.
# ALTER DEFAULT PRIVILEGES FOR ROLE workshop_loadgen 는 현재 사용자가 그 역할의
# 멤버(SET/INHERIT)여야 하는데, PG16+ 는 생성자에게 ADMIN 만 주므로 관리자에게
# 임시/영구 멤버십을 부여하지 않고는 할 수 없다. 그래서 자기 기본권한 변경은
# workshop_loadgen 자신이 pg-loadgen.sh 에서 수행한다(관리자 멤버십 불필요).
for number in ${SELECTED_CASES[@]+"${SELECTED_CASES[@]}"}; do
  PSQL -c "CREATE SCHEMA IF NOT EXISTS workshop_${number}; GRANT USAGE, CREATE ON SCHEMA workshop_${number} TO workshop_loadgen;" >/dev/null
  if [[ "$action_present" == 1 ]]; then
    PSQL -c "GRANT USAGE ON SCHEMA workshop_${number} TO dbagent_action;" >/dev/null
  fi
  if [[ "$exporter_present" == 1 ]]; then
    PSQL -c "GRANT USAGE ON SCHEMA workshop_${number} TO exporter;" >/dev/null
  fi
done
