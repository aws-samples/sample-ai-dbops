-- Manual, read-only diagnostics for MySQL/Aurora MySQL. NOT a scrape config.
-- Status: D (Deferred default-off) -- HIGH LOAD, isolated into its own file
-- on purpose so it is never accidentally bundled with the low-load queries
-- in optional-deadlock-and-locking-diagnostics.sql (lead feedback 2026-10-15).
-- This file supplements MY-027 ("버퍼풀 적중률/페이지 분포(전역) 및 테이블별
-- 페이지 분포") -- MY-027's own ep status (X: mysqld_exporter has no
-- per-table label logic, confirmed from info_schema_innodb_metrics.go) is
-- UNCHANGED by this query; this is a custom-column enrichment only, not a
-- new row, and does not inflate the resolved/supported cell count.
--
-- D4 mandatory fields (per lead requirement 2026-10-15):
--   대상 (target):    MySQL >= 5.7 / Aurora MySQL (information_schema.innodb_buffer_page
--                      is present from MySQL 5.5+, but is genuinely heavy from
--                      5.7+ buffer pool sizes commonly seen in production)
--   권한 (privilege):  PROCESS privilege is required in addition to SELECT to
--                      query information_schema.innodb_buffer_page/innodb_buffer_page_lru
--                      (MySQL reference manual: these two I_S tables require PROCESS)
--   시간 (duration):   HIGH and proportional to buffer_pool_size / innodb_page_size
--                      (one row scanned per buffer-pool page). On a multi-GB+ buffer
--                      pool this can take seconds to tens of seconds; not bounded by LIMIT.
--   주기 (frequency):  on-demand / manual diagnostic only. Do NOT schedule on any
--                      recurring interval; if ever needed periodically, no more than
--                      once per deployment-investigation window, off-peak.
--
-- CRITICAL COST CORRECTION (lead feedback 2026-10-15): the LIMIT 50 clause
-- below does NOT bound the scan cost. information_schema.innodb_buffer_page
-- is materialized by scanning EVERY page currently in the buffer pool
-- (one row per page) BEFORE any GROUP BY/ORDER BY/LIMIT is applied -- LIMIT
-- only truncates the number of rows RETURNED to the client after the full
-- scan and aggregation already happened. The full scan cost is paid
-- regardless of LIMIT's value. MAX_EXECUTION_TIME is a best-effort
-- optimizer hint only (MySQL docs: enforcement point is cooperative, not a
-- hard guarantee of clean abort for every statement shape) -- it is not a
-- substitute for cost control and may not always abort before completion.
SELECT /*+ MAX_EXECUTION_TIME(5000) */
       TABLE_NAME, SPACE,
       COUNT(*) AS pages_total,
       SUM(IS_HASHED = 'YES') AS pages_hashed,
       SUM(IS_OLD = 'YES') AS pages_old
FROM information_schema.innodb_buffer_page
WHERE TABLE_NAME IS NOT NULL
GROUP BY TABLE_NAME, SPACE
ORDER BY pages_total DESC
LIMIT 50;

-- ============================================================
-- Query 2: InnoDB buffer pool page distribution BY PAGE TYPE (global, not per-table)
-- Moved here 2026-10-15 from custom-metrics/mysql/deep.yaml (mysql_deep_buffer_pool_pages)
-- -- it was wired by default in the deep tier (3600s), which contradicts this file's own
-- D-status principle ("never wired into any scrape tier"); migrated to opt-in/manual-only
-- for consistency (lead feedback 2026-10-15).
-- D4/9-field requirements:
--   대상 (target):    RDS MySQL / self-managed MySQL >= 5.5. NOT Aurora MySQL -- Aurora's
--                      disaggregated storage architecture does not support
--                      information_schema.innodb_buffer_page (empty result or error).
--   권한 (privilege):  PROCESS privilege required (information_schema.INNODB_BUFFER_PAGE
--                      and INNODB_BUFFER_PAGE_LRU require PROCESS per MySQL reference
--                      manual) in addition to SELECT.
--   시간 (duration):   HIGH, proportional to buffer_pool_size -- same full-scan cost
--                      profile as Query 1 in this file (per-page scan before GROUP BY).
--                      No empirical measurement has been taken under this project's
--                      actual production load (실측 없음 -- 이론적 비용 모델만 적용).
--   주기 (frequency):  on-demand only. Do NOT schedule; the previous default hourly
--                      (3600s) deep-tier scheduling is exactly what this migration removes.
-- ============================================================
SELECT /*+ MAX_EXECUTION_TIME(5000) */
       page_type,
       COUNT(*) AS pages,
       SUM(number_records) AS records,
       SUM(data_size) AS data_bytes
FROM information_schema.innodb_buffer_page
WHERE page_type != 'UNKNOWN'
GROUP BY page_type;
