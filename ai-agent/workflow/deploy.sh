#!/usr/bin/env bash
# =============================================================================
# 인시던트 워크플로 배포 (Step Functions + 단계 Lambda + Journal)
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh          # 빌드 + 배포
#   NOTIFY_EMAIL=me@example.com ./deploy.sh                          # 알림 메일 구독 추가 (지정하지 않으면 기존 값 유지)
#   ALLOWED_APPROVER_PREFIXES=arn:aws:sts::<계정>:assumed-role/<역할>/ ./deploy.sh   # 승인 주체 제한 (기존 값 유지)
#   COGNITO_USER_POOL_ID=<id> COGNITO_CLIENT_ID=<id> ./deploy.sh      # 웹 콘솔 승인 켜기 (ai-agent/web/deploy.sh 가 호출, 기존 값 유지)
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh cleanup  # 스택 삭제 (Journal 테이블 포함)
# 사전 조건: <ENV_NAME>-bootstrap, -gateway, -harness 스택 배포 완료
# =============================================================================
set -euo pipefail

ENV_NAME="${ENV_NAME:-dbops-agent}"
STACK_NAME="${ENV_NAME}-workflow"
: "${AWS_PROFILE:?AWS_PROFILE 환경변수를 설정하세요}"
: "${AWS_REGION:?AWS_REGION 환경변수를 설정하세요}"
export AWS_DEFAULT_PROFILE="$AWS_PROFILE" AWS_PROFILE AWS_REGION ENV_NAME

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${DIR}/../deploy-common.sh"
PY="${BUILD_PYTHON:-${DIR}/../gateway/.venv/bin/python}"   # boto3 가 있는 빌드 환경 재사용
[[ -x "$PY" ]] || PY=python3

if [[ "${1:-}" == "cleanup" ]]; then
  read -r -p "스택 '${STACK_NAME}' (상태 머신, Journal 테이블) 를 삭제합니다. 계속할까요? [y/N] " ans
  [[ "$ans" == "y" || "$ans" == "Y" ]] || { echo "취소"; exit 0; }
  aws cloudformation delete-stack --stack-name "$STACK_NAME"
  aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
  echo "삭제 완료"; exit 0
fi

(cd "$DIR" && "$PY" build.py)

BUCKET="$(aws cloudformation list-exports --query "Exports[?Name=='${ENV_NAME}-ArtifactsBucket'].Value" --output text)"
hash_of() { shasum -a 256 "$1" | cut -c1-12; }
CODE_KEY="workflow/code/dbops-steps-$(hash_of "${DIR}/build/dbops-steps.zip").zip"
DEF_KEY="workflow/asl/incident-$(hash_of "${DIR}/build/statemachine.asl.json").json"
aws s3 cp "${DIR}/build/dbops-steps.zip" "s3://${BUCKET}/${CODE_KEY}" --only-show-errors
aws s3 cp "${DIR}/build/statemachine.asl.json" "s3://${BUCKET}/${DEF_KEY}" --only-show-errors

aws cloudformation deploy \
  --stack-name "$STACK_NAME" \
  --template-file "${DIR}/template.yaml" \
  --parameter-overrides "EnvName=${ENV_NAME}" "CodeKey=${CODE_KEY}" "DefinitionKey=${DEF_KEY}" \
    ${NOTIFY_EMAIL:+"NotifyEmail=${NOTIFY_EMAIL}"} \
    ${ALLOWED_APPROVER_PREFIXES:+"AllowedApproverPrefixes=${ALLOWED_APPROVER_PREFIXES}"} \
    ${COGNITO_USER_POOL_ID:+"CognitoUserPoolId=${COGNITO_USER_POOL_ID}"} \
    ${COGNITO_CLIENT_ID:+"CognitoClientId=${COGNITO_CLIENT_ID}"} \
    ${COGNITO_APPROVER_GROUP:+"CognitoApproverGroup=${COGNITO_APPROVER_GROUP}"} \
    ${ALARM_TRIGGER_STATE:+"AlarmTriggerState=${ALARM_TRIGGER_STATE}"} \
    ${AMP_LABEL_MODE:+"AmpLabelMode=${AMP_LABEL_MODE}"} \
    ${TARGET_SOURCE:+"TargetSource=${TARGET_SOURCE}"} \
    ${REDIS_JOB:+"RedisJob=${REDIS_JOB}"} \
    ${INVESTIGATION_LANGUAGE:+"InvestigationLanguage=${INVESTIGATION_LANGUAGE}"} \
  --capabilities CAPABILITY_IAM \
  --tags Project=ai-dbops-workshop Component=dbops-agent \
  --no-fail-on-empty-changeset

aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
