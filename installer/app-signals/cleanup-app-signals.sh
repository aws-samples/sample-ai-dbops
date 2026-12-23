#!/usr/bin/env bash
# =============================================================================
# Remove what enable-app-signals.sh created / enable-app-signals.sh 가 만든 것만 정리
# =============================================================================
#
# Usage / 사용법 (기본 파이프라인 cleanup.sh 와 따로 실행):
#   ./app-signals/cleanup-app-signals.sh [--dry-run]          # 표시 파일이 있는 클러스터 전부 (리전은 config.yaml aws_region)
#   CLUSTER_NAME=<app-eks> AWS_REGION=ap-northeast-2 ./app-signals/cleanup-app-signals.sh [--dry-run]   # 한 클러스터
#
# - 지우는 대상은 표시 파일(.generated/app-signals/<cluster>.{addon,role}, 내용 "계정|리전|이름|프로젝트")에 적힌 것뿐이다.
#   표시의 계정·리전이 지금 자격 증명과 다르거나 표시를 읽을 수 없으면 건너뛰고 실패로 친다(표시 보존).
#   지우기 전에 AWS 태그 ManagedBy=db-monitoring-platform + Project=<표시의 프로젝트> 를 다시 확인하고,
#   맞지 않으면(고객이 지우고 다시 만든 경우, 다른 배포가 쓰는 경우 등) 남긴다.
# - 표시 파일은 삭제가 끝났거나 이미 없을 때만 지운다. 하나라도 실패하면 종료 코드 1, 표시는 남아 재시도할 수 있다.
# - 남기는 것: SLO 스택(직접 배포한 것, README 참고), start-discovery, Transaction Search 설정, 앱의 계측 주석.
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${HERE}/.." && pwd)"
GENERATED_DIR="${GENERATED_DIR:-${REPO_ROOT}/.generated}"
MARK_DIR="${GENERATED_DIR}/app-signals"
if [[ -z "${CLUSTER_NAME:-}" ]]; then
    # 클러스터를 지정하지 않으면 표시 파일이 있는 클러스터마다 이 스크립트를 다시 부른다
    if [[ -z "${AWS_REGION:-}" ]] && [[ -f "${REPO_ROOT}/config.yaml" ]] && command -v yq >/dev/null; then
        AWS_REGION="$(yq '.aws_region // ""' "${REPO_ROOT}/config.yaml")"
    fi
    : "${AWS_REGION:?AWS_REGION 또는 config.yaml aws_region이 필요합니다}"
    clusters=""
    for f in "${MARK_DIR}"/*.addon "${MARK_DIR}"/*.role; do
        [[ -e "$f" ]] || continue
        c="$(basename "$f")"; c="${c%.*}"
        [[ " $clusters " == *" $c "* ]] || clusters="$clusters $c"
    done
    [[ -n "$clusters" ]] || { echo "[app-signals] No markers in ${MARK_DIR} — nothing to clean / 정리할 것 없음"; exit 0; }
    rc=0
    for c in $clusters; do
        CLUSTER_NAME="$c" AWS_REGION="$AWS_REGION" GENERATED_DIR="$GENERATED_DIR" "$0" "$@" || rc=1
    done
    exit "$rc"
fi
: "${CLUSTER_NAME:?CLUSTER_NAME is required}"
: "${AWS_REGION:?AWS_REGION is required}"
DRY_RUN=false
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=true
OWNER_TAG_KEY=ManagedBy
OWNER_TAG_VALUE=db-monitoring-platform
ADDON=amazon-cloudwatch-observability

log()  { echo -e "\033[0;34m[app-signals]\033[0m $*"; }
warn() { echo -e "\033[1;33m[app-signals] WARN\033[0m $*" >&2; }
run()  { if [[ "$DRY_RUN" == "true" ]]; then echo "  [DRY-RUN] $*" >&2; else "$@"; fi; }

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
failed=0

read_mark() {  # read_mark <kind> → MARK_NAME, MARK_PROJECT (계정·리전 검증). 실패하면 표시를 남기고 실패로 친다
    local f="${MARK_DIR}/${CLUSTER_NAME}.$1" acct="" region=""
    MARK_NAME="" MARK_PROJECT=""
    IFS='|' read -r acct region MARK_NAME MARK_PROJECT < "$f" || true
    if [[ -z "$MARK_NAME" || -z "$MARK_PROJECT" ]]; then
        warn "${f} is empty or malformed — kept, check it manually / 표시를 읽을 수 없어 남깁니다"; failed=1; return 1
    fi
    if [[ "$acct" != "$ACCOUNT_ID" || "$region" != "$AWS_REGION" ]]; then
        warn "${f} was written for ${acct}/${region}, current is ${ACCOUNT_ID}/${AWS_REGION} — skipped, marker kept"
        failed=1; return 1
    fi
}
ours() { [[ "$1" == "${OWNER_TAG_VALUE}"$'\t'"${MARK_PROJECT}" ]]; }  # ours "<ManagedBy><TAB><Project>" (aws --output text)
done_mark() { [[ "$DRY_RUN" == "true" ]] || rm -f "${MARK_DIR}/${CLUSTER_NAME}.$1"; }

# ---------------------------------------------------------------- add-on
if [[ ! -f "${MARK_DIR}/${CLUSTER_NAME}.addon" ]]; then
    log "No add-on marker for ${CLUSTER_NAME} — add-on not touched / 표시가 없어 add-on은 건드리지 않음"
elif read_mark addon; then
    if out=$(aws eks describe-addon --cluster-name "$CLUSTER_NAME" --addon-name "$ADDON" --region "$AWS_REGION" \
            --query "[addon.tags.${OWNER_TAG_KEY}, addon.tags.Project]" --output text 2>&1); then
        if ours "$out"; then
            log "Deleting platform add-on / add-on 삭제: ${ADDON} (${CLUSTER_NAME})"
            if run aws eks delete-addon --cluster-name "$CLUSTER_NAME" --addon-name "$ADDON" --region "$AWS_REGION" >/dev/null \
               && { [[ "$DRY_RUN" == "true" ]] || aws eks wait addon-deleted --cluster-name "$CLUSTER_NAME" \
                        --addon-name "$ADDON" --region "$AWS_REGION"; }; then
                done_mark addon
            else
                warn "add-on delete failed — marker kept for retry / 실패, 표시를 남깁니다"; failed=1
            fi
        else
            warn "add-on exists but is not tagged ${OWNER_TAG_KEY}=${OWNER_TAG_VALUE}, Project=${MARK_PROJECT} — kept / 우리 것이 아니라 남깁니다"
            done_mark addon
        fi
    elif grep -q ResourceNotFoundException <<<"$out"; then
        log "add-on already gone / 이미 없음"; done_mark addon
    else
        warn "describe-addon failed: ${out}"; failed=1
    fi
fi

# ---------------------------------------------------------------- IAM 역할
if [[ ! -f "${MARK_DIR}/${CLUSTER_NAME}.role" ]]; then
    log "No role marker for ${CLUSTER_NAME} — role not touched / 표시가 없어 역할은 건드리지 않음"
elif read_mark role; then
    ROLE_NAME="$MARK_NAME"
    if out=$(aws iam list-role-tags --role-name "$ROLE_NAME" \
            --query "[Tags[?Key=='${OWNER_TAG_KEY}'].Value | [0], Tags[?Key=='Project'].Value | [0]]" --output text 2>&1); then
        if ours "$out"; then
            log "Deleting IAM role / IAM 역할 삭제: $ROLE_NAME"
            ok=1
            for policy in CloudWatchAgentServerPolicy AWSXrayWriteOnlyAccess; do
                if [[ "$DRY_RUN" == "true" ]]; then
                    run aws iam detach-role-policy --role-name "$ROLE_NAME" --policy-arn "arn:aws:iam::aws:policy/${policy}"
                    continue
                fi
                o2=$(aws iam detach-role-policy --role-name "$ROLE_NAME" \
                        --policy-arn "arn:aws:iam::aws:policy/${policy}" 2>&1) || grep -q NoSuchEntity <<<"$o2" || ok=0
            done
            if [[ "$ok" == 1 ]] && run aws iam delete-role --role-name "$ROLE_NAME"; then
                done_mark role
            else
                warn "role delete failed — marker kept for retry / 실패, 표시를 남깁니다"; failed=1
            fi
        else
            warn "role ${ROLE_NAME} is not tagged ${OWNER_TAG_KEY}=${OWNER_TAG_VALUE}, Project=${MARK_PROJECT} — kept / 우리 것이 아니라 남깁니다"
            done_mark role
        fi
    elif grep -q NoSuchEntity <<<"$out"; then
        log "role already gone / 이미 없음: $ROLE_NAME"; done_mark role
    else
        warn "list-role-tags failed: ${out}"; failed=1
    fi
fi

log "Kept / 남긴 것: SLO stacks (delete yourself), start-discovery, Transaction Search settings, workload annotations"
exit "$failed"
