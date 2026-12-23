#!/bin/bash
# ─────────────────────────────────────────────────────────────────────
# AI DBOps — DAILY 스냅샷/비교 서비스(EKS) 배포 스크립트
# ─────────────────────────────────────────────────────────────────────
# 사용법 (상위 deploy.sh 는 ENABLE_AI_DAILY=true 일 때만 이 스크립트를 호출한다):
#   ENABLE_AI_DAILY=true \
#   AWS_REGION=ap-northeast-2 \
#   DAILY_CLUSTER_NAME=<EKS 클러스터 이름> \
#   DAILY_IMAGE=<account>.dkr.ecr.<region>.amazonaws.com/aiops-daily@sha256:<digest> \
#   DAILY_ROLE_ARN=arn:aws:iam::<account>:role/aiops-daily-irsa \
#   ./deploy-daily.sh
#
# 스냅샷 위치(버킷/프리픽스/KMS 키)와 통지 토픽은 환경변수가 아니라
# config/ai-daily.yaml 의 선언이 유일한 출처다. 이 스크립트는
# `python3 -m daily.service --validate` 가 보고한 값을 그대로 Pod 에 주입한다.
# 같은 이름의 환경변수를 설정했다면 설정값과 일치해야 하며, 다르면 중단한다
# (daily.service 런타임도 같은 불일치를 드리프트로 보고 종료한다 — 이중 차단).
#
# 선택 입력:
#   DAILY_CONFIG_DIR=<dir>            # 기본 ai-agent/config (커밋된 기본값은 enabled:false)
#   DAILY_NAMESPACE / DAILY_SERVICE_ACCOUNT / DAILY_STORAGE_CLASS / DAILY_STATE_STORAGE
#   DAILY_DB_SECRET_PREFIX=<name-prefix>   # 설정 시에만 Secrets 조회 권한 문장이 렌더링된다
#   DAILY_DYNAMODB_METADATA=true           # (설정이 engines 를 보고하지 않는 경우의 수동 지정)
#   DAILY_VALKEY_SOURCE=elasticache        # (동일) 관리형 Valkey → elasticache:Describe* 권한 필요
#   DAILY_SQLSERVER_ODBC_ACK=<DAILY_IMAGE> # SQL Server 대상이 있을 때 ODBC 드라이버 포함 승인
#   DAILY_DRY_RUN=true                     # 서버 측 드라이런까지만 수행(적용 안 함)
#   DAILY_OFFLINE_VALIDATE=true            # ★ 클라우드 없이 설정 검증(+가능하면 렌더링)만
#   DAILY_SKIP_IAM_SIMULATION=true         # 시뮬레이션 자체가 불가한 환경의 탈출구
#
# ★ OFF 검증 경로 (AWS·kubectl·클러스터 불필요, 기본 설정 그대로 통과):
#     ENABLE_AI_DAILY=true DAILY_OFFLINE_VALIDATE=true ./deploy-daily.sh
#   커밋된 기본 설정(enabled:false, targets 0)에서도 종료코드 0 으로 끝나며
#   "배포 불가(OFF)" 로 보고한다. 배포는 하지 않는다. CI 와 오프라인 점검용 입구다.
#
# 이 스크립트가 하지 않는 일 (의도적):
#   - 이미지 빌드·푸시를 하지 않는다. 이미 푸시된 불변 참조(@sha256:)만 받는다
#   - IAM 역할·정책을 만들거나 연결하지 않는다(읽기 검증만)
#   - S3 버킷·KMS 키·SNS 토픽·네임스페이스·StorageClass 를 만들지 않는다(기존 리소스 전제)
#   - DB 를 변경하지 않는다. LLM(Bedrock/AgentCore)을 호출하지 않는다
#   - 상태 PVC(ai-daily-state)를 삭제하지 않는다(전날 비교 기준점)
#
# Tier 1 트리거와의 독립성:
#   ENABLE_AI_TRIGGER·ai-trigger-rules.yaml·레거시 Lambda/EventBridge 를 보지 않는다.
#   트리거가 꺼져 있어도 daily 를 배포할 수 있고, 등급(gold/silver/bronze)도 공유하지 않는다.
#
# 순서: 게이트 → 로컬 설정 검증 → 입력 검증 → (오프라인이면 렌더링 후 종료)
#       → AWS 읽기 검증 → 렌더링 → kubectl 서버 드라이런 → marker → 적용 → 롤아웃
# ─────────────────────────────────────────────────────────────────────

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AIOPS_AGENT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${AIOPS_AGENT_DIR}"

die() { echo "ERROR: $*" >&2; exit 1; }

# ─── 0. 명시적 활성화 게이트 ───────────────────────────────────────
#   기본은 비활성이다. 상위 deploy.sh 도 ENABLE_AI_DAILY=true 일 때만 호출한다.
if [ "${ENABLE_AI_DAILY:-false}" != "true" ]; then
    echo "ℹ️  ENABLE_AI_DAILY != true → DAILY 서비스 배포를 건너뜁니다."
    exit 0
fi

OFFLINE="${DAILY_OFFLINE_VALIDATE:-false}"
case "${OFFLINE}" in true|false) ;; *) die "DAILY_OFFLINE_VALIDATE 는 true/false 여야 합니다: ${OFFLINE}";; esac

command -v python3 >/dev/null 2>&1 || die "python3 가 필요합니다."
python3 -c "import yaml" 2>/dev/null || die "python3 에 PyYAML 이 필요합니다 (pip install pyyaml)."
# 서버별 run_at 은 명시된 IANA 타임존으로 해석된다. 호스트에 tz DB 가 없으면
# 정상 설정도 검증 실패로 보인다(컨테이너는 daily/requirements.txt 의 tzdata 로 보장).
python3 -c "import zoneinfo;assert zoneinfo.available_timezones()" 2>/dev/null || \
    die "python3 zoneinfo 가 IANA 타임존 DB 를 찾지 못했습니다.
  해결: pip install tzdata (또는 OS tzdata 패키지 설치) 후 다시 실행하세요."
if [ "${OFFLINE}" != "true" ]; then
    for _cmd in aws kubectl; do
        command -v "${_cmd}" >/dev/null 2>&1 || die "${_cmd} 가 필요합니다.
  클라우드 접근 없이 설정만 점검하려면 DAILY_OFFLINE_VALIDATE=true 로 실행하세요."
    done
fi

# ─── 1. 로컬 설정 검증 (클라우드 호출 전, 오프라인에서도 동일) ────

DAILY_CONFIG_DIR="${DAILY_CONFIG_DIR:-${AIOPS_AGENT_DIR}/config}"
[ -d "${DAILY_CONFIG_DIR}" ] || die "DAILY_CONFIG_DIR 가 없습니다: ${DAILY_CONFIG_DIR}"
DAILY_CONFIG_FILE="ai-daily.yaml"
[ -f "${DAILY_CONFIG_DIR}/${DAILY_CONFIG_FILE}" ] || \
    die "${DAILY_CONFIG_DIR}/${DAILY_CONFIG_FILE} 가 없습니다 (daily 설정은 이 파일 하나입니다)."

echo "═══════════════════════════════════════════════════════════"
echo " AI DBOps DAILY Deploy$([ "${OFFLINE}" = "true" ] && echo " — 오프라인 검증 모드(클라우드 접근 없음)")"
echo " Config: ${DAILY_CONFIG_DIR}/${DAILY_CONFIG_FILE}"
echo "═══════════════════════════════════════════════════════════"
echo ""
echo "🧪 [1/6] daily 설정 검증 (서비스 자신의 검증기 사용, 오프라인)..."

# 서비스 자신의 fail-closed 검증기를 그대로 쓴다(배포와 런타임의 판정이 갈리지 않도록).
# PYTHONPATH 는 덮어쓰지 않고 앞에 추가한다(운영자 지정 경로/가상환경 보존).
VALIDATE_JSON="$(PYTHONPATH="${AIOPS_AGENT_DIR}${PYTHONPATH:+:${PYTHONPATH}}" python3 -m daily.service \
    --config "${DAILY_CONFIG_DIR}" --validate)" || die "daily 설정 검증 실패 (위 오류 메시지 확인)"
echo "   ${VALIDATE_JSON}"

_vj() { python3 -c '
import json, sys
d = json.loads(sys.argv[1])
v = d.get(sys.argv[2])
if v is None:
    print("")
elif isinstance(v, bool):
    print(str(v).lower())
else:
    print(v)' "${VALIDATE_JSON}" "$1"; }

[ "$(_vj valid)" = "true" ] || die "daily 설정이 유효하지 않습니다(valid != true): ${VALIDATE_JSON}"
DAILY_ENABLED="$(_vj enabled)"
DAILY_TARGETS="$(_vj targets)"
[ -n "${DAILY_TARGETS}" ] || DAILY_TARGETS=0

# ─── 1b. OFF 상태 처리 ────────────────────────────────────────────
#   오프라인 검증 모드: OFF 는 정상 결과다(종료코드 0). 배포는 하지 않는다.
#   온라인 배포 모드: OFF 배포는 허용하지 않는다. replicas=1 로 Pod 가 생성되고
#   프로세스가 기동 즉시 비정상 종료해 CrashLoopBackOff 가 된다
#   ("배포했지만 동작하지 않는" 상태가 운영상 가장 위험하다). 우회 옵션은 없다.
if [ "${DAILY_ENABLED}" != "true" ] || [ "${DAILY_TARGETS}" = "0" ]; then
    if [ "${OFFLINE}" = "true" ]; then
        echo "   ✅ 설정 파일은 유효합니다 (enabled=${DAILY_ENABLED}, targets=${DAILY_TARGETS})"
        echo ""
        echo "ℹ️  DAILY 는 현재 OFF 입니다 → 배포 불가 상태이며, 오프라인 검증은 여기서 정상 종료합니다."
        echo "   켜는 방법: ${DAILY_CONFIG_DIR}/${DAILY_CONFIG_FILE} 에"
        echo "     - enabled: true"
        echo "     - 대상 서버(targets)와 서버별 run_at·timezone 을 명시"
        echo "     - storage(bucket/prefix/kms_key_arn) 와 notifications.topic_arn 를 명시"
        echo "   그 다음 DAILY_OFFLINE_VALIDATE=true 로 다시 검증하고, 실제 배포는"
        echo "   DAILY_IMAGE/DAILY_ROLE_ARN/DAILY_CLUSTER_NAME 을 갖춰 온라인으로 실행하세요."
        exit 0
    fi
    die "ai-daily.yaml 이 enabled:false 또는 targets 가 비어 있습니다(enabled=${DAILY_ENABLED}, targets=${DAILY_TARGETS}).
  이대로 배포하면 Pod 가 기동 즉시 종료되어 CrashLoopBackOff 가 됩니다(우회 옵션 없음).
  대상 서버·시간(run_at/timezone)·스냅샷 위치를 명시하고 enabled: true 로 바꾼 뒤 다시 실행하세요.
  DAILY 를 쓰지 않으려면 ENABLE_AI_DAILY 를 설정하지 않으면 됩니다(기본 비활성).
  설정만 점검하려면 DAILY_OFFLINE_VALIDATE=true 로 실행하세요(OFF 도 통과)."
fi

# 실행 시간은 서버별로 '명시' 되어야 한다. 비면 배포하지 않는다(암묵적 기본값 금지).
python3 - "${VALIDATE_JSON}" <<'PYTIME'
import json, sys
d = json.loads(sys.argv[1])
servers = d.get("servers")
if not isinstance(servers, list) or not servers:
    sys.exit("ERROR: --validate 결과에 servers 목록이 없습니다 — 대상별 시간 설정을 확인할 수 없습니다.")
bad = [s.get("server_id", "?") for s in servers
       if not (s.get("run_at") or "").strip() or not (s.get("timezone") or "").strip()]
if bad:
    sys.exit("ERROR: run_at/timezone 이 명시되지 않은 대상이 있습니다: %s\n"
             "  일일 수집 시각과 타임존은 서버별로 명시해야 합니다(암묵적 기본값을 쓰지 않습니다)."
             % ", ".join(map(str, bad)))
print("   ✅ 대상 %d개 모두 run_at/timezone 명시 확인" % len(servers))
PYTIME

echo "   ✅ 설정 검증 통과 (enabled=${DAILY_ENABLED}, targets=${DAILY_TARGETS})"

# ── 서버별 options 교차확인 결과(수집기 계약) ─────────────────────
#   --validate 는 valid:false 면 종료코드 2 로 끝난다(위 die 에서 이미 걸린다).
#   그러나 수집기 모듈을 import 할 수 없는 환경에서는 "검사 생략"으로 통과한다
#   (options_checked:false). 그 상태로 배포하면 오타 난 options 가 배포 시점이 아니라
#   예정 시각의 수집 실패로 드러난다 — 온라인 배포에서는 명시적 승인 없이 넘기지 않는다.
OPTIONS_CHECKED="$(_vj options_checked)"
OPTION_ERRORS="$(_vj option_errors)"
case "${OPTION_ERRORS}" in
    ""|"[]") ;;
    *) die "서버별 options 교차확인에서 오류가 보고되었습니다: ${OPTION_ERRORS}
  ai-daily.yaml 의 해당 서버 options 를 고친 뒤 다시 실행하세요." ;;
esac
if [ "${OPTIONS_CHECKED}" = "false" ]; then
    OPTIONS_SKIP_REASON="$(_vj options_skip_reason)"
    echo "   ⚠️ options 교차확인 생략: ${OPTIONS_SKIP_REASON:-수집기 모듈 import 실패}"
    if [ "${OFFLINE}" != "true" ] && [ "${DAILY_SKIP_OPTIONS_CHECK:-false}" != "true" ]; then
        die "서버별 options 가 수집기 계약으로 검증되지 않았습니다(options_checked=false).
  원인: ${OPTIONS_SKIP_REASON:-daily/collectors.py 의존성을 import 할 수 없음}
  해결: 이 호스트에 pip install -r ai-agent/daily/requirements.txt 후 다시 실행하거나,
        같은 이미지 안에서 python3 -m daily.service --config <dir> --validate 를 실행해 확인하세요.
  검증 없이 진행하려면 DAILY_SKIP_OPTIONS_CHECK=true (옵션 오타가 예정 시각 수집 실패로만 드러납니다)."
    fi
elif [ "${OPTIONS_CHECKED}" = "true" ]; then
    echo "   ✅ 서버별 options 수집기 계약 교차확인 통과"
else
    echo "   ℹ️ 이 daily.service 는 options_checked 를 보고하지 않습니다(구버전) — options 오타는 수집 시점에 드러납니다."
fi


# ─── 2. 입력값 검증 (플레이스홀더·예시값 거부) ────────────────────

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

for _v in AWS_REGION DAILY_IMAGE DAILY_ROLE_ARN; do
    require_var "${_v}"
done

[[ "${AWS_REGION}" =~ ^[a-z]{2}(-gov)?-[a-z]+-[0-9]$ ]] || die "AWS_REGION 형식이 아닙니다: ${AWS_REGION}"

# 이미지: 태그는 덮어쓰일 수 있으므로 다이제스트 고정 참조만 허용(상태 저장 단일 인스턴스 서비스)
[[ "${DAILY_IMAGE}" =~ ^[A-Za-z0-9._/:-]+@sha256:[0-9a-f]{64}$ ]] || \
    die "DAILY_IMAGE 는 불변 다이제스트 참조여야 합니다: <repo>@sha256:<64 hex>. 현재: ${DAILY_IMAGE}
  (이 스크립트는 이미지를 빌드·푸시하지 않습니다. 빌드:
   docker build -f ai-agent/daily/Dockerfile -t <repo>:<tag> ai-agent  → push → 다이제스트 확인
   SQL Server 대상이 있으면 --build-arg WITH_SQLSERVER=true 가 필요합니다)"

[[ "${DAILY_ROLE_ARN}" =~ ^arn:aws[a-z-]*:iam::[0-9]{12}:role/.+$ ]] || \
    die "DAILY_ROLE_ARN 형식이 아닙니다: ${DAILY_ROLE_ARN}"
ROLE_ACCOUNT_ID="$(printf '%s' "${DAILY_ROLE_ARN}" | cut -d: -f5)"

# ── 스냅샷·통지 대상: 설정 파일이 유일한 출처. 환경변수는 '일치 확인' 용도만. ──
SNAPSHOT_BUCKET="$(_vj snapshot_bucket)"
SNAPSHOT_PREFIX="$(_vj snapshot_prefix)"
SNAPSHOT_KMS_KEY_ARN="$(_vj snapshot_kms_key_arn)"
REPORT_TOPIC_ARN_CFG="$(_vj report_topic_arn)"

assert_env_matches_config() {
    # $1=환경변수명 $2=설정값 — 환경변수가 설정돼 있으면 설정값과 같아야 한다.
    local name="$1" cfg="$2"
    eval "local env_value=\${${name}:-}"
    [ -n "${env_value}" ] || return 0
    [ "${env_value}" = "${cfg}" ] || die "${name} 가 ai-daily.yaml 의 선언과 다릅니다(드리프트).
  환경변수: ${env_value}
  설정파일: ${cfg:-(없음)}
  설정 파일이 유일한 출처입니다. 환경변수는 설정값의 대체가 아닙니다
  (런타임 daily.service 도 같은 불일치로 종료합니다). 둘 중 하나를 맞춘 뒤 다시 실행하세요."
}
assert_env_matches_config DAILY_SNAPSHOT_BUCKET "${SNAPSHOT_BUCKET}"
assert_env_matches_config DAILY_SNAPSHOT_PREFIX "${SNAPSHOT_PREFIX}"
assert_env_matches_config DAILY_SNAPSHOT_KMS_KEY_ARN "${SNAPSHOT_KMS_KEY_ARN}"
assert_env_matches_config REPORT_TOPIC_ARN "${REPORT_TOPIC_ARN_CFG}"

for _pair in "storage.bucket:${SNAPSHOT_BUCKET}" "storage.prefix:${SNAPSHOT_PREFIX}" \
             "storage.kms_key_arn:${SNAPSHOT_KMS_KEY_ARN}" "notifications.topic_arn:${REPORT_TOPIC_ARN_CFG}"; do
    _n="${_pair%%:*}"; _val="${_pair#*:}"
    [ -n "${_val}" ] || die "ai-daily.yaml 에 ${_n} 이 선언되지 않았습니다(enabled:true 에서는 필수).
  스냅샷 위치와 통지 토픽은 환경변수로 보충하지 않습니다 — 설정 파일에 명시하세요."
    reject_placeholder "ai-daily.yaml:${_n}" "${_val}"
done

[[ "${SNAPSHOT_BUCKET}" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]] || \
    die "storage.bucket 이 S3 버킷 이름 형식이 아닙니다: ${SNAPSHOT_BUCKET}"
# 프리픽스는 IAM 리소스 ARN 과 PutObject 키에 모두 들어간다. 경계를 흐리는 형태를 거부한다
# (선두 '/', '..', 공백, 와일드카드 → 권한 범위가 의도보다 넓어지거나 조건이 무력해진다).
[[ "${SNAPSHOT_PREFIX}" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,255}$ ]] || \
    die "storage.prefix 형식이 아닙니다(영숫자로 시작, [A-Za-z0-9._/-] 만, 선두 '/' 금지): ${SNAPSHOT_PREFIX}"
case "${SNAPSHOT_PREFIX}" in
    *..*|*//*|*/) die "storage.prefix 에 '..', '//', 끝의 '/' 를 쓸 수 없습니다: ${SNAPSHOT_PREFIX}" ;;
esac
[[ "${SNAPSHOT_KMS_KEY_ARN}" =~ ^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[a-f0-9-]+$ ]] || \
    die "storage.kms_key_arn 은 KMS 키 ARN 이어야 합니다(별칭·키ID 불가): ${SNAPSHOT_KMS_KEY_ARN}"
[[ "${REPORT_TOPIC_ARN_CFG}" =~ ^arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:.+$ ]] || \
    die "notifications.topic_arn 형식이 아닙니다: ${REPORT_TOPIC_ARN_CFG}"

# 리전·계정 일관성: 교차 리전/교차 계정 오배포를 렌더링 전에 잡는다.
for _pair in "storage.kms_key_arn:${SNAPSHOT_KMS_KEY_ARN}" "notifications.topic_arn:${REPORT_TOPIC_ARN_CFG}"; do
    _n="${_pair%%:*}"; _val="${_pair#*:}"
    case "${_val}" in
        *":${AWS_REGION}:"*) ;;
        *) die "${_n} 의 리전이 AWS_REGION(${AWS_REGION}) 과 다릅니다: ${_val}" ;;
    esac
    case "${_val}" in
        *":${ROLE_ACCOUNT_ID}:"*) ;;
        *) die "${_n} 의 계정이 DAILY_ROLE_ARN 계정(${ROLE_ACCOUNT_ID}) 과 다릅니다: ${_val}" ;;
    esac
done

# 선택 입력
DAILY_DB_SECRET_PREFIX="${DAILY_DB_SECRET_PREFIX:-}"
if [ -n "${DAILY_DB_SECRET_PREFIX}" ]; then
    reject_placeholder DAILY_DB_SECRET_PREFIX "${DAILY_DB_SECRET_PREFIX}"
    # 와일드카드·공백을 허용하면 GetSecretValue 범위가 의도 밖으로 넓어진다.
    [[ "${DAILY_DB_SECRET_PREFIX}" =~ ^[A-Za-z0-9][A-Za-z0-9/_+=.@-]{0,254}$ ]] || \
        die "DAILY_DB_SECRET_PREFIX 형식이 아닙니다(영숫자로 시작, 와일드카드 금지): ${DAILY_DB_SECRET_PREFIX}"
fi
# ── 엔진 구성에 따라 권한 범위가 달라진다 ──────────────────────────
#   IAM 범위를 사람이 고르게 두면 빠뜨렸을 때 "조용한 permission_denied" 로 끝난다.
#   그래서 --validate 가 보고하는 engines/valkey_sources 를 1차 출처로 쓰고,
#   그 키가 없는 구버전 서비스에서만 운영자 플래그로 내려간다(둘이 다르면 중단).
ENGINES_CSV="$(_vj engines)"
VALKEY_SOURCES_CSV="$(_vj valkey_sources)"
_has_item() {
    # $1=찾을 값 $2=목록 문자열(파이썬 리스트 표현 또는 CSV) — 부분일치 사고를 피해 토큰 단위로 본다
    python3 -c '
import re, sys
needle, haystack = sys.argv[1], sys.argv[2]
tokens = {t for t in re.split(r"[^a-z0-9_]+", haystack.lower()) if t}
sys.exit(0 if needle in tokens else 1)' "$1" "$2"
}

DAILY_DYNAMODB_METADATA="${DAILY_DYNAMODB_METADATA:-}"
if [ -n "${DAILY_DYNAMODB_METADATA}" ]; then
    case "${DAILY_DYNAMODB_METADATA}" in
        true) ;;
        false) DAILY_DYNAMODB_METADATA="" ;;
        *) die "DAILY_DYNAMODB_METADATA 는 true/false 여야 합니다: ${DAILY_DYNAMODB_METADATA}" ;;
    esac
fi
DAILY_VALKEY_ELASTICACHE=""
case "${DAILY_VALKEY_SOURCE:-}" in
    ""|redis_protocol) ;;
    elasticache) DAILY_VALKEY_ELASTICACHE="true" ;;
    *) die "DAILY_VALKEY_SOURCE 는 redis_protocol 또는 elasticache 여야 합니다: ${DAILY_VALKEY_SOURCE}" ;;
esac

if [ -n "${ENGINES_CSV}" ]; then
    echo "   엔진 구성(설정 기준): ${ENGINES_CSV}${VALKEY_SOURCES_CSV:+ / valkey_source=${VALKEY_SOURCES_CSV}}"
    if _has_item dynamodb "${ENGINES_CSV}"; then
        [ "${DAILY_DYNAMODB_METADATA:-true}" = "true" ] ||             die "설정에 DynamoDB 대상이 있는데 DAILY_DYNAMODB_METADATA=false 로 지정했습니다 — 권한 없이 배포하면 수집이 permission_denied 로 실패합니다."
        DAILY_DYNAMODB_METADATA="true"
    elif [ -n "${DAILY_DYNAMODB_METADATA}" ]; then
        die "DAILY_DYNAMODB_METADATA=true 인데 설정(ai-daily.yaml)에는 DynamoDB 대상이 없습니다.
  필요 없는 권한을 붙이지 않습니다. 설정과 플래그를 맞춘 뒤 다시 실행하세요."
    fi
    if _has_item elasticache "${VALKEY_SOURCES_CSV}"; then
        DAILY_VALKEY_ELASTICACHE="true"
    elif [ -n "${DAILY_VALKEY_ELASTICACHE}" ]; then
        die "DAILY_VALKEY_SOURCE=elasticache 인데 설정에는 elasticache 소스 Valkey 대상이 없습니다.
  필요 없는 elasticache:Describe* 권한을 붙이지 않습니다."
    fi
    # SQL Server: pyodbc 는 wheel 로 설치되지만 ODBC 시스템 드라이버(msodbcsql18)는
    # --build-arg WITH_SQLSERVER=true 로 빌드한 이미지에만 있다. 배포 시점에는 이미지 내부를
    # 확인할 수 없으므로(도커 접근 없음) 운영자의 명시적 승인을 요구한다.
    # 승인이 없으면 첫 수집에서 driver_unavailable 로 실패하는 배포가 된다.
    if _has_item sqlserver "${ENGINES_CSV}"; then
        if [ "${DAILY_SQLSERVER_ODBC_ACK:-}" != "${DAILY_IMAGE}" ]; then
            die "설정에 SQL Server 대상이 있습니다. 이 이미지가 ODBC 드라이버를 포함해 빌드됐는지 확인이 필요합니다.
  pyodbc 는 기본 이미지에도 설치되지만(wheel), 실제 접속에는 msodbcsql18(+unixodbc) 시스템 패키지가 필요하고
  그것은 --build-arg WITH_SQLSERVER=true 레이어에만 들어갑니다. 없으면 첫 수집이 driver_unavailable 로 실패합니다.
  확인 방법: docker run --rm --entrypoint python3 ${DAILY_IMAGE} -c \"import pyodbc;print(pyodbc.drivers())\"
    → 'ODBC Driver 18 for SQL Server' 가 보여야 합니다.
  확인 후: export DAILY_SQLSERVER_ODBC_ACK='${DAILY_IMAGE}'"
        fi
        echo "   ✅ SQL Server ODBC 드라이버 포함 승인 확인(DAILY_SQLSERVER_ODBC_ACK)"
    fi
else
    echo "   ℹ️ --validate 가 engines/valkey_sources 를 보고하지 않습니다 → 운영자 플래그를 사용합니다"
    echo "      (DAILY_DYNAMODB_METADATA / DAILY_VALKEY_SOURCE). 설정과 어긋나면 수집이 권한 오류로 실패합니다."
fi

# 쿠버네티스 식별자(네임스페이스/ServiceAccount/StorageClass)도 매니페스트에 들어가므로 형식 검증
DAILY_NAMESPACE="${DAILY_NAMESPACE:-db-monitoring}"
DAILY_SERVICE_ACCOUNT="${DAILY_SERVICE_ACCOUNT:-ai-daily-sa}"
DAILY_STORAGE_CLASS="${DAILY_STORAGE_CLASS:-gp3}"
DAILY_STATE_STORAGE="${DAILY_STATE_STORAGE:-10Gi}"
for _pair in "DAILY_NAMESPACE:${DAILY_NAMESPACE}" "DAILY_SERVICE_ACCOUNT:${DAILY_SERVICE_ACCOUNT}" \
             "DAILY_STORAGE_CLASS:${DAILY_STORAGE_CLASS}"; do
    _n="${_pair%%:*}"; _val="${_pair#*:}"
    [[ "${_val}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || die "${_n} 이 DNS-1123 이름 형식이 아닙니다: ${_val}"
done
[[ "${DAILY_STATE_STORAGE}" =~ ^[0-9]+(Mi|Gi|Ti)$ ]] || die "DAILY_STATE_STORAGE 형식이 아닙니다: ${DAILY_STATE_STORAGE}"
# 트리거 자원 이름을 재사용하면 서로의 상태를 덮어쓴다(ServiceAccount/IRSA 혼용 사고).
[ "${DAILY_SERVICE_ACCOUNT}" != "ai-trigger-sa" ] || \
    die "DAILY_SERVICE_ACCOUNT 에 트리거 ServiceAccount(ai-trigger-sa)를 쓸 수 없습니다 — 권한 집합이 다릅니다."

# ── DB TLS 신뢰 앵커(선택, 그러나 TLS 검증 대상에는 사실상 필수) ───
#   수집기(adapters)는 MySQL/PostgreSQL/SQL Server/Oracle/Valkey(redis protocol) 대상에서
#   options.tls_ca_bundle 경로의 CA 번들로 서버 인증서를 검증한다(검증 비활성화 경로 없음).
#   이 번들은 이미지에도, ConfigMap(ai-daily.yaml 단일 파일)에도 들어 있지 않으므로
#   운영자가 ConfigMap 으로 올려 마운트하거나, 번들을 포함해 이미지를 다시 빌드해야 한다.
#   여기서는 전자(운영자 ConfigMap 마운트)를 지원 경로로 둔다.
DAILY_TLS_CA_CONFIGMAP="${DAILY_TLS_CA_CONFIGMAP:-}"
DAILY_TLS_CA_MOUNT_PATH=""
if [ -n "${DAILY_TLS_CA_CONFIGMAP}" ]; then
    reject_placeholder DAILY_TLS_CA_CONFIGMAP "${DAILY_TLS_CA_CONFIGMAP}"
    [[ "${DAILY_TLS_CA_CONFIGMAP}" =~ ^[a-z0-9]([-.a-z0-9]*[a-z0-9])?$ ]] || \
        die "DAILY_TLS_CA_CONFIGMAP 이 DNS-1123 이름 형식이 아닙니다: ${DAILY_TLS_CA_CONFIGMAP}"
    [ "${DAILY_TLS_CA_CONFIGMAP}" != "ai-daily-config" ] || \
        die "DAILY_TLS_CA_CONFIGMAP 에 ai-daily-config 를 쓸 수 없습니다(이 스크립트가 생성·관리하는 설정 ConfigMap)."
    DAILY_TLS_CA_MOUNT_PATH="${DAILY_TLS_CA_MOUNT_DIR:-/etc/db-ca}"
    case "${DAILY_TLS_CA_MOUNT_PATH}" in
        /config|/config/*|/state|/state/*|/app|/app/*|/tmp|/tmp/*)
            die "DAILY_TLS_CA_MOUNT_DIR 가 예약 경로와 겹칩니다: ${DAILY_TLS_CA_MOUNT_PATH}" ;;
    esac
    [[ "${DAILY_TLS_CA_MOUNT_PATH}" =~ ^/[A-Za-z0-9._/-]+$ ]] || \
        die "DAILY_TLS_CA_MOUNT_DIR 가 절대경로 형식이 아닙니다: ${DAILY_TLS_CA_MOUNT_PATH}"
    echo "   ℹ️ DB TLS CA 마운트: ConfigMap ${DAILY_TLS_CA_CONFIGMAP} → ${DAILY_TLS_CA_MOUNT_PATH} (읽기전용)"
    echo "      ai-daily.yaml 의 options.tls_ca_bundle 는 이 디렉터리 아래 파일을 가리켜야 합니다."
else
    echo "   ℹ️ DB TLS CA ConfigMap 미지정 — options.tls_ca_bundle 를 쓰는 대상이 있으면"
    echo "      DAILY_TLS_CA_CONFIGMAP 로 마운트하거나 번들을 포함한 이미지를 쓰십시오(미설정 시 첫 접속이 TLS 오류로 실패)."
fi

# 클러스터 이름은 온라인 배포에서만 필요하다(IRSA 신뢰관계·kubectl 컨텍스트 검증용).
DAILY_CLUSTER_NAME="${DAILY_CLUSTER_NAME:-}"
if [ "${OFFLINE}" != "true" ]; then
    [ -n "${DAILY_CLUSTER_NAME}" ] || die "DAILY_CLUSTER_NAME (EKS 클러스터 이름)을 설정하세요.
  IRSA 역할 신뢰관계와 현재 kubectl 컨텍스트가 같은 클러스터인지 확인하는 데 필요합니다."
    reject_placeholder DAILY_CLUSTER_NAME "${DAILY_CLUSTER_NAME}"
fi

echo ""
echo " Region:    ${AWS_REGION}"
echo " Namespace: ${DAILY_NAMESPACE}"
echo " Image:     ${DAILY_IMAGE}"
echo " IRSA Role: ${DAILY_ROLE_ARN}"
echo " Snapshot:  s3://${SNAPSHOT_BUCKET}/${SNAPSHOT_PREFIX}/ (SSE-KMS)"
echo " KMS Key:   ${SNAPSHOT_KMS_KEY_ARN}"
echo " Topic:     ${REPORT_TOPIC_ARN_CFG}"

# ─── 3. AWS 읽기 검증 (변경 없음) ─────────────────────────────────
#   오프라인 모드에서는 이 단계를 전부 건너뛴다(aws 호출 0회).

ACCOUNT_ID="${ROLE_ACCOUNT_ID}"

if [ "${OFFLINE}" = "true" ]; then
    echo ""
    echo "⏭️  [2/6] AWS 읽기 검증 생략 (DAILY_OFFLINE_VALIDATE=true — aws 호출 없음)"
else
echo ""
echo "🔍 [2/6] AWS 리소스·권한 확인 (읽기 전용)..."

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
[ -n "${ACCOUNT_ID}" ] || die "aws sts get-caller-identity 실패 — 자격증명을 확인하세요."
echo "   호출 계정: ${ACCOUNT_ID}"
[ "${ACCOUNT_ID}" = "${ROLE_ACCOUNT_ID}" ] || \
    die "DAILY_ROLE_ARN 의 계정(${ROLE_ACCOUNT_ID}) 이 현재 자격증명 계정(${ACCOUNT_ID}) 과 다릅니다."

# 스냅샷 버킷·KMS 키·토픽은 '이미 존재' 해야 한다. 만들지 않는다.
aws s3api head-bucket --bucket "${SNAPSHOT_BUCKET}" >/dev/null 2>&1 || \
    die "스냅샷 버킷을 확인할 수 없습니다: ${SNAPSHOT_BUCKET}
  이 스크립트는 버킷을 만들지 않습니다(기존 버킷 전제). 이름·권한·리전을 확인하세요."
KEY_STATE="$(aws kms describe-key --key-id "${SNAPSHOT_KMS_KEY_ARN}" --region "${AWS_REGION}" \
    --query 'KeyMetadata.KeyState' --output text 2>/dev/null || echo "")"
[ "${KEY_STATE}" = "Enabled" ] || \
    die "스냅샷 KMS 키 상태가 Enabled 가 아닙니다(값: '${KEY_STATE:-조회실패}'): ${SNAPSHOT_KMS_KEY_ARN}"
aws sns get-topic-attributes --topic-arn "${REPORT_TOPIC_ARN_CFG}" --region "${AWS_REGION}" >/dev/null 2>&1 || \
    die "SNS 토픽을 확인할 수 없습니다: ${REPORT_TOPIC_ARN_CFG}"
echo "   ✅ S3 버킷·KMS 키(Enabled)·SNS 토픽 확인"

# 클러스터 신원 확인: OIDC 발급자 + API 엔드포인트. 둘 다 조회 실패 시 중단(fail-closed).
CLUSTER_JSON="$(aws eks describe-cluster --name "${DAILY_CLUSTER_NAME}" --region "${AWS_REGION}" \
    --output json)" || die "EKS 클러스터를 조회할 수 없습니다: ${DAILY_CLUSTER_NAME} (${AWS_REGION})"
CLUSTER_OIDC_ISSUER="$(printf '%s' "${CLUSTER_JSON}" | python3 -c \
    'import json,sys;print((((json.load(sys.stdin).get("cluster") or {}).get("identity") or {}).get("oidc") or {}).get("issuer",""))')"
CLUSTER_ENDPOINT="$(printf '%s' "${CLUSTER_JSON}" | python3 -c \
    'import json,sys;print((json.load(sys.stdin).get("cluster") or {}).get("endpoint",""))')"
[ -n "${CLUSTER_OIDC_ISSUER}" ] || die "클러스터 ${DAILY_CLUSTER_NAME} 에 OIDC 발급자가 없습니다(IRSA 미설정).
  eksctl utils associate-iam-oidc-provider 등으로 OIDC 공급자를 먼저 연결하세요."
# 현재 kubectl 컨텍스트가 같은 클러스터를 가리키는지 확인(다른 클러스터에 배포하는 사고 방지)
KUBE_SERVER="$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null || echo "")"
[ -n "${KUBE_SERVER}" ] || die "현재 kubectl 컨텍스트를 확인할 수 없습니다."
if [ "${KUBE_SERVER%/}" != "${CLUSTER_ENDPOINT%/}" ]; then
    die "현재 kubectl 컨텍스트가 ${DAILY_CLUSTER_NAME} 이 아닙니다.
  kubectl 서버: ${KUBE_SERVER}
  클러스터 엔드포인트: ${CLUSTER_ENDPOINT}
  aws eks update-kubeconfig --name ${DAILY_CLUSTER_NAME} --region ${AWS_REGION} 후 다시 실행하세요."
fi
echo "   ✅ 클러스터 확인: ${DAILY_CLUSTER_NAME} (OIDC ${CLUSTER_OIDC_ISSUER})"

# IRSA 신뢰관계 검증 — 역할을 만들지 않고, 이 ServiceAccount 로 위임 가능한지만 확인한다.
#   신뢰 대상 OIDC 공급자가 위에서 확인한 '이' 클러스터의 발급자여야 한다.
TRUST_DOC="$(aws iam get-role --role-name "${DAILY_ROLE_ARN##*/}" \
    --query 'Role.AssumeRolePolicyDocument' --output json 2>/dev/null)" || \
    die "IAM 역할을 조회할 수 없습니다: ${DAILY_ROLE_ARN} (역할은 이 스크립트가 만들지 않습니다)"
DAILY_NAMESPACE="${DAILY_NAMESPACE}" DAILY_SERVICE_ACCOUNT="${DAILY_SERVICE_ACCOUNT}" \
CLUSTER_OIDC_ISSUER="${CLUSTER_OIDC_ISSUER}" \
python3 - "${TRUST_DOC}" <<'PYTRUST'
import json, os, sys

doc = json.loads(sys.argv[1])
subject = f"system:serviceaccount:{os.environ['DAILY_NAMESPACE']}:{os.environ['DAILY_SERVICE_ACCOUNT']}"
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

# 최소권한 정책이 실제로 붙어 있는지 핵심 액션만 시뮬레이션(변경 없음).
#   PutObject 는 SSE-KMS 조건이 걸려 있어 조건 컨텍스트를 함께 넘겨야 정확히 평가된다.
if [ "${DAILY_SKIP_IAM_SIMULATION:-false}" != "true" ]; then
    SNAPSHOT_OBJECTS_ARN="arn:aws:s3:::${SNAPSHOT_BUCKET}/${SNAPSHOT_PREFIX}/*"
    _sim() {
        local action="$1" resource="$2"; shift 2
        aws iam simulate-principal-policy --policy-source-arn "${DAILY_ROLE_ARN}" \
            --action-names "${action}" --resource-arns "${resource}" "$@" \
            --query 'EvaluationResults[0].EvalDecision' --output text 2>/dev/null || echo "simulationFailed"
    }
    _require_sim() {
        local action="$1" resource="$2"; shift 2
        local decision
        decision="$(_sim "${action}" "${resource}" "$@")"
        [ "${decision}" = "allowed" ] || die "역할 ${DAILY_ROLE_ARN} 에 ${action} (${resource}) 권한이 없습니다(판정: ${decision}).
  ai-agent/daily/iam-policy.json 을 렌더링해 연결한 뒤 다시 실행하세요
  (시뮬레이션 자체가 불가한 환경이면 DAILY_SKIP_IAM_SIMULATION=true)."
    }
    _require_sim "s3:PutObject" "${SNAPSHOT_OBJECTS_ARN}" \
        --context-entries \
            "ContextKeyName=s3:x-amz-server-side-encryption,ContextKeyType=string,ContextKeyValues=aws:kms" \
            "ContextKeyName=s3:x-amz-server-side-encryption-aws-kms-key-id,ContextKeyType=string,ContextKeyValues=${SNAPSHOT_KMS_KEY_ARN}"
    _require_sim "s3:GetObject" "${SNAPSHOT_OBJECTS_ARN}"
    _require_sim "s3:DeleteObject" "${SNAPSHOT_OBJECTS_ARN}"
    _require_sim "kms:GenerateDataKey" "${SNAPSHOT_KMS_KEY_ARN}" \
        --context-entries "ContextKeyName=kms:ViaService,ContextKeyType=string,ContextKeyValues=s3.${AWS_REGION}.amazonaws.com"
    _require_sim "sns:Publish" "${REPORT_TOPIC_ARN_CFG}"
    if [ -n "${DAILY_DB_SECRET_PREFIX}" ]; then
        _require_sim "secretsmanager:GetSecretValue" \
            "arn:aws:secretsmanager:${AWS_REGION}:${ACCOUNT_ID}:secret:${DAILY_DB_SECRET_PREFIX}*"
    fi
    if [ -n "${DAILY_DYNAMODB_METADATA}" ]; then
        _require_sim "dynamodb:DescribeTable" "arn:aws:dynamodb:${AWS_REGION}:${ACCOUNT_ID}:table/*"
        # 리소스 수준 제한을 지원하지 않는 계정 단위 읽기 API 두 개(정책도 Resource:* 로 둔다)
        _require_sim "dynamodb:DescribeLimits" "*"
        _require_sim "dynamodb:ListTables" "*"
    fi
    if [ -n "${DAILY_VALKEY_ELASTICACHE}" ]; then
        # 관리형 Valkey 의 적용 파라미터·RBAC 는 컨트롤플레인에서만 읽을 수 있다
        _require_sim "elasticache:DescribeCacheParameters" "*"
        _require_sim "elasticache:DescribeUsers" "*"
    fi
    echo "   ✅ 최소권한 확인: s3:PutObject(SSE-KMS 조건)/GetObject/DeleteObject, kms:GenerateDataKey, sns:Publish"
    # 금지 권한 확인: DB 변경·LLM 권한이 이 역할에 붙어 있으면 설계 위반이므로 중단한다.
    for _forbidden in "rds:ModifyDBInstance|arn:aws:rds:${AWS_REGION}:${ACCOUNT_ID}:db/*" \
                      "bedrock:InvokeModel|*"; do
        _act="${_forbidden%%|*}"; _res="${_forbidden#*|}"
        _dec="$(_sim "${_act}" "${_res}")"
        if [ "${_dec}" = "allowed" ]; then
            die "역할 ${DAILY_ROLE_ARN} 에 ${_act} 권한이 있습니다 — DAILY 서비스는 DB 변경·LLM 호출을 하지 않습니다.
  이 역할은 daily 전용이어야 합니다(다른 역할과 공용 금지). daily/iam-policy.json 범위로 줄인 뒤 다시 실행하세요."
        fi
    done
    echo "   ✅ 금지 권한 미보유 확인: rds:ModifyDBInstance / bedrock:InvokeModel"
else
    echo "   ⚠️ IAM 시뮬레이션 생략(DAILY_SKIP_IAM_SIMULATION=true)"
fi
fi

# ─── 4. 매니페스트·IAM 정책 렌더링 (Python YAML/JSON) ─────────────

echo ""
echo "🧾 [3/6] 매니페스트·정책 렌더링..."

RENDERED_MANIFEST="${SCRIPT_DIR}/.generated-daily-deployment.yaml"
RENDERED_POLICY="${SCRIPT_DIR}/.generated-daily-iam-policy.json"

# 값은 환경변수로만 전달한다. 템플릿 치환은 YAML/JSON 을 파싱한 뒤
# "문자열 값 전체가 RENDER_ 토큰과 일치"할 때만 수행하므로 셸·YAML 주입이 불가능하다.
export AIOPS_AGENT_DIR DAILY_CONFIG_DIR DAILY_CONFIG_FILE RENDERED_MANIFEST RENDERED_POLICY ACCOUNT_ID
export DAILY_NAMESPACE DAILY_SERVICE_ACCOUNT DAILY_STORAGE_CLASS DAILY_STATE_STORAGE
export DAILY_IMAGE DAILY_ROLE_ARN AWS_REGION
export DAILY_DB_SECRET_PREFIX DAILY_DYNAMODB_METADATA DAILY_VALKEY_ELASTICACHE
export SNAPSHOT_BUCKET SNAPSHOT_PREFIX SNAPSHOT_KMS_KEY_ARN REPORT_TOPIC_ARN_CFG
export DAILY_TLS_CA_CONFIGMAP DAILY_TLS_CA_MOUNT_PATH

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
config_dir = Path(os.environ["DAILY_CONFIG_DIR"])
config_name = os.environ["DAILY_CONFIG_FILE"]
namespace = os.environ["DAILY_NAMESPACE"]
config_text = (config_dir / config_name).read_text(encoding="utf-8")
yaml.safe_load(config_text)  # 렌더 시점 재확인: ConfigMap 에 깨진 YAML 을 싣지 않는다
config_hash = hashlib.sha256(f"{config_name}\0{config_text}\0".encode()).hexdigest()[:16]

DROP = object()
# 필수 토큰: 값이 비면 실패
tokens = {
    "RENDER_NAMESPACE": namespace,
    "RENDER_SERVICE_ACCOUNT": os.environ["DAILY_SERVICE_ACCOUNT"],
    "RENDER_DAILY_ROLE_ARN": os.environ["DAILY_ROLE_ARN"],
    "RENDER_DAILY_IMAGE": os.environ["DAILY_IMAGE"],
    "RENDER_STORAGE_CLASS": os.environ["DAILY_STORAGE_CLASS"],
    "RENDER_STATE_STORAGE": os.environ["DAILY_STATE_STORAGE"],
    "RENDER_CONFIG_HASH": config_hash,
    "RENDER_AWS_REGION": os.environ["AWS_REGION"],
    "RENDER_REPORT_TOPIC_ARN": os.environ["REPORT_TOPIC_ARN_CFG"],
    "RENDER_SNAPSHOT_BUCKET": os.environ["SNAPSHOT_BUCKET"],
    "RENDER_SNAPSHOT_PREFIX": os.environ["SNAPSHOT_PREFIX"],
    "RENDER_SNAPSHOT_KMS_KEY_ARN": os.environ["SNAPSHOT_KMS_KEY_ARN"],
}
# 선택 토큰: 값이 없으면 해당 env 항목(또는 정책 문장)을 삭제한다. 빈 문자열을 주입하지 않는다.
optional = {
    "RENDER_DB_SECRET_PREFIX": os.environ.get("DAILY_DB_SECRET_PREFIX", "").strip(),
    "RENDER_DYNAMODB_METADATA": os.environ.get("DAILY_DYNAMODB_METADATA", "").strip(),
    # 둘은 한 쌍이다. 비면 CA 볼륨과 마운트가 함께 제거된다(빈 경로를 마운트하지 않는다).
    "RENDER_TLS_CA_CONFIGMAP": os.environ.get("DAILY_TLS_CA_CONFIGMAP", "").strip(),
    "RENDER_TLS_CA_MOUNT_PATH": os.environ.get("DAILY_TLS_CA_MOUNT_PATH", "").strip(),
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
    실제 적용되는 값만 검사해야 오탐 없이 미기입을 잡는다."""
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
        "name": "ai-daily-config",
        "namespace": namespace,
        "labels": {"app": "ai-daily", "app.kubernetes.io/part-of": "db-monitoring"},
        "annotations": {
            "dbops.aws/config-hash": config_hash,
            "dbops.aws/source": f"ai-agent/config/{config_name}",
        },
    },
    "data": {config_name: config_text},
}

docs = [configmap]
for doc in yaml.safe_load_all((agent / "daily" / "deployment.yaml").read_text(encoding="utf-8")):
    if doc is None:
        continue
    rendered = walk(doc)
    if rendered is DROP:
        sys.exit("ERROR: 매니페스트 문서 전체가 제거되었습니다 — 템플릿을 확인하세요.")
    docs.append(rendered)

# 필수 환경변수가 선택값 삭제 로직에 휩쓸리지 않았는지 확인
required_env = {"AWS_REGION", "DAILY_STATE_DIR", "OPERATION_MODE", "REPORT_TOPIC_ARN",
                "DAILY_SNAPSHOT_BUCKET", "DAILY_SNAPSHOT_PREFIX", "DAILY_SNAPSHOT_KMS_KEY_ARN",
                "DAILY_SNAPSHOT_SSE"}
for doc in docs:
    if doc.get("kind") != "Deployment":
        continue
    container = doc["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item.get("value") for item in container.get("env", [])}
    missing = required_env - set(env)
    if missing:
        sys.exit(f"ERROR: 필수 환경변수가 누락되었습니다: {sorted(missing)}")
    if env.get("DAILY_SNAPSHOT_SSE") != "aws:kms":
        sys.exit("ERROR: DAILY_SNAPSHOT_SSE 가 aws:kms 가 아닙니다 — IAM 조건과 어긋나 PutObject 가 거부됩니다.")
    if "@sha256:" not in str(container.get("image", "")):
        sys.exit("ERROR: 컨테이너 이미지가 다이제스트 고정 참조가 아닙니다.")
    if doc["spec"]["replicas"] != 1 or doc["spec"]["strategy"]["type"] != "Recreate":
        sys.exit("ERROR: 상태 저장 단일 인스턴스 제약(replicas=1, Recreate)이 깨졌습니다.")
    # DAILY_STATE_DIR 은 반드시 영속 볼륨(PVC) 마운트 지점이어야 한다.
    # emptyDir/미마운트 경로면 저널과 전날 스냅샷이 Pod 교체 때 사라져 비교가 끊긴다.
    state_dir = env["DAILY_STATE_DIR"]
    mount = next((m for m in container.get("volumeMounts", []) if m["mountPath"] == state_dir), None)
    if mount is None:
        sys.exit(f"ERROR: DAILY_STATE_DIR({state_dir}) 에 마운트된 볼륨이 없습니다.")
    if mount.get("readOnly"):
        sys.exit(f"ERROR: 상태 디렉터리({state_dir}) 가 읽기 전용으로 마운트되었습니다.")
    volume = next((v for v in doc["spec"]["template"]["spec"]["volumes"] if v["name"] == mount["name"]), None)
    claim = (volume or {}).get("persistentVolumeClaim", {}).get("claimName")
    if not claim:
        sys.exit(f"ERROR: 상태 볼륨({mount['name']}) 이 PersistentVolumeClaim 이 아닙니다.")
    if not any(d.get("kind") == "PersistentVolumeClaim" and d["metadata"]["name"] == claim for d in docs):
        sys.exit(f"ERROR: PVC {claim} 정의가 매니페스트에 없습니다.")
    if claim == "ai-trigger-state":
        sys.exit("ERROR: 트리거 상태 PVC(ai-trigger-state) 를 공유할 수 없습니다 — 저널이 서로를 덮어씁니다.")
    # 선택 볼륨은 마운트와 볼륨이 동시에 있거나 동시에 없어야 한다(한쪽만 남으면 Pod 가 기동하지 않는다).
    mount_names = {m["name"] for m in container.get("volumeMounts", [])}
    volume_names = {v["name"] for v in doc["spec"]["template"]["spec"]["volumes"]}
    if mount_names != volume_names:
        sys.exit(f"ERROR: volumeMounts/volumes 가 짝이 맞지 않습니다: {sorted(mount_names ^ volume_names)}")
    ca_mount = next((m for m in container.get("volumeMounts", []) if m["name"] == "db-ca"), None)
    if ca_mount is not None and not ca_mount.get("readOnly"):
        sys.exit("ERROR: db-ca 볼륨은 읽기전용으로 마운트해야 합니다.")

assert_rendered(scannable(docs), "매니페스트")
Path(os.environ["RENDERED_MANIFEST"]).write_text(
    yaml.safe_dump_all(docs, sort_keys=False, allow_unicode=True, default_flow_style=False),
    encoding="utf-8")

# ── IAM 최소권한 정책: 참고용으로 렌더링만 한다(스크립트는 IAM 을 변경하지 않는다) ──
account, region = os.environ["ACCOUNT_ID"], os.environ["AWS_REGION"]
bucket = os.environ["SNAPSHOT_BUCKET"]
prefix = os.environ["SNAPSHOT_PREFIX"]
secret_prefix = optional["RENDER_DB_SECRET_PREFIX"]

policy_tokens = {
    "RENDER_SNAPSHOT_OBJECTS_ARN": f"arn:aws:s3:::{bucket}/{prefix}/*",
    "RENDER_SNAPSHOT_KMS_KEY_ARN": os.environ["SNAPSHOT_KMS_KEY_ARN"],
    "RENDER_KMS_VIA_SERVICE": f"s3.{region}.amazonaws.com",
    "RENDER_REPORT_TOPIC_ARN": os.environ["REPORT_TOPIC_ARN_CFG"],
    "RENDER_DB_SECRET_ARN_PATTERN": (
        f"arn:aws:secretsmanager:{region}:{account}:secret:{secret_prefix}*" if secret_prefix else DROP),
    "RENDER_DYNAMODB_TABLES_ARN": f"arn:aws:dynamodb:{region}:{account}:table/*",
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


policy = json.loads((agent / "daily" / "iam-policy.json").read_text(encoding="utf-8"))
statements = []
for statement in policy["Statement"]:
    optional_env = statement.get("_optional_env")
    if optional_env and not os.environ.get(optional_env, "").strip():
        continue
    rendered = policy_walk(statement)
    if rendered is DROP:
        continue
    statements.append(rendered)
rendered_policy = {"Version": policy["Version"], "Statement": statements}
# 설계상 금지된 액션이 정책 템플릿에 섞여 들어가는 것을 렌더링 단계에서 막는다.
forbidden = ("rds:Modify", "rds:Delete", "rds:Reboot", "bedrock:", "bedrock-agentcore:",
             "s3:PutBucketLifecycleConfiguration", "s3:DeleteBucket", "kms:ScheduleKeyDeletion",
             "secretsmanager:PutSecretValue", "iam:")
for statement in statements:
    actions = statement["Action"]
    for action in (actions if isinstance(actions, list) else [actions]):
        if action == "*" or any(action.startswith(bad) for bad in forbidden):
            sys.exit(f"ERROR: DAILY 정책에 허용되지 않는 액션이 있습니다: {action}")
assert_rendered(rendered_policy, "IAM 정책")
Path(os.environ["RENDERED_POLICY"]).write_text(
    json.dumps(rendered_policy, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

print(f"   ✅ 렌더링 완료 (config-hash={config_hash}, 정책 문장 {len(statements)}개)")
PYRENDER

CONFIG_HASH="$(grep -m1 'dbops.aws/config-hash:' "${RENDERED_MANIFEST}" | sed "s/.*config-hash: *//; s/[\"']//g")"
[ -n "${CONFIG_HASH}" ] || die "렌더링된 매니페스트에서 config-hash 를 찾을 수 없습니다: ${RENDERED_MANIFEST}"

echo "   매니페스트: ${RENDERED_MANIFEST}"
echo "   참고 정책:   ${RENDERED_POLICY} (연결은 운영자가 수행 — 이 스크립트는 IAM 을 변경하지 않음)"

if [ "${OFFLINE}" = "true" ]; then
    echo ""
    echo "═══════════════════════════════════════════════════════════"
    echo " ✅ 오프라인 검증 완료 (AWS·kubectl 호출 0회, 클러스터 변경 없음)"
    echo "   - 설정 검증 통과: enabled=${DAILY_ENABLED}, targets=${DAILY_TARGETS}"
    echo "   - 렌더링 산출물 2개 생성(검토용). 적용하지 않았습니다."
    echo "   실제 배포: DAILY_OFFLINE_VALIDATE 를 빼고 DAILY_CLUSTER_NAME 과 함께 실행하세요."
    echo "═══════════════════════════════════════════════════════════"
    exit 0
fi

# ─── 5. 클러스터 적용 ─────────────────────────────────────────────

echo ""
echo "🔎 [4/6] 네임스페이스·StorageClass 확인..."
kubectl get namespace "${DAILY_NAMESPACE}" >/dev/null 2>&1 || \
    die "네임스페이스 ${DAILY_NAMESPACE} 가 없습니다 (모니터링 스택 배포 후 실행하세요)."
kubectl get storageclass "${DAILY_STORAGE_CLASS}" >/dev/null 2>&1 || \
    die "StorageClass ${DAILY_STORAGE_CLASS} 가 없습니다 (EBS CSI 드라이버/StorageClass 확인)."
# CA ConfigMap 은 운영자 소유 자원이다. 없으면 Pod 가 ContainerCreating 에서 멈추므로 먼저 확인한다.
if [ -n "${DAILY_TLS_CA_CONFIGMAP}" ]; then
    kubectl get configmap "${DAILY_TLS_CA_CONFIGMAP}" -n "${DAILY_NAMESPACE}" >/dev/null 2>&1 || \
        die "CA ConfigMap ${DAILY_TLS_CA_CONFIGMAP} 가 네임스페이스 ${DAILY_NAMESPACE} 에 없습니다.
  생성 예: kubectl create configmap ${DAILY_TLS_CA_CONFIGMAP} -n ${DAILY_NAMESPACE} --from-file=<ca>.pem"
    echo "   ✅ CA ConfigMap 확인: ${DAILY_TLS_CA_CONFIGMAP}"
fi
# 기존 PVC 가 있으면 유지한다(전날 스냅샷 보존). 삭제·재생성하지 않는다.
if kubectl get pvc ai-daily-state -n "${DAILY_NAMESPACE}" >/dev/null 2>&1; then
    echo "   ℹ️ 기존 상태 PVC 재사용: ai-daily-state (삭제·재생성하지 않음)"
fi

echo ""
echo "🧪 [5/6] 서버 측 드라이런..."
kubectl apply -f "${RENDERED_MANIFEST}" --dry-run=server >/dev/null || die "서버 측 드라이런 실패 — 적용하지 않았습니다."
echo "   ✅ 드라이런 통과"

if [ "${DAILY_DRY_RUN:-false}" = "true" ]; then
    echo ""
    echo "ℹ️ DAILY_DRY_RUN=true → 적용하지 않고 종료합니다. (${RENDERED_MANIFEST} 검토 후 재실행)"
    exit 0
fi

echo ""
echo "🚀 [6/6] 적용..."

# 배포 흔적(marker)은 kubectl apply '전에' 기록한다.
#   apply 는 원자적이지 않다(ConfigMap/SA/PVC 가 먼저 만들어지고 Deployment 가 실패할 수 있다).
#   부분 적용 상태에서 marker 가 없으면 cleanup 스크립트가 보호 대상(특히 상태 PVC)을 모른다.
#   내용은 사람이 읽고 추적할 수 있는 최소 정보만 남긴다(비밀값 없음).
DAILY_MARKER="${SCRIPT_DIR}/.daily-deployed"
{
    echo "apply_started_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "cluster=${DAILY_CLUSTER_NAME}"
    echo "region=${AWS_REGION}"
    echo "namespace=${DAILY_NAMESPACE}"
    echo "deployment=ai-daily"
    echo "service_account=${DAILY_SERVICE_ACCOUNT}"
    echo "state_pvc=ai-daily-state"
    echo "configmap=ai-daily-config"
    echo "image=${DAILY_IMAGE}"
    echo "config_hash=${CONFIG_HASH}"
    echo "snapshot_bucket=${SNAPSHOT_BUCKET}"
    echo "snapshot_prefix=${SNAPSHOT_PREFIX}"
    echo "targets=${DAILY_TARGETS}"
    echo "rollout=unknown"
} > "${DAILY_MARKER}"
echo "   배포 흔적 기록: ${DAILY_MARKER} (cleanup 보호용 — 수동 삭제 금지)"

kubectl apply -f "${RENDERED_MANIFEST}" || \
    die "kubectl apply 실패 — 일부 리소스만 생성되었을 수 있습니다.
  ${DAILY_MARKER} 가 보호 대상을 기록해 두었으니 kubectl get all,pvc,cm -n ${DAILY_NAMESPACE} 로 상태를 확인하세요."

# 기존 Pod 가 종료 유예(950s)를 모두 쓰는 경우까지 기다린다(Recreate 전략).
ROLLOUT_RC=0
kubectl rollout status deployment/ai-daily -n "${DAILY_NAMESPACE}" --timeout=1020s || ROLLOUT_RC=$?

# 롤아웃 결과를 marker 에 반영한 뒤, 실패면 반드시 0 이 아닌 코드로 끝낸다
# (상위 deploy.sh 가 성공으로 오인하면 일일 수집 공백이 드러나지 않는다).
sed -i "s/^rollout=unknown$/rollout=$([ "${ROLLOUT_RC}" -eq 0 ] && echo ok || echo failed)/" "${DAILY_MARKER}"
echo "rollout_checked_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "${DAILY_MARKER}"

if [ "${ROLLOUT_RC}" -ne 0 ]; then
    echo "" >&2
    echo "   진단: kubectl -n ${DAILY_NAMESPACE} describe deployment/ai-daily" >&2
    echo "         kubectl -n ${DAILY_NAMESPACE} logs deployment/ai-daily --tail=200" >&2
    echo "         kubectl -n ${DAILY_NAMESPACE} get pvc ai-daily-state  (바인딩 대기 여부)" >&2
    die "롤아웃이 완료되지 않았습니다(rollout status 종료코드 ${ROLLOUT_RC}).
  매니페스트는 적용되었고 marker(${DAILY_MARKER})에 rollout=failed 로 기록했습니다.
  일일 수집이 동작하지 않는 상태이므로 배포를 실패로 처리합니다
  (문제 해결 후 재실행하거나 docs/ai-daily-deployment_ko.md 의 롤백 절차를 따르십시오)."
fi
echo "   ✅ 롤아웃 완료 (rollout=ok)"

echo ""
echo "═══════════════════════════════════════════════════════════"
echo " ✅ DAILY 서비스 배포 완료"
echo ""
echo " 운영 메모:"
echo "   - replicas=1 + Recreate + RWO PVC + flock: 수평 확장/HPA 를 붙이지 마십시오(중복 실행)"
echo "   - 상태 PVC(ai-daily-state)는 삭제하지 마십시오(전날 비교 기준점·실행 이력)"
echo "   - 설정(ai-daily.yaml) 변경: 이 스크립트 재실행 = 통제된 재시작"
echo "   - 스냅샷: s3://${SNAPSHOT_BUCKET}/${SNAPSHOT_PREFIX}/ (SSE-KMS, 보존 삭제는 서비스가 수행)"
echo "   - 로그:   kubectl logs -n ${DAILY_NAMESPACE} deployment/ai-daily -f"
echo "   - 통지:   ${REPORT_TOPIC_ARN_CFG} 구독 확인"
echo "   - Tier 1 트리거와 독립입니다. 한쪽을 끄거나 롤백해도 다른 쪽에 영향이 없습니다."
echo "═══════════════════════════════════════════════════════════"
