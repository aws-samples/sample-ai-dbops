-- ═══════════════════════════════════════════════════════════════════════════
-- ⚠️ 실행 전 필수: <CHANGE_ME_*> 플레이스홀더를 실제 비밀번호로 교체하세요.
--    교체하지 않고 실행하면 '<CHANGE_ME_...>' 문자열이 literal 비밀번호로 등록되어
--    Secrets Manager의 실제 비밀번호와 불일치 → AI 에이전트 DB 접속 실패.
--
-- 권장(자동): Secrets Manager에서 비밀번호를 조회해 치환 후 실행
--   RO_PW=$(aws secretsmanager get-secret-value --secret-id <readonly-secret> \
--            --query SecretString --output text | python3 -c "import sys,json;print(json.load(sys.stdin)['password'])")
--   AC_PW=$(aws secretsmanager get-secret-value --secret-id <action-secret> ... )
--   sed -e "s/<CHANGE_ME_READONLY_PW>/${RO_PW}/g" -e "s/<CHANGE_ME_ACTION_PW>/${AC_PW}/g" \
--       create_db_users.sql | psql -h <endpoint> -U <admin> -d <db>
--
-- 안전장치: 실행 스크립트에서 아래로 미치환 여부를 먼저 검사하세요.
--   grep -q 'CHANGE_ME' create_db_users.sql && { echo "CHANGE_ME 미치환 — 중단"; exit 1; }
-- ═══════════════════════════════════════════════════════════════════════════

-- ─────────────────────────────────────────────────────────────────────
-- AIOps Agent DB 사용자 생성 스크립트
-- ─────────────────────────────────────────────────────────────────────
-- 엔진별로 readonly(진단) 및 action(실행) 사용자를 생성합니다.
-- Secrets Manager에 credential을 저장한 후 db_config.yaml에 ARN을 등록하세요.
-- ─────────────────────────────────────────────────────────────────────


-- ═══════════════════════════════════════════════════════════════════════
-- PostgreSQL (Aurora PostgreSQL)
-- ═══════════════════════════════════════════════════════════════════════

-- [H-D] 안전장치: <CHANGE_ME_*> 를 치환하지 않고 psql 로 그대로 실행하면 즉시 중단.
--   (sed 치환 없이 실행 시 아래 CREATE ROLE 의 리터럴 '<CHANGE_ME...>' 등록을 방지)
\set ON_ERROR_STOP on
DO $$
BEGIN
    IF '<CHANGE_ME_READONLY_PW>' = '<CHANGE_ME' || '_READONLY_PW>'
       OR '<CHANGE_ME_ACTION_PW>' = '<CHANGE_ME' || '_ACTION_PW>' THEN
        RAISE EXCEPTION 'CHANGE_ME 플레이스홀더가 치환되지 않았습니다. 실제 비밀번호로 치환 후 실행하세요.';
    END IF;
END $$;

-- 1. Readonly 사용자 (진단 전용)
CREATE ROLE dbagent_readonly WITH LOGIN PASSWORD '<CHANGE_ME_READONLY_PW>';

-- pg_stat_statements 접근 허용
GRANT pg_monitor TO dbagent_readonly;
-- pg_stat_activity, pg_stat_replication 등 시스템 뷰 읽기
GRANT pg_read_all_stats TO dbagent_readonly;
-- 모든 스키마의 테이블 읽기 (진단 쿼리용)
GRANT USAGE ON SCHEMA public TO dbagent_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO dbagent_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO dbagent_readonly;

-- statement_timeout 설정 (안전장치)
ALTER ROLE dbagent_readonly SET statement_timeout = '30s';
ALTER ROLE dbagent_readonly SET lock_timeout = '10s';

-- 2. Action 사용자 (DDL 실행용)
CREATE ROLE dbagent_action WITH LOGIN PASSWORD '<CHANGE_ME_ACTION_PW>';

-- 인덱스 생성, VACUUM, ANALYZE 권한
GRANT pg_monitor TO dbagent_action;
GRANT USAGE ON SCHEMA public TO dbagent_action;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO dbagent_action;
GRANT CREATE ON SCHEMA public TO dbagent_action;
-- 세션 종료 권한
GRANT pg_signal_backend TO dbagent_action;

-- statement_timeout 설정
ALTER ROLE dbagent_action SET statement_timeout = '300s';
ALTER ROLE dbagent_action SET lock_timeout = '30s';


-- ═══════════════════════════════════════════════════════════════════════
-- MySQL (Aurora MySQL)
-- ═══════════════════════════════════════════════════════════════════════

-- 1. Readonly 사용자 (진단 전용)
CREATE USER 'dbagent_readonly'@'%' IDENTIFIED BY '<CHANGE_ME_READONLY_PW>';

-- 시스템 테이블 및 performance_schema 읽기
GRANT SELECT ON performance_schema.* TO 'dbagent_readonly'@'%';
GRANT SELECT ON information_schema.* TO 'dbagent_readonly'@'%';
GRANT SELECT ON mysql.innodb_index_stats TO 'dbagent_readonly'@'%';
GRANT SELECT ON mysql.innodb_table_stats TO 'dbagent_readonly'@'%';
GRANT PROCESS ON *.* TO 'dbagent_readonly'@'%';
GRANT REPLICATION CLIENT ON *.* TO 'dbagent_readonly'@'%';
-- 사용자 테이블 읽기
GRANT SELECT ON production.* TO 'dbagent_readonly'@'%';

-- 2. Action 사용자 (DDL 실행용)
CREATE USER 'dbagent_action'@'%' IDENTIFIED BY '<CHANGE_ME_ACTION_PW>';

-- 진단 권한 포함
GRANT SELECT ON performance_schema.* TO 'dbagent_action'@'%';
GRANT SELECT ON information_schema.* TO 'dbagent_action'@'%';
GRANT PROCESS ON *.* TO 'dbagent_action'@'%';
GRANT REPLICATION CLIENT ON *.* TO 'dbagent_action'@'%';
-- DDL 실행 권한
GRANT INDEX ON production.* TO 'dbagent_action'@'%';
GRANT ALTER ON production.* TO 'dbagent_action'@'%';
GRANT SELECT ON production.* TO 'dbagent_action'@'%';
-- 세션 종료 (KILL) 및 동적 변수 변경
-- SUPER는 MySQL 8.0에서 수십 개 세부 권한의 집합체이며 Aurora MySQL에서는 부여가 제한됨.
-- KILL SESSION 및 동적 시스템 변수 변경에 필요한 최소 권한만 부여한다.
--   - CONNECTION_ADMIN: 다른 세션 KILL, max_connections 초과 연결 등
--   - SYSTEM_VARIABLES_ADMIN: 글로벌 동적 변수 변경
GRANT SYSTEM_VARIABLES_ADMIN ON *.* TO 'dbagent_action'@'%';
GRANT CONNECTION_ADMIN ON *.* TO 'dbagent_action'@'%';

FLUSH PRIVILEGES;


-- ═══════════════════════════════════════════════════════════════════════
-- SQL Server (RDS SQL Server)
-- ═══════════════════════════════════════════════════════════════════════

-- 1. Readonly 사용자 (진단 전용)
CREATE LOGIN dbagent_readonly WITH PASSWORD = '<CHANGE_ME_READONLY_PW>';
USE production;
CREATE USER dbagent_readonly FOR LOGIN dbagent_readonly;

-- DMV 접근 권한
GRANT VIEW SERVER STATE TO dbagent_readonly;
GRANT VIEW DATABASE STATE TO dbagent_readonly;
-- 시스템 카탈로그 읽기
GRANT SELECT ON sys.dm_exec_query_stats TO dbagent_readonly;
GRANT SELECT ON sys.dm_exec_sql_text TO dbagent_readonly;
GRANT SELECT ON sys.dm_exec_query_plan TO dbagent_readonly;
GRANT SELECT ON sys.dm_os_wait_stats TO dbagent_readonly;
GRANT SELECT ON sys.dm_db_index_usage_stats TO dbagent_readonly;
GRANT SELECT ON sys.dm_db_index_physical_stats TO dbagent_readonly;
GRANT SELECT ON sys.dm_tran_locks TO dbagent_readonly;
GRANT SELECT ON sys.dm_exec_sessions TO dbagent_readonly;
GRANT SELECT ON sys.dm_exec_requests TO dbagent_readonly;

-- 2. Action 사용자 (DDL 실행용)
CREATE LOGIN dbagent_action WITH PASSWORD = '<CHANGE_ME_ACTION_PW>';
USE production;
CREATE USER dbagent_action FOR LOGIN dbagent_action;

-- 진단 권한 포함
GRANT VIEW SERVER STATE TO dbagent_action;
GRANT VIEW DATABASE STATE TO dbagent_action;
-- DDL 실행 권한
-- R7-AI-015: 'GRANT CREATE INDEX' 는 유효하지 않은 T-SQL. 인덱스 생성/변경은 대상 테이블의 ALTER 권한으로 충분하다.
GRANT ALTER ON SCHEMA::dbo TO dbagent_action;
-- 통계 갱신(UPDATE STATISTICS)은 위의 ALTER ON SCHEMA::dbo 로 충분 (M-4: 서버 레벨 과잉권한 제거, 최소권한)
-- 세션 종료
GRANT ALTER ANY CONNECTION TO dbagent_action;
