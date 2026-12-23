-- =============================================================================
-- Case 07 · SESSION B  [터미널 2 - 세션 A 다음 실행]
-- 같은 행 id=1 을 UPDATE 시도 → 세션 A 가 홀드 중이므로 대기(blocked by A).
-- 동시에 id=2 를 잡아 세션 C 에 대한 홀더가 되어 체인을 만든다.
-- =============================================================================
\set ON_ERROR_STOP on
SET search_path TO workshop_07;

BEGIN;

-- 먼저 id=2 를 잡는다 (세션 C 를 막을 홀더 역할)
UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 2;

\echo '>>> [SESSION B] id=2 잠금 획득. 이제 id=1 을 요청하여 A 에 의해 대기합니다...'

-- 세션 A 가 잡은 id=1 요청 → 여기서 블록됨 (COMMIT 시까지 반환 안 됨)
UPDATE workshop_07.accounts SET balance = balance - 100 WHERE id = 1;

\echo '>>> [SESSION B] (A 가 커밋되면 여기 도달) 실습 종료 시 COMMIT; 하세요.'
-- COMMIT;
