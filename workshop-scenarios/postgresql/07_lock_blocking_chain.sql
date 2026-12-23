-- =============================================================================
-- Case 07: Lock Blocking Chain  [감지계층: 커스텀 메트릭]
-- 3개 세션이 같은 행을 UPDATE 하며 앞선 두 세션이 커밋하지 않아
-- 잠금 대기 체인(A → B → C)이 형성된다.
-- 감지: 커스텀 쿼리 pg_blocking_pids() 기반 블로킹 체인
-- 대상: Aurora PostgreSQL / RDS for PostgreSQL (PG 14+)
-- =============================================================================
--
-- ★ 이 케이스는 다중 세션이 필요하다. 이 파일은 (A) 스키마/초기데이터/감지 뷰만
--   담당한다. 실제 문제 유발은 아래 별도 세션 파일을 서로 다른 터미널에서
--   "순서대로" 실행한다:
--     터미널1: 07_lock_blocking_chain_sessionA.sql   (먼저)
--     터미널2: 07_lock_blocking_chain_sessionB.sql   (다음)
--     터미널3: 07_lock_blocking_chain_sessionC.sql   (마지막, 대기 발생)
--   그런 다음 아무 세션(또는 4번째 관찰 세션)에서 (D) 감지 쿼리를 실행한다.

-- -----------------------------------------------------------------------------
-- (A) 스키마 + 감지 뷰
-- -----------------------------------------------------------------------------
CREATE SCHEMA IF NOT EXISTS workshop_07;
SET search_path TO workshop_07;

CREATE TABLE IF NOT EXISTS accounts (
    id       bigint         NOT NULL PRIMARY KEY,
    balance  numeric(14,2)  NOT NULL
);

-- (B) 초기 데이터: 결정론적 소량 (행 잠금 경합만 필요)
INSERT INTO accounts (id, balance)
SELECT g, 1000.00
FROM generate_series(1, 10) AS g
ON CONFLICT (id) DO NOTHING;

-- (D-view) 블로킹 체인 커스텀 감지 뷰
CREATE OR REPLACE VIEW blocking_chain AS
SELECT  blocked.pid                                   AS blocked_pid,
        blocked.usename                               AS blocked_user,
        blocked.query                                 AS blocked_query,
        blocked.wait_event_type,
        blocked.wait_event,
        blocker_pid                                   AS blocking_pid,
        blocker.query                                 AS blocking_query,
        blocker.state                                 AS blocking_state
FROM pg_stat_activity AS blocked
CROSS JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS blocker_pid
JOIN pg_stat_activity AS blocker ON blocker.pid = blocker_pid
WHERE cardinality(pg_blocking_pids(blocked.pid)) > 0;

-- =============================================================================
-- (C) 문제 유발: 별도 세션 파일로 분리 (sessionA → sessionB → sessionC 순서)
--     세부 실행 순서는 각 세션 파일 상단 주석 참고.
-- =============================================================================

-- =============================================================================
-- (D) 감지 방법  (관찰 세션에서 실행)
-- -----------------------------------------------------------------------------
-- 계층      : 블로킹 '카운트'는 ① AWS 기본에도 존재(PI num_blocked_sessions/blocked_transactions).
--             '누가 누구를 막는가'의 체인 트리(pg_blocking_pids 기반)만 커스텀 고유.
-- 커스텀 쿼리:
--   SELECT * FROM workshop_07.blocking_chain;
--   -- 체인 길이/최장 대기 시간 요약(커스텀 게이지로 push 가능):
--   SELECT count(*) AS blocked_sessions,
--          max(EXTRACT(EPOCH FROM (now() - query_start))) AS max_wait_sec
--     FROM pg_stat_activity
--    WHERE cardinality(pg_blocking_pids(pid)) > 0;
-- 활용    : 위 값을 CloudWatch put-metric-data 또는 exporter 커스텀 쿼리로
--           'pg_blocking_sessions' 게이지로 발행 → 임계 알람.
-- =============================================================================

-- =============================================================================
-- (E) 정리 (teardown)
--   대기 해소: 세션A/B 에서 COMMIT (또는 ROLLBACK).
--   강제 해소: SELECT pg_terminate_backend(blocking_pid)
--                FROM workshop_07.blocking_chain;
--   DROP SCHEMA IF EXISTS workshop_07 CASCADE;
-- =============================================================================
