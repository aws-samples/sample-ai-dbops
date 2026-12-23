-- =============================================================================
-- SQL Server 데드락 상세 조사 — 온디맨드 전용 (읽기 전용)
-- =============================================================================
-- 용도: system_health Extended Events 세션에 기록된 xml_deadlock_report 를 파싱해
--       데드락별 피해자(victim)/생존자(survivor) 세션과 원인 SQL을 확인한다.
--
-- 왜 메트릭이 아니라 스크립트인가:
--   - .xel 파일 파싱은 파일 전체를 읽는 작업이라 폴링 수집기에 넣으면
--     수집 주기마다 수백 MB를 재파싱할 수 있다. 수동/온디맨드로만 실행한다.
--   - 발생 '건수'는 sys.dm_os_performance_counters 의 Locks →
--     'Number of Deadlocks/sec'(누적 카운터)로 이미 상시 수집된다.
--     (mssql-nonaws-custom-collectors.yaml: mssql_pi_counter_value)
--
-- 정확성 전제:
--   - 피해자는 <victim-list><victimProcess id="..."/> 로만 식별된다. process-list
--     의 순서(process[1], process[2] ...)는 승자/패자를 의미하지 않으며, 피해자가
--     둘 이상일 수도 있다. 따라서 역할은 victim-list 조인으로만 판정한다.
--   - 피해자가 아닌 참여 세션은 '생존자(survivor)'로만 부른다. 데드락 그래프는
--     '승자'를 선언하지 않는다.
--
-- 비용 통제:
--   - 실행 중인 system_health 세션의 '현재' .xel 파일 1개만 읽는다.
--     (와일드카드 파일 패턴으로 롤오버 파일 전체를 읽지 않는다.)
--   - 보관된 과거 파일까지 봐야 하면 @xel_path 를 그 파일 경로로 직접 지정하고
--     업무 영향이 없는 시간대에, 가능하면 복사본으로 실행한다.
--
-- 권한: VIEW SERVER STATE (sys.dm_xe_* / fn_xe_file_target_read_file).
-- 읽기 전용: SELECT 전용이며 세션/파일/설정을 변경하지 않는다.
-- =============================================================================

SET NOCOUNT ON;

DECLARE @xel_path   NVARCHAR(400);
DECLARE @since_utc  DATETIME2(3) = DATEADD(DAY, -1, SYSUTCDATETIME());  -- 조사 범위

SELECT TOP (1)
       @xel_path = CAST(t.target_data AS XML).value('(/EventFileTarget/File/@name)[1]',
                                                    'NVARCHAR(400)')
FROM sys.dm_xe_sessions AS s
JOIN sys.dm_xe_session_targets AS t
  ON t.event_session_address = s.address
WHERE s.name = 'system_health'
  AND t.target_name = 'event_file';

IF @xel_path IS NULL
BEGIN
    SELECT 'system_health 세션의 event_file 타겟을 찾지 못했습니다. 세션이 실행 중인지 확인하세요.'
           AS diagnostic;
    RETURN;
END;

WITH raw_events AS (
    SELECT CAST(f.event_data AS XML) AS event_xml
    FROM sys.fn_xe_file_target_read_file(@xel_path, NULL, NULL, NULL) AS f
    WHERE f.object_name = 'xml_deadlock_report'
),
graphs AS (
    SELECT
        e.event_xml.value('(/event/@timestamp)[1]', 'DATETIME2(3)') AS deadlock_time_utc,
        d.node.query('.')                                          AS deadlock_graph
    FROM raw_events AS e
    CROSS APPLY e.event_xml.nodes('/event/data/value/deadlock') AS d(node)
),
numbered AS (
    SELECT
        ROW_NUMBER() OVER (ORDER BY g.deadlock_time_utc) AS event_seq,
        g.deadlock_time_utc,
        g.deadlock_graph
    FROM graphs AS g
    WHERE g.deadlock_time_utc >= @since_utc
),
victims AS (
    SELECT
        n.event_seq,
        v.node.value('@id', 'VARCHAR(50)') AS process_id
    FROM numbered AS n
    CROSS APPLY n.deadlock_graph.nodes('/deadlock/victim-list/victimProcess') AS v(node)
),
procs AS (
    SELECT
        n.event_seq,
        n.deadlock_time_utc,
        p.node.value('@id', 'VARCHAR(50)')             AS process_id,
        p.node.value('@spid', 'INT')                   AS spid,
        p.node.value('@isolationlevel', 'VARCHAR(60)') AS isolation_level,
        p.node.value('@lockMode', 'VARCHAR(20)')       AS lock_mode,
        p.node.value('@waitresource', 'VARCHAR(256)')  AS wait_resource,
        p.node.value('@transactionname', 'VARCHAR(128)') AS transaction_name,
        p.node.value('@clientapp', 'VARCHAR(128)')     AS client_app,
        p.node.value('@hostname', 'VARCHAR(128)')      AS host_name,
        p.node.value('@loginname', 'VARCHAR(128)')     AS login_name,
        LTRIM(RTRIM(p.node.value('(inputbuf/text())[1]', 'NVARCHAR(MAX)'))) AS input_buffer
    FROM numbered AS n
    CROSS APPLY n.deadlock_graph.nodes('/deadlock/process-list/process') AS p(node)
)
SELECT
    pr.event_seq,
    pr.deadlock_time_utc,
    CASE WHEN v.process_id IS NULL THEN 'survivor' ELSE 'victim' END AS deadlock_role,
    pr.process_id,
    pr.spid,
    pr.login_name,
    pr.host_name,
    pr.client_app,
    pr.isolation_level,
    pr.lock_mode,
    pr.wait_resource,
    pr.transaction_name,
    pr.input_buffer
FROM procs AS pr
LEFT JOIN victims AS v
  ON v.event_seq  = pr.event_seq
 AND v.process_id = pr.process_id
ORDER BY pr.event_seq DESC,
         CASE WHEN v.process_id IS NULL THEN 1 ELSE 0 END,
         pr.spid;
