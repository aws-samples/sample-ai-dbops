-- =============================================================================
-- Case 07 · SESSION A  [터미널 1 - 가장 먼저 실행]
-- 행 id=1 을 잠그고 커밋하지 않은 채 대기(체인의 최상위 홀더).
-- 실행: psql "$@" -f 07_lock_blocking_chain_sessionA.sql   (또는 아래를 대화형 실행)
-- =============================================================================
\set ON_ERROR_STOP on
SET search_path TO workshop_07;

BEGIN;

-- 행 id=1 획득 후 유지 (COMMIT 하지 않음)
UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 1;

\echo '>>> [SESSION A] id=1 잠금 획득. 이 트랜잭션을 열어 둔 채 대기하세요.'
\echo '>>> 세션 B, 세션 C 를 순서대로 실행한 뒤, 감지 쿼리를 확인하세요.'
\echo '>>> 실습 종료 시 이 터미널에서 COMMIT; (또는 ROLLBACK;) 을 입력하세요.'

-- 대화형 psql 이면 여기서 멈춰 프롬프트로 돌아온다. 아래 COMMIT 은 수동 실행.
-- COMMIT;
