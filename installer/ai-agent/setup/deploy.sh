#!/bin/bash
# ─────────────────────────────────────────────────────────────────────
# AIOps Agent 배포 스크립트
# ─────────────────────────────────────────────────────────────────────
#
# 사용법:
#   ./deploy.sh [환경] [리전]
#   ./deploy.sh prod ap-northeast-2
#
# 필수 조건:
#   - AWS CLI v2 설치 및 인증 설정
#   - Python 및 pip (Python 3.12 Lambda용 wheel 다운로드)
#   - zip
#   - 직접 실행: INSTALLER_PROJECT_NAME을 모니터링 설치 프로젝트 이름으로 설정
#   - 기존 이름의 리소스는 이 설치의 AWS 소유권 태그가 있어야 갱신할 수 있음
# ─────────────────────────────────────────────────────────────────────

set -euo pipefail

# 상대 경로(config/, lambda/, setup/) 기준을 ai-agent/ 로 고정 — 어디서 실행해도 동일하게 동작
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AIOPS_AGENT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${AIOPS_AGENT_DIR}"

# Durable T1 migration is explicit. Validate before any cloud mutation in this script.
export AI_TRIGGER_POLICY_REQUIRED="${AI_TRIGGER_POLICY_REQUIRED:-true}"
case "${AI_TRIGGER_POLICY_REQUIRED}" in true|false) ;; *) echo "Invalid AI_TRIGGER_POLICY_REQUIRED" >&2; exit 1;; esac
if [ "${AI_TRIGGER_POLICY_REQUIRED}" = "true" ]; then
    if [ "${ENABLE_AI_TRIGGER:-false}" != "true" ]; then
        echo "ERROR: T1 policy requires ENABLE_AI_TRIGGER=true and configured trigger service." >&2
        echo "See docs/ai-trigger-policy_ko.md. Explicit legacy rollback: AI_TRIGGER_POLICY_REQUIRED=false." >&2
        exit 1
    fi
    # 검증 대상 설정 디렉터리는 deploy-trigger.sh 와 동일하게 TRIGGER_CONFIG_DIR 을 따른다
    # (운영자가 커밋된 기본값을 수정하지 않고 별도의 enabled 설정 디렉터리를 쓸 수 있어야 한다).
    export TRIGGER_CONFIG_DIR="${TRIGGER_CONFIG_DIR:-config}"
    [ -d "${TRIGGER_CONFIG_DIR}" ] || { echo "ERROR: TRIGGER_CONFIG_DIR not found: ${TRIGGER_CONFIG_DIR}" >&2; exit 1; }
    python3 -m trigger.service --config "${TRIGGER_CONFIG_DIR}" --validate
    python3 -c 'import os
from trigger.config import load
assert load(os.environ["TRIGGER_CONFIG_DIR"])[0]["enabled"], "Trigger config is disabled"'
    : "${TRIGGER_IMAGE:?Set immutable trigger image}"
    : "${TRIGGER_ROLE_ARN:?Set dedicated trigger IRSA role}"
    : "${AMP_ENDPOINT:?Set actual AMP endpoint}"
fi

# ── DB 로그 수집(db_logs) 산출물 검증 ── [DB-LOGS-VALIDATE BEGIN]
# 클라우드를 바꾸기 전에 끝낸다. 패키지·설정 파일 부재/불량은 항상 중단한다:
# 조용히 빠지면 분석 증거에서 DB 로그가 사라지고 그 사실조차 남지 않는다.
# enabled:false 는 운영자의 정상적인 비활성화 선택이므로 중단하지 않고 분명히 출력한다
# (로그 생산 설정·내보내기를 강제로 켜지 않는다).
[ -f db_logs/__init__.py ] || { echo "ERROR: ai-agent/db_logs 패키지가 없습니다." >&2; exit 1; }
[ -f db_logs/__main__.py ] || { echo "ERROR: ai-agent/db_logs/__main__.py 가 없습니다." >&2; exit 1; }
# 해석 순서는 런타임과 동일: DB_LOG_CONFIG → config/ai-db-logs.yaml
DB_LOG_CONFIG_FILE="${DB_LOG_CONFIG:-config/ai-db-logs.yaml}"
[ -f "${DB_LOG_CONFIG_FILE}" ] || { echo "ERROR: ai-db-logs.yaml 없음: ${DB_LOG_CONFIG_FILE}" >&2; exit 1; }
DB_LOG_VALIDATE_JSON="$(PYTHONPATH="${AIOPS_AGENT_DIR}${PYTHONPATH:+:${PYTHONPATH}}" python3 -m db_logs \
    --validate --config "${DB_LOG_CONFIG_FILE}")" || {
    echo "ERROR: DB 로그 수집 설정 검증 실패: ${DB_LOG_CONFIG_FILE}" >&2; exit 1; }
echo "   db_logs: ${DB_LOG_VALIDATE_JSON}"
DB_LOG_ENABLED="$(python3 -c 'import json,sys;print(str(json.loads(sys.argv[1]).get("enabled")).lower())' \
    "${DB_LOG_VALIDATE_JSON}")"
case "${DB_LOG_ENABLED}" in
    true)  echo "   ✅ DB 로그 수집 활성 (${DB_LOG_CONFIG_FILE})" ;;
    false) echo "   ⚠️  DB 로그 수집 비활성(enabled:false) — 분석 증거에 DB 로그가 포함되지 않습니다." ;;
    *)     echo "ERROR: db_logs --validate 결과의 enabled 를 해석할 수 없습니다." >&2; exit 1 ;;
esac
# [DB-LOGS-VALIDATE END]

# ─── 파라미터 ──────────────────────────────────────────────────────

ENV="${1:-prod}"
# CMN-2: 리전 하드코딩 제거 — 인자($2) > 환경변수 > aws configure 순, 없으면 중단
REGION="${2:-${AWS_REGION:-$(aws configure get region 2>/dev/null || echo '')}}"
if [ -z "${REGION}" ]; then
    echo "ERROR: AWS 리전을 결정할 수 없습니다. 인자로 리전을 전달하거나 AWS_REGION/aws configure 를 설정하세요." >&2
    exit 1
fi

# CMN-3: Bedrock AgentCore Runtime(Harness) ARN 검증 — 환경변수로 받아 CHANGE_ME/빈값이면 중단.
#   (Lambda가 유효하지 않은 ARN으로 배포되면 모든 AI 진단 요청이 런타임 에러가 됨)
#   invoke_agent_runtime 은 agentRuntimeArn 전체 ARN 을 요구한다.
#   형식: arn:aws:bedrock-agentcore:<region>:<account>:runtime/<id> (짧은 ID 아님)
HARNESS_ID="${HARNESS_ID:-CHANGE_ME}"
if [ "${HARNESS_ID}" = "CHANGE_ME" ] || [ -z "${HARNESS_ID}" ]; then
    echo "ERROR: HARNESS_ID (AgentCore Runtime 전체 ARN)를 설정하세요." >&2
    echo "  예: export HARNESS_ID=arn:aws:bedrock-agentcore:${REGION}:<ACCOUNT_ID>:runtime/<ID>" >&2
    echo "  값은 Bedrock 콘솔 → AgentCore → Runtime(Harness) 의 ARN 에서 확인할 수 있습니다." >&2
    exit 1
fi
# [DEFAULT-SAFE] AI 운영 모드: 기본 report_only. 자동 실행은 export OPERATION_MODE=auto_execute
OPERATION_MODE="${OPERATION_MODE:-report_only}"
case "${OPERATION_MODE}" in report_only|auto_execute) ;; *) echo "ERROR: OPERATION_MODE는 report_only 또는 auto_execute" >&2; exit 1;; esac
echo "  AI 운영 모드: ${OPERATION_MODE}"
# [AI-FC-04 후속] 역할 미확인(member-unverified / parent_not_found) 대상 분석 허용 여부.
#   기본 true(진행, 역할 의존 권고만 보수적). 규제·민감 환경은 export ALLOW_UNVERIFIED_ROLE_ANALYSIS=false
ALLOW_UNVERIFIED_ROLE_ANALYSIS="${ALLOW_UNVERIFIED_ROLE_ANALYSIS:-true}"
# B8-H01: fail-open 방지 — OPERATION_MODE/CROSS_REVIEW_ENABLED와 동일하게 true/false만 허용.
case "${ALLOW_UNVERIFIED_ROLE_ANALYSIS}" in true|false) ;; *) echo "ERROR: ALLOW_UNVERIFIED_ROLE_ANALYSIS는 true/false만 허용"; exit 1 ;; esac
echo "  역할 미확인 대상 분석: ${ALLOW_UNVERIFIED_ROLE_ANALYSIS}"
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
PROJECT="aiops"

# Every existing resource must carry this installer's cloud ownership marker.
# This gate also covers direct script execution before SNS/DB/IAM/S3 writes.
INSTALLER_OWNER_TOKEN="$(python3 "${AIOPS_AGENT_DIR}/../console/lib/ai_ownership.py" \
    --region "${REGION}" --account "${ACCOUNT_ID}" --repo "${AIOPS_AGENT_DIR}/..")"
INSTALLER_OWNER_TAG="dbops-installer-owner"

# ─── AI-IMPROVE: Bedrock 전용 모델 설정 · 리포트 전달 · 비동기 실패 처리 ─────────
#   모델 값은 config/model_config.yaml (환경변수로 덮어쓰기 가능). Bedrock 모델 ID만 허용.
MODEL_CFG="config/model_config.yaml"
_mc() { python3 -c "import yaml,sys
with open(sys.argv[2], encoding='utf-8') as stream: d=yaml.safe_load(stream)
if not isinstance(d, dict): sys.exit('ERROR: model config must be a YAML mapping')
k=sys.argv[1].split('.');v=d
for x in k: v=(v or {}).get(x)
print('' if v is None else (','.join(v) if isinstance(v,list) else str(v).lower() if isinstance(v,bool) else v))" "$1" "${MODEL_CFG}"; }
PRIMARY_MODEL_ID="${PRIMARY_MODEL_ID:-$(_mc primary_model_id)}"
CROSS_REVIEW_ENABLED="${CROSS_REVIEW_ENABLED:-$(_mc cross_review.enabled)}"
CROSS_REVIEW_MODEL_ID="${CROSS_REVIEW_MODEL_ID:-$(_mc cross_review.review_model_id)}"
DEBATE_MODEL_ID="${DEBATE_MODEL_ID:-$(_mc cross_review.debate_model_id)}"
CROSS_REVIEW_MAX_ROUNDS="${CROSS_REVIEW_MAX_ROUNDS:-$(_mc cross_review.max_rounds)}"
CROSS_REVIEW_GRADES="${CROSS_REVIEW_GRADES:-$(_mc cross_review.apply_to_grades)}"
REPORT_TAG_KEYS="${REPORT_TAG_KEYS:-$(_mc report_tag_keys)}"
CROSS_REVIEW_ENABLED="${CROSS_REVIEW_ENABLED:-false}"; CROSS_REVIEW_MAX_ROUNDS="${CROSS_REVIEW_MAX_ROUNDS:-3}"
CROSS_REVIEW_GRADES="${CROSS_REVIEW_GRADES:-gold,silver,bronze}"; REPORT_TAG_KEYS="${REPORT_TAG_KEYS:-*}"
[[ "${CROSS_REVIEW_GRADES}" =~ ^[a-z]+(,[a-z]+)*$ ]] || { echo "ERROR: CROSS_REVIEW_GRADES 형식 오류" >&2; exit 1; }
case "${CROSS_REVIEW_ENABLED}" in true|false) ;; *) echo "ERROR: CROSS_REVIEW_ENABLED 는 true/false" >&2; exit 1;; esac
[[ "${CROSS_REVIEW_MAX_ROUNDS}" =~ ^[1-3]$ ]] || { echo "ERROR: CROSS_REVIEW_MAX_ROUNDS 는 1~3" >&2; exit 1; }
CROSS_REVIEW_MAX_TOKENS="${CROSS_REVIEW_MAX_TOKENS:-$(_mc cross_review.max_tokens)}"
CROSS_REVIEW_MAX_TOKENS="${CROSS_REVIEW_MAX_TOKENS:-2000}"
[[ "${CROSS_REVIEW_MAX_TOKENS}" =~ ^[1-9][0-9]{2,3}$ ]] &&
    (( CROSS_REVIEW_MAX_TOKENS >= 256 && CROSS_REVIEW_MAX_TOKENS <= 8192 )) || {
    echo "ERROR: CROSS_REVIEW_MAX_TOKENS 는 256~8192 정수" >&2; exit 1;
}
# Bedrock 모델 ID 형식 검증 (외부 API 키·URL 차단)
for _m in "${PRIMARY_MODEL_ID}" "${CROSS_REVIEW_MODEL_ID}" "${DEBATE_MODEL_ID}"; do
    if [[ -z "$_m" || "$_m" == *"://"* || "$_m" == sk-* ]] || \
       ! [[ "$_m" =~ ^((global|us|eu|apac|jp|au|ca)\.)?(anthropic|openai|amazon|meta|mistral|cohere|ai21|deepseek|qwen|writer)\. || "$_m" == arn:aws*:bedrock:* ]]; then
        echo "ERROR: Bedrock 모델 ID가 아닙니다: '$_m' (외부 LLM API는 지원하지 않음)" >&2; exit 1
    fi
done
echo "  AI 모델: 1차=${PRIMARY_MODEL_ID} | 교차판별=${CROSS_REVIEW_ENABLED} (${CROSS_REVIEW_MODEL_ID}, 최대 ${CROSS_REVIEW_MAX_ROUNDS}회)"

# 리포트(무엇이 문제이고 어떤 조치가 필요한지) 전달 채널 — SNS 토픽 + DynamoDB 이력
REPORT_TOPIC_NAME="aiops-reports"
REPORT_TOPIC_ARN=$(aws sns create-topic --name "${REPORT_TOPIC_NAME}" \
    --tags "Key=${INSTALLER_OWNER_TAG},Value=${INSTALLER_OWNER_TOKEN}" \
    --region "${REGION}" --query TopicArn --output text)
REPORT_TABLE="aiops-reports"
if ! aws dynamodb describe-table --table-name "${REPORT_TABLE}" --region "${REGION}" >/dev/null 2>&1; then
    aws dynamodb create-table --table-name "${REPORT_TABLE}" \
        --attribute-definitions AttributeName=report_id,AttributeType=S \
        --key-schema AttributeName=report_id,KeyType=HASH --billing-mode PAY_PER_REQUEST \
        --tags "Key=${INSTALLER_OWNER_TAG},Value=${INSTALLER_OWNER_TOKEN}" \
        --region "${REGION}" >/dev/null
    aws dynamodb wait table-exists --table-name "${REPORT_TABLE}" --region "${REGION}" 2>/dev/null || true
    aws dynamodb update-time-to-live --table-name "${REPORT_TABLE}" \
        --time-to-live-specification Enabled=true,AttributeName=ttl_expire --region "${REGION}" >/dev/null 2>&1 || true
fi
echo "  리포트 SNS: ${REPORT_TOPIC_ARN} (구독: aws sns subscribe --topic-arn ${REPORT_TOPIC_ARN} --protocol email --notification-endpoint you@example.com)"
STACK_NAME="${PROJECT}-${ENV}"

echo "═══════════════════════════════════════════════════════════"
echo " AIOps Agent Deploy"
echo " Environment: ${ENV}"
echo " Region:      ${REGION}"
echo " Account:     ${ACCOUNT_ID}"
echo "═══════════════════════════════════════════════════════════"

# ─── 1. Python 의존성 패키징 ───────────────────────────────────────

echo ""
echo "📦 [1/7] Lambda Layer 빌드..."

LAYER_BUILD="$(mktemp -d)"
LAYER_DIR="${LAYER_BUILD}/python"
mkdir -p "${LAYER_DIR}"
python3 -m venv "${LAYER_BUILD}/build-env"

# This Lambda forwards requests to the external Runtime. Package only its
# actual imports; Runtime DB drivers/Strands are not executed by this function.
# Resolve all wheels for the Lambda ABI in one invocation.
REQ_LAYER="requirements-lambda.txt"
[ -f "${REQ_LAYER}" ] || { echo "ERROR: ${REQ_LAYER} missing" >&2; exit 1; }
if ! "${LAYER_BUILD}/build-env/bin/python" -m pip install -r "${REQ_LAYER}" -t "${LAYER_DIR}" --progress-bar off \
        --platform manylinux2014_x86_64 --implementation cp --only-binary=:all: --python-version 3.12; then
    echo "ERROR: Lambda Python 3.12 x86_64 wheel resolution failed; no source-build/host-ABI fallback." >&2
    exit 1
fi
python3 - "${LAYER_DIR}" <<'PYLAYER'
from pathlib import Path
import sys
root = Path(sys.argv[1])
for name in ("boto3", "botocore", "yaml"):
    if not (root / name / "__init__.py").is_file():
        raise SystemExit("ERROR: Lambda dependency missing: " + name)
print("   Lambda dependencies prepared: boto3, botocore, PyYAML")
PYLAYER

cd "$(dirname "${LAYER_DIR}")"
zip -r9 "/tmp/${PROJECT}-layer.zip" python/ > /dev/null
cd -
rm -rf "${LAYER_BUILD}"

echo "   ✅ Layer 패키지 생성: /tmp/${PROJECT}-layer.zip"

# ─── 2. Lambda Layer 배포 ─────────────────────────────────────────

echo ""
echo "📤 [2/7] Lambda Layer 업로드..."

LAYER_ARN=$(aws lambda publish-layer-version \
    --layer-name "${PROJECT}-dependencies" \
    --description "${INSTALLER_OWNER_TAG}=${INSTALLER_OWNER_TOKEN}" \
    --zip-file "fileb:///tmp/${PROJECT}-layer.zip" \
    --compatible-runtimes python3.12 \
    --compatible-architectures x86_64 \
    --region "${REGION}" \
    --query LayerVersionArn \
    --output text)

echo "   ✅ Layer ARN: ${LAYER_ARN}"

# ─── 3. Lambda 함수 배포 ─────────────────────────────────────────

echo ""
echo "🚀 [3/7] Lambda 함수 배포..."

# Lambda 패키지 생성
LAMBDA_ZIP="/tmp/${PROJECT}-lambda.zip"
# 이전 실행의 잔여 아카이브에 덧쓰지 않는다(zip 은 기존 항목을 유지하므로
# 삭제된 모듈이 패키지에 남아 구버전 코드가 실행될 수 있다).
rm -f "${LAMBDA_ZIP}"
zip -j "${LAMBDA_ZIP}" lambda/invoke_harness.py lambda/aiops_common.py > /dev/null
# [DB-LOGS-PACKAGE BEGIN]
# db_logs 는 패키지 구조를 유지해야 한다 — -j(평탄화)로 넣으면 `import db_logs` 와
# 상대 import 가 깨진다. 설정 파일은 패키지 형제 경로(config/ai-db-logs.yaml)로 같이 넣어
# DB_LOG_CONFIG 가 비어도 동일한 설정으로 해석되게 한다.
zip -r "${LAMBDA_ZIP}" db_logs -x '*__pycache__*' '*.pyc' > /dev/null
DB_LOG_STAGE="$(mktemp -d)"
mkdir -p "${DB_LOG_STAGE}/config"
cp "${DB_LOG_CONFIG_FILE}" "${DB_LOG_STAGE}/config/ai-db-logs.yaml"
(cd "${DB_LOG_STAGE}" && zip "${LAMBDA_ZIP}" config/ai-db-logs.yaml > /dev/null)
rm -rf "${DB_LOG_STAGE}"
python3 - "${LAMBDA_ZIP}" <<'PYZIP'
import sys, zipfile
names = set(zipfile.ZipFile(sys.argv[1]).namelist())
missing = [n for n in ("db_logs/__init__.py", "db_logs/__main__.py", "db_logs/config.py",
                       "config/ai-db-logs.yaml") if n not in names]
if missing:
    sys.exit("ERROR: Lambda 패키지에 누락: %s" % missing)
if any(n.endswith("__init__.py") and "/" not in n for n in names):
    sys.exit("ERROR: db_logs 가 평탄화되어 패키지 구조가 깨졌습니다.")
PYZIP
# Lambda 안에서의 설정 경로(패키지 형제). 코드 패키지 루트는 /var/task 다.
#   export 하지 않는다: 이 스크립트는 뒤에서 deploy-trigger.sh 를 호출하고,
#   그 쪽은 DB_LOG_CONFIG 를 '로컬 파일 경로'로 해석하기 때문이다(/var/task 는 로컬에 없다).
#   아래 Lambda 환경변수 생성 호출에만 한정해 전달한다.
LAMBDA_DB_LOG_CONFIG="/var/task/config/ai-db-logs.yaml"
# [DB-LOGS-PACKAGE END]

export HARNESS_ID OPERATION_MODE ALLOW_UNVERIFIED_ROLE_ANALYSIS PRIMARY_MODEL_ID DEBATE_MODEL_ID CROSS_REVIEW_MODEL_ID CROSS_REVIEW_ENABLED \
    CROSS_REVIEW_MAX_ROUNDS CROSS_REVIEW_MAX_TOKENS CROSS_REVIEW_GRADES REPORT_TOPIC_ARN REPORT_TABLE REPORT_TAG_KEYS
export DB_CONFIG_BUCKET="${PROJECT}-config-${ACCOUNT_ID}-${REGION}"
export DB_IDENTIFIER="${DB_IDENTIFIER:-}"
export AIOPS_APPROVAL_TABLE="${PROJECT}-approvals"

# Lambda 환경변수 (콤마 포함 값 때문에 JSON 파일로 전달)
LAMBDA_ENV_FILE="$(mktemp)"
DB_LOG_CONFIG="${LAMBDA_DB_LOG_CONFIG}" python3 - "$LAMBDA_ENV_FILE" <<'PYENV'
import json, os, sys
keys = ["AI_TRIGGER_POLICY_REQUIRED","HARNESS_ID","OPERATION_MODE","ALLOW_UNVERIFIED_ROLE_ANALYSIS","PRIMARY_MODEL_ID","DEBATE_MODEL_ID","CROSS_REVIEW_MODEL_ID",
        "CROSS_REVIEW_ENABLED","CROSS_REVIEW_MAX_ROUNDS","CROSS_REVIEW_MAX_TOKENS","CROSS_REVIEW_GRADES","REPORT_TOPIC_ARN","REPORT_TABLE",
        "REPORT_TAG_KEYS","DB_CONFIG_BUCKET","DB_IDENTIFIER","AIOPS_APPROVAL_TABLE","DB_LOG_CONFIG"]
json.dump({"Variables": {k: os.environ.get(k, "") for k in keys if os.environ.get(k, "") != ""}}, open(sys.argv[1], "w"))
PYENV
# 함수 존재 여부 확인
FUNCTION_NAME="${PROJECT}-invoke-harness"
if aws lambda get-function --function-name "${FUNCTION_NAME}" --region "${REGION}" > /dev/null 2>&1; then
    echo "   기존 함수 업데이트..."
    aws lambda update-function-code \
        --function-name "${FUNCTION_NAME}" \
        --architectures x86_64 \
        --zip-file "fileb://${LAMBDA_ZIP}" \
        --region "${REGION}" > /dev/null
    # R7-AI-012: 코드 갱신 완료 대기 후 구성 갱신 (ResourceConflictException 방지)
    aws lambda wait function-updated --function-name "${FUNCTION_NAME}" --region "${REGION}"

    aws lambda update-function-configuration \
        --function-name "${FUNCTION_NAME}" \
        --runtime python3.12 \
        --layers "${LAYER_ARN}" \
        --timeout 900 \
        --memory-size 512 \
        --environment "file://${LAMBDA_ENV_FILE}" \
        --region "${REGION}" > /dev/null
else
    echo "   신규 함수 생성..."
    ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${PROJECT}-lambda-role"

    aws lambda create-function \
        --function-name "${FUNCTION_NAME}" \
        --tags "${INSTALLER_OWNER_TAG}=${INSTALLER_OWNER_TOKEN}" \
        --runtime python3.12 \
        --architectures x86_64 \
        --handler invoke_harness.lambda_handler \
        --zip-file "fileb://${LAMBDA_ZIP}" \
        --role "${ROLE_ARN}" \
        --layers "${LAYER_ARN}" \
        --timeout 900 \
        --memory-size 512 \
        --environment "file://${LAMBDA_ENV_FILE}" \
        --region "${REGION}" > /dev/null
fi

aws lambda wait function-active --function-name "${FUNCTION_NAME}" --region "${REGION}"
aws lambda wait function-updated --function-name "${FUNCTION_NAME}" --region "${REGION}"
echo "   ✅ Lambda 함수 배포 완료: ${FUNCTION_NAME}"

# ─── 4. IAM 정책 배포 ─────────────────────────────────────────────

echo ""
echo "🔐 [4/7] IAM 정책 업데이트..."

POLICY_NAME="${PROJECT}-agent-policy"
POLICY_ARN="arn:aws:iam::${ACCOUNT_ID}:policy/${POLICY_NAME}"

# [H-1] iam_policy.json의 하드코딩된 계정ID/리전을 실제 값으로 치환.
# 원본에는 예시 계정(123456789012)/리전(ap-northeast-2)이 박혀 있으므로,
# 치환 없이 배포하면 참가자 계정의 리소스와 ARN이 매칭되지 않아 AccessDenied 발생.
RENDERED_POLICY="${SCRIPT_DIR:-.}/.generated-iam_policy.json"
mkdir -p "$(dirname "$RENDERED_POLICY")" 2>/dev/null || true
sed \
    -e "s/123456789012/${ACCOUNT_ID}/g" \
    -e "s/ap-northeast-2/${REGION}/g" \
    setup/iam_policy.json > "$RENDERED_POLICY"

# [DB-LOGS-IAM BEGIN]
# DBLogsRead 자원은 정적 접두어가 아니라 '설정에서 유도'한 목록으로 교체한다
# (트리거 역할과 동일한 기준: db_logs.config.log_group_resources).
#   - servers[].log_groups[].log_group / cloudtrail_log_group 에 명시된 그룹 이름 포함
#     → 관리형 접두어(/aws/rds/*, /aws/elasticache/*) 밖의 임의 이름(ElastiCache 로그 전송
#       대상 등)도 정확히 열린다. 이름 규칙을 추측해 만들지 않는다
#   - enabled:false 면 문장을 통째로 제거한다(다시 켜면 재실행 필요)
#   - 계정/리전 불일치·전역 와일드카드는 여기서 중단한다(IAM 변경 전)
# IAM 자체는 아래 기존 흐름이 적용한다. 이 블록은 문서(JSON) 생성만 한다.
PYTHONPATH="${AIOPS_AGENT_DIR}${PYTHONPATH:+:${PYTHONPATH}}" \
python3 - "$RENDERED_POLICY" "$DB_LOG_CONFIG_FILE" "$ACCOUNT_ID" "$REGION" <<'PYPOL'
import json
import re
import sys

from db_logs.config import load_config, log_group_resources

path, config_path, account, region = sys.argv[1:5]
resources = log_group_resources(load_config(config_path), account, region)
expected = re.compile(r"^arn:aws(?:-cn|-us-gov)?:logs:%s:%s:log-group:"
                      % (re.escape(region), re.escape(account)))
for arn in resources:
    if not expected.match(arn):
        sys.exit("ERROR: 예상 밖의 Logs 자원 ARN(계정/리전 불일치): %s" % arn)
    if ":log-group:*" in arn:
        sys.exit("ERROR: 전역 로그 그룹 권한은 허용하지 않습니다: %s" % arn)

with open(path, encoding="utf-8") as handle:
    policy = json.load(handle)
statements = []
found = False
for statement in policy["Statement"]:
    if statement.get("Sid") == "DBLogsRead":
        found = True
        if not resources:
            continue  # enabled:false → Logs 읽기 권한을 만들지 않는다
        statement["Resource"] = resources
    statements.append(statement)
if not found:
    sys.exit("ERROR: setup/iam_policy.json 에 DBLogsRead 문장이 없습니다 — 산출물 손상.")
policy["Statement"] = statements
with open(path, "w", encoding="utf-8") as handle:
    json.dump(policy, handle, indent=2, ensure_ascii=True)
    handle.write("\n")
print("   db_logs IAM 자원 %d개 (설정 유도)" % len(resources))
PYPOL
# [DB-LOGS-IAM END]

# 정책 존재 여부 확인
if aws iam get-policy --policy-arn "${POLICY_ARN}" > /dev/null 2>&1; then
    # 새 버전 생성 (기존 버전 삭제는 5개 제한 때문에 필요)
    VERSIONS=$(aws iam list-policy-versions --policy-arn "${POLICY_ARN}" --query 'Versions[?IsDefaultVersion==`false`].VersionId' --output text)
    for v in ${VERSIONS}; do
        aws iam delete-policy-version --policy-arn "${POLICY_ARN}" --version-id "${v}" 2>/dev/null || true
    done

    aws iam create-policy-version \
        --policy-arn "${POLICY_ARN}" \
        --policy-document "file://${RENDERED_POLICY}" \
        --set-as-default > /dev/null
else
    aws iam create-policy \
        --policy-name "${POLICY_NAME}" \
        --tags "Key=${INSTALLER_OWNER_TAG},Value=${INSTALLER_OWNER_TOKEN}" \
        --policy-document "file://${RENDERED_POLICY}" > /dev/null
fi

echo "   ✅ IAM 정책 적용: ${POLICY_NAME}"

# ── Lambda 정책 연결 검증 ── [DB-LOGS-ATTACH BEGIN]
# AgentCore 호출·리포트·선택적 DB 로그 권한은 실제 함수 역할에 연결되어야 한다.
# DB 로그를 끄더라도 나머지 권한은 필요하므로 연결 검사를 생략하지 않는다.
# 콘솔의 배포 동작은 ALLOW_IAM_POLICY_ATTACH=true로 이 연결을 포함한다.
# 직접 스크립트를 실행할 때는 기존 정책 연결 또는 같은 명시적 설정이 필요하다.
{
    FUNCTION_ROLE_ARN="$(aws lambda get-function-configuration --function-name "${FUNCTION_NAME}" \
        --region "${REGION}" --query Role --output text 2>/dev/null || echo "")"
    case "${FUNCTION_ROLE_ARN}" in
        arn:*:iam::*:role/*) ;;
        *) echo "ERROR: Lambda 실행 역할을 확인할 수 없습니다(함수: ${FUNCTION_NAME}, 값: '${FUNCTION_ROLE_ARN:-조회실패}')." >&2
           echo "       역할을 모르는 상태로는 DBLogsRead 실효성을 보장할 수 없어 중단합니다." >&2; exit 1 ;;
    esac
    FUNCTION_ROLE_NAME="${FUNCTION_ROLE_ARN##*/}"
    ATTACHED_POLICY="$(aws iam list-attached-role-policies --role-name "${FUNCTION_ROLE_NAME}" \
        --query "AttachedPolicies[?PolicyArn=='${POLICY_ARN}'].PolicyArn" --output text 2>/dev/null || echo "")"
    case "${ATTACHED_POLICY}" in
        "${POLICY_ARN}")
            echo "   ✅ ${POLICY_NAME} → 실행 역할 ${FUNCTION_ROLE_NAME} 연결 확인" ;;
        *)
            if [ "${ALLOW_IAM_POLICY_ATTACH:-false}" = "true" ]; then
                aws iam attach-role-policy --role-name "${FUNCTION_ROLE_NAME}" \
                    --policy-arn "${POLICY_ARN}" >/dev/null || {
                    echo "ERROR: ${POLICY_NAME} 를 ${FUNCTION_ROLE_NAME} 에 연결하지 못했습니다." >&2; exit 1; }
                echo "   ✅ ${POLICY_NAME} → ${FUNCTION_ROLE_NAME} 연결 수행 (ALLOW_IAM_POLICY_ATTACH=true)"
            else
                echo "ERROR: ${POLICY_NAME} 가 Lambda 실행 역할 ${FUNCTION_ROLE_NAME} 에 연결되어 있지 않습니다." >&2
                echo "       정책만 갱신되어 AgentCore 호출·리포트 권한이 적용되지 않았습니다." >&2
                echo "       조치 중 하나를 선택하세요:" >&2
                echo "         1) 역할 관리자가 연결: aws iam attach-role-policy --role-name ${FUNCTION_ROLE_NAME} --policy-arn ${POLICY_ARN}" >&2
                echo "         2) 이 스크립트가 연결하도록 허용: ALLOW_IAM_POLICY_ATTACH=true 로 재실행" >&2
                exit 1
            fi ;;
    esac
}
# [DB-LOGS-ATTACH END]

# ─── 5. DynamoDB 테이블 생성 ─────────────────────────────────────

echo ""
echo "📊 [5/7] DynamoDB 테이블 확인..."

TABLE_NAME="${PROJECT}-approvals"
if ! aws dynamodb describe-table --table-name "${TABLE_NAME}" --region "${REGION}" > /dev/null 2>&1; then
    # R7-AI-007: create-table 은 TTL 옵션을 지원하지 않는다. 테이블 생성 후
    #   table-exists 대기 → update-time-to-live 로 TTL 을 별도 설정한다.
    aws dynamodb create-table \
        --table-name "${TABLE_NAME}" \
        --attribute-definitions AttributeName=request_id,AttributeType=S \
        --key-schema AttributeName=request_id,KeyType=HASH \
        --billing-mode PAY_PER_REQUEST \
        --tags "Key=${INSTALLER_OWNER_TAG},Value=${INSTALLER_OWNER_TOKEN}" \
        --region "${REGION}" > /dev/null
    aws dynamodb wait table-exists --table-name "${TABLE_NAME}" --region "${REGION}"
    aws dynamodb update-time-to-live \
        --table-name "${TABLE_NAME}" \
        --time-to-live-specification "Enabled=true,AttributeName=ttl_expire" \
        --region "${REGION}" > /dev/null
    echo "   ✅ DynamoDB 테이블 생성 + TTL 설정: ${TABLE_NAME}"
else
    echo "   ℹ️  DynamoDB 테이블 이미 존재: ${TABLE_NAME}"
fi

# ─── 6. EventBridge 규칙 배포 ─────────────────────────────────────

echo ""
echo "⚡ [6/7] EventBridge 규칙 배포..."

# [NEW-H1] SQS DLQ 생성 — EventBridge Target 실패 이벤트 보관 (재시도/유실 방지)
DLQ_NAME="${PROJECT}-dlq"
DLQ_URL=$(aws sqs create-queue \
    --queue-name "${DLQ_NAME}" \
    --tags "${INSTALLER_OWNER_TAG}=${INSTALLER_OWNER_TOKEN}" \
    --attributes '{"MessageRetentionPeriod":"1209600"}' \
    --region "${REGION}" \
    --query 'QueueUrl' --output text)
DLQ_ARN=$(aws sqs get-queue-attributes \
    --queue-url "${DLQ_URL}" --attribute-names QueueArn \
    --region "${REGION}" \
    --query 'Attributes.QueueArn' --output text 2>/dev/null) \
    || DLQ_ARN="arn:aws:sqs:${REGION}:${ACCOUNT_ID}:${DLQ_NAME}"
# EventBridge가 DLQ로 전송할 수 있도록 큐 정책 부여
aws sqs set-queue-attributes \
    --queue-url "${DLQ_URL}" \
    --region "${REGION}" \
    --attributes "$(cat <<POLICYEOF
{"Policy":"{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"events.amazonaws.com\"},\"Action\":\"sqs:SendMessage\",\"Resource\":\"${DLQ_ARN}\"}]}"}
POLICYEOF
)" 2>/dev/null || echo "  (DLQ 큐 정책 설정 건너뜀)"

# 알람 규칙
aws events put-rule \
    --name "${PROJECT}-alarm-to-agent" \
    --tags "Key=${INSTALLER_OWNER_TAG},Value=${INSTALLER_OWNER_TOKEN}" \
    --event-pattern "$(jq -c '.EventPattern' eventbridge/alarm_rule.json)" \
    --state "$([ "${AI_TRIGGER_POLICY_REQUIRED}" = "true" ] && echo DISABLED || echo ENABLED)" \
    --region "${REGION}" > /dev/null

LAMBDA_ARN="arn:aws:lambda:${REGION}:${ACCOUNT_ID}:function:${FUNCTION_NAME}"

aws events put-targets \
    --rule "${PROJECT}-alarm-to-agent" \
    --targets "$(cat <<TGTEOF
[{"Id":"invoke-harness","Arn":"${LAMBDA_ARN}","DeadLetterConfig":{"Arn":"${DLQ_ARN}"},"RetryPolicy":{"MaximumRetryAttempts":2,"MaximumEventAgeInSeconds":300}}]
TGTEOF
)" \
    --region "${REGION}" > /dev/null

# Lambda 권한 추가 (EventBridge → Lambda)
aws lambda add-permission \
    --function-name "${FUNCTION_NAME}" \
    --statement-id "eventbridge-alarm-invoke" \
    --action "lambda:InvokeFunction" \
    --principal "events.amazonaws.com" \
    --source-arn "arn:aws:events:${REGION}:${ACCOUNT_ID}:rule/${PROJECT}-alarm-to-agent" \
    --region "${REGION}" 2>/dev/null || true

# 스케줄 규칙
SCHEDULE_STATE=DISABLED
if [ "${AI_TRIGGER_POLICY_REQUIRED}" = "false" ] && [ -n "${DB_IDENTIFIER:-}" ]; then
    SCHEDULE_STATE=ENABLED
fi
aws events put-rule \
    --name "${PROJECT}-scheduled-health-check" \
    --tags "Key=${INSTALLER_OWNER_TAG},Value=${INSTALLER_OWNER_TOKEN}" \
    --schedule-expression "rate(1 hour)" \
    --state "${SCHEDULE_STATE}" \
    --region "${REGION}" > /dev/null

aws events put-targets \
    --rule "${PROJECT}-scheduled-health-check" \
    --targets "$(cat <<TGTEOF
[{"Id":"invoke-harness-scheduled","Arn":"${LAMBDA_ARN}","Input":"{\\"source\\":\\"eventbridge_schedule\\",\\"check_type\\":\\"scheduled_health_check\\",\\"db_identifier\\":\\"${DB_IDENTIFIER:-}\\"}","DeadLetterConfig":{"Arn":"${DLQ_ARN}"},"RetryPolicy":{"MaximumRetryAttempts":2}}]
TGTEOF
)" \
    --region "${REGION}" > /dev/null

aws lambda add-permission \
    --function-name "${FUNCTION_NAME}" \
    --statement-id "eventbridge-schedule-invoke" \
    --action "lambda:InvokeFunction" \
    --principal "events.amazonaws.com" \
    --source-arn "arn:aws:events:${REGION}:${ACCOUNT_ID}:rule/${PROJECT}-scheduled-health-check" \
    --region "${REGION}" 2>/dev/null || true

# AUDIT A11: Lambda 비동기 실행 실패(예외)는 Lambda 측 재시도 후 DLQ 로 전달
aws lambda put-function-event-invoke-config --function-name "${FUNCTION_NAME}" \
    --maximum-retry-attempts 2 --maximum-event-age-in-seconds 3600 \
    --destination-config "{\"OnFailure\":{\"Destination\":\"${DLQ_ARN}\"}}" \
    --region "${REGION}" >/dev/null 2>&1 || echo "   (비동기 실패 destination 설정 건너뜀)"
if [ -z "${DB_IDENTIFIER:-}" ]; then
    echo "   DB_IDENTIFIER 미설정: 정기 점검 규칙을 비활성화했습니다. 대상을 설정하고 다시 배포하면 활성화됩니다."
fi
# AUDIT A01: Prometheus(AMP Alertmanager) 심층 경보 → SNS → Lambda → AI 진단 연결
#   ALERT_SNS_TOPIC_ARN 미지정 시 모니터링 배포가 남긴 .generated/sns-topic-arn 사용 (PRODUCTION)
_ALERT_FILE="${AIOPS_AGENT_DIR}/../.generated/sns-topic-arn"
# R7-AI-006: set -e 하에서 명령치환 실패가 배포를 종료하지 않도록 빈 값 초기화 + 명시적 if 로 분리
ALERT_SNS_TOPIC_ARN="${ALERT_SNS_TOPIC_ARN:-}"
if [ -z "${ALERT_SNS_TOPIC_ARN}" ] && [ -n "${_ALERT_FILE}" ] && [ -f "${_ALERT_FILE}" ]; then
    ALERT_SNS_TOPIC_ARN="$(cat "${_ALERT_FILE}" 2>/dev/null || true)"
fi
if [ "${AI_TRIGGER_POLICY_REQUIRED}" = "false" ] && [ -n "${ALERT_SNS_TOPIC_ARN}" ]; then
    _FN_ARN="arn:aws:lambda:${REGION}:${ACCOUNT_ID}:function:${FUNCTION_NAME}"
    aws lambda add-permission --function-name "${FUNCTION_NAME}" --statement-id "amp-alert-sns-invoke" \
        --action lambda:InvokeFunction --principal sns.amazonaws.com --source-arn "${ALERT_SNS_TOPIC_ARN}" \
        --region "${REGION}" >/dev/null 2>&1 || true
    aws sns subscribe --topic-arn "${ALERT_SNS_TOPIC_ARN}" --protocol lambda --notification-endpoint "${_FN_ARN}" \
        --region "${REGION}" >/dev/null 2>&1 && echo "   Prometheus 경보 → AI 연결: ${ALERT_SNS_TOPIC_ARN}" \
        || echo "   (Prometheus 경보 SNS 구독 실패 — 수동 구독 필요)"
else
    echo "   ℹ️ ALERT_SNS_TOPIC_ARN 미설정: Prometheus 심층 경보는 AI 를 자동 호출하지 않습니다"
fi
echo "   ✅ EventBridge 규칙 배포 완료"

# ─── 7. Config 파일 S3 업로드 ─────────────────────────────────────

echo ""
echo "☁️  [7/7] Config 파일 S3 업로드..."

# S3 버킷명은 전역 유일해야 하므로 계정ID/리전을 접미사로 부여
BUCKET="${PROJECT}-config-${ACCOUNT_ID}-${REGION}"

# 버킷 존재 확인
if ! aws s3api head-bucket --bucket "${BUCKET}" 2>/dev/null; then
    # us-east-1은 LocationConstraint를 지정하면 안 되고, 그 외 리전은 반드시 지정해야 함
    if [[ "${REGION}" == "us-east-1" ]]; then
        aws s3api create-bucket \
            --bucket "${BUCKET}" \
            --region "${REGION}" > /dev/null
    else
        aws s3api create-bucket \
            --bucket "${BUCKET}" \
            --create-bucket-configuration LocationConstraint="${REGION}" \
            --region "${REGION}" > /dev/null
    fi
    aws s3api put-bucket-tagging --bucket "${BUCKET}" \
        --expected-bucket-owner "${ACCOUNT_ID}" \
        --tagging "{\"TagSet\":[{\"Key\":\"${INSTALLER_OWNER_TAG}\",\"Value\":\"${INSTALLER_OWNER_TOKEN}\"}]}" \
        --region "${REGION}"
fi

# [M-C] config 내 예시 계정ID(123456789012)/리전(ap-northeast-2)을 실제 값으로 치환 후 업로드.
#   원본은 보존하고, 렌더링된 복사본만 S3로 sync 하여 잘못된 ARN 참조를 방지.
RENDERED_CFG="${SCRIPT_DIR:-.}/.generated-config"
rm -rf "${RENDERED_CFG}" 2>/dev/null || true
cp -r config/ "${RENDERED_CFG}/"
find "${RENDERED_CFG}" -type f \( -name '*.yaml' -o -name '*.yml' -o -name '*.json' \) -print0 | \
    while IFS= read -r -d '' f; do
        sed -i -e "s/123456789012/${ACCOUNT_ID}/g" -e "s/ap-northeast-2/${REGION}/g" "$f"
    done

aws s3 sync "${RENDERED_CFG}/" "s3://${BUCKET}/ai-agent/config/" --region "${REGION}" > /dev/null
aws s3 sync promql/ "s3://${BUCKET}/ai-agent/promql/" --region "${REGION}" > /dev/null
aws s3 sync policy/ "s3://${BUCKET}/ai-agent/policy/" --region "${REGION}" > /dev/null

echo "   ✅ Config 업로드 완료: s3://${BUCKET}/ai-agent/"

# ─── 완료 ─────────────────────────────────────────────────────────

echo ""
echo "═══════════════════════════════════════════════════════════"
echo " ✅ 배포 완료!"
echo ""
echo " 다음 단계:"
echo "   1. HARNESS_ID 환경변수 설정 (AgentCore Runtime 전체 ARN)"
echo "   2. Secrets Manager에 DB credential 등록"
echo "   3. db_config.yaml의 secret ARN 업데이트"
echo "   4. CloudWatch 알람 생성 (prefix: aiops-)"
echo "   5. Prometheus Exporter 설치 및 AMP 스크레이프 설정"
echo "═══════════════════════════════════════════════════════════"

# T1 service is the only automatic LLM dispatcher after migration. Existing SNS
# subscriptions may still reach Lambda, whose fail-closed guard rejects them.
if [ "${AI_TRIGGER_POLICY_REQUIRED}" = "true" ]; then
    # 자식 스크립트는 레거시 경로가 실제로 닫혔는지 '이 배포가 만든 이름'으로 확인한다.
    export TRIGGER_FROM_MAIN_DEPLOY="true"
    export ENABLE_AI_TRIGGER="true"
    export AWS_REGION="${REGION}"
    export LEGACY_HARNESS_FUNCTION="${FUNCTION_NAME}"
    export LEGACY_T1_RULES="${PROJECT}-alarm-to-agent ${PROJECT}-scheduled-health-check"
    # 이 배포가 결정한 값(Harness/리포트 토픽/모델/설정 버킷)을 그대로 넘긴다.
    export HARNESS_ID OPERATION_MODE ALLOW_UNVERIFIED_ROLE_ANALYSIS REPORT_TOPIC_ARN REPORT_TAG_KEYS DB_CONFIG_BUCKET \
        PRIMARY_MODEL_ID DEBATE_MODEL_ID CROSS_REVIEW_MODEL_ID CROSS_REVIEW_ENABLED \
        CROSS_REVIEW_MAX_ROUNDS CROSS_REVIEW_MAX_TOKENS CROSS_REVIEW_GRADES
    # 운영자 입력값(이미지 다이제스트·IRSA 역할·AMP·클러스터·원격 보고전용 승인·k8s 옵션)은
    # 설정된 것만 그대로 전달한다. 누락/형식 오류는 deploy-trigger.sh 가 fail-closed 로 중단한다.
    for _tv in TRIGGER_IMAGE TRIGGER_ROLE_ARN AMP_ENDPOINT TRIGGER_CLUSTER_NAME \
               TRIGGER_REMOTE_READONLY_ACK TRIGGER_NAMESPACE TRIGGER_SERVICE_ACCOUNT \
               TRIGGER_STORAGE_CLASS TRIGGER_STATE_STORAGE TRIGGER_CONFIG_DIR TRIGGER_DRY_RUN; do
        if [ -n "${!_tv:-}" ]; then export "${_tv}"; fi
    done
    # 두 저장소의 trigger 소스는 동일하게 동기화된다. 스크립트 부재는 배포 산출물 손상이므로 실패로 처리한다.
    if [ ! -f "${SCRIPT_DIR}/deploy-trigger.sh" ]; then
        echo "ERROR: ${SCRIPT_DIR}/deploy-trigger.sh 가 없습니다 — Tier 1 트리거 배포 스크립트 누락." >&2
        echo "  AI_TRIGGER_POLICY_REQUIRED=true 는 트리거 서비스 배포를 전제로 합니다(레거시 T1 은 DISABLED)." >&2
        exit 1
    fi
    bash "${SCRIPT_DIR}/deploy-trigger.sh"
fi

# BEGIN AI DAILY INTEGRATION
# ─── AI DBOps DAILY (일일 스냅샷·전날 비교) ───────────────────────
#   기본 비활성. ENABLE_AI_DAILY=true 일 때만 실행한다.
#   Tier 1 트리거와 독립이며 상태(PVC)·ServiceAccount·IAM 역할을 공유하지 않는다.
if [ "${ENABLE_AI_DAILY:-false}" = "true" ]; then
    echo ""
    echo "─── AI DBOps DAILY 배포 ───"
    ENABLE_AI_DAILY=true \
    AWS_REGION="${REGION}" \
    DAILY_IMAGE="${DAILY_IMAGE:-}" \
    DAILY_ROLE_ARN="${DAILY_ROLE_ARN:-}" \
    DAILY_CLUSTER_NAME="${DAILY_CLUSTER_NAME:-${CLUSTER_NAME:-}}" \
    DAILY_CONFIG_DIR="${DAILY_CONFIG_DIR:-}" \
    DAILY_NAMESPACE="${DAILY_NAMESPACE:-${NAMESPACE:-db-monitoring}}" \
    DAILY_SERVICE_ACCOUNT="${DAILY_SERVICE_ACCOUNT:-}" \
    DAILY_STORAGE_CLASS="${DAILY_STORAGE_CLASS:-}" \
    DAILY_STATE_STORAGE="${DAILY_STATE_STORAGE:-}" \
    DAILY_DB_SECRET_PREFIX="${DAILY_DB_SECRET_PREFIX:-}" \
    DAILY_DYNAMODB_METADATA="${DAILY_DYNAMODB_METADATA:-}" \
    DAILY_VALKEY_SOURCE="${DAILY_VALKEY_SOURCE:-}" \
    DAILY_SQLSERVER_ODBC_ACK="${DAILY_SQLSERVER_ODBC_ACK:-}" \
    DAILY_TLS_CA_CONFIGMAP="${DAILY_TLS_CA_CONFIGMAP:-}" \
    DAILY_TLS_CA_MOUNT_DIR="${DAILY_TLS_CA_MOUNT_DIR:-}" \
    DAILY_OFFLINE_VALIDATE="${DAILY_OFFLINE_VALIDATE:-false}" \
    DAILY_DRY_RUN="${DAILY_DRY_RUN:-false}" \
    DAILY_SKIP_IAM_SIMULATION="${DAILY_SKIP_IAM_SIMULATION:-false}" \
    DAILY_SKIP_OPTIONS_CHECK="${DAILY_SKIP_OPTIONS_CHECK:-false}" \
        bash "${SCRIPT_DIR}/deploy-daily.sh" || {
        echo "ERROR: DAILY 배포 실패; 일일 수집이 동작하지 않습니다." >&2
        exit 1
    }
else
    echo "ENABLE_AI_DAILY != true → DAILY 배포 건너뜀 (기본 비활성)"
fi
# END AI DAILY INTEGRATION
