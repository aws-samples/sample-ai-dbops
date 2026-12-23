#!/bin/bash
# ─────────────────────────────────────────────────────────────────────
# AI DBOps — Tier 1 트리거 서비스(EKS) 배포 스크립트
# ─────────────────────────────────────────────────────────────────────
# 사용법 (상위 deploy.sh 가 ENABLE_AI_TRIGGER=true 일 때만 호출한다):
#   ENABLE_AI_TRIGGER=true \
#   AWS_REGION=ap-northeast-2 \
#   TRIGGER_IMAGE=<account>.dkr.ecr.<region>.amazonaws.com/aiops-trigger@sha256:<digest> \
#   TRIGGER_ROLE_ARN=arn:aws:iam::<account>:role/aiops-trigger-irsa \
#   AMP_ENDPOINT=https://aps-workspaces.<region>.amazonaws.com/workspaces/ws-xxxxxxxx \
#   HARNESS_ID=arn:aws:bedrock-agentcore:<region>:<account>:runtime/<id> \
#   REPORT_TOPIC_ARN=arn:aws:sns:<region>:<account>:aiops-reports \
#   ./deploy-trigger.sh
#
# 항상 필요한 추가 입력:
#   TRIGGER_CLUSTER_NAME=<EKS 클러스터 이름>            # IRSA/컨텍스트 바인딩 확인
#   TRIGGER_REMOTE_READONLY_ACK=<HARNESS_ID 와 동일 값>  # 원격(Runtime·MCP 도구) 보고전용 확인 승인
#     ↳ 이 Pod 의 OPERATION_MODE=report_only 는 원격 도구 환경에 전파되지 않으며,
#       payload 의 mode/instruction 은 강제 장치가 아니다(프롬프트 수준 요청).
#
# 직접 실행(상위 deploy.sh 경유가 아닌 경우)에는 레거시 Tier 1 경로가 닫혔음을
# 증명해야 한다(아래 "레거시 Tier 1 경로 차단 확인" 참고):
#   TRIGGER_LEGACY_MIGRATION_ACK=<레거시 Lambda CodeSha256>
# 상위 deploy.sh 는 TRIGGER_FROM_MAIN_DEPLOY=true 를 전달한다.
#
# 이 스크립트가 하지 않는 일 (의도적):
#   - 이미지 빌드·푸시를 하지 않는다. 이미 푸시된 불변 참조(@sha256:)만 받는다
#   - IAM 역할·정책을 만들거나 연결하지 않는다. TRIGGER_ROLE_ARN(OIDC 신뢰관계 + 최소권한
#     정책 연결 완료)을 요구하고, 읽기 검증(get-role / simulate-principal-policy)만 한다
#   - DB·Secrets·승인 테이블을 건드리지 않는다(서비스는 report_only)
#   - 상태 PVC 를 삭제하지 않는다(분석 이력·쿨다운 보존)
#
# 순서: 로컬 설정 검증 → AWS 읽기 검증 → 렌더링 → kubectl 서버 드라이런 → 적용
#       (클라우드/클러스터를 바꾸기 전에 검증을 모두 끝낸다)
# ─────────────────────────────────────────────────────────────────────

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AIOPS_AGENT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${AIOPS_AGENT_DIR}"

die() { echo "ERROR: $*" >&2; exit 1; }

# ─── 0. 명시적 활성화 게이트 ───────────────────────────────────────
#   상위 deploy.sh 는 ENABLE_AI_TRIGGER=true 일 때만 이 스크립트를 호출한다.
#   직접 실행된 경우에도 같은 게이트를 적용한다(기본 비활성).
if [ "${ENABLE_AI_TRIGGER:-false}" != "true" ]; then
    echo "ℹ️  ENABLE_AI_TRIGGER != true → Tier 1 트리거 서비스 배포를 건너뜁니다."
    exit 0
fi

for _cmd in python3 aws kubectl; do
    command -v "${_cmd}" >/dev/null 2>&1 || die "${_cmd} 가 필요합니다."
done
python3 -c "import yaml" 2>/dev/null || die "python3 에 PyYAML 이 필요합니다 (pip install pyyaml)."
# 설정 검증은 제외시간/딥다이브의 IANA 타임존을 실제로 해석한다(zoneinfo).
# 배포 호스트에 타임존 DB 가 없으면 정상 설정도 검증 실패로 보인다.
python3 -c "import zoneinfo;assert zoneinfo.available_timezones()" 2>/dev/null || \
    die "python3 zoneinfo 가 IANA 타임존 DB 를 찾지 못했습니다.
  해결: pip install tzdata (또는 OS tzdata 패키지 설치) 후 다시 실행하세요.
  (컨테이너 이미지는 trigger/requirements.txt 의 tzdata 로 보장됩니다)"

# ─── 1. 필수 입력값 검증 (플레이스홀더·예시값 거부) ───────────────

reject_placeholder() {
    # $1=이름 $2=값 — 예시/미기입 값이 클라우드에 들어가는 것을 막는다
    local name="$1" value="$2"
    case "${value}" in
        ""|*CHANGE_ME*|*changeme*|*123456789012*|*'<'*|*'>'*|*'${'*|*EXAMPLE*|*example.com*|*your-*|*xxxx*|*YOUR_*)
            die "${name} 에 예시/미기입 값이 들어 있습니다: '${value}'" ;;
    esac
}

require_var() {
    local name="$1"
    eval "local value=\${${name}:-}"
    [ -n "${value}" ] || die "${name} 환경변수를 설정하세요."
    reject_placeholder "${name}" "${value}"
}

for _v in AWS_REGION TRIGGER_IMAGE TRIGGER_ROLE_ARN AMP_ENDPOINT HARNESS_ID REPORT_TOPIC_ARN; do
    require_var "${_v}"
done

[[ "${AWS_REGION}" =~ ^[a-z]{2}(-gov)?-[a-z]+-[0-9]$ ]] || die "AWS_REGION 형식이 아닙니다: ${AWS_REGION}"

# 이미지: 태그는 덮어쓰일 수 있으므로 다이제스트 고정 참조만 허용(상태 저장 단일 인스턴스 서비스)
[[ "${TRIGGER_IMAGE}" =~ ^[A-Za-z0-9._/:-]+@sha256:[0-9a-f]{64}$ ]] || \
    die "TRIGGER_IMAGE 는 불변 다이제스트 참조여야 합니다: <repo>@sha256:<64 hex>. 현재: ${TRIGGER_IMAGE}
  (이 스크립트는 이미지를 빌드·푸시하지 않습니다. 빌드:
   docker build -f ai-agent/trigger/Dockerfile -t <repo>:<tag> ai-agent  → push → 다이제스트 확인)"

[[ "${TRIGGER_ROLE_ARN}" =~ ^arn:aws[a-z-]*:iam::[0-9]{12}:role/.+$ ]] || \
    die "TRIGGER_ROLE_ARN 형식이 아닙니다: ${TRIGGER_ROLE_ARN}"
[[ "${HARNESS_ID}" =~ ^arn:aws[a-z-]*:bedrock-agentcore:[a-z0-9-]+:[0-9]{12}:runtime/.+$ ]] || \
    die "HARNESS_ID 는 AgentCore Runtime 전체 ARN 이어야 합니다: ${HARNESS_ID}"
[[ "${REPORT_TOPIC_ARN}" =~ ^arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:.+$ ]] || \
    die "REPORT_TOPIC_ARN 형식이 아닙니다: ${REPORT_TOPIC_ARN}"

# AMP 질의 엔드포인트에서 워크스페이스 ID 를 추출한다(ARN 구성·검증용)
AMP_ENDPOINT="${AMP_ENDPOINT%/}"
[[ "${AMP_ENDPOINT}" =~ ^https://aps-workspaces\.([a-z0-9-]+)\.amazonaws\.com/workspaces/(ws-[0-9a-f-]+)$ ]] || \
    die "AMP_ENDPOINT 형식이 아닙니다(https://aps-workspaces.<region>.amazonaws.com/workspaces/ws-...): ${AMP_ENDPOINT}"
AMP_ENDPOINT_REGION="${BASH_REMATCH[1]}"
AMP_WORKSPACE_ID="${BASH_REMATCH[2]}"
[ "${AMP_ENDPOINT_REGION}" = "${AWS_REGION}" ] || \
    die "AMP_ENDPOINT 리전(${AMP_ENDPOINT_REGION}) 과 AWS_REGION(${AWS_REGION}) 이 다릅니다."

for _arn_var in HARNESS_ID REPORT_TOPIC_ARN; do
    eval "local_value=\${${_arn_var}}"
    case "${local_value}" in
        *":${AWS_REGION}:"*) ;;
        *) die "${_arn_var} 의 리전이 AWS_REGION(${AWS_REGION}) 과 다릅니다: ${local_value}" ;;
    esac
done

# 어느 클러스터에 배포하는지 명시해야 한다. 이 값으로 (a) 역할 신뢰관계가 '이' 클러스터의
# OIDC 공급자를 가리키는지, (b) 현재 kubectl 컨텍스트가 '그' 클러스터인지 둘 다 검증한다.
# (ServiceAccount 주석만으로는 다른 클러스터의 OIDC 가 섞여도 드러나지 않는다)
TRIGGER_CLUSTER_NAME="${TRIGGER_CLUSTER_NAME:-}"
[ -n "${TRIGGER_CLUSTER_NAME}" ] || die "TRIGGER_CLUSTER_NAME (EKS 클러스터 이름)을 설정하세요.
  IRSA 역할 신뢰관계와 현재 kubectl 컨텍스트가 같은 클러스터인지 확인하는 데 필요합니다."
reject_placeholder TRIGGER_CLUSTER_NAME "${TRIGGER_CLUSTER_NAME}"

# 쿠버네티스 식별자(네임스페이스/ServiceAccount/StorageClass)도 매니페스트에 들어가므로 형식 검증
TRIGGER_NAMESPACE="${TRIGGER_NAMESPACE:-db-monitoring}"
TRIGGER_SERVICE_ACCOUNT="${TRIGGER_SERVICE_ACCOUNT:-ai-trigger-sa}"
TRIGGER_STORAGE_CLASS="${TRIGGER_STORAGE_CLASS:-gp3}"
TRIGGER_STATE_STORAGE="${TRIGGER_STATE_STORAGE:-10Gi}"
for _pair in "TRIGGER_NAMESPACE:${TRIGGER_NAMESPACE}" "TRIGGER_SERVICE_ACCOUNT:${TRIGGER_SERVICE_ACCOUNT}" \
             "TRIGGER_STORAGE_CLASS:${TRIGGER_STORAGE_CLASS}"; do
    _n="${_pair%%:*}"; _val="${_pair#*:}"
    [[ "${_val}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || die "${_n} 이 DNS-1123 이름 형식이 아닙니다: ${_val}"
done
[[ "${TRIGGER_STATE_STORAGE}" =~ ^[0-9]+(Mi|Gi|Ti)$ ]] || die "TRIGGER_STATE_STORAGE 형식이 아닙니다: ${TRIGGER_STATE_STORAGE}"

# ─── 2. 모델 설정 (config/model_config.yaml, 환경변수로 덮어쓰기) ──
#   setup/deploy.sh 와 동일한 출처·동일한 키를 사용한다. Bedrock 모델 ID 만 허용.
MODEL_CFG="config/model_config.yaml"
[ -f "${MODEL_CFG}" ] || die "${MODEL_CFG} 가 없습니다."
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
CROSS_REVIEW_MAX_TOKENS="${CROSS_REVIEW_MAX_TOKENS:-$(_mc cross_review.max_tokens)}"
REPORT_TAG_KEYS="${REPORT_TAG_KEYS:-$(_mc report_tag_keys)}"
# 설정 파일에 값이 없을 때의 기본값 — aiops_common.load_model_config 기본값과 일치시킨다
CROSS_REVIEW_ENABLED="${CROSS_REVIEW_ENABLED:-false}"
CROSS_REVIEW_MAX_ROUNDS="${CROSS_REVIEW_MAX_ROUNDS:-3}"
CROSS_REVIEW_GRADES="${CROSS_REVIEW_GRADES:-gold,silver,bronze}"
CROSS_REVIEW_MAX_TOKENS="${CROSS_REVIEW_MAX_TOKENS:-2000}"
DEBATE_MODEL_ID="${DEBATE_MODEL_ID:-${PRIMARY_MODEL_ID}}"
case "${CROSS_REVIEW_ENABLED}" in true|false) ;; *) die "CROSS_REVIEW_ENABLED 는 true/false 여야 합니다: ${CROSS_REVIEW_ENABLED}";; esac
[[ "${CROSS_REVIEW_MAX_ROUNDS}" =~ ^[1-3]$ ]] || die "CROSS_REVIEW_MAX_ROUNDS 는 1~3: ${CROSS_REVIEW_MAX_ROUNDS}"
[[ "${CROSS_REVIEW_MAX_TOKENS}" =~ ^[1-9][0-9]{2,3}$ ]] &&
    (( CROSS_REVIEW_MAX_TOKENS >= 256 && CROSS_REVIEW_MAX_TOKENS <= 8192 )) || die "CROSS_REVIEW_MAX_TOKENS 는 256~8192 정수"
[[ "${CROSS_REVIEW_GRADES}" =~ ^[a-z]+(,[a-z]+)*$ ]] || die "CROSS_REVIEW_GRADES 형식 오류: ${CROSS_REVIEW_GRADES}"
# Bedrock 모델 ID 형식 검증 (외부 API 키·URL 차단) — aiops_common.validate_bedrock_model_id 와 동일 기준
for _m in "${PRIMARY_MODEL_ID}" "${CROSS_REVIEW_MODEL_ID}" "${DEBATE_MODEL_ID}"; do
    if [[ -z "$_m" || "$_m" == *"://"* || "$_m" == sk-* ]] || \
       ! [[ "$_m" =~ ^((global|us|eu|apac|jp|au|ca)\.)?(anthropic|openai|amazon|meta|mistral|cohere|ai21|deepseek|qwen|writer)\. || "$_m" == arn:aws*:bedrock:* ]]; then
        die "Bedrock 모델 ID 가 아닙니다: '$_m' (외부 LLM API 는 지원하지 않음)"
    fi
done

# DB_CONFIG_BUCKET 은 선택값: 수동 등록 대상(manual_targets.yaml) 조회가 필요할 때만 설정한다.
DB_CONFIG_BUCKET="${DB_CONFIG_BUCKET:-}"
if [ -n "${DB_CONFIG_BUCKET}" ]; then
    reject_placeholder DB_CONFIG_BUCKET "${DB_CONFIG_BUCKET}"
    [[ "${DB_CONFIG_BUCKET}" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]] || die "DB_CONFIG_BUCKET 형식 오류: ${DB_CONFIG_BUCKET}"
fi

echo "═══════════════════════════════════════════════════════════"
echo " AI DBOps Tier 1 Trigger Deploy (report_only)"
echo " Region:        ${AWS_REGION}"
echo " Namespace:     ${TRIGGER_NAMESPACE}"
echo " Image:         ${TRIGGER_IMAGE}"
echo " IRSA Role:     ${TRIGGER_ROLE_ARN}"
echo " AMP Workspace: ${AMP_WORKSPACE_ID}"
echo " Cross-review:  ${CROSS_REVIEW_ENABLED}"
echo "═══════════════════════════════════════════════════════════"

# ─── 3. 로컬 설정 검증 (클라우드 호출 전) ─────────────────────────

echo ""
echo "🧪 [1/6] 트리거 설정 검증 (/config 3개 파일)..."

TRIGGER_CONFIG_DIR="${TRIGGER_CONFIG_DIR:-${AIOPS_AGENT_DIR}/config}"
for _f in ai-trigger-rules.yaml ai-analysis-exclusions.yaml ai-deep-dive.yaml; do
    [ -f "${TRIGGER_CONFIG_DIR}/${_f}" ] || die "${TRIGGER_CONFIG_DIR}/${_f} 가 없습니다."
done

# 서비스 자신의 fail-closed 검증기를 그대로 사용한다(배포와 런타임의 판정이 갈리지 않도록).
# PYTHONPATH 는 덮어쓰지 않고 앞에 추가한다(운영자가 지정한 추가 경로/가상환경 경로 보존).
VALIDATE_JSON="$(PYTHONPATH="${AIOPS_AGENT_DIR}${PYTHONPATH:+:${PYTHONPATH}}" python3 -m trigger.service \
    --config "${TRIGGER_CONFIG_DIR}" --validate)" || die "트리거 설정 검증 실패 (위 오류 메시지 확인)"
echo "   ${VALIDATE_JSON}"

TRIGGER_ENABLED="$(python3 -c 'import json,sys;print(str(json.loads(sys.argv[1])["enabled"]).lower())' "${VALIDATE_JSON}")"
TRIGGER_TARGETS="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["targets"])' "${VALIDATE_JSON}")"
# 비활성 설정 배포는 허용하지 않는다(우회 수단 없음).
#   replicas=1 로 Pod 가 생성되고 프로세스는 기동 즉시 SystemExit → CrashLoopBackOff 가 된다.
#   "배포했지만 동작하지 않는" 상태를 만드는 것이 운영상 가장 위험하다.
if [ "${TRIGGER_ENABLED}" != "true" ] || [ "${TRIGGER_TARGETS}" = "0" ]; then
    die "ai-trigger-rules.yaml 이 enabled:false 또는 targets 가 비어 있습니다(enabled=${TRIGGER_ENABLED}, targets=${TRIGGER_TARGETS}).
  이대로 배포하면 Pod 가 기동 즉시 종료되어 CrashLoopBackOff 가 됩니다(우회 옵션 없음).
  실제 대상 서버와 임계치를 명시하고 enabled: true 로 바꾼 뒤 다시 실행하세요.
  Tier 1 을 쓰지 않으려면 ENABLE_AI_TRIGGER 를 설정하지 않으면 됩니다(상위 deploy.sh 기준)."
fi
echo "   ✅ 설정 검증 통과 (enabled=${TRIGGER_ENABLED}, targets=${TRIGGER_TARGETS})"

# ── DB 로그 수집(db_logs) 산출물 검증 — 클라우드 호출 전, 건너뛸 수 없다 ──
#   누락된 패키지/설정을 "조용히 비활성"으로 넘기면 분석에서 로그 증거가 사라지고
#   그 사실이 리포트에도 남지 않는다. 그래서 산출물 부재·불량은 항상 배포 중단이다.
#   반면 enabled:false 는 운영자의 정상적인 비활성화 선택이므로 배포를 막지 않고
#   비활성 상태를 분명히 출력한다(로그 생산 설정을 강제로 켜지 않는다).
echo ""
echo "🧪 [1/6b] DB 로그 수집 설정 검증 (db_logs)..."

[ -f "${AIOPS_AGENT_DIR}/db_logs/__init__.py" ] || \
    die "ai-agent/db_logs 패키지가 없습니다(${AIOPS_AGENT_DIR}/db_logs/__init__.py).
  이미지·Lambda 패키징이 로그 수집기를 포함하지 않은 상태이므로 배포를 중단합니다."
[ -f "${AIOPS_AGENT_DIR}/db_logs/__main__.py" ] || \
    die "ai-agent/db_logs/__main__.py 가 없습니다 — python3 -m db_logs --validate 를 실행할 수 없습니다."

# 설정 파일 해석 순서는 런타임(db_logs)과 동일하게 맞춘다:
#   DB_LOG_CONFIG → <TRIGGER_CONFIG_DIR>/ai-db-logs.yaml → <ai-agent>/config/ai-db-logs.yaml
DB_LOG_CONFIG_FILE="${DB_LOG_CONFIG:-}"
if [ -z "${DB_LOG_CONFIG_FILE}" ]; then
    if [ -f "${TRIGGER_CONFIG_DIR}/ai-db-logs.yaml" ]; then
        DB_LOG_CONFIG_FILE="${TRIGGER_CONFIG_DIR}/ai-db-logs.yaml"
    elif [ -f "${AIOPS_AGENT_DIR}/config/ai-db-logs.yaml" ]; then
        DB_LOG_CONFIG_FILE="${AIOPS_AGENT_DIR}/config/ai-db-logs.yaml"
    fi
fi
[ -n "${DB_LOG_CONFIG_FILE}" ] && [ -f "${DB_LOG_CONFIG_FILE}" ] || \
    die "ai-db-logs.yaml 을 찾을 수 없습니다.
  확인 순서: DB_LOG_CONFIG(=${DB_LOG_CONFIG:-미설정}) → ${TRIGGER_CONFIG_DIR}/ai-db-logs.yaml → ${AIOPS_AGENT_DIR}/config/ai-db-logs.yaml
  설정 파일 없이 배포하면 수집 범위·한도가 ConfigMap 에 실리지 않습니다."

# 런타임과 같은 검증기를 쓴다(배포·런타임 판정이 갈리지 않도록). exit 2 = 설정 불량.
DB_LOG_VALIDATE_JSON="$(PYTHONPATH="${AIOPS_AGENT_DIR}${PYTHONPATH:+:${PYTHONPATH}}" python3 -m db_logs \
    --validate --config "${DB_LOG_CONFIG_FILE}")" || \
    die "DB 로그 수집 설정 검증 실패: ${DB_LOG_CONFIG_FILE} (위 오류 메시지 확인)"
echo "   ${DB_LOG_VALIDATE_JSON}"

DB_LOG_ENABLED="$(python3 -c 'import json,sys;print(str(json.loads(sys.argv[1]).get("enabled")).lower())' \
    "${DB_LOG_VALIDATE_JSON}")"
case "${DB_LOG_ENABLED}" in
    true)
        echo "   ✅ DB 로그 수집 활성 (설정: ${DB_LOG_CONFIG_FILE})" ;;
    false)
        echo "   ⚠️  DB 로그 수집이 설정에서 비활성(enabled:false)입니다 — 운영자의 명시적 선택으로 간주합니다."
        echo "      · 분석 증거에 DB 로그가 포함되지 않습니다(없는데 있는 것처럼 보고되지 않습니다)."
        echo "      · IAM 정책의 CloudWatch Logs 읽기 문장도 생성되지 않습니다."
        echo "      · 다시 켤 때는 enabled:true 로 바꾼 뒤 이 스크립트를 재실행해야 합니다(재렌더링 필요)." ;;
    *)
        die "db_logs --validate 결과의 enabled 값을 해석할 수 없습니다: ${DB_LOG_VALIDATE_JSON}" ;;
esac

# ─── 4. AWS 읽기 검증 (변경 없음) ─────────────────────────────────

echo ""
echo "🔍 [2/6] AWS 리소스·권한 확인 (읽기 전용)..."

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
[ -n "${ACCOUNT_ID}" ] || die "aws sts get-caller-identity 실패 — 자격증명을 확인하세요."
echo "   호출 계정: ${ACCOUNT_ID}"

for _pair in "TRIGGER_ROLE_ARN:${TRIGGER_ROLE_ARN}" "HARNESS_ID:${HARNESS_ID}" "REPORT_TOPIC_ARN:${REPORT_TOPIC_ARN}"; do
    _n="${_pair%%:*}"; _val="${_pair#*:}"
    case "${_val}" in
        *":${ACCOUNT_ID}:"*) ;;
        *) die "${_n} 의 계정이 현재 자격증명 계정(${ACCOUNT_ID}) 과 다릅니다: ${_val}" ;;
    esac
done

AMP_WORKSPACE_ARN="arn:aws:aps:${AWS_REGION}:${ACCOUNT_ID}:workspace/${AMP_WORKSPACE_ID}"
AMP_STATUS="$(aws amp describe-workspace --workspace-id "${AMP_WORKSPACE_ID}" --region "${AWS_REGION}" \
    --query 'workspace.status.statusCode' --output text 2>/dev/null || echo "")"
[ "${AMP_STATUS}" = "ACTIVE" ] || die "AMP 워크스페이스 ${AMP_WORKSPACE_ID} 상태가 ACTIVE 가 아닙니다(값: '${AMP_STATUS:-조회실패}')."
aws sns get-topic-attributes --topic-arn "${REPORT_TOPIC_ARN}" --region "${AWS_REGION}" >/dev/null 2>&1 || \
    die "SNS 토픽을 확인할 수 없습니다: ${REPORT_TOPIC_ARN}"
echo "   ✅ AMP 워크스페이스 ACTIVE, SNS 토픽 확인"

# 클러스터 신원 확인: OIDC 발급자 + API 엔드포인트. 둘 다 조회 실패 시 중단(fail-closed).
CLUSTER_JSON="$(aws eks describe-cluster --name "${TRIGGER_CLUSTER_NAME}" --region "${AWS_REGION}" \
    --output json)" || die "EKS 클러스터를 조회할 수 없습니다: ${TRIGGER_CLUSTER_NAME} (${AWS_REGION})"
CLUSTER_OIDC_ISSUER="$(printf '%s' "${CLUSTER_JSON}" | python3 -c \
    'import json,sys;print((((json.load(sys.stdin).get("cluster") or {}).get("identity") or {}).get("oidc") or {}).get("issuer",""))')"
CLUSTER_ENDPOINT="$(printf '%s' "${CLUSTER_JSON}" | python3 -c \
    'import json,sys;print((json.load(sys.stdin).get("cluster") or {}).get("endpoint",""))')"
[ -n "${CLUSTER_OIDC_ISSUER}" ] || die "클러스터 ${TRIGGER_CLUSTER_NAME} 에 OIDC 발급자가 없습니다(IRSA 미설정).
  eksctl utils associate-iam-oidc-provider 등으로 OIDC 공급자를 먼저 연결하세요."
# 현재 kubectl 컨텍스트가 같은 클러스터를 가리키는지 확인(다른 클러스터에 배포하는 사고 방지)
KUBE_SERVER="$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null || echo "")"
[ -n "${KUBE_SERVER}" ] || die "현재 kubectl 컨텍스트를 확인할 수 없습니다."
if [ "${KUBE_SERVER%/}" != "${CLUSTER_ENDPOINT%/}" ]; then
    die "현재 kubectl 컨텍스트가 ${TRIGGER_CLUSTER_NAME} 이 아닙니다.
  kubectl 서버: ${KUBE_SERVER}
  클러스터 엔드포인트: ${CLUSTER_ENDPOINT}
  aws eks update-kubeconfig --name ${TRIGGER_CLUSTER_NAME} --region ${AWS_REGION} 후 다시 실행하세요."
fi
echo "   ✅ 클러스터 확인: ${TRIGGER_CLUSTER_NAME} (OIDC ${CLUSTER_OIDC_ISSUER})"

# IRSA 신뢰관계 검증 — 역할을 만들지 않고, 이 ServiceAccount 로 위임 가능한지만 확인한다.
#   신뢰 대상 OIDC 공급자가 위에서 확인한 '이' 클러스터의 발급자여야 한다.
TRUST_DOC="$(aws iam get-role --role-name "${TRIGGER_ROLE_ARN##*/}" \
    --query 'Role.AssumeRolePolicyDocument' --output json 2>/dev/null)" || \
    die "IAM 역할을 조회할 수 없습니다: ${TRIGGER_ROLE_ARN} (역할은 이 스크립트가 만들지 않습니다)"
TRIGGER_NAMESPACE="${TRIGGER_NAMESPACE}" TRIGGER_SERVICE_ACCOUNT="${TRIGGER_SERVICE_ACCOUNT}" \
CLUSTER_OIDC_ISSUER="${CLUSTER_OIDC_ISSUER}" \
python3 - "${TRUST_DOC}" <<'PYTRUST'
import json, os, sys

doc = json.loads(sys.argv[1])
subject = f"system:serviceaccount:{os.environ['TRIGGER_NAMESPACE']}:{os.environ['TRIGGER_SERVICE_ACCOUNT']}"
# 발급자 URL(https:// 제거)이 OIDC 공급자 ARN 의 꼬리와 일치해야 한다.
issuer_path = os.environ["CLUSTER_OIDC_ISSUER"].split("://", 1)[-1].rstrip("/")
statements = doc.get("Statement") or []
if isinstance(statements, dict):
    statements = [statements]


def values(node):
    if node is None:
        return []
    return node if isinstance(node, list) else [node]


def matches(pattern, value):
    if pattern == value:
        return True
    if pattern.endswith("*") and value.startswith(pattern[:-1]):
        return True
    return False


for st in statements:
    if st.get("Effect") != "Allow":
        continue
    if "sts:AssumeRoleWithWebIdentity" not in values(st.get("Action")):
        continue
    federated = values((st.get("Principal") or {}).get("Federated"))
    # 이 클러스터의 OIDC 공급자만 인정한다(다른 클러스터/계정의 공급자는 통과시키지 않는다).
    federated = [f for f in federated if f.endswith(f":oidc-provider/{issuer_path}")]
    if not federated:
        continue
    cond = st.get("Condition") or {}
    subs, auds = [], []
    for operator in ("StringEquals", "StringLike"):
        for key, val in (cond.get(operator) or {}).items():
            if key.endswith(":sub"):
                subs += values(val)
            if key.endswith(":aud"):
                auds += values(val)
    if not subs:
        print("ERROR: 신뢰관계에 sub 조건이 없습니다 — 같은 OIDC 공급자의 모든 ServiceAccount 가 위임 가능합니다.", file=sys.stderr)
        sys.exit(1)
    if auds and not any(a == "sts.amazonaws.com" for a in auds):
        continue
    if any(matches(p, subject) for p in subs):
        print(f"   ✅ IRSA 신뢰관계 확인: {federated[0]} ← {subject}")
        sys.exit(0)

print(f"ERROR: 역할 신뢰관계가 {subject} 를 허용하지 않습니다 "
      f"(sts:AssumeRoleWithWebIdentity + 이 클러스터의 OIDC 공급자(.../{issuer_path}) + sub 조건 필요).",
      file=sys.stderr)
sys.exit(1)
PYTRUST

# ── 레거시 Tier 1 경로 차단 확인 (새 Pod 를 띄우기 전에) ──────────
#   레거시 EventBridge → Lambda(invoke_harness) 경로가 살아 있으면 같은 사건을
#   두 경로가 동시에 분석·알림한다. 환경변수 하나만 보고 통과시키지 않는다:
#     - AI_TRIGGER_POLICY_REQUIRED 가 정확히 "true" 로 "명시" 되어 있어야 한다.
#       (미설정이면 코드 기본값이 true 여도 그 함수가 가드를 가진 새 코드인지 보증할 수 없다)
#     - 코드 산출물까지 확인했다는 증거가 필요하다. 다음 중 하나:
#         (a) 상위 deploy.sh 경로(TRIGGER_FROM_MAIN_DEPLOY=true) — 직전에 코드·가드를 함께 배포함
#         (b) 운영자가 현재 CodeSha256 을 확인했다는 명시적 승인
#             TRIGGER_LEGACY_MIGRATION_ACK=<CodeSha256>
#     - 레거시 T1 EventBridge 규칙은 DISABLED 여야 한다.
LEGACY_FN="${LEGACY_HARNESS_FUNCTION:-aiops-invoke-harness}"
FROM_MAIN_DEPLOY="${TRIGGER_FROM_MAIN_DEPLOY:-false}"
# 조회 실패(AccessDenied/네트워크/스로틀)를 "함수 없음" 으로 흡수하면 안 된다.
#   ResourceNotFoundException 만 '미배포' 로 인정하고, 그 외 오류는 중단한다(fail-closed).
LEGACY_ERR="$(mktemp)"
if LEGACY_CFG="$(aws lambda get-function-configuration --function-name "${LEGACY_FN}" \
        --region "${AWS_REGION}" --output json 2>"${LEGACY_ERR}")"; then
    LEGACY_FOUND=true
else
    if grep -q "ResourceNotFoundException\|Function not found" "${LEGACY_ERR}"; then
        LEGACY_FOUND=false
    else
        echo "--- aws lambda get-function-configuration stderr ---" >&2
        cat "${LEGACY_ERR}" >&2
        rm -f "${LEGACY_ERR}"
        die "레거시 Lambda(${LEGACY_FN}) 상태를 확인할 수 없습니다(권한/네트워크 오류).
  확인 불가 상태로는 중복 디스패치 여부를 보증할 수 없어 배포를 중단합니다.
  lambda:GetFunctionConfiguration 권한을 부여하거나, 함수명이 다르면 LEGACY_HARNESS_FUNCTION 으로 지정하세요."
    fi
fi
rm -f "${LEGACY_ERR}"

if [ "${LEGACY_FOUND}" = "false" ]; then
    echo "   ℹ️ 레거시 Lambda(${LEGACY_FN}) 미배포(ResourceNotFound) → 중복 디스패치 경로 없음"
else
    LEGACY_GATE="$(printf '%s' "${LEGACY_CFG}" | python3 -c \
        'import json,sys;print(((json.load(sys.stdin).get("Environment") or {}).get("Variables") or {}).get("AI_TRIGGER_POLICY_REQUIRED","ABSENT"))')"
    LEGACY_SHA="$(printf '%s' "${LEGACY_CFG}" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("CodeSha256",""))')"
    LEGACY_MODIFIED="$(printf '%s' "${LEGACY_CFG}" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("LastModified",""))')"

    if [ "${LEGACY_GATE}" = "false" ]; then
        die "레거시 Lambda(${LEGACY_FN}) 가 AI_TRIGGER_POLICY_REQUIRED=false 로 배포돼 있습니다.
  Tier 1 과 레거시 경로의 동시 활성화는 서버별 단일 분석 보장을 깨므로 허용하지 않습니다.
  상위 deploy.sh 로 AI_TRIGGER_POLICY_REQUIRED=true 를 적용한 뒤 다시 실행하세요.
  레거시 롤백 시에는 먼저 트리거 서비스를 중지하고 원격 분석 종료를 확인하세요."
    elif [ "${LEGACY_GATE}" != "true" ]; then
        die "레거시 Lambda(${LEGACY_FN}) 에 AI_TRIGGER_POLICY_REQUIRED 가 명시되지 않았습니다(값: ${LEGACY_GATE}).
  코드 기본값은 차단(true)이지만, 그 함수가 가드를 가진 코드인지 환경변수만으로는 확인할 수 없습니다.
  해결: 상위 deploy.sh 로 Lambda 코드와 AI_TRIGGER_POLICY_REQUIRED=true 를 함께 배포한 뒤 다시 실행하세요."
    fi

    if [ "${LEGACY_GATE}" = "true" ] && [ "${FROM_MAIN_DEPLOY}" != "true" ]; then
        if [ "${TRIGGER_LEGACY_MIGRATION_ACK:-}" != "${LEGACY_SHA}" ]; then
            die "레거시 Lambda 가드가 현재 배포 코드에 실제로 포함되는지 확인되지 않았습니다.
  함수:        ${LEGACY_FN}
  CodeSha256:  ${LEGACY_SHA}
  LastModified:${LEGACY_MODIFIED}
  이 산출물이 AI_TRIGGER_POLICY_REQUIRED 가드를 가진 코드임을 확인한 뒤 다음 중 하나로 진행하세요:
    1) 상위 deploy.sh 를 통한 배포 경로 사용(권장: 코드·가드·EventBridge 비활성을 함께 적용)
    2) 확인 승인 전달: export TRIGGER_LEGACY_MIGRATION_ACK='${LEGACY_SHA}'"
        fi
        echo "   ✅ 레거시 가드 승인 확인(CodeSha256=${LEGACY_SHA})"
    elif [ "${LEGACY_GATE}" = "true" ]; then
        echo "   ✅ 레거시 가드 true + 상위 deploy.sh 경로(TRIGGER_FROM_MAIN_DEPLOY=true)"
    fi
fi

# 레거시 T1 EventBridge 규칙이 ENABLED 면 알람·정기점검이 여전히 Lambda 를 호출한다.
# [B7a-H05] 기본 조회 목록을 공용(aiops-alarm-to-agent/aiops-alarm-to-harness/*-health-check) +
#   엔진별 레거시 규칙(eventbridge/*.json 의 Name — mysql/mssql/oracle/cache/ddb)의 합집합으로 확장한다.
#   엔진별 규칙이 배포되지 않은 환경에서는 describe-rule 가 ABSENT 로 떨어져 그냥 통과하므로 부작용이 없고,
#   운영자가 엔진별 그림자 규칙을 수동 적용한 경우에도 ENABLED 잔존(이중 디스패처)을 가드가 잡는다.
for _rule in ${LEGACY_T1_RULES:-aiops-alarm-to-agent aiops-alarm-to-harness aiops-scheduled-health-check aiops-periodic-health-check \
    aiops-mysql-alarm-to-harness aiops-mysql-scheduled-health-check aiops-mssql-alarm-to-harness aiops-mssql-scheduled-health-check \
    aiops-oracle-alarm-to-harness aiops-oracle-scheduled-health-check aiops-cache-alarm-to-harness aiops-cache-scheduled-health-check \
    aiops-ddb-alarm-to-harness aiops-ddb-scheduled-health-check}; do
    _rule_err="$(mktemp)"
    if _state="$(aws events describe-rule --name "${_rule}" --region "${AWS_REGION}" \
            --query 'State' --output text 2>"${_rule_err}")"; then
        :
    elif grep -q "ResourceNotFoundException\|does not exist" "${_rule_err}"; then
        _state="ABSENT"
    else
        echo "--- aws events describe-rule(${_rule}) stderr ---" >&2
        cat "${_rule_err}" >&2
        rm -f "${_rule_err}"
        die "레거시 EventBridge 규칙 ${_rule} 상태를 확인할 수 없습니다(권한/네트워크 오류).
  events:DescribeRule 권한을 부여하거나, 규칙명이 다르면 LEGACY_T1_RULES 로 지정하세요."
    fi
    rm -f "${_rule_err}"
    case "${_state}" in
        ENABLED)
            die "레거시 Tier 1 EventBridge 규칙 ${_rule} 이 ENABLED 입니다.
  상위 deploy.sh 가 이 규칙을 DISABLED 로 바꾼 뒤 트리거 서비스를 배포해야 중복 호출이 없습니다.
  병행 실행 우회 옵션은 지원하지 않습니다." ;;
        ABSENT) echo "   ℹ️ 레거시 규칙 ${_rule} 없음" ;;
        *) echo "   ✅ 레거시 규칙 ${_rule}: ${_state}" ;;
    esac
done

# ── 원격(AgentCore Runtime) DEFAULT 엔드포인트 report_only 확인 ─────
#   중요: 이 Pod 의 OPERATION_MODE=report_only 는 '로컬 표기'일 뿐이다.
#   실제 도구 실행은 AgentCore Runtime(Harness) 과 MCP 게이트웨이 쪽 환경에서 일어나고,
#   그쪽 환경변수는 이 배포가 바꾸지 못한다. 런타임 payload 의 mode/instruction 도
#   "요청"이지 강제 장치가 아니다. 따라서 원격 구성이 report_only 인지 별도로 확인한다.
#
#   SDK 계약(trigger/runtime.py 와 동일해야 함):
#     InvokeAgentRuntime(qualifier="DEFAULT") 는 DEFAULT 엔드포인트가 가리키는 liveVersion 을 실행한다.
#     GetAgentRuntime 을 agentRuntimeVersion 없이 호출하면 DEFAULT 가 실제 실행하는 버전이 아닌
#     다른 리버전의 구성이 나올 수 있다. 그러므로 순서를 고정한다:
#       (1) GetAgentRuntimeEndpoint(agentRuntimeId, endpointName="DEFAULT")
#           → status=READY, liveVersion 은 숫자 문자열, targetVersion 은 없거나 liveVersion 과 같아야 함
#       (2) GetAgentRuntime(agentRuntimeId, agentRuntimeVersion=liveVersion) → OPERATION_MODE 검사
#     잔여 리스크: 배포 진행 중 또는 진행 직후에 엔드포인트가 다른 버전으로 전환되는
#     경합(race)은 이 사전점검으로 해결되지 않는다 — Runtime 엔드포인트 변경은
#     별도 변경통제(change control) 사항이고, 런타임은 매 분석 전 같은 검사를 다시 한다.
HARNESS_RUNTIME_ID="${HARNESS_ID##*/}"
HARNESS_ENDPOINT_ARN="${HARNESS_ID}/runtime-endpoint/DEFAULT"

AGENTCORE_ERR="$(mktemp)"
if ! AGENTCORE_EP_JSON="$(aws bedrock-agentcore-control get-agent-runtime-endpoint \
        --agent-runtime-id "${HARNESS_RUNTIME_ID}" --endpoint-name DEFAULT \
        --region "${AWS_REGION}" --output json 2>"${AGENTCORE_ERR}")"; then
    echo "--- aws bedrock-agentcore-control get-agent-runtime-endpoint stderr ---" >&2
    sed 's/^/      /' "${AGENTCORE_ERR}" >&2 || true
    rm -f "${AGENTCORE_ERR}"
    die "AgentCore Runtime(${HARNESS_RUNTIME_ID}) 의 DEFAULT 엔드포인트를 조회하지 못했습니다.
  호출(InvokeAgentRuntime qualifier=DEFAULT)이 어떤 리버전을 실행하는지 확인할 수 없으면
  원격 report_only 를 증빙할 수 없으므로 배포를 중단합니다.
  필요: bedrock-agentcore:GetAgentRuntimeEndpoint 권한, 최신 AWS CLI, HARNESS_ID 정확성."
fi
AGENTCORE_LIVE_VERSION="$(printf '%s' "${AGENTCORE_EP_JSON}" | python3 -c \
    'import json,sys
d = json.load(sys.stdin)
status = d.get("status")
live = d.get("liveVersion")
target = d.get("targetVersion", live)
if status != "READY":
    sys.exit("NOT_READY:%s" % status)
if not isinstance(live, str) or not live.isdigit():
    sys.exit("BAD_LIVE_VERSION:%r" % (live,))
if target != live:
    sys.exit("VERSION_SHIFT:live=%s target=%s" % (live, target))
print(live)' 2>"${AGENTCORE_ERR}")" || {
    echo "--- DEFAULT 엔드포인트 상태 부적합 ---" >&2
    sed 's/^/      /' "${AGENTCORE_ERR}" >&2 || true
    rm -f "${AGENTCORE_ERR}"
    die "AgentCore Runtime DEFAULT 엔드포인트가 안정(READY) 상태가 아니거나 버전 전환 중입니다.
  status=READY 이고 targetVersion 이 liveVersion 과 같아진 다음 다시 실행하십시오."
}
echo "   ✅ AgentCore DEFAULT 엔드포인트 READY (liveVersion=${AGENTCORE_LIVE_VERSION})"

if ! AGENTCORE_JSON="$(aws bedrock-agentcore-control get-agent-runtime \
        --agent-runtime-id "${HARNESS_RUNTIME_ID}" --agent-runtime-version "${AGENTCORE_LIVE_VERSION}" \
        --region "${AWS_REGION}" --output json 2>"${AGENTCORE_ERR}")"; then
    echo "--- aws bedrock-agentcore-control get-agent-runtime stderr ---" >&2
    sed 's/^/      /' "${AGENTCORE_ERR}" >&2 || true
    rm -f "${AGENTCORE_ERR}"
    die "AgentCore Runtime(${HARNESS_RUNTIME_ID}, version=${AGENTCORE_LIVE_VERSION}) 구성을 조회하지 못했습니다.
  원격 실행 모드를 확인할 수 없으므로 배포를 중단합니다
  (필요: bedrock-agentcore:GetAgentRuntime 권한, 최신 AWS CLI)."
fi
rm -f "${AGENTCORE_ERR}"
REMOTE_MODE="$(printf '%s' "${AGENTCORE_JSON}" | python3 -c \
    'import json,sys
d = json.load(sys.stdin)
env = d.get("environmentVariables")
if not isinstance(env, dict):
    env = {}
print(env.get("OPERATION_MODE", "ABSENT"))')"
if [ "${REMOTE_MODE}" != "report_only" ]; then
    die "AgentCore Runtime(${HARNESS_RUNTIME_ID}, version=${AGENTCORE_LIVE_VERSION}) 의 OPERATION_MODE 가 '${REMOTE_MODE}' 입니다.
  트리거 서비스는 보고 전용(report_only) 전제로만 배포합니다. 비지정(ABSENT) 도
  원격 기본값에 의존하는 것이어서 차단합니다(trigger/runtime.py 의 매 분석 전 검사와 동일 기준).
  Runtime 환경변수에 OPERATION_MODE=report_only 를 명시한 리버전을 DEFAULT 로 올린 뒤 다시 실행하십시오."
fi
echo "   ✅ AgentCore Runtime OPERATION_MODE=report_only (version=${AGENTCORE_LIVE_VERSION})"
# The payload alone cannot select the remote model. Reject a declared mismatch.
REMOTE_PRIMARY_MODEL="$(printf '%s' "${AGENTCORE_JSON}" | python3 -c 'import json,sys
v=json.load(sys.stdin).get("environmentVariables") or {}
print(v.get("PRIMARY_MODEL_ID", ""))')"
if [ -n "${REMOTE_PRIMARY_MODEL}" ] && [ "${REMOTE_PRIMARY_MODEL}" != "${PRIMARY_MODEL_ID}" ]; then
    die "Remote PRIMARY_MODEL_ID differs from selected PRIMARY_MODEL_ID; deployment blocked."
elif [ -z "${REMOTE_PRIMARY_MODEL}" ]; then
    echo "WARNING: remote primary model binding is unverifiable (PRIMARY_MODEL_ID absent); payload is not proof." >&2
fi

#   MCP 게이트웨이/도구 측 환경은 어떤 API 로도 여기서 확인할 수 없다.
#   따라서 운영자의 명시적 승인(실제 HARNESS_ID 와 동일 문자열)을 요구한다.
if [ "${TRIGGER_REMOTE_READONLY_ACK:-}" != "${HARNESS_ID}" ]; then
    die "원격 실행 환경(AgentCore Runtime + MCP 게이트웨이 도구)이 보고 전용임을 확인했다는 승인이 필요합니다.
  이 Pod 의 OPERATION_MODE=report_only 는 원격 도구 환경에 전파되지 않고,
  payload 의 mode/instruction 은 강제 장치가 아닙니다(프롬프트 수준 요청).
  확인할 것: (1) AgentCore Runtime 환경변수 OPERATION_MODE=report_only
            (2) MCP 게이트웨이/도구 측 쓰기 액션 비활성 또는 승인 필수 설정
            (3) 트리거 IRSA 역할에 DB 변경·Secrets 권한이 없음(trigger/iam-policy.json 기준)
  확인 후: export TRIGGER_REMOTE_READONLY_ACK='${HARNESS_ID}'"
fi
echo "   ✅ 원격 report_only 승인 확인(TRIGGER_REMOTE_READONLY_ACK)"

# 최소권한 정책이 실제로 붙어 있는지 핵심 액션만 시뮬레이션(변경 없음).
if [ "${TRIGGER_SKIP_IAM_SIMULATION:-false}" != "true" ]; then
    _sim() {
        local action="$1" resource="$2"
        aws iam simulate-principal-policy --policy-source-arn "${TRIGGER_ROLE_ARN}" \
            --action-names "${action}" --resource-arns "${resource}" \
            --query 'EvaluationResults[0].EvalDecision' --output text 2>/dev/null || echo "simulationFailed"
    }
    #   GetAgentRuntimeEndpoint/GetAgentRuntime 도 필수다: 런타임은 매 분석 전에
    #   DEFAULT 엔드포인트의 liveVersion 과 그 리버전의 OPERATION_MODE 를 다시 확인한다.
    for _check in "aps:QueryMetrics|${AMP_WORKSPACE_ARN}" \
                  "bedrock-agentcore:InvokeAgentRuntime|${HARNESS_ID}" \
                  "bedrock-agentcore:GetAgentRuntime|${HARNESS_ID}" \
                  "bedrock-agentcore:GetAgentRuntimeEndpoint|${HARNESS_ENDPOINT_ARN}" \
                  "sns:Publish|${REPORT_TOPIC_ARN}"; do
        _act="${_check%%|*}"; _res="${_check#*|}"
        _dec="$(_sim "${_act}" "${_res}")"
        [ "${_dec}" = "allowed" ] || die "역할 ${TRIGGER_ROLE_ARN} 에 ${_act} (${_res}) 권한이 없습니다(판정: ${_dec}).
  ai-agent/trigger/iam-policy.json 을 렌더링해 연결한 뒤 다시 실행하세요
  (시뮬레이션 자체가 불가한 환경이면 TRIGGER_SKIP_IAM_SIMULATION=true)."
    done
    echo "   ✅ 최소권한 확인: aps:QueryMetrics / bedrock-agentcore:InvokeAgentRuntime,GetAgentRuntime,GetAgentRuntimeEndpoint / sns:Publish"
else
    echo "   ⚠️ IAM 시뮬레이션 생략(TRIGGER_SKIP_IAM_SIMULATION=true)"
fi

# ─── 5. 매니페스트·IAM 정책 렌더링 (Python YAML/JSON) ─────────────

echo ""
echo "🧾 [3/6] 매니페스트·정책 렌더링..."

RENDERED_MANIFEST="${SCRIPT_DIR}/.generated-trigger-deployment.yaml"
RENDERED_POLICY="${SCRIPT_DIR}/.generated-trigger-iam-policy.json"

# 값은 환경변수로만 전달한다. 템플릿 치환은 YAML/JSON 을 파싱한 뒤
# "문자열 값 전체가 RENDER_ 토큰과 일치"할 때만 수행하므로 셸·YAML 주입이 불가능하다.
export AIOPS_AGENT_DIR TRIGGER_CONFIG_DIR RENDERED_MANIFEST RENDERED_POLICY ACCOUNT_ID
export DB_LOG_CONFIG_FILE DB_LOG_ENABLED
export TRIGGER_NAMESPACE TRIGGER_SERVICE_ACCOUNT TRIGGER_STORAGE_CLASS TRIGGER_STATE_STORAGE
export TRIGGER_IMAGE TRIGGER_ROLE_ARN AWS_REGION AMP_ENDPOINT AMP_WORKSPACE_ARN HARNESS_ID REPORT_TOPIC_ARN
export PRIMARY_MODEL_ID DEBATE_MODEL_ID CROSS_REVIEW_MODEL_ID CROSS_REVIEW_ENABLED
export CROSS_REVIEW_MAX_ROUNDS CROSS_REVIEW_GRADES CROSS_REVIEW_MAX_TOKENS REPORT_TAG_KEYS DB_CONFIG_BUCKET

python3 - <<'PYRENDER'
"""RENDER_* 토큰 구조적 치환. 남은 토큰·누락 환경변수는 실패로 처리한다."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import yaml

agent = Path(os.environ["AIOPS_AGENT_DIR"])
config_dir = Path(os.environ["TRIGGER_CONFIG_DIR"])
namespace = os.environ["TRIGGER_NAMESPACE"]
config_names = ("ai-trigger-rules.yaml", "ai-analysis-exclusions.yaml", "ai-deep-dive.yaml",
                "ai-db-logs.yaml")
# ai-db-logs.yaml 은 셸이 해석한 실제 경로를 쓴다(DB_LOG_CONFIG → 설정 디렉터리 → 커밋된 기본값).
db_log_config_path = Path(os.environ["DB_LOG_CONFIG_FILE"])
config_paths = {name: (db_log_config_path if name == "ai-db-logs.yaml" else config_dir / name)
                for name in config_names}
config_data = {name: config_paths[name].read_text(encoding="utf-8") for name in config_names}
for name, text in config_data.items():
    yaml.safe_load(text)  # 렌더 시점 재확인: ConfigMap 에 깨진 YAML 을 싣지 않는다
config_hash = hashlib.sha256("".join(f"{n}\0{config_data[n]}\0" for n in config_names).encode()).hexdigest()[:16]

DROP = object()
# 필수 토큰: 값이 비면 실패
tokens = {
    "RENDER_NAMESPACE": namespace,
    "RENDER_SERVICE_ACCOUNT": os.environ["TRIGGER_SERVICE_ACCOUNT"],
    "RENDER_TRIGGER_ROLE_ARN": os.environ["TRIGGER_ROLE_ARN"],
    "RENDER_TRIGGER_IMAGE": os.environ["TRIGGER_IMAGE"],
    "RENDER_STORAGE_CLASS": os.environ["TRIGGER_STORAGE_CLASS"],
    "RENDER_STATE_STORAGE": os.environ["TRIGGER_STATE_STORAGE"],
    "RENDER_CONFIG_HASH": config_hash,
    "RENDER_AWS_REGION": os.environ["AWS_REGION"],
    "RENDER_AMP_ENDPOINT": os.environ["AMP_ENDPOINT"],
    "RENDER_HARNESS_ID": os.environ["HARNESS_ID"],
    "RENDER_REPORT_TOPIC_ARN": os.environ["REPORT_TOPIC_ARN"],
    "RENDER_PRIMARY_MODEL_ID": os.environ["PRIMARY_MODEL_ID"],
    "RENDER_DEBATE_MODEL_ID": os.environ["DEBATE_MODEL_ID"],
    "RENDER_CROSS_REVIEW_MODEL_ID": os.environ["CROSS_REVIEW_MODEL_ID"],
    "RENDER_CROSS_REVIEW_ENABLED": os.environ["CROSS_REVIEW_ENABLED"],
    "RENDER_CROSS_REVIEW_MAX_ROUNDS": os.environ["CROSS_REVIEW_MAX_ROUNDS"],
    "RENDER_CROSS_REVIEW_GRADES": os.environ["CROSS_REVIEW_GRADES"],
    "RENDER_CROSS_REVIEW_MAX_TOKENS": os.environ["CROSS_REVIEW_MAX_TOKENS"],
    # [AI-FC-04 후속] 역할 미확인 대상 분석 허용(기본 true). 'false' 만 차단으로 해석.
    "RENDER_ALLOW_UNVERIFIED_ROLE_ANALYSIS":
        ("false" if os.environ.get("ALLOW_UNVERIFIED_ROLE_ANALYSIS", "true").strip().lower() == "false" else "true"),
}
# 선택 토큰: 값이 없으면 해당 env 항목(또는 정책 문장)을 삭제한다. 빈 문자열을 주입하지 않는다.
optional = {
    "RENDER_REPORT_TAG_KEYS": os.environ.get("REPORT_TAG_KEYS", "").strip(),
    "RENDER_DB_CONFIG_BUCKET": os.environ.get("DB_CONFIG_BUCKET", "").strip(),
}
for key, value in tokens.items():
    if not str(value).strip():
        sys.exit(f"ERROR: 렌더링 값이 비어 있습니다: {key}")


def substitute(value):
    if isinstance(value, str) and value.startswith("RENDER_"):
        if value in tokens:
            return str(tokens[value])
        if value in optional:
            return optional[value] or DROP
        sys.exit(f"ERROR: 알 수 없는 렌더링 토큰: {value}")
    return value


def walk(node):
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            rendered = walk(value)
            if rendered is DROP:
                return DROP  # env 항목 등 값이 없는 블록은 통째로 제거
            out[key] = rendered
        return out
    if isinstance(node, list):
        return [item for item in (walk(i) for i in node) if item is not DROP]
    return substitute(node)


def scannable(docs):
    """ConfigMap 의 원문(주석 포함)은 검사 대상에서 제외하고 '파싱된 값'으로 대체한다.
    설정 파일 주석에는 예시 계정ID(123456789012)가 들어 있고 이는 정상이다.
    실제 적용되는 값(targets/selector/query 등)만 검사해야 오탐 없이 미기입을 잡는다."""
    out = []
    for doc in docs:
        if doc.get("kind") == "ConfigMap":
            doc = dict(doc, data={name: yaml.safe_load(text) for name, text in doc["data"].items()})
        out.append(doc)
    return out


def assert_rendered(obj, label):
    text = json.dumps(obj, ensure_ascii=False, default=str)
    left = re.findall(r"RENDER_[A-Z_]+", text)
    if left:
        sys.exit(f"ERROR: {label} 에 치환되지 않은 토큰이 남았습니다: {sorted(set(left))}")
    for bad in ("CHANGE_ME", "123456789012", "${"):
        if bad in text:
            sys.exit(f"ERROR: {label} 에 예시/미기입 값이 남았습니다: {bad}")


configmap = {
    "apiVersion": "v1",
    "kind": "ConfigMap",
    "metadata": {
        "name": "ai-trigger-config",
        "namespace": namespace,
        "labels": {"app": "ai-trigger", "app.kubernetes.io/part-of": "db-monitoring"},
        "annotations": {
            "dbops.aws/config-hash": config_hash,
            "dbops.aws/source": ", ".join(config_paths[name].as_posix() for name in config_names),
        },
    },
    "data": config_data,
}

docs = [configmap]
for doc in yaml.safe_load_all((agent / "trigger" / "deployment.yaml").read_text(encoding="utf-8")):
    if doc is None:
        continue
    rendered = walk(doc)
    if rendered is DROP:
        sys.exit("ERROR: 매니페스트 문서 전체가 제거되었습니다 — 템플릿을 확인하세요.")
    docs.append(rendered)

# 필수 환경변수가 선택값 삭제 로직에 휩쓸리지 않았는지 확인
required_env = {"AWS_REGION", "AMP_ENDPOINT", "HARNESS_ID", "REPORT_TOPIC_ARN", "TRIGGER_STATE_DIR",
                "OPERATION_MODE", "PRIMARY_MODEL_ID", "CROSS_REVIEW_ENABLED", "DB_LOG_CONFIG"}
for doc in docs:
    if doc.get("kind") != "Deployment":
        continue
    container = doc["spec"]["template"]["spec"]["containers"][0]
    present = {item["name"] for item in container.get("env", [])}
    missing = required_env - present
    if missing:
        sys.exit(f"ERROR: 필수 환경변수가 누락되었습니다: {sorted(missing)}")
    # DB_LOG_CONFIG 가 /config 아래를 가리키면 그 파일이 ConfigMap 에 실제로 실려 있어야 한다.
    # 그렇지 않으면 패키지가 내부 기본값으로 내려가 운영자가 올린 한도·범위가 조용히 무시된다.
    db_log_value = next(i["value"] for i in container["env"] if i["name"] == "DB_LOG_CONFIG")
    if db_log_value.startswith("/config/") and Path(db_log_value).name not in config_data:
        sys.exit(f"ERROR: DB_LOG_CONFIG({db_log_value}) 가 ConfigMap 에 없는 파일을 가리킵니다.")
    if doc["spec"]["replicas"] != 1 or doc["spec"]["strategy"]["type"] != "Recreate":
        sys.exit("ERROR: 상태 저장 단일 인스턴스 제약(replicas=1, Recreate)이 깨졌습니다.")
    # TRIGGER_STATE_DIR 은 반드시 영속 볼륨(PVC) 마운트 지점이어야 한다.
    # emptyDir/미마운트 경로면 SQLite 저널과 쿨다운이 Pod 교체 때 사라져 중복 분석·알림이 발생한다.
    state_dir = next(i["value"] for i in container["env"] if i["name"] == "TRIGGER_STATE_DIR")
    mount = next((m for m in container.get("volumeMounts", []) if m["mountPath"] == state_dir), None)
    if mount is None:
        sys.exit(f"ERROR: TRIGGER_STATE_DIR({state_dir}) 에 마운트된 볼륨이 없습니다.")
    if mount.get("readOnly"):
        sys.exit(f"ERROR: 상태 디렉터리({state_dir}) 가 읽기 전용으로 마운트되었습니다.")
    volume = next((v for v in doc["spec"]["template"]["spec"]["volumes"] if v["name"] == mount["name"]), None)
    claim = (volume or {}).get("persistentVolumeClaim", {}).get("claimName")
    if not claim:
        sys.exit(f"ERROR: 상태 볼륨({mount['name']}) 이 PersistentVolumeClaim 이 아닙니다.")
    if not any(d.get("kind") == "PersistentVolumeClaim" and d["metadata"]["name"] == claim for d in docs):
        sys.exit(f"ERROR: PVC {claim} 정의가 매니페스트에 없습니다.")

assert_rendered(scannable(docs), "매니페스트")
Path(os.environ["RENDERED_MANIFEST"]).write_text(
    yaml.safe_dump_all(docs, sort_keys=False, allow_unicode=True, default_flow_style=False),
    encoding="utf-8")

# ── IAM 최소권한 정책: 참고용으로 렌더링만 한다(스크립트는 IAM 을 변경하지 않는다) ──
account, region = os.environ["ACCOUNT_ID"], os.environ["AWS_REGION"]
bucket = optional["RENDER_DB_CONFIG_BUCKET"]


def model_resources():
    arns = []
    for model in (os.environ["DEBATE_MODEL_ID"], os.environ["CROSS_REVIEW_MODEL_ID"]):
        if model.startswith("arn:"):
            arns.append(model)
            continue
        base = model.split(".", 1)[1] if re.match(r"^(global|us|eu|apac|jp|au|ca)\.", model) else model
        arns.append(f"arn:aws:bedrock:{region}::foundation-model/{base}")
        if base != model:
            arns.append(f"arn:aws:bedrock:{region}:{account}:inference-profile/{model}")
    return sorted(set(arns))


def db_log_group_resources():
    """CloudWatch Logs 자원 목록은 db_logs 패키지가 '설정에서 유도'한 값만 쓴다.
    배포 스크립트가 로그 그룹 이름 규칙을 추측해 만들지 않는다(특히 ElastiCache 로그 전송
    대상 그룹명은 임의다 → 설정에 명시된 것만 권한이 생긴다).
    enabled:false 면 빈 목록이고, 그때는 Logs 문장 자체를 제거한다."""
    sys.path.insert(0, str(agent))
    from db_logs.config import load_config, log_group_resources  # noqa: E402
    cfg = load_config(str(db_log_config_path))
    resources = log_group_resources(cfg, account, region)
    if not resources and os.environ.get("DB_LOG_ENABLED") != "false":
        sys.exit("ERROR: db_logs 설정이 enabled 인데 Logs 자원 목록이 비었습니다 — 설정을 확인하세요.")
    # 파티션(aws / aws-cn / aws-us-gov)은 패키지가 리전에서 유도한다. 계정·리전 일치와
    # 전역 와일드카드 금지만 배포 측에서 재확인한다(권한 범위가 설정 밖으로 넓어지지 않게).
    expected = re.compile(r"^arn:aws(?:-cn|-us-gov)?:logs:%s:%s:log-group:"
                          % (re.escape(region), re.escape(account)))
    for arn in resources:
        if not expected.match(arn):
            sys.exit(f"ERROR: 예상 밖의 Logs 자원 ARN(계정/리전 불일치): {arn}")
        if arn.rstrip(":*").endswith(":log-group:") or ":log-group:*" in arn:
            sys.exit(f"ERROR: 전역 로그 그룹 권한은 허용하지 않습니다: {arn}")
    return resources


db_log_resources = db_log_group_resources()

policy_tokens = {
    "RENDER_AMP_WORKSPACE_ARN": os.environ["AMP_WORKSPACE_ARN"],
    "RENDER_DB_LOG_GROUP_RESOURCES": db_log_resources,
    "RENDER_HARNESS_ARN": os.environ["HARNESS_ID"],
    "RENDER_HARNESS_ARN_CHILDREN": os.environ["HARNESS_ID"].rstrip("/") + "/*",
    "RENDER_REPORT_TOPIC_ARN": os.environ["REPORT_TOPIC_ARN"],
    "RENDER_CROSS_REVIEW_MODEL_RESOURCES": model_resources(),
    "RENDER_CONFIG_BUCKET_ARN": f"arn:aws:s3:::{bucket}" if bucket else DROP,
    "RENDER_CONFIG_BUCKET_OBJECTS_ARN": f"arn:aws:s3:::{bucket}/*" if bucket else DROP,
}


def policy_walk(node):
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key.startswith("_"):
                continue  # 주석용 키는 IAM 에 전달하지 않는다
            rendered = policy_walk(value)
            if rendered is DROP:
                return DROP
            out[key] = rendered
        return out
    if isinstance(node, list):
        flat = []
        for item in node:
            rendered = policy_walk(item)
            if rendered is DROP:
                continue
            flat.extend(rendered) if isinstance(rendered, list) else flat.append(rendered)
        return flat
    if isinstance(node, str) and node.startswith("RENDER_"):
        if node not in policy_tokens:
            sys.exit(f"ERROR: 알 수 없는 정책 토큰: {node}")
        return policy_tokens[node]
    return node


policy = json.loads((agent / "trigger" / "iam-policy.json").read_text(encoding="utf-8"))
statements = []
for statement in policy["Statement"]:
    optional_env = statement.get("_optional_env")
    if optional_env and not os.environ.get(optional_env, "").strip():
        continue
    if statement.get("Sid") == "CrossReviewBedrockInvoke" and os.environ["CROSS_REVIEW_ENABLED"] != "true":
        continue  # 교차판별 비활성 시 Bedrock 호출 권한을 주지 않는다
    if statement.get("Sid") == "DBLogsRead" and not db_log_resources:
        # db_logs enabled:false → Logs 읽기 권한 자체를 만들지 않는다(다시 켜면 재렌더링 필요).
        continue
    rendered = policy_walk(statement)
    if rendered is DROP:
        continue
    statements.append(rendered)
rendered_policy = {"Version": policy["Version"], "Statement": statements}
assert_rendered(rendered_policy, "IAM 정책")
Path(os.environ["RENDERED_POLICY"]).write_text(
    json.dumps(rendered_policy, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

print(f"   ✅ 렌더링 완료 (config-hash={config_hash}, 정책 문장 {len(statements)}개)")
PYRENDER

CONFIG_HASH="$(grep -m1 'dbops.aws/config-hash:' "${RENDERED_MANIFEST}" | sed "s/.*config-hash: *//; s/[\"']//g")"
[ -n "${CONFIG_HASH}" ] || die "렌더링된 매니페스트에서 config-hash 를 찾을 수 없습니다: ${RENDERED_MANIFEST}"

echo "   매니페스트: ${RENDERED_MANIFEST}"
echo "   참고 정책:   ${RENDERED_POLICY} (연결은 운영자가 수행 — 이 스크립트는 IAM 을 변경하지 않음)"

# ─── 6. 클러스터 적용 ─────────────────────────────────────────────

echo ""
echo "🔎 [4/6] 네임스페이스·StorageClass 확인..."
kubectl get namespace "${TRIGGER_NAMESPACE}" >/dev/null 2>&1 || \
    die "네임스페이스 ${TRIGGER_NAMESPACE} 가 없습니다 (모니터링 스택 배포 후 실행하세요)."
kubectl get storageclass "${TRIGGER_STORAGE_CLASS}" >/dev/null 2>&1 || \
    die "StorageClass ${TRIGGER_STORAGE_CLASS} 가 없습니다 (EBS CSI 드라이버/StorageClass 확인)."
# 기존 PVC 가 있으면 유지한다(상태 보존). 크기 축소 요청은 즉시 중단.
if kubectl get pvc ai-trigger-state -n "${TRIGGER_NAMESPACE}" >/dev/null 2>&1; then
    echo "   ℹ️ 기존 상태 PVC 재사용: ai-trigger-state (삭제·재생성하지 않음)"
fi

echo ""
echo "🧪 [5/6] 서버 측 드라이런..."
kubectl apply -f "${RENDERED_MANIFEST}" --dry-run=server >/dev/null || die "서버 측 드라이런 실패 — 적용하지 않았습니다."
echo "   ✅ 드라이런 통과"

if [ "${TRIGGER_DRY_RUN:-false}" = "true" ]; then
    echo ""
    echo "ℹ️ TRIGGER_DRY_RUN=true → 적용하지 않고 종료합니다. (${RENDERED_MANIFEST} 검토 후 재실행)"
    exit 0
fi

echo ""
echo "🚀 [6/6] 적용..."

# 배포 흔적(marker)은 kubectl apply '전에' 기록한다.
#   apply 는 원자적이지 않다(ConfigMap/SA/PVC 가 먼저 만들어지고 Deployment 가 실패할 수 있다).
#   부분 적용 상태에서 marker 가 없으면 cleanup 스크립트가 보호 대상(특히 상태 PVC)을 모른다.
#   내용은 사람이 읽고 추적할 수 있는 최소 정보만 남긴다(비밀값 없음).
TRIGGER_MARKER="${SCRIPT_DIR}/.trigger-deployed"
{
    echo "apply_started_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "cluster=${TRIGGER_CLUSTER_NAME}"
    echo "region=${AWS_REGION}"
    echo "namespace=${TRIGGER_NAMESPACE}"
    echo "deployment=ai-trigger"
    echo "service_account=${TRIGGER_SERVICE_ACCOUNT}"
    echo "state_pvc=ai-trigger-state"
    echo "configmap=ai-trigger-config"
    echo "image=${TRIGGER_IMAGE}"
    echo "config_hash=${CONFIG_HASH}"
    echo "harness_live_version=${AGENTCORE_LIVE_VERSION}"
    echo "rollout=unknown"
} > "${TRIGGER_MARKER}"
echo "   배포 흔적 기록: ${TRIGGER_MARKER} (cleanup 보호용 — 수동 삭제 금지)"

kubectl apply -f "${RENDERED_MANIFEST}" || \
    die "kubectl apply 실패 — 일부 리소스만 생성되었을 수 있습니다.
  ${TRIGGER_MARKER} 가 보호 대상을 기록해 두었으니 kubectl get all,pvc,cm -n ${TRIGGER_NAMESPACE} 로 상태를 확인하세요."

# 기존 Pod 가 종료 유예(950s)를 모두 쓰는 경우까지 기다린다(Recreate 전략).
ROLLOUT_RC=0
kubectl rollout status deployment/ai-trigger -n "${TRIGGER_NAMESPACE}" --timeout=1020s || ROLLOUT_RC=$?

# 롤아웃 결과를 marker 에 반영한 뒤, 실패면 반드시 0 이 아닌 코드로 끝낸다.
#   (상위 deploy.sh 가 성공으로 오인하면 레거시 T1 이 DISABLED 인 상태로 공백이 생긴다)
sed -i "s/^rollout=unknown$/rollout=$([ "${ROLLOUT_RC}" -eq 0 ] && echo ok || echo failed)/" "${TRIGGER_MARKER}"
echo "rollout_checked_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "${TRIGGER_MARKER}"

if [ "${ROLLOUT_RC}" -ne 0 ]; then
    echo "" >&2
    echo "   진단: kubectl -n ${TRIGGER_NAMESPACE} describe deployment/ai-trigger" >&2
    echo "         kubectl -n ${TRIGGER_NAMESPACE} logs deployment/ai-trigger --tail=200" >&2
    echo "         kubectl -n ${TRIGGER_NAMESPACE} get pvc ai-trigger-state  (바인딩 대기 여부)" >&2
    die "롤아웃이 완료되지 않았습니다(rollout status 종료코드 ${ROLLOUT_RC}).
  매니페스트는 적용되었고 marker(${TRIGGER_MARKER})에 rollout=failed 로 기록했습니다.
  Tier 1 트리거가 동작하지 않는 상태이므로 배포를 실패로 처리합니다
  (레거시 T1 규칙이 DISABLED 라면 이 시점에 탐지 공백이 있습니다 — 문제 해결 후 재실행하거나
   docs/ai-trigger-policy_ko.md 의 명시적 롤백 절차를 따르십시오)."
fi
echo "   ✅ 롤아웃 완료 (rollout=ok)"

echo ""
echo "═══════════════════════════════════════════════════════════"
echo " ✅ Tier 1 트리거 서비스 배포 완료 (report_only)"
echo ""
echo " 운영 메모:"
echo "   - replicas=1 + Recreate + RWO PVC + flock: 수평 확장/HPA 를 붙이지 마십시오(중복 디스패치)"
echo "   - 상태 PVC(ai-trigger-state)는 삭제하지 마십시오(분석 이력·쿨다운·중복 알림 억제 상태)"
echo "   - 규칙/대상(ai-trigger-rules.yaml) 변경: 이 스크립트 재실행 = 통제된 재시작(필수)"
echo "   - 제외시간/딥다이브(ai-analysis-exclusions, ai-deep-dive): 재시작 없이 다음 tick 에 반영"
echo "     (ConfigMap 만 갱신하면 Pod 유지, 이 스크립트로 배포하면 해시 변경으로 Pod 교체)"
echo "   - 블록된 서버 해제(trigger.admin)는 실행 중 Pod 에 kubectl exec 로 할 수 없습니다."
echo "     admin 도 /state/process.lock 을 flock 으로 단독 점유해야 하므로, 서비스가 떠 있으면 실패합니다."
echo "     절차: (1) kubectl scale deployment/ai-trigger -n ${TRIGGER_NAMESPACE} --replicas=0  (Pod 종료 확인)"
echo "           (2) 같은 PVC(ai-trigger-state)를 마운트한 일회성 유지보수 Pod 를 같은 이미지로 띄워"
echo "               python3 -m trigger.admin --state /state --server <server_id> [--job-id <job> --ack-runtime-stopped]"
echo "           (3) 작업 후 --replicas=1 로 복귀 (RWO 볼륨이므로 두 Pod 를 동시에 띄우지 말 것)"
echo "   - 로그:   kubectl logs -n ${TRIGGER_NAMESPACE} deployment/ai-trigger -f"
echo "   - 리포트: ${REPORT_TOPIC_ARN} 구독 확인"
echo "═══════════════════════════════════════════════════════════"
