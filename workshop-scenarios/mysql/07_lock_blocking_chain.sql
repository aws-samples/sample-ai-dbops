-- =============================================================================
-- Case 07: Lock Blocking Chain (블로킹 체인)
-- 감지 계층: [커스텀]  (performance_schema)
-- 목적     : 2개 세션이 같은 행을 UPDATE 후 미커밋 상태를 유지하여
--            3번째 세션이 대기(blocked)하는 블로킹 체인을 만든다.
--            대기자↔블로커의 '관계'는 performance_schema.data_lock_waits 로만 정확히 관찰 가능
--            (락 대기 '카운트/시간'은 CloudWatch RowLockTime·PI 에도 있음).
-- =============================================================================
-- 이 파일은 (A) 스키마 + (B) 초기데이터 + (D) 감지/(E) 정리 안내를 담는다.
-- 실제 문제 유발(C)은 반드시 별도 3개 세션(터미널)에서 아래 파일들을 실행한다:
--   - 07_lock_blocking_chain_sessionA.sql   (선행 락 보유자)
--   - 07_lock_blocking_chain_sessionB.sql   (대기자 / 관찰자)
-- 실행 순서는 각 세션 파일 상단 주석 참조.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- (A) 스키마
-- -----------------------------------------------------------------------------
CREATE DATABASE IF NOT EXISTS workshop_07;
USE workshop_07;

CREATE TABLE IF NOT EXISTS accounts (
  id      INT           NOT NULL PRIMARY KEY,
  owner   VARCHAR(64)   NOT NULL,
  balance BIGINT        NOT NULL
) ENGINE=InnoDB;

-- -----------------------------------------------------------------------------
-- (B) 초기 데이터: 결정론적 고정 5행
-- -----------------------------------------------------------------------------
-- 부하 생성기 재시작 시 기존 행의 값을 바꾸지 않고 누락된 고정 행만 채운다.
-- 행 별칭 UPSERT(AS new)는 MySQL 8.0.19+ 전용이므로 사용하지 않는다.
INSERT INTO accounts (id, owner, balance)
SELECT 1, 'alice', 1000 FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE id = 1);
INSERT INTO accounts (id, owner, balance)
SELECT 2, 'bob', 2000 FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE id = 2);
INSERT INTO accounts (id, owner, balance)
SELECT 3, 'carol', 3000 FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE id = 3);
INSERT INTO accounts (id, owner, balance)
SELECT 4, 'dave', 4000 FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE id = 4);
INSERT INTO accounts (id, owner, balance)
SELECT 5, 'erin', 5000 FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE id = 5);

-- performance_schema 계측 활성화 확인(대부분 기본 ON). 필요 시 관리 계정에서:
--   UPDATE performance_schema.setup_instruments SET ENABLED='YES', TIMED='YES'
--     WHERE NAME LIKE 'wait/lock/metadata/%' OR NAME LIKE 'wait/lock/table/%';
-- data_locks / data_lock_waits 는 기본적으로 조회 가능.

-- =============================================================================
-- (C) 문제 유발  → 별도 세션 파일에서 진행 (아래 순서)
-- -----------------------------------------------------------------------------
--   [터미널 A] MYSQL_PWD="$MYSQL_PASSWORD" dbops-mysql -h "$MYSQL_HOST" -u "$MYSQL_USER" workshop_07 < 07_lock_blocking_chain_sessionA.sql   (락 잡고 대기 유지)
--   [터미널 B] MYSQL_PWD="$MYSQL_PASSWORD" dbops-mysql -h "$MYSQL_HOST" -u "$MYSQL_USER" workshop_07 < 07_lock_blocking_chain_sessionB.sql   (같은 행 UPDATE → 대기)
--   → 세션 B가 blocked 상태로 멈춰있는 동안 아래 (D) 감지 쿼리를 실행.
-- =============================================================================

-- =============================================================================
-- (D) 감지 방법  ← 블로킹 '관계 그래프'는 [커스텀] 고유 (카운트는 AWS 기본에도 있음)
-- -----------------------------------------------------------------------------
-- 블로킹 체인(누가 누구를 막고 있는가)을 한눈에 보는 쿼리:
--
--   SELECT
--     w.REQUESTING_ENGINE_TRANSACTION_ID AS waiting_trx,
--     rt.PROCESSLIST_ID                  AS waiting_thread,
--     w.BLOCKING_ENGINE_TRANSACTION_ID   AS blocking_trx,
--     bt.PROCESSLIST_ID                  AS blocking_thread,
--     l.OBJECT_SCHEMA, l.OBJECT_NAME, l.LOCK_TYPE, l.LOCK_MODE
--   FROM performance_schema.data_lock_waits w
--   JOIN performance_schema.data_locks l
--     ON l.ENGINE_LOCK_ID = w.BLOCKING_ENGINE_LOCK_ID
--   LEFT JOIN performance_schema.threads rt
--     ON rt.THREAD_ID =
--        (SELECT THREAD_ID FROM performance_schema.data_locks
--          WHERE ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID)
--   LEFT JOIN performance_schema.threads bt
--     ON bt.THREAD_ID = l.THREAD_ID;
--
-- 대기 중인 트랜잭션 목록:
--   SELECT * FROM sys.innodb_lock_waits\G          -- (sys 스키마 요약 뷰)
--   SELECT * FROM performance_schema.data_lock_waits\G
--   SELECT * FROM performance_schema.data_locks\G
--
-- [계층별 실제 관측 — 정확성]
--   * ① AWS 기본: 락 대기 '카운트/시간'은 있다(CloudWatch RowLockTime,
--     BlockedTransactions, PI Innodb_row_lock_waits/time). 단 '블로킹 체인' 관계는 없다.
--   * ② mysqld_exporter: innodb_row_lock_current_waits, innodb_row_lock_time 등
--     "락 대기 총량"은 고빈도로 노출하지만, "어느 트랜잭션이 어느 트랜잭션을 막는지"
--     체인 구조는 노출하지 않는다.
--   * ③ 커스텀이 유일한 것: performance_schema.data_lock_waits(+data_locks) 조인으로
--     대기자↔블로커 '관계 그래프'와 KILL 대상 thread 를 특정하는 것.
--     (락 경합 '발생'은 ①②로 감지 가능, '관계 규명'만 커스텀 고유)
--
-- =============================================================================
-- (E) 정리 (teardown)
-- -----------------------------------------------------------------------------
--   세션 A/B 에서 각각 ROLLBACK; 또는 COMMIT; 으로 트랜잭션 종료 → 락 해제.
--   멈춘 세션이 안 풀리면:  KILL <blocking_thread_processlist_id>;
--   스키마 원복: DROP DATABASE IF EXISTS workshop_07;
-- =============================================================================
