#!/usr/bin/env bash
# =============================================================================
# deploy-custom-metrics.sh — Tiered Custom Metrics Deployment Script
# deploy-custom-metrics.sh — 티어링 커스텀 메트릭 배포 스크립트
# =============================================================================
# Manages ConfigMaps and Exporter deployments for the tiered monitoring system.
# 티어링 모니터링 시스템의 ConfigMap과 Exporter 배포를 관리합니다.
#
# Commands / 명령:
#   apply                    Deploy all ConfigMaps and patch exporters
#                            모든 ConfigMap 배포 및 Exporter 패치
#   status                   Show table of instances with grade/tier info
#                            인스턴스별 등급/티어 정보 테이블 표시
#   update --tier <name>     Update specific tier ConfigMap + rolling restart
#                            특정 티어 ConfigMap 업데이트 + 롤링 재시작
#   set-grade <inst> <grade> Change instance grade and re-apply mounts
#                            인스턴스 등급 변경 및 마운트 재적용
#   restart [--canary]       Restart exporters (canary first if --canary)
#                            Exporter 재시작 (--canary면 카나리 먼저)
#
# Prerequisites / 사전 요구사항:
#   - kubectl configured with target cluster
#   - yq (https://github.com/mikefarah/yq) or python3 with PyYAML
#
# Usage / 사용법:
#   ./scripts/deploy-custom-metrics.sh apply
#   ./scripts/deploy-custom-metrics.sh status
#   ./scripts/deploy-custom-metrics.sh update --tier realtime
#   ./scripts/deploy-custom-metrics.sh set-grade prod-mysql-01 gold
# =============================================================================

set -euo pipefail

# ─────────────────────────────────────────────────────────────────────────────
# Color output helpers / 컬러 출력 헬퍼
# ─────────────────────────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

log_info()  { echo -e "${BLUE}[INFO]${NC} $*"; }
log_ok()    { echo -e "${GREEN}[OK]${NC} $*"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error() { echo -e "${RED}[ERROR]${NC} $*"; }

# ─────────────────────────────────────────────────────────────────────────────
# Configuration / 설정
# ─────────────────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CONFIG_FILE="${REPO_ROOT}/custom-metrics/monitoring-config.yaml"
CUSTOM_METRICS_DIR="${REPO_ROOT}/custom-metrics"

# Supported engines / 지원 엔진
ENGINES=(mysql postgresql sqlserver oracle redis)
# Supported tiers / 지원 티어
TIERS=(realtime standard deep)
# Supported grades / 지원 등급
GRADES=(gold silver bronze none)

# ─────────────────────────────────────────────────────────────────────────────
# Interval helpers — 3단계 수집 주기 (초/분/시간) 계산 및 검증
# ─────────────────────────────────────────────────────────────────────────────
# tier의 interval 값을 초(seconds)로 환산. Prometheus scrape_interval,
# exporter cache_seconds/min_interval 주입에 사용.
# 두 번째 인자(engine)가 있으면 engine_tiers.<engine>.<tier> 덮어쓰기를 우선한다(같은 tier 단위).
tier_interval_seconds() {
    local tier="$1" engine="${2:-}"
    local val unit ov
    val=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.interval")
    unit=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.unit")
    if [[ -n "${engine}" ]]; then
        ov=$(yaml_get "${CONFIG_FILE}" ".engine_tiers.${engine}.${tier}" 2>/dev/null || true)
        if [[ "${ov}" =~ ^[0-9]+$ ]]; then val="${ov}"; fi
    fi
    case "${unit}" in
        seconds) echo "${val}" ;;
        minutes) echo "$(( val * 60 ))" ;;
        hours)   echo "$(( val * 3600 ))" ;;
        *) log_error "Unknown unit for tier ${tier}: ${unit}"; return 1 ;;
    esac
}

# Prometheus 형식 문자열 (예: 10s, 5m, 6h)
tier_interval_prom() {
    local tier="$1"
    local val unit
    val=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.interval")
    unit=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.unit")
    case "${unit}" in
        seconds) echo "${val}s" ;;
        minutes) echo "${val}m" ;;
        hours)   echo "${val}h" ;;
    esac
}

# tier interval 범위 검증 (min~max). 벗어나면 1 반환.
validate_tier_interval() {
    local tier="$1"
    local val min max unit
    val=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.interval")
    min=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.min")
    max=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.max")
    unit=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.unit")
    if ! [[ "${val}" =~ ^[0-9]+$ ]]; then
        log_error "Tier ${tier} interval must be an integer, got: ${val}"
        return 1
    fi
    if (( val < min || val > max )); then
        log_error "Tier ${tier} interval ${val} out of range [${min}-${max}] ${unit}"
        log_error "티어 ${tier} 주기 ${val}가 허용 범위 [${min}-${max}] ${unit}를 벗어남"
        return 1
    fi
    return 0
}

# 모든 tier interval 검증
validate_all_intervals() {
    local ok=0
    for tier in "${TIERS[@]}"; do
        validate_tier_interval "${tier}" || ok=1
    done
    return ${ok}
}

# ─────────────────────────────────────────────────────────────────────────────
# YAML parser — use yq if available, fall back to python3
# YAML 파서 — yq 사용 가능하면 사용, 아니면 python3 폴백
# ─────────────────────────────────────────────────────────────────────────────
yaml_get() {
    # Usage: yaml_get <file> <yq_path>
    # Example: yaml_get config.yaml '.deployment.namespace'
    local file="$1"
    local path="$2"

    if command -v yq &>/dev/null; then
        yq eval "${path}" "${file}" 2>/dev/null
    elif command -v python3 &>/dev/null; then
        python3 -c "
import yaml, sys
with open('${file}') as f:
    data = yaml.safe_load(f)
keys = '${path}'.lstrip('.').split('.')
val = data
for k in keys:
    if k and val is not None:
        if isinstance(val, dict):
            val = val.get(k)
        elif isinstance(val, list) and k.isdigit():
            val = val[int(k)]
        else:
            val = None
            break
if val is None:
    print('')
elif isinstance(val, list):
    for item in val:
        print(item)
elif isinstance(val, dict):
    import json
    print(json.dumps(val))
else:
    print(val)
" 2>/dev/null
    else
        log_error "Neither yq nor python3 found. Install one of them."
        log_error "yq도 python3도 없습니다. 하나를 설치하세요."
        exit 1
    fi
}

# Get list values / 리스트 값 가져오기
yaml_get_list() {
    local file="$1"
    local path="$2"

    if command -v yq &>/dev/null; then
        yq eval "${path}[]" "${file}" 2>/dev/null
    elif command -v python3 &>/dev/null; then
        yaml_get "${file}" "${path}"
    fi
}

# ─────────────────────────────────────────────────────────────────────────────
# Read deployment config / 배포 설정 읽기
# ─────────────────────────────────────────────────────────────────────────────
load_config() {
    if [[ ! -f "${CONFIG_FILE}" ]]; then
        log_error "Config file not found: ${CONFIG_FILE}"
        log_error "설정 파일을 찾을 수 없습니다: ${CONFIG_FILE}"
        exit 1
    fi

    NAMESPACE=$(yaml_get "${CONFIG_FILE}" '.deployment.namespace')
    CANARY_COUNT=$(yaml_get "${CONFIG_FILE}" '.deployment.canary_count')
    CANARY_WAIT=$(yaml_get "${CONFIG_FILE}" '.deployment.canary_wait')
    MAX_UNAVAILABLE=$(yaml_get "${CONFIG_FILE}" '.deployment.max_unavailable')
    HEALTH_ENDPOINT=$(yaml_get "${CONFIG_FILE}" '.deployment.health_check.endpoint')
    HEALTH_TIMEOUT=$(yaml_get "${CONFIG_FILE}" '.deployment.health_check.timeout')
    HEALTH_THRESHOLD=$(yaml_get "${CONFIG_FILE}" '.deployment.health_check.success_threshold')

    # Set defaults / 기본값 설정
    NAMESPACE=${NAMESPACE:-observability}   # A8 정합: config 미로드 시 폴백 네임스페이스
    CANARY_COUNT=${CANARY_COUNT:-1}
    CANARY_WAIT=${CANARY_WAIT:-300}
    MAX_UNAVAILABLE=${MAX_UNAVAILABLE:-1}
    HEALTH_ENDPOINT=${HEALTH_ENDPOINT:-/metrics}
    HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-10}
    HEALTH_THRESHOLD=${HEALTH_THRESHOLD:-3}

    log_info "Loaded config: namespace=${NAMESPACE}, canary_count=${CANARY_COUNT}, canary_wait=${CANARY_WAIT}s"
    log_info "설정 로드: 네임스페이스=${NAMESPACE}, 카나리 수=${CANARY_COUNT}, 카나리 대기=${CANARY_WAIT}초"
}

# ─────────────────────────────────────────────────────────────────────────────
# Get tiers for a grade / 등급에 대한 티어 가져오기
# ─────────────────────────────────────────────────────────────────────────────
get_grade_tiers() {
    local grade="$1"
    yaml_get_list "${CONFIG_FILE}" ".grades.${grade}.tiers"
}

# ─────────────────────────────────────────────────────────────────────────────
# Create/update ConfigMaps from tier YAML files
# 티어 YAML 파일에서 ConfigMap 생성/업데이트
# ─────────────────────────────────────────────────────────────────────────────
# ───────────────────────────────────────────────────────────────────────
# Prometheus scrape config 생성 — tier별 job으로 scrape_interval 분리
# 각 tier가 서로 다른 주기(초/분/시간)로 실제 수집되도록
# tier별 scrape job을 생성하고 ConfigMap으로 배포한다.
# ───────────────────────────────────────────────────────────────────────
generate_scrape_config() {
    local out_file="${1:-${CUSTOM_METRICS_DIR}/generated-scrape-config.yaml}"
    # AUDIT C07 재설계:
    #   - DB 쿼리 실행 주기는 exporter 측에서 tier 별로 통제한다
    #       PG: cache_seconds (build-pg-queries.py) / MySQL·SQL Server: sql_exporter min_interval
    #       Oracle: scrapeinterval / Redis: Lua 는 INFO 만 사용(경량)
    #     → 같은 exporter 를 tier 별 job 3개로 나눠 긁어도 SQL 이 분리되지 않으므로 그 방식을 폐기
    #   - grade(gold/silver/bronze)는 "어떤 tier collector 를 포함할지", tier 는 "실행 주기"로 분리
    #   - 이 파일은 참고용 단일 job (pod annotation 기반, __address__ 를 annotation 포트로 재구성)
    {
        echo "# Auto-generated by deploy-custom-metrics.sh (AUDIT C07)"
        echo "# tier 실행 주기는 exporter 설정이 통제 — 여기서는 annotation 기반 단일 수집 job 만 생성"
        echo "- job_name: 'db-custom-exporters'"
        echo "  scrape_interval: $(tier_interval_prom realtime)"
        echo "  scrape_timeout: $(scrape_timeout_for realtime)"
        echo "  kubernetes_sd_configs:"
        echo "    - role: pod"
        echo "      namespaces:"
        echo "        names: ['${NAMESPACE}']"
        echo "  relabel_configs:"
        echo "    - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_scrape]"
        echo "      regex: 'true'"
        echo "      action: keep"
        echo "    - source_labels: [__meta_kubernetes_pod_label_custom_metrics_engine]"
        echo "      regex: '.+'"
        echo "      action: keep"
        echo "    - source_labels: [__address__, __meta_kubernetes_pod_annotation_prometheus_io_port]"
        echo "      regex: '([^:]+)(?::\\d+)?;(\\d+)'"
        echo "      replacement: '\$1:\$2'"
        echo "      target_label: __address__"
        echo "    - source_labels: [__meta_kubernetes_pod_name]"
        echo "      target_label: pod"
        echo "    - source_labels: [__meta_kubernetes_pod_label_target]"
        echo "      target_label: db_instance"
        echo "    - source_labels: [__meta_kubernetes_pod_label_target]"
        echo "      target_label: instance"
        echo "    - source_labels: [__meta_kubernetes_pod_label_monitoring_grade]"
        echo "      target_label: monitoring_grade"
    } > "${out_file}"

    log_ok "Prometheus scrape config generated: ${out_file}"
}

# tier별 scrape_timeout (interval의 80%, 최소 5s, 최대 interval-1)
scrape_timeout_for() {
    local tier="$1"
    local sec
    sec=$(tier_interval_seconds "${tier}")
    local timeout=$(( sec * 8 / 10 ))
    (( timeout < 5 )) && timeout=5
    (( timeout >= sec )) && timeout=$(( sec > 1 ? sec - 1 : 1 ))
    echo "${timeout}s"
}

# ---------------------------------------------------------------------------
# render_tier_file: tier 파일에 수집 주기를 엔진별 형식으로 주입
# 원본 tier YAML을 읽어 주기 필드를 삽입한 렌더링본을 stdout으로 출력.
#   - postgresql: 각 쿼리 블록에 cache_seconds: <sec> 주입
#   - sqlserver : collector에 min_interval: <sec>s 주입
#   - oracle    : 각 metric에 scrapeinterval: "<sec>s" 주입
#   - mysql     : 주기는 hr/mr/lr collect class + scrape_interval로 처리(파일 무변경)
# ---------------------------------------------------------------------------
render_tier_file() {
    local engine="$1"
    local tier="$2"
    local src="$3"
    local sec
    sec=$(tier_interval_seconds "${tier}" "${engine}")

    DBOPS_LIB_DIR="${SCRIPT_DIR}/lib" python3 - "$engine" "$tier" "$src" "$sec" <<'PYEOF'
import os, sys, re
engine, tier, src, sec = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
with open(src, encoding="utf-8") as f:
    text = f.read()
# 원본 tier 파일이면 script-assignments 배치(이동/제외)를 먼저 반영한다. 대상 아님/설정 없음은 원문 그대로.
sys.path.insert(0, os.environ["DBOPS_LIB_DIR"])
import dbops_assignments
try:
    text = dbops_assignments.compose_file(engine, tier, src, text)
except dbops_assignments.AssignmentError as exc:
    sys.stderr.write("render_tier_file: script-assignments: %s\n" % exc)
    sys.exit(1)

if engine == "postgresql":
    # AUDIT C07: 쿼리 블록마다 cache_seconds 를 보장 (있으면 값 교체, 없으면 master: 뒤에 추가,
    #   master: 도 없으면 query: 앞에 추가). 파일 일부에만 있던 경우에도 전 쿼리에 적용된다.
    lines = text.split("\n")
    blocks, cur = [], []
    for l in lines:
        if re.match(r"^[A-Za-z_][\w]*\s*:\s*$", l) and cur:
            blocks.append(cur); cur = []
        cur.append(l)
    if cur:
        blocks.append(cur)
    out = []
    for b in blocks:
        is_query = len(b) > 0 and re.match(r"^[A-Za-z_][\w]*\s*:\s*$", b[0]) and any(re.match(r"\s+query\s*:", x) for x in b)
        if not is_query:
            out.extend(b); continue
        if any(re.match(r"\s+cache_seconds\s*:", x) for x in b):
            for x in b:
                m = re.match(r"(\s+)cache_seconds\s*:", x)
                out.append(f"{m.group(1)}cache_seconds: {sec}" if m else x)
            continue
        done = False
        for x in b:
            out.append(x)
            m = re.match(r"(\s+)master\s*:", x)
            if m and not done:
                out.append(f"{m.group(1)}cache_seconds: {sec}"); done = True
        if not done:
            q = next(k for k, x in enumerate(out) if out[k] is b[0]) if False else None
            ind = next((re.match(r"(\s+)query\s*:", x).group(1) for x in b if re.match(r"(\s+)query\s*:", x)), "  ")
            out.insert(len(out) - len(b) + 1, f"{ind}cache_seconds: {sec}")
    text = "\n".join(out)

elif engine == "sqlserver":
    # sql_exporter: collector 최상위에 min_interval 주입/치환 (collector_name 다음 줄)
    if re.search(r"^\s*min_interval\s*:", text, re.M):
        text = re.sub(r"(?m)^(\s*)min_interval\s*:.*$", rf"\g<1>min_interval: {sec}s", text)
    else:
        text = re.sub(r"(?m)^(collector_name\s*:.*)$", rf"\1\nmin_interval: {sec}s", text, count=1)

elif engine == "oracle":
    # oracledb_exporter: 각 metric의 context: 라인마다 scrapeinterval 주입/치환
    if re.search(r"^\s*scrapeinterval\s*:", text, re.M):
        text = re.sub(r'(?m)^(\s*)scrapeinterval\s*:.*$', rf'\g<1>scrapeinterval: "{sec}s"', text)
    else:
        # "- context:" 라인 뒤에 같은 들여쓰기+2로 scrapeinterval 추가
        def add_si(m):
            indent = m.group(1)
            return f'{m.group(0)}\n{indent}  scrapeinterval: "{sec}s"'
        text = re.sub(r'(?m)^(\s*)- context\s*:.*$', add_si, text)

# mysql: 파일 자체는 그대로 (hr/mr/lr + scrape_interval로 주기 제어)
sys.stdout.write(text)
PYEOF
}

create_configmaps() {
    local engine="${1:-all}"

    log_info "Creating/updating ConfigMaps... / ConfigMap 생성/업데이트 중..."

    local engines_to_process=()
    if [[ "${engine}" == "all" ]]; then
        engines_to_process=("${ENGINES[@]}")
    else
        engines_to_process=("${engine}")
    fi

    for eng in "${engines_to_process[@]}"; do
        for tier in "${TIERS[@]}"; do
            local tier_file="${CUSTOM_METRICS_DIR}/${eng}/${tier}.yaml"
            local configmap_name="${eng}-custom-queries-${tier}"

            if [[ ! -f "${tier_file}" ]]; then
                log_warn "Tier file not found, skipping: ${tier_file}"
                log_warn "티어 파일 없음, 건너뜀: ${tier_file}"
                continue
            fi

            local sec
            sec=$(tier_interval_seconds "${tier}" "${eng}")
            log_info "  Creating ConfigMap: ${configmap_name} from ${eng}/${tier}.yaml (interval=${sec}s)"

            # 주기가 주입된 렌더링본 생성 (cache_seconds/min_interval/scrapeinterval)
            local rendered="${TMPDIR:-/tmp}/${eng}-${tier}-rendered.yaml"
            render_tier_file "${eng}" "${tier}" "${tier_file}" > "${rendered}" || { log_error "render_tier_file 실패: ${eng}/${tier}"; return 1; }

            # Create ConfigMap from rendered file / 렌더링본에서 ConfigMap 생성
            kubectl create configmap "${configmap_name}" \
                --from-file="${tier}.yaml=${rendered}" \
                --namespace="${NAMESPACE}" \
                --dry-run=client -o yaml | \
            kubectl label --local -f - \
                managed-by=deploy-custom-metrics \
                component=tiered-monitoring \
                engine="${eng}" \
                tier="${tier}" \
                --dry-run=client -o yaml | \
            kubectl apply -f - 2>/dev/null && \
                log_ok "  ConfigMap ${configmap_name} applied" || \
                log_error "  Failed to apply ConfigMap ${configmap_name}"
        done
    done
}

# ─────────────────────────────────────────────────────────────────────────────
# Build volume mount patch JSON for a grade
# 등급에 대한 볼륨 마운트 패치 JSON 생성
# ─────────────────────────────────────────────────────────────────────────────
# A5 정합: 엔진 전체 tier ConfigMap 결합 체크섬 (custom-metrics-propagate.sh와 동일 로직).
# 불일치 오판→무한 재시작 방지.
central_checksum_for_engine() {
    # CENTRAL-SYNC v2: custom-metrics-propagate.sh central_checksum 과 동일 목록·순서
    local engine="$1" combined="" cm sum
    local list="${engine}-exporter-params ${engine}-exporter-env"
    list="${list} ${engine}-custom-queries-realtime ${engine}-custom-queries-standard ${engine}-custom-queries-deep"
    case "${engine}" in
        postgresql) list="${list} postgresql-custom-queries-gold postgresql-custom-queries-silver postgresql-custom-queries-bronze postgresql-custom-queries-none";;  # GRADE-SPLIT
        sqlserver)  list="${list} mssql-collectors";;
        mysql)      list="${list} mysql-collectors";;
        redis)      list="${list} redis-custom-lua";;
        oracle)     list="${list} oracle-custom-metrics";;
    esac
    for cm in ${list}; do
        sum=$(kubectl get configmap "${cm}" -n "${NAMESPACE}" -o jsonpath='{.data}' 2>/dev/null \
              | sha256sum | cut -c1-16)
        combined="${combined}${cm}:${sum};"
    done
    echo -n "${combined}" | sha256sum | cut -c1-16
}

# AUDIT C02: strategic merge 는 containers 를 name 으로 병합하므로 실제 컨테이너 이름을 사용해야 한다.
#   (MySQL=mysqld-exporter, PG=postgres-exporter, SQL Server=mssql-exporter, Redis=redis-exporter)
#   배포가 있으면 첫 컨테이너 이름을 실제로 조회하고, 없으면 엔진 기본 이름을 쓴다.
exporter_container_for() {
    local dep="$1" engine="$2" name=""
    if [[ -n "${dep}" ]]; then
        name=$(kubectl get deployment "${dep}" --namespace="${NAMESPACE}" \
            -o jsonpath='{.spec.template.spec.containers[0].name}' 2>/dev/null || true)
    fi
    if [[ -z "${name}" ]]; then
        case "${engine}" in
            mysql) name="mysqld-exporter";; postgresql) name="postgres-exporter";;
            sqlserver) name="mssql-exporter";; redis) name="redis-exporter";; *) name="${engine}-exporter";;
        esac
    fi
    echo "${name}"
}

build_volume_patch() {
    local engine="$1"
    local grade="$2"
    local mount_path

    # Get mount path for engine / 엔진에 대한 마운트 경로 가져오기
    mount_path=$(yaml_get "${CONFIG_FILE}" ".deployment.mount_paths.${engine}")
    mount_path=${mount_path:-"/etc/${engine}-exporter/custom-queries"}

    local tiers
    tiers=$(get_grade_tiers "${grade}")

    # Build volumes and volumeMounts arrays / 볼륨 및 볼륨마운트 배열 생성
    local volumes="[]"
    local mounts="[]"

    # AUDIT C01: MySQL 은 sql_exporter 사이드카가 mysql-collectors(중앙 1벌)를 읽으므로
    #   mysqld_exporter 컨테이너에 hr/mr/lr 디렉터리를 마운트하지 않는다 (효과 없음).
    if [[ "${engine}" == "mysql" ]]; then tiers=""; fi
    if [[ -n "${tiers}" && "${grade}" != "none" ]]; then
        local vol_items=""
        local mount_items=""

        while IFS= read -r tier; do
            [[ -z "${tier}" ]] && continue
            local cm_name="${engine}-custom-queries-${tier}"
            local vol_name="custom-queries-${tier}"

            # 마운트 하위 경로 결정:
            #   MySQL은 mysqld_exporter의 collect class(hr/mr/lr) 디렉토리로 매핑
            #   (realtime->hr, standard->mr, deep->lr), 나머지 엔진은 tier명 그대로
            local subdir="${tier}"
            if [[ "${engine}" == "mysql" ]]; then
                subdir=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.mysql_collect_class")
                subdir=${subdir:-${tier}}
            fi

            # Add volume entry / 볼륨 항목 추가
            if [[ -n "${vol_items}" ]]; then vol_items="${vol_items},"; fi
            vol_items="${vol_items}{\"name\":\"${vol_name}\",\"configMap\":{\"name\":\"${cm_name}\"}}"

            # Add volumeMount entry / 볼륨마운트 항목 추가
            if [[ -n "${mount_items}" ]]; then mount_items="${mount_items},"; fi
            mount_items="${mount_items}{\"name\":\"${vol_name}\",\"mountPath\":\"${mount_path}/${subdir}\",\"readOnly\":true}"
        done <<< "${tiers}"

        volumes="[${vol_items}]"
        mounts="[${mount_items}]"
    fi

    # Output the strategic merge patch / 전략적 병합 패치 출력
    cat <<EOF
{
  "spec": {
    "template": {
      "metadata": {
        "labels": {
          "monitoring-grade": "${grade}"
        },
        "annotations": {
          "deploy-custom-metrics/grade": "${grade}",
          "deploy-custom-metrics/updated-at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
          "custom-metrics/checksum": "$(central_checksum_for_engine "${engine}")"
        }
      },
      "spec": {
        "volumes": ${volumes},
        "containers": [{
          "name": "$(exporter_container_for "${deployment_ref:-}" "${engine}")",
          "volumeMounts": ${mounts}
        }]
      }
    }
  }
}
EOF
}

# ─────────────────────────────────────────────────────────────────────────────
# Patch exporter deployment with volume mounts based on grade
# 등급에 따른 볼륨 마운트로 Exporter 배포 패치
# ─────────────────────────────────────────────────────────────────────────────
patch_exporter() {
    local deployment="$1"
    local engine="$2"
    local grade="$3"

    log_info "Patching ${deployment} with grade=${grade}..."
    log_info "${deployment}에 grade=${grade} 패치 중..."

    local patch_json
    patch_json=$(deployment_ref="${deployment}" build_volume_patch "${engine}" "${grade}")

    kubectl patch deployment "${deployment}" \
        --namespace="${NAMESPACE}" \
        --type=strategic \
        -p "${patch_json}" 2>/dev/null && \
        log_ok "  Deployment ${deployment} patched with grade=${grade}" || \
        { log_error "  Failed to patch ${deployment}"; PATCH_FAILURES=$(( ${PATCH_FAILURES:-0} + 1 )); return 1; }

    # CENTRAL-SYNC: 이 스크립트로 직접 반영한 경우에도 적용 checksum 기록 (CronJob 중복 롤링 방지)
    kubectl annotate deployment "${deployment}" --namespace="${NAMESPACE}" --overwrite \
        "custom-metrics/applied-checksum=$(central_checksum_for_engine "${engine}")" \
        "custom-metrics/sync-status=synced" >/dev/null 2>&1 || true

    # Label the deployment / 배포에 레이블 적용
    kubectl label deployment "${deployment}" \
        --namespace="${NAMESPACE}" \
        --overwrite \
        "monitoring-grade=${grade}" 2>/dev/null || true
}

# ─────────────────────────────────────────────────────────────────────────────
# Health check a pod / 파드 헬스 체크
# ─────────────────────────────────────────────────────────────────────────────
check_pod_health() {
    local pod="$1"
    local success_count=0

    # AUDIT C10: 엔진별 포트를 annotation 에서 조회 (9104 고정 시 MySQL 외 엔진 오판)
    local metrics_port
    metrics_port=$(kubectl get pod "${pod}" --namespace="${NAMESPACE}" \
        -o jsonpath='{.metadata.annotations.prometheus\.io/port}' 2>/dev/null)
    [[ -z "${metrics_port}" ]] && metrics_port=$(kubectl get pod "${pod}" --namespace="${NAMESPACE}" \
        -o jsonpath='{.spec.containers[0].ports[0].containerPort}' 2>/dev/null)
    metrics_port=${metrics_port:-9104}
    log_info "  Health checking pod ${pod} (port ${metrics_port})... / 파드 ${pod} 헬스 체크 중..."

    for ((i=1; i<=HEALTH_THRESHOLD; i++)); do
        if kubectl exec "${pod}" --namespace="${NAMESPACE}" -- \
            wget -q -O /dev/null --timeout="${HEALTH_TIMEOUT}" \
            "http://localhost:${metrics_port}${HEALTH_ENDPOINT}" 2>/dev/null; then
            success_count=$((success_count + 1))
            log_info "    Check ${i}/${HEALTH_THRESHOLD}: OK"
        else
            log_warn "    Check ${i}/${HEALTH_THRESHOLD}: FAIL"
            success_count=0
        fi
        sleep 2
    done

    if [[ ${success_count} -ge ${HEALTH_THRESHOLD} ]]; then
        return 0
    else
        return 1
    fi
}

# ─────────────────────────────────────────────────────────────────────────────
# Canary deployment — restart 1 pod first, verify, then rolling restart
# 카나리 배포 — 1개 파드 먼저 재시작, 검증 후 롤링 재시작
# ─────────────────────────────────────────────────────────────────────────────
canary_restart() {
    local deployment="$1"

    log_info "Starting canary restart for ${deployment}..."
    log_info "${deployment}의 카나리 재시작 시작..."

    # Get current pods / 현재 파드 가져오기
    local pods
    pods=$(kubectl get pods -l "app=${deployment}" \
        --namespace="${NAMESPACE}" \
        -o jsonpath='{.items[*].metadata.name}' 2>/dev/null)

    if [[ -z "${pods}" ]]; then
        log_warn "No pods found for ${deployment}, using rollout restart"
        log_warn "${deployment}에 파드 없음, rollout restart 사용"
        kubectl rollout restart deployment "${deployment}" \
            --namespace="${NAMESPACE}" 2>/dev/null
        return
    fi

    # Select canary pod (first one) / 카나리 파드 선택 (첫 번째)
    local canary_pod
    canary_pod=$(echo "${pods}" | tr ' ' '\n' | head -1)

    log_info "  Canary pod: ${canary_pod}"
    log_info "  카나리 파드: ${canary_pod}"

    # Delete the canary pod — deployment controller will recreate it
    # 카나리 파드 삭제 — 배포 컨트롤러가 재생성
    kubectl delete pod "${canary_pod}" \
        --namespace="${NAMESPACE}" \
        --grace-period=30 2>/dev/null

    # Wait for new pod to be ready / 새 파드 준비 대기
    log_info "  Waiting for canary replacement pod... / 카나리 대체 파드 대기 중..."
    kubectl rollout status deployment "${deployment}" \
        --namespace="${NAMESPACE}" \
        --timeout=120s 2>/dev/null || true

    # Wait the configured canary wait period / 설정된 카나리 대기 시간
    log_info "  Canary wait: ${CANARY_WAIT}s... / 카나리 대기: ${CANARY_WAIT}초..."
    sleep "${CANARY_WAIT}"

    # Health check the new pod / 새 파드 헬스 체크
    local new_pods
    new_pods=$(kubectl get pods -l "app=${deployment}" \
        --namespace="${NAMESPACE}" \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)

    if check_pod_health "${new_pods}"; then
        log_ok "  Canary pod healthy! Proceeding with rolling restart..."
        log_ok "  카나리 파드 정상! 롤링 재시작 진행..."

        # Rolling restart remaining pods / 나머지 파드 롤링 재시작
        kubectl rollout restart deployment "${deployment}" \
            --namespace="${NAMESPACE}" 2>/dev/null

        kubectl rollout status deployment "${deployment}" \
            --namespace="${NAMESPACE}" \
            --timeout=600s 2>/dev/null && \
            log_ok "  Rolling restart complete for ${deployment}" || \
            log_error "  Rolling restart timed out for ${deployment}"
    else
        log_error "  Canary pod unhealthy! Aborting rolling restart."
        log_error "  카나리 파드 비정상! 롤링 재시작 중단."
        log_error "  Manual intervention required. / 수동 조치 필요."
        return 1
    fi
}

# ─────────────────────────────────────────────────────────────────────────────
# Resolve grade for an instance name using pattern matching
# 패턴 매칭을 사용하여 인스턴스 이름의 등급 결정
# ─────────────────────────────────────────────────────────────────────────────
resolve_grade() {
    local instance_name="$1"
    local grade=""
    # [DEP-047] deployment 이름(<engine>-exporter-<db>, mssql-sqlexporter-<db> 등)이 넘어오면
    #   config 의 pattern 은 실제 DB 식별자 기준이므로 exporter 접두사를 제거해 매칭한다.
    instance_name="${instance_name#*-exporter-}"
    instance_name="${instance_name#*-sqlexporter-}"

    # Try pattern matching from config / 설정에서 패턴 매칭 시도
    if command -v python3 &>/dev/null; then
        grade=$(python3 -c "
import yaml, fnmatch, sys
with open('${CONFIG_FILE}') as f:
    data = yaml.safe_load(f)
instances = data.get('instances', [])
name = '${instance_name}'
for rule in instances:
    pattern = rule.get('pattern', '')
    if fnmatch.fnmatch(name, pattern):
        print(rule.get('grade', 'none'))
        sys.exit(0)
print('none')
" 2>/dev/null)
    else
        # Simple fallback without python / python 없는 간단한 폴백
        case "${instance_name}" in
            prod-*|prd-*|*-production-*) grade="gold" ;;
            stg-*|staging-*|*-staging-*)  grade="silver" ;;
            dev-*|test-*|*-dev-*)         grade="bronze" ;;
            *)                            grade="none" ;;
        esac
    fi

    echo "${grade:-none}"
}

# ─────────────────────────────────────────────────────────────────────────────
# Detect engine from deployment labels or name
# 배포 레이블 또는 이름에서 엔진 감지
# ─────────────────────────────────────────────────────────────────────────────
detect_engine() {
    local deployment="$1"
    # AUDIT C11: 명시 라벨(custom-metrics/engine / app) 우선 — 이름 추론은 마지막 수단
    local lbl
    lbl=$(kubectl get deployment "${deployment}" --namespace="${NAMESPACE}" \
        -o jsonpath='{.metadata.labels.custom-metrics/engine}' 2>/dev/null || true)
    if [[ -n "${lbl}" ]]; then echo "${lbl}"; return; fi
    lbl=$(kubectl get deployment "${deployment}" --namespace="${NAMESPACE}" \
        -o jsonpath='{.metadata.labels.app}' 2>/dev/null || true)
    case "${lbl}" in
        mysql-exporter|prometheus-mysql-exporter) echo mysql; return;;
        postgres-exporter|prometheus-postgres-exporter) echo postgresql; return;;
        mssql-exporter) echo sqlserver; return;;
        redis-exporter|prometheus-redis-exporter) echo redis; return;;
        oracle-exporter) echo oracle; return;;
    esac
    local name_lower
    name_lower=$(echo "${deployment}" | tr '[:upper:]' '[:lower:]')

    for eng in "${ENGINES[@]}"; do
        if [[ "${name_lower}" == *"${eng}"* ]]; then
            echo "${eng}"
            return
        fi
    done

    # Try from label / 레이블에서 시도
    local engine_label
    engine_label=$(kubectl get deployment "${deployment}" \
        --namespace="${NAMESPACE}" \
        -o jsonpath='{.metadata.labels.engine}' 2>/dev/null)
    echo "${engine_label:-unknown}"
}

# =============================================================================
# COMMANDS / 명령
# =============================================================================

# ─────────────────────────────────────────────────────────────────────────────
# cmd_apply: Create ConfigMaps and patch all exporter deployments
# cmd_apply: ConfigMap 생성 및 모든 Exporter 배포 패치
# ─────────────────────────────────────────────────────────────────────────────
cmd_apply() {
    load_config

    # Step 0: 주기 범위 검증 (1-60초 / 1-60분 / 1-24시간)
    log_info "Step 0: Validating tier intervals... / 수집 주기 검증 중..."
    if ! validate_all_intervals; then
        log_error "Interval validation failed. Fix monitoring-config.yaml and retry."
        log_error "주기 검증 실패. monitoring-config.yaml을 수정 후 다시 시도하세요."
        return 1
    fi
    for t in "${TIERS[@]}"; do
        log_info "  ${t}: $(tier_interval_prom "${t}") ($(tier_interval_seconds "${t}")s)"
    done

    echo ""
    echo "═══════════════════════════════════════════════════════════════"
    echo "  Tiered Custom Metrics — Apply / 티어링 커스텀 메트릭 — 적용"
    echo "═══════════════════════════════════════════════════════════════"
    echo ""

    # Step 1: Create all ConfigMaps / 단계 1: 모든 ConfigMap 생성
    log_info "Step 1/3: Creating ConfigMaps... / 단계 1/3: ConfigMap 생성 중..."
    create_configmaps "all"

    # Step 2: Find all exporter deployments / 단계 2: 모든 Exporter 배포 찾기
    log_info "Step 2/3: Finding exporter deployments... / 단계 2/3: Exporter 배포 찾기..."
    local deployments
    deployments=$(kubectl get deployments \
        --namespace="${NAMESPACE}" \
        -l "component=database-exporter" \
        -o jsonpath='{.items[*].metadata.name}' 2>/dev/null)

    if [[ -z "${deployments}" ]]; then
        # Try alternative label selector / 대안 레이블 셀렉터 시도
        deployments=$(kubectl get deployments \
            --namespace="${NAMESPACE}" \
            -o jsonpath='{.items[*].metadata.name}' 2>/dev/null | \
            tr ' ' '\n' | grep -E 'exporter' || true)
    fi

    if [[ -z "${deployments}" ]]; then
        log_warn "No exporter deployments found in namespace ${NAMESPACE}"
        log_warn "네임스페이스 ${NAMESPACE}에서 Exporter 배포를 찾을 수 없습니다"
        log_info "ConfigMaps have been created. Patch exporters manually or re-run after deploying exporters."
        log_info "ConfigMap은 생성되었습니다. Exporter를 수동 패치하거나 배포 후 다시 실행하세요."
        return 0
    fi

    # Step 3: Patch each deployment / 단계 3: 각 배포 패치
    log_info "Step 3/3: Patching deployments... / 단계 3/3: 배포 패치 중..."
    for deployment in ${deployments}; do
        local engine
        engine=$(detect_engine "${deployment}")
        local grade
        # [DEP-047] 등급은 Deployment 의 monitoring-grade 라벨을 우선 사용(배포 시 실제 DB 식별자로 계산됨).
        #   라벨이 없을 때만 config 패턴 매칭으로 폴백(위 resolve_grade 가 exporter 접두사 제거).
        grade=$(kubectl get deployment "${deployment}" --namespace="${NAMESPACE}" \
            -o jsonpath='{.metadata.labels.monitoring-grade}' 2>/dev/null)
        grade=${grade:-$(resolve_grade "${deployment}")}

        log_info "  ${deployment}: engine=${engine}, grade=${grade}"
        patch_exporter "${deployment}" "${engine}" "${grade}"
    done

    # Step 4: Prometheus scrape config 생성 (tier별 주기 분리)
    log_info "Step 4: Generating Prometheus scrape config... / Prometheus scrape 설정 생성 중..."
    generate_scrape_config
    log_info "  → generated-scrape-config.yaml 을 Prometheus scrape_configs 에 병합하세요."

    echo ""
    log_ok "Apply complete! / 적용 완료!"
    log_warn "주의: 이 apply 는 tier CM 만 갱신합니다. exporter 가 읽는 중앙본 반영은 central-sync.sh publish <engine> 사용."
    echo ""
}

# ─────────────────────────────────────────────────────────────────────────────
# cmd_status: Show status table of all instances
# cmd_status: 모든 인스턴스의 상태 테이블 표시
# ─────────────────────────────────────────────────────────────────────────────
cmd_status() {
    load_config

    echo ""
    echo "═══════════════════════════════════════════════════════════════════════════"
    echo "  Tiered Custom Metrics — Status / 티어링 커스텀 메트릭 — 상태"
    echo "═══════════════════════════════════════════════════════════════════════════"
    echo ""

    # Header / 헤더
    printf "%-35s %-10s %-8s %-25s %-10s\n" \
        "DEPLOYMENT" "ENGINE" "GRADE" "TIERS" "STATUS"
    printf "%-35s %-10s %-8s %-25s %-10s\n" \
        "$(printf '─%.0s' {1..35})" "$(printf '─%.0s' {1..10})" \
        "$(printf '─%.0s' {1..8})" "$(printf '─%.0s' {1..25})" "$(printf '─%.0s' {1..10})"

    # List deployments / 배포 목록
    local deployments
    deployments=$(kubectl get deployments \
        --namespace="${NAMESPACE}" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null | \
        grep -E 'exporter' || true)

    if [[ -z "${deployments}" ]]; then
        echo "  (No exporter deployments found / Exporter 배포 없음)"
    else
        while IFS= read -r deployment; do
            [[ -z "${deployment}" ]] && continue

            local engine grade tiers_str ready_status

            engine=$(detect_engine "${deployment}")
            grade=$(kubectl get deployment "${deployment}" \
                --namespace="${NAMESPACE}" \
                -o jsonpath='{.metadata.labels.monitoring-grade}' 2>/dev/null)
            grade=${grade:-$(resolve_grade "${deployment}")}

            # Get tier list for grade / 등급의 티어 리스트 가져오기
            local tiers
            tiers=$(get_grade_tiers "${grade}" 2>/dev/null)
            if [[ -n "${tiers}" ]]; then
                tiers_str=$(echo "${tiers}" | tr '\n' ',' | sed 's/,$//')
            else
                tiers_str="(none)"
            fi

            # Get ready status / 준비 상태 가져오기
            ready_status=$(kubectl get deployment "${deployment}" \
                --namespace="${NAMESPACE}" \
                -o jsonpath='{.status.readyReplicas}/{.status.replicas}' 2>/dev/null)
            ready_status=${ready_status:-"?/?"}

            printf "%-35s %-10s %-8s %-25s %-10s\n" \
                "${deployment}" "${engine}" "${grade}" "${tiers_str}" "${ready_status}"
        done <<< "${deployments}"
    fi

    echo ""

    # ConfigMap status / ConfigMap 상태
    echo "ConfigMaps:"
    echo "───────────"
    local configmaps
    configmaps=$(kubectl get configmaps \
        --namespace="${NAMESPACE}" \
        -l "managed-by=deploy-custom-metrics" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.labels.engine}{"\t"}{.metadata.labels.tier}{"\n"}{end}' 2>/dev/null)

    if [[ -z "${configmaps}" ]]; then
        echo "  (No managed ConfigMaps found / 관리 ConfigMap 없음)"
        echo "  Run 'apply' first. / 먼저 'apply'를 실행하세요."
    else
        printf "  %-40s %-12s %-12s\n" "NAME" "ENGINE" "TIER"
        printf "  %-40s %-12s %-12s\n" "$(printf '─%.0s' {1..40})" "$(printf '─%.0s' {1..12})" "$(printf '─%.0s' {1..12})"
        echo "${configmaps}" | while IFS=$'\t' read -r name engine tier; do
            printf "  %-40s %-12s %-12s\n" "${name}" "${engine}" "${tier}"
        done
    fi
    echo ""
}

# ─────────────────────────────────────────────────────────────────────────────
# cmd_update: Update specific tier ConfigMap and rolling restart
# cmd_update: 특정 티어 ConfigMap 업데이트 및 롤링 재시작
# ─────────────────────────────────────────────────────────────────────────────
cmd_update() {
    local tier=""
    local engine="all"

    # Parse arguments / 인수 파싱
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --tier)  tier="$2"; shift 2 ;;
            --engine) engine="$2"; shift 2 ;;
            *)       log_error "Unknown argument: $1"; exit 1 ;;
        esac
    done

    if [[ -z "${tier}" ]]; then
        log_error "Usage: update --tier <realtime|standard|deep> [--engine <name>]"
        log_error "사용법: update --tier <realtime|standard|deep> [--engine <이름>]"
        exit 1
    fi

    load_config

    echo ""
    log_info "Updating tier: ${tier} (engine: ${engine})"
    log_info "티어 업데이트: ${tier} (엔진: ${engine})"

    # Update ConfigMaps for the specified tier / 지정 티어의 ConfigMap 업데이트
    local engines_to_process=()
    if [[ "${engine}" == "all" ]]; then
        engines_to_process=("${ENGINES[@]}")
    else
        engines_to_process=("${engine}")
    fi

    for eng in "${engines_to_process[@]}"; do
        local tier_file="${CUSTOM_METRICS_DIR}/${eng}/${tier}.yaml"
        local configmap_name="${eng}-custom-queries-${tier}"

        if [[ ! -f "${tier_file}" ]]; then
            log_warn "Tier file not found: ${tier_file}, skipping"
            continue
        fi

        local sec_u
        sec_u=$(tier_interval_seconds "${tier}" "${eng}")
        log_info "  Updating ConfigMap: ${configmap_name} (interval=${sec_u}s)"
        local rendered_u="${TMPDIR:-/tmp}/${eng}-${tier}-rendered.yaml"
        render_tier_file "${eng}" "${tier}" "${tier_file}" > "${rendered_u}" || { log_error "render_tier_file 실패: ${eng}/${tier}"; return 1; }
        kubectl create configmap "${configmap_name}" \
            --from-file="${tier}.yaml=${rendered_u}" \
            --namespace="${NAMESPACE}" \
            --dry-run=client -o yaml | \
        kubectl label --local -f - \
            managed-by=deploy-custom-metrics \
            component=tiered-monitoring \
            engine="${eng}" \
            tier="${tier}" \
            --dry-run=client -o yaml | \
        kubectl apply -f - 2>/dev/null && \
            log_ok "  ConfigMap ${configmap_name} updated" || \
            log_error "  Failed to update ConfigMap ${configmap_name}"
    done

    # Find and restart affected exporters / 영향받는 Exporter 찾기 및 재시작
    log_info "Rolling restart affected exporters... / 영향받는 Exporter 롤링 재시작..."

    local deployments
    deployments=$(kubectl get deployments \
        --namespace="${NAMESPACE}" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null | \
        grep -E 'exporter' || true)

    for deployment in ${deployments}; do
        local dep_grade
        dep_grade=$(kubectl get deployment "${deployment}" \
            --namespace="${NAMESPACE}" \
            -o jsonpath='{.metadata.labels.monitoring-grade}' 2>/dev/null)

        # Check if this deployment's grade includes the updated tier
        # 이 배포의 등급이 업데이트된 티어를 포함하는지 확인
        local grade_tiers
        grade_tiers=$(get_grade_tiers "${dep_grade}" 2>/dev/null)
        if echo "${grade_tiers}" | grep -q "${tier}"; then
            log_info "  Restarting ${deployment} (grade=${dep_grade} includes ${tier})"
            canary_restart "${deployment}"
        fi
    done

    log_ok "Update complete! / 업데이트 완료!"
}

# ─────────────────────────────────────────────────────────────────────────────
# cmd_set_grade: Change instance grade
# cmd_set_grade: 인스턴스 등급 변경
# ─────────────────────────────────────────────────────────────────────────────
# R4: 재배포 없이 등급 변경 시 실제 exporter 입력도 교체
#   PG: custom-queries 볼륨 ConfigMap → postgresql-custom-queries-<grade>
#   MySQL·SQL Server: sql_exporter 접속 ConfigMap 의 collectors 목록 → 등급 tier
apply_grade_inputs() {
    local deployment="$1" engine="$2" grade="$3"
    local tiers coll="" t
    case "${grade}" in gold) tiers="realtime standard deep";; silver) tiers="realtime standard";; *) tiers="realtime";; esac
    case "${engine}" in
        postgresql)
            local idx
            idx=$(kubectl get deployment "${deployment}" -n "${NAMESPACE}" -o json 2>/dev/null | python3 -c '
import json,sys
v=json.load(sys.stdin)["spec"]["template"]["spec"].get("volumes",[])
print(next((i for i,x in enumerate(v) if x.get("name")=="custom-queries" and "configMap" in x),""))')
            if [[ -z "${idx}" ]]; then log_warn "  ${deployment}: custom-queries 볼륨 없음 — PG 등급 입력 미변경"; return 1; fi
            kubectl patch deployment "${deployment}" -n "${NAMESPACE}" --type=json \
                -p "[{\"op\":\"replace\",\"path\":\"/spec/template/spec/volumes/${idx}/configMap/name\",\"value\":\"postgresql-custom-queries-${grade}\"}]" \
                >/dev/null || { log_error "  ${deployment}: PG ConfigMap 교체 실패"; return 1; }
            log_ok "  ${deployment}: postgresql-custom-queries-${grade} 로 교체" ;;
        mysql|sqlserver)
            local pfx; [[ "${engine}" == mysql ]] && pfx=mysql || pfx=sqlserver
            for t in ${tiers}; do coll="${coll:+${coll}, }${pfx}_${t}"; done
            local cms
            cms=$(kubectl get deployment "${deployment}" -n "${NAMESPACE}" -o json 2>/dev/null | python3 -c '
import json,sys
v=json.load(sys.stdin)["spec"]["template"]["spec"].get("volumes",[])
print(" ".join(x["configMap"]["name"] for x in v if "configMap" in x and ("sqlexporter-config" in x["configMap"]["name"] or x["configMap"]["name"].endswith("-sqlexp"))))')
            if [[ -z "${cms}" ]]; then log_warn "  ${deployment}: sql_exporter 설정 ConfigMap 없음"; return 1; fi
            local cm
            for cm in ${cms}; do
                kubectl get configmap "${cm}" -n "${NAMESPACE}" -o json | COLL="${coll}" python3 -c '
import json,os,re,sys
d=json.load(sys.stdin); k="sql_exporter.yml"
d["data"][k]=re.sub(r"collectors: \[[^\]]*\]", "collectors: ["+os.environ["COLL"]+"]", d["data"][k])
for f in ("resourceVersion","uid","creationTimestamp","managedFields"): d["metadata"].pop(f,None)
print(json.dumps(d))' | kubectl apply -f - >/dev/null || { log_error "  ${cm}: collectors 갱신 실패"; return 1; }
                log_ok "  ${cm}: collectors=[${coll}]"
            done ;;
    esac
    return 0
}

cmd_set_grade() {
    local instance="$1"
    local new_grade="$2"

    # Validate grade / 등급 검증
    local valid=false
    for g in "${GRADES[@]}"; do
        if [[ "${g}" == "${new_grade}" ]]; then
            valid=true
            break
        fi
    done

    if [[ "${valid}" != "true" ]]; then
        log_error "Invalid grade: ${new_grade}. Valid: ${GRADES[*]}"
        log_error "잘못된 등급: ${new_grade}. 유효: ${GRADES[*]}"
        exit 1
    fi

    load_config

    log_info "Setting grade for ${instance} to ${new_grade}..."
    log_info "${instance}의 등급을 ${new_grade}로 설정 중..."

    # Find the deployment(s) / 배포 찾기
    # ⚠️ 한 엔진에 여러 exporter 가 있을 수 있음(예: mysql → mysql-exporter-prometheus-mysql-exporter
    #    + mysql-sqlexporter 사이드카). head -1 로 하나만 고르면 나머지는 등급 미반영 →
    #    매칭되는 '모든' Deployment 를 처리한다.
    local deployments
    deployments=$(kubectl get deployments \
        --namespace="${NAMESPACE}" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null | \
        grep "${instance}")

    if [[ -z "${deployments}" ]]; then
        log_error "Deployment not found matching: ${instance}"
        log_error "매칭되는 배포를 찾을 수 없습니다: ${instance}"
        exit 1
    fi

    local _count=0
    while IFS= read -r deployment; do
        [[ -z "${deployment}" ]] && continue
        _count=$((_count + 1))
        local engine
        engine=$(detect_engine "${deployment}")
        log_info "  Found deployment: ${deployment} (engine=${engine})"
        log_info "  배포 발견: ${deployment} (엔진=${engine})"

        # Patch with new grade / 새 등급으로 패치
        patch_exporter "${deployment}" "${engine}" "${new_grade}"
        apply_grade_inputs "${deployment}" "${engine}" "${new_grade}" || \
            log_warn "실제 수집 입력 교체 실패 — 표시 등급과 수집 쿼리가 다를 수 있음 (전체 재배포 권장)"

        # Canary restart / 카나리 재시작
        canary_restart "${deployment}"
    done <<< "${deployments}"

    log_ok "Grade set to ${new_grade} for ${instance} (${_count} deployment(s))"
    log_ok "${instance}의 등급이 ${new_grade}로 설정됨"
}

# ─────────────────────────────────────────────────────────────────────────────
# cmd_restart: Restart exporter deployments
# cmd_restart: Exporter 배포 재시작
# ─────────────────────────────────────────────────────────────────────────────
cmd_restart() {
    local use_canary=false
    local target=""

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --canary) use_canary=true; shift ;;
            *)        target="$1"; shift ;;
        esac
    done

    load_config

    local deployments
    if [[ -n "${target}" ]]; then
        deployments="${target}"
    else
        deployments=$(kubectl get deployments \
            --namespace="${NAMESPACE}" \
            -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null | \
            grep -E 'exporter' || true)
    fi

    for deployment in ${deployments}; do
        if [[ "${use_canary}" == "true" ]]; then
            canary_restart "${deployment}"
        else
            log_info "Rolling restart: ${deployment} / 롤링 재시작: ${deployment}"
            kubectl rollout restart deployment "${deployment}" \
                --namespace="${NAMESPACE}" 2>/dev/null
            kubectl rollout status deployment "${deployment}" \
                --namespace="${NAMESPACE}" \
                --timeout=300s 2>/dev/null && \
                log_ok "  Restart complete: ${deployment}" || \
                log_error "  Restart timed out: ${deployment}"
        fi
    done
}

# =============================================================================
# Main / 메인
# =============================================================================
# ─────────────────────────────────────────────────────────────────────────────
# set-interval 명령 — tier 수집 주기 변경 (범위 검증 포함)
# 사용법: set-interval <realtime|standard|deep> <value>
#   realtime: 1~60 (초),  standard: 1~60 (분),  deep: 1~24 (시간)
# ─────────────────────────────────────────────────────────────────────────────
cmd_set_interval() {
    local tier="$1"
    local value="$2"

    # tier 유효성
    local valid=0
    for t in "${TIERS[@]}"; do [[ "${t}" == "${tier}" ]] && valid=1; done
    if [[ ${valid} -eq 0 ]]; then
        log_error "Invalid tier: ${tier} (must be one of: ${TIERS[*]})"
        return 1
    fi

    # 정수 검증
    if ! [[ "${value}" =~ ^[0-9]+$ ]]; then
        log_error "Interval value must be a positive integer, got: ${value}"
        return 1
    fi

    local min max unit
    min=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.min")
    max=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.max")
    unit=$(yaml_get "${CONFIG_FILE}" ".tiers.${tier}.unit")

    # 범위 검증
    if (( value < min || value > max )); then
        log_error "Interval ${value} out of range for tier ${tier}: allowed [${min}-${max}] ${unit}"
        log_error "주기 ${value}가 티어 ${tier}의 허용 범위 [${min}-${max}] ${unit}를 벗어남"
        return 1
    fi

    # monitoring-config.yaml 업데이트 (yq 우선, 없으면 python3)
    if command -v yq &>/dev/null; then
        yq -i ".tiers.${tier}.interval = ${value}" "${CONFIG_FILE}"
    else
        python3 - "$CONFIG_FILE" "$tier" "$value" <<'PYEOF'
import sys, yaml
cfg, tier, value = sys.argv[1], sys.argv[2], int(sys.argv[3])
with open(cfg) as f: d = yaml.safe_load(f)
d["tiers"][tier]["interval"] = value
with open(cfg, "w") as f: yaml.safe_dump(d, f, sort_keys=False, allow_unicode=True)
PYEOF
    fi

    log_ok "Tier ${tier} interval set to ${value} ${unit}"
    log_ok "티어 ${tier} 수집 주기를 ${value} ${unit}로 설정했습니다"
    log_info "실제 반영(R5): scripts/central-sync.sh publish <engine> 또는 deploy 재실행 — exporter 입력 파일이 이 주기로 재생성됩니다."
    log_info "Run 'apply' or 'update --tier ${tier}' to apply the new interval."
    log_info "'apply' 또는 'update --tier ${tier}'로 새 주기를 반영하세요."
}

main() {
    if [[ $# -lt 1 ]]; then
        echo ""
        echo "Usage / 사용법:"
        echo "  $0 apply                           Deploy all / 전체 배포"
        echo "  $0 status                          Show status / 상태 표시"
        echo "  $0 update --tier <name>            Update tier / 티어 업데이트"
        echo "  $0 set-grade <instance> <grade>    Set grade / 등급 설정"
        echo "  $0 restart [--canary] [deployment] Restart / 재시작"
        echo ""
        echo "Grades / 등급: gold (A+B+C), silver (A+B), bronze (A), none (default)"
        echo "Tiers / 티어:  realtime (10s), standard (60s), deep (3600s)"
        echo ""
        exit 0
    fi

    local command="$1"
    shift

    case "${command}" in
        apply)
            cmd_apply "$@"
            ;;
        status)
            cmd_status "$@"
            ;;
        update)
            cmd_update "$@"
            ;;
        set-grade)
            if [[ $# -lt 2 ]]; then
                log_error "Usage: set-grade <instance> <grade>"
                exit 1
            fi
            cmd_set_grade "$1" "$2"
            ;;
        set-interval)
            if [[ $# -lt 2 ]]; then
                log_error "Usage: set-interval <realtime|standard|deep> <value>"
                log_error "  realtime: 1-60 (ì´), standard: 1-60 (ë¶), deep: 1-24 (ìê°)"
                exit 1
            fi
            cmd_set_interval "$1" "$2"
            ;;
        restart)
            cmd_restart "$@"
            ;;
        *)
            log_error "Unknown command: ${command}"
            log_error "알 수 없는 명령: ${command}"
            echo "Valid commands / 유효한 명령: apply, status, update, set-grade, set-interval, restart"
            exit 1
            ;;
    esac
}

main "$@"
