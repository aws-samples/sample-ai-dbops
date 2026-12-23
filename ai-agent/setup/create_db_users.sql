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

-- ─────────────────────────────────────────────────────────────────────────────
-- DB Operations Agent 전용 사용자 생성
--
-- 최소 권한 원칙에 따라 두 가지 역할을 분리합니다:
-- 1. dbagent_readonly: 진단 전용 (읽기만 가능)
-- 2. dbagent_action: 제한적 쓰기 (인덱스 생성, VACUUM 등)
--
-- 실행 방법:
--   psql -h <endpoint> -U postgres -d <dbname> -v readonly_password='<ro_pw>' -v action_password='<act_pw>' -f create_db_users.sql
--
-- 주의:
--   - PASSWORD는 Secrets Manager에 저장된 값으로 교체하세요
--   - pg_maintain 권한은 PostgreSQL 16+ 전용입니다
--   - PostgreSQL 15 이하에서는 superuser가 VACUUM/ANALYZE 실행 권한을 부여해야 합니다
-- ─────────────────────────────────────────────────────────────────────────────

-- ─────────────────────────────────────────────────────────────────────────────
-- 🔐 SEC-5: 패스워드 미변경 방어 (아래 두 변수를 반드시 지정, 미지정/기본값이면 즉시 중단)
--   psql -h <endpoint> -U postgres -d <dbname> \\
--        -v readonly_password='<readonly_pw>' -v action_password='<action_pw>' \\
--        -f create_db_users.sql
-- ─────────────────────────────────────────────────────────────────────────────
\set ON_ERROR_STOP on
SELECT CASE WHEN :'readonly_password' = 'CHANGE_ME_USE_SECRETS_MANAGER'
       THEN 1/0 ELSE 1 END AS _guard_readonly_password_must_be_set;
SELECT CASE WHEN :'action_password' = 'CHANGE_ME_USE_SECRETS_MANAGER'
       THEN 1/0 ELSE 1 END AS _guard_action_password_must_be_set;

-- ═══════════════════════════════════════════════════════════════════════════════
-- 1. 읽기 전용 진단 사용자
-- ═══════════════════════════════════════════════════════════════════════════════

-- 역할 생성
CREATE ROLE dbagent_readonly LOGIN PASSWORD :'readonly_password';

-- pg_monitor: pg_stat_* 뷰 접근 권한 (pg_stat_statements 포함)
GRANT pg_monitor TO dbagent_readonly;

-- 모든 테이블에 대한 SELECT 권한 (현재 존재하는 테이블)
GRANT SELECT ON ALL TABLES IN SCHEMA public TO dbagent_readonly;

-- 이후 생성되는 테이블에도 자동으로 SELECT 권한 부여
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT ON TABLES TO dbagent_readonly;

-- pg_stat_statements 확장 사용 권한
GRANT USAGE ON SCHEMA public TO dbagent_readonly;

-- 추가 스키마가 있는 경우 (필요시 추가)
-- GRANT USAGE ON SCHEMA myschema TO dbagent_readonly;
-- GRANT SELECT ON ALL TABLES IN SCHEMA myschema TO dbagent_readonly;


-- ═══════════════════════════════════════════════════════════════════════════════
-- 2. Action 사용자 (제한적 쓰기)
-- ═══════════════════════════════════════════════════════════════════════════════

-- 역할 생성
CREATE ROLE dbagent_action LOGIN PASSWORD :'action_password';

-- pg_monitor: 진단 뷰 접근 (Action 전후 상태 확인 필요)
GRANT pg_monitor TO dbagent_action;

-- pg_maintain: VACUUM/ANALYZE 실행 권한 (PostgreSQL 16+)
-- PostgreSQL 15 이하에서는 이 줄을 주석 처리하고 아래 대안을 사용하세요
GRANT pg_maintain TO dbagent_action;

-- 인덱스 생성을 위한 CREATE 권한
GRANT CREATE ON SCHEMA public TO dbagent_action;

-- 테이블 SELECT 권한 (EXPLAIN, 사전 검증에 필요)
GRANT SELECT ON ALL TABLES IN SCHEMA public TO dbagent_action;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT ON TABLES TO dbagent_action;

-- 스키마 사용 권한
GRANT USAGE ON SCHEMA public TO dbagent_action;


-- ═══════════════════════════════════════════════════════════════════════════════
-- 3. 보안 제한
-- ═══════════════════════════════════════════════════════════════════════════════

-- 연결 제한 (선택사항)
ALTER ROLE dbagent_readonly CONNECTION LIMIT 3;
ALTER ROLE dbagent_action CONNECTION LIMIT 2;

-- statement_timeout 기본값 설정 (안전장치)
ALTER ROLE dbagent_readonly SET statement_timeout = '30s';
ALTER ROLE dbagent_action SET statement_timeout = '60s';

-- lock_timeout 설정 (데드락 방지)
ALTER ROLE dbagent_action SET lock_timeout = '10s';


-- ═══════════════════════════════════════════════════════════════════════════════
-- 4. 검증
-- ═══════════════════════════════════════════════════════════════════════════════

-- 생성된 역할 확인
SELECT
    rolname,
    rolsuper,
    rolinherit,
    rolcreaterole,
    rolcreatedb,
    rolcanlogin,
    rolconnlimit
FROM pg_roles
WHERE rolname LIKE 'dbagent_%';

-- 권한 확인
SELECT
    grantee,
    privilege_type,
    table_schema,
    table_name
FROM information_schema.role_table_grants
WHERE grantee LIKE 'dbagent_%'
ORDER BY grantee, table_schema, table_name
LIMIT 20;


-- ═══════════════════════════════════════════════════════════════════════════════
-- PostgreSQL 15 이하 대안 (pg_maintain이 없는 경우)
-- ═══════════════════════════════════════════════════════════════════════════════

-- 아래는 PostgreSQL 15 이하에서 사용하세요:
-- (superuser로 실행해야 합니다)
--
-- -- VACUUM/ANALYZE를 위한 함수 래퍼
-- CREATE OR REPLACE FUNCTION public.agent_vacuum_analyze(
--     p_schema text, p_table text
-- ) RETURNS void
-- LANGUAGE plpgsql
-- SECURITY DEFINER  -- superuser 권한으로 실행
-- SET search_path = pg_catalog
-- AS $$
-- BEGIN
--     -- 식별자 검증
--     IF p_schema !~ '^[A-Za-z_][A-Za-z0-9_]*$' THEN
--         RAISE EXCEPTION 'Invalid schema name: %', p_schema;
--     END IF;
--     IF p_table !~ '^[A-Za-z_][A-Za-z0-9_]*$' THEN
--         RAISE EXCEPTION 'Invalid table name: %', p_table;
--     END IF;
--
--     EXECUTE format('VACUUM ANALYZE %I.%I', p_schema, p_table);
-- END;
-- $$;
--
-- GRANT EXECUTE ON FUNCTION public.agent_vacuum_analyze(text, text) TO dbagent_action;
