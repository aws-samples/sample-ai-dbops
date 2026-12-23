#!/usr/bin/env bash
# =============================================================================
# repair-exporter-accounts.sh — exporter DB 계정 점검/복구 (MySQL / PostgreSQL)
# -----------------------------------------------------------------------------
# AWS CloudShell 등 DB 네트워크 경로가 있는 위치에서 **단독 실행**하는 스크립트.
# deploy.sh 를 다시 돌리지 않고 exporter 계정 문제만 진단·복구한다.
#
# 핵심 원칙
#   - 기본 모드는 읽기 전용(plan/check). 계정 변경은 --apply(= --mode apply) 명시 때만.
#   - '성공'은 exporter 자격증명으로의 **실제 로그인 + 권한 프로브 전부 통과**로만 판정한다.
#     프로브를 돌릴 수 없으면 '미검증 실패'이며 성공으로 올리지 않는다.
#   - 관리자(admin) 계정으로 대체 수집하지 않는다. 관리자 자격증명은 apply 전용이며
#     기본 사용자명이 없다(--admin-user 필수).
#   - 비밀번호를 화면/로그/argv 에 노출하지 않는다.
#   - 기존 DB/스키마/데이터/사용자를 삭제하거나 재생성하지 않는다.
#   - --engine all 은 MySQL/PostgreSQL 만 다루고, 그 밖의 엔진(SQL Server/Oracle/Valkey)은
#     조회조차 하지 않고 '보존(preserved)'으로 명시 보고한다.
#
# 종료코드
#   0 요청한 모든 엔진 검증 성공
#   2 하나 이상 엔진이 검증 실패 또는 미검증
#   3 전제 조건 거부(신원 불일치, 관리자 자격증명 미지정 등) — DB 변경 미수행
#   4 사용법 오류
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# 통합 시에는 repo 의 scripts/lib/exporter_accounts.sh 를 쓴다. 단독 배포 시 같은 디렉터리.
for _cand in \
    "${XA_LIB_PATH:-}" \
    "${SCRIPT_DIR}/lib/exporter_accounts.sh" \
    "${SCRIPT_DIR}/exporter_accounts.sh" \
    "${SCRIPT_DIR}/../scripts/lib/exporter_accounts.sh"
do
    [ -n "${_cand}" ] && [ -f "${_cand}" ] && { # shellcheck source=lib/exporter_accounts.sh
        . "${_cand}"; _XA_LIB_USED="${_cand}"; break; }
done
if [ -z "${_XA_EXPORTER_ACCOUNTS_SOURCED:-}" ]; then
    printf '[FAIL] exporter_accounts.sh 를 찾을 수 없습니다. XA_LIB_PATH 로 경로를 지정하십시오.\n' >&2
    exit 4
fi

# -----------------------------------------------------------------------------
usage() {
    cat <<'USAGE'
사용법: repair-exporter-accounts.sh [옵션]

점검 대상 선택:
  --engine mysql|postgresql|all     기본 all (MySQL+PostgreSQL. 그 외 엔진은 보존·미조회)
  --workshop-name NAME              WORKSHOP/PRODUCTION 환경 이름. 시크릿 접두사·CFN 스택
                                    (<NAME>-db)·RDS 이름 접두 검사에 쓰인다.
  --secret-prefix PREFIX            시크릿 접두사를 환경 이름과 다르게 쓸 때만 지정
                                    (기본: --workshop-name 값)
  --mysql-secret-id ID              기본 <PREFIX>/mysql/monitoring
  --pg-secret-id ID                 기본 <PREFIX>/postgresql/monitoring
  --host HOST / --port PORT         엔드포인트 직접 지정(엔진 1개 지정 시에만 허용)
  --pg-database DB                  PG 접속 DB (기본 postgres — exporter DSN 과 동일)

신원 검사(필수):
  --expect-account 123456789012     기대 AWS 계정. 불일치 시 거부.
  --region REGION                   기본 $AWS_REGION / $AWS_DEFAULT_REGION

모드:
  --mode plan|check|apply           기본 plan
  --apply                           --mode apply 와 동일(계정 변경 명시 승인)
    plan  : DB 에 전혀 접속하지 않는다. 신원·시크릿 확보·엔드포인트 해결·TCP 도달만 확인하고
            실행될 SQL 을 비밀번호 가린 형태로 출력한다.
    check : plan + exporter 자격증명 실제 로그인/권한 프로브(읽기 전용, DDL 0회).
    apply : check 후 검증 실패 엔진에만 CREATE/ALTER+GRANT 수행 → **재검증**.
            재검증이 통과하지 못하면 성공으로 보고하지 않는다.

apply 전용(관리자 자격증명 — 기본값 없음):
  --admin-user USER                 DB 마스터 사용자명 (필수, 기본값 없음)
  --admin-password-secret-id ID     마스터 비밀번호 시크릿 (password 키)
                                    또는 환경변수 DBOPS_ADMIN_PASSWORD
TLS:
  --mysql-ssl-mode MODE             기본 PREFERRED (mysqld_exporter .my.cnf 기본 동작과 일치)
  --pg-sslmode MODE                 기본 require (워크숍/프로덕션 PG DSN 과 일치)

기타:
  --skip-tcp-precheck               TCP 사전 도달 확인을 생략한다. 사전 확인은 오류 메시지를
                                    좋게 하기 위한 보조 단계이며, 권위 있는 판정은 어디까지나
                                    exporter 로그인 프로브다. 생략 시 그 사실을 결과에 남긴다.
  --timeout SECS                    접속 타임아웃 (기본 10)
  --json                            요약을 JSON 으로 추가 출력
  --help
USAGE
}

ENGINE="all"; MODE="plan"; WORKSHOP_NAME=""; SECRET_PREFIX=""
MYSQL_SECRET_ID=""; PG_SECRET_ID=""; HOST_OVERRIDE=""; PORT_OVERRIDE=""
PG_DATABASE="postgres"; EXPECT_ACCOUNT=""; REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
ADMIN_USER=""; ADMIN_PW_SECRET=""; MYSQL_SSL_MODE="PREFERRED"; PG_SSLMODE="require"
TIMEOUT=10; JSON_OUT=false; SKIP_TCP=false

while [ $# -gt 0 ]; do
    case "$1" in
        --engine) ENGINE="${2:-}"; shift 2 ;;
        --mode) MODE="${2:-}"; shift 2 ;;
        --apply) MODE="apply"; shift ;;
        --workshop-name) WORKSHOP_NAME="${2:-}"; shift 2 ;;
        --secret-prefix) SECRET_PREFIX="${2:-}"; shift 2 ;;
        --mysql-secret-id) MYSQL_SECRET_ID="${2:-}"; shift 2 ;;
        --pg-secret-id) PG_SECRET_ID="${2:-}"; shift 2 ;;
        --host) HOST_OVERRIDE="${2:-}"; shift 2 ;;
        --port) PORT_OVERRIDE="${2:-}"; shift 2 ;;
        --pg-database) PG_DATABASE="${2:-}"; shift 2 ;;
        --expect-account) EXPECT_ACCOUNT="${2:-}"; shift 2 ;;
        --region) REGION="${2:-}"; shift 2 ;;
        --admin-user) ADMIN_USER="${2:-}"; shift 2 ;;
        --admin-password-secret-id) ADMIN_PW_SECRET="${2:-}"; shift 2 ;;
        --mysql-ssl-mode) MYSQL_SSL_MODE="${2:-}"; shift 2 ;;
        --pg-sslmode) PG_SSLMODE="${2:-}"; shift 2 ;;
        --timeout) TIMEOUT="${2:-}"; shift 2 ;;
        --json) JSON_OUT=true; shift ;;
        --skip-tcp-precheck) SKIP_TCP=true; shift ;;
        --help|-h) usage; exit 0 ;;
        # 비밀번호를 argv 로 받는 옵션은 의도적으로 제공하지 않는다.
        --admin-password|-p)
            printf '[FAIL] --admin-password 는 지원하지 않습니다(argv 노출). --admin-password-secret-id 또는 DBOPS_ADMIN_PASSWORD 를 쓰십시오.\n' >&2
            exit 4 ;;
        *) printf '[FAIL] 알 수 없는 옵션: %s\n' "$1" >&2; usage >&2; exit 4 ;;
    esac
done

case "$ENGINE" in
    mysql|postgresql|all) : ;;
    sqlserver|oracle|valkey|redis)
        printf '[FAIL] 이 스크립트는 MySQL/PostgreSQL 만 다룹니다. %s 는 변경하지 않습니다(보존).\n' "$ENGINE" >&2
        exit 4 ;;
    *) printf '[FAIL] --engine 값 오류: %s\n' "$ENGINE" >&2; exit 4 ;;
esac
case "$MODE" in plan|check|apply) : ;; *) printf '[FAIL] --mode 값 오류: %s\n' "$MODE" >&2; exit 4 ;; esac
if [ -n "$HOST_OVERRIDE" ] && [ "$ENGINE" = "all" ]; then
    printf '[FAIL] --host 는 --engine mysql 또는 --engine postgresql 과 함께만 쓸 수 있습니다.\n' >&2
    exit 4
fi
if [ -z "$WORKSHOP_NAME" ] && [ -z "$HOST_OVERRIDE" ]; then
    printf '[FAIL] --workshop-name 이 필요합니다(시크릿·스택·RDS 이름 접두 검사에 사용).\n' >&2
    exit 4
fi
[ -n "$SECRET_PREFIX" ] || SECRET_PREFIX="$WORKSHOP_NAME"
[ -n "$MYSQL_SECRET_ID" ] || MYSQL_SECRET_ID="${SECRET_PREFIX}/mysql/monitoring"
[ -n "$PG_SECRET_ID" ] || PG_SECRET_ID="${SECRET_PREFIX}/postgresql/monitoring"

if ! command -v aws >/dev/null 2>&1; then
    printf '[FAIL] aws CLI 부재 — 시크릿/신원 확인 불가.\n' >&2; exit 3
fi
if ! command -v python3 >/dev/null 2>&1; then
    printf '[FAIL] python3 부재 — 시크릿 JSON 파싱 불가(빈 비밀번호로 진행하지 않음).\n' >&2; exit 3
fi

xa_log "repair-exporter-accounts (lib ${XA_LIB_VERSION}, lib path: ${_XA_LIB_USED})"
xa_log "engine=${ENGINE} mode=${MODE} region=${REGION:-<unset>} secret-prefix=${SECRET_PREFIX:-<none>}"

# --- 필수 신원 검사 -----------------------------------------------------------
if ! xa_require_identity "$EXPECT_ACCOUNT" "$REGION"; then
    xa_err "신원 검사 실패 — DB 접속/변경을 수행하지 않고 종료합니다."
    exit 3
fi

# --- apply 전제 ---------------------------------------------------------------
ADMIN_PASSWORD=""
if [ "$MODE" = "apply" ]; then
    if [ -z "$ADMIN_USER" ]; then
        xa_err "--apply 에는 --admin-user 가 필요합니다(기본 관리자명 추정/대체 없음)."
        exit 3
    fi
    if [ -n "${DBOPS_ADMIN_PASSWORD:-}" ]; then
        ADMIN_PASSWORD="${DBOPS_ADMIN_PASSWORD}"
    elif [ -n "$ADMIN_PW_SECRET" ]; then
        if ! ADMIN_PASSWORD=$(xa_secret_password "$ADMIN_PW_SECRET" "$REGION"); then
            xa_err "관리자 비밀번호 시크릿(${ADMIN_PW_SECRET}) 조회/추출 실패 — DDL 호출 0회로 종료."
            exit 3
        fi
    else
        xa_err "--apply 에는 --admin-password-secret-id 또는 DBOPS_ADMIN_PASSWORD 가 필요합니다."
        exit 3
    fi
    xa_register_secret "$ADMIN_PASSWORD"
fi

# --- TCP 도달 확인(읽기 전용) -------------------------------------------------
tcp_reachable() {
    local h="${1-}" p="${2-}"
    { [ -z "$h" ] || [ "$h" = "None" ]; } && return 2
    timeout "$TIMEOUT" bash -c "exec 3<>/dev/tcp/$h/$p" 2>/dev/null
}

RESULT_LINES=()
OVERALL=0

record() {   # record <engine> <state> <detail>
    RESULT_LINES+=("$1|$2|$3")
}

# =============================================================================
# 엔진 처리 — 엔진 간 상태를 공유하지 않는다(한 엔진 실패가 다른 엔진 결과를 바꾸지 않음).
# =============================================================================
process_engine() {
    local engine="$1"
    local secret_id port cfn_key name_glob label
    case "$engine" in
        mysql)
            secret_id="$MYSQL_SECRET_ID"; port="${PORT_OVERRIDE:-3306}"
            cfn_key="MySQLClusterEndpoint"; name_glob="aurora-mysql|mysql"; label="MySQL" ;;
        postgresql)
            secret_id="$PG_SECRET_ID"; port="${PORT_OVERRIDE:-5432}"
            cfn_key="PostgreSQLClusterEndpoint"; name_glob="aurora-postgresql|postgres"; label="PostgreSQL" ;;
        *) return 3 ;;
    esac

    printf '\n'
    xa_log "──── ${label} ────"

    # 1) 시크릿(실제 원본) — username/password 모두 시크릿에서 읽는다.
    local exp_user exp_pass
    if ! exp_pass=$(xa_secret_password "$secret_id" "$REGION"); then
        xa_err "${label}: 시크릿 ${secret_id} 의 password 조회/추출 실패 — DB 접속/변경을 수행하지 않습니다."
        record "$engine" "unverified" "secret-password-unavailable"
        return 2
    fi
    if ! exp_user=$(xa_secret_username "$secret_id" "$REGION"); then
        xa_err "${label}: 시크릿 ${secret_id} 의 username 조회/추출 실패 — 사용자명을 추측하지 않습니다."
        record "$engine" "unverified" "secret-username-unavailable"
        return 2
    fi
    if ! xa_valid_dbuser "$exp_user"; then
        xa_err "${label}: 시크릿의 username '${exp_user}' 에 허용되지 않은 문자 — 진행하지 않습니다."
        record "$engine" "unverified" "secret-username-invalid"
        return 2
    fi
    if ! xa_valid_password "$exp_pass"; then
        xa_err "${label}: 시크릿 password 에 개행/탭 등 취급 불가 문자 — 진행하지 않습니다(다른 값으로 대체하지 않음)."
        record "$engine" "unverified" "secret-password-invalid-charset"
        return 2
    fi
    # $(...) 안에서 등록된 비밀값은 부모 셸에 남지 않으므로 여기서 다시 등록한다(레다크션 보장).
    xa_register_secret "$exp_pass"
    xa_ok "${label}: 시크릿 확보 (username=${exp_user}, password=*** len=${#exp_pass})"

    # 2) 엔드포인트 — CFN Output → (실패 시) 신원검사 포함 RDS 복구
    local host=""
    if [ -n "$HOST_OVERRIDE" ]; then
        host="$HOST_OVERRIDE"
        xa_log "${label}: --host 로 지정된 엔드포인트 사용"
    else
        if ! host=$(xa_resolve_endpoint "${WORKSHOP_NAME}-db" "$cfn_key" "$REGION" \
                       "$WORKSHOP_NAME" "$name_glob" "$EXPECT_ACCOUNT"); then
            xa_err "${label}: 엔드포인트 미확보 — DB 접속/변경을 수행하지 않습니다."
            record "$engine" "unverified" "endpoint-unresolved"
            return 2
        fi
    fi
    xa_ok "${label}: endpoint=${host}:${port}"

    # 3) TCP 도달(보조 단계)
    local tcp_state="checked"
    if [ "$SKIP_TCP" = "true" ]; then
        tcp_state="skipped"
        xa_warn "${label}: --skip-tcp-precheck — TCP 사전 확인을 생략했습니다(판정은 로그인 프로브가 담당)."
    elif tcp_reachable "$host" "$port"; then
        xa_ok "${label}: TCP ${host}:${port} 도달"
    else
        xa_warn "${label}: TCP ${host}:${port} 도달 불가 — DB VPC 경로가 있는 위치에서 실행하십시오."
        xa_warn "  (VPC endpoint 는 AWS API 용이며 DB 포트 경로를 만들지 않습니다.)"
        record "$engine" "unverified" "tcp-unreachable"
        return 2
    fi

    # 4) plan 모드 — DB 접속 없음. 실행 예정 SQL 만 비밀번호 가려 출력.
    if [ "$MODE" = "plan" ]; then
        xa_log "${label}: [plan] DB 에 접속하지 않습니다. apply 시 실행될 SQL:"
        if [ "$engine" = "mysql" ]; then
            cat <<PLAN
    CREATE USER IF NOT EXISTS $(xa_sql_ident_mysql "$exp_user")@'%' IDENTIFIED BY '<REDACTED>';
    ALTER USER $(xa_sql_ident_mysql "$exp_user")@'%' IDENTIFIED BY '<REDACTED>';
    GRANT PROCESS, REPLICATION CLIENT, SELECT ON *.* TO $(xa_sql_ident_mysql "$exp_user")@'%';
PLAN
        else
            cat <<PLAN
    -- CREATE ROLE $(xa_sql_ident_pg "$exp_user") LOGIN;   (없을 때만)
    ALTER ROLE $(xa_sql_ident_pg "$exp_user") LOGIN PASSWORD '<REDACTED>';
    GRANT pg_monitor TO $(xa_sql_ident_pg "$exp_user");
    GRANT CONNECT ON DATABASE $(xa_sql_ident_pg "$PG_DATABASE") TO $(xa_sql_ident_pg "$exp_user");
    ALTER ROLE $(xa_sql_ident_pg "$exp_user") SET statement_timeout = '30s';
    ALTER ROLE $(xa_sql_ident_pg "$exp_user") SET lock_timeout = '2s';
    ALTER ROLE $(xa_sql_ident_pg "$exp_user") SET idle_in_transaction_session_timeout = '60s';
PLAN
        fi
        xa_warn "${label}: plan 은 '계정이 정상'임을 뜻하지 않습니다. --mode check 로 실제 로그인을 확인하십시오."
        record "$engine" "planned" "no-db-connection,tcp-${tcp_state}"
        return 0
    fi

    # 5) check — exporter 자격증명으로 실제 로그인/권한 프로브
    local probe rc
    if [ "$engine" = "mysql" ]; then
        probe=$(xa_mysql_verify_login "$host" "$port" "$exp_user" "$exp_pass" "$TIMEOUT" "$MYSQL_SSL_MODE"); rc=$?
    else
        probe=$(xa_pg_verify_login "$host" "$port" "$exp_user" "$exp_pass" "$PG_DATABASE" "$TIMEOUT" "$PG_SSLMODE"); rc=$?
    fi
    printf '%s\n' "$(xa_redact "$probe")" | sed 's/^/    /'
    if [ "$rc" -eq 3 ]; then
        xa_err "${label}: DB CLI 부재/입력 부족으로 exporter 로그인을 검증하지 못했습니다 — 미검증 실패."
        record "$engine" "unverified" "probe-not-runnable"
        return 2
    fi

    if [ "$rc" -eq 0 ]; then
        xa_ok "${label}: exporter 로그인/권한 프로브 전부 통과 — 시크릿과 DB 계정이 동기화되어 있습니다."
        if [ "$engine" = "postgresql" ]; then
            xa_log "${label}: AUTO_DISCOVER_DATABASES 대비 DB 별 접속 점검(읽기 전용)"
            xa_pg_verify_autodiscover "$host" "$port" "$exp_user" "$exp_pass" \
                "rdsadmin,template0,template1" "$TIMEOUT" "$PG_SSLMODE" | sed 's/^/    /' || true
        fi
        record "$engine" "verified" "login-and-privileges-ok"
        return 0
    fi

    # 6) 실패 — check 모드면 여기서 끝(읽기 전용)
    if [ "$MODE" != "apply" ]; then
        if [ "$rc" -eq 1 ]; then
            xa_err "${label}: exporter 로그인 실패 — 시크릿 비밀번호와 DB 계정이 불일치하거나 계정이 없습니다."
        else
            xa_err "${label}: 로그인은 되지만 권한/컬렉터 프로브가 실패했습니다(위 FAIL 행 참조)."
        fi
        xa_warn "${label}: 복구하려면 --apply 와 --admin-user/--admin-password-secret-id 를 지정해 재실행하십시오."
        record "$engine" "failed" "probe-rc=${rc}"
        return 2
    fi

    # 7) apply — 계정 생성/갱신 후 반드시 재검증
    xa_log "${label}: [apply] 계정 생성/갱신 시도 (관리자=${ADMIN_USER})"
    local arc
    if [ "$engine" = "mysql" ]; then
        xa_mysql_apply "$host" "$port" "$ADMIN_USER" "$ADMIN_PASSWORD" "$exp_user" "$exp_pass" "$TIMEOUT" "$MYSQL_SSL_MODE"; arc=$?
    else
        xa_pg_apply "$host" "$port" "$ADMIN_USER" "$ADMIN_PASSWORD" "$exp_user" "$exp_pass" "$PG_DATABASE" "$TIMEOUT" "$PG_SSLMODE"; arc=$?
    fi
    if [ "$arc" -ne 0 ]; then
        xa_err "${label}: 계정 변경 실패(rc=${arc}) — 성공으로 처리하지 않습니다."
        record "$engine" "failed" "apply-rc=${arc}"
        return 2
    fi

    xa_log "${label}: [apply] 재검증 — exporter 자격증명으로 다시 로그인"
    if [ "$engine" = "mysql" ]; then
        probe=$(xa_mysql_verify_login "$host" "$port" "$exp_user" "$exp_pass" "$TIMEOUT" "$MYSQL_SSL_MODE"); rc=$?
    else
        probe=$(xa_pg_verify_login "$host" "$port" "$exp_user" "$exp_pass" "$PG_DATABASE" "$TIMEOUT" "$PG_SSLMODE"); rc=$?
    fi
    printf '%s\n' "$(xa_redact "$probe")" | sed 's/^/    /'
    if [ "$rc" -ne 0 ]; then
        xa_err "${label}: 계정 변경 명령은 성공했지만 **재검증 실패** — 검증 성공으로 보고하지 않습니다(rc=${rc})."
        record "$engine" "failed" "post-apply-probe-rc=${rc}"
        return 2
    fi
    xa_ok "${label}: 계정 복구 + 재검증 통과."
    record "$engine" "repaired" "post-apply-login-ok"
    return 0
}

ENGINES=()
case "$ENGINE" in
    all) ENGINES=(mysql postgresql) ;;
    *) ENGINES=("$ENGINE") ;;
esac

for e in "${ENGINES[@]}"; do
    process_engine "$e" || OVERALL=2
done

# --- 보존 엔진 명시 ----------------------------------------------------------
PRESERVED="sqlserver oracle valkey/redis dynamodb"
if [ "$ENGINE" = "all" ]; then
    printf '\n'
    xa_warn "보존(미조회·미변경) 엔진: ${PRESERVED} — 이 스크립트는 MySQL/PostgreSQL 계정만 다룹니다."
fi

# --- 요약 --------------------------------------------------------------------
printf '\n'
xa_log "════ 요약 ════"
for line in ${RESULT_LINES[@]+"${RESULT_LINES[@]}"}; do
    eng="${line%%|*}"; rest="${line#*|}"; state="${rest%%|*}"; detail="${rest#*|}"
    printf '  %-12s %-11s %s\n' "$eng" "$state" "$detail"
done
for p in $PRESERVED; do printf '  %-12s %-11s %s\n' "$p" "preserved" "not-inspected-by-design"; done

if [ "$JSON_OUT" = "true" ]; then
    {
        printf '{"mode":"%s","region":"%s","account":"%s","engines":[' "$MODE" "$REGION" "$EXPECT_ACCOUNT"
        first=true
        for line in ${RESULT_LINES[@]+"${RESULT_LINES[@]}"}; do
            eng="${line%%|*}"; rest="${line#*|}"; state="${rest%%|*}"; detail="${rest#*|}"
            [ "$first" = true ] || printf ','
            first=false
            printf '{"engine":"%s","state":"%s","detail":"%s"}' "$eng" "$state" "$detail"
        done
        printf '],"preserved":['
        first=true
        for p in $PRESERVED; do
            [ "$first" = true ] || printf ','
            first=false
            printf '"%s"' "$p"
        done
        printf '],"exit":%d}\n' "$OVERALL"
    }
fi

if [ "$OVERALL" -ne 0 ]; then
    xa_err "하나 이상의 엔진이 검증 실패/미검증입니다 — 수집 공백을 '성공'으로 끝내지 않습니다."
fi
exit "$OVERALL"
