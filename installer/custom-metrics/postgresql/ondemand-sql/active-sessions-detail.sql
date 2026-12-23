-- 활성 세션 상세 — 온디맨드 전용 (읽기 전용)
-- 용도: realtime tier의 집계(pg_rt_active_sessions_by_wait / pg_rt_wait_event_type_summary)에서
--       대기가 보일 때, 어느 세션·어느 쿼리가 원인인지 확인한다.
-- 왜 메트릭이 아닌가: PID와 SQL 원문은 세션마다 값이 달라 라벨로 쓰면 시계열이 무한정 늘어난다.
-- 권한: 다른 사용자의 query 원문을 보려면 pg_read_all_stats 또는 해당 세션과 같은 롤이 필요하다.
--       권한이 없으면 query 가 NULL 로 보인다(세션이 없다는 뜻이 아니다).
-- 읽기 전용: SELECT 전용이며 세션을 취소/종료하지 않는다(pg_cancel_backend/pg_terminate_backend 미사용).
-- 주의: 결과는 실행 시점 스냅샷이다. 짧은 쿼리는 포착되지 않으며 AAS 계산용 표본이 아니다.
--       SQL 원문에 개인정보가 포함될 수 있으므로 Prometheus 라벨이나 티켓에 그대로 붙여 넣지 않는다.

SELECT pid,
       usename,
       datname                                            AS database,
       state,
       COALESCE(wait_event_type, 'CPU')                   AS wait_event_type,
       COALESCE(wait_event, 'CPU')                        AS wait_event,
       now() - query_start                                AS query_duration,
       now() - xact_start                                 AS xact_duration,
       left(COALESCE(query, '<no permission or no query>'), 300) AS query_head
FROM pg_stat_activity
WHERE backend_type = 'client backend'
  AND state = 'active'
  AND pid <> pg_backend_pid()
ORDER BY query_start
LIMIT 50;
