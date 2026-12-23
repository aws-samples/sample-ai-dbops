#!/usr/bin/env bash
# =============================================================================
# MySQL 부하 생성기: 시나리오 07 (잠금 블로킹 체인) 하나만 구동한다. 통합 시험용.
# 컨테이너 엔트리포인트. 접속: 환경변수 MYSQL_HOST, MYSQL_USER, MYSQL_PWD, MYSQL_PORT
#
#   - 케이스 실패 격리/유한 재시도/health 는 loadgen-common.sh 참고.
#   - 고정 5행이 있는지 확인한다(fixture_check_07). 부족하면 부하를 띄우지 않는다.
#   - LOADGEN_MODE=bootstrap 이면 부하를 전혀 시작하지 않고 스키마/고정 행만 준비하고 끝낸다.
# =============================================================================
set -uo pipefail
: "${MYSQL_PORT:=3306}"
LOADGEN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${LOADGEN_DIR}/loadgen-common.sh"

# ── MySQL 클라이언트: mysql CLI 대신 dbops-mysql.py (PyMySQL) ───────────────
# 이미지는 Python slim 이므로 mysql 클라이언트가 없다. dbops-mysql.py 와 requirements-mysql.txt 는
# tools/loadgen.py 가 만드는 Job 의 loadgen-scripts ConfigMap 으로 주입된다. 비밀번호는 MYSQL_PWD 환경변수.
# PyMySQL 은 해시 고정(--require-hashes, wheel 만)으로 첫 사용 시 한 번만 설치한다. 선택 케이스가 없는
# none(IDLE)에서는 호출되지 않는다. 이미지 안에 PyMySQL 이 없고 PyPI 에 닿지 못하면 고정 메시지로 실패(fail-closed)하며 대기 루프에 들어가지 않는다.
DBOPS_MYSQL="${DBOPS_MYSQL:-$LOADGEN_DIR/dbops-mysql.py}"
PYMYSQL_TARGET="${PYMYSQL_TARGET:-/tmp/loadgen-pydeps}"
PYMYSQL_REQUIREMENTS="${PYMYSQL_REQUIREMENTS:-$LOADGEN_DIR/requirements-mysql.txt}"
ensure_pymysql() {
  [[ -f "$DBOPS_MYSQL" ]] || { fail "dbops-mysql.py 없음: $DBOPS_MYSQL (tools/loadgen.py Job 경로에서만 주입된다)"; return 1; }
  export PYTHONPATH="$PYMYSQL_TARGET${PYTHONPATH:+:$PYTHONPATH}"
  [[ -f "$PYMYSQL_REQUIREMENTS" ]] || { fail "requirements-mysql.txt 없음: $PYMYSQL_REQUIREMENTS"; return 1; }
  if [[ -f "$PYMYSQL_TARGET/pymysql/__init__.py" ]]; then
    return 0
  fi
  log "installing PyMySQL (pinned, hash-verified wheel) into $PYMYSQL_TARGET"
  # pip 출력(인덱스 URL, 프록시 자격 등)은 로그에 남기지 않는다. 실패 사유는 고정 메시지 하나뿐이다.
  # --timeout/--retries 는 각 연결 시도의 유한 제한이며 전체 설치 시간 실측은 별도다.
  if ! python3 -m pip install --no-cache-dir --disable-pip-version-check --no-input --no-deps \
      --timeout 15 --retries 2 \
      --only-binary=:all: --require-hashes --target "$PYMYSQL_TARGET" -r "$PYMYSQL_REQUIREMENTS" >/dev/null 2>&1; then
    echo "부하 시작 실패: PyPI 접근 필요" >&2
    return 1
  fi
}
MYSQLC() {
  ensure_pymysql || return 1
  python3 "$DBOPS_MYSQL" --host="$MYSQL_HOST" --port="$MYSQL_PORT" --user="$MYSQL_USER" --protocol=TCP "$@"
}

# ── 시드 전역 락(엔진당 1세션 유지) ─────────────────────────────────────────
seed_lock_client() { MYSQLC -N --unbuffered; }  # stdout is a file: flush the token before SLEEP
seed_lock_token_ok() { printf 'SEEDLOCK=1'; }
seed_lock_token_busy() { printf 'SEEDLOCK=0'; }
seed_lock_sql() {
  cat <<SQL
SET @all := GET_LOCK('dbops_ws_seed_all', 10);
SELECT CONCAT('SEEDLOCK=', IFNULL(@all, 0));
SELECT SLEEP(${SEED_LOCK_TTL_SECONDS:-7200});
SQL
}

# ── 픽스처(고정 행) 검증 ──────────────────────────────────────────────────
mysql_count() { sql_value "$1" MYSQLC -N -e "SELECT COUNT(*) FROM $2;"; }

# mysql_fixture_expect <case> <schema.table> <want_rows>
mysql_fixture_expect() {
  local number="$1" table="$2" want="$3" have
  have="$(mysql_count "$number" "$table")" || { FIXTURE_LAST_STATE=UNVERIFIED; FIXTURE_LAST_DETAIL="$table=unreadable"; return 1; }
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

fixture_check_07() { mysql_fixture_expect 07 workshop_07.accounts 5; }

# ── 07 Lock Blocking Chain: A가 행 잠그고 유지, B가 대기 (상시 재생성) ───────
loop_07() { while true; do
  local holder waiter
  MYSQLC workshop_07 -e "SET autocommit=0; START TRANSACTION; UPDATE accounts SET balance=balance-1 WHERE id=1; SELECT SLEEP(90); ROLLBACK;" >/dev/null & holder=$!
  sleep 3
  MYSQLC workshop_07 -e "SET autocommit=0; SET SESSION innodb_lock_wait_timeout=110; START TRANSACTION; UPDATE accounts SET balance=balance+1 WHERE id=1; ROLLBACK;" >/dev/null & waiter=$!
  join_sessions "$holder" "$waiter" || { fail "MySQL07 holder/waiter failed"; return 1; }
  bump_success 07
  sleep 5
done; }

main() {
  parse_cases || return 1
  if ((${#ENABLED_CASES[@]})); then
    ensure_pymysql || return 1
    until MYSQLC -e "SELECT 1" >/dev/null 2>&1; do log "waiting for mysql..."; sleep 5; done
  fi
  if [[ "$LOADGEN_MODE" == bootstrap ]]; then
    log "LOADGEN_MODE=bootstrap: 스키마/샘플 데이터만 준비하고 부하는 시작하지 않는다"
    ((${#ENABLED_CASES[@]})) || { log "선택된 케이스 없음(none): 할 일이 없다"; return 0; }
    run_bootstrap_only mysql MYSQLC
    return $?
  fi
  launch_loops mysql MYSQLC
}
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
