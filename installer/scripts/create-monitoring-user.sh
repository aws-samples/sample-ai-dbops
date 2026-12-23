#!/usr/bin/env bash
# =============================================================================
# create-monitoring-user.sh
# 모니터링 전용 데이터베이스 사용자를 생성합니다.
# 각 엔진별 최소 권한만 부여하여 보안을 유지합니다.
# =============================================================================
set -euo pipefail

# -----------------------------------------------------------------------------
# 색상 정의 (Color definitions)
# -----------------------------------------------------------------------------
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# -----------------------------------------------------------------------------
# 사용법 출력 (Usage)
# -----------------------------------------------------------------------------
usage() {
    cat <<EOF
사용법: $0 <engine> [options]

데이터베이스 모니터링 전용 사용자를 생성합니다.
최소 권한 원칙(Principle of Least Privilege)에 따라 읽기 전용 + 상태 조회 권한만 부여합니다.

엔진 (Engines):
  mysql        MySQL / Aurora MySQL
  postgresql   PostgreSQL / Aurora PostgreSQL
  sqlserver    SQL Server (RDS)
  redis        Redis 6+ (ACL 기반)

옵션 (Options):
  -h, --host HOST         데이터베이스 호스트 (필수)
  -P, --port PORT         데이터베이스 포트 (기본값: 엔진별 기본 포트)
  -u, --admin-user USER   관리자 사용자명 (기본값: admin)
  -p, --admin-pass PASS   관리자 비밀번호 (또는 ADMIN_PASSWORD 환경변수)
  -m, --monitor-user USER 모니터링 사용자명 (기본값: monitor)
  -s, --monitor-pass PASS 모니터링 비밀번호 (또는 MONITOR_PASSWORD 환경변수)
  --dry-run               실제 실행 없이 SQL만 출력
  --databases-only        (sqlserver) 이미 있는 모니터링 로그인을 모든 사용자 데이터베이스에 다시 등록만 한다.
                          계정을 만든 뒤에 생긴 데이터베이스를 수집에 넣을 때 쓴다 (암호는 바꾸지 않는다)
  --no-table-read         (postgresql) 테이블 읽기 권한(pg_read_all_data)을 주지 않음. 기본은 줌 (PostgreSQL 14+)
  --help                  이 도움말 표시

예시:
  ADMIN_PASSWORD=<관리자-비밀번호> $0 mysql -h mydb.cluster-xxx.rds.amazonaws.com -u admin
  $0 postgresql -h pgdb.xxx.rds.amazonaws.com --dry-run
  ADMIN_PASSWORD="$DB_ADMIN_PASSWORD" $0 mysql -h mydb.xxx.rds.amazonaws.com

EOF
    exit 1
}

# -----------------------------------------------------------------------------
# 기본값 설정 (Defaults)
# -----------------------------------------------------------------------------
ENGINE=""
HOST=""
PORT=""
ADMIN_USER="admin"
ADMIN_PASS="${ADMIN_PASSWORD:-}"
MONITOR_USER="monitor"
MONITOR_PASS="${MONITOR_PASSWORD:-}"
DRY_RUN=false
DATABASES_ONLY=false        # SQL Server: 로그인은 그대로 두고 데이터베이스 등록만 다시 한다 (나중에 만든 데이터베이스용)
# PostgreSQL: 모니터링 계정에 테이블 읽기(pg_read_all_data)를 준다. 끄려면 --no-table-read 또는 MONITOR_TABLE_READ=off
TABLE_READ=true
case "${MONITOR_TABLE_READ:-on}" in off|false|no|0) TABLE_READ=false ;; esac

# -----------------------------------------------------------------------------
# 인자 파싱 (Argument parsing)
# -----------------------------------------------------------------------------
if [[ $# -lt 1 ]]; then
    usage
fi

ENGINE="$1"
shift

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--host)      HOST="$2"; shift 2 ;;
        -P|--port)      PORT="$2"; shift 2 ;;
        -u|--admin-user) ADMIN_USER="$2"; shift 2 ;;
        -p|--admin-pass) ADMIN_PASS="$2"; shift 2 ;;
        -m|--monitor-user) MONITOR_USER="$2"; shift 2 ;;
        -s|--monitor-pass) MONITOR_PASS="$2"; shift 2 ;;
        --dry-run)      DRY_RUN=true; shift ;;
        --databases-only) DATABASES_ONLY=true; shift ;;
        --no-table-read) TABLE_READ=false; shift ;;
        --help)         usage ;;
        *)              echo -e "${RED}오류: 알 수 없는 옵션 '$1'${NC}"; usage ;;
    esac
done

# -----------------------------------------------------------------------------
# 유효성 검사 (Validation)
# -----------------------------------------------------------------------------
if [[ -z "$HOST" ]]; then
    echo -e "${RED}오류: --host 옵션은 필수입니다.${NC}"
    exit 1
fi

if [[ -z "$MONITOR_PASS" ]]; then
    echo -e "${YELLOW}모니터링 사용자 비밀번호가 지정되지 않았습니다. 자동 생성합니다...${NC}"
    MONITOR_PASS=$(openssl rand -base64 24 | tr -d '/+=' | head -c 20)
    echo -e "${GREEN}생성된 비밀번호: ${MONITOR_PASS}${NC}"
    echo -e "${YELLOW}⚠ 이 비밀번호를 AWS Secrets Manager에 저장하세요.${NC}"
fi

# 엔진별 기본 포트 설정
case "$ENGINE" in
    mysql)      PORT="${PORT:-3306}" ;;
    postgresql) PORT="${PORT:-5432}" ;;
    sqlserver)  PORT="${PORT:-1433}" ;;
    redis)      PORT="${PORT:-6379}" ;;
    *)
        echo -e "${RED}오류: 지원하지 않는 엔진 '$ENGINE'${NC}"
        echo "지원 엔진: mysql, postgresql, sqlserver, redis"
        exit 1
        ;;
esac

echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}  모니터링 사용자 생성 - ${ENGINE^^}${NC}"
echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "  호스트: ${HOST}:${PORT}"
echo -e "  모니터링 사용자: ${MONITOR_USER}"
echo ""

# =============================================================================
# MySQL / Aurora MySQL
# =============================================================================
create_mysql_user() {
    # SELECT: 테이블 메트릭 수집을 위한 읽기 권한
    # PROCESS: 현재 실행 중인 쿼리 목록 조회 (SHOW PROCESSLIST)
    # REPLICATION CLIENT: 복제 지연(Replica Lag) 메트릭 수집
    local sql_password
    sql_password=${MONITOR_PASS//\\/\\\\}
    sql_password=${sql_password//\'/\'\'}
    local SQL=$(cat <<EOSQL
-- 모니터링 전용 사용자 생성 (Create monitoring user)
CREATE USER IF NOT EXISTS '${MONITOR_USER}'@'%' IDENTIFIED BY '${sql_password}';

-- SELECT: 테이블/스키마 통계 조회에 필요
GRANT SELECT ON *.* TO '${MONITOR_USER}'@'%';

-- PROCESS: SHOW PROCESSLIST 실행에 필요 (활성 쿼리 수, 대기 시간 등)
GRANT PROCESS ON *.* TO '${MONITOR_USER}'@'%';

-- REPLICATION CLIENT: SHOW SLAVE STATUS / SHOW REPLICA STATUS 실행에 필요
-- Aurora에서는 복제 지연 모니터링에 사용됨
GRANT REPLICATION CLIENT ON *.* TO '${MONITOR_USER}'@'%';

FLUSH PRIVILEGES;

-- 권한 확인
SHOW GRANTS FOR '${MONITOR_USER}'@'%';
EOSQL
    )

    if [[ "$DRY_RUN" == true ]]; then
        echo -e "${YELLOW}[DRY RUN] 실행될 SQL:${NC}"
        echo "$SQL"
        return
    fi

    if [[ -z "$ADMIN_PASS" ]]; then
        echo -e "${RED}오류: 관리자 비밀번호가 필요합니다. -p 옵션 또는 ADMIN_PASSWORD 환경변수를 사용하세요.${NC}"
        exit 1
    fi

    echo -e "${GREEN}MySQL 모니터링 사용자를 생성합니다...${NC}"
    if ! command -v dbops-mysql >/dev/null 2>&1; then
        echo -e "${RED}오류: dbops-mysql 명령이 없습니다. 호스트 설치(/usr/local/bin/dbops-mysql)를 먼저 확인하세요.${NC}"
        exit 1
    fi
    # SQL(모니터 계정 비밀번호 포함)은 argv 가 아닌 stdin 으로, 관리자 비밀번호는 MYSQL_PWD 로만 전달한다.
    printf '%s\n' "$SQL" | MYSQL_PWD="$ADMIN_PASS" dbops-mysql -h "$HOST" -P "$PORT" -u "$ADMIN_USER"
    echo -e "${GREEN}✅ MySQL 모니터링 사용자 생성 완료${NC}"
}

# =============================================================================
# PostgreSQL / Aurora PostgreSQL
# =============================================================================
create_postgresql_user() {
    # pg_monitor: PostgreSQL 10+ 기본 제공 역할
    # - pg_read_all_settings: 모든 설정 읽기
    # - pg_read_all_stats: 모든 통계 뷰 읽기
    # - pg_stat_scan_tables: 테이블 통계 읽기
    #
    # pg_read_all_data (PostgreSQL 14+ 기본 제공 역할): 모든 테이블 · 뷰 · 시퀀스 읽기 (쓰기 없음).
    #   AI 조사는 에이전트 계정이 없는 DB 를 이 모니터링 계정으로 조회한다. pg_monitor 만으로는 사용자 테이블의
    #   통계(pg_stats)와 실행 계획(EXPLAIN)을 읽지 못한다 (permission denied). MySQL 모니터링 계정의 SELECT ON *.* 와
    #   같은 범위다. 주지 않으려면 --no-table-read (또는 MONITOR_TABLE_READ=off): 그때 그 두 가지 조회는 실패한다.
    local PG_TABLE_READ_SQL="-- 테이블 읽기 권한을 주지 않았습니다 (--no-table-read)"
    if [[ "$TABLE_READ" == true ]]; then
        PG_TABLE_READ_SQL=$(cat <<EOSQL
-- 테이블 읽기 (AI 조사의 테이블 통계 · 실행 계획 조회용). PostgreSQL 13 이하에는 이 역할이 없어 건너뛴다.
DO \$\$
BEGIN
    IF current_setting('server_version_num')::int >= 140000 THEN
        EXECUTE 'GRANT pg_read_all_data TO ${MONITOR_USER}';
    ELSE
        RAISE NOTICE 'PostgreSQL 13 이하: pg_read_all_data 역할이 없어 테이블 읽기 권한을 주지 않았습니다.';
    END IF;
END
\$\$;
EOSQL
        )
    fi
    local SQL=$(cat <<EOSQL
-- 모니터링 전용 역할 생성 (Create monitoring role)
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${MONITOR_USER}') THEN
        CREATE ROLE ${MONITOR_USER} LOGIN PASSWORD '${MONITOR_PASS}';
    END IF;
END
\$\$;

-- pg_monitor: PostgreSQL 내장 역할로, 모든 통계/상태 정보 읽기 권한 포함
-- pg_read_all_settings + pg_read_all_stats + pg_stat_scan_tables를 포함함
GRANT pg_monitor TO ${MONITOR_USER};

-- 각 데이터베이스의 스키마 정보 조회를 위한 CONNECT 권한
-- (postgres_exporter가 pg_stat_* 뷰에 접근하는 데 필요)
GRANT CONNECT ON DATABASE postgres TO ${MONITOR_USER};

${PG_TABLE_READ_SQL}
-- pg_stat_statements: 쿼리별 통계 뷰. AI 조사의 "상위 쿼리" 도구가 읽는다. RDS · Aurora 는 라이브러리를 기본으로
-- 올려 두므로 확장만 만들면 된다. 만들지 못해도(권한 · 라이브러리 없음) 계정 생성은 계속한다.
DO \$\$
BEGIN
    CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'pg_stat_statements 확장을 만들지 못했습니다 (%). 쿼리 통계는 이 확장이 있어야 조회됩니다.', SQLERRM;
END
\$\$;

-- 모니터링 쿼리 세션 가드(R-1): exporter 쿼리 단위 타임아웃을 지정할 수 없으므로
-- 역할 단위 ALTER ROLE SET으로 대체. deep tier 집계 쿼리를 포괄하되 상한을 둔다.
ALTER ROLE ${MONITOR_USER} SET statement_timeout = '30s';
ALTER ROLE ${MONITOR_USER} SET lock_timeout = '2s';
ALTER ROLE ${MONITOR_USER} SET idle_in_transaction_session_timeout = '60s';

-- 확인
SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcanlogin
FROM pg_roles WHERE rolname = '${MONITOR_USER}';
EOSQL
    )

    if [[ "$DRY_RUN" == true ]]; then
        echo -e "${YELLOW}[DRY RUN] 실행될 SQL:${NC}"
        echo "$SQL"
        return
    fi

    if [[ -z "$ADMIN_PASS" ]]; then
        echo -e "${RED}오류: 관리자 비밀번호가 필요합니다. -p 옵션 또는 ADMIN_PASSWORD 환경변수를 사용하세요.${NC}"
        exit 1
    fi

    echo -e "${GREEN}PostgreSQL 모니터링 사용자를 생성합니다...${NC}"
    PGPASSWORD="$ADMIN_PASS" psql -h "$HOST" -p "$PORT" -U "$ADMIN_USER" -d postgres -c "$SQL"
    echo -e "${GREEN}✅ PostgreSQL 모니터링 사용자 생성 완료${NC}"
}

# =============================================================================
# SQL Server (RDS)
# =============================================================================
create_sqlserver_user() {
    # VIEW SERVER STATE: 서버 수준 DMV (Dynamic Management Views) 조회
    #   - sys.dm_exec_requests, sys.dm_os_wait_stats 등
    # VIEW ANY DEFINITION: 모든 객체 메타데이터 조회
    #   - 테이블 크기, 인덱스 정보 등
    # 데이터베이스 단위 지표(인덱스 사용, Query Store, 파일 크기, 조각화)는 그 데이터베이스에 들어갈 수 있어야 읽는다.
    #   - RDS 는 마스터 사용자가 CONNECT ANY DATABASE 를 줄 수 없다 ("Grantor does not have GRANT permission", 2026-12-05 실측).
    #     그래서 사용자 데이터베이스마다 이 로그인을 사용자로 등록하고 VIEW DATABASE STATE 를 준다.
    #   - RDS 가 아닌 SQL Server 에서는 CONNECT ANY DATABASE 가 통하므로 그것도 시도한다 (실패해도 계속).
    #   - 나중에 만든 데이터베이스에는 자동으로 등록되지 않는다 (RDS 는 model 데이터베이스를 열 수 없다):
    #     이 스크립트를 --databases-only 로 다시 실행한다. 등록되지 않은 데이터베이스는 수집기의
    #     sqlserver_std_database_access_accessible 지표가 0 이다.
    local REGISTER_SQL=$(cat <<EOSQL
-- 모든 사용자 데이터베이스에 사용자 등록 (Register the login in every user database)
SET NOCOUNT ON;
IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'${MONITOR_USER}')
BEGIN
    RAISERROR(N'로그인 ${MONITOR_USER} 이(가) 없습니다. --databases-only 없이 먼저 계정을 만드세요.', 16, 1);
    RETURN;
END;
DECLARE @db sysname, @stmt nvarchar(max), @ok int = 0, @failed int = 0;
DECLARE dbs CURSOR LOCAL FAST_FORWARD FOR
    SELECT name FROM sys.databases
    WHERE database_id > 4 AND name <> N'rdsadmin' AND state = 0 AND is_read_only = 0
    ORDER BY name;
OPEN dbs; FETCH NEXT FROM dbs INTO @db;
WHILE @@FETCH_STATUS = 0
BEGIN
    SET @stmt = N'USE ' + QUOTENAME(@db) + N';
        IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N''${MONITOR_USER}'')
            CREATE USER [${MONITOR_USER}] FOR LOGIN [${MONITOR_USER}];
        GRANT VIEW DATABASE STATE TO [${MONITOR_USER}];';
    BEGIN TRY
        EXEC sys.sp_executesql @stmt;
        SET @ok += 1; PRINT N'데이터베이스 등록: ' + @db;
    END TRY
    BEGIN CATCH
        SET @failed += 1; PRINT N'데이터베이스 등록 실패: ' + @db + N' — ' + ERROR_MESSAGE();
    END CATCH;
    FETCH NEXT FROM dbs INTO @db;
END;
CLOSE dbs; DEALLOCATE dbs;
PRINT N'사용자 데이터베이스 등록 ' + CAST(@ok AS nvarchar(10)) + N'개, 실패 ' + CAST(@failed AS nvarchar(10)) + N'개';
EOSQL
    )

    local SQL=$(cat <<EOSQL
-- 모니터링 전용 로그인 생성 (Create monitoring login)
IF NOT EXISTS (SELECT * FROM sys.server_principals WHERE name = '${MONITOR_USER}')
BEGIN
    CREATE LOGIN [${MONITOR_USER}] WITH PASSWORD = '${MONITOR_PASS}';
END

-- master DB에 사용자 매핑. RDS 에서는 마스터 사용자가 master 데이터베이스에 사용자를 만들 수 없다
-- ("User does not have permission to perform this action"): 실패해도 계속한다. 서버 수준 권한은 로그인에 주므로
-- 이 사용자가 없어도 서버 범위 지표는 읽힌다.
USE master;
BEGIN TRY
    IF NOT EXISTS (SELECT * FROM sys.database_principals WHERE name = '${MONITOR_USER}')
        CREATE USER [${MONITOR_USER}] FOR LOGIN [${MONITOR_USER}];
END TRY
BEGIN CATCH
    PRINT N'master 데이터베이스에는 사용자를 만들 수 없습니다 (RDS 에서는 정상)';
END CATCH;

-- VIEW SERVER STATE: DMV(동적 관리 뷰) 조회에 필수
-- 활성 세션, 대기 통계, 메모리 사용량 등 성능 메트릭 수집
-- SQL Server 2022+ 문서는 VIEW SERVER PERFORMANCE STATE 를 요구하지만, 그 권한은 VIEW SERVER STATE 에 포함된다.
-- 그래서 모든 버전에 이 한 줄로 충분하다(2022+ 에서 더 좁히는 방법: optional-gap-completion-20261015.yaml 머리 주석).
GRANT VIEW SERVER STATE TO [${MONITOR_USER}];

-- VIEW ANY DEFINITION: 객체 정의 메타데이터 읽기
-- 데이터베이스 크기, 테이블 수, 인덱스 상태 등 조회
GRANT VIEW ANY DEFINITION TO [${MONITOR_USER}];

-- CONNECT ANY DATABASE: 모든 DB에 연결 (나중에 만든 데이터베이스 포함). RDS 에서는 줄 수 없다: 실패해도 계속하고,
-- 아래에서 데이터베이스마다 사용자로 등록한다.
BEGIN TRY
    GRANT CONNECT ANY DATABASE TO [${MONITOR_USER}];
    PRINT N'CONNECT ANY DATABASE 부여됨';
END TRY
BEGIN CATCH
    PRINT N'CONNECT ANY DATABASE 는 줄 수 없습니다 (RDS 에서는 정상) — 데이터베이스마다 등록합니다';
END CATCH;

-- 권한 확인
SELECT dp.permission_name, dp.state_desc
FROM sys.server_permissions dp
JOIN sys.server_principals sp ON dp.grantee_principal_id = sp.principal_id
WHERE sp.name = '${MONITOR_USER}';
GO
${REGISTER_SQL}
EOSQL
    )
    if [[ "$DATABASES_ONLY" == true ]]; then
        SQL="$REGISTER_SQL"
    fi

    if [[ "$DRY_RUN" == true ]]; then
        echo -e "${YELLOW}[DRY RUN] 실행될 SQL:${NC}"
        echo "$SQL"
        return
    fi

    if [[ -z "$ADMIN_PASS" ]]; then
        echo -e "${RED}오류: 관리자 비밀번호가 필요합니다. -p 옵션 또는 ADMIN_PASSWORD 환경변수를 사용하세요.${NC}"
        exit 1
    fi

    if [[ "$DATABASES_ONLY" == true ]]; then
        echo -e "${GREEN}SQL Server 모니터링 로그인을 사용자 데이터베이스에 다시 등록합니다...${NC}"
    else
        echo -e "${GREEN}SQL Server 모니터링 사용자를 생성합니다...${NC}"
    fi
    # -b: SQL 오류가 나면 0 이 아닌 코드로 끝난다 (전에는 실패해도 "완료" 로 끝났다). GO 로 나눈 배치를 쓰므로 -Q 대신 표준 입력으로 넘긴다
    printf '%s\n' "$SQL" | SQLCMDPASSWORD="$ADMIN_PASS" sqlcmd -S "$HOST,$PORT" -U "$ADMIN_USER" -b
    if [[ "$DATABASES_ONLY" == true ]]; then
        echo -e "${GREEN}✅ SQL Server 모니터링 로그인의 데이터베이스 등록 완료${NC}"
    else
        echo -e "${GREEN}✅ SQL Server 모니터링 사용자 생성 완료${NC}"
    fi
}

# =============================================================================
# Redis 6+ (ACL 기반)
# =============================================================================
create_redis_user() {
    # Redis 6 미만: 인증이 단일 비밀번호 기반이므로 별도 사용자 불필요
    # Redis 6+: ACL 시스템으로 사용자별 명령어 제한 가능
    # +ping: 연결 확인
    # +info: 서버 상태 정보 조회 (메모리, 클라이언트, 복제 등)
    # +config|get: 설정 읽기 (maxmemory 등)
    # +cluster|info: 클러스터 상태 조회
    # +slowlog: 느린 쿼리 로그 조회
    # +latency: 지연 시간 통계
    # +dbsize: DB 키 수 조회

    local COMMANDS=$(cat <<EOCMD
-- Redis 6+ ACL 설정 (Redis 6+ ACL configuration)
-- 모니터링에 필요한 읽기 전용 명령어만 허용

ACL SETUSER ${MONITOR_USER} on >${MONITOR_PASS} ~* &* +ping +info +config|get +cluster|info +slowlog +latency +dbsize +client|list +memory|stats +commandstats

-- 확인
ACL LIST
ACL GETUSER ${MONITOR_USER}
EOCMD
    )

    if [[ "$DRY_RUN" == true ]]; then
        echo -e "${YELLOW}[DRY RUN] 실행될 Redis 명령어:${NC}"
        echo "$COMMANDS"
        echo ""
        echo -e "${YELLOW}참고: Redis 5 이하에서는 별도 사용자 생성이 불필요합니다.${NC}"
        echo -e "${YELLOW}ElastiCache Redis 6+에서는 콘솔이나 CLI로 사용자를 생성할 수 있습니다:${NC}"
        echo "  aws elasticache create-user \\"
        echo "    --user-id ${MONITOR_USER} \\"
        echo "    --user-name ${MONITOR_USER} \\"
        echo "    --engine redis \\"
        echo "    --access-string 'on ~* &* +@read +ping +info +config|get +cluster|info +slowlog +latency +dbsize' \\"
        echo "    --passwords '${MONITOR_PASS}'"
        return
    fi

    if [[ -z "$ADMIN_PASS" ]]; then
        echo -e "${YELLOW}Redis AUTH 비밀번호가 없으면 인증 없이 연결합니다.${NC}"
    else
        # 비밀번호는 CLI 인자(-a) 대신 REDISCLI_AUTH 환경변수로 전달하여 ps 노출 방지
        export REDISCLI_AUTH="$ADMIN_PASS"
    fi

    echo -e "${GREEN}Redis 모니터링 사용자를 생성합니다 (Redis 6+ ACL)...${NC}"
    redis-cli -h "$HOST" -p "$PORT" \
        ACL SETUSER "$MONITOR_USER" on ">${MONITOR_PASS}" '~*' '&*' \
        +ping +info '+config|get' '+cluster|info' +slowlog +latency +dbsize '+client|list' '+memory|stats'

    echo -e "${GREEN}✅ Redis 모니터링 사용자 생성 완료${NC}"
    echo ""
    echo -e "${YELLOW}ElastiCache 사용 시 AWS CLI로 사용자 그룹에 추가하세요:${NC}"
    echo "  aws elasticache create-user-group --user-group-id monitoring-group --user-ids default ${MONITOR_USER}"
}

# =============================================================================
# 엔진별 함수 실행 (Execute engine-specific function)
# =============================================================================
case "$ENGINE" in
    mysql)      create_mysql_user ;;
    postgresql) create_postgresql_user ;;
    sqlserver)  create_sqlserver_user ;;
    redis)      create_redis_user ;;
esac

# 설치 콘솔(console/lib/mkuser.py)은 비밀 저장까지 직접 하고 자기 안내를 따로 찍는다. 그때는 손으로 하라는 안내를 내지 않는다.
if [[ "${DBMON_CALLER_STORES_SECRET:-}" != "1" ]]; then
    echo ""
    echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -e "${GREEN}다음 단계:${NC}"
    echo -e "  1. 비밀번호를 AWS Secrets Manager에 저장하세요:"
    echo -e "     aws secretsmanager create-secret --name db-monitoring/${ENGINE}/${MONITOR_USER} --secret-string '${MONITOR_PASS}'"
    echo -e "  2. config.yaml에 시크릿 ARN을 설정하세요"
    echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
fi
