#!/usr/bin/env bash
# =============================================================================
# 진단 도구 Lambda + AgentCore Gateway 배포
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh          # 빌드 + 배포
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh cleanup  # 스택 삭제
# 사전 조건: 기반 스택(<ENV_NAME>-bootstrap) 배포 완료
# =============================================================================
set -euo pipefail

ENV_NAME="${ENV_NAME:-dbops-agent}"
STACK_NAME="${ENV_NAME}-gateway"
: "${AWS_PROFILE:?AWS_PROFILE 환경변수를 설정하세요}"
: "${AWS_REGION:?AWS_REGION 환경변수를 설정하세요}"
export AWS_DEFAULT_PROFILE="$AWS_PROFILE" AWS_PROFILE AWS_REGION ENV_NAME

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${DIR}/../deploy-common.sh"
PY="${BUILD_PYTHON:-${DIR}/.venv/bin/python}"

if [[ "${1:-}" == "cleanup" ]]; then
  read -r -p "스택 '${STACK_NAME}' (Gateway, 진단 Lambda) 를 삭제합니다. 계속할까요? [y/N] " ans
  [[ "$ans" == "y" || "$ans" == "Y" ]] || { echo "취소"; exit 0; }
  aws cloudformation delete-stack --stack-name "$STACK_NAME"
  aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
  echo "삭제 완료"; exit 0
fi

# 빌드 환경 (스키마 생성 시 도구 모듈 import 에 필요한 패키지)
if [[ ! -x "$PY" ]]; then
  python3 -m venv "${DIR}/.venv"
  "$PY" -m pip install --quiet "pip==26.3"
  "$PY" -m pip install --quiet -r "${DIR}/requirements-build.txt"
fi
"$PY" "${DIR}/build.py"

BUCKET="$(aws cloudformation list-exports --query "Exports[?Name=='${ENV_NAME}-ArtifactsBucket'].Value" --output text)"
[[ -n "$BUCKET" && "$BUCKET" != "None" ]] || { echo "기반 스택(${ENV_NAME}-bootstrap)이 없습니다"; exit 1; }

# 내용 해시를 키에 포함 → 코드/스키마 변경 시에만 리소스 업데이트
hash_of() { shasum -a 256 "$1" | cut -c1-12; }
CODE_KEY="gateway/code/dbops-diag-$(hash_of "${DIR}/build/dbops-diag.zip").zip"
DIAG_KEY="gateway/schemas/diag-$(hash_of "${DIR}/build/schemas/diag.json").json"
aws s3 cp "${DIR}/build/dbops-diag.zip" "s3://${BUCKET}/${CODE_KEY}" --only-show-errors
aws s3 cp "${DIR}/build/schemas/diag.json" "s3://${BUCKET}/${DIAG_KEY}" --only-show-errors

# Workshop AMP 워크스페이스 (별칭 integrated-db-monitoring* 중 첫 번째, AMP_WORKSPACE_ID 로 지정 가능)
AMP_ID="${AMP_WORKSPACE_ID:-$(aws amp list-workspaces --query "workspaces[?starts_with(alias, '${INFRA_PREFIX:-integrated-db-monitoring}')].workspaceId | [0]" --output text)}"
[[ "$AMP_ID" == "None" ]] && AMP_ID=""

# 기반 스택이 켠 엔진만 읽기 전용 시크릿을 가져온다 (꺼 둔 엔진의 Export 는 없다)
ENGINE_PARAMETERS=("EnablePostgreSQL=$(engine_in_base_stack Pg)" "EnableMySQL=$(engine_in_base_stack Mysql)" "EnableSQLServer=$(engine_in_base_stack SqlServer)")
# 조사 대상을 어디서 정하는가 (TARGET_SOURCE=monitoring 이면 Lambda 가 실행 중에 대상 목록을 읽는다). 기본은 예전 동작이다
ENGINE_PARAMETERS+=("TargetSource=${TARGET_SOURCE:-prefix}" "MonitoringSecretArns=${MONITORING_SECRET_ARNS:-}")
# 같은 엔진의 DB 를 더 조치 대상으로 쓰면 그 DB 의 읽기 전용 계정 시크릿(<ENV_NAME>/db/<식별자>/readonly)도 읽게 한다
ENGINE_PARAMETERS+=("ExtraAccountSecrets=$(extra_account_secrets)")

aws cloudformation deploy \
  --stack-name "$STACK_NAME" \
  --template-file "${DIR}/template.yaml" \
  --parameter-overrides "EnvName=${ENV_NAME}" "InfraPrefix=${INFRA_PREFIX:-integrated-db-monitoring}" "CodeKey=${CODE_KEY}" "DiagSchemaKey=${DIAG_KEY}" "AmpWorkspaceId=${AMP_ID}" "${ENGINE_PARAMETERS[@]}" \
  --capabilities CAPABILITY_IAM \
  --tags Project=ai-dbops-workshop Component=dbops-agent \
  --no-fail-on-empty-changeset

aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
