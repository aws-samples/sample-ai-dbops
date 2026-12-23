#!/usr/bin/env bash
# =============================================================================
# Executor 배포 (승인 레코드 테이블 + 조치 실행 Lambda)
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh          # 빌드 + 배포
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh cleanup  # 스택 삭제
# 사전 조건: <ENV_NAME>-bootstrap 스택 배포 완료. 워크플로 스택보다 먼저 배포
# =============================================================================
set -euo pipefail

ENV_NAME="${ENV_NAME:-dbops-agent}"
STACK_NAME="${ENV_NAME}-executor"
[[ "$STACK_NAME" =~ ^[A-Za-z][A-Za-z0-9-]{0,127}$ ]] || { echo "실행기 스택명 형식이 올바르지 않습니다" >&2; exit 1; }
: "${AWS_PROFILE:?AWS_PROFILE 환경변수를 설정하세요}"
: "${AWS_REGION:?AWS_REGION 환경변수를 설정하세요}"
export AWS_DEFAULT_PROFILE="$AWS_PROFILE" AWS_PROFILE AWS_REGION ENV_NAME

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${DIR}/../deploy-common.sh"
PY="${BUILD_PYTHON:-${DIR}/../gateway/.venv/bin/python}"
[[ -x "$PY" ]] || { echo "gateway/.venv 가 없습니다. gateway/deploy.sh 를 먼저 실행하세요"; exit 1; }

if [[ "${1:-}" == "cleanup" ]]; then
  read -r -p "스택 '${STACK_NAME}' (Executor, 승인 테이블) 를 삭제합니다. 계속할까요? [y/N] " ans
  [[ "$ans" == "y" || "$ans" == "Y" ]] || { echo "취소"; exit 0; }
  aws cloudformation delete-stack --stack-name "$STACK_NAME"
  aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
  echo "삭제 완료"; exit 0
fi

PARAMETERS=("EnvName=${ENV_NAME}" "InfraPrefix=${INFRA_PREFIX:-integrated-db-monitoring}")
if [[ -n "${ACTIVITY_POLICY_FILE:-}" ]]; then
  [[ -f "$ACTIVITY_POLICY_FILE" && ! -L "$ACTIVITY_POLICY_FILE" ]] || { echo "승인 정책 스냅샷이 일반 파일이 아닙니다" >&2; exit 1; }
else
  policy_error="$(mktemp)"
  trap 'rm -f "$policy_error"' EXIT
  if current_policy="$(AWS_CLI_ERROR_FORMAT=legacy aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Parameters[?ParameterKey=='ActivityPolicyBundled'].ParameterValue" --output text 2>"$policy_error")"; then
    case "$current_policy" in
      ""|no|None) ;;
      *) echo "기존 실행기 정책 번들을 확인하거나 유지할 수 없어 배포를 거부합니다" >&2; exit 1;;
    esac
  else
    expected_error="An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id ${STACK_NAME} does not exist"
    cli_error="$(tr -d '\r' < "$policy_error")"
    cli_error="${cli_error#"${cli_error%%[!$'\n']*}"}"
    cli_error="${cli_error%"${cli_error##*[!$'\n']}"}"
    if [[ "$cli_error" != "$expected_error" && "$cli_error" != "aws: [ERROR]: $expected_error" ]]; then
      echo "실행기 정책 번들 상태를 확인하지 못해 배포를 거부합니다" >&2; exit 1
    fi
  fi
fi
"$PY" "${DIR}/build.py"
BUCKET="$(aws cloudformation list-exports --query "Exports[?Name=='${ENV_NAME}-ArtifactsBucket'].Value" --output text)"
CODE_KEY="executor/code/dbops-executor-$(shasum -a 256 "${DIR}/build/dbops-executor.zip" | cut -c1-12).zip"
if [[ -n "${ACTIVITY_POLICY_FILE:-}" && -n "${AI_DEPLOY_REQUEST_ID:-}" ]]; then
  [[ "$AI_DEPLOY_REQUEST_ID" =~ ^[0-9a-f]{32}$ ]] || { echo "AI 배포 요청 ID 형식이 올바르지 않습니다" >&2; exit 1; }
  CODE_KEY="executor/code/dbops-executor-${AI_DEPLOY_REQUEST_ID}-$(shasum -a 256 "${DIR}/build/dbops-executor.zip" | cut -c1-12).zip"
fi
aws s3 cp "${DIR}/build/dbops-executor.zip" "s3://${BUCKET}/${CODE_KEY}" --only-show-errors

PARAMETERS+=("CodeKey=${CODE_KEY}")
# 기반 스택이 켠 엔진의 조치 계정 시크릿만 가져온다 (조치 계정은 PostgreSQL 과 MySQL 에만 있다)
PARAMETERS+=("EnablePostgreSQL=$(engine_in_base_stack Pg)" "EnableMySQL=$(engine_in_base_stack Mysql)")
# 같은 엔진의 DB 를 더 조치 대상으로 쓰면 그 DB 의 조치 계정 시크릿(<ENV_NAME>/db/<식별자>/action)도 읽게 한다.
# 조사 대상을 모니터링 대상 목록에서 읽는 배포에서만 넘긴다 (그 밖의 배포는 파라미터가 예전과 같다). 그 배포에서는 false 도
# 넘긴다: 넘기지 않으면 CloudFormation 이 스택의 이전 값을 쓰므로, 추가 대상을 모두 뺀 배포가 읽기 권한을 그대로 둔다.
if [[ "${TARGET_SOURCE:-prefix}" == "monitoring" ]]; then
  PARAMETERS+=("ExtraAccountSecrets=$(extra_account_secrets)")
fi
if [[ -n "${ACTIVITY_POLICY_FILE:-}" ]]; then
  PARAMETERS+=("ActivityPolicyBundled=yes")
fi
aws cloudformation deploy \
  --stack-name "$STACK_NAME" \
  --template-file "${DIR}/template.yaml" \
  --parameter-overrides "${PARAMETERS[@]}" \
  --capabilities CAPABILITY_IAM \
  --tags Project=ai-dbops-workshop Component=dbops-agent \
  --no-fail-on-empty-changeset

aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
