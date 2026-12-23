#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# DB Operations Agent - 정리(삭제) 스크립트
#
# ai-agent/setup/deploy.sh 가 생성한 모든 상시/과금 리소스를 역순으로 삭제합니다.
#   EventBridge Rules (targets 제거 → rule 삭제)
#     → Lambda 함수 삭제
#     → DynamoDB 테이블 삭제
#     → SQS DLQ 삭제
#     → SNS Topic 삭제
#     → IAM (detach → delete-policy → delete-role)
#
# ⚠️  이 스크립트를 실행하지 않으면 EventBridge 의 rate(1 hour) 규칙이 매시간
#     Lambda 를 계속 호출하여 무한 과금 및 CloudWatch Logs 가 누적됩니다.
#
# 리소스 이름/변수는 deploy.sh 와 동일하게 맞춰져 있습니다.
# 모든 삭제는 `|| true` 로 감싸 멱등(idempotent)하며, 리소스가 없어도 안전합니다.
#
# 사용법:
#   chmod +x cleanup.sh
#   ./cleanup.sh
# ─────────────────────────────────────────────────────────────────────────────

set -uo pipefail   # deploy.sh 와 달리 -e 는 제외 (없는 리소스 삭제 시 중단 방지)

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/trigger-cleanup-guard.sh" || exit 1
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/daily-cleanup-guard.sh" || exit 1

# ─────────────────────────────────────────────────────────────────────────────
# 설정 변수 (deploy.sh 와 동일하게 유지)
# ─────────────────────────────────────────────────────────────────────────────

PROJECT_NAME="aiops"
REGION="${AWS_REGION:-$(aws configure get region 2>/dev/null || echo '')}"
if [ -z "${REGION}" ]; then
    echo "ERROR: AWS 리전을 결정할 수 없습니다. AWS_REGION 환경변수를 설정하거나 'aws configure set region <region>' 를 실행하세요." >&2
    exit 1
fi
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text 2>/dev/null || echo '')

# 리소스 이름 (deploy.sh 와 동일)
LAMBDA_FUNCTION_NAME="${PROJECT_NAME}-invoke-harness"
LAMBDA_ROLE_NAME="${PROJECT_NAME}-lambda-execution-role"
HARNESS_ROLE_NAME="${PROJECT_NAME}-harness-execution-role"
EVENTBRIDGE_ALARM_RULE="${PROJECT_NAME}-alarm-to-harness"
EVENTBRIDGE_SCHEDULE_RULE="${PROJECT_NAME}-periodic-health-check"
DLQ_NAME="${PROJECT_NAME}-dlq"
DYNAMODB_TABLE="${PROJECT_NAME}-approval-requests"
SNS_TOPIC="${PROJECT_NAME}-approval-requests"
POLICY_ARN="arn:aws:iam::${ACCOUNT_ID}:policy/${PROJECT_NAME}-agent-policy"

echo "══════════════════════════════════════════════════════════════"
echo " DB Operations Agent - Cleanup"
echo " Account: ${ACCOUNT_ID}"
echo " Region:  ${REGION}"
echo " Project: ${PROJECT_NAME}"
echo "══════════════════════════════════════════════════════════════"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 1: EventBridge Rules 삭제 (targets 제거 후 rule 삭제)
#   ⚠️ rate(1 hour) 상시 트리거를 가장 먼저 끊어 추가 Lambda 호출을 즉시 중단.
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 1: EventBridge Rules 삭제..."

for RULE in "${EVENTBRIDGE_ALARM_RULE}" "${EVENTBRIDGE_SCHEDULE_RULE}"; do
    echo "  → Rule: ${RULE}"
    # Rule 의 모든 Target ID 를 조회하여 제거
    TARGET_IDS=$(aws events list-targets-by-rule \
        --rule "${RULE}" \
        --region "${REGION}" \
        --query 'Targets[].Id' --output text 2>/dev/null || echo "")
    if [ -n "${TARGET_IDS}" ]; then
        # shellcheck disable=SC2086
        aws events remove-targets \
            --rule "${RULE}" \
            --ids ${TARGET_IDS} \
            --region "${REGION}" 2>/dev/null || true
    fi
    aws events delete-rule \
        --name "${RULE}" \
        --region "${REGION}" 2>/dev/null || true
done

echo "  ✓ EventBridge Rules 삭제 완료"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 2: Lambda 함수 삭제
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 2: Lambda 함수 삭제..."
aws lambda delete-function \
    --function-name "${LAMBDA_FUNCTION_NAME}" \
    --region "${REGION}" 2>/dev/null || true
echo "  ✓ Lambda 삭제 완료: ${LAMBDA_FUNCTION_NAME}"
echo ""

# [FullScan3x B6-M04] Lambda Layer 버전 삭제. deploy.sh 는 배포마다 publish-layer-version 으로
#   ${PROJECT_NAME}-dependencies 버전을 하나씩 쌓는데, 회수하지 않으면 스토리지 과금·계정 한도를 압박한다
#   ("워크샵 정리 완전성" 전제와 어긋남). 모든 버전을 순회 삭제한다.
LAYER_NAME="${PROJECT_NAME}-dependencies"
LAYER_VERSIONS=$(aws lambda list-layer-versions \
    --layer-name "${LAYER_NAME}" --region "${REGION}" \
    --query 'LayerVersions[].Version' --output text 2>/dev/null || echo "")
for v in ${LAYER_VERSIONS}; do
    aws lambda delete-layer-version --layer-name "${LAYER_NAME}" \
        --version-number "${v}" --region "${REGION}" 2>/dev/null || true
done
echo "  ✓ Lambda Layer 삭제 완료: ${LAYER_NAME}"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 3: DynamoDB 테이블 삭제
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 3: DynamoDB 테이블 삭제..."
aws dynamodb delete-table \
    --table-name "${DYNAMODB_TABLE}" \
    --region "${REGION}" 2>/dev/null || true
echo "  ✓ DynamoDB 삭제 요청 완료: ${DYNAMODB_TABLE}"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 4: SQS DLQ 삭제
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 4: SQS DLQ 삭제..."
DLQ_URL=$(aws sqs get-queue-url \
    --queue-name "${DLQ_NAME}" \
    --region "${REGION}" \
    --query 'QueueUrl' --output text 2>/dev/null || echo "")
if [ -n "${DLQ_URL}" ] && [ "${DLQ_URL}" != "None" ]; then
    aws sqs delete-queue --queue-url "${DLQ_URL}" --region "${REGION}" 2>/dev/null || true
    echo "  ✓ SQS DLQ 삭제 완료: ${DLQ_NAME}"
else
    echo "  (DLQ 없음 — 건너뜀)"
fi
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 5: SNS Topic 삭제
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 5: SNS Topic 삭제..."
SNS_TOPIC_ARN="arn:aws:sns:${REGION}:${ACCOUNT_ID}:${SNS_TOPIC}"
aws sns delete-topic \
    --topic-arn "${SNS_TOPIC_ARN}" \
    --region "${REGION}" 2>/dev/null || true
echo "  ✓ SNS Topic 삭제 요청 완료: ${SNS_TOPIC}"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 6: IAM 정리 (역할에서 정책 detach → 정책 삭제 → 역할 삭제)
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 6: IAM 정리..."

detach_and_delete_role() {
    local role_name=$1
    aws iam get-role --role-name "${role_name}" &>/dev/null || {
        echo "  (역할 없음 — 건너뜀: ${role_name})"
        return 0
    }
    # 연결된 관리형 정책 detach
    local attached
    attached=$(aws iam list-attached-role-policies \
        --role-name "${role_name}" \
        --query 'AttachedPolicies[].PolicyArn' --output text 2>/dev/null || echo "")
    for p in ${attached}; do
        aws iam detach-role-policy --role-name "${role_name}" --policy-arn "${p}" 2>/dev/null || true
    done
    # 인라인 정책 제거 (안전용)
    local inline
    inline=$(aws iam list-role-policies \
        --role-name "${role_name}" \
        --query 'PolicyNames[]' --output text 2>/dev/null || echo "")
    for ip in ${inline}; do
        aws iam delete-role-policy --role-name "${role_name}" --policy-name "${ip}" 2>/dev/null || true
    done
    aws iam delete-role --role-name "${role_name}" 2>/dev/null || true
    echo "  ✓ IAM 역할 삭제: ${role_name}"
}

# 커스텀 정책은 역할에서 detach 된 뒤 삭제 (모든 non-default 버전 삭제 후 정책 삭제)
detach_and_delete_role "${LAMBDA_ROLE_NAME}"
detach_and_delete_role "${HARNESS_ROLE_NAME}"

echo "  → IAM Policy 삭제: ${POLICY_ARN}"
if aws iam get-policy --policy-arn "${POLICY_ARN}" &>/dev/null; then
    # non-default 버전 삭제 (버전이 남아있으면 delete-policy 실패)
    VERSIONS=$(aws iam list-policy-versions --policy-arn "${POLICY_ARN}" \
        --query 'Versions[?IsDefaultVersion==`false`].VersionId' --output text 2>/dev/null || echo "")
    for v in ${VERSIONS}; do
        aws iam delete-policy-version --policy-arn "${POLICY_ARN}" --version-id "${v}" 2>/dev/null || true
    done
    aws iam delete-policy --policy-arn "${POLICY_ARN}" 2>/dev/null || true
    echo "  ✓ IAM Policy 삭제 완료"
else
    echo "  (정책 없음 — 건너뜀)"
fi
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# 완료
# ─────────────────────────────────────────────────────────────────────────────

echo "══════════════════════════════════════════════════════════════"
echo " ✅ ai-agent 리소스 정리 완료!"
echo ""
echo " 참고:"
echo "   • AgentCore Harness 는 Console 에서 수동 생성했으므로 Console 에서 수동 삭제하세요."
echo "   • Secrets Manager 의 DB 자격증명(${PROJECT_NAME}/db/*)은 별도로 남아있을 수 있습니다."
echo "     확인: aws secretsmanager list-secrets --region ${REGION}"
echo "══════════════════════════════════════════════════════════════"
