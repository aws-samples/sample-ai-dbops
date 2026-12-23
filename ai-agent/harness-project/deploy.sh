#!/usr/bin/env bash
# =============================================================================
# AgentCore Harness 배포
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh          # 렌더링 + 배포
#   AWS_PROFILE=<profile> AWS_REGION=us-east-1 ./deploy.sh cleanup  # 스택 삭제
# 사전 조건: <ENV_NAME>-gateway 스택 배포 완료
# prompts/investigator.md 를 기본 system prompt 로 템플릿에 주입합니다.
#
# Harness 는 VPC 모드로 돈다: 세션은 기반 인프라의 프라이빗 서브넷(Export <INFRA_PREFIX>-VpcId, -PrivateSubnets)에서
# 돌고, 관리형 이미지는 이 리전의 사설 ECR 에서 받는다. 그 경로의 VPC 엔드포인트(ecr.api, ecr.dkr, bedrock-runtime
# 인터페이스 + S3 게이트웨이)는 이 스크립트가 VPC 를 읽어 정한다 (읽기 전용 ec2 describe-* 만 부른다):
#   - 같은 서비스의 프라이빗 DNS 인터페이스 엔드포인트가 VPC 에 이미 있으면 만들지 않고 그것을 쓴다
#     (VPC 에 하나만 둘 수 있다. 그 엔드포인트의 보안 그룹이 프라이빗 서브넷의 HTTPS 를 받아야 한다)
#   - 인터페이스 엔드포인트는 가용 영역마다 서브넷 하나에 둔다. VPC CIDR 이 여러 개이거나 VPC 의 DNS 지원·DNS 호스트
#     이름이 꺼져 있으면 만들지 않는다 (그때 세션은 NAT 로 이미지를 받는다)
#   - S3 게이트웨이 엔드포인트는 프라이빗 서브넷의 라우팅 테이블 가운데 S3 게이트웨이 엔드포인트가 아직 없는 것에만 붙인다
#   HARNESS_VPC_ENDPOINTS=none  엔드포인트를 하나도 만들지 않는다 (NAT 로만 나간다. 기본값 auto)
# 인터페이스 엔드포인트는 가용 영역마다 시간당 요금이 있다 (서비스 하나·AZ 하나에 월 약 $7 + 처리 GB 당 요금).
# =============================================================================
set -euo pipefail

ENV_NAME="${ENV_NAME:-dbops-agent}"
STACK_NAME="${ENV_NAME}-harness"
: "${AWS_PROFILE:?AWS_PROFILE 환경변수를 설정하세요}"
: "${AWS_REGION:?AWS_REGION 환경변수를 설정하세요}"
export AWS_DEFAULT_PROFILE="$AWS_PROFILE" AWS_PROFILE AWS_REGION

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${DIR}/../deploy-common.sh"
PARAMS=("EnvName=${ENV_NAME}")
[[ -n "${HARNESS_NAME:-}" ]] && PARAMS+=("HarnessName=${HARNESS_NAME}")
[[ -n "${MODEL_ID:-}" ]] && PARAMS+=("ModelId=${MODEL_ID}")
[[ -n "${INFERENCE_PROFILE_MODEL_NAME:-}" ]] && PARAMS+=("InferenceProfileModelName=${INFERENCE_PROFILE_MODEL_NAME}")
INFRA_PREFIX="${INFRA_PREFIX:-integrated-db-monitoring}"
PARAMS+=("InfraPrefix=${INFRA_PREFIX}")

if [[ "${1:-}" == "cleanup" ]]; then
  read -r -p "스택 '${STACK_NAME}' (Harness) 를 삭제합니다. 계속할까요? [y/N] " ans
  [[ "$ans" == "y" || "$ans" == "Y" ]] || { echo "취소"; exit 0; }
  aws cloudformation delete-stack --stack-name "$STACK_NAME"
  aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
  echo "삭제 완료"; exit 0
fi

mkdir -p "${DIR}/build"
python3 - "$DIR" <<'EOF'
import json, sys, pathlib
d = pathlib.Path(sys.argv[1])
prompt = (d / "prompts" / "investigator.md").read_text(encoding="utf-8")
tpl = (d / "template.yaml").read_text(encoding="utf-8")
assert '"__SYSTEM_PROMPT__"' in tpl
# JSON 문자열은 YAML double-quoted scalar 로도 유효
tpl = tpl.replace('"__SYSTEM_PROMPT__"', json.dumps(prompt, ensure_ascii=False))
(d / "build" / "template.rendered.yaml").write_text(tpl, encoding="utf-8")
print(f"system prompt: {len(prompt.splitlines())} lines, {len(prompt)} chars")
EOF

# lifecycle hook Lambda 패키지 (표준 라이브러리 + boto3 만 사용)
(cd "${DIR}/hook" && rm -f "${DIR}/build/hook.zip" && zip -q -X "${DIR}/build/hook.zip" hook.py)
BUCKET="$(aws cloudformation list-exports --query "Exports[?Name=='${ENV_NAME}-ArtifactsBucket'].Value" --output text)"
HOOK_KEY="harness/hook-$(shasum -a 256 "${DIR}/hook/hook.py" | cut -c1-12).zip"
aws s3 cp "${DIR}/build/hook.zip" "s3://${BUCKET}/${HOOK_KEY}" --only-show-errors

# ── VPC 모드 네트워크: 엔드포인트를 만들지, 이미 있는 것을 쓸지 정한다 ──
export_value() {
  aws cloudformation list-exports --query "Exports[?Name=='$1'].Value" --output text
}
VPC_ID="$(export_value "${INFRA_PREFIX}-VpcId")"
PRIVATE_SUBNETS="$(export_value "${INFRA_PREFIX}-PrivateSubnets")"
if [[ ! "$VPC_ID" =~ ^vpc-[0-9a-f]{8,17}$ ]]; then
  echo "Export ${INFRA_PREFIX}-VpcId 가 없거나 VPC ID 가 아닙니다." >&2; exit 1
fi
if [[ ! "$PRIVATE_SUBNETS" =~ ^subnet-[0-9a-f]{8,17}(,subnet-[0-9a-f]{8,17})*$ ]]; then
  echo "Export ${INFRA_PREFIX}-PrivateSubnets 가 없거나 서브넷 ID 목록이 아닙니다." >&2; exit 1
fi
HARNESS_VPC_ENDPOINTS="${HARNESS_VPC_ENDPOINTS:-auto}"
if [[ "$HARNESS_VPC_ENDPOINTS" != "auto" && "$HARNESS_VPC_ENDPOINTS" != "none" ]]; then
  echo "HARNESS_VPC_ENDPOINTS 는 auto 또는 none 이어야 합니다." >&2; exit 1
fi
# 이 스택이 이미 만든 엔드포인트는 "VPC 에 이미 있는 것" 으로 세지 않는다 (다시 배포해도 그대로 둔다)
OWN_ENDPOINTS="$(aws cloudformation describe-stack-resources --stack-name "$STACK_NAME" \
  --query "StackResources[?ResourceType=='AWS::EC2::VPCEndpoint'].PhysicalResourceId" --output text 2>/dev/null || true)"
VPC_JSON="$(aws ec2 describe-vpcs --vpc-ids "$VPC_ID" --output json)"
DNS_SUPPORT="$(aws ec2 describe-vpc-attribute --vpc-id "$VPC_ID" --attribute enableDnsSupport --query EnableDnsSupport.Value --output text)"
DNS_HOSTNAMES="$(aws ec2 describe-vpc-attribute --vpc-id "$VPC_ID" --attribute enableDnsHostnames --query EnableDnsHostnames.Value --output text)"
SUBNETS_JSON="$(aws ec2 describe-subnets --subnet-ids ${PRIVATE_SUBNETS//,/ } --output json)"
ROUTES_JSON="$(aws ec2 describe-route-tables --filters "Name=vpc-id,Values=${VPC_ID}" --output json)"
ENDPOINTS_JSON="$(aws ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=${VPC_ID}" \
  "Name=vpc-endpoint-state,Values=pendingAcceptance,pending,available" --output json)"
NETWORK_PARAMS="$(MODE="$HARNESS_VPC_ENDPOINTS" REGION="$AWS_REGION" SUBNET_ORDER="$PRIVATE_SUBNETS" OWN="$OWN_ENDPOINTS" \
  VPC_JSON="$VPC_JSON" DNS_SUPPORT="$DNS_SUPPORT" DNS_HOSTNAMES="$DNS_HOSTNAMES" SUBNETS_JSON="$SUBNETS_JSON" \
  ROUTES_JSON="$ROUTES_JSON" ENDPOINTS_JSON="$ENDPOINTS_JSON" python3 - <<'EOF'
import json, os, sys
env = os.environ
region, own = env["REGION"], set(env.get("OWN", "").split())
order = env["SUBNET_ORDER"].split(",")
vpc = json.loads(env["VPC_JSON"])["Vpcs"][0]
cidrs = [a["CidrBlock"] for a in vpc.get("CidrBlockAssociationSet") or []
         if (a.get("CidrBlockState") or {}).get("State") == "associated"] or [vpc["CidrBlock"]]
subnets = {s["SubnetId"]: s for s in json.loads(env["SUBNETS_JSON"])["Subnets"]}
endpoints = [e for e in json.loads(env["ENDPOINTS_JSON"])["VpcEndpoints"] if e["VpcEndpointId"] not in own]
say = lambda text: print(text, file=sys.stderr)
say("Harness 서브넷: " + ", ".join(f"{i} ({subnets[i].get('AvailabilityZoneId', '?')})" for i in order if i in subnets)
    + " — AgentCore VPC 모드가 지원하는 가용 영역 ID 여야 합니다")
# 인터페이스 엔드포인트: 가용 영역마다 서브넷 하나
zones, chosen = set(), []
for subnet_id in order:
    zone = (subnets.get(subnet_id) or {}).get("AvailabilityZone")
    if zone and zone not in zones:
        zones.add(zone)
        chosen.append(subnet_id)
interface = env["MODE"] == "auto"
if interface and len(cidrs) > 1:
    say(f"VPC 에 CIDR 블록이 {len(cidrs)}개라 인터페이스 엔드포인트를 만들지 않습니다 (세션은 NAT 로 나갑니다)")
    interface = False
if interface and not (env["DNS_SUPPORT"] == "True" and env["DNS_HOSTNAMES"] == "True"):
    say("VPC 의 DNS 지원 또는 DNS 호스트 이름이 꺼져 있어 인터페이스 엔드포인트를 만들지 않습니다 (세션은 NAT 로 나갑니다)")
    interface = False
params = {"VpcCidr": cidrs[0], "EndpointSubnetIds": ",".join(chosen) if interface else ""}
for parameter, service in (("CreateEcrApiEndpoint", "ecr.api"), ("CreateEcrDkrEndpoint", "ecr.dkr"),
                           ("CreateBedrockRuntimeEndpoint", "bedrock-runtime")):
    name = f"com.amazonaws.{region}.{service}"
    theirs = [e["VpcEndpointId"] for e in endpoints if e.get("ServiceName") == name
              and e.get("VpcEndpointType") == "Interface" and e.get("PrivateDnsEnabled")]
    if theirs:
        say(f"{name}: VPC 에 이미 있는 엔드포인트 {', '.join(theirs)} 를 씁니다 (그 보안 그룹이 HTTPS 443 을 받아야 합니다)")
    params[parameter] = "true" if interface and not theirs else "false"
# S3 게이트웨이 엔드포인트: 서브넷의 라우팅 테이블 (명시적 연결이 없으면 기본 테이블) 가운데 아직 S3 엔드포인트가 없는 것
tables, main = {}, None
for table in json.loads(env["ROUTES_JSON"])["RouteTables"]:
    for association in table.get("Associations") or []:
        if association.get("SubnetId"):
            tables[association["SubnetId"]] = table["RouteTableId"]
        elif association.get("Main"):
            main = table["RouteTableId"]
wanted = sorted({tables.get(subnet_id) or main for subnet_id in order} - {None})
covered = {table for e in endpoints if e.get("ServiceName") == f"com.amazonaws.{region}.s3"
           and e.get("VpcEndpointType") == "Gateway" for table in e.get("RouteTableIds") or []}
if covered & set(wanted):
    say("S3 게이트웨이 엔드포인트가 이미 붙은 라우팅 테이블: " + ", ".join(sorted(covered & set(wanted))))
params["S3EndpointRouteTableIds"] = ",".join(t for t in wanted if t not in covered) if env["MODE"] == "auto" else ""
for key, value in params.items():
    print(f"{key}={value}")
EOF
)"
while IFS= read -r line; do PARAMS+=("$line"); done <<< "$NETWORK_PARAMS"
echo "네트워크 파라미터:"; printf '  %s\n' $NETWORK_PARAMS

aws cloudformation deploy \
  --stack-name "$STACK_NAME" \
  --template-file "${DIR}/build/template.rendered.yaml" \
  --parameter-overrides "${PARAMS[@]}" "HookCodeKey=${HOOK_KEY}" \
  --capabilities CAPABILITY_IAM \
  --tags Project=ai-dbops-workshop Component=dbops-agent \
  --no-fail-on-empty-changeset

aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
