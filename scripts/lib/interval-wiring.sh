#!/usr/bin/env bash
# =============================================================================
# interval-wiring.sh — 수집 주기(tier) 공용 배선. source 전용(실행 진입점 없음).
# =============================================================================
# 목적: "주기 해석"과 "중앙 ConfigMap 게시"를 한 구현으로 묶는다.
#
# 왜 필요한가(실제 결함 2건을 구조적으로 막는다):
#   (1) 같은 ConfigMap 이름을 두 경로가 서로 다른 내용으로 게시했다.
#       deploy-custom-metrics.sh 는 주기를 주입한 렌더링본으로 {engine}-custom-queries-{tier} 를,
#       central-sync.sh 는 같은 이름을 원본 그대로 게시했다. deploy.sh 의 결합 체크섬이
#       두 값 사이를 왕복하면 custom-metrics-propagate CronJob 이 'stale' 로 오판해
#       Exporter 를 반복 재시작한다.
#   (2) 주기 계산식이 스크립트마다 달랐다(쉘 yaml_get 환산 / 인라인 python / python 모듈).
#       단위 오타·범위 초과가 한쪽에서만 걸려 '설정한 주기와 다른 주기로 배포'가 가능했다.
#
# 제공 함수:
#   dbops_tier_seconds <tier>           tier 주기(초)
#   dbops_tier_prom <tier>              Prometheus duration (10s / 1m / 1h)
#   dbops_tier_timeout <tier>           scrape_timeout (항상 interval 이하)
#   dbops_validate_intervals            세 tier 전체 검증(실패 시 1)
#   dbops_render_tier <engine> <tier> <src> <out>
#   dbops_publish_tier_cms <engine>     중앙 ConfigMap 게시(kubectl 필요)
#
# 전제: python3 + PyYAML, NAMESPACE 환경변수(게시 함수만), kubectl(게시 함수만).
# =============================================================================

# BASH_SOURCE(배열 첨자 없이)는 bash 에서 자기 경로, 그 외 쉘에서는 미설정이라 $0 로 떨어진다.
# 오프라인 테스트처럼 source 경로를 알 수 없는 환경은 DBOPS_INTERVAL_LIB_DIR 을 미리 지정한다.
if [ -z "${DBOPS_INTERVAL_LIB_DIR:-}" ]; then
    DBOPS_INTERVAL_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE:-$0}")" && pwd)"
fi
DBOPS_INTERVAL_REPO_ROOT="${DBOPS_INTERVAL_REPO_ROOT:-$(cd "${DBOPS_INTERVAL_LIB_DIR}/../.." && pwd)}"
DBOPS_INTERVAL_CONFIG="${DBOPS_INTERVAL_CONFIG:-${DBOPS_INTERVAL_REPO_ROOT}/custom-metrics/monitoring-config.yaml}"
# 자식 프로세스(build-pg-queries.py 등)도 같은 설정 파일을 읽어야 주기가 어긋나지 않는다.
export DBOPS_INTERVAL_CONFIG
DBOPS_CUSTOM_METRICS_DIR="${DBOPS_CUSTOM_METRICS_DIR:-${DBOPS_INTERVAL_REPO_ROOT}/custom-metrics}"
DBOPS_SCRIPTS_DIR="${DBOPS_SCRIPTS_DIR:-${DBOPS_INTERVAL_REPO_ROOT}/scripts}"

# --require-config: 설정 파일이 없으면 기본값으로 조용히 배포하지 않고 실패한다.
dbops_intervals_cli() {
    python3 "${DBOPS_SCRIPTS_DIR}/dbops-intervals.py" \
        --config "${DBOPS_INTERVAL_CONFIG}" --require-config "$@"
}

dbops_tier_seconds() { dbops_intervals_cli seconds "$1"; }
dbops_tier_prom()    { dbops_intervals_cli prom "$1"; }
dbops_tier_timeout() { dbops_intervals_cli timeout "$1"; }
dbops_validate_intervals() { dbops_intervals_cli validate; }

# 렌더링본 생성. 포맷 감지는 python 쪽(dbops_intervals.render)이 한다:
#   sql_exporter → min_interval / oracle 공식 → scrapeinterval / postgres → cache_seconds
#   mysqld SSOT·oracle community·redis Lua → 주기 필드가 없어 원문 그대로(거짓 주입 금지)
dbops_render_tier() {
    local engine="$1" tier="$2" src="$3" out="$4"
    if [ ! -f "${src}" ]; then
        echo "[ERROR] render 대상 파일 없음: ${src}" >&2
        return 1
    fi
    dbops_intervals_cli render "${engine}" "${tier}" "${src}" --out "${out}" || {
        echo "[ERROR] 주기 렌더 실패: ${engine}/${tier} (${src})" >&2
        return 1
    }
    if [ ! -s "${out}" ]; then
        echo "[ERROR] 주기 렌더 결과가 비어 있음: ${engine}/${tier} (${src})" >&2
        return 1
    fi
}

_dbops_apply_cm() {
    # 라벨은 데이터(.data)에 영향이 없어 중앙 체크섬을 바꾸지 않는다.
    local name="$1"
    shift
    kubectl create configmap "${name}" -n "${NAMESPACE}" "$@" --dry-run=client -o yaml \
        | kubectl label --local -f - \
            managed-by=deploy-custom-metrics component=tiered-monitoring --dry-run=client -o yaml \
        | kubectl apply -n "${NAMESPACE}" -f - >/dev/null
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
# redis-custom-lua 는 central-sync.sh(root/installer)·deploy.sh 와 같은 CLI(scripts/render-redis-lua.py)가 합성한
# 바이트만 게시한다(경로마다 바이트가 다르면 propagate 결합 체크섬이 왕복해 exporter 가 반복 롤링된다).
# 실패(rc≠0)/빈 출력/과대 출력이면 out 파일 하나만 지우고 1 을 반환한다 — 호출자는 ConfigMap 을 쓰기 전에 중단한다.
# --registry-optional 은 쓰지 않는다: 레지스트리 파일이 없으면 0건으로 낮추지 않고 실패한다.
DBOPS_REDIS_LUA_MAX_BYTES=900000
dbops_render_redis_lua() {  # dbops_render_redis_lua <out-file>: out 은 _dbops_lua_tmp_acquire 가 만든 디렉터리 안의 그 파일 하나뿐이어야 한다
    local out="$1" rc=0
    if ! _dbops_lua_tmp_out_ok "${out}"; then
        echo "[ERROR] redis Lua 렌더 출력 경로 거부(렌더·삭제 안 함): ${out}" >&2
        return 1
    fi
    rm -f -- "${out}"
    python3 "${DBOPS_SCRIPTS_DIR}/render-redis-lua.py" \
        --base "${DBOPS_CUSTOM_METRICS_DIR}/redis/redis-custom-metrics.lua" \
        --registry "${DBOPS_CUSTOM_METRICS_DIR}/redis/console-scripts.yaml" \
        --out "${out}" >/dev/null || rc=$?
    if [ "${rc}" -ne 0 ]; then
        rm -f -- "${out}"
        echo "[ERROR] redis Lua 렌더 실패 (rc=${rc})" >&2
        return 1
    fi
    if [ ! -s "${out}" ]; then
        rm -f -- "${out}"
        echo "[ERROR] redis Lua 렌더 결과가 비어 있음" >&2
        return 1
    fi
    if [ "$(( $(wc -c < "${out}") ))" -gt "${DBOPS_REDIS_LUA_MAX_BYTES}" ]; then
        rm -f -- "${out}"
        echo "[ERROR] redis Lua 렌더 결과가 너무 큼 (>${DBOPS_REDIS_LUA_MAX_BYTES} bytes)" >&2
        return 1
    fi
}
dbops_prerender_redis_lua() {  # 성공하면 ${_DBOPS_LUA_TMPDIR}/redis-custom-metrics.lua 에 합성 결과가 있다
    _dbops_lua_tmp_acquire || return 1
    dbops_render_redis_lua "${_DBOPS_LUA_TMPDIR}/redis-custom-metrics.lua" || return 1
}
# <<< F2 redis-lua-render

# 중앙 ConfigMap 게시 — deploy-custom-metrics.sh(apply)와 central-sync.sh(publish)가
#   반드시 같은 바이트를 올리도록 한 구현만 둔다. 목록/키 이름은 기존과 동일하다
#   (deploy.sh _auto_discovery_central_cms_for / custom-metrics-propagate.sh central_cms_for).
dbops_publish_tier_cms() {
    local eng="$1"
    local cm="${DBOPS_CUSTOM_METRICS_DIR}"
    local tmpdir tier src g tiers tmp rc=0
    : "${NAMESPACE:?NAMESPACE 가 필요하다}"
    # >>> F2 redis-lua-render
    # redis: ConfigMap 을 하나라도 쓰기 전에(F1 tmpdir 을 만들기도 전에) Lua 를 먼저 렌더한다 — 실패하면 정리할 것이 없다(부분 게시 방지).
    local redis_lua_file=""
    if [ "${eng}" = "redis" ]; then
        dbops_prerender_redis_lua || return 1
        redis_lua_file="${_DBOPS_LUA_TMPDIR}/redis-custom-metrics.lua"
    fi
    # <<< F2 redis-lua-render
    tmpdir="$(mktemp -d)" || return 1

    # 1) 등급 마운트 대상 tier ConfigMap (엔진 공통)
    for tier in realtime standard deep; do
        src="${cm}/${eng}/${tier}.yaml"
        [ -f "${src}" ] || continue
        dbops_render_tier "${eng}" "${tier}" "${src}" "${tmpdir}/${tier}.yaml" || { rc=1; break; }
        _dbops_apply_cm "${eng}-custom-queries-${tier}" \
            --from-file="${tier}.yaml=${tmpdir}/${tier}.yaml" || rc=1
    done

    # 2) 엔진별 '실제 exporter 입력' ConfigMap
    if [ ${rc} -eq 0 ]; then
        case "${eng}" in
            mysql)
                # mysqld 형식 SSOT → sql_exporter collector 재생성 후 주기 주입(AUDIT C01)
                python3 "${DBOPS_SCRIPTS_DIR}/convert-mysql-collectors.py" >/dev/null || rc=1
                for tier in realtime standard deep; do
                    [ ${rc} -eq 0 ] || break
                    dbops_render_tier mysql "${tier}" "${cm}/mysql/sql-exporter/${tier}.yaml" \
                        "${tmpdir}/mysql-${tier}.yaml" || rc=1
                done
                [ ${rc} -eq 0 ] && _dbops_apply_cm mysql-collectors \
                    --from-file="realtime.yaml=${tmpdir}/mysql-realtime.yaml" \
                    --from-file="standard.yaml=${tmpdir}/mysql-standard.yaml" \
                    --from-file="deep.yaml=${tmpdir}/mysql-deep.yaml" || rc=1
                ;;
            sqlserver)
                for tier in realtime standard deep; do
                    [ ${rc} -eq 0 ] || break
                    dbops_render_tier sqlserver "${tier}" "${cm}/sqlserver/${tier}.yaml" \
                        "${tmpdir}/mssql-${tier}.yaml" || rc=1
                done
                [ ${rc} -eq 0 ] && _dbops_apply_cm mssql-collectors \
                    --from-file="realtime.yaml=${tmpdir}/mssql-realtime.yaml" \
                    --from-file="standard.yaml=${tmpdir}/mssql-standard.yaml" \
                    --from-file="deep.yaml=${tmpdir}/mssql-deep.yaml" || rc=1
                ;;
            oracle)
                # 공식 exporter 형식만 scrapeinterval 을 읽는다(community 는 미지원 필드).
                for tier in realtime standard deep; do
                    [ ${rc} -eq 0 ] || break
                    dbops_render_tier oracle "${tier}" "${cm}/oracle/official/${tier}.yaml" \
                        "${tmpdir}/oracle-${tier}.yaml" || rc=1
                done
                [ ${rc} -eq 0 ] && _dbops_apply_cm oracle-custom-metrics \
                    --from-file="realtime.yaml=${tmpdir}/oracle-realtime.yaml" \
                    --from-file="standard.yaml=${tmpdir}/oracle-standard.yaml" \
                    --from-file="deep.yaml=${tmpdir}/oracle-deep.yaml" || rc=1
                ;;
            redis)
                # Lua 는 INFO 1회만 읽어 주기 필드가 없다 — 주기는 Prometheus scrape_interval 로만 통제.
                _dbops_apply_cm redis-custom-lua \
                    --from-file="redis-custom-metrics.lua=${redis_lua_file}" || rc=1
                ;;
            postgresql)
                # GRADE-SPLIT: postgres_exporter 는 --extend.query-path 파일 1개만 읽으므로
                #   등급별 병합본 4벌을 만든다(주기는 build-pg-queries.py 가 cache_seconds 로 주입).
                for g in gold silver bronze none; do
                    [ ${rc} -eq 0 ] || break
                    case "${g}" in
                        gold)   tiers="realtime,standard,deep";;
                        silver) tiers="realtime,standard";;
                        bronze) tiers="realtime";;
                        *)      tiers="";;
                    esac
                    tmp="${tmpdir}/pg-${g}.yaml"
                    if ! python3 "${DBOPS_SCRIPTS_DIR}/build-pg-queries.py" "${tmp}" --tiers "${tiers}"; then
                        echo "[ERROR] PG 병합 실패 (grade=${g})" >&2
                        rc=1
                        break
                    fi
                    _dbops_apply_cm "postgresql-custom-queries-${g}" \
                        --from-file="queries.yaml=${tmp}" || rc=1
                done
                ;;
        esac
    fi

    rm -rf "${tmpdir}"
    return ${rc}
}
