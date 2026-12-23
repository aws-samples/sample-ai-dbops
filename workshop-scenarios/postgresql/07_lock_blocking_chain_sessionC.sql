-- =============================================================================
-- Case 07 · SESSION C  [터미널 3 - 세션 B 다음, 마지막 실행]
-- 세션 B 가 홀드 중인 id=2 를 요청 → B 에 의해 대기.
-- 결과 체인:  C  ─대기→  B  ─대기→  A(홀더)
-- =============================================================================
\set ON_ERROR_STOP on
SET search_path TO workshop_07;

BEGIN;

\echo '>>> [SESSION C] id=2 를 요청합니다. 세션 B 에 의해 대기하게 됩니다...'

-- 세션 B 가 잡은 id=2 요청 → 블록됨. 이제 3단 블로킹 체인 완성.
UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 2;

\echo '>>> [SESSION C] (B 가 커밋되면 여기 도달) 실습 종료 시 COMMIT; 하세요.'
-- COMMIT;
