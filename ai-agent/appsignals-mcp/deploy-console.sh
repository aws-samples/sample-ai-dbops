#!/usr/bin/env bash
# =============================================================================
# 서비스 조사 도구 (Application Signals MCP 서버, AgentCore Runtime) 배포 — 통합 콘솔의 AI 스택 배포 작업용
#
# 콘솔의 배포 마법사에서 "서비스 조사" 를 켰을 때 작업 실행기(ai-agent/console/aideploy/runner.py)가 workflow 단계
# 앞에서 이 스크립트를 실행한다. 워크스테이션에서 손으로 하던 순서(APPLICATION_SIGNALS_ko.md 4~5절)를 한 번에 한다.
#
#   1. 런타임 패키지 빌드, 아티팩트 버킷에 올리기
#   2. Gateway 대상을 끈 채로 스택 배포 (런타임, 실행 역할, 로그 그룹만. Gateway·Harness 에는 영향이 없다)
#   3. 런타임을 직접 불러 점검 (smoke.py): 도구 목록이 정책과 같은지, 고른 서비스가 조회되는지, 범위 밖 요청이
#      거절되는지, 결과에 계정 ID·사설 IP·DB 엔드포인트가 남지 않는지
#   4. 점검을 통과했을 때만 Gateway 대상을 켠다 (Gateway 역할에 런타임 호출 정책, 대상 appsignals)
#   이미 대상이 켜져 있는 스택(다시 배포)은 대상을 끄지 않고 그대로 고친 뒤 점검한다: 대상을 껐다 켜면 그 사이
#   워크플로의 애플리케이션 조사가 도구를 잃는다.
#
# deploy.sh (워크스테이션용) 와 다른 점: 변경 세트를 직접 만들지 않고 `aws cloudformation deploy` 를 쓴다. 콘솔 작업의
# aws 는 이 명령에만 배포 전용 역할(--role-arn)을 붙여 주고, 스택을 바꾸는 다른 CloudFormation 작업은 거절한다.
#
# 환경 변수 (모두 작업 실행기가 넘긴다)
#   ENV_NAME, AWS_PROFILE, AWS_REGION, BUILD_PYTHON (boto3 가 있는 빌드 인터프리터)
#   APP_SIGNALS_ENVIRONMENT  도구가 다룰 환경 하나 (eks:<cluster>/<namespace>)
#   APP_SIGNALS_SERVICES     점검에 쓸 서비스 이름 (쉼표로 이은 목록)
# 삭제: 이 스크립트는 지우지 않는다. 콘솔의 작업 실행기가 스택 id 로 지운다.
# =============================================================================
set -euo pipefail

: "${ENV_NAME:?ENV_NAME 환경변수를 설정하세요}"
: "${AWS_PROFILE:?AWS_PROFILE 환경변수를 설정하세요}"
: "${AWS_REGION:?AWS_REGION 환경변수를 설정하세요}"
: "${BUILD_PYTHON:?BUILD_PYTHON 환경변수를 설정하세요}"
: "${APP_SIGNALS_ENVIRONMENT:?APP_SIGNALS_ENVIRONMENT 환경변수를 설정하세요}"
: "${APP_SIGNALS_SERVICES:?APP_SIGNALS_SERVICES 환경변수를 설정하세요}"
STACK_NAME="${ENV_NAME}-appsignals-mcp"
export AWS_DEFAULT_PROFILE="$AWS_PROFILE" AWS_PROFILE AWS_REGION ENV_NAME APP_SIGNALS_ENVIRONMENT APP_SIGNALS_SERVICES

# 환경은 정확히 하나다 (template.yaml 의 AllowedEnvironments 는 여러 개를 받지만 콘솔은 하나만 넘긴다)
[[ "$APP_SIGNALS_ENVIRONMENT" =~ ^eks:[A-Za-z0-9_-]{1,100}/[a-z0-9-]{1,63}$ ]] \
  || { echo "APP_SIGNALS_ENVIRONMENT 형식: eks:<cluster>/<namespace> (하나)"; exit 1; }
[[ "$APP_SIGNALS_SERVICES" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,58}(,[A-Za-z0-9][A-Za-z0-9-]{0,58}){0,19}$ ]] \
  || { echo "APP_SIGNALS_SERVICES 형식: 서비스 이름을 쉼표로 이은 목록 (20개까지)"; exit 1; }

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${DIR}/../deploy-common.sh"
PY="$BUILD_PYTHON"
command -v "$PY" >/dev/null 2>&1 || { echo "BUILD_PYTHON 을 실행할 수 없습니다"; exit 1; }
SMOKE_ATTEMPTS="${SMOKE_ATTEMPTS:-4}"       # 새 런타임은 실행 역할이 퍼질 때까지 첫 호출이 실패할 수 있다
SMOKE_RETRY_SECONDS="${SMOKE_RETRY_SECONDS:-30}"

stack_export() { aws cloudformation list-exports --query "Exports[?Name=='$1'].Value" --output text; }
stack_status() {
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].StackStatus" --output text 2>/dev/null || true
}
stack_output() {
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue | [0]" --output text 2>/dev/null || true
}
stack_parameter() {
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
    --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue | [0]" --output text 2>/dev/null || true
}

# ── 지금 상태 (읽기 호출만) ──
STATUS="$(stack_status)"
TARGET_NOW="false"; CODE_KEY_NOW=""; ENVIRONMENT_NOW=""; TARGET_ID_NOW=""
if [[ -n "$STATUS" && "$STATUS" != "REVIEW_IN_PROGRESS" ]]; then
  TARGET_NOW="$(stack_parameter EnableGatewayTarget)"
  CODE_KEY_NOW="$(stack_parameter CodeKey)"
  ENVIRONMENT_NOW="$(stack_parameter AllowedEnvironments)"
  TARGET_ID_NOW="$(stack_output GatewayTargetId)"
  [[ "$TARGET_NOW" == "true" ]] || TARGET_NOW="false"
  [[ "$TARGET_ID_NOW" == "None" ]] && TARGET_ID_NOW=""
fi

BUCKET="$(stack_export "${ENV_NAME}-ArtifactsBucket")"
[[ -n "$BUCKET" && "$BUCKET" != "None" ]] || { echo "기반 스택(${ENV_NAME}-bootstrap)의 Export 가 없습니다"; exit 1; }
GATEWAY_ID="$(stack_export "${ENV_NAME}-GatewayId")"
[[ -n "$GATEWAY_ID" && "$GATEWAY_ID" != "None" ]] || { echo "Gateway 스택(${ENV_NAME}-gateway)의 Export 가 없습니다"; exit 1; }
# Gateway 스택은 역할을 Export 하지 않는다 → 조회해서 이름만 넘긴다 (읽기 호출)
GATEWAY_ROLE_ARN="$(aws bedrock-agentcore-control get-gateway --gateway-identifier "$GATEWAY_ID" --query roleArn --output text)"
GATEWAY_ROLE_NAME="${GATEWAY_ROLE_ARN##*/}"
[[ "$GATEWAY_ROLE_NAME" =~ ^[A-Za-z0-9+=,.@_-]{1,64}$ ]] || { echo "Gateway 역할 이름을 읽지 못했습니다"; exit 1; }

# ── 1. 빌드와 업로드 ──
"$PY" "${DIR}/build.py"
# 내용 해시를 키에 넣는다 → 코드·의존성이 바뀔 때만 런타임 버전이 올라간다
CODE_KEY="appsignals-mcp/code/appsignals-mcp-$(shasum -a 256 "${DIR}/build/appsignals-mcp.zip" | cut -c1-12).zip"
if ! aws s3api head-object --bucket "$BUCKET" --key "$CODE_KEY" >/dev/null 2>&1; then
  aws s3 cp "${DIR}/build/appsignals-mcp.zip" "s3://${BUCKET}/${CODE_KEY}" --only-show-errors
fi

deploy_stack() {      # $1 = EnableGatewayTarget (true | false)
  # ExcludedOperationPaths 는 넘기지 않는다: 새 스택은 템플릿의 기본값(/chaos), 있는 스택은 현재 값을 유지한다
  aws cloudformation deploy \
    --stack-name "$STACK_NAME" \
    --template-file "${DIR}/template.yaml" \
    --parameter-overrides "EnvName=${ENV_NAME}" "CodeKey=${CODE_KEY}" "EnableGatewayTarget=$1" \
                          "GatewayRoleName=${GATEWAY_ROLE_NAME}" "AllowedEnvironments=${APP_SIGNALS_ENVIRONMENT}" \
    --capabilities CAPABILITY_IAM \
    --tags Project=ai-dbops-workshop Component=dbops-agent \
    --no-fail-on-empty-changeset
}

smoke() {
  # 점검 호출 목록은 고른 서비스로 만든다. 요약 한 줄과 실패 사유만 출력한다 (도구 결과의 글은 출력하지 않는다)
  local out="${DIR}/build/smoke" attempt=1 code=0
  mkdir -p "$out"
  "$PY" "${DIR}/console_calls.py" > "${out}/calls.json"
  # 점검이 보는 제외 경로를 스택의 값과 맞춘다 (없으면 smoke.py 가 서버의 기본값 /chaos 를 쓴다)
  local excluded
  excluded="$(stack_parameter ExcludedOperationPaths)"
  if [[ -n "$excluded" && "$excluded" != "None" ]]; then export APPSIGNALS_EXCLUDED_OPERATION_PATHS="$excluded"; fi
  while :; do
    code=0
    (cd "$DIR" && "$PY" smoke.py --stack --calls "${out}/calls.json" > "${out}/result.json" 2> "${out}/stderr.txt") || code=$?
    "$PY" "${DIR}/console_calls.py" --summary "${out}/result.json" || true
    [[ "$code" -eq 0 ]] && return 0
    # 요약도 못 낸 실패(연결·권한 오류)는 마지막 줄만 보여 준다
    [[ -s "${out}/result.json" ]] || tail -n 2 "${out}/stderr.txt" | cut -c1-300
    if [[ "$attempt" -ge "$SMOKE_ATTEMPTS" ]]; then
      echo "점검이 통과하지 못했습니다 (시도 ${attempt}회)"
      return 1
    fi
    echo "점검 실패 (시도 ${attempt}/${SMOKE_ATTEMPTS}): ${SMOKE_RETRY_SECONDS}초 뒤에 다시 합니다"
    attempt=$((attempt + 1))
    sleep "$SMOKE_RETRY_SECONDS"
  done
}

# ── 2~4. 배포, 점검, Gateway 연결 ──
if [[ "$TARGET_NOW" == "true" ]]; then
  echo "Gateway 대상이 이미 켜져 있습니다: 대상을 끄지 않고 스택을 고칩니다"
  deploy_stack true
  # 패키지나 허용 환경이 바뀌어도 대상의 속성은 그대로라 CloudFormation 이 대상을 다시 동기화하지 않는다
  if [[ -n "$TARGET_ID_NOW" && ( "$CODE_KEY_NOW" != "$CODE_KEY" || "$ENVIRONMENT_NOW" != "$APP_SIGNALS_ENVIRONMENT" ) ]]; then
    aws bedrock-agentcore-control synchronize-gateway-targets \
      --gateway-identifier "$GATEWAY_ID" --target-id-list "$TARGET_ID_NOW" --query "targets[].[targetId,status]" --output text
  fi
  smoke || { echo "런타임 점검에 실패했습니다. Gateway 대상은 켜진 채로 남아 있습니다 — 원인을 고친 뒤 다시 배포하세요"; exit 1; }
else
  echo "1/3 Gateway 대상을 끈 채로 런타임을 배포합니다"
  deploy_stack false
  echo "2/3 런타임을 직접 불러 점검합니다"
  smoke || { echo "런타임 점검에 실패해 Gateway 에 붙이지 않았습니다 (런타임 스택은 남아 있습니다)"; exit 1; }
  echo "3/3 점검을 통과했습니다: Gateway 대상을 켭니다"
  deploy_stack true
fi

aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
