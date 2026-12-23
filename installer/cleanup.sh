#!/bin/bash
# =============================================================================
# AWS DB Monitoring Platform - Cleanup Script
# AWS DB 모니터링 플랫폼 - 정리(삭제) 스크립트
# =============================================================================
#
# Removes all resources created by deploy.sh in reverse order.
# deploy.sh에서 생성한 모든 리소스를 역순으로 삭제합니다.
#
# Usage / 사용법:
#   chmod +x cleanup.sh
#   ./cleanup.sh                  # Interactive: confirms each step
#   ./cleanup.sh --force          # Non-interactive: deletes everything
#   ./cleanup.sh --keep-data      # Keep AMP workspace (preserves metric history)
#   ./cleanup.sh --dry-run        # Show what would be deleted, don't delete
#
# WARNING: This is destructive! All monitoring data will be lost unless --keep-data.
# 경고: 이 작업은 되돌릴 수 없습니다! --keep-data 없이 실행하면 모니터링 데이터가 삭제됩니다.
#
# =============================================================================

set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ai-agent/setup/trigger-cleanup-guard.sh"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ai-agent/setup/daily-cleanup-guard.sh"

# =============================================================================
# Constants & Globals
# =============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="${SCRIPT_DIR}/config.yaml"
GENERATED_DIR="${SCRIPT_DIR}/.generated"
LOG_FILE="${SCRIPT_DIR}/cleanup-$(date +%Y%m%d-%H%M%S).log"
NAMESPACE="db-monitoring"

# Command-line flags
FORCE=false
KEEP_DATA=false
DRY_RUN=false
DELETE_REUSED=false  # R7-DEP-012: 재사용(기존) AMP/AMG 를 삭제하려면 명시
SKIP_FINGERPRINT_CHECK=false  # B8-L01: fingerprint 부재 시 삭제를 계속하려면 명시
EKS_CLEANUP_RESULT="보존"
CLEANUP_FAILURES=0

# =============================================================================
# Color Output / 컬러 출력
# =============================================================================
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

log_info()    { echo -e "${GREEN}[INFO]${NC} $1" | tee -a "$LOG_FILE"; }
log_warn()    { echo -e "${YELLOW}[WARN]${NC} $1" | tee -a "$LOG_FILE"; }
log_error()   { echo -e "${RED}[ERROR]${NC} $1" | tee -a "$LOG_FILE"; }
log_step()    { echo -e "${BLUE}[STEP]${NC} $1" | tee -a "$LOG_FILE"; }
log_detail()  { echo -e "${CYAN}  →${NC} $1" | tee -a "$LOG_FILE"; }
log_skip()    { echo -e "${YELLOW}  ⊘${NC} $1" | tee -a "$LOG_FILE"; }

print_banner() {
    echo -e "${RED}"
    echo "╔══════════════════════════════════════════════════════════════╗"
    echo "║       AWS DB Monitoring Platform - CLEANUP                   ║"
    echo "║       AWS DB 모니터링 플랫폼 - 리소스 정리                    ║"
    echo "╚══════════════════════════════════════════════════════════════╝"
    echo -e "${NC}"
}

# =============================================================================
# Parse Command-Line Arguments / 명령행 인수 파싱
# =============================================================================
parse_args() {
    while [[ $# -gt 0 ]]; do
        case $1 in
            --force|-f)    FORCE=true; shift ;;
            --keep-data)   KEEP_DATA=true; shift ;;
            --dry-run)     DRY_RUN=true; shift ;;
            --delete-reused) DELETE_REUSED=true; shift ;;  # R7-DEP-012
            --skip-fingerprint-check) SKIP_FINGERPRINT_CHECK=true; shift ;;  # B8-L01
            --config)      CONFIG_FILE="$2"; shift 2 ;;
            --help|-h)
                echo "Usage: $0 [OPTIONS]"
                echo ""
                echo "Options:"
                echo "  --force, -f   Skip all confirmation prompts"
                echo "  --keep-data   Keep AMP workspace (preserves metric history)"
                echo "  --dry-run     Show what would be deleted without deleting"
                echo "  --skip-fingerprint-check  Allow cleanup when .generated/deploy-fingerprint is absent (B8-L01)"
                echo "  --config FILE Use alternate config file"
                echo "  --help        Show this help message"
                exit 0
                ;;
            *) log_error "Unknown option: $1"; exit 1 ;;
        esac
    done
}

# =============================================================================
# Confirmation Helper / 확인 헬퍼
# =============================================================================
confirm() {
    local message="$1"
    if [[ "$FORCE" == "true" ]]; then
        return 0
    fi
    if [[ -t 0 ]]; then echo -en "${YELLOW}${message} [y/N]: ${NC}"; fi
    read -r response
    [[ "$response" =~ ^[Yy]$ ]]
}

# Dry-run wrapper: logs what would happen, skips if --dry-run
# 드라이런 래퍼: 실행할 내용을 로그에 기록, --dry-run이면 건너뜀
run_or_dry() {
    if [[ "$DRY_RUN" == "true" ]]; then
        log_detail "[DRY-RUN] Would execute: $*"
        return 0
    fi
    local output code
    if output=$("$@" 2>&1); then
        [[ -z "$output" ]] || printf '%s\n' "$output"
        return 0
    else
        code=$?
    fi
    case "$output" in
        *NoSuchEntity*|*ResourceNotFoundException*|*InvalidPermission.NotFound*|*InvalidSecurityGroupRuleId.NotFound*|*InvalidGroup.NotFound*|*"release: not found"*)
            log_skip "이미 없는 리소스: $*"
            return 0 ;;
    esac
    CLEANUP_FAILURES=$((CLEANUP_FAILURES + 1))
    log_error "정리 명령 실패 (exit ${code}): $*"
    [[ -z "$output" ]] || printf '%s\n' "$output"
    return "$code"
}

aws_lookup_or_gone() {
    local output
    if output=$("$@" 2>&1); then
        printf '%s\n' "$output"
    elif [[ "$output" == *ResourceNotFoundException* || "$output" == *NoSuchEntity* ||
            "$output" == *InvalidVpcPeeringConnectionID.NotFound* ]]; then
        printf 'DELETED\n'
    else
        log_error "리소스 상태 조회 실패: ${output}" >&2
        return 1
    fi
}

# =============================================================================
# Load Configuration / 설정 로드
# =============================================================================
load_config() {
    log_step "Loading configuration / 설정 로드 중..."

    if [[ ! -f "$CONFIG_FILE" ]]; then
        log_error "Config file not found: ${CONFIG_FILE}"
        exit 1
    fi

    # Check for yq
    if ! command -v yq &>/dev/null; then
        log_error "yq is required but not installed. Cannot parse config."
        exit 1
    fi

    PROJECT_NAME=$(yq '.project_name' "$CONFIG_FILE")
    AWS_REGION=$(yq '.aws_region' "$CONFIG_FILE")
    AWS_ACCOUNT_ID=$(yq '.aws_account_id' "$CONFIG_FILE")
    EKS_CLUSTER_NAME=$(yq '.eks.cluster_name' "$CONFIG_FILE")
    EKS_VPC_ID=$(yq '.eks.vpc_id' "$CONFIG_FILE")
    AMP_WORKSPACE_NAME=$(yq '.amp.workspace_name' "$CONFIG_FILE")
    AMG_WORKSPACE_NAME=$(yq '.grafana.workspace_name' "$CONFIG_FILE")
    ALERTING_ENABLED=$(yq '.alerting.enabled' "$CONFIG_FILE")
    SNS_TOPIC_NAME=$(yq '.alerting.sns_topic_name' "$CONFIG_FILE")
    CREATE_VPC_PEERING=$(yq '.network.create_vpc_peering' "$CONFIG_FILE")

    # Try to load saved resource IDs from deployment
    if [[ -f "${GENERATED_DIR}/amp-workspace-id" ]]; then
        AMP_WORKSPACE_ID=$(cat "${GENERATED_DIR}/amp-workspace-id")
    else
        AMP_WORKSPACE_ID=""
    fi

    if [[ -f "${GENERATED_DIR}/amg-workspace-id" ]]; then
        AMG_WORKSPACE_ID=$(cat "${GENERATED_DIR}/amg-workspace-id")
    else
        AMG_WORKSPACE_ID=""
    fi

    # BACKEND-EKS-1: 배포한 백엔드 (deploy.sh 와 같은 규칙). eks 면 AMP·AMG 를 이름으로 찾아 지우지 않는다
    BACKEND=$(yq '.backend.type // ""' "$CONFIG_FILE")
    # AMP-MIRROR-1: eks 백엔드가 지표 미러로 쓴 워크스페이스(.generated/amp-mirror). managed 배포 흔적으로 읽지 않는다.
    AMP_MIRROR_ID=""
    if [[ -s "${GENERATED_DIR}/amp-mirror" ]]; then
        AMP_MIRROR_ID=$(cat "${GENERATED_DIR}/amp-mirror")
        [[ "$AMP_MIRROR_ID" == "$AMP_WORKSPACE_ID" ]] || AMP_MIRROR_ID=""
    fi
    if [[ -f "${GENERATED_DIR}/grafana-eks" ]]; then
        BACKEND=eks
    elif [[ -z "$BACKEND" || "$BACKEND" == "null" ]] && [[ -n "$AMP_MIRROR_ID" ]]; then
        BACKEND=eks
    elif [[ -z "$BACKEND" || "$BACKEND" == "null" ]]; then
        if [[ -n "$AMP_WORKSPACE_ID" || -n "$(yq '.amp.existing_workspace_id // ""' "$CONFIG_FILE")" ]]; then BACKEND=managed; else BACKEND=eks; fi
    fi

    log_info "Configuration loaded / 설정 로드 완료"

    # R7-DEP-021: 배포 fingerprint 와 현재 --config 의 account/region/project/EKS 가 일치하는지 검증
    #   (다른 배포의 공용 상태로 엉뚱한 자원을 삭제하는 것을 방지)
    local _fp="${GENERATED_DIR}/deploy-fingerprint"
    if [[ -f "$_fp" ]]; then
        local _cur="${AWS_ACCOUNT_ID}|${AWS_REGION}|${PROJECT_NAME}|${EKS_CLUSTER_NAME}"
        local _saved; _saved="$(cat "$_fp")"
        if [[ "$_cur" != "$_saved" ]]; then
            log_error "배포 fingerprint 불일치 — 현재 설정이 .generated 상태와 다릅니다. 교차 삭제 위험으로 중단합니다."
            log_error "  saved : ${_saved}"
            log_error "  config: ${_cur}"
            log_error "  올바른 --config 를 전달하거나 해당 배포 디렉토리에서 실행하세요."
            exit 1
        fi
    else
        # B8-L01: fingerprint 가 없으면 교차 삭제 방지 장치가 사라지므로 기본 중단한다.
        #   새 클론/CloudShell 재생성/.generated 유실 시 엉뚱한 배포의 자원을 삭제하는 것을 막는다.
        #   의도적으로 계속하려면 --skip-fingerprint-check 로 명시(식별자 재확인 출력).
        if [[ "${SKIP_FINGERPRINT_CHECK}" == "true" ]]; then
            log_warn "deploy-fingerprint 없음 — --skip-fingerprint-check 로 검증을 건너뜁니다. 삭제 대상 식별자를 확인하세요:"
            log_warn "  account=${AWS_ACCOUNT_ID} region=${AWS_REGION} project=${PROJECT_NAME} eks=${EKS_CLUSTER_NAME}"
        else
            log_error "deploy-fingerprint 없음 — 교차 삭제 방지를 위해 중단합니다. 올바른 --config/배포 디렉토리에서 실행하거나, 확인 후 --skip-fingerprint-check 로 우회하세요."
            exit 1
        fi
    fi
}


# =============================================================================
# R7-DEP-011: 지정 EKS 전용 kubeconfig 로 고정 (현재 context 오염 방지)
#   모든 kubectl/helm 호출이 config 에 지정된 EKS 클러스터만 대상으로 하도록
#   전용 KUBECONFIG 파일을 생성하고 export 한다. 불일치/실패 시 중단.
# =============================================================================
pin_kube_context() {
    log_step "Pinning kubeconfig to target EKS / 대상 EKS 로 kubeconfig 고정 중..."
    # 클러스터 존재 확인 (없으면 K8s 정리는 건너뛰되 AWS 자원 정리는 계속)
    local lookup
    if ! lookup=$(aws eks describe-cluster --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION" 2>&1); then
        if [[ "$lookup" == *ResourceNotFoundException* ]]; then
            log_warn "EKS 클러스터 '${EKS_CLUSTER_NAME}' 를 찾을 수 없습니다. Kubernetes 리소스 정리를 건너뜁니다."
            KUBE_PINNED=false
            return 0
        fi
        log_error "EKS 조회 실패 — 리소스가 없는 것으로 처리하지 않습니다: ${lookup}"
        return 1
    fi
    local _kc="${GENERATED_DIR}/cleanup-kubeconfig"
    mkdir -p "${GENERATED_DIR}"
    rm -f "$_kc"
    if ! KUBECONFIG="$_kc" aws eks update-kubeconfig             --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION" --alias cleanup-target &>/dev/null; then
        log_error "update-kubeconfig 실패 — kube-context 를 고정할 수 없어 중단합니다."
        exit 1
    fi
    export KUBECONFIG="$_kc"
    # 검증: 현재 server 가 지정 클러스터 endpoint 와 일치하는지
    local _want _got
    _want=$(aws eks describe-cluster --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION" --query 'cluster.endpoint' --output text 2>/dev/null)
    _got=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null || echo "")
    if [[ -z "$_want" || "$_want" != "$_got" ]]; then
        log_error "kube-context endpoint 불일치 — 지정 EKS 가 아닌 클러스터로 판단되어 중단합니다."
        log_error "  want=${_want} got=${_got}"
        exit 1
    fi
    KUBE_PINNED=true

    _trigger_claims="$(kubectl get pvc -A -l app=ai-trigger -o name)" || {
        echo "ERROR: Cannot verify trigger journal absence; cleanup blocked." >&2; exit 1;
    }
    if [ -n "${_trigger_claims}" ]; then
        echo "ERROR: Trigger PVC exists. Manual stop/archive/decommission required; no automatic journal deletion." >&2
        exit 1
    fi

    _daily_claims="$(kubectl get pvc -A -l app=ai-daily -o name)" || {
        echo "ERROR: Cannot verify daily journal absence; cleanup blocked." >&2; exit 1;
    }
    if [ -n "${_daily_claims}" ]; then
        echo "ERROR: Daily PVC exists. Manual stop/archive/decommission required; no automatic journal deletion." >&2
        exit 1
    fi

    # 일일 보고 수집기 상태(outbox·기준선 색인, /state/daily-reporting.db)도 같은 규칙으로 지킨다.
    # cleanup_prometheus 의 delete pvc --all 과 네임스페이스 삭제가 이 PVC 를 지우기 전에 멈춘다.
    _reporting_claims="$(kubectl get pvc -A -l app=ai-daily-reporting -o name)" || {
        echo "ERROR: Cannot verify daily reporting state absence; cleanup blocked." >&2; exit 1;
    }
    if [ -n "${_reporting_claims}" ]; then
        echo "ERROR: Daily reporting PVC exists (${_reporting_claims}). Scale deployment/ai-daily-reporting to 0, archive /state/daily-reporting.db and the S3 prefix daily-reporting/, then delete the PVC manually; no automatic state deletion." >&2
        exit 1
    fi

    log_info "kubeconfig 고정 완료 (전용 KUBECONFIG=${_kc})"
}

# =============================================================================
# Step 1: Remove Alerting / 알림 삭제
# =============================================================================
cleanup_alerting() {
    if [[ "$ALERTING_ENABLED" != "true" ]]; then
        log_skip "Alerting was not enabled, skipping / 알림이 비활성화 상태, 건너뜀"
        return
    fi

    log_step "Removing alerting configuration / 알림 설정 삭제 중..."

    # Remove AMP alert rules
    # AMP-MIRROR-1: 지표 미러에는 규칙·Alertmanager 를 싣지 않았다 — 그 워크스페이스의 규칙은 건드리지 않는다
    if [[ -n "$AMP_WORKSPACE_ID" && -z "${AMP_MIRROR_ID:-}" ]]; then
        log_detail "Removing AMP alert rules..."
        # S-4: 생성되는 모든 AMP rule namespace 삭제 (rules/recording/engine-alerts)
        for _rgns in "db-monitoring-rules" "db-monitoring-recording" "db-monitoring-engine-alerts"; do
            run_or_dry aws amp delete-rule-groups-namespace \
                --workspace-id "$AMP_WORKSPACE_ID" \
                --name "$_rgns" \
                --region "$AWS_REGION" 2>/dev/null || true
        done

        log_detail "Removing AMP alert manager definition..."
        run_or_dry aws amp delete-alert-manager-definition \
            --workspace-id "$AMP_WORKSPACE_ID" \
            --region "$AWS_REGION" 2>/dev/null || true
    fi

    # Delete SNS topic and subscriptions
    local sns_topic_arn
    if [[ -f "${GENERATED_DIR}/sns-topic-arn" ]]; then
        sns_topic_arn=$(cat "${GENERATED_DIR}/sns-topic-arn")
    else
        sns_topic_arn=$(aws sns list-topics --region "$AWS_REGION" \
            --query "Topics[?TopicArn=='arn:aws:sns:${AWS_REGION}:${AWS_ACCOUNT_ID}:${SNS_TOPIC_NAME}'].TopicArn" \
            --output text 2>/dev/null || true)
    fi

    if [[ -n "$sns_topic_arn" && "$sns_topic_arn" != "None" ]]; then
        log_detail "Deleting SNS topic: ${sns_topic_arn}"

        # Remove all subscriptions first
        local subs
        subs=$(aws sns list-subscriptions-by-topic \
            --topic-arn "$sns_topic_arn" \
            --region "$AWS_REGION" \
            --query 'Subscriptions[].SubscriptionArn' \
            --output text 2>/dev/null || true)

        for sub_arn in $subs; do
            [[ "$sub_arn" == "PendingConfirmation" ]] && continue
            run_or_dry aws sns unsubscribe \
                --subscription-arn "$sub_arn" \
                --region "$AWS_REGION" 2>/dev/null || true
        done

        run_or_dry aws sns delete-topic \
            --topic-arn "$sns_topic_arn" \
            --region "$AWS_REGION"
    fi

    log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) 알림 설정 지울 예정" || echo "Alerting removed / 알림 설정 삭제 완료")"
}

# =============================================================================
# Step 2: Remove Exporters & Prometheus / 익스포터 및 Prometheus 삭제
# =============================================================================
cleanup_exporters() {
    log_step "Removing database exporters / 데이터베이스 익스포터 삭제 중..."

    # R7-DEP-011: 고정된 kube-context 가 없으면 K8s 정리 건너뜀
    if [[ "${KUBE_PINNED:-false}" != "true" ]]; then
        log_warn "지정 EKS 로 kube-context 가 고정되지 않아 Kubernetes 리소스 정리를 건너뜁니다."
        return
    fi

    # Delete all resources in the monitoring namespace
    # 모니터링 네임스페이스의 모든 리소스 삭제

    # MySQL exporters
    local mysql_count
    mysql_count=$(yq '.databases.aurora_mysql | length' "$CONFIG_FILE")
    for ((i=0; i<mysql_count; i++)); do
        local name
        name=$(yq ".databases.aurora_mysql[${i}].name" "$CONFIG_FILE")
        log_detail "Removing MySQL exporter: ${name}"
        run_or_dry kubectl delete deployment "mysql-exporter-${name}" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete service "mysql-exporter-${name}" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete secret "mysql-${name}-credentials" -n "$NAMESPACE" --ignore-not-found
    done

    # PostgreSQL exporters
    local pg_count
    pg_count=$(yq '.databases.aurora_postgresql | length' "$CONFIG_FILE")
    for ((i=0; i<pg_count; i++)); do
        local name
        name=$(yq ".databases.aurora_postgresql[${i}].name" "$CONFIG_FILE")
        log_detail "Removing PostgreSQL exporter: ${name}"
        run_or_dry kubectl delete deployment "pg-exporter-${name}" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete service "pg-exporter-${name}" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete secret "pg-${name}-credentials" -n "$NAMESPACE" --ignore-not-found
    done

    # SQL Server exporters
    local mssql_count
    mssql_count=$(yq '.databases.rds_sqlserver | length' "$CONFIG_FILE")
    for ((i=0; i<mssql_count; i++)); do
        local name
        name=$(yq ".databases.rds_sqlserver[${i}].name" "$CONFIG_FILE")
        log_detail "Removing SQL Server exporter: ${name}"
        run_or_dry kubectl delete deployment "mssql-exporter-${name}" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete service "mssql-exporter-${name}" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete secret "mssql-${name}-credentials" -n "$NAMESPACE" --ignore-not-found
    done

    # Redis exporters
    local redis_count
    redis_count=$(yq '.databases.elasticache_redis | length' "$CONFIG_FILE")
    for ((i=0; i<redis_count; i++)); do
        local name
        name=$(yq ".databases.elasticache_redis[${i}].name" "$CONFIG_FILE")
        log_detail "Removing Redis exporter: ${name}"
        run_or_dry kubectl delete deployment "redis-exporter-${name}" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete service "redis-exporter-${name}" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete secret "redis-${name}-credentials" -n "$NAMESPACE" --ignore-not-found
    done

    # DynamoDB CloudWatch exporter
    local dynamo_count
    dynamo_count=$(yq '.databases.dynamodb | length' "$CONFIG_FILE")
    if [[ $dynamo_count -gt 0 ]]; then
        log_detail "Removing DynamoDB CloudWatch exporter"
        run_or_dry kubectl delete deployment "cloudwatch-exporter-dynamodb" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete service "cloudwatch-exporter-dynamodb" -n "$NAMESPACE" --ignore-not-found
        run_or_dry kubectl delete configmap "cloudwatch-exporter-config" -n "$NAMESPACE" --ignore-not-found
    fi

    log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) 익스포터 지울 예정" || echo "Exporters removed / 익스포터 삭제 완료")"
}

# =============================================================================
# 일일 파라미터·스키마 변경 보고 수집기 (deploy.sh deploy_daily_reporting 이 만든 것)
#   Deployment·ServiceAccount·ConfigMap 은 app=ai-daily-reporting 라벨일 때만, IAM 역할·정책은
#   Project/ManagedBy 태그가 이 설치와 같을 때만 지운다. 상태 PVC 는 pin_kube_context 가 먼저 막는다.
#   S3 버킷(스냅샷)·KMS 키·기본 보고 토픽(구독)은 지우지 않고 삭제 명령만 안내한다.
# =============================================================================
DAILY_REPORTING_NAME="ai-daily-reporting"
DAILY_REPORTING_RETAINED=""

_daily_reporting_tagged() {
    local project managed
    project=$("$@" --query "Tags[?Key=='Project'].Value | [0]" --output text 2>/dev/null) || return 1
    managed=$("$@" --query "Tags[?Key=='ManagedBy'].Value | [0]" --output text 2>/dev/null) || return 1
    [[ "$project" == "$PROJECT_NAME" && "$managed" == "db-monitoring-platform" ]]
}

_cleanup_daily_reporting_k8s() {
    local ref label
    for ref in "deployment/${DAILY_REPORTING_NAME}" "serviceaccount/${DAILY_REPORTING_NAME}" "configmap/${DAILY_REPORTING_NAME}-config"; do
        if ! label=$(kubectl get "$ref" -n "$NAMESPACE" -o jsonpath='{.metadata.labels.app}' 2>&1); then
            case "$label" in
                *NotFound*|*"not found"*) continue ;;
            esac
            CLEANUP_FAILURES=$((CLEANUP_FAILURES + 1))
            log_error "일일 보고 수집기 리소스 조회 실패(삭제하지 않음): ${ref}: ${label}"
            continue
        fi
        if [[ "$label" != "$DAILY_REPORTING_NAME" ]]; then
            log_skip "보존(app=${DAILY_REPORTING_NAME} 라벨 없음): ${ref}"
            continue
        fi
        log_detail "Deleting ${ref}"
        run_or_dry kubectl delete "$ref" -n "$NAMESPACE" --ignore-not-found || true
    done
}

_cleanup_daily_reporting_iam() {
    local role="${PROJECT_NAME}-${EKS_CLUSTER_NAME}-daily-reporting-role"
    local policy_arn="arn:aws:iam::${AWS_ACCOUNT_ID}:policy/${PROJECT_NAME}-${EKS_CLUSTER_NAME}-daily-reporting-policy"
    local out version
    if out=$(aws iam get-policy --policy-arn "$policy_arn" --query 'Policy.Arn' --output text 2>&1); then
        if _daily_reporting_tagged aws iam list-policy-tags --policy-arn "$policy_arn"; then
            run_or_dry aws iam detach-role-policy --role-name "$role" --policy-arn "$policy_arn" || true
            for version in $(aws iam list-policy-versions --policy-arn "$policy_arn" \
                    --query 'Versions[?!IsDefaultVersion].VersionId' --output text 2>/dev/null); do
                run_or_dry aws iam delete-policy-version --policy-arn "$policy_arn" --version-id "$version" || true
            done
            log_detail "Deleting policy: ${policy_arn}"
            run_or_dry aws iam delete-policy --policy-arn "$policy_arn" || true
        else
            log_skip "IAM 정책 보존(이 설치 태그 없음): ${policy_arn}"
        fi
    elif [[ "$out" != *NoSuchEntity* ]]; then
        CLEANUP_FAILURES=$((CLEANUP_FAILURES + 1))
        log_error "일일 보고 IAM 정책 조회 실패(삭제하지 않음): ${out:0:300}"
    fi
    if out=$(aws iam get-role --role-name "$role" --query 'Role.Arn' --output text 2>&1); then
        if _daily_reporting_tagged aws iam list-role-tags --role-name "$role"; then
            log_detail "Deleting role: ${role}"
            run_or_dry aws iam delete-role --role-name "$role" || true
        else
            log_skip "IAM 역할 보존(이 설치 태그 없음): ${role}"
        fi
    elif [[ "$out" != *NoSuchEntity* ]]; then
        CLEANUP_FAILURES=$((CLEANUP_FAILURES + 1))
        log_error "일일 보고 IAM 역할 조회 실패(삭제하지 않음): ${out:0:300}"
    fi
}

cleanup_daily_reporting() {
    log_step "Removing daily reporting collector / 일일 보고 수집기 삭제 중..."
    if [[ "${KUBE_PINNED:-false}" == "true" ]]; then
        _cleanup_daily_reporting_k8s
    else
        log_warn "kube-context 미고정: 일일 보고 수집기 Kubernetes 리소스 정리를 건너뜁니다."
    fi
    _cleanup_daily_reporting_iam

    local bucket="${PROJECT_NAME}-daily-${AWS_ACCOUNT_ID}-${AWS_REGION}"
    local kms_alias="alias/${PROJECT_NAME}-daily-reporting"
    local topic="arn:aws:sns:${AWS_REGION}:${AWS_ACCOUNT_ID}:${PROJECT_NAME}-daily-report"
    DAILY_REPORTING_RETAINED="S3 ${bucket}, KMS ${kms_alias}, SNS ${topic}"
    log_warn "일일 보고 스냅샷·암호화 키·보고 토픽은 지우지 않습니다(있으면 보존): ${DAILY_REPORTING_RETAINED}"
    log_warn "  필요 없음을 확인한 뒤 직접 지우는 순서: (1) S3 버킷은 버전 관리 중이므로 모든 객체 버전·삭제 마커를 지운 뒤"
    log_warn "      aws s3api delete-bucket --bucket ${bucket} --region ${AWS_REGION}"
    log_warn "  (2) 버킷을 지운 뒤에만 KMS 키 삭제 예약(그 전에는 스냅샷을 읽을 수 없게 됨):"
    log_warn "      aws kms schedule-key-deletion --key-id \$(aws kms describe-key --key-id ${kms_alias} --region ${AWS_REGION} --query KeyMetadata.KeyId --output text) --pending-window-in-days 30 --region ${AWS_REGION}"
    log_warn "      aws kms delete-alias --alias-name ${kms_alias} --region ${AWS_REGION}"
    log_warn "  (3) 보고 토픽(구독자 포함): aws sns delete-topic --topic-arn ${topic} --region ${AWS_REGION}"
}

# 설치 콘솔 [일일 보고 수집기 이미지 준비]가 만든 저장소만 (cleanup_discovery_image 와 같은 소유 표시)
cleanup_daily_reporting_image() {
    local repo="${PROJECT_NAME}/daily-reporting" arn owner
    arn=$(aws ecr describe-repositories --repository-names "$repo" --region "$AWS_REGION" \
        --query 'repositories[0].repositoryArn' --output text 2>/dev/null) || return 0
    [[ -n "$arn" && "$arn" != "None" ]] || return 0
    owner=$(aws ecr list-tags-for-resource --resource-arn "$arn" --region "$AWS_REGION" \
        --query "tags[?Key=='ManagedBy'].Value | [0]" --output text 2>/dev/null) || owner=""
    if [[ "$owner" != "dbmon-console" ]] || [[ "$(aws ecr list-tags-for-resource --resource-arn "$arn" --region "$AWS_REGION" \
            --query "tags[?Key=='Project'].Value | [0]" --output text 2>/dev/null)" != "$PROJECT_NAME" ]]; then
        log_skip "일일 보고 수집기 이미지 저장소 보존(이 설치가 만든 표시 없음): ${repo}"
        return 0
    fi
    log_step "Removing daily reporting image repository / 일일 보고 수집기 이미지 저장소 삭제 중: ${repo}"
    run_or_dry aws ecr delete-repository --repository-name "$repo" --region "$AWS_REGION" --force || true
}

cleanup_prometheus() {
    log_step "Removing Prometheus / Prometheus 삭제 중..."

    if [[ "${KUBE_PINNED:-false}" != "true" ]]; then
        log_warn "kube-context 미고정 — Prometheus 삭제 건너뜀"
        return
    fi

    # Uninstall Prometheus Helm release
    log_detail "Uninstalling Prometheus Helm release..."
    run_or_dry helm uninstall prometheus --namespace "$NAMESPACE" 2>/dev/null || true
    # EKS 백엔드의 Grafana (없으면 무시)
    run_or_dry helm uninstall grafana --namespace "$NAMESPACE" 2>/dev/null || true

    # Delete PVCs (persistent volume claims)
    log_detail "Deleting persistent volume claims..."
    run_or_dry kubectl delete pvc --all -n "$NAMESPACE" --ignore-not-found

    # Delete namespace
    log_detail "Deleting namespace: ${NAMESPACE}"
    run_or_dry kubectl delete namespace "$NAMESPACE" --ignore-not-found --timeout=60s

    log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) Prometheus 지울 예정" || echo "Prometheus removed / Prometheus 삭제 완료")"
}

# =============================================================================
# Step 3: Remove Network Configuration / 네트워크 설정 삭제
# =============================================================================
cleanup_network() {
    log_step "Removing network configuration / 네트워크 설정 삭제 중..."

    # Remove security group rules
    local eks_sg=""
    eks_sg=$(aws eks describe-cluster \
        --name "$EKS_CLUSTER_NAME" \
        --region "$AWS_REGION" \
        --query 'cluster.resourcesVpcConfig.clusterSecurityGroupId' \
        --output text 2>/dev/null || true)

    if [[ -f "${GENERATED_DIR}/sg-rules-created" ]]; then
        # deploy.sh 가 직접 추가한 규칙(ID 기록)만 지운다. 배포 전부터 있던 규칙(고객 앱의 DB 접근 등)은 남는다
        while IFS='|' read -r db_sg rid; do
            [[ -z "$db_sg" || -z "$rid" ]] && continue
            log_detail "Removing rule ${rid} from ${db_sg} (added by deploy.sh)"
            run_or_dry aws ec2 revoke-security-group-ingress --group-id "$db_sg" \
                --security-group-rule-ids "$rid" --region "$AWS_REGION" 2>/dev/null || true
        done < "${GENERATED_DIR}/sg-rules-created"
    else
        log_skip "이 설치가 추가한 SG 규칙 기록이 없습니다. 기존 규칙은 보존합니다."
    fi

    # Remove only the exact routes added by this installation.
    if [[ -f "${GENERATED_DIR}/routes-created" ]]; then
        local rt cidr peer current
        while IFS='|' read -r rt cidr peer; do
            [[ -n "$rt" && -n "$cidr" && -n "$peer" ]] || continue
            current=$(aws ec2 describe-route-tables --route-table-ids "$rt" \
                --region "$AWS_REGION" --query "RouteTables[0].Routes[?DestinationCidrBlock=='${cidr}'].VpcPeeringConnectionId | [0]" \
                --output text)
            if [[ "$current" == "$peer" ]]; then
                run_or_dry aws ec2 delete-route --route-table-id "$rt" \
                    --destination-cidr-block "$cidr" --region "$AWS_REGION"
            elif [[ -n "$current" && "$current" != "None" ]]; then
                # 기록된 피어링이 이미 없으면 옛 기록이다 (이전 정리가 지운 뒤 다시 설치한 경우). 지금 경로는
                # 이 기록의 것이 아니므로 건드리지 않고 넘어간다. 피어링이 살아 있는데 경로만 다른 곳을
                # 가리키면 누군가 바꾼 것이므로 멈춘다.
                local recorded
                recorded=$(aws_lookup_or_gone aws ec2 describe-vpc-peering-connections \
                    --vpc-peering-connection-ids "$peer" --region "$AWS_REGION" \
                    --query 'VpcPeeringConnections[0].Status.Code' --output text)
                if [[ "$recorded" == "deleted" || "$recorded" == "DELETED" ]]; then
                    log_skip "옛 경로 기록 건너뜀 (피어링 ${peer} 은 이미 없음): ${rt} ${cidr}"
                    continue
                fi
                log_error "경로가 변경되어 보존합니다: ${rt} ${cidr} (${current})"
                return 1
            fi
        done < "${GENERATED_DIR}/routes-created"
    fi

    # Ownership persists even if the user has since turned peering off.
    if [[ -f "${GENERATED_DIR}/vpc-peering-ids" ]]; then
        log_detail "Removing VPC peering connections..."
        while IFS= read -r peering_id; do
            [[ -z "$peering_id" ]] && continue
            local peer_status
            peer_status=$(aws_lookup_or_gone aws ec2 describe-vpc-peering-connections \
                --vpc-peering-connection-ids "$peering_id" --region "$AWS_REGION" \
                --query 'VpcPeeringConnections[0].Status.Code' --output text)
            if [[ "$peer_status" == "deleted" || "$peer_status" == "DELETED" ]]; then
                log_skip "이미 삭제된 VPC 피어링: ${peering_id}"
                continue
            fi
            log_detail "Deleting VPC peering: ${peering_id}"
            run_or_dry aws ec2 delete-vpc-peering-connection \
                --vpc-peering-connection-id "$peering_id" \
                --region "$AWS_REGION" 2>/dev/null || true
        done < "${GENERATED_DIR}/vpc-peering-ids"
    fi

    log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) 네트워크 설정 지울 예정" || echo "Network configuration removed / 네트워크 설정 삭제 완료")"
}

# =============================================================================
# Step 4: Remove IAM Roles / IAM 역할 삭제
# =============================================================================
cleanup_iam() {
    log_step "Removing IAM roles and policies / IAM 역할 및 정책 삭제 중..."

    local discovery_args=(--account "$AWS_ACCOUNT_ID" --region "$AWS_REGION"
        --project "$PROJECT_NAME" --cluster "$EKS_CLUSTER_NAME" --generated "$GENERATED_DIR")
    [[ "$DRY_RUN" == "true" ]] && discovery_args+=(--dry-run)
    python3 "${SCRIPT_DIR}/scripts/cleanup-discovery-iam.py" "${discovery_args[@]}"

    local prom_role_name="${PROJECT_NAME}-prometheus-role"
    local prom_policy_name="${PROJECT_NAME}-prometheus-policy"
    local prom_policy_arn="arn:aws:iam::${AWS_ACCOUNT_ID}:policy/${prom_policy_name}"

    # Detach policy from role
    log_detail "Detaching policy from role: ${prom_role_name}"
    run_or_dry aws iam detach-role-policy \
        --role-name "$prom_role_name" \
        --policy-arn "$prom_policy_arn" 2>/dev/null || true

    # Delete policy
    log_detail "Deleting policy: ${prom_policy_name}"
    run_or_dry aws iam delete-policy \
        --policy-arn "$prom_policy_arn" 2>/dev/null || true

    # AMP-MIRROR-1: 미러 쓰기 권한(인라인 정책)이 남아 있으면 역할을 지울 수 없다
    if [[ -n "${AMP_MIRROR_ID:-}" ]]; then
        run_or_dry aws iam delete-role-policy --role-name "$prom_role_name" \
            --policy-name amp-mirror-remote-write 2>/dev/null || true
    fi

    # Delete role
    log_detail "Deleting role: ${prom_role_name}"
    run_or_dry aws iam delete-role \
        --role-name "$prom_role_name" 2>/dev/null || true

    # EKS 백엔드 Alertmanager 역할 (SNS 발행)
    local am_role_name="${PROJECT_NAME}-alertmanager-role"
    run_or_dry aws iam delete-role-policy --role-name "$am_role_name" --policy-name sns-publish 2>/dev/null || true
    run_or_dry aws iam delete-role --role-name "$am_role_name" 2>/dev/null || true

    log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) IAM 역할 지울 예정" || echo "IAM roles removed / IAM 역할 삭제 완료")"
}

# =============================================================================
# 자동 발견 이미지 저장소 (콘솔의 "이미지 자동 준비"가 만든 것만)
# =============================================================================
cleanup_discovery_image() {
    local repo="${PROJECT_NAME}/discovery-tools" arn owner
    arn=$(aws ecr describe-repositories --repository-names "$repo" --region "$AWS_REGION" \
        --query 'repositories[0].repositoryArn' --output text 2>/dev/null) || return 0
    [[ -n "$arn" && "$arn" != "None" ]] || return 0
    owner=$(aws ecr list-tags-for-resource --resource-arn "$arn" --region "$AWS_REGION" \
        --query "tags[?Key=='ManagedBy'].Value | [0]" --output text 2>/dev/null) || owner=""
    if [[ "$owner" != "dbmon-console" ]] || [[ "$(aws ecr list-tags-for-resource --resource-arn "$arn" --region "$AWS_REGION" \
            --query "tags[?Key=='Project'].Value | [0]" --output text 2>/dev/null)" != "$PROJECT_NAME" ]]; then
        log_skip "자동 발견 이미지 저장소 보존(이 설치가 만든 표시 없음): ${repo}"
        return 0
    fi
    log_step "Removing auto-discovery image repository / 자동 발견 이미지 저장소 삭제 중: ${repo}"
    run_or_dry aws ecr delete-repository --repository-name "$repo" --region "$AWS_REGION" --force || true
}

# =============================================================================
# Step 5: Remove AMG Workspace / AMG 워크스페이스 삭제
# =============================================================================
cleanup_amg() {
    log_step "Removing Amazon Managed Grafana workspace / AMG 워크스페이스 삭제 중..."

    # R7-DEP-012: 재사용 workspace 보존
    _amg_own=true
    [[ -f "${GENERATED_DIR}/amg-created-by-us" ]] && read -r _amg_own < "${GENERATED_DIR}/amg-created-by-us" || true
    if [[ "${_amg_own:-true}" == "false" && "$DELETE_REUSED" != "true" ]]; then
        log_skip "재사용 workspace — 보존 (--delete-reused 로만 삭제)."
        return
    fi
    if [[ "$BACKEND" == "eks" && -z "$AMG_WORKSPACE_ID" ]]; then
        log_skip "EKS backend — AMG not used / EKS 백엔드는 AMG 를 쓰지 않음"
        return
    fi
    # Try to find workspace ID
    if [[ -z "$AMG_WORKSPACE_ID" ]]; then
        AMG_WORKSPACE_ID=$(aws grafana list-workspaces \
            --region "$AWS_REGION" \
            --query "workspaces[?name=='${AMG_WORKSPACE_NAME}'].id" \
            --output text 2>/dev/null || true)
    fi

    if [[ -n "$AMG_WORKSPACE_ID" && "$AMG_WORKSPACE_ID" != "None" && "$AMG_WORKSPACE_ID" != "null" ]]; then
        local status
        status=$(aws_lookup_or_gone aws grafana describe-workspace \
            --workspace-id "$AMG_WORKSPACE_ID" --region "$AWS_REGION" \
            --query 'workspace.status' --output text)
        if [[ "$status" != "DELETED" && "$status" != "DELETING" ]]; then
            log_detail "Deleting AMG workspace: ${AMG_WORKSPACE_ID}"
            run_or_dry aws grafana delete-workspace \
                --workspace-id "$AMG_WORKSPACE_ID" \
                --region "$AWS_REGION"
        fi

        # Wait for deletion
        if [[ "$DRY_RUN" != "true" ]]; then
            log_detail "AMG 삭제 상태 확인 (최대 20분, 삭제 중인 작업은 계속 기다립니다)..."
            for i in $(seq 1 240); do
                status=$(aws_lookup_or_gone aws grafana describe-workspace \
                    --workspace-id "$AMG_WORKSPACE_ID" \
                    --region "$AWS_REGION" \
                    --query 'workspace.status' \
                    --output text)
                if [[ "$status" == "DELETED" ]]; then break; fi
                if [[ "$status" == "DELETION_FAILED" ]]; then
                    log_error "AMG 삭제 실패: ${AMG_WORKSPACE_ID}. AWS 상태 사유를 확인한 뒤 다시 정리하세요."
                    return 1
                fi
                if (( i % 12 == 0 )); then log_detail "AMG 현재 상태: ${status} — 삭제 완료 대기 중"; fi
                sleep 5
            done
            [[ "$status" == "DELETED" ]] || {
                log_error "AMG 삭제 대기 시간 초과. 배포 기록을 보존했습니다. 같은 프로젝트에서 다시 정리하면 삭제 상태를 이어서 확인합니다."
                return 1
            }
        fi
        log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) AMG 워크스페이스 지울 예정" || echo "AMG workspace deleted / AMG 워크스페이스 삭제 완료")"
    else
        log_skip "AMG workspace not found, skipping / AMG 워크스페이스를 찾을 수 없음, 건너뜀"
    fi
    # Remove only the datasource role recorded by this installation, after the
    # workspace is gone. Also handles a failed create-workspace attempt.
    if [[ -f "${GENERATED_DIR}/amg-role-name" ]]; then
        local role_name role_json role_policy
        role_name=$(cat "${GENERATED_DIR}/amg-role-name")
        [[ "$role_name" == "${PROJECT_NAME}-grafana-role" ]] || {
            log_error "Grafana 역할 소유권 기록이 설치와 일치하지 않습니다"; return 1;
        }
        role_json=$(aws_lookup_or_gone aws iam get-role --role-name "$role_name" --output json)
        if [[ -n "$role_json" && "$role_json" != "DELETED" ]]; then
            printf '%s' "$role_json" | jq -e --arg project "$PROJECT_NAME" '
                (.Role.Tags // [] | map({key:.Key,value:.Value}) | from_entries) as $tags
                | $tags.Project == $project and $tags.ManagedBy == "db-monitoring-platform"' >/dev/null || {
                log_error "Grafana 역할 소유권 태그가 달라 삭제하지 않았습니다: ${role_name}"; return 1;
            }
            role_policy=$(aws_lookup_or_gone aws iam get-role-policy \
                --role-name "$role_name" --policy-name datasource-read --output json)
            if [[ -n "$role_policy" && "$role_policy" != "DELETED" ]]; then
                run_or_dry aws iam delete-role-policy --role-name "$role_name" --policy-name datasource-read
            fi
            run_or_dry aws iam delete-role --role-name "$role_name"
        fi
    fi
}

# =============================================================================
# Step 6: Remove AMP Workspace / AMP 워크스페이스 삭제
# =============================================================================
cleanup_amp() {
    if [[ "$KEEP_DATA" == "true" ]]; then
        log_skip "Keeping AMP workspace (--keep-data) / AMP 워크스페이스 유지 (--keep-data)"
        log_detail "Workspace ID: ${AMP_WORKSPACE_ID}"
        log_detail "Metric data is preserved. Re-deploy later to reconnect."
        return
    fi

    log_step "Removing Amazon Managed Prometheus workspace / AMP 워크스페이스 삭제 중..."

    # R7-DEP-012: 재사용 workspace 보존
    _amp_own=true
    [[ -f "${GENERATED_DIR}/amp-created-by-us" ]] && read -r _amp_own < "${GENERATED_DIR}/amp-created-by-us" || true
    if [[ "${_amp_own:-true}" == "false" && "$DELETE_REUSED" != "true" ]]; then
        log_skip "재사용 workspace — 보존 (--delete-reused 로만 삭제)."
        # AMP-MIRROR-1: 지정받아 미러로 쓴 워크스페이스는 남기고, 이 설치가 붙인 표시(태그)만 뗀다
        if [[ -n "${AMP_MIRROR_ID:-}" ]]; then
            run_or_dry aws amp untag-resource --region "$AWS_REGION" \
                --resource-arn "arn:aws:aps:${AWS_REGION}:${AWS_ACCOUNT_ID}:workspace/${AMP_MIRROR_ID}" \
                --tag-keys MetricsMirrorOf 2>/dev/null || true
        fi
        return
    fi
    if [[ "$BACKEND" == "eks" && -z "$AMP_WORKSPACE_ID" ]]; then
        log_skip "EKS backend — AMP not used / EKS 백엔드는 AMP 를 쓰지 않음 (지표는 EKS 의 PV 와 함께 삭제)"
        return
    fi
    # Try to find workspace ID
    if [[ -z "$AMP_WORKSPACE_ID" ]]; then
        AMP_WORKSPACE_ID=$(aws amp list-workspaces \
            --alias "$AMP_WORKSPACE_NAME" \
            --region "$AWS_REGION" \
            --query 'workspaces[0].workspaceId' \
            --output text 2>/dev/null || true)
    fi

    if [[ -n "$AMP_WORKSPACE_ID" && "$AMP_WORKSPACE_ID" != "None" && "$AMP_WORKSPACE_ID" != "null" ]]; then
        log_detail "Deleting AMP workspace: ${AMP_WORKSPACE_ID}"
        log_warn "This will permanently delete all stored metrics!"
        log_warn "저장된 모든 메트릭이 영구 삭제됩니다!"

        run_or_dry aws amp delete-workspace \
            --workspace-id "$AMP_WORKSPACE_ID" \
            --region "$AWS_REGION"

        # Wait for deletion
        if [[ "$DRY_RUN" != "true" ]]; then
            log_detail "Waiting for AMP workspace deletion..."
            for i in $(seq 1 30); do
                local status
                status=$(aws_lookup_or_gone aws amp describe-workspace \
                    --workspace-id "$AMP_WORKSPACE_ID" \
                    --region "$AWS_REGION" \
                    --query 'workspace.status.statusCode' \
                    --output text)
                if [[ "$status" == "DELETED" || "$status" == "" ]]; then break; fi
                sleep 5
            done
            [[ "$status" == "DELETED" || "$status" == "" ]] || { log_error "AMP 삭제 대기 시간 초과"; return 1; }
        fi
        log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) AMP 워크스페이스 지울 예정" || echo "AMP workspace deleted / AMP 워크스페이스 삭제 완료")"
    else
        log_skip "AMP workspace not found, skipping / AMP 워크스페이스를 찾을 수 없음, 건너뜀"
    fi
}

# =============================================================================
# Step 7: Remove EKS Cluster / EKS 클러스터 삭제
# =============================================================================
cleanup_eks() {
    log_step "Removing EKS cluster / EKS 클러스터 삭제 중: ${EKS_CLUSTER_NAME}"
    log_warn "This will take 10-15 minutes / 10-15분 소요됩니다"

    # Check if cluster exists
    local lookup
    if ! lookup=$(aws eks describe-cluster --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION" 2>&1); then
        if [[ "$lookup" == *ResourceNotFoundException* ]]; then
            log_skip "EKS cluster not found, skipping / EKS 클러스터를 찾을 수 없음, 건너뜀"
            EKS_CLEANUP_RESULT="이미 없음"
            return
        fi
        log_error "EKS 조회 실패: ${lookup}"
        return 1
    fi

    if ! confirm "Delete EKS cluster '${EKS_CLUSTER_NAME}'? This cannot be undone. / EKS 클러스터 '${EKS_CLUSTER_NAME}'을(를) 삭제하시겠습니까?"; then
        log_skip "EKS deletion skipped by user / 사용자가 EKS 삭제를 건너뜀"
        return
    fi

    # Delete nodegroups first (eksctl handles this, but be explicit)
    log_detail "Deleting node groups..."
    local nodegroups
    nodegroups=$(aws eks list-nodegroups \
        --cluster-name "$EKS_CLUSTER_NAME" \
        --region "$AWS_REGION" \
        --query 'nodegroups[]' \
        --output text 2>/dev/null || true)

    for ng in $nodegroups; do
        log_detail "Deleting node group: ${ng}"
        run_or_dry aws eks delete-nodegroup \
            --cluster-name "$EKS_CLUSTER_NAME" \
            --nodegroup-name "$ng" \
            --region "$AWS_REGION" 2>/dev/null || true
    done

    # Wait for nodegroups to be deleted
    if [[ "$DRY_RUN" != "true" && -n "$nodegroups" ]]; then
        log_detail "Waiting for node groups to be deleted..."
        for ng in $nodegroups; do
            aws eks wait nodegroup-deleted \
                --cluster-name "$EKS_CLUSTER_NAME" \
                --nodegroup-name "$ng" \
                --region "$AWS_REGION" 2>/dev/null || \
            for i in $(seq 1 60); do
                local status
                status=$(aws_lookup_or_gone aws eks describe-nodegroup \
                    --cluster-name "$EKS_CLUSTER_NAME" \
                    --nodegroup-name "$ng" \
                    --region "$AWS_REGION" \
                    --query 'nodegroup.status' \
                    --output text)
                if [[ "$status" == "DELETED" ]]; then break; fi
                sleep 10
            done
        done
    fi

    # Delete the cluster using eksctl (handles CloudFormation stacks cleanly)
    log_detail "Deleting EKS cluster (this takes ~10 minutes)..."
    run_or_dry eksctl delete cluster \
        --name "$EKS_CLUSTER_NAME" \
        --region "$AWS_REGION" \
        --wait

    EKS_CLEANUP_RESULT="삭제"
    if [[ "$DRY_RUN" == "true" ]]; then EKS_CLEANUP_RESULT="삭제 예정"; fi
    log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) EKS 클러스터 지울 예정" || echo "EKS cluster deleted / EKS 클러스터 삭제 완료")"
}

# =============================================================================
# Step 8: Cleanup Generated Files / 생성된 파일 정리
# =============================================================================
cleanup_generated_files() {
    log_step "Cleaning up generated files / 생성된 파일 정리 중..."

    if [[ -L "$GENERATED_DIR" && -d "$GENERATED_DIR" ]]; then
        # 통합 콘솔 호스트는 이 경로를 상태 폴더로 가는 링크로 둔다. 링크만 지우면 (1) 소유 기록(피어링·경로·SG 규칙·
        # AMP)이 상태 폴더에 그대로 남고 (2) 다음 배포의 기록은 릴리스 폴더에 쌓여 릴리스 업데이트 때 사라진 뒤
        # 옛 기록이 다시 보인다. 링크는 두고 그 안의 내용만 지운다.
        log_detail "Emptying linked directory: ${GENERATED_DIR}"
        run_or_dry find -L "$GENERATED_DIR" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
    elif [[ -d "$GENERATED_DIR" ]]; then
        log_detail "Removing directory: ${GENERATED_DIR}"
        run_or_dry rm -rf "$GENERATED_DIR"
    fi

    # pin_kube_context uses only GENERATED_DIR/cleanup-kubeconfig. It was
    # removed with that directory; never edit the caller's default kubeconfig.

    log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) 생성된 파일 정리 예정" || echo "Generated files cleaned up / 생성된 파일 정리 완료")"
}

# =============================================================================
# Summary / 요약
# =============================================================================
print_summary() {
    echo ""
    if [[ "$DRY_RUN" == "true" ]]; then
        echo -e "${CYAN}(계획) 정리할 대상 확인 완료 — 실제 리소스는 삭제하지 않았습니다.${NC}"
    else
        echo -e "${GREEN}정리 완료!${NC} 항목별 삭제·보존 결과는 위 단계 로그를 확인하세요."
    fi
    local engine count
    for engine in aurora_mysql aurora_postgresql rds_sqlserver elasticache_redis dynamodb; do
        count=$(yq ".databases.${engine} // [] | length" "$CONFIG_FILE")
        if [[ "$count" -gt 0 ]]; then
            echo "  $([[ "$DRY_RUN" == "true" ]] && echo '(계획)' || echo '✓') ${engine} 수집기"
        fi
    done
    if [[ "${KUBE_PINNED:-false}" == "true" ]]; then
        echo "  $([[ "$DRY_RUN" == "true" ]] && echo '(계획)' || echo '✓') Prometheus 및 Helm 릴리스"
    fi
    if [[ "${HAD_VPC_PEERING:-false}" == "true" ]]; then
        echo "  $([[ "$DRY_RUN" == "true" ]] && echo '(계획)' || echo '✓') 이 설치가 만든 VPC 피어링"
    fi
    echo "  이 설치가 만든 보안 그룹 규칙·IAM 역할: 위 단계의 정리·보존 결과 확인"
    if [[ "$BACKEND" == "eks" && -n "${AMP_MIRROR_ID:-}" ]]; then
        if [[ "$KEEP_DATA" == "true" ]]; then
            echo -e "  AMP 지표 미러: ${AMP_MIRROR_ID} 보존 (--keep-data)"
        else
            echo -e "  AMP 지표 미러: 이 배포가 만든 워크스페이스만 정리 (지정받은 기존 워크스페이스는 보존)"
        fi
    elif [[ "$BACKEND" == "eks" ]]; then
        echo -e "  AMP·AMG: EKS 백엔드이므로 정리 대상 아님"
    elif [[ "$KEEP_DATA" == "true" ]]; then
        echo -e "  ⊘ Amazon Managed Prometheus workspace (KEPT - metric data preserved)"
    else
        echo -e "  AMP·AMG: 이 배포가 생성한 워크스페이스 정리 (재사용 워크스페이스 보존)"
    fi
    echo "  EKS 클러스터: ${EKS_CLUSTER_NAME} — ${EKS_CLEANUP_RESULT}"
    if [[ -n "$DAILY_REPORTING_RETAINED" ]]; then echo -e "  ⊘ 일일 보고 보존(직접 삭제): ${DAILY_REPORTING_RETAINED}"; fi
    if [[ "${HAD_GENERATED:-false}" == "true" ]]; then
        echo "  $([[ "$DRY_RUN" == "true" ]] && echo "(계획) 생성된 설정 파일 지울 예정" || echo "✓ 생성된 설정 파일 정리")"
    fi
    echo ""
    if [[ "$KEEP_DATA" == "true" ]]; then
        echo -e "${YELLOW}NOTE: AMP workspace was preserved. To delete it later:${NC}"
        echo -e "  aws amp delete-workspace --workspace-id ${AMP_WORKSPACE_ID} --region ${AWS_REGION}"
        echo ""
    fi
    echo -e "${YELLOW}Log file: ${LOG_FILE}${NC}"
    echo ""
}

# =============================================================================
# Step 0: Remove ai-agent Resources / ai-agent 리소스 삭제 (H-1)
#   ai-agent/setup/deploy.sh 가 생성한 Lambda/Layer/DynamoDB/EventBridge/IAM 정리.
#   ⚠️ 정리하지 않으면 EventBridge rate(1 hour) 규칙이 매시간 Lambda를
#      계속 호출하여 상시 과금이 발생합니다.
# =============================================================================
cleanup_ai_agent() {
    log_step "Removing ai-agent resources / ai-agent 리소스 삭제 중..."

    if [[ ! -f "${GENERATED_DIR}/console-ai-owner" ]] ||
       [[ "$(cat "${GENERATED_DIR}/console-ai-owner")" != "${AWS_ACCOUNT_ID}|${AWS_REGION}|${PROJECT_NAME}" ]]; then
        log_skip "이 설치의 AI 에이전트 소유권 기록이 없습니다. 계정의 기존 AI 리소스는 보존합니다."
        return
    fi
    if [[ ! -f "${SCRIPT_DIR}/ai-agent/setup/cleanup.sh" ]]; then
        log_skip "ai-agent/setup/cleanup.sh not found, skipping / ai-agent cleanup 스크립트 없음, 건너뜀"
        log_warn "  → ai-agent 스택을 배포했다면 수동 정리 필요 (Lambda/EventBridge 상시 과금 주의)."
        return
    fi

    if [[ "$DRY_RUN" == "true" ]]; then
        log_detail "[DRY-RUN] Would execute: ai-agent/setup/cleanup.sh prod ${AWS_REGION}"
        return
    fi

    chmod +x "${SCRIPT_DIR}/ai-agent/setup/cleanup.sh" 2>/dev/null || true
    # config.yaml 의 리전을 전달하여 ai-agent cleanup 이 동일 리전을 사용하도록 함
    AWS_REGION="${AWS_REGION}" bash "${SCRIPT_DIR}/ai-agent/setup/cleanup.sh" prod "${AWS_REGION}" \
        2>&1 | tee -a "$LOG_FILE"

    log_info "$([[ "$DRY_RUN" == "true" ]] && echo "(계획) ai-agent 리소스 지울 예정" || echo "ai-agent resources removed / ai-agent 리소스 삭제 완료")"
}

# =============================================================================
# Main Execution / 메인 실행
# =============================================================================
main() {
    print_banner
    parse_args "$@"

    # Final warning
    if [[ "$DRY_RUN" != "true" ]]; then
        echo -e "${RED}WARNING: This will DELETE all monitoring infrastructure.${NC}"
        echo -e "${RED}경고: 모든 모니터링 인프라가 삭제됩니다.${NC}"
        echo ""
        if ! confirm "Are you sure you want to proceed? / 계속하시겠습니까?"; then
            log_info "Cleanup cancelled by user / 사용자가 정리를 취소했습니다"
            exit 0
        fi
    fi

    load_config
    pin_kube_context   # R7-DEP-011

    # Execute cleanup in reverse deployment order
    # 배포 역순으로 정리 실행

    # 0. ai-agent resources (Lambda/EventBridge - stop hourly billing first) / ai-agent 리소스 (상시 과금 먼저 차단)
    cleanup_ai_agent

    # 1. Alerting (depends on AMP, so remove first)
    cleanup_alerting

    # 2. Exporters (Kubernetes deployments)
    cleanup_exporters

    # 2.5 일일 보고 수집기 (Prometheus 정리의 PVC 일괄 삭제·네임스페이스 삭제보다 먼저)
    cleanup_daily_reporting

    # 3. Prometheus (Helm release + PVCs)
    cleanup_prometheus

    # 4. Network (security groups, VPC peering)
    cleanup_network

    # 5. IAM roles (after all workloads are gone)
    cleanup_iam
    cleanup_discovery_image
    cleanup_daily_reporting_image

    # 6. AMG workspace
    cleanup_amg

    # 7. AMP workspace (metric data - last among AWS services)
    cleanup_amp

    if [[ "$CLEANUP_FAILURES" -gt 0 ]]; then
        log_error "${CLEANUP_FAILURES}개 정리 명령이 실패했습니다. EKS와 배포 기록을 보존합니다. 오류를 해결한 뒤 다시 정리하세요."
        return 1
    fi

    # 8. EKS cluster (heaviest resource - last)
    cleanup_eks

    HAD_GENERATED=false
    if [[ -d "$GENERATED_DIR" || -L "$GENERATED_DIR" ]]; then HAD_GENERATED=true; fi
    HAD_VPC_PEERING=false
    if [[ -f "${GENERATED_DIR}/vpc-peering-ids" ]]; then HAD_VPC_PEERING=true; fi
    # 9. Local generated files
    cleanup_generated_files

    print_summary
}

# Run main with all arguments
main "$@"
