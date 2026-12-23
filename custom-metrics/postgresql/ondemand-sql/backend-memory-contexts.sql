-- 백엔드 메모리 컨텍스트 — 온디맨드 전용 (읽기 전용)
-- 용도: work_mem/임시 구조로 인한 백엔드 메모리 증가를 컨텍스트 단위로 확인한다.
-- 범위 한계(중요): pg_backend_memory_contexts 는 '이 SQL 을 실행한 자기 백엔드'만 보여 준다.
--       다른 세션의 메모리는 이 뷰로 볼 수 없다. 의심되는 세션에서 직접 실행해야 한다.
--       (다른 백엔드를 보려면 pg_log_backend_memory_contexts() 로 서버 로그에 출력시킨 뒤 로그를 읽는다.
--        이 스크립트는 로그 출력 함수를 호출하지 않는다.)
-- 왜 메트릭이 아닌가: 수집기로 돌리면 exporter 커넥션 자신의 메모리만 남는다.
-- 이식성: PG14 에 공통으로 존재하는 열만 사용한다. type / path 등 버전에 따라 없는 열은 쓰지 않는다.
--       name 은 중복될 수 있으므로(동일 이름 컨텍스트 다수) 단일 키로 다루지 않는다.
-- 권한: 기본적으로 superuser 또는 pg_read_all_stats 롤 권한이 필요하다.
-- 읽기 전용: SELECT 전용이며 메모리 해제나 설정 변경을 하지 않는다.

SELECT name,
       COALESCE(ident, '-')  AS ident,
       COALESCE(parent, '-') AS parent,
       level,
       total_bytes,
       used_bytes,
       free_bytes,
       total_nblocks,
       free_chunks
FROM pg_backend_memory_contexts
ORDER BY total_bytes DESC
LIMIT 30;
