#!/usr/bin/env bash
# =============================================================================
# Application Signals 애드온 모듈: 앱 클러스터마다 앱 계측(CloudWatch Observability add-on) 설치
# Application Signals add-on module: install app instrumentation on each application EKS cluster
# =============================================================================
#
# 기본 파이프라인(deploy.sh)과 따로 실행하는 선택 모듈이다. deploy.sh·cleanup.sh는 이 모듈을 부르지 않는다.
# A standalone optional module; deploy.sh / cleanup.sh do not call it.
#
#   ./deploy.sh                                   # 1) 기본 파이프라인 (그대로)
#   ./app-signals/deploy-app-signals.sh [--dry-run] [클러스터 ...]   # 2) 이 모듈
#   ./app-signals/cleanup-app-signals.sh [--dry-run]                # 정리 (표시 파일이 있는 클러스터 전부)
#
# 대상 클러스터: 인자 → APP_SIGNALS_CLUSTERS(공백 구분) → config.yaml eks.cluster_name
# 기본값은 config.yaml(project_name, aws_region)에서 읽고, 환경 변수로 바꿀 수 있다:
#   PROJECT_NAME  AWS_REGION  ADDON_VERSION  CONTAINER_LOGS=false  TRANSACTION_SEARCH=false  SPAN_INDEXING_PERCENT=1
# 클러스터 하나가 실패해도 다음 클러스터를 계속하고, 하나라도 실패하면 종료 코드 1.
# 그다음 계측할 워크로드에 주석(instrumentation.opentelemetry.io/inject-python 등)을 붙이고 재시작한다 (README).
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${HERE}/.." && pwd)"
CONFIG_FILE="${CONFIG_FILE:-${REPO_ROOT}/config.yaml}"

DRY=()
CLUSTERS=()
for a in "$@"; do
    case "$a" in
        --dry-run) DRY=(--dry-run) ;;
        -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
        -*) echo "알 수 없는 옵션: $a" >&2; exit 2 ;;
        *) CLUSTERS+=("$a") ;;
    esac
done

cfg() {  # cfg <yq 경로> : config.yaml 값 (yq·파일이 없거나 값이 null 이면 빈 문자열)
    [ -f "$CONFIG_FILE" ] && command -v yq >/dev/null || return 0
    local v
    v="$(yq "$1 // \"\"" "$CONFIG_FILE" 2>/dev/null || true)"
    [ "$v" = "null" ] || printf '%s' "$v"
}
PROJECT_NAME="${PROJECT_NAME:-$(cfg .project_name)}"
AWS_REGION="${AWS_REGION:-$(cfg .aws_region)}"
: "${PROJECT_NAME:?PROJECT_NAME 또는 config.yaml project_name이 필요합니다}"
: "${AWS_REGION:?AWS_REGION 또는 config.yaml aws_region이 필요합니다}"
if [ ${#CLUSTERS[@]} -eq 0 ]; then
    if [ -n "${APP_SIGNALS_CLUSTERS:-}" ]; then
        read -r -a CLUSTERS <<<"$APP_SIGNALS_CLUSTERS"
    else
        c="$(cfg .eks.cluster_name)"
        [ -n "$c" ] && CLUSTERS=("$c")
    fi
fi
[ ${#CLUSTERS[@]} -gt 0 ] || { echo "대상 클러스터가 없습니다 (인자, APP_SIGNALS_CLUSTERS 또는 config.yaml eks.cluster_name)" >&2; exit 2; }

failed=()
for c in "${CLUSTERS[@]}"; do
    echo -e "\033[0;34m[app-signals]\033[0m cluster: ${c}"
    if ! CLUSTER_NAME="$c" AWS_REGION="$AWS_REGION" PROJECT_NAME="$PROJECT_NAME" GENERATED_DIR="${REPO_ROOT}/.generated" \
            "${HERE}/enable-app-signals.sh" ${DRY[@]+"${DRY[@]}"}; then
        failed+=("$c")
        echo -e "\033[1;33m[app-signals] WARN\033[0m ${c} 실패 — 다음 클러스터를 계속합니다" >&2
    fi
done
if [ ${#failed[@]} -gt 0 ]; then
    echo "Application Signals not enabled on / 실패한 클러스터: ${failed[*]}" >&2
    exit 1
fi
echo "Application Signals enabled on ${CLUSTERS[*]} — RCA: python3 app-signals/rca/rca.py --help"
