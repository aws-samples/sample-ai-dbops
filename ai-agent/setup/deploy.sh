#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# DB Operations Agent - 배포 스크립트
#
# 이 스크립트는 Agent 인프라를 배포합니다:
#   1. IAM Role 생성
#   2. Lambda 함수 배포 (invoke_harness.py)
#   3. EventBridge Rule 생성
#   4. DynamoDB 테이블 생성
#   5. SQS DLQ 생성
#   6. Secrets Manager 설정 안내
#
# 사전 요구사항:
#   - AWS CLI v2 설치 및 인증 완료
#   - jq 설치
#   - 적절한 IAM 권한
#
# 사용법:
#   chmod +x deploy.sh
#   ./deploy.sh
#
# ⚠️  이 스크립트는 Harness 를 만들지 않습니다. Harness 는 harness-project/ 의
#     CloudFormation 템플릿으로 배포합니다(통합 콘솔 "AI 스택 배포" 또는 harness-project/deploy.sh).
# ─────────────────────────────────────────────────────────────────────────────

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
# 클라우드를 '읽기'조차 하기 전에 끝낸다(이 아래부터 aws configure / sts 호출이 시작된다).
# 패키지·설정 파일 부재/불량은 항상 중단한다: 조용히 빠지면 분석 증거에서 DB 로그가
# 사라지고 그 사실조차 리포트에 남지 않는다.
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
    false) echo "   ⚠️  DB 로그 수집 비활성(enabled:false) — 분석 증거에 DB 로그가 포함되지 않습니다."
           echo "        IAM 정책의 CloudWatch Logs 읽기 문장(DBLogsRead)도 생성되지 않습니다." ;;
    *)     echo "ERROR: db_logs --validate 결과의 enabled 를 해석할 수 없습니다." >&2; exit 1 ;;
esac
# [DB-LOGS-VALIDATE END]

# ─────────────────────────────────────────────────────────────────────────────
# 설정 변수 (환경에 맞게 수정하세요)
# ─────────────────────────────────────────────────────────────────────────────

PROJECT_NAME="aiops"
# CMN-2: 리전 하드코딩 제거 — 환경변수 > aws configure 순으로 탐지, 둘 다 없으면 중단
REGION="${AWS_REGION:-$(aws configure get region 2>/dev/null || echo '')}"
if [ -z "${REGION}" ]; then
    echo "ERROR: AWS 리전을 결정할 수 없습니다. AWS_REGION 환경변수를 설정하거나 'aws configure set region <region>' 를 실행하세요." >&2
    exit 1
fi
# [FullScan3x B7a-H02] AWS_REGION 을 결정 즉시 export — set -u 하에서 뒤쪽(재배포) 경로의
#   미바인딩(unbound variable) 중단 방지. (이전엔 L577 에서야 export 되어 재배포 시 크래시)
export AWS_REGION="${REGION}"
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
# 정기 점검 대상 (콤마 구분). 비워 두면 정기 점검은 실행되지 않음 (예시값 사용 금지 — AUDIT A10)
DB_IDENTIFIER="${DB_IDENTIFIER:-}"

# 리소스 이름
LAMBDA_FUNCTION_NAME="${PROJECT_NAME}-invoke-harness"
LAMBDA_ROLE_NAME="${PROJECT_NAME}-lambda-execution-role"
HARNESS_ROLE_NAME="${PROJECT_NAME}-harness-execution-role"
EVENTBRIDGE_ALARM_RULE="${PROJECT_NAME}-alarm-to-harness"
EVENTBRIDGE_SCHEDULE_RULE="${PROJECT_NAME}-periodic-health-check"
DLQ_NAME="${PROJECT_NAME}-dlq"
DYNAMODB_TABLE="${PROJECT_NAME}-approval-requests"
SNS_TOPIC="${PROJECT_NAME}-approval-requests"

echo "═══════════════════════════════════════════════════════════════"
echo " DB Operations Agent - Deployment"
echo " Account: ${ACCOUNT_ID}"
echo " Region:  ${REGION}"
echo " Project: ${PROJECT_NAME}"
echo "═══════════════════════════════════════════════════════════════"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 1: IAM Roles 생성
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 1: IAM Roles 생성..."

# Lambda Execution Role
echo "  → Lambda Execution Role: ${LAMBDA_ROLE_NAME}"
aws iam create-role \
    --role-name "${LAMBDA_ROLE_NAME}" \
    --assume-role-policy-document '{
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole"
        }]
    }' \
    --tags Key=Project,Value=${PROJECT_NAME} \
    2>/dev/null || echo "  (이미 존재함)"

# Lambda 기본 로깅 정책 연결
aws iam attach-role-policy \
    --role-name "${LAMBDA_ROLE_NAME}" \
    --policy-arn "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole" \
    2>/dev/null || true

# 커스텀 정책 연결
echo "  → IAM Policy 생성 및 연결..."
POLICY_NAME="${PROJECT_NAME}-agent-policy"
POLICY_ARN="arn:aws:iam::${ACCOUNT_ID}:policy/${POLICY_NAME}"

# [H-A] iam_policy.json의 하드코딩된 예시 계정ID(123456789012)/리전(ap-northeast-2)을 실제 값으로 치환.
#   치환 없이 배포하면 참가자 계정 리소스와 ARN이 매칭되지 않아 AccessDenied 발생.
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
# 파티션(aws / aws-cn / aws-us-gov)은 패키지가 리전에서 유도한다.
# DBLogsRead 외 문장은 sed 결과 그대로 보존한다(이 블록은 .generated JSON 만 손댄다).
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
before = [s.get("Sid") for s in policy["Statement"]]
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
kept = [s.get("Sid") for s in statements]
if [s for s in before if s != "DBLogsRead"] != [s for s in kept if s != "DBLogsRead"]:
    sys.exit("ERROR: DBLogsRead 외 기존 문장이 변경되었습니다 — 렌더러 결함.")
policy["Statement"] = statements
with open(path, "w", encoding="utf-8") as handle:
    json.dump(policy, handle, indent=2, ensure_ascii=False)
    handle.write("\n")
print("   db_logs IAM 자원 %d개 (설정 유도)" % len(resources))
PYPOL
if grep -q 'RENDER_DB_LOG_GROUP_RESOURCES' "$RENDERED_POLICY"; then
    echo "ERROR: 렌더링되지 않은 RENDER_ 토큰이 IAM 정책에 남아 있습니다." >&2; exit 1
fi
# [DB-LOGS-IAM END]

if aws iam get-policy --policy-arn "${POLICY_ARN}" > /dev/null 2>&1; then
    # 기존 정책 존재 → 새 버전 생성 (버전 5개 제한 대비 오래된 non-default 버전 정리)
    VERSIONS=$(aws iam list-policy-versions --policy-arn "${POLICY_ARN}" --query 'Versions[?IsDefaultVersion==`false`].VersionId' --output text 2>/dev/null || true)
    for v in ${VERSIONS}; do
        aws iam delete-policy-version --policy-arn "${POLICY_ARN}" --version-id "${v}" 2>/dev/null || true
    done
    aws iam create-policy-version \
        --policy-arn "${POLICY_ARN}" \
        --policy-document "file://${RENDERED_POLICY}" \
        --set-as-default > /dev/null 2>&1 || echo "  (정책 버전 갱신 건너뜀)"
else
    aws iam create-policy \
        --policy-name "${POLICY_NAME}" \
        --policy-document "file://${RENDERED_POLICY}" \
        2>/dev/null || echo "  (정책 이미 존재함)"
fi

aws iam attach-role-policy \
    --role-name "${LAMBDA_ROLE_NAME}" \
    --policy-arn "${POLICY_ARN}" \
    2>/dev/null || true

# Harness Execution Role
echo "  → Harness Execution Role: ${HARNESS_ROLE_NAME}"
aws iam create-role \
    --role-name "${HARNESS_ROLE_NAME}" \
    --assume-role-policy-document '{
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
            "Action": "sts:AssumeRole"
        }]
    }' \
    --tags Key=Project,Value=${PROJECT_NAME} \
    2>/dev/null || echo "  (이미 존재함)"

aws iam attach-role-policy \
    --role-name "${HARNESS_ROLE_NAME}" \
    --policy-arn "${POLICY_ARN}" \
    2>/dev/null || true

echo "  ✓ IAM Roles 생성 완료"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 2: SQS DLQ 생성
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 2: SQS DLQ 생성..."
DLQ_URL=$(aws sqs create-queue \
    --queue-name "${DLQ_NAME}" \
    --attributes '{"MessageRetentionPeriod": "1209600"}' \
    --tags "Project=${PROJECT_NAME}" \
    --query 'QueueUrl' --output text \
    2>/dev/null) || DLQ_URL="https://sqs.${REGION}.amazonaws.com/${ACCOUNT_ID}/${DLQ_NAME}"

echo "  ✓ DLQ: ${DLQ_URL}"

# [NEW-H1] DLQ ARN 도출 (EventBridge DeadLetterConfig 용)
DLQ_ARN=$(aws sqs get-queue-attributes \
    --queue-url "${DLQ_URL}" \
    --attribute-names QueueArn \
    --query 'Attributes.QueueArn' --output text 2>/dev/null) \
    || DLQ_ARN="arn:aws:sqs:${REGION}:${ACCOUNT_ID}:${DLQ_NAME}"

# EventBridge가 DLQ로 메시지를 보낼 수 있도록 SQS 큐 정책 부여
aws sqs set-queue-attributes \
    --queue-url "${DLQ_URL}" \
    --attributes "$(cat <<POLICYEOF
{"Policy":"{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"events.amazonaws.com\"},\"Action\":\"sqs:SendMessage\",\"Resource\":\"${DLQ_ARN}\"}]}"}
POLICYEOF
)" 2>/dev/null || echo "  (DLQ 큐 정책 설정 건너뜀)"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 3: DynamoDB 테이블 생성
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 3: DynamoDB 테이블 생성..."
aws dynamodb create-table \
    --table-name "${DYNAMODB_TABLE}" \
    --attribute-definitions \
        AttributeName=request_id,AttributeType=S \
    --key-schema \
        AttributeName=request_id,KeyType=HASH \
    --billing-mode PAY_PER_REQUEST \
    --tags Key=Project,Value=${PROJECT_NAME} \
    2>/dev/null || echo "  (테이블 이미 존재함)"

# [FullScan3x B6-M09] TTL 설정 전 테이블 ACTIVE 대기(생성 직후 CREATING 상태면 update-time-to-live 실패 가능).
aws dynamodb wait table-exists --table-name "${DYNAMODB_TABLE}" --region "${REGION}" 2>/dev/null || true

# [FullScan3x B6-M09] 승인 테이블에 TTL 활성화(ttl_expire). approval.py 는 ttl_expire 속성을 쓰지만
#   테이블 TTL 이 꺼져 있으면 만료된 승인 레코드가 영구 잔류한다(리포트 테이블만 TTL 설정돼 있었음).
#   create-table 직후 활성화하며, 이미 활성이면 ResourceInUse 등은 무시한다(멱등).
aws dynamodb update-time-to-live --table-name "${DYNAMODB_TABLE}" \
    --time-to-live-specification Enabled=true,AttributeName=ttl_expire --region "${REGION}" \
    2>/dev/null || echo "  (승인 테이블 TTL 이미 설정됨 또는 활성화 대기)"

echo "  ✓ DynamoDB: ${DYNAMODB_TABLE}"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 4: SNS Topic 생성
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 4: SNS Topic 생성..."
SNS_TOPIC_ARN=$(aws sns create-topic \
    --name "${SNS_TOPIC}" \
    --tags Key=Project,Value=${PROJECT_NAME} \
    --query 'TopicArn' --output text \
    2>/dev/null) || SNS_TOPIC_ARN="arn:aws:sns:${REGION}:${ACCOUNT_ID}:${SNS_TOPIC}"

echo "  ✓ SNS Topic: ${SNS_TOPIC_ARN}"
echo "  ℹ️  이메일 구독을 추가하세요:"
echo "     aws sns subscribe --topic-arn ${SNS_TOPIC_ARN} --protocol email --notification-endpoint your@email.com"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 5: Lambda 함수 배포
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 5: Lambda 함수 배포..."

# Lambda 패키지 생성
echo "  → 배포 패키지 생성..."
LAMBDA_ZIP="lambda/invoke_harness.zip"
# 이전 실행의 잔여 아카이브에 덧쓰지 않는다(zip 은 기존 항목을 유지하므로
# 삭제된 모듈이 패키지에 남아 구버전 코드가 실행될 수 있다).
rm -f "${LAMBDA_ZIP}"
# 핸들러 모듈은 패키지 루트에 평탄하게 둔다(handler=invoke_harness.lambda_handler).
( cd lambda && zip -q invoke_harness.zip invoke_harness.py aiops_common.py )
# [DB-LOGS-PACKAGE BEGIN]
# db_logs 는 패키지 구조를 유지해야 한다 — 평탄화해서 넣으면 `import db_logs` 와
# 상대 import 가 깨진다(그래서 ai-agent/ 기준으로 -r 로 넣는다).
# 설정 파일은 패키지 형제 경로(config/ai-db-logs.yaml)로 같이 넣어 DB_LOG_CONFIG 가
# 비어도 Lambda 안에서 동일한 설정으로 해석되게 한다.
zip -qr "${LAMBDA_ZIP}" db_logs -x '*__pycache__*' '*.pyc'
DB_LOG_STAGE="$(mktemp -d)"
mkdir -p "${DB_LOG_STAGE}/config"
cp "${DB_LOG_CONFIG_FILE}" "${DB_LOG_STAGE}/config/ai-db-logs.yaml"
( cd "${DB_LOG_STAGE}" && zip -q "${AIOPS_AGENT_DIR}/${LAMBDA_ZIP}" config/ai-db-logs.yaml )
rm -rf "${DB_LOG_STAGE}"
python3 - "${LAMBDA_ZIP}" <<'PYZIP'
import sys, zipfile
names = set(zipfile.ZipFile(sys.argv[1]).namelist())
missing = [n for n in ("db_logs/__init__.py", "db_logs/__main__.py", "db_logs/config.py",
                       "config/ai-db-logs.yaml") if n not in names]
if missing:
    sys.exit("ERROR: Lambda 패키지에 누락: %s" % missing)
if "invoke_harness.py" not in names:
    sys.exit("ERROR: Lambda 핸들러 모듈(invoke_harness.py)이 패키지 루트에 없습니다.")
if any(n.endswith("__init__.py") and "/" not in n for n in names):
    sys.exit("ERROR: db_logs 가 평탄화되어 패키지 구조가 깨졌습니다.")
PYZIP
# Lambda 안에서의 설정 경로(패키지 형제). 코드 패키지 루트는 /var/task 다.
#   export 하지 않는다: 같은 셸의 로컬 검증·IAM 렌더는 DB_LOG_CONFIG_FILE(로컬 경로)을 쓰고
#   /var/task 는 로컬에 존재하지 않기 때문이다. 아래 Lambda 환경변수 생성에만 한정해 전달한다.
LAMBDA_DB_LOG_CONFIG="/var/task/config/ai-db-logs.yaml"
# [DB-LOGS-PACKAGE END]

# [BOTOCORE-1.42] invoke_agent_runtime API는 botocore 1.42.0+ 필요.
#   Lambda 기본 런타임 botocore는 구버전이므로 최신 boto3/botocore 를 Layer로 제공.
echo "  -> Lambda Layer 빌드 (최신 boto3/botocore)..."
# R7-AI-005: requirements.txt 는 ai-agent/ 아래에 있다(루트에 없음). 외부 리소스 생성 전 존재 확인.
# [PY-C1/C2 Layer] 런타임 전용 목록 사용(pytest/mypy/ruff 제외). pglast 등 네이티브 패키지는
#   반드시 x86_64 wheel 로 설치해야 Lambda(x86_64 Amazon Linux)에서 import 된다.
#   과거: 단일 --only-binary=:all: 명령이 순수 Python 패키지(strands/mcp 등) 때문에 실패→fallback 이
#   빌드 머신 아키텍처로 pglast 를 설치→Lambda 로드 실패(fail-closed 로 모든 SQL 검증 거부)하는 버그가 있었다.
#   → 2단계 설치로 분리: (1) 네이티브는 x86_64 wheel 강제, (2) 순수 Python 은 일반 설치.
REQ_FILE="${AIOPS_AGENT_DIR}/requirements-layer.txt"
if [ ! -f "${REQ_FILE}" ]; then echo "  ERROR: ${REQ_FILE} 를 찾을 수 없습니다. Layer 빌드를 중단합니다." >&2; exit 1; fi
LAYER_DIR="$(mktemp -d)/python"
mkdir -p "${LAYER_DIR}"
# Resolve ALL transitive dependencies for one Lambda ABI, never mix host binaries.
if ! python3 -m pip install -r "${REQ_FILE}" -t "${LAYER_DIR}" --quiet \
        --platform manylinux2014_x86_64 --implementation cp --only-binary=:all: --python-version 3.12; then
    echo "ERROR: Lambda Python 3.12 x86_64 wheel resolution failed; no host-ABI fallback." >&2
    exit 1
fi
# [PY-C1/C2] pglast 네이티브 로드 검증 — 파일 존재(ls)만으로는 아키텍처 불일치(.so 로드 실패)를 못 잡는다.
#   실제 import + parse_sql 1회를 수행해 Lambda 와 동일한 x86_64 환경 전제로 동작 가능 여부를 조기 확인한다.
#   (빌드가 CloudShell=x86_64 가 아니면 여기서 실패해야 '조용한 fail-closed 배포'를 막는다.)
if ! ls "${LAYER_DIR}"/pglast* > /dev/null 2>&1; then
    echo "  ERROR: Layer 에 pglast 가 설치되지 않았습니다. SQL 안전성 검증이 fail-closed 로 모두 거부됩니다." >&2
    exit 1
fi
if ! PYTHONPATH="${LAYER_DIR}" python3 -c "import pglast; pglast.parse_sql('SELECT 1')" 2>/dev/null; then
    echo "  WARNING: 빌드 환경에서 pglast import/parse 검증 실패. 빌드 머신이 x86_64 Linux(CloudShell)가 아니면" >&2
    echo "           정상일 수 있으나(런타임만 x86_64 필요), 아키텍처 일치 환경에서 재빌드를 권장합니다." >&2
fi
( cd "$(dirname "${LAYER_DIR}")" && zip -r9 /tmp/${PROJECT_NAME}-layer.zip python/ > /dev/null )
LAYER_ARN=$(aws lambda publish-layer-version \
    --layer-name "${PROJECT_NAME}-dependencies" \
    --zip-file "fileb:///tmp/${PROJECT_NAME}-layer.zip" \
    --compatible-runtimes python3.12 \
    --compatible-architectures x86_64 \
    --region "${REGION}" \
    --query LayerVersionArn --output text)
echo "  OK Layer: ${LAYER_ARN}"

# [W-HARNESS-INVALID] HARNESS_ID 사전 검증 — 플레이스홀더인 채로 배포되면
# EventBridge 알람 트리거 시 모든 AI 진단 요청이 런타임 오류를 반환하므로 차단.
# 환경변수로 실제 값을 주입하거나, 스크립트 상단에서 설정해야 한다.
HARNESS_ID="${HARNESS_ID:-REPLACE_WITH_YOUR_HARNESS_ID}"
if [ "$HARNESS_ID" = "REPLACE_WITH_YOUR_HARNESS_ID" ] || [ -z "$HARNESS_ID" ]; then
    echo "❌ ERROR: HARNESS_ID가 설정되지 않았습니다."
    echo "   AgentCore Runtime(Harness)를 먼저 생성한 뒤, 그 전체 ARN을 환경변수로 지정하세요:"
    echo "     export HARNESS_ID=arn:aws:bedrock-agentcore:${REGION}:<ACCOUNT_ID>:runtime/<ID>"
    echo "   (invoke_agent_runtime 은 agentRuntimeArn 전체 ARN 을 요구합니다. 짧은 ID 아님)"
    echo "     ./deploy.sh"
    echo "   (Harness 미설정 상태로 Lambda를 배포하면 AI 진단이 전부 실패합니다.)"
    exit 1
fi

# [DEFAULT-SAFE] AI 운영 모드: 기본 report_only. 자동 실행은 export OPERATION_MODE=auto_execute
OPERATION_MODE="${OPERATION_MODE:-report_only}"
case "${OPERATION_MODE}" in report_only|auto_execute) ;; *) echo "❌ OPERATION_MODE는 report_only 또는 auto_execute"; exit 1;; esac
echo "  → AI 운영 모드: ${OPERATION_MODE}"
# [AI-FC-04 후속] 역할 미확인(member-unverified / parent_not_found) 대상 분석 허용 여부.
#   기본 true(진행, 역할 의존 권고만 보수적). 차단하려면 export ALLOW_UNVERIFIED_ROLE_ANALYSIS=false
ALLOW_UNVERIFIED_ROLE_ANALYSIS="${ALLOW_UNVERIFIED_ROLE_ANALYSIS:-true}"
# B8-H01: fail-open 방지 — OPERATION_MODE/CROSS_REVIEW_ENABLED와 동일하게 true/false만 허용.
case "${ALLOW_UNVERIFIED_ROLE_ANALYSIS}" in true|false) ;; *) echo "❌ ALLOW_UNVERIFIED_ROLE_ANALYSIS는 true/false만 허용"; exit 1 ;; esac
echo "  → 역할 미확인 대상 분석: ${ALLOW_UNVERIFIED_ROLE_ANALYSIS}"

# IAM Role이 사용 가능할 때까지 대기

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
REPORT_TOPIC_ARN=$(aws sns create-topic --name "${REPORT_TOPIC_NAME}" --region "${REGION}" --query TopicArn --output text 2>/dev/null) \
    || REPORT_TOPIC_ARN="arn:aws:sns:${REGION}:${ACCOUNT_ID}:${REPORT_TOPIC_NAME}"
REPORT_TABLE="aiops-reports"
if ! aws dynamodb describe-table --table-name "${REPORT_TABLE}" --region "${REGION}" >/dev/null 2>&1; then
    aws dynamodb create-table --table-name "${REPORT_TABLE}" \
        --attribute-definitions AttributeName=report_id,AttributeType=S \
        --key-schema AttributeName=report_id,KeyType=HASH --billing-mode PAY_PER_REQUEST \
        --region "${REGION}" >/dev/null
    aws dynamodb wait table-exists --table-name "${REPORT_TABLE}" --region "${REGION}" 2>/dev/null || true
    aws dynamodb update-time-to-live --table-name "${REPORT_TABLE}" \
        --time-to-live-specification Enabled=true,AttributeName=ttl_expire --region "${REGION}" >/dev/null 2>&1 || true
fi
echo "  리포트 SNS: ${REPORT_TOPIC_ARN} (구독: aws sns subscribe --topic-arn ${REPORT_TOPIC_ARN} --protocol email --notification-endpoint you@example.com)"

export HARNESS_ID OPERATION_MODE ALLOW_UNVERIFIED_ROLE_ANALYSIS PRIMARY_MODEL_ID DEBATE_MODEL_ID CROSS_REVIEW_MODEL_ID CROSS_REVIEW_ENABLED \
    CROSS_REVIEW_MAX_ROUNDS CROSS_REVIEW_MAX_TOKENS CROSS_REVIEW_GRADES REPORT_TOPIC_ARN REPORT_TABLE REPORT_TAG_KEYS DLQ_URL DB_IDENTIFIER
export ALARM_PREFIX="aiops-" AIOPS_APPROVAL_TABLE="${DYNAMODB_TABLE}"
LAMBDA_ENV_FILE="$(mktemp)"
DB_LOG_CONFIG="${LAMBDA_DB_LOG_CONFIG}" python3 - "$LAMBDA_ENV_FILE" <<'PYENV'
import json, os, sys
keys = ["AI_TRIGGER_POLICY_REQUIRED","HARNESS_ID","OPERATION_MODE","ALLOW_UNVERIFIED_ROLE_ANALYSIS","PRIMARY_MODEL_ID","DEBATE_MODEL_ID","CROSS_REVIEW_MODEL_ID",
        "CROSS_REVIEW_ENABLED","CROSS_REVIEW_MAX_ROUNDS","CROSS_REVIEW_MAX_TOKENS","CROSS_REVIEW_GRADES","REPORT_TOPIC_ARN","REPORT_TABLE",
        "REPORT_TAG_KEYS","ALARM_PREFIX","DLQ_URL","DB_IDENTIFIER","AIOPS_APPROVAL_TABLE","DB_LOG_CONFIG"]
json.dump({"Variables": {k: os.environ.get(k, "") for k in keys if os.environ.get(k, "") != ""}}, open(sys.argv[1], "w"))
PYENV
echo "  → IAM Role 전파 대기 (10초)..."
sleep 10

# Lambda 함수 생성 또는 업데이트
LAMBDA_ARN=$(aws lambda create-function \
    --function-name "${LAMBDA_FUNCTION_NAME}" \
    --runtime python3.12 \
    --architectures x86_64 \
    --handler invoke_harness.lambda_handler \
    --role "arn:aws:iam::${ACCOUNT_ID}:role/${LAMBDA_ROLE_NAME}" \
    --zip-file fileb://lambda/invoke_harness.zip \
    --layers "${LAYER_ARN}" \
    --timeout 300 \
    --memory-size 256 \
    --environment "file://${LAMBDA_ENV_FILE}" \
    --tags Project=${PROJECT_NAME} \
    --query 'FunctionArn' --output text \
    2>/dev/null) || {
    echo "  → Lambda 이미 존재, 코드 업데이트..."
    aws lambda update-function-code \
        --function-name "${LAMBDA_FUNCTION_NAME}" \
        --zip-file fileb://lambda/invoke_harness.zip \
        --architectures x86_64 \
        --query 'FunctionArn' --output text > /dev/null
    # R7-AI-012: 코드 갱신 완료 대기 후 구성 갱신 (ResourceConflictException 방지)
    aws lambda wait function-updated --function-name "${LAMBDA_FUNCTION_NAME}" --region "${REGION}" 2>/dev/null || true
    aws lambda update-function-configuration \
        --function-name "${LAMBDA_FUNCTION_NAME}" \
        --runtime python3.12 \
        --layers "${LAYER_ARN}" \
        --environment "file://${LAMBDA_ENV_FILE}" \
        --region "${REGION}" \
        --query 'FunctionArn' --output text
    LAMBDA_ARN="arn:aws:lambda:${REGION}:${ACCOUNT_ID}:function:${LAMBDA_FUNCTION_NAME}"
}

echo "  ✓ Lambda: ${LAMBDA_ARN}"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 6: EventBridge Rules 생성
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 6: EventBridge Rules 생성..."

# Alarm Rule
echo "  → Alarm Rule: ${EVENTBRIDGE_ALARM_RULE}"
# [B7a-H06] 레거시 T1 규칙의 --state 전환(DISABLED)은 이중 디스패처 방지 핵심 안전장치다.
#   실패를 || true 로 묵살하면 규칙이 ENABLED 로 남아 조용히 이중 호출될 수 있으므로 감지·중단한다.
if ! aws events put-rule \
    --name "${EVENTBRIDGE_ALARM_RULE}" \
    --event-pattern '{
        "source": ["aws.cloudwatch"],
        "detail-type": ["CloudWatch Alarm State Change"],
        "detail": {
            "alarmName": [{"prefix": "aiops-"}],
            "state": {"value": ["ALARM"]}
        }
    }' \
    --state "$([ "${AI_TRIGGER_POLICY_REQUIRED}" = "true" ] && echo DISABLED || echo ENABLED)" \
    --tags Key=Project,Value=${PROJECT_NAME} >/dev/null; then
    echo "❌ EventBridge Alarm Rule(${EVENTBRIDGE_ALARM_RULE}) put-rule 실패 — 레거시 규칙 상태 전환이 적용되지 않았습니다(이중 디스패처 위험). 권한/스로틀링 확인 후 재시도하세요." >&2
    exit 1
fi

# Lambda에 EventBridge 호출 권한 부여
aws lambda add-permission \
    --function-name "${LAMBDA_FUNCTION_NAME}" \
    --statement-id "eventbridge-alarm-invoke" \
    --action "lambda:InvokeFunction" \
    --principal "events.amazonaws.com" \
    --source-arn "arn:aws:events:${REGION}:${ACCOUNT_ID}:rule/${EVENTBRIDGE_ALARM_RULE}" \
    2>/dev/null || true

# Alarm Rule Target 설정 ([NEW-H1] DLQ + RetryPolicy 포함 — Lambda 실패 시 재시도/유실 방지)
aws events put-targets \
    --rule "${EVENTBRIDGE_ALARM_RULE}" \
    --targets "$(cat <<TGTEOF
[{"Id":"invoke-harness-lambda","Arn":"${LAMBDA_ARN}","DeadLetterConfig":{"Arn":"${DLQ_ARN}"},"RetryPolicy":{"MaximumRetryAttempts":2,"MaximumEventAgeInSeconds":300}}]
TGTEOF
)" \
    2>/dev/null || true

# Scheduled Rule
echo "  → Scheduled Rule: ${EVENTBRIDGE_SCHEDULE_RULE}"
# [B7a-H06] Scheduled 레거시 규칙도 --state 전환 실패를 감지·중단(이중 디스패처 방지).
if ! aws events put-rule \
    --name "${EVENTBRIDGE_SCHEDULE_RULE}" \
    --schedule-expression "rate(1 hour)" \
    --state "$([ "${AI_TRIGGER_POLICY_REQUIRED}" = "true" ] && echo DISABLED || echo ENABLED)" \
    --tags Key=Project,Value=${PROJECT_NAME} >/dev/null; then
    echo "❌ EventBridge Scheduled Rule(${EVENTBRIDGE_SCHEDULE_RULE}) put-rule 실패 — 레거시 규칙 상태 전환이 적용되지 않았습니다(이중 디스패처 위험). 권한/스로틀링 확인 후 재시도하세요." >&2
    exit 1
fi

aws lambda add-permission \
    --function-name "${LAMBDA_FUNCTION_NAME}" \
    --statement-id "eventbridge-schedule-invoke" \
    --action "lambda:InvokeFunction" \
    --principal "events.amazonaws.com" \
    --source-arn "arn:aws:events:${REGION}:${ACCOUNT_ID}:rule/${EVENTBRIDGE_SCHEDULE_RULE}" \
    2>/dev/null || true

aws events put-targets \
    --rule "${EVENTBRIDGE_SCHEDULE_RULE}" \
    --targets "$(cat <<TGTEOF
[{"Id":"periodic-health-check","Arn":"${LAMBDA_ARN}","Input":"{\"source\": \"eventbridge_schedule\", \"check_type\": \"scheduled_health_check\", \"db_identifier\": \"${DB_IDENTIFIER}\"}","DeadLetterConfig":{"Arn":"${DLQ_ARN}"},"RetryPolicy":{"MaximumRetryAttempts":2,"MaximumEventAgeInSeconds":3600}}]
TGTEOF
)" \
    2>/dev/null || true
# [FullScan3x B6-M01] 스케줄 타깃을 shorthand('Id=...,Input=...') 대신 JSON heredoc 으로 전달하고
#   DLQ/RetryPolicy 를 포함(alarm rule 과 동일). shorthand 는 Input JSON 내 콤마/중괄호에 취약하고 DLQ 가
#   없어 전달 실패 이벤트가 유실됐다. 타깃 등록 성공 여부는 아래 list-targets-by-rule 로 검증.
aws events list-targets-by-rule --rule "${EVENTBRIDGE_SCHEDULE_RULE}" --region "${REGION}" \
    --query 'length(Targets)' --output text 2>/dev/null | grep -qE '^[1-9]' \
    || echo "  ⚠️  스케줄 규칙 타깃 등록 확인 실패 — 정기 점검이 동작하지 않을 수 있습니다(수동 확인 필요)."

# AUDIT A11: Lambda 비동기 실행 실패(예외)는 Lambda 측 재시도 후 DLQ 로 전달
aws lambda put-function-event-invoke-config --function-name "${LAMBDA_FUNCTION_NAME}" \
    --maximum-retry-attempts 2 --maximum-event-age-in-seconds 3600 \
    --destination-config "{\"OnFailure\":{\"Destination\":\"${DLQ_ARN}\"}}" >/dev/null 2>&1 || true
[ -z "${DB_IDENTIFIER}" ] && echo "  ⚠️ DB_IDENTIFIER 미설정: 정기 점검은 대상이 없어 실행되지 않습니다"
# AUDIT A01: Prometheus(AMP Alertmanager) 심층 경보 → SNS → Lambda → AI 진단 연결
#   ALERT_SNS_TOPIC_ARN 미지정 시 모니터링 배포가 남긴 .generated/sns-topic-arn 사용 (PRODUCTION)
_ALERT_FILE=""
# R7-AI-006: set -e 하에서 명령치환 실패가 배포를 종료하지 않도록 빈 값 초기화 + 명시적 if 로 분리
ALERT_SNS_TOPIC_ARN="${ALERT_SNS_TOPIC_ARN:-}"
if [ -z "${ALERT_SNS_TOPIC_ARN}" ] && [ -n "${_ALERT_FILE}" ] && [ -f "${_ALERT_FILE}" ]; then
    ALERT_SNS_TOPIC_ARN="$(cat "${_ALERT_FILE}" 2>/dev/null || true)"
fi
if [ "${AI_TRIGGER_POLICY_REQUIRED}" = "false" ] && [ -n "${ALERT_SNS_TOPIC_ARN}" ]; then
    _FN_ARN="arn:aws:lambda:${REGION}:${ACCOUNT_ID}:function:${LAMBDA_FUNCTION_NAME}"
    aws lambda add-permission --function-name "${LAMBDA_FUNCTION_NAME}" --statement-id "amp-alert-sns-invoke" \
        --action lambda:InvokeFunction --principal sns.amazonaws.com --source-arn "${ALERT_SNS_TOPIC_ARN}" \
        --region "${REGION}" >/dev/null 2>&1 || true
    aws sns subscribe --topic-arn "${ALERT_SNS_TOPIC_ARN}" --protocol lambda --notification-endpoint "${_FN_ARN}" \
        --region "${REGION}" >/dev/null 2>&1 && echo "   Prometheus 경보 → AI 연결: ${ALERT_SNS_TOPIC_ARN}" \
        || echo "   (Prometheus 경보 SNS 구독 실패 — 수동 구독 필요)"
else
    echo "   ℹ️ ALERT_SNS_TOPIC_ARN 미설정: Prometheus 심층 경보는 AI 를 자동 호출하지 않습니다"
fi
echo "  ✓ EventBridge Rules 생성 완료"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 7: Secrets Manager 안내
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 7: Secrets Manager 설정"
echo ""
echo "  아래 명령으로 DB 자격증명을 생성하세요:"
echo ""
echo "  # 읽기 전용 사용자"
echo "  aws secretsmanager create-secret \\"
echo "      --name '${PROJECT_NAME}/db/readonly' \\"
echo "      --secret-string '{\"host\":\"YOUR_CLUSTER_ENDPOINT\",\"port\":5432,\"dbname\":\"postgres\",\"username\":\"dbagent_readonly\",\"password\":\"YOUR_PASSWORD\"}'"
echo ""
echo "  # Action 사용자"
echo "  aws secretsmanager create-secret \\"
echo "      --name '${PROJECT_NAME}/db/action' \\"
echo "      --secret-string '{\"host\":\"YOUR_CLUSTER_ENDPOINT\",\"port\":5432,\"dbname\":\"postgres\",\"username\":\"dbagent_action\",\"password\":\"YOUR_PASSWORD\"}'"
echo ""
echo "  ℹ️  생성 후 config/db_config.yaml의 secret_arn을 업데이트하세요."
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# Step 8: Harness 생성 안내
# ─────────────────────────────────────────────────────────────────────────────

echo "▶ Step 8: AgentCore Harness 배포 안내"
echo ""
echo "  이 스크립트는 Harness 를 만들지 않습니다. Harness 는 harness-project/ 로 배포합니다."
echo ""
echo "  - 통합 콘솔: AI 장애 대응 → AI 스택 배포"
echo "  - 직접 배포: AWS_PROFILE=<profile> AWS_REGION=${REGION:-<region>} ../harness-project/deploy.sh"
echo "    (프롬프트는 harness-project/prompts/, 모델은 config/model_config.yaml 과 동일하게 — Bedrock 모델만)"
echo ""
echo "  배포한 실행 대상의 ARN 을 HARNESS_ID 로 export 한 뒤 ./deploy.sh 를 다시 실행하면"
echo "  Lambda(${LAMBDA_FUNCTION_NAME}) 환경변수가 일괄 갱신됩니다."
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# 완료
# ─────────────────────────────────────────────────────────────────────────────

echo "═══════════════════════════════════════════════════════════════"
echo " ✅ 배포 완료!"
echo ""
echo " 남은 작업:"
echo "   1. Secrets Manager에 DB 자격증명 생성 (Step 7 참조)"
echo "   2. DB에 Agent 사용자 생성: psql -v readonly_password='...' -v action_password='...' -f setup/create_db_users.sql (미지정 시 스크립트가 즉시 중단됨)"
echo "   3. Console에서 Harness 생성 (Step 8 참조)"
echo "   4. Lambda 환경 변수에 HARNESS_ID 설정"
echo "   5. SNS 토픽에 이메일 구독 추가"
echo "   6. 테스트: scenarios/ 디렉토리 참조"
echo "═══════════════════════════════════════════════════════════════"

# T1 service is the only automatic LLM dispatcher after migration. Existing SNS
# subscriptions may still reach Lambda, whose fail-closed guard rejects them.
if [ "${AI_TRIGGER_POLICY_REQUIRED}" = "true" ]; then
    export TRIGGER_FROM_MAIN_DEPLOY="true"
    export ENABLE_AI_TRIGGER="true"
    export AWS_REGION="${REGION}"
    # 레거시 T1 경로 이름은 이 저장소가 실제로 만든 것(Workshop 네이밍)을 넘긴다.
    export LEGACY_HARNESS_FUNCTION="${LAMBDA_FUNCTION_NAME}"
    export LEGACY_T1_RULES="${EVENTBRIDGE_ALARM_RULE} ${EVENTBRIDGE_SCHEDULE_RULE}"
    # 이 저장소의 모니터링 네임스페이스는 observability 다(PRODUCTION 은 db-monitoring).
    # 운영자가 명시하지 않았을 때만 저장소 기본값을 적용한다.
    export TRIGGER_NAMESPACE="${TRIGGER_NAMESPACE:-observability}"
    export HARNESS_ID OPERATION_MODE ALLOW_UNVERIFIED_ROLE_ANALYSIS REPORT_TOPIC_ARN REPORT_TAG_KEYS \
        PRIMARY_MODEL_ID DEBATE_MODEL_ID CROSS_REVIEW_MODEL_ID CROSS_REVIEW_ENABLED \
        CROSS_REVIEW_MAX_ROUNDS CROSS_REVIEW_MAX_TOKENS CROSS_REVIEW_GRADES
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
    DAILY_NAMESPACE="${DAILY_NAMESPACE:-${NAMESPACE:-observability}}" \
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
