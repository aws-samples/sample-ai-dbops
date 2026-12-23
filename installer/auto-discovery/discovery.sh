#!/bin/bash
# =============================================================================
# DB Auto-Discovery Script
# DB 자동 탐색 스크립트
# -----------------------------------------------------------------------------
# AWS API를 스캔하여 모든 DB 인스턴스를 발견하고,
# 현재 실행 중인 Exporter와 비교하여 새로운 DB에 대해 자동으로 Exporter를 배포합니다.
#
# 지원 엔진:
#   - Aurora MySQL (aurora-mysql)
#   - Aurora PostgreSQL (aurora-postgresql)
#   - RDS MySQL (mysql)
#   - RDS PostgreSQL (postgres)
#   - RDS SQL Server (sqlserver-*)
#   - ElastiCache Redis/Valkey
#   - DynamoDB
#
# 사용법:
#   이 스크립트는 CronJob에 의해 자동으로 실행됩니다.
#   수동 실행: kubectl create job --from=cronjob/db-discovery manual-discovery -n db-monitoring
#
# 환경변수:
#   NAMESPACE         - K8s 네임스페이스 (기본: db-monitoring, deploy.sh와 일치)
#   AUTO_CLEANUP      - 고아 Exporter 자동 정리 여부 (true/false)
#   DEFAULT_REPLICAS  - 기본 레플리카 수 (기본: 2, HA)
#   SECRET_NAME_PATTERN - Secrets Manager 시크릿 이름 패턴
#   ENABLED_ENGINES   - 엔진별 수집 on/off. 쉼표/공백 구분 목록(mysql postgresql sqlserver redis dynamodb).
#                       비어있음(기본) = 전체 활성(기존 동작과 동일, 하위호환).
#                       예) ENABLED_ENGINES="mysql" 이면 이번 탐색은 MySQL(Aurora+RDS)만 신규 발견/배포.
#                       단독 토큰 none = 모든 엔진 신규 발견 OFF(중앙 콘솔 명시 OFF). 다른 토큰과 섞을 수 없다.
#                       oracle 은 이 목록에 없음 — RDS Oracle 은 auto-discovery 대상이 아니라 항상
#                       config.yaml(databases.rds_oracle) / scripts/add-manual-target.sh 로만 등록됨.
#                       이미 배포된 Exporter는 건드리지 않음(다음 주기부터 신규 발견 대상만 필터링).
# =============================================================================

set -euo pipefail

# =============================================================================
# 색상 정의 (로그 가독성)
# =============================================================================
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

# =============================================================================
# 전역 변수
# =============================================================================
# deploy.sh의 NAMESPACE=db-monitoring 및 Prometheus 스캔 대상과 일치시킴
NAMESPACE="${NAMESPACE:-db-monitoring}"
AUTO_CLEANUP="${AUTO_CLEANUP:-false}"
DEFAULT_REPLICAS="${DEFAULT_REPLICAS:-2}"   # A1: HA 기본 2개 (CronJob env 또는 configmap에서 조정 가능)
# [D5] ElastiCache(Redis/Valkey) 노드 수집 용량 상한 — 정책값(성능 보장 아님). CronJob env 로 조정 가능.
#   RG 단위로 판단한다: 누적이 상한을 넘기는 RG 는 "전체 보류"(노드 일부만 자동 샘플링하지 않음) + 미수집 로그.
#   REDIS_MAX_NODES: 자동 수집할 redis 노드 총수 상한. REDIS_MAX_EXPORTER_PODS: 노드×DEFAULT_REPLICAS Pod 상한.
REDIS_MAX_NODES="${REDIS_MAX_NODES:-100}"
REDIS_MAX_EXPORTER_PODS="${REDIS_MAX_EXPORTER_PODS:-200}"
# [D5] 런타임 누적 상태(상한 게이트용) — 전역. discover_elasticache 는 리전/계정마다 재호출되므로
#   함수 안 local 로 두면 호출마다 0 으로 리셋되어 "자동발견 설치 단위 전체" 상한이 리전/계정별로 쪼개진다.
#   전역 선언 + RG 루프 process substitution 으로 리전/계정 경계를 넘어 정확히 누적한다.
redis_cumulative=0
REDIS_CAP_WARNED=0
# 중괄호가 포함된 기본값을 ${VAR:-...} 안에 쓰면 첫 }에서 확장이 끝납니다.
SECRET_NAME_PATTERN="${SECRET_NAME_PATTERN:-}"
if [ -z "${SECRET_NAME_PATTERN}" ]; then
  SECRET_NAME_PATTERN='/db-monitoring/{identifier}/credentials'
fi
CONFIG_FILE="/config/accounts.yaml"
TEMPLATES_DIR="/templates"
# 엔진별 수집 on/off (쉼표/공백 구분, 빈 값=전체 활성). 허용 토큰 5개 — 상세는 파일 상단 주석 참조.
ENABLED_ENGINES="${ENABLED_ENGINES:-}"
_VALID_ENGINE_TOKENS="mysql postgresql sqlserver redis dynamodb"

# 통계 카운터
DISCOVERED_COUNT=0
NEW_DEPLOYED_COUNT=0
SKIPPED_COUNT=0
CLEANUP_COUNT=0
ERROR_COUNT=0
# NEW-C-2: 서브셸(| while read)에서 증가한 ERROR_COUNT는 부모 셸에 반영되지 않으므로,
#   배포 오류를 파일 플래그로 기록하여 main()에서 exit code에 반영한다.
ERROR_FLAG_FILE="${TMPDIR:-/tmp}/discovery_error_flag.$$"
rm -f "$ERROR_FLAG_FILE" 2>/dev/null || true
# 자격증명 비밀이 없어 건너뛴 DB (엔진<TAB>식별자<TAB>계정<TAB>리전, 한 줄에 하나). 서브셸에서도 쌓이도록 파일에 적는다.
#   오류가 아니다: 실행은 성공으로 끝나고, 목록은 로그와 ConfigMap db-discovery-status 에 남아 콘솔 카드가 보여 준다.
WAITING_FILE="${TMPDIR:-/tmp}/discovery_waiting.$$"
rm -f "$WAITING_FILE" 2>/dev/null || true

# =============================================================================
# 유틸리티 함수
# =============================================================================

# 자격증명 비밀이 없어 건너뛴 DB 를 로그와 ConfigMap db-discovery-status 에 남긴다 (콘솔의 자동 디스커버리 카드가 읽는다).
#   오류가 아니므로 종료 코드에 영향을 주지 않는다. ConfigMap 을 못 써도 발견 결과는 그대로다.
publish_waiting_databases() {
  local list="" count=0 engine identifier account region
  if [ -s "$WAITING_FILE" ]; then
    list=$(sort -u "$WAITING_FILE")
    count=$(printf '%s\n' "${list}" | grep -c . || true)
    log_warn "자격증명 비밀이 없어 건너뛴 DB: ${count}개 (오류 아님 — 비밀을 만들면 다음 실행에서 수집을 시작합니다)"
    while IFS=$'\t' read -r engine identifier account region; do
      if [ -n "${identifier}" ]; then log_warn "  - ${engine}/${identifier}"; fi
    done <<< "${list}"
  else
    log_info "자격증명 비밀이 없어 건너뛴 DB: 없음"
  fi
  if ! kubectl create configmap db-discovery-status -n "${NAMESPACE}" \
      --from-literal=checked_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      --from-literal=waiting_count="${count}" \
      --from-literal=waiting="${list}" \
      --dry-run=client -o yaml 2>/dev/null | kubectl apply -f - >/dev/null 2>&1; then
    log_warn "상태 ConfigMap(db-discovery-status) 갱신 실패 — 콘솔 카드의 '건너뛴 DB' 목록이 갱신되지 않습니다"
  fi
  rm -f "$WAITING_FILE" 2>/dev/null || true
}

# 수집기의 Pod 는 시작할 때의 Secret 값만 읽는다. Secret 을 새 값으로 바꿔도 Pod 가 다시 뜨지 않으면 예전 계정·암호로
#   계속 접속한다 (2026-12-05 실환경: 같은 이름으로 다시 만든 DB 의 수집기가 "password authentication failed" 로 남았고,
#   그 수집기 하나 때문에 기본 배포의 수집 검증이 실패했다).
#   그래서 Pod 템플릿에 "어느 버전의 Secret 으로 떴는지"(Secret 의 resourceVersion)를 적어 둔다: 값이 바뀌면 Deployment 가
#   Pod 를 다시 띄운다. 계정·암호에서 나온 값은 적지 않는다.
SECRET_VERSION_ANNOTATION="discovery.db-monitoring/secret-version"

# deploy_exporter 가 Secret 과 Deployment 를 적용한 뒤 부른다. 자기 Secret 이 없는 수집기(Redis 공유 Secret, DynamoDB)는 건너뛴다.
stamp_secret_version() {
  local name="$1" version
  version=$(kubectl get secret "${name}-secret" -n "${NAMESPACE}" -o jsonpath='{.metadata.resourceVersion}' 2>/dev/null) || return 0
  [ -n "${version}" ] || return 0
  kubectl patch deployment "${name}" -n "${NAMESPACE}" --type merge \
    -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"${SECRET_VERSION_ANNOTATION}\":\"${version}\"}}}}}" >/dev/null 2>&1 \
    || log_warn "  수집기 ${name} 에 Secret 버전을 적지 못했습니다 — 자격증명이 바뀌어도 Pod 가 다시 뜨지 않을 수 있습니다"
  return 0
}

# 이미 있는 자동 수집기가 지금의 모니터링 자격증명(Secrets Manager)으로 떠 있는지 확인한다.
#   0 = 그렇다(또는 확인할 수 없어 건드리지 않는다: 비밀이 없거나 읽지 못함, 수집기의 Secret 을 읽지 못함, mysql/postgresql 이 아님)
#   1 = 다시 배포해야 한다: 저장된 계정·암호가 비밀과 다르거나, Pod 가 지금의 Secret 으로 뜬 것이 아니다(위 표시가 다르거나 없다).
#       호출한 쪽이 deploy_exporter 로 넘어가 Secret 을 새로 쓰고 표시를 갱신한다 → Pod 가 다시 뜬다.
#   표시가 없는 예전 수집기는 처음 한 번 다시 배포된다(복제본이 둘이면 하나씩 교체된다).
collector_credentials_current() {
  local identifier="$1" engine="$2" region="$3" fallback_id="$4" acct="$5"
  local user_key pass_key
  case "${engine}" in
    mysql|aurora-mysql) user_key="USERNAME"; pass_key="PASSWORD" ;;
    postgresql|aurora-postgresql) user_key="DATA_SOURCE_USER"; pass_key="DATA_SOURCE_PASS" ;;
    *) return 0 ;;
  esac
  local sel="managed-by=auto-discovery,db-instance=${identifier}"
  [ -n "${acct}" ] && sel="${sel},account-id=${acct}"
  [ -n "${region}" ] && sel="${sel},region=${region}"
  local name wanted have have_user have_pass stamped
  name=$(kubectl get deployment -n "${NAMESPACE}" -l "${sel}" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null) || return 0
  [ -n "${name}" ] || return 0
  wanted=$(get_monitoring_credentials "${identifier}" "${region}" "${fallback_id}" "${engine}" 2>/dev/null) || return 0
  have=$(kubectl get secret "${name}-secret" -n "${NAMESPACE}" -o json 2>/dev/null) || return 0
  have_user=$(printf '%s' "${have}" | jq -r --arg k "${user_key}" '.data[$k] // empty' | base64 -d 2>/dev/null) || return 0
  have_pass=$(printf '%s' "${have}" | jq -r --arg k "${pass_key}" '.data[$k] // empty' | base64 -d 2>/dev/null) || return 0
  [ -n "${have_user}" ] || return 0
  if [ "${have_user}" != "$(printf '%s' "${wanted}" | jq -r '.username')" ] \
      || [ "${have_pass}" != "$(printf '%s' "${wanted}" | jq -r '.password')" ]; then
    log_info "  모니터링 자격증명이 바뀜 — 수집기를 새 자격증명으로 다시 배포합니다: ${name}"
    return 1
  fi
  stamped=$(kubectl get deployment "${name}" -n "${NAMESPACE}" \
      -o jsonpath='{.spec.template.metadata.annotations.discovery\.db-monitoring/secret-version}' 2>/dev/null) || return 0
  if [ "${stamped}" != "$(printf '%s' "${have}" | jq -r '.metadata.resourceVersion // empty')" ]; then
    log_info "  수집기의 Pod 가 지금의 자격증명 Secret 으로 뜬 것이 아님 — 다시 배포합니다: ${name}"
    return 1
  fi
  return 0
}

# deploy_exporter 가 0 이 아닐 때 남기는 한 줄. 3 = 자격증명 비밀이 없어 건너뜀 (위에서 이미 알렸고 오류가 아니다)
note_deploy_result() {
  local rc="$1" identifier="$2"
  [ "${rc}" -eq 3 ] && return 0
  log_warn "  ⚠️ Exporter 배포 실패(다음 대상 계속): ${identifier}"
}

# 로그 출력 함수
log_info() {
  echo -e "${GREEN}[INFO]${NC} $(date '+%Y-%m-%d %H:%M:%S') $*" >&2
}

log_warn() {
  echo -e "${YELLOW}[WARN]${NC} $(date '+%Y-%m-%d %H:%M:%S') $*" >&2
}

log_error() {
  echo -e "${RED}[ERROR]${NC} $(date '+%Y-%m-%d %H:%M:%S') $*" >&2
}

log_debug() {
  echo -e "${BLUE}[DEBUG]${NC} $(date '+%Y-%m-%d %H:%M:%S') $*" >&2
}

log_discovery() {
  echo -e "${CYAN}[DISCOVERY]${NC} $(date '+%Y-%m-%d %H:%M:%S') $*"
}

# =============================================================================
# 엔진별 수집 on/off (ENABLED_ENGINES)
# =============================================================================
# ENABLED_ENGINES 에 지정된 토큰이 ${_VALID_ENGINE_TOKENS} 밖이면 설정 오타를 그대로
# 통과시키지 않고 즉시 실패시킨다(의도한 엔진이 조용히 전부 비활성되는 사고 방지).
# dbops-discovery-feature: enabled-engines-none/1
# (중앙 콘솔 게시기가 클러스터의 db-discovery-script 에 이 지원이 있는지 이 줄로 확인한다.)
# 단독 none 만 허용 — engine_enabled 는 그대로라 어떤 엔진도 활성이 아니다(빈값=전체 활성은 불변).
_enabled_engines_is_none() {
  local -a _toks
  # shellcheck disable=SC2206
  _toks=(${ENABLED_ENGINES//,/ })
  [ "${#_toks[@]}" -eq 1 ] && [ "${_toks[0]}" = "none" ]
}

validate_enabled_engines() {
  [ -z "${ENABLED_ENGINES}" ] && return 0
  _enabled_engines_is_none && return 0
  local tok
  for tok in ${ENABLED_ENGINES//,/ }; do
    case " ${_VALID_ENGINE_TOKENS} " in
      *" ${tok} "*) ;;
      *)
        log_error "ENABLED_ENGINES 에 알 수 없는 엔진 '${tok}' (허용: ${_VALID_ENGINE_TOKENS})"
        return 1
        ;;
    esac
  done
  return 0
}

# engine_enabled <token> — ENABLED_ENGINES 가 비어있으면 항상 활성(하위호환).
engine_enabled() {
  local want="$1"
  [ -z "${ENABLED_ENGINES}" ] && return 0
  case " ${ENABLED_ENGINES//,/ } " in
    *" ${want} "*) return 0 ;;
    *) return 1 ;;
  esac
}

# 구분선 출력
print_separator() {
  echo "============================================================================="
}

# =============================================================================
# AWS 크로스 계정 AssumeRole 함수
# 대상 계정의 IAM Role을 Assume하여 임시 자격증명을 획득합니다.
# =============================================================================
assume_role() {
  local role_arn="$1"
  local session_name="db-discovery-$(date +%s)"
  # target-role-cfn.yaml의 신뢰 조건과 일치시킨다. 사용자 역할은 accounts의
  # external_id로 재정의한다. 검증·탐색·정리 모두 이 함수를 사용한다.
  local external_id
  external_id=$(python3 - "${CONFIG_FILE}" "${role_arn}" <<'PY'
import sys, yaml
path, role_arn = sys.argv[1:]
with open(path, encoding="utf-8") as stream:
    config = yaml.safe_load(stream) or {}
account = next((a for a in config.get("accounts", []) if a.get("role_arn") == role_arn), None)
if account is None:
    raise SystemExit("AssumeRole 대상이 accounts 설정에 없습니다.")
value = account.get("external_id") or ("db-monitoring-" + role_arn.split(":")[4])
if not isinstance(value, str):
    raise SystemExit("external_id는 문자열이어야 합니다.")
print(value)
PY
  ) || return 1

  log_info "AssumeRole 실행: ${role_arn}"

  # STS AssumeRole 호출
  local credentials
  if ! credentials=$(aws sts assume-role \
    --role-arn "${role_arn}" \
    --role-session-name "${session_name}" \
    --external-id "${external_id}" \
    --duration-seconds 3600 \
    --output json 2>/dev/null); then
    log_error "AssumeRole 실패: ${role_arn}"
    return 1
  fi

  # 임시 자격증명 환경변수 설정
  export AWS_ACCESS_KEY_ID=$(echo "${credentials}" | jq -r '.Credentials.AccessKeyId')
  export AWS_SECRET_ACCESS_KEY=$(echo "${credentials}" | jq -r '.Credentials.SecretAccessKey')
  export AWS_SESSION_TOKEN=$(echo "${credentials}" | jq -r '.Credentials.SessionToken')

  log_info "AssumeRole 성공 (만료: $(echo "${credentials}" | jq -r '.Credentials.Expiration'))"
  return 0
}

# AssumeRole 해제 (원래 IRSA 자격증명으로 복원)
clear_assumed_role() {
  unset AWS_ACCESS_KEY_ID
  unset AWS_SECRET_ACCESS_KEY
  unset AWS_SESSION_TOKEN
  log_debug "AssumeRole 해제 - IRSA 자격증명으로 복원"
}

# =============================================================================
# 기본 설치(deploy.sh)가 이 식별자를 이미 수집하는지 확인합니다.
# Aurora 는 기본 설치가 '클러스터 식별자'(writer 엔드포인트)로 등록하므로, 인스턴스 단위
# 발견에서 writer 멤버를 또 배포하면 같은 DB 를 두 번 수집하게 된다.
# 조회 실패는 '없음'으로 본다(기존 동작 유지).
# =============================================================================
static_collector_exists() {
  local identifier="$1" acct="${2:-${CURRENT_ACCOUNT_ID:-}}" rgn="${3:-${CURRENT_REGION:-}}"
  local sel="db-instance=${identifier}" out
  [ -n "${acct}" ] && sel="${sel},account-id=${acct}"
  [ -n "${rgn}" ] && sel="${sel},region=${rgn}"
  out=$(kubectl get service -n "${NAMESPACE}" \
      -l "managed-by=deploy-sh,component=database-exporter,${sel}" -o json 2>/dev/null) || return 1
  [ "$(echo "${out}" | jq '.items | length')" -gt 0 ]
}

# =============================================================================
# Exporter 존재 여부 확인
# 해당 DB 인스턴스에 대한 Exporter가 이미 배포되어 있는지 확인합니다.
# =============================================================================
exporter_exists() {
  local identifier="$1"
  # AUDIT I13: 계정·리전까지 일치해야 같은 DB 로 본다 (다계정 동명 DB 오판 방지)
  local acct="${2:-${CURRENT_ACCOUNT_ID:-}}" rgn="${3:-${CURRENT_REGION:-}}"
  local sel="db-instance=${identifier}"
  [ -n "${acct}" ] && sel="${sel},account-id=${acct}"
  [ -n "${rgn}" ] && sel="${sel},region=${rgn}"

  # 기본 설치는 Deployment의 target 라벨과 Service의 DB 식별 라벨을 사용한다.
  # 같은 계정·리전·DB의 기본 수집기가 있으면 중복 자동 수집기를 만들지 않는다.
  local static existing
  if ! static=$(kubectl get service -n "${NAMESPACE}" \
      -l "managed-by=deploy-sh,component=database-exporter,${sel}" -o json) || \
     ! existing=$(kubectl get deployment -n "${NAMESPACE}" \
      -l "managed-by=auto-discovery,${sel}" -o json); then
    log_error "기존 수집기 조회 실패: ${identifier}"
    touch "$ERROR_FLAG_FILE"
    return 0
  fi
  if [ "$(echo "${static}" | jq '.items | length')" -gt 0 ]; then
    # 이전 버전에서 생성한 중복만 정리한다. 기본 설치의 리소스는 보존한다.
    local name
    for name in $(echo "${existing}" | jq -r '.items[].metadata.name'); do
      log_info "기본 수집기와 중복된 자동 수집기 정리: ${name}"
      kubectl delete deployment,service,configmap,secret,poddisruptionbudget \
        -n "${NAMESPACE}" -l "managed-by=auto-discovery,app=${name}" \
        --ignore-not-found=true || { touch "$ERROR_FLAG_FILE"; return 0; }
    done
    # 이전 버전의 Secret에는 app 라벨이 없으므로 계정·리전·DB 식별자로 정리한다.
    kubectl delete secret -n "${NAMESPACE}" -l "managed-by=auto-discovery,${sel}" \
      --ignore-not-found=true || { touch "$ERROR_FLAG_FILE"; return 0; }
    log_debug "기본 설치에서 이미 수집 중: ${identifier}"
    return 0
  fi
  if [ "$(echo "${existing}" | jq '.items | length')" -gt 0 ]; then
    local grade="${DISCOVERY_GRADE:-${DEFAULT_GRADE:-gold}}"
    case "${grade}" in gold|silver|bronze|none) ;; *) grade=gold;; esac
    # 기존 자동 수집기도 선택한 HA·등급과 수정된 템플릿으로 재조정한다.
    # 엔진 선택에서 제외된 대상은 이 함수에 도달하지 않으므로 그대로 보존된다.
    if echo "${existing}" | jq -e --argjson replicas "${DEFAULT_REPLICAS}" \
        --arg grade "${grade}" --arg revision "${DISCOVERY_TEMPLATE_REVISION:-}" \
        'any(.items[]; .spec.replicas != $replicas
          or .metadata.labels["monitoring-grade"] != $grade
          or .metadata.annotations["discovery.db-monitoring/template-revision"] != $revision)' >/dev/null; then
      log_info "자동 수집기 설정 갱신: ${identifier} (replicas=${DEFAULT_REPLICAS}, grade=${grade})"
      return 1
    fi
    warn_wiring_drift "managed-by=auto-discovery,${sel}"
    return 0
  fi
  return 1
}

# HA를 끄면 단일 Pod의 노드 드레인을 막는 PDB를 만들지 않는다.
filter_ha_documents() {
  python3 -c '
import json, os, sys, yaml
replicas = int(os.environ["REPLICAS"])
assert replicas >= 1, "Exporter replicas must be positive"
docs = [d for d in yaml.safe_load_all(sys.stdin) if d]
items = [d for d in docs if replicas >= 2 or d.get("kind") != "PodDisruptionBudget"]
# JSON preserves string account IDs with leading zeroes across Kubernetes YAML parsers.
json.dump({"apiVersion": "v1", "kind": "List", "items": items}, sys.stdout)
'
}

# 중단된 중복 정리에서 Deployment만 먼저 삭제된 경우의 PDB를 회수한다.
# DB 조회 결과나 엔진 선택과 관계없이, 대응하는 K8s Deployment가 없을 때만 삭제한다.
cleanup_orphan_pdbs() {
  local deployments pdbs names name
  if ! deployments=$(kubectl get deployment -n "${NAMESPACE}" -o json) || \
     ! pdbs=$(kubectl get poddisruptionbudget -n "${NAMESPACE}" \
       -l "managed-by=auto-discovery,component=database-exporter" -o json); then
    log_error "자동 수집기 PDB 정리 조회 실패"
    touch "$ERROR_FLAG_FILE"
    return 1
  fi
  # Deployment annotations can contain large embedded query files. Stream JSON
  # through stdin rather than exceeding the OS limit for one command argument.
  if ! names=$(printf '%s\n%s\n' "${deployments}" "${pdbs}" | jq -rs '
    .[0].items as $deployments | .[1].items[]
    | .metadata.labels.app as $app
    | select(($app // "" | startswith("exporter-")) and .metadata.name == ($app + "-pdb"))
    | select(.spec.selector.matchLabels.app == $app)
    | select(all($deployments[]; .metadata.name != $app))
    | .metadata.name'); then
    log_error "자동 수집기 PDB 정리 결과 해석 실패"
    touch "$ERROR_FLAG_FILE"
    return 1
  fi
  for name in ${names}; do
    log_info "대응 Deployment가 없는 자동 수집기 PDB 정리: ${name}"
    kubectl delete poddisruptionbudget "${name}" -n "${NAMESPACE}" --ignore-not-found=true \
      || { touch "$ERROR_FLAG_FILE"; return 1; }
  done
}

# =============================================================================
# DB-ROLE-SYNC-1: Service 라벨의 db-role(writer/reader) 동기화
# -----------------------------------------------------------------------------
# Aurora/RDS Multi-AZ DB Cluster 는 failover/switchover 로 멤버 인스턴스의
# writer/reader 역할이 바뀔 수 있다. Exporter(Deployment/Pod)는 재생성하지 않고
# Service 라벨만 갱신한다 — Service 의 selector 는 app/managed-by 만 사용하므로
# (템플릿 확인됨) 라벨 추가/변경이 트래픽 라우팅에 영향을 주지 않는다.
# Prometheus kubernetes_sd_configs(role: endpoints) 가 기본 30초 주기로 Service
# 라벨을 다시 읽어 db_role 메트릭 라벨에 반영한다(Pod 재시작 불필요).
# 호출 시점: 1시간 주기 discovery CronJob 이 역할을 재확인했을 때 + 신규 배포 직후.
# 대상: writer/reader 개념이 있는 Aurora, RDS Multi-AZ DB Cluster 멤버.
# Redis/ElastiCache 는 대상이 아님 — redis_exporter 가 매 스크레이프마다 노드에
# 직접 INFO 질의해 redis_instance_info{role=...} 로 실시간 자체 보고한다
# (discovery.sh 의 ElastiCache 디스커버리 주석 참조, 이 함수로 중복 처리하지 않는다).
# =============================================================================
sync_db_role_label() {
  local identifier="$1" role="$2"
  local acct="${3:-${CURRENT_ACCOUNT_ID:-}}" rgn="${4:-${CURRENT_REGION:-}}"
  [ -z "${role}" ] && return 0
  # AUDIT I13: 계정·리전까지 일치해야 같은 DB 로 본다 (다계정 동명 DB 오판 방지, exporter_exists 와 동일 패턴)
  local sel="managed-by=auto-discovery,db-instance=${identifier}"
  [ -n "${acct}" ] && sel="${sel},account-id=${acct}"
  [ -n "${rgn}" ] && sel="${sel},region=${rgn}"

  local svc_count
  svc_count=$(kubectl get svc -n "${NAMESPACE}" -l "${sel}" --no-headers 2>/dev/null | wc -l)
  if [ "${svc_count}" -eq 0 ]; then
    log_debug "  db-role 동기화 대상 Service 없음(아직 미배포?): ${identifier}"
    return 0
  fi

  local current
  current=$(kubectl get svc -n "${NAMESPACE}" -l "${sel}" \
    -o jsonpath='{.items[0].metadata.labels.db-role}' 2>/dev/null)
  [ "${current}" = "${role}" ] && return 0

  if kubectl label svc -n "${NAMESPACE}" -l "${sel}" "db-role=${role}" --overwrite >/dev/null 2>&1; then
    log_info "  db-role 라벨 동기화: ${identifier} → ${role}${current:+ (이전: ${current})}"
  else
    log_warn "  ⚠️ db-role 라벨 동기화 실패: ${identifier} (role=${role}) — Service 매칭 확인 필요(selector=${sel})"
  fi
}

# DB-ROLE-SYNC-2: RDS(비 Aurora) 인스턴스의 writer/reader 역할 판정.
#   읽기 복제본(ReadReplicaSourceDBInstanceIdentifier) → reader,
#   Multi-AZ DB Cluster 멤버(DBClusterIdentifier) → describe-db-clusters 의 IsClusterWriter 로 판정,
#   그 외 단일 인스턴스 → 빈값(역할 라벨 미설정, 기존 동작 유지). SQL Server 는 Multi-AZ DB Cluster 미지원이라 호출 안 함.
#   cluster 멤버일 때만 describe-db-clusters 1회 호출(replica/단일은 추가 API 없음).
rds_member_role() {
  local _id="$1" _inst="$2" _rgn="$3"
  local _rep=$(echo "${_inst}" | jq -r '.ReadReplicaSourceDBInstanceIdentifier // empty')
  if [ -n "${_rep}" ]; then echo "reader"; return 0; fi
  local _cl=$(echo "${_inst}" | jq -r '.DBClusterIdentifier // empty')
  if [ -n "${_cl}" ]; then
    local _w
    _w=$(aws rds describe-db-clusters --region "${_rgn}" --db-cluster-identifier "${_cl}" \
         --query "DBClusters[0].DBClusterMembers[?DBInstanceIdentifier=='${_id}'].IsClusterWriter | [0]" \
         --output text 2>/dev/null)
    if [ "${_w}" = "True" ] || [ "${_w}" = "true" ]; then echo "writer"; else echo "reader"; fi
    return 0
  fi
  echo ""
}

# =============================================================================
# CM-GATE-1: 중앙 ConfigMap 런타임 재검증
# -----------------------------------------------------------------------------
# deploy.sh 의 _auto_discovery_check_central_configmaps() 는 Auto-Discovery 최초
# 활성화(Stage B 설치) 시점에 딱 한 번만 중앙 수집기 ConfigMap 존재를 검증한다.
# discovery.sh(1시간 CronJob)는 그 이후 재검증을 하지 않으므로, 활성화 이후
#   - 새 계정/리전이 추가되어 그 계정/리전의 첫 대상이 발견되거나
#   - 운영 중 중앙 ConfigMap 이 삭제/손상되는 경우
# 에 대해 무방비로 deploy_exporter 를 시도한다. mysql/postgresql/sqlserver 템플릿은
# 중앙 ConfigMap 을 무조건 볼륨 마운트하므로, 없으면 Pod 가 ContainerCreating 에서
# 멈춘다. ElastiCache(redis)는 redis-custom-lua 미존재 시 기본 지표만 수집하는
# fail-open 이 이미 있어(§3.x) 영향이 더 작지만, 같은 기준으로 동일하게 재검증한다.
# DynamoDB 는 중앙 ConfigMap 의존이 없어 대상에서 제외한다.
#
# ⚠️ _auto_discovery_central_cms_for()(deploy.sh) / central_cms_for()
#   (custom-metrics/custom-metrics-propagate.sh, scripts/central-sync.sh)와
#   반드시 동일해야 한다(4곳 중 하나만 고치면 drift 발생 — 동시 수정 필수).
# =============================================================================
_discovery_central_cms_for() {
  local eng="$1"
  local list="${eng}-exporter-params ${eng}-exporter-env"
  list="${list} ${eng}-custom-queries-realtime ${eng}-custom-queries-standard ${eng}-custom-queries-deep"
  case "$eng" in
    postgresql) list="${list} postgresql-custom-queries-gold postgresql-custom-queries-silver postgresql-custom-queries-bronze postgresql-custom-queries-none";;
    sqlserver)  list="${list} mssql-collectors";;
    mysql)      list="${list} mysql-collectors";;
    redis)      list="${list} redis-custom-lua";;
    oracle)     list="${list} oracle-custom-metrics";;
  esac
  echo "$list"
}

# raw_eng: discover_* 가 넘기는 엔진 이름(aurora-mysql/aurora-postgresql/mysql/postgresql/sqlserver/redis).
#   mysql/postgresql 계열 중앙 CM 은 Aurora/RDS 공용이므로 aurora-* 는 정규화해서 재사용한다.
#   _discovery_central_cms_for 에 등록 안 된 엔진(예: dynamodb 호출 안 함)은 항상 통과.
# 반환: 0=전부 존재(배포 진행), 1=하나라도 누락(이 대상만 스킵, 다른 대상/엔진은 계속 진행).
central_configmaps_ready_for_engine() {
  local raw_eng="$1" eng="$1"
  case "${raw_eng}" in
    aurora-mysql)      eng="mysql";;
    aurora-postgresql) eng="postgresql";;
  esac
  local cm missing=""
  for cm in $(_discovery_central_cms_for "${eng}"); do
    if ! kubectl get configmap "${cm}" -n "${NAMESPACE}" >/dev/null 2>&1; then
      missing="${missing} ${cm}"
    fi
  done
  if [ -n "${missing}" ]; then
    log_warn "  🚫 중앙 수집기 ConfigMap 누락(${eng}) — 이 대상 배포를 건너뜁니다: ${missing}"
    log_warn "     조치: NAMESPACE=${NAMESPACE} bash scripts/central-sync.sh install (배포 저장소 루트에서 실행)"
    return 1
  fi
  return 0
}

# =============================================================================
# WIRE-DRIFT-1: 이미 존재하는 Exporter 의 수집 배선 누락 경고
# -----------------------------------------------------------------------------
# 이미 배포된 Exporter 는 재조정(reconcile)되지 않으므로, 템플릿에 나중에 추가된 배선
# (MySQL/SQL Server sql_exporter 사이드카, PG --extend.query-path, Redis --script)이
# 기존 대상에는 적용되지 않는다. 조용히 넘기면 해당 대상만 커스텀 지표가 비어 있게 되므로
# 무엇이 빠졌는지 경고한다. 읽기 전용 조회이며 배포를 변경하지 않는다(재생성은 운영자 판단).
# =============================================================================
warn_wiring_drift() {
  local sel="$1"
  local info
  info=$(kubectl get deployment -n "${NAMESPACE}" -l "${sel}" \
    -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{.metadata.labels.exporter-type}{"|"}{range .spec.template.spec.containers[*]}{.name}{" "}{range .args[*]}{@}{" "}{end}{end}{"\n"}{end}' 2>/dev/null) || return 0
  [ -z "${info}" ] && return 0
  echo "${info}" | while IFS='|' read -r _name _etype _spec; do
    [ -z "${_name}" ] && continue
    case "${_etype}" in
      mysql)
        case "${_spec}" in
          *sql-exporter*) ;;
          *) log_warn "기존 Exporter 배선 누락: ${_name} — sql_exporter 사이드카(9399) 없음 → mysql_rt_*/std_*/deep_* 미수집. 반영하려면 해당 Deployment 재생성이 필요합니다(자동 재조정 안 함)." ;;
        esac ;;
      postgresql)
        case "${_spec}" in
          *--extend.query-path=*) ;;
          *) log_warn "기존 Exporter 배선 누락: ${_name} — --extend.query-path 없음 → PG 커스텀 쿼리 지표 미수집. 반영하려면 해당 Deployment 재생성이 필요합니다(자동 재조정 안 함)." ;;
        esac ;;
      sqlserver)
        case "${_spec}" in
          *sql-exporter*) ;;
          *) log_warn "기존 Exporter 배선 누락: ${_name} — sql_exporter 사이드카(9399) 없음 → sqlserver_rt_*/std_*/deep_* 미수집. 반영하려면 해당 Deployment 재생성이 필요합니다(자동 재조정 안 함)." ;;
        esac ;;
      redis)
        case "${_spec}" in
          *--script=*) ;;
          *) log_warn "기존 Exporter 배선 누락: ${_name} — --script 없음 → redis_script_values 커스텀 지표 미수집. 반영하려면 해당 Deployment 재생성이 필요합니다(자동 재조정 안 함)." ;;
        esac ;;
    esac
  done
  return 0
}

# =============================================================================
# E2E4-M8: SQL Server 수집 DSN 에 붙일 database 접미사를 출력한다.
#   빈 값 → 빈 문자열(종전 DSN, 로그인 기본 DB). 식별자 문자(영문·숫자·_ . -, 첫 글자 영문·숫자·_,
#   128자 이내)만 허용해 DSN 쿼리 문자열 주입(& = ? # % / 공백 등)을 막는다. 형식이 틀리면 return 1.
#   installer/deploy.sh 의 databases.rds_sqlserver[].database 와 같은 규칙이다.
# =============================================================================
sqlserver_dsn_db() {
  local db="$1"
  if [ -z "${db}" ]; then
    return 0
  fi
  [[ "${db}" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || return 1
  printf '&database=%s' "${db}"
}

# =============================================================================
# DB 모니터링 제외 여부 확인
# 태그 'monitoring=disabled' 또는 설정 파일의 제외 목록에 포함된 경우 스킵
# =============================================================================
is_excluded() {
  local identifier="$1"
  local tags_json="$2"

  # 태그 기반 제외 확인: monitoring=disabled
  # R3: monitoring:grade 태그를 등급으로 사용 (deploy_exporter 가 읽음)
  DISCOVERY_GRADE=$(echo "${tags_json}" | jq -r '[.[]? | select(.Key=="monitoring:grade") | .Value][0] // empty' 2>/dev/null || true)
  # E2E4-M8: monitoring:sqlserver-database 태그 = SQL Server 수집 DSN 의 database(접속 문맥 DB).
  #   없으면 종전처럼 로그인 기본 DB(보통 master)에서 수집한다. deploy_exporter 가 형식을 검사한다.
  DISCOVERY_SQLSERVER_DB=$(echo "${tags_json}" | jq -r '[.[]? | select(.Key=="monitoring:sqlserver-database") | .Value][0] // empty' 2>/dev/null || true)
  if echo "${tags_json}" | jq -e '.[] | select(.Key=="monitoring" and .Value=="disabled")' > /dev/null 2>&1; then
    log_warn "제외됨 (태그: monitoring=disabled): ${identifier}"
    return 0
  fi
  # 계정별 제외 목록은 같은 이름의 다른 계정 DB에 영향을 주지 않는다.
  if printf '%s\n' "${ACCOUNT_EXCLUDED_IDENTIFIERS:-}" | grep -Fxq -- "${identifier}"; then
    log_info "제외됨 (현재 계정의 excluded_identifiers): ${identifier}"
    return 0
  fi

  # ConfigMap 제외 목록 확인
  if [ -f "/config/excluded_identifiers" ]; then
    if grep -Fxq -- "${identifier}" /config/excluded_identifiers 2>/dev/null; then
      log_warn "제외됨 (설정 파일 제외 목록): ${identifier}"
      return 0
    fi
  fi

  return 1
}

# =============================================================================
# Secrets Manager에서 모니터링 자격증명 가져오기
# 패턴: /db-monitoring/{identifier}/credentials
# =============================================================================
get_monitoring_credentials() {
  local identifier="$1"
  local region="$2"
  # [자동발견 선행조건2] Aurora member instance 로 조회 시 instance 전용 Secret 이 없을 수 있다.
  #   cluster_id 가 주어지면: instance Secret 을 '명확한 ResourceNotFound' 일 때만 cluster Secret 으로 fallback 한다.
  #   AccessDenied/KMS/JSON 파싱/필수 필드 누락은 fallback 하지 않고 '해당 대상 실패'로 처리한다(다른 Secret 우회 금지).
  local cluster_id="${3:-}"
  # [자동발견 선행조건2] 자격증명 유효성 검증은 '엔진별'로 다르다.
  #   RDBMS(mysql/postgresql/sqlserver)는 username+password 필수,
  #   Redis 는 username 불사용 + password 선택(AUTH 미설정 시 빈값/미존재 정상).
  local engine="${4:-}"

  # 단일 Secret 조회 헬퍼. 반환 규약:
  #   0  = 성공(SecretString 을 stdout 으로)
  #   10 = 명확한 ResourceNotFound(= fallback 가능 신호)
  #   1  = 그 외 실패(AccessDenied/KMS/파싱 등 — fallback 금지, 대상 실패)
  _fetch_one_secret() {
    local _id="$1" _secret_name _err _rc
    _secret_name=$(echo "${SECRET_NAME_PATTERN}" | sed "s/{identifier}/${_id}/g")
    _err=$(mktemp)
    local _val
    if _val=$(aws secretsmanager get-secret-value \
        --secret-id "${_secret_name}" --region "${region}" \
        --query 'SecretString' --output text 2>"${_err}"); then
      rm -f "${_err}"
      # 엔진별 유효성 검증 — 키 존재만으로는 부족하다(null/빈문자열/비문자열 거부).
      #   공통: JSON 파싱 가능해야 함.
      #   RDBMS(mysql/postgresql/sqlserver): username+password 모두 비어있지 않은 문자열.
      #   redis: username 불사용, password 는 있으면 문자열이어야 하나(길이 무관) null/미존재(AUTH 미설정)는 허용.
      if ! echo "${_val}" | jq -e '.' >/dev/null 2>&1; then
        log_error "자격증명 JSON 파싱 실패: ${_secret_name}"
        return 1
      fi
      case "${engine}" in
        redis)
          # [자동발견 선행조건2-③] Redis 는 인증 모드를 Secret 에 명시해 '무인증'과 '오작성'을 구분한다.
          #   auth_mode: "auth"   → 비어있지 않은 문자열 password 필수 (누락/빈값/null = 오작성으로 대상 실패)
          #   auth_mode: "noauth" → password 빈값/null/미존재 허용 (명시적으로 허용한 대상만)
          #   auth_mode 필드 없음 → 하위호환: password 가 있으면 문자열이기만 하면 허용(길이 무관) + 경고.
          #   auth_mode 가 있지만 잘못된 값/자료형(오타 'auht', 'AUTH', 빈문자열, 후행개행 'auth\n', null/숫자/객체 등) → 대상 실패.
          #   (DB 인증 자체를 우회하는 것이 아니라, 잘못된 Secret 을 배포 전에 걸러내기 위함)
          #   판정은 jq 안에서 '원래 JSON 값'을 정확히 비교하고, 입력 문자열은 출력하지 않는다.
          #   고정 판정 결과(AUTH/NOAUTH/ABSENT/INVALID)만 반환한다 — 이렇게 해야:
          #     (1) 입력값 "AUTH"/"ABSENT" 등이 내부 토큰과 충돌하지 않고(입력 문자열을 그대로 내보내지 않으므로),
          #     (2) jq == 비교는 정확 일치라 "auth\n"(후행 개행) 같은 값이 "auth" 로 통과하지 않는다
          #         ($() 가 jq -r 출력의 후행 개행을 제거하더라도, 판정은 이미 jq 안에서 끝났다).
          local _rmode
          _rmode=$(echo "${_val}" | jq -r '
                if type != "object" then "INVALID"
                elif (has("auth_mode") | not) then "ABSENT"
                elif .auth_mode == "auth" then "AUTH"
                elif .auth_mode == "noauth" then "NOAUTH"
                else "INVALID" end' 2>/dev/null)
          case "${_rmode}" in
            AUTH)
              if ! echo "${_val}" | jq -e '(.password | type=="string" and (length>0))' >/dev/null 2>&1; then
                log_error "Redis 자격증명 무효(auth_mode=auth 인데 password 가 비어있음): ${_secret_name}"
                return 1
              fi
              ;;
            NOAUTH)
              # 빈 password 허용. 다만 자료형이 비정상(숫자/객체)이면 거부.
              if ! echo "${_val}" | jq -e '(.password == null) or (.password | type=="string")' >/dev/null 2>&1; then
                log_error "Redis 자격증명 무효(auth_mode=noauth 인데 password 가 문자열이 아님): ${_secret_name}"
                return 1
              fi
              ;;
            ABSENT)
              # auth_mode 필드 없음 — 하위호환(기존 Redis Secret). 문자열이기만 하면 허용.
              if ! echo "${_val}" | jq -e '(.password == null) or (.password | type=="string")' >/dev/null 2>&1; then
                log_error "Redis 자격증명 무효(password 가 문자열이 아님): ${_secret_name}"
                return 1
              fi
              log_warn "  Redis Secret 에 auth_mode 미지정(${_secret_name}) — 'auth'|'noauth' 명시 권장(무인증/오작성 구분 불가)"
              ;;
            *)
              # INVALID 또는 jq 실행 실패 — 허용되지 않은 값/자료형(오타/대문자/빈값/후행개행/null/숫자/객체 등) → 대상 실패.
              log_error "Redis 자격증명 무효(auth_mode 가 'auth'|'noauth' 가 아니거나 판정 실패): ${_secret_name}"
              return 1
              ;;
          esac
          ;;
        mysql|aurora-mysql|postgresql|aurora-postgresql|sqlserver)
          if ! echo "${_val}" | jq -e '(.username | type=="string" and (length>0)) and (.password | type=="string" and (length>0))' >/dev/null 2>&1; then
            log_error "자격증명 필드 무효(username/password 가 비어있거나 문자열이 아님): ${_secret_name}"
            return 1
          fi
          ;;
        *)
          if ! echo "${_val}" | jq -e '(.username | type=="string" and (length>0)) and (.password | type=="string" and (length>0))' >/dev/null 2>&1; then
            log_error "자격증명 필드 무효(engine=${engine:-unknown}, username/password 확인): ${_secret_name}"
            return 1
          fi
          ;;
      esac
      printf '%s' "${_val}"
      return 0
    else
      # [자동발견 선행조건2-④] aws CLI 실패 종료코드를 '실패 분기 안에서 즉시' 저장한다.
      #   (이전엔 성공분기 if...fi 뒤에서 _rc=$? 를 읽어 마지막 fi 의 종료코드(=0)로 덮일 수 있었음 → 원인 진단 불가)
      _rc=$?
    fi
    if grep -qi "ResourceNotFoundException\|Secrets Manager can.t find" "${_err}"; then
      rm -f "${_err}"; return 10   # 없음 → fallback 가능
    fi
    log_error "자격증명 조회 실패(AccessDenied/KMS/네트워크 등, rc=${_rc}): ${_secret_name}"
    cat "${_err}" >&2; rm -f "${_err}"
    return 1   # fallback 금지, 대상 실패
  }

  # 1차: instance(또는 단독) 식별자로 조회
  local out rc
  out=$(_fetch_one_secret "${identifier}"); rc=$?
  if [ "${rc}" -eq 0 ]; then printf '%s' "${out}"; return 0; fi
  if [ "${rc}" -eq 1 ]; then return 1; fi   # 명확한 실패 → fallback 하지 않음
  # rc==10 (ResourceNotFound): cluster_id 가 있으면 cluster Secret 으로 fallback
  if [ -n "${cluster_id}" ] && [ "${cluster_id}" != "${identifier}" ]; then
    log_info "  instance Secret 없음 → cluster Secret fallback 시도: ${cluster_id}"
    out=$(_fetch_one_secret "${cluster_id}"); rc=$?
    if [ "${rc}" -eq 0 ]; then printf '%s' "${out}"; return 0; fi
    if [ "${rc}" -eq 1 ]; then return 1; fi
  fi
  # 비밀이 없는 DB 는 "아직 모니터링할 준비를 하지 않은 DB" 다 (계정에 원래 있던 DB, 방금 만든 DB). 오류가 아니다.
  log_warn "자격증명 Secret 없음(instance=${identifier}${cluster_id:+, cluster=${cluster_id}}) — 이 DB 는 건너뜁니다. 비밀($(echo "${SECRET_NAME_PATTERN}" | sed "s/{identifier}/${cluster_id:-${identifier}}/g"))을 만들면 다음 실행에서 수집을 시작합니다"
  return 10
}

# =============================================================================
# K8s Secret 생성
# Exporter가 사용할 데이터베이스 접속 정보 Secret을 생성합니다.
# =============================================================================
create_k8s_secret() {
  local exporter_name="$1"
  local engine="$2"
  local credentials_json="$3"
  local account_id="$4"
  local region="$5"
  local identifier="$6"

  log_info "K8s Secret 생성: ${exporter_name}-secret"

  # 엔진 유형별 Secret 데이터 구성
  case "${engine}" in
    mysql|aurora-mysql)
      local username=$(echo "${credentials_json}" | jq -r '.username')
      local password=$(echo "${credentials_json}" | jq -r '.password')
      local endpoint=$(echo "${credentials_json}" | jq -r '.endpoint // empty')
      local port=$(echo "${credentials_json}" | jq -r '.port // "3306"')
      # NEW-BUG-3: v0.15+ 는 .my.cnf 로 연결 (DATA_SOURCE_NAME 미지원)
      # MYSQL-WIRE-1: sql_exporter 사이드카는 .my.cnf 를 읽지 않고 DSN 이 필요하므로
      #   같은 Secret 에 USERNAME/PASSWORD 키를 함께 넣는다(SQL Server 분기와 동일 형태).
      #   mysqld_exporter 는 .my.cnf 키만 마운트하므로 기존 동작은 바뀌지 않는다.

      kubectl create secret generic "${exporter_name}-secret" \
        -n "${NAMESPACE}" \
        --from-literal=USERNAME="${username}" \
        --from-literal=PASSWORD="${password}" \
        --from-literal=.my.cnf="[client]
user=${username}
password=${password}
host=${endpoint}
port=${port}" \
        --dry-run=client -o yaml | \
        kubectl label --local -f - \
          managed-by=auto-discovery \
          db-engine="${engine}" \
          db-instance="${identifier}" \
          account-id="${account_id}" \
          region="${region}" \
          --dry-run=client -o yaml | \
        kubectl apply -f -
      ;;

    postgresql|aurora-postgresql)
      local username=$(echo "${credentials_json}" | jq -r '.username')
      local password=$(echo "${credentials_json}" | jq -r '.password')
      local endpoint=$(echo "${credentials_json}" | jq -r '.endpoint // empty')
      local port=$(echo "${credentials_json}" | jq -r '.port // "5432"')
      local uri="${endpoint}:${port}/postgres?sslmode=require"

      kubectl create secret generic "${exporter_name}-secret" \
        -n "${NAMESPACE}" \
        --from-literal=DATA_SOURCE_URI="${uri}" \
        --from-literal=DATA_SOURCE_USER="${username}" \
        --from-literal=DATA_SOURCE_PASS="${password}" \
        --dry-run=client -o yaml | \
        kubectl label --local -f - \
          managed-by=auto-discovery \
          db-engine="${engine}" \
          db-instance="${identifier}" \
          account-id="${account_id}" \
          region="${region}" \
          --dry-run=client -o yaml | \
        kubectl apply -f -
      ;;

    sqlserver)
      local username=$(echo "${credentials_json}" | jq -r '.username')
      local password=$(echo "${credentials_json}" | jq -r '.password')
      local endpoint=$(echo "${credentials_json}" | jq -r '.endpoint // empty')
      local port=$(echo "${credentials_json}" | jq -r '.port // "1433"')

      kubectl create secret generic "${exporter_name}-secret" \
        -n "${NAMESPACE}" \
        --from-literal=SERVER="${endpoint}" \
        --from-literal=PORT="${port}" \
        --from-literal=USERNAME="${username}" \
        --from-literal=PASSWORD="${password}" \
        --dry-run=client -o yaml | \
        kubectl label --local -f - \
          managed-by=auto-discovery \
          db-engine="${engine}" \
          db-instance="${identifier}" \
          account-id="${account_id}" \
          region="${region}" \
          --dry-run=client -o yaml | \
        kubectl apply -f -
      ;;

    redis)
      local endpoint=$(echo "${credentials_json}" | jq -r '.endpoint // empty')
      local port=$(echo "${credentials_json}" | jq -r '.port // "6379"')
      # [Redis 자료형 검증] 이 함수는 get_monitoring_credentials(auth_mode 계약) 통과 뒤에만 호출되므로
      #   password '모드별 필수 여부'(auth=필수 / noauth=빈값 허용)는 이미 거기서 검증됐다.
      #   여기서는 중복/과도 검증을 피하고 '자료형'만 방어적으로 본다:
      #     password: null/미존재/문자열(빈 문자열 포함) 허용, 숫자/객체/배열만 거부 → noauth 빈 password 를 깨지 않음.
      #     username: null/미존재/문자열 허용, 숫자/객체 거부(RBAC 필수 여부는 WS 경로가 판정; PROD 는 자료형만).
      if ! echo "${credentials_json}" | jq -e '(has("password")|not) or (.password==null) or (.password|type=="string")' >/dev/null 2>&1; then
        log_error "Redis 자격증명 무효(password 가 문자열이 아님): ${identifier}"
        return 1
      fi
      if ! echo "${credentials_json}" | jq -e '(has("username")|not) or (.username==null) or (.username|type=="string")' >/dev/null 2>&1; then
        log_error "Redis 자격증명 무효(username 이 문자열이 아님): ${identifier}"
        return 1
      fi
      local password=$(echo "${credentials_json}" | jq -r '.password // empty')
      local redis_user=$(echo "${credentials_json}" | jq -r '.username // empty')
      # [Redis TLS-5a] jq // 는 boolean false 도 기본값으로 덮으므로 사용 금지.
      #   true/false 는 보존하고 null/누락/비boolean 만 "unknown" 으로 표기(기본은 TLS 유지).
      local tls_enabled=$(echo "${credentials_json}" | jq -r 'if .tls_enabled==true then "true" elif .tls_enabled==false then "false" else "unknown" end')

      # TLS 여부에 따라 프로토콜 결정: 명시적 false 만 비TLS, true/unknown 은 TLS(rediss) 유지(ElastiCache 기본 권장).
      local protocol="rediss"
      if [ "${tls_enabled}" = "false" ]; then
        protocol="redis"
      fi
      local redis_addr="${protocol}://${endpoint}:${port}"
      # [D4] 주소는 Secret 이 아니라 노드별 Deployment env 로 분리한다(RG 공유 Secret 전환 대비).
      #   REDIS_NODE_ADDR 을 export 해 envsubst(템플릿 REDIS_ADDR value)로 전달 → Secret 에는 인증정보만 남긴다.
      export REDIS_NODE_ADDR="${redis_addr}"

      # [D4-RG] 인증 Secret 은 RG(Replication Group) 단위로 공유한다 — 같은 RG 의 모든 노드 exporter 가
      #   하나의 인증 Secret 을 참조(노드마다 복제 생성하지 않음). 이름은 RG+account+region 해시로 결정적 생성.
      #   REDIS_CACHE_CLUSTER(=RG)가 없으면(이론상) identifier 로 폴백. envsubst 로 템플릿 secretKeyRef.name 에 전달.
      local _rg_for_secret="${REDIS_CACHE_CLUSTER:-${identifier}}"
      local _rg_hash
      _rg_hash=$(printf '%s' "${account_id}/${region}/redis/${_rg_for_secret}" | sha1sum | cut -c1-12)
      local redis_secret_name="redis-cred-${_rg_hash}"
      export REDIS_SECRET_NAME="${redis_secret_name}"

      # [Redis AUTH/ACL] REDIS_PASSWORD(AUTH 토큰) + REDIS_USER(ElastiCache RBAC/ACL 사용자, 있을 때만) 주입.
      #   username 이 비어있으면 REDIS_USER 키는 빈 값으로 들어가며 exporter 는 기본(AUTH 토큰만) 동작.
      #   Secret 이름=RG 단위(redis_secret_name). 같은 RG 의 여러 노드가 호출해도 apply 멱등(동일 내용 재적용).
      kubectl create secret generic "${redis_secret_name}" \
        -n "${NAMESPACE}" \
        --from-literal=REDIS_PASSWORD="${password}" \
        --from-literal=REDIS_USER="${redis_user}" \
        --dry-run=client -o yaml | \
        kubectl label --local -f - \
          managed-by=auto-discovery \
          db-engine="${engine}" \
          db-instance="${_rg_for_secret}" \
          cache-cluster="${REDIS_CACHE_CLUSTER:-}" \
          secret-scope=rg-shared \
          account-id="${account_id}" \
          region="${region}" \
          --dry-run=client -o yaml | \
        kubectl apply -f -
      ;;

    dynamodb)
      # DynamoDB는 CloudWatch API 기반이므로 DB 접속 자격증명 불필요
      # IRSA를 통해 CloudWatch 읽기 권한만 필요
      log_debug "DynamoDB는 별도 Secret 불필요 (CloudWatch API 사용)"
      return 0
      ;;
  esac

  if [ $? -ne 0 ]; then
    log_error "K8s Secret 생성 실패: ${exporter_name}-secret"
    return 1
  fi

  return 0
}

# =============================================================================
# Exporter 배포 함수
# 엔진 유형에 따라 적절한 템플릿을 선택하고 배포합니다.
# =============================================================================
# =============================================================================
# A7: Aurora 클러스터 멤버 인스턴스(writer+reader) 레벨 디스커버리
# 클러스터 엔드포인트 하나가 아니라, 클러스터에 속한 각 인스턴스별로 Exporter를
# 배포한다. Multi-AZ 전환(인스턴스 추가)·Read Replica 추가 시 신규 인스턴스가
# 자동 감지된다. exporter_exists 는 인스턴스 식별자 기준이므로, 이미 있는 인스턴스는
# 스킵되고 새로 추가된 reader 만 배포된다.
#
# 인자: cluster_id engine region account_id tags_json
# =============================================================================
discover_cluster_instances() {
  local cluster_id="$1" engine="$2" region="$3" account_id="$4" tags="$5"

  # 클러스터 멤버 인스턴스 ID 목록 + 역할(writer/reader) — IsClusterWriter 는 AWS 제어평면
  # ground truth 값으로, DB 엔진 로그/플래그와 독립적이다(failover/switchover 즉시 반영).
  # DB-ROLE-SYNC-1: 추가 API 호출 없이 같은 쿼리로 식별자와 역할을 함께 가져온다.
  local members
  members=$(aws rds describe-db-clusters \
    --region "${region}" \
    --db-cluster-identifier "${cluster_id}" \
    --query 'DBClusters[0].DBClusterMembers[].{DBInstanceIdentifier:DBInstanceIdentifier,IsClusterWriter:IsClusterWriter}' \
    --output json 2>/dev/null)

  if [ -z "${members}" ] || [ "${members}" = "null" ] || [ "${members}" = "[]" ]; then
    log_debug "  클러스터 멤버 인스턴스 없음: ${cluster_id} (클러스터 엔드포인트로 폴백)"
    return 1
  fi

  local member_count
  member_count=$(echo "${members}" | jq 'length')
  log_info "  클러스터 ${cluster_id} 멤버 인스턴스: ${member_count}개 (writer+reader 개별 배포)"

  echo "${members}" | jq -c '.[]' | while read -r _member; do
    local inst_id=$(echo "${_member}" | jq -r '.DBInstanceIdentifier // empty')
    [ -z "${inst_id}" ] && continue
    local is_writer=$(echo "${_member}" | jq -r '.IsClusterWriter // false')
    local role="reader"
    [ "${is_writer}" = "true" ] && role="writer"

    # 인스턴스 상세 (엔드포인트/포트/역할)
    local inst
    inst=$(aws rds describe-db-instances \
      --region "${region}" \
      --db-instance-identifier "${inst_id}" \
      --query 'DBInstances[0]' --output json 2>/dev/null)
    [ -z "${inst}" ] || [ "${inst}" = "null" ] && continue

    local inst_status=$(echo "${inst}" | jq -r '.DBInstanceStatus')
    [ "${inst_status}" != "available" ] && { log_debug "  인스턴스 ${inst_id} 상태=${inst_status}, 스킵"; continue; }

    local inst_endpoint=$(echo "${inst}" | jq -r '.Endpoint.Address // empty')
    local inst_port=$(echo "${inst}" | jq -r '.Endpoint.Port // empty')
    [ -z "${inst_endpoint}" ] && { log_warn "  인스턴스 ${inst_id} 엔드포인트 없음, 스킵"; continue; }

    ((DISCOVERED_COUNT++)) || true

    # 제외 태그 확인 (클러스터 태그 상속)
    if is_excluded "${inst_id}" "${tags}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 기본 설치가 이 클러스터의 writer 엔드포인트를 이미 수집 중이면 writer 멤버는 건너뛴다(중복 수집 방지).
    # reader 멤버는 기본 설치가 보지 않으므로 계속 배포한다.
    if [ "${role}" = "writer" ] && static_collector_exists "${cluster_id}" "${account_id:-}" "${region:-}"; then
      log_info "  기본 설치가 클러스터 ${cluster_id} 의 writer 를 이미 수집 중 — ${inst_id} (writer) 건너뜀"
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # DB-ROLE-SYNC-1: 이미 배포된 인스턴스는 재생성하지 않되(Exporter/Pod 불변),
    #   역할(writer/reader)이 바뀌었는지는 매 CronJob 주기(1시간)마다 재확인해
    #   Service 라벨만 동기화한다. Prometheus 가 다음 SD refresh(기본 30초)에서 반영.
    if exporter_exists "${inst_id}" "${account_id:-}" "${region:-}" \
        && collector_credentials_current "${inst_id}" "${engine}" "${region}" "${cluster_id}" "${account_id:-}"; then
      sync_db_role_label "${inst_id}" "${role}" "${account_id:-}" "${region:-}"
      log_debug "  Exporter 이미 존재: ${engine}/${inst_id} (role=${role})"
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # CM-GATE-1: 중앙 ConfigMap 런타임 재검증 — 누락 시 이 대상만 건너뛴다(다른 대상/엔진은 계속).
    if ! central_configmaps_ready_for_engine "${engine}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    log_info "  신규 인스턴스 Exporter 배포: ${engine}/${inst_id} (cluster=${cluster_id}, role=${role})"
    # [자동발견 선행조건2] Aurora member 는 instance Secret 없을 때 cluster Secret fallback 위해 cluster_id 전달
    if deploy_exporter "${inst_id}" "${engine}" "${inst_endpoint}" "${inst_port}" "${account_id}" "${region}" "${cluster_id}"; then
      sync_db_role_label "${inst_id}" "${role}" "${account_id:-}" "${region:-}"
    else
      note_deploy_result $? "${inst_id}"
    fi
  done
  return 0
}

deploy_exporter() {
  local identifier="$1"
  local engine="$2"
  local endpoint="$3"
  local port="$4"
  local account_id="$5"
  local region="$6"
  # [자동발견 선행조건2] Aurora member instance 배포 시 Secret fallback 용 cluster 식별자(선택).
  #   지표 식별자(identifier)는 인스턴스 그대로 두고, Secret 조회에만 cluster_id 를 보조로 쓴다.
  local cluster_id="${7:-}"

  log_info "===== Exporter 배포 시작: ${engine}/${identifier} ====="

  # (C-1 수정) 인스턴스별 전용 Secret 생성 블록 제거 —
  #   create_k8s_secret()가 ${exporter_name}-secret 을 생성/참조하며,
  #   템플릿도 그 Secret만 마운트한다. 기존 DYNAMIC_SECRET(orphan) 누적 방지.


  # Exporter 이름 생성 (K8s 네이밍 규칙 준수: 소문자, 하이픈만 허용)
  local exporter_name
  # AUDIT I13: account+region+engine+identifier 해시 접미사로 다계정·긴 이름 충돌 방지 (총 63자 이하)
  local _key_hash
  _key_hash=$(printf '%s' "${account_id}/${region}/${engine}/${identifier}" | sha1sum | cut -c1-8)
  exporter_name="exporter-$(echo "${identifier}" | tr '[:upper:]_.' '[:lower:]--' | cut -c1-40)-${_key_hash}"

  # 엔진 유형별 템플릿 선택
  local template_file
  case "${engine}" in
    mysql|aurora-mysql)
      template_file="${TEMPLATES_DIR}/mysql-exporter-template.yaml"
      ;;
    postgresql|aurora-postgresql)
      template_file="${TEMPLATES_DIR}/postgresql-exporter-template.yaml"
      ;;
    sqlserver)
      template_file="${TEMPLATES_DIR}/sqlserver-exporter-template.yaml"
      ;;
    redis)
      template_file="${TEMPLATES_DIR}/redis-exporter-template.yaml"
      ;;
    dynamodb)
      # NEW-C-3: DynamoDB 개별 Exporter 배포 금지 (YACE가 일괄 수집).
      #   discover_dynamodb는 이 경로를 호출하지 않지만, 다른 경로에서 호출될 경우
      #   동작 불가한 템플릿 배포를 막기 위한 안전망.
      log_warn "DynamoDB는 개별 Exporter를 배포하지 않습니다(YACE 일괄 수집). 스킵: ${identifier:-unknown}"
      return 0
      # (참고용) template_file="${TEMPLATES_DIR}/dynamodb-receiver-template.yaml"
      ;;
    *)
      log_error "지원하지 않는 엔진 유형: ${engine}"
      ERROR_COUNT=$((ERROR_COUNT + 1))
      touch "$ERROR_FLAG_FILE" 2>/dev/null || true
      return 1
      ;;
  esac

  # 템플릿 파일 존재 확인
  if [ ! -f "${template_file}" ]; then
    log_error "템플릿 파일 없음: ${template_file}"
    ERROR_COUNT=$((ERROR_COUNT + 1))
    touch "$ERROR_FLAG_FILE" 2>/dev/null || true
    return 1
  fi

  # E2E4-M8: SQL Server DSN 의 database(태그 monitoring:sqlserver-database). Secret 을 만들기 전에 검사해
  #   형식이 틀리면 아무것도 만들지 않고 이 인스턴스만 건너뛴다. 비어 있으면 종전 DSN 과 같다.
  #   태그를 나중에 붙이거나 바꾸면 기존 Exporter 는 자동 재조정하지 않는다(Deployment 재생성 시 반영).
  export SQLEXP_DSN_DB=""
  if [ "${engine}" = "sqlserver" ]; then
    if ! SQLEXP_DSN_DB=$(sqlserver_dsn_db "${DISCOVERY_SQLSERVER_DB:-}"); then
      log_error "monitoring:sqlserver-database 태그 값 형식 오류(영문·숫자·_ . - 만, 첫 글자는 영문·숫자·_, 128자 이내): ${identifier} — 배포 스킵"
      ERROR_COUNT=$((ERROR_COUNT + 1))
      touch "$ERROR_FLAG_FILE" 2>/dev/null || true
      return 1
    fi
  fi

  # Secrets Manager에서 모니터링 자격증명 가져오기
  local credentials_json=""
  if [ "${engine}" != "dynamodb" ]; then
    local _cred_rc=0
    credentials_json=$(get_monitoring_credentials "${identifier}" "${region}" "${cluster_id}" "${engine}") || _cred_rc=$?
    if [ "${_cred_rc}" -eq 10 ]; then
      # 비밀이 없다: 이 DB 만 건너뛴다. 실행을 실패로 만들지 않는다 — 계정에 비밀 없는 DB 가 하나라도 있으면 자동 발견을
      #   아예 켤 수 없었다 (2026-12-04 실환경: 다른 팀 DB 16개 때문에 설정 적용 실패, CronJob 은 멈춘 채로 남음).
      printf '%s\t%s\t%s\t%s\n' "${engine}" "${identifier}" "${account_id:-}" "${region:-}" >> "$WAITING_FILE" 2>/dev/null || true
      return 3
    fi
    if [ "${_cred_rc}" -ne 0 ]; then
      log_error "자격증명 조회 실패로 배포 중단: ${identifier}"
      ERROR_COUNT=$((ERROR_COUNT + 1))
      touch "$ERROR_FLAG_FILE" 2>/dev/null || true
      return 1
    fi

    # endpoint/port 정보를 credentials에 병합
    #   [Redis TLS-5b] 발견단계(describe-replication-groups)가 TLS 의 '권위 소스'다.
    #   redis 대상이면 Secret 의 기존 tls_enabled 를 신뢰하지 않고 발견값으로 재정의한다:
    #     - 발견값 true/false → tls_enabled 를 그 값으로 설정(덮어씀)
    #     - 발견값 unknown    → 기존 tls_enabled 를 '제거'(del) → create_k8s_secret 에서 unknown=rediss(기본 TLS)
    #       (이전엔 unknown 시 병합만 건너뛰어, Secret 에 남아있던 tls_enabled:false 가 redis:// 를 유발했음)
    #   비-redis 는 tls_enabled 를 건드리지 않는다.
    local _tls_merge=""
    if [ "${engine}" = "redis" ] && [ -n "${REDIS_TLS_ENABLED:-}" ]; then
      case "${REDIS_TLS_ENABLED}" in
        true|false) _tls_merge="${REDIS_TLS_ENABLED}" ;;
      esac
    fi
    if [ "${engine}" = "redis" ]; then
      if [ -n "${_tls_merge}" ]; then
        credentials_json=$(echo "${credentials_json}" | jq \
          --arg endpoint "${endpoint}" \
          --arg port "${port}" \
          --argjson tls_enabled "${_tls_merge}" \
          '. + {endpoint: $endpoint, port: $port, tls_enabled: $tls_enabled}')
      else
        # 발견값 unknown — Secret 의 기존 tls_enabled 를 제거(권위 소스가 모르면 기본 TLS 로 간다)
        credentials_json=$(echo "${credentials_json}" | jq \
          --arg endpoint "${endpoint}" \
          --arg port "${port}" \
          '. + {endpoint: $endpoint, port: $port} | del(.tls_enabled)')
      fi
    else
      credentials_json=$(echo "${credentials_json}" | jq \
        --arg endpoint "${endpoint}" \
        --arg port "${port}" \
        '. + {endpoint: $endpoint, port: $port}')
    fi

    # K8s Secret 생성 — ⑦ set -e 하에서 'cmd; if [ $? ]' 는 cmd 실패 시 if 전에 종료되므로 if ! 로 포착.
    if ! create_k8s_secret "${exporter_name}" "${engine}" "${credentials_json}" "${account_id}" "${region}" "${identifier}"; then
      ERROR_COUNT=$((ERROR_COUNT + 1))
      touch "$ERROR_FLAG_FILE" 2>/dev/null || true
      return 1
    fi
  fi

  # 템플릿 변수 치환 및 배포
  export EXPORTER_NAME="${exporter_name}"
  export NAMESPACE="${NAMESPACE}"
  export REPLICAS="${DEFAULT_REPLICAS}"
  export DB_ENDPOINT="${endpoint}"
  export DB_PORT="${port}"
  export DB_IDENTIFIER="${identifier}"
  export DB_ENGINE="${engine}"
  export ACCOUNT_ID="${account_id}"
  export REGION="${region}"
  export AWS_REGION="${region}"
  export DISCOVERY_MANAGED="true"

  # R3/GRADE-SPLIT: 등급 → 실제 exporter 입력(collectors 목록 / PG ConfigMap) 선택
  #   우선순위: DB 태그 monitoring:grade → DEFAULT_GRADE(기본 gold)
  local _g="${DISCOVERY_GRADE:-${DEFAULT_GRADE:-gold}}"
  case "${_g}" in gold|silver|bronze|none) ;; *) log_warn "알 수 없는 등급 '${_g}' → gold"; _g=gold;; esac
  export MONITORING_GRADE="${_g}"
  case "${_g}" in
    gold)   export SQLEXP_COLLECTORS="sqlserver_realtime, sqlserver_standard, sqlserver_deep";;
    silver) export SQLEXP_COLLECTORS="sqlserver_realtime, sqlserver_standard";;
    *)      export SQLEXP_COLLECTORS="sqlserver_realtime";;   # bronze/none (sql_exporter 는 collector 1개 이상 필요)
  esac
  # MYSQL-WIRE-1: MySQL sql_exporter 사이드카의 tier 목록. collector 이름은
  #   custom-metrics/mysql/sql-exporter/*.yaml 의 collector_name(mysql_realtime 등)과 같아야 한다.
  case "${_g}" in
    gold)   export MYSQL_SQLEXP_COLLECTORS="mysql_realtime, mysql_standard, mysql_deep";;
    silver) export MYSQL_SQLEXP_COLLECTORS="mysql_realtime, mysql_standard";;
    *)      export MYSQL_SQLEXP_COLLECTORS="mysql_realtime";;   # bronze/none (sql_exporter 는 collector 1개 이상 필요)
  esac
  export PG_QUERIES_CM="postgresql-custom-queries-${_g}"

  # PG-WALRCV-1: postgres_exporter v0.16 의 stat_wal_receiver 는 defaultDisabled 컬렉터이므로
  #   플래그 없이는 수집되지 않는다. 커스텀 쿼리로 중복 구현하지 않고 내장 컬렉터를 명시 활성화한다.
  #   기본 OFF — pg_stat_wal_receiver 는 streaming standby 에서만 행이 생기고, Aurora PostgreSQL
  #   Reader 는 공유 스토리지 기반이라 이 뷰가 비어 있어 자동 탐색 대상 전체에 일괄 ON 하지 않는다.
  #   ⚠️ v0.16 컬렉터는 slot_name 이 NULL 인 행을 버리므로 primary_slot_name 미설정 standby 는
  #      ON 으로 둬도 지표가 나오지 않는다(내장 컬렉터의 제약).
  #   값은 아래 두 리터럴로만 고정 → 환경변수 내용이 매니페스트에 그대로 치환될 수 없다.
  #   기본값은 항상 명시 OFF 리터럴을 export 한다(PG 템플릿이 빈 인자로 렌더되는 것 방지).
  export PG_WAL_RECEIVER_FLAG="--no-collector.stat_wal_receiver"
  #   값 검증은 PostgreSQL 엔진에서만 수행한다 — PG 전용 환경변수의 오타 때문에
  #   MySQL/SQLServer/Redis 대상 배포까지 실패시키지 않는다.
  case "${engine}" in
    postgresql|aurora-postgresql)
      case "${PG_ENABLE_WAL_RECEIVER:-false}" in
        true)  export PG_WAL_RECEIVER_FLAG="--collector.stat_wal_receiver" ;;
        false) ;;   # 위의 기본값(명시 OFF) 유지
        *)
          log_error "PG_ENABLE_WAL_RECEIVER 는 true 또는 false 만 허용합니다 (현재: '${PG_ENABLE_WAL_RECEIVER}')"
          ERROR_COUNT=$((ERROR_COUNT + 1))
          touch "$ERROR_FLAG_FILE" 2>/dev/null || true
          return 1
          ;;
      esac
      ;;
  esac

  # MYSQL-EPLUS-1: mysqld_exporter v0.16.0 소스 확인 결과 perf_schema.eventsstatements /
  #   perf_schema.tablelocks 는 둘 다 기본 비활성이므로 플래그 없이는 수집되지 않는다.
  #   공통 환경변수 MYSQL_ENABLE_EVENTS_STATEMENTS / MYSQL_ENABLE_TABLE_LOCKS (기본 false).
  #   기본값은 항상 명시 OFF 리터럴을 export 한다(템플릿이 빈 인자로 렌더되는 것 방지).
  #   값은 고정 리터럴 조합만 가능하므로 환경변수 내용이 매니페스트에 그대로 치환될 수 없다.
  #   ⚠️ eventsstatements 는 digest 수가 많은 서버에서 부하가 되므로 켤 때 범위를 좁힌다
  #      (v0.16.0 기본 limit=250/timelimit=86400/digest_text_limit=120).
  #      digest_text_limit=0 → digest_text 라벨이 빈 값 = SQL 원문이 라벨로 나가지 않는다.
  #   ⚠️ SUM_CPU_TIME/SUM_ERRORS/SUM_WARNINGS/SUM_LOCK_TIME 은 이 컬렉터가 네이티브로 내보낸다
  #      → Custom 중복 구현 금지. 반대로 기존 Custom digest 와 공통 필드가 일부 중복된다(켤 때 감수).
  MYSQL_ES_ARGS='            - "--no-collect.perf_schema.eventsstatements"'
  export MYSQL_TABLE_LOCKS_ARG="--no-collect.perf_schema.tablelocks"
  case "${engine}" in
    mysql|aurora-mysql)
      case "${MYSQL_ENABLE_EVENTS_STATEMENTS:-false}" in
        true)
          log_warn "MYSQL_ENABLE_EVENTS_STATEMENTS=true — 내장 digest 컬렉터를 켭니다. 기존 MySQL Custom digest 지표와 공통 필드가 일부 중복됩니다(의도된 선택)."
          MYSQL_ES_ARGS='            - "--collect.perf_schema.eventsstatements"
            - "--collect.perf_schema.eventsstatements.limit=20"
            - "--collect.perf_schema.eventsstatements.timelimit=3600"
            - "--collect.perf_schema.eventsstatements.digest_text_limit=0"'
          ;;
        false) ;;   # 위의 기본값(명시 OFF) 유지
        *)
          log_error "MYSQL_ENABLE_EVENTS_STATEMENTS 는 true 또는 false 만 허용합니다 (현재: '${MYSQL_ENABLE_EVENTS_STATEMENTS}')"
          ERROR_COUNT=$((ERROR_COUNT + 1))
          touch "$ERROR_FLAG_FILE" 2>/dev/null || true
          return 1
          ;;
      esac
      case "${MYSQL_ENABLE_TABLE_LOCKS:-false}" in
        true)  export MYSQL_TABLE_LOCKS_ARG="--collect.perf_schema.tablelocks" ;;
        false) ;;
        *)
          log_error "MYSQL_ENABLE_TABLE_LOCKS 는 true 또는 false 만 허용합니다 (현재: '${MYSQL_ENABLE_TABLE_LOCKS}')"
          ERROR_COUNT=$((ERROR_COUNT + 1))
          touch "$ERROR_FLAG_FILE" 2>/dev/null || true
          return 1
          ;;
      esac
      ;;
  esac
  export MYSQL_ES_ARGS

  # REDIS-LUA-WIRE-1: 메인 배포(deploy.sh)는 redis_exporter 에 --script 로
  #   redis-custom-metrics.lua 를 연결해 redis_script_values{key=...} 커스텀 지표를 수집한다.
  #   자동 탐색 경로에는 이 배선이 없어 같은 Redis/Valkey 대상에서 커스텀 지표가 비었다.
  #   ⚠️ --script 는 파일이 없으면 exporter 가 기동하지 못하므로, 중앙본 ConfigMap
  #      redis-custom-lua(= deploy.sh / central-sync.sh 가 게시)가 실제로 있을 때만 연결한다.
  #      없으면 기존 동작(기본 지표만 수집) 그대로 두고 경고만 남긴다(fail-open).
  export REDIS_SCRIPT_ARGS=""
  export REDIS_SCRIPT_VOLMOUNT=""
  export REDIS_SCRIPT_VOLUME=""
  if [ "${engine}" = "redis" ]; then
    if kubectl get configmap redis-custom-lua -n "${NAMESPACE}" >/dev/null 2>&1; then
      REDIS_SCRIPT_ARGS='          args:
            - "--script=/etc/redis-exporter/redis-custom-metrics.lua"'
      REDIS_SCRIPT_VOLMOUNT='          volumeMounts:
            - name: redis-custom-lua
              mountPath: /etc/redis-exporter
              readOnly: true'
      REDIS_SCRIPT_VOLUME='      volumes:
        - name: redis-custom-lua
          configMap:
            name: redis-custom-lua'
      export REDIS_SCRIPT_ARGS REDIS_SCRIPT_VOLMOUNT REDIS_SCRIPT_VOLUME
    else
      log_warn "ConfigMap redis-custom-lua 없음 — 자동 탐색 Redis 는 Lua 커스텀 지표(redis_script_values) 없이 배포됩니다"
    fi
  fi

  # DynamoDB의 경우 테이블 이름 설정
  if [ "${engine}" = "dynamodb" ]; then
    export DYNAMODB_TABLE_NAME="${identifier}"
  fi

  # envsubst로 템플릿 치환 후 kubectl apply
  # AUDIT C10: 템플릿 변수만 치환 — 사이드카가 런타임에 확장하는 ${SQLEXP_*} 등은 보존
  local _vars='${EXPORTER_NAME} ${NAMESPACE} ${REPLICAS} ${DB_ENDPOINT} ${DB_PORT} ${DB_IDENTIFIER} ${DB_ENGINE} ${ACCOUNT_ID} ${REGION} ${AWS_REGION} ${DISCOVERY_MANAGED} ${DISCOVERY_TEMPLATE_REVISION} ${DYNAMODB_TABLE_NAME} ${REDIS_CLUSTER_MODE} ${REDIS_TLS_ENABLED} ${REDIS_CACHE_CLUSTER} ${REDIS_CACHE_SHARD} ${REDIS_NODE_ADDR} ${REDIS_SECRET_NAME} ${MONITORING_GRADE} ${SQLEXP_COLLECTORS} ${SQLEXP_DSN_DB} ${MYSQL_SQLEXP_COLLECTORS} ${MYSQL_ES_ARGS} ${MYSQL_TABLE_LOCKS_ARG} ${PG_QUERIES_CM} ${PG_WAL_RECEIVER_FLAG} ${REDIS_SCRIPT_ARGS} ${REDIS_SCRIPT_VOLMOUNT} ${REDIS_SCRIPT_VOLUME}'
  # ⑦ set -o pipefail + set -e 하에서 파이프라인 실패는 다음 'if [ $? ]' 전에 종료되므로 if ! 로 포착.
  if ! envsubst "${_vars}" < "${template_file}" | filter_ha_documents | kubectl apply -f - 2>&1; then
    log_error "Exporter 배포 실패: ${engine}/${identifier}"
    ERROR_COUNT=$((ERROR_COUNT + 1))
    touch "$ERROR_FLAG_FILE" 2>/dev/null || true
    return 1
  fi
  if [ "${REPLICAS}" -lt 2 ]; then
    kubectl delete poddisruptionbudget -n "${NAMESPACE}" \
      -l "managed-by=auto-discovery,app=${exporter_name}" --ignore-not-found=true \
      || { touch "$ERROR_FLAG_FILE"; return 1; }
  fi

  # 자격증명 Secret 이 바뀌었으면 Pod 를 다시 띄운다 (Pod 는 시작할 때의 값만 읽는다)
  stamp_secret_version "${exporter_name}"

  log_info "✅ 새 Exporter 배포 완료: ${engine}/${identifier} → ${exporter_name}"
  NEW_DEPLOYED_COUNT=$((NEW_DEPLOYED_COUNT + 1))
  return 0
}

# =============================================================================
# Aurora MySQL 탐색
# aws rds describe-db-clusters --engine aurora-mysql
# =============================================================================
discover_aurora_mysql() {
  local region="$1"
  local account_id="$2"

  log_discovery "Aurora MySQL 탐색 중... (리전: ${region}, 계정: ${account_id})"

  # Aurora MySQL 클러스터 목록 조회
  local clusters
  clusters=$(aws rds describe-db-clusters \
    --region "${region}" \
    --query 'DBClusters[?Engine==`aurora-mysql` && Status==`available`]' \
    --output json 2>/dev/null)

  if [ $? -ne 0 ] || [ -z "${clusters}" ] || [ "${clusters}" = "null" ]; then
    log_debug "Aurora MySQL 클러스터 없음 또는 조회 실패"
    return 0
  fi

  local count
  count=$(echo "${clusters}" | jq 'length')
  log_info "Aurora MySQL 클러스터 발견: ${count}개"

  # 각 클러스터에 대해 처리
  echo "${clusters}" | jq -c '.[]' | while read -r cluster; do
    local identifier=$(echo "${cluster}" | jq -r '.DBClusterIdentifier')
    local endpoint=$(echo "${cluster}" | jq -r '.Endpoint')
    local port=$(echo "${cluster}" | jq -r '.Port')
    local cluster_arn=$(echo "${cluster}" | jq -r '.DBClusterArn')

    ((DISCOVERED_COUNT++)) || true

    # 태그 조회
    local tags
    tags=$(aws rds list-tags-for-resource \
      --resource-name "${cluster_arn}" \
      --region "${region}" \
      --query 'TagList' \
      --output json 2>/dev/null || echo "[]")

    # 제외 여부 확인
    if is_excluded "${identifier}" "${tags}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # A7: 클러스터 멤버 인스턴스(writer+reader) 레벨로 배포.
    #   Multi-AZ 전환/Read Replica 추가 시 신규 인스턴스가 자동 감지된다.
    #   인스턴스 순회에 실패하면(멤버 조회 불가) 클러스터 엔드포인트로 폴백.
    if ! discover_cluster_instances "${identifier}" "aurora-mysql" "${region}" "${account_id}" "${tags}"; then
      if exporter_exists "${identifier}" "${account_id:-}" "${region:-}"; then
        log_debug "Exporter 이미 존재(클러스터 폴백): aurora-mysql/${identifier}"
        ((SKIPPED_COUNT++)) || true
        continue
      fi
      # CM-GATE-1: 중앙 ConfigMap 런타임 재검증.
      if ! central_configmaps_ready_for_engine "aurora-mysql"; then
        ((SKIPPED_COUNT++)) || true
        continue
      fi

      deploy_exporter "${identifier}" "aurora-mysql" "${endpoint}" "${port}" "${account_id}" "${region}" \
        || note_deploy_result $? "${identifier}"
    fi
  done
}

# =============================================================================
# Aurora PostgreSQL 탐색
# aws rds describe-db-clusters --engine aurora-postgresql
# =============================================================================
discover_aurora_postgresql() {
  local region="$1"
  local account_id="$2"

  log_discovery "Aurora PostgreSQL 탐색 중... (리전: ${region}, 계정: ${account_id})"

  # Aurora PostgreSQL 클러스터 목록 조회
  local clusters
  clusters=$(aws rds describe-db-clusters \
    --region "${region}" \
    --query 'DBClusters[?Engine==`aurora-postgresql` && Status==`available`]' \
    --output json 2>/dev/null)

  if [ $? -ne 0 ] || [ -z "${clusters}" ] || [ "${clusters}" = "null" ]; then
    log_debug "Aurora PostgreSQL 클러스터 없음 또는 조회 실패"
    return 0
  fi

  local count
  count=$(echo "${clusters}" | jq 'length')
  log_info "Aurora PostgreSQL 클러스터 발견: ${count}개"

  echo "${clusters}" | jq -c '.[]' | while read -r cluster; do
    local identifier=$(echo "${cluster}" | jq -r '.DBClusterIdentifier')
    local endpoint=$(echo "${cluster}" | jq -r '.Endpoint')
    local port=$(echo "${cluster}" | jq -r '.Port')
    local cluster_arn=$(echo "${cluster}" | jq -r '.DBClusterArn')

    ((DISCOVERED_COUNT++)) || true

    # 태그 조회
    local tags
    tags=$(aws rds list-tags-for-resource \
      --resource-name "${cluster_arn}" \
      --region "${region}" \
      --query 'TagList' \
      --output json 2>/dev/null || echo "[]")

    # 제외 여부 확인
    if is_excluded "${identifier}" "${tags}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # A7: 클러스터 멤버 인스턴스(writer+reader) 레벨로 배포.
    #   Multi-AZ 전환/Read Replica 추가 시 신규 인스턴스가 자동 감지된다.
    #   인스턴스 순회에 실패하면(멤버 조회 불가) 클러스터 엔드포인트로 폴백.
    if ! discover_cluster_instances "${identifier}" "aurora-postgresql" "${region}" "${account_id}" "${tags}"; then
      if exporter_exists "${identifier}" "${account_id:-}" "${region:-}"; then
        log_debug "Exporter 이미 존재(클러스터 폴백): aurora-postgresql/${identifier}"
        ((SKIPPED_COUNT++)) || true
        continue
      fi
      # CM-GATE-1: 중앙 ConfigMap 런타임 재검증.
      if ! central_configmaps_ready_for_engine "aurora-postgresql"; then
        ((SKIPPED_COUNT++)) || true
        continue
      fi

      deploy_exporter "${identifier}" "aurora-postgresql" "${endpoint}" "${port}" "${account_id}" "${region}" \
        || note_deploy_result $? "${identifier}"
    fi
  done
}

# =============================================================================
# RDS MySQL 탐색
# aws rds describe-db-instances --engine mysql
# =============================================================================
discover_rds_mysql() {
  local region="$1"
  local account_id="$2"

  log_discovery "RDS MySQL 탐색 중... (리전: ${region}, 계정: ${account_id})"

  # RDS MySQL 인스턴스 목록 조회
  local instances
  instances=$(aws rds describe-db-instances \
    --region "${region}" \
    --query 'DBInstances[?Engine==`mysql` && DBInstanceStatus==`available`]' \
    --output json 2>/dev/null)

  if [ $? -ne 0 ] || [ -z "${instances}" ] || [ "${instances}" = "null" ]; then
    log_debug "RDS MySQL 인스턴스 없음 또는 조회 실패"
    return 0
  fi

  local count
  count=$(echo "${instances}" | jq 'length')
  log_info "RDS MySQL 인스턴스 발견: ${count}개"

  echo "${instances}" | jq -c '.[]' | while read -r instance; do
    local identifier=$(echo "${instance}" | jq -r '.DBInstanceIdentifier')
    local endpoint=$(echo "${instance}" | jq -r '.Endpoint.Address')
    local port=$(echo "${instance}" | jq -r '.Endpoint.Port')
    local instance_arn=$(echo "${instance}" | jq -r '.DBInstanceArn')

    ((DISCOVERED_COUNT++)) || true

    # 태그 조회
    local tags
    tags=$(aws rds list-tags-for-resource \
      --resource-name "${instance_arn}" \
      --region "${region}" \
      --query 'TagList' \
      --output json 2>/dev/null || echo "[]")

    # 제외 여부 확인
    if is_excluded "${identifier}" "${tags}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 기존 Exporter 확인
    if exporter_exists "${identifier}" "${account_id:-}" "${region:-}" \
        && collector_credentials_current "${identifier}" "mysql" "${region}" \
             "$(echo "${instance}" | jq -r '.DBClusterIdentifier // .ReadReplicaSourceDBInstanceIdentifier // empty' | sed 's/.*://')" "${account_id:-}"; then
      # DB-ROLE-SYNC-2: 재배포는 안 하되 Multi-AZ DB Cluster failover 로 역할이 바뀌었을 수 있어 라벨만 재확인.
      sync_db_role_label "${identifier}" "$(rds_member_role "${identifier}" "${instance}" "${region}")" "${account_id:-}" "${region:-}"
      log_debug "Exporter 이미 존재: mysql/${identifier}"
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # [RDS 읽기복제본/Multi-AZ DB Cluster 멤버 Secret fallback] (신규 서버 추가 시에도 모니터링 자동 적용)
    #   읽기 복제본은 보통 소스 인스턴스와 자격증명을 공유하고(복제본 전용 Secret 을 따로 만들지 않는 게 흔한
    #   운영 관행), Multi-AZ DB Cluster(Engine=mysql/postgres/sqlserver 인데 DBClusterIdentifier 가 있는 경우)의
    #   reader 도 writer/cluster Secret 을 공유하는 경우가 많다. Aurora cluster member 와 동일한 fallback
    #   메커니즘(get_monitoring_credentials 의 cluster_id 인자, deploy_exporter 7번째 인자)을 그대로 재사용한다.
    #   우선순위: Multi-AZ DB Cluster 식별자 > 읽기 복제본 소스 인스턴스 식별자.
    #   ⚠️ 알려진 제약: 크로스 리전 읽기 복제본은 소스 식별자가 ARN 으로 나오며, 그 소스 Secret 이 다른
    #      리전에 있으면 이 fallback(같은 리전 조회)으로는 찾지 못한다(실패해도 새 회귀는 아님 — 이 fallback 이
    #      없던 이전에도 실패였다. 크로스 리전 fallback 은 별도 과제).
    local _fb_cluster=$(echo "${instance}" | jq -r '.DBClusterIdentifier // empty')
    local _fb_replica=$(echo "${instance}" | jq -r '.ReadReplicaSourceDBInstanceIdentifier // empty')
    if [ -n "${_fb_replica}" ] && [[ "${_fb_replica}" == arn:*:rds:* ]]; then
      local _fb_replica_region=$(echo "${_fb_replica}" | cut -d: -f4)
      _fb_replica="${_fb_replica##*:}"
      if [ -n "${_fb_replica_region}" ] && [ "${_fb_replica_region}" != "${region}" ]; then
        log_warn "  읽기 복제본 ${identifier} 의 소스가 다른 리전(${_fb_replica_region})입니다 — Secret fallback 은 현 리전(${region})만 조회하여 실패할 수 있습니다."
      fi
    fi
    local fallback_id="${_fb_cluster:-${_fb_replica}}"

    # CM-GATE-1: 중앙 ConfigMap 런타임 재검증.
    if ! central_configmaps_ready_for_engine "mysql"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 새 Exporter 배포 — 성공 시 DB-ROLE-SYNC-2 로 writer/reader 라벨을 처음부터 맞게 설정.
    if deploy_exporter "${identifier}" "mysql" "${endpoint}" "${port}" "${account_id}" "${region}" "${fallback_id}"; then
      sync_db_role_label "${identifier}" "$(rds_member_role "${identifier}" "${instance}" "${region}")" "${account_id:-}" "${region:-}"
    else
      note_deploy_result $? "${identifier}"
    fi
  done
}

# =============================================================================
# RDS PostgreSQL 탐색
# aws rds describe-db-instances --engine postgres
# =============================================================================
discover_rds_postgresql() {
  local region="$1"
  local account_id="$2"

  log_discovery "RDS PostgreSQL 탐색 중... (리전: ${region}, 계정: ${account_id})"

  # RDS PostgreSQL 인스턴스 목록 조회
  local instances
  instances=$(aws rds describe-db-instances \
    --region "${region}" \
    --query 'DBInstances[?Engine==`postgres` && DBInstanceStatus==`available`]' \
    --output json 2>/dev/null)

  if [ $? -ne 0 ] || [ -z "${instances}" ] || [ "${instances}" = "null" ]; then
    log_debug "RDS PostgreSQL 인스턴스 없음 또는 조회 실패"
    return 0
  fi

  local count
  count=$(echo "${instances}" | jq 'length')
  log_info "RDS PostgreSQL 인스턴스 발견: ${count}개"

  echo "${instances}" | jq -c '.[]' | while read -r instance; do
    local identifier=$(echo "${instance}" | jq -r '.DBInstanceIdentifier')
    local endpoint=$(echo "${instance}" | jq -r '.Endpoint.Address')
    local port=$(echo "${instance}" | jq -r '.Endpoint.Port')
    local instance_arn=$(echo "${instance}" | jq -r '.DBInstanceArn')

    ((DISCOVERED_COUNT++)) || true

    # 태그 조회
    local tags
    tags=$(aws rds list-tags-for-resource \
      --resource-name "${instance_arn}" \
      --region "${region}" \
      --query 'TagList' \
      --output json 2>/dev/null || echo "[]")

    # 제외 여부 확인
    if is_excluded "${identifier}" "${tags}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 기존 Exporter 확인
    if exporter_exists "${identifier}" "${account_id:-}" "${region:-}" \
        && collector_credentials_current "${identifier}" "postgresql" "${region}" \
             "$(echo "${instance}" | jq -r '.DBClusterIdentifier // .ReadReplicaSourceDBInstanceIdentifier // empty' | sed 's/.*://')" "${account_id:-}"; then
      # DB-ROLE-SYNC-2: Multi-AZ DB Cluster failover 대비 역할 라벨만 재확인(재배포 없음).
      sync_db_role_label "${identifier}" "$(rds_member_role "${identifier}" "${instance}" "${region}")" "${account_id:-}" "${region:-}"
      log_debug "Exporter 이미 존재: postgresql/${identifier}"
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # [RDS 읽기복제본/Multi-AZ DB Cluster 멤버 Secret fallback] (신규 서버 추가 시에도 모니터링 자동 적용)
    #   읽기 복제본은 보통 소스 인스턴스와 자격증명을 공유하고(복제본 전용 Secret 을 따로 만들지 않는 게 흔한
    #   운영 관행), Multi-AZ DB Cluster(Engine=mysql/postgres/sqlserver 인데 DBClusterIdentifier 가 있는 경우)의
    #   reader 도 writer/cluster Secret 을 공유하는 경우가 많다. Aurora cluster member 와 동일한 fallback
    #   메커니즘(get_monitoring_credentials 의 cluster_id 인자, deploy_exporter 7번째 인자)을 그대로 재사용한다.
    #   우선순위: Multi-AZ DB Cluster 식별자 > 읽기 복제본 소스 인스턴스 식별자.
    #   ⚠️ 알려진 제약: 크로스 리전 읽기 복제본은 소스 식별자가 ARN 으로 나오며, 그 소스 Secret 이 다른
    #      리전에 있으면 이 fallback(같은 리전 조회)으로는 찾지 못한다(실패해도 새 회귀는 아님 — 이 fallback 이
    #      없던 이전에도 실패였다. 크로스 리전 fallback 은 별도 과제).
    local _fb_cluster=$(echo "${instance}" | jq -r '.DBClusterIdentifier // empty')
    local _fb_replica=$(echo "${instance}" | jq -r '.ReadReplicaSourceDBInstanceIdentifier // empty')
    if [ -n "${_fb_replica}" ] && [[ "${_fb_replica}" == arn:*:rds:* ]]; then
      local _fb_replica_region=$(echo "${_fb_replica}" | cut -d: -f4)
      _fb_replica="${_fb_replica##*:}"
      if [ -n "${_fb_replica_region}" ] && [ "${_fb_replica_region}" != "${region}" ]; then
        log_warn "  읽기 복제본 ${identifier} 의 소스가 다른 리전(${_fb_replica_region})입니다 — Secret fallback 은 현 리전(${region})만 조회하여 실패할 수 있습니다."
      fi
    fi
    local fallback_id="${_fb_cluster:-${_fb_replica}}"

    # CM-GATE-1: 중앙 ConfigMap 런타임 재검증.
    if ! central_configmaps_ready_for_engine "postgresql"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 새 Exporter 배포 — 성공 시 DB-ROLE-SYNC-2 로 writer/reader 라벨 설정.
    if deploy_exporter "${identifier}" "postgresql" "${endpoint}" "${port}" "${account_id}" "${region}" "${fallback_id}"; then
      sync_db_role_label "${identifier}" "$(rds_member_role "${identifier}" "${instance}" "${region}")" "${account_id:-}" "${region:-}"
    else
      note_deploy_result $? "${identifier}"
    fi
  done
}

# =============================================================================
# RDS SQL Server 탐색
# aws rds describe-db-instances --engine sqlserver-*
# SQL Server는 여러 에디션이 있음: sqlserver-ee, sqlserver-se, sqlserver-ex, sqlserver-web
# =============================================================================
discover_rds_sqlserver() {
  local region="$1"
  local account_id="$2"

  log_discovery "RDS SQL Server 탐색 중... (리전: ${region}, 계정: ${account_id})"

  # SQL Server 모든 에디션 인스턴스 조회 (엔진명이 sqlserver-로 시작하는 것 모두)
  local instances
  instances=$(aws rds describe-db-instances \
    --region "${region}" \
    --query 'DBInstances[?starts_with(Engine, `sqlserver-`) && DBInstanceStatus==`available`]' \
    --output json 2>/dev/null)

  if [ $? -ne 0 ] || [ -z "${instances}" ] || [ "${instances}" = "null" ]; then
    log_debug "RDS SQL Server 인스턴스 없음 또는 조회 실패"
    return 0
  fi

  local count
  count=$(echo "${instances}" | jq 'length')
  log_info "RDS SQL Server 인스턴스 발견: ${count}개"

  echo "${instances}" | jq -c '.[]' | while read -r instance; do
    local identifier=$(echo "${instance}" | jq -r '.DBInstanceIdentifier')
    local endpoint=$(echo "${instance}" | jq -r '.Endpoint.Address')
    local port=$(echo "${instance}" | jq -r '.Endpoint.Port')
    local instance_arn=$(echo "${instance}" | jq -r '.DBInstanceArn')

    ((DISCOVERED_COUNT++)) || true

    # 태그 조회
    local tags
    tags=$(aws rds list-tags-for-resource \
      --resource-name "${instance_arn}" \
      --region "${region}" \
      --query 'TagList' \
      --output json 2>/dev/null || echo "[]")

    # 제외 여부 확인
    if is_excluded "${identifier}" "${tags}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 기존 Exporter 확인
    if exporter_exists "${identifier}" "${account_id:-}" "${region:-}"; then
      log_debug "Exporter 이미 존재: sqlserver/${identifier}"
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # [RDS 읽기복제본/Multi-AZ DB Cluster 멤버 Secret fallback] (신규 서버 추가 시에도 모니터링 자동 적용)
    #   읽기 복제본은 보통 소스 인스턴스와 자격증명을 공유하고(복제본 전용 Secret 을 따로 만들지 않는 게 흔한
    #   운영 관행), Multi-AZ DB Cluster(Engine=mysql/postgres/sqlserver 인데 DBClusterIdentifier 가 있는 경우)의
    #   reader 도 writer/cluster Secret 을 공유하는 경우가 많다. Aurora cluster member 와 동일한 fallback
    #   메커니즘(get_monitoring_credentials 의 cluster_id 인자, deploy_exporter 7번째 인자)을 그대로 재사용한다.
    #   우선순위: Multi-AZ DB Cluster 식별자 > 읽기 복제본 소스 인스턴스 식별자.
    #   ⚠️ 알려진 제약: 크로스 리전 읽기 복제본은 소스 식별자가 ARN 으로 나오며, 그 소스 Secret 이 다른
    #      리전에 있으면 이 fallback(같은 리전 조회)으로는 찾지 못한다(실패해도 새 회귀는 아님 — 이 fallback 이
    #      없던 이전에도 실패였다. 크로스 리전 fallback 은 별도 과제).
    local _fb_cluster=$(echo "${instance}" | jq -r '.DBClusterIdentifier // empty')
    local _fb_replica=$(echo "${instance}" | jq -r '.ReadReplicaSourceDBInstanceIdentifier // empty')
    if [ -n "${_fb_replica}" ] && [[ "${_fb_replica}" == arn:*:rds:* ]]; then
      local _fb_replica_region=$(echo "${_fb_replica}" | cut -d: -f4)
      _fb_replica="${_fb_replica##*:}"
      if [ -n "${_fb_replica_region}" ] && [ "${_fb_replica_region}" != "${region}" ]; then
        log_warn "  읽기 복제본 ${identifier} 의 소스가 다른 리전(${_fb_replica_region})입니다 — Secret fallback 은 현 리전(${region})만 조회하여 실패할 수 있습니다."
      fi
    fi
    local fallback_id="${_fb_cluster:-${_fb_replica}}"

    # CM-GATE-1: 중앙 ConfigMap 런타임 재검증.
    if ! central_configmaps_ready_for_engine "sqlserver"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 새 Exporter 배포
    deploy_exporter "${identifier}" "sqlserver" "${endpoint}" "${port}" "${account_id}" "${region}" "${fallback_id}" \
      || note_deploy_result $? "${identifier}"
  done
}

# =============================================================================
# ElastiCache Redis/Valkey 탐색
# aws elasticache describe-replication-groups
# =============================================================================
discover_elasticache() {
  local region="$1"
  local account_id="$2"

  log_discovery "ElastiCache Redis/Valkey 탐색 중... (리전: ${region}, 계정: ${account_id})"

  # Replication Group 목록 조회 (Redis/Valkey, CME/CMD 모두 포함)
  local replication_groups
  replication_groups=$(aws elasticache describe-replication-groups \
    --region "${region}" \
    --query 'ReplicationGroups[?Status==`available`]' \
    --output json 2>/dev/null)

  if [ $? -ne 0 ] || [ -z "${replication_groups}" ] || [ "${replication_groups}" = "null" ]; then
    log_debug "ElastiCache Replication Group 없음 또는 조회 실패"
    return 0
  fi

  # [D1-B] describe-cache-clusters 는 계정·리전 전체를 '1회 배치 조회'해 노드 주소 맵으로 재사용한다.
  #   매 RG(또는 매 노드)마다 --cache-cluster-id 로 반복 호출하면 노드 수가 늘수록 레이트리밋에 걸린다.
  #   노드 접속 주소는 이 결과의 CacheClusters[].CacheNodes[0].Endpoint 로 확보(Redis 는 CacheCluster=노드 1:1).
  local cache_clusters_json
  if ! cache_clusters_json=$(aws elasticache describe-cache-clusters \
        --show-cache-node-info --region "${region}" --output json 2>/dev/null); then
    log_warn "describe-cache-clusters 조회 실패 — ElastiCache 노드 주소 결합 불가, 이번 리전 redis 보류: ${region}"
    return 0
  fi

  local count
  count=$(echo "${replication_groups}" | jq 'length')
  log_info "ElastiCache Replication Group 발견: ${count}개"

  # [D5] 용량 상한 누적 카운터(redis_cumulative/REDIS_CAP_WARNED)는 전역(파일 상단) — 여기서 재선언하지 않는다
  #   (discover_elasticache 는 리전/계정마다 재호출되므로 함수 안 local 로 두면 호출마다 0 리셋됨).
  # [D5] RG 루프를 process substitution(< <(...))으로 돌린다 — echo|jq|while 파이프면 while 이
  #   서브셸에서 실행돼 그 안에서 증가한 redis_cumulative 가 함수(전역)로 반영되지 않는다(리전 간 누적 깨짐).
  while read -r rg; do
    local rg_id
    rg_id=$(echo "${rg}" | jq -r '.ReplicationGroupId')

    # [Redis TLS-5] boolean 보존: true/false 는 그대로, null/누락/비boolean 만 "unknown"(기본 TLS 유지).
    local transit_encryption
    transit_encryption=$(echo "${rg}" | jq -r 'if .TransitEncryptionEnabled==true then "true" elif .TransitEncryptionEnabled==false then "false" else "unknown" end')
    # [D1/§3.2] ClusterEnabled boolean 보존(// 금지). true=CME, false=CMD, unknown=판정불가.
    local cluster_mode
    cluster_mode=$(echo "${rg}" | jq -r 'if .ClusterEnabled==true then "true" elif .ClusterEnabled==false then "false" else "unknown" end')

    # [D2] ClusterEnabled 판정 불가(unknown) → 해당 RG 신규배포·재조정 보류(기존 exporter 보존).
    if [ "${cluster_mode}" = "unknown" ]; then
      log_warn "ClusterEnabled 판정 불가 → RG 보류(배포 안 함): ${rg_id}"
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 태그 조회·제외 확인 (RG 단위)
    local rg_arn="arn:aws:elasticache:${region}:${account_id}:replicationgroup:${rg_id}"
    local tags
    tags=$(aws elasticache list-tags-for-resource \
      --resource-name "${rg_arn}" \
      --region "${region}" \
      --query 'TagList' \
      --output json 2>/dev/null || echo "[]")
    if is_excluded "${rg_id}" "${tags}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # [D5] 용량 상한 게이트 (RG 단위) — 이 RG 의 노드 수를 세어 누적에 더했을 때 노드/Pod 상한을 넘기면
    #   RG '전체'를 보류한다(노드 일부만 자동 샘플링하지 않음). 기존 exporter 는 건드리지 않는다.
    #   상한은 정책값일 뿐 성능 보장이 아니며, 초과분은 아래 로그로 '미수집'을 명시한다.
    local rg_nodes
    rg_nodes=$(echo "${rg}" | jq '[.NodeGroups[]?.NodeGroupMembers[]?] | length')
    [ -z "${rg_nodes}" ] && rg_nodes=0
    local _proj_nodes=$(( redis_cumulative + rg_nodes ))
    local _proj_pods=$(( _proj_nodes * DEFAULT_REPLICAS ))
    if [ "${_proj_nodes}" -gt "${REDIS_MAX_NODES}" ] || [ "${_proj_pods}" -gt "${REDIS_MAX_EXPORTER_PODS}" ]; then
      log_warn "[D5] 용량 상한 초과 → RG 전체 보류(미수집): ${rg_id} (이 RG 노드 ${rg_nodes}개, 누적 ${redis_cumulative}, 예상 ${_proj_nodes}노드/${_proj_pods}Pod; 상한 노드 ${REDIS_MAX_NODES}/Pod ${REDIS_MAX_EXPORTER_PODS}). 자동 샘플링하지 않음 — 상한(REDIS_MAX_NODES/REDIS_MAX_EXPORTER_PODS)을 올리거나 수동 대상 등록으로 수집하십시오."
      SKIPPED_COUNT=$(( SKIPPED_COUNT + rg_nodes ))
      continue
    fi
    redis_cumulative=$(( redis_cumulative + rg_nodes ))
    # 80% 도달 시 1회 경고 (정책값 기준, 성능 보장 아님)
    if [ "${REDIS_CAP_WARNED}" -eq 0 ] && [ $(( redis_cumulative * 100 )) -ge $(( REDIS_MAX_NODES * 80 )) ]; then
      log_warn "[D5] Redis 노드 수가 상한의 80%에 도달: 누적 ${redis_cumulative}/${REDIS_MAX_NODES} 노드(정책값, 성능 보장 아님). 상한 근접 — 환경 규모를 점검하십시오."
      REDIS_CAP_WARNED=1
    fi

    # [D1/D3] NodeGroups[].NodeGroupMembers[] 전체 노드 열거 (CME=다샤드, CMD=단일샤드 primary+replica 공통).
    #   역할(primary/replica)은 배포 시 고정하지 않는다 — exporter 의 redis_instance_info 로 Prometheus 에서 관측.
    #   노드 식별자 = CacheClusterId (Redis 는 CacheCluster=노드 1:1, {RG}-{shard}-{node} 로 전역 유일).
    echo "${rg}" | jq -c '.NodeGroups[]?' | while read -r ng; do
      local shard_id
      shard_id=$(echo "${ng}" | jq -r '.NodeGroupId // "0001"')
      echo "${ng}" | jq -c '.NodeGroupMembers[]?' | while read -r member; do
        local cc_id
        cc_id=$(echo "${member}" | jq -r '.CacheClusterId // empty')
        [ -z "${cc_id}" ] && continue

        # [D1-B] 배치 조회 결과에서 CacheClusterId 매칭 → 노드 개별 접속 주소(CacheNodes[0].Endpoint).
        local node_addr node_port
        node_addr=$(echo "${cache_clusters_json}" | jq -r --arg id "${cc_id}" '.CacheClusters[]? | select(.CacheClusterId==$id) | .CacheNodes[0].Endpoint.Address // empty')
        node_port=$(echo "${cache_clusters_json}" | jq -r --arg id "${cc_id}" '.CacheClusters[]? | select(.CacheClusterId==$id) | .CacheNodes[0].Endpoint.Port // "6379"')

        ((DISCOVERED_COUNT++)) || true

        if [ -z "${node_addr}" ] || [ "${node_addr}" = "null" ]; then
          log_warn "노드 주소 결합 실패(describe-cache-clusters 에 없음), 스킵: ${cc_id} (RG: ${rg_id})"
          ((SKIPPED_COUNT++)) || true
          continue
        fi

        # 기존 Exporter 확인 (노드 단위 — db-instance=CacheClusterId 로 판정)
        if exporter_exists "${cc_id}" "${account_id:-}" "${region:-}"; then
          log_debug "Exporter 이미 존재: redis/${cc_id}"
          ((SKIPPED_COUNT++)) || true
          continue
        fi

        # CM-GATE-1: 중앙 ConfigMap 런타임 재검증.
        if ! central_configmaps_ready_for_engine "redis"; then
          ((SKIPPED_COUNT++)) || true
          continue
        fi

        # TLS/클러스터 모드 + 샤드/RG 정보를 환경변수로 전달.
        #   REDIS_CACHE_CLUSTER(RG)/REDIS_CACHE_SHARD(NodeGroupId)는 §3.5 라벨 단계에서 cache_cluster/cache_shard 로 사용.
        export REDIS_TLS_ENABLED="${transit_encryption}"
        export REDIS_CLUSTER_MODE="${cluster_mode}"
        export REDIS_CACHE_CLUSTER="${rg_id}"
        export REDIS_CACHE_SHARD="${shard_id}"

        # 노드별 Exporter 배포 (identifier=CacheClusterId → exporter_name/db-instance 이 노드별로 분리됨)
        #   7번째 인자=rg_id: 자격증명은 RG 단위 공유 Secret(/db-monitoring/{RG}/credentials)이므로(D4),
        #   노드별 Secret(/db-monitoring/{CacheClusterId}/credentials) ResourceNotFound 시 rg_id 로 fallback 조회.
        deploy_exporter "${cc_id}" "redis" "${node_addr}" "${node_port}" "${account_id}" "${region}" "${rg_id}" \
          || note_deploy_result $? "${cc_id}"
      done
    done
  done < <(echo "${replication_groups}" | jq -c '.[]')
}

# =============================================================================
# DynamoDB 탐색
# aws dynamodb list-tables + describe-table
# DynamoDB는 네트워크 접속 불필요 (CloudWatch API로만 모니터링)
# =============================================================================
discover_dynamodb() {
  local region="$1"
  local account_id="$2"

  log_discovery "DynamoDB 탐색 중... (리전: ${region}, 계정: ${account_id})"

  # DynamoDB 테이블 목록 조회
  local tables
  tables=$(aws dynamodb list-tables \
    --region "${region}" \
    --query 'TableNames' \
    --output json 2>/dev/null)

  if [ $? -ne 0 ] || [ -z "${tables}" ] || [ "${tables}" = "null" ]; then
    log_debug "DynamoDB 테이블 없음 또는 조회 실패"
    return 0
  fi

  local count
  count=$(echo "${tables}" | jq 'length')
  log_info "DynamoDB 테이블 발견: ${count}개"

  echo "${tables}" | jq -r '.[]' | while read -r table_name; do
    ((DISCOVERED_COUNT++)) || true

    # 테이블 상세 정보 조회 (상태 확인)
    local table_info
    table_info=$(aws dynamodb describe-table \
      --table-name "${table_name}" \
      --region "${region}" \
      --query 'Table' \
      --output json 2>/dev/null)

    local table_status=$(echo "${table_info}" | jq -r '.TableStatus')

    # ACTIVE 상태가 아닌 테이블은 스킵
    if [ "${table_status}" != "ACTIVE" ]; then
      log_debug "테이블 상태가 ACTIVE가 아님, 스킵: ${table_name} (상태: ${table_status})"
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # DynamoDB 태그 조회
    local table_arn=$(echo "${table_info}" | jq -r '.TableArn')
    local tags
    tags=$(aws dynamodb list-tags-of-resource \
      --resource-arn "${table_arn}" \
      --region "${region}" \
      --query 'Tags' \
      --output json 2>/dev/null || echo "[]")

    # 제외 여부 확인
    if is_excluded "${table_name}" "${tags}"; then
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # 기존 Exporter 확인
    if exporter_exists "${table_name}" "${account_id:-}" "${region:-}"; then
      log_debug "Exporter 이미 존재: dynamodb/${table_name}"
      ((SKIPPED_COUNT++)) || true
      continue
    fi

    # NEW-C-3: DynamoDB는 테이블별 개별 Exporter Pod를 배포하지 않는다.
    #   메인 배포(deploy.sh의 deploy_dynamodb_monitoring)가 YACE
    #   (yet-another-cloudwatch-exporter)를 단일 Pod로 띄워 CloudWatch
    #   AWS/DynamoDB 네임스페이스를 discovery 방식으로 일괄 수집하므로,
    #   여기서 테이블마다 ADOT awscloudwatch receiver Pod를 띄우면
    #   (1) 기능 중복(동일 메트릭 이중 수집), (2) 테이블 수만큼 Pod 폭증,
    #   (3) ADOT awscloudwatch receiver의 metrics 수집 기능은 특정 버전
    #       이상에서만 지원되어 구버전 이미지에서는 기동 실패가 된다.
    #   따라서 자동 발견된 신규 테이블은 config.yaml 의 databases.dynamodb
    #   목록에 추가하여 YACE resourceFilters 로 수집되도록 안내만 한다.
    log_info "🔎 DynamoDB 테이블 발견: ${table_name}"
    log_info "   → DynamoDB는 YACE(cloudwatch-exporter-dynamodb)가 일괄 수집합니다."
    log_info "   → 수집 대상에 포함하려면 config.yaml의 databases.dynamodb 에 다음을 추가 후"
    log_info "     deploy.sh를 재실행(또는 cloudwatch-exporter-config 갱신)하세요:"
    log_info "       - table_name: ${table_name}"
    ((SKIPPED_COUNT++)) || true
  done
}

# =============================================================================
# =============================================================================
# 검증 전용 스캔 (DISCOVERY_VALIDATE_ONLY=true)
# -----------------------------------------------------------------------------
# DB 접속·Secret 조회·Exporter 배포·cleanup 을 하지 않고, AWS API describe 접근성만 확인한다.
#   목적: IRSA/AssumeRole 권한과 엔진별 describe API 가 동작하는지 1회성으로 검증(CronJob 활성화 전 게이트).
#   판정: describe 가 AccessDenied/UnauthorizedOperation 등 '권한' 오류면 실패(exit 1).
#         결과가 0건(대상 없음)이나 NotFound 는 성공으로 간주한다(미래 신규 DB 발견 허용).
#   네트워크 경로가 필요한 DB 직접 접속은 하지 않으므로, 네트워크 미비 환경에서도 권한만 검증 가능.
# =============================================================================
validate_discovery_access() {
  local accounts_json="$1"
  local verr="${TMPDIR:-/tmp}/discovery_validate_err.$$"
  rm -f "$verr" 2>/dev/null || true

  # describe 1회 프로브: exit0(결과 0건 포함)·명확한 NotFound 만 성공. 그 외 조회 실패
  #   (권한/통신/스로틀/엔드포인트)는 검증 실패로 기록 — 활성화 게이트가 실제 접근성을 보장하도록.
  #   (WS db-discovery.sh 의 _vprobe 와 동일 기준.)
  _probe_access() {  # $@ = aws describe 명령
    local out
    if out=$("$@" 2>&1); then return 0; fi
    # 명확한 '리소스 없음'은 성공 유지(목록 조회라 보통 exit0 이지만 방어적으로) — 미래 신규 DB 발견 허용.
    if printf '%s' "$out" | grep -qiE 'NotFound|ResourceNotFound|DBInstanceNotFound|DBClusterNotFoundFault|ReplicationGroupNotFoundFault|CacheClusterNotFound'; then
      return 0
    fi
    # 권한·통신·스로틀·엔드포인트 등 그 외 조회 실패는 검증 실패.
    log_error "    describe 조회 실패(검증 실패 처리): $* → $(printf '%s' "$out" | head -1)"
    touch "$verr"
    return 1
  }

  echo "${accounts_json}" | jq -c '.[]' | while read -r account; do
    local account_id=$(echo "${account}" | jq -r '.account_id')
    local role_arn=$(echo "${account}" | jq -r '.role_arn // empty')
    # ⑤ regions 가 비어있지 않은 배열인지 검증(jq 오류·빈 배열·문자열은 describe 0회라 '빈 성공' 위험).
    local _regions_ok
    _regions_ok=$(echo "${account}" | jq -r 'if (.regions|type)=="array" and ((.regions|length)>0) then "ok" else "bad" end' 2>/dev/null)
    if [ "${_regions_ok}" != "ok" ]; then
      log_error "  [검증] 계정 ${account_id}: regions 가 비어있지 않은 배열이 아닙니다(설정 오류) — 검증 실패."
      touch "$verr"; continue
    fi
    local regions=$(echo "${account}" | jq -r '.regions[]')
    print_separator
    log_info "🔎 [검증] 계정 ${account_id} 접근성 확인"
    if [ -n "${role_arn}" ]; then
      if ! assume_role "${role_arn}"; then
        log_error "  [검증] AssumeRole 실패: ${role_arn}"
        touch "$verr"; continue
      fi
    fi
    if ! aws sts get-caller-identity >/dev/null 2>&1; then
      log_error "  [검증] sts get-caller-identity 실패(계정 ${account_id})"; touch "$verr"
    fi
    local region
    for region in ${regions}; do
      log_info "  🌏 [검증] ${region} describe 접근성"
      if engine_enabled mysql || engine_enabled postgresql || engine_enabled sqlserver; then
        _probe_access aws rds describe-db-clusters --max-items 1 --region "${region}" || true
        _probe_access aws rds describe-db-instances --max-items 1 --region "${region}" || true
      fi
      if engine_enabled redis; then
        _probe_access aws elasticache describe-replication-groups --max-items 1 --region "${region}" || true
      fi
      if engine_enabled dynamodb; then
        _probe_access aws dynamodb list-tables --max-items 1 --region "${region}" || true
      fi
    done
    if [ -n "${role_arn}" ]; then clear_assumed_role; fi
  done

  print_separator
  if [ -f "$verr" ]; then
    rm -f "$verr" 2>/dev/null || true
    log_error "🚫 [검증] 접근성 검증 실패 — IRSA/AssumeRole 권한 또는 describe 권한을 확인하세요(CronJob 활성화 보류)."
    return 1
  fi
  log_info "✅ [검증] 접근성 검증 성공 — describe/권한 정상(대상 0건이어도 성공). CronJob 활성화 가능."
  return 0
}

# 고아 Exporter 정리 (선택적)
# managed-by=auto-discovery 라벨이 있지만 대응하는 DB가 없는 Exporter 제거
# =============================================================================
cleanup_orphan_exporters() {
  if [ "${AUTO_CLEANUP}" != "true" ]; then
    log_info "자동 정리 비활성화 (AUTO_CLEANUP=false)"
    return 0
  fi

  log_info "===== 고아 Exporter 정리 시작 ====="

  # managed-by=auto-discovery 라벨이 있는 모든 Deployment 조회
  local deployments
  deployments=$(kubectl get deployment \
    -n "${NAMESPACE}" \
    -l "managed-by=auto-discovery" \
    -o json 2>/dev/null)

  if [ $? -ne 0 ] || [ -z "${deployments}" ]; then
    log_debug "auto-discovery로 관리되는 Deployment 없음"
    return 0
  fi

  # 파이프(|) while은 서브셸에서 실행되어 CLEANUP_COUNT 증가가 부모에 반영되지 않으므로
  # process substitution(< <(...))으로 현재 셸에서 루프를 실행한다.
  while read -r deploy; do
    local deploy_name=$(echo "${deploy}" | jq -r '.metadata.name')
    local db_instance=$(echo "${deploy}" | jq -r '.metadata.labels["db-instance"]')
    local db_engine=$(echo "${deploy}" | jq -r '.metadata.labels["db-engine"]')
    local deploy_account=$(echo "${deploy}" | jq -r '.metadata.labels["account-id"]')
    local deploy_region=$(echo "${deploy}" | jq -r '.metadata.labels.region')
    # [D6] redis RG 공유 Secret 고아 GC 용 — 이 Deployment 가 속한 RG(cache-cluster 라벨). 비-redis 는 empty.
    local deploy_cache_cluster=$(echo "${deploy}" | jq -r '.metadata.labels["cache-cluster"] // empty')

    # 대상 계정의 역할로 AssumeRole
    local role_arn
    role_arn=$(get_role_arn_for_account "${deploy_account}")
    # R7-CENT-027: 설정에서 확인되지 않는 원격 계정은 보존 (현재 계정에서 조회하면 NotFound 로 오삭제됨)
    local _self_acct="${CURRENT_ACCOUNT_ID:-}"
    [ -z "${_self_acct}" ] && _self_acct=$(aws sts get-caller-identity --query Account --output text 2>/dev/null || echo "")
    if [ -z "${role_arn}" ] && [ -n "${deploy_account}" ] && [ "${deploy_account}" != "null" ] && [ -n "${_self_acct}" ] && [ "${deploy_account}" != "${_self_acct}" ]; then
      log_warn "원격 계정(${deploy_account}) 의 role_arn 을 설정에서 찾을 수 없음 — 현재 계정 조회로 오삭제 방지 위해 보존: ${deploy_name}"
      kubectl annotate deployment "${deploy_name}" -n "${NAMESPACE}" "discovery.db-monitoring/notfound-since-" >/dev/null 2>&1 || true
      continue
    fi
    if [ -n "${role_arn}" ]; then
      assume_role "${role_arn}" || continue
    fi

    # AUDIT I14: NotFound 일 때만 '삭제됨'으로 판정. 권한/스로틀/통신 오류는 unknown → 보존
    local db_state="unknown" out rc
    _probe() {  # 0=존재, 1=NotFound, 2=판단불가
      out=$("$@" 2>&1) && rc=0 || rc=$?
      if [ $rc -eq 0 ]; then return 0; fi
      if echo "$out" | grep -qE 'NotFound|DBClusterNotFoundFault|DBInstanceNotFound|ReplicationGroupNotFoundFault|ResourceNotFoundException'; then return 1; fi
      return 2
    }
    local r1=2 r2=2
    case "${db_engine}" in
      mysql|aurora-mysql|postgresql|aurora-postgresql)
        _probe aws rds describe-db-clusters --db-cluster-identifier "${db_instance}" --region "${deploy_region}" && r1=0 || r1=$?
        if [ $r1 -ne 0 ]; then _probe aws rds describe-db-instances --db-instance-identifier "${db_instance}" --region "${deploy_region}" && r2=0 || r2=$?; else r2=0; fi
        ;;
      sqlserver|oracle)
        r1=1; _probe aws rds describe-db-instances --db-instance-identifier "${db_instance}" --region "${deploy_region}" && r2=0 || r2=$?
        ;;
      redis)
        # [D6] redis exporter 의 db-instance 라벨 = 노드키(CacheClusterId) 이다. RG id 가 아니므로
        #   describe-replication-groups 로 조회하면 안 된다(노드키를 RG id 로 오용 → 항상 NotFound).
        #   멤버(노드) 단위 존재 판정: describe-cache-clusters --cache-cluster-id 로만 조회한다.
        #   → RG 가 살아있어도 개별 노드(reshard/failover 로 사라진 멤버)를 정확히 고아로 판정한다.
        r1=1; _probe aws elasticache describe-cache-clusters --cache-cluster-id "${db_instance}" --region "${deploy_region}" && r2=0 || r2=$?
        ;;
      dynamodb)
        r1=1; _probe aws dynamodb describe-table --table-name "${db_instance}" --region "${deploy_region}" && r2=0 || r2=$?
        ;;
    esac
    if [ $r1 -eq 0 ] || [ $r2 -eq 0 ]; then db_state="exists"
    elif [ $r1 -eq 1 ] && [ $r2 -eq 1 ]; then db_state="notfound"
    fi

    # AssumeRole 해제
    if [ -n "${role_arn}" ]; then
      clear_assumed_role
    fi

    if [ "${db_state}" = "unknown" ]; then
      log_warn "DB 존재 여부 판단 불가(권한/통신 오류) — Exporter 보존: ${deploy_name} (DB: ${db_instance})"
      # R2: unknown 이 끼면 'NotFound 연속 2회' 가 아니므로 유예 표시 초기화
      kubectl annotate deployment "${deploy_name}" -n "${NAMESPACE}" "discovery.db-monitoring/notfound-since-" >/dev/null 2>&1 || true
      continue
    fi
    if [ "${db_state}" = "notfound" ]; then
      # 유예: 첫 NotFound 는 표시만, 다음 실행에서도 NotFound 면 삭제
      local marked
      marked=$(kubectl get deployment "${deploy_name}" -n "${NAMESPACE}" -o jsonpath='{.metadata.annotations.discovery\.db-monitoring/notfound-since}' 2>/dev/null)
      if [ -z "${marked}" ]; then
        kubectl annotate deployment "${deploy_name}" -n "${NAMESPACE}" --overwrite \
          "discovery.db-monitoring/notfound-since=$(date -u +%Y-%m-%dT%H:%M:%SZ)" >/dev/null 2>&1 || true
        log_warn "DB NotFound 1회 — 다음 실행에서 재확인 후 삭제: ${deploy_name}"
        continue
      fi
      log_warn "고아 Exporter 삭제 (NotFound 2회 연속, 최초 ${marked}): ${deploy_name}"
      kubectl delete deployment "${deploy_name}" -n "${NAMESPACE}" --ignore-not-found
      kubectl delete service "${deploy_name}" "${deploy_name}-sqlexp" -n "${NAMESPACE}" --ignore-not-found
      kubectl delete configmap "${deploy_name}-sqlexp" -n "${NAMESPACE}" --ignore-not-found
      kubectl delete secret "${deploy_name}-secret" -n "${NAMESPACE}" --ignore-not-found
      # [D6] Redis RG 공유 Secret 고아 GC — 이 노드가 해당 RG 의 '마지막' 노드였을 때만 공유 Secret 삭제.
      #   공유 Secret(secret-scope=rg-shared)은 Deployment 가 아니라 별도 객체라 위 ${deploy_name}-secret 삭제에 안 걸린다.
      #   남은 redis Deployment 를 '라이브'로 재조회(스냅샷 아님 — 방금 삭제분 제외)해 0 개일 때만 삭제한다.
      #   같은 RG 의 다른 노드가 아직 남아있으면 보존(마지막 노드 삭제 후에만 회수).
      if [ "${db_engine}" = "redis" ] && [ -n "${deploy_cache_cluster}" ] && [ "${deploy_cache_cluster}" != "null" ]; then
        local _rg_sel="managed-by=auto-discovery,db-engine=redis,cache-cluster=${deploy_cache_cluster}"
        [ -n "${deploy_account}" ] && [ "${deploy_account}" != "null" ] && _rg_sel="${_rg_sel},account-id=${deploy_account}"
        [ -n "${deploy_region}" ] && [ "${deploy_region}" != "null" ] && _rg_sel="${_rg_sel},region=${deploy_region}"
        # [D6] fail-closed: kubectl 조회 실패(권한/네트워크 등)를 '0개'로 오해하면 형제 노드가 남아있는데도
        #   공유 Secret 을 지워 남은 exporter 가 일시적으로 credential-not-found 로 깨질 수 있다(자가복구되나 가시적).
        #   조회 '자체'가 실패(rc≠0)하면 삭제하지 않고 보존한다 — '0개 판정'은 조회 성공일 때만 신뢰한다.
        local _rg_list _rg_rc _rg_remaining
        if _rg_list=$(kubectl get deployment -n "${NAMESPACE}" -l "${_rg_sel}" --no-headers 2>/dev/null); then _rg_rc=0; else _rg_rc=$?; fi
        if [ "${_rg_rc}" -ne 0 ]; then
          log_warn "[D6] RG(${deploy_cache_cluster}) 잔여 노드 조회 실패(rc=${_rg_rc}) — 공유 Secret 보존(fail-closed, 다음 주기 재평가)"
        else
          _rg_remaining=$(printf '%s\n' "${_rg_list}" | grep -c . || true)
          if [ "${_rg_remaining}" -eq 0 ]; then
            local _sec_sel="managed-by=auto-discovery,secret-scope=rg-shared,cache-cluster=${deploy_cache_cluster}"
            [ -n "${deploy_account}" ] && [ "${deploy_account}" != "null" ] && _sec_sel="${_sec_sel},account-id=${deploy_account}"
            [ -n "${deploy_region}" ] && [ "${deploy_region}" != "null" ] && _sec_sel="${_sec_sel},region=${deploy_region}"
            log_warn "[D6] RG(${deploy_cache_cluster}) 의 마지막 redis 노드 삭제 — 공유 Secret(secret-scope=rg-shared) 회수"
            kubectl delete secret -n "${NAMESPACE}" -l "${_sec_sel}" --ignore-not-found
          else
            log_debug "[D6] RG(${deploy_cache_cluster}) 에 남은 redis 노드 ${_rg_remaining}개 — 공유 Secret 보존"
          fi
        fi
      fi
      ((CLEANUP_COUNT++)) || true
    else
      kubectl annotate deployment "${deploy_name}" -n "${NAMESPACE}" "discovery.db-monitoring/notfound-since-" >/dev/null 2>&1 || true
    fi
  done < <(echo "${deployments}" | jq -c '.items[]')
}

# =============================================================================
# 계정 ID로 Role ARN 조회
# =============================================================================
get_role_arn_for_account() {
  local target_account_id="$1"

  # ConfigMap에서 계정별 Role ARN 조회
  if [ -f "/config/accounts.yaml" ]; then
    local role_arn
    role_arn=$(cat /config/accounts.yaml | \
      python3 -c "
import sys, json, yaml
config = yaml.safe_load(sys.stdin)
for account in config.get('accounts', []):
    if account.get('account_id') == '${target_account_id}':
        print(account.get('role_arn', ''))
        break
" 2>/dev/null)
    echo "${role_arn}"
  fi
}

# =============================================================================
# 메인 실행 함수
# =============================================================================
main() {
  # AUDIT I15: 필요한 도구가 이미지에 있는지 먼저 확인 (없으면 실패로 종료 — 조용히 건너뛰지 않음)
  local _missing=""
  for _bin in aws kubectl jq envsubst python3 sha1sum; do command -v "$_bin" >/dev/null 2>&1 || _missing="${_missing} ${_bin}"; done
  python3 -c "import yaml" 2>/dev/null || _missing="${_missing} python3-yaml"
  if [ -n "${_missing}" ]; then log_error "필수 도구 없음:${_missing} — discovery 이미지를 확인하세요"; exit 1; fi
  DISCOVERY_TEMPLATE_REVISION=$(cat "$0" "${TEMPLATES_DIR}"/* | sha1sum | cut -d' ' -f1)
  export DISCOVERY_TEMPLATE_REVISION
  if ! validate_enabled_engines; then exit 1; fi
  print_separator
  log_info "🔍 DB Auto-Discovery 시작"
  log_info "네임스페이스: ${NAMESPACE}"
  log_info "자동 정리: ${AUTO_CLEANUP}"
  log_info "기본 레플리카: ${DEFAULT_REPLICAS}"
  log_info "활성 엔진: ${ENABLED_ENGINES:-전체(기본, ${_VALID_ENGINE_TOKENS})}"
  print_separator

  # kubectl 연결 확인 — cluster-info 는 kube-system Service 를 조회하므로 db-monitoring
  #   Role(ClusterRole 아님)만 부여된 discovery SA 로는 권한부족 종료된다. 부여된 네임스페이스
  #   읽기(configmaps get/list)로 연결+권한을 함께 확인한다(검증/일반 모드 공통 진입 보장).
  if ! kubectl get configmaps -n "${NAMESPACE}" >/dev/null 2>&1; then
    log_error "kubectl 연결 또는 네임스페이스(${NAMESPACE}) 읽기 권한 실패 — kubeconfig/RBAC(db-discovery-role)를 확인하세요."
    exit 1
  fi

  # 설정 파일에서 계정/리전 목록 읽기
  if [ ! -f "${CONFIG_FILE}" ]; then
    log_error "설정 파일 없음: ${CONFIG_FILE}"
    exit 1
  fi

  # Python/yq를 사용하여 YAML 파싱 (계정 목록 추출)
  local accounts_json
  accounts_json=$(cat "${CONFIG_FILE}" | python3 -c "
import sys, yaml, json
config = yaml.safe_load(sys.stdin)
print(json.dumps(config.get('accounts', [])))
" 2>/dev/null)

  if [ -z "${accounts_json}" ] || [ "${accounts_json}" = "[]" ]; then
    log_error "설정에 계정 정보가 없습니다."
    exit 1
  fi

  local account_count
  account_count=$(echo "${accounts_json}" | jq 'length')
  log_info "대상 계정 수: ${account_count}"

  # [검증 전용 모드] DB 접속·배포 없이 AWS describe 접근성만 확인하고 종료.
  #   CronJob 활성화 전 1회성 게이트(deploy.sh deploy_auto_discovery 가 Job 으로 실행).
  if [ "${DISCOVERY_VALIDATE_ONLY:-false}" = "true" ]; then
    if validate_discovery_access "${accounts_json}"; then
      exit 0
    else
      exit 1
    fi
  fi

  # 각 계정/리전에 대해 탐색 실행
  echo "${accounts_json}" | jq -c '.[]' | while read -r account; do
    local account_id=$(echo "${account}" | jq -r '.account_id')
    local role_arn=$(echo "${account}" | jq -r '.role_arn // empty')
    local description=$(echo "${account}" | jq -r '.description // "N/A"')
    if ! ACCOUNT_EXCLUDED_IDENTIFIERS=$(echo "${account}" | jq -er '
        (.excluded_identifiers // []) |
        if type == "array" and all(.[]; type == "string" and test("^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$"))
        then join("\n") else error("excluded_identifiers must be database identifier strings") end'); then
      log_error "계정 ${account_id}: excluded_identifiers 형식이 올바르지 않습니다."
      touch "$ERROR_FLAG_FILE"
      continue
    fi
    export ACCOUNT_EXCLUDED_IDENTIFIERS
    # ⑤ regions 배열 검증 — 비어있지 않은 배열이 아니면 해당 계정 스킵(describe 0회 '빈 성공' 방지).
    local _regions_ok
    _regions_ok=$(echo "${account}" | jq -r 'if (.regions|type)=="array" and ((.regions|length)>0) then "ok" else "bad" end' 2>/dev/null)
    if [ "${_regions_ok}" != "ok" ]; then
      log_error "계정 ${account_id}: regions 가 비어있지 않은 배열이 아닙니다(설정 오류) — 스킵."
      continue
    fi
    local regions=$(echo "${account}" | jq -r '.regions[]')

    print_separator
    log_info "📋 계정 처리: ${account_id} (${description})"

    # 크로스 계정인 경우 AssumeRole
    if [ -n "${role_arn}" ]; then
      if ! assume_role "${role_arn}"; then
        log_error "계정 ${account_id}에 대한 AssumeRole 실패, 스킵합니다."
        continue
      fi
    fi

    # 각 리전에 대해 모든 엔진 탐색
    for region in ${regions}; do
      log_info "🌏 리전 처리: ${region}"
      echo "---------------------------------------------------------------------"

      # 모든 DB 엔진 탐색 (ENABLED_ENGINES 로 엔진별 on/off, 기본은 전체 활성)
      if engine_enabled mysql; then
        discover_aurora_mysql "${region}" "${account_id}"
        discover_rds_mysql "${region}" "${account_id}"
      else
        log_debug "  mysql 엔진 비활성화(ENABLED_ENGINES) — 탐색 스킵"
      fi
      if engine_enabled postgresql; then
        discover_aurora_postgresql "${region}" "${account_id}"
        discover_rds_postgresql "${region}" "${account_id}"
      else
        log_debug "  postgresql 엔진 비활성화(ENABLED_ENGINES) — 탐색 스킵"
      fi
      if engine_enabled sqlserver; then
        discover_rds_sqlserver "${region}" "${account_id}"
      else
        log_debug "  sqlserver 엔진 비활성화(ENABLED_ENGINES) — 탐색 스킵"
      fi
      if engine_enabled redis; then
        discover_elasticache "${region}" "${account_id}"
      else
        log_debug "  redis 엔진 비활성화(ENABLED_ENGINES) — 탐색 스킵"
      fi
      if engine_enabled dynamodb; then
        discover_dynamodb "${region}" "${account_id}"
      else
        log_debug "  dynamodb 엔진 비활성화(ENABLED_ENGINES) — 탐색 스킵"
      fi
    done

    # AssumeRole 해제
    if [ -n "${role_arn}" ]; then
      clear_assumed_role
    fi
  done

  # 고아 Exporter 정리
  cleanup_orphan_exporters
  cleanup_orphan_pdbs || true

  # 자격증명 비밀이 없어 건너뛴 DB (오류 아님)
  publish_waiting_databases

  # 최종 결과 출력
  print_separator
  log_info "DB Auto-Discovery 처리 종료"
  # 서브셸 카운터를 성공 건수로 표시하지 않습니다. 실제 리소스 상태를 출력합니다.
  log_info "자동 등록 수집기 목록 (이전 실행에서 등록한 수집기 포함):"
  if ! kubectl get deployments -n "${NAMESPACE}" -l managed-by=auto-discovery; then
    log_error "수집기 상태 조회 실패"
    touch "$ERROR_FLAG_FILE"
  fi
  print_separator

  # 오류가 있으면 비정상 종료
  # NEW-C-2: ERROR_COUNT는 서브셸에서 증가해 부모 셸에 0으로 보일 수 있으므로,
  #   파일 플래그(서브셸에서 touch)도 함께 확인하여 배포 실패를 놓치지 않는다.
  #   이렇게 해야 CronJob이 실패를 Failed로 인지하고 backoffLimit 재시도가 동작한다.
  if [ "${ERROR_COUNT}" -gt 0 ] || [ -f "$ERROR_FLAG_FILE" ]; then
    log_warn "일부 오류가 발생했습니다. 상세 로그를 확인하세요."
    log_warn "  배포 상태 확인: kubectl get deployments -n ${NAMESPACE} -l managed-by=auto-discovery"
    rm -f "$ERROR_FLAG_FILE" 2>/dev/null || true
    exit 1
  fi

  rm -f "$ERROR_FLAG_FILE" 2>/dev/null || true
  exit 0
}

# =============================================================================
# 스크립트 실행
# =============================================================================
main "$@"
