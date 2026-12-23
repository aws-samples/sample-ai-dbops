#!/usr/bin/env bash
# =============================================================================
# validate-config.sh
# config.yaml 파일의 유효성을 검증합니다.
# 배포 전 필수 설정, AWS 리소스 접근, DB 연결을 사전 검증합니다.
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

# 결과 카운터
PASS_COUNT=0
FAIL_COUNT=0
WARN_COUNT=0
SKIP_COUNT=0

# -----------------------------------------------------------------------------
# 유틸리티 함수 (Utility functions)
# -----------------------------------------------------------------------------
print_result() {
    local status="$1"
    local message="$2"
    case "$status" in
        PASS) echo -e "  ${GREEN}✅ PASS${NC}  $message"; PASS_COUNT=$((PASS_COUNT+1)) ;;
        FAIL) echo -e "  ${RED}❌ FAIL${NC}  $message"; FAIL_COUNT=$((FAIL_COUNT+1)) ;;
        WARN) echo -e "  ${YELLOW}⚠️  WARN${NC}  $message"; WARN_COUNT=$((WARN_COUNT+1)) ;;
        SKIP) echo -e "  ${CYAN}⏭️  SKIP${NC}  $message"; SKIP_COUNT=$((SKIP_COUNT+1)) ;;
    esac
}

section_header() {
    echo ""
    echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -e "${BOLD}  $1${NC}"
    echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
}

# -----------------------------------------------------------------------------
# 사용법 출력 (Usage)
# -----------------------------------------------------------------------------
usage() {
    cat <<EOF
사용법: $0 [options] [config-file]

config.yaml 파일의 유효성을 검증합니다.

옵션:
  --test-connectivity   DB 연결 테스트 포함 (기본: 건너뜀)
  --strict              경고(WARN)도 실패로 처리
  --quiet               실패한 항목만 출력
  --help                이 도움말 표시

인자:
  config-file           설정 파일 경로 (기본: ./config.yaml)

예시:
  $0                                    # 기본 검증
  $0 --test-connectivity                # DB 연결 테스트 포함
  $0 --strict my-config.yaml            # 커스텀 파일, strict 모드

EOF
    exit 0
}

# -----------------------------------------------------------------------------
# 인자 파싱 (Argument parsing)
# -----------------------------------------------------------------------------
CONFIG_FILE="./config.yaml"
TEST_CONNECTIVITY=false
STRICT_MODE=false
QUIET_MODE=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --test-connectivity) TEST_CONNECTIVITY=true; shift ;;
        --strict)           STRICT_MODE=true; shift ;;
        --quiet)            QUIET_MODE=true; shift ;;
        --help)             usage ;;
        -*)                 echo -e "${RED}오류: 알 수 없는 옵션 '$1'${NC}"; usage ;;
        *)                  CONFIG_FILE="$1"; shift ;;
    esac
done

# =============================================================================
# 사전 조건 검사 (Prerequisites)
# =============================================================================
section_header "사전 조건 검사 (Prerequisites)"

# yq 설치 확인
if command -v yq &>/dev/null; then
    print_result "PASS" "yq 설치됨 ($(yq --version 2>&1 | head -1))"
else
    echo -e "${RED}오류: yq가 설치되어 있지 않습니다.${NC}"
    echo "설치: https://github.com/mikefarah/yq#install"
    exit 1
fi

# AWS CLI 설치 확인
if command -v aws &>/dev/null; then
    print_result "PASS" "AWS CLI 설치됨 ($(aws --version 2>&1 | awk '{print $1}'))"
else
    print_result "FAIL" "AWS CLI가 설치되어 있지 않습니다"
fi

# 설정 파일 존재 확인
if [[ -f "$CONFIG_FILE" ]]; then
    print_result "PASS" "설정 파일 존재: ${CONFIG_FILE}"
else
    echo -e "${RED}오류: 설정 파일을 찾을 수 없습니다: ${CONFIG_FILE}${NC}"
    exit 1
fi

# YAML 구문 유효성 검사
if yq eval '.' "$CONFIG_FILE" &>/dev/null; then
    print_result "PASS" "YAML 구문 유효"
else
    print_result "FAIL" "YAML 구문 오류 - 파일을 확인하세요"
    exit 1
fi

# =============================================================================
# 필수 필드 검사 (Required Fields)
# =============================================================================
section_header "필수 필드 검사 (Required Fields)"

# 필수 최상위 필드
check_required_field() {
    local field="$1"
    local description="$2"
    local value
    value=$(yq eval "$field" "$CONFIG_FILE" 2>/dev/null)

    if [[ -n "$value" && "$value" != "null" && "$value" != "" ]]; then
        print_result "PASS" "${description}: ${value}"
    else
        print_result "FAIL" "${description}: 값이 설정되지 않음 (${field})"
    fi
}

check_required_field '.project_name' '프로젝트 이름'
check_required_field '.aws_region' 'AWS 리전'
check_required_field '.aws_account_id' 'AWS 계정 ID'
check_required_field '.eks.cluster_name' 'EKS 클러스터 이름'
check_required_field '.eks.vpc_id' 'VPC ID'

# =============================================================================
# AWS 리전 유효성 검사 (AWS Region Validation)
# =============================================================================
section_header "AWS 리전 검증 (Region Validation)"

REGION=$(yq eval '.aws_region' "$CONFIG_FILE" 2>/dev/null)

# 유효한 AWS 리전 목록
VALID_REGIONS=(
    us-east-1 us-east-2 us-west-1 us-west-2
    af-south-1
    ap-east-1 ap-south-1 ap-south-2 ap-southeast-1 ap-southeast-2
    ap-southeast-3 ap-southeast-4 ap-northeast-1 ap-northeast-2 ap-northeast-3
    ca-central-1 ca-west-1
    eu-central-1 eu-central-2 eu-west-1 eu-west-2 eu-west-3
    eu-south-1 eu-south-2 eu-north-1
    il-central-1
    me-south-1 me-central-1
    sa-east-1
)

if [[ -n "$REGION" && "$REGION" != "null" ]]; then
    REGION_VALID=false
    for valid_region in "${VALID_REGIONS[@]}"; do
        if [[ "$REGION" == "$valid_region" ]]; then
            REGION_VALID=true
            break
        fi
    done

    if [[ "$REGION_VALID" == true ]]; then
        print_result "PASS" "AWS 리전 유효: ${REGION}"
    else
        print_result "FAIL" "유효하지 않은 AWS 리전: ${REGION}"
    fi

    # AMP 지원 리전 확인
    AMP_REGIONS=(us-east-1 us-east-2 us-west-2 ap-southeast-1 ap-southeast-2 ap-northeast-1 ap-northeast-2 ap-northeast-3 eu-central-1 eu-west-1 eu-west-2 eu-north-1)
    AMP_SUPPORTED=false
    for amp_region in "${AMP_REGIONS[@]}"; do
        if [[ "$REGION" == "$amp_region" ]]; then
            AMP_SUPPORTED=true
            break
        fi
    done

    if [[ "$AMP_SUPPORTED" == true ]]; then
        print_result "PASS" "Amazon Managed Prometheus 지원 리전"
    else
        print_result "WARN" "AMP가 해당 리전(${REGION})에서 지원되지 않을 수 있습니다"
    fi
else
    print_result "FAIL" "AWS 리전이 설정되지 않음"
fi

# =============================================================================
# 데이터베이스 설정 검사 (Database Configuration)
# =============================================================================
section_header "데이터베이스 설정 검사 (Database Configuration)"

# 설정된 엔진 목록 확인
# R2: databases 는 엔진별 맵 구조 → 평탄화해 조회
DB_COUNT=$(yq eval '[.databases[][]] | length' "$CONFIG_FILE" 2>/dev/null)

if [[ "$DB_COUNT" == "null" || "$DB_COUNT" == "0" ]]; then
    print_result "FAIL" "데이터베이스가 하나도 설정되지 않음 (.databases)"
else
    print_result "PASS" "설정된 데이터베이스 수: ${DB_COUNT}"

    # 각 데이터베이스 항목 검사
    for i in $(seq 0 $((DB_COUNT - 1))); do
        local_engine=$(yq eval "[.databases | to_entries[] | .key as \$k | .value[] | \$k][$i]" "$CONFIG_FILE" 2>/dev/null)
        local_host=$(yq eval "[.databases[][]][$i] | (.endpoint // .host)" "$CONFIG_FILE" 2>/dev/null)
        local_port=$(yq eval "[.databases[][]][$i].port" "$CONFIG_FILE" 2>/dev/null)
        local_secret=$(yq eval "[.databases[][]][$i].secret_arn" "$CONFIG_FILE" 2>/dev/null)

        echo ""
        echo -e "  ${BOLD}[DB $((i+1))] ${local_engine}${NC}"

        if [[ -n "$local_host" && "$local_host" != "null" ]]; then
            print_result "PASS" "  호스트: ${local_host}"
        else
            print_result "FAIL" "  호스트 미설정"
        fi

        if [[ -n "$local_port" && "$local_port" != "null" ]]; then
            print_result "PASS" "  포트: ${local_port}"
        else
            print_result "WARN" "  포트 미설정 (기본값 사용됨)"
        fi

        if [[ -n "$local_secret" && "$local_secret" != "null" ]]; then
            print_result "PASS" "  시크릿 ARN: ${local_secret:0:50}..."
        else
            print_result "FAIL" "  시크릿 ARN 미설정 (.databases[$i].secret_arn)"
        fi
    done
fi

# =============================================================================
# AWS Secrets Manager 접근 테스트 (Secrets Manager Access)
# =============================================================================
section_header "AWS Secrets Manager 접근 테스트"

if command -v aws &>/dev/null; then
    for i in $(seq 0 $((DB_COUNT - 1))); do
        local_secret=$(yq eval "[.databases[][]][$i].secret_arn" "$CONFIG_FILE" 2>/dev/null)
        local_engine=$(yq eval "[.databases | to_entries[] | .key as \$k | .value[] | \$k][$i]" "$CONFIG_FILE" 2>/dev/null)

        if [[ -n "$local_secret" && "$local_secret" != "null" ]]; then
            if aws secretsmanager describe-secret --secret-id "$local_secret" --region "$REGION" &>/dev/null; then
                print_result "PASS" "[${local_engine}] 시크릿 접근 가능"
            else
                print_result "FAIL" "[${local_engine}] 시크릿 접근 불가: ${local_secret}"
            fi
        fi
    done
else
    print_result "SKIP" "AWS CLI 없음 - Secrets Manager 테스트 건너뜀"
fi

# =============================================================================
# DB 연결 테스트 (Connectivity Test - Optional)
# =============================================================================
if [[ "$TEST_CONNECTIVITY" == true ]]; then
    section_header "데이터베이스 연결 테스트 (--test-connectivity)"

    for i in $(seq 0 $((DB_COUNT - 1))); do
        local_engine=$(yq eval "[.databases | to_entries[] | .key as \$k | .value[] | \$k][$i]" "$CONFIG_FILE" 2>/dev/null)
        local_host=$(yq eval "[.databases[][]][$i] | (.endpoint // .host)" "$CONFIG_FILE" 2>/dev/null)
        local_port=$(yq eval "[.databases[][]][$i].port" "$CONFIG_FILE" 2>/dev/null)

        if [[ -z "$local_host" || "$local_host" == "null" ]]; then
            print_result "SKIP" "[${local_engine}] 호스트 미설정"
            continue
        fi

        # 기본 포트 설정
        case "$local_engine" in
            mysql)      local_port="${local_port:-3306}" ;;
            postgresql) local_port="${local_port:-5432}" ;;
            sqlserver)  local_port="${local_port:-1433}" ;;
            redis)      local_port="${local_port:-6379}" ;;
            *)          local_port="${local_port:-0}" ;;
        esac

        # TCP 연결 테스트 (5초 타임아웃)
        if timeout 5 bash -c "echo >/dev/tcp/${local_host}/${local_port}" 2>/dev/null; then
            print_result "PASS" "[${local_engine}] ${local_host}:${local_port} 연결 성공"
        else
            print_result "FAIL" "[${local_engine}] ${local_host}:${local_port} 연결 실패 (타임아웃 또는 거부)"
        fi
    done
else
    section_header "데이터베이스 연결 테스트"
    print_result "SKIP" "연결 테스트 건너뜀 (사용하려면 --test-connectivity 추가)"
fi

# =============================================================================
# 결과 요약 (Summary)
# =============================================================================
echo ""
echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BOLD}  검증 결과 요약${NC}"
echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "  ${GREEN}✅ PASS: ${PASS_COUNT}${NC}"
echo -e "  ${RED}❌ FAIL: ${FAIL_COUNT}${NC}"
echo -e "  ${YELLOW}⚠️  WARN: ${WARN_COUNT}${NC}"
echo -e "  ${CYAN}⏭️  SKIP: ${SKIP_COUNT}${NC}"
echo ""

# 종료 코드 결정
if [[ $FAIL_COUNT -gt 0 ]]; then
    echo -e "${RED}❌ 검증 실패 - 위의 FAIL 항목을 수정하세요.${NC}"
    exit 1
elif [[ "$STRICT_MODE" == true && $WARN_COUNT -gt 0 ]]; then
    echo -e "${YELLOW}⚠️  Strict 모드: 경고가 있어 실패로 처리합니다.${NC}"
    exit 1
else
    echo -e "${GREEN}✅ 검증 통과 - 배포를 진행할 수 있습니다.${NC}"
    exit 0
fi
