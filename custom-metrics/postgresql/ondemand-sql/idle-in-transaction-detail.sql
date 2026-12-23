-- idle in transaction 세션 상세 — 온디맨드 전용 (읽기 전용)
-- 용도: 열린 트랜잭션이 락을 잡거나 VACUUM 의 dead tuple 회수를 막을 때 해당 세션을 특정한다.
-- 왜 메트릭이 아닌가: PID·SQL 원문·클라이언트 주소는 라벨로 쓰면 카디널리티가 통제되지 않는다.
-- 해석: query 는 '지금 실행 중인 쿼리'가 아니라 유휴 직전 마지막 쿼리다.
--       'idle in transaction (aborted)' 은 롤백 대기 상태이며 원인이 다를 수 있어 함께 본다.
--       backend_xmin 이 오래된 세션이 VACUUM 지연의 직접 원인일 가능성이 높다.
-- 권한: 다른 롤의 query 원문에는 pg_read_all_stats 가 필요하다.
-- 읽기 전용: SELECT 전용. 세션을 종료하지 않는다.

SELECT pid,
       usename,
       datname                                AS database,
       state,
       client_addr,
       application_name,
       backend_xmin,
       now() - xact_start                     AS xact_duration,
       now() - state_change                   AS idle_duration,
       left(COALESCE(query, ''), 300)         AS last_query_head
FROM pg_stat_activity
WHERE state IN ('idle in transaction', 'idle in transaction (aborted)')
  AND pid <> pg_backend_pid()
ORDER BY xact_start
LIMIT 50;
