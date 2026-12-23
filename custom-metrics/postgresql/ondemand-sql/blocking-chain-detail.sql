-- 블로킹 체인 상세 — 온디맨드 전용 (읽기 전용)
-- 용도: pg_rt_blocking_sessions(차단된 세션 수)가 올라갈 때, 가해 세션과 원인 쿼리를 찾는다.
-- 왜 메트릭이 아닌가: 가해/피해 PID와 SQL 원문 조합은 고카디널리티 라벨이 된다.
-- 전제: pg_blocking_pids() 는 호출 시점에 락 대기 중인 세션만 보여 준다(과거 이력 아님).
--       한 피해 세션에 가해자가 여러 개일 수 있어 결과가 1:N 으로 펼쳐진다.
-- 권한: 다른 롤의 query 원문에는 pg_read_all_stats 가 필요하다.
-- 읽기 전용: SELECT 전용. 락 해제나 세션 종료를 수행하지 않는다.

SELECT blocked.pid                                   AS blocked_pid,
       blocked.usename                               AS blocked_user,
       blocked.wait_event_type,
       blocked.wait_event,
       now() - blocked.query_start                   AS blocked_duration,
       left(COALESCE(blocked.query, ''), 200)        AS blocked_query_head,
       blocker.pid                                   AS blocking_pid,
       blocker.usename                               AS blocking_user,
       blocker.state                                 AS blocking_state,
       now() - blocker.xact_start                    AS blocking_xact_duration,
       left(COALESCE(blocker.query, ''), 200)        AS blocking_query_head
FROM pg_stat_activity AS blocked
CROSS JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS b(blocking_pid)
JOIN pg_stat_activity AS blocker ON blocker.pid = b.blocking_pid
WHERE blocked.pid <> pg_backend_pid()
ORDER BY blocked.query_start
LIMIT 50;
