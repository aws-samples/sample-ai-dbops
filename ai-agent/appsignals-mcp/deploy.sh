#!/usr/bin/env bash
# =============================================================================
# Application Signals MCP 서버 (AgentCore Runtime) 배포
#   AWS_PROFILE=<profile> AWS_REGION=<region> ./deploy.sh          # 빌드 + 업로드 + change set 실행
#   AWS_PROFILE=<profile> AWS_REGION=<region> ./deploy.sh plan     # change set 내용만 출력 (실행 안 함)
#   AWS_PROFILE=<profile> AWS_REGION=<region> ./deploy.sh cleanup  # 스택 삭제
# 사전 조건: <ENV_NAME>-bootstrap (아티팩트 버킷), <ENV_NAME>-gateway (Gateway) 배포 완료
#
# ENABLE_GATEWAY_TARGET=true 를 주면 기존 Gateway 역할에 런타임 호출 정책을 붙이고 타깃 appsignals 를
# 만든다. 새 스택의 기본값 false 는 런타임, 실행 역할, 로그 그룹만 만든다 (Gateway·Harness 에 영향 없음).
# 이미 있는 스택에서 변수를 주지 않으면 현재 값을 유지한다. 타깃을 없애려면 false 를 명시한다.
#
# APP_SIGNALS_ENVIRONMENT (필수): 도구가 다룰 수 있는 Application Signals 환경. 스택 파라미터
# AllowedEnvironments 로 넘긴다. 예: eks:<cluster>/<namespace> (여러 개는 쉼표로 구분).
# 서버는 이 환경의 서비스·SLO·trace 만 돌려준다. 이미 있는 스택에서 변수를 주지 않으면 스택의 현재 값을
# 유지하고, 스택에 값이 없으면(새 스택, 이 파라미터가 생기기 전의 스택) 멈춘다.
#
# APP_SIGNALS_EXCLUDED_PATHS (선택): 조사 근거에서 뺄 서비스 제어 API 의 URL 경로 접두사. 스택 파라미터
# ExcludedOperationPaths 로 넘긴다 (여러 개는 쉼표로 구분, 빼지 않으려면 none). 변수를 주지 않으면 스택의 현재 값을
# 유지하고, 스택에 값이 없으면(새 스택, 이 파라미터가 생기기 전의 스택) 기본값 /chaos 를 넘긴다 — 예제 서비스의
# 장애 주입 스위치로 간 요청이 도구 결과에 나오지 않는다.
# 삭제 순서: 이 스택을 <ENV_NAME>-gateway, <ENV_NAME>-bootstrap 보다 먼저 지운다 (두 스택의 Export 를 참조).
# =============================================================================
set -euo pipefail

ENV_NAME="${ENV_NAME:-dbops-agent}"
STACK_NAME="${ENV_NAME}-appsignals-mcp"
# 지정하지 않으면: 스택이 없을 때 false, 이미 있을 때 스택의 현재 값을 유지한다 (아래 STATUS 확인 뒤 결정).
# 타깃을 켠 뒤 변수 없이 다시 배포해도 타깃과 Gateway 역할 정책이 조용히 지워지지 않게 하기 위함이다.
# 타깃을 없애려면 ENABLE_GATEWAY_TARGET=false 를 명시한다.
ENABLE_GATEWAY_TARGET="${ENABLE_GATEWAY_TARGET:-}"
# 지정하지 않으면 스택의 현재 값을 유지한다 (같은 규칙). 값이 없으면 멈춘다 — 허용 환경 없이 배포하지 않는다
APP_SIGNALS_ENVIRONMENT="${APP_SIGNALS_ENVIRONMENT:-}"
# template.yaml 의 AllowedEnvironments AllowedPattern 과 같은 식
ENVIRONMENT_PATTERN='^eks:[A-Za-z0-9_-]{1,100}/[a-z0-9-]{1,63}(,eks:[A-Za-z0-9_-]{1,100}/[a-z0-9-]{1,63})*$'
# 지정하지 않으면 스택의 현재 값을 유지하고, 스택에 값이 없으면 기본값을 넘긴다 (template.yaml 의 Default 와 같은 값)
APP_SIGNALS_EXCLUDED_PATHS="${APP_SIGNALS_EXCLUDED_PATHS:-}"
DEFAULT_EXCLUDED_PATHS='/chaos'
# template.yaml 의 ExcludedOperationPaths AllowedPattern 과 같은 식
EXCLUDED_PATHS_PATTERN='^(none|/[A-Za-z0-9._-][A-Za-z0-9._/-]{0,62}(,/[A-Za-z0-9._-][A-Za-z0-9._/-]{0,62}){0,7})$'
: "${AWS_PROFILE:?AWS_PROFILE 환경변수를 설정하세요}"
: "${AWS_REGION:?AWS_REGION 환경변수를 설정하세요}"
export AWS_DEFAULT_PROFILE="$AWS_PROFILE" AWS_PROFILE AWS_REGION ENV_NAME
[[ -z "$ENABLE_GATEWAY_TARGET" || "$ENABLE_GATEWAY_TARGET" == "true" || "$ENABLE_GATEWAY_TARGET" == "false" ]] \
  || { echo "ENABLE_GATEWAY_TARGET 은 true 또는 false"; exit 1; }
[[ -z "$APP_SIGNALS_ENVIRONMENT" || "$APP_SIGNALS_ENVIRONMENT" =~ $ENVIRONMENT_PATTERN ]] \
  || { echo "APP_SIGNALS_ENVIRONMENT 형식: eks:<cluster>/<namespace> (여러 개는 쉼표로 구분)"; exit 1; }
[[ -z "$APP_SIGNALS_EXCLUDED_PATHS" || "$APP_SIGNALS_EXCLUDED_PATHS" =~ $EXCLUDED_PATHS_PATTERN ]] \
  || { echo "APP_SIGNALS_EXCLUDED_PATHS 형식: /<경로> (여러 개는 쉼표로 구분, 빼지 않으려면 none)"; exit 1; }

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${DIR}/../deploy-common.sh"
# 빌드에 쓸 파이썬. BUILD_PYTHON 을 주면 그것만 쓴다 (env.example 의 기본값은 저장소 루트 기준 상대 경로이므로
# 어느 디렉터리에서 불러도 찾게 저장소 루트 기준으로도 본다). 주지 않았을 때만 이 폴더의 .venv 를 쓰고, 없으면 만든다.
REPO_ROOT="$(cd "${DIR}/../.." && pwd)"
if [[ -n "${BUILD_PYTHON:-}" ]]; then
  PY="$BUILD_PYTHON"
  if [[ "$PY" == */* && "$PY" != /* && -x "${REPO_ROOT}/${PY}" ]]; then PY="${REPO_ROOT}/${PY}"; fi
else
  PY="${DIR}/.venv/bin/python"
fi
MODE="${1:-deploy}"

if [[ "$MODE" == "cleanup" ]]; then
  read -r -p "스택 '${STACK_NAME}' (Application Signals MCP 런타임, Gateway 타깃) 를 삭제합니다. 계속할까요? [y/N] " ans
  [[ "$ans" == "y" || "$ans" == "Y" ]] || { echo "취소"; exit 0; }
  aws cloudformation delete-stack --stack-name "$STACK_NAME"
  aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
  echo "삭제 완료 (아티팩트 버킷의 appsignals-mcp/ 객체는 남습니다)"; exit 0
fi
[[ "$MODE" == "deploy" || "$MODE" == "plan" ]] || { echo "사용법: deploy.sh [plan|cleanup]"; exit 1; }
# BUILD_PYTHON 을 줬는데 실행할 수 없으면 여기서 멈춘다. 쓰지도 않을 .venv 를 만들고 나서 실패하지 않는다
if [[ -n "${BUILD_PYTHON:-}" ]] && ! command -v "$PY" >/dev/null 2>&1; then
  echo "BUILD_PYTHON 을 실행할 수 없습니다: ${BUILD_PYTHON} (절대 경로이거나 저장소 루트 ${REPO_ROOT} 기준 경로여야 합니다)" >&2
  exit 1
fi

stack_export() { aws cloudformation list-exports --query "Exports[?Name=='$1'].Value" --output text; }
stack_status() {
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].StackStatus" --output text 2>/dev/null || true
}
stack_output() {
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text 2>/dev/null || true
}
stack_parameter() {
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
    --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue | [0]" --output text
}

# 스택 상태와, 변수를 주지 않았을 때 유지할 파라미터 값을 빌드 전에 정한다 (읽기 호출만)
STATUS="$(stack_status)"
if [[ -z "$STATUS" || "$STATUS" == "REVIEW_IN_PROGRESS" ]]; then TYPE=CREATE; else TYPE=UPDATE; fi
if [[ -z "$ENABLE_GATEWAY_TARGET" ]]; then
  if [[ "$TYPE" == "CREATE" ]]; then
    ENABLE_GATEWAY_TARGET=false
  else
    ENABLE_GATEWAY_TARGET="$(stack_parameter EnableGatewayTarget)"
    # 현재 값을 읽지 못하면 추측하지 않고 멈춘다 (false 로 떨어지면 타깃 삭제가 된다)
    [[ "$ENABLE_GATEWAY_TARGET" == "true" || "$ENABLE_GATEWAY_TARGET" == "false" ]] \
      || { echo "스택의 EnableGatewayTarget 값을 읽지 못했습니다. ENABLE_GATEWAY_TARGET 을 명시하세요"; exit 1; }
    echo "ENABLE_GATEWAY_TARGET 미지정 → 스택의 현재 값 유지: ${ENABLE_GATEWAY_TARGET}"
  fi
fi
if [[ -z "$APP_SIGNALS_ENVIRONMENT" ]]; then
  if [[ "$TYPE" == "UPDATE" ]]; then
    APP_SIGNALS_ENVIRONMENT="$(stack_parameter AllowedEnvironments)"
  fi
  # 새 스택이거나 스택에 값이 없으면 추측하지 않고 멈춘다 (허용 환경이 없으면 서버가 시작하지 않는다)
  [[ "$APP_SIGNALS_ENVIRONMENT" =~ $ENVIRONMENT_PATTERN ]] \
    || { echo "APP_SIGNALS_ENVIRONMENT 를 지정하세요 (예: eks:<cluster>/<namespace>). 스택에 유지할 값이 없습니다"; exit 1; }
  echo "APP_SIGNALS_ENVIRONMENT 미지정 → 스택의 현재 값 유지: ${APP_SIGNALS_ENVIRONMENT}"
fi
if [[ -z "$APP_SIGNALS_EXCLUDED_PATHS" ]]; then
  if [[ "$TYPE" == "UPDATE" ]]; then
    APP_SIGNALS_EXCLUDED_PATHS="$(stack_parameter ExcludedOperationPaths)"
  fi
  if [[ "$APP_SIGNALS_EXCLUDED_PATHS" =~ $EXCLUDED_PATHS_PATTERN ]]; then
    echo "APP_SIGNALS_EXCLUDED_PATHS 미지정 → 스택의 현재 값 유지: ${APP_SIGNALS_EXCLUDED_PATHS}"
  else
    # 새 스택이거나 이 파라미터가 생기기 전의 스택: 제외를 끈 채로 배포하지 않는다
    APP_SIGNALS_EXCLUDED_PATHS="$DEFAULT_EXCLUDED_PATHS"
    echo "APP_SIGNALS_EXCLUDED_PATHS 미지정 → 기본값: ${APP_SIGNALS_EXCLUDED_PATHS}"
  fi
fi

# 빌드 환경 (pip 만 있으면 된다. 의존성은 대상 플랫폼 휠을 내려받아 zip 에 넣는다)
if [[ -z "${BUILD_PYTHON:-}" && ! -x "$PY" ]]; then
  python3 -m venv "${DIR}/.venv"
fi
"$PY" "${DIR}/build.py"

BUCKET="$(stack_export "${ENV_NAME}-ArtifactsBucket")"
[[ -n "$BUCKET" && "$BUCKET" != "None" ]] || { echo "기반 스택(${ENV_NAME}-bootstrap)이 없습니다"; exit 1; }
GATEWAY_ID="$(stack_export "${ENV_NAME}-GatewayId")"
[[ -n "$GATEWAY_ID" && "$GATEWAY_ID" != "None" ]] || { echo "Gateway 스택(${ENV_NAME}-gateway)이 없습니다"; exit 1; }
# Gateway 스택은 역할을 Export 하지 않는다 → 조회해서 이름만 넘긴다 (읽기 호출)
GATEWAY_ROLE_ARN="$(aws bedrock-agentcore-control get-gateway --gateway-identifier "$GATEWAY_ID" --query roleArn --output text)"
GATEWAY_ROLE_NAME="${GATEWAY_ROLE_ARN##*/}"

# 내용 해시를 키에 포함 → 코드/의존성 변경 시에만 런타임 버전이 올라간다
CODE_KEY="appsignals-mcp/code/appsignals-mcp-$(shasum -a 256 "${DIR}/build/appsignals-mcp.zip" | cut -c1-12).zip"
# 키가 내용 해시라 이미 있으면 같은 파일이다 (버전 관리 버킷에 같은 내용의 새 버전을 쌓지 않는다)
if ! aws s3api head-object --bucket "$BUCKET" --key "$CODE_KEY" >/dev/null 2>&1; then
  aws s3 cp "${DIR}/build/appsignals-mcp.zip" "s3://${BUCKET}/${CODE_KEY}" --only-show-errors
fi

# change set 은 deploy-common.sh 의 신원 검사 대상 명령이 아니므로 직접 검사한다
assert_deployment_identity

TARGET_BEFORE="$(stack_output GatewayTargetId)"
CHANGE_SET="deploy-$(date -u +%Y%m%d%H%M%S)"

aws cloudformation create-change-set \
  --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET" --change-set-type "$TYPE" \
  --template-body "file://${DIR}/template.yaml" \
  --parameters "ParameterKey=EnvName,ParameterValue=${ENV_NAME}" "ParameterKey=CodeKey,ParameterValue=${CODE_KEY}" \
               "ParameterKey=EnableGatewayTarget,ParameterValue=${ENABLE_GATEWAY_TARGET}" \
               "ParameterKey=GatewayRoleName,ParameterValue=${GATEWAY_ROLE_NAME}" \
               "ParameterKey=AllowedEnvironments,ParameterValue='${APP_SIGNALS_ENVIRONMENT}'" \
               "ParameterKey=ExcludedOperationPaths,ParameterValue='${APP_SIGNALS_EXCLUDED_PATHS}'" \
  --capabilities CAPABILITY_IAM \
  --tags Key=Project,Value=ai-dbops-workshop Key=Component,Value=dbops-agent \
  --query Id --output text >/dev/null

discard_change_set() {
  aws cloudformation delete-change-set --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET"
  # CREATE change set 만 있던 빈 스택(REVIEW_IN_PROGRESS)은 함께 지운다
  if [[ "$TYPE" == "CREATE" ]]; then
    aws cloudformation delete-stack --stack-name "$STACK_NAME"
    aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
  fi
}

if ! aws cloudformation wait change-set-create-complete --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET" 2>/dev/null; then
  REASON="$(aws cloudformation describe-change-set --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET" --query StatusReason --output text)"
  discard_change_set
  if [[ "$REASON" == *"didn't contain changes"* || "$REASON" == *"No updates are to be performed"* ]]; then
    echo "변경 없음 (code key: ${CODE_KEY})"
    aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
      --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
    exit 0
  fi
  echo "change set 생성 실패: ${REASON}"; exit 1
fi

echo "change set ${CHANGE_SET} (${TYPE}) — code key: ${CODE_KEY}, EnableGatewayTarget=${ENABLE_GATEWAY_TARGET}, AllowedEnvironments=${APP_SIGNALS_ENVIRONMENT}, ExcludedOperationPaths=${APP_SIGNALS_EXCLUDED_PATHS}"
CHANGES="$(aws cloudformation describe-change-set --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET" \
  --query "Changes[].ResourceChange.[Action,LogicalResourceId,ResourceType,Replacement]" --output text)"
echo "$CHANGES"

if [[ "$MODE" == "plan" ]]; then
  discard_change_set
  echo "plan 만 수행했습니다 (실행 안 함)"; exit 0
fi

aws cloudformation execute-change-set --stack-name "$STACK_NAME" --change-set-name "$CHANGE_SET"
if [[ "$TYPE" == "CREATE" ]]; then
  aws cloudformation wait stack-create-complete --stack-name "$STACK_NAME"
else
  aws cloudformation wait stack-update-complete --stack-name "$STACK_NAME"
fi

# 패키지만 바뀌면 타깃 속성은 그대로라 CloudFormation 이 타깃을 다시 동기화하지 않는다.
# 이미 있던 타깃은 도구 목록을 다시 읽게 한다 (새로 만든 타깃은 생성 때 동기화된다)
if [[ "$ENABLE_GATEWAY_TARGET" == "true" && -n "$TARGET_BEFORE" && "$TARGET_BEFORE" != "None" ]] \
   && grep -q "McpRuntime" <<< "$CHANGES"; then
  aws bedrock-agentcore-control synchronize-gateway-targets \
    --gateway-identifier "$GATEWAY_ID" --target-id-list "$TARGET_BEFORE" --query "targets[].[targetId,status]" --output text
fi

aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
