#!/usr/bin/env bash
# =============================================================================
# check-status.sh
# 모니터링 플랫폼의 전체 배포 상태를 확인합니다.
# EKS, Pod, Prometheus, AMP, 알림 상태를 한눈에 파악할 수 있습니다.
# =============================================================================
set -euo pipefail

# -----------------------------------------------------------------------------
# 색상 정의 (Color definitions)
# -----------------------------------------------------------------------------
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color
BOLD='\033[1m'

# -----------------------------------------------------------------------------
# 설정 (Configuration)
# -----------------------------------------------------------------------------
CONFIG_FILE="${1:-./config.yaml}"
NAMESPACE="${MONITORING_NAMESPACE:-db-monitoring}"
CLUSTER_NAME=""
REGION=""
AMP_WORKSPACE_ID=""

# -----------------------------------------------------------------------------
# 초기화 (Initialize from config)
# -----------------------------------------------------------------------------
init_config() {
    if [[ -f "$CONFIG_FILE" ]] && command -v yq &>/dev/null; then
        CLUSTER_NAME=$(yq eval '.eks.cluster_name // ""' "$CONFIG_FILE" 2>/dev/null)
        REGION=$(yq eval '.aws_region // ""' "$CONFIG_FILE" 2>/dev/null)
        AMP_WORKSPACE_ID=$(yq eval '.amp.existing_workspace_id // ""' "$CONFIG_FILE" 2>/dev/null)
    fi

    # 환경변수로 오버라이드 가능
    CLUSTER_NAME="${EKS_CLUSTER_NAME:-$CLUSTER_NAME}"
    REGION="${AWS_REGION:-$REGION}"
    AMP_WORKSPACE_ID="${AMP_WORKSPACE_ID:-}"
}

# -----------------------------------------------------------------------------
# 유틸리티 (Utilities)
# -----------------------------------------------------------------------------
section_header() {
    echo ""
    echo -e "${BLUE}┌──────────────────────────────────────────────────────────────┐${NC}"
    echo -e "${BLUE}│${NC} ${BOLD}$1${NC}"
    echo -e "${BLUE}└──────────────────────────────────────────────────────────────┘${NC}"
}

status_icon() {
    case "$1" in
        ok|active|running|healthy) echo -e "${GREEN}●${NC}" ;;
        warning|pending|unknown)   echo -e "${YELLOW}●${NC}" ;;
        error|failed|down)         echo -e "${RED}●${NC}" ;;
        *)                         echo -e "${CYAN}○${NC}" ;;
    esac
}

# =============================================================================
# 1. EKS 클러스터 상태 (EKS Cluster Status)
# =============================================================================
check_eks_cluster() {
    section_header "📦 EKS 클러스터 상태"

    if [[ -z "$CLUSTER_NAME" ]]; then
        echo -e "  ${YELLOW}클러스터 이름이 설정되지 않음${NC}"
        return
    fi

    echo -e "  클러스터: ${BOLD}${CLUSTER_NAME}${NC}"
    echo -e "  리전:    ${REGION}"
    echo ""

    # 클러스터 상태 조회
    local cluster_status
    cluster_status=$(aws eks describe-cluster \
        --name "$CLUSTER_NAME" \
        --region "$REGION" \
        --query 'cluster.status' \
        --output text 2>/dev/null) || cluster_status="ERROR"

    local cluster_version
    cluster_version=$(aws eks describe-cluster \
        --name "$CLUSTER_NAME" \
        --region "$REGION" \
        --query 'cluster.version' \
        --output text 2>/dev/null) || cluster_version="N/A"

    local cluster_endpoint
    cluster_endpoint=$(aws eks describe-cluster \
        --name "$CLUSTER_NAME" \
        --region "$REGION" \
        --query 'cluster.endpoint' \
        --output text 2>/dev/null) || cluster_endpoint="N/A"

    case "$cluster_status" in
        ACTIVE)  echo -e "  상태: $(status_icon ok) ${GREEN}ACTIVE${NC}" ;;
        CREATING) echo -e "  상태: $(status_icon pending) ${YELLOW}CREATING${NC}" ;;
        *)       echo -e "  상태: $(status_icon error) ${RED}${cluster_status}${NC}" ;;
    esac

    echo -e "  버전: ${cluster_version}"
    echo -e "  엔드포인트: ${cluster_endpoint:0:60}..."

    # 노드 그룹 상태
    echo ""
    echo -e "  ${BOLD}노드 그룹:${NC}"
    local nodegroups
    nodegroups=$(aws eks list-nodegroups \
        --cluster-name "$CLUSTER_NAME" \
        --region "$REGION" \
        --query 'nodegroups[]' \
        --output text 2>/dev/null) || nodegroups=""

    if [[ -n "$nodegroups" ]]; then
        for ng in $nodegroups; do
            local ng_status
            ng_status=$(aws eks describe-nodegroup \
                --cluster-name "$CLUSTER_NAME" \
                --nodegroup-name "$ng" \
                --region "$REGION" \
                --query 'nodegroup.status' \
                --output text 2>/dev/null) || ng_status="UNKNOWN"

            local ng_desired
            ng_desired=$(aws eks describe-nodegroup \
                --cluster-name "$CLUSTER_NAME" \
                --nodegroup-name "$ng" \
                --region "$REGION" \
                --query 'nodegroup.scalingConfig.desiredSize' \
                --output text 2>/dev/null) || ng_desired="?"

            case "$ng_status" in
                ACTIVE) echo -e "    $(status_icon ok) ${ng} (${ng_status}, nodes: ${ng_desired})" ;;
                *)      echo -e "    $(status_icon warning) ${ng} (${ng_status}, nodes: ${ng_desired})" ;;
            esac
        done
    else
        echo -e "    ${YELLOW}노드 그룹 없음${NC}"
    fi
}

# =============================================================================
# 2. Pod 상태 (Pod Status in observability namespace)
# =============================================================================
check_pod_status() {
    section_header "🐳 Pod 상태 (namespace: ${NAMESPACE})"

    # kubectl 연결 확인
    if ! kubectl cluster-info &>/dev/null; then
        echo -e "  ${RED}kubectl 연결 실패 - kubeconfig를 확인하세요${NC}"
        echo -e "  ${CYAN}실행: aws eks update-kubeconfig --name ${CLUSTER_NAME} --region ${REGION}${NC}"
        return
    fi

    echo ""
    echo -e "  ${BOLD}NAME                                      READY   STATUS    RESTARTS   AGE${NC}"

    # Pod 목록 조회 (컬러 출력)
    kubectl get pods -n "$NAMESPACE" --no-headers 2>/dev/null | while read -r line; do
        local pod_status
        pod_status=$(echo "$line" | awk '{print $3}')
        case "$pod_status" in
            Running)    echo -e "  ${GREEN}${line}${NC}" ;;
            Pending)    echo -e "  ${YELLOW}${line}${NC}" ;;
            Completed)  echo -e "  ${CYAN}${line}${NC}" ;;
            *)          echo -e "  ${RED}${line}${NC}" ;;
        esac
    done

    # 요약
    echo ""
    local total running pending failed
    total=$(kubectl get pods -n "$NAMESPACE" --no-headers 2>/dev/null | wc -l)
    running=$(kubectl get pods -n "$NAMESPACE" --no-headers 2>/dev/null | grep -c "Running" || true)
    pending=$(kubectl get pods -n "$NAMESPACE" --no-headers 2>/dev/null | grep -c "Pending" || true)
    failed=$(kubectl get pods -n "$NAMESPACE" --no-headers 2>/dev/null | grep -cE "Error|CrashLoopBackOff|ImagePullBackOff" || true)

    echo -e "  요약: 전체 ${total} | $(status_icon ok) Running ${running} | $(status_icon pending) Pending ${pending} | $(status_icon error) Failed ${failed}"

    # CrashLoopBackOff Pod 상세
    if [[ $failed -gt 0 ]]; then
        echo ""
        echo -e "  ${RED}⚠ 문제 있는 Pod:${NC}"
        kubectl get pods -n "$NAMESPACE" --no-headers 2>/dev/null | grep -E "Error|CrashLoopBackOff|ImagePullBackOff" | while read -r line; do
            local pod_name
            pod_name=$(echo "$line" | awk '{print $1}')
            echo -e "    ${RED}• ${pod_name}${NC}"
            echo -e "      마지막 로그:"
            kubectl logs --tail=3 -n "$NAMESPACE" "$pod_name" 2>/dev/null | sed 's/^/      /'
        done
    fi
}

# =============================================================================
# 3. Prometheus 타겟 상태 (Prometheus Targets)
# =============================================================================
check_prometheus_targets() {
    section_header "🎯 Prometheus 타겟 상태"

    # Prometheus pod에서 타겟 API 호출
    local prom_pod
    prom_pod=$(kubectl get pods -n "$NAMESPACE" -l "app.kubernetes.io/name=prometheus" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null) || prom_pod=""

    if [[ -z "$prom_pod" ]]; then
        # kube-prometheus-stack 사용 시 다른 레이블
        prom_pod=$(kubectl get pods -n "$NAMESPACE" -l "app=prometheus" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null) || prom_pod=""
    fi

    if [[ -z "$prom_pod" ]]; then
        echo -e "  ${YELLOW}Prometheus Pod를 찾을 수 없습니다${NC}"
        echo -e "  ${CYAN}namespace '${NAMESPACE}'에 Prometheus가 배포되어 있는지 확인하세요${NC}"
        return
    fi

    echo -e "  Prometheus Pod: ${prom_pod}"
    echo ""

    # 타겟 상태 조회
    local targets_json
    targets_json=$(kubectl exec -n "$NAMESPACE" "$prom_pod" -c prometheus -- \
        wget -qO- http://localhost:9090/api/v1/targets 2>/dev/null) || targets_json=""

    if [[ -z "$targets_json" ]]; then
        echo -e "  ${YELLOW}타겟 정보를 가져올 수 없습니다${NC}"
        return
    fi

    # 타겟 상태 파싱
    local up_count down_count unknown_count
    up_count=$(echo "$targets_json" | python3 -c "
import sys, json
data = json.load(sys.stdin)
targets = data.get('data', {}).get('activeTargets', [])
print(sum(1 for t in targets if t.get('health') == 'up'))
" 2>/dev/null) || up_count="?"

    down_count=$(echo "$targets_json" | python3 -c "
import sys, json
data = json.load(sys.stdin)
targets = data.get('data', {}).get('activeTargets', [])
print(sum(1 for t in targets if t.get('health') == 'down'))
" 2>/dev/null) || down_count="?"

    echo -e "  $(status_icon ok) UP:   ${up_count}"
    echo -e "  $(status_icon error) DOWN: ${down_count}"

    # DOWN 타겟 상세
    if [[ "$down_count" != "0" && "$down_count" != "?" ]]; then
        echo ""
        echo -e "  ${RED}DOWN 타겟 상세:${NC}"
        echo "$targets_json" | python3 -c "
import sys, json
data = json.load(sys.stdin)
targets = data.get('data', {}).get('activeTargets', [])
for t in targets:
    if t.get('health') == 'down':
        job = t.get('labels', {}).get('job', 'unknown')
        instance = t.get('labels', {}).get('instance', 'unknown')
        error = t.get('lastError', 'N/A')
        print(f'    • [{job}] {instance}')
        print(f'      오류: {error}')
" 2>/dev/null
    fi
}

# =============================================================================
# 4. AMP 워크스페이스 상태 (Amazon Managed Prometheus)
# =============================================================================
check_amp_status() {
    section_header "📊 AMP (Amazon Managed Prometheus) 상태"

    if [[ -z "$AMP_WORKSPACE_ID" ]]; then
        # 워크스페이스 자동 탐색
        AMP_WORKSPACE_ID=$(aws amp list-workspaces \
            --region "$REGION" \
            --query 'workspaces[0].workspaceId' \
            --output text 2>/dev/null) || AMP_WORKSPACE_ID=""
    fi

    if [[ -z "$AMP_WORKSPACE_ID" || "$AMP_WORKSPACE_ID" == "None" ]]; then
        echo -e "  ${YELLOW}AMP 워크스페이스를 찾을 수 없습니다${NC}"
        echo -e "  ${CYAN}infrastructure/amp-workspace.yaml을 배포하세요${NC}"
        return
    fi

    echo -e "  워크스페이스 ID: ${AMP_WORKSPACE_ID}"

    # 워크스페이스 상태
    local amp_status amp_alias amp_endpoint
    amp_status=$(aws amp describe-workspace \
        --workspace-id "$AMP_WORKSPACE_ID" \
        --region "$REGION" \
        --query 'workspace.status.statusCode' \
        --output text 2>/dev/null) || amp_status="ERROR"

    amp_alias=$(aws amp describe-workspace \
        --workspace-id "$AMP_WORKSPACE_ID" \
        --region "$REGION" \
        --query 'workspace.alias' \
        --output text 2>/dev/null) || amp_alias="N/A"

    amp_endpoint=$(aws amp describe-workspace \
        --workspace-id "$AMP_WORKSPACE_ID" \
        --region "$REGION" \
        --query 'workspace.prometheusEndpoint' \
        --output text 2>/dev/null) || amp_endpoint="N/A"

    case "$amp_status" in
        ACTIVE)   echo -e "  상태: $(status_icon ok) ${GREEN}ACTIVE${NC}" ;;
        CREATING) echo -e "  상태: $(status_icon pending) ${YELLOW}CREATING${NC}" ;;
        *)        echo -e "  상태: $(status_icon error) ${RED}${amp_status}${NC}" ;;
    esac

    echo -e "  별칭: ${amp_alias}"
    echo -e "  엔드포인트: ${amp_endpoint:0:70}..."
}

# =============================================================================
# 5. 최근 알림 확인 (Recent Alerts)
# =============================================================================
check_recent_alerts() {
    section_header "🔔 최근 알림 (Alerts)"

    # Alertmanager Pod 탐색
    local am_pod
    am_pod=$(kubectl get pods -n "$NAMESPACE" -l "app.kubernetes.io/name=alertmanager" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null) || am_pod=""

    if [[ -z "$am_pod" ]]; then
        am_pod=$(kubectl get pods -n "$NAMESPACE" -l "app=alertmanager" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null) || am_pod=""
    fi

    if [[ -z "$am_pod" ]]; then
        echo -e "  ${YELLOW}Alertmanager Pod를 찾을 수 없습니다${NC}"
        return
    fi

    # 활성 알림 조회
    local alerts_json
    alerts_json=$(kubectl exec -n "$NAMESPACE" "$am_pod" -- \
        wget -qO- http://localhost:9093/api/v2/alerts 2>/dev/null) || alerts_json="[]"

    local alert_count
    alert_count=$(echo "$alerts_json" | python3 -c "
import sys, json
data = json.load(sys.stdin)
print(len(data))
" 2>/dev/null) || alert_count="0"

    if [[ "$alert_count" == "0" ]]; then
        echo -e "  $(status_icon ok) ${GREEN}활성 알림 없음 - 모든 것이 정상입니다!${NC}"
    else
        echo -e "  $(status_icon warning) ${YELLOW}활성 알림: ${alert_count}개${NC}"
        echo ""

        echo "$alerts_json" | python3 -c "
import sys, json
data = json.load(sys.stdin)
for alert in data[:10]:  # 최대 10개
    labels = alert.get('labels', {})
    annotations = alert.get('annotations', {})
    severity = labels.get('severity', 'unknown')
    alertname = labels.get('alertname', 'unknown')
    summary = annotations.get('summary', annotations.get('description', 'N/A'))

    icon = '🔴' if severity == 'critical' else '🟡' if severity == 'warning' else '⚪'
    print(f'  {icon} [{severity.upper()}] {alertname}')
    print(f'     {summary[:80]}')
    print()

if len(data) > 10:
    print(f'  ... 외 {len(data) - 10}개 더')
" 2>/dev/null
    fi
}

# =============================================================================
# 메인 실행 (Main)
# =============================================================================
echo -e "${BOLD}"
echo "  ╔══════════════════════════════════════════════════════════╗"
echo "  ║     DB 모니터링 플랫폼 - 상태 점검                      ║"
echo "  ╚══════════════════════════════════════════════════════════╝"
echo -e "${NC}"

init_config

echo -e "  설정 파일: ${CONFIG_FILE}"
echo -e "  클러스터:  ${CLUSTER_NAME:-미설정}"
echo -e "  리전:      ${REGION:-미설정}"
echo -e "  네임스페이스: ${NAMESPACE}"

check_eks_cluster
check_pod_status
check_prometheus_targets
check_amp_status
check_recent_alerts

# 최종 요약
section_header "📋 상태 점검 완료"
echo -e "  시각: $(date '+%Y-%m-%d %H:%M:%S %Z')"
echo -e "  전체 상태를 확인했습니다. 문제가 있으면 위의 상세 정보를 참고하세요."
echo ""
