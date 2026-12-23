#!/usr/bin/env bash
# Shared startup of the scenario-07 (lock blocking chain) load generator, kept for integration tests.
# Never source/run this against a production DB.
#
# 2026-11-05 수리 요약 (워크샵 부하 미동작 / 샘플 데이터 공백)
#   1) 실패 격리: 한 케이스의 부트스트랩/루프 실패가 다른 케이스와 컨테이너 전체를
#      죽이지 않는다. 상태파일 + health(DEGRADED) 로 노출하고 정상으로 위장하지 않는다.
#   2) 케이스별 즉시 기동: 선택 케이스 전부의 부트스트랩을 기다리지 않고, 케이스 N 의
#      부트스트랩/픽스처 검증이 끝나면 즉시 loop_N 을 띄운다.
#   3) 유한 재시도: 루프 실패 시 15s*시도 백오프로 LOADGEN_MAX_RESTARTS(기본 3)회까지만.
#      무한 재시작/재시도는 하지 않는다.
#   4) 성공/실패 구분: 부하 SQL 의 stderr 를 버리지 않고 최초 오류문을 보존하며 성공
#      카운터를 남긴다. Pod Ready 는 DB 부하 성공의 증거가 아니다.
#   5) bootstrap-only 모드: 부하를 전혀 시작하지 않고 스키마/샘플행만 준비하고 영수증을
#      남긴다(EKS/Prometheus 설치와 병행 실행용).
set -o pipefail

log() { echo "[$(date +%H:%M:%S)] $*"; }
fail() { log "ERROR: $*" >&2; return 1; }

LOADGEN_MODE="${LOADGEN_MODE:-load}"
LOADGEN_STATUS_DIR="${LOADGEN_STATUS_DIR:-/tmp/loadgen-status}"
LOADGEN_MAX_RESTARTS="${LOADGEN_MAX_RESTARTS:-3}"
LOADGEN_HEARTBEAT_EVERY="${LOADGEN_HEARTBEAT_EVERY:-20}"
SEED_RECEIPT="${SEED_RECEIPT:-$LOADGEN_STATUS_DIR/seed-receipt.txt}"

status_init() {
  mkdir -p "$LOADGEN_STATUS_DIR" || return 1
  printf 'STARTING\n' > "$LOADGEN_STATUS_DIR/health"
}
record_status() {
  local number="$1" state="$2" detail="${3:-}"
  mkdir -p "$LOADGEN_STATUS_DIR" 2>/dev/null || return 0
  printf '%s %s %s\n' "$state" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$detail" \
    > "$LOADGEN_STATUS_DIR/case-$number"
}
case_state() {
  local line
  line="$(cat "$LOADGEN_STATUS_DIR/case-$1" 2>/dev/null)" || return 1
  printf '%s' "${line%% *}"
}
# ── health 판정 ────────────────────────────────────────────────────────────
# OK 는 '시작했다'가 아니라 '증거가 있다'일 때만 쓴다.
#   - 부하 루프 케이스: DB 문장 성공 카운터(case-NN.ok) >= 1 이고, 그 파일이
#     LOADGEN_EVIDENCE_MAX_AGE 안에 갱신되어 있어야 한다(신선도). 루프 프로세스가
#     죽어 있으면(pid 파일 기준) 과거 성공이 있어도 OK 로 보지 않는다.
#   - 부하 루프가 없는 상태(SEEDED/BOUNDED_DONE)는 '검증됨'으로 따로 집계하고,
#     진행 중 부하의 증거로 쓰지 않는다.
#   - 성공 전 준비 구간은 DEGRADED 가 아니라 WARMING 으로 구분한다(둘 다 NotReady).
# readinessProbe 는 '^OK ' 와 '^IDLE ' 만 Ready 로 본다. OK 는 '선택된 케이스가 최근에
# DB 에서 성공함'을 뜻하며, 전체 실데이터/메트릭 검증을 대신하지 않는다.
LOADGEN_EVIDENCE_MAX_AGE="${LOADGEN_EVIDENCE_MAX_AGE:-900}"
LOADGEN_READY_GRACE="${LOADGEN_READY_GRACE:-300}"

file_age_secs() {   # 파일이 없으면 -1
  local f="$1" mt now
  [[ -f "$f" ]] || { printf '%s' -1; return 0; }
  mt="$(stat -c %Y "$f" 2>/dev/null)" || mt=""
  [[ -n "$mt" ]] || mt="$(date -r "$f" +%s 2>/dev/null)" || mt=""
  [[ -n "$mt" ]] || { printf '%s' -1; return 0; }
  now="$(date +%s)"
  printf '%s' "$((now - mt))"
}
success_count() {
  local n; n="$(cat "$LOADGEN_STATUS_DIR/case-$1.ok" 2>/dev/null || echo 0)"
  [[ "$n" =~ ^[0-9]+$ ]] || n=0
  printf '%s' "$n"
}
loop_alive() {      # PID가 없거나 잘못되면 생존 증거가 없으므로 정상으로 보지 않는다
  local f="$LOADGEN_STATUS_DIR/case-$1.pid" pid
  [[ -f "$f" ]] || return 1
  pid="$(cat "$f" 2>/dev/null)" || return 1
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  kill -0 "$pid" 2>/dev/null
}
refresh_health() {
  local number state bad=() warm=() live=0 verified=0 n age sage
  for number in "${ENABLED_CASES[@]+"${ENABLED_CASES[@]}"}"; do
    state="$(case_state "$number")" || state=UNKNOWN
    case "$state" in
      SEEDED|BOUNDED_DONE)
        verified=$((verified + 1)) ;;
      RETRY_WAIT)
        bad+=("$number:RETRY_WAIT") ;;
      RUNNING)
        n="$(success_count "$number")"
        age="$(file_age_secs "$LOADGEN_STATUS_DIR/case-$number.ok")"
        if ((n == 0)); then
          sage="$(file_age_secs "$LOADGEN_STATUS_DIR/case-$number")"
          if ((sage >= 0 && sage <= LOADGEN_READY_GRACE)); then
            warm+=("$number:${state}:no-success-yet(${sage}s)")
          else
            bad+=("$number:NO_SUCCESS(${sage}s)")
          fi
        elif ((age < 0 || age > LOADGEN_EVIDENCE_MAX_AGE)); then
          bad+=("$number:STALE(ok=$n,age=${age}s)")
        elif ! loop_alive "$number"; then
          bad+=("$number:LOOP_DEAD(ok=$n)")
        else
          live=$((live + 1))
        fi ;;
      *) bad+=("$number:$state") ;;
    esac
  done
  local total="${#ENABLED_CASES[@]}"
  if ((total == 0)); then
    printf 'IDLE no case selected; no fault loop running\n' > "$LOADGEN_STATUS_DIR/health"
    return 0
  fi
  if ((${#bad[@]} > 0)); then
    printf 'DEGRADED live=%d verified=%d/%d problems: %s\n' \
      "$live" "$verified" "$total" "${bad[*]}" > "$LOADGEN_STATUS_DIR/health"
  elif ((${#warm[@]} > 0)); then
    printf 'WARMING live=%d verified=%d/%d waiting: %s\n' \
      "$live" "$verified" "$total" "${warm[*]}" > "$LOADGEN_STATUS_DIR/health"
  elif ((live == 0 && verified < total)); then
    printf 'DEGRADED no live load loop (live=0 verified=%d/%d)\n' \
      "$verified" "$total" > "$LOADGEN_STATUS_DIR/health"
  else
    printf 'OK %d/%d cases (loops fresh=%d, verified-only=%d, evidence<=%ss)\n' \
      "$((live + verified))" "$total" "$live" "$verified" \
      "$LOADGEN_EVIDENCE_MAX_AGE" > "$LOADGEN_STATUS_DIR/health"
  fi
}

# 선택할 수 있는 케이스는 07 하나다 (all 은 07 과 같다). 그 밖의 번호는 거부한다.
SUPPORTED_CASES=(07)
parse_cases() {
  local raw="${WORKSHOP_ENABLED_CASES-all}" token number
  ENABLED_CASES=()
  if [[ "$raw" == all ]]; then
    ENABLED_CASES=("${SUPPORTED_CASES[@]}")
  elif [[ "$raw" != none ]]; then
    raw="${raw//,/ }"
    local tokens=()
    read -r -a tokens <<< "$raw"
    ((${#tokens[@]})) || { fail "empty case selection"; return 1; }
    for token in "${tokens[@]}"; do
      [[ "$token" =~ ^0?7$ ]] || { fail "invalid case: $token (07, all, none)"; return 1; }
      printf -v number '%02d' "$((10#$token))"
      case_enabled "$number" || ENABLED_CASES+=("$number")
    done
  fi
}
case_enabled() {
  local wanted="$1" number
  for number in "${ENABLED_CASES[@]+"${ENABLED_CASES[@]}"}"; do
    [[ "$number" == "$wanted" ]] && return 0
  done
  return 1
}
exclude_case() {
  local drop="$1" kept=() item
  for item in "${ENABLED_CASES[@]+"${ENABLED_CASES[@]}"}"; do
    [[ "$item" == "$drop" ]] || kept+=("$item")
  done
  ENABLED_CASES=("${kept[@]+"${kept[@]}"}")
}

# ── 부하 SQL 실행: 오류문을 버리지 않는다 ────────────────────────────────────
# sql_run <case> <client> [client args...]
sql_run() {
  local number="$1" client="$2"; shift 2
  local errfile="$LOADGEN_STATUS_DIR/case-$number.err" rc=0 msg
  mkdir -p "$LOADGEN_STATUS_DIR" 2>/dev/null || true
  "$client" "$@" >/dev/null 2>"$errfile.tmp" || rc=$?
  if ((rc != 0)); then
    mv -f "$errfile.tmp" "$errfile" 2>/dev/null || true
    msg="$(tr '\n' ' ' < "$errfile" 2>/dev/null | cut -c1-400)"
    fail "case $number load SQL failed (rc=$rc): ${msg:-no client stderr}"
    return "$rc"
  fi
  rm -f "$errfile.tmp" 2>/dev/null || true
  bump_success "$number"
  return 0
}
bump_success() {
  local number="$1" n file
  # 같은 local 문 안에서는 앞 변수를 참조할 수 없다(단어 확장이 먼저 일어난다).
  file="$LOADGEN_STATUS_DIR/case-$number.ok"
  mkdir -p "$LOADGEN_STATUS_DIR" 2>/dev/null || return 0
  n="$(cat "$file" 2>/dev/null || echo 0)"
  [[ "$n" =~ ^[0-9]+$ ]] || n=0
  n=$((n + 1))
  printf '%s\n' "$n" > "$file"
  if ((LOADGEN_HEARTBEAT_EVERY > 0 && n % LOADGEN_HEARTBEAT_EVERY == 0)); then
    log "case $number: $n load statements succeeded on the DB (loop alive)"
  fi
}
# sql_value <case> <client> [args...] : 결과를 stdout 으로, 실패 시 오류문을 로그로.
sql_value() {
  local number="$1" client="$2"; shift 2
  local out rc=0 errfile="$LOADGEN_STATUS_DIR/case-$number.err"
  mkdir -p "$LOADGEN_STATUS_DIR" 2>/dev/null || true
  out="$("$client" "$@" 2>"$errfile")" || rc=$?
  if ((rc != 0)); then
    fail "case $number query failed (rc=$rc): $(tr '\n' ' ' < "$errfile" 2>/dev/null | cut -c1-300)"
    return "$rc"
  fi
  printf '%s' "$out"
}

# ── 케이스 1건 부트스트랩 ───────────────────────────────────────────────────
# 반환 0 성공 / 1 실패. 실패해도 호출자는 다른 케이스를 계속 진행한다.
bootstrap_case() {
  local client="$1" number="$2" dir="${WORKSHOP_SCENARIO_DIR:-/scenarios}"
  local matches=() files=() f markers blog="$LOADGEN_STATUS_DIR/case-$2.bootstrap.log"
  mkdir -p "$LOADGEN_STATUS_DIR" 2>/dev/null || true
  case_preparation "$number" || return 1
  files=("$dir/${number}_"*.sql)
  for f in "${files[@]}"; do
    [[ -f "$f" && "${f##*/}" != *session* ]] && matches+=("$f")
  done
  if ((${#matches[@]} != 1)); then
    record_status "$number" NO_SQL "expected one main SQL in $dir"
    fail "case $number: expected one main SQL in $dir; this case produces no load"
    return 1
  fi
  f="${matches[0]}"
  # Reject incomplete ConfigMaps rather than feeding a fault section to bootstrap.
  markers=$(grep -Ec '^[[:space:]]*--[[:space:]]*\(C\).*문제 유발' "$f") || true
  if [[ "$markers" != 1 ]]; then
    record_status "$number" BAD_MARKER "found $markers bootstrap markers"
    fail "case $number: expected one bootstrap marker, found $markers; this case produces no load"
    return 1
  fi
  log "bootstrap case $number (기존 행은 보존한다; 시드는 비어 있을 때만 적재)"
  # PG: 스키마는 initContainer(관리자)가 미리 만든다. CREATE SCHEMA IF NOT EXISTS 는 스키마가
  #   있어도 DB 의 CREATE 권한을 먼저 검사해 loadgen 계정에서 "permission denied for database" 로
  #   실패하므로, 해당 케이스 스키마 생성 줄만 건너뛴다(DB 단위 CREATE 권한은 주지 않음).
  local skip_schema=""
  [[ "$client" == PSQL ]] && skip_schema="workshop_${number}"
  if ! awk -v s="$skip_schema" '/^[[:space:]]*--[[:space:]]*\(C\).*문제 유발/ { exit } s != "" && $0 ~ ("^[[:space:]]*CREATE SCHEMA IF NOT EXISTS " s ";[[:space:]]*$") { next } { print }' "$f" \
       | "$client" > "$blog" 2>&1; then
    record_status "$number" BOOTSTRAP_FAILED "see case-$number.bootstrap.log"
    fail "case $number: schema bootstrap failed; no fault loop for this case. tail: $(tail -c 300 "$blog" 2>/dev/null | tr '\n' ' ')"
    return 1
  fi
  record_status "$number" BOOTSTRAPPED
  return 0
}

# 하위 호환 래퍼. 실패 케이스도 선택 분모에서 빼지 않고 비정상 종료를 전파한다.
bootstrap_schemas() {
  local client="$1" number rc=0
  for number in "${ENABLED_CASES[@]+"${ENABLED_CASES[@]}"}"; do
    bootstrap_case "$client" "$number" || rc=1
  done
  ((rc == 0)) || fail "일부 케이스 부트스트랩 실패; 선택 분모를 유지하며 완료 아님"
  return "$rc"
}

# ── 케이스별 준비 검증 (정의된 경우에만 실행, 실패 시 분모를 유지한다) ─────────
case_preparation() {
  local number="$1" fn="preparation_check_$1"
  FIXTURE_LAST_STATE=""
  FIXTURE_LAST_DETAIL=""
  declare -F "$fn" >/dev/null || return 0
  "$fn"
}

# ── 픽스처(샘플 데이터) 검증 훅 ─────────────────────────────────────────────
# 엔진 스크립트가 fixture_check_<NN> 를 정의하면 부트스트랩 직후 호출된다.
# 시드 SQL 은 "행이 0개일 때만" 적재하므로 외부 삭제/중단된 다중배치 적재로 행수가
# 모자란 상태는 영구히 복구되지 않는다. 그 공백만 비파괴로 보충한다.
verify_fixture() {
  local number="$1" fn="fixture_check_$1"
  case_preparation "$number" || return 1
  if ! declare -F "$fn" >/dev/null; then
    log "case $number: fixture row check not defined (skipped)"
    FIXTURE_LAST_STATE=UNCHECKED
    FIXTURE_LAST_DETAIL=""
    return 0
  fi
  FIXTURE_LAST_STATE=""
  FIXTURE_LAST_DETAIL=""
  "$fn"
}

# ── 시드 전역 락: 엔진당 1세션을 열어 두고 중복 시드를 막는다 ────────────────
# seed_lock_acquire <client-cmd...> 는 엔진 스크립트가 제공하는
#   seed_lock_sql / seed_lock_token / seed_lock_client 계약을 쓴다.
SEED_LOCK_PID=""
seed_lock_acquire() {
  local fifo="$LOADGEN_STATUS_DIR/seedlock.fifo" out="$LOADGEN_STATUS_DIR/seedlock.out"
  local waited=0
  declare -F seed_lock_sql >/dev/null || { fail "engine script must define seed_lock_sql"; return 1; }
  declare -F seed_lock_client >/dev/null || { fail "engine script must define seed_lock_client"; return 1; }
  mkdir -p "$LOADGEN_STATUS_DIR" || return 1
  rm -f "$fifo" "$out"
  mkfifo "$fifo" || { fail "cannot create seed lock fifo"; return 1; }
  seed_lock_client < "$fifo" > "$out" 2>&1 &
  SEED_LOCK_PID=$!
  exec 9> "$fifo"
  seed_lock_sql >&9
  # 토큰이 나타날 때까지 유한 대기. 못 얻으면 다른 러너가 시드 중이다.
  while ((waited < 30)); do
    if grep -q "$(seed_lock_token_ok)" "$out" 2>/dev/null; then
      log "seed lock acquired (단일 러너만 시드한다)"
      return 0
    fi
    if grep -q "$(seed_lock_token_busy)" "$out" 2>/dev/null; then
      fail "seed lock busy: 다른 러너(또는 기존 loadgen Pod)가 이미 시드 중이다. 중복 시드를 하지 않고 종료한다."
      seed_lock_release
      return 2
    fi
    sleep 1
    waited=$((waited + 1))
  done
  fail "seed lock 응답 없음 (${waited}s); 중복 시드 위험이 있어 진행하지 않는다"
  seed_lock_release
  return 1
}
# 락 보유 세션은 서버측에서 SLEEP 중이므로 stdin 을 닫아도 즉시 끝나지 않는다.
# 따라서 해제는 '클라이언트 프로세스 종료'로 한다. 연결이 끊기면 MySQL GET_LOCK /
# PG 세션 advisory lock 모두 서버가 해제한다. wait 는 유한 시간만 기다린다.
SEED_LOCK_RELEASE_GRACE="${SEED_LOCK_RELEASE_GRACE:-10}"
seed_lock_release() {
  local waited=0
  exec 9>&- 2>/dev/null || true
  if [[ -n "$SEED_LOCK_PID" ]]; then
    kill -TERM "$SEED_LOCK_PID" 2>/dev/null || true
    while ((waited < SEED_LOCK_RELEASE_GRACE)) && kill -0 "$SEED_LOCK_PID" 2>/dev/null; do
      sleep 1
      waited=$((waited + 1))
    done
    if kill -0 "$SEED_LOCK_PID" 2>/dev/null; then
      kill -KILL "$SEED_LOCK_PID" 2>/dev/null || true
      log "seed lock client ${SEED_LOCK_PID} 가 TERM 에 응답하지 않아 KILL 로 연결을 끊었다"
    fi
    wait "$SEED_LOCK_PID" 2>/dev/null || true
    SEED_LOCK_PID=""
  fi
  rm -f "$LOADGEN_STATUS_DIR/seedlock.fifo" 2>/dev/null || true
}

# ── bootstrap-only 모드: 부하를 전혀 시작하지 않는다 ────────────────────────
# run_bootstrap_only <engine> <client>
#   반환 0 = 선택된 전 케이스가 기대 행수를 만족(직접 시드했거나, 다른 러너가 이미
#            시드해 둔 것을 재검증으로 확인). 그 외는 nonzero.
#   락을 끝까지 못 얻으면 '완료'로 보지 않고, 쓰기 없이 재검증만 해서 기대 행수를
#   만족할 때만 성공으로 센다. 미달/미검증이면 INCOMPLETE 로 nonzero.
SEED_LOCK_ATTEMPTS="${SEED_LOCK_ATTEMPTS:-3}"
run_bootstrap_only() {
  local engine="$1" client="${2:-}" number rc=0 attempt=0 locked=0 lrc
  local ok=0 topped=0 failed=0 started finished t0 result
  status_init || return 1
  [[ -n "$client" ]] || { [[ "$engine" == mysql ]] && client=MYSQLC || client=PSQL; }
  started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  : > "$SEED_RECEIPT"
  if declare -F seed_lock_sql >/dev/null; then
    while ((attempt < SEED_LOCK_ATTEMPTS)); do
      attempt=$((attempt + 1))
      seed_lock_acquire; lrc=$?
      if ((lrc == 0)); then locked=1; break; fi
      if ((lrc == 2)); then
        log "seed lock busy (attempt $attempt/$SEED_LOCK_ATTEMPTS); 20s 후 재시도"
        ((attempt < SEED_LOCK_ATTEMPTS)) && sleep 20
        continue
      fi
      fail "seed lock 처리 실패(rc=$lrc)"
      printf 'SUMMARY engine=%s result=LOCK_ERROR started=%s finished=%s\n' \
        "$engine" "$started" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$SEED_RECEIPT"
      return 1
    done
  else
    locked=1
  fi

  if ((locked == 0)); then
    # 다른 러너가 시드 중/완료일 수 있다. 쓰기는 하지 않고 기대 행수만 재검증한다.
    log "seed lock 미획득: 중복 시드를 하지 않고 기대 행수 재검증만 수행한다"
    local short=0
    for number in "${ENABLED_CASES[@]+"${ENABLED_CASES[@]}"}"; do
      if FIXTURE_VERIFY_ONLY=1 verify_fixture "$number"; then
        printf 'case %s VERIFIED_BY_OTHER_RUNNER %s elapsed=0s\n' \
          "$number" "${FIXTURE_LAST_DETAIL:--}" >> "$SEED_RECEIPT"
        record_status "$number" SEEDED "${FIXTURE_LAST_DETAIL:-}"
        ok=$((ok + 1))
      else
        printf 'case %s %s %s elapsed=0s\n' "$number" "${FIXTURE_LAST_STATE:-UNVERIFIED}" \
          "${FIXTURE_LAST_DETAIL:--}" >> "$SEED_RECEIPT"
        if [[ "${FIXTURE_LAST_STATE:-}" == PREPARATION_FAILED ]]; then
          record_status "$number" PREPARATION_FAILED "${FIXTURE_LAST_DETAIL:-}"
        else
          record_status "$number" FIXTURE_SHORT "${FIXTURE_LAST_DETAIL:-}"
        fi
        short=$((short + 1))
      fi
    done
    refresh_health
    if ((short == 0)); then
      result=VERIFIED_BY_OTHER_RUNNER
      rc=0
      log "다른 러너의 시드 결과가 기대 행수를 만족한다(직접 시드하지 않음)"
    else
      result=INCOMPLETE_LOCK_BUSY
      rc=1
      fail "락 경합으로 시드하지 못했고 $short 개 케이스가 기대 행수 미달이다. 완료가 아니다."
    fi
    printf 'SUMMARY engine=%s cases=%d ok=%d topped_up=0 failed=%d result=%s started=%s finished=%s\n' \
      "$engine" "${#ENABLED_CASES[@]}" "$ok" "$short" "$result" "$started" \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$SEED_RECEIPT"
    return "$rc"
  fi

  for number in "${ENABLED_CASES[@]+"${ENABLED_CASES[@]}"}"; do
    t0=$(date +%s)
    log "seed case $number: bootstrap 시작"
    if ! bootstrap_case "$client" "$number"; then
      printf 'case %s %s - elapsed=%ds\n' "$number" "${FIXTURE_LAST_STATE:-BOOTSTRAP_FAILED}" "$(( $(date +%s) - t0 ))" >> "$SEED_RECEIPT"
      failed=$((failed + 1)); rc=1; refresh_health; continue
    fi
    if verify_fixture "$number"; then
      case "${FIXTURE_LAST_STATE:-OK}" in
        TOPPED_UP) topped=$((topped + 1)) ;;
        *) ok=$((ok + 1)) ;;
      esac
      record_status "$number" SEEDED "${FIXTURE_LAST_DETAIL:-}"
      printf 'case %s %s %s elapsed=%ds\n' "$number" "${FIXTURE_LAST_STATE:-OK}" \
        "${FIXTURE_LAST_DETAIL:--}" "$(( $(date +%s) - t0 ))" >> "$SEED_RECEIPT"
      log "seed case $number: 완료 (${FIXTURE_LAST_STATE:-OK}) ${FIXTURE_LAST_DETAIL:-}"
    else
      if [[ "${FIXTURE_LAST_STATE:-}" == PREPARATION_FAILED ]]; then
        record_status "$number" PREPARATION_FAILED "${FIXTURE_LAST_DETAIL:-}"
      else
        record_status "$number" FIXTURE_SHORT "${FIXTURE_LAST_DETAIL:-}"
      fi
      printf 'case %s %s %s elapsed=%ds\n' "$number" "${FIXTURE_LAST_STATE:-SHORT}" \
        "${FIXTURE_LAST_DETAIL:--}" "$(( $(date +%s) - t0 ))" >> "$SEED_RECEIPT"
      fail "seed case $number: 샘플 데이터/준비 상태 검증 실패"
      failed=$((failed + 1)); rc=1
    fi
    refresh_health
  done
  seed_lock_release
  finished="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  ((rc == 0)) && result=COMPLETE || result=INCOMPLETE
  printf 'SUMMARY engine=%s cases=%d ok=%d topped_up=%d failed=%d result=%s started=%s finished=%s\n' \
    "$engine" "${#ENABLED_CASES[@]}" "$ok" "$topped" "$failed" "$result" "$started" "$finished" >> "$SEED_RECEIPT"
  log "seed 영수증: $SEED_RECEIPT"
  log "bootstrap-only 종료($result): 부하 루프는 하나도 시작하지 않았다 (ok=$ok topped_up=$topped failed=$failed)"
  return "$rc"
}

# Each shell stops its own children. Loop subprocesses install the same trap,
# including holder/writer jobs. DB-side cleanup still requires disconnect/timeout.
stop_children() {
  trap - TERM INT
  local children
  children="$(jobs -pr)"
  if [[ -n "$children" ]]; then
    kill $children 2>/dev/null || true
    wait $children 2>/dev/null || true
  fi
}

# ── 루프 감시자: 실패를 격리하고 유한 횟수만 재시도한다 ─────────────────────
supervise_loop() {
  local number="$1" fn="loop_$1" attempt=0 delay
  local pidfile="$LOADGEN_STATUS_DIR/case-$number.pid"
  trap 'rm -f "$pidfile" 2>/dev/null; stop_children; exit 0' TERM INT
  printf '%s\n' "$BASHPID" > "$pidfile" 2>/dev/null || true
  while true; do
    attempt=$((attempt + 1))
    # The previous attempt's successful SQL is not evidence for this attempt.
    mkdir -p "$LOADGEN_STATUS_DIR" 2>/dev/null || true
    if ! printf '0\n' > "$LOADGEN_STATUS_DIR/case-$number.ok"; then
      record_status "$number" EVIDENCE_RESET_FAILED "attempt=$attempt"
      refresh_health
      fail "case $number: cannot reset per-attempt DB success evidence; no fault loop launched"
      rm -f "$pidfile" 2>/dev/null || true
      return 1
    fi
    record_status "$number" RUNNING "attempt=$attempt"
    refresh_health
    if "$fn"; then
      rm -f "$pidfile" 2>/dev/null || true
      record_status "$number" BOUNDED_DONE "attempt=$attempt"
      refresh_health
      log "case $number: bounded workload finished (이 케이스는 더 이상 부하를 만들지 않는다)"
      return 0
    fi
    stop_children
    # stop_children가 해제한 신호 처리기를 다음 대기/재시도 전에 복원한다.
    trap 'rm -f "$pidfile" 2>/dev/null; stop_children; exit 0' TERM INT
    if ((attempt >= LOADGEN_MAX_RESTARTS)); then
      rm -f "$pidfile" 2>/dev/null || true
      record_status "$number" GAVE_UP "attempts=$attempt"
      refresh_health
      fail "case $number: ${attempt}회 실패로 중단. 이 케이스는 DOWN 이며 부하가 없다. 다른 케이스는 계속 동작한다(수동 조치 필요)."
      return 1
    fi
    delay=$((attempt * 15))
    record_status "$number" RETRY_WAIT "attempt=$attempt next_in=${delay}s"
    refresh_health
    log "case $number: loop failed (attempt $attempt/$LOADGEN_MAX_RESTARTS); ${delay}s 후 재시도"
    sleep "$delay"
  done
}

# launch_loops <engine> <client>
# 이벤트가 없어도 신선도/루프 사망을 health 에 반영한다(stale OK 방지).
health_watchdog() {
  local every="${LOADGEN_HEALTH_INTERVAL:-30}"
  while true; do
    sleep "$every"
    refresh_health
  done
}
launch_loops() {
  local engine="$1" client="${2:-}" number count=0 failed=0 total
  local sup_pids=()
  trap 'stop_children; exit 0' TERM INT
  status_init || return 1
  [[ -n "$client" ]] || { [[ "$engine" == mysql ]] && client=MYSQLC || client=PSQL; }
  total=${#ENABLED_CASES[@]}
  # "none" is the intentional stopped state of the installed Deployment: ready,
  # without claiming that a DB query/load succeeded.
  if ((total == 0)); then
    refresh_health
    log "IDLE: no selected scenario; no bootstrap or fault loop started"
    sleep infinity &
    wait || true
    return 0
  fi
  for number in "${ENABLED_CASES[@]+"${ENABLED_CASES[@]}"}"; do
    if ! bootstrap_case "$client" "$number"; then
      failed=$((failed + 1)); refresh_health; continue
    fi
    if ! verify_fixture "$number"; then
      if [[ "${FIXTURE_LAST_STATE:-}" == PREPARATION_FAILED ]]; then
        record_status "$number" PREPARATION_FAILED "${FIXTURE_LAST_DETAIL:-}"
      else
        record_status "$number" FIXTURE_SHORT "${FIXTURE_LAST_DETAIL:-}"
      fi
      fail "case $number: 샘플 데이터/준비 상태 검증 실패. 약한 부하를 정상으로 위장하지 않기 위해 루프를 띄우지 않는다."
      failed=$((failed + 1)); refresh_health; continue
    fi
    if ! declare -F "loop_$number" >/dev/null; then
      record_status "$number" NO_LOOP
      fail "missing loop_$number; case $number generates no load"
      failed=$((failed + 1)); refresh_health; continue
    fi
    supervise_loop "$number" &
    sup_pids+=("$!")
    count=$((count + 1))
    log "started fault loop $number (bootstrap+fixture 검증됨; DB/메트릭 성공은 여전히 미증명)"
    refresh_health
  done
  log "$count/$total fault loops started, $failed case(s) not started (DB/metric 성공 주장 아님)"
  if ((count > 0)); then
    health_watchdog &
    HEALTH_WATCHDOG_PID=$!
  fi
  if ((count == 0)); then
    refresh_health
    printf 'DEGRADED no fault loop started\n' > "$LOADGEN_STATUS_DIR/health"
    fail "부하 루프가 하나도 시작되지 않았다. 부하 0. 컨테이너는 진단용으로 유지한다(logs/health 확인)."
    sleep infinity &
    wait || true
    return 1
  fi
  # 과거 동작: 루프 1개만 실패해도 형제 전부 중단 + 컨테이너 종료(= 전체 부하 소멸).
  # 수정: 감시자가 케이스별로 격리 처리하므로 전부 끝날 때까지 기다린다.
  wait "${sup_pids[@]}" 2>/dev/null || true
  [[ -n "${HEALTH_WATCHDOG_PID:-}" ]] && kill "$HEALTH_WATCHDOG_PID" 2>/dev/null
  refresh_health
  fail "모든 감시 루프가 종료되었다. 부하 0 (health: $(cat "$LOADGEN_STATUS_DIR/health" 2>/dev/null))"
  return 1
}

join_sessions() {
  local pid rc=0
  for pid in "$@"; do wait "$pid" || rc=1; done
  return "$rc"
}
