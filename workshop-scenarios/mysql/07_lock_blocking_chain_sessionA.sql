-- =============================================================================
-- Case 07 · 세션 A (블로킹 락 보유자)
-- 실행 순서: [1번째] 이 파일을 터미널 A에서 실행한다.
--   MYSQL_PWD="$MYSQL_PASSWORD" dbops-mysql --host="$MYSQL_HOST" --user="$MYSQL_USER" \
--         --port=$MYSQL_PORT < 07_lock_blocking_chain_sessionA.sql
--
-- ※ 이 스크립트는 마지막에 SLEEP(600) 으로 트랜잭션을 "미커밋 상태"로 600초 유지한다.
--   이 동안 세션 A는 id=1 행에 대한 배타적 락(X)을 보유한다.
--   관찰이 끝나면 이 세션을 Ctrl+C 로 중단하거나 KILL 하면 롤백되어 락이 풀린다.
-- =============================================================================
USE workshop_07;

-- 자동 커밋 끄고 트랜잭션 시작
SET autocommit = 0;
START TRANSACTION;

-- ★ 여기부터 문제 유발 ★  id=1 행을 UPDATE → 배타적 락(X) 획득 후 미커밋 유지
UPDATE accounts SET balance = balance - 100 WHERE id = 1;

SELECT CONCAT('Session A holds X lock on id=1, trx started. Waiting ...') AS status;

-- 트랜잭션을 커밋하지 않고 600초 유지 (락 보유 지속)
DO SLEEP(600);

-- 시간이 지나면 자동으로 롤백(세션 종료 시). 명시적으로 풀려면 아래 주석 해제:
-- ROLLBACK;
