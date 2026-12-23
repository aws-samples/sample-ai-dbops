#!/bin/bash
# ---------------------------------------------------------------------
# DBOps 중앙 관리 콘솔 + 수동 AI 진단 추가 배포 래퍼
# ---------------------------------------------------------------------
# 루트 훅(deploy.sh)에서 환경변수로 호출하거나 단독으로 실행한다. 기본 포함이므로
# ENABLE_MANAGEMENT_CONSOLE 의 기본값은 true 다(명시적으로 false 를 주면 건너뛴다).
#
#   MANAGEMENT_CONFIG=<management.yaml>     필수. 없으면 AWS 를 건드리기 전에 실패한다
#   MANAGEMENT_SOURCE=<스테이징 소스 루트>  기본: 이 스크립트의 상위 저장소 루트
#   MANAGEMENT_OFFLINE=true|false           true 면 aws/kubectl/docker/openssl 호출 0회
#   MANAGEMENT_ASSUME_YES=true|false        apply 확인 프롬프트 생략(상위에서 동의를 받은 경우만)
#   MANAGEMENT_IMAGE / MANAGEMENT_KUBECONFIG / MANAGEMENT_OUT_DIR
#   MANAGEMENT_CREATE_ECR / MANAGEMENT_CREATE_IAM / MANAGEMENT_CREATE_STORAGECLASS
#   MANAGEMENT_BUILD_IMAGE=true|false       apply 중 이미지 빌드/푸시
#   MANAGEMENT_ALLOW_NO_MODEL=true|false    모델 미선정 배포 허용(결과는 미완료 60)
#   MANAGEMENT_EKS_CLUSTER_NAME / MANAGEMENT_AMP_WORKSPACE_ID / MANAGEMENT_ROLE_ARN
#                                           신규 설치에서 config 의 DEFERRED 를 대체할 실제 값
#   MANAGEMENT_METRICS_BACKEND=managed|eks  상위 배포가 고른 지표 백엔드(대조 전용, 주입 아님)
#   MANAGEMENT_EXPECT_EKS_CLUSTER_NAME      상위 배포가 배포 중인 EKS 클러스터 이름(대조 전용)
#   MANAGEMENT_EXPECT_PROMETHEUS_NAMESPACE  eks 선택에서 상위 배포의 Prometheus 네임스페이스
#   MANAGEMENT_EXPECT_AMP_WORKSPACE_ID      managed 선택에서 상위 배포가 쓰는 AMP 워크스페이스 ID
#   MANAGEMENT_EXPECT_ACCOUNT_ID / _REGION / _NAMESPACE
#                                           상위 배포의 계정/리전/네임스페이스(대조 전용)
#                                           위 대조값이 management.yaml 과 다르면 exit 30 으로 멈춘다
#   MANAGEMENT_JSON=true|false              plan/status 를 JSON 으로 출력
#   MANAGEMENT_EXPECT_PENDING=true|false    plan 전용. DEFERRED/이미지 미생성처럼 '예상된 미준비'
#                                           만 남은 계획을 exit 0 으로 받는다(완료가 아님 —
#                                           출력의 pending / ready_for_apply:false 를 확인).
#
# 종료코드: 0 완료 / 10 게이트 off / 20 사전점검·미준비 / 30 설정 무효
#           40 운영자 중단 / 50 외부 명령 실패 / 60 배포됐지만 수동 AI 진단 미완료
# 이 스크립트는 Namespace/EKS/AMP/RDS 를 만들지 않는다(ECR·IAM·StorageClass 는 명시 플래그만).
# ---------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# 배치 두 가지를 모두 지원한다(루트 훅은 <repo>/scripts/deploy-management.sh 를 호출한다):
#   1) 이 스크립트 옆의 lib/            → deploy-patch/scripts/lib/... 또는 <repo>/scripts/lib/...
#   2) deploy-patch/ 를 저장소에 통째로 복사한 경우
# MANAGEMENT_DEPLOY_PY 로 직접 지정할 수도 있다.
DEPLOY_PY="${MANAGEMENT_DEPLOY_PY:-}"
if [ -z "${DEPLOY_PY}" ]; then
    for candidate in \
        "${SCRIPT_DIR}/lib/dbops_management/deploy.py" \
        "${PATCH_DIR}/deploy-patch/scripts/lib/dbops_management/deploy.py" \
        "${PATCH_DIR}/scripts/lib/dbops_management/deploy.py"; do
        if [ -f "${candidate}" ]; then DEPLOY_PY="${candidate}"; break; fi
    done
fi

die() { echo "ERROR: $*" >&2; exit 30; }

COMMAND="${1:-plan}"
shift || true
case "${COMMAND}" in
    plan|apply|status|render|build-image|diagnose-now) ;;
    *) die "지원하지 않는 명령: ${COMMAND} (plan|apply|status|render|build-image|diagnose-now)";;
esac

if [ "${ENABLE_MANAGEMENT_CONSOLE:-true}" != "true" ]; then
    echo "INFO: ENABLE_MANAGEMENT_CONSOLE=false 이므로 중앙 관리 콘솔 배포를 건너뜁니다."
    exit 10
fi

command -v python3 >/dev/null 2>&1 || die "python3 가 필요합니다(3.12 권장)."
python3 -c "import yaml" 2>/dev/null || die "python3 에 PyYAML 이 필요합니다: python3 -m pip install pyyaml"
[ -n "${DEPLOY_PY}" ] && [ -f "${DEPLOY_PY}" ] || die "배포 도구(deploy.py)를 찾을 수 없습니다.
  scripts/lib/dbops_management/ 를 이 스크립트와 함께 복사했는지 확인하거나 MANAGEMENT_DEPLOY_PY 로 경로를 지정하세요."

CONFIG_PATH="${MANAGEMENT_CONFIG:-}"
[ -n "${CONFIG_PATH}" ] || die "MANAGEMENT_CONFIG 가 필요합니다(예: <repo>/management.yaml). 기본값을 추측하지 않습니다."
[ -f "${CONFIG_PATH}" ] || die "MANAGEMENT_CONFIG 파일이 없습니다: ${CONFIG_PATH}
  신규 설치라면 deploy-patch/config/management.example.yaml 를 복사해 계정/리전/네임스페이스/클러스터/AMP/모델을 채우세요.
  (AWS 리소스를 건드리기 전에 중단했습니다.)"

ARGS=("${COMMAND}" "--config" "${CONFIG_PATH}")
[ -n "${MANAGEMENT_SOURCE:-}" ] && ARGS+=("--source" "${MANAGEMENT_SOURCE}")
[ "${MANAGEMENT_OFFLINE:-false}" = "true" ] && ARGS+=("--offline")
[ "${MANAGEMENT_ASSUME_YES:-false}" = "true" ] && ARGS+=("--yes")
[ -n "${MANAGEMENT_IMAGE:-}" ] && ARGS+=("--image" "${MANAGEMENT_IMAGE}")
[ -n "${MANAGEMENT_KUBECONFIG:-}" ] && ARGS+=("--kubeconfig" "${MANAGEMENT_KUBECONFIG}")
[ -n "${MANAGEMENT_OUT_DIR:-}" ] && ARGS+=("--out-dir" "${MANAGEMENT_OUT_DIR}")
[ "${MANAGEMENT_CREATE_ECR:-false}" = "true" ] && ARGS+=("--create-ecr")
[ "${MANAGEMENT_CREATE_IAM:-false}" = "true" ] && ARGS+=("--create-iam")
[ "${MANAGEMENT_CREATE_STORAGECLASS:-false}" = "true" ] && ARGS+=("--create-storageclass")
[ "${MANAGEMENT_BUILD_IMAGE:-false}" = "true" ] && ARGS+=("--build-image")
[ "${MANAGEMENT_ALLOW_NO_MODEL:-false}" = "true" ] && ARGS+=("--allow-no-model")
[ -n "${MANAGEMENT_EKS_CLUSTER_NAME:-}" ] && ARGS+=("--eks-cluster-name" "${MANAGEMENT_EKS_CLUSTER_NAME}")
[ -n "${MANAGEMENT_AMP_WORKSPACE_ID:-}" ] && ARGS+=("--amp-workspace-id" "${MANAGEMENT_AMP_WORKSPACE_ID}")
[ -n "${MANAGEMENT_ROLE_ARN:-}" ] && ARGS+=("--role-arn" "${MANAGEMENT_ROLE_ARN}")
# BACKEND-EKS-3: 상위 배포(deploy.sh)가 고른 선택·식별자를 '대조 전용' 인자로 넘긴다.
# 값을 주입하지 않는다 — management.yaml 과 다르면 설치기가 exit 30 으로 멈춘다.
[ -n "${MANAGEMENT_METRICS_BACKEND:-}" ] && ARGS+=("--metrics-backend" "${MANAGEMENT_METRICS_BACKEND}")
[ -n "${MANAGEMENT_EXPECT_EKS_CLUSTER_NAME:-}" ] && ARGS+=("--expect-eks-cluster-name" "${MANAGEMENT_EXPECT_EKS_CLUSTER_NAME}")
[ -n "${MANAGEMENT_EXPECT_PROMETHEUS_NAMESPACE:-}" ] && ARGS+=("--expect-prometheus-namespace" "${MANAGEMENT_EXPECT_PROMETHEUS_NAMESPACE}")
[ -n "${MANAGEMENT_EXPECT_AMP_WORKSPACE_ID:-}" ] && ARGS+=("--expect-amp-workspace-id" "${MANAGEMENT_EXPECT_AMP_WORKSPACE_ID}")
[ -n "${MANAGEMENT_EXPECT_ACCOUNT_ID:-}" ] && ARGS+=("--expect-account-id" "${MANAGEMENT_EXPECT_ACCOUNT_ID}")
[ -n "${MANAGEMENT_EXPECT_REGION:-}" ] && ARGS+=("--expect-region" "${MANAGEMENT_EXPECT_REGION}")
[ -n "${MANAGEMENT_EXPECT_NAMESPACE:-}" ] && ARGS+=("--expect-namespace" "${MANAGEMENT_EXPECT_NAMESPACE}")
[ "${MANAGEMENT_JSON:-false}" = "true" ] && ARGS+=("--json")
EXPECT_PENDING="${MANAGEMENT_EXPECT_PENDING:-false}"
if [ "${EXPECT_PENDING}" = "true" ]; then
    [ "${COMMAND}" = "plan" ] || die "MANAGEMENT_EXPECT_PENDING=true 는 plan 에서만 쓸 수 있습니다(요청: ${COMMAND})."
    ARGS+=("--expect-pending")
fi
ARGS+=("$@")

echo "=========================================================="
echo " DBOps 중앙 관리 콘솔 추가 배포 - ${COMMAND}"
echo " config : ${CONFIG_PATH}"
echo " tool   : ${DEPLOY_PY}"
echo " offline: ${MANAGEMENT_OFFLINE:-false}   assume-yes: ${MANAGEMENT_ASSUME_YES:-false}"
echo "=========================================================="

PENDING_ONLY=false
if [ "${EXPECT_PENDING}" = "true" ]; then
    # pending 여부를 사람 눈이 아니라 출력으로 판정한다(완료 오인 방지).
    RUN_LOG="$(mktemp "${TMPDIR:-/tmp}/dbops-management-plan.XXXXXX")" || die "임시 파일을 만들 수 없습니다."
    python3 "${DEPLOY_PY}" "${ARGS[@]}" 2>&1 | tee "${RUN_LOG}"
    RC=${PIPESTATUS[0]}
    if grep -Fq "ready_for_apply: false" "${RUN_LOG}" || grep -Fq '"ready_for_apply": false' "${RUN_LOG}"; then
        PENDING_ONLY=true
    fi
    rm -f "${RUN_LOG}"
else
    python3 "${DEPLOY_PY}" "${ARGS[@]}"
    RC=$?
fi

case "${RC}" in
    0)  if [ "${PENDING_ONLY}" = "true" ]; then
            echo "RESULT: 미준비 항목만 남음 - plan 은 통과했지만 '완료' 가 아닙니다(ready_for_apply=false, 위 pending 목록 확인)." >&2
        else
            echo "RESULT: 완료 (${COMMAND})"
        fi;;
    10) echo "RESULT: 건너뜀";;
    20) echo "RESULT: 사전점검 실패 또는 미준비 - 위의 누락 항목을 해결하세요." >&2;;
    30) echo "RESULT: 설정 무효 - management.yaml 을 고치세요." >&2;;
    40) echo "RESULT: 운영자가 적용을 중단했습니다(변경 없음)." >&2;;
    50) echo "RESULT: 외부 명령 실패(aws/kubectl/docker) - 위 출력 확인" >&2;;
    60) echo "RESULT: 배포됐지만 수동 AI 진단 미완료 - '완료' 로 집계하지 마세요." >&2;;
    *)  echo "RESULT: 알 수 없는 종료코드 ${RC}" >&2;;
esac
exit "${RC}"
