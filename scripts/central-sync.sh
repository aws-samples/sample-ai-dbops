#!/bin/bash
# =============================================================================
# central-sync.sh — 엔진별 공통 배포(Central SSOT) 관리 CLI  (CENTRAL-SYNC v2)
#
# 운영자는 개별 exporter를 건드리지 않고, 엔진별 중앙본만 게시(publish)한다.
# 실제 반영은 CronJob(custom-metrics-propagate)이 비동기·배치로 수행한다.
#
# 사용법:
#   central-sync.sh install                         CronJob/RBAC/스크립트 설치
#   central-sync.sh publish <engine> [--version V] [--image IMG] [--env KEY=VAL ...]
#                                                   중앙본 게시 (쿼리 파일+파라미터)
#   central-sync.sh set-env <engine> KEY=VAL [...]  공통 환경변수만 변경
#   central-sync.sh set-image <engine> <image>      공통 이미지 버전만 변경
#   central-sync.sh status [engine]                 exporter별 반영 버전/상태 표
#   central-sync.sh history <engine>                게시 이력
#   central-sync.sh rollback <engine> [version]     이전 게시본으로 중앙본 되돌림
#   central-sync.sh sync-now                        CronJob 즉시 1회 실행
#
# engine: mysql | postgresql | sqlserver | oracle | redis
# 중앙 리소스 목록은 custom-metrics/custom-metrics-propagate.sh central_cms_for 와 동일.
# 이력은 ConfigMap {engine}-exporter-history-<version> 으로 스냅샷 보관(최근 HISTORY_KEEP개).
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
NAMESPACE="${NAMESPACE:-observability}"
HISTORY_KEEP="${HISTORY_KEEP:-10}"
ENGINES_ALL="mysql postgresql sqlserver oracle redis"

info() { echo "[INFO] $*"; }
err()  { echo "[ERROR] $*" >&2; }

check_engine() {
  case " ${ENGINES_ALL} " in *" $1 "*) ;; *) err "지원 엔진: ${ENGINES_ALL}"; exit 1;; esac
}

central_cms_for() {
  local eng="$1"
  local list="${eng}-exporter-params ${eng}-exporter-env"
  list="${list} ${eng}-custom-queries-realtime ${eng}-custom-queries-standard ${eng}-custom-queries-deep"
  case "$eng" in
    postgresql) list="${list} postgresql-custom-queries-gold postgresql-custom-queries-silver postgresql-custom-queries-bronze postgresql-custom-queries-none";;  # GRADE-SPLIT
    sqlserver)  list="${list} mssql-collectors";;
    mysql)      list="${list} mysql-collectors";;
    redis)      list="${list} redis-custom-lua";;
    oracle)     list="${list} oracle-custom-metrics";;
  esac
  echo "$list"
}

apply_cm() { kubectl apply -n "$NAMESPACE" -f - >/dev/null; }

pg_preflight() {
  DBOPS_INTERVAL_CONFIG="${REPO_DIR}/custom-metrics/monitoring-config.yaml" \
    python3 "${REPO_DIR}/scripts/build-pg-queries.py" - --tiers "" >/dev/null \
    || { err "PG 원본 사전 검증 실패 — ConfigMap/이력 게시 전 중단"; return 1; }
}

verify_pg_tier_cm() {
  local name="$1" key="$2" expected="$3"
  kubectl get configmap "$name" -n "$NAMESPACE" -o json \
    | python3 -c '
import hashlib, json, sys
name, key, expected = sys.argv[1:]
doc = json.load(sys.stdin)
if doc.get("metadata", {}).get("name") != name:
    raise SystemExit("PG tier CM 이름 불일치")
actual = (doc.get("data") or {}).get(key)
if not isinstance(actual, str) or hashlib.sha256(actual.encode("utf-8")).hexdigest() != expected:
    raise SystemExit("PG tier CM 내용 불일치")
' "$name" "$key" "$expected" \
    || { err "PG tier CM 게시 후 원본 해시 불일치: $name"; return 1; }
}
# >>> F2 redis-lua-tmp
# redis Lua 사전 렌더 임시 디렉터리 — 이 프로세스가 `mktemp -d` 로 직접 만든 디렉터리 한 곳만 쓰고, 정리는 EXIT trap 한 곳에서만 한다.
#  · 삭제 대상은 _DBOPS_LUA_TMPDIR 하나뿐이다: 환경변수·인자·dirname()·공유 경로·사용자 입력 경로로는 삭제하지 않는다(로드 때마다 비워 외부 주입을 막는다).
#  · 정리 전 검사(하나라도 어긋나면 아무것도 지우지 않고 경고만 낸다): 비어있지 않음 / 절대경로 / `${TMPDIR:-/tmp}/dbops-lua.` 접두사 일치 /
#    접두사 뒤가 영숫자뿐(중첩·`.`·`..`·공백·glob 불가) / 심볼릭 링크가 아닌 디렉터리.
#  · `rm -rf` 를 쓰지 않는다: 렌더 산출물 한 파일(redis-custom-metrics.lua)만 `rm -f` 하고 `rmdir` 로 빈 디렉터리만 제거한다(그 밖의 파일이 있으면 남기고 경고).
#  · 다른 EXIT trap 이 이미 있으면 덮어쓰지 않고 실패 폐쇄한다(정리를 보장할 수 없으므로 임시 디렉터리를 만들지 않는다).
_DBOPS_LUA_TMPDIR=""
_dbops_lua_tmp_prefix() {
  local b="${TMPDIR:-/tmp}"
  while [ -n "${b}" ] && [ "${b%/}" != "${b}" ]; do b="${b%/}"; done
  printf '%s/dbops-lua.' "${b}"
}
_dbops_lua_tmp_abs() {
  case "$1" in /*) return 0;; esac
  case "$(uname -s 2>/dev/null)" in
    MINGW*|MSYS*|CYGWIN*) case "$1" in [A-Za-z]:/*) return 0;; esac;;
  esac
  return 1
}
_dbops_lua_tmp_out_ok() {  # 렌더 출력 경로는 우리 디렉터리 안의 그 파일 하나뿐이어야 한다(그 밖은 렌더도 삭제도 하지 않는다)
  [ -n "${_DBOPS_LUA_TMPDIR}" ] && [ "$1" = "${_DBOPS_LUA_TMPDIR}/redis-custom-metrics.lua" ]
}
_dbops_lua_tmp_cleanup() {  # EXIT trap 전용. 어떤 경우에도 0 을 반환해 종료 코드를 바꾸지 않는다.
  local d="${_DBOPS_LUA_TMPDIR:-}" pfx rest
  _DBOPS_LUA_TMPDIR=""
  [ -n "${d}" ] || return 0
  pfx="$(_dbops_lua_tmp_prefix)"
  if ! _dbops_lua_tmp_abs "${d}"; then
    printf '[WARN] redis Lua 임시 디렉터리 정리 거부(절대경로 아님): %s\n' "${d}" >&2; return 0
  fi
  case "${d}" in
    "${pfx}"?*) ;;
    *) printf '[WARN] redis Lua 임시 디렉터리 정리 거부(접두사 %s 불일치): %s\n' "${pfx}" "${d}" >&2; return 0;;
  esac
  rest="${d#"${pfx}"}"
  case "${rest}" in
    *[!A-Za-z0-9]*) printf '[WARN] redis Lua 임시 디렉터리 정리 거부(접두사 뒤가 영숫자 한 단계가 아님): %s\n' "${d}" >&2; return 0;;
  esac
  if [ -L "${d}" ] || { [ -e "${d}" ] && [ ! -d "${d}" ]; }; then
    printf '[WARN] redis Lua 임시 디렉터리 정리 거부(디렉터리가 아니거나 심볼릭 링크): %s\n' "${d}" >&2; return 0
  fi
  [ -d "${d}" ] || return 0
  rm -f -- "${d}/redis-custom-metrics.lua" 2>/dev/null || true
  rmdir -- "${d}" 2>/dev/null || printf '[WARN] redis Lua 임시 디렉터리에 예상 밖 항목이 있어 남겨 둠: %s\n' "${d}" >&2
  return 0
}
_dbops_lua_tmp_acquire() {  # 성공하면 _DBOPS_LUA_TMPDIR 가 접두사 검사를 통과한 이 프로세스 소유 디렉터리를 가리킨다(이미 있으면 재사용)
  [ -z "${_DBOPS_LUA_TMPDIR}" ] || return 0
  local pfx cur d
  cur="$(trap -p EXIT)"
  case "${cur}" in
    ""|*_dbops_lua_tmp_cleanup*) ;;
    *) printf '[ERROR] redis Lua 임시 디렉터리 정리를 보장할 수 없음: 다른 EXIT trap 이 이미 있음\n' >&2; return 1;;
  esac
  pfx="$(_dbops_lua_tmp_prefix)"
  if ! _dbops_lua_tmp_abs "${pfx}"; then
    printf '[ERROR] redis Lua 임시 디렉터리 거부: TMPDIR 가 절대경로가 아님 (%s)\n' "${pfx}" >&2; return 1
  fi
  trap _dbops_lua_tmp_cleanup EXIT
  d="$(mktemp -d "${pfx}XXXXXX")" || { printf '[ERROR] redis Lua 임시 디렉터리 생성 실패\n' >&2; return 1; }
  case "${d}" in
    "${pfx}"?*) ;;
    *) printf '[ERROR] mktemp 결과가 접두사 %s 와 달라 사용하지 않음(삭제도 하지 않음): %s\n' "${pfx}" "${d}" >&2; return 1;;
  esac
  _DBOPS_LUA_TMPDIR="${d}"
}
# <<< F2 redis-lua-tmp

# >>> F2 redis-lua-render
# redis-custom-lua 는 원본 Lua(custom-metrics/redis/redis-custom-metrics.lua)에 콘솔 레지스트리
# (custom-metrics/redis/console-scripts.yaml)를 합성한 바이트만 게시한다. 합성은 scripts/render-redis-lua.py 한 곳이 하고,
# 네 경로(root·installer central-sync.sh, interval-wiring.sh dbops_publish_tier_cms, deploy.sh deploy_redis_exporters)가
# 같은 CLI 를 쓴다. 경로마다 바이트가 다르면 propagate 결합 체크섬이 왕복해 exporter 가 반복 롤링된다.
# 실패(rc≠0)/빈 출력/과대 출력이면 out 파일 하나만 지우고 1 을 반환한다 — 호출자는 ConfigMap 을 쓰기 전에 중단한다.
# --registry-optional 은 쓰지 않는다: 레지스트리 파일이 없으면 0건으로 낮추지 않고 실패한다(손상 레지스트리 우회 금지).
REDIS_LUA_MAX_BYTES=900000
_REDIS_LUA_PRERENDERED=""   # 환경변수로 주입되지 않게 항상 여기서 초기화한다
render_redis_lua() {  # render_redis_lua <out-file>: out 은 _dbops_lua_tmp_acquire 가 만든 디렉터리 안의 그 파일 하나뿐이어야 한다
  local out="$1" rc=0
  _dbops_lua_tmp_out_ok "$out" || { err "redis Lua 렌더 출력 경로 거부(렌더·삭제 안 함): $out"; return 1; }
  rm -f -- "$out"
  python3 "${REPO_DIR}/scripts/render-redis-lua.py" \
    --base "${REPO_DIR}/custom-metrics/redis/redis-custom-metrics.lua" \
    --registry "${REPO_DIR}/custom-metrics/redis/console-scripts.yaml" \
    --out "$out" >/dev/null || rc=$?
  if [ "$rc" -ne 0 ]; then rm -f -- "$out"; err "redis Lua 렌더 실패 (rc=${rc})"; return 1; fi
  if [ ! -s "$out" ]; then rm -f -- "$out"; err "redis Lua 렌더 결과가 비어 있음"; return 1; fi
  if [ "$(( $(wc -c < "$out") ))" -gt "$REDIS_LUA_MAX_BYTES" ]; then
    rm -f -- "$out"; err "redis Lua 렌더 결과가 너무 큼 (>${REDIS_LUA_MAX_BYTES} bytes)"; return 1
  fi
}
prerender_redis_lua() {  # prerender_redis_lua <engine>: redis 만 대상, 다른 엔진은 아무 일도 하지 않는다
  [ "$1" = "redis" ] || return 0
  _dbops_lua_tmp_acquire || return 1
  render_redis_lua "${_DBOPS_LUA_TMPDIR}/redis-custom-metrics.lua" || return 1
  _REDIS_LUA_PRERENDERED="${_DBOPS_LUA_TMPDIR}/redis-custom-metrics.lua"
}
# <<< F2 redis-lua-render

# 중앙 쿼리 ConfigMap 생성 (repo의 custom-metrics/ 기준)
build_query_cms() {
  local eng="$1" cm="${REPO_DIR}/custom-metrics"
  local _RTI="${REPO_DIR}/scripts/render-tier-intervals.py"   # R5
  if [ "$eng" = "postgresql" ]; then pg_preflight || return 1; fi
  _render_to() { python3 "$_RTI" "$1" "$2" "$3" > "$4" || { err "렌더 실패: $1/$2"; return 1; }; [ -s "$4" ] || { err "렌더 비어있음: $1/$2"; return 1; }; }  # R6
  local _rtmp; _rtmp="$(mktemp -d)"
  # >>> F2 redis-lua-render
  # redis 는 어떤 ConfigMap 도 쓰기 전에 Lua 를 먼저 렌더(검증)한다: tier CM 3개가 올라간 뒤 실패하는 부분 게시를 막는다.
  local _redis_lua=""
  if [ "$eng" = "redis" ]; then
    if [ -z "$_REDIS_LUA_PRERENDERED" ] || [ ! -s "$_REDIS_LUA_PRERENDERED" ]; then
      prerender_redis_lua redis || return 1
    fi
    _redis_lua="$_REDIS_LUA_PRERENDERED"
  fi
  # <<< F2 redis-lua-render
  local tier src
  for tier in realtime standard deep; do
    src="${cm}/${eng}/${tier}.yaml"
    [ "$eng" = "sqlserver" ] && src="${cm}/sqlserver/${tier}.yaml"
    if [ -f "$src" ]; then
      # deploy-custom-metrics.sh 와 같은 바이트를 게시한다: 공통/엔진별 주기 주입 + script-assignments 배치 반영.
      #   (과거: 원본을 그대로 게시해 같은 ConfigMap 이름에 서로 다른 내용이 번갈아 올라갔다.)
      python3 "${REPO_DIR}/scripts/dbops-intervals.py" --config "${REPO_DIR}/custom-metrics/monitoring-config.yaml" \
        --require-config render "$eng" "$tier" "$src" --out "$_rtmp/q-${tier}.yaml" \
        || { err "렌더 실패: ${eng}/${tier}"; return 1; }
      [ -s "$_rtmp/q-${tier}.yaml" ] || { err "렌더 비어있음: ${eng}/${tier}"; return 1; }
      kubectl create configmap "${eng}-custom-queries-${tier}" -n "$NAMESPACE" \
        --from-file="${tier}.yaml=$_rtmp/q-${tier}.yaml" --dry-run=client -o yaml | apply_cm
      if [ "$eng" = "postgresql" ]; then
        local _hash
        _hash="$(python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$_rtmp/q-${tier}.yaml")"
        verify_pg_tier_cm "${eng}-custom-queries-${tier}" "${tier}.yaml" "$_hash" || return 1
      fi
    fi
  done
  if [ "$eng" = "postgresql" ]; then
    # GRADE-SPLIT: 등급별 중앙본 4벌 (exporter 는 자기 등급 ConfigMap 을 마운트)
    # 주기: tier 단위 CM 과 같은 monitoring-config.yaml(engine_tiers.postgresql 포함)을 build-pg-queries.py 가 cache_seconds 로 반영한다.
    local tmp g tiers
    for g in gold silver bronze none; do
      case "$g" in gold) tiers="realtime,standard,deep";; silver) tiers="realtime,standard";;
                   bronze) tiers="realtime";; *) tiers="";; esac
      tmp="$(mktemp)"
      DBOPS_INTERVAL_CONFIG="${REPO_DIR}/custom-metrics/monitoring-config.yaml" \
        python3 "${REPO_DIR}/scripts/build-pg-queries.py" "$tmp" --tiers "$tiers" || { rm -f "$tmp"; err "PG 병합 실패 (grade=$g)"; exit 1; }
      kubectl create configmap "postgresql-custom-queries-${g}" -n "$NAMESPACE" \
        --from-file=queries.yaml="$tmp" --dry-run=client -o yaml | apply_cm
      rm -f "$tmp"
    done
  fi
  if [ "$eng" = "oracle" ]; then
    _render_to oracle realtime "${cm}/oracle/official/realtime.yaml" "$_rtmp/realtime.yaml" || return 1  # R6
    _render_to oracle standard "${cm}/oracle/official/standard.yaml" "$_rtmp/standard.yaml" || return 1
    _render_to oracle deep     "${cm}/oracle/official/deep.yaml"     "$_rtmp/deep.yaml"     || return 1
    kubectl create configmap oracle-custom-metrics -n "$NAMESPACE" \
      --from-file=realtime.yaml="$_rtmp/realtime.yaml" \
      --from-file=standard.yaml="$_rtmp/standard.yaml" \
      --from-file=deep.yaml="$_rtmp/deep.yaml" \
      --dry-run=client -o yaml | apply_cm
  fi
  if [ "$eng" = "redis" ]; then
    kubectl create configmap redis-custom-lua -n "$NAMESPACE" \
      --from-file=redis-custom-metrics.lua="$_redis_lua" \
      --dry-run=client -o yaml | apply_cm
  fi
  if [ "$eng" = "mysql" ]; then
    # AUDIT C01: mysqld 형식 SSOT → sql_exporter collector 재생성 후 게시
    python3 "${REPO_DIR}/scripts/convert-mysql-collectors.py" >/dev/null
    _render_to mysql realtime "${cm}/mysql/sql-exporter/realtime.yaml" "$_rtmp/realtime.yaml" || return 1  # R6
    _render_to mysql standard "${cm}/mysql/sql-exporter/standard.yaml" "$_rtmp/standard.yaml" || return 1
    _render_to mysql deep     "${cm}/mysql/sql-exporter/deep.yaml"     "$_rtmp/deep.yaml"     || return 1
    kubectl create configmap mysql-collectors -n "$NAMESPACE" \
      --from-file=realtime.yaml="$_rtmp/realtime.yaml" \
      --from-file=standard.yaml="$_rtmp/standard.yaml" \
      --from-file=deep.yaml="$_rtmp/deep.yaml" \
      --dry-run=client -o yaml | apply_cm
  fi
  if [ "$eng" = "sqlserver" ]; then
    _render_to sqlserver realtime "${cm}/sqlserver/realtime.yaml" "$_rtmp/realtime.yaml" || return 1  # R6
    _render_to sqlserver standard "${cm}/sqlserver/standard.yaml" "$_rtmp/standard.yaml" || return 1
    _render_to sqlserver deep     "${cm}/sqlserver/deep.yaml"     "$_rtmp/deep.yaml"     || return 1
    kubectl create configmap mssql-collectors -n "$NAMESPACE" \
      --from-file=realtime.yaml="$_rtmp/realtime.yaml" \
      --from-file=standard.yaml="$_rtmp/standard.yaml" \
      --from-file=deep.yaml="$_rtmp/deep.yaml" \
      --dry-run=client -o yaml | apply_cm
  fi
}

ensure_env_cm() {
  kubectl get configmap "$1-exporter-env" -n "$NAMESPACE" >/dev/null 2>&1 || \
    kubectl create configmap "$1-exporter-env" -n "$NAMESPACE" >/dev/null
}

# >>> F1 redis-scrape
# redis 의 SCRAPE_INTERVAL/SCRAPE_TIMEOUT({eng}-exporter-params): engine_tiers.redis.realtime 을 명시했을 때만 존재한다.
# 값은 eval 하지 않고 case 화이트리스트 + 엄격 정규식(^([1-9]|[1-5][0-9]|60)s$)으로만 받으며, 쌍으로만 허용(timeout <= interval).
scrape_kv_ok() {  # scrape_kv_ok KEY=VAL
  local re='^([1-9]|[1-5][0-9]|60)s$'
  case "${1%%=*}" in SCRAPE_INTERVAL|SCRAPE_TIMEOUT) ;; *) return 1;; esac
  [[ "${1#*=}" =~ $re ]]
}

scrape_pair_ok() {  # scrape_pair_ok <interval> <timeout>
  local re='^([1-9]|[1-5][0-9]|60)s$'
  [[ "$1" =~ $re && "$2" =~ $re ]] || return 1
  [ "${2%s}" -le "${1%s}" ]
}

scrape_emit() {  # stdin: KEY=VAL 줄 -> 검증 후 정규화 출력. 한쪽만/규격 위반이면 rc 1, 둘 다 없으면 빈 출력
  local line iv="" tv=""
  while IFS= read -r line; do
    line="${line%$'\r'}"  # Windows 파이프의 CRLF 허용
    [ -n "$line" ] || continue
    scrape_kv_ok "$line" || { err "SCRAPE 값 형식 오류: ${line}"; return 1; }
    case "${line%%=*}" in SCRAPE_INTERVAL) iv="${line#*=}";; SCRAPE_TIMEOUT) tv="${line#*=}";; esac
  done
  if [ -z "$iv" ] && [ -z "$tv" ]; then return 0; fi
  scrape_pair_ok "$iv" "$tv" || { err "SCRAPE_INTERVAL/SCRAPE_TIMEOUT 쌍 오류(interval=${iv:-없음} timeout=${tv:-없음})"; return 1; }
  printf 'SCRAPE_INTERVAL=%s\nSCRAPE_TIMEOUT=%s\n' "$iv" "$tv"
}

scrape_params_from_cm() {  # 현재 ConfigMap 값 유지용. 조회 실패는 삼키지 않는다(값 소실 방지로 중단)
  local eng="$1" key val out=""
  [ "$eng" = "redis" ] || return 0
  for key in SCRAPE_INTERVAL SCRAPE_TIMEOUT; do
    val="$(kubectl get configmap "${eng}-exporter-params" -n "$NAMESPACE" --ignore-not-found \
      -o "jsonpath={.data.${key}}")" || { err "[${eng}] ${key} 조회 실패 — 기존 값을 유지할 수 없어 중단"; return 1; }
    [ -z "$val" ] || out="${out}${key}=${val}"$'\n'
  done
  scrape_emit <<< "$out"
}

scrape_params_from_config() {  # 중앙 설정(monitoring-config.yaml)의 redis override. redis 외/미설정이면 빈 출력
  local eng="$1" out
  [ "$eng" = "redis" ] || return 0
  out="$(python3 "${REPO_DIR}/scripts/dbops-intervals.py" --config "${REPO_DIR}/custom-metrics/monitoring-config.yaml" \
    --require-config scrape-params redis)" || { err "[redis] scrape-params 조회 실패(monitoring-config.yaml 설정 오류)"; return 1; }
  scrape_emit <<< "$out"
}
# <<< F1 redis-scrape

set_params() {  # set_params <engine> <version> [image]
  local eng="$1" ver="$2" img="${3:-}"
  # >>> F1 redis-scrape
  # 4번째 인자 scrape 모드: config(publish/install)=monitoring-config.yaml 명시값 게시(미설정이면 키 제거),
  #                        keep(기본: set-env/set-image/rollback)=기존 ConfigMap 값 유지.
  local smode="${4:-keep}" skv="" kv
  case "$smode" in keep|config) ;; *) err "set_params: 알 수 없는 scrape 모드 '${smode}'"; return 1;; esac
  if [ "$eng" = "redis" ]; then
    if [ "$smode" = "config" ]; then skv="$(scrape_params_from_config "$eng")" || return 1
    else skv="$(scrape_params_from_cm "$eng")" || return 1; fi
  fi
  # <<< F1 redis-scrape
  local args=(--from-literal=SYNC_VERSION="$ver" --from-literal=PUBLISHED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
              --from-literal=PUBLISHED_BY="${USER:-unknown}")
  if [ -z "$img" ]; then
    img=$(kubectl get configmap "${eng}-exporter-params" -n "$NAMESPACE" -o jsonpath='{.data.IMAGE}' 2>/dev/null || true)
  fi
  [ -n "$img" ] && args+=(--from-literal=IMAGE="$img")
  # >>> F1 redis-scrape
  while IFS= read -r kv; do [ -z "$kv" ] || args+=(--from-literal="$kv"); done <<< "$skv"
  # <<< F1 redis-scrape
  kubectl create configmap "${eng}-exporter-params" -n "$NAMESPACE" "${args[@]}" \
    --dry-run=client -o yaml | apply_cm
  # >>> F1 redis-scrape
  # 미설정(config)이면 이전에 어떤 경로로 들어갔든 SCRAPE_* 를 확실히 제거한다(apply 의 last-applied 추적에만 의존하지 않음).
  if [ "$eng" = "redis" ] && [ "$smode" = "config" ] && [ -z "$skv" ]; then
    kubectl patch configmap "${eng}-exporter-params" -n "$NAMESPACE" --type merge \
      -p '{"data":{"SCRAPE_INTERVAL":null,"SCRAPE_TIMEOUT":null}}' >/dev/null || return 1
  fi
  # <<< F1 redis-scrape
}

set_env_kv() {  # set_env_kv <engine> KEY=VAL...
  local eng="$1"; shift
  ensure_env_cm "$eng"
  local kv
  for kv in "$@"; do
    [[ "$kv" == *=* ]] || { err "KEY=VALUE 형식이 아닙니다: $kv"; exit 1; }
    kubectl patch configmap "${eng}-exporter-env" -n "$NAMESPACE" --type merge \
      -p "{\"data\":{\"${kv%%=*}\":\"${kv#*=}\"}}" >/dev/null
  done
}

snapshot() {  # 현재 중앙본 전체를 이력 ConfigMap 하나로 저장
  local eng="$1" ver="$2" tmpd; tmpd="$(mktemp -d)"
  local cm _miss=""
  for cm in $(central_cms_for "$eng"); do
    if kubectl get configmap "$cm" -n "$NAMESPACE" >/dev/null 2>&1; then
      # 이력에는 복원에 필요한 내용만 담는다. kubectl apply 가 붙인 last-applied 주석은 data 를 한 번 더 담고 있어
      # 그대로 모으면 이력 ConfigMap 이 객체 크기 한도를 넘는다(PostgreSQL 중앙본은 주석 포함 1MiB 초과).
      kubectl get configmap "$cm" -n "$NAMESPACE" -o json 2>/dev/null | python3 -c '
import json, sys
d = json.load(sys.stdin)
m = d.get("metadata", {})
for k in ("managedFields", "resourceVersion", "uid", "creationTimestamp", "selfLink", "generation"):
    m.pop(k, None)
a = m.get("annotations") or {}
a.pop("kubectl.kubernetes.io/last-applied-configuration", None)
if a: m["annotations"] = a
else: m.pop("annotations", None)
json.dump(d, sys.stdout, ensure_ascii=False, sort_keys=True)' > "${tmpd}/${cm}.json" \
        || { rm -rf "$tmpd"; err "이력 백업 중 CM 조회 실패(통신/권한): $cm"; return 1; }   # R6: 존재하는데 조회 실패 → 중단
      [ -s "${tmpd}/${cm}.json" ] || { rm -rf "$tmpd"; err "이력 백업 중 CM 조회 실패(빈 응답): $cm"; return 1; }
    else
      _miss="${_miss} $cm"   # R6: 미존재(선택 CM 가능) 는 기록만
    fi
  done
  [ -n "$_miss" ] && echo "[INFO] 이력 백업: 미존재 CM 건너뜀:${_miss}" >&2
  local hist="${eng}-exporter-history-$(printf '%s' "$ver" | tr -c 'a-zA-Z0-9.-' '-' | tr '[:upper:]' '[:lower:]' | sed 's/-*$//')"
  # R5: 이력 저장 실패를 성공으로 처리하지 않음
  ls "$tmpd"/*.json >/dev/null 2>&1 || { rm -rf "$tmpd"; err "이력 대상 ConfigMap 없음 (${eng})"; return 1; }
  local hfile; hfile="$(mktemp)"   # tmpd 밖에 둔다: --from-file="$tmpd" 가 이 파일까지 이력에 넣지 않도록
  kubectl create configmap "$hist" -n "$NAMESPACE" --from-file="$tmpd" \
    --dry-run=client -o yaml | kubectl label --local -f - -o yaml \
      "custom-metrics/history-of=${eng}" "custom-metrics/version=$(printf '%s' "$ver" | tr -c 'a-zA-Z0-9._-' '_' | cut -c1-63 | sed -E 's/^[^a-zA-Z0-9]+//; s/[^a-zA-Z0-9]+$//')" > "$hfile" \
    || { rm -rf "$tmpd" "$hfile"; err "이력 ConfigMap 생성 실패: ${hist}"; return 1; }
  # apply 가 아니라 create/replace: apply 는 내용 전체를 주석(한도 262144 바이트)에 한 번 더 넣어 큰 이력을 거부당한다.
  if kubectl get configmap "$hist" -n "$NAMESPACE" >/dev/null 2>&1; then
    kubectl replace -n "$NAMESPACE" -f "$hfile" >/dev/null
  else
    kubectl create -n "$NAMESPACE" -f "$hfile" >/dev/null
  fi || { rm -rf "$tmpd" "$hfile"; err "이력 ConfigMap 저장 실패: ${hist}"; return 1; }
  rm -f "$hfile"
  kubectl annotate configmap "$hist" -n "$NAMESPACE" --overwrite "custom-metrics/version-raw=${ver}" \
    "custom-metrics/created-at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" >/dev/null \
    || { rm -rf "$tmpd"; err "이력 annotation 실패: ${hist}"; return 1; }
  rm -rf "$tmpd"
  # 오래된 이력 정리
  kubectl get configmap -n "$NAMESPACE" -l "custom-metrics/history-of=${eng}" \
    --sort-by=.metadata.creationTimestamp -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' \
    | head -n "-${HISTORY_KEEP}" | xargs -r kubectl delete configmap -n "$NAMESPACE" >/dev/null 2>&1 || true
  info "이력 저장: ${hist}"
}

cmd_install() {
  pg_preflight || return 1
  # >>> F2 redis-lua-render
  prerender_redis_lua redis || { err "redis Lua 렌더 오류 — 설치 중단 (변경 없음)"; exit 1; }
  # <<< F2 redis-lua-render
  kubectl create configmap custom-metrics-propagate-script -n "$NAMESPACE" \
    --from-file=custom-metrics-propagate.sh="${REPO_DIR}/custom-metrics/custom-metrics-propagate.sh" \
    --dry-run=client -o yaml | apply_cm
  sed -E "s/namespace: (db-monitoring|observability)/namespace: ${NAMESPACE}/g; s/value: \"(db-monitoring|observability)\"/value: \"${NAMESPACE}\"/g" \
    "${REPO_DIR}/custom-metrics/custom-metrics-propagate-cronjob.yaml" | kubectl apply -f - >/dev/null
  local eng
  for eng in $ENGINES_ALL; do
    build_query_cms "$eng"
    ensure_env_cm "$eng"
    # install 은 위에서 중앙 쿼리 ConfigMap 을 설치 원본으로 다시 쓴다. 그 사이 publish 된 버전 표시를 그대로 두면
    # 내용은 설치 기본값인데 버전은 게시본을 가리킨다(status 가 synced 로 보임). 게시 이력이 있으면 버전을 바꿔 알린다.
    local _cur; _cur=$(kubectl get configmap "${eng}-exporter-params" -n "$NAMESPACE" -o jsonpath='{.data.SYNC_VERSION}' 2>/dev/null || true)
    if [ -z "$_cur" ]; then
      set_params "$eng" "initial" "" config
    elif [ "$_cur" != "initial" ]; then
      set_params "$eng" "install-$(date -u +%Y%m%d-%H%M%S)" "" config
      info "[$eng] 중앙본을 설치 기본값으로 다시 썼습니다 (이전 게시 버전 ${_cur}). 콘솔에서 바꾼 수집 주기·배치는 운영 반영을 다시 실행하세요."
    fi
  done
  info "중앙배포 동기화 설치 완료 (ns=${NAMESPACE}, CronJob=custom-metrics-propagate)"
}

cmd_publish() {
  local eng="$1"; shift; check_engine "$eng"
  local ver="" img=""; local -a envs=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --version) ver="$2"; shift 2;;
      --image)   img="$2"; shift 2;;
      --env)     envs+=("$2"); shift 2;;
      *) err "알 수 없는 옵션: $1"; exit 1;;
    esac
  done
  ver="${ver:-$(date -u +%Y%m%d-%H%M%S)}"
  # >>> F1 redis-scrape
  scrape_params_from_config "$eng" >/dev/null || { err "[$eng] SCRAPE 설정 오류 — 게시 중단 (변경 없음)"; exit 1; }
  # <<< F1 redis-scrape
  if [ "$eng" = "postgresql" ]; then pg_preflight || return 1; fi
  # >>> F2 redis-lua-render
  prerender_redis_lua "$eng" || { err "[$eng] redis Lua 렌더 오류 — 게시 중단 (변경 없음)"; exit 1; }
  # <<< F2 redis-lua-render
  # R4: 게시 전 현재 상태를 백업 이력으로 남겨, 이후 단계 실패 시 rollback 가능하게 한다
  snapshot "$eng" "pre-${ver}" || { err "게시 전 백업 이력 저장 실패 — 게시 중단 (변경 없음)"; exit 1; }
  build_query_cms "$eng"
  [ ${#envs[@]} -gt 0 ] && set_env_kv "$eng" "${envs[@]}"
  ensure_env_cm "$eng"
  set_params "$eng" "$ver" "$img" config
  snapshot "$eng" "$ver" || { err "게시 이력 저장 실패 — 'central-sync.sh rollback ${eng} pre-${ver}' 로 복원 가능"; exit 1; }
  info "[$eng] 게시 완료: version=${ver}. CronJob이 다음 주기에 배치로 반영합니다 (즉시: sync-now)."
}

cmd_set_env()   { local e="$1"; shift; check_engine "$e"; set_env_kv "$e" "$@"; set_params "$e" "env-$(date -u +%Y%m%d-%H%M%S)"; snapshot "$e" "$(kubectl get cm "$e-exporter-params" -n "$NAMESPACE" -o jsonpath='{.data.SYNC_VERSION}')"; }
cmd_set_image() { check_engine "$1"; set_params "$1" "image-$(date -u +%Y%m%d-%H%M%S)" "$2"; snapshot "$1" "$(kubectl get cm "$1-exporter-params" -n "$NAMESPACE" -o jsonpath='{.data.SYNC_VERSION}')"; }

cmd_status() {
  local filter="${1:-}"
  printf "%-12s %-40s %-24s %-10s %-20s\n" ENGINE DEPLOYMENT APPLIED_VERSION STATUS SYNCED_AT
  local eng
  for eng in $ENGINES_ALL; do
    [ -n "$filter" ] && [ "$filter" != "$eng" ] && continue
    local cver; cver=$(kubectl get configmap "${eng}-exporter-params" -n "$NAMESPACE" -o jsonpath='{.data.SYNC_VERSION}' 2>/dev/null || echo "-")
    echo "# ${eng}  (중앙 게시 버전: ${cver:-"-"})"
    kubectl get deployments -n "$NAMESPACE" -o json 2>/dev/null | ENG="$eng" python3 -c '
import json,os,sys
eng=os.environ["ENG"]
apps={"mysql":["mysql-exporter","prometheus-mysql-exporter"],"postgresql":["postgres-exporter","prometheus-postgres-exporter"],
      "sqlserver":["mssql-exporter"],"oracle":["oracle-exporter"],"redis":["redis-exporter","prometheus-redis-exporter"]}[eng]
for d in json.load(sys.stdin)["items"]:
    lb=d["metadata"].get("labels",{}); an=d["metadata"].get("annotations",{})
    if lb.get("custom-metrics/engine")==eng or lb.get("app") in apps or lb.get("app.kubernetes.io/name") in apps:
        print("%-12s %-40s %-24s %-10s %-20s"%(eng,d["metadata"]["name"],an.get("custom-metrics/applied-version","-"),
              an.get("custom-metrics/sync-status","pending"),an.get("custom-metrics/synced-at","-")))
' || true
  done
}

cmd_history() {
  check_engine "$1"
  kubectl get configmap -n "$NAMESPACE" -l "custom-metrics/history-of=$1" --sort-by=.metadata.creationTimestamp \
    -o custom-columns='NAME:.metadata.name,VERSION:.metadata.annotations.custom-metrics/version-raw,CREATED:.metadata.annotations.custom-metrics/created-at'
}

cmd_rollback() {
  local eng="$1" ver="${2:-}"; check_engine "$eng"
  local hist
  if [ -n "$ver" ]; then
    hist=$(kubectl get configmap -n "$NAMESPACE" -l "custom-metrics/history-of=${eng}" -o json \
      | V="$ver" python3 -c 'import json,os,sys;v=os.environ["V"];print(next((c["metadata"]["name"] for c in json.load(sys.stdin)["items"] if c["metadata"].get("annotations",{}).get("custom-metrics/version-raw")==v),""))')
  else
    hist=$(kubectl get configmap -n "$NAMESPACE" -l "custom-metrics/history-of=${eng}" --sort-by=.metadata.creationTimestamp \
      -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' | tail -n 2 | head -n 1)
  fi
  [ -z "$hist" ] && { err "되돌릴 이력이 없습니다 (history 확인)"; exit 1; }
  info "[$eng] ${hist} 로 중앙본 복원"
  local tmpd; tmpd="$(mktemp -d)"
  kubectl get configmap "$hist" -n "$NAMESPACE" -o json | python3 -c '
import json,sys,os
d=json.load(sys.stdin)["data"]; out=sys.argv[1]
for k,v in d.items():
    o=json.loads(v); o["metadata"]={"name":o["metadata"]["name"]}
    open(os.path.join(out,k),"w").write(json.dumps(o))
' "$tmpd"
  local f; for f in "$tmpd"/*.json; do kubectl apply -n "$NAMESPACE" -f "$f" >/dev/null; done
  rm -rf "$tmpd"
  local rv; rv=$(kubectl get configmap "${eng}-exporter-params" -n "$NAMESPACE" -o jsonpath='{.data.SYNC_VERSION}')
  set_params "$eng" "rollback-to-${rv}"
  # R3: 실패 표시된 exporter 의 플래그 해제 (복원된 중앙본으로 다음 주기에 재동기화)
  kubectl get deployments -n "$NAMESPACE" -o json 2>/dev/null \
    | python3 -c 'import json,sys;[print(d["metadata"]["name"]) for d in json.load(sys.stdin)["items"] if d["metadata"].get("annotations",{}).get("custom-metrics/needs-central-rollback")=="true"]' \
    | while read -r _d; do kubectl annotate deployment "$_d" -n "$NAMESPACE" "custom-metrics/needs-central-rollback-" >/dev/null 2>&1 || true; done
  info "[$eng] 롤백 게시 완료 (중앙 ConfigMap 내용 + 버전 복원) → CronJob이 배치 반영합니다."
}

cmd_sync_now() {
  kubectl create job "custom-metrics-propagate-manual-$(date +%s)" -n "$NAMESPACE" \
    --from=cronjob/custom-metrics-propagate
  info "즉시 동기화 Job 생성. 로그: kubectl logs -n ${NAMESPACE} -l job-name --tail=100"
}

case "${1:-}" in
  install)   cmd_install;;
  publish)   shift; [ $# -ge 1 ] || { err "publish <engine>"; exit 1; }; cmd_publish "$@";;
  set-env)   shift; [ $# -ge 2 ] || { err "set-env <engine> KEY=VAL"; exit 1; }; cmd_set_env "$@";;
  set-image) shift; [ $# -eq 2 ] || { err "set-image <engine> <image>"; exit 1; }; cmd_set_image "$@";;
  status)    shift; cmd_status "${1:-}";;
  history)   shift; [ $# -eq 1 ] || { err "history <engine>"; exit 1; }; cmd_history "$1";;
  rollback)  shift; [ $# -ge 1 ] || { err "rollback <engine> [version]"; exit 1; }; cmd_rollback "$@";;
  sync-now)  cmd_sync_now;;
  *) sed -n '2,22p' "$0"; exit 1;;
esac
