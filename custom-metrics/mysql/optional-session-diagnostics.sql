-- Manual, read-only diagnostics for self-managed MySQL 8.x. NOT a scrape config.
-- SELECT visibility / PROCESS privilege and Performance Schema consumers/instruments
-- must be reviewed separately. No automatic enabling, storage or GTID comparison.
-- Session and SQL text can be sensitive: keep results out of Prometheus labels.
-- Current waits: END_EVENT_ID IS NULL excludes the last completed wait retained in current.
SELECT t.PROCESSLIST_ID AS session_id, t.THREAD_ID AS thread_id,
       ew.EVENT_NAME AS wait_event, ew.TIMER_WAIT / 1000000000 AS wait_ms,
       es.DIGEST AS sql_digest, es.SQL_TEXT AS current_sql
FROM performance_schema.events_waits_current ew
JOIN performance_schema.threads t ON ew.THREAD_ID = t.THREAD_ID
LEFT JOIN performance_schema.events_statements_current es
  ON es.THREAD_ID = t.THREAD_ID AND es.END_EVENT_ID IS NULL
WHERE t.TYPE = 'FOREGROUND' AND t.PROCESSLIST_ID IS NOT NULL
  AND t.PROCESSLIST_ID != CONNECTION_ID() AND t.PROCESSLIST_COMMAND != 'Sleep'
  AND ew.EVENT_NAME != 'idle' AND ew.END_EVENT_ID IS NULL
ORDER BY ew.TIMER_WAIT DESC LIMIT 30;

-- Numeric (x$) view, not human-readable size strings from the formatted sys view.
SELECT thread_id, current_allocated AS current_bytes,
       total_allocated AS total_allocated_bytes
FROM sys.x$memory_by_thread_by_current_bytes
ORDER BY current_allocated DESC LIMIT 20;

-- Optional GTID evidence only, NOT a cross-host consistency verdict.
-- Compare source/replica snapshots externally; sampling skew and replication lag matter.
SELECT @@GLOBAL.server_uuid AS server_uuid,
       @@GLOBAL.gtid_executed AS gtid_executed;
