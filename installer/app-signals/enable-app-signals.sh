#!/usr/bin/env bash
# =============================================================================
# CloudWatch Application Signals enablement for an existing application EKS cluster
# 기존 애플리케이션 EKS 클러스터에 CloudWatch Application Signals 활성화
# =============================================================================
#
# Usage / 사용법 (app-signals/deploy-app-signals.sh 가 클러스터마다 호출, 단독 실행도 가능):
#   CLUSTER_NAME=<app-eks> AWS_REGION=ap-northeast-2 PROJECT_NAME=my-db-monitoring \
#     ./app-signals/enable-app-signals.sh [--dry-run]
#
# Ownership / 소유 판단 — "기존 것은 바꾸지 않고, 만든 것만 지운다":
#   - 진실의 출처는 AWS 태그 ManagedBy=db-monitoring-platform + Project=${PROJECT_NAME} (create-role · create-addon 이 함께 붙임).
#     Project 까지 맞아야 "우리 것" — 같은 앱 클러스터를 다른 project_name 의 배포가 쓰고 있으면 그쪽 것으로 본다
#   - .generated/app-signals/<cluster>.{addon,role} 표시 파일에는 "계정|리전|이름|프로젝트" 를 적는다
#     (생성 직전에 기록 → 생성 도중 중단돼도 cleanup 이 찾을 수 있고, cleanup 은 태그를 다시 확인한 뒤에만 지운다)
#   - add-on 이 이미 있고 우리 것이 아니면: add-on·역할은 만들거나 바꾸지 않는다 (경고만, 4·5단계는 계정 단위라 진행)
#   - 같은 이름의 IAM 역할이 이미 있고 우리 것이 아니면: 멈춘다 (신뢰 정책·권한을 바꾸지 않음)
#   - 멈출 거면 바꾸기 전에 멈춘다: 확인(OIDC·소유·버전·스키마)을 모두 끝낸 뒤에 첫 변경을 한다
#
# Steps / 단계:
#   1) IRSA role ${ROLE_NAME} (CloudWatchAgentServerPolicy + AWSXrayWriteOnlyAccess)
#   2) amazon-cloudwatch-observability add-on: Application Signals on, containerLogs off (default),
#      autoMonitor.monitorAllServices off (only annotated workloads) — keys are checked against the add-on version's schema
#   3) application-signals start-discovery (account/region, idempotent)
#   4) [opt-in, account-wide] Transaction Search — skipped if already enabled (existing indexing rate is kept)
#
# Env / 환경 변수:
#   CLUSTER_NAME (필수)  AWS_REGION (필수)  PROJECT_NAME (기본 db-monitoring)  ROLE_NAME (기본 ${PROJECT_NAME}-${CLUSTER_NAME}-cw-agent)
#   ADDON_VERSION        (기본: 새로 설치하면 클러스터 버전의 기본 add-on 버전, 갱신이면 지금 설치된 버전. 운영에서는 고정 권장)
#   CONTAINER_LOGS=false TRANSACTION_SEARCH=false SPAN_INDEXING_PERCENT=1 (1%까지 추가 요금 없음)
# Ref: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-Application-Signals-Enable-EKS.html
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${HERE}/.." && pwd)"
GENERATED_DIR="${GENERATED_DIR:-${REPO_ROOT}/.generated}"
MARK_DIR="${GENERATED_DIR}/app-signals"
OWNER_TAG_KEY=ManagedBy
OWNER_TAG_VALUE=db-monitoring-platform

: "${CLUSTER_NAME:?CLUSTER_NAME (application EKS cluster) is required / 앱 EKS 클러스터 이름이 필요합니다}"
: "${AWS_REGION:?AWS_REGION is required / AWS_REGION이 필요합니다}"
PROJECT_NAME="${PROJECT_NAME:-db-monitoring}"
ADDON_VERSION="${ADDON_VERSION:-}"
CONTAINER_LOGS="${CONTAINER_LOGS:-false}"
TRANSACTION_SEARCH="${TRANSACTION_SEARCH:-false}"
SPAN_INDEXING_PERCENT="${SPAN_INDEXING_PERCENT:-1}"
DRY_RUN=false
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=true

ADDON=amazon-cloudwatch-observability
# IAM 역할 이름은 64자까지. 기본 <프로젝트>-<클러스터>-cw-agent, 길면 ROLE_NAME으로 지정
ROLE_NAME="${ROLE_NAME:-${PROJECT_NAME}-${CLUSTER_NAME}-cw-agent}"

log()  { echo -e "\033[0;34m[app-signals]\033[0m $*"; }
warn() { echo -e "\033[1;33m[app-signals] WARN\033[0m $*" >&2; }
die()  { echo -e "\033[0;31m[app-signals] ERROR\033[0m $*" >&2; exit 1; }
run()  { if [[ "$DRY_RUN" == "true" ]]; then echo "  [DRY-RUN] $*" >&2; else "$@"; fi; }

# "없음"(NotFound)과 "판단 불가"(권한·통신 오류)를 구분한다. 반환 0=있음(출력 그대로), 1=없음, 3=판단 불가
probe() {  # probe <not-found-pattern> <cmd...>
    local pat="$1" out
    shift
    if out=$("$@" 2>&1); then printf '%s' "$out"; return 0; fi
    if grep -Eq "$pat" <<<"$out"; then return 1; fi
    printf 'AWS call failed (not a NotFound): %s\n%s\n' "$*" "$out" >&2
    return 3
}
# exists <var> <pattern> <cmd...> : 있으면 0(출력을 var에), 없으면 1, 판단 불가면 바로 멈춘다
exists() {
    local __var="$1" __out __rc
    shift
    __out="$(probe "$@")" && __rc=0 || __rc=$?
    [[ "$__rc" -le 1 ]] || die "stopping without changes / 판단할 수 없어 아무것도 바꾸지 않고 멈춥니다"
    printf -v "$__var" '%s' "$__out"
    return "$__rc"
}

# ---------------------------------------------------------------- 입력 검증
for b in CONTAINER_LOGS TRANSACTION_SEARCH; do
    [[ "${!b}" == "true" || "${!b}" == "false" ]] || die "${b} must be true/false"
done
[[ "$SPAN_INDEXING_PERCENT" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "SPAN_INDEXING_PERCENT must be a number"
awk "BEGIN{exit !(${SPAN_INDEXING_PERCENT} > 0 && ${SPAN_INDEXING_PERCENT} <= 100)}" || die "SPAN_INDEXING_PERCENT must be in (0, 100]"
(( ${#ROLE_NAME} <= 64 )) || die "IAM role name is ${#ROLE_NAME} chars (> 64): ${ROLE_NAME} — shorten project_name / project_name을 줄이세요"

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
[[ "$DRY_RUN" == "true" ]] || mkdir -p "$MARK_DIR"
mark() {  # mark <kind> <name> : 생성 직전에 "계정|리전|이름|프로젝트" 기록
    [[ "$DRY_RUN" == "true" ]] && return 0
    printf '%s|%s|%s|%s\n' "$ACCOUNT_ID" "$AWS_REGION" "$2" "$PROJECT_NAME" > "${MARK_DIR}/${CLUSTER_NAME}.$1"
}
ours() { [[ "$1" == "${OWNER_TAG_VALUE}"$'\t'"${PROJECT_NAME}" ]]; }  # ours "<ManagedBy><TAB><Project>" (aws --output text)

# ---------------------------------------------------------------- 0) 대상 클러스터 · OIDC (읽기 전용)
exists CLUSTER_JSON 'ResourceNotFoundException' aws eks describe-cluster --name "$CLUSTER_NAME" --region "$AWS_REGION" \
    --query '[cluster.identity.oidc.issuer, cluster.version]' --output text || die "EKS cluster not found: ${CLUSTER_NAME}"
OIDC_ISSUER="$(awk '{print $1}' <<<"$CLUSTER_JSON")"
K8S_VERSION="$(awk '{print $2}' <<<"$CLUSTER_JSON")"
OIDC_PROVIDER="${OIDC_ISSUER#https://}"
if ! exists _ignored 'NoSuchEntity' aws iam get-open-id-connect-provider \
        --open-id-connect-provider-arn "arn:aws:iam::${ACCOUNT_ID}:oidc-provider/${OIDC_PROVIDER}"; then
    echo "Cluster ${CLUSTER_NAME} has no IAM OIDC provider. IRSA needs one — this script does not change the cluster." >&2
    echo "클러스터에 IAM OIDC 공급자가 없습니다. 운영 클러스터 변경이므로 담당자 승인 후 직접 연결하세요:" >&2
    echo "  eksctl utils associate-iam-oidc-provider --cluster ${CLUSTER_NAME} --region ${AWS_REGION} --approve" >&2
    exit 1
fi

# ---------------------------------------------------------------- 1) add-on 소유 판단 (가장 먼저, 읽기 전용)
ADDON_STATE=absent
if exists ADDON_INFO 'ResourceNotFoundException' aws eks describe-addon --cluster-name "$CLUSTER_NAME" --addon-name "$ADDON" \
        --region "$AWS_REGION" --query "[addon.tags.${OWNER_TAG_KEY}, addon.tags.Project, addon.addonVersion]" --output text; then
    if ours "$(cut -f1,2 <<<"$ADDON_INFO")"; then ADDON_STATE=ours; else ADDON_STATE=foreign; fi
    INSTALLED_VERSION="$(cut -f3 <<<"$ADDON_INFO")"
fi
if [[ "$ADDON_STATE" == "foreign" ]]; then
    warn "${ADDON} already exists on ${CLUSTER_NAME} and is not managed by this platform (${PROJECT_NAME}) — add-on and IAM role are not created or changed."
    warn "기존 add-on·역할은 바꾸지 않았습니다(start-discovery 등 계정 단위 단계는 진행). Application Signals가 켜져 있는지 확인하세요:"
    warn "  aws eks describe-addon --cluster-name ${CLUSTER_NAME} --addon-name ${ADDON} --query addon.configurationValues"
fi
if exists _ignored 'ResourceNotFoundException' aws eks describe-addon --cluster-name "$CLUSTER_NAME" --addon-name adot \
        --region "$AWS_REGION" --query addon.status --output text; then
    warn "ADOT add-on is installed on ${CLUSTER_NAME}: two operators may inject the same instrumentation.opentelemetry.io annotations."
    warn "ADOT add-on(OpenTelemetry Operator)이 있습니다. 같은 주석으로 이중 주입될 수 있으니 확인하세요."
fi

if [[ "$ADDON_STATE" != "foreign" ]]; then
    # ------------------------------------------------------------ 2) 확인: 역할 소유 · add-on 버전 · 설정 스키마 (읽기 전용)
    if exists ROLE_TAGS 'NoSuchEntity' aws iam list-role-tags --role-name "$ROLE_NAME" \
            --query "[Tags[?Key=='${OWNER_TAG_KEY}'].Value | [0], Tags[?Key=='Project'].Value | [0]]" --output text; then
        ours "$ROLE_TAGS" || die "IAM role ${ROLE_NAME} exists but is not managed by this platform (${PROJECT_NAME}) — refusing to modify it. / 같은 이름의 기존 역할이 있어 멈춥니다(신뢰 정책·권한을 바꾸지 않음)."
        ROLE_STATE=ours
    else
        ROLE_STATE=absent
    fi
    if [[ -z "$ADDON_VERSION" && "$ADDON_STATE" == "ours" ]]; then
        ADDON_VERSION="$INSTALLED_VERSION"   # 갱신은 지금 버전을 유지한다(올려 둔 버전을 기본값으로 되돌리지 않음)
        log "add-on version (installed, kept) / 설치된 버전 유지: ${ADDON_VERSION}"
    elif [[ -z "$ADDON_VERSION" ]]; then
        exists ADDON_VERSION 'ResourceNotFoundException' aws eks describe-addon-versions --addon-name "$ADDON" \
            --kubernetes-version "$K8S_VERSION" --region "$AWS_REGION" \
            --query 'addons[0].addonVersions[?compatibilities[?defaultVersion==`true`]].addonVersion | [0]' --output text \
            || die "No ${ADDON} versions for Kubernetes ${K8S_VERSION}"
        [[ -n "$ADDON_VERSION" && "$ADDON_VERSION" != "None" ]] || die "No default ${ADDON} version for Kubernetes ${K8S_VERSION}"
        log "add-on version (cluster default) / 기본 버전: ${ADDON_VERSION} — pin it in config for production"
    fi
    # 설정 키가 이 add-on 버전 스키마에 있는지 확인 (오래된 버전은 autoMonitor 가 없을 수 있음)
    exists SCHEMA 'ResourceNotFoundException|InvalidParameterException' aws eks describe-addon-configuration \
        --addon-name "$ADDON" --addon-version "$ADDON_VERSION" --region "$AWS_REGION" \
        --query configurationSchema --output text || die "add-on version not found: ${ADDON_VERSION}"
    python3 -c 'import json,sys; p=json.load(sys.stdin).get("properties",{}); sys.exit(0 if {"applicationSignals","containerLogs"} <= p.keys() else 1)' \
        <<<"$SCHEMA" || die "add-on ${ADDON_VERSION} schema has no top-level applicationSignals/containerLogs — use a newer addon_version"
    MANAGER=""
    if grep -q '"monitorAllServices"' <<<"$SCHEMA"; then
        MANAGER=",\"manager\":{\"applicationSignals\":{\"autoMonitor\":{\"monitorAllServices\":false}}}"
    else
        warn "add-on ${ADDON_VERSION} has no autoMonitor setting — only annotated workloads are instrumented anyway"
    fi
    ADDON_CONFIG="{\"applicationSignals\":{\"enabled\":true},\"containerLogs\":{\"enabled\":${CONTAINER_LOGS}}${MANAGER}}"

    # ------------------------------------------------------------ 3) 변경: IRSA 역할 → EKS add-on
    TRUST_JSON="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Federated\":\"arn:aws:iam::${ACCOUNT_ID}:oidc-provider/${OIDC_PROVIDER}\"},\"Action\":\"sts:AssumeRoleWithWebIdentity\",\"Condition\":{\"StringEquals\":{\"${OIDC_PROVIDER}:sub\":\"system:serviceaccount:amazon-cloudwatch:cloudwatch-agent\",\"${OIDC_PROVIDER}:aud\":\"sts.amazonaws.com\"}}}]}"
    if [[ "$ROLE_STATE" == "ours" ]]; then
        log "Updating trust policy of platform role / 역할 신뢰 정책 갱신: $ROLE_NAME"
        run aws iam update-assume-role-policy --role-name "$ROLE_NAME" --policy-document "$TRUST_JSON"
    else
        log "Creating IAM role / IAM 역할 생성: $ROLE_NAME"
        mark role "$ROLE_NAME"
        run aws iam create-role --role-name "$ROLE_NAME" --assume-role-policy-document "$TRUST_JSON" \
            --tags "Key=Project,Value=${PROJECT_NAME}" "Key=${OWNER_TAG_KEY},Value=${OWNER_TAG_VALUE}" >/dev/null
    fi
    for policy in CloudWatchAgentServerPolicy AWSXrayWriteOnlyAccess; do
        run aws iam attach-role-policy --role-name "$ROLE_NAME" --policy-arn "arn:aws:iam::aws:policy/${policy}"
    done
    ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${ROLE_NAME}"

    if [[ "$ADDON_STATE" == "ours" ]]; then
        log "Updating platform add-on / add-on 갱신: $ADDON ${ADDON_VERSION}"
        run aws eks update-addon --cluster-name "$CLUSTER_NAME" --addon-name "$ADDON" --region "$AWS_REGION" \
            --addon-version "$ADDON_VERSION" --service-account-role-arn "$ROLE_ARN" \
            --configuration-values "$ADDON_CONFIG" --resolve-conflicts PRESERVE >/dev/null
    else
        log "Installing add-on / add-on 설치: $ADDON ${ADDON_VERSION} (Container Insights 지표 포함, 컨테이너 로그 ${CONTAINER_LOGS})"
        mark addon "$ADDON"
        # NONE: 같은 이름의 기존 쿠버네티스 리소스(자체 설치한 CloudWatch agent 등)가 있으면 덮어쓰지 않고 실패한다
        run aws eks create-addon --cluster-name "$CLUSTER_NAME" --addon-name "$ADDON" --region "$AWS_REGION" \
            --addon-version "$ADDON_VERSION" --service-account-role-arn "$ROLE_ARN" \
            --configuration-values "$ADDON_CONFIG" --resolve-conflicts NONE \
            --tags "Project=${PROJECT_NAME},${OWNER_TAG_KEY}=${OWNER_TAG_VALUE}" >/dev/null
    fi
    if [[ "$DRY_RUN" != "true" ]]; then
        aws eks wait addon-active --cluster-name "$CLUSTER_NAME" --addon-name "$ADDON" --region "$AWS_REGION" \
            || die "add-on is not ACTIVE — check: aws eks describe-addon --cluster-name ${CLUSTER_NAME} --addon-name ${ADDON} --query addon.health"
        log "add-on ACTIVE: ${ADDON_VERSION}"
    fi
fi

# ---------------------------------------------------------------- 4) 서비스 검색 (계정·리전 단위, 멱등)
log "Application Signals start-discovery (idempotent / 이미 켜져 있으면 그대로)"
run aws application-signals start-discovery --region "$AWS_REGION" >/dev/null

# ---------------------------------------------------------------- 5) Transaction Search (opt-in, 계정 단위)
if [[ "$TRANSACTION_SEARCH" == "true" ]]; then
    # 조회가 실패하면(권한 등) 지금 설정을 모르므로 덮어쓰지 않는다
    DEST="$(probe 'ResourceNotFoundException' aws xray get-trace-segment-destination --region "$AWS_REGION" \
        --query Destination --output text)" && rc=0 || rc=$?
    if [[ "$rc" -gt 1 ]]; then
        warn "Cannot read the X-Ray trace segment destination — Transaction Search left untouched. / 지금 설정을 확인할 수 없어 건드리지 않았습니다."
    elif [[ "$DEST" == "CloudWatchLogs" ]]; then
        warn "Transaction Search already enabled in this account/region — destination and indexing rate left untouched."
    else
        log "Transaction Search (account-wide) → aws/spans, indexing ${SPAN_INDEXING_PERCENT}%"
        run aws logs put-resource-policy --region "$AWS_REGION" --policy-name TransactionSearchXRayAccess \
            --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Sid\":\"TransactionSearchXRayAccess\",\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"xray.amazonaws.com\"},\"Action\":\"logs:PutLogEvents\",\"Resource\":[\"arn:aws:logs:${AWS_REGION}:${ACCOUNT_ID}:log-group:aws/spans:*\",\"arn:aws:logs:${AWS_REGION}:${ACCOUNT_ID}:log-group:/aws/application-signals/data:*\"],\"Condition\":{\"ArnLike\":{\"aws:SourceArn\":\"arn:aws:xray:${AWS_REGION}:${ACCOUNT_ID}:*\"},\"StringEquals\":{\"aws:SourceAccount\":\"${ACCOUNT_ID}\"}}}]}" >/dev/null
        run aws xray update-trace-segment-destination --region "$AWS_REGION" --destination CloudWatchLogs >/dev/null
        run aws xray update-indexing-rule --region "$AWS_REGION" --name Default \
            --rule "{\"Probabilistic\": {\"DesiredSamplingPercentage\": ${SPAN_INDEXING_PERCENT}}}" >/dev/null
        log "Check / 확인: aws xray get-trace-segment-destination --region ${AWS_REGION} (ACTIVE까지 최대 10분)"
    fi
else
    log "Transaction Search skipped (TRANSACTION_SEARCH=false) — rca.py works without it (--no-logs-insights)"
fi

log "Done / 완료. Annotate workloads, then restart them / 계측할 워크로드에 주석을 붙이고 재시작하세요:"
log "  instrumentation.opentelemetry.io/inject-python|inject-java|inject-nodejs|inject-dotnet: \"true\""
