#!/usr/bin/env bash
# =============================================================================
# PostgreSQL 부하 생성기: 시나리오 07 (3단 잠금 블로킹 체인) 하나만 구동한다. 통합 시험용.
# 컨테이너 엔트리포인트. 접속: 환경변수 PGHOST, PGUSER, PGPASSWORD, PGPORT, PGDATABASE
#
#   - 케이스 실패 격리/유한 재시도/health 는 loadgen-common.sh 참고.
#   - 고정 10행이 있는지 확인한다(fixture_check_07). 부족하면 부하를 띄우지 않는다.
#   - LOADGEN_MODE=bootstrap 이면 부하를 전혀 시작하지 않고 스키마/고정 행만 준비하고 끝낸다.
#     이때 소유권 문제를 막기 위해 current_user 가 workshop_loadgen 인지 확인한다
#     (관리자로 준비하면 테이블 소유자가 관리자가 되어 이후 loadgen 이 실패한다).
# =============================================================================
set -uo pipefail
: "${PGPORT:=5432}"
: "${PGDATABASE:=postgres}"
export PGHOST PGUSER PGPASSWORD PGPORT PGDATABASE
# 부하 생성 세션 식별용 application_name
export PGAPPNAME="dbops_workshop_loadgen"
PSQL() { psql --no-psqlrc -v ON_ERROR_STOP=1 -qAt "$@"; }
LOADGEN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${LOADGEN_DIR}/loadgen-common.sh"
# 시드 테이블 소유자여야 하는 역할. 단독 시드 실행 시 이 값으로 검증한다.
PG_LOADGEN_ROLE="${PG_LOADGEN_ROLE:-workshop_loadgen}"

# ── 시드 전역 락(엔진당 1세션 유지) ─────────────────────────────────────────
seed_lock_client() { PSQL -f -; }
seed_lock_token_ok() { printf 'SEEDLOCK=t'; }
seed_lock_token_busy() { printf 'SEEDLOCK=f'; }
seed_lock_sql() {
  cat <<SQL
SELECT 'SEEDLOCK=' || pg_try_advisory_lock(hashtext('dbops_workshop_seed_all'));
SELECT pg_sleep(${SEED_LOCK_TTL_SECONDS:-7200});
SQL
}

# ── 픽스처(고정 행) 검증 ──────────────────────────────────────────────────
pg_count() { sql_value "$1" PSQL -c "SELECT count(*) FROM $2;"; }

# pg_fixture_expect <case> <schema.table> <want>
pg_fixture_expect() {
  local number="$1" table="$2" want="$3" have
  have="$(pg_count "$number" "$table")" || { FIXTURE_LAST_STATE=UNVERIFIED; FIXTURE_LAST_DETAIL="$table=unreadable"; return 1; }
  [[ "$have" =~ ^[0-9]+$ ]] || { FIXTURE_LAST_STATE=UNVERIFIED; FIXTURE_LAST_DETAIL="$table=non-numeric"; return 1; }
  if ((have >= want)); then
    FIXTURE_LAST_STATE=OK; FIXTURE_LAST_DETAIL="$table=$have/$want"
    log "case $number fixture OK: $table=$have rows (>= $want)"
    return 0
  fi
  FIXTURE_LAST_STATE=SHORT; FIXTURE_LAST_DETAIL="$table=$have/$want"
  fail "case $number: $table 행수 부족($have<$want). 이 픽스처는 부트스트랩이 복원해야 한다."
  return 1
}

fixture_check_07() { pg_fixture_expect 07 workshop_07.accounts 10; }

# ── 07 Lock Blocking Chain: 3단 블로킹 (A홀드 ← B ← C) 상시 재생성 ──────────
loop_07() { while true; do
  local root middle leaf
  PSQL -c "SET search_path TO workshop_07; BEGIN; UPDATE accounts SET balance=balance-1 WHERE id=1; SELECT pg_sleep(90); ROLLBACK;" >/dev/null & root=$!
  sleep 3
  PSQL -c "SET search_path TO workshop_07; BEGIN; UPDATE accounts SET balance=balance-1 WHERE id=2; UPDATE accounts SET balance=balance-1 WHERE id=1; ROLLBACK;" >/dev/null & middle=$!
  sleep 3
  PSQL -c "SET search_path TO workshop_07; BEGIN; UPDATE accounts SET balance=balance-1 WHERE id=2; ROLLBACK;" >/dev/null & leaf=$!
  join_sessions "$root" "$middle" "$leaf" || { fail "PG07 lock chain sessions failed"; return 1; }
  bump_success 07
  sleep 5
done; }

# ── exporter 조회 권한 준비 (관리자 멤버십 없이 loadgen 자신이 수행) ─────────
# 관리자 initContainer 는 스키마 생성/소유 권한과 exporter 의 스키마 USAGE 까지만 한다.
# ALTER DEFAULT PRIVILEGES FOR ROLE workshop_loadgen 는 관리자가 그 역할의 멤버여야
# 하므로(PG16+ 는 생성자에게 ADMIN 만 부여) 관리자에게 멤버십을 주지 않기 위해
# 자기 기본권한은 소유자인 workshop_loadgen 이 직접 바꾼다. 부하/시드보다 먼저 실행해야
# 이후 생성되는 테이블에 적용된다. exporter 역할이 없으면 건너뛴다.
pg_exporter_prepare() {
  local number who exporter_present rc=0
  who="$(PSQL -c "SELECT current_user;" 2>/dev/null)" || { fail "current_user 확인 실패"; return 1; }
  if [[ "$who" != "$PG_LOADGEN_ROLE" ]]; then
    fail "exporter 기본권한은 소유자($PG_LOADGEN_ROLE)만 바꿀 수 있다(현재 '$who'). PGUSER 를 확인한다."
    return 1
  fi
  exporter_present="$(PSQL -c "SELECT count(*) FROM pg_roles WHERE rolname='exporter';" 2>/dev/null)" \
    || { fail "exporter 역할 조회 실패"; return 1; }
  # 쓰레기/빈 응답을 'exporter 없음'으로 숨기지 않는다. 0 또는 1 만 인정한다.
  if [[ "$exporter_present" != 0 && "$exporter_present" != 1 ]]; then
    fail "exporter 역할 조회 결과가 0/1 이 아니다('$exporter_present'). 권한 준비 상태를 확인할 수 없어 진행하지 않는다."
    return 1
  fi
  if [[ "$exporter_present" == 0 ]]; then
    log "exporter 역할이 없다: 조회 권한 준비를 건너뛴다(메트릭 수집은 별도 확인 필요)"
    return 0
  fi
  for number in "${ENABLED_CASES[@]+"${ENABLED_CASES[@]}"}"; do
    # 자기 소유로 앞으로 만들 테이블. 실패하면 메트릭이 비어도 모르게 되므로 치명으로 본다.
    if ! PSQL -c "ALTER DEFAULT PRIVILEGES IN SCHEMA workshop_${number} GRANT SELECT ON TABLES TO exporter;" >/dev/null; then
      fail "case $number: exporter 기본 SELECT 권한 설정 실패(스키마 workshop_${number}). 관리자 initContainer 의 스키마/USAGE 준비와 PGUSER 소유권을 확인한다."
      rc=1
      continue
    fi
    # 이미 있는 테이블. 다른 역할이 소유한 테이블은 여기서 부여할 수 없다. 메트릭이 비는 것을
    # 성공으로 숨기지 않기 위해 실패는 fail closed 로 처리한다.
    # 한계: PostgreSQL 은 비소유 테이블을 건너뛰며 WARNING 만 내고 rc=0 을 돌려줄 수 있어
    #       이 검사만으로 전부 검출되지는 않는다(소유권 검출은 tools/run-bounded.sh 가 담당).
    if ! PSQL -c "GRANT SELECT ON ALL TABLES IN SCHEMA workshop_${number} TO exporter;" >/dev/null; then
      fail "case $number: 기존 테이블에 exporter SELECT 부여 실패. workshop_${number} 안에 $PG_LOADGEN_ROLE 소유가 아닌 테이블이 있을 수 있다(수동 소유권/권한 조치 필요)."
      rc=1
      continue
    fi
  done
  return "$rc"
}

main() {
  parse_cases || return 1
  if ((${#ENABLED_CASES[@]})); then
    until PSQL -c "SELECT 1" >/dev/null 2>&1; do log "waiting for postgresql..."; sleep 5; done
  fi
  if ((${#ENABLED_CASES[@]})); then
    pg_exporter_prepare || return 1
  fi
  if [[ "$LOADGEN_MODE" == bootstrap ]]; then
    log "LOADGEN_MODE=bootstrap: 스키마/샘플 데이터만 준비하고 부하는 시작하지 않는다"
    ((${#ENABLED_CASES[@]})) || { log "선택된 케이스 없음(none): 할 일이 없다"; return 0; }
    # 관리자로 시드하면 테이블 소유자가 관리자가 되어 이후 loadgen 이 권한 실패한다.
    local who
    who="$(PSQL -c "SELECT current_user;" 2>/dev/null)" || { fail "current_user 확인 실패"; return 1; }
    if [[ "$who" != "$PG_LOADGEN_ROLE" ]]; then
      fail "bootstrap-only 는 PGUSER=$PG_LOADGEN_ROLE 로 실행해야 한다(현재 '$who'). 관리자로 시드하면 테이블 소유권이 어긋나 이후 부하가 실패한다. 관리자 작업(역할/스키마/확장)은 pg-loadgen-init.sh 로 먼저 수행한다."
      return 1
    fi
    run_bootstrap_only postgresql PSQL
    return $?
  fi
  launch_loops postgresql PSQL
}
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
