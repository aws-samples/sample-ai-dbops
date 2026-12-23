-- =============================================================================
-- Query Store 실행계획 XML 원문 조회 — 온디맨드 전용 (읽기 전용)
-- =============================================================================
-- 용도: CPU 소비 상위 플랜의 실행계획 XML 원문을 사람이 확인하거나 외부
--       저장소(S3/로그/티켓)에 보존하기 위해 꺼낸다.
--
-- 왜 메트릭이 아니라 스크립트인가:
--   - 플랜 XML 은 수십 KB~수 MB 로 Prometheus 라벨/값에 담을 수 없다.
--     상시 수집은 '크기(바이트)'만 노출한다
--     (mssql-nonaws-custom-collectors.yaml: mssql_query_store_plan_xml_bytes).
--   - 원문 보존이 필요하면 이 스크립트 결과를 파일로 저장한다.
--
-- 전제 / 한계:
--   - Query Store 는 DB 범위 객체다. 반드시 대상 DB 컨텍스트에서 실행한다
--     (여러 DB 가 필요하면 DB 별로 각각 실행).
--   - 대상 DB 에서 Query Store 기능이 ON 상태여야 한다(설정 변경은 이 범위 밖).
--   - 랭킹 기준은 SUM(count_executions * avg_cpu_time) — 상시 수집 메트릭과 동일.
--
-- 권한: 대상 DB 의 VIEW DATABASE STATE.
-- 읽기 전용: SELECT 전용이며 Query Store 설정/내용을 변경하지 않는다.
-- =============================================================================

SET NOCOUNT ON;

DECLARE @top_n INT = 20;

SELECT TOP (@top_n)
    p.query_id,
    p.plan_id,
    q.query_hash,
    CONVERT(VARCHAR(64), q.query_hash, 2)   AS query_hash_hex,
    agg.total_cpu_time / 1000.0             AS total_cpu_time_ms,
    agg.total_executions,
    DATALENGTH(p.query_plan)                AS plan_xml_bytes,
    CAST(p.query_plan AS XML)               AS query_plan_xml
FROM sys.query_store_plan AS p
JOIN sys.query_store_query AS q
  ON q.query_id = p.query_id
CROSS APPLY (
    SELECT SUM(rs.count_executions * rs.avg_cpu_time) AS total_cpu_time,
           SUM(rs.count_executions)                   AS total_executions
    FROM sys.query_store_runtime_stats AS rs
    WHERE rs.plan_id = p.plan_id
) AS agg
WHERE agg.total_cpu_time IS NOT NULL
ORDER BY agg.total_cpu_time DESC
OPTION (MAXDOP 1);
