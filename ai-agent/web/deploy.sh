#!/usr/bin/env bash
# =============================================================================
# AI DBOps 웹 콘솔 배포 (CloudFront + Cognito + 프라이빗 EC2)
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ALLOWED_CIDRS=203.0.113.10/32 ./deploy.sh   # 묶음 + 스택 + 승인 Lambda 갱신
#   ALLOWED_CIDRS= (비움 또는 미설정)                                                         # IP 검사 없이 Cognito 로그인만으로 막음
#   ./deploy.sh package                                                                     # 묶음(zip)만 만들기 (AWS 호출 없음)
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh cleanup                          # 웹 콘솔 스택 삭제
# 사전 조건: <ENV_NAME>-bootstrap, -harness, -executor, -workflow 스택, <INFRA_PREFIX> networking 스택
# 비용: CloudFront 요청·전송량, EC2 t4g.small(약 $12/월), Cognito(소규모 무료 구간)
# =============================================================================
set -euo pipefail

ENV_NAME="${ENV_NAME:-dbops-agent}"
INFRA_PREFIX="${INFRA_PREFIX:-integrated-db-monitoring}"
STACK_NAME="${ENV_NAME}-console-web"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${DIR}/../gateway/.venv/bin/python"
[[ -x "$PY" ]] || PY=python3

package() {
  if [[ ! -f "${DIR}/../console/web/dist/index.html" || "${REBUILD_UI:-1}" == "1" ]]; then
    command -v npm >/dev/null || { echo "Node.js(npm) 가 필요합니다: 화면 빌드"; exit 1; }
    (cd "${DIR}/../console/web" && npm ci --no-audit --no-fund --silent && npm run build --silent)
  fi
  "$PY" "${DIR}/package.py"
}

if [[ "${1:-}" == "package" ]]; then
  package; exit 0
fi

: "${AWS_PROFILE:?AWS_PROFILE 환경변수를 설정하세요}"
: "${AWS_REGION:?AWS_REGION 환경변수를 설정하세요}"
export AWS_DEFAULT_PROFILE="$AWS_PROFILE" AWS_PROFILE AWS_REGION

if [[ "${1:-}" == "cleanup" ]]; then
  read -r -p "스택 '${STACK_NAME}' (CloudFront, Cognito 사용자 풀, EC2) 를 삭제합니다. 사용자 계정도 지워집니다. 계속할까요? [y/N] " ans
  [[ "$ans" == "y" || "$ans" == "Y" ]] || { echo "취소"; exit 0; }
  aws cloudformation delete-stack --stack-name "$STACK_NAME"
  aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
  echo "삭제 완료. 승인 Lambda 의 Cognito 설정을 끄려면: COGNITO_USER_POOL_ID= 로 workflow 스택 파라미터를 비우세요"
  exit 0
fi

# 접속 허용 IP. 비우면 CloudFront IP 허용 함수를 만들지 않는다 (Cognito 로그인만으로 막음)
ALLOWED_CIDRS="${ALLOWED_CIDRS:-}"
if [[ -z "$ALLOWED_CIDRS" ]]; then
  echo "주의: ALLOWED_CIDRS 가 비어 있어 IP 검사 없이 배포합니다 (Cognito 로그인만으로 막음). 다시 켜려면 ALLOWED_CIDRS=<IP>/32 로 실행"
fi

ZIP="$(package | tail -1)"
BUCKET="$(aws cloudformation list-exports --query "Exports[?Name=='${ENV_NAME}-ArtifactsBucket'].Value" --output text)"
[[ -n "$BUCKET" && "$BUCKET" != "None" ]] || { echo "${ENV_NAME}-ArtifactsBucket Export 가 없습니다"; exit 1; }
CODE_KEY="console-web/$(basename "$ZIP")"
aws s3 cp "$ZIP" "s3://${BUCKET}/${CODE_KEY}" --only-show-errors

# AMI 고정: 이미 있는 인스턴스면 그 AMI 를 그대로 쓴다 (설정만 바꿀 때 인스턴스 교체 방지)
CUR_INSTANCE="$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text 2>/dev/null || true)"
if [[ "$CUR_INSTANCE" == i-* ]]; then
  AMI_ID="$(aws ec2 describe-instances --instance-ids "$CUR_INSTANCE" --query 'Reservations[0].Instances[0].ImageId' --output text)"
else
  AMI_ID="$(aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 \
    --query Parameter.Value --output text)"
fi
[[ "$AMI_ID" == ami-* ]] || { echo "AMI 를 정하지 못했습니다"; exit 1; }
# 서버 OS 를 새 AMI 로 올리려면: UPDATE_AMI=1 (인스턴스 교체 → VPC origin 을 먼저 떼야 하므로 cleanup 후 재배포 권장)
if [[ "${UPDATE_AMI:-0}" == "1" ]]; then
  AMI_ID="$(aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 --query Parameter.Value --output text)"
fi

PREFIX_LIST="$(aws ec2 describe-managed-prefix-lists \
  --filters Name=prefix-list-name,Values=com.amazonaws.global.cloudfront.origin-facing \
  --query 'PrefixLists[0].PrefixListId' --output text)"
[[ "$PREFIX_LIST" == pl-* ]] || { echo "CloudFront 접두사 목록을 찾지 못했습니다"; exit 1; }

aws cloudformation deploy \
  --stack-name "$STACK_NAME" \
  --template-file "${DIR}/console-web.yaml" \
  --parameter-overrides "EnvName=${ENV_NAME}" "InfraPrefix=${INFRA_PREFIX}" "CodeKey=${CODE_KEY}" \
    "CloudFrontPrefixListId=${PREFIX_LIST}" "AllowedCidrs=${ALLOWED_CIDRS}" "AmiId=${AMI_ID}" \
    ${INSTANCE_TYPE:+"InstanceType=${INSTANCE_TYPE}"} ${MFA_MODE:+"MfaMode=${MFA_MODE}"} \
  --capabilities CAPABILITY_NAMED_IAM \
  --tags Project=ai-dbops-workshop Component=dbops-agent \
  --no-fail-on-empty-changeset

out() { aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
POOL_ID="$(out UserPoolId)"; CLIENT_ID="$(out UserPoolClientId)"; INSTANCE_ID="$(out InstanceId)"

# 승인 Lambda 가 웹 콘솔 사용자의 Cognito 토큰을 받도록 workflow 스택을 갱신한다 (새 승인 코드 포함)
COGNITO_USER_POOL_ID="$POOL_ID" COGNITO_CLIENT_ID="$CLIENT_ID" "${DIR}/../workflow/deploy.sh"

# 실행 중인 서비스가 새 묶음을 받도록 재시작 (첫 배포 직후에는 SSM 등록 전이라 실패할 수 있다. 그때는 스스로 받는다)
aws ssm send-command --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
  --comment "dbops console-web restart" --parameters 'commands=["systemctl restart dbops-console"]' \
  --query Command.CommandId --output text >/dev/null 2>&1 \
  && echo "서비스 재시작 요청 완료" || echo "재시작 요청 생략 (인스턴스가 아직 SSM 에 등록되지 않음)"

cat <<EOF

웹 콘솔: $(out ConsoleUrl)
사용자 만들기 (셀프 가입 없음, 처음 로그인 때 비밀번호 변경 + MFA 등록):
  aws cognito-idp admin-create-user --user-pool-id ${POOL_ID} --username <email> \\
    --user-attributes Name=email,Value=<email> Name=email_verified,Value=true
승인 권한 주기:
  aws cognito-idp admin-add-user-to-group --user-pool-id ${POOL_ID} --username <email> --group-name $(out ApproverGroup)
서버 로그: aws ssm start-session --target ${INSTANCE_ID}  →  sudo journalctl -u dbops-console -f
EOF
