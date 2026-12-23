#!/bin/bash
# =============================================================================
# custom-metrics-propagate.sh  (CENTRAL-SYNC v2)
#
# 엔진별 "공통 배포(Central SSOT)"를 같은 엔진의 모든 Exporter에 비동기로 동기화한다.
# CronJob(custom-metrics-propagate)이 주기적으로 실행한다.
#
# 엔진별 중앙 리소스 (전부 ConfigMap, 엔진당 1벌):
#   {engine}-exporter-params        SYNC_VERSION, IMAGE (exporter 이미지 버전 고정)
#   {engine}-exporter-env           exporter 환경변수 (KEY=VALUE, 모든 exporter에 공통 주입)
#   {engine}-custom-queries-{tier}  tier별 커스텀 쿼리 (deploy-custom-metrics.sh)
#   postgresql-custom-queries-{gold,silver,bronze,none}  등급별 PG --extend.query-path 파일 (GRADE-SPLIT)
#   mssql-collectors                   sql_exporter 사이드카 collector 파일 (SQL Server 전용)
#
# 동작:
#   1) 엔진별 중앙 리소스 결합 checksum 계산 (central_cms_for 목록 고정 순서)
#   2) exporter Deployment의 적용 checksum(annotation custom-metrics/applied-checksum)과 비교
#        - annotation 없음 = 적용 여부 미확인 → 실제 동기화 후 기록
#        - 불일치            = 동기화 대상
#   3) 대상 Deployment를 BATCH_PERCENT% 단위로:
#        rollout pause → IMAGE 반영 → env 반영 → pod template checksum/version 갱신
#        → rollout resume → rollout status 대기
#        실패 시 rollout undo + sync-status=failed 기록 후 그 엔진의 나머지 배치 중단(fail-safe)
#   4) 성공 시 applied-checksum / applied-version / sync-status=synced 기록
#
# 상태 조회/게시/롤백은 scripts/central-sync.sh 사용.
#
# 환경변수:
#   NAMESPACE        (기본 db-monitoring)
#   ENGINES          (기본 "mysql postgresql sqlserver oracle redis")
#   BATCH_PERCENT    한 배치 비율 % (기본 20)
#   BATCH_INTERVAL   배치 간 대기 초 (기본 60)
#   ROLLOUT_TIMEOUT  배치 rollout 대기 초 (기본 300)
#   DRY_RUN          "true"면 변경 없이 로그만
# =============================================================================
set -uo pipefail

NAMESPACE="${NAMESPACE:-db-monitoring}"
ENGINES="${ENGINES:-mysql postgresql sqlserver oracle redis}"
BATCH_PERCENT="${BATCH_PERCENT:-20}"
BATCH_INTERVAL="${BATCH_INTERVAL:-60}"
ROLLOUT_TIMEOUT="${ROLLOUT_TIMEOUT:-300}"
DRY_RUN="${DRY_RUN:-false}"

A_APPLIED="custom-metrics/applied-checksum"
A_VERSION="custom-metrics/applied-version"
A_STATUS="custom-metrics/sync-status"
A_SYNCED_AT="custom-metrics/synced-at"
TOTAL_FAIL=0

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }

# ── 중앙 리소스 목록 (central-sync.sh / deploy.sh(_auto_discovery_central_cms_for) /
#    auto-discovery/discovery.sh(_discovery_central_cms_for) 와 반드시 동일, 4곳 동시 수정 필수) ──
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

central_checksum() {
  local eng="$1" combined="" cm sum data
  for cm in $(central_cms_for "$eng"); do
    data=$(kubectl get configmap "$cm" -n "$NAMESPACE" --ignore-not-found -o jsonpath='{.data}') || return 1
    sum=$(printf '%s' "$data" | sha256sum | cut -c1-16)
    combined="${combined}${cm}:${sum};"
  done
  echo -n "$combined" | sha256sum | cut -c1-16
}

param_get() {  # param_get <engine> <key>
  kubectl get configmap "$1-exporter-params" -n "$NAMESPACE" \
    -o "jsonpath={.data.$2}" 2>/dev/null || true
}

# 엔진별 exporter 선택자 (PROD 인라인 / WORKSHOP Helm 차트 라벨 모두 지원)
selectors_for() {
  # Existing auto-discovery exporters use unique app names. Include their
  # engine label so they receive the same central query/image/env updates.
  echo "managed-by=auto-discovery,exporter-type=$1"
  case "$1" in
    mysql)      echo "custom-metrics/engine=mysql app=mysql-exporter app=prometheus-mysql-exporter app.kubernetes.io/name=prometheus-mysql-exporter";;
    postgresql) echo "custom-metrics/engine=postgresql app=postgres-exporter app=prometheus-postgres-exporter app.kubernetes.io/name=prometheus-postgres-exporter";;
    sqlserver)  echo "custom-metrics/engine=sqlserver app=mssql-exporter";;
    oracle)     echo "custom-metrics/engine=oracle app=oracle-exporter";;
    redis)      echo "custom-metrics/engine=redis app=redis-exporter app=prometheus-redis-exporter app.kubernetes.io/name=prometheus-redis-exporter managed-by=dbops-manual,exporter-type=redis";;
    *)          echo "custom-metrics/engine=$1 app=$1-exporter";;
  esac
}

deploys_for() {
  local eng="$1" sel
  for sel in $(selectors_for "$eng"); do
    kubectl get deployments -n "$NAMESPACE" -l "$sel" \
      -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' || return 1
  done | sort -u | sed '/^$/d'
}

annot() { kubectl annotate deployment "$1" -n "$NAMESPACE" --overwrite "${@:2}" >/dev/null 2>&1; }

# >>> F1 redis-scrape
# redis exporter 의 Prometheus per-target scrape 덮어쓰기(engine_tiers.redis.realtime). {eng}-exporter-params 의
# SCRAPE_INTERVAL/SCRAPE_TIMEOUT 를 pod template annotation(dbops.aws/scrape-interval|timeout)으로 옮긴다.
# param_get 은 오류를 삼키므로(빈 값=미설정으로 오인) 쓰지 않고 엄격 조회한다. 값은 쌍·정규식 검증 후에만 사용.
SCRAPE_IV=""
SCRAPE_TO=""
scrape_read() {  # scrape_read <engine>: SCRAPE_IV/SCRAPE_TO 설정. 조회 실패·형식 오류·한쪽만 있음은 rc 1
  local eng="$1" iv to re='^([1-9]|[1-5][0-9]|60)s$'
  SCRAPE_IV=""; SCRAPE_TO=""
  [ "$eng" = "redis" ] || return 0
  iv="$(kubectl get configmap "${eng}-exporter-params" -n "$NAMESPACE" --ignore-not-found \
    -o 'jsonpath={.data.SCRAPE_INTERVAL}')" || return 1
  to="$(kubectl get configmap "${eng}-exporter-params" -n "$NAMESPACE" --ignore-not-found \
    -o 'jsonpath={.data.SCRAPE_TIMEOUT}')" || return 1
  iv="${iv%$'\r'}"; to="${to%$'\r'}"
  if [ -z "$iv" ] && [ -z "$to" ]; then return 0; fi
  [[ "$iv" =~ $re && "$to" =~ $re ]] || return 1
  [ "${to%s}" -le "${iv%s}" ] || return 1
  SCRAPE_IV="$iv"; SCRAPE_TO="$to"
}

scrape_annot_json() {  # scrape_annot_json <engine>: merge-patch annotations 에 이어 붙일 조각(redis 만). 미설정이면 null 로 제거
  [ "$1" = "redis" ] || return 0
  if [ -n "$SCRAPE_IV" ]; then
    printf ',"dbops.aws/scrape-interval":"%s","dbops.aws/scrape-timeout":"%s"' "$SCRAPE_IV" "$SCRAPE_TO"
  else
    printf ',"dbops.aws/scrape-interval":null,"dbops.aws/scrape-timeout":null'
  fi
}

scrape_drift() {  # scrape_drift <engine> <deploy>: 0=template annotation 불일치(동기화 필요) 1=일치/해당없음 2=조회 실패
  local eng="$1" dp="$2" got
  [ "$eng" = "redis" ] || return 1
  got="$(kubectl get deployment "$dp" -n "$NAMESPACE" \
    -o 'jsonpath={.spec.template.metadata.annotations.dbops\.aws/scrape-interval};{.spec.template.metadata.annotations.dbops\.aws/scrape-timeout}')" || return 2
  got="${got%$'\r'}"
  [ "$got" = "${SCRAPE_IV};${SCRAPE_TO}" ] && return 1
  return 0
}
# <<< F1 redis-scrape

sync_one() {  # sync_one <engine> <deploy> <central_sum> <version>
  local eng="$1" dp="$2" sum="$3" ver="$4"
  # >>> F1 redis-scrape
  local sc_json; sc_json="$(scrape_annot_json "$eng")"
  # <<< F1 redis-scrape
  local manual=0 ownership
  if [ "$eng" = "redis" ]; then
    ownership="$(kubectl get deployment "$dp" -n "$NAMESPACE" \
      -o 'jsonpath={.metadata.labels.managed-by};{.metadata.labels.exporter-type}')" || {
      log "    ❌ $dp 관리 라벨 조회 실패 — 이미지/env 변경을 피하기 위해 중단"; return 1;
    }
    [ "$ownership" = "dbops-manual;redis" ] && manual=1
  fi
  local image=""
  if [ "$manual" -eq 0 ]; then image="$(param_get "$eng" IMAGE)"; fi
  local ctr; ctr=$(kubectl get deployment "$dp" -n "$NAMESPACE" -o jsonpath='{.spec.template.spec.containers[0].name}' 2>/dev/null)
  local rc=0   # R3: image/env/template 적용 실패를 성공으로 기록하지 않음
  if [ -n "$image" ] && [ -z "$ctr" ]; then log "    ❌ $dp 컨테이너 이름 조회 실패"; rc=1; fi
  kubectl rollout pause deployment "$dp" -n "$NAMESPACE" >/dev/null 2>&1 || true
  if [ -n "$image" ] && [ -n "$ctr" ]; then
    kubectl set image deployment "$dp" -n "$NAMESPACE" "${ctr}=${image}" >/dev/null 2>&1 \
      || { log "    ❌ $dp 이미지 반영 실패 ($image)"; rc=1; }
  fi
  if [ "$manual" -eq 0 ] && kubectl get configmap "${eng}-exporter-env" -n "$NAMESPACE" >/dev/null 2>&1; then
    kubectl set env deployment "$dp" -n "$NAMESPACE" -c "$ctr" \
      --from="configmap/${eng}-exporter-env" --overwrite >/dev/null 2>&1 \
      || { log "    ❌ $dp env 반영 실패"; rc=1; }
  fi
  kubectl patch deployment "$dp" -n "$NAMESPACE" --type merge -p \
    "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"custom-metrics/checksum\":\"${sum}\",\"custom-metrics/sync-version\":\"${ver}\"${sc_json}}}}}}" \
    >/dev/null 2>&1 || { log "    ❌ $dp template patch 실패"; rc=1; }
  kubectl rollout resume deployment "$dp" -n "$NAMESPACE" >/dev/null 2>&1 || true
  return $rc
}

sync_engine() {
  local eng="$1"
  local deploys
  deploys="$(deploys_for "$eng")" || { TOTAL_FAIL=1; log "[$eng] 동기화 대상 조회 실패"; return 1; }
  [ -z "$deploys" ] && { log "[$eng] exporter 없음, 스킵"; return 0; }

  local sum
  sum="$(central_checksum "$eng")" || { TOTAL_FAIL=1; log "[$eng] 중앙 ConfigMap 조회 실패"; return 1; }
  local ver; ver="$(param_get "$eng" SYNC_VERSION)"; ver="${ver:-unversioned}"
  log "[$eng] 중앙 checksum=${sum} version=${ver}"
  # >>> F1 redis-scrape
  # checksum 계산 뒤에 읽는다: 그 사이 params 가 바뀌어도 다음 주기에 checksum 불일치로 다시 맞춰진다(반대 순서면 갱신 누락).
  scrape_read "$eng" || { TOTAL_FAIL=1; log "[$eng] SCRAPE 설정 조회/검증 실패 — 동기화 중단(변경 없음)"; return 1; }
  # <<< F1 redis-scrape

  local -a stale=()
  local dp cur
  for dp in $deploys; do
    cur=$(kubectl get deployment "$dp" -n "$NAMESPACE" -o "jsonpath={.metadata.annotations.custom-metrics/applied-checksum}" 2>/dev/null)
    # >>> F1 redis-scrape
    # if 조건 맥락에서 rc 를 읽는다(rc 1=일치/해당없음 이 set -e 중단 사유가 되지 않도록)
    local sc_rc=0
    if scrape_drift "$eng" "$dp"; then
      log "  [$dp] SCRAPE annotation 불일치: 동기화 대상"; stale+=("$dp"); continue
    else
      sc_rc=$?
    fi
    if [ "$sc_rc" -eq 2 ]; then
      TOTAL_FAIL=1; log "  [$dp] SCRAPE annotation 조회 실패: 이번 주기 판정 보류"; continue
    fi
    # <<< F1 redis-scrape
    if [ -z "$cur" ]; then
      log "  [$dp] 적용 버전 미확인: 중앙본 동기화 후 기록"
      stale+=("$dp")
    elif [ "$cur" != "$sum" ]; then
      stale+=("$dp")
    fi
  done
  [ ${#stale[@]} -eq 0 ] && { log "[$eng] 최신 상태"; return 0; }

  local total=${#stale[@]}
  local batch=$(( (total * BATCH_PERCENT + 99) / 100 )); [ "$batch" -lt 1 ] && batch=1
  log "[$eng] 동기화 대상 ${total}개 · 배치 ${batch}개 · 간격 ${BATCH_INTERVAL}s"

  local i=0
  while [ "$i" -lt "$total" ]; do
    local slice=("${stale[@]:$i:$batch}")
    log "  배치: ${slice[*]}"
    if [ "$DRY_RUN" = "true" ]; then
      log "  [DRY_RUN] 변경 생략"
    else
      local -A sfail=()
      for dp in "${slice[@]}"; do annot "$dp" "${A_STATUS}=syncing"; sync_one "$eng" "$dp" "$sum" "$ver" || sfail[$dp]=1; done
      local failed=0
      for dp in "${slice[@]}"; do
        if [ -n "${sfail[$dp]:-}" ]; then
          log "    ❌ $dp 변경 적용 실패(image/env/template) → undo, synced 로 기록하지 않음"
          kubectl rollout undo deployment "$dp" -n "$NAMESPACE" >/dev/null 2>&1 || true
          kubectl rollout status deployment "$dp" -n "$NAMESPACE" --timeout="${ROLLOUT_TIMEOUT}s" >/dev/null 2>&1 || true
          annot "$dp" "${A_STATUS}=failed" "custom-metrics/failed-version=${ver}" "custom-metrics/needs-central-rollback=true"
          failed=1
        elif kubectl rollout status deployment "$dp" -n "$NAMESPACE" --timeout="${ROLLOUT_TIMEOUT}s" >/dev/null 2>&1; then
          annot "$dp" "${A_APPLIED}=${sum}" "${A_VERSION}=${ver}" "${A_STATUS}=synced" "${A_SYNCED_AT}=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
          log "    $dp 동기화 완료 (${ver})"
        else
          log "    ❌ $dp rollout 실패 → 이전 리비전으로 undo"
          kubectl rollout undo deployment "$dp" -n "$NAMESPACE" >/dev/null 2>&1 || true
          annot "$dp" "${A_STATUS}=failed" "custom-metrics/failed-version=${ver}" "custom-metrics/needs-central-rollback=true"
          failed=1
        fi
      done
      if [ "$failed" -eq 1 ]; then
        TOTAL_FAIL=1
        log "[$eng] 배치 실패 → 이 엔진의 나머지 배치 중단"
        log "[$eng] ⚠️ Deployment undo 는 공유 ConfigMap 내용을 되돌리지 않습니다. 설정까지 복원: scripts/central-sync.sh rollback ${eng}"
        return 1
      fi
    fi
    i=$(( i + batch ))
    if [ "$i" -lt "$total" ] && [ "$DRY_RUN" != "true" ]; then
      log "  다음 배치까지 ${BATCH_INTERVAL}s 대기"; sleep "$BATCH_INTERVAL"
    fi
  done
  log "[$eng] 동기화 완료"
}

main() {
  log "=== 중앙배포 비동기 동기화 시작 (ns=${NAMESPACE}) ==="
  kubectl get deployments -n "$NAMESPACE" --request-timeout=20s >/dev/null || { log "kubectl 연결 실패 (ns=${NAMESPACE})"; exit 1; }
  for eng in $ENGINES; do sync_engine "$eng" || true; done
  log "=== 동기화 종료 (실패=${TOTAL_FAIL}) ==="
  exit "$TOTAL_FAIL"
}
main "$@"
