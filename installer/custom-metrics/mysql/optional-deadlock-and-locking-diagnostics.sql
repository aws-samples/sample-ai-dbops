-- Manual, read-only diagnostics for MySQL/Aurora MySQL. NOT a scrape config.
-- Status (D = Deferred default-off): these queries are authored and usable
-- on demand, but intentionally NOT wired into realtime/standard/deep.yaml
-- scrape tiers by default. Each query below is independently selectable/
-- executable (run only the block you need) -- they are NOT meant to be run
-- together as a single bundled script.
-- Added 2026-10-15 following own-mysql-audit-20261015 findings (MY-025/026/040).
-- NOTE: the high-load table-level buffer-pool scan (MY-027) was moved OUT of
-- this file into optional-buffer-pool-by-table-diagnostics.sql so low-load
-- and high-load D items are never mixed in one file (lead feedback 2026-10-15).

-- ============================================================
-- Query 1: Deadlock counter (correct source) -- MY-025/026
-- 대상: MySQL >= 5.6 / Aurora MySQL (information_schema.innodb_metrics,
--       lock_deadlocks is enabled-by-default, no innodb_monitor_enable needed)
-- 권한: SELECT on information_schema -- PROCESS 권한 필요 여부 미검증 (다른 계정의 innodb_metrics 가시성에 PROCESS가 필요할 수 있다는 문서상 암시가 있으나 이번 세션에서 1차 소스로 확인하지 못함, 미검증)
-- 시간: 실측 비용/시간 데이터 없음 (미측정) -- 단일 소형 인메모리 테이블 조회로 추정상 저비용이나 정량화하지 않음
-- 주기: 미측정 (스크랩 간격 적용 시 실측 전까지는 보수적으로 저빈도 권장)
-- ============================================================
-- Innodb_deadlocks is NOT an official MySQL SHOW GLOBAL STATUS variable
-- (confirmed absent from the official MySQL 8.0 Server Status Variables
-- list). The authoritative deadlock counter is
-- information_schema.innodb_metrics.lock_deadlocks (subsystem='lock').
-- This is a CUMULATIVE counter since the last server start (or since
-- innodb_monitor_reset was last called) -- NOT a point-in-time/interval
-- value. Compute deltas between successive scrapes if a rate is needed.
SELECT /*+ MAX_EXECUTION_TIME(1000) */
       name, subsystem, count AS deadlock_count
FROM information_schema.innodb_metrics
WHERE subsystem = 'lock' AND name = 'lock_deadlocks';

-- [MY-026] For the SQL text on both sides of the latest detected deadlock,
-- MySQL does not expose this via any table (performance_schema/
-- information_schema) -- it is only in `SHOW ENGINE INNODB STATUS`
-- (LATEST DETECTED DEADLOCK section), an unstructured, version-dependent
-- text blob. Not scriptable as a stable SQL query; must be parsed by an
-- on-demand application-layer tool (ai-agent/tools), out of scope for this
-- custom-metrics file. Left as a documented limitation (0% support), not
-- a TODO query -- do not re-classify as partial support based on the
-- deadlock-counter overlap above (counter != SQL text; different features).

-- ============================================================
-- Query 2: InnoDB transaction state distribution -- MY-040 (supplement)
-- 대상: MySQL >= 5.1 / Aurora MySQL (information_schema.innodb_trx)
-- 권한: SELECT on information_schema -- PROCESS 권한 필요 여부 미검증 (MySQL 레퍼런스에
--       innodb_trx가 PROCESS 보유 계정에만 다른 계정 트랜잭션을 보여준다는 암시가 있으나
--       이번 세션에서 1차 소스로 확인하지 못함, 미검증)
-- 시간: 실측 비용/시간 데이터 없음 (미측정) -- innodb_trx는 보통 소규모 테이블(활성
--       트랜잭션만, 고부하 시에도 수십~수백 행 수준으로 추정)이나 정량화하지 않음
-- 주기: 미측정 (고비용 쿼리는 아닌 것으로 추정되나 실측 전까지 스크랩 간격 적용은 보수적으로 판단할 것)
-- ============================================================
-- This supplements MY-040 ("InnoDB transaction state distribution") rather
-- than being a new feature -- MY-040's own cw/ep/custom status is unchanged
-- by this query; it is recorded as a custom-column enrichment only.
-- trx_state is a fixed MySQL enum (RUNNING, LOCK WAIT, ROLLING BACK,
-- COMMITTING) -- low cardinality, safe to group by.
SELECT /*+ MAX_EXECUTION_TIME(1000) */
       trx_state, COUNT(*) AS trx_count
FROM information_schema.innodb_trx
GROUP BY trx_state;
