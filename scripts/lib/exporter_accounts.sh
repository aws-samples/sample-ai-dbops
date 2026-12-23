#!/usr/bin/env bash
# =============================================================================
# lib/exporter_accounts.sh — exporter DB 계정 생성/검증 공통 함수 (MySQL / PostgreSQL)
# -----------------------------------------------------------------------------
# scripts/repair-exporter-accounts.sh 와 PRODUCTION
# scripts/create-monitoring-user.sh 가 같은 규칙을 쓰도록 분리한 라이브러리.
# 요구 셸: bash 4+ (배열/declare -f 사용). 두 repo 의 호출 스크립트는 모두 bash 다.
#
# 설계 규칙 — 모두 "조회·검증 부족을 성공으로 처리하지 않기" 위한 것:
#   1) 성공 판정은 관리자측 DDL 종료코드가 아니라 **exporter 자격증명으로의 실제 로그인**과
#      엔진별 up/권한 프로브 결과로만 한다. 프로브를 돌릴 수 없으면 '미검증 실패'다.
#   2) 비밀번호는 argv 에 넣지 않는다. 관리자/exporter 비밀번호는 MYSQL_PWD / PGPASSWORD
#      환경변수로만 전달하고 SQL 본문은 stdin 으로 넣는다(/proc/*/cmdline 노출 차단).
#   3) SQL 리터럴은 엔진 규칙대로 이스케이프한다. 회전된 시크릿에 따옴표/백슬래시가 있어도
#      '시크릿과 다른 비밀번호가 조용히 설정되는' 드리프트가 생기지 않게 한다.
#   4) 모든 xa_* 출력은 xa_redact 를 통과시켜 등록된 비밀값을 '***' 로 가린다.
#   5) 검증 접속의 TLS 모드는 **그 exporter 가 실제로 쓰는 모드**를 인자로 받아 맞춘다.
#      (WORKSHOP PG: sslmode=require / MySQL mysqld_exporter: .my.cnf 에 ssl 지시가 없어
#       Go 드라이버 기본 = PREFERRED). 임의로 REQUIRED 를 강제하면 exporter 가 붙는데도
#      검증이 실패하는 오판(false negative)이 난다.
#   6) 계정 변경(DDL)은 호출자가 apply 를 명시했을 때만 수행한다. DB/스키마 생성·삭제,
#      사용자 DROP, 데이터 변경, 기존 DB 재생성은 하지 않는다.
#   7) 자격증명/엔드포인트를 확보하지 못하면 DDL 을 **호출 0회**로 두고 실패로 기록한다.
#      관리자 계정으로 대체 수집(admin fallback)하지 않는다.
# =============================================================================

# shellcheck shell=bash

[ -n "${_XA_EXPORTER_ACCOUNTS_SOURCED:-}" ] && return 0
_XA_EXPORTER_ACCOUNTS_SOURCED=1

XA_LIB_VERSION="1.0.0"

# -----------------------------------------------------------------------------
# 로깅 — 호출 스크립트에 log_* 가 이미 있으면 그것을 쓴다(기존 로그 형식 보존).
# -----------------------------------------------------------------------------
xa_log()  { if declare -f log_info    >/dev/null 2>&1; then log_info    "$(xa_redact "$*")"; else printf '[INFO] %s\n' "$(xa_redact "$*")"; fi; }
xa_ok()   { if declare -f log_success >/dev/null 2>&1; then log_success "$(xa_redact "$*")"; else printf '[ OK ] %s\n' "$(xa_redact "$*")"; fi; }
xa_warn() { if declare -f log_warning >/dev/null 2>&1; then log_warning "$(xa_redact "$*")"; else printf '[WARN] %s\n' "$(xa_redact "$*")" >&2; fi; }
xa_err()  { if declare -f log_error   >/dev/null 2>&1; then log_error   "$(xa_redact "$*")"; else printf '[FAIL] %s\n' "$(xa_redact "$*")" >&2; fi; }

# -----------------------------------------------------------------------------
# 비밀값 레다크션
# -----------------------------------------------------------------------------
_XA_SECRETS=()

xa_register_secret() {
    local v="${1:-}"
    [ "${#v}" -ge 3 ] || return 0   # 너무 짧은 값의 전역 치환 방지
    local s
    for s in ${_XA_SECRETS[@]+"${_XA_SECRETS[@]}"}; do [ "$s" = "$v" ] && return 0; done
    _XA_SECRETS+=("$v")
    return 0
}

xa_redact() {
    local text="$*" s
    for s in ${_XA_SECRETS[@]+"${_XA_SECRETS[@]}"}; do
        while [ "${text#*"$s"}" != "$text" ]; do
            text="${text%%"$s"*}***${text#*"$s"}"
        done
    done
    printf '%s' "$text"
}

# -----------------------------------------------------------------------------
# SQL 리터럴 / 식별자 이스케이프
# -----------------------------------------------------------------------------
# MySQL: 기본 모드에서 백슬래시가 이스케이프 문자 → \ 와 ' 를 모두 처리.
xa_sql_lit_mysql() {
    local v="${1-}"
    v="${v//\\/\\\\}"
    v="${v//\'/\'\'}"
    printf "'%s'" "$v"
}

# PostgreSQL: standard_conforming_strings=on(9.1+ 기본)에서 백슬래시는 평문 → ' 만 2중화.
#   xa_pg_apply 가 스크립트 선두에 SET standard_conforming_strings=on 을 넣어 off 서버에서의
#   백슬래시 재해석 가능성을 제거한다.
xa_sql_lit_pg() {
    local v="${1-}"
    v="${v//\'/\'\'}"
    printf "'%s'" "$v"
}

xa_sql_ident_pg() {
    local v="${1-}"
    v="${v//\"/\"\"}"
    printf '"%s"' "$v"
}

xa_sql_ident_mysql() {
    local v="${1-}"
    v="${v//\`/\`\`}"
    printf '`%s`' "$v"
}

# 계정명 2차 방어 — 이스케이프에만 의존하지 않는다.
xa_valid_dbuser() {
    case "${1-}" in
        ''|*[!A-Za-z0-9_]*) return 1 ;;
        *) return 0 ;;
    esac
}

# 비밀번호 사전 점검 — 이스케이프 불가/위험 문자를 명시 거부(조용히 다른 값을 쓰지 않는다).
#   NUL 은 셸 변수에 담기지 않고, 개행은 CLI/ DSN 경로에서 잘릴 수 있어 거부한다.
xa_valid_password() {
    local v="${1-}"
    [ -n "$v" ] || return 1
    case "$v" in
        *$'\n'*|*$'\r'*|*$'\t'*) return 1 ;;
    esac
    return 0
}

# -----------------------------------------------------------------------------
# 'a|b|c' 형태의 글롭 대안 매칭
#   case "$v" in $pat) 는 변수로 확장된 '|' 를 case 의 대안 구분자로 재해석하지 않는다
#   (확장 결과는 하나의 패턴으로 취급된다). 따라서 '|' 로 직접 분해해 비교한다.
# -----------------------------------------------------------------------------
xa_glob_match() {
    local value="${1-}" globs="${2-}" g rest="${2-}"
    while [ -n "$rest" ]; do
        g="${rest%%|*}"
        if [ "$g" = "$rest" ]; then rest=""; else rest="${rest#*|}"; fi
        [ -n "$g" ] || continue
        # shellcheck disable=SC2254
        case "$value" in
            $g) return 0 ;;
        esac
    done
    return 1
}

# -----------------------------------------------------------------------------
# AWS 신원 검사 — account / region 필수
# -----------------------------------------------------------------------------
xa_require_identity() {
    local expect_account="${1-}" region="${2-}" actual=""
    if [ -z "$expect_account" ]; then
        xa_err "expected AWS account 미지정 — 계정 식별 없이 DB 계정을 변경/검증하지 않습니다."
        return 1
    fi
    if [ -z "$region" ]; then
        xa_err "region 미지정 — 리전 식별 없이 진행하지 않습니다."
        return 1
    fi
    if ! actual=$(aws sts get-caller-identity --query 'Account' --output text --region "$region" 2>/dev/null); then
        xa_err "sts get-caller-identity 실패 — 신원 확인 불가(조회 부족을 성공으로 처리하지 않음)."
        return 1
    fi
    case "$actual" in
        ''|None)
            xa_err "sts get-caller-identity 가 빈 account 를 반환 — 신원 확인 불가."
            return 1 ;;
    esac
    if [ "$actual" != "$expect_account" ]; then
        xa_err "AWS account 불일치: 기대=${expect_account} 실제=${actual} — 다른 계정에서 진행하지 않습니다."
        return 1
    fi
    xa_ok "AWS 신원 확인: account=${actual} region=${region}"
    return 0
}

# ARN(arn:aws:rds:<region>:<account>:...) 의 소유 account/region 일치 확인
xa_arn_belongs() {
    local arn="${1-}" acct="${2-}" region="${3-}" a_region a_acct
    a_region=$(printf '%s' "$arn" | cut -d: -f4)
    a_acct=$(printf '%s' "$arn" | cut -d: -f5)
    [ -n "$a_region" ] && [ -n "$a_acct" ] || return 1
    [ "$a_region" = "$region" ] || return 1
    [ "$a_acct" = "$acct" ] || return 1
    return 0
}

# -----------------------------------------------------------------------------
# Secrets Manager — 실제 시크릿을 원본(source of truth)으로 사용
#   조회 실패와 '빈 값'을 구분한다. 파이프 중간 실패를 잡기 위해 지역 pipefail.
# -----------------------------------------------------------------------------
_xa_secret_field() {
    local secret_id="${1-}" region="${2-}" field="${3-}" out="" prev_pipefail=""
    prev_pipefail=$(set +o | grep pipefail || true)
    set -o pipefail
    if ! out=$(aws secretsmanager get-secret-value \
            --secret-id "$secret_id" --query 'SecretString' --output text \
            --region "$region" 2>/dev/null \
        | FIELD="$field" python3 -c 'import sys,json,os
d=json.loads(sys.stdin.read())
v=d.get(os.environ["FIELD"])
sys.exit(1) if not isinstance(v,str) or not v.strip() else sys.stdout.write(v)' 2>/dev/null); then
        eval "$prev_pipefail" 2>/dev/null || true
        return 1
    fi
    eval "$prev_pipefail" 2>/dev/null || true
    [ -n "$out" ] || return 1
    printf '%s' "$out"
    return 0
}

xa_secret_password() {
    local out
    out=$(_xa_secret_field "${1-}" "${2-}" password) || return 1
    xa_register_secret "$out"
    printf '%s' "$out"
}

xa_secret_username() {
    local out
    out=$(_xa_secret_field "${1-}" "${2-}" username) || return 1
    printf '%s' "${out%%[[:space:]]*}"
}

xa_secret_host() { _xa_secret_field "${1-}" "${2-}" host; }

# -----------------------------------------------------------------------------
# 엔드포인트 복구(endpoint restore)
#   1차: CloudFormation 스택 Output
#   2차: RDS 조회 — 신원(ARN account/region) + 이름 접두 + 엔진 일치 + 후보가 정확히 1개
#        일 때만 채택. 후보 0/다수면 거부한다(임의 클러스터 선택 금지).
#   xa_resolve_endpoint <stack> <output_key> <region> <name_prefix> <engine_glob> <expect_account>
# -----------------------------------------------------------------------------
xa_resolve_endpoint() {
    local stack="${1-}" key="${2-}" region="${3-}" prefix="${4-}" engine_glob="${5-}" expect_account="${6-}"
    local ep=""
    if ep=$(aws cloudformation describe-stacks --stack-name "$stack" \
            --query "Stacks[0].Outputs[?OutputKey=='${key}'].OutputValue" \
            --output text --region "$region" 2>/dev/null); then
        case "$ep" in
            ''|None) ep="" ;;
            *) printf '%s' "$ep"; return 0 ;;
        esac
    fi
    # 이 함수의 stdout 은 '엔드포인트 값' 이다. 진단 출력은 전부 stderr 로 보내야 하며,
    #   그렇지 않으면 $( ) 로 받는 호출부에서 로그 문장이 엔드포인트에 섞인다.
    xa_warn "CFN Output ${stack}/${key} 미확보 — RDS 조회로 엔드포인트 복구 시도(신원·이름·엔진 검사 포함)." >&2

    local rows=""
    if ! rows=$(aws rds describe-db-clusters --region "$region" \
            --query "DBClusters[?starts_with(DBClusterIdentifier,'${prefix}')].[DBClusterIdentifier,Engine,Endpoint,DBClusterArn]" \
            --output text 2>/dev/null); then
        xa_err "rds describe-db-clusters 실패 — 엔드포인트 복구 불가." >&2
        return 1
    fi
    local id eng endpoint arn matched_ep="" matched_id="" count=0
    while IFS=$'\t' read -r id eng endpoint arn; do
        [ -n "${id:-}" ] || continue
        xa_glob_match "$eng" "$engine_glob" || continue
        [ -n "${endpoint:-}" ] && [ "$endpoint" != "None" ] || continue
        if ! xa_arn_belongs "$arn" "$expect_account" "$region"; then
            xa_warn "  후보 ${id}: ARN account/region 불일치 — 제외." >&2
            continue
        fi
        count=$((count + 1))
        matched_ep="$endpoint"
        matched_id="$id"
    done <<EOF
$rows
EOF

    if [ "$count" -eq 1 ]; then
        xa_ok "엔드포인트 복구: ${matched_id} (prefix=${prefix}, engine=${engine_glob})" >&2
        printf '%s' "$matched_ep"
        return 0
    fi
    if [ "$count" -eq 0 ]; then
        xa_err "엔드포인트 복구 실패 — prefix=${prefix} engine=${engine_glob} 조건을 만족하는 클러스터가 없습니다." >&2
    else
        xa_err "엔드포인트 복구 거부 — 후보 ${count}개(모호). 임의의 클러스터를 선택하지 않습니다(--host 로 명시)." >&2
    fi
    return 1
}

# =============================================================================
# MySQL
# =============================================================================
# exporter 자격증명으로 '실제 로그인 + 권한 프로브'.
#   xa_mysql_verify_login <host> <port> <user> <pass> [timeout] [ssl_mode] [eplus]
#   ssl_mode 기본 PREFERRED — mysqld_exporter 의 .my.cnf 에 ssl 지시가 없을 때의 실제 동작.
#   stdout: 'PROBE <name> ok|FAIL <reason>' 행
#   return: 0 전부 성공 / 1 로그인 실패 / 2 일부 권한 실패 / 3 검증 불가(미검증)
xa_mysql_verify_login() {
    local host="${1-}" port="${2:-3306}" user="${3-}" pass="${4-}" to="${5:-10}" ssl_mode="${6:-PREFERRED}" eplus="${7:-false}"
    command -v dbops-mysql >/dev/null 2>&1 || { xa_err "dbops-mysql 부재 — exporter 로그인 미검증(성공으로 처리하지 않음)."; return 3; }
    [ -n "$host" ] && [ -n "$user" ] && [ -n "$pass" ] || { xa_err "MySQL 검증 입력 부족 — 미검증."; return 3; }

    # mysqld_exporter v0.16 / sql_exporter 가 실제로 내는 쿼리에 대응하는 최소 프로브.
    #   login          : 접속 자체 = mysql_up
    #   global_status  : 기본 컬렉터(global_status)
    #   global_variables: 기본 컬렉터(global_variables)
    #   processlist    : PROCESS 권한
    #   replica_status : REPLICATION CLIENT 권한
    #   innodb_metrics : --collect.info_schema.innodb_metrics
    local -a names=(login version global_status global_variables processlist replica_status innodb_metrics)
    local -a sqls=(
        'SELECT 1'
        'SELECT @@GLOBAL.version'
        'SHOW GLOBAL STATUS'
        'SHOW GLOBAL VARIABLES'
        'SELECT COUNT(*) FROM information_schema.processlist'
        'SHOW REPLICA STATUS'
        'SELECT COUNT(*) FROM information_schema.innodb_metrics'
    )
    if [ "$eplus" = "true" ]; then
        names+=(events_statements)
        sqls+=('SELECT COUNT(*) FROM performance_schema.events_statements_summary_by_digest')
    fi

    local i rc=0 errf reason
    errf=$(mktemp) || return 3
    for i in "${!names[@]}"; do
        if printf '%s;\n' "${sqls[$i]}" | MYSQL_PWD="$pass" dbops-mysql \
                --connect-timeout="$to" --ssl-mode="$ssl_mode" \
                -h "$host" -P "$port" -u "$user" --batch --skip-column-names \
                >/dev/null 2>"$errf"; then
            printf 'PROBE %s ok\n' "${names[$i]}"
        else
            reason=$(xa_redact "$(tr -d '\r' < "$errf" | head -3 | tr '\n' ' ')")
            printf 'PROBE %s FAIL %s\n' "${names[$i]}" "$reason"
            if [ "${names[$i]}" = "login" ]; then rc=1; break; fi
            rc=2
        fi
    done
    rm -f "$errf"
    return $rc
}

# MySQL 계정 생성/갱신(멱등). DDL 은 stdin 으로만 보낸다.
#   xa_mysql_apply <host> <port> <admin_user> <admin_pass> <exp_user> <exp_pass> [timeout] [ssl_mode]
#   return: 0 명령 성공 / 1 명령 실패 / 3 전제 미충족(DDL 호출 0회)
xa_mysql_apply() {
    local host="${1-}" port="${2:-3306}" au="${3-}" ap="${4-}" eu="${5-}" ep="${6-}" to="${7:-10}" ssl_mode="${8:-PREFERRED}"
    command -v dbops-mysql >/dev/null 2>&1 || { xa_err "dbops-mysql 부재 — MySQL 계정 변경 미수행(DDL 호출 0회)."; return 3; }
    xa_valid_dbuser "$eu" || { xa_err "exporter 사용자명에 허용되지 않은 문자 — 계정 변경 미수행."; return 3; }
    xa_valid_password "$ep" || { xa_err "exporter 비밀번호에 개행/탭 등 허용되지 않은 문자 또는 빈 값 — 계정 변경 미수행."; return 3; }
    { [ -n "$host" ] && [ -n "$au" ] && [ -n "$ap" ]; } || { xa_err "MySQL 관리자 자격증명/엔드포인트 미확보 — DDL 호출 0회(관리자 대체 수집 금지)."; return 3; }

    local lit ident errf rc=0
    lit=$(xa_sql_lit_mysql "$ep")
    ident=$(xa_sql_ident_mysql "$eu")
    errf=$(mktemp) || return 3
    # FLUSH PRIVILEGES 는 GRANT/ALTER 뒤에 불필요하고 RELOAD 권한을 요구하므로 넣지 않는다.
    # MySQL 은 ALTER USER ... IDENTIFIED BY 문을 general log/binlog 에서 재작성(마스킹)한다.
    if MYSQL_PWD="$ap" dbops-mysql --connect-timeout="$to" --ssl-mode="$ssl_mode" \
            -h "$host" -P "$port" -u "$au" --batch 2>"$errf" <<SQL
CREATE USER IF NOT EXISTS ${ident}@'%' IDENTIFIED BY ${lit};
ALTER USER ${ident}@'%' IDENTIFIED BY ${lit};
GRANT PROCESS, REPLICATION CLIENT, SELECT ON *.* TO ${ident}@'%';
SQL
    then
        xa_ok "MySQL ${eu} 계정 생성/갱신 명령 성공 — 아직 '검증'이 아님(로그인 프로브로 확정)."
    else
        xa_err "MySQL ${eu} 계정 생성/갱신 실패: $(xa_redact "$(tr -d '\r' < "$errf" | head -5 | tr '\n' ' ')")"
        rc=1
    fi
    rm -f "$errf"
    return $rc
}

# 서버측 TLS 강제 설정(읽기 전용 보고) — 검증 TLS 모드 판단 근거
xa_mysql_tls_report() {
    local host="${1-}" port="${2:-3306}" u="${3-}" p="${4-}" to="${5:-10}" ssl_mode="${6:-PREFERRED}"
    command -v dbops-mysql >/dev/null 2>&1 || return 3
    printf "SELECT CONCAT('require_secure_transport=', @@GLOBAL.require_secure_transport);\n" \
        | MYSQL_PWD="$p" dbops-mysql --connect-timeout="$to" --ssl-mode="$ssl_mode" \
            -h "$host" -P "$port" -u "$u" --batch --skip-column-names 2>/dev/null
}

# =============================================================================
# PostgreSQL
# =============================================================================
# exporter 자격증명으로 '실제 로그인 + 권한 프로브'. exporter 와 같은 sslmode 를 쓴다.
#   xa_pg_verify_login <host> <port> <user> <pass> [db] [timeout] [sslmode]
xa_pg_verify_login() {
    local host="${1-}" port="${2:-5432}" user="${3-}" pass="${4-}" db="${5:-postgres}" to="${6:-10}" sslmode="${7:-require}"
    command -v psql >/dev/null 2>&1 || { xa_err "psql CLI 부재 — exporter 로그인 미검증(성공으로 처리하지 않음)."; return 3; }
    [ -n "$host" ] && [ -n "$user" ] && [ -n "$pass" ] || { xa_err "PostgreSQL 검증 입력 부족 — 미검증."; return 3; }

    #   login         : 접속 자체 = pg_up
    #   in_recovery   : postgres_exporter 기본 쿼리
    #   stat_database : pg_monitor(pg_read_all_stats)
    #   stat_activity : 전체 세션 가시성(pg_monitor 없으면 자기 세션만 보인다)
    #   settings      : pg_read_all_settings
    local -a names=(login in_recovery stat_database stat_activity settings)
    local -a sqls=(
        'SELECT 1'
        'SELECT pg_is_in_recovery()'
        'SELECT count(*) FROM pg_stat_database'
        'SELECT count(*) FROM pg_stat_activity'
        'SELECT count(*) FROM pg_settings'
    )
    local i rc=0 errf reason
    errf=$(mktemp) || return 3
    for i in "${!names[@]}"; do
        if printf '%s;\n' "${sqls[$i]}" | PGPASSWORD="$pass" PGSSLMODE="$sslmode" PGCONNECT_TIMEOUT="$to" \
                psql -X -q -t -A -v ON_ERROR_STOP=1 -h "$host" -p "$port" -U "$user" -d "$db" -f - \
                >/dev/null 2>"$errf"; then
            printf 'PROBE %s ok\n' "${names[$i]}"
        else
            reason=$(xa_redact "$(tr -d '\r' < "$errf" | head -3 | tr '\n' ' ')")
            printf 'PROBE %s FAIL %s\n' "${names[$i]}" "$reason"
            if [ "${names[$i]}" = "login" ]; then rc=1; break; fi
            rc=2
        fi
    done
    rm -f "$errf"
    return $rc
}

# PG_EXPORTER_AUTO_DISCOVER_DATABASES=true 대응 — exporter 자격증명으로 각 DB 접속 가능
#   여부를 '보고'만 한다(권한 일괄 부여 없음, 읽기 전용).
#   xa_pg_verify_autodiscover <host> <port> <user> <pass> [exclude_csv] [timeout] [sslmode]
xa_pg_verify_autodiscover() {
    local host="${1-}" port="${2:-5432}" user="${3-}" pass="${4-}" \
          exclude="${5:-rdsadmin,template0,template1}" to="${6:-10}" sslmode="${7:-require}"
    command -v psql >/dev/null 2>&1 || return 3
    local dbs
    if ! dbs=$(printf 'SELECT datname FROM pg_database WHERE datallowconn AND NOT datistemplate;\n' \
            | PGPASSWORD="$pass" PGSSLMODE="$sslmode" PGCONNECT_TIMEOUT="$to" \
              psql -X -q -t -A -v ON_ERROR_STOP=1 -h "$host" -p "$port" -U "$user" -d postgres -f - 2>/dev/null); then
        printf 'PROBE autodiscover_list FAIL\n'
        return 2
    fi
    local d rc=0
    while IFS= read -r d; do
        d=$(printf '%s' "$d" | tr -d '\r')
        [ -n "$d" ] || continue
        case ",${exclude}," in *",${d},"*) printf 'PROBE db:%s skip(excluded)\n' "$d"; continue ;; esac
        if printf 'SELECT 1;\n' | PGPASSWORD="$pass" PGSSLMODE="$sslmode" PGCONNECT_TIMEOUT="$to" \
                psql -X -q -t -A -v ON_ERROR_STOP=1 -h "$host" -p "$port" -U "$user" -d "$d" -f - >/dev/null 2>&1; then
            printf 'PROBE db:%s ok\n' "$d"
        else
            printf 'PROBE db:%s FAIL(connect)\n' "$d"
            rc=2
        fi
    done <<EOF
$dbs
EOF
    return $rc
}

# PG 역할 생성/갱신(멱등). DDL 은 stdin 으로만 보낸다.
#   xa_pg_apply <host> <port> <admin_user> <admin_pass> <exp_user> <exp_pass> [db] [timeout] [sslmode]
xa_pg_apply() {
    local host="${1-}" port="${2:-5432}" au="${3-}" ap="${4-}" eu="${5-}" ep="${6-}" \
          db="${7:-postgres}" to="${8:-10}" sslmode="${9:-require}"
    command -v psql >/dev/null 2>&1 || { xa_err "psql CLI 부재 — PostgreSQL 계정 변경 미수행(DDL 호출 0회)."; return 3; }
    xa_valid_dbuser "$eu" || { xa_err "exporter 역할명에 허용되지 않은 문자 — 계정 변경 미수행."; return 3; }
    xa_valid_password "$ep" || { xa_err "exporter 비밀번호에 개행/탭 등 허용되지 않은 문자 또는 빈 값 — 계정 변경 미수행."; return 3; }
    { [ -n "$host" ] && [ -n "$au" ] && [ -n "$ap" ]; } || { xa_err "PostgreSQL 관리자 자격증명/엔드포인트 미확보 — DDL 호출 0회(관리자 대체 수집 금지)."; return 3; }

    local pwlit rolelit ident dbident errf rc=0
    pwlit=$(xa_sql_lit_pg "$ep")
    rolelit=$(xa_sql_lit_pg "$eu")
    ident=$(xa_sql_ident_pg "$eu")
    dbident=$(xa_sql_ident_pg "$db")
    errf=$(mktemp) || return 3
    # PostgreSQL 은 ALTER ROLE ... PASSWORD 를 서버 로그에서 마스킹하지 않는다.
    #   log_statement 를 끌 권한이 없을 수도 있으므로 DO 블록에서 예외를 삼켜 '가능하면' 끈다
    #   (트랜잭션 로컬 SET). 실패해도 ON_ERROR_STOP 에 걸리지 않는다.
    if PGPASSWORD="$ap" PGSSLMODE="$sslmode" PGCONNECT_TIMEOUT="$to" \
            psql -X -q -v ON_ERROR_STOP=1 -h "$host" -p "$port" -U "$au" -d "$db" -f - 2>"$errf" <<SQL
SET standard_conforming_strings = on;
DO \$xa_guard\$
BEGIN
    BEGIN
        EXECUTE 'SET log_statement = ''none''';
        EXECUTE 'SET log_min_duration_statement = -1';
    EXCEPTION WHEN others THEN
        NULL;   -- 로그 억제 권한이 없으면 그대로 진행(기능 요구사항 아님)
    END;
END
\$xa_guard\$;
DO \$xa_role\$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = ${rolelit}) THEN
        CREATE ROLE ${ident} LOGIN;
    END IF;
END
\$xa_role\$;
ALTER ROLE ${ident} LOGIN PASSWORD ${pwlit};
GRANT pg_monitor TO ${ident};
GRANT CONNECT ON DATABASE ${dbident} TO ${ident};
ALTER ROLE ${ident} SET statement_timeout = '30s';
ALTER ROLE ${ident} SET lock_timeout = '2s';
ALTER ROLE ${ident} SET idle_in_transaction_session_timeout = '60s';
SQL
    then
        xa_ok "PostgreSQL ${eu} 역할 생성/갱신 명령 성공 — 아직 '검증'이 아님(로그인 프로브로 확정)."
    else
        xa_err "PostgreSQL ${eu} 역할 생성/갱신 실패: $(xa_redact "$(tr -d '\r' < "$errf" | head -5 | tr '\n' ' ')")"
        rc=1
    fi
    rm -f "$errf"
    return $rc
}

# 서버측 TLS 강제 설정(읽기 전용 보고)
xa_pg_tls_report() {
    local host="${1-}" port="${2:-5432}" u="${3-}" p="${4-}" to="${5:-10}" sslmode="${6:-require}"
    command -v psql >/dev/null 2>&1 || return 3
    printf "SELECT 'rds.force_ssl='||coalesce(current_setting('rds.force_ssl', true),'unset');\n" \
        | PGPASSWORD="$p" PGSSLMODE="$sslmode" PGCONNECT_TIMEOUT="$to" \
          psql -X -q -t -A -h "$host" -p "$port" -U "$u" -d postgres -f - 2>/dev/null
}

# =============================================================================
# 프로브 결과 집계 — '전부 ok' 만 검증 성공으로 본다.
#   return 0 전부 ok / 1 로그인 실패 / 2 일부 실패 / 3 프로브 출력 없음(미검증)
# =============================================================================
xa_probe_verdict() {
    local out="${1-}"
    [ -n "$out" ] || return 3
    case "$out" in *'PROBE login FAIL'*) return 1 ;; esac
    case "$out" in *FAIL*) return 2 ;; esac
    case "$out" in *'PROBE login ok'*) return 0 ;; esac
    return 3
}
