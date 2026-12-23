#!/usr/bin/env bash
# 기본 포함 관리 UI/수동 AI 배포. 기존 인프라 재생성이나 DB 조치는 하지 않는다.
dbops_management_inputs() {
    export ENABLE_MANAGEMENT_CONSOLE="${ENABLE_MANAGEMENT_CONSOLE:-true}"
    if [[ "$ENABLE_MANAGEMENT_CONSOLE" != true ]]; then
        echo "ERROR: 중앙 관리 UI와 수동 AI는 기본 필수 구성입니다. 비활성 배포를 전체 완료로 처리하지 않습니다." >&2
        return 60
    fi
    export MANAGEMENT_SOURCE="${SCRIPT_DIR:?}"
    export MANAGEMENT_CONFIG="${MANAGEMENT_CONFIG:-${SCRIPT_DIR}/management.yaml}"
    if [[ ! -f "$MANAGEMENT_CONFIG" ]]; then
        echo "ERROR: 관리 UI/AI 배포 설정 없음: $MANAGEMENT_CONFIG" >&2
        echo "config/management.example.yaml을 management.yaml로 복사하고 계정·클러스터·AMP·모델을 지정하세요. Git에 비밀값을 저장하지 마세요." >&2
        return 20
    fi
    [[ -f "${SCRIPT_DIR}/scripts/deploy-management.sh" ]] || {
        echo "ERROR: 기본 관리 배포 스크립트가 없습니다." >&2; return 20;
    }
    dbops_management_forward_backend
}
# BACKEND-EKS-3: 상위 배포가 '이미 고른' 지표 백엔드와 식별자를 관리 콘솔 설치기로 전달만 한다.
#   · 선택 규칙은 상위(deploy.sh select_metrics_backend)에만 있다 — 여기서 다시 판정하지 않는다.
#   · BACKEND 가 없으면(상위 선택값을 전달하지 않는 개별 호출 경로) 아무것도 내보내지 않는다(추측 금지).
#   · 전달값은 Python 설치기에서 '대조 전용' 이다 — management.yaml 값을 덮어쓰지 않고,
#     다르면 배포를 멈춘다(config.yaml 과 management.yaml 이 갈린 상태로 배포되지 않게).
#   · Prometheus service/port 는 상위에 명시 변수가 없으므로 전달하지 않는다(차트 기본값을 사실로
#     단정하지 않는다). 네임스페이스만 전달한다.
dbops_management_forward_backend() {
    if [[ -z "${BACKEND:-}" ]]; then
        echo "INFO: 상위 배포의 지표 백엔드 선택값이 없어 management.yaml 설정을 그대로 씁니다(불일치 대조 없음)." >&2
        return 0
    fi
    export MANAGEMENT_METRICS_BACKEND="$BACKEND"
    if [[ "$BACKEND" == "eks" ]]; then
        [[ -n "${NAMESPACE:-}" ]] && export MANAGEMENT_EXPECT_PROMETHEUS_NAMESPACE="$NAMESPACE"
    else
        [[ -n "${AMP_WORKSPACE_ID:-}" ]] && export MANAGEMENT_EXPECT_AMP_WORKSPACE_ID="$AMP_WORKSPACE_ID"
    fi
    # 클러스터 이름도 대조한다 — 계정·리전·네임스페이스가 같아도 다른 클러스터의
    # management.yaml 로 배포되면 UI 가 다른 클러스터를 가리킨다.
    [[ -n "${EKS_CLUSTER_NAME:-}" ]] && export MANAGEMENT_EXPECT_EKS_CLUSTER_NAME="$EKS_CLUSTER_NAME"
    [[ -n "${AWS_ACCOUNT_ID:-}" ]] && export MANAGEMENT_EXPECT_ACCOUNT_ID="$AWS_ACCOUNT_ID"
    [[ -n "${AWS_REGION:-}" ]] && export MANAGEMENT_EXPECT_REGION="$AWS_REGION"
    [[ -n "${NAMESPACE:-}" ]] && export MANAGEMENT_EXPECT_NAMESPACE="$NAMESPACE"
    return 0
}
dbops_management_preflight() {
    dbops_management_inputs || return $?
    # 로컬 구성/번들 검증만 수행. 아직 생성되지 않은 AWS 리소스를 조회하지 않는다.
    # 신규 설치의 선언된 DEFERRED/미생성 이미지만 허용. 설정 오류·실제 실패·AI 미구성은 계속 중단.
    MANAGEMENT_OFFLINE=true MANAGEMENT_EXPECT_PENDING=true bash "${SCRIPT_DIR}/scripts/deploy-management.sh" plan
}
dbops_management_apply() {
    dbops_management_inputs || return $?
    # 별도 apply 확인을 유지한다. 상위 배포 동의만으로 추가 IAM 생성 등을 승인하지 않는다.
    MANAGEMENT_OFFLINE=false bash "${SCRIPT_DIR}/scripts/deploy-management.sh" apply || return $?
    MANAGEMENT_OFFLINE=false bash "${SCRIPT_DIR}/scripts/deploy-management.sh" status || return $?
    echo "관리 UI 배포·상태 확인 단계 종료. 실제 질문의 Bedrock 응답과 임계치 분석은 별도 검증 필요."
}
