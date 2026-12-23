#!/bin/bash
# =============================================================================
# deploy-grafana-dashboards.sh  (A6)
# grafana/dashboards/*.json (및 dashboards/*.json) 을 AMG에 API로 임포트/갱신한다.
# deploy.sh 전체 재배포 없이 대시보드만 추가/수정/삭제 반영할 때 사용.
#
# 사용법:
#   AMG_WORKSPACE_ID=g-xxxx AWS_REGION=ap-northeast-2 ./deploy-grafana-dashboards.sh
#   (또는 .generated/amg-workspace-id 파일에서 자동 로드)
#
# 원칙: 대시보드는 JSON을 SSOT로 관리(코드화). overwrite=true 로 재임포트하므로
#       패널 추가/삭제가 JSON 편집 → 이 스크립트 실행으로 반영된다.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AWS_REGION="${AWS_REGION:-ap-northeast-2}"
AMG_WORKSPACE_ID="${AMG_WORKSPACE_ID:-}"

# workspace id 자동 로드
if [[ -z "$AMG_WORKSPACE_ID" && -f "${SCRIPT_DIR}/.generated/amg-workspace-id" ]]; then
    AMG_WORKSPACE_ID="$(cat "${SCRIPT_DIR}/.generated/amg-workspace-id")"
fi
if [[ -z "$AMG_WORKSPACE_ID" ]]; then
    echo "ERROR: AMG_WORKSPACE_ID 미설정 (env 또는 .generated/amg-workspace-id 필요)"; exit 1
fi

AMG_ENDPOINT=$(aws grafana describe-workspace --workspace-id "$AMG_WORKSPACE_ID" \
    --region "$AWS_REGION" --query 'workspace.endpoint' --output text 2>/dev/null)
[[ -z "$AMG_ENDPOINT" || "$AMG_ENDPOINT" == "None" ]] && { echo "ERROR: AMG endpoint 조회 실패"; exit 1; }

# 임시 SA + 토큰 발급
SA_ID=$(aws grafana create-workspace-service-account \
    --workspace-id "$AMG_WORKSPACE_ID" --name "dash-deploy-$(date +%s)" \
    --grafana-role "ADMIN" --region "$AWS_REGION" \
    --query 'id' --output text 2>/dev/null) || true
[[ -z "$SA_ID" || "$SA_ID" == "None" ]] && { echo "ERROR: SA 생성 실패"; exit 1; }

# S-9: 스크립트 종료 시 임시 Service Account 정리 (SA 누적/한도 초과 방지)
#   SA 삭제 시 발급된 토큰도 함께 무효화된다.
cleanup_sa() {
    if [ -n "${SA_ID:-}" ] && [ "${SA_ID}" != "None" ]; then
        aws grafana delete-workspace-service-account \
            --workspace-id "$AMG_WORKSPACE_ID" \
            --service-account-id "$SA_ID" 2>/dev/null || true
    fi
}
trap cleanup_sa EXIT

TOKEN=$(aws grafana create-workspace-service-account-token \
    --workspace-id "$AMG_WORKSPACE_ID" --service-account-id "$SA_ID" \
    --name "dash-token-$(date +%s)" --seconds-to-live 3600 \
    --region "$AWS_REGION" --query 'serviceAccountToken.key' --output text 2>/dev/null) || true
[[ -z "$TOKEN" || "$TOKEN" == "None" ]] && { echo "ERROR: SA 토큰 발급 실패"; exit 1; }

# [DEP-046] 대시보드 JSON 의 datasource placeholder(${DS_PROMETHEUS} 등)를 실제 AMP(Prometheus)
#   datasource UID 로 치환해야 패널이 동작한다. 치환 없이 import 하면 'datasource not found' 가 된다.
#   Grafana API 로 prometheus 타입 datasource 의 uid 를 조회한다(없으면 경고 후 원본 그대로 import).
DS_UID=$(curl -s -H "Authorization: Bearer ${TOKEN}" \
    "https://${AMG_ENDPOINT}/api/datasources" 2>/dev/null \
    | jq -r '[.[] | select(.type=="prometheus")][0].uid // empty' 2>/dev/null)
if [[ -z "${DS_UID}" || "${DS_UID}" == "null" ]]; then
    # [DEP-046-fix] UID 치환 실패 시 placeholder(${DS_PROMETHEUS}) 가 남은 대시보드를 올리면
    #   모든 패널이 'datasource not found' 가 된다. 그런 대시보드를 import 하느니 명확히 중단한다.
    #   (의도적으로 원본 그대로 올리려면 AMG_ALLOW_PLACEHOLDER_DASHBOARDS=true 로 우회)
    if [[ "${AMG_ALLOW_PLACEHOLDER_DASHBOARDS:-false}" == "true" ]]; then
        echo "  WARN: prometheus datasource UID 미발견 — AMG_ALLOW_PLACEHOLDER_DASHBOARDS=true 이므로 원본 그대로 import(패널 비어 보일 수 있음)."
    else
        echo "ERROR: prometheus datasource UID 를 찾지 못했습니다. placeholder 대시보드 import 를 중단합니다." >&2
        echo "       AMG datasource(prometheus) 가 먼저 등록되었는지 확인하거나, 의도적이면 AMG_ALLOW_PLACEHOLDER_DASHBOARDS=true 로 재실행하세요." >&2
        exit 1
    fi
fi

imported=0
failed=0  # R7-CENT-022: HTTP/전송 실패 집계 → 하나라도 실패 시 nonzero 종료
for dash_dir in "${SCRIPT_DIR}/grafana/dashboards" "${SCRIPT_DIR}/dashboards"; do
    [[ -d "$dash_dir" ]] || continue
    for f in "$dash_dir"/*.json; do
        [[ -f "$f" ]] || continue
        title=$(jq -r '.title // "Untitled"' "$f" 2>/dev/null)
        # [DEP-046] import 전 datasource placeholder 를 실제 UID 로 치환(UID 를 못 찾았으면 원본 유지).
        src="$f"
        if [[ -n "${DS_UID}" && "${DS_UID}" != "null" ]]; then
            _tmp=$(mktemp)
            if sed -e "s/\${DS_PROMETHEUS}/${DS_UID}/g" \
                   -e "s/\"\${DS_PROMETHEUS}\"/\"${DS_UID}\"/g" "$f" \
                   | jq --arg uid "${DS_UID}" 'walk(if type=="object" and has("datasource") and (.datasource|type=="object") then .datasource.uid=$uid else . end)' > "$_tmp" 2>/dev/null && [[ -s "$_tmp" ]]; then
                src="$_tmp"
            fi
        fi
        payload=$(jq -n --slurpfile d "$src" '{dashboard: (($d[0] | if has("dashboard") then .dashboard else . end) + {id: null}), overwrite: true, folderId: 0}' 2>/dev/null)
        code=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
            "https://${AMG_ENDPOINT}/api/dashboards/db" \
            -H "Authorization: Bearer ${TOKEN}" -H "Content-Type: application/json" \
            -d "$payload" 2>/dev/null) || true
        if [[ "$code" == "200" ]]; then
            echo "  imported: ${title}"; imported=$((imported+1))
        else
            echo "  FAILED: ${title} (HTTP ${code})"
            failed=$((failed+1))
        fi
    done
done
echo "Dashboards imported: ${imported} (failed: ${failed})"
# R7-CENT-022: 임포트 실패가 있으면 비정상 종료(cleanup_sa trap 은 그대로 실행됨)
if [[ "${failed}" -gt 0 ]]; then
    echo "ERROR: ${failed} 개 대시보드 임포트 실패" >&2
    exit 1
fi
