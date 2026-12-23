#!/usr/bin/env bash
# =============================================================================
# 에이전트 기반 스택 배포 (아티팩트 버킷, SG, 계정 시크릿, DB 계정 부트스트랩)
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh            # 배포 (계정 부트스트랩 포함)
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh rerun      # 계정 부트스트랩만 다시 실행
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh cleanup    # 스택 삭제 (DB 계정은 남음)
#   DB_ENGINES=postgresql,mysql ...  # 쓰는 엔진만 (기본: postgresql,mysql,sqlserver). 이후 스택은 이 스택을 따른다
# 사전 조건: Workshop 인프라(integrated-db-monitoring-network/db/cache) 배포 완료
# =============================================================================
set -euo pipefail

ENV_NAME="${ENV_NAME:-dbops-agent}"
STACK_NAME="${ENV_NAME}-bootstrap"
: "${AWS_PROFILE:?AWS_PROFILE 환경변수를 설정하세요}"
: "${AWS_REGION:?AWS_REGION 환경변수를 설정하세요}"
# AWS_DEFAULT_PROFILE 이 다른 값이어도 지정 프로파일을 쓰도록 맞춘다
export AWS_DEFAULT_PROFILE="$AWS_PROFILE" AWS_PROFILE AWS_REGION ENV_NAME

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${DIR}/../deploy-common.sh"
PARAMS=("EnvName=${ENV_NAME}" "InfraPrefix=${INFRA_PREFIX:-integrated-db-monitoring}")
[[ -n "${VPC_CIDR:-}" ]] && PARAMS+=("VpcCidr=$VPC_CIDR")
[[ -n "${MASTER_USERNAME:-}" ]] && PARAMS+=("MasterUsername=$MASTER_USERNAME")
[[ -n "${MASTER_PASSWORD_SECRET_NAME:-}" ]] && PARAMS+=("MasterPasswordSecretName=$MASTER_PASSWORD_SECRET_NAME")
[[ -n "${POSTGRESQL_MASTER_SECRET_ARN:-}" ]] && PARAMS+=("PostgreSQLMasterSecretArn=$POSTGRESQL_MASTER_SECRET_ARN")
[[ -n "${MYSQL_MASTER_SECRET_ARN:-}" ]] && PARAMS+=("MySQLMasterSecretArn=$MYSQL_MASTER_SECRET_ARN")
[[ -n "${SQLSERVER_MASTER_SECRET_ARN:-}" ]] && PARAMS+=("SQLServerMasterSecretArn=$SQLSERVER_MASTER_SECRET_ARN")
# 쓰는 엔진 (쉼표 목록, 비우면 세 엔진). 꺼 둔 엔진의 계정 시크릿·DB 계정·Export 는 만들지 않는다
DB_ENGINES="${DB_ENGINES:-postgresql,mysql,sqlserver}"
db_engines >/dev/null
PARAMS+=("EnablePostgreSQL=$(engine_selected postgresql)" "EnableMySQL=$(engine_selected mysql)" "EnableSQLServer=$(engine_selected sqlserver)")
# 조사 대상을 모니터링 대상 목록에서 읽는 배포는 에이전트 계정을 만들 엔진이 없어도 된다 (template.yaml 의 TargetSource)
PARAMS+=("TargetSource=${TARGET_SOURCE:-prefix}")
[[ -n "${READONLY_USERNAME:-}" ]] && PARAMS+=("ReadonlyUsername=$READONLY_USERNAME")
[[ -n "${ACTION_USERNAME:-}" ]] && PARAMS+=("ActionUsername=$ACTION_USERNAME")
# 같은 엔진의 DB 를 더 조치 대상으로 쓸 때 (콘솔의 배포 마법사가 넘긴다):
#   EXTRA_ACTION_TARGETS      <엔진>!<종류>!<식별자>!<주소>!<포트> 를 쉼표로 이은 목록
#   EXTRA_MASTER_SECRET_ARNS  같은 순서의 마스터 시크릿 ARN (쉼표로 이은 목록)
#   EXTRA_RETIRED_TARGETS     전에 추가 대상이었다가 빠진 DB 의 식별자 (쉼표로 이은 목록). 그 DB 의 계정 시크릿은 남아 있고
#                             (다시 더하면 같은 계정을 그대로 쓴다), 스택을 지울 때 부트스트랩 Lambda 가 지운다
# 넘기지 않으면 "없음" 으로 맞춘다. 추가 대상을 뺄 때 EXTRA_RETIRED_TARGETS 에 적지 않으면 그 DB 의 계정 시크릿이 남는다.
EXTRA_TARGETS_JSON="$(EXTRA_ACTION_TARGETS="${EXTRA_ACTION_TARGETS:-}" EXTRA_MASTER_SECRET_ARNS="${EXTRA_MASTER_SECRET_ARNS:-}" \
  "${BUILD_PYTHON:-python3}" "${DIR}/extra_targets.py")"
PARAMS+=("ExtraTargets=${EXTRA_TARGETS_JSON}" "ExtraMasterSecretArns=${EXTRA_MASTER_SECRET_ARNS:-}"
         "ExtraRetiredTargets=${EXTRA_RETIRED_TARGETS:-}")

stack_output() {
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

case "${1:-deploy}" in
  cleanup)
    read -r -p "스택 '${STACK_NAME}' 를 삭제합니다 (버킷이 비어 있어야 함, DB 계정은 남음). 계속할까요? [y/N] " ans
    [[ "$ans" == "y" || "$ans" == "Y" ]] || { echo "취소"; exit 0; }
    aws cloudformation delete-stack --stack-name "$STACK_NAME"
    aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
    echo "삭제 완료"; exit 0 ;;
  rerun)
    aws lambda invoke --function-name "${ENV_NAME}-db-bootstrap" --payload '{"action":"run"}' \
      --cli-binary-format raw-in-base64-out /dev/stdout
    echo; exit 0 ;;
  deploy) ;;
  *) echo "사용법: $0 [deploy|rerun|cleanup]"; exit 1 ;;
esac

COMMON_ARGS=(--stack-name "$STACK_NAME" --template-file "${DIR}/template.yaml" --capabilities CAPABILITY_IAM
  --tags Project=ai-dbops-workshop Component=dbops-agent --no-fail-on-empty-changeset)

# 1단계: 버킷/SG/시크릿 (코드 키가 아직 없으면 Lambda 없이 생성)
if ! aws cloudformation describe-stacks --stack-name "$STACK_NAME" >/dev/null 2>&1; then
  aws cloudformation deploy "${COMMON_ARGS[@]}" --parameter-overrides "${PARAMS[@]}"
fi
BUCKET="$(stack_output ArtifactsBucket)"
printf 'ArtifactsBucket=%s\n' "$BUCKET"

# 2단계: Lambda 패키지 업로드 후 부트스트랩 실행
"${BUILD_PYTHON:-python3}" "${DIR}/build.py"
CODE_KEY="bootstrap/db-bootstrap-$(shasum -a 256 "${DIR}/build/db-bootstrap.zip" | cut -c1-12).zip"
aws s3 cp "${DIR}/build/db-bootstrap.zip" "s3://${BUCKET}/${CODE_KEY}" --only-show-errors

aws cloudformation deploy "${COMMON_ARGS[@]}" \
  --parameter-overrides "${PARAMS[@]}" "BootstrapCodeKey=${CODE_KEY}" "RunVersion=${RUN_VERSION:-1}"

aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
