-- =============================================================================
-- Case 07 · 세션 B (대기자 — 블로킹 당하는 세션)
-- 실행 순서: [2번째] 세션 A가 먼저 락을 잡은 뒤(터미널 A 실행 확인 후) 실행한다.
--   MYSQL_PWD="$MYSQL_PASSWORD" dbops-mysql --host="$MYSQL_HOST" --user="$MYSQL_USER" \
--         --port=$MYSQL_PORT < 07_lock_blocking_chain_sessionB.sql
--
-- ※ 이 세션은 세션 A가 잡고 있는 id=1 행을 UPDATE 하려다 "대기(blocked)" 상태가 된다.
--   이 상태에서 [3번째 터미널]로 07_lock_blocking_chain.sql (D) 감지 쿼리를 실행하면
--   performance_schema.data_lock_waits 에 대기↔블로커 체인이 나타난다.
-- =============================================================================
USE workshop_07;

SET autocommit = 0;
START TRANSACTION;

-- 대기 시간이 너무 짧아 즉시 실패하지 않도록 락 대기 타임아웃을 넉넉히 늘린다.
SET SESSION innodb_lock_wait_timeout = 300;

SELECT CONCAT('Session B trying to UPDATE id=1 (will block on Session A) ...') AS status;

-- ★ 여기부터 문제 유발 ★  세션 A가 미커밋으로 X락을 쥔 id=1 을 UPDATE 시도 → 대기
UPDATE accounts SET balance = balance + 50 WHERE id = 1;

-- (세션 A가 커밋/롤백하기 전까지 위 문장에서 blocked 상태로 머문다)
SELECT CONCAT('Session B acquired lock (Session A released).') AS status;

-- 관찰이 끝나면 롤백
ROLLBACK;
