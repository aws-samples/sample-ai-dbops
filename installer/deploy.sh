#!/bin/bash
# ⚠️ [피어리뷰 반영] 패스워드 특수문자 주의사항:
#    패스워드에 특수문자(!, @, $, #)가 포함된 경우 반드시 작은따옴표(')로 감싸세요.
#    예: 'ParameterKey=SQLServerMasterPassword,ParameterValue=MyP@ss!word123'
#    큰따옴표나 따옴표 없이 사용하면 bash가 !, $를 히스토리 확장/변수 치환으로 해석합니다.
# =============================================================================
# AWS DB Monitoring Platform - Deployment Script
# AWS DB 모니터링 플랫폼 - 배포 스크립트
# =============================================================================
#
# This script deploys a complete monitoring stack (EKS + Prometheus + AMP + AMG)
# and connects exporters to your existing databases as defined in config.yaml.
#
# 이 스크립트는 완전한 모니터링 스택을 배포하고 config.yaml에 정의된
# 기존 데이터베이스에 익스포터를 연결합니다.
#
# Usage / 사용법:
#   chmod +x deploy.sh
#   ./deploy.sh                    # Deploy everything
#   ./deploy.sh --skip-eks         # Skip EKS creation (cluster already exists)
#   ./deploy.sh --dry-run          # Validate config only, don't deploy
#
# Prerequisites / 사전 준비:
#   - AWS CLI configured (aws sts get-caller-identity should work)
#   - config.yaml filled in with your database information
#
# =============================================================================

set -euo pipefail

# ⚠️ 패스워드에 특수문자(!, @, $, #)가 포함된 경우:
#    반드시 작은따옴표(')로 감싸야 bash 히스토리 확장/변수 치환을 방지합니다.
#    예: 'ParameterKey=SQLServerMasterPassword,ParameterValue=MyP@ss!word123'

# =============================================================================
# Constants & Globals
# =============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="${SCRIPT_DIR}/config.yaml"
LOG_FILE="${SCRIPT_DIR}/deploy-$(date +%Y%m%d-%H%M%S).log"
NAMESPACE="db-monitoring"

# Command-line flags
SKIP_EKS=false
DRY_RUN=false

# =============================================================================
# Color Output / 컬러 출력
# =============================================================================
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

log_info()    { echo -e "${GREEN}[INFO]${NC} $1" | tee -a "$LOG_FILE"; }
log_warn()    { echo -e "${YELLOW}[WARN]${NC} $1" | tee -a "$LOG_FILE"; }
log_error()   { echo -e "${RED}[ERROR]${NC} $1" | tee -a "$LOG_FILE"; }
log_step()    { echo -e "${BLUE}[STEP]${NC} $1" | tee -a "$LOG_FILE"; }
log_detail()  { echo -e "${CYAN}  →${NC} $1" | tee -a "$LOG_FILE"; }

# R7-DEP-001: tier ConfigMap 렌더 공통 helper (MySQL 대상 0일 때도 SQLServer/Oracle 가 호출하므로 함수 밖 공통 정의)
_render_cm() { python3 "${SCRIPT_DIR}/scripts/render-tier-intervals.py" "$1" "$2" "$3" > "$4" || { log_error "렌더 실패: $1/$2"; return 1; }; [ -s "$4" ] || { log_error "렌더 비어있음: $1/$2"; return 1; }; }

# PG-WALRCV-1: postgres_exporter v0.16 의 stat_wal_receiver 컬렉터는 defaultDisabled 이므로
#   플래그 없이는 수집되지 않는다. 동일 지표를 커스텀 쿼리로 중복 구현하지 않고 이 내장 컬렉터를
#   E+(exporter opt-in) 경로로 명시 활성화한다.
#   기본은 OFF: pg_stat_wal_receiver 는 streaming standby 에서만 행이 생기고,
#   Aurora PostgreSQL Reader 는 물리 복제가 아닌 공유 스토리지 기반이라 이 뷰가 비어 있다.
#   따라서 전체 대상에 일괄 ON 하지 않고, 사용자가 PG_ENABLE_WAL_RECEIVER=true 로 명시한
#   경우에만 활성화한다(모든 배포 경로 공통 환경변수).
#   ⚠️ v0.16 의 stat_wal_receiver 컬렉터는 slot_name 이 NULL 인 행을 결과에서 버린다.
#      primary_slot_name 미설정 standby 는 ON 으로 둬도 지표가 나오지 않는다(내장 컬렉터의 제약).
# 출력은 아래 두 리터럴 중 하나로만 고정되므로, 환경변수 값이 그대로 매니페스트에 끼어들 수 없다.
pg_wal_receiver_flag() {
    case "${PG_ENABLE_WAL_RECEIVER:-false}" in
        true)  echo "--collector.stat_wal_receiver" ;;
        false) echo "--no-collector.stat_wal_receiver" ;;
        *)     log_error "PG_ENABLE_WAL_RECEIVER 는 true 또는 false 만 허용합니다 (현재: '${PG_ENABLE_WAL_RECEIVER}')"; return 1 ;;
    esac
}

# MYSQL-EPLUS-1: mysqld_exporter v0.16.0 소스(mysqld_exporter.go scrapers 맵)에서 직접 확인한 결과
#   perf_schema.eventsstatements / perf_schema.tablelocks 는 둘 다 기본 비활성(false)이다.
#   즉 "지원 옵션"일 뿐 기본 수집되지 않으므로, 플래그를 명시하지 않으면 지표가 전혀 나오지 않는다.
#   커스텀 쿼리로 중복 구현하지 않고 내장 컬렉터를 E+(exporter opt-in) 경로로 켠다.
#   공통 환경변수(모든 배포 경로 동일):
#     MYSQL_ENABLE_EVENTS_STATEMENTS=true|false (기본 false)
#     MYSQL_ENABLE_TABLE_LOCKS=true|false       (기본 false)
#   ⚠️ eventsstatements 는 events_statements_summary_by_digest 전체를 매 스크레이프마다 읽으므로
#      digest 수가 많은 서버에서 부하가 된다. 기본 OFF 이며 켤 때 범위를 좁힌다
#      (v0.16.0 소스 기본값: limit=250 / timelimit=86400 / digest_text_limit=120):
#        .limit=20              상위 20개 digest 만
#        .timelimit=3600        최근 1시간 내 LAST_SEEN 만
#        .digest_text_limit=0   LEFT(DIGEST_TEXT, 0) → digest_text 라벨이 빈 값이 되어
#                               SQL 원문/정규화 텍스트가 메트릭 라벨로 유출되지 않는다(카디널리티도 억제).
#   ⚠️ v0.16.0 의 이 컬렉터는 SUM_CPU_TIME/SUM_ERRORS/SUM_WARNINGS/SUM_LOCK_TIME 을 이미 네이티브로
#      내보낸다 → 동일 항목을 Custom 으로 다시 만들지 않는다. 반대로 기존 MySQL Custom digest 메트릭과
#      공통 필드가 일부 중복되므로, 이 옵션을 켤 때는 중복 수집을 감수하는 선택임을 알린다
#      (이번 변경에서 기존 Custom 메트릭 삭제/tier 재배치는 하지 않는다).
# 출력은 아래 고정 리터럴 조합만 가능하므로 환경변수 값이 매니페스트에 그대로 끼어들 수 없다.
mysql_collector_args() {
    local _indent="${1:-            }"
    case "${MYSQL_ENABLE_EVENTS_STATEMENTS:-false}" in
        true)
            log_warn "MYSQL_ENABLE_EVENTS_STATEMENTS=true — 내장 digest 컬렉터를 켭니다. 기존 MySQL Custom digest 지표와 공통 필드가 일부 중복됩니다(의도된 선택)." >&2
            printf '%s- "--collect.perf_schema.eventsstatements"\n' "${_indent}"
            printf '%s- "--collect.perf_schema.eventsstatements.limit=20"\n' "${_indent}"
            printf '%s- "--collect.perf_schema.eventsstatements.timelimit=3600"\n' "${_indent}"
            printf '%s- "--collect.perf_schema.eventsstatements.digest_text_limit=0"\n' "${_indent}"
            ;;
        false)
            printf '%s- "--no-collect.perf_schema.eventsstatements"\n' "${_indent}"
            ;;
        *)
            log_error "MYSQL_ENABLE_EVENTS_STATEMENTS 는 true 또는 false 만 허용합니다 (현재: '${MYSQL_ENABLE_EVENTS_STATEMENTS}')" >&2
            return 1
            ;;
    esac
    case "${MYSQL_ENABLE_TABLE_LOCKS:-false}" in
        true)  printf '%s- "--collect.perf_schema.tablelocks"\n' "${_indent}" ;;
        false) printf '%s- "--no-collect.perf_schema.tablelocks"\n' "${_indent}" ;;
        *)
            log_error "MYSQL_ENABLE_TABLE_LOCKS 는 true 또는 false 만 허용합니다 (현재: '${MYSQL_ENABLE_TABLE_LOCKS}')" >&2
            return 1
            ;;
    esac
}


print_banner() {
    echo -e "${CYAN}"
    echo "╔══════════════════════════════════════════════════════════════╗"
    echo "║       AWS DB Monitoring Platform - Deployment                ║"
    echo "║       AWS DB 모니터링 플랫폼 - 배포                          ║"
    echo "╚══════════════════════════════════════════════════════════════╝"
    echo -e "${NC}"
}

# =============================================================================
# Parse Command-Line Arguments / 명령행 인수 파싱
# =============================================================================
parse_args() {
    while [[ $# -gt 0 ]]; do
        case $1 in
            --skip-eks)   SKIP_EKS=true; shift ;;
            --dry-run)    DRY_RUN=true; shift ;;
            --config)     CONFIG_FILE="$2"; shift 2 ;;
            --help|-h)
                echo "Usage: $0 [OPTIONS]"
                echo ""
                echo "Options:"
                echo "  --skip-eks    Skip EKS cluster creation (use existing cluster)"
                echo "  --dry-run     Validate configuration only, do not deploy"
                echo "  --config FILE Use alternate config file (default: config.yaml)"
                echo "  --help        Show this help message"
                exit 0
                ;;
            *) log_error "Unknown option: $1"; exit 1 ;;
        esac
    done
}

# =============================================================================
# Prerequisite Checks / 사전 요구사항 검사
# =============================================================================
check_prerequisites() {
    log_step "Checking prerequisites / 사전 요구사항 확인 중..."

    local missing=()

    # Check required CLI tools
    for tool in aws kubectl eksctl helm python3 jq; do
        if ! command -v "$tool" &>/dev/null; then
            missing+=("$tool")
        fi
    done

    if command -v python3 &>/dev/null && ! python3 -c 'import yaml' &>/dev/null; then
        missing+=("PyYAML (python3 import yaml)")
    fi

    # Install yq if not found (needed for YAML parsing)
    # yq가 없으면 자동 설치 (YAML 파싱에 필요)
    if ! command -v yq &>/dev/null; then
        log_warn "yq not found. Installing... / yq가 없습니다. 설치 중..."
        local os_type
        os_type="$(uname -s | tr '[:upper:]' '[:lower:]')"
        local arch
        arch="$(uname -m)"
        [[ "$arch" == "x86_64" ]] && arch="amd64"
        [[ "$arch" == "aarch64" ]] && arch="arm64"

        local yq_url="https://github.com/mikefarah/yq/releases/latest/download/yq_${os_type}_${arch}"
        # H-E: sudo 없이 ~/.local/bin 에 설치 (Cloud9 ec2-user·sudo 제한 환경 대응)
        mkdir -p "$HOME/.local/bin"
        if wget -qO "$HOME/.local/bin/yq" "$yq_url" && chmod +x "$HOME/.local/bin/yq"; then
            export PATH="$HOME/.local/bin:$PATH"
            log_info "yq installed to ~/.local/bin / yq 설치 완료 (~/.local/bin)"
        else
            missing+=("yq")
        fi
    fi

    if [[ ${#missing[@]} -gt 0 ]]; then
        log_error "Missing required tools / 필수 도구 누락: ${missing[*]}"
        log_error "Please install them before running this script."
        log_error "설치 후 다시 실행하세요."
        exit 1
    fi

    # Verify AWS credentials
    if ! aws sts get-caller-identity &>/dev/null; then
        log_error "AWS credentials not configured or expired."
        log_error "AWS 자격증명이 설정되지 않았거나 만료되었습니다."
        log_error "Run: aws configure (or set AWS_PROFILE)"
        exit 1
    fi

    local account_id
    account_id=$(aws sts get-caller-identity --query 'Account' --output text)
    log_info "AWS Account: ${account_id}"

    # IAM Identity Center is needed only when the selected backend uses AMG.
    local selected_backend
    selected_backend=$(yq '.backend.type // ""' "$CONFIG_FILE" 2>/dev/null || true)
    if [[ "$selected_backend" == "eks" ]]; then
        log_info "EKS Grafana backend — IAM Identity Center is not required / 별도 SSO 설정 불필요"
    elif aws sso-admin list-instances --region "${AWS_REGION:-$(aws configure get region)}" \
         --query 'Instances[0].InstanceArn' --output text 2>/dev/null | grep -q "arn:aws:sso"; then
        log_info "IAM Identity Center detected (AMG creation OK) / IAM Identity Center 활성화 확인"
    else
        log_warn "IAM Identity Center(AWS SSO) not detected — Amazon Managed Grafana 생성이 실패할 수 있습니다."
        log_warn "  AMG가 필요하면 콘솔에서 IAM Identity Center를 먼저 활성화하세요 (IAM Identity Center → Enable)."
        log_warn "  AMP/Exporter 등 나머지 구성만 사용하려면 그대로 진행해도 됩니다."
    fi

    log_info "All prerequisites satisfied / 모든 사전 요구사항 충족"
}

# =============================================================================
# Configuration Loading & Validation / 설정 로드 및 검증
# =============================================================================
# EXPORTER-HA-2: yq 불리언 플래그 안전 읽기.
#   mikefarah yq 의 `//`(alternative) 연산자는 LHS 가 null 일 때뿐 아니라 **false 일 때도**
#   RHS 로 대체한다(공식 문서 "either null or false", `false // "hello"` → hello).
#   따라서 `.flag // true` 는 명시한 false 를 조용히 true 로 바꿔 '비HA 를 골랐는데 HA 로 뜨는'
#   반대 방향 오류를 만든다. 존재 여부를 직접 보고 true/false 만 허용한다.
#   인자: $1=결과를 담을 변수명, $2=yq 경로식, $3=기본값(true|false).
#   stdout 이 아니라 '변수에 대입' 하는 이유: $( ) 안에서 exit 하면 서브셸만 종료되고
#   호출한 쪽은 빈 값으로 계속 진행한다(= 잘못된 값이 조용히 기본값처럼 동작). 함수 호출로
#   두면 불리언이 아닐 때 배포 자체가 즉시 중단된다.
_yq_bool() {
    local _raw _val
    _raw=$(yq "$2" "$CONFIG_FILE" 2>/dev/null || echo null)
    _raw=$(printf '%s' "$_raw" | tr -d '[:space:]')
    case "$_raw" in
        ""|null|"~") _val="$3" ;;
        true|True|TRUE)   _val=true ;;
        false|False|FALSE) _val=false ;;
        *) log_error "설정값 ${2} = '${_raw}' 은 true/false 가 아닙니다. 불리언만 허용합니다(기본값: ${3})."
           exit 1 ;;
    esac
    eval "$1=\$_val"
}

_load_auto_discovery_engines() {
    local raw
    raw=$(yq -o=json '.monitoring.auto_discovery' "$CONFIG_FILE" 2>/dev/null) || {
        log_error 'monitoring.auto_discovery.enabled_engines 읽기 실패'
        return 1
    }
    AUTO_DISCOVERY_ENGINES=$(printf '%s' "$raw" | python3 -c '
import json, sys
try:
    value = json.load(sys.stdin)
except (ValueError, UnicodeError):
    sys.exit(1)
allowed = {"mysql", "postgresql", "sqlserver", "redis", "dynamodb"}
if value is None:
    value = {}
if not isinstance(value, dict):
    sys.exit(1)
engines = value.get("enabled_engines", ["mysql", "postgresql"])
if not isinstance(engines, list) or any(not isinstance(v, str) or v not in allowed for v in engines) or len(engines) != len(set(engines)):
    sys.exit(1)
print(" ".join(engines) if engines else "none")
') || {
        log_error 'monitoring.auto_discovery.enabled_engines 는 중복 없는 엔진 목록이어야 합니다'
        return 1
    }
}

load_config() {
    log_step "Loading configuration / 설정 로드 중: ${CONFIG_FILE}"

    if [[ ! -f "$CONFIG_FILE" ]]; then
        log_error "Config file not found: ${CONFIG_FILE}"
        log_error "설정 파일을 찾을 수 없습니다: ${CONFIG_FILE}"
        exit 1
    fi

    # Load general settings
    PROJECT_NAME=$(yq '.project_name' "$CONFIG_FILE")
    AWS_REGION=$(yq '.aws_region' "$CONFIG_FILE")
    AWS_ACCOUNT_ID=$(yq '.aws_account_id' "$CONFIG_FILE")

    # Load EKS settings
    EKS_CLUSTER_NAME=$(yq '.eks.cluster_name' "$CONFIG_FILE")
    EKS_VERSION=$(yq '.eks.version' "$CONFIG_FILE")
    EKS_INSTANCE_TYPE=$(yq '.eks.node_instance_type' "$CONFIG_FILE")
    EKS_NODE_COUNT=$(yq '.eks.node_count' "$CONFIG_FILE")
    EKS_NODE_MIN=$(yq '.eks.node_min' "$CONFIG_FILE")
    EKS_NODE_MAX=$(yq '.eks.node_max' "$CONFIG_FILE")
    EKS_VPC_ID=$(yq '.eks.vpc_id' "$CONFIG_FILE")
    EKS_SUBNET_IDS=$(yq '.eks.subnet_ids | join(",")' "$CONFIG_FILE")

    # Load monitoring settings
    SCRAPE_INTERVAL=$(yq '.prometheus.scrape_interval' "$CONFIG_FILE")
    SCRAPE_TIMEOUT=$(yq '.prometheus.scrape_timeout' "$CONFIG_FILE")
    PROM_RETENTION=$(yq '.prometheus.retention' "$CONFIG_FILE")
    PROM_REQ_CPU=$(yq '.prometheus.resources.requests_cpu' "$CONFIG_FILE")
    PROM_REQ_MEM=$(yq '.prometheus.resources.requests_memory' "$CONFIG_FILE")
    PROM_LIM_CPU=$(yq '.prometheus.resources.limits_cpu' "$CONFIG_FILE")
    PROM_LIM_MEM=$(yq '.prometheus.resources.limits_memory' "$CONFIG_FILE")

    # BACKEND-EKS-1: 지표 저장·알림·대시보드 백엔드
    #   eks     (기본) EKS 위 Prometheus(보관 15일, PV) + Alertmanager → SNS + Grafana. AMP·AMG·IAM Identity Center 불필요
    #   managed        AMP(remote_write, 규칙·Alertmanager) + AMG (기존 방식)
    #   backend.type 이 없는 설정 파일: 이미 AMP 로 배포한 흔적(.generated/amp-workspace-id 또는 amp.existing_workspace_id)이
    #   있으면 managed 로 둔다(기존 배포를 조용히 바꾸지 않음). 없으면 eks.
    BACKEND=$(yq '.backend.type // ""' "$CONFIG_FILE")
    if [[ -z "$BACKEND" || "$BACKEND" == "null" ]]; then
        # AMP-MIRROR-1: .generated/amp-mirror 가 가리키는 워크스페이스는 eks 백엔드의 지표 미러다 — managed 배포 흔적이 아니다.
        if [[ -s "${SCRIPT_DIR}/.generated/amp-mirror" ]] \
            && [[ "$(cat "${SCRIPT_DIR}/.generated/amp-mirror")" == "$(cat "${SCRIPT_DIR}/.generated/amp-workspace-id" 2>/dev/null)" ]]; then
            BACKEND=eks
        elif [[ -s "${SCRIPT_DIR}/.generated/amp-workspace-id" ]] || [[ -n "$(yq '.amp.existing_workspace_id // ""' "$CONFIG_FILE")" ]]; then
            BACKEND=managed
            log_warn "backend.type 미지정 + 기존 AMP 배포 흔적 → managed(AMP·AMG) 유지. EKS 백엔드로 바꾸려면 backend.type: eks"
        else
            BACKEND=eks
        fi
    fi
    if [[ "$BACKEND" != "eks" && "$BACKEND" != "managed" ]]; then
        log_error "backend.type must be eks or managed (got: ${BACKEND})"; exit 1
    fi
    EKS_PROM_RETENTION=$(yq '.backend.eks.retention // "15d"' "$CONFIG_FILE")
    EKS_PROM_STORAGE=$(yq '.backend.eks.prometheus_storage // "100Gi"' "$CONFIG_FILE")
    EKS_GRAFANA_STORAGE=$(yq '.backend.eks.grafana_storage // "10Gi"' "$CONFIG_FILE")
    EKS_ALERTMANAGER_STORAGE=$(yq '.backend.eks.alertmanager_storage // "2Gi"' "$CONFIG_FILE")
    # AMP-MIRROR-1: eks 백엔드는 그대로 두고(EKS 안 Prometheus·Alertmanager·Grafana), 같은 지표를 AMP 워크스페이스에도 보낸다.
    #   AI 장애 대응(조사·임계치 자동 분석)은 지표를 AMP 에서만 읽는다. 기본값은 끔 — 켜지 않으면 기존 eks 배포와 같다.
    #   scope: database(기본) = DB 지표(db_engine 라벨이 있는 계열, 기록 규칙 결과(dbha:* 등), aws_* CloudWatch 계열, ALERTS)만 / all = 전부
    AMP_MIRROR_ENABLED=false; AMP_MIRROR_EXISTING_ID=""; AMP_MIRROR_WORKSPACE_NAME=""; AMP_MIRROR_SCOPE=database
    if [[ "$BACKEND" == "eks" ]]; then
        _yq_bool AMP_MIRROR_ENABLED '.backend.eks.amp_mirror.enabled' false
    fi
    if [[ "$AMP_MIRROR_ENABLED" == "true" ]]; then
        AMP_MIRROR_EXISTING_ID=$(yq '.backend.eks.amp_mirror.existing_workspace_id // ""' "$CONFIG_FILE")
        AMP_MIRROR_WORKSPACE_NAME=$(yq '.backend.eks.amp_mirror.workspace_name // ""' "$CONFIG_FILE")
        AMP_MIRROR_SCOPE=$(yq '.backend.eks.amp_mirror.scope // "database"' "$CONFIG_FILE")
        [[ -n "$AMP_MIRROR_WORKSPACE_NAME" && "$AMP_MIRROR_WORKSPACE_NAME" != "null" ]] || AMP_MIRROR_WORKSPACE_NAME="${EKS_CLUSTER_NAME}-metrics"
        if [[ -n "$AMP_MIRROR_EXISTING_ID" && ! "$AMP_MIRROR_EXISTING_ID" =~ ^ws-[A-Za-z0-9-]{1,64}$ ]]; then
            log_error "backend.eks.amp_mirror.existing_workspace_id 형식이 올바르지 않습니다 (예: ws-xxxxxxxx-…): ${AMP_MIRROR_EXISTING_ID}"; exit 1
        fi
        if [[ ! "$AMP_MIRROR_WORKSPACE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]]; then
            log_error "backend.eks.amp_mirror.workspace_name 은 영문·숫자·._- 100자 이내여야 합니다: ${AMP_MIRROR_WORKSPACE_NAME}"; exit 1
        fi
        if [[ "$AMP_MIRROR_SCOPE" != "database" && "$AMP_MIRROR_SCOPE" != "all" ]]; then
            log_error "backend.eks.amp_mirror.scope must be database or all (got: ${AMP_MIRROR_SCOPE})"; exit 1
        fi
    fi
    log_info "Metrics backend / 지표 백엔드: ${BACKEND}$([[ "$BACKEND" == eks ]] && echo " (Prometheus 보관 ${EKS_PROM_RETENTION}, PV ${EKS_PROM_STORAGE})")"
    [[ "$AMP_MIRROR_ENABLED" != "true" ]] || log_info "AMP mirror / AI 장애 대응용 지표 미러: 켬 (범위 ${AMP_MIRROR_SCOPE})"

    # EXPORTER-HA-1: DB Exporter 는 기본 HA(2 replica) 로 배포한다.
    #   같은 DB 를 2개 Exporter 가 동시에 수집하고, 하나가 죽어도 남은 하나의 시계열이
    #   끊기지 않아야 차트/AI 판정이 유지된다(레코딩 룰이 max without(pod) 로 중복 제거).
    #   monitoring.exporter_ha: false 를 '명시'한 경우에만 1개로 내린다(비HA = 단일 장애점).
    _yq_bool EXPORTER_HA '.monitoring.exporter_ha' true
    local _rep_raw
    _rep_raw=$(yq '.monitoring.default_replicas' "$CONFIG_FILE" 2>/dev/null || echo null)
    _rep_raw=$(printf '%s' "$_rep_raw" | tr -d '[:space:]')
    [[ -z "$_rep_raw" || "$_rep_raw" == "null" || "$_rep_raw" == "~" ]] && _rep_raw=2
    if [[ "$EXPORTER_HA" == "true" ]]; then
        # EXPORTER-HA-2: HA 를 켠 상태에서 replica 수가 1/0/음수/비정수면 HA 가 성립하지 않는다.
        #   조용히 1개로 띄우고 'HA' 라고 보고하면 단일 장애점을 HA 로 오인하므로 즉시 실패시킨다.
        if [[ ! "$_rep_raw" =~ ^[0-9]+$ ]]; then
            log_error "monitoring.default_replicas = '${_rep_raw}' 은 정수가 아닙니다. HA(기본) 모드에서는 2 이상의 정수가 필요합니다."
            exit 1
        fi
        if (( _rep_raw < 2 )); then
            log_error "monitoring.default_replicas = ${_rep_raw} 은 HA 모드에서 허용되지 않습니다(2 이상 필요). 단일 Exporter 로 운영하려면 monitoring.exporter_ha: false 를 명시하십시오 — 그 경우 해당 DB 메트릭은 Pod 1개 장애로 끊깁니다."
            exit 1
        fi
        EXPORTER_REPLICAS="$_rep_raw"
    else
        EXPORTER_REPLICAS=1
        log_warn "monitoring.exporter_ha=false (명시) — Exporter 를 1개로 배포합니다. Exporter Pod 1개가 죽으면 해당 DB 메트릭이 끊깁니다(차트/AI 판정 공백)."
    fi
    log_info "Exporter HA: ${EXPORTER_HA} (DB exporter replicas=${EXPORTER_REPLICAS})"

    # GRADE-SPLIT: 서버 등급 기본값 (databases.<engine>[i].grade 가 없을 때)
    DEFAULT_GRADE=$(yq '.monitoring.default_grade // "gold"' "$CONFIG_FILE")
    case "$DEFAULT_GRADE" in gold|silver|bronze|none) ;; *) log_warn "monitoring.default_grade='${DEFAULT_GRADE}' 무효 → gold"; DEFAULT_GRADE=gold;; esac
    log_info "Custom metrics default grade: ${DEFAULT_GRADE}"

    if [[ -n "${DBOPS_CENTRAL_WORKSPACE:-}" || -e "${CONSOLE_DATA_DIR:-${SCRIPT_DIR}/.console}/central-binding.json" \
        || -L "${CONSOLE_DATA_DIR:-${SCRIPT_DIR}/.console}/central-binding.json" ]]; then
        python3 -I -B -c 'import sys,yaml
config=yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
monitoring=config.get("monitoring") or {} if isinstance(config,dict) else None
cloudwatch=monitoring.get("cloudwatch") or {} if isinstance(monitoring,dict) else None
if not isinstance(cloudwatch,dict) or cloudwatch.get("scope","declared") not in ("declared","account"):
    sys.exit("monitoring.cloudwatch.scope must be declared or account")' "$CONFIG_FILE" || exit 1
    else
        python3 "${SCRIPT_DIR}/scripts/cloudwatch-scope.py" --config "$CONFIG_FILE" --validate || exit 1
    fi

    # --- 자동 발견(Auto-Discovery) 설정 (Stage A) ---
    # 기본 enabled=false. false 면 자동 발견 미설치(기존 관리 CronJob 이 있으면 suspend).
    _yq_bool AUTO_DISCOVERY_ENABLED '.monitoring.auto_discovery.enabled' false
    AUTO_DISCOVERY_IMAGE=$(yq '.monitoring.auto_discovery.image // ""' "$CONFIG_FILE" 2>/dev/null || echo "")
    AUTO_DISCOVERY_SCHEDULE=$(yq '.monitoring.auto_discovery.schedule // "*/5 * * * *"' "$CONFIG_FILE" 2>/dev/null || echo "*/5 * * * *")
    _load_auto_discovery_engines || exit 1
    _yq_bool AUTO_DISCOVERY_CLEANUP '.monitoring.auto_discovery.auto_cleanup' false
    AUTO_DISCOVERY_SECRET_PATTERN=$(yq '.monitoring.auto_discovery.secret_name_pattern // "/db-monitoring/{identifier}/credentials"' "$CONFIG_FILE" 2>/dev/null || echo "/db-monitoring/{identifier}/credentials")
    AUTO_DISCOVERY_AURORA_SECRET_STRATEGY=$(yq '.monitoring.auto_discovery.aurora_secret_strategy // "instance_then_cluster"' "$CONFIG_FILE" 2>/dev/null || echo "instance_then_cluster")
    # §3-1 확장수집(E+) 옵션 — 자동발견 CronJob 으로 전달(기본 OFF 유지, 사용자가 켠 값만 반영).
    _yq_bool AUTO_DISCOVERY_MYSQL_EVENTS_STATEMENTS '.monitoring.auto_discovery.mysql_enable_events_statements' false
    _yq_bool AUTO_DISCOVERY_MYSQL_TABLE_LOCKS '.monitoring.auto_discovery.mysql_enable_table_locks' false
    _yq_bool AUTO_DISCOVERY_PG_WAL_RECEIVER '.monitoring.auto_discovery.pg_enable_wal_receiver' false
    # 빈/누락 방어 (if/then/fi — set -e 아래서 안전)
    if [ -z "${AUTO_DISCOVERY_IMAGE}" ] || [ "${AUTO_DISCOVERY_IMAGE}" = "null" ]; then AUTO_DISCOVERY_IMAGE=""; fi
    export AUTO_DISCOVERY_ENABLED AUTO_DISCOVERY_IMAGE AUTO_DISCOVERY_SCHEDULE AUTO_DISCOVERY_ENGINES AUTO_DISCOVERY_CLEANUP AUTO_DISCOVERY_SECRET_PATTERN AUTO_DISCOVERY_AURORA_SECRET_STRATEGY
    export AUTO_DISCOVERY_MYSQL_EVENTS_STATEMENTS AUTO_DISCOVERY_MYSQL_TABLE_LOCKS AUTO_DISCOVERY_PG_WAL_RECEIVER
    if [[ "${AUTO_DISCOVERY_ENABLED}" == "true" ]]; then
        # [Stage B] enabled=true 선행조건: 전용 이미지의 ECR URI + SHA-256 digest 필수 (deploy.sh 내부 Docker 빌드 금지).
        #   형식 검증 실패(빈 image / digest 누락 / 잘못된 digest / repo 경로 없음)는 '준비 단계'에서 즉시 차단한다
        #   (어떤 배포도 시작하기 전, --dry-run 도 load_config 를 거치므로 함께 차단). 실제 설치/활성화는
        #   Phase 5 뒤 deploy_auto_discovery 가 수행한다(검증 Job 성공 시에만 CronJob 활성화).
        if [ -z "${AUTO_DISCOVERY_IMAGE}" ]; then
            log_error "monitoring.auto_discovery.enabled=true 인데 image 가 비어 있습니다. '<registry>/<repo>@sha256:<64 hex>' 형식의 사전 빌드 이미지가 필요합니다(scripts/mirror-images-to-ecr.sh)."
            exit 1
        fi
        _ad_img_ok=0
        # 형식: <registry>/<repo>[:tag]@sha256:<64 hex>.
        case "${AUTO_DISCOVERY_IMAGE}" in
            *@sha256:*)
                _ad_digest="${AUTO_DISCOVERY_IMAGE##*@sha256:}"
                _ad_repo="${AUTO_DISCOVERY_IMAGE%@sha256:*}"
                if printf '%s' "${_ad_digest}" | grep -qE '^[0-9a-f]{64}$' && [ -n "${_ad_repo}" ] && printf '%s' "${_ad_repo}" | grep -q '/'; then
                    _ad_img_ok=1
                fi
                ;;
        esac
        if [ "${_ad_img_ok}" -ne 1 ]; then
            log_error "monitoring.auto_discovery.image='${AUTO_DISCOVERY_IMAGE}' 형식 오류. '<registry>/<repo>@sha256:<64 hex>' 형식의 digest 고정 이미지여야 합니다(태그만 지정·digest 누락·잘못된 digest 모두 거부)."
            exit 1
        fi
        log_info "Auto-Discovery: ENABLED (image=${AUTO_DISCOVERY_IMAGE}, schedule='${AUTO_DISCOVERY_SCHEDULE}', engines='${AUTO_DISCOVERY_ENGINES}', cleanup=${AUTO_DISCOVERY_CLEANUP}) — 설치/활성화는 Phase 5 뒤 deploy_auto_discovery."
    else
        log_info "Auto-Discovery: disabled (기본) — 자동 발견 미설치. 기존에 '이 플랫폼이 설치한' db-discovery CronJob 이 있으면 suspend."
    fi

    # --- 일일 파라미터·스키마 변경 보고 수집기 (monitoring.daily_reporting) ---
    #   실제 설치는 setup_alerting 뒤 deploy_daily_reporting 이 한다. 형식 오류는 어떤 배포도 시작하기 전에 막는다.
    _yq_bool DAILY_REPORTING_ENABLED '.monitoring.daily_reporting.enabled' false
    DAILY_REPORTING_IMAGE=$(yq '.monitoring.daily_reporting.image // ""' "$CONFIG_FILE" 2>/dev/null || echo "")
    DAILY_REPORTING_STORAGE_CLASS=$(yq '.monitoring.daily_reporting.storage_class // "gp3"' "$CONFIG_FILE" 2>/dev/null || echo "gp3")
    DAILY_REPORTING_STATE_SIZE=$(yq '.monitoring.daily_reporting.state_size // "1Gi"' "$CONFIG_FILE" 2>/dev/null || echo "1Gi")
    if [ -z "${DAILY_REPORTING_IMAGE}" ] || [ "${DAILY_REPORTING_IMAGE}" = "null" ]; then DAILY_REPORTING_IMAGE=""; fi
    if [[ "${DAILY_REPORTING_ENABLED}" == "true" ]]; then
        if [[ "${NAMESPACE}" != "db-monitoring" ]]; then
            log_error "monitoring.daily_reporting.enabled=true 는 네임스페이스 db-monitoring 에서만 지원합니다(현재 ${NAMESPACE}). 중앙 콘솔이 수집기 설정을 db-monitoring 에만 게시하므로 이 변형에서는 enabled=false 로 두세요."
            exit 1
        fi
        # deploy_daily_reporting 이 쓰는 설치 도구. installer 단독 릴리스에는 없어 Phase 6.5 에서야 멈추던 것을 여기서 막는다.
        _dr_tools="${SCRIPT_DIR}/../ai-agent/setup"
        if [[ ! -f "${_dr_tools}/daily-reporting-install.py" || ! -f "${_dr_tools}/render-daily-reporting.py" ]]; then
            log_error "monitoring.daily_reporting.enabled=true 이지만 일일 보고 설치 도구가 없습니다: ${_dr_tools}/{daily-reporting-install.py,render-daily-reporting.py}. 일일 보고 수집기는 installer/ 옆에 저장소 루트 ai-agent/ 가 있는 통합 릴리스 전용입니다. installer 단독 릴리스에서는 enabled=false 로 두세요."
            exit 1
        fi
        # 중앙 콘솔은 바인딩 image 가 이 계정·리전 ECR <프로젝트>/daily-reporting 저장소의 digest 일 때만 받는다
        _dr_image_prefix="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/${PROJECT_NAME}/daily-reporting@sha256:"
        _dr_image_digest="${DAILY_REPORTING_IMAGE#"${_dr_image_prefix}"}"
        if [[ "${DAILY_REPORTING_IMAGE}" != "${_dr_image_prefix}"* || ! "${_dr_image_digest}" =~ ^[0-9a-f]{64}$ ]]; then
            log_error "monitoring.daily_reporting.image='${DAILY_REPORTING_IMAGE}' 형식 오류. '${_dr_image_prefix}<64 hex>' 형식만 받습니다: 설치 콘솔 [이미지 준비]가 기록한 값 또는 같은 ECR 저장소에 직접 올린 digest. 다른 계정·리전·저장소 이미지나 태그만 지정한 값은 중앙 콘솔이 바인딩을 거부하므로 막습니다."
            exit 1
        fi
        if ! printf '%s' "${DAILY_REPORTING_STORAGE_CLASS}" | grep -qE '^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$'; then
            log_error "monitoring.daily_reporting.storage_class='${DAILY_REPORTING_STORAGE_CLASS}' 형식 오류(Kubernetes 이름)."
            exit 1
        fi
        if ! printf '%s' "${DAILY_REPORTING_STATE_SIZE}" | grep -qE '^[1-9][0-9]{0,3}(Mi|Gi)$'; then
            log_error "monitoring.daily_reporting.state_size='${DAILY_REPORTING_STATE_SIZE}' 형식 오류(예: 1Gi)."
            exit 1
        fi
        if [[ ${#PROJECT_NAME} -gt 0 && $(( ${#PROJECT_NAME} + ${#AWS_ACCOUNT_ID} + ${#AWS_REGION} + 8 )) -gt 63 ]]; then
            log_error "일일 보고 S3 버킷 이름(${PROJECT_NAME}-daily-${AWS_ACCOUNT_ID}-${AWS_REGION})이 63자를 넘습니다. project_name 을 줄여야 일일 보고를 켤 수 있습니다."
            exit 1
        fi
        if [[ $(( ${#PROJECT_NAME} + ${#EKS_CLUSTER_NAME} + 22 )) -gt 64 ]]; then
            log_error "일일 보고 IAM 역할 이름(${PROJECT_NAME}-${EKS_CLUSTER_NAME}-daily-reporting-role)이 64자를 넘습니다. project_name 또는 eks.cluster_name 을 줄이세요."
            exit 1
        fi
        log_info "Daily reporting: ENABLED (image=${DAILY_REPORTING_IMAGE}, storage_class=${DAILY_REPORTING_STORAGE_CLASS}, state_size=${DAILY_REPORTING_STATE_SIZE}). 설치는 setup_alerting 뒤 deploy_daily_reporting."
    else
        log_info "Daily reporting: disabled (기본). 이 플랫폼이 만든 수집기가 있으면 replicas 0 으로 둡니다."
    fi
    export DAILY_REPORTING_ENABLED DAILY_REPORTING_IMAGE DAILY_REPORTING_STORAGE_CLASS DAILY_REPORTING_STATE_SIZE

    AMP_WORKSPACE_NAME=$(yq '.amp.workspace_name' "$CONFIG_FILE")
    AMP_EXISTING_ID=$(yq '.amp.existing_workspace_id // ""' "$CONFIG_FILE")

    AMG_WORKSPACE_NAME=$(yq '.grafana.workspace_name' "$CONFIG_FILE")
    AMG_EXISTING_ID=$(yq '.grafana.existing_workspace_id // ""' "$CONFIG_FILE")

    # Load alerting settings
    ALERTING_ENABLED=$(yq '.alerting.enabled' "$CONFIG_FILE")
    SNS_TOPIC_NAME=$(yq '.alerting.sns_topic_name' "$CONFIG_FILE")
    SLACK_WEBHOOK=$(yq '.alerting.slack_webhook_url // ""' "$CONFIG_FILE")

    # Load network settings
    CREATE_VPC_PEERING=$(yq '.network.create_vpc_peering' "$CONFIG_FILE")

    # R7-DEP-021: 배포 식별자(account/region/project/EKS)를 fingerprint 로 기록 → cleanup 이 교차 삭제 전 대조
    mkdir -p "${SCRIPT_DIR}/.generated"
    printf '%s|%s|%s|%s\n' "$AWS_ACCOUNT_ID" "$AWS_REGION" "$PROJECT_NAME" "$EKS_CLUSTER_NAME" > "${SCRIPT_DIR}/.generated/deploy-fingerprint"
    log_info "Configuration loaded / 설정 로드 완료"
}

validate_config() {
    log_step "Validating configuration / 설정 검증 중..."

    local errors=0

    # Required fields / 필수 필드
    if [[ -z "$PROJECT_NAME" || "$PROJECT_NAME" == "null" ]]; then
        log_error "project_name is required / project_name은 필수입니다"; errors=$((errors+1))
    fi
    if [[ -z "$AWS_REGION" || "$AWS_REGION" == "null" ]]; then
        log_error "aws_region is required / aws_region은 필수입니다"; errors=$((errors+1))
    fi
    if [[ -z "$AWS_ACCOUNT_ID" || "$AWS_ACCOUNT_ID" == "null" ]]; then
        log_error "aws_account_id is required / aws_account_id는 필수입니다"; errors=$((errors+1))
    fi
    if [[ -z "$EKS_VPC_ID" || "$EKS_VPC_ID" == "null" ]]; then
        log_error "eks.vpc_id is required / eks.vpc_id는 필수입니다"; errors=$((errors+1))
    fi
    if [[ -z "$EKS_SUBNET_IDS" || "$EKS_SUBNET_IDS" == "null" ]]; then
        log_error "eks.subnet_ids is required (min 2 subnets) / eks.subnet_ids는 필수입니다 (최소 2개 서브넷)"; errors=$((errors+1))
    fi

    # Check at least one database is configured
    # 최소 하나의 데이터베이스가 설정되어 있는지 확인
    local db_count=0
    db_count=$((
        $(yq '.databases.aurora_mysql | length' "$CONFIG_FILE") +
        $(yq '.databases.aurora_postgresql | length' "$CONFIG_FILE") +
        $(yq '.databases.rds_sqlserver | length' "$CONFIG_FILE") +
        $(yq '.databases.rds_oracle | length // 0' "$CONFIG_FILE") +
        $(yq '.databases.elasticache_redis | length' "$CONFIG_FILE") +
        $(yq '.databases.dynamodb | length' "$CONFIG_FILE")
    ))

    if [[ $db_count -eq 0 ]]; then
        log_error "No databases configured. Add at least one database to monitor."
        log_error "데이터베이스가 설정되지 않았습니다. 최소 하나의 DB를 추가하세요."
        errors=$((errors+1))
    fi

    # E2E4-M8: SQL Server 선택 키 database 는 자원을 만들기 전에 검사한다(잘못된 값 → 부분 배포 방지).
    #   deploy_sqlserver_exporters 에도 같은 검사가 남아 있다(직접 호출 대비).
    local _ss_n _ss_i _ss_db
    _ss_n=$(yq '.databases.rds_sqlserver | length' "$CONFIG_FILE")
    for ((_ss_i=0; _ss_i<${_ss_n:-0}; _ss_i++)); do
        _ss_db=$(yq ".databases.rds_sqlserver[${_ss_i}].database // \"\"" "$CONFIG_FILE")
        if [[ -n "$_ss_db" && ! "$_ss_db" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
            log_error "databases.rds_sqlserver[${_ss_i}].database: 영문·숫자·_ . - 만, 첫 글자는 영문·숫자·_, 128자 이내 (got: ${_ss_db})"
            errors=$((errors+1))
        fi
    done

    if [[ $errors -gt 0 ]]; then
        log_error "Configuration validation failed with ${errors} error(s)."
        log_error "설정 검증 실패: ${errors}개 오류"
        exit 1
    fi

    log_info "Configuration valid / 설정 검증 완료 (${db_count} database targets)"
}

# =============================================================================
# EKS Cluster Deployment / EKS 클러스터 배포
# =============================================================================
deploy_eks_cluster() {
    # kubeconfig for the steps that follow. A central-bound console (DBOPS_REDEPLOY_HELPER set) runs the
    # redeploy preflight right after this phase; it accepts only a dedicated single-context kubeconfig whose
    # cluster entry is the EKS ARN and whose context alias is the cluster name (the same alias the console
    # host pins in .dbops-state/kube-pin.env). eksctl writes "<cluster>.<region>.eksctl.io" names and a plain
    # update-kubeconfig appends an ARN-named context, so both fail closed there. In that mode the file is
    # rebuilt in a private temporary folder and moved into place. Only a file whose every cluster is this EKS
    # cluster (eksctl name or ARN of this account and region) and whose every user belongs to one of its contexts
    # is replaced; anything else is left untouched and the phase stops (checked before eksctl runs as well, so a
    # foreign file never costs a cluster creation, and eksctl itself does not write the file in that mode).
    # Outside that mode nothing changes.
    _dbops_kubeconfig_state() {   # "absent", the sha256 of a regular file, or "unsafe"
        if [[ ! -e "$1" && ! -L "$1" ]]; then
            echo absent
        elif [[ -f "$1" && ! -L "$1" ]]; then
            sha256sum < "$1" | cut -d' ' -f1
        else
            echo unsafe
        fi
    }

    _dbops_kubeconfig_guard() {
        local target="${KUBECONFIG:-}" parent
        parent=${target%/*}
        if [[ "$target" != /* || "$target" == *:* || -L "$target" || -d "$target" || -z "$parent" \
                || ! -d "$parent" || "$(cd -P -- "$parent" 2>/dev/null && pwd)" != "$parent" ]]; then
            log_error "중앙 재배포: 전용 kubeconfig 경로(KUBECONFIG 절대 경로 하나)가 필요합니다"
            return 1
        fi
        _DBOPS_KUBECONFIG_STATE=$(_dbops_kubeconfig_state "$target")
        if [[ "$_DBOPS_KUBECONFIG_STATE" == unsafe ]]; then
            log_error "중앙 재배포: 전용 kubeconfig 경로(KUBECONFIG 절대 경로 하나)가 필요합니다"
            return 1
        fi
        if [[ ! "${AWS_ACCOUNT_ID:-}" =~ ^[0-9]{12}$ ]]; then
            log_error "중앙 재배포: kubeconfig 확인에 필요한 aws_account_id 가 없습니다"
            return 1
        fi
        if [[ -e "$target" ]] && ! python3 -I -B -c '
import sys, yaml
path, cluster, region, account = sys.argv[1:5]
with open(path, encoding="utf-8") as stream:
    doc = yaml.safe_load(stream) or {}
if not isinstance(doc, dict):
    sys.exit(1)
rows = {key: doc.get(key) or [] for key in ("clusters", "contexts", "users")}
if any(not isinstance(v, list) or len(v) > 8 or not all(isinstance(r, dict) for r in v) for v in rows.values()):
    sys.exit(1)
own = {cluster + "." + region + ".eksctl.io"}
own |= {"arn:%s:eks:%s:%s:cluster/%s" % (p, region, account, cluster) for p in ("aws", "aws-cn", "aws-us-gov")}
names = [r.get("name") for r in rows["clusters"]]
users = [r.get("name") for r in rows["users"]]
refs = [r.get("context") for r in rows["contexts"]]
if not all(n in own for n in names) or not all(isinstance(r, dict) and r.get("cluster") in names
                                               and r.get("user") in users for r in refs):
    sys.exit(1)
sys.exit(0 if all(u in {r["user"] for r in refs} for u in users) else 1)' "$target" "$EKS_CLUSTER_NAME" "$AWS_REGION" "$AWS_ACCOUNT_ID"; then
            log_error "중앙 재배포: 기존 kubeconfig에 이 클러스터 외의 항목이 있어 교체하지 않습니다"
            return 1
        fi
    }

    _dbops_eks_kubeconfig() {
        if [[ -z "${DBOPS_REDEPLOY_HELPER:-}" ]]; then
            aws eks update-kubeconfig --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION"
            return
        fi
        _dbops_kubeconfig_guard || return 1
        local target="$KUBECONFIG" folder
        folder=$(mktemp -d "${target%/*}/.dbops-kubeconfig.XXXXXX") || return 1
        if ! aws eks update-kubeconfig --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION" \
                --kubeconfig "${folder}/config" --alias "$EKS_CLUSTER_NAME" >/dev/null \
                || ! chmod 600 "${folder}/config"; then
            rm -rf "$folder"
            log_error "중앙 재배포: 전용 kubeconfig를 만들지 못했습니다"
            return 1
        fi
        # The file may not change between the check and the move (a directory or another writer would otherwise
        # receive the new credentials); -T never moves into a directory.
        if [[ "$(_dbops_kubeconfig_state "$target")" != "$_DBOPS_KUBECONFIG_STATE" ]] \
                || ! mv -fT "${folder}/config" "$target"; then
            rm -rf "$folder"
            log_error "중앙 재배포: 확인 중 kubeconfig가 바뀌어 교체하지 않습니다"
            return 1
        fi
        rmdir "$folder"
        log_info "kubeconfig: ${EKS_CLUSTER_NAME} 전용 컨텍스트로 갱신 / dedicated context updated"
    }

    if [[ "$SKIP_EKS" == "true" ]]; then
        log_step "Skipping EKS creation (--skip-eks) / EKS 생성 건너뜀"
        # Verify cluster exists and configure kubectl
        if ! eksctl get cluster --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION" &>/dev/null; then
            log_error "Cluster '${EKS_CLUSTER_NAME}' not found. Remove --skip-eks to create it."
            exit 1
        fi
        _dbops_eks_kubeconfig || exit 1
        return
    fi

    log_step "Creating EKS cluster / EKS 클러스터 생성 중: ${EKS_CLUSTER_NAME}"
    log_detail "This typically takes 15-20 minutes / 보통 15-20분 소요됩니다"

    # Generate eksctl cluster config
    local eksctl_config="${SCRIPT_DIR}/.generated/eksctl-cluster.yaml"
    mkdir -p "${SCRIPT_DIR}/.generated"

    cat > "$eksctl_config" <<EOF
apiVersion: eksctl.io/v1alpha5
kind: ClusterConfig

autoModeConfig:
  enabled: false

metadata:
  name: ${EKS_CLUSTER_NAME}
  region: ${AWS_REGION}
  version: "${EKS_VERSION}"
  tags:
    Project: ${PROJECT_NAME}
    ManagedBy: db-monitoring-platform

vpc:
  id: "${EKS_VPC_ID}"
  subnets:
    private:
$(echo "$EKS_SUBNET_IDS" | tr ',' '\n' | while read -r subnet; do
    echo "      ${subnet}:"
    echo "        id: ${subnet}"
done)

managedNodeGroups:
  - name: monitoring-nodes
    instanceType: ${EKS_INSTANCE_TYPE}
    desiredCapacity: ${EKS_NODE_COUNT}
    minSize: ${EKS_NODE_MIN}
    maxSize: ${EKS_NODE_MAX}
    privateNetworking: true
    volumeSize: 50
    volumeType: gp3
    labels:
      role: monitoring
    tags:
      Project: ${PROJECT_NAME}
    iam:
      withAddonPolicies:
        cloudWatch: true

iam:
  withOIDC: true

addons:
  - name: vpc-cni
    version: latest
  - name: coredns
    version: latest
  - name: kube-proxy
    version: latest
  - name: aws-ebs-csi-driver
    version: latest
    wellKnownPolicies:
      ebsCSIController: true
EOF

    if [[ -n "${DBOPS_REDEPLOY_HELPER:-}" ]]; then
        # eksctl must not merge into the dedicated file; it is rebuilt (or kept as it was) right after
        _dbops_kubeconfig_guard || exit 1
        eksctl create cluster -f "$eksctl_config" --write-kubeconfig=false
        _dbops_eks_kubeconfig || exit 1
    else
        eksctl create cluster -f "$eksctl_config"
    fi

    # Verify cluster is ready
    if ! kubectl get nodes &>/dev/null; then
        log_error "EKS cluster created but kubectl cannot connect."
        exit 1
    fi

    local node_count
    node_count=$(kubectl get nodes --no-headers | wc -l)
    log_info "EKS cluster ready with ${node_count} nodes / EKS 클러스터 준비 완료 (${node_count}개 노드)"
}

# =============================================================================
# Namespace & Foundations / 네임스페이스 및 기본 설정
# =============================================================================
setup_namespace() {
    log_step "Creating namespace / 네임스페이스 생성: ${NAMESPACE}"

    kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f -

    # Label the namespace for network policies
    kubectl label namespace "$NAMESPACE" \
        app.kubernetes.io/part-of=db-monitoring \
        --overwrite
}

# =============================================================================
# Amazon Managed Prometheus (AMP) / AMP 워크스페이스
# =============================================================================
deploy_amp() {
    log_step "Setting up Amazon Managed Prometheus / AMP 설정 중..."

    if [[ -n "$AMP_EXISTING_ID" && "$AMP_EXISTING_ID" != "null" ]]; then
        AMP_WORKSPACE_ID="$AMP_EXISTING_ID"
        log_info "Using existing AMP workspace: ${AMP_WORKSPACE_ID}"
        # R7-DEP-012: 재사용 workspace 는 cleanup 기본 보존 대상 (우리가 만든 게 아님)
        # 이전 실행이 만든 것을 다시 쓰는 경우(설치 콘솔 등이 .generated 의 ID를 existing 으로 넘김)는 소유권을 유지한다
        if [[ "$(cat "${SCRIPT_DIR}/.generated/amp-workspace-id" 2>/dev/null)" == "${AMP_WORKSPACE_ID}" \
              && "$(cat "${SCRIPT_DIR}/.generated/amp-created-by-us" 2>/dev/null)" == "true" ]]; then
            log_info "AMP workspace was created by a previous run of this platform — ownership kept"
        else
            echo "false" > "${SCRIPT_DIR}/.generated/amp-created-by-us"
        fi
    else
        log_detail "Creating AMP workspace: ${AMP_WORKSPACE_NAME}"
        local amp_response
        amp_response=$(aws amp create-workspace \
            --alias "$AMP_WORKSPACE_NAME" \
            --region "$AWS_REGION" \
            --tags "Project=${PROJECT_NAME},ManagedBy=db-monitoring-platform" \
            --output json)

        AMP_WORKSPACE_ID=$(echo "$amp_response" | jq -r '.workspaceId')

        # Wait for workspace to be active
        log_detail "Waiting for AMP workspace to become active..."
        aws amp wait workspace-active \
            --workspace-id "$AMP_WORKSPACE_ID" \
            --region "$AWS_REGION" 2>/dev/null || \
        # Fallback: manual wait if 'wait' command not available
        for i in $(seq 1 30); do
            local status
            status=$(aws amp describe-workspace \
                --workspace-id "$AMP_WORKSPACE_ID" \
                --region "$AWS_REGION" \
                --query 'workspace.status.statusCode' \
                --output text)
            if [[ "$status" == "ACTIVE" ]]; then break; fi
            sleep 5
        done

        log_info "AMP workspace created: ${AMP_WORKSPACE_ID}"
    fi

    AMP_ENDPOINT="https://aps-workspaces.${AWS_REGION}.amazonaws.com/workspaces/${AMP_WORKSPACE_ID}/"
    AMP_REMOTE_WRITE_URL="${AMP_ENDPOINT}api/v1/remote_write"

    # Save workspace ID for cleanup
    echo "$AMP_WORKSPACE_ID" > "${SCRIPT_DIR}/.generated/amp-workspace-id"
    # R7-DEP-012: 신규 생성 시에만 소유권 true (재사용 분기에서 이미 false 기록)
    [[ -f "${SCRIPT_DIR}/.generated/amp-created-by-us" ]] || echo "true" > "${SCRIPT_DIR}/.generated/amp-created-by-us"
}

# =============================================================================
# AMP-MIRROR-1: eks 백엔드의 지표 미러 워크스페이스
#   워크스페이스 생성·재사용·소유권 기록은 deploy_amp(managed 와 같은 코드·같은 .generated 파일)를 그대로 쓴다.
#   다른 점: 규칙·Alertmanager 는 AMP 에 싣지 않는다(EKS 안 Prometheus 가 평가한 dbha:* 결과가 remote_write 로 함께 간다).
#   .generated/amp-mirror 에 워크스페이스 ID 를 남겨, 다음 실행·정리가 이 흔적을 managed 배포로 읽지 않게 한다.
# =============================================================================
deploy_amp_mirror() {
    log_step "Setting up the AMP metrics mirror for the EKS backend / AI 장애 대응용 AMP 지표 미러 설정 중..."
    local previous status
    previous=$(cat "${SCRIPT_DIR}/.generated/amp-workspace-id" 2>/dev/null || true)
    if [[ -n "$AMP_MIRROR_EXISTING_ID" ]]; then
        AMP_EXISTING_ID="$AMP_MIRROR_EXISTING_ID"
    elif [[ -n "$previous" ]]; then
        # 앞선 실행이 쓰던 워크스페이스를 다시 쓴다(재배포마다 새로 만들지 않는다). 없어졌을 때만 새로 만든다.
        if status=$(aws amp describe-workspace --workspace-id "$previous" --region "$AWS_REGION" \
                --query 'workspace.status.statusCode' --output text 2>&1); then
            if [[ "$status" != "ACTIVE" ]]; then
                log_error "AMP 미러 워크스페이스 ${previous} 상태가 ACTIVE 가 아닙니다 (${status}). 상태를 확인한 뒤 다시 배포하세요."
                return 1
            fi
            AMP_EXISTING_ID="$previous"
        elif [[ "$status" == *ResourceNotFoundException* ]]; then
            log_warn "기록된 AMP 워크스페이스 ${previous} 가 없습니다 — 미러 워크스페이스를 새로 만듭니다."
            AMP_EXISTING_ID=""
            rm -f "${SCRIPT_DIR}/.generated/amp-created-by-us"
        else
            log_error "AMP 워크스페이스 ${previous} 를 조회하지 못했습니다: ${status}"
            return 1
        fi
    else
        AMP_EXISTING_ID=""
        rm -f "${SCRIPT_DIR}/.generated/amp-created-by-us"
    fi
    AMP_WORKSPACE_NAME="$AMP_MIRROR_WORKSPACE_NAME"
    deploy_amp
    printf '%s\n' "$AMP_WORKSPACE_ID" > "${SCRIPT_DIR}/.generated/amp-mirror"
    # AI 스택 배포 화면이 "이 EKS 의 지표 미러"임을 알아볼 수 있게 표시한다(지정한 기존 워크스페이스에도 태그만 붙인다).
    if ! aws amp tag-resource --region "$AWS_REGION" \
            --resource-arn "arn:aws:aps:${AWS_REGION}:${AWS_ACCOUNT_ID}:workspace/${AMP_WORKSPACE_ID}" \
            --tags "MetricsMirrorOf=${EKS_CLUSTER_NAME}" >/dev/null; then
        log_warn "AMP 미러 워크스페이스에 MetricsMirrorOf 태그를 붙이지 못했습니다 — AI 스택 배포 화면에서 워크스페이스를 직접 고르세요."
    fi
    log_info "AMP metrics mirror / 지표 미러 워크스페이스: ${AMP_WORKSPACE_ID} (별칭 ${AMP_WORKSPACE_NAME}, 범위 ${AMP_MIRROR_SCOPE})"
}

# =============================================================================
# Amazon Managed Grafana (AMG) / AMG 워크스페이스
# =============================================================================
setup_amg_role() {
    # API/CLI creation uses CUSTOMER_MANAGED. Unlike the AWS console, it does
    # not provision the datasource role for us.
    local role_name="${PROJECT_NAME}-grafana-role"
    local workspace_id="${1:-*}" role_json trust policy
    AMG_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/${role_name}"
    trust=$(jq -cn --arg account "$AWS_ACCOUNT_ID" \
        --arg source "arn:aws:grafana:${AWS_REGION}:${AWS_ACCOUNT_ID}:/workspaces/${workspace_id}" '
        {Version:"2012-10-17",Statement:[{Effect:"Allow",
          Principal:{Service:"grafana.amazonaws.com"},Action:"sts:AssumeRole",
          Condition:{StringEquals:{"aws:SourceAccount":$account},
                     ArnLike:{"aws:SourceArn":$source}}}]}')
    if role_json=$(aws iam get-role --role-name "$role_name" --output json 2>&1); then
        if ! printf '%s' "$role_json" | jq -e --arg project "$PROJECT_NAME" '
            (.Role.Tags // [] | map({key:.Key,value:.Value}) | from_entries) as $tags
            | $tags.Project == $project and $tags.ManagedBy == "db-monitoring-platform"' >/dev/null; then
            log_error "동명 Grafana 역할이 다른 설치에서 관리됩니다: ${role_name}"
            return 1
        fi
        aws iam update-assume-role-policy --role-name "$role_name" \
            --policy-document "$trust"
    elif [[ "$role_json" == *NoSuchEntity* ]]; then
        aws iam create-role --role-name "$role_name" \
            --assume-role-policy-document "$trust" \
            --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" \
            --output json >/dev/null
    else
        log_error "Grafana 역할을 확인하지 못했습니다: ${role_json}"
        return 1
    fi
    # Record immediately, including when a subsequent policy/workspace step fails.
    echo "$role_name" > "${SCRIPT_DIR}/.generated/amg-role-name"
    policy=$(jq -cn --arg amp "arn:aws:aps:${AWS_REGION}:${AWS_ACCOUNT_ID}:workspace/${AMP_WORKSPACE_ID}" \
        --arg logs "arn:aws:logs:${AWS_REGION}:${AWS_ACCOUNT_ID}:log-group:*" '
        {Version:"2012-10-17",Statement:[
          {Sid:"ReadSelectedPrometheus",Effect:"Allow",
           Action:["aps:DescribeWorkspace","aps:QueryMetrics","aps:GetLabels",
                   "aps:GetSeries","aps:GetMetricMetadata"],Resource:$amp},
          {Sid:"DiscoverPrometheus",Effect:"Allow",Action:"aps:ListWorkspaces",Resource:"*"},
          {Sid:"ReadCloudWatch",Effect:"Allow",
           Action:["cloudwatch:DescribeAlarms","cloudwatch:DescribeAlarmHistory",
                   "cloudwatch:DescribeAlarmsForMetric","cloudwatch:GetMetricData",
                   "cloudwatch:GetMetricStatistics","cloudwatch:ListMetrics",
                   "logs:DescribeLogGroups","logs:StopQuery","logs:GetQueryResults",
                   "ec2:DescribeTags","ec2:DescribeInstances","ec2:DescribeRegions","tag:GetResources"],
           Resource:"*"},
          {Sid:"QueryAccountLogs",Effect:"Allow",
           Action:["logs:GetLogGroupFields","logs:StartQuery","logs:GetLogEvents"],Resource:$logs}
        ]}')
    aws iam put-role-policy --role-name "$role_name" --policy-name datasource-read \
        --policy-document "$policy"
}

deploy_amg() {
    log_step "Setting up Amazon Managed Grafana / AMG 설정 중..."
    AMG_SKIP=false

    if [[ -n "$AMG_EXISTING_ID" && "$AMG_EXISTING_ID" != "null" ]]; then
        AMG_WORKSPACE_ID="$AMG_EXISTING_ID"
        log_info "Using existing AMG workspace: ${AMG_WORKSPACE_ID}"
        # R7-DEP-012: 재사용 workspace 는 cleanup 기본 보존 대상
        # 이전 실행이 만든 것을 다시 쓰는 경우(설치 콘솔 등이 .generated 의 ID를 existing 으로 넘김)는 소유권을 유지한다
        if [[ "$(cat "${SCRIPT_DIR}/.generated/amg-workspace-id" 2>/dev/null)" == "${AMG_WORKSPACE_ID}" \
              && "$(cat "${SCRIPT_DIR}/.generated/amg-created-by-us" 2>/dev/null)" == "true" ]]; then
            log_info "AMG workspace was created by a previous run of this platform — ownership kept"
        else
            echo "false" > "${SCRIPT_DIR}/.generated/amg-created-by-us"
        fi
    else
        log_detail "Creating AMG workspace: ${AMG_WORKSPACE_NAME}"
        setup_amg_role
        # Allow IAM role propagation before Grafana validates its trust.
        sleep 5

        local amg_response
        if ! amg_response=$(aws grafana create-workspace \
            --workspace-name "$AMG_WORKSPACE_NAME" \
            --account-access-type "CURRENT_ACCOUNT" \
            --authentication-providers "AWS_SSO" \
            --permission-type "CUSTOMER_MANAGED" \
            --workspace-role-arn "$AMG_ROLE_ARN" \
            --workspace-data-sources "PROMETHEUS" "CLOUDWATCH" \
            --region "$AWS_REGION" \
            --tags "Project=${PROJECT_NAME},ManagedBy=db-monitoring-platform" \
            --output json 2>&1); then
            log_error "선택한 AMG 워크스페이스를 만들지 못했습니다: ${amg_response}"
            return 1
        fi

        AMG_WORKSPACE_ID=$(echo "$amg_response" | jq -r '.workspace.id // empty' 2>/dev/null || echo "")

        if [[ -z "$AMG_WORKSPACE_ID" ]]; then
            log_error "AMG 생성 응답에 워크스페이스 ID가 없습니다. 생성 상태를 확인한 뒤 다시 실행하세요."
            return 1
        fi

        # Record ownership before waiting so failed/unfinished creations can be
        # retried or removed without creating an orphaned second workspace.
        echo "$AMG_WORKSPACE_ID" > "${SCRIPT_DIR}/.generated/amg-workspace-id"
        echo "true" > "${SCRIPT_DIR}/.generated/amg-created-by-us"
        # Wait for AMG workspace
        log_detail "Waiting for AMG workspace to become active (2-5 min)..."
        local status=""
        for i in $(seq 1 60); do
            status=$(aws grafana describe-workspace \
                --workspace-id "$AMG_WORKSPACE_ID" \
                --region "$AWS_REGION" \
                --query 'workspace.status' \
                --output text 2>/dev/null || echo "")
            if [[ "$status" == "ACTIVE" || "$status" == *FAILED* ]]; then break; fi
            sleep 5
        done
        if [[ "$status" != "ACTIVE" ]]; then
            log_error "AMG 워크스페이스 ${AMG_WORKSPACE_ID}가 준비되지 않았습니다 (상태: ${status:-조회 실패})."
            return 1
        fi
        log_info "AMG workspace created: ${AMG_WORKSPACE_ID}"
    fi

    local amg_status
    amg_status=$(aws grafana describe-workspace --workspace-id "$AMG_WORKSPACE_ID" \
        --region "$AWS_REGION" --query 'workspace.status' --output text)
    if [[ "$amg_status" != "ACTIVE" ]]; then
        log_error "AMG 워크스페이스 ${AMG_WORKSPACE_ID} 상태가 ${amg_status}입니다."
        return 1
    fi
    if [[ "$(cat "${SCRIPT_DIR}/.generated/amg-created-by-us" 2>/dev/null)" == "true" \
          && -f "${SCRIPT_DIR}/.generated/amg-role-name" ]]; then
        # Once the generated ID is known, narrow service trust to this workspace.
        setup_amg_role "$AMG_WORKSPACE_ID"
    fi
    # Get AMG endpoint
    AMG_ENDPOINT=$(aws grafana describe-workspace \
        --workspace-id "$AMG_WORKSPACE_ID" \
        --region "$AWS_REGION" \
        --query 'workspace.endpoint' \
        --output text)

    log_info "Grafana URL: https://${AMG_ENDPOINT}"

    # Save workspace ID for cleanup
    echo "$AMG_WORKSPACE_ID" > "${SCRIPT_DIR}/.generated/amg-workspace-id"
    # R7-DEP-012: 신규 생성 시에만 소유권 true
    [[ -f "${SCRIPT_DIR}/.generated/amg-created-by-us" ]] || echo "true" > "${SCRIPT_DIR}/.generated/amg-created-by-us"

    # Configure AMG data source (AMP)
    configure_amg_datasource

    # ======== AMG 사용자 권한 부여 (AUDIT I08) ========
    #   AWS_SSO 워크스페이스는 IAM Identity Center 그룹/사용자 ID 만 받는다 (IAM ARN 불가).
    #   config.yaml grafana.admin_groups / editor_groups / viewer_groups (Identity Center group ID)
    if [ -n "$AMG_WORKSPACE_ID" ]; then
      local batch
      batch=$(jq -cn \
        --argjson a "$(yq -o=json '.grafana.admin_groups // []' "$CONFIG_FILE" 2>/dev/null || echo '[]')" \
        --argjson e "$(yq -o=json '.grafana.editor_groups // []' "$CONFIG_FILE" 2>/dev/null || echo '[]')" \
        --argjson v "$(yq -o=json '.grafana.viewer_groups // []' "$CONFIG_FILE" 2>/dev/null || echo '[]')" '
        [ ({role:"ADMIN",  ids:$a}), ({role:"EDITOR", ids:$e}), ({role:"VIEWER", ids:$v}) ]
        | map(select(.ids | length > 0) | {action:"ADD", role:.role, users:[.ids[] | {id:., type:"SSO_GROUP"}]})')
      if [[ "$batch" == "[]" ]]; then
        log_error "Grafana 권한 그룹이 없습니다. 관리자 그룹을 선택한 뒤 다시 배포하세요."
        return 1
      elif aws grafana update-permissions --workspace-id "$AMG_WORKSPACE_ID" \
            --update-instruction-batch "$batch" --region "$AWS_REGION" \
            --query 'errors' --output json 2>/dev/null | jq -e 'length == 0' >/dev/null; then
        log_info "✅ Grafana 권한 부여 완료 (Identity Center 그룹)"
      else
        log_error "Grafana 그룹 권한을 적용하지 못했습니다. Identity Center 그룹 ID와 grafana:UpdatePermissions 권한을 확인하세요."
        return 1
      fi
    else
      log_warn "⚠️  AMG Workspace 미발견 — 수동으로 권한 설정 필요"
    fi

}

configure_amg_datasource() {
    log_detail "Configuring AMP as Grafana data source..."
    GRAFANA_DS_UID="${GRAFANA_DS_UID:-aiops-amp}"

    # Create service account for API access
    # A2: SA ID를 전역 변수로 저장하여 대시보드 자동 임포트(deploy_grafana_dashboards)에서 재사용
    local api_key
    api_key=$(aws grafana create-workspace-service-account \
        --workspace-id "$AMG_WORKSPACE_ID" \
        --name "deploy-automation" \
        --grafana-role "ADMIN" \
        --region "$AWS_REGION" \
        --query 'id' --output text 2>/dev/null) || true
    # AUDIT I09: 재실행 시 같은 이름 SA 가 이미 있으면 생성 실패 → 기존 SA 재사용
    if [[ -z "$api_key" || "$api_key" == "None" ]]; then
        api_key=$(aws grafana list-workspace-service-accounts --workspace-id "$AMG_WORKSPACE_ID" \
            --region "$AWS_REGION" --query "serviceAccounts[?name=='deploy-automation'].id | [0]" \
            --output text 2>/dev/null || true)
        [[ "$api_key" == "None" ]] && api_key=""
    fi
    GRAFANA_SA_ID="$api_key"   # 전역 저장 (A2 대시보드 임포트에서 사용)

    if [[ -n "$api_key" ]]; then
        local token token_json token_id
        token_json=$(aws grafana create-workspace-service-account-token \
            --workspace-id "$AMG_WORKSPACE_ID" \
            --service-account-id "$api_key" \
            --name "deploy-token-$(date +%s)-${RANDOM}" \
            --seconds-to-live 900 \
            --region "$AWS_REGION" \
            --output json 2>/dev/null) || true
        token=$(printf '%s' "$token_json" | jq -r '.serviceAccountToken.key // empty')
        token_id=$(printf '%s' "$token_json" | jq -r '.serviceAccountToken.id // empty')

        if [[ -n "$token" && -n "$token_id" ]]; then
            # Add AMP as data source via Grafana API
            # AUDIT M02/I09 + G-03: 대시보드는 고정 UID(${GRAFANA_DS_UID})를 참조한다. 같은 이름의
            #   데이터소스가 다른 UID 로 이미 있으면 POST 는 409 만 내고 전환하지 못해, 대시보드
            #   패널의 datasource 가 해결되지 않는다. 따라서 먼저 이름으로 조회해, 존재하면 그 id 로
            #   PUT(고정 UID 로 갱신)하고, 없을 때만 POST 로 생성한다. 어느 경로든 HTTP 상태를 검사한다.
            local ds_body existing_id existing_uid
            ds_body="{
                    \"name\": \"Amazon Managed Prometheus\",
                    \"uid\": \"${GRAFANA_DS_UID}\",
                    \"type\": \"prometheus\",
                    \"url\": \"${AMP_ENDPOINT}\",
                    \"access\": \"proxy\",
                    \"isDefault\": true,
                    \"jsonData\": {
                        \"httpMethod\": \"POST\",
                        \"sigV4Auth\": true,
                        \"sigV4AuthType\": \"default\",
                        \"sigV4Region\": \"${AWS_REGION}\"
                    }
                }"
            # 이름으로 기존 데이터소스 조회 (존재 시 id/uid 확보)
            local existing_json
            existing_json=$(curl -s "https://${AMG_ENDPOINT}/api/datasources/name/Amazon%20Managed%20Prometheus" \
                -H "Authorization: Bearer ${token}" 2>/dev/null) || true
            existing_id=$(printf '%s' "$existing_json" | jq -r '.id // empty' 2>/dev/null)
            existing_uid=$(printf '%s' "$existing_json" | jq -r '.uid // empty' 2>/dev/null)
            local ds_status ds_failed=0
            if [[ -n "$existing_id" ]]; then
                # 이미 있으면 그 id 로 갱신해 고정 UID 로 수렴시킨다(기존 UID 가 달라도 전환됨).
                ds_status=$(curl -s -o /dev/null -w "%{http_code}" -X PUT "https://${AMG_ENDPOINT}/api/datasources/${existing_id}" \
                    -H "Authorization: Bearer ${token}" -H "Content-Type: application/json" -d "$ds_body" 2>/dev/null) || true
                case "$ds_status" in
                    200) log_info "AMP datasource updated to uid=${GRAFANA_DS_UID} (기존 uid=${existing_uid:-?} → ${GRAFANA_DS_UID})";;
                    *)   log_error "AMP datasource 갱신 실패 (HTTP ${ds_status}, id=${existing_id})"; ds_failed=1;;
                esac
            else
                ds_status=$(curl -s -o /dev/null -w "%{http_code}" -X POST "https://${AMG_ENDPOINT}/api/datasources" \
                    -H "Authorization: Bearer ${token}" -H "Content-Type: application/json" -d "$ds_body" 2>/dev/null) || true
                case "$ds_status" in
                    200) log_info "AMP datasource created (uid=${GRAFANA_DS_UID})";;
                    *)   log_error "AMP datasource 생성 실패 (HTTP ${ds_status})"; ds_failed=1;;
                esac
            fi
            aws grafana delete-workspace-service-account-token \
                --workspace-id "$AMG_WORKSPACE_ID" --service-account-id "$api_key" \
                --token-id "$token_id" --region "$AWS_REGION" >/dev/null 2>&1 || \
                log_warn "사용한 Grafana 임시 token 정리를 확인하세요 (15분 후 만료)."
            [[ "$ds_failed" == 0 ]] || return 1
        else
            log_error "Grafana 데이터 소스 설정용 token을 발급하지 못했습니다."
            return 1
        fi
    else
        log_error "Grafana 데이터 소스 설정용 서비스 계정을 만들거나 조회하지 못했습니다."
        return 1
    fi
}

# =============================================================================
# IAM Roles (IRSA) / IAM 역할 설정
# =============================================================================
setup_iam_roles() {
    log_step "Creating IAM roles for service accounts (IRSA) / IRSA 역할 생성 중..."

    local oidc_provider
    oidc_provider=$(aws eks describe-cluster \
        --name "$EKS_CLUSTER_NAME" \
        --region "$AWS_REGION" \
        --query 'cluster.identity.oidc.issuer' \
        --output text | sed 's|https://||')

    # --- Prometheus IRSA Role ---
    # Allows Prometheus to remote-write to AMP
    log_detail "Creating Prometheus role (AMP remote write + Secrets Manager read)"

    local prom_role_name="${PROJECT_NAME}-prometheus-role"
    local prom_policy_arn

    # Trust policy for IRSA
    cat > "${SCRIPT_DIR}/.generated/prometheus-trust-policy.json" <<EOF
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {
                "Federated": "arn:aws:iam::${AWS_ACCOUNT_ID}:oidc-provider/${oidc_provider}"
            },
            "Action": "sts:AssumeRoleWithWebIdentity",
            "Condition": {
                "StringEquals": {
                    "${oidc_provider}:sub": "system:serviceaccount:${NAMESPACE}:prometheus-server",
                    "${oidc_provider}:aud": "sts.amazonaws.com"
                }
            }
        }
    ]
}
EOF

    # Permissions policy (EKS 백엔드는 AMP 권한을 넣지 않는다)
    local amp_resource="arn:aws:aps:${AWS_REGION}:${AWS_ACCOUNT_ID}:workspace/${AMP_WORKSPACE_ID:-none}"
    [[ "$BACKEND" == "eks" ]] && amp_resource="arn:aws:aps:${AWS_REGION}:${AWS_ACCOUNT_ID}:workspace/none"
    cat > "${SCRIPT_DIR}/.generated/prometheus-permissions-policy.json" <<EOF
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "AMPRemoteWrite",
            "Effect": "Allow",
            "Action": [
                "aps:RemoteWrite",
                "aps:GetSeries",
                "aps:GetLabels",
                "aps:GetMetricMetadata"
            ],
            "Resource": "${amp_resource}"
        },
        {
            "Sid": "SecretsManagerRead",
            "Effect": "Allow",
            "Action": [
                "secretsmanager:GetSecretValue"
            ],
            "Resource": "arn:aws:secretsmanager:${AWS_REGION}:${AWS_ACCOUNT_ID}:secret:db-monitoring/*"
        },
        {
            "Sid": "CloudWatchRead",
            "Effect": "Allow",
            "Action": [
                "cloudwatch:GetMetricData",
                "cloudwatch:GetMetricStatistics",
                "cloudwatch:ListMetrics",
                "tag:GetResources"
            ],
            "Resource": "*"
        }
    ]
}
EOF

    # Create role
    aws iam create-role \
        --role-name "$prom_role_name" \
        --assume-role-policy-document "file://${SCRIPT_DIR}/.generated/prometheus-trust-policy.json" \
        --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" \
        --region "$AWS_REGION" 2>/dev/null || \
        aws iam update-assume-role-policy \
            --role-name "$prom_role_name" \
            --policy-document "file://${SCRIPT_DIR}/.generated/prometheus-trust-policy.json"

    # Create and attach policy
    prom_policy_arn=$(aws iam create-policy \
        --policy-name "${PROJECT_NAME}-prometheus-policy" \
        --policy-document "file://${SCRIPT_DIR}/.generated/prometheus-permissions-policy.json" \
        --query 'Policy.Arn' --output text 2>/dev/null) || \
    prom_policy_arn="arn:aws:iam::${AWS_ACCOUNT_ID}:policy/${PROJECT_NAME}-prometheus-policy"

    aws iam attach-role-policy \
        --role-name "$prom_role_name" \
        --policy-arn "$prom_policy_arn"

    # AMP-MIRROR-1: 미러 워크스페이스에 쓰는 권한은 역할의 인라인 정책으로 둔다.
    #   관리형 정책(${PROJECT_NAME}-prometheus-policy)은 이미 있으면 갱신되지 않으므로(위 create-policy 실패 → 기존 ARN 사용),
    #   나중에 미러를 켜거나 워크스페이스가 바뀌어도 권한이 맞도록 put-role-policy(덮어쓰기)를 쓴다.
    if [[ "${AMP_MIRROR_ENABLED:-false}" == "true" ]]; then
        aws iam put-role-policy --role-name "$prom_role_name" --policy-name amp-mirror-remote-write --policy-document \
            "$(jq -cn --arg ws "arn:aws:aps:${AWS_REGION}:${AWS_ACCOUNT_ID}:workspace/${AMP_WORKSPACE_ID}" \
                '{Version:"2012-10-17",Statement:[{Sid:"MirrorRemoteWrite",Effect:"Allow",Action:["aps:RemoteWrite"],Resource:$ws}]}')"
        log_info "Prometheus role may remote-write to the AMP mirror / 미러 쓰기 권한 부여: ${AMP_WORKSPACE_ID}"
    elif [[ -s "${SCRIPT_DIR}/.generated/amp-mirror" ]]; then
        # 미러를 껐다: 쓰기 권한만 거둔다. 워크스페이스와 그 안의 지표는 정리(cleanup) 때까지 남는다.
        aws iam delete-role-policy --role-name "$prom_role_name" --policy-name amp-mirror-remote-write 2>/dev/null || true
    fi

    PROMETHEUS_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/${prom_role_name}"
    log_info "Prometheus IAM role created: ${PROMETHEUS_ROLE_ARN}"

    # --- Alertmanager IRSA Role (EKS 백엔드) — SNS 주제에 발행만 ---
    ALERTMANAGER_ROLE_ARN=""
    if [[ "$BACKEND" == "eks" ]]; then
        local am_role_name="${PROJECT_NAME}-alertmanager-role"
        sed -e "s|system:serviceaccount:${NAMESPACE}:prometheus-server|system:serviceaccount:${NAMESPACE}:prometheus-alertmanager|" \
            "${SCRIPT_DIR}/.generated/prometheus-trust-policy.json" > "${SCRIPT_DIR}/.generated/alertmanager-trust-policy.json"
        aws iam create-role --role-name "$am_role_name" \
            --assume-role-policy-document "file://${SCRIPT_DIR}/.generated/alertmanager-trust-policy.json" \
            --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" >/dev/null 2>&1 || \
            aws iam update-assume-role-policy --role-name "$am_role_name" \
                --policy-document "file://${SCRIPT_DIR}/.generated/alertmanager-trust-policy.json"
        aws iam put-role-policy --role-name "$am_role_name" --policy-name sns-publish --policy-document \
            "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"sns:Publish\",\"Resource\":\"arn:aws:sns:${AWS_REGION}:${AWS_ACCOUNT_ID}:${SNS_TOPIC_NAME}\"}]}"
        ALERTMANAGER_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/${am_role_name}"
        log_info "Alertmanager IAM role (SNS publish): ${ALERTMANAGER_ROLE_ARN}"
    fi
}

# =============================================================================
# Prometheus Deployment / Prometheus 배포
# =============================================================================
_redeploy_release_paths_safe() {
    [[ -n "${DBOPS_REDEPLOY_HELPER:-}" ]] || return 0
    local _dir _file _lib
    if [[ -z "${_redeploy_release:-}" \
        || "$DBOPS_REDEPLOY_HELPER" != "${_redeploy_release}/scripts/lib/dbops_redeploy.py" ]]; then
        log_error "중앙 재배포 릴리스 helper 경로가 안전하지 않습니다"
        return 1
    fi
    for _dir in "${_redeploy_release}/scripts" "${_redeploy_release}/scripts/lib" \
                "${_redeploy_release}/installer/scripts" "${_redeploy_release}/installer/scripts/lib"; do
        if [[ ! -d "$_dir" || -L "$_dir" ]]; then
            log_error "중앙 재배포 릴리스 helper 경로가 안전하지 않습니다"
            return 1
        fi
    done
    _lib=$(cd -P -- "${_redeploy_release}/scripts/lib" && pwd) || return 1
    if [[ "$_lib" != "${_redeploy_release}/scripts/lib" ]]; then
        log_error "중앙 재배포 릴리스 helper 경로가 안전하지 않습니다"
        return 1
    fi
    if [[ ! -d "${_lib}/dbops_manual" || -L "${_lib}/dbops_manual" \
        || -L "${_lib}/__pycache__" || -L "${_lib}/dbops_manual/__pycache__" ]]; then
        log_error "중앙 재배포 릴리스 helper 경로가 안전하지 않습니다"
        return 1
    fi
    local _symlink
    _symlink=$(find "${_lib}" -type l -print -quit) || {
        log_error "중앙 재배포 릴리스 helper 경로가 안전하지 않습니다"
        return 1
    }
    if [[ -n "$_symlink" ]]; then
        log_error "중앙 재배포 릴리스 helper 경로가 안전하지 않습니다"
        return 1
    fi
    if [[ ! -f "${_redeploy_release}/scripts/cloudwatch-scope.py" || -L "${_redeploy_release}/scripts/cloudwatch-scope.py" \
        || ! -f "${_redeploy_release}/installer/scripts/cloudwatch-scope.py" || -L "${_redeploy_release}/installer/scripts/cloudwatch-scope.py" \
        || ! -f "${_redeploy_release}/installer/scripts/lib/dbops_cloudwatch_scope.py" || -L "${_redeploy_release}/installer/scripts/lib/dbops_cloudwatch_scope.py" \
        || -L "${_redeploy_release}/installer/scripts/lib/__pycache__" ]]; then
        log_error "중앙 재배포 CloudWatch scope 릴리스 경로가 안전하지 않습니다"
        return 1
    fi
    _symlink=$(find "${_redeploy_release}/installer/scripts/lib" -type l -print -quit) || return 1
    if [[ -n "$_symlink" ]]; then
        log_error "중앙 재배포 CloudWatch scope 릴리스 경로가 안전하지 않습니다"
        return 1
    fi
    if [[ ! -f "${_redeploy_release}/scripts/central-target-sync.py" || -L "${_redeploy_release}/scripts/central-target-sync.py" ]]; then
        log_error "중앙 재배포 discovery 릴리스 경로가 안전하지 않습니다"
        return 1
    fi
    for _file in dbops_redeploy.py dbops_target_exclusions.py dbops_scrape_publication.py dbops_discovery_settings.py \
                 dbops_manual/__init__.py dbops_manual/engines.py dbops_manual/errors.py \
                 dbops_manual/render.py dbops_manual/registry.py; do
        if [[ ! -f "${_lib}/${_file}" || -L "${_lib}/${_file}" ]]; then
            log_error "중앙 재배포 릴리스 helper 경로가 안전하지 않습니다"
            return 1
        fi
    done
}

_redeploy_python() {
    local _lib="${_redeploy_release}/scripts/lib" _cache
    _cache=$(mktemp -d) || return 1
    local _code=0
    PYTHONPYCACHEPREFIX="$_cache" python3 -I -B -X "pycache_prefix=$_cache" -c \
        'import runpy,sys; sys.path.insert(0, sys.argv[1]); sys.argv=sys.argv[2:]; runpy.run_path(sys.argv[0], run_name="__main__")' \
        "$_lib" "$@" || _code=$?
    rmdir -- "$_cache" 2>/dev/null || true
    return "$_code"
}

deploy_prometheus() {
    if [[ "$BACKEND" == "eks" ]]; then
        log_step "Deploying Prometheus (EKS backend: local storage ${EKS_PROM_RETENTION} + Alertmanager$([[ "${AMP_MIRROR_ENABLED:-false}" == "true" ]] && echo " + AMP mirror")) / Prometheus 배포 중..."
    else
        log_step "Deploying Prometheus with SigV4 remote write to AMP / Prometheus 배포 중..."
    fi
    # 백엔드별 값: managed = 짧은 로컬 보관 + AMP remote_write / eks = 로컬 보관(PV) + 차트의 Alertmanager
    local retention="$PROM_RETENTION" pv_size="20Gi" remote_write="" alertmanager_block
    alertmanager_block="alertmanager:
  enabled: false  # managed: AMP Alertmanager 가 SNS 로 보낸다"
    if [[ "$BACKEND" == "eks" ]]; then
        retention="$EKS_PROM_RETENTION"; pv_size="$EKS_PROM_STORAGE"
        alertmanager_block="alertmanager:
  enabled: ${ALERTING_ENABLED}   # EKS 백엔드: 선택한 경우에만 Alertmanager 실행
  persistence:
    enabled: true
    size: ${EKS_ALERTMANAGER_STORAGE}
    storageClass: gp3
  serviceAccount:
    create: true
    name: prometheus-alertmanager
    annotations:
      eks.amazonaws.com/role-arn: \"${ALERTMANAGER_ROLE_ARN}\""
        if [[ "${AMP_MIRROR_ENABLED:-false}" == "true" ]]; then
            # AMP-MIRROR-1: 보관·PV·Alertmanager 는 eks 그대로, 전송만 추가한다.
            remote_write="  remoteWrite:
    - url: \"${AMP_REMOTE_WRITE_URL}\"
      sigv4:
        region: \"${AWS_REGION}\"
      queue_config:
        max_samples_per_send: 1000
        max_shards: 200
        capacity: 2500"
            if [[ "$AMP_MIRROR_SCOPE" == "database" ]]; then
                # DB 지표만 보낸다: exporter 계열(db_engine 라벨), 기록 규칙 결과(이름에 ':' — dbha:* 등), CloudWatch 계열(aws_*),
                #   발화 경보 계열(ALERTS). ALERTS 는 db_engine 라벨이 없는 경보(수집 공백·대상 누락 등)도 있어 이름으로 통과시킨다.
                #   콘솔 수동 진단은 AMP 의 ALERTS 로 발화 경보를 읽는다. 시계열 수가 경보 수만큼이라 요금 영향은 작다.
                #   노드·쿠버네티스 계열까지 보내면 수집 요금이 DB 수와 무관하게 커진다.
                remote_write+="
      write_relabel_configs:
        - source_labels: [db_engine, __name__]
          separator: \";\"
          regex: \"(.+;.*)|(;(aws_.*|ALERTS|[^:]*:.*))\"
          action: keep"
            fi
        fi
    else
        remote_write="  remoteWrite:
    - url: \"${AMP_REMOTE_WRITE_URL}\"
      sigv4:
        region: \"${AWS_REGION}\"
      queue_config:
        max_samples_per_send: 1000
        max_shards: 200
        capacity: 2500"
    fi

    # Add Prometheus Helm repo
    helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
    helm repo update

    # Generate Prometheus values
    cat > "${SCRIPT_DIR}/.generated/prometheus-values.yaml" <<EOF
server:
  retention: "${retention}"
  global:
    scrape_interval: "${SCRAPE_INTERVAL}"
    scrape_timeout: "${SCRAPE_TIMEOUT}"
  resources:
    requests:
      cpu: "${PROM_REQ_CPU}"
      memory: "${PROM_REQ_MEM}"
    limits:
      cpu: "${PROM_LIM_CPU}"
      memory: "${PROM_LIM_MEM}"
  persistentVolume:
    enabled: true
    size: ${pv_size}
    storageClass: gp3
${remote_write}

# AUDIT M01: prometheus-community/prometheus 차트는 serviceAccounts.server 키를 읽는다 (server.serviceAccount 아님)
serviceAccounts:
  server:
    create: true
    name: prometheus-server
    annotations:
      eks.amazonaws.com/role-arn: "${PROMETHEUS_ROLE_ARN}"

${alertmanager_block}

# AUDIT I19: 현행 차트의 하위 차트 키 이름
prometheus-pushgateway:
  enabled: false

prometheus-node-exporter:
  enabled: true

kube-state-metrics:
  enabled: true

serverFiles:
  alerting_rules.yml:
    groups: []
  recording_rules.yml:
    groups: []
EOF

    # AUDIT I04: gp3 StorageClass 사전 확인 — EBS CSI 설치만으로는 생성되지 않음
    if ! kubectl get storageclass gp3 >/dev/null 2>&1; then
        log_info "gp3 StorageClass 없음 → 생성 (ebs.csi.aws.com)"
        cat <<SCEOF | kubectl apply -f -
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: gp3
provisioner: ebs.csi.aws.com
parameters:
  type: gp3
  encrypted: "true"
volumeBindingMode: WaitForFirstConsumer
allowVolumeExpansion: true
reclaimPolicy: Delete
SCEOF
    fi

    # AUDIT I19: 차트 버전 고정 (PROMETHEUS_CHART_VERSION 으로 변경)
    set --
    if [[ "${DBOPS_REDEPLOY_STATE:-unbound}" != "active" ]]; then
        generate_prometheus_scrape_config || return 1
        DBOPS_SCRAPE_PREPARED=true
    fi
    if [[ "${DBOPS_REDEPLOY_STATE:-unbound}" == "active" ]]; then
        _redeploy_release_paths_safe || return 1
        generate_prometheus_scrape_config || return 1
        cp "${SCRIPT_DIR}/.generated/extra-scrape-configs.yaml" \
            "${SCRIPT_DIR}/.generated/extra-scrape-candidate.yaml"
        _redeploy_release_paths_safe || return 1
        _redeploy_python "${_redeploy_release}/scripts/lib/dbops_target_exclusions.py" apply \
            --scrape-file "${SCRIPT_DIR}/.generated/extra-scrape-candidate.yaml" \
            --overlay "${DBOPS_CENTRAL_WORKSPACE}/central-console/target-exclusions.yaml" \
            --manual-fragments-dir "${DBOPS_CENTRAL_WORKSPACE}/central-console/manual-targets/generated/scrape" \
            --namespace "$NAMESPACE" --variant production \
            --cluster "$EKS_CLUSTER_NAME" --scrape-interval "$SCRAPE_INTERVAL" \
            --scrape-timeout "$SCRAPE_TIMEOUT" || return 1
        _redeploy_release_paths_safe || return 1
        _redeploy_python "${DBOPS_REDEPLOY_HELPER}" render \
            --installer-data "$DBOPS_INSTALLER_DATA" --config "$CONFIG_FILE" \
            --generated "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}" \
            --scrape-file "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}/extra-scrape-configs.yaml" \
            --candidate "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}/extra-scrape-candidate.yaml" \
            --interval "$SCRAPE_INTERVAL" --timeout "$SCRAPE_TIMEOUT" || return 1
        set -- --set-file "extraScrapeConfigs=${SCRIPT_DIR}/.generated/extra-scrape-configs.yaml"
    fi
    helm upgrade --install prometheus prometheus-community/prometheus \
        --namespace "$NAMESPACE" \
        --version "${PROMETHEUS_CHART_VERSION:-25.27.0}" \
        --values "${SCRIPT_DIR}/.generated/prometheus-values.yaml" \
        "$@" \
        --wait --timeout 10m

    # AUDIT I18: Helm ready 와 AMP 전송 성공은 별개 — remote_write 실패 지표를 확인
    local prom_pod
    prom_pod=$(kubectl get pods -n "$NAMESPACE" -l app.kubernetes.io/name=prometheus,app.kubernetes.io/component=server \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
    if [[ -n "$prom_pod" ]]; then
        log_info "Prometheus 배포 완료 — AMP remote_write 상태는 print_summary 의 검증 단계에서 확인합니다"
    else
        log_warn "Prometheus server Pod 를 찾지 못함 — 배포 상태 확인 필요"
    fi
}

# =============================================================================
# Database Exporter Deployment Functions
# 데이터베이스 익스포터 배포 함수들
# =============================================================================

# --- Helper: Create K8s Secret from Secrets Manager ARN ---
# Secrets Manager ARN에서 K8s Secret 생성 헬퍼
read_secret_password() {
    aws secretsmanager get-secret-value --secret-id "$1" --region "$AWS_REGION" \
        --query 'SecretString' --output text | python3 "${SCRIPT_DIR}/scripts/secret-password.py"
}

create_k8s_secret_from_arn() {
    local secret_name="$1"
    local secret_arn="$2"
    local key_name="${3:-password}"

    if [[ -z "$secret_arn" || "$secret_arn" == "null" || "$secret_arn" == "" ]]; then
        log_warn "No secret ARN provided for ${secret_name}, skipping..."
        return 1
    fi

    log_detail "Fetching secret from Secrets Manager: ${secret_name}"

    local secret_value
    secret_value=$(read_secret_password "$secret_arn")

    printf '%s' "$secret_value" | kubectl create secret generic "$secret_name" \
        --namespace "$NAMESPACE" \
        --from-file="${key_name}=/dev/stdin" \
        --dry-run=client -o yaml | kubectl apply -f -
}

# =============================================================================
# GRADE-SPLIT: 서버 등급별 커스텀 수집 범위
#   gold=realtime+standard+deep / silver=realtime+standard / bronze=realtime / none=tier 커스텀 없음
#   등급 결정: databases.<engine>[i].grade → monitoring.default_grade (기본 gold)
#   중앙본: PG 는 등급별 ConfigMap 4벌, MySQL·SQL Server 는 공용 collector 파일 + 인스턴스별 collectors 목록,
#           Oracle 은 공용 tier 파일 + 인스턴스별 custom 목록. Redis Lua 는 INFO 1회라 tier 없음(등급 무관).
# =============================================================================
grade_of() {  # grade_of <config 키> <index>
    local g
    g=$(yq ".databases.$1[$2].grade // \"\"" "$CONFIG_FILE")
    [[ -z "$g" || "$g" == "null" ]] && g="$DEFAULT_GRADE"
    case "$g" in gold|silver|bronze|none) ;; *) log_warn "알 수 없는 등급 '$g' ($1[$2]) → ${DEFAULT_GRADE}" >&2; g="$DEFAULT_GRADE";; esac
    echo "$g"
}
grade_tiers() {
    case "$1" in
        gold)   echo "realtime standard deep";;
        silver) echo "realtime standard";;
        bronze) echo "realtime";;
        *)      echo "";;
    esac
}
grade_collectors() {  # grade_collectors <mysql|sqlserver> <grade> → sql_exporter collectors 목록
    local t out="" tiers
    tiers=$(grade_tiers "$2")
    [[ -z "$tiers" ]] && tiers="realtime"   # sql_exporter 는 collector 1개 이상 필요 → none 은 realtime 최소 수집
    for t in $tiers; do out="${out:+${out}, }$1_${t}"; done
    echo "$out"
}
build_pg_grade_cms() {  # 등급별 PG 중앙본 4벌 생성 (실행당 1회)
    [[ "${PG_GRADE_CMS_DONE:-}" == "1" ]] && return 0
    local g tmp
    for g in gold silver bronze none; do
        tmp="$(mktemp)"
        python3 "${SCRIPT_DIR}/scripts/build-pg-queries.py" "$tmp" --tiers "$(grade_tiers "$g" | tr ' ' ',')" \
            || { log_error "PG 커스텀 쿼리 병합 실패 (grade=${g})"; rm -f "$tmp"; return 1; }
        # R7-DEP-038: 파이프 끝 kubectl apply 실패를 포착(파이프라인 마지막 종료코드) — 은폐 방지
        if ! kubectl create configmap "postgresql-custom-queries-${g}" -n "$NAMESPACE" \
                --from-file=queries.yaml="$tmp" --dry-run=client -o yaml | kubectl apply -f -; then
            log_error "PG 커스텀 쿼리 ConfigMap 적용 실패 (grade=${g})"; rm -f "$tmp"; return 1
        fi
        rm -f "$tmp"
    done
    PG_GRADE_CMS_DONE=1
}

# =============================================================================
# MySQL Exporter / MySQL 익스포터
# =============================================================================
deploy_mysql_exporters() {
    local count
    count=$(yq '.databases.aurora_mysql | length' "$CONFIG_FILE")

    if [[ $count -eq 0 ]]; then
        log_detail "No Aurora MySQL targets configured, skipping / Aurora MySQL 대상 없음, 건너뜀"
        return
    fi

    log_step "Deploying MySQL exporters (${count} targets) / MySQL 익스포터 배포 중..."

    for ((i=0; i<count; i++)); do
        local name endpoint port username secret_arn
        name=$(yq ".databases.aurora_mysql[${i}].name" "$CONFIG_FILE")
        endpoint=$(yq ".databases.aurora_mysql[${i}].endpoint" "$CONFIG_FILE")
        port=$(yq ".databases.aurora_mysql[${i}].port" "$CONFIG_FILE")
        username=$(yq ".databases.aurora_mysql[${i}].username" "$CONFIG_FILE")
        secret_arn=$(yq ".databases.aurora_mysql[${i}].password_secret_arn" "$CONFIG_FILE")

        log_detail "Deploying exporter for: ${name} (${endpoint}:${port})"

        local secret_name="mysql-${name}-credentials"
        # mysqld_exporter v0.15+ 는 DATA_SOURCE_NAME 환경변수를 더 이상 지원하지 않습니다.
        # 공식 권장 방식(.my.cnf config 파일)으로 연결합니다.
        # Secrets Manager에서 비밀번호를 가져와 .my.cnf 형태의 K8s Secret으로 생성합니다.
        local mysql_password
        mysql_password=$(read_secret_password "$secret_arn")
        # 비밀번호에 $ 가 있으면 .my.cnf 에서 $$ 로 이스케이프
        # (비밀번호 특수문자는 kubectl이 literal 로 처리)
        kubectl create secret generic "$secret_name" \
            --namespace "$NAMESPACE" \
            --from-literal=.my.cnf="[client]
user=${username}
password=${mysql_password}
host=${endpoint}
port=${port}" \
            --dry-run=client -o yaml | kubectl apply -f -

        # sql_exporter DSN 의 env 확장용 비밀번호 Secret (.my.cnf 와 별도 키)
        printf '%s' "${mysql_password}" | kubectl create secret generic "${secret_name}-raw" \
            --namespace "$NAMESPACE" --from-file=password=/dev/stdin \
            --dry-run=client -o yaml | kubectl apply -f -

        local grade collectors
        grade=$(grade_of aurora_mysql "$i"); collectors=$(grade_collectors mysql "$grade")
        log_detail "  grade=${grade} collectors=[${collectors}]"
        # MYSQL-EPLUS-1: E+ 내장 컬렉터 인자(기본 OFF 리터럴). 잘못된 값이면 여기서 배포를 중단한다.
        local mysql_opt_args
        mysql_opt_args=$(mysql_collector_args) || exit 1
        # ── AUDIT C01: MySQL 심층 커스텀 쿼리 수집 — sql_exporter 사이드카 ──
        #   공식 mysqld_exporter v0.16.0 은 커스텀 쿼리를 읽지 않으므로 같은 Pod 에 sql_exporter(9399)를 붙인다.
        #   (1) collector 파일: 엔진 공통 중앙본 mysql-collectors (CENTRAL-SYNC 대상, 1벌 공유)
# R6/R7-DEP-001: _render_cm 은 상단 공통 helper 로 이동 (함수 밖 정의)
        _rcmtmp="$(mktemp -d)"  # R6
        _render_cm mysql realtime "${SCRIPT_DIR}/custom-metrics/mysql/sql-exporter/realtime.yaml" "$_rcmtmp/realtime.yaml" || exit 1
        _render_cm mysql standard "${SCRIPT_DIR}/custom-metrics/mysql/sql-exporter/standard.yaml" "$_rcmtmp/standard.yaml" || exit 1
        _render_cm mysql deep     "${SCRIPT_DIR}/custom-metrics/mysql/sql-exporter/deep.yaml"     "$_rcmtmp/deep.yaml"     || exit 1
        kubectl create configmap "mysql-collectors" -n "$NAMESPACE" \
          --from-file=realtime.yaml="$_rcmtmp/realtime.yaml" \
          --from-file=standard.yaml="$_rcmtmp/standard.yaml" \
          --from-file=deep.yaml="$_rcmtmp/deep.yaml" \
          --dry-run=client -o yaml | kubectl apply -f -
        #   (2) 인스턴스별 접속 설정 — 비밀번호는 env(MYSQL_PASSWORD) 확장, 평문 기록 안 함
        cat <<MYSQLEXPCFG | kubectl apply -n "$NAMESPACE" -f -
apiVersion: v1
kind: ConfigMap
metadata:
  name: mysql-sqlexporter-config-${name}
  labels:
    app: mysql-exporter
    target: ${name}
data:
  sql_exporter.yml: |
    global:
      scrape_timeout_offset: 500ms
      max_connections: 2
      max_idle_connections: 1
    target:
      data_source_name: 'mysql://${username}:\${MYSQL_PASSWORD}@${endpoint}:${port}/?timeout=5s&readTimeout=10s'
      collectors: [${collectors}]
    collector_files:
      - /etc/sql-exporter/collectors/*.yaml
MYSQLEXPCFG

        # Deploy mysqld_exporter
        cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: mysql-exporter-${name}
  labels:
    app: mysql-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
    custom-metrics/engine: mysql
    monitoring-grade: ${grade}
spec:
  replicas: ${EXPORTER_REPLICAS}
  # 교체할 때 새 Pod 를 먼저 띄우지 않는다: 모니터링 계정의 동시 접속 한도와 hard anti-affinity(노드 수 = replica 수)에서
  # 새 Pod 가 준비되지 못해 롤아웃이 멈추는 것을 막는다. 한 번에 한 개씩 내리고 올린다.
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 0
      maxUnavailable: 1
  selector:
    matchLabels:
      app: mysql-exporter
      target: ${name}
  template:
    metadata:
      labels:
        app: mysql-exporter
        target: ${name}
        component: database-exporter
        exporter-type: mysql
        managed-by: deploy-sh
        db-engine: aurora_mysql
        db-instance: ${name}
        account-id: "${AWS_ACCOUNT_ID}"
        region: ${AWS_REGION}
      # EXPORTER-HA-1: prometheus.io/* Pod 어노테이션 제거.
      #   prometheus 차트 기본 job(kubernetes-pods / kubernetes-service-endpoints)이 이 어노테이션을
      #   보고 같은 endpoint 를 또 수집하면 job 라벨만 다른 중복 시계열(db_instance/db_engine 없음)이
      #   생겨 차트·AI 가 같은 Pod 를 두 번 세거나 엉뚱한 job 으로 집계한다. 수집은
      #   update_prometheus_scrape_config 의 전용 job 만 담당한다.
    spec:
      # EXPORTER-HA-1: '같은 DB 를 보는 같은 Exporter' 의 replica 끼리만 같은 노드를 금지한다.
      #   required(hard) + matchLabels{app, target}: target(=DB 이름)까지 키에 넣어야 다른 DB 의
      #   같은 엔진 Exporter 와는 노드를 공유할 수 있다(엔진 전체를 키로 쓰면 DB 수 > 노드 수에서
      #   무조건 Pending 이 된다). soft(preferred) 로는 리소스 압박 시 두 replica 가 같은 노드에
      #   몰려 노드 1대 장애로 해당 DB 수집이 동시에 끊길 수 있어 hard 로 올린다.
      #   전제: 워커 노드 >= 2. 단일 노드에서는 2번째 replica 가 Pending 으로 남는다
      #   (의도된 fail-visible — 노드를 늘리거나 monitoring.exporter_ha=false 로 명시 비활성화).
      affinity:
        podAntiAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector:
                matchLabels:
                  app: mysql-exporter
                  target: ${name}
              topologyKey: kubernetes.io/hostname
      containers:
        - name: mysqld-exporter
          image: prom/mysqld-exporter:v0.16.0
          # v0.15+ 는 .my.cnf config 파일로 연결합니다 (DATA_SOURCE_NAME 미지원).
          args:
            - "--config.my-cnf=/etc/mysql/.my.cnf"
            - "--collect.info_schema.innodb_metrics"
            - "--mysqld.address=${endpoint}:${port}"
${mysql_opt_args}
          ports:
            - containerPort: 9104
              name: metrics
          volumeMounts:
            - name: mysql-config
              mountPath: /etc/mysql
              readOnly: true
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 200m
              memory: 128Mi
          livenessProbe:
            httpGet:
              path: /
              port: 9104
            initialDelaySeconds: 30
            periodSeconds: 30
          readinessProbe:
            httpGet:
              path: /
              port: 9104
            initialDelaySeconds: 5
            periodSeconds: 10
            timeoutSeconds: 5
        # AUDIT C01: 커스텀 심층 메트릭 (mysql_rt_* / mysql_std_* / mysql_deep_*)
        - name: sql-exporter
          image: burningalchemist/sql_exporter:0.14.3
          imagePullPolicy: IfNotPresent
          args:
            - "-config.file=/etc/sql-exporter/sql_exporter.yml"
            - "-config.enable-ping=true"
          ports:
            - containerPort: 9399
              name: sqlexp
          env:
            - name: MYSQL_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}-raw
                  key: password
            # [DEP-029] sql_exporter 0.14.3 은 config DSN 안의 환경변수 참조(ENV)를 확장하지 않으므로
            #   완성된 DSN을 SQLEXPORTER_TARGET_DSN 으로 주입(K8s dependent env, config DSN보다 우선).
            - name: SQLEXPORTER_TARGET_DSN
              value: "mysql://${username}:\$(MYSQL_PASSWORD)@${endpoint}:${port}/?timeout=5s&readTimeout=10s"
          volumeMounts:
            - name: sqlexp-config
              mountPath: /etc/sql-exporter
            - name: sqlexp-collectors
              mountPath: /etc/sql-exporter/collectors
          resources:
            requests: { cpu: 25m, memory: 48Mi }
            limits:   { cpu: 200m, memory: 128Mi }
          livenessProbe:
            tcpSocket:
              port: 9399
            initialDelaySeconds: 20
            periodSeconds: 30
          readinessProbe:
            httpGet:
              path: /healthz
              port: 9399
            initialDelaySeconds: 10
            periodSeconds: 30
            timeoutSeconds: 10
            failureThreshold: 3
      volumes:
        - name: sqlexp-config
          configMap:
            name: mysql-sqlexporter-config-${name}
            items:
              - key: sql_exporter.yml
                path: sql_exporter.yml
        - name: sqlexp-collectors
          configMap:
            name: mysql-collectors
        - name: mysql-config
          secret:
            secretName: ${secret_name}
            items:
              - key: .my.cnf
                path: .my.cnf
---
apiVersion: v1
kind: Service
metadata:
  name: mysql-exporter-${name}
  labels:
    app: mysql-exporter
    target: ${name}
    component: database-exporter
    exporter-type: mysql
    managed-by: deploy-sh
    db-engine: aurora_mysql
    db-instance: ${name}
    account-id: "${AWS_ACCOUNT_ID}"
    region: ${AWS_REGION}
spec:
  ports:
    - port: 9104
      targetPort: 9104
      name: metrics
  selector:
    app: mysql-exporter
    target: ${name}
---
# AUDIT C01: sql_exporter 사이드카(9399) scrape 용 Service
apiVersion: v1
kind: Service
metadata:
  name: mysql-sqlexporter-${name}
  labels:
    app: mysql-exporter
    target: ${name}
    component: sql-exporter-sidecar
    # EXPORTER-HA-1: 커스텀 전용 job(mysql-sqlexporter) 의 선택 라벨 계약
    exporter-type: mysql
    managed-by: deploy-sh
    db-engine: aurora_mysql
    db-instance: ${name}
    account-id: "${AWS_ACCOUNT_ID}"
    region: ${AWS_REGION}
spec:
  ports:
    - port: 9399
      targetPort: 9399
      name: sqlexp
  selector:
    app: mysql-exporter
    target: ${name}
EOF

    # EXPORTER-HA-1: replica >= 2 면 항상 PDB(minAvailable=1) — 롤링 업데이트/노드 드레인
    #   중에도 최소 1개 Exporter 가 살아 있어 해당 DB 시계열이 끊기지 않는다.
    if [[ "${EXPORTER_REPLICAS}" -ge 2 ]]; then
    cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: mysql-exporter-${name}-pdb
  labels:
    app: mysql-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app: mysql-exporter
      target: ${name}
EOF
    else
        kubectl -n "$NAMESPACE" delete pdb \
            -l "app=mysql-exporter,target=${name},app.kubernetes.io/part-of=db-monitoring" --ignore-not-found
    fi

        log_info "  ✓ MySQL exporter deployed: ${name}"
    done
}

# =============================================================================
# PostgreSQL Exporter / PostgreSQL 익스포터
# =============================================================================
deploy_postgresql_exporters() {
    local count
    count=$(yq '.databases.aurora_postgresql | length' "$CONFIG_FILE")

    if [[ $count -eq 0 ]]; then
        log_detail "No Aurora PostgreSQL targets configured, skipping / Aurora PostgreSQL 대상 없음, 건너뜀"
        return
    fi

    log_step "Deploying PostgreSQL exporters (${count} targets) / PostgreSQL 익스포터 배포 중..."

    for ((i=0; i<count; i++)); do
        local name endpoint port username secret_arn
        name=$(yq ".databases.aurora_postgresql[${i}].name" "$CONFIG_FILE")
        endpoint=$(yq ".databases.aurora_postgresql[${i}].endpoint" "$CONFIG_FILE")
        port=$(yq ".databases.aurora_postgresql[${i}].port" "$CONFIG_FILE")
        username=$(yq ".databases.aurora_postgresql[${i}].username" "$CONFIG_FILE")
        secret_arn=$(yq ".databases.aurora_postgresql[${i}].password_secret_arn" "$CONFIG_FILE")

        log_detail "Deploying exporter for: ${name} (${endpoint}:${port})"

        local secret_name="pg-${name}-credentials"
        create_k8s_secret_from_arn "$secret_name" "$secret_arn" "password"

        # PG-WIRE-1: PostgreSQL 커스텀 쿼리(pg_replication_lag 등)를 postgres_exporter에
        #   --extend.query-path 로 연결하기 위한 ConfigMap 생성.
        #   custom-metrics/postgresql-*-custom-queries.yaml 을 단일 문서로 병합(--- 제거)한다.
        #   (postgres_exporter extend-query 는 단일 YAML 문서만 허용하므로 --- 다중문서 병합 시 구분자 제거)
        # CENTRAL-SYNC: 엔진 공통 중앙본(SSOT) 1벌을 모든 PG exporter가 공유
        # GRADE-SPLIT: 등급별 중앙본 postgresql-custom-queries-{gold,silver,bronze,none} 중 자기 등급을 마운트
        #   (legacy 2개 + 등급 tier 병합, tier 주기 cache_seconds 주입, 키 중복 시 중단)
        build_pg_grade_cms || return 1
        local grade
        grade=$(grade_of aurora_postgresql "$i")
        log_detail "  grade=${grade} (ConfigMap postgresql-custom-queries-${grade})"

        # PG-WALRCV-1: stat_wal_receiver 내장 컬렉터 명시 on/off (기본 OFF)
        local pg_walrcv_flag
        pg_walrcv_flag=$(pg_wal_receiver_flag) || return 1
        log_detail "  stat_wal_receiver=${pg_walrcv_flag}"

        cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: pg-exporter-${name}
  labels:
    app: postgres-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
    custom-metrics/engine: postgresql
    monitoring-grade: ${grade}
spec:
  replicas: ${EXPORTER_REPLICAS}
  # 교체할 때 새 Pod 를 먼저 띄우지 않는다: 모니터링 계정의 동시 접속 한도와 hard anti-affinity(노드 수 = replica 수)에서
  # 새 Pod 가 준비되지 못해 롤아웃이 멈추는 것을 막는다. 한 번에 한 개씩 내리고 올린다.
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 0
      maxUnavailable: 1
  selector:
    matchLabels:
      app: postgres-exporter
      target: ${name}
  template:
    metadata:
      labels:
        app: postgres-exporter
        target: ${name}
        component: database-exporter
        exporter-type: postgresql
        managed-by: deploy-sh
        db-engine: aurora_postgresql
        db-instance: ${name}
        account-id: "${AWS_ACCOUNT_ID}"
        region: ${AWS_REGION}
      # EXPORTER-HA-1: prometheus.io/* Pod 어노테이션 제거.
      #   prometheus 차트 기본 job(kubernetes-pods / kubernetes-service-endpoints)이 이 어노테이션을
      #   보고 같은 endpoint 를 또 수집하면 job 라벨만 다른 중복 시계열(db_instance/db_engine 없음)이
      #   생겨 차트·AI 가 같은 Pod 를 두 번 세거나 엉뚱한 job 으로 집계한다. 수집은
      #   update_prometheus_scrape_config 의 전용 job 만 담당한다.
    spec:
      # EXPORTER-HA-1: '같은 DB 를 보는 같은 Exporter' 의 replica 끼리만 같은 노드를 금지한다.
      #   required(hard) + matchLabels{app, target}: target(=DB 이름)까지 키에 넣어야 다른 DB 의
      #   같은 엔진 Exporter 와는 노드를 공유할 수 있다(엔진 전체를 키로 쓰면 DB 수 > 노드 수에서
      #   무조건 Pending 이 된다). soft(preferred) 로는 리소스 압박 시 두 replica 가 같은 노드에
      #   몰려 노드 1대 장애로 해당 DB 수집이 동시에 끊길 수 있어 hard 로 올린다.
      #   전제: 워커 노드 >= 2. 단일 노드에서는 2번째 replica 가 Pending 으로 남는다
      #   (의도된 fail-visible — 노드를 늘리거나 monitoring.exporter_ha=false 로 명시 비활성화).
      affinity:
        podAntiAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector:
                matchLabels:
                  app: postgres-exporter
                  target: ${name}
              topologyKey: kubernetes.io/hostname
      containers:
        - name: postgres-exporter
          image: prometheuscommunity/postgres-exporter:v0.16.0
          # PG-WIRE-1: 커스텀 쿼리 파일을 로드하도록 extend.query-path 지정.
          #   ⚠️ --extend.query-path 는 postgres_exporter에서 deprecated(하지만 v0.16.0에서는
          #      여전히 동작). 향후 메이저 버전에서 제거 예정이므로, 장기적으로는 built-in collector
          #      (--collector.stat_statements 등) 또는 sql_exporter 로의 이관을 고려할 것.
          #      replication lag는 내장 Replication collector로 대체 가능하나 pg_replication_lag
          #      이름은 커스텀 쿼리로만 제공되므로 recording rule 호환을 위해 현재 방식 유지.
          args:
            - "--extend.query-path=/etc/postgres-exporter/queries.yaml"
            # Aurora does not expose the physical WAL collector's directory data.
            # v0.16's bgwriter collector also references columns removed in PG17.
            # Version-aware pg_rt_checkpointer_stats supplies checkpoint metrics.
            - "--no-collector.stat_bgwriter"
            - "--no-collector.wal"
            # The shared pg_replication query handles Aurora and PostgreSQL.
            - "--no-collector.replication"
            # 내장 테이블 통계는 접속 주소의 데이터베이스(postgres) 하나에서만 나온다. 같은 지표를 모든 데이터베이스에서
            # 내는 쿼리(custom-metrics/postgresql-custom-queries.yaml 의 pg_stat_user_tables)가 대신한다.
            - "--no-collector.stat_user_tables"
            # PG-WALRCV-1: PG_ENABLE_WAL_RECEIVER 로 결정된 명시 플래그(기본 --no-collector.*)
            - "${pg_walrcv_flag}"
          ports:
            - containerPort: 9187
              name: metrics
          env:
            - name: DATA_SOURCE_PASS
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}
                  key: password
            - name: DATA_SOURCE_URI
              value: "${endpoint}:${port}/postgres?sslmode=require"   # R4: dbname 미지정 시 사용자명 DB로 접속되므로 postgres 명시
            - name: DATA_SOURCE_USER
              value: "${username}"
            # R5: /postgres 접속 + 업무 DB 통계도 수집
            - name: PG_EXPORTER_AUTO_DISCOVER_DATABASES
              value: "true"
            - name: PG_EXPORTER_EXCLUDE_DATABASES
              value: "rdsadmin,template0,template1"
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 200m
              memory: 128Mi
          livenessProbe:
            httpGet:
              path: /
              port: 9187
            initialDelaySeconds: 30
            periodSeconds: 30
          readinessProbe:
            httpGet:
              path: /
              port: 9187
            initialDelaySeconds: 5
            periodSeconds: 10
            timeoutSeconds: 5
          # PG-WIRE-1: 커스텀 쿼리 ConfigMap 마운트
          volumeMounts:
            - name: custom-queries
              mountPath: /etc/postgres-exporter
              readOnly: true
      volumes:
        - name: custom-queries
          configMap:
            name: postgresql-custom-queries-${grade}
---
apiVersion: v1
kind: Service
metadata:
  name: pg-exporter-${name}
  labels:
    app: postgres-exporter
    target: ${name}
    component: database-exporter
    exporter-type: postgresql
    managed-by: deploy-sh
    db-engine: aurora_postgresql
    db-instance: ${name}
    account-id: "${AWS_ACCOUNT_ID}"
    region: ${AWS_REGION}
spec:
  ports:
    - port: 9187
      targetPort: 9187
      name: metrics
  selector:
    app: postgres-exporter
    target: ${name}
EOF

    # EXPORTER-HA-1: replica >= 2 면 항상 PDB(minAvailable=1) — 롤링 업데이트/노드 드레인
    #   중에도 최소 1개 Exporter 가 살아 있어 해당 DB 시계열이 끊기지 않는다.
    if [[ "${EXPORTER_REPLICAS}" -ge 2 ]]; then
    cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: postgres-exporter-${name}-pdb
  labels:
    app: postgres-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app: postgres-exporter
      target: ${name}
EOF
    else
        kubectl -n "$NAMESPACE" delete pdb \
            -l "app=postgres-exporter,target=${name},app.kubernetes.io/part-of=db-monitoring" --ignore-not-found
    fi

        log_info "  ✓ PostgreSQL exporter deployed: ${name}"
    done
}

# =============================================================================
# SQL Server Exporter / SQL Server 익스포터
# =============================================================================
deploy_sqlserver_exporters() {
    local count
    count=$(yq '.databases.rds_sqlserver | length' "$CONFIG_FILE")

    if [[ $count -eq 0 ]]; then
        log_detail "No RDS SQL Server targets configured, skipping / RDS SQL Server 대상 없음, 건너뜀"
        return
    fi

    log_step "Deploying SQL Server exporters (${count} targets) / SQL Server 익스포터 배포 중..."

    for ((i=0; i<count; i++)); do
        local name endpoint port username secret_arn database dsn_db=""
        name=$(yq ".databases.rds_sqlserver[${i}].name" "$CONFIG_FILE")
        endpoint=$(yq ".databases.rds_sqlserver[${i}].endpoint" "$CONFIG_FILE")
        port=$(yq ".databases.rds_sqlserver[${i}].port" "$CONFIG_FILE")
        username=$(yq ".databases.rds_sqlserver[${i}].username" "$CONFIG_FILE")
        secret_arn=$(yq ".databases.rds_sqlserver[${i}].password_secret_arn" "$CONFIG_FILE")
        # E2E4-M8: 선택 키 database — 수집 연결의 기본 DB. 비우면 로그인 기본 DB(보통 master)에서 실행된다.
        #   Query Store·인덱스 쿼리(DB 범위 뷰, DB_ID())는 이 DB 를 본다. 서버 범위 DMV 는 영향 없음.
        #   DSN 쿼리 문자열에 그대로 들어가므로 구분자(&?#=%/공백 등)가 없는 이름만 허용한다.
        database=$(yq ".databases.rds_sqlserver[${i}].database // \"\"" "$CONFIG_FILE")
        if [[ -n "$database" ]]; then
            if [[ ! "$database" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
                log_error "databases.rds_sqlserver[${i}].database: 영문·숫자·_ . - 만 쓸 수 있습니다 (got: ${database})"; exit 1
            fi
            dsn_db="&database=${database}"
        fi

        log_detail "Deploying exporter for: ${name} (${endpoint}:${port})"

        local secret_name="mssql-${name}-credentials"
        create_k8s_secret_from_arn "$secret_name" "$secret_arn" "password"

        local grade collectors
        grade=$(grade_of rds_sqlserver "$i"); collectors=$(grade_collectors sqlserver "$grade")
        log_detail "  grade=${grade} collectors=[${collectors}]"
        # ── CUSTOM-1 하이브리드: sql_exporter 사이드카용 ConfigMap 2개 생성 ──
        # (1) collector 파일 3개(realtime/standard/deep) — sql_exporter 포맷 커스텀 쿼리
        # CENTRAL-SYNC: collector 파일은 엔진 공통 중앙본 mssql-collectors 1벌 공유
        _rcmtmp="$(mktemp -d)"  # R6
        _render_cm sqlserver realtime "${SCRIPT_DIR}/custom-metrics/sqlserver/realtime.yaml" "$_rcmtmp/realtime.yaml" || exit 1
        _render_cm sqlserver standard "${SCRIPT_DIR}/custom-metrics/sqlserver/standard.yaml" "$_rcmtmp/standard.yaml" || exit 1
        _render_cm sqlserver deep     "${SCRIPT_DIR}/custom-metrics/sqlserver/deep.yaml"     "$_rcmtmp/deep.yaml"     || exit 1
        kubectl create configmap "mssql-collectors" -n "$NAMESPACE" \
          --from-file=realtime.yaml="$_rcmtmp/realtime.yaml" \
          --from-file=standard.yaml="$_rcmtmp/standard.yaml" \
          --from-file=deep.yaml="$_rcmtmp/deep.yaml" \
          --dry-run=client -o yaml | kubectl apply -f -
        # (2) sql_exporter 메인 config — target DSN(비밀번호는 env 확장)과 collector_files 참조.
        #     burningalchemist/sql_exporter는 data_source_name의 ${ENV} 확장을 지원(env SQLSERVER_PASSWORD).
        local mssql_dsn_cm="mssql-sqlexporter-config-${name}"
        cat <<SQLEXPCFG | kubectl apply -n "$NAMESPACE" -f -
apiVersion: v1
kind: ConfigMap
metadata:
  name: ${mssql_dsn_cm}
  labels:
    app: mssql-exporter
    target: ${name}
data:
  sql_exporter.yml: |
    global:
      scrape_timeout_offset: 500ms
      # AUDIT C06: 전역 min_interval 0s 제거 — collector 파일의 tier별 min_interval(10s/60s/3600s)이 DB 실행 주기를 결정
      max_connections: 3
      max_idle_connections: 3
    target:
      data_source_name: 'sqlserver://${username}:\${SQLSERVER_PASSWORD}@${endpoint}:${port}?encrypt=true&trustservercertificate=true${dsn_db}'
      collectors: [${collectors}]
    collector_files:
      - /etc/sql-exporter/collectors/*.yaml
SQLEXPCFG

        cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: mssql-exporter-${name}
  labels:
    app: mssql-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
    custom-metrics/engine: sqlserver
    monitoring-grade: ${grade}
spec:
  replicas: ${EXPORTER_REPLICAS}
  # 교체할 때 새 Pod 를 먼저 띄우지 않는다: 모니터링 계정의 동시 접속 한도와 hard anti-affinity(노드 수 = replica 수)에서
  # 새 Pod 가 준비되지 못해 롤아웃이 멈추는 것을 막는다. 한 번에 한 개씩 내리고 올린다.
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 0
      maxUnavailable: 1
  selector:
    matchLabels:
      app: mssql-exporter
      target: ${name}
  template:
    metadata:
      labels:
        app: mssql-exporter
        target: ${name}
        component: database-exporter
        exporter-type: sqlserver
        managed-by: deploy-sh
        db-engine: rds_sqlserver
        db-instance: ${name}
        account-id: "${AWS_ACCOUNT_ID}"
        region: ${AWS_REGION}
      # EXPORTER-HA-1: prometheus.io/* Pod 어노테이션 제거.
      #   prometheus 차트 기본 job(kubernetes-pods / kubernetes-service-endpoints)이 이 어노테이션을
      #   보고 같은 endpoint 를 또 수집하면 job 라벨만 다른 중복 시계열(db_instance/db_engine 없음)이
      #   생겨 차트·AI 가 같은 Pod 를 두 번 세거나 엉뚱한 job 으로 집계한다. 수집은
      #   update_prometheus_scrape_config 의 전용 job 만 담당한다.
    spec:
      # EXPORTER-HA-1: '같은 DB 를 보는 같은 Exporter' 의 replica 끼리만 같은 노드를 금지한다.
      #   required(hard) + matchLabels{app, target}: target(=DB 이름)까지 키에 넣어야 다른 DB 의
      #   같은 엔진 Exporter 와는 노드를 공유할 수 있다(엔진 전체를 키로 쓰면 DB 수 > 노드 수에서
      #   무조건 Pending 이 된다). soft(preferred) 로는 리소스 압박 시 두 replica 가 같은 노드에
      #   몰려 노드 1대 장애로 해당 DB 수집이 동시에 끊길 수 있어 hard 로 올린다.
      #   전제: 워커 노드 >= 2. 단일 노드에서는 2번째 replica 가 Pending 으로 남는다
      #   (의도된 fail-visible — 노드를 늘리거나 monitoring.exporter_ha=false 로 명시 비활성화).
      affinity:
        podAntiAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector:
                matchLabels:
                  app: mssql-exporter
                  target: ${name}
              topologyKey: kubernetes.io/hostname
      containers:
        - name: mssql-exporter
          # ⚠️ awaragi/prometheus-mssql-exporter는 커스텀 SQL 쿼리를 지원하지 않음.
          #    custom-metrics/sqlserver/*.yaml(sql_exporter 포맷)을 활용하려면
          #    burningalchemist/sql_exporter로 교체해야 함. (기술검토 I-4 / C-3)
          image: awaragi/prometheus-mssql-exporter:v1.3.0
          imagePullPolicy: IfNotPresent
          ports:
            - containerPort: 4000
              name: metrics
          env:
            - name: SERVER
              value: "${endpoint}"
            - name: PORT
              value: "${port}"
            - name: USERNAME
              value: "${username}"
            - name: PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}
                  key: password
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 200m
              memory: 128Mi
          livenessProbe:
            # PROD-HIGH-1: awaragi/prometheus-mssql-exporter 는 /metrics 만 노출하고
            #   /-/healthy 는 없어 404 → liveness 실패 → CrashLoopBackOff.
            #   DB 접속 여부와 무관하게 프로세스 생존만 확인하도록 tcpSocket 사용.
            tcpSocket:
              port: 4000
            initialDelaySeconds: 30
            periodSeconds: 30
            failureThreshold: 3
          # PROD-HIGH-2: readinessProbe 추가(기존 누락) — /metrics 응답 시에만 scrape 대상.
          readinessProbe:
            httpGet:
              path: /metrics
              port: 4000
            initialDelaySeconds: 10
            periodSeconds: 15
            timeoutSeconds: 5
            failureThreshold: 3
        # ── CUSTOM-1 하이브리드: sql_exporter 사이드카 (심층 커스텀 쿼리 수집) ──
        #   awaragi(기본 지표, 4000)는 유지하고, 커스텀 쿼리(wait stats/tempdb/buffer cache 등)는
        #   sql_exporter(9399)가 custom-metrics/sqlserver collector로 수집한다.
        - name: sql-exporter
          image: burningalchemist/sql_exporter:0.14.3
          imagePullPolicy: IfNotPresent
          args:
            - "-config.file=/etc/sql-exporter/sql_exporter.yml"
          ports:
            - containerPort: 9399
              name: sqlexp
          env:
            # DSN의 \${SQLSERVER_PASSWORD} 확장에 사용 (Secret에서 주입)
            - name: SQLSERVER_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}
                  key: password
            # [DEP-029] sql_exporter 0.14.3 은 config 의 data_source_name 안 환경변수 참조(ENV)를 확장하지 않는다.
            #   K8s dependent env(괄호 변수참조)로 완성된 DSN 을 만들어 SQLEXPORTER_TARGET_DSN 으로 주입하면
            #   config의 data_source_name 대신 이 값이 사용된다. (매니페스트에 평문 비밀번호 없음 — Secret에서 옴)
            - name: SQLEXPORTER_TARGET_DSN
              value: "sqlserver://${username}:\$(SQLSERVER_PASSWORD)@${endpoint}:${port}?encrypt=true&trustservercertificate=true${dsn_db}"
          volumeMounts:
            - name: sqlexp-config
              mountPath: /etc/sql-exporter
              readOnly: true
            - name: sqlexp-collectors
              mountPath: /etc/sql-exporter/collectors
              readOnly: true
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 200m
              memory: 128Mi
          livenessProbe:
            tcpSocket:
              port: 9399
            initialDelaySeconds: 30
            periodSeconds: 30
            failureThreshold: 3
          readinessProbe:
            httpGet:
              path: /healthz
              port: 9399
            initialDelaySeconds: 10
            periodSeconds: 15
            timeoutSeconds: 5
            failureThreshold: 3
      volumes:
        - name: sqlexp-config
          configMap:
            name: mssql-sqlexporter-config-${name}
            items:
              - key: sql_exporter.yml
                path: sql_exporter.yml
        - name: sqlexp-collectors
          configMap:
            name: mssql-collectors
---
apiVersion: v1
kind: Service
metadata:
  name: mssql-exporter-${name}
  labels:
    app: mssql-exporter
    target: ${name}
    component: database-exporter
    exporter-type: sqlserver
    managed-by: deploy-sh
    db-engine: rds_sqlserver
    db-instance: ${name}
    account-id: "${AWS_ACCOUNT_ID}"
    region: ${AWS_REGION}
spec:
  ports:
    - port: 4000
      targetPort: 4000
      name: metrics
  selector:
    app: mssql-exporter
    target: ${name}
---
# CUSTOM-1 하이브리드: sql_exporter 사이드카(9399) scrape용 Service.
# EXPORTER-HA-1: prometheus.io/* 어노테이션 제거 — 차트 기본 job(kubernetes-service-endpoints)이
#   같은 endpoint 를 중복 수집한다. 수집은 전용 job(mssql-sqlexporter) 가 아래 라벨로만 한다.
apiVersion: v1
kind: Service
metadata:
  name: mssql-sqlexporter-${name}
  labels:
    app: mssql-exporter
    target: ${name}
    component: sql-exporter-sidecar
    exporter-type: sqlserver
    managed-by: deploy-sh
    db-engine: rds_sqlserver
    db-instance: ${name}
    account-id: "${AWS_ACCOUNT_ID}"
    region: ${AWS_REGION}
spec:
  ports:
    - port: 9399
      targetPort: 9399
      name: sqlexp
  selector:
    app: mssql-exporter
    target: ${name}
EOF

    # EXPORTER-HA-1: replica >= 2 면 항상 PDB(minAvailable=1) — 롤링 업데이트/노드 드레인
    #   중에도 최소 1개 Exporter 가 살아 있어 해당 DB 시계열이 끊기지 않는다.
    if [[ "${EXPORTER_REPLICAS}" -ge 2 ]]; then
    cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: mssql-exporter-${name}-pdb
  labels:
    app: mssql-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app: mssql-exporter
      target: ${name}
EOF
    else
        kubectl -n "$NAMESPACE" delete pdb \
            -l "app=mssql-exporter,target=${name},app.kubernetes.io/part-of=db-monitoring" --ignore-not-found
    fi

        log_info "  ✓ SQL Server exporter deployed: ${name}"
    done
}

# =============================================================================
# Oracle Exporter (AUDIT C08) / Oracle 익스포터
#   공식 Oracle exporter: container-registry.oracle.com/database/observability-exporter
#   (구 iamseth/oracledb_exporter 는 유지보수 중단). 노출 포트 9161, 메트릭 접두어 oracledb_
#   기본 지표 + custom-metrics/oracle/official/*.yaml (tier별 scrapeinterval 캐시)
# =============================================================================
deploy_oracle_exporters() {
    local count
    count=$(yq '.databases.rds_oracle | length' "$CONFIG_FILE" 2>/dev/null || echo 0)
    [[ -z "$count" || "$count" == "null" ]] && count=0
    if [[ $count -eq 0 ]]; then
        log_detail "No RDS Oracle targets configured, skipping / Oracle 대상 없음, 건너뜀"
        return
    fi
    log_step "Deploying Oracle exporters (${count} targets) / Oracle 익스포터 배포 중..."

    # 커스텀 지표 중앙본 1벌 (CENTRAL-SYNC 대상)
    _rcmtmp="$(mktemp -d)"  # R6
    _render_cm oracle realtime "${SCRIPT_DIR}/custom-metrics/oracle/official/realtime.yaml" "$_rcmtmp/realtime.yaml" || exit 1
    _render_cm oracle standard "${SCRIPT_DIR}/custom-metrics/oracle/official/standard.yaml" "$_rcmtmp/standard.yaml" || exit 1
    _render_cm oracle deep     "${SCRIPT_DIR}/custom-metrics/oracle/official/deep.yaml"     "$_rcmtmp/deep.yaml"     || exit 1
    kubectl create configmap oracle-custom-metrics -n "$NAMESPACE" \
      --from-file=realtime.yaml="$_rcmtmp/realtime.yaml" \
      --from-file=standard.yaml="$_rcmtmp/standard.yaml" \
      --from-file=deep.yaml="$_rcmtmp/deep.yaml" \
      --dry-run=client -o yaml | kubectl apply -f -

    local oracle_image="${ORACLE_EXPORTER_IMAGE:-container-registry.oracle.com/database/observability-exporter:2.5.0}"

    for ((i=0; i<count; i++)); do
        local name endpoint port service username secret_arn
        name=$(yq ".databases.rds_oracle[${i}].name" "$CONFIG_FILE")
        endpoint=$(yq ".databases.rds_oracle[${i}].endpoint" "$CONFIG_FILE")
        port=$(yq ".databases.rds_oracle[${i}].port // 1521" "$CONFIG_FILE")
        service=$(yq ".databases.rds_oracle[${i}].service_name // \"ORCL\"" "$CONFIG_FILE")
        username=$(yq ".databases.rds_oracle[${i}].username" "$CONFIG_FILE")
        secret_arn=$(yq ".databases.rds_oracle[${i}].password_secret_arn" "$CONFIG_FILE")
        log_detail "Deploying exporter for: ${name} (${endpoint}:${port}/${service})"

        local secret_name="oracle-${name}-credentials"
        create_k8s_secret_from_arn "$secret_name" "$secret_arn" "password"

        # GRADE-SPLIT: 등급에 포함된 tier 파일만 custom 목록에 넣는다
        local grade t oracle_custom_block=""
        grade=$(grade_of rds_oracle "$i")
        for t in $(grade_tiers "$grade"); do
            oracle_custom_block="${oracle_custom_block}
        - /etc/oracle-exporter/custom/${t}.yaml"
        done
        if [[ -n "$oracle_custom_block" ]]; then oracle_custom_block="      custom:${oracle_custom_block}"
        else oracle_custom_block="      custom: []"; fi
        log_detail "  grade=${grade}"

        cat <<ORAEOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: v1
kind: ConfigMap
metadata:
  name: oracle-exporter-config-${name}
  labels:
    app: oracle-exporter
    target: ${name}
data:
  config.yaml: |
    databases:
      default:
        username: ${username}
        passwordFile: /etc/oracle-exporter/credentials/password
        url: ${endpoint}:${port}/${service}
        queryTimeout: 10
        maxOpenConns: 2
        maxIdleConns: 1
    metrics:
      default: /default-metrics.toml
${oracle_custom_block}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: oracle-exporter-${name}
  labels:
    app: oracle-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
    custom-metrics/engine: oracle
    monitoring-grade: ${grade}
spec:
  replicas: ${EXPORTER_REPLICAS}
  # 교체할 때 새 Pod 를 먼저 띄우지 않는다: 모니터링 계정의 동시 접속 한도와 hard anti-affinity(노드 수 = replica 수)에서
  # 새 Pod 가 준비되지 못해 롤아웃이 멈추는 것을 막는다. 한 번에 한 개씩 내리고 올린다.
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 0
      maxUnavailable: 1
  selector:
    matchLabels:
      app: oracle-exporter
      target: ${name}
  template:
    metadata:
      labels:
        app: oracle-exporter
        target: ${name}
        component: database-exporter
        exporter-type: oracle
        managed-by: deploy-sh
        db-engine: rds_oracle
        db-instance: ${name}
        account-id: "${AWS_ACCOUNT_ID}"
        region: ${AWS_REGION}
    spec:
      automountServiceAccountToken: false
      # EXPORTER-HA-1: '같은 DB 를 보는 같은 Exporter' 의 replica 끼리만 같은 노드를 금지한다.
      #   required(hard) + matchLabels{app, target}: target(=DB 이름)까지 키에 넣어야 다른 DB 의
      #   같은 엔진 Exporter 와는 노드를 공유할 수 있다(엔진 전체를 키로 쓰면 DB 수 > 노드 수에서
      #   무조건 Pending 이 된다). soft(preferred) 로는 리소스 압박 시 두 replica 가 같은 노드에
      #   몰려 노드 1대 장애로 해당 DB 수집이 동시에 끊길 수 있어 hard 로 올린다.
      #   전제: 워커 노드 >= 2. 단일 노드에서는 2번째 replica 가 Pending 으로 남는다
      #   (의도된 fail-visible — 노드를 늘리거나 monitoring.exporter_ha=false 로 명시 비활성화).
      affinity:
        podAntiAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector:
                matchLabels:
                  app: oracle-exporter
                  target: ${name}
              topologyKey: kubernetes.io/hostname
      containers:
        - name: oracle-exporter
          image: ${oracle_image}
          imagePullPolicy: IfNotPresent
          args:
            - "--config.file=/etc/oracle-exporter/config.yaml"
          ports:
            - containerPort: 9161
              name: metrics
          volumeMounts:
            - name: credentials
              mountPath: /etc/oracle-exporter/credentials
              readOnly: true
            - name: exporter-config
              mountPath: /etc/oracle-exporter/config.yaml
              subPath: config.yaml
            - name: custom-metrics
              mountPath: /etc/oracle-exporter/custom
              readOnly: true
          resources:
            requests: { cpu: 50m, memory: 96Mi }
            limits:   { cpu: 300m, memory: 256Mi }
          livenessProbe:
            tcpSocket: { port: 9161 }
            initialDelaySeconds: 30
            periodSeconds: 30
          readinessProbe:
            httpGet: { path: /metrics, port: 9161 }
            initialDelaySeconds: 20
            periodSeconds: 30
            timeoutSeconds: 15
            failureThreshold: 3
      volumes:
        - name: credentials
          secret:
            secretName: ${secret_name}
        - name: exporter-config
          configMap:
            name: oracle-exporter-config-${name}
        - name: custom-metrics
          configMap:
            name: oracle-custom-metrics
---
apiVersion: v1
kind: Service
metadata:
  name: oracle-exporter-${name}
  labels:
    app: oracle-exporter
    target: ${name}
    component: database-exporter
    exporter-type: oracle
    managed-by: deploy-sh
    db-engine: rds_oracle
    db-instance: ${name}
    account-id: "${AWS_ACCOUNT_ID}"
    region: ${AWS_REGION}
spec:
  ports:
    - port: 9161
      targetPort: 9161
      name: metrics
  selector:
    app: oracle-exporter
    target: ${name}
ORAEOF

        # EXPORTER-HA-1: replica >= 2 면 항상 PDB(minAvailable=1)
        if [[ "${EXPORTER_REPLICAS}" -ge 2 ]]; then
        cat <<ORAPDB | kubectl apply -n "$NAMESPACE" -f -
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: oracle-exporter-${name}-pdb
  labels:
    app: oracle-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app: oracle-exporter
      target: ${name}
ORAPDB
        else
            kubectl -n "$NAMESPACE" delete pdb \
                -l "app=oracle-exporter,target=${name},app.kubernetes.io/part-of=db-monitoring" --ignore-not-found
        fi
        log_info "  ✓ Oracle exporter deployed: ${name}"
    done
}

# >>> F2 redis-lua-tmp
# redis Lua 사전 렌더 임시 디렉터리 — 이 프로세스가 `mktemp -d` 로 직접 만든 디렉터리 한 곳만 쓰고, 정리는 EXIT trap 한 곳에서만 한다.
#  · 삭제 대상은 _DBOPS_LUA_TMPDIR 하나뿐이다: 환경변수·인자·dirname()·공유 경로·사용자 입력 경로로는 삭제하지 않는다(로드 때마다 비워 외부 주입을 막는다).
#  · 정리 전 검사(하나라도 어긋나면 아무것도 지우지 않고 경고만 낸다): 비어있지 않음 / 절대경로 / `${TMPDIR:-/tmp}/dbops-lua.` 접두사 일치 /
#    접두사 뒤가 영숫자뿐(중첩·`.`·`..`·공백·glob 불가) / 심볼릭 링크가 아닌 디렉터리.
#  · `rm -rf` 를 쓰지 않는다: 렌더 산출물 한 파일(redis-custom-metrics.lua)만 `rm -f` 하고 `rmdir` 로 빈 디렉터리만 제거한다(그 밖의 파일이 있으면 남기고 경고).
#  · 다른 EXIT trap 이 이미 있으면 덮어쓰지 않고 실패 폐쇄한다(정리를 보장할 수 없으므로 임시 디렉터리를 만들지 않는다).
_DBOPS_LUA_TMPDIR=""
_dbops_lua_tmp_prefix() {
  local b="${TMPDIR:-/tmp}"
  while [ -n "${b}" ] && [ "${b%/}" != "${b}" ]; do b="${b%/}"; done
  printf '%s/dbops-lua.' "${b}"
}
_dbops_lua_tmp_abs() {
  case "$1" in /*) return 0;; esac
  case "$(uname -s 2>/dev/null)" in
    MINGW*|MSYS*|CYGWIN*) case "$1" in [A-Za-z]:/*) return 0;; esac;;
  esac
  return 1
}
_dbops_lua_tmp_out_ok() {  # 렌더 출력 경로는 우리 디렉터리 안의 그 파일 하나뿐이어야 한다(그 밖은 렌더도 삭제도 하지 않는다)
  [ -n "${_DBOPS_LUA_TMPDIR}" ] && [ "$1" = "${_DBOPS_LUA_TMPDIR}/redis-custom-metrics.lua" ]
}
_dbops_lua_tmp_cleanup() {  # EXIT trap 전용. 어떤 경우에도 0 을 반환해 종료 코드를 바꾸지 않는다.
  local d="${_DBOPS_LUA_TMPDIR:-}" pfx rest
  _DBOPS_LUA_TMPDIR=""
  [ -n "${d}" ] || return 0
  pfx="$(_dbops_lua_tmp_prefix)"
  if ! _dbops_lua_tmp_abs "${d}"; then
    printf '[WARN] redis Lua 임시 디렉터리 정리 거부(절대경로 아님): %s\n' "${d}" >&2; return 0
  fi
  case "${d}" in
    "${pfx}"?*) ;;
    *) printf '[WARN] redis Lua 임시 디렉터리 정리 거부(접두사 %s 불일치): %s\n' "${pfx}" "${d}" >&2; return 0;;
  esac
  rest="${d#"${pfx}"}"
  case "${rest}" in
    *[!A-Za-z0-9]*) printf '[WARN] redis Lua 임시 디렉터리 정리 거부(접두사 뒤가 영숫자 한 단계가 아님): %s\n' "${d}" >&2; return 0;;
  esac
  if [ -L "${d}" ] || { [ -e "${d}" ] && [ ! -d "${d}" ]; }; then
    printf '[WARN] redis Lua 임시 디렉터리 정리 거부(디렉터리가 아니거나 심볼릭 링크): %s\n' "${d}" >&2; return 0
  fi
  [ -d "${d}" ] || return 0
  rm -f -- "${d}/redis-custom-metrics.lua" 2>/dev/null || true
  rmdir -- "${d}" 2>/dev/null || printf '[WARN] redis Lua 임시 디렉터리에 예상 밖 항목이 있어 남겨 둠: %s\n' "${d}" >&2
  return 0
}
_dbops_lua_tmp_acquire() {  # 성공하면 _DBOPS_LUA_TMPDIR 가 접두사 검사를 통과한 이 프로세스 소유 디렉터리를 가리킨다(이미 있으면 재사용)
  [ -z "${_DBOPS_LUA_TMPDIR}" ] || return 0
  local pfx cur d
  cur="$(trap -p EXIT)"
  case "${cur}" in
    ""|*_dbops_lua_tmp_cleanup*) ;;
    *) printf '[ERROR] redis Lua 임시 디렉터리 정리를 보장할 수 없음: 다른 EXIT trap 이 이미 있음\n' >&2; return 1;;
  esac
  pfx="$(_dbops_lua_tmp_prefix)"
  if ! _dbops_lua_tmp_abs "${pfx}"; then
    printf '[ERROR] redis Lua 임시 디렉터리 거부: TMPDIR 가 절대경로가 아님 (%s)\n' "${pfx}" >&2; return 1
  fi
  trap _dbops_lua_tmp_cleanup EXIT
  d="$(mktemp -d "${pfx}XXXXXX")" || { printf '[ERROR] redis Lua 임시 디렉터리 생성 실패\n' >&2; return 1; }
  case "${d}" in
    "${pfx}"?*) ;;
    *) printf '[ERROR] mktemp 결과가 접두사 %s 와 달라 사용하지 않음(삭제도 하지 않음): %s\n' "${pfx}" "${d}" >&2; return 1;;
  esac
  _DBOPS_LUA_TMPDIR="${d}"
}
# <<< F2 redis-lua-tmp

# =============================================================================
# Redis Exporter / Redis 익스포터
# =============================================================================
deploy_redis_exporters() {
    local count
    count=$(yq '.databases.elasticache_redis | length' "$CONFIG_FILE")

    if [[ $count -eq 0 ]]; then
        log_detail "No ElastiCache Redis targets configured, skipping / Redis 대상 없음, 건너뜀"
        return
    fi

    log_step "Deploying Redis exporters (${count} targets) / Redis 익스포터 배포 중..."

    # AUDIT C08: Lua 스크립트 중앙본 1벌 (CENTRAL-SYNC 대상)
    # >>> F2 redis-lua-render
    # central-sync.sh·interval-wiring.sh 와 같은 CLI(scripts/render-redis-lua.py)가 합성한 바이트만 올린다
    # (바이트가 달라지면 custom-metrics-propagate 결합 체크섬이 왕복해 exporter 가 반복 롤링된다).
    # 렌더 실패/빈 출력/과대 출력이면 redis-custom-lua 와 exporter 를 하나도 건드리기 전에 중단한다.
    # --registry-optional 은 쓰지 않는다: 레지스트리 파일이 없으면 0건으로 낮추지 않고 실패한다.
    # 임시 디렉터리는 _dbops_lua_tmp_acquire 가 만든 한 곳이며 EXIT trap 에서만 정리된다(이 함수는 rm -rf 를 쓰지 않는다).
    local redis_lua
    _dbops_lua_tmp_acquire || { log_error "Redis Lua 임시 디렉터리 확보 실패 — 중단 / Failed to prepare temp dir for Redis Lua"; return 1; }
    redis_lua="${_DBOPS_LUA_TMPDIR}/redis-custom-metrics.lua"
    rm -f -- "${redis_lua}"
    if ! python3 "${SCRIPT_DIR}/scripts/render-redis-lua.py" \
            --base "${SCRIPT_DIR}/custom-metrics/redis/redis-custom-metrics.lua" \
            --registry "${SCRIPT_DIR}/custom-metrics/redis/console-scripts.yaml" \
            --out "${redis_lua}" >/dev/null \
        || [[ ! -s "${redis_lua}" ]] \
        || (( $(wc -c < "${redis_lua}") > 900000 )); then
        rm -f -- "${redis_lua}"
        log_error "Redis Lua 렌더 실패 — redis-custom-lua 를 갱신하지 않고 중단 / Redis Lua render failed; aborting before any change"
        return 1
    fi
    kubectl create configmap redis-custom-lua -n "$NAMESPACE" \
      --from-file=redis-custom-metrics.lua="${redis_lua}" \
      --dry-run=client -o yaml | kubectl apply -f -
    # <<< F2 redis-lua-render

    for ((i=0; i<count; i++)); do
        local name endpoint port auth_secret_arn tls_enabled
        name=$(yq ".databases.elasticache_redis[${i}].name" "$CONFIG_FILE")
        endpoint=$(yq ".databases.elasticache_redis[${i}].endpoint" "$CONFIG_FILE")
        port=$(yq ".databases.elasticache_redis[${i}].port" "$CONFIG_FILE")
        auth_secret_arn=$(yq ".databases.elasticache_redis[${i}].auth_token_secret_arn // \"\"" "$CONFIG_FILE")
        tls_enabled=$(yq ".databases.elasticache_redis[${i}].tls_enabled // false" "$CONFIG_FILE")

        log_detail "Deploying exporter for: ${name} (${endpoint}:${port})"

        # Build redis address
        local redis_scheme="redis"
        local extra_args=""
        if [[ "$tls_enabled" == "true" ]]; then
            redis_scheme="rediss"
            extra_args="--skip-tls-verification"
        fi

        local redis_addr="${redis_scheme}://${endpoint}:${port}"

        # args 블록 조립 (TLS면 skip-tls-verification 추가) — 빈 줄 방지
        local args_block="            - \"--redis.addr=${redis_addr}\""
        if [[ "$tls_enabled" == "true" ]]; then
            args_block="${args_block}
            - \"--skip-tls-verification\""
        fi

        # AUDIT C08: 커스텀 지표 — Lua(INFO 기반, 읽기 전용) + exporter 내장 옵션
        #   --script                : redis-custom-metrics.lua → redis_script_values{key=...}
        #   (R2) v1.62.0 에는 --lua-script-read-only 플래그가 없어 기동 실패 → 제거. 스크립트는 INFO 만 호출(쓰기 없음)
        #   --export-client-list=false (기본) / --ping-on-connect : 연결 지연 측정
        args_block="${args_block}
            - \"--script=/etc/redis-exporter/redis-custom-metrics.lua\"
            - \"--ping-on-connect\""
        # 키 그룹별 메모리(대형 키·패턴 분석)는 SCAN 부하가 커서 config.yaml 에 명시한 경우만 활성
        local key_groups
        key_groups=$(yq ".databases.elasticache_redis[${i}].key_groups // \"\"" "$CONFIG_FILE")
        if [[ -n "$key_groups" && "$key_groups" != "null" ]]; then
            args_block="${args_block}
            - \"--check-key-groups=${key_groups}\"
            - \"--max-distinct-key-groups=50\"
            - \"--check-keys-batch-size=500\""
        fi

        # env 블록 조립 (auth 있으면 REDIS_PASSWORD, 없으면 env: [])
        local env_block="          env: []"
        if [[ -n "$auth_secret_arn" && "$auth_secret_arn" != "null" && "$auth_secret_arn" != "" ]]; then
            local secret_name="redis-${name}-credentials"
            create_k8s_secret_from_arn "$secret_name" "$auth_secret_arn" "auth_token"
            env_block="          env:
            - name: REDIS_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}
                  key: auth_token"
        fi

        cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: redis-exporter-${name}
  labels:
    app: redis-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
    custom-metrics/engine: redis
spec:
  replicas: ${EXPORTER_REPLICAS}
  # 교체할 때 새 Pod 를 먼저 띄우지 않는다: 모니터링 계정의 동시 접속 한도와 hard anti-affinity(노드 수 = replica 수)에서
  # 새 Pod 가 준비되지 못해 롤아웃이 멈추는 것을 막는다. 한 번에 한 개씩 내리고 올린다.
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 0
      maxUnavailable: 1
  selector:
    matchLabels:
      app: redis-exporter
      target: ${name}
  template:
    metadata:
      labels:
        app: redis-exporter
        target: ${name}
        component: database-exporter
        exporter-type: redis
        managed-by: deploy-sh
        db-engine: elasticache_redis
        db-instance: ${name}
        account-id: "${AWS_ACCOUNT_ID}"
        region: ${AWS_REGION}
      # EXPORTER-HA-1: prometheus.io/* Pod 어노테이션 제거.
      #   prometheus 차트 기본 job(kubernetes-pods / kubernetes-service-endpoints)이 이 어노테이션을
      #   보고 같은 endpoint 를 또 수집하면 job 라벨만 다른 중복 시계열(db_instance/db_engine 없음)이
      #   생겨 차트·AI 가 같은 Pod 를 두 번 세거나 엉뚱한 job 으로 집계한다. 수집은
      #   update_prometheus_scrape_config 의 전용 job 만 담당한다.
    spec:
      # EXPORTER-HA-1: '같은 DB 를 보는 같은 Exporter' 의 replica 끼리만 같은 노드를 금지한다.
      #   required(hard) + matchLabels{app, target}: target(=DB 이름)까지 키에 넣어야 다른 DB 의
      #   같은 엔진 Exporter 와는 노드를 공유할 수 있다(엔진 전체를 키로 쓰면 DB 수 > 노드 수에서
      #   무조건 Pending 이 된다). soft(preferred) 로는 리소스 압박 시 두 replica 가 같은 노드에
      #   몰려 노드 1대 장애로 해당 DB 수집이 동시에 끊길 수 있어 hard 로 올린다.
      #   전제: 워커 노드 >= 2. 단일 노드에서는 2번째 replica 가 Pending 으로 남는다
      #   (의도된 fail-visible — 노드를 늘리거나 monitoring.exporter_ha=false 로 명시 비활성화).
      affinity:
        podAntiAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector:
                matchLabels:
                  app: redis-exporter
                  target: ${name}
              topologyKey: kubernetes.io/hostname
      containers:
        - name: redis-exporter
          image: oliver006/redis_exporter:v1.62.0
          ports:
            - containerPort: 9121
              name: metrics
          args:
${args_block}
${env_block}
          volumeMounts:
            - name: redis-custom-lua
              mountPath: /etc/redis-exporter
              readOnly: true
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 100m
              memory: 128Mi
          livenessProbe:
            httpGet:
              path: /health
              port: 9121
            initialDelaySeconds: 15
            periodSeconds: 30
          readinessProbe:
            httpGet:
              path: /health
              port: 9121
            initialDelaySeconds: 5
            periodSeconds: 10
      volumes:
        - name: redis-custom-lua
          configMap:
            name: redis-custom-lua
---
apiVersion: v1
kind: Service
metadata:
  name: redis-exporter-${name}
  labels:
    app: redis-exporter
    target: ${name}
    component: database-exporter
    exporter-type: redis
    managed-by: deploy-sh
    db-engine: elasticache_redis
    db-instance: ${name}
    account-id: "${AWS_ACCOUNT_ID}"
    region: ${AWS_REGION}
spec:
  ports:
    - port: 9121
      targetPort: 9121
      name: metrics
  selector:
    app: redis-exporter
    target: ${name}
EOF

    # EXPORTER-HA-1: replica >= 2 면 항상 PDB(minAvailable=1) — 롤링 업데이트/노드 드레인
    #   중에도 최소 1개 Exporter 가 살아 있어 해당 DB 시계열이 끊기지 않는다.
    if [[ "${EXPORTER_REPLICAS}" -ge 2 ]]; then
    cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: redis-exporter-${name}-pdb
  labels:
    app: redis-exporter
    target: ${name}
    app.kubernetes.io/part-of: db-monitoring
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app: redis-exporter
      target: ${name}
EOF
    else
        kubectl -n "$NAMESPACE" delete pdb \
            -l "app=redis-exporter,target=${name},app.kubernetes.io/part-of=db-monitoring" --ignore-not-found
    fi

        log_info "  ✓ Redis exporter deployed: ${name}"
    done
}

# =============================================================================
# DynamoDB Monitoring (CloudWatch Exporter) / DynamoDB 모니터링
# =============================================================================
# CloudWatch 수집기(YACE)가 이 설정에서 배포되는지: deploy_cloudwatch_exporter 와 같은 조건.
cloudwatch_exporter_expected() {
    local mode rds ec ddb ns_rds ns_ec ns_ddb
    mode=$(yq '.monitoring.cloudwatch.mode // "off"' "$CONFIG_FILE" 2>/dev/null || echo "off")
    [[ "$mode" == "exclusive" || "$mode" == "essential" || "$mode" == "full" ]] || return 1
    _yq_bool ns_rds '.monitoring.cloudwatch.namespaces.rds' true
    _yq_bool ns_ec '.monitoring.cloudwatch.namespaces.elasticache' true
    _yq_bool ns_ddb '.monitoring.cloudwatch.namespaces.dynamodb' true
    rds=$(( $(yq '.databases.aurora_mysql | length' "$CONFIG_FILE") + $(yq '.databases.aurora_postgresql | length' "$CONFIG_FILE") \
          + $(yq '.databases.rds_sqlserver | length' "$CONFIG_FILE") + $(yq '.databases.rds_oracle | length' "$CONFIG_FILE" 2>/dev/null || echo 0) ))
    ec=$(yq '.databases.elasticache_redis | length' "$CONFIG_FILE")
    ddb=$(yq '.databases.dynamodb | length' "$CONFIG_FILE")
    [[ "$ns_rds" != "true" ]] && rds=0
    [[ "$ns_ec" != "true" ]] && ec=0
    [[ "$ns_ddb" != "true" ]] && ddb=0
    [[ $((rds + ec + ddb)) -gt 0 ]]
}

remove_cloudwatch_exporter() {
    local current
    current=$(kubectl -n "$NAMESPACE" get deployment cloudwatch-exporter \
        --ignore-not-found -o json) || return 1
    if [[ -z "$current" ]]; then
        return 0
    fi
    if [[ $(printf '%s' "$current" | jq -r '.metadata.labels["app.kubernetes.io/part-of"] // ""') != "db-monitoring" ]]; then
        log_error "다른 설치의 cloudwatch-exporter가 있습니다. 기존 수집기를 보존합니다."
        return 1
    fi
    kubectl -n "$NAMESPACE" delete deployment/cloudwatch-exporter \
        service/cloudwatch-exporter configmap/cloudwatch-exporter-config --ignore-not-found
    log_info "CloudWatch 수집기 제거 완료 (CloudWatch 원본 지표는 보존)"
}

deploy_cloudwatch_exporter() {
    # ── ① AWS 기본 모니터링(CloudWatch) 공통 수집기 (YACE) ──────────────
    # config.monitoring.cloudwatch.mode 에 따라 수집 범위를 조절한다:
    #   off       : YACE 미배포. 상시 CloudWatch API 비용 0. AI Agent 가 진단 시점에만 직접 조회. (비권장이나 비용 0)
    #   exclusive : Exporter 가 못 주는 CloudWatch 고유 지표(호스트 OS/EBS/AWS 관리 레이어)만 수집. (권장 — 중복 없이 최소 비용)
    #   essential : 엔진별 핵심 소수 지표만. (최소 비용)
    #   full      : CloudWatch 제공 지표 전체. (비권장 — Exporter 와 중복 + 비용 최대)
    # ② Exporter/③ 커스텀은 DB 직접 접속이라 CloudWatch API 비용이 없다. 비용이 드는 ① 만 옵션화한다.
    local mysql_c pg_c mssql_c ora_c ec_c ddb_c rds_total
    local cw_mode cw_interval ns_rds ns_ec ns_ddb
    local RDS_METRICS EC_METRICS

    cw_mode=$(yq '.monitoring.cloudwatch.mode // "off"' "$CONFIG_FILE" 2>/dev/null || echo "off")
    cw_interval=$(yq '.monitoring.cloudwatch.scrape_interval_seconds // 300' "$CONFIG_FILE" 2>/dev/null || echo 300)
    _yq_bool ns_rds '.monitoring.cloudwatch.namespaces.rds' true
    _yq_bool ns_ec '.monitoring.cloudwatch.namespaces.elasticache' true
    _yq_bool ns_ddb '.monitoring.cloudwatch.namespaces.dynamodb' true
    [ -z "$cw_mode" ] && cw_mode="off"
    [ -z "$cw_interval" ] && cw_interval=300

    if [[ "$cw_mode" == "off" ]]; then
        remove_cloudwatch_exporter || return 1
        log_detail "CloudWatch 수집 mode=off — 이 설치의 YACE 수집 중지."
        return
    fi
    if [[ "$cw_mode" != "exclusive" && "$cw_mode" != "essential" && "$cw_mode" != "full" ]]; then
        log_error "monitoring.cloudwatch.mode 값이 올바르지 않습니다 (off/exclusive/essential/full 중 하나)."
        return 1
    fi

    mysql_c=$(yq '.databases.aurora_mysql | length' "$CONFIG_FILE")
    pg_c=$(yq '.databases.aurora_postgresql | length' "$CONFIG_FILE")
    mssql_c=$(yq '.databases.rds_sqlserver | length' "$CONFIG_FILE")
    ora_c=$(yq '.databases.rds_oracle | length' "$CONFIG_FILE" 2>/dev/null || echo 0)
    ec_c=$(yq '.databases.elasticache_redis | length' "$CONFIG_FILE")
    ddb_c=$(yq '.databases.dynamodb | length' "$CONFIG_FILE")
    [ -z "$ora_c" ] && ora_c=0
    rds_total=$((mysql_c + pg_c + mssql_c + ora_c))

    [[ "$ns_rds" != "true" ]] && rds_total=0
    [[ "$ns_ec" != "true" ]] && ec_c=0
    [[ "$ns_ddb" != "true" ]] && ddb_c=0

    if [[ $((rds_total + ec_c + ddb_c)) -eq 0 ]]; then
        remove_cloudwatch_exporter || return 1
        log_detail "CloudWatch 대상이 없어 YACE 수집을 중지했습니다."
        return
    fi

    log_step "Deploying CloudWatch exporter (YACE) — mode=${cw_mode} interval=${cw_interval}s RDS:${rds_total} EC:${ec_c} DDB:${ddb_c}"

    # mode 별 namespace metrics 목록 선택
    case "$cw_mode" in
        full)      RDS_METRICS=$(cat <<'MEOF'
            - name: CPUUtilization
              statistics: [Average, Maximum]
            - name: DatabaseConnections
              statistics: [Average, Maximum]
            - name: FreeableMemory
              statistics: [Average, Minimum]
            - name: FreeStorageSpace
              statistics: [Average, Minimum]
            - name: ReadIOPS
              statistics: [Average, Maximum]
            - name: WriteIOPS
              statistics: [Average, Maximum]
            - name: ReadLatency
              statistics: [Average, Maximum]
            - name: WriteLatency
              statistics: [Average, Maximum]
            - name: ReadThroughput
              statistics: [Average]
            - name: WriteThroughput
              statistics: [Average]
            - name: DiskQueueDepth
              statistics: [Average, Maximum]
            - name: NetworkReceiveThroughput
              statistics: [Average]
            - name: NetworkTransmitThroughput
              statistics: [Average]
            - name: SwapUsage
              statistics: [Average, Maximum]
            - name: BurstBalance
              statistics: [Average, Minimum]
            - name: EBSByteBalance%
              statistics: [Average, Minimum]
            - name: EBSIOBalance%
              statistics: [Average, Minimum]
            - name: ReplicaLag
              statistics: [Average, Maximum]
            - name: CheckpointLag
              statistics: [Average, Maximum]
            - name: CPUCreditUsage
              statistics: [Average]
            - name: CPUCreditBalance
              statistics: [Average, Minimum]
            - name: CPUSurplusCreditBalance
              statistics: [Average]
            - name: CPUSurplusCreditsCharged
              statistics: [Average]
            - name: AuroraReplicaLag
              statistics: [Average, Maximum]
            - name: MaximumUsedTransactionIDs
              statistics: [Average, Maximum]
            - name: TransactionLogsDiskUsage
              statistics: [Average]
            - name: TransactionLogsGeneration
              statistics: [Average]
            - name: OldestReplicationSlotLag
              statistics: [Average, Maximum]
            - name: ReplicationSlotDiskUsage
              statistics: [Average]
            - name: OldestLogicalReplicationSlotLag
              statistics: [Average, Maximum]
            - name: BinLogDiskUsage
              statistics: [Average, Maximum]
            - name: ConnectionAttempts
              statistics: [Sum]
            - name: ReplicationChannelLag
              statistics: [Average, Maximum]
            - name: FailedSQLServerAgentJobsCount
              statistics: [Sum]
            - name: TempDbAvailableDataSpace
              statistics: [Average, Minimum]
            - name: TempDbAvailableLogSpace
              statistics: [Average, Minimum]
            - name: TempDbDataFileUsage
              statistics: [Average, Maximum]
            - name: TempDbLogFileUsage
              statistics: [Average, Maximum]
            - name: FreeLocalStorage
              statistics: [Average, Minimum]
            - name: FreeLocalStoragePercent
              statistics: [Average, Minimum]
            - name: ReadIOPSLocalStorage
              statistics: [Average]
            - name: WriteIOPSLocalStorage
              statistics: [Average]
            - name: ReadLatencyLocalStorage
              statistics: [Average]
            - name: WriteLatencyLocalStorage
              statistics: [Average]
            - name: ReadThroughputLocalStorage
              statistics: [Average]
            - name: WriteThroughputLocalStorage
              statistics: [Average]
            - name: DiskQueueDepthLogVolume
              statistics: [Average]
            - name: FreeStorageSpaceLogVolume
              statistics: [Average, Minimum]
            - name: ReadIOPSLogVolume
              statistics: [Average]
            - name: WriteIOPSLogVolume
              statistics: [Average]
            - name: ReadLatencyLogVolume
              statistics: [Average]
            - name: WriteLatencyLogVolume
              statistics: [Average]
            - name: ReadThroughputLogVolume
              statistics: [Average]
            - name: WriteThroughputLogVolume
              statistics: [Average]
            - name: IamDbAuthConnectionRequests
              statistics: [Sum]
MEOF
) ;;
        exclusive) RDS_METRICS=$(cat <<'MEOF'
            - name: CPUUtilization
              statistics: [Average, Maximum]
            - name: FreeableMemory
              statistics: [Average, Minimum]
            - name: FreeStorageSpace
              statistics: [Average, Minimum]
            - name: ReadIOPS
              statistics: [Average, Maximum]
            - name: WriteIOPS
              statistics: [Average, Maximum]
            - name: ReadLatency
              statistics: [Average, Maximum]
            - name: WriteLatency
              statistics: [Average, Maximum]
            - name: ReadThroughput
              statistics: [Average]
            - name: WriteThroughput
              statistics: [Average]
            - name: DiskQueueDepth
              statistics: [Average, Maximum]
            - name: NetworkReceiveThroughput
              statistics: [Average]
            - name: NetworkTransmitThroughput
              statistics: [Average]
            - name: SwapUsage
              statistics: [Average, Maximum]
            - name: BurstBalance
              statistics: [Average, Minimum]
            - name: EBSByteBalance%
              statistics: [Average, Minimum]
            - name: EBSIOBalance%
              statistics: [Average, Minimum]
            - name: ReplicaLag
              statistics: [Average, Maximum]
            - name: CheckpointLag
              statistics: [Average, Maximum]
            - name: CPUCreditUsage
              statistics: [Average]
            - name: CPUCreditBalance
              statistics: [Average, Minimum]
            - name: CPUSurplusCreditBalance
              statistics: [Average]
            - name: CPUSurplusCreditsCharged
              statistics: [Average]
            - name: AuroraReplicaLag
              statistics: [Average, Maximum]
            - name: TransactionLogsDiskUsage
              statistics: [Average]
            - name: FreeLocalStorage
              statistics: [Average, Minimum]
            - name: FreeLocalStoragePercent
              statistics: [Average, Minimum]
            - name: ReadIOPSLocalStorage
              statistics: [Average]
            - name: WriteIOPSLocalStorage
              statistics: [Average]
            - name: ReadLatencyLocalStorage
              statistics: [Average]
            - name: WriteLatencyLocalStorage
              statistics: [Average]
            - name: ReadThroughputLocalStorage
              statistics: [Average]
            - name: WriteThroughputLocalStorage
              statistics: [Average]
            - name: DiskQueueDepthLogVolume
              statistics: [Average]
            - name: FreeStorageSpaceLogVolume
              statistics: [Average, Minimum]
            - name: ReadIOPSLogVolume
              statistics: [Average]
            - name: WriteIOPSLogVolume
              statistics: [Average]
            - name: ReadLatencyLogVolume
              statistics: [Average]
            - name: WriteLatencyLogVolume
              statistics: [Average]
            - name: ReadThroughputLogVolume
              statistics: [Average]
            - name: WriteThroughputLogVolume
              statistics: [Average]
MEOF
) ;;
        essential) RDS_METRICS=$(cat <<'MEOF'
            - name: CPUUtilization
              statistics: [Average, Maximum]
            - name: FreeableMemory
              statistics: [Average, Minimum]
            - name: FreeStorageSpace
              statistics: [Average, Minimum]
            - name: ReadLatency
              statistics: [Average, Maximum]
            - name: WriteLatency
              statistics: [Average, Maximum]
            - name: DiskQueueDepth
              statistics: [Average, Maximum]
            - name: ReplicaLag
              statistics: [Average, Maximum]
MEOF
) ;;
    esac
    case "$cw_mode" in
        full)      EC_METRICS=$(cat <<'MEOF'
            - name: CPUUtilization
              statistics: [Average, Maximum]
            - name: EngineCPUUtilization
              statistics: [Average, Maximum]
            - name: FreeableMemory
              statistics: [Average, Minimum]
            - name: SwapUsage
              statistics: [Average, Maximum]
            - name: NetworkBytesIn
              statistics: [Sum, Average]
            - name: NetworkBytesOut
              statistics: [Sum, Average]
            - name: NetworkPacketsIn
              statistics: [Sum]
            - name: NetworkPacketsOut
              statistics: [Sum]
            - name: NetworkBandwidthInAllowanceExceeded
              statistics: [Sum]
            - name: NetworkBandwidthOutAllowanceExceeded
              statistics: [Sum]
            - name: NetworkConntrackAllowanceExceeded
              statistics: [Sum]
            - name: NetworkPacketsPerSecondAllowanceExceeded
              statistics: [Sum]
            - name: MajorPageFaults
              statistics: [Sum]
            - name: BytesUsedForCache
              statistics: [Average, Maximum]
            - name: DatabaseMemoryUsagePercentage
              statistics: [Average, Maximum]
            - name: DatabaseMemoryUsageCountedForEvictPercentage
              statistics: [Average, Maximum]
            - name: DatabaseCapacityUsagePercentage
              statistics: [Average, Maximum]
            - name: MemoryFragmentationRatio
              statistics: [Average, Maximum]
            - name: UsedMemoryDataset
              statistics: [Average]
            - name: CacheHits
              statistics: [Sum]
            - name: CacheMisses
              statistics: [Sum]
            - name: CacheHitRate
              statistics: [Average, Minimum]
            - name: Evictions
              statistics: [Sum]
            - name: Reclaimed
              statistics: [Sum]
            - name: CurrConnections
              statistics: [Average, Maximum]
            - name: NewConnections
              statistics: [Sum]
            - name: BlockedConnections
              statistics: [Average, Maximum]
            - name: RejectedConnections
              statistics: [Sum]
            - name: CurrItems
              statistics: [Average, Maximum]
            - name: CurrVolatileItems
              statistics: [Average]
            - name: KeysTracked
              statistics: [Average]
            - name: ReplicationLag
              statistics: [Average, Maximum]
            - name: ReplicationBytes
              statistics: [Average]
            - name: GlobalDatastoreReplicationLag
              statistics: [Average, Maximum]
            - name: MasterLinkHealthStatus
              statistics: [Minimum]
            - name: IsMaster
              statistics: [Average]
            - name: ProcessedCommands
              statistics: [Sum]
            - name: ErrorCount
              statistics: [Sum]
            - name: SuccessfulReadRequestLatency
              statistics: [Average, p99]
            - name: SuccessfulWriteRequestLatency
              statistics: [Average, p99]
            - name: SaveInProgress
              statistics: [Maximum]
            - name: TrafficManagementActive
              statistics: [Maximum]
            - name: AuthenticationFailures
              statistics: [Sum]
            - name: KeyAuthorizationFailures
              statistics: [Sum]
            - name: CommandAuthorizationFailures
              statistics: [Sum]
            - name: ChannelAuthorizationFailures
              statistics: [Sum]
            - name: GetTypeCmdsLatency
              statistics: [Average]
            - name: SetTypeCmdsLatency
              statistics: [Average]
            - name: StringBasedCmdsLatency
              statistics: [Average]
            - name: HashBasedCmdsLatency
              statistics: [Average]
            - name: SortedSetBasedCmdsLatency
              statistics: [Average]
            - name: SetBasedCmdsLatency
              statistics: [Average]
            - name: ListBasedCmdsLatency
              statistics: [Average]
MEOF
) ;;
        exclusive) EC_METRICS=$(cat <<'MEOF'
            - name: CPUUtilization
              statistics: [Average, Maximum]
            - name: EngineCPUUtilization
              statistics: [Average, Maximum]
            - name: FreeableMemory
              statistics: [Average, Minimum]
            - name: SwapUsage
              statistics: [Average, Maximum]
            - name: NetworkBytesIn
              statistics: [Sum, Average]
            - name: NetworkBytesOut
              statistics: [Sum, Average]
            - name: NetworkPacketsIn
              statistics: [Sum]
            - name: NetworkPacketsOut
              statistics: [Sum]
            - name: NetworkBandwidthInAllowanceExceeded
              statistics: [Sum]
            - name: NetworkBandwidthOutAllowanceExceeded
              statistics: [Sum]
            - name: NetworkConntrackAllowanceExceeded
              statistics: [Sum]
            - name: NetworkPacketsPerSecondAllowanceExceeded
              statistics: [Sum]
            - name: MajorPageFaults
              statistics: [Sum]
            - name: ReplicationLag
              statistics: [Average, Maximum]
            - name: GlobalDatastoreReplicationLag
              statistics: [Average, Maximum]
            - name: SuccessfulReadRequestLatency
              statistics: [Average, p99]
            - name: SuccessfulWriteRequestLatency
              statistics: [Average, p99]
MEOF
) ;;
        essential) EC_METRICS=$(cat <<'MEOF'
            - name: CPUUtilization
              statistics: [Average, Maximum]
            - name: EngineCPUUtilization
              statistics: [Average, Maximum]
            - name: FreeableMemory
              statistics: [Average, Minimum]
            - name: SwapUsage
              statistics: [Average, Maximum]
            - name: ReplicationLag
              statistics: [Average, Maximum]
            - name: SuccessfulReadRequestLatency
              statistics: [Average, p99]
            - name: SuccessfulWriteRequestLatency
              statistics: [Average, p99]
MEOF
) ;;
    esac
    # discovery job 조립 (선언 엔진 × namespace 토글)
    local JOBS_YAML=""
    if [[ $rds_total -gt 0 ]]; then
        JOBS_YAML="${JOBS_YAML}
        - type: AWS/RDS
          regions:
            - ${AWS_REGION}
          period: 60
          length: 300
          metrics:
${RDS_METRICS}
          dimensionNameRequirements:
            - DBInstanceIdentifier"
    fi
    if [[ $ec_c -gt 0 ]]; then
        JOBS_YAML="${JOBS_YAML}
        - type: AWS/ElastiCache
          regions:
            - ${AWS_REGION}
          period: 60
          length: 300
          metrics:
${EC_METRICS}
          dimensionNameRequirements:
            - CacheClusterId"
    fi
    cat > "${SCRIPT_DIR}/.generated/cloudwatch-exporter-config.yaml" <<EOF
apiVersion: v1
kind: ConfigMap
metadata:
  name: cloudwatch-exporter-config
  namespace: ${NAMESPACE}
data:
  config.yml: |
    discovery:
      jobs:${JOBS_YAML}
EOF

    # Offline schema/dimension completion MUST succeed before any apply.
    local ddb_enabled=false
    [[ $ddb_c -gt 0 ]] && ddb_enabled=true
    python3 "${SCRIPT_DIR}/scripts/complete-cloudwatch-config.py" \
        --configmap "${SCRIPT_DIR}/.generated/cloudwatch-exporter-config.yaml" \
        --region "$AWS_REGION" --mode "$cw_mode" --interval "$cw_interval" \
        --dynamodb "$ddb_enabled" --elasticache-tiering "${DBOPS_EC_TIERING_ENABLED:-false}" || { log_error "CloudWatch config validation failed"; return 1; }
    kubectl apply -f "${SCRIPT_DIR}/.generated/cloudwatch-exporter-config.yaml"

    cat <<EOF | kubectl apply -n "$NAMESPACE" -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: cloudwatch-exporter
  labels:
    app: cloudwatch-exporter
    app.kubernetes.io/part-of: db-monitoring
spec:
  replicas: 1
  selector:
    matchLabels:
      app: cloudwatch-exporter
  template:
    metadata:
      labels:
        app: cloudwatch-exporter
      # EXPORTER-HA: prometheus.io/* 어노테이션 제거.
      # cloudwatch-exporter 는 scrape config 의 static job(cloudwatch-exporter:5000)으로
      # 수집한다. 어노테이션을 남기면 차트 기본 job(kubernetes-pods)이 같은 Pod 를
      # 중복 수집해 동일 시계열이 두 번 들어온다.
    spec:
      serviceAccountName: prometheus-server
      containers:
        - name: yace
          image: ghcr.io/nerdswords/yet-another-cloudwatch-exporter:v0.55.0
          ports:
            - containerPort: 5000
              name: metrics
          args:
            - "--config.file=/config/config.yml"
            - "--listen-address=:5000"
            - "--scraping-interval=${cw_interval}"
            - "--cloudwatch-concurrency=2"
          volumeMounts:
            - name: config
              mountPath: /config
          resources:
            requests:
              cpu: 100m
              memory: 128Mi
            limits:
              cpu: 500m
              memory: 512Mi
      volumes:
        - name: config
          configMap:
            name: cloudwatch-exporter-config
---
apiVersion: v1
kind: Service
metadata:
  name: cloudwatch-exporter
  labels:
    app: cloudwatch-exporter
spec:
  ports:
    - port: 5000
      targetPort: 5000
      name: metrics
  selector:
    app: cloudwatch-exporter
EOF

    log_info "  CloudWatch exporter deployed (mode=${cw_mode} RDS:${rds_total} EC:${ec_c} DDB:${ddb_c})"
}

# =============================================================================
# Network Configuration / 네트워크 설정
# =============================================================================
configure_network() {
    log_step "Configuring network access / 네트워크 접근 설정 중..."
    python3 "${SCRIPT_DIR}/scripts/configure-network.py" \
        --config "$CONFIG_FILE" --state-dir "${SCRIPT_DIR}/.generated"
}

# =============================================================================
# Prometheus Scrape Config Update / Prometheus 스크래핑 설정 업데이트
# =============================================================================
# EXPORTER-HA-1: 기본 Exporter(엔진 job) 의 scrape 배선 — static(config.yaml) 경로와
#   자동 탐색(auto-discovery) 경로를 '같은 하나의 계약' 으로 수집한다.
#   ⚠️ 이전 구현은 static 대상을 Service ClusterIP(VIP) static_configs 로 수집했다.
#      replicas=2(HA) 에서 VIP 는 매 스크레이프를 임의의 Pod 로 분산하므로 하나의 시계열이
#      두 Pod 를 번갈아 담는다 → counter 역행(rate 0/스파이크), gauge 플랩, Pod 1개 장애를
#      구분할 수 없음. 즉 VIP scrape 위에서는 2-Exporter HA 자체가 성립하지 않는다.
#      그래서 두 경로 모두 role: endpoints 로 'Pod 별 고유 endpoint' 를 수집한다.
#   라벨 계약(두 환경 공통):
#     instance = db_instance = DB 이름(Pod 교체/재시작과 무관하게 안정)
#     db_engine / pod / namespace / account_id / region / job 모두 명시 부여
#     → 두 replica 의 시계열은 pod 라벨만 다르다. 레코딩 룰이 max without(pod) 로 중복을
#       제거하므로, 한쪽 Pod 가 죽으면 남은 Pod 값이 그대로 차트/AI 입력이 된다.
#   ⚠️ pod 라벨을 부여하지 않으면 두 replica 가 '완전히 동일한' 라벨셋이 되어
#      중복 샘플(duplicate sample for timestamp)로 떨어진다 — HA 가 아니라 데이터 손상이다.
#   readiness: role: endpoints 는 Ready 인 Pod 만 대상에 넣으므로(차트 기본 동작),
#      기동 중/종료 중 Pod 는 target 에서 사라지고 남은 Pod 시계열만 신선하게 유지된다.
#      (Exporter 의 readinessProbe 는 /metrics 200 응답 기준이므로 DB 장애 시에는 Ready 를
#       유지한 채 *_up 0 을 보고한다 — '수집 중단' 과 'DB 장애' 가 섞이지 않는다.)
#   인자: $1=exporter-type 라벨, $2=db_engine 라벨 값, $3=Service 포트 이름
#   keep 정규식 첫 소스 라벨을 __meta_kubernetes_namespace 로 둔 이유: 이 라벨은 모든 K8s SD
#     대상에 항상 채워지므로 라벨 없는 다른 Service endpoint 가 새어 들어오지 않는다.
_exporter_scrape_block() {
    cat <<RELEOF
      kubernetes_sd_configs:
        - role: endpoints
          namespaces:
            names: ['${NAMESPACE}']
      relabel_configs:
        - source_labels: [__meta_kubernetes_namespace, __meta_kubernetes_service_label_managed_by, __meta_kubernetes_service_label_exporter_type, __meta_kubernetes_endpoint_port_name, __meta_kubernetes_service_label_db_instance]
          action: keep
          regex: '[^;]+;(auto-discovery|deploy-sh);${1};${3};[^;]+'
        # EXPORTER-HA-1: db-instance 라벨이 없는 Service 는 위 keep 에서 이미 탈락한다.
        #   (라벨이 없으면 instance 가 __address__(PodIP:port) 로 남아 Pod 교체마다 시계열이
        #    끊기고 DB 단위 식별이 깨지므로, 조용히 수집하지 않고 '수집 안 함'으로 드러낸다.)
        # EXPORTER-HA-1: Ready 가 아닌 endpoint 는 수집하지 않는다. endpoints role 은
        #   notReadyAddresses 도 __meta_kubernetes_endpoint_ready="false" 로 노출하므로
        #   명시 필터가 필요하다(기동/종료 중 Pod 의 up=0 가 섞이면 '한쪽 생존' 판정이 흐려진다).
        - source_labels: [__meta_kubernetes_endpoint_ready]
          action: keep
          regex: 'true'
        - source_labels: [__meta_kubernetes_service_label_db_instance]
          regex: (.+)
          target_label: db_instance
        - source_labels: [__meta_kubernetes_service_label_db_instance]
          regex: (.+)
          target_label: instance
        - target_label: db_engine
          replacement: '${2}'
        - source_labels: [__meta_kubernetes_pod_name]
          target_label: pod
        - source_labels: [__meta_kubernetes_namespace]
          target_label: namespace
        - source_labels: [__meta_kubernetes_service_label_account_id]
          regex: (.+)
          target_label: account_id
        - source_labels: [__meta_kubernetes_service_label_region]
          regex: (.+)
          target_label: region
        # [Redis CME §3.6] cache-cluster(RG)/cache-shard(NodeGroupId) Service 라벨을 Prometheus 라벨로 승격.
        #   비-redis Service 는 이 라벨이 없어 regex (.+) 미매칭 → target 미설정(no-op). redis 노드만 채워짐.
        #   (db_instance 는 위에서 이미 노드키=CacheClusterId 로 승격됨 → cache_node 별도 불필요)
        - source_labels: [__meta_kubernetes_service_label_cache_cluster]
          regex: (.+)
          target_label: cache_cluster
        - source_labels: [__meta_kubernetes_service_label_cache_shard]
          regex: (.+)
          target_label: cache_shard
RELEOF
}

# EXPORTER-HA-1: 커스텀(sql_exporter 사이드카, 9399) 전용 scrape 배선.
#   기본 Exporter job 과 '별도 job' 으로 유지한다(수집 주기·타임아웃·실패 격리가 다르다).
#   managed-by 로 static/자동 탐색 경로를 분리해 같은 endpoint 가 두 job 에 겹치지 않게 한다.
#   인자: $1=exporter-type 라벨, $2=db_engine 라벨 값, $3=managed-by 라벨 값
_sidecar_scrape_block() {
    cat <<RELEOF
      kubernetes_sd_configs:
        - role: endpoints
          namespaces:
            names: ['${NAMESPACE}']
      relabel_configs:
        - source_labels: [__meta_kubernetes_service_label_component]
          regex: sql-exporter-sidecar
          action: keep
        - source_labels: [__meta_kubernetes_service_label_exporter_type]
          regex: ${1}
          action: keep
        - source_labels: [__meta_kubernetes_service_label_managed_by]
          regex: ${3}
          action: keep
        - source_labels: [__meta_kubernetes_endpoint_port_name]
          regex: sqlexp
          action: keep
        # EXPORTER-HA-1: Ready endpoint 만 + db-instance 라벨 필수(= 안정 instance 식별자)
        - source_labels: [__meta_kubernetes_endpoint_ready]
          regex: 'true'
          action: keep
        - source_labels: [__meta_kubernetes_service_label_db_instance]
          regex: (.+)
          action: keep
        - source_labels: [__meta_kubernetes_service_label_db_instance]
          target_label: db_instance
        - source_labels: [__meta_kubernetes_service_label_db_instance]
          target_label: instance
        - target_label: db_engine
          replacement: '${2}'
        - source_labels: [__meta_kubernetes_pod_name]
          target_label: pod
        - source_labels: [__meta_kubernetes_namespace]
          target_label: namespace
        - source_labels: [__meta_kubernetes_service_label_account_id]
          regex: (.+)
          target_label: account_id
        - source_labels: [__meta_kubernetes_service_label_region]
          regex: (.+)
          target_label: region
RELEOF
}

generate_prometheus_scrape_config() {
    # Generate additional scrape configs for all deployed exporters
    local scrape_configs=""

    # MySQL targets
    # EXPORTER-HA-1: static(config.yaml) 대상도 Service VIP 가 아니라 endpoints(Pod 별)로 수집한다.
    #   static Service 는 managed-by=deploy-sh / exporter-type=mysql / db-instance 라벨을 갖고,
    #   자동 탐색 Service 는 managed-by=auto-discovery 를 가져 같은 job 이 둘 다 선택한다.
    scrape_configs+="
    - job_name: 'mysql'
$(_exporter_scrape_block mysql aurora_mysql metrics)"

    # AUDIT C01 / EXPORTER-HA-1: MySQL sql_exporter 사이드카(9399) — 커스텀 심층 메트릭(static 경로)
    scrape_configs+="
    - job_name: 'mysql-sqlexporter'
      scrape_interval: 30s
      scrape_timeout: 25s
$(_sidecar_scrape_block mysql aurora_mysql deploy-sh)"

    # MYSQL-WIRE-1: 자동 탐색(auto-discovery)으로 배포된 MySQL 사이드카 전용 job.
    #   managed-by 라벨로 static 경로(mysql-sqlexporter)와 분리되어 중복 수집되지 않는다.
    scrape_configs+="
    - job_name: 'mysql-sqlexporter-autodiscovery'
      scrape_interval: 30s
      scrape_timeout: 25s
$(_sidecar_scrape_block mysql aurora_mysql auto-discovery)"

    # PostgreSQL targets (EXPORTER-HA-1: endpoints per-Pod)
    scrape_configs+="
    - job_name: 'postgresql'
$(_exporter_scrape_block postgresql aurora_postgresql metrics)"

    # SQL Server targets
    #   - awaragi exporter(4000): mssql_* 기본 메트릭
    #   - sql_exporter 사이드카(9399): sqlserver_rt_*/std_*/deep_* 커스텀 메트릭 (CUSTOM-1 하이브리드)
    #     ⚠️ 사이드카 Service(mssql-sqlexporter-${name}) 는 pod 어노테이션(4000)과 포트가 달라
    #        pod 디스커버리로 수집되지 않으므로 전용 static target 으로 명시 수집해야 한다.
    scrape_configs+="
    - job_name: 'mssql'
$(_exporter_scrape_block sqlserver rds_sqlserver metrics)"

    # sql_exporter 사이드카(9399) 전용 job — 커스텀 SQL Server 메트릭(static 경로)
    scrape_configs+="
    - job_name: 'mssql-sqlexporter'
      scrape_interval: 30s
      scrape_timeout: 25s
$(_sidecar_scrape_block sqlserver rds_sqlserver deploy-sh)"

    # AUTODISC-SCRAPE-1: 자동 탐색으로 배포된 SQL Server 사이드카(9399) 전용 job.
    scrape_configs+="
    - job_name: 'mssql-sqlexporter-autodiscovery'
      scrape_interval: 30s
      scrape_timeout: 25s
$(_sidecar_scrape_block sqlserver rds_sqlserver auto-discovery)"

    # Redis targets (EXPORTER-HA-1: endpoints per-Pod)
    local redis_scrape_rules
    if ! redis_scrape_rules="$(python3 "${SCRIPT_DIR}/scripts/dbops_redis_scrape.py" endpoints --indent 8)"; then
        log_error "Redis scrape relabel 렌더 실패"; return 1
    fi
    scrape_configs+="
    - job_name: 'redis'
$(_exporter_scrape_block redis elasticache_redis metrics)
${redis_scrape_rules}"

    # AUDIT C08: Oracle 공식 exporter (9161)
    local ora_count
    ora_count=$(yq '.databases.rds_oracle | length' "$CONFIG_FILE" 2>/dev/null || echo 0)
    [[ -z "$ora_count" || "$ora_count" == "null" ]] && ora_count=0
    if [[ $ora_count -gt 0 ]]; then
        # EXPORTER-HA-1: Oracle 도 Service VIP 대신 endpoints(Pod 별) 수집
        scrape_configs+="
    - job_name: 'oracle'
      scrape_interval: 30s
      scrape_timeout: 25s
$(_exporter_scrape_block oracle rds_oracle metrics)"
    fi

    # DynamoDB targets
    local dynamo_count
    dynamo_count=$(yq '.databases.dynamodb | length' "$CONFIG_FILE")
    if [[ $dynamo_count -gt 0 ]]; then
        # EXPORTER-HA-1 제외 근거: cloudwatch-exporter 는 CloudWatch API 를 호출하는 단일 replica
        #   수집기다(replicas: 1). 2개로 늘리면 동일 API 호출이 2배가 되어 비용/스로틀 위험만 늘고
        #   DB 접속 Exporter 와 달리 '같은 DB 를 두 경로로 본다' 는 이점이 없다. VIP 뒤 Pod 가
        #   1개이므로 분산 스크레이프 문제도 발생하지 않는다.
        scrape_configs+="
    - job_name: 'dynamodb'
      static_configs:
        - targets: ['cloudwatch-exporter:5000']
          labels:
            db_engine: 'dynamodb'"
    elif cloudwatch_exporter_expected; then
        # CW-NO-DDB: DynamoDB 를 고르지 않아도 CloudWatch 수집(YACE)이 켜져 있으면 그 지표를 긁어야 한다.
        #   예전에는 이 수집 작업이 DynamoDB 대상이 있을 때만 만들어져, CloudWatch 모드를 켜도
        #   aws_rds_* / aws_elasticache_* 계열이 하나도 들어오지 않았다.
        scrape_configs+="
    - job_name: 'cloudwatch'
      static_configs:
        - targets: ['cloudwatch-exporter:5000']"
    fi
    if [[ $dynamo_count -gt 0 ]] || cloudwatch_exporter_expected; then
        local cloudwatch_scope_rules scope_log scope_line scope_status=0
        local -a scope_cmd=(python3 "${SCRIPT_DIR}/scripts/cloudwatch-scope.py")
        if [[ "${DBOPS_REDEPLOY_STATE:-unbound}" == "active" ]]; then
            _redeploy_release_paths_safe || return 1
            scope_cmd=(_redeploy_python "${_redeploy_release}/installer/scripts/cloudwatch-scope.py")
        fi
        scope_log=$(mktemp) || return 1
        CLOUDWATCH_SCOPE_WARNINGS=()
        cloudwatch_scope_rules="$("${scope_cmd[@]}" --config "$CONFIG_FILE" --indent 6 2>"$scope_log")" || scope_status=$?
        while IFS= read -r scope_line; do
            if [[ "$scope_line" == *'WARNING:'* ]]; then
                log_warn "$scope_line"
                CLOUDWATCH_SCOPE_WARNINGS+=("$scope_line")
            else
                log_info "$scope_line"
            fi
        done < "$scope_log"
        rm -- "$scope_log"
        if ((scope_status != 0)); then
            log_error "CloudWatch scope 렌더 실패, 기존 scrape 파일을 보존합니다"; return 1
        fi
        scrape_configs+="
${cloudwatch_scope_rules}"
    fi

    # Apply as ConfigMap and reload Prometheus
    # AUDIT M01: --set-file 에는 raw job list 를 전달 (extraScrapeConfigs: | 로 이중 래핑하지 않음)
    printf '%s\n' "${scrape_configs}" | sed -e '/^[[:space:]]*$/d' -e 's/^    //' \
        > "${SCRIPT_DIR}/.generated/extra-scrape-configs.yaml"

}

update_prometheus_scrape_config() {
    log_step "Updating Prometheus scrape configuration / Prometheus 스크래핑 설정 업데이트 중..."
    if [[ "${DBOPS_REDEPLOY_STATE:-unbound}" != "active" ]]; then
        if [[ "${DBOPS_SCRAPE_PREPARED:-false}" != "true" ]]; then
            generate_prometheus_scrape_config || return 1
        fi
        DBOPS_SCRAPE_PREPARED=false
    else
        _redeploy_release_paths_safe || return 1
        _redeploy_python "${DBOPS_REDEPLOY_HELPER}" verify \
            --installer-data "$DBOPS_INSTALLER_DATA" --config "$CONFIG_FILE" \
            --generated "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}" \
            --scrape-file "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}/extra-scrape-configs.yaml" || return 1
    fi
    # Upgrade Prometheus helm release with additional scrape configs
    helm upgrade prometheus prometheus-community/prometheus \
        --namespace "$NAMESPACE" \
        --version "${PROMETHEUS_CHART_VERSION:-25.27.0}" \
        --values "${SCRIPT_DIR}/.generated/prometheus-values.yaml" \
        --set-file extraScrapeConfigs="${SCRIPT_DIR}/.generated/extra-scrape-configs.yaml" \
        --reuse-values \
        --wait --timeout 5m

    python3 "${SCRIPT_DIR}/scripts/verify-prometheus-config.py" --namespace "$NAMESPACE" || return 1
    log_info "Prometheus scrape config updated / Prometheus 스크래핑 설정 업데이트 완료"
}

# =============================================================================
# Alerting Setup (SNS) / 알림 설정

# =============================================================================
# BACKEND-EKS-1: 규칙·Alertmanager 를 백엔드에 맞게 싣기
#   managed: AMP rule groups namespace / AMP Alertmanager definition (기존과 같음)
#   eks    : .generated/eks-rules/<name>.yaml 에 모아 두었다가 apply_eks_rules_and_alerting 이 Prometheus 차트에 싣는다
# =============================================================================
amp_put_rule_ns() {  # amp_put_rule_ns <namespace 이름> <규칙 파일>
    local name="$1" file="$2"
    if [[ "$BACKEND" == "eks" ]]; then
        mkdir -p "${SCRIPT_DIR}/.generated/eks-rules"
        cp "$file" "${SCRIPT_DIR}/.generated/eks-rules/${name}.yaml"
        return 0
    fi
    aws amp create-rule-groups-namespace \
        --workspace-id "$AMP_WORKSPACE_ID" \
        --name "$name" \
        --data "fileb://${file}" \
        --region "$AWS_REGION" 2>/dev/null || \
    aws amp put-rule-groups-namespace \
        --workspace-id "$AMP_WORKSPACE_ID" \
        --name "$name" \
        --data "fileb://${file}" \
        --region "$AWS_REGION"
}

amp_put_alertmanager() {  # amp_put_alertmanager <alertmanager_config 파일>
    local file="$1"
    if [[ "$BACKEND" == "eks" ]]; then
        cp "$file" "${SCRIPT_DIR}/.generated/eks-alertmanager.yaml"
        return 0
    fi
    aws amp create-alert-manager-definition \
        --workspace-id "$AMP_WORKSPACE_ID" \
        --data "fileb://${file}" \
        --region "$AWS_REGION" 2>/dev/null || \
    aws amp put-alert-manager-definition \
        --workspace-id "$AMP_WORKSPACE_ID" \
        --data "fileb://${file}" \
        --region "$AWS_REGION"
}

# EKS 백엔드: 모은 규칙(recording + 알림)과 Alertmanager 설정(SNS)을 Prometheus 차트 값으로 싣는다
apply_eks_rules_and_alerting() {
    log_step "Loading rules and Alertmanager config into Prometheus on EKS / EKS Prometheus 에 규칙·알림 설정 적용 중..."
    local overlay="${SCRIPT_DIR}/.generated/eks-rules-values.yaml"
    python3 "${SCRIPT_DIR}/scripts/build-eks-rules-values.py" "$overlay" "${SCRIPT_DIR}/.generated/eks-rules" \
        "${SCRIPT_DIR}/.generated/eks-alertmanager.yaml" || { log_error "EKS 규칙 값 생성 실패"; exit 1; }
    helm upgrade prometheus prometheus-community/prometheus \
        --namespace "$NAMESPACE" \
        --version "${PROMETHEUS_CHART_VERSION:-25.27.0}" \
        --reuse-values \
        --values "$overlay" \
        --wait --timeout 10m
    log_info "Rules and Alertmanager applied / 규칙·Alertmanager 적용 완료"
}

# EKS 백엔드: Grafana (namespace ${NAMESPACE}, ClusterIP — 외부 노출 없음, 포트 포워딩으로 접속)
#   데이터 소스: 같은 클러스터의 Prometheus (uid ${GRAFANA_DS_UID:-aiops-amp} — 대시보드 JSON 과 같은 uid)
#   대시보드: grafana/dashboards + dashboards 의 JSON 을 ConfigMap(label grafana_dashboard=1)으로 → sidecar 가 읽음
#   관리자 암호: Secret grafana-admin (처음 한 번 무작위 생성, 다시 배포해도 유지)
# 대시보드 문구(패널 제목·설명)의 언어. 콘솔은 배포를 시작한 화면의 언어를 .generated/dashboard-language 에 적어 둔다.
# 직접 실행할 때는 DASHBOARD_LANGUAGE=en 으로 준다. en 이면 <대시보드 폴더>/i18n/en.json (한국어 → 영어) 으로 바꾸고,
# 그 밖에는 JSON 을 그대로 쓴다 (Grafana 는 대시보드 내용을 사용자 언어에 따라 바꿔 보여 주지 않는다)
dashboard_language() {
    local lang="${DASHBOARD_LANGUAGE:-}"
    [[ -n "$lang" ]] || lang="$(cat "${SCRIPT_DIR}/.generated/dashboard-language" 2>/dev/null || true)"
    if [[ "$lang" == "en" ]]; then echo en; else echo ko; fi
}
localize_dashboard() {   # stdin: 대시보드 JSON, $1: 그 JSON 이 있는 폴더
    local map="$1/i18n/en.json"
    if [[ "$(dashboard_language)" == "en" && -f "$map" ]]; then
        jq --slurpfile en "$map" 'walk(if type == "string" and $en[0][.] != null then $en[0][.] else . end)'
    else
        cat
    fi
}

deploy_grafana_eks() {
    log_step "Deploying Grafana on EKS / EKS 에 Grafana 배포 중..."
    helm repo add grafana https://grafana.github.io/helm-charts >/dev/null 2>&1 || true
    helm repo update grafana >/dev/null
    if ! kubectl -n "$NAMESPACE" get secret grafana-admin >/dev/null 2>&1; then
        local pw
        pw=$(python3 -c 'import secrets;print(secrets.token_urlsafe(18))')
        kubectl -n "$NAMESPACE" create secret generic grafana-admin \
            --from-literal=admin-user=admin --from-literal=admin-password="$pw" >/dev/null
        log_detail "Grafana admin password generated (Secret grafana-admin)"
    fi
    local ds_uid="${GRAFANA_DS_UID:-aiops-amp}" n=0 dash_dir dash_file cm tmp
    tmp="$(mktemp)"
    for dash_dir in "${SCRIPT_DIR}/grafana/dashboards" "${SCRIPT_DIR}/dashboards"; do
        [[ -d "$dash_dir" ]] || continue
        for dash_file in "$dash_dir"/*.json; do
            [[ -f "$dash_file" ]] || continue
            cm="grafana-dash-$(basename "$dash_file" .json | tr '[:upper:]_' '[:lower:]-' | cut -c1-40)"
            sed "s/\${DS_PROMETHEUS}/${ds_uid}/g" "$dash_file" | localize_dashboard "$dash_dir" \
                | jq 'if has("dashboard") then .dashboard else . end | .id = null' > "$tmp"
            kubectl -n "$NAMESPACE" create configmap "$cm" --from-file="${cm}.json=${tmp}" --dry-run=client -o yaml \
                | kubectl label --local -f - grafana_dashboard=1 -o yaml | kubectl apply -f - >/dev/null
            n=$((n + 1))
        done
    done
    rm -f "$tmp"
    cat > "${SCRIPT_DIR}/.generated/grafana-values.yaml" <<GRAFANAEOF
admin:
  existingSecret: grafana-admin
  userKey: admin-user
  passwordKey: admin-password
service:
  type: ClusterIP
persistence:
  enabled: true
  size: ${EKS_GRAFANA_STORAGE}
  storageClassName: gp3
resources:
  requests: {cpu: 100m, memory: 256Mi}
  limits: {memory: 512Mi}
datasources:
  datasources.yaml:
    apiVersion: 1
    datasources:
      - name: Prometheus
        type: prometheus
        uid: ${ds_uid}
        url: http://prometheus-server.${NAMESPACE}.svc.cluster.local
        access: proxy
        isDefault: true
sidecar:
  dashboards:
    enabled: true
    label: grafana_dashboard
    labelValue: "1"
    searchNamespace: ${NAMESPACE}
grafana.ini:
  analytics: {reporting_enabled: false, check_for_updates: false}
  users: {allow_sign_up: false}
GRAFANAEOF
    helm upgrade --install grafana grafana/grafana \
        --namespace "$NAMESPACE" \
        --version "${GRAFANA_CHART_VERSION:-10.5.15}" \
        --values "${SCRIPT_DIR}/.generated/grafana-values.yaml" \
        --wait --timeout 10m
    echo "grafana" > "${SCRIPT_DIR}/.generated/grafana-eks"
    log_info "Grafana deployed with ${n} dashboards / Grafana 배포 완료 (대시보드 ${n}개)"
    log_info "  접속: kubectl -n ${NAMESPACE} port-forward svc/grafana 3000:80  →  http://127.0.0.1:3000 (admin)"
    log_info "  암호: kubectl -n ${NAMESPACE} get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d"
}

# =============================================================================
# Recording Rules (AUDIT I06) — 통지(alerting.enabled)와 무관하게 항상 배포
#   Grafana / AI 가 사용하는 파생 지표(db:/rds:/aiops: 등)를 만든다.
# =============================================================================
setup_recording_rules() {
    log_step "Deploying recording rules / Recording rule 배포 중..."
    # ── Recording Rules 자동 등록 (RULE-DEPLOY-1) ──────────────────────
    # recording-rules.yaml + recording-rules-correlation.yaml 의 groups 를
    # 병합하여 별도 rule namespace(db-monitoring-recording)로 등록.
    # AMP 는 recording/alerting 을 여러 namespace 로 분리 관리 가능.
    # [G03-refix] DynamoDB 소비율 식의 __CW_PERIOD_SECONDS__ 를 실제 CloudWatch period(초)로 치환.
    local _cw_period
    _cw_period=$(yq '.monitoring.cloudwatch.scrape_interval_seconds // 300' "$CONFIG_FILE" 2>/dev/null)
    { [ -z "$_cw_period" ] || [ "$_cw_period" = "null" ]; } && _cw_period=300
    # [COL-02] recording rule 분모는 scrape interval 원값이 아니라 YACE 가 실제 쓰는 period 여야 한다.
    #   Consumed* 는 1분 지표라 complete-cloudwatch-config.py 가 period 를 60 그리드로 올림한다
    #   (max(60, ceil(interval/60)*60)). 분모를 interval 원값(예: 61)으로 두면 분자(120초 집계)와
    #   어긋나 소비율이 ~96.7% 과대 계산된다. 동일한 올림을 분모에도 적용해 일치시킨다.
    if ! [[ "$_cw_period" =~ ^[0-9]+$ ]] || [ "$_cw_period" -lt 60 ]; then
        _cw_period=300
    else
        _cw_period=$(( ( (_cw_period + 59) / 60 ) * 60 ))
    fi
    RECORDING_SRC1="${SCRIPT_DIR}/prometheus/recording-rules.yaml"
    RECORDING_SRC2="${SCRIPT_DIR}/prometheus/recording-rules-correlation.yaml"
    # EXPORTER-HA-2: HA 레코딩 룰 계층은 canonical + aliases '두 파일 모두' 필수다.
    #   canonical(dbha:*) 만 올리면 기존 대시보드/AI 가 읽는 legacy 이름이 사라지고,
    #   aliases 만 올리면 입력 계층이 없어 전부 no-data 가 된다. 둘 중 하나라도 없으면
    #   경고 후 건너뛰지 않고 배포를 중단한다(조용한 부분 반영 금지).
    #   두 파일은 prometheus/ha/ha-metric-spec.yaml 에서 생성되며 두 레포에서 동일해야 한다.
    RECORDING_HA_CANONICAL="${SCRIPT_DIR}/prometheus/recording-rules-ha-canonical.yaml"
    RECORDING_HA_ALIASES="${SCRIPT_DIR}/prometheus/recording-rules-ha-aliases.yaml"
    RECORDING_GEN="${SCRIPT_DIR}/.generated/amp-recording-rules.yaml"
    _rr_missing=""
    for _rr in "$RECORDING_SRC1" "$RECORDING_HA_CANONICAL" "$RECORDING_HA_ALIASES"; do
        [ -f "$_rr" ] || _rr_missing="${_rr_missing} ${_rr}"
    done
    if [ -n "$_rr_missing" ]; then
        log_error "필수 recording rule 파일 누락 —${_rr_missing}"
        log_error "  canonical(dbha:*) 과 aliases(legacy 이름) 는 두 환경에서 모두 로드돼야 합니다. 배포를 중단합니다."
        exit 1
    fi
    if [ -f "$RECORDING_SRC1" ]; then
        # R7-MET-023: 들여쓰기가 다른 YAML 을 텍스트로 이어붙이면 유효하지 않은 문서가 되므로
        #   Python 으로 구조적으로 파싱하여 groups 배열을 결합·재직렬화한다. 실패 시 배포 실패.
        python3 - "$RECORDING_GEN" "$_cw_period" "$RECORDING_SRC1" \
            "$RECORDING_HA_CANONICAL" "$RECORDING_HA_ALIASES" \
            "opt:$RECORDING_SRC2" <<'PYEOF'
import sys, yaml
out_path, period, *srcs = sys.argv[1:]
# EXPORTER-HA-2: 'opt:' 접두사가 붙은 경로만 선택 사항이다. 필수 파일이 없거나 비어 있으면
#   조용히 건너뛰지 않고 즉시 실패한다(일부만 등록된 룰 집합은 no-data 를 만든다).
groups = []
seen = {}
for p in srcs:
    if not p:
        continue
    optional = p.startswith("opt:")
    path = p[4:] if optional else p
    if not path:
        continue
    try:
        with open(path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        if optional:
            continue
        sys.stderr.write("필수 recording rule 파일 없음: %s\n" % path); sys.exit(1)
    file_groups = doc.get("groups") or []
    if not file_groups and not optional:
        sys.stderr.write("필수 recording rule 파일에 groups 가 없음: %s\n" % path); sys.exit(1)
    for g in file_groups:
        name = g.get("name")
        if name in seen:
            sys.stderr.write("rule group 이름 중복: %s (%s, %s)\n" % (name, seen[name], path)); sys.exit(1)
        seen[name] = path
        groups.append(g)
records = [r.get("record") for g in groups for r in (g.get("rules") or []) if r.get("record")]
dupes = sorted({n for n in records if records.count(n) > 1})
if dupes:
    sys.stderr.write("record 이름 중복(같은 시계열을 두 룰이 쓴다): %s\n" % dupes); sys.exit(1)
if not groups:
    sys.stderr.write("recording rule groups 가 비어 있습니다\n"); sys.exit(1)
# [G03-refix] period placeholder 치환
def _sub_period(obj):
    if isinstance(obj, dict): return {k: _sub_period(v) for k, v in obj.items()}
    if isinstance(obj, list): return [_sub_period(x) for x in obj]
    if isinstance(obj, str): return obj.replace('__CW_PERIOD_SECONDS__', str(int(period)))
    return obj
groups = _sub_period(groups)
with open(out_path, "w", encoding="utf-8") as fh:
    yaml.safe_dump({"groups": groups}, fh, allow_unicode=True, sort_keys=False, default_flow_style=False)
PYEOF
        if [ ! -s "$RECORDING_GEN" ]; then
            log_error "recording rule 병합 실패 — 배포를 중단합니다."
            exit 1
        fi
        echo "  Recording rules 등록 (db-monitoring-recording namespace)..."
        amp_put_rule_ns "db-monitoring-recording" "$RECORDING_GEN"
    fi
}

# =============================================================================
# Auto-Discovery / 자동 발견 (Stage A: 게이팅 + enabled=false 경로)
# -----------------------------------------------------------------------------
# enabled=false(기본): 자동 발견을 설치하지 않는다. 기존에 관리 중인 발견 CronJob 이 있으면
#   suspend 한다(기존 exporter/Secret/IAM 은 건드리지 않음 — 삭제는 별도 운영 절차).
# enabled=true: 선행조건(image digest)은 load_config 에서 이미 검증됨. 실제 설치(IAM/IRSA·RBAC·
#   ConfigMap 3개·CronJob suspended·검증 Job·활성화)는 Stage B 에서 구현한다. 그 전까지는
#   '절반만 동작'하는 기능 플래그를 배포하지 않기 위해 명시적으로 fail-closed 한다.
# 호출 위치: Phase 5(network/scrape/central ConfigMap/recording rules) 이후.
# =============================================================================
_redeploy_discovery_data() {
    DBOPS_REDEPLOY_DISCOVERY_DATA=
    if [[ "${DBOPS_REDEPLOY_STATE:-unbound}" == "active" || "${DBOPS_REDEPLOY_STATE:-unbound}" == "bound" ]]; then
        _redeploy_release_paths_safe || return 1
        local _discovery_data _discovery_file
        _discovery_data=$(_redeploy_python "${DBOPS_REDEPLOY_HELPER}" discovery-data \
            --installer-data "$DBOPS_INSTALLER_DATA" --config "$CONFIG_FILE" \
            --generated "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}") || {
                log_error "중앙 discovery 재배포 입력 검증 실패 — 발견 쓰기 중단"
                return 1
            }
        if [[ "$_discovery_data" != "unchanged" ]]; then
            if [[ ! "$_discovery_data" =~ ^central-discovery-[a-zA-Z0-9_-]+$ ]]; then
                log_error "중앙 discovery 재배포 입력 경로 불일치"
                return 1
            fi
            DBOPS_REDEPLOY_DISCOVERY_DATA="${SCRIPT_DIR}/.generated/${_discovery_data}"
            if [[ ! -d "$DBOPS_REDEPLOY_DISCOVERY_DATA" || -L "$DBOPS_REDEPLOY_DISCOVERY_DATA" ]]; then
                log_error "중앙 discovery 재배포 입력 디렉터리 읽기 실패"
                return 1
            fi
            for _discovery_file in enabled_engines accounts.yaml excluded_identifiers; do
                if [[ ! -f "${DBOPS_REDEPLOY_DISCOVERY_DATA}/${_discovery_file}" || -L "${DBOPS_REDEPLOY_DISCOVERY_DATA}/${_discovery_file}" \
                    || ! -r "${DBOPS_REDEPLOY_DISCOVERY_DATA}/${_discovery_file}" ]]; then
                    log_error "중앙 discovery 재배포 입력 파일 읽기 실패"
                    return 1
                fi
            done
            AUTO_DISCOVERY_ENGINES=$(cat "${DBOPS_REDEPLOY_DISCOVERY_DATA}/enabled_engines") || return 1
            if [[ -z "$AUTO_DISCOVERY_ENGINES" ]]; then
                log_error "중앙 discovery 재배포 엔진 입력이 비어 있습니다"
                return 1
            fi
        fi
    fi
}

deploy_auto_discovery() {
    DBOPS_REDEPLOY_DISCOVERY_DATA=
    if [[ "${AUTO_DISCOVERY_ENABLED:-false}" != "true" ]]; then
        # OFF: '이 플랫폼이 설치한' db-discovery CronJob 만 suspend(삭제 아님). 그 외는 건드리지 않는다.
        # [fail-closed] kubectl get 의 종료코드를 구분한다(mem 48d5176f): 조회 자체가 실패(권한/통신)하면
        #   'CronJob 없음'으로 오판하지 않고 비영 종료한다. 명확한 NotFound 만 noop 로 처리한다.
        local _cj_out _cj_rc
        if _cj_out=$(kubectl get cronjob db-discovery -n "${NAMESPACE}" -o json 2>&1); then
            _cj_rc=0
        else
            _cj_rc=$?
        fi
        if [ "${_cj_rc}" -ne 0 ]; then
            # NotFound 인지, 조회 오류인지 구분 — NotFound 만 noop.
            if printf '%s' "${_cj_out}" | grep -qiE 'NotFound|not found|\(NotFound\)'; then
                log_info "Auto-Discovery disabled — db-discovery CronJob 없음(noop). 설치된 발견 CronJob 이 없습니다."
                return 0
            fi
            log_error "Auto-Discovery disabled 처리 중 db-discovery CronJob 조회 실패(권한/통신 오류 추정) — 중지 완료로 보고하지 않고 비영 종료합니다. 수동 확인 필요: kubectl get cronjob db-discovery -n ${NAMESPACE}"
            return 1
        fi
        # 조회 성공 — 소유권 라벨 확인(이 플랫폼 설치본만 건드린다).
        local _cj_managed _cj_component
        _cj_managed=$(printf '%s' "${_cj_out}" | jq -r '.metadata.labels["managed-by"] // ""' 2>/dev/null)
        _cj_component=$(printf '%s' "${_cj_out}" | jq -r '.metadata.labels.component // ""' 2>/dev/null)
        if [ "${_cj_managed}" != "auto-discovery" ] || [ "${_cj_component}" != "auto-discovery" ]; then
            log_warn "Auto-Discovery disabled — 'db-discovery' CronJob 이 있으나 이 플랫폼 소유 라벨(managed-by=auto-discovery, component=auto-discovery)이 아닙니다(managed-by='${_cj_managed}', component='${_cj_component}'). 소유권 불명확 — 건드리지 않고 보존합니다."
            return 0
        fi
        # 이미 suspend 상태면 noop.
        local _cj_suspended
        _cj_suspended=$(printf '%s' "${_cj_out}" | jq -r '.spec.suspend // false' 2>/dev/null)
        if [ "${_cj_suspended}" = "true" ]; then
            log_info "Auto-Discovery disabled — db-discovery CronJob 이 이미 suspend 상태입니다(noop)."
            return 0
        fi
        log_info "Auto-Discovery disabled — 이 플랫폼 소유 db-discovery CronJob 을 suspend 합니다(삭제 아님; 이미 실행 중인 Job 은 중단되지 않음)."
        if ! kubectl patch cronjob db-discovery -n "${NAMESPACE}" -p '{"spec":{"suspend":true}}' >/dev/null 2>&1; then
            log_error "db-discovery CronJob suspend 실패 — 중지 완료로 보고하지 않고 비영 종료합니다. 수동 확인 필요: kubectl patch cronjob db-discovery -n ${NAMESPACE} -p '{\"spec\":{\"suspend\":true}}'"
            return 1
        fi
        log_info "db-discovery CronJob suspend 완료."
        return 0
    fi

    # =========================================================================
    # enabled=true 경로 — 실제 설치 (Stage B)
    #   순서: IAM/IRSA 역할 → RBAC/ConfigMap apply → CronJob(suspended) apply
    #         → 검증 Job(DB 접속 없이 describe 접근성) → 성공 시 CronJob 활성화(suspend:false).
    #   검증 Job 실패 시 CronJob 은 suspended 로 '보존'하고 비영 종료(절반 활성화 방지).
    # =========================================================================
    _redeploy_discovery_data || return 1
    log_step "Auto-Discovery 설치 시작 (Stage B) / enabled=true"
    _auto_discovery_iam || return 1
    _auto_discovery_apply_manifests || return 1
    _auto_discovery_check_central_configmaps || return 1
    _auto_discovery_validate_and_activate || return 1
    log_info "✅ Auto-Discovery 설치·활성화 완료. 다음 스케줄(${AUTO_DISCOVERY_SCHEDULE})부터 신규 DB 를 수집합니다."
    return 0
}

# =============================================================================
# Auto-Discovery 설치 helper (Stage B)
# =============================================================================

# IAM/IRSA 역할 — db-discovery-sa 용. setup_iam_roles 의 Prometheus IRSA 패턴 재사용.
#   역할명은 클러스터 식별을 포함해 타 클러스터가 덮어쓰지 않도록 한다.
_auto_discovery_iam() {
    log_detail "Auto-Discovery IAM/IRSA 역할 구성"
    local oidc_provider
    oidc_provider=$(aws eks describe-cluster --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION" \
        --query 'cluster.identity.oidc.issuer' --output text 2>/dev/null | sed 's|https://||')
    if [ -z "${oidc_provider}" ] || [ "${oidc_provider}" = "None" ]; then
        log_error "  OIDC provider 조회 실패(${EKS_CLUSTER_NAME}) — IRSA 구성 불가."
        return 1
    fi
    local role_name="${PROJECT_NAME}-${EKS_CLUSTER_NAME}-db-discovery-role"
    mkdir -p "${SCRIPT_DIR}/.generated"
    cat > "${SCRIPT_DIR}/.generated/db-discovery-trust-policy.json" <<EOF
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": { "Federated": "arn:aws:iam::${AWS_ACCOUNT_ID}:oidc-provider/${oidc_provider}" },
            "Action": "sts:AssumeRoleWithWebIdentity",
            "Condition": {
                "StringEquals": {
                    "${oidc_provider}:sub": "system:serviceaccount:${NAMESPACE}:db-discovery-sa",
                    "${oidc_provider}:aud": "sts.amazonaws.com"
                }
            }
        }
    ]
}
EOF
    aws iam create-role --role-name "$role_name" \
        --assume-role-policy-document "file://${SCRIPT_DIR}/.generated/db-discovery-trust-policy.json" \
        --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" \
        --region "$AWS_REGION" 2>/dev/null || \
        aws iam update-assume-role-policy --role-name "$role_name" \
            --policy-document "file://${SCRIPT_DIR}/.generated/db-discovery-trust-policy.json" || {
            log_error "  IAM 역할 생성/신뢰정책 갱신 실패: ${role_name}"; return 1; }
    local pol_arn
    pol_arn=$(aws iam create-policy --policy-name "${PROJECT_NAME}-db-discovery-policy" \
        --policy-document "file://${SCRIPT_DIR}/auto-discovery/iam-policy.json" \
        --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" \
        --query 'Policy.Arn' --output text 2>/dev/null) || \
        pol_arn="arn:aws:iam::${AWS_ACCOUNT_ID}:policy/${PROJECT_NAME}-db-discovery-policy"
    aws iam attach-role-policy --role-name "$role_name" --policy-arn "$pol_arn" || {
        log_error "  IAM 정책 연결 실패: ${role_name} / ${pol_arn}"; return 1; }
    AUTO_DISCOVERY_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/${role_name}"
    export AUTO_DISCOVERY_ROLE_ARN
    log_info "  Auto-Discovery IAM role: ${AUTO_DISCOVERY_ROLE_ARN}"
    return 0
}

# RBAC(SA/Role/RoleBinding) + ConfigMap 3개(config/script/templates) + CronJob(suspended) apply.
_auto_discovery_apply_manifests() {
    _redeploy_discovery_data || return 1
    local ad="${SCRIPT_DIR}/auto-discovery"
    # (1) RBAC — SA 의 IRSA role-arn 을 실제 역할로 치환해 apply.
    sed -e "s|arn:aws:iam::\${AWS_ACCOUNT_ID}:role/db-discovery-role|${AUTO_DISCOVERY_ROLE_ARN}|g" \
        -e "s|namespace: db-monitoring|namespace: ${NAMESPACE}|g" \
        "${ad}/discovery-rbac.yaml" | kubectl apply -f - || { log_error "  RBAC apply 실패"; return 1; }

    # (2) accounts.yaml 렌더 — config 의 auto_discovery.accounts 가 비면 현재 계정/리전 단일 항목.
    #     configmap 의 예시 계정(111111111111 등)은 절대 사용하지 않는다(설계 §3).
    local acc_json accounts_yaml
    if [[ -n "${DBOPS_REDEPLOY_DISCOVERY_DATA:-}" ]]; then
        accounts_yaml=$(cat "${DBOPS_REDEPLOY_DISCOVERY_DATA}/accounts.yaml") || return 1
    else
        acc_json=$(yq -o=json '.monitoring.auto_discovery.accounts // []' "$CONFIG_FILE" 2>/dev/null || echo '[]')
    if [ -z "${acc_json}" ] || [ "${acc_json}" = "[]" ] || [ "${acc_json}" = "null" ]; then
        accounts_yaml="accounts:
  - account_id: \"${AWS_ACCOUNT_ID}\"
    role_arn: \"\"
    regions:
      - \"${AWS_REGION}\"
    description: \"Hub Account (rendered from config: current account/region)\""
        log_info "  accounts 미지정 → 현재 계정(${AWS_ACCOUNT_ID})/리전(${AWS_REGION}) 단일 대상으로 렌더"
    else
        # 사용자가 명시한 accounts 를 그대로 YAML 로 렌더.
        accounts_yaml=$(yq -P '{"accounts": .monitoring.auto_discovery.accounts}' "$CONFIG_FILE" 2>/dev/null)
        if [ -z "${accounts_yaml}" ]; then log_error "  accounts 렌더 실패"; return 1; fi
        log_info "  accounts: config 에 명시된 대상 사용"
    fi

    fi

    # (3) db-discovery-config ConfigMap — 옵션값 + 렌더된 accounts.yaml.
    local cfgtmp; cfgtmp=$(mktemp -d)
    printf '%s\n' "${accounts_yaml}" > "${cfgtmp}/accounts.yaml"
    if [[ -n "${DBOPS_REDEPLOY_DISCOVERY_DATA:-}" ]]; then
        cp -- "${DBOPS_REDEPLOY_DISCOVERY_DATA}/accounts.yaml" "${cfgtmp}/accounts.yaml" || return 1
        cp -- "${DBOPS_REDEPLOY_DISCOVERY_DATA}/excluded_identifiers" "${cfgtmp}/excluded_identifiers" || return 1
    else
        printf '' > "${cfgtmp}/excluded_identifiers"
    fi
    kubectl create configmap db-discovery-config -n "${NAMESPACE}" \
        --from-literal=auto_cleanup="${AUTO_DISCOVERY_CLEANUP}" \
        --from-literal=default_replicas="${EXPORTER_REPLICAS:-2}" \
        --from-literal=default_grade="${DEFAULT_GRADE:-gold}" \
        --from-literal=enabled_engines="${AUTO_DISCOVERY_ENGINES}" \
        --from-literal=secret_name_pattern="${AUTO_DISCOVERY_SECRET_PATTERN}" \
        --from-literal=mysql_enable_events_statements="${AUTO_DISCOVERY_MYSQL_EVENTS_STATEMENTS}" \
        --from-literal=mysql_enable_table_locks="${AUTO_DISCOVERY_MYSQL_TABLE_LOCKS}" \
        --from-literal=pg_enable_wal_receiver="${AUTO_DISCOVERY_PG_WAL_RECEIVER}" \
        --from-file=accounts.yaml="${cfgtmp}/accounts.yaml" \
        --from-file=excluded_identifiers="${cfgtmp}/excluded_identifiers" \
        --dry-run=client -o yaml | kubectl label --local -f - \
            app=db-discovery component=auto-discovery managed-by=auto-discovery --dry-run=client -o yaml | \
        kubectl apply -f - || { rm -rf "${cfgtmp}"; log_error "  db-discovery-config apply 실패"; return 1; }
    rm -rf "${cfgtmp}"

    # (4) db-discovery-script ConfigMap — discovery.sh.
    kubectl create configmap db-discovery-script -n "${NAMESPACE}" \
        --from-file=discovery.sh="${ad}/discovery.sh" \
        --dry-run=client -o yaml | kubectl apply -f - || { log_error "  db-discovery-script apply 실패"; return 1; }

    # (5) db-discovery-templates ConfigMap — exporter 템플릿 5종.
    kubectl create configmap db-discovery-templates -n "${NAMESPACE}" \
        --from-file="${ad}/templates/" \
        --dry-run=client -o yaml | kubectl apply -f - || { log_error "  db-discovery-templates apply 실패"; return 1; }

    # (6) CronJob — suspended 로 apply. image/schedule 을 config 값으로 치환, suspend:true 강제.
    sed -e "s|namespace: db-monitoring|namespace: ${NAMESPACE}|g" \
        -e "s|schedule: \"0 \* \* \* \*\"|schedule: \"${AUTO_DISCOVERY_SCHEDULE}\"|g" \
        -e "s|image: public.ecr.aws/aws-cli/aws-cli:2.15.0|image: ${AUTO_DISCOVERY_IMAGE}|g" \
        "${ad}/discovery-cronjob.yaml" | \
        yq '.spec.suspend = true' - | kubectl apply -f - || { log_error "  CronJob(suspended) apply 실패"; return 1; }
    log_info "  CronJob db-discovery 를 suspended 상태로 설치했습니다."
    return 0
}


# =============================================================================
# 중앙 수집기 ConfigMap 존재 검증 게이트 (Auto-Discovery 활성화 전 필수)
# -----------------------------------------------------------------------------
# 배경: Auto-Discovery(discovery.sh)가 신규 DB를 발견하면 사이드카/커스텀쿼리를
#   '중앙 ConfigMap'(mysql-collectors/mssql-collectors/{engine}-custom-queries-* 등)
#   에서 마운트한다. 이 ConfigMap들은 Phase 4 정적 배포가 만드는 게 아니라
#   setup_central_sync() -> scripts/central-sync.sh install 이 만든다.
#   그런데 setup_central_sync()는 실패해도 log_warn만 남기고 배포를 계속 진행하므로
#   (조용한 실패), config.yaml에 해당 엔진 초기 대상이 0개이거나 central-sync.sh
#   install이 실패/미실행 상태이면, 이 ConfigMap들이 전혀 없는 채로 Auto-Discovery가
#   활성화될 수 있다. 그 상태에서 신규 인스턴스가 발견되면 사이드카/커스텀쿼리 없이
#   조용히 배포되고(discovery.sh의 _coll_ok/PG_QUERIES_CM/redis-custom-lua 체크가
#   경고만 남기고 fail-open), custom-metrics-propagate CronJob의 중앙 재조정으로도
#   영구히 못 고친다(컨테이너 '추가'는 재조정 대상이 아니라, 기존 컨테이너의
#   이미지/env patch만 한다 — WIRE-DRIFT-1 참고).
#   따라서 CronJob 활성화(suspend:false) 전에 fail-closed로 선검증한다.
#   CM 목록은 scripts/central-sync.sh / custom-metrics/custom-metrics-propagate.sh의
#   central_cms_for() / auto-discovery/discovery.sh의 _discovery_central_cms_for()와 반드시 동일해야
#   한다(4곳 중 하나만 고치면 drift 발생 — 동시 수정 필수).
# =============================================================================
_auto_discovery_central_cms_for() {
    local eng="$1"
    local list="${eng}-exporter-params ${eng}-exporter-env"
    list="${list} ${eng}-custom-queries-realtime ${eng}-custom-queries-standard ${eng}-custom-queries-deep"
    case "$eng" in
        postgresql) list="${list} postgresql-custom-queries-gold postgresql-custom-queries-silver postgresql-custom-queries-bronze postgresql-custom-queries-none";;
        sqlserver)  list="${list} mssql-collectors";;
        mysql)      list="${list} mysql-collectors";;
        redis)      list="${list} redis-custom-lua";;
        oracle)     list="${list} oracle-custom-metrics";;
    esac
    echo "$list"
}

_auto_discovery_check_central_configmaps() {
    log_detail "Auto-Discovery 활성화 전 중앙 수집기 ConfigMap 존재 검증 (engines='${AUTO_DISCOVERY_ENGINES}')"
    local eng cm missing="" checked=0
    for eng in ${AUTO_DISCOVERY_ENGINES}; do
        [[ "${eng}" == "none" ]] && continue
        # DynamoDB는 SQL/Lua 중앙 쿼리가 없고 CloudWatch 수집기를 사용한다.
        [[ "${eng}" == "dynamodb" ]] && continue
        case " mysql postgresql sqlserver oracle redis " in
            *" ${eng} "*) ;;
            *) log_warn "  알 수 없는 엔진 '${eng}' — 검증 대상 CM 목록 없음(건너뜀)."; continue;;
        esac
        for cm in $(_auto_discovery_central_cms_for "${eng}"); do
            checked=$((checked + 1))
            if ! kubectl get configmap "${cm}" -n "${NAMESPACE}" >/dev/null 2>&1; then
                missing="${missing} ${cm}"
            fi
        done
    done
    if [ -n "${missing}" ]; then
        log_error "  🚫 중앙 수집기 ConfigMap 누락 — CronJob을 suspended로 보존합니다(활성화 안 함)."
        log_error "     누락된 ConfigMap:${missing}"
        log_error "     조치: NAMESPACE=${NAMESPACE} bash ${SCRIPT_DIR}/scripts/central-sync.sh install 을 먼저 실행하세요."
        log_error "     (이 상태로 활성화하면, 누락된 엔진의 신규 인스턴스가 사이드카/커스텀쿼리 없이 조용히 배포되고,"
        log_error "      중앙 재조정(custom-metrics-propagate)으로도 영구히 고칠 수 없습니다 — 컨테이너 추가는 재조정 대상이 아닙니다.)"
        return 1
    fi
    log_info "  ✅ 중앙 수집기 ConfigMap ${checked}개 확인 완료(engines='${AUTO_DISCOVERY_ENGINES}')."
    return 0
}
# 검증 Job(1회성, DISCOVERY_VALIDATE_ONLY=true) 실행 → 성공 시 CronJob 활성화(suspend:false).
_auto_discovery_validate_and_activate() {
    local job="db-discovery-validate-$(date +%s)"
    log_detail "Auto-Discovery 검증 Job 실행: ${job} (DB 접속 없이 describe 접근성만)"
    # [TOCTOU 방지] create job --from + 별도 set env 2단계는 레이스가 있다 — Job 객체가 생기는 즉시
    #   컨트롤러가 '원본 템플릿'(DISCOVERY_VALIDATE_ONLY 없음)으로 Pod 를 만들어 실제 탐색 루프(Secret 조회·
    #   Exporter 배포)를 돌릴 수 있다. 따라서 env 를 주입한 매니페스트를 '한 번에' 생성한다(원자적).
    #   --dry-run=client 로 Job manifest 를 뽑아 jq 로 모든 컨테이너 env 에 DISCOVERY_VALIDATE_ONLY=true 를
    #   추가한 뒤 create -f - 로 적용한다. 이렇게 하면 Pod 가 처음부터 검증 전용 env 로만 뜬다.
    local _job_manifest
    if ! _job_manifest=$(kubectl create job "${job}" -n "${NAMESPACE}" --from=cronjob/db-discovery --dry-run=client -o json 2>/dev/null); then
        log_error "  검증 Job manifest 생성 실패(cronjob/db-discovery 미존재?)"; return 1
    fi
    if ! printf '%s' "${_job_manifest}" \
        | jq '(.spec.template.spec.containers[].env) |= ((. // []) + [{"name":"DISCOVERY_VALIDATE_ONLY","value":"true"}])' 2>/dev/null \
        | kubectl create -f - >/dev/null 2>&1; then
        log_error "  검증 Job 생성 실패(env 주입 매니페스트 적용 실패).";
        kubectl delete job "${job}" -n "${NAMESPACE}" --ignore-not-found >/dev/null 2>&1 || true
        return 1
    fi
    # 완료/실패 대기(최대 5분). complete/failed 를 폴링으로 함께 감시해, 명확히 실패한 Job 은 타임아웃을
    #   꽉 채우지 않고 즉시 실패 경로로 빠진다. 폴링 루프는 bash 버전(wait -n pid 미지원 4.3 등)에 무관하게 동작.
    local _deadline=$(( $(date +%s) + 300 )) _succeeded="" _failed=""
    while [ "$(date +%s)" -lt "${_deadline}" ]; do
        _succeeded=$(kubectl get job "${job}" -n "${NAMESPACE}" -o jsonpath='{.status.succeeded}' 2>/dev/null)
        _failed=$(kubectl get job "${job}" -n "${NAMESPACE}" -o jsonpath='{.status.failed}' 2>/dev/null)
        if [ "${_succeeded}" = "1" ]; then break; fi
        # backoffLimit 초과 등으로 failed 가 쌓이면(1 이상) 즉시 실패 판정.
        if [ -n "${_failed}" ] && [ "${_failed}" != "0" ]; then break; fi
        sleep 5
    done
    # 최종 판정은 실제 Job 상태로(레이스 없음).
    if [ "$(kubectl get job "${job}" -n "${NAMESPACE}" -o jsonpath='{.status.succeeded}' 2>/dev/null)" = "1" ]; then
        log_info "  ✅ 조회 권한 검증 성공 — 현재 설정으로 수집기를 재조정합니다."
        kubectl delete job "${job}" -n "${NAMESPACE}" --ignore-not-found >/dev/null 2>&1 || true
        _auto_discovery_reconcile || return 1
        if ! kubectl patch cronjob db-discovery -n "${NAMESPACE}" -p '{"spec":{"suspend":false}}' >/dev/null 2>&1; then
            log_error "  CronJob 활성화(suspend:false) 실패 — 수동 확인 필요."; return 1; fi
        return 0
    fi
    # 실패/타임아웃 — 로그 남기고 CronJob 은 suspended 보존.
    log_error "  🚫 검증 Job 실패/타임아웃 — CronJob 을 suspended 로 보존합니다(활성화 안 함). 로그: kubectl logs job/${job} -n ${NAMESPACE}"
    kubectl logs "job/${job}" -n "${NAMESPACE}" --tail=30 2>/dev/null | sed 's/^/      /' || true
    kubectl delete job "${job}" -n "${NAMESPACE}" --ignore-not-found >/dev/null 2>&1 || true
    return 1
}

# 설정 적용은 다음 Cron 스케줄을 기다리지 않고 기존 자동 수집기에도 반영한다.
# 실제 발견/Secret/배포 오류는 설치 실패로 남기고 정기 탐색은 중지 상태로 보존한다.
_auto_discovery_reconcile() {
    local job="db-discovery-apply-$(date +%s)" state active deadline
    deadline=$(( $(date +%s) + 300 ))
    while :; do
        active=$(kubectl get cronjob db-discovery -n "${NAMESPACE}" \
            -o jsonpath='{.status.active[*].name}') || return 1
        [[ -z "${active}" ]] && break
        if [[ "$(date +%s)" -ge "${deadline}" ]]; then
            log_error "기존 자동 발견 Job이 아직 실행 중입니다: ${active}. 완료 후 설정을 다시 적용하세요."
            return 1
        fi
        sleep 5
    done
    log_detail "Auto-Discovery 설정 적용 Job: ${job}"
    kubectl create job "${job}" -n "${NAMESPACE}" --from=cronjob/db-discovery || return 1
    deadline=$(( $(date +%s) + 300 ))
    while [[ "$(date +%s)" -lt "${deadline}" ]]; do
        state=$(kubectl get job "${job}" -n "${NAMESPACE}" -o json) || return 1
        if [[ "$(printf '%s' "${state}" | jq -r '.status.succeeded // 0')" == "1" ]]; then
            kubectl logs "job/${job}" -n "${NAMESPACE}" --tail=80 || return 1
            log_info "Auto-Discovery 설정 적용 완료. 수집기 준비와 실제 지표를 이어서 확인합니다."
            return 0
        fi
        if printf '%s' "${state}" | jq -e 'any(.status.conditions[]?; .type=="Failed" and .status=="True")' >/dev/null; then
            break
        fi
        sleep 5
    done
    kubectl logs "job/${job}" -n "${NAMESPACE}" --tail=80 || true
    log_error "Auto-Discovery 설정 적용 실패/시간 초과: ${job}. CronJob은 중지 상태입니다."
    return 1
}

# =============================================================================
# Alerting Setup (SNS) / 알림 설정
# =============================================================================
setup_alerting() {
    if [[ "$ALERTING_ENABLED" != "true" ]]; then
        python3 "${SCRIPT_DIR}/scripts/disable-alerting.py" --config "$CONFIG_FILE" \
            --state-dir "${SCRIPT_DIR}/.generated" || return 1
        log_detail "Alerting disabled / 이 설치의 알림 규칙과 전송 비활성화"
        return
    fi

    log_step "Setting up alerting via SNS / SNS 알림 설정 중..."

    # Create SNS topic
    local sns_topic_arn
    sns_topic_arn=$(aws sns create-topic \
        --name "$SNS_TOPIC_NAME" \
        --region "$AWS_REGION" \
        --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" \
        --query 'TopicArn' \
        --output text)

    log_detail "SNS topic created: ${sns_topic_arn}"
    echo "$sns_topic_arn" > "${SCRIPT_DIR}/.generated/sns-topic-arn"

    # AUDIT I05: AMP Alertmanager 가 이 토픽에 발행할 수 있도록 토픽 정책 부여 (이 워크스페이스로 제한)
    local amp_ws_arn="arn:aws:aps:${AWS_REGION}:${AWS_ACCOUNT_ID}:workspace/${AMP_WORKSPACE_ID:-none}"
    local topic_policy
    topic_policy=$(jq -cn --arg t "$sns_topic_arn" --arg a "$AWS_ACCOUNT_ID" --arg w "$amp_ws_arn" '{
      Version: "2012-10-17",
      Statement: [
        {Sid: "OwnerAll", Effect: "Allow", Principal: {AWS: ("arn:aws:iam::" + $a + ":root")},
         Action: ["SNS:Publish","SNS:Subscribe","SNS:GetTopicAttributes","SNS:SetTopicAttributes"], Resource: $t},
        {Sid: "AllowAMPPublish", Effect: "Allow", Principal: {Service: "aps.amazonaws.com"},
         Action: ["SNS:Publish","SNS:GetTopicAttributes"], Resource: $t,
         Condition: {StringEquals: {"AWS:SourceAccount": $a}, ArnEquals: {"aws:SourceArn": $w}}}
      ]}')
    if [[ "$BACKEND" == "eks" ]]; then
        log_detail "SNS topic policy: EKS 백엔드는 Alertmanager IRSA 역할(sns:Publish)로 발행 — AMP 허용 정책 불필요"
    elif aws sns set-topic-attributes --topic-arn "$sns_topic_arn" --attribute-name Policy \
        --attribute-value "$topic_policy" --region "$AWS_REGION" >/dev/null 2>&1; then
        log_detail "SNS topic policy applied (aps.amazonaws.com → ${AMP_WORKSPACE_ID:-})"
    else
        log_error "SNS topic policy 적용 실패 — AMP 경보 전송 권한을 확인하세요."
        return 1
    fi

    # AUDIT I17: Slack 은 메인 배포가 직접 연결하지 않음 (AWS Chatbot 또는 SNS→Lambda relay 를 별도 구성)
    if [[ -n "${SLACK_WEBHOOK:-}" && "${SLACK_WEBHOOK}" != "null" ]]; then
        log_warn "alerting.slack_webhook_url 은 자동 연결되지 않습니다 — AWS Chatbot 으로 ${SNS_TOPIC_NAME} 토픽을 Slack 채널에 연결하세요"
    fi

    # Subscribe email endpoints
    local email_count
    email_count=$(yq '.alerting.email_endpoints | length' "$CONFIG_FILE")
    for ((i=0; i<email_count; i++)); do
        local email
        email=$(yq ".alerting.email_endpoints[${i}]" "$CONFIG_FILE")
        aws sns subscribe \
            --topic-arn "$sns_topic_arn" \
            --protocol email \
            --notification-endpoint "$email" \
            --region "$AWS_REGION" >/dev/null
        log_detail "Email subscription added: ${email} (confirm via email)"
    done

    # Deploy Alertmanager config for SNS
    # AMP supports alerting rules - configure alert manager in AMP
    log_detail "Configuring AMP alerting rules..."

    # Create alert rules in AMP
    cat > "${SCRIPT_DIR}/.generated/amp-alert-rules.yaml" <<EOF
groups:
  - name: database_alerts
    rules:
      # High CPU Usage / 높은 CPU 사용률
      - alert: DatabaseHighCPU
        # CPU 사용률은 YACE CloudWatch 메트릭 기반 recording rule(rds:cpu_utilization_percent:max)을 사용.
        # (threads_running/max_connections 나 active 세션 수는 CPU 사용률이 아니므로 cpu_warning(%) 임계와 단위 불일치.)
        # ⚠️ monitoring.cloudwatch.mode=off 면 이 메트릭은 수집되지 않아 알람이 평가되지 않는다(의도적 비용 절약).
        expr: |
          rds:cpu_utilization_percent:max > $(yq '.alerting.thresholds.cpu_warning' "$CONFIG_FILE")
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "High CPU usage on {{ \$labels.db_instance }}"
          description: "Database {{ \$labels.db_instance }} CPU usage is above $(yq '.alerting.thresholds.cpu_warning' "$CONFIG_FILE")% for 5 minutes."

      # High Connection Usage / 높은 연결 사용률
      - alert: DatabaseHighConnections
        expr: |
          (mysql_global_status_threads_connected / mysql_global_variables_max_connections) * 100 > $(yq '.alerting.thresholds.connections_warning' "$CONFIG_FILE")
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "High connection usage on {{ \$labels.db_instance }}"
          description: "Database {{ \$labels.db_instance }} is using more than $(yq '.alerting.thresholds.connections_warning' "$CONFIG_FILE")% of max connections."

      # Replication Lag / 복제 지연
      - alert: DatabaseReplicationLag
        expr: |
          (mysql_replica_status_seconds_behind_source or mysql_slave_status_seconds_behind_master) > $(yq '.alerting.thresholds.replication_lag_warning' "$CONFIG_FILE")
          or
          pg_replication_lag > $(yq '.alerting.thresholds.replication_lag_warning' "$CONFIG_FILE")
        for: 2m
        labels:
          severity: warning
        annotations:
          summary: "Replication lag detected on {{ \$labels.db_instance }}"
          description: "Replication lag is above $(yq '.alerting.thresholds.replication_lag_warning' "$CONFIG_FILE")s on {{ \$labels.db_instance }}."

      # Redis Memory Usage / Redis 메모리 사용률
      - alert: RedisHighMemory
        expr: redis_memory_used_bytes / redis_memory_max_bytes * 100 > $(yq '.alerting.thresholds.memory_warning' "$CONFIG_FILE")
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "High memory usage on Redis {{ \$labels.db_instance }}"
          description: "Redis {{ \$labels.db_instance }} memory usage is above $(yq '.alerting.thresholds.memory_warning' "$CONFIG_FILE")%."

      # DynamoDB Throttling / DynamoDB 스로틀링
      - alert: DynamoDBThrottling
        expr: aws_dynamodb_throttled_requests_sum > 0
        for: 2m
        labels:
          severity: warning
        annotations:
          summary: "DynamoDB throttling detected on {{ \$labels.dimension_TableName }}"
          description: "DynamoDB table {{ \$labels.dimension_TableName }} is experiencing throttled requests."

      # Critical alerts / 심각 알림
      - alert: DatabaseHighCPUCritical
        expr: |
          rds:cpu_utilization_percent:max > $(yq '.alerting.thresholds.cpu_critical' "$CONFIG_FILE")
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "CRITICAL: Very high CPU on {{ \$labels.db_instance }}"
          description: "Database {{ \$labels.db_instance }} CPU usage is above $(yq '.alerting.thresholds.cpu_critical' "$CONFIG_FILE")%!"

      - alert: DatabaseHighConnectionsCritical
        expr: |
          (mysql_global_status_threads_connected / mysql_global_variables_max_connections) * 100 > $(yq '.alerting.thresholds.connections_critical' "$CONFIG_FILE")
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "CRITICAL: Connection pool exhaustion on {{ \$labels.db_instance }}"
          description: "Database {{ \$labels.db_instance }} is using more than $(yq '.alerting.thresholds.connections_critical' "$CONFIG_FILE")% of max connections!"

      - alert: DatabaseReplicationLagCritical
        expr: |
          (mysql_replica_status_seconds_behind_source or mysql_slave_status_seconds_behind_master) > $(yq '.alerting.thresholds.replication_lag_critical' "$CONFIG_FILE")
          or
          pg_replication_lag > $(yq '.alerting.thresholds.replication_lag_critical' "$CONFIG_FILE")
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "CRITICAL: Severe replication lag on {{ \$labels.db_instance }}"
          description: "Replication lag exceeds $(yq '.alerting.thresholds.replication_lag_critical' "$CONFIG_FILE")s on {{ \$labels.db_instance }}!"

      # Exporter Down / 익스포터 다운
      - alert: ExporterDown
        expr: up == 0
        for: 3m
        labels:
          severity: critical
        annotations:
          summary: "Exporter is down: {{ \$labels.job }}/{{ \$labels.instance }}"
          description: "Prometheus cannot reach exporter {{ \$labels.instance }} for job {{ \$labels.job }}."
EOF

    # Upload rules to AMP
    amp_put_rule_ns "db-monitoring-rules" "${SCRIPT_DIR}/.generated/amp-alert-rules.yaml"
    if [[ "$BACKEND" == "managed" ]]; then
        printf '%s\n' "$AMP_WORKSPACE_ID" > "${SCRIPT_DIR}/.generated/amp-alerting-workspace-id"
    fi

    # (recording rules 는 setup_recording_rules 로 분리됨 — AUDIT I06)

    # ── Alert Rules 자동 등록 (CloudWatch 활용 배선) ───────────────────
    # alerting/alert-rules/*.yaml (엔진별 + cloudwatch-alerts)을 groups 병합하여
    # 별도 alert namespace(db-monitoring-engine-alerts)로 등록.
    # 기존 인라인 기본 alert(db-monitoring-rules)와 별개로, 엔진별/CloudWatch 상세 alert 배포.
    ALERT_RULES_DIR="${SCRIPT_DIR}/alerting/alert-rules"
    ALERT_GEN="${SCRIPT_DIR}/.generated/amp-engine-alerts.yaml"
    if [ -d "$ALERT_RULES_DIR" ]; then
        # R7-MET-023: 파일별 들여쓰기가 달라 텍스트 이어붙이기는 깨짐 → Python 구조적 병합
        python3 - "$ALERT_GEN" "$ALERT_RULES_DIR"/*.yaml <<'PYEOF'
import sys, glob, yaml
out_path = sys.argv[1]
srcs = sys.argv[2:]
groups = []
for p in srcs:
    try:
        with open(p, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        continue
    for g in (doc.get("groups") or []):
        groups.append(g)
with open(out_path, "w", encoding="utf-8") as fh:
    if groups:
        yaml.safe_dump({"groups": groups}, fh, allow_unicode=True, sort_keys=False, default_flow_style=False)
PYEOF
        if [ -s "$ALERT_GEN" ]; then
            echo "  Engine/CloudWatch alert rules 등록 (db-monitoring-engine-alerts namespace)..."
            amp_put_rule_ns "db-monitoring-engine-alerts" "$ALERT_GEN"
        fi
    fi



    # Configure AMP Alert Manager to route to SNS
    cat > "${SCRIPT_DIR}/.generated/amp-alertmanager-config.yaml" <<EOF
alertmanager_config: |
  route:
    receiver: 'default'
    group_by: ['alertname', 'db_instance']
    group_wait: 30s
    group_interval: 5m
    repeat_interval: 4h
    routes:
      - match:
          severity: critical
        receiver: 'critical'
        group_wait: 10s
      - match:
          severity: warning
        receiver: 'warning'
  receivers:
    - name: 'default'
      sns_configs:
        - topic_arn: '${sns_topic_arn}'
          subject: '[DB-Monitor][INFO] {{ .GroupLabels.alertname }}'
          # AUDIT A01: AI DBOps Lambda 가 사건으로 정규화할 수 있도록 구조화 속성 전달
          attributes:
            aiops_alertname: '{{ .CommonLabels.alertname }}'
            aiops_db_instance: '{{ .CommonLabels.db_instance }}'
            aiops_severity: '{{ .CommonLabels.severity }}'
            aiops_status: '{{ .Status }}'
          sigv4:
            region: '${AWS_REGION}'
    - name: 'warning'
      sns_configs:
        - topic_arn: '${sns_topic_arn}'
          subject: '[DB-Monitor][WARNING] {{ .GroupLabels.alertname }}'
          # AUDIT A01: AI DBOps Lambda 가 사건으로 정규화할 수 있도록 구조화 속성 전달
          attributes:
            aiops_alertname: '{{ .CommonLabels.alertname }}'
            aiops_db_instance: '{{ .CommonLabels.db_instance }}'
            aiops_severity: '{{ .CommonLabels.severity }}'
            aiops_status: '{{ .Status }}'
          sigv4:
            region: '${AWS_REGION}'
    - name: 'critical'
      sns_configs:
        - topic_arn: '${sns_topic_arn}'
          subject: '[DB-Monitor][CRITICAL] {{ .GroupLabels.alertname }}'
          # AUDIT A01: AI DBOps Lambda 가 사건으로 정규화할 수 있도록 구조화 속성 전달
          attributes:
            aiops_alertname: '{{ .CommonLabels.alertname }}'
            aiops_db_instance: '{{ .CommonLabels.db_instance }}'
            aiops_severity: '{{ .CommonLabels.severity }}'
            aiops_status: '{{ .Status }}'
          sigv4:
            region: '${AWS_REGION}'
EOF

    amp_put_alertmanager "${SCRIPT_DIR}/.generated/amp-alertmanager-config.yaml"

    log_info "Alerting configured / 알림 설정 완료"
}

# =============================================================================
# 일일 파라미터·스키마 변경 보고 수집기 (daily.reporting_service, Deployment ai-daily-reporting)
#   enabled=false: 바인딩이 있으면 Deployment 상태와 관계없이 먼저 enabled:false 로 갱신하고, 이 플랫폼이 만든
#                  Deployment 가 있으면 replicas 0. Deployment 가 없으면 그 밖에는 아무것도 하지 않는다.
#   enabled=true : 이미지 digest 확인 → KMS(키 회전) → S3(퍼블릭 차단·소유자 강제·SSE-KMS·TLS 강제·버전 관리)
#                  → 기본 보고 토픽(alias/aws/sns 암호화) → IRSA 역할·정책 → 매니페스트(ConfigMap 은 없을 때만)
#                  → rollout·파드 안 validate → 바인딩 기록. 어느 단계든 실패하면 replicas 0 으로 두고 이유를 남긴다.
#   KMS·S3·토픽·역할은 Project 태그가 같을 때만 재사용하고, cleanup.sh 는 KMS·S3·토픽을 지우지 않는다.
#   바인딩(.generated/daily-reporting-binding.json, 0600)은 중앙 콘솔이 저장소·토픽·Secret 범위를 확인할 때 읽는다.
# =============================================================================
DAILY_REPORTING_NAME="ai-daily-reporting"

_daily_reporting_names() {
    DAILY_REPORTING_AGENT_DIR="${SCRIPT_DIR}/../ai-agent"
    DAILY_REPORTING_HELPER="${DAILY_REPORTING_AGENT_DIR}/setup/daily-reporting-install.py"
    DAILY_REPORTING_BUCKET="${PROJECT_NAME}-daily-${AWS_ACCOUNT_ID}-${AWS_REGION}"
    DAILY_REPORTING_TOPIC_NAME="${PROJECT_NAME}-daily-report"
    DAILY_REPORTING_ROLE_NAME="${PROJECT_NAME}-${EKS_CLUSTER_NAME}-daily-reporting-role"
    DAILY_REPORTING_POLICY_NAME="${PROJECT_NAME}-${EKS_CLUSTER_NAME}-daily-reporting-policy"
    DAILY_REPORTING_KMS_ALIAS="alias/${PROJECT_NAME}-daily-reporting"
    DAILY_REPORTING_BINDING="${SCRIPT_DIR}/.generated/daily-reporting-binding.json"
}

# 태그 목록 JSON(키 이름은 Key/Value 또는 TagKey/TagValue)에서 Project 와 ManagedBy 가 이 설치와 같은지 본다.
_daily_reporting_owned() {
    printf '%s' "$1" | jq -e --arg project "$PROJECT_NAME" '
        ([.. | objects | select(has("Key") or has("TagKey"))
          | {key: (.Key // .TagKey), value: (.Value // .TagValue)}] | from_entries) as $tags
        | $tags.Project == $project and $tags.ManagedBy == "db-monitoring-platform"' >/dev/null 2>&1
}

_daily_reporting_fail() {
    log_error "일일 보고 수집기 배포 실패: $1"
    if kubectl get deployment "${DAILY_REPORTING_NAME}" -n "${NAMESPACE}" -o name >/dev/null 2>&1; then
        if kubectl scale deployment "${DAILY_REPORTING_NAME}" -n "${NAMESPACE}" --replicas=0 >/dev/null 2>&1; then
            log_warn "Deployment ${DAILY_REPORTING_NAME} 을 replicas 0 으로 두었습니다(설정·상태 PVC·S3·KMS·토픽 보존). 원인을 고친 뒤 다시 배포하세요."
        else
            log_error "replicas 0 조정도 실패했습니다. 수동 조치: kubectl scale deployment ${DAILY_REPORTING_NAME} -n ${NAMESPACE} --replicas=0"
        fi
    fi
    if [[ -f "${DAILY_REPORTING_BINDING}" ]]; then
        python3 "${DAILY_REPORTING_HELPER}" disable --project "$PROJECT_NAME" --account "$AWS_ACCOUNT_ID" \
            --region "$AWS_REGION" --cluster "$EKS_CLUSTER_NAME" --out "${DAILY_REPORTING_BINDING}" >/dev/null \
            || log_error "바인딩을 enabled:false 로 바꾸지 못했습니다: ${DAILY_REPORTING_BINDING}"
    fi
    return 1
}

_daily_reporting_disable() {
    local out had_binding=false binding_failed=false
    # 바인딩은 Deployment 상태보다 먼저 끈다. Deployment 가 없거나 소유가 불명확해 손대지 않는 경우에도
    # enabled:true 바인딩이 남으면 중앙 콘솔이 수집기 없는 설치에 설정을 게시하려 한다.
    # 바인딩을 끄지 못해도 소유 Deployment 는 멈춘다: 끄기 요청 뒤에도 수집기가 DB 를 조회하고 메일을 보내면 안 된다.
    if [[ -f "${DAILY_REPORTING_BINDING}" ]]; then
        had_binding=true
        python3 "${DAILY_REPORTING_HELPER}" disable --project "$PROJECT_NAME" --account "$AWS_ACCOUNT_ID" \
            --region "$AWS_REGION" --cluster "$EKS_CLUSTER_NAME" --out "${DAILY_REPORTING_BINDING}" >/dev/null || {
            log_error "바인딩을 enabled:false 로 바꾸지 못했습니다: ${DAILY_REPORTING_BINDING} (이유는 위 'daily reporting install refused' 줄). 수집기 Deployment 중지는 계속합니다."
            binding_failed=true; }
    fi
    if ! out=$(kubectl get deployment "${DAILY_REPORTING_NAME}" -n "${NAMESPACE}" -o json 2>&1); then
        if printf '%s' "${out}" | grep -qiE 'NotFound|not found'; then
            log_info "Daily reporting disabled: ${DAILY_REPORTING_NAME} Deployment 없음(noop)."
        # 바인딩도 렌더한 매니페스트도 없으면 이 설치는 수집기를 배포한 적이 없다: 기본 꺼짐 배포를 멈추지 않는다
        elif [[ "${had_binding}" == false && ! -f "${SCRIPT_DIR}/.generated/daily-reporting-manifest.yaml" ]]; then
            log_warn "Daily reporting disabled: Deployment ${DAILY_REPORTING_NAME} 조회 실패(권한/통신 오류 추정). 이 설치가 수집기를 배포한 기록(바인딩·매니페스트)이 없어 계속합니다. 수동 확인: kubectl get deployment ${DAILY_REPORTING_NAME} -n ${NAMESPACE}"
            DAILY_REPORTING_SUMMARY="disabled (Deployment 조회 실패, 미확인)"
            return 0
        else
            log_error "Daily reporting disabled 처리 중 Deployment 조회 실패(권한/통신 오류 추정). 이 설치가 수집기를 배포한 기록이 있어 중지 완료로 보고하지 않습니다. 수동 확인: kubectl get deployment ${DAILY_REPORTING_NAME} -n ${NAMESPACE}"
            return 1
        fi
    elif [[ "$(printf '%s' "${out}" | jq -r '.metadata.labels.app // ""')" != "${DAILY_REPORTING_NAME}" ]]; then
        log_warn "Deployment ${DAILY_REPORTING_NAME} 에 app=${DAILY_REPORTING_NAME} 라벨이 없습니다. 이 플랫폼 소유가 불명확해 건드리지 않습니다."
    else
        if [[ "$(printf '%s' "${out}" | jq -r '.spec.replicas // 1')" != "0" ]]; then
            kubectl scale deployment "${DAILY_REPORTING_NAME}" -n "${NAMESPACE}" --replicas=0 >/dev/null || {
                log_error "Deployment ${DAILY_REPORTING_NAME} replicas 0 조정 실패"; return 1; }
        fi
        log_info "Daily reporting disabled: ${DAILY_REPORTING_NAME} replicas 0(설정 ConfigMap·상태 PVC·S3·KMS·토픽은 보존)."
    fi
    if [[ "${binding_failed}" == true ]]; then
        log_error "Daily reporting disabled: 바인딩 ${DAILY_REPORTING_BINDING} 을 끄지 못해 끄기를 완료로 보고하지 않습니다. 위 안내대로 바인딩을 정리하고 다시 배포하세요."
        DAILY_REPORTING_SUMMARY="disabled (바인딩 갱신 실패)"
        return 1
    fi
    return 0
}

_daily_reporting_image() {
    local repo="${PROJECT_NAME}/daily-reporting" prefix digest
    prefix="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/${repo}@sha256:"
    digest="${DAILY_REPORTING_IMAGE#"${prefix}"}"
    if [[ "${DAILY_REPORTING_IMAGE}" != "${prefix}"* || ! "${digest}" =~ ^[0-9a-f]{64}$ ]]; then
        log_error "  수집기 이미지가 이 계정·리전 ECR ${repo} 저장소의 digest 가 아닙니다: ${DAILY_REPORTING_IMAGE} (중앙 콘솔이 거부하므로 배포하지 않습니다)"
        return 1
    fi
    digest="sha256:${digest}"
    aws ecr describe-images --repository-name "${repo}" --image-ids "imageDigest=${digest}" \
        --region "$AWS_REGION" --output json >/dev/null 2>&1 || {
        log_error "  ECR 에서 이미지를 찾지 못했습니다: ${DAILY_REPORTING_IMAGE} (설치 콘솔 [이미지 준비]를 다시 실행하세요)"; return 1; }
    log_detail "  수집기 이미지 확인: ${DAILY_REPORTING_IMAGE}"
}

_daily_reporting_kms() {
    local out key_id state tags
    if out=$(aws kms describe-key --key-id "${DAILY_REPORTING_KMS_ALIAS}" --region "$AWS_REGION" --output json 2>&1); then
        key_id=$(printf '%s' "${out}" | jq -r '.KeyMetadata.KeyId // ""')
        DAILY_REPORTING_KMS_KEY_ARN=$(printf '%s' "${out}" | jq -r '.KeyMetadata.Arn // ""')
        state=$(printf '%s' "${out}" | jq -r '.KeyMetadata.KeyState // ""')
        tags=$(aws kms list-resource-tags --key-id "${key_id}" --region "$AWS_REGION" --output json 2>&1) || {
            log_error "  KMS 키 태그 조회 실패: ${DAILY_REPORTING_KMS_ALIAS}"; return 1; }
        _daily_reporting_owned "${tags}" || {
            log_error "  KMS 별칭 ${DAILY_REPORTING_KMS_ALIAS} 의 키가 다른 설치 소유입니다(Project/ManagedBy 태그 불일치). 재사용하지 않습니다."; return 1; }
        [[ "${state}" == "Enabled" ]] || { log_error "  KMS 키 상태가 Enabled 가 아닙니다(${state}): ${DAILY_REPORTING_KMS_KEY_ARN}"; return 1; }
    elif printf '%s' "${out}" | grep -q 'NotFoundException'; then
        DAILY_REPORTING_KMS_KEY_ARN=$(aws kms create-key --region "$AWS_REGION" \
            --description "${PROJECT_NAME} daily reporting snapshots (SSE-KMS)" \
            --tags "TagKey=Project,TagValue=${PROJECT_NAME}" "TagKey=ManagedBy,TagValue=db-monitoring-platform" \
                   "TagKey=Component,TagValue=daily-reporting" \
            --query 'KeyMetadata.Arn' --output text) || { log_error "  KMS 키 생성 실패"; return 1; }
        aws kms create-alias --alias-name "${DAILY_REPORTING_KMS_ALIAS}" --target-key-id "${DAILY_REPORTING_KMS_KEY_ARN}" \
            --region "$AWS_REGION" || {
            # 키 삭제는 되돌릴 수 없어 자동으로 하지 않는다. 별칭 없는 키는 다음 배포가 재사용하지 못하고 새 키를 만든다.
            log_error "  KMS 별칭 ${DAILY_REPORTING_KMS_ALIAS} 생성 실패. 방금 만든 키(ID ${DAILY_REPORTING_KMS_KEY_ARN##*/}, ${DAILY_REPORTING_KMS_KEY_ARN})가 별칭 없이 남아 있고 자동으로 지우지 않습니다. 다시 배포하면 새 키를 또 만듭니다."
            log_error "  정리는 사람이 판단합니다. 이 키를 쓰려면 별칭을 직접 연결: aws kms create-alias --alias-name ${DAILY_REPORTING_KMS_ALIAS} --target-key-id ${DAILY_REPORTING_KMS_KEY_ARN} --region ${AWS_REGION}"
            log_error "  필요 없다고 확인하면 삭제 예약(대기 중 aws kms cancel-key-deletion 으로 취소 가능): aws kms schedule-key-deletion --key-id ${DAILY_REPORTING_KMS_KEY_ARN} --pending-window-in-days 30 --region ${AWS_REGION}"
            return 1; }
        log_detail "  KMS 키 생성: ${DAILY_REPORTING_KMS_KEY_ARN} (${DAILY_REPORTING_KMS_ALIAS})"
    else
        log_error "  KMS 별칭 확인 실패: ${out:0:300}"
        return 1
    fi
    aws kms enable-key-rotation --key-id "${DAILY_REPORTING_KMS_KEY_ARN}" --region "$AWS_REGION" || {
        log_error "  KMS 키 회전 활성화 실패: ${DAILY_REPORTING_KMS_KEY_ARN}"; return 1; }
}

_daily_reporting_bucket() {
    local b="${DAILY_REPORTING_BUCKET}" out tags policy encryption
    if out=$(aws s3api head-bucket --bucket "$b" --expected-bucket-owner "$AWS_ACCOUNT_ID" --region "$AWS_REGION" 2>&1); then
        tags=$(aws s3api get-bucket-tagging --bucket "$b" --expected-bucket-owner "$AWS_ACCOUNT_ID" --output json 2>&1) || tags=""
        _daily_reporting_owned "${tags}" || {
            log_error "  S3 버킷 ${b} 이 이미 있으나 이 설치 소유 태그(Project=${PROJECT_NAME}, ManagedBy=db-monitoring-platform)가 없습니다. 재사용하지 않습니다."; return 1; }
    elif printf '%s' "${out}" | grep -qE '\(404\)|Not Found'; then
        if [[ "$AWS_REGION" == "us-east-1" ]]; then
            aws s3api create-bucket --bucket "$b" --region "$AWS_REGION" >/dev/null || { log_error "  S3 버킷 생성 실패: ${b}"; return 1; }
        else
            aws s3api create-bucket --bucket "$b" --region "$AWS_REGION" \
                --create-bucket-configuration "LocationConstraint=${AWS_REGION}" >/dev/null || { log_error "  S3 버킷 생성 실패: ${b}"; return 1; }
        fi
        aws s3api put-bucket-tagging --bucket "$b" --expected-bucket-owner "$AWS_ACCOUNT_ID" --tagging \
            "TagSet=[{Key=Project,Value=${PROJECT_NAME}},{Key=ManagedBy,Value=db-monitoring-platform},{Key=Component,Value=daily-reporting}]" || {
            log_error "  S3 버킷 태그 기록 실패: ${b}"; return 1; }
        log_detail "  S3 버킷 생성: ${b}"
    else
        log_error "  S3 버킷 ${b} 확인 실패(다른 계정 소유이거나 권한 없음): ${out:0:300}"
        return 1
    fi
    aws s3api put-public-access-block --bucket "$b" --expected-bucket-owner "$AWS_ACCOUNT_ID" --public-access-block-configuration \
        "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true" || {
        log_error "  S3 퍼블릭 액세스 차단 실패: ${b}"; return 1; }
    aws s3api put-bucket-ownership-controls --bucket "$b" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
        --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]' || {
        log_error "  S3 객체 소유권(BucketOwnerEnforced) 설정 실패: ${b}"; return 1; }
    encryption=$(jq -cn --arg key "${DAILY_REPORTING_KMS_KEY_ARN}" \
        '{Rules:[{ApplyServerSideEncryptionByDefault:{SSEAlgorithm:"aws:kms",KMSMasterKeyID:$key},BucketKeyEnabled:true}]}')
    aws s3api put-bucket-encryption --bucket "$b" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
        --server-side-encryption-configuration "${encryption}" || { log_error "  S3 기본 암호화(SSE-KMS) 설정 실패: ${b}"; return 1; }
    aws s3api put-bucket-versioning --bucket "$b" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
        --versioning-configuration Status=Enabled || { log_error "  S3 버전 관리 설정 실패: ${b}"; return 1; }
    policy=$(jq -cn --arg bucket "arn:aws:s3:::${b}" --arg key "${DAILY_REPORTING_KMS_KEY_ARN}" '{
        Version: "2012-10-17",
        Statement: [
          {Sid: "DenyInsecureTransport", Effect: "Deny", Principal: "*", Action: "s3:*",
           Resource: [$bucket, ($bucket + "/*")], Condition: {Bool: {"aws:SecureTransport": "false"}}},
          {Sid: "DenyNonKmsPut", Effect: "Deny", Principal: "*", Action: "s3:PutObject", Resource: ($bucket + "/*"),
           Condition: {StringNotEquals: {"s3:x-amz-server-side-encryption": "aws:kms"}}},
          {Sid: "DenyOtherKmsKey", Effect: "Deny", Principal: "*", Action: "s3:PutObject", Resource: ($bucket + "/*"),
           Condition: {StringNotEqualsIfExists: {"s3:x-amz-server-side-encryption-aws-kms-key-id": $key}}}
        ]}')
    aws s3api put-bucket-policy --bucket "$b" --expected-bucket-owner "$AWS_ACCOUNT_ID" --policy "${policy}" || {
        log_error "  S3 버킷 정책(TLS·SSE-KMS 강제) 설정 실패: ${b}"; return 1; }
}

_daily_reporting_topic() {
    local arn="arn:aws:sns:${AWS_REGION}:${AWS_ACCOUNT_ID}:${DAILY_REPORTING_TOPIC_NAME}" out tags
    if out=$(aws sns get-topic-attributes --topic-arn "$arn" --region "$AWS_REGION" --output json 2>&1); then
        tags=$(aws sns list-tags-for-resource --resource-arn "$arn" --region "$AWS_REGION" --output json 2>&1) || tags=""
        _daily_reporting_owned "${tags}" || {
            log_error "  SNS 토픽 ${arn} 이 이미 있으나 이 설치 소유 태그가 없습니다. 재사용하지 않습니다."; return 1; }
        if [[ -z "$(printf '%s' "${out}" | jq -r '.Attributes.KmsMasterKeyId // ""')" ]]; then
            aws sns set-topic-attributes --topic-arn "$arn" --attribute-name KmsMasterKeyId \
                --attribute-value alias/aws/sns --region "$AWS_REGION" || {
                log_error "  기본 보고 토픽 암호화(alias/aws/sns) 설정 실패: ${arn}"; return 1; }
        fi
    elif printf '%s' "${out}" | grep -q 'NotFound'; then
        aws sns create-topic --name "${DAILY_REPORTING_TOPIC_NAME}" --region "$AWS_REGION" \
            --attributes KmsMasterKeyId=alias/aws/sns \
            --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" \
                   "Key=Component,Value=daily-reporting" \
            --query 'TopicArn' --output text >/dev/null || { log_error "  기본 보고 토픽 생성 실패: ${arn}"; return 1; }
        log_detail "  기본 보고 토픽 생성: ${arn} (구독은 중앙 콘솔 일일 보고 화면에서 추가)"
    else
        log_error "  SNS 토픽 확인 실패: ${out:0:300}"
        return 1
    fi
    DAILY_REPORTING_TOPIC_ARN="$arn"
}

_daily_reporting_iam() {
    local oidc_provider out trust_file="${SCRIPT_DIR}/.generated/daily-reporting-trust-policy.json"
    local policy_file="${SCRIPT_DIR}/.generated/daily-reporting-policy.json"
    local pol_arn="arn:aws:iam::${AWS_ACCOUNT_ID}:policy/${DAILY_REPORTING_POLICY_NAME}" current default versions
    oidc_provider=$(aws eks describe-cluster --name "$EKS_CLUSTER_NAME" --region "$AWS_REGION" \
        --query 'cluster.identity.oidc.issuer' --output text 2>/dev/null | sed 's|https://||')
    if [ -z "${oidc_provider}" ] || [ "${oidc_provider}" = "None" ]; then
        log_error "  OIDC provider 조회 실패(${EKS_CLUSTER_NAME}). IRSA 구성 불가."
        return 1
    fi
    jq -n --arg provider "arn:aws:iam::${AWS_ACCOUNT_ID}:oidc-provider/${oidc_provider}" \
        --arg sub_key "${oidc_provider}:sub" --arg aud_key "${oidc_provider}:aud" \
        --arg sub "system:serviceaccount:${NAMESPACE}:${DAILY_REPORTING_NAME}" '{
        Version: "2012-10-17",
        Statement: [{Effect: "Allow", Principal: {Federated: $provider}, Action: "sts:AssumeRoleWithWebIdentity",
                     Condition: {StringEquals: {($sub_key): $sub, ($aud_key): "sts.amazonaws.com"}}}]}' > "${trust_file}"
    if out=$(aws iam get-role --role-name "${DAILY_REPORTING_ROLE_NAME}" --output json 2>&1); then
        _daily_reporting_owned "$(printf '%s' "${out}" | jq -c '.Role.Tags // []')" || {
            log_error "  IAM 역할 ${DAILY_REPORTING_ROLE_NAME} 이 다른 설치 소유입니다(태그 불일치)."; return 1; }
        aws iam update-assume-role-policy --role-name "${DAILY_REPORTING_ROLE_NAME}" \
            --policy-document "file://${trust_file}" || { log_error "  IAM 신뢰 정책 갱신 실패: ${DAILY_REPORTING_ROLE_NAME}"; return 1; }
    elif printf '%s' "${out}" | grep -q 'NoSuchEntity'; then
        aws iam create-role --role-name "${DAILY_REPORTING_ROLE_NAME}" \
            --assume-role-policy-document "file://${trust_file}" \
            --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" \
                   "Key=Component,Value=daily-reporting" --output json >/dev/null || {
            log_error "  IAM 역할 생성 실패: ${DAILY_REPORTING_ROLE_NAME}"; return 1; }
    else
        log_error "  IAM 역할 확인 실패: ${out:0:300}"
        return 1
    fi
    python3 "${DAILY_REPORTING_HELPER}" policy --project "$PROJECT_NAME" --account "$AWS_ACCOUNT_ID" \
        --region "$AWS_REGION" --cluster "$EKS_CLUSTER_NAME" --bucket "${DAILY_REPORTING_BUCKET}" \
        --kms-key-arn "${DAILY_REPORTING_KMS_KEY_ARN}" --config "$CONFIG_FILE" > "${policy_file}" || {
        log_error "  수집기 IAM 정책 렌더링 실패(ai-agent/daily/reporting-iam-policy.json)"; return 1; }
    if out=$(aws iam get-policy --policy-arn "${pol_arn}" --output json 2>&1); then
        _daily_reporting_owned "$(printf '%s' "${out}" | jq -c '.Policy.Tags // []')" || {
            log_error "  IAM 정책 ${DAILY_REPORTING_POLICY_NAME} 이 다른 설치 소유입니다(태그 불일치)."; return 1; }
        default=$(printf '%s' "${out}" | jq -r '.Policy.DefaultVersionId')
        current=$(aws iam get-policy-version --policy-arn "${pol_arn}" --version-id "${default}" \
            --query 'PolicyVersion.Document' --output json) || { log_error "  IAM 정책 현재 버전 조회 실패"; return 1; }
        if [[ "$(printf '%s' "${current}" | jq -cS .)" != "$(jq -cS . "${policy_file}")" ]]; then
            versions=$(aws iam list-policy-versions --policy-arn "${pol_arn}" --output json) || {
                log_error "  IAM 정책 버전 목록 조회 실패"; return 1; }
            if [[ "$(printf '%s' "${versions}" | jq '.Versions | length')" -ge 5 ]]; then
                aws iam delete-policy-version --policy-arn "${pol_arn}" --version-id "$(printf '%s' "${versions}" \
                    | jq -r '[.Versions[] | select(.IsDefaultVersion | not)] | sort_by(.CreateDate) | .[0].VersionId')" || {
                    log_error "  오래된 IAM 정책 버전 삭제 실패(버전 5개 한도)"; return 1; }
            fi
            aws iam create-policy-version --policy-arn "${pol_arn}" --policy-document "file://${policy_file}" \
                --set-as-default --output json >/dev/null || { log_error "  IAM 정책 갱신 실패: ${pol_arn}"; return 1; }
            log_detail "  수집기 IAM 정책 갱신: ${pol_arn}"
        fi
    elif printf '%s' "${out}" | grep -q 'NoSuchEntity'; then
        aws iam create-policy --policy-name "${DAILY_REPORTING_POLICY_NAME}" --policy-document "file://${policy_file}" \
            --tags "Key=Project,Value=${PROJECT_NAME}" "Key=ManagedBy,Value=db-monitoring-platform" \
                   "Key=Component,Value=daily-reporting" --output json >/dev/null || {
            log_error "  IAM 정책 생성 실패: ${DAILY_REPORTING_POLICY_NAME}"; return 1; }
    else
        log_error "  IAM 정책 확인 실패: ${out:0:300}"
        return 1
    fi
    aws iam attach-role-policy --role-name "${DAILY_REPORTING_ROLE_NAME}" --policy-arn "${pol_arn}" || {
        log_error "  IAM 정책 연결 실패: ${DAILY_REPORTING_ROLE_NAME} / ${pol_arn}"; return 1; }
    DAILY_REPORTING_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/${DAILY_REPORTING_ROLE_NAME}"
    log_detail "  수집기 IAM 역할: ${DAILY_REPORTING_ROLE_ARN}"
}

_daily_reporting_mib() {
    case "$1" in
        *Gi) [[ "${1%Gi}" =~ ^[0-9]+$ ]] && { echo "$(( 10#${1%Gi} * 1024 ))"; return; } ;;
        *Mi) [[ "${1%Mi}" =~ ^[0-9]+$ ]] && { echo "$(( 10#${1%Mi} ))"; return; } ;;
    esac
    echo "$1"
}

# 상태 PVC 는 있으면 다시 적용하지 않는다: 수집 기록을 보존하고, StorageClass 변경·축소처럼 Kubernetes 가 거부하는
# 변경으로 재배포가 멈추지 않게 한다. 요청값이 달라도 경고만 하고 늘리기도 사람이 직접 한다.
_daily_reporting_pvc() {
    local pvc="${DAILY_REPORTING_NAME}-state" out class size
    if out=$(kubectl get pvc "${pvc}" -n "${NAMESPACE}" -o json 2>&1); then
        class=$(printf '%s' "${out}" | jq -r '.spec.storageClassName // ""')
        size=$(printf '%s' "${out}" | jq -r '.spec.resources.requests.storage // ""')
        DAILY_REPORTING_PVC_EXISTS=true
        # 기존 PVC 는 apply 에서 빠지므로 라벨도 다시 붙지 않는다. cleanup.sh 의 PVC 보호는 이 라벨로 고른다.
        if [[ "$(printf '%s' "${out}" | jq -r '.metadata.labels.app // ""')" != "${DAILY_REPORTING_NAME}" ]]; then
            log_warn "  상태 PVC ${pvc} 에 app=${DAILY_REPORTING_NAME} 라벨이 없어 cleanup.sh 의 상태 PVC 보호에서 빠집니다(정리가 멈추지 않고 PVC 와 수집 기록을 지움). 이 설치의 PVC 가 맞으면 직접 라벨을 붙이세요: kubectl label pvc ${pvc} -n ${NAMESPACE} app=${DAILY_REPORTING_NAME}. 설치기는 라벨을 자동으로 붙이지 않습니다."
        fi
        if [[ "${class}" != "${DAILY_REPORTING_STORAGE_CLASS}" ||
              "$(_daily_reporting_mib "${size}")" != "$(_daily_reporting_mib "${DAILY_REPORTING_STATE_SIZE}")" ]]; then
            log_warn "  상태 PVC ${pvc} 가 이미 있어 그대로 둡니다(수집 기록 보존). 현재 storage_class=${class}, state_size=${size} 이고 설정값은 ${DAILY_REPORTING_STORAGE_CLASS}, ${DAILY_REPORTING_STATE_SIZE} 입니다. 설치기는 PVC 를 바꾸거나 늘리지 않습니다."
            log_warn "  늘리려면 StorageClass ${class} 의 allowVolumeExpansion 을 확인하고 직접: kubectl patch pvc ${pvc} -n ${NAMESPACE} -p '{\"spec\":{\"resources\":{\"requests\":{\"storage\":\"${DAILY_REPORTING_STATE_SIZE}\"}}}}'. StorageClass 와 축소는 Kubernetes 가 바꾸지 못하므로 새 PVC 로 옮길지는 사람이 판단합니다."
        else
            log_detail "  상태 PVC ${pvc} 가 있어 그대로 둡니다(수집 기록 보존)."
        fi
    elif printf '%s' "${out}" | grep -qiE 'NotFound|not found'; then
        DAILY_REPORTING_PVC_EXISTS=false
        log_detail "  상태 PVC ${pvc} 를 만듭니다(storage_class=${DAILY_REPORTING_STORAGE_CLASS}, state_size=${DAILY_REPORTING_STATE_SIZE})."
    else
        log_error "  상태 PVC 조회 실패(권한/통신 오류 추정): ${out:0:300}"
        return 1
    fi
}

# 콘솔이 게시한 설정을 보존한다: ConfigMap 이 이미 있으면 매니페스트에서 빼고 적용한다.
_daily_reporting_apply() {
    local manifest="${SCRIPT_DIR}/.generated/daily-reporting-manifest.yaml" out
    local -a render=(python3 "${DAILY_REPORTING_AGENT_DIR}/setup/render-daily-reporting.py"
        --config-dir "${DAILY_REPORTING_AGENT_DIR}/config" --image "${DAILY_REPORTING_IMAGE}"
        --role-arn "${DAILY_REPORTING_ROLE_ARN}" --namespace "${NAMESPACE}"
        --storage-class "${DAILY_REPORTING_STORAGE_CLASS}" --state-size "${DAILY_REPORTING_STATE_SIZE}"
        --region "$AWS_REGION" --allow-disabled)
    if out=$(kubectl get configmap "${DAILY_REPORTING_NAME}-config" -n "${NAMESPACE}" -o name 2>&1); then
        render+=(--without-configmap)
        log_detail "  ConfigMap ${DAILY_REPORTING_NAME}-config 이 있어 내용을 보존합니다(중앙 콘솔 게시본)."
    elif printf '%s' "${out}" | grep -qiE 'NotFound|not found'; then
        log_detail "  ConfigMap ${DAILY_REPORTING_NAME}-config 이 없어 저장소 기본값(enabled:false)으로 만듭니다."
    else
        log_error "  ConfigMap 조회 실패(권한/통신 오류 추정): ${out:0:300}"
        return 1
    fi
    _daily_reporting_pvc || return 1
    if [[ "${DAILY_REPORTING_PVC_EXISTS}" == true ]]; then
        render+=(--without-pvc)
    fi
    "${render[@]}" > "${manifest}" || { log_error "  수집기 매니페스트 렌더링 실패"; return 1; }
    kubectl apply -f "${manifest}" || { log_error "  수집기 매니페스트 적용 실패: ${manifest}"; return 1; }
    # 앞선 실패·disabled 배포가 replicas 0 으로 둔 경우를 되돌린다.
    kubectl scale deployment "${DAILY_REPORTING_NAME}" -n "${NAMESPACE}" --replicas=1 >/dev/null || {
        log_error "  Deployment ${DAILY_REPORTING_NAME} replicas 1 조정 실패"; return 1; }
}

_daily_reporting_verify() {
    local out
    kubectl rollout status deployment "${DAILY_REPORTING_NAME}" -n "${NAMESPACE}" --timeout=300s || {
        log_error "  rollout·readiness 시간 초과. 상태 PVC(${DAILY_REPORTING_NAME}-state)의 StorageClass ${DAILY_REPORTING_STORAGE_CLASS}·이미지 pull·IRSA 를 확인하세요: kubectl describe pod -n ${NAMESPACE} -l app=${DAILY_REPORTING_NAME}"
        return 1; }
    if ! out=$(kubectl exec -n "${NAMESPACE}" "deployment/${DAILY_REPORTING_NAME}" -c reporting -- \
            python3 -m daily.reporting_service validate --config /config 2>&1); then
        printf '%s\n' "${out}" | head -40
        log_error "  파드 안 설정 검증(daily.reporting_service validate) 실패"
        return 1
    fi
    out=$(kubectl exec -n "${NAMESPACE}" "deployment/${DAILY_REPORTING_NAME}" -c reporting -- \
        cat /state/runner-status.json 2>/dev/null || true)
    DAILY_REPORTING_RUNNER_STATE=$(printf '%s' "${out}" | jq -r '.state // "unknown"' 2>/dev/null || echo unknown)
    log_detail "  수집기 상태: ${DAILY_REPORTING_RUNNER_STATE} ($(printf '%s' "${out}" | jq -r '.reason // ""' 2>/dev/null || true))"
}

deploy_daily_reporting() {
    _daily_reporting_names
    DAILY_REPORTING_SUMMARY="disabled"
    if [[ "${DAILY_REPORTING_ENABLED:-false}" != "true" ]]; then
        _daily_reporting_disable
        return
    fi
    log_step "Daily reporting collector / 일일 파라미터·스키마 변경 보고 수집기 배포"
    if [[ "${NAMESPACE}" != "db-monitoring" ]]; then
        log_error "일일 보고 수집기는 네임스페이스 db-monitoring 에서만 지원합니다(현재 ${NAMESPACE})."
        return 1
    fi
    if [[ ! -f "${DAILY_REPORTING_HELPER}" || ! -f "${DAILY_REPORTING_AGENT_DIR}/setup/render-daily-reporting.py" ]]; then
        log_error "일일 보고 설치 도구가 없습니다: ${DAILY_REPORTING_AGENT_DIR}/setup (저장소 루트 ai-agent/ 가 함께 있어야 합니다)"
        return 1
    fi
    _daily_reporting_image || { _daily_reporting_fail "이미지 확인"; return 1; }
    _daily_reporting_kms || { _daily_reporting_fail "KMS 키"; return 1; }
    _daily_reporting_bucket || { _daily_reporting_fail "S3 버킷"; return 1; }
    _daily_reporting_topic || { _daily_reporting_fail "기본 보고 토픽"; return 1; }
    _daily_reporting_iam || { _daily_reporting_fail "IAM 역할·정책"; return 1; }
    _daily_reporting_apply || { _daily_reporting_fail "매니페스트 적용"; return 1; }
    _daily_reporting_verify || { _daily_reporting_fail "rollout·파드 안 검증"; return 1; }
    python3 "${DAILY_REPORTING_HELPER}" binding --project "$PROJECT_NAME" --account "$AWS_ACCOUNT_ID" \
        --region "$AWS_REGION" --cluster "$EKS_CLUSTER_NAME" --namespace "${NAMESPACE}" --enabled true \
        --image "${DAILY_REPORTING_IMAGE}" --kms-key-arn "${DAILY_REPORTING_KMS_KEY_ARN}" \
        --config "$CONFIG_FILE" --out "${DAILY_REPORTING_BINDING}" >/dev/null || {
        _daily_reporting_fail "바인딩 기록(${DAILY_REPORTING_BINDING})"; return 1; }
    DAILY_REPORTING_SUMMARY="enabled (수집기 ${DAILY_REPORTING_RUNNER_STATE:-unknown})"
    log_info "일일 보고 수집기 배포 완료. 수집 대상·수신 그룹은 중앙 콘솔 일일 보고 화면에서 정하고 [운영 반영]하세요."
    log_info "   첫 수집은 기준선이라 메일이 없고, 다음 날짜 수집부터 변경 보고 메일이 갑니다."
}

# =============================================================================
# Grafana Dashboard Provisioning / Grafana 대시보드 프로비저닝
# =============================================================================
deploy_grafana_dashboards() {
    log_step "Deploying Grafana dashboards via API / Grafana 대시보드 API 자동 임포트 중..."

    if [[ "$AMG_SKIP" == "true" || -z "${AMG_WORKSPACE_ID:-}" ]]; then
        log_error "선택한 AMG가 준비되지 않아 대시보드를 설치할 수 없습니다."
        return 1
    fi

    # 대시보드 JSON 디렉토리 (repo 내 grafana/dashboards + dashboards 둘 다 지원)
    local dash_dirs=("${SCRIPT_DIR}/grafana/dashboards" "${SCRIPT_DIR}/dashboards")
    local found_any=false

    # A2: 대시보드 임포트 전용 SA 토큰 발급 (configure_amg_datasource에서 만든 SA 재사용)
    local token="" token_id="" token_json=""
    if [[ -n "${GRAFANA_SA_ID:-}" ]]; then
        token_json=$(aws grafana create-workspace-service-account-token \
            --workspace-id "$AMG_WORKSPACE_ID" --service-account-id "$GRAFANA_SA_ID" \
            --name "dashboard-deploy-$(date +%s)-${RANDOM}" --seconds-to-live 900 \
            --region "$AWS_REGION" --output json 2>/dev/null) || true
        token=$(printf '%s' "$token_json" | jq -r '.serviceAccountToken.key // empty')
        token_id=$(printf '%s' "$token_json" | jq -r '.serviceAccountToken.id // empty')
    fi
    if [[ -z "$token" || -z "$token_id" ]]; then
        log_error "Grafana SA token 발급 실패 — 대시보드 설치를 완료하지 못했습니다."
        return 1
    fi

    local imported=0 failed=0
    for dash_dir in "${dash_dirs[@]}"; do
        [[ -d "$dash_dir" ]] || continue
        for dash_file in "$dash_dir"/*.json; do
            [[ -f "$dash_file" ]] || continue
            found_any=true
            local dash_title
            dash_title=$(jq -r '.title // "Untitled"' "$dash_file" 2>/dev/null)
            log_detail "Importing dashboard: ${dash_title}"
            # 래핑: {dashboard:{..., id:null}, overwrite:true, folderId:0}
            local payload
            # AUDIT M02: ${DS_PROMETHEUS} placeholder 를 실제 datasource UID 로 치환해 전송
            payload=$(sed "s/\${DS_PROMETHEUS}/${GRAFANA_DS_UID:-aiops-amp}/g" "$dash_file" | localize_dashboard "$dash_dir" | \
                jq -c '{dashboard: ((if has("dashboard") then .dashboard else . end) + {id: null}), overwrite: true, folderId: 0}' 2>/dev/null)
            local status
            status=$(curl -s -o /dev/null -w "%{http_code}" -X POST \
                "https://${AMG_ENDPOINT}/api/dashboards/db" \
                -H "Authorization: Bearer ${token}" \
                -H "Content-Type: application/json" \
                -d "$payload" 2>/dev/null) || true
            if [[ "$status" == "200" ]]; then
                imported=$((imported + 1))
            else
                log_error "Failed to import ${dash_title} (HTTP ${status})"
                failed=$((failed + 1))
            fi
        done
    done

    aws grafana delete-workspace-service-account-token \
        --workspace-id "$AMG_WORKSPACE_ID" --service-account-id "$GRAFANA_SA_ID" \
        --token-id "$token_id" --region "$AWS_REGION" >/dev/null 2>&1 || \
        log_warn "사용한 Grafana 임시 token 정리를 확인하세요 (15분 후 만료)."
    if [[ "$found_any" == "false" ]]; then
        log_error "No dashboard JSON files found in grafana/dashboards or dashboards/"
        return 1
    elif [[ "$failed" -gt 0 ]]; then
        log_error "대시보드 ${failed}개 설치 실패 (${imported}개 완료). 오류를 확인한 뒤 다시 배포하세요."
        return 1
    else
        log_info "Dashboards imported: ${imported} / 대시보드 임포트 완료: ${imported}개"
    fi
}

# =============================================================================
# Deployment Summary / 배포 요약

# =============================================================================
# Pipeline verification (AUDIT I18) — "배포 성공"과 "수집 정상"을 구분
#   Prometheus 에 직접 질의해 target up / remote_write 실패 / 엔진별 핵심 지표 존재를 확인한다.
#   결과를 요약에 표시하고 필수 수집 검증 실패 시 작업을 실패로 종료한다.
# =============================================================================
verify_exporter_pod_metrics() {
    # Check every ready exporter replica. One healthy DB must not hide a
    # different DB with no series, and old Pod series must not satisfy HA.
    local rows kind exporter_pod db metric selected count expected=0 engine n
    for engine in aurora_mysql aurora_postgresql rds_sqlserver rds_oracle elasticache_redis; do
        n=$(yq ".databases.${engine} | length // 0" "$CONFIG_FILE")
        expected=$((expected + n))
    done
    # DynamoDB-only configurations have a CloudWatch exporter, not DB pods.
    [[ "$expected" -gt 0 ]] || return 0
    # 자동 발견이 붙인 수집기(managed-by=auto-discovery)는 이 배포가 정한 대상이 아니다: 접속하지 못해도 경고로만 남긴다.
    #   계정의 다른 DB 하나가 닿지 않는다고 모든 배포가 실패하면 안 된다 (2026-12-05 실환경).
    local attempt missing_count owner found_count
    local -a missing found
    for attempt in 1 2 3 4 5 6 7; do
    missing=(); missing_count=0; found=(); found_count=0
    if ! rows=$(kubectl get pods -n "$NAMESPACE" -l component=database-exporter -o json | \
        jq -er '.items | if length == 0 then error("no exporter pods") else .[] end |
        select(.metadata.deletionTimestamp == null) |
        [.metadata.labels["exporter-type"], .metadata.name, .metadata.labels["db-instance"],
         (.metadata.labels["managed-by"] // "-")] | @tsv'); then
        VERIFY_RESULTS+=("❌ 수집기 목록 조회 실패")
        VERIFY_FAILED=true
        return 0
    fi
    while IFS=$'\t' read -r kind exporter_pod db owner; do
        case "$kind" in
            mysql) metric=mysql_up;;
            postgresql) metric=pg_up;;
            sqlserver) metric=mssql_up;;
            redis) metric=redis_up;;
            oracle) metric=oracledb_up;;
            *) continue;;
        esac
        selected="${metric}{pod=\"${exporter_pod}\"}"
        count=$(_pq "count by (pod) ((${selected} == 1) and ((time() - timestamp(${selected})) < 300))")
        if [[ "$count" != 1 ]]; then
            if [[ "$owner" == "auto-discovery" ]]; then
                found+=("⚠️ ${db}: 자동 발견 수집기 ${exporter_pod}의 정상·최신 ${metric} 없음 (배포 결과에는 넣지 않음)")
                found_count=$((found_count + 1))
            else
                missing+=("❌ ${db}: ${exporter_pod}의 정상·최신 ${metric} 없음")
                missing_count=$((missing_count + 1))
            fi
        fi
    done <<< "$rows"
    [[ $((missing_count + found_count)) -gt 0 ]] || return 0
    # A scheduled config sync can replace a Pod after the readiness check.
    # Re-read the current replicas and allow their first scrape to arrive.
    [[ "$attempt" == 7 ]] || sleep 10
    done
    if [[ "$found_count" -gt 0 ]]; then
        VERIFY_RESULTS+=("${found[@]}")
        VERIFY_DISCOVERED_WARNINGS=$(( ${VERIFY_DISCOVERED_WARNINGS:-0} + found_count ))
    fi
    [[ "$missing_count" -gt 0 ]] || return 0
    VERIFY_RESULTS+=("${missing[@]}")
    VERIFY_FAILED=true
}

# 준비되지 않은 수집기 컨테이너의 마지막 오류 줄을 검증 결과에 붙인다.
# 접속 문자열의 계정·암호는 가린다. 조회만 한다.
explain_unready_collectors() {
    local pod container why log seen_conn=false seen_auth=false seen_net=false
    while IFS=$'\t' read -r pod container why; do
        [[ -n "$pod" ]] || continue
        log=""
        if [[ -n "$container" && "$container" != "-" ]]; then
            log=$(kubectl logs -n "$NAMESPACE" "$pod" -c "$container" --tail=60 2>/dev/null \
                | grep -iE 'error|denied|refused|timeout|timed out|exceeded|no route|unreachable' | tail -1 \
                | sed -E 's#://[^@/[:space:]]+@#://***@#g; s/(password|passwd|pwd)=[^[:space:]&;]+/\1=***/g' \
                | cut -c1-260 || true)
        fi
        VERIFY_RESULTS+=("   · ${pod} / ${container}: ${why}${log:+ — ${log}}")
        case "$log" in
            *max_user_connections*|*"Too many connections"*|*"too many connections"*|*"too many clients"*) seen_conn=true;;
            *"Access denied"*|*"password authentication failed"*|*"Login failed"*) seen_auth=true;;
            *"i/o timeout"*|*"connection refused"*|*"no route"*|*"timed out"*|*unreachable*) seen_net=true;;
        esac
    done < <(kubectl get pods -n "$NAMESPACE" -l component=database-exporter -o json 2>/dev/null \
        | jq -r '.items[] | .metadata.name as $p
                 | if ((.status.containerStatuses // []) | length) == 0
                   then [$p, "-", (((.status.conditions // []) | map(select(.status == "False") | .reason) | first) // (.status.phase // "Unknown"))]
                   else ((.status.containerStatuses[] | select(.ready != true))
                         | [$p, .name, (.state.waiting.reason // .state.terminated.reason // "준비 안 됨 (readiness 실패)")])
                   end | @tsv' 2>/dev/null | head -8)
    if $seen_conn; then
        VERIFY_RESULTS+=("   원인: 모니터링 계정의 동시 접속 한도를 넘었습니다. 같은 계정을 쓰는 다른 설치나 도구가 있는지 확인하고,")
        VERIFY_RESULTS+=("         '모니터링 계정 만들기'에서 이 설치 전용 계정을 만들어 암호 비밀을 바꾼 뒤 다시 배포하세요.")
    fi
    if $seen_auth; then
        VERIFY_RESULTS+=("   원인: DB 가 계정 또는 암호를 거부했습니다. 마법사 3단계의 모니터링 계정과 암호 비밀을 확인하세요.")
    fi
    if $seen_net; then
        VERIFY_RESULTS+=("   원인: 수집기가 DB 에 닿지 못했습니다. 마법사 4단계의 DB 보안 그룹과 VPC 피어링을 확인하세요.")
    fi
    return 0
}

# 중앙 동기화 CronJob(custom-metrics-propagate)은 수집기 Deployment 를 잠시 pause 한 채 이미지·env 를 바꾼다.
# 그 사이의 `rollout restart` 는 "can't restart paused deployment" 로 실패하므로, pause 가 풀리기를 기다렸다가
# 다시 시도한다. 배포는 끝났는데 검증만 실패로 끝나는 것을 막는다.
paused_collectors() {
    kubectl get deployment -n "$NAMESPACE" -l app.kubernetes.io/part-of=db-monitoring \
        -o jsonpath='{range .items[?(@.spec.paused==true)]}{.metadata.name}{" "}{end}' 2>/dev/null || true
}

restart_collectors() {
    local attempt waited paused
    for attempt in 1 2 3; do
        waited=0
        while paused=$(paused_collectors); [[ -n "${paused// /}" ]] && (( waited < 120 )); do
            (( waited == 0 )) && log_info "중앙 동기화가 수집기를 갱신하는 중입니다 (${paused% }). 끝나기를 기다립니다."
            sleep 5; waited=$(( waited + 5 ))
        done
        if kubectl rollout restart deployment -n "$NAMESPACE" -l app.kubernetes.io/part-of=db-monitoring; then
            return 0
        fi
        log_warn "수집기 재시작 실패 (${attempt}/3). 잠시 뒤 다시 시도합니다."
        sleep 10
    done
    return 1
}

verify_pipeline() {
    log_step "Verifying data pipeline / 수집 경로 검증 중..."
    VERIFY_RESULTS=()
    VERIFY_FAILED=false
    VERIFY_DISCOVERED_WARNINGS=0
    rm -f "${SCRIPT_DIR:-.}/.generated/discovered-collector-warnings" 2>/dev/null || true
    # Mounted ConfigMap/Secret updates do not reload every exporter or clear
    # cached query results. Roll the collectors after applying configuration,
    # including same-settings redeploys, then verify the current replicas.
    if ! restart_collectors || \
       ! kubectl rollout status deployment -n "$NAMESPACE" \
        -l app.kubernetes.io/part-of=db-monitoring --timeout=300s; then
        VERIFY_RESULTS+=("❌ 수집기 준비 실패 — Pod 상태·이벤트·로그를 확인하세요")
        explain_unready_collectors
        VERIFY_FAILED=true
        return 0
    fi
    local pod
    pod=$(kubectl get pods -n "$NAMESPACE" -l app.kubernetes.io/name=prometheus,app.kubernetes.io/component=server \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
    if [[ -z "$pod" ]]; then
        VERIFY_RESULTS+=("❌ Prometheus server Pod 없음"); VERIFY_FAILED=true; return 0
    fi
    _pq() {  # instant query → 결과 개수
        kubectl exec -n "$NAMESPACE" "$pod" -c prometheus-server -- \
            wget -qO- "http://localhost:9090/api/v1/query?query=$(printf '%s' "$1" | jq -sRr @uri)" 2>/dev/null \
            | jq -r '.data.result | length' 2>/dev/null || echo "?"
    }
    # A rollout can leave a failed old-Pod series in Prometheus briefly.
    # Check the live target inventory and current Pods, then require fresh
    # engine metrics for every current replica below.
    local scrape_log line
    scrape_log=$(mktemp)
    if python3 "${SCRIPT_DIR}/scripts/verify-scrape-targets.py" \
        --namespace "$NAMESPACE" --pod "$pod" | tee "$scrape_log"; then
        VERIFY_RESULTS+=("✅ 현재 scrape target·DB 연결 정상")
        # 자동 발견 수집기의 접속 실패는 이 스크립트가 "⚠️" 줄로 알려 준다 (배포는 실패로 두지 않는다)
        while IFS= read -r line; do
            if [[ "$line" == "⚠️ "* ]]; then
                VERIFY_RESULTS+=("$line")
                VERIFY_DISCOVERED_WARNINGS=$(( ${VERIFY_DISCOVERED_WARNINGS:-0} + 1 ))
            fi
        done < "$scrape_log"
        rm -f "$scrape_log"
    else
        rm -f "$scrape_log"
        VERIFY_RESULTS+=("❌ 현재 scrape target 또는 DB 연결 실패 — 위 대상별 결과를 확인하세요")
        VERIFY_FAILED=true
    fi
    local rw
    if [[ "$BACKEND" == "managed" ]]; then
        rw=$(_pq 'rate(prometheus_remote_storage_samples_failed_total[5m]) > 0')
        VERIFY_RESULTS+=("AMP remote_write 실패 큐: ${rw}개 (0 이어야 정상)")
        [[ "$rw" == "0" ]] || VERIFY_FAILED=true
    fi
    if [[ "${AMP_MIRROR_ENABLED:-false}" == "true" ]]; then
        # AMP-MIRROR-1: 미러 전송 실패(권한·워크스페이스 오류)는 배포 실패로 본다. 전송량은 참고로만 표시한다.
        rw=$(_pq 'rate(prometheus_remote_storage_samples_failed_total[5m]) > 0')
        VERIFY_RESULTS+=("AMP 미러(${AMP_WORKSPACE_ID}) remote_write 실패 큐: ${rw}개 (0 이어야 정상)")
        [[ "$rw" == "0" ]] || VERIFY_FAILED=true
        rw=$(_pq 'prometheus_remote_storage_samples_total > 0')
        if [[ "$rw" == "0" ]]; then
            VERIFY_RESULTS+=("⚠️ AMP 미러로 전송한 샘플이 아직 없습니다 — DB 지표가 수집된 뒤 몇 분 안에 전송됩니다")
        else
            VERIFY_RESULTS+=("AMP 미러 전송 중 (전송 큐 ${rw}개)")
        fi
    fi
    verify_exporter_pod_metrics
    local m
    for m in "mysql:mysql_global_status_threads_connected" "mysql-custom:mysql_rt_global_counters_threads_running" \
             "postgresql:pg_up" "postgresql-custom:pg_rt_sessions_summary_active_sessions" \
             "sqlserver:mssql_up" "sqlserver-custom:sqlserver_rt_page_life_expectancy_cntr_value" \
             "oracle:oracledb_up" "redis:redis_up" "dynamodb:aws_dynamodb_consumed_read_capacity_units_sum"; do
        local label q cnt key
        label="${m%%:*}"; q="${m#*:}"; key="${label%%-*}"
        case "$key" in
            mysql) [[ $(yq '.databases.aurora_mysql | length' "$CONFIG_FILE") -gt 0 ]] || continue;;
            postgresql) [[ $(yq '.databases.aurora_postgresql | length' "$CONFIG_FILE") -gt 0 ]] || continue;;
            sqlserver) [[ $(yq '.databases.rds_sqlserver | length' "$CONFIG_FILE") -gt 0 ]] || continue;;
            oracle) [[ $(yq '.databases.rds_oracle | length // 0' "$CONFIG_FILE") -gt 0 ]] || continue;;
            redis) [[ $(yq '.databases.elasticache_redis | length' "$CONFIG_FILE") -gt 0 ]] || continue;;
            dynamodb) [[ $(yq '.databases.dynamodb | length' "$CONFIG_FILE") -gt 0 ]] || continue;;
        esac
        cnt=$(_pq "$q")
        # R3: 시계열 개수만으로 판정하지 않음 — 최근 5분 내 갱신된 것만 신선한 데이터로 인정
        local fresh
        fresh=$(_pq "(time() - timestamp(${q})) < 300")
        if [[ "$label" != *-custom ]] && { [[ ! "$cnt" =~ ^[1-9] ]] || [[ "$fresh" != "$cnt" ]]; }; then
            VERIFY_FAILED=true
        fi
        if [[ "$cnt" =~ ^[1-9] && "$fresh" != "$cnt" ]]; then
            VERIFY_RESULTS+=("⚠️ ${label}: ${q} ${cnt} series 중 최근 5분 갱신 ${fresh} — 일부 대상 수집 정지/지연")
        elif [[ "$cnt" =~ ^[1-9] ]]; then VERIFY_RESULTS+=("✅ ${label}: ${q} (${cnt} series, 모두 최신)")
        else VERIFY_RESULTS+=("⚠️ ${label}: ${q} 없음 — 접속/권한/수집기 확인 (AI 근거에서 '미확인' 처리됨)"); fi
    done
}

# =============================================================================
print_summary() {
    echo ""
    echo -e "${CYAN}╔══════════════════════════════════════════════════════════════╗${NC}"
    echo -e "${CYAN}║         Deployment Result / 배포 결과                         ║${NC}"
    echo -e "${CYAN}╚══════════════════════════════════════════════════════════════╝${NC}"
    echo ""
    echo -e "${CYAN}Resources Created / 생성된 리소스:${NC}"
    echo -e "  EKS Cluster:    ${EKS_CLUSTER_NAME}"
    echo -e "  Backend:        ${BACKEND}"
    if [[ "$BACKEND" == "eks" ]]; then
        echo -e "  Prometheus:     EKS (보관 ${EKS_PROM_RETENTION}, PV ${EKS_PROM_STORAGE})"
        echo -e "  Grafana:        EKS (namespace ${NAMESPACE}, ClusterIP)"
        if [[ "${AMP_MIRROR_ENABLED:-false}" == "true" ]]; then
            echo -e "  AMP mirror:     ${AMP_WORKSPACE_ID} (별칭 ${AMP_WORKSPACE_NAME}, 범위 ${AMP_MIRROR_SCOPE}) — AI 스택 배포 화면의 AMP 워크스페이스로 이 값을 고르세요"
        fi
        echo -e "  Namespace:      ${NAMESPACE}"
        echo ""
        echo -e "${CYAN}Access / 접속 (외부 노출 없음 — 포트 포워딩):${NC}"
        echo -e "  Grafana:        kubectl -n ${NAMESPACE} port-forward svc/grafana 3000:80  → http://127.0.0.1:3000 (admin)"
        echo -e "  Grafana 암호:   kubectl -n ${NAMESPACE} get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d"
        echo -e "  Prometheus:     kubectl -n ${NAMESPACE} port-forward svc/prometheus-server 9090:80"
    else
    echo -e "  AMP Workspace:  ${AMP_WORKSPACE_ID}"
    echo -e "  AMG Workspace:  ${AMG_WORKSPACE_ID}"
    echo -e "  Namespace:      ${NAMESPACE}"
    echo ""
    echo -e "${CYAN}Endpoints / 엔드포인트:${NC}"
    echo -e "  Grafana:        https://${AMG_ENDPOINT}"
    echo -e "  AMP Remote Write: ${AMP_REMOTE_WRITE_URL}"
    fi
    echo -e "  Alerting:       ${ALERTING_ENABLED}"
    echo -e "  Daily report:   ${DAILY_REPORTING_SUMMARY:-disabled}"
    echo ""
    echo -e "${CYAN}Exporters Deployed / 배포된 익스포터:${NC}"
    echo -e "  MySQL:          $(yq '.databases.aurora_mysql | length' "$CONFIG_FILE") targets"
    echo -e "  PostgreSQL:     $(yq '.databases.aurora_postgresql | length' "$CONFIG_FILE") targets"
    echo -e "  SQL Server:     $(yq '.databases.rds_sqlserver | length' "$CONFIG_FILE") targets"
    echo -e "  Oracle:         $(yq '.databases.rds_oracle | length' "$CONFIG_FILE") targets"
    echo -e "  Redis:          $(yq '.databases.elasticache_redis | length' "$CONFIG_FILE") targets"
    echo -e "  DynamoDB:       $(yq '.databases.dynamodb | length' "$CONFIG_FILE") tables"
    echo ""
    echo -e "${CYAN}Next Steps / 다음 단계:${NC}"
    if [[ "$ALERTING_ENABLED" == "true" ]]; then
        echo -e "  이메일 수신자를 등록했다면 받은 편지함에서 SNS 구독을 확인하세요."
    fi
    echo -e "  Grafana에 접속해 설치된 대시보드의 DB·리전과 최신 지표를 확인하세요."
    echo -e "  설치 콘솔의 설치 현황에서 기본 설치와 애드온 상태를 확인하세요."
    echo ""
    echo -e "${YELLOW}Log file: ${LOG_FILE}${NC}"
    echo ""
    if [[ -n "${VERIFY_RESULTS+x}" && ${#VERIFY_RESULTS[@]} -gt 0 ]]; then
        echo ""
        echo "  ── 수집 경로 검증 (배포 성공 ≠ 수집 정상) ──"
        local r; for r in "${VERIFY_RESULTS[@]}"; do echo "   ${r}"; done
    fi
    # CloudWatch 저장 범위 안내는 CloudWatch 지표를 수집하는 설치에만 낸다. 수집을 끈 설치(콘솔 마법사의 기본값)에서는
    # 저장되는 시계열이 없어 해당 사항이 없고, 성공한 배포 로그의 마지막 줄이 뜻 모를 안내가 된다 (2026-12-05 워크샵 실습).
    local _cw_ddb
    _cw_ddb=$(yq '.databases.dynamodb | length' "$CONFIG_FILE" 2>/dev/null || echo 0)
    if [[ "${_cw_ddb:-0}" -gt 0 ]] || cloudwatch_exporter_expected; then
        echo ""
        echo "  CloudWatch scope 기본값 변경: 키가 없으면 declared (선언 리소스만 저장, 필터 적용 시 Describe/STS 조회 필요)."
        echo "  기존 계정 전체 저장은 account 명시: CLI YAML monitoring.cloudwatch.scope / 콘솔 draft monitoring.cloudwatch_scope."
        echo "  YACE 계정 전체 발견·API 조회 비용은 이 필터로 줄지 않습니다."
    fi
    if [[ -n "${CLOUDWATCH_SCOPE_WARNINGS+x}" && ${#CLOUDWATCH_SCOPE_WARNINGS[@]} -gt 0 ]]; then
        echo ""
        echo "  ── CloudWatch scope 미확인 대상 ──"
        local warning; for warning in "${CLOUDWATCH_SCOPE_WARNINGS[@]}"; do echo "   ${warning}"; done
    fi
}

# =============================================================================
# Main Execution / 메인 실행
# =============================================================================
# =============================================================================
# CENTRAL-SYNC: 엔진별 공통 배포 + 비동기 동기화 설치
#   중앙본: {engine}-exporter-params / -env / -custom-queries-{tier} (+PG/MSSQL 쿼리)
#   CronJob(custom-metrics-propagate)이 변경을 감지해 exporter에 배치 반영.
#   운영: scripts/central-sync.sh publish|set-env|set-image|status|rollback
# =============================================================================
setup_central_sync() {
    if [[ "${CENTRAL_SYNC_ENABLED:-true}" != "true" ]]; then
        log_info "Central sync disabled (CENTRAL_SYNC_ENABLED=false)"
        return 0
    fi
    log_step "Central sync (engine-wide config propagation) / 엔진별 공통배포 동기화 설치"
    if ! NAMESPACE="${NAMESPACE}" bash "${SCRIPT_DIR}/scripts/central-sync.sh" install; then
        log_error "central-sync 설치 실패 — 위 오류를 해결한 뒤 다시 배포하세요."
        return 1
    fi
}

main() {
    print_banner
    parse_args "$@"

    # Phase 1: Preparation / 준비 단계
    check_prerequisites
    load_config
    validate_config

    # AUDIT I10/I11: 메인 배포가 아직 연결하지 않는 옵션은 명시적으로 알림 (조용히 무시하지 않음)
    local _shard _sp
    _shard=$(yq '.monitoring.shard_count // 1' "$CONFIG_FILE" 2>/dev/null || echo 1)
    _sp=$(yq '.monitoring.secret_provider // "k8s_secret"' "$CONFIG_FILE" 2>/dev/null || echo k8s_secret)
    if [[ "$_shard" != "1" ]]; then
        log_warn "monitoring.shard_count=${_shard}: 메인 배포는 샤딩을 지원하지 않습니다 — 단일 Prometheus 로 배포됩니다 (prometheus/target-sharding.yaml 은 참고 템플릿, 미완성)"
    fi
    if [[ "$_sp" == "csi" ]]; then
        log_warn "monitoring.secret_provider=csi: 메인 배포는 CSI 마운트를 연결하지 않습니다 — Kubernetes Secret 로 배포됩니다 (infrastructure/secrets-store-csi.yaml 수동 적용 필요)"
    fi

    # .generated 디렉토리 보장 (--skip-eks 시에도 이후 단계가 파일을 쓰므로 필수)
    mkdir -p "${SCRIPT_DIR}/.generated"

    if [[ "$DRY_RUN" == "true" ]]; then
        log_info "Dry run complete. Configuration is valid. / 드라이런 완료. 설정이 유효합니다."
        exit 0
    fi

    # Phase 2: Infrastructure / 인프라 배포
    DBOPS_INSTALLER_DATA="${CONSOLE_DATA_DIR:-${SCRIPT_DIR}/.console}"
    [[ "$DBOPS_INSTALLER_DATA" == /* ]] || DBOPS_INSTALLER_DATA="${PWD}/${DBOPS_INSTALLER_DATA}"
    DBOPS_REDEPLOY_STATE=unbound
    DBOPS_REDEPLOY_HELPER=
    DBOPS_REDEPLOY_GENERATED=
    if [[ -e "${DBOPS_INSTALLER_DATA}/central-binding.json" || -L "${DBOPS_INSTALLER_DATA}/central-binding.json" || -n "${DBOPS_CENTRAL_WORKSPACE+x}" ]]; then
        if [[ -z "${DBOPS_CENTRAL_WORKSPACE:-}" || ! -f "${DBOPS_INSTALLER_DATA}/central-binding.json" || -L "${DBOPS_INSTALLER_DATA}/central-binding.json" ]]; then
            log_error "중앙 재배포 바인딩 표지·workspace 환경 불일치"
            return 1
        fi
        local _redeploy_release _redeploy_workspace
        if [[ ! -d "${SCRIPT_DIR}/.." || ! -d "${DBOPS_CENTRAL_WORKSPACE}" \
            || -L "${SCRIPT_DIR}" || -L "${DBOPS_CENTRAL_WORKSPACE}" ]]; then
            log_error "중앙 재배포 릴리스 또는 workspace 경로가 안전하지 않습니다"
            return 1
        fi
        _redeploy_release=$(cd -P -- "${SCRIPT_DIR}/.." && pwd) || return 1
        _redeploy_workspace=$(cd -P -- "${DBOPS_CENTRAL_WORKSPACE}" && pwd) || return 1
        if [[ "$_redeploy_release" == "$_redeploy_workspace" \
            || "$_redeploy_release/" == "$_redeploy_workspace/"* \
            || "$_redeploy_workspace/" == "$_redeploy_release/"* ]]; then
            log_error "중앙 재배포 릴리스와 workspace가 분리되지 않았습니다"
            return 1
        fi
        DBOPS_REDEPLOY_HELPER="${_redeploy_release}/scripts/lib/dbops_redeploy.py"
        _redeploy_release_paths_safe || return 1
        if ! python3 -I -B -c 'import yaml' 2>/dev/null; then
            log_error "중앙 재배포 격리 Python의 PyYAML 로드 실패 — EKS/Kubernetes 쓰기 중단"
            return 1
        fi
        # The helper accepts only a real generated directory. The unified host keeps the release read-only and
        # links installer/.generated to its state folder, so the helper gets the resolved folder instead.
        local _redeploy_generated
        if ! _redeploy_generated=$(cd -P -- "${SCRIPT_DIR}/.generated" 2>/dev/null && pwd) \
            || [[ "$_redeploy_generated" == "$_redeploy_workspace" \
            || "$_redeploy_generated/" == "$_redeploy_workspace/"* \
            || "$_redeploy_workspace/" == "$_redeploy_generated/"* ]]; then
            log_error "중앙 재배포 generated 폴더가 없거나 workspace와 겹칩니다"
            return 1
        fi
        DBOPS_REDEPLOY_GENERATED=$_redeploy_generated
    fi
    deploy_eks_cluster
    if [[ -n "${DBOPS_REDEPLOY_HELPER:-}" ]]; then
        _redeploy_release_paths_safe || return 1
        DBOPS_REDEPLOY_STATE=$(_redeploy_python "${DBOPS_REDEPLOY_HELPER}" preflight \
            --installer-data "$DBOPS_INSTALLER_DATA" --config "$CONFIG_FILE" \
            --generated "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}") || { log_error "중앙 재배포 사전 검증 실패 — Kubernetes 쓰기 중단"; return 1; }
        case "$DBOPS_REDEPLOY_STATE" in
            active) _redeploy_release_paths_safe || return 1
                    _redeploy_python "${_redeploy_release}/installer/scripts/cloudwatch-scope.py" \
                        --config "$CONFIG_FILE" --validate || return 1 ;;
            bound) ;;
            *) log_error "중앙 재배포 바인딩 상태 불일치"; return 1 ;;
        esac
    fi
    setup_namespace
    if [[ "$BACKEND" == "managed" ]]; then
        deploy_amp
        deploy_amg
    else
        AMG_SKIP=true          # EKS 백엔드: AMP·AMG 를 만들지 않는다 (Grafana 는 EKS 안에 설치)
        if [[ "$AMP_MIRROR_ENABLED" == "true" ]]; then
            deploy_amp_mirror  # AMP-MIRROR-1: AI 장애 대응용 지표 미러(워크스페이스만, AMG·규칙·Alertmanager 없음)
        fi
    fi
    setup_iam_roles

    # Phase 3: Monitoring Stack / 모니터링 스택 배포
    deploy_prometheus

    # Phase 4: Database Exporters / DB 익스포터 배포
    # Only deploys exporters for configured databases
    # 설정된 데이터베이스에 대해서만 익스포터 배포
    deploy_mysql_exporters
    deploy_postgresql_exporters
    deploy_sqlserver_exporters
    deploy_oracle_exporters
    deploy_redis_exporters
    deploy_cloudwatch_exporter

    # Phase 5: Configuration & Connectivity / 설정 및 연결
    configure_network
    update_prometheus_scrape_config
    setup_central_sync
    setup_recording_rules

    # Phase 5.5: Auto-Discovery / 자동 발견 (기본 disabled → suspend/noop)
    deploy_auto_discovery

    # Phase 6: Alerting & Dashboards / 알림 및 대시보드
    setup_alerting
    # Phase 6.5: 일일 파라미터·스키마 변경 보고 수집기 (기본 disabled → 있으면 replicas 0, 없으면 noop)
    deploy_daily_reporting
    if [[ "$BACKEND" == "eks" ]]; then
        apply_eks_rules_and_alerting
        deploy_grafana_eks
    else
        deploy_grafana_dashboards
    fi

    if [[ "$DBOPS_REDEPLOY_STATE" == "active" ]]; then
        _redeploy_release_paths_safe || return 1
        _redeploy_python "${DBOPS_REDEPLOY_HELPER}" final \
            --installer-data "$DBOPS_INSTALLER_DATA" --config "$CONFIG_FILE" \
            --generated "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}" \
            --scrape-file "${DBOPS_REDEPLOY_GENERATED:-${SCRIPT_DIR}/.generated}/extra-scrape-configs.yaml" || {
                log_error "중앙 scrape 재배포 확인 실패 — 자동 재게시하지 않습니다. 수동 점검 후 재실행 필요"
                return 1
            }
    fi
    # AUDIT I18: 수집 경로 검증 후 요약
    verify_pipeline
    if [[ "$BACKEND" == "managed" ]]; then
        if python3 "${SCRIPT_DIR}/scripts/verify-managed-backend.py" --config "$CONFIG_FILE" \
            --amp "$AMP_WORKSPACE_ID" --amg "$AMG_WORKSPACE_ID"; then
            VERIFY_RESULTS+=("AMP 및 AMG 데이터 소스에서 현재 수집기의 최신 지표 조회 성공")
        else
            VERIFY_RESULTS+=("AMP 또는 AMG의 실제 지표 조회 실패 — 위 오류를 확인하세요")
            VERIFY_FAILED=true
        fi
    fi

    # Done!
    print_summary
    if [[ "${VERIFY_DISCOVERED_WARNINGS:-0}" -gt 0 ]]; then
        # 설치 콘솔이 작업 결과에 함께 적는다 (operations.py)
        printf '%s\n' "${VERIFY_RESULTS[@]}" | grep '^⚠️ ' > "${SCRIPT_DIR}/.generated/discovered-collector-warnings" 2>/dev/null || true
        log_warn "자동 발견 수집기 가운데 DB 에 접속하지 못한 것이 있습니다 (위 ⚠️ 줄). 이 배포가 정한 대상이 아니므로 실패 사유로 세지 않습니다. DB 의 보안 그룹·상태·모니터링 계정을 확인하세요."
    fi
    if [[ "$VERIFY_FAILED" == "true" ]]; then
        log_error "리소스는 배포했지만 수집 검증에 실패했습니다. 위 scrape·DB 연결·최신 지표 결과를 확인한 뒤 다시 배포하세요."
        return 1
    fi
}

# Run main with all arguments
main "$@"
