-- 읽기 전용. 관리자 관찰 권한이 부족하면 정보가 숨겨질 수 있습니다.
SELECT inet_server_addr(), inet_server_port(), current_database(), current_user, now();
SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner) AS owner
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='workshop_07' AND c.relkind IN ('r','p','v','S');
SELECT pid, usename, application_name, client_addr, backend_start, state,
       xact_start, query_start, wait_event_type, wait_event, pg_blocking_pids(pid) AS blockers, query
FROM pg_stat_activity
WHERE datname=current_database() AND pid<>pg_backend_pid()
  AND (application_name='dbops_workshop_loadgen' OR query LIKE '%workshop_07%');
-- application_name은 기존 부하와 공유됩니다. 일괄 pg_terminate_backend를 하지 마세요.
