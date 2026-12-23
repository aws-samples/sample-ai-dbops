#!/usr/bin/env bash
# Invoked only inside a dedicated finite workshop Job. No platform installation.
set -uo pipefail
: "${LOADGEN_ENGINE:?}" "${LOADGEN_SECONDS:?}" "${WORKSHOP_ENABLED_CASES:?}"
[[ "$LOADGEN_SECONDS" =~ ^[0-9]+$ ]] && ((LOADGEN_SECONDS >= 180 && LOADGEN_SECONDS <= 1800)) || exit 2
case "$LOADGEN_ENGINE" in
  mysql) script=/loadgen/mysql-loadgen.sh ;;
  postgresql) script=/loadgen/pg-loadgen.sh ;;
  *) echo 'invalid engine' >&2; exit 2 ;;
esac
command -v timeout >/dev/null || { echo 'GNU timeout required; image unchanged, automatic install disabled' >&2; exit 2; }
timeout --version 2>/dev/null | grep -q 'GNU coreutils' || { echo 'unsupported timeout implementation' >&2; exit 2; }
export LOADGEN_STATUS_DIR="${LOADGEN_STATUS_DIR:-/tmp/loadgen-status}"
mkdir -p "$LOADGEN_STATUS_DIR" || exit 2
# No unbounded PG lock wait for the recommended scenario. Session-local only.
if [[ "$LOADGEN_ENGINE" == postgresql && "$WORKSHOP_ENABLED_CASES" == 07 ]]; then
  export PGOPTIONS='-c statement_timeout=180000 -c lock_timeout=120000 -c idle_in_transaction_session_timeout=120000'
  owner_risks="$(psql --no-psqlrc -v ON_ERROR_STOP=1 -qAt -c "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='workshop_07' AND c.relkind IN ('r','v','p','S') AND pg_get_userbyid(c.relowner)<>current_user;")" || exit 2
  [[ "$owner_risks" == 0 ]] || { echo 'workshop_07 existing object ownership differs; no DROP/ALTER OWNER performed. Inspect ownership before retry.' >&2; exit 2; }
fi
child=''; reporter=''
cleanup() {
  [[ -z "$child" ]] || kill -TERM "$child" 2>/dev/null || true
  [[ -z "$reporter" ]] || kill -TERM "$reporter" 2>/dev/null || true
  [[ -z "$child" ]] || wait "$child" 2>/dev/null || true
  [[ -z "$reporter" ]] || wait "$reporter" 2>/dev/null || true
}
interrupt() {
  trap '' TERM INT
  cleanup
  printf 'INTERRUPTED db_session_cleanup_verified=false\n' | tee "$LOADGEN_STATUS_DIR/bounded-result"
  exit 130
}
trap interrupt TERM INT
printf 'BOUNDED_START engine=%s cases=%s seconds=%s (bootstrap included)\n' "$LOADGEN_ENGINE" "$WORKSHOP_ENABLED_CASES" "$LOADGEN_SECONDS"
# GNU timeout establishes its own process group and signals descendants at deadline.
timeout --signal=TERM --kill-after=30 "$LOADGEN_SECONDS" /bin/bash "$script" &
child=$!
(
  trap 'exit 0' TERM INT
  while kill -0 "$child" 2>/dev/null; do
    [[ ! -f "$LOADGEN_STATUS_DIR/health" ]] || { printf 'HEALTH '; cat "$LOADGEN_STATUS_DIR/health"; }
    sleep 10
  done
) & reporter=$!
rc=0
wait "$child" || rc=$?
child=''
kill -TERM "$reporter" 2>/dev/null || true
wait "$reporter" 2>/dev/null || true
reporter=''
trap - TERM INT
# A timed stop is expected but it does not by itself prove that any SQL succeeded.
valid=1
[[ "$rc" == 124 ]] || valid=0
for n in $WORKSHOP_ENABLED_CASES; do
  [[ "$n" == 07 ]] || { valid=0; continue; }
  state="$(cut -d' ' -f1 "$LOADGEN_STATUS_DIR/case-$n" 2>/dev/null)"
  count="$(cat "$LOADGEN_STATUS_DIR/case-$n.ok" 2>/dev/null)"
  mt="$(stat -c %Y "$LOADGEN_STATUS_DIR/case-$n.ok" 2>/dev/null)"
  now="$(date +%s)"
  if [[ "$state" != RUNNING && "$state" != BOUNDED_DONE ]] || [[ ! "$count" =~ ^[1-9][0-9]*$ ]] || [[ ! "$mt" =~ ^[0-9]+$ ]]; then
    valid=0
  elif ((now-mt < 0 || now-mt > 300)); then
    valid=0
  fi
  printf 'CASE %s state=%s successful_cycles_or_statements=%s last_epoch=%s\n' "$n" "${state:-MISSING}" "${count:-0}" "${mt:-0}"
done
if ((valid)); then
  printf 'DURATION_ENDED_WITH_SELECTED_CASE_EVIDENCE rc=%s metrics_verified=false db_session_cleanup_verified=false\n' "$rc" | tee "$LOADGEN_STATUS_DIR/bounded-result"
  exit 0
fi
printf 'INCOMPLETE rc=%s metrics_verified=false db_session_cleanup_verified=false\n' "$rc" | tee "$LOADGEN_STATUS_DIR/bounded-result"
exit 1
