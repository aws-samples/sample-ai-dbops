# Aurora MySQL Fault Diagnosis Guide — CloudWatch Database Insights + Exporter + Custom Metrics

> **Date**: 2026-09-08
> **Scope**: AI DBOps Platform (WORKSHOP + PRODUCTION)
> **Verification**: All metric factual claims were cross-verified against AWS official documentation, the mysqld_exporter source code, and the MySQL 8.0 official manual (see Appendix C for sources)
> **Note**: This document is a fully corrected rewrite that fixes the factual errors of the previous version (e.g., "HLL is not in CloudWatch") based on official documentation.

---

## Terminology — CloudWatch Database Insights

Amazon Aurora's monitoring features (CloudWatch basic metrics + Performance Insights + Enhanced Monitoring) have been consolidated into a single feature called **CloudWatch Database Insights**. This document uses this consolidated name, and refers to the following underlying concepts only when it is necessary to distinguish the detailed data sources:

- **CloudWatch metrics** (`AWS/RDS` namespace): instance/cluster/DB activity metrics (e.g., `CPUUtilization`, `RollbackSegmentHistoryListLength`)
- **DB Load / Wait Event / Top SQL**: session activity analysis (based on AAS, formerly Performance Insights)
- **Host metrics** (formerly Enhanced Monitoring): OS-level `os.cpuUtilization.*`, `os.memory.*`, etc.

> Reference: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html

---

## Layer Structure Overview

| Layer | Collection Method | DB Connection | Strength |
|------|-----------|:-------:|------|
| **Layer 1** | CloudWatch Database Insights | ❌ None | DB Load (AAS), Wait Event, Top SQL, DB activity metrics (including Lock/HLL/Purge), host metrics |
| **Layer 2** | Prometheus mysqld_exporter | ⭕ readonly | Engine state counters (default 6 collectors) |
| **Layer 3** | Custom metrics (ConfigMap) | ⭕ readonly | Specific deep-dive information that Layers 1 and 2 structurally cannot see |

### Layer 2 (mysqld_exporter) Default Collection Scope — The Precise Facts

mysqld_exporter enables **only 6 collectors by default** (based on the source code `scrapers` map):

| Enabled by Default (6) | Data Source |
|-----------------|--------|
| `collect.global_status` | `SHOW GLOBAL STATUS` |
| `collect.global_variables` | `SHOW GLOBAL VARIABLES` |
| `collect.slave_status` | `SHOW SLAVE STATUS` |
| `collect.info_schema.innodb_cmp` | `information_schema.innodb_cmp` |
| `collect.info_schema.innodb_cmpmem` | `information_schema.innodb_cmpmem` |
| `collect.info_schema.query_response_time` | Query response time distribution |

**⚠️ Disabled by default (requires explicit configuration)**: `collect.info_schema.innodb_metrics` (→ HLL·log_waits·AHI), `collect.perf_schema.eventswaits`, `collect.perf_schema.eventsstatements` (→ Top SQL digest), `collect.info_schema.processlist`, `collect.info_schema.tables`, etc.

→ In other words, **in its default state Layer 2 provides `Innodb_row_lock_*` (included in global_status), but HLL / Top SQL digest, etc. require additional collectors to be enabled.**

---

### Layer 3 (Custom Metrics) Data Sources — Not Just Performance Schema

Layer 3 custom metrics are extracted from **5 different MySQL internal sources, not a single source**. Certain information exists in only one source.

| Data Source | Representative Extracted Information |
|-------------|----------------|
| **performance_schema** | Lock blocking chain (`data_lock_waits`), Top SQL digest, Wait/Stage cumulative statistics |
| **information_schema** | HLL·log_waits·AHI (`innodb_metrics`), active transactions (`innodb_trx`), table bloat (`tables`) |
| **SHOW ENGINE INNODB STATUS** | Semaphore contention, **the full text of the last detected deadlock** (LATEST DETECTED DEADLOCK) — cannot be replaced by another source |
| **sys schema** | Processed views such as unused/redundant indexes (`schema_unused_indexes`), etc. |
| **SHOW GLOBAL STATUS** | Global counters — mainly handled by the Layer 2 exporter; Layer 3 only as a supplement |

> ⚠️ A common misconception: "custom metrics = Performance Schema" is inaccurate. HLL·bloat come from information_schema, and the last detected deadlock text·semaphore contention come from SHOW ENGINE INNODB STATUS. For details, see [MySQL Custom Metrics Data Source Comprehensive Guide].

---

# Part 1. Per-Layer Detection Method for Each Fault

Each fault is organized in the order **what Layer 1 shows (fact-based) → Layer 2 supplement → precise analysis method**.

---

## 1-1. CPU Spike (CPU Saturation)

### Layer 1 (CloudWatch Database Insights)

✅ Provides **all of the following directly**:
- `CPUUtilization` (%) — instance CPU utilization
- DB Load (AAS) — check CPU bottleneck by the **CPU** share among Wait Event types (saturation when AAS > vCPU count)
- Host metrics: `os.cpuUtilization.{user,system,wait,idle,nice,steal}` (1-second interval, formerly Enhanced Monitoring)
- Top SQL — ranking of queries that consume the most CPU

### Layer 2 (Exporter) Supplement

- `mysql_global_status_threads_running` — number of running threads
- `mysql_global_status_queries` (rate) — throughput trend

### Analysis Method

- AAS > vCPU + Wait=CPU dominant → CPU bottleneck confirmed. Identify the causing query with Top SQL.
- `threads_running`↑ + normal queries rate → inefficient queries consuming CPU. queries rate also ↑ → traffic increase.

**Layer summary**: CPU faults are **sufficiently handled by Layer 1 alone — from detection through identifying the causing query**. Layer 2 is a supplementary indicator.

---

## 1-2. Storage I/O Bottleneck

### Layer 1

✅ Provided directly:
- `ReadIOPS` / `WriteIOPS`, `ReadLatency` / `WriteLatency`, `DiskQueueDepth`
- `BufferCacheHitRatio` (%) — buffer cache hit ratio (CloudWatch metric)
- DB Load Wait Event: `io/table/sql/handler`, `io/aurora_redo_log_flush`, etc. — I/O wait details
- Host metrics: `os.diskIO.auroraStorage.*`

### Layer 2 Supplement

- `mysql_global_status_innodb_buffer_pool_reads` (rate) — direct disk reads
- `mysql_global_status_innodb_data_reads/writes` (rate)

### Analysis Method

- `BufferCacheHitRatio` drop + `ReadIOPS`↑ + Wait=io/* → buffer pool shortage or large-scale access to cold data
- Because Aurora exposes `BufferCacheHitRatio` directly in CloudWatch, there is no need to compute it manually in Layer 2.

**Layer summary**: **Layer 1 alone is sufficient**. (Aurora provides even the buffer hit ratio via CloudWatch.)

---

## 1-3. Connection Exhaustion

### Layer 1

✅ Provided directly:
- `DatabaseConnections` — number of client connections
- `ConnectionAttempts` — number of connection attempts
- `AbortedClients` — number of abnormally terminated connections
- `AuroraSlowConnectionHandleCount`, `AuroraSlowHandshakeCount` (v3) — slow handshakes

### Layer 2 Supplement

- `mysql_global_status_threads_connected` vs `threads_running` — distinguish whether there are many idle connections

### Analysis Method

- `DatabaseConnections` → approaching max_connections → connection leak / traffic surge
- Layer 2's `threads_connected` high but `threads_running` low → many idle connections (application pool problem) — Layer 2 distinguishes this more clearly

**Layer summary**: Detect with Layer 1, reinforce the "idle vs active" distinction with Layer 2.

---

## 1-4. Lock Contention / Blocking

### Layer 1 (Fact Correction)

✅ **Layer 1 observes lock contention quite directly** (the previous version's "detection only" claim was inaccurate):
- `RowLockTime` (CloudWatch) — average time spent waiting to acquire row locks
- `Deadlocks` (CloudWatch) — deadlocks per second
- `BlockedTransactions` (CloudWatch) — blocked transactions per second
- DB Load Wait Event: `synch/cond/innodb/row_lock_wait`, `lock/table/sql/handler`, etc. — detailed classification of lock waits
- PI counters: `db.Locks.Innodb_row_lock_time` (native), `db.Locks.innodb_row_lock_waits`, `db.Locks.innodb_deadlocks`, `db.Locks.innodb_lock_timeouts` (non-native)

### Layer 2 Supplement

- `mysql_global_status_innodb_row_lock_current_waits` — current number of lock waits (provided by default)
- `mysql_global_status_innodb_row_lock_waits` (rate), `innodb_row_lock_time_avg`

### The Precise Limit of Layers 1 and 2

❌ **"Which transaction/query is blocking which other one" (the blocking edge) is nowhere in Layer 1 or Layer 2.**

**Rationale (verified against official documentation)**:
- CloudWatch/PI provide **"session- and instance-level aggregates and activity"**. `BlockedTransactions` is a **count** ("how many transactions were blocked per second"), and `RowLockTime` is a **time total**. The **relationship (edge)** of "who is blocking whom" is not in the data model.
- Layer 2's `innodb_row_lock_current_waits` is also a **global-scale counter**, so it has no session/query dimension.
- Especially if the blocking party is **idle-in-transaction** (currently running no query), that session will not appear as activity in DB Load / Top SQL / BlockedTransactions anywhere.

### Turning to Layer 3 (Custom) — This Is the Core Value of Custom

Join `performance_schema.data_lock_waits` + `information_schema.innodb_trx` to query the **blocking relationship graph** directly. (Official confirmation: `data_lock_waits` requires no consumer/instrument; it can be used immediately with only `SELECT` privilege — MySQL 8.0 / Aurora MySQL 8.0)

```sql
SELECT
  waiting_trx.trx_id            AS waiting_trx,
  waiting_trx.trx_mysql_thread_id AS waiting_thread,
  LEFT(waiting_trx.trx_query, 150) AS waiting_query,
  blocking_trx.trx_id           AS blocking_trx,
  blocking_trx.trx_mysql_thread_id AS blocking_thread,
  LEFT(COALESCE(blocking_trx.trx_query, '(idle in transaction — no active query)'), 150) AS blocking_query,
  blocking_trx.trx_state,
  TIMESTAMPDIFF(SECOND, blocking_trx.trx_started, NOW()) AS blocking_age_sec
FROM performance_schema.data_lock_waits w
JOIN information_schema.innodb_trx waiting_trx
  ON w.requesting_engine_transaction_id = waiting_trx.trx_id
JOIN information_schema.innodb_trx blocking_trx
  ON w.blocking_engine_transaction_id = blocking_trx.trx_id;
```

### Deep-Dive Comparison

| Check Item | Layer 1 (CW DB Insights) | Layer 2 (Exporter default) | Layer 3 (Custom) |
|-----------|:----------------------:|:---------------------:|:--------------:|
| Lock contention occurring | ✅ RowLockTime/Deadlocks/BlockedTransactions | ✅ innodb_row_lock_* | ✅ |
| Deadlock count | ✅ Deadlocks | ✅ (global_status) | ✅ |
| Blocked transaction count | ✅ BlockedTransactions | ⚠️ current_waits | ✅ |
| Lock-wait Wait Event detail | ✅ row_lock_wait etc. | ❌ | ✅ |
| **Identify offending session/query** | ❌ | ❌ | ✅ **data_lock_waits** |
| **When the offender is idle-in-tx** | ❌ does not appear as activity | ❌ | ✅ explicit |
| Confirm KILL target | ❌ | ❌ | ✅ |

**Layer summary**: The **scale, frequency, and deadlock count of lock contention are already well provided by Layer 1**. The unique value of custom is the **blocking edge (identifying the offender)**.

---

## 1-5. Replica Lag

### Layer 1

✅ Provided directly:
- `AuroraReplicaLag` (ms), `AuroraReplicaLagMaximum` / `Minimum`
- `AuroraBinlogReplicaLag` (seconds, for binlog replication)

### Layer 2 Supplement

- `mysql_slave_status_seconds_behind_master` (for binlog replication)

**Layer summary**: **Layer 1 alone is sufficient**.

---

## 1-6. Memory Shortage / OOM

### Layer 1

✅ Provided directly:
- `FreeableMemory` — available memory
- Host metrics: `os.memory.{free,cached,buffers}`, `os.swap.*`
- `AuroraMemoryHealthState` (v3.06.1+): 0=normal / 5=moderate pressure / 10=severe — **provides memory health state directly**
- `AuroraMemoryNumDeclinedSqlTotal`, `AuroraMemoryNumKillConnTotal`, `AuroraMemoryNumKillQueryTotal` (v3.06.1+) — OOM avoidance activity
- `AuroraNumOomRecoveryTriggered/Successful`, `AuroraMillisecondsSpentInOomRecovery` (v3.08+)

### Layer 2 Supplement

- `mysql_global_status_innodb_buffer_pool_pages_free`
- `mysql_global_status_created_tmp_disk_tables` (rate) — on-disk temporary tables

**Layer summary**: Aurora MySQL v3 **provides memory health and OOM in great detail at Layer 1**. Disk temporary-table frequency is reinforced by Layer 2.

---

## 1-7. Slow Queries / Inefficient Queries

### Layer 1

✅ Provided directly:
- Top SQL — ranking by DB Load contribution, calls/latency/rows
- `SelectThroughput`, `DMLThroughput`, `DDLThroughput`, and each `*Latency`
- slow query log (CloudWatch Logs)

### Layer 2 Supplement

- `mysql_global_status_slow_queries` (rate)
- `mysql_global_status_select_scan`, `select_full_join`, `handler_read_rnd_next` (rate) — full-scan/join indicators (global_status, provided by default)

### Layer 1's Limit + Custom Supplement

⚠️ Top SQL gives the "top query by load", but **digest-detail indicators such as examine_ratio (scan/return ratio), no_index_used, tmp_disk_tables** are not on the screen. These exist in `events_statements_summary_by_digest`, and **while they are collected by default in MySQL** (statements_digest consumer ON), the CloudWatch Top SQL UI does not expose these columns, and the Layer 2 exporter also does not collect them by default (`collect.perf_schema.eventsstatements` disabled).

```sql
-- Custom (deep tier): digest-detail inefficiency indicators
SELECT
  DIGEST AS sql_digest, SCHEMA_NAME,
  COUNT_STAR AS exec_count,
  SUM_TIMER_WAIT/1e12 AS total_sec,
  ROUND(SUM_ROWS_EXAMINED / NULLIF(SUM_ROWS_SENT,0), 1) AS examine_ratio,
  SUM_NO_INDEX_USED AS no_index_used,
  SUM_SELECT_FULL_JOIN AS full_joins,
  SUM_CREATED_TMP_DISK_TABLES AS tmp_disk_tables
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME IS NOT NULL
ORDER BY SUM_TIMER_WAIT DESC LIMIT 20;
```

**Layer summary**: Identifying the top-load query is sufficient with Layer 1. The **digest-detail indicators of "why it is inefficient"** are supplemented by custom (or by enabling the Layer 2 eventsstatements collector).

---

## 1-8. InnoDB History List Length (HLL) / Purge Delay — (Full Fact Correction)

> ⚠️ **Correction of previous-version error**: The claim "HLL is not in CloudWatch" was a **clear error**. Below are the precise facts.

### Layer 1 (CloudWatch Database Insights) — Provides HLL·Purge Directly

✅ Aurora MySQL **provides the following directly as CloudWatch metrics** (`AWS/RDS` namespace):

| CloudWatch Metric | Description | Version |
|-------------------|------|------|
| `RollbackSegmentHistoryListLength` | **The HLL value itself** | All versions |
| `PurgeBoundary` | Transaction number allowed for purge. When it does not advance for a long time, it is a sign that a long-running TX is blocking purge | v2≥2.11 / v3≥3.08 |
| `PurgeFinishedPoint` | Purge progress point (progress speed) | v2≥2.11 / v3≥3.08 |
| `TruncateFinishedPoint` | undo truncation progress point | v2≥2.11 / v3≥3.08 |
| `TransactionAgeMaximum` | Age of the oldest active transaction | v3≥3.08 |
| `ActiveTransactions` | Number of active transactions per second | Default in v3.08+, earlier requires innodb_monitor_enable |

✅ PI counters also provide `db.Transactions.trx_rseg_history_len` (non-native).
✅ Aurora MySQL **Proactive Insights** automatically detects HLL spikes and guides you to the cause (long-running transaction) and remediation.

### Layer 2 (Exporter) — Not Provided by Default

❌ HLL (`trx_rseg_history_len`) is in `information_schema.innodb_metrics`, and this collector (`collect.info_schema.innodb_metrics`) is **disabled by default**. In an environment using only Layer 2, separate enablement or custom is required.

### Layer 1's Limit + Layer 3 Supplement

⚠️ Layer 1 **provides all of** the HLL value, trend, purge status, and the oldest TX age, but the **precise thread_id / query text of that long-running transaction** (confirming the KILL target) is not expressed as a metric (scalar). The AWS official documentation also guides you to query `information_schema.innodb_trx` at the remediation stage.

```sql
-- Custom: identify the transaction causing the HLL spike (based on the AWS official documentation's recommended query)
SELECT
  a.trx_id, a.trx_state, a.trx_started,
  TIMESTAMPDIFF(SECOND, a.trx_started, NOW()) AS seconds_open,
  a.trx_rows_modified, b.USER, b.host, b.db, b.command, b.state,
  LEFT(COALESCE(a.trx_query, '(idle in transaction)'), 150) AS query
FROM information_schema.innodb_trx a
JOIN information_schema.processlist b ON a.trx_mysql_thread_id = b.id
WHERE TIMESTAMPDIFF(SECOND, a.trx_started, NOW()) > 10
ORDER BY a.trx_started;
```

### Deep-Dive Comparison

| Check Item | Layer 1 (CW DB Insights) | Layer 2 (Exporter default) | Layer 3 (Custom) |
|-----------|:----------------------:|:---------------------:|:--------------:|
| HLL value·trend | ✅ RollbackSegmentHistoryListLength | ❌ not collected by default | ✅ |
| Purge status | ✅ PurgeBoundary/FinishedPoint | ❌ | △ |
| Oldest TX age | ✅ TransactionAgeMaximum(v3.08+) | ❌ | ✅ |
| Automatic anomaly detection | ✅ Proactive Insights | ❌ | ❌ |
| **Causing TX thread_id/query** | ❌ (guidance to query only) | ❌ | ✅ confirms KILL target |

**Layer summary**: HLL·Purge **detection, trend, and automatic alerting are already very well provided by Layer 1**. Custom is not "detection" but a supplement for **confirming the KILL-target transaction**, and it also serves the role of **supplementing a Layer 2-only environment**.

---

# Part 2. Per-Layer Role Summary

The previous version overstated that "only custom detects HLL/Lock", but **as a result of verification against official documentation, Layer 1 (CloudWatch Database Insights) already provides most of it**. The genuine value of custom metrics is limited to the following 3 things:

| Custom's True Unique Value | Reason | Applies To |
|-------------------------|------|------|
| **① Lock blocking edge (identifying the offender)** | The relationship information is nowhere in CloudWatch/PI/default exporter (only `data_lock_waits` holds it) | 1-4 |
| **② Confirming a specific session/query** | Layer 1 goes up to value·trend·automatic alerting; custom confirms the KILL-target thread_id | 1-8 HLL, 1-4 Lock |
| **③ Supplementing a Layer 2-only environment** | The default 6 exporter collectors do not collect HLL/digest → fill in with custom | 1-7, 1-8 |

**Key insights**:
- CloudWatch Database Insights (Layer 1) provides resources·Lock·HLL·Purge·replication·memory·Top SQL **very broadly**.
- Custom metrics are not "what Layer 1 cannot see", but cover **mainly the narrow, well-defined domain of "relationships (blocking edge)" and "confirming the session to remediate"**.
- Packaging custom as an "all-purpose new detection method" is inaccurate. The accurate positioning is **"a supplementary layer that refines Layer 1's detection to a remediation-actionable level"**.

---

# Appendix A. Fault Reproduction Scripts (Deterministic Reproduction Only)

> Only cases that **always reproduce identically regardless of who runs them or where** are provided. Cases that depend on workload/timing/statistics and therefore are not guaranteed to reproduce — such as Adaptive Hash Index efficiency or execution-plan changes — are excluded.
> ⚠️ Absolutely run only on a **test/workshop-only DB**. Prohibited in production.

## A-0. Common Schema and Dummy Data

```sql
CREATE DATABASE IF NOT EXISTS faultlab;
USE faultlab;

CREATE TABLE IF NOT EXISTS orders (
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  customer_id   BIGINT NOT NULL,
  status        VARCHAR(20) NOT NULL,
  amount        DECIMAL(12,2) NOT NULL,
  region        VARCHAR(50) NOT NULL,
  note          VARCHAR(255),
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS customers (
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  name          VARCHAR(100) NOT NULL,
  email         VARCHAR(150) NOT NULL,
  grade         VARCHAR(20) NOT NULL,
  signup_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

-- Dummy data (recursive CTE, MySQL 8.0+)
SET SESSION cte_max_recursion_depth = 1000000;

INSERT INTO customers (name, email, grade)
WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 100000)
SELECT CONCAT('customer_', n), CONCAT('user', n, '@example.com'),
       ELT(1 + (n % 3), 'BRONZE', 'SILVER', 'GOLD') FROM seq;

INSERT INTO orders (customer_id, status, amount, region, note)
WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 1000000)
SELECT 1 + FLOOR(RAND(n) * 100000),
       ELT(1 + (n % 4), 'PENDING', 'PAID', 'SHIPPED', 'CANCELLED'),
       ROUND(RAND(n) * 1000, 2),
       ELT(1 + (n % 5), 'us-east', 'us-west', 'eu', 'apac', 'sa'),
       REPEAT('x', 100)
FROM seq;
```

## A-1. Lock Blocking Chain (100% Deterministic)

```sql
-- Session 1 (blocking party) — does not COMMIT
USE faultlab;
START TRANSACTION;
UPDATE orders SET status = 'PROCESSING' WHERE id = 100;
-- Held in an idle-in-transaction state → holds an exclusive lock on the id=100 row

-- Sessions 2, 3, 4 ... (victims) — different connections
USE faultlab;
UPDATE orders SET status = 'SHIPPED' WHERE id = 100;  -- waits indefinitely
```

**Detection**: Layer 1 `BlockedTransactions`↑, DB Load Wait=row_lock_wait. However, Session 1 (idle) does not appear as activity → identify blocking_thread with the Appendix 1-4 custom query. **Cleanup**: `COMMIT/ROLLBACK` or `KILL` Session 1.

## A-2. History List Length Spike (100% Deterministic)

```sql
-- Session 1 (triggers the HLL spike) — pins the read view, does not commit
USE faultlab;
SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;
START TRANSACTION;
SELECT COUNT(*) FROM orders;  -- pins the snapshot
-- does not COMMIT

-- Session 2 (generates a large amount of undo) — a different connection
USE faultlab;
UPDATE orders SET amount = amount + 1 WHERE id BETWEEN 1 AND 100000;
UPDATE orders SET amount = amount - 1 WHERE id BETWEEN 1 AND 100000;
UPDATE orders SET amount = amount + 1 WHERE id BETWEEN 1 AND 100000;
```

**Detection**: Layer 1 `RollbackSegmentHistoryListLength` spike + `PurgeBoundary` stalled + Proactive Insights alert. Identify the causing TX with the Appendix 1-8 custom query. **Cleanup**: `COMMIT` Session 1.

## A-3. Slow Query / Full Table Scan (100% Deterministic)

```sql
USE faultlab;
-- note column has no index → always a full scan
SELECT COUNT(*) FROM orders WHERE note LIKE '%specific_pattern%';
-- amount column has no index → full scan + sort
SELECT region, COUNT(*), AVG(amount) FROM orders
WHERE amount > 500 GROUP BY region ORDER BY COUNT(*) DESC;
```

**Detection**: Layer 2 `handler_read_rnd_next`↑, `select_scan`↑ (provided by default). Layer 1 Top SQL top rank. Digest details via the Appendix 1-7 custom. **Cleanup**: add an index.

## A-4. On-Disk Temporary Table (100% Deterministic)

```sql
USE faultlab;
SELECT CONCAT(region, '-', status) AS grp, COUNT(*) AS cnt,
       GROUP_CONCAT(id ORDER BY id SEPARATOR ',') AS id_list
FROM orders GROUP BY CONCAT(region, '-', status) ORDER BY cnt DESC;
```

**Detection**: Layer 2 `created_tmp_disk_tables` (rate)↑. **Cleanup**: query optimization or (at the user's discretion) adjust tmp_table_size.

## A-5. Connection Exhaustion (100% Deterministic)

```bash
for i in $(seq 1 100); do
  MYSQL_PWD="$MYSQL_PASSWORD" dbops-mysql -h <endpoint> -u <user> faultlab -e "SELECT SLEEP(300);" &
done
```

**Detection**: Layer 1 `DatabaseConnections` approaching max. Layer 2 `threads_connected`↑, `threads_running` low (idle). **Cleanup**: `KILL` or terminate the script.

## A-6. Unused Index (100% Deterministic)

```sql
USE faultlab;
CREATE INDEX idx_orders_note ON orders(note(50));  -- run only queries that do not use this index
SELECT COUNT(*) FROM orders WHERE status = 'PAID';
```

**Detection**: `idx_orders_note` shown in the custom `sys.schema_unused_indexes`. **Cleanup**: `DROP INDEX` (after review).

## Reproduction Summary

| Scenario | Deterministic | Primary Detection Layer |
|----------|:--------:|--------------|
| A-1 Lock blocking chain | ✅ | Layer 1 detection + custom offender identification |
| A-2 HLL spike | ✅ | Layer 1 (RollbackSegmentHistoryListLength+Proactive) + custom TX identification |
| A-3 Slow query/full scan | ✅ | Layers 1 & 2 + custom digest |
| A-4 On-disk temporary table | ✅ | Layer 2 |
| A-5 Connection exhaustion | ✅ | Layers 1 & 2 |
| A-6 Unused index | ✅ | Custom |
| ~~AHI efficiency~~ | ❌ excluded | Workload-dependent (non-deterministic) |
| ~~Execution-plan change~~ | ❌ excluded | Optimizer-statistics-dependent |

---

# Appendix B. Layer 1 CloudWatch Database Insights Key Metrics (Aurora MySQL, Verified)

| Category | Metrics | Notes |
|------|--------|------|
| CPU | `CPUUtilization`, `os.cpuUtilization.*` | host 1-second |
| Memory | `FreeableMemory`, `AuroraMemoryHealthState`(v3.06.1+), `os.memory.*`, `os.swap.*` | |
| I/O | `ReadIOPS`,`WriteIOPS`,`ReadLatency`,`WriteLatency`,`DiskQueueDepth`,`BufferCacheHitRatio` | |
| Connections | `DatabaseConnections`,`ConnectionAttempts`,`AbortedClients`,`AuroraSlowHandshakeCount`(v3) | |
| Lock | `RowLockTime`,`Deadlocks`,`BlockedTransactions` | + PI db.Locks.* |
| HLL/Purge | `RollbackSegmentHistoryListLength`,`PurgeBoundary`,`PurgeFinishedPoint`,`TruncateFinishedPoint`,`TransactionAgeMaximum` | Purge* are v2≥2.11/v3≥3.08 |
| Transactions | `ActiveTransactions`,`CommitThroughput`,`CommitLatency`,`Deadlocks` | |
| Replication | `AuroraReplicaLag`,`AuroraReplicaLagMaximum/Minimum`,`AuroraBinlogReplicaLag` | |
| Throughput | `SelectThroughput`,`DMLThroughput`,`DDLThroughput` + each `*Latency` | |
| DB Load | AAS + ~39 Wait Events (`synch/*`,`io/*`,`lock/*`) | session activity |
| Top SQL | per-query load/calls/latency/rows | |

---

# Appendix C. Sources and Verification

| Fact | Source |
|------|------|
| Aurora MySQL CloudWatch metrics (including HLL/Lock/Purge) | docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html |
| HLL / Proactive Insights | .../proactive-insights.history-list.html |
| Wait Event list | .../AuroraMySQL.Reference.Waitevents.html |
| PI counters (db.Locks.*, db.Transactions.trx_rseg_history_len, etc.) | .../USER_PerfInsights_Counters.html |
| CloudWatch Database Insights consolidation | docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html |
| mysqld_exporter default 6 collectors (innodb_metrics/perf_schema disabled) | github.com/prometheus/mysqld_exporter (scrapers map) |
| Performance Schema default consumers (waits/stages OFF, statements_digest ON) | dev.mysql.com/doc/refman/8.0/en/performance-schema-consumer-filtering.html |
| data_lock_waits (no consumer/instrument required) | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html |

> The per-layer detection feasibility determinations in this document were cross-verified against the sources above. Errors from the previous version, such as "HLL is not in CloudWatch", have been fully corrected.
