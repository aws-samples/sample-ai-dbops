# MySQL Custom Metrics Data Sources — Comprehensive Guide (Layer 3)

> **Date written**: 2026-09-08
> **Purpose**: Make clear that Layer 3 (custom metrics) extracts data from **multiple MySQL internal sources, not just Performance Schema**, and lay out what each source provides.
> **Verification**: Cross-checked against the MySQL 8.0 official manual + mysqld_exporter source code (see the Sources appendix).

---

## 0. Key Point — Layer 3 Is Not a Single Source

Layer 3 custom metrics are often mistaken for being "Performance Schema based," but in reality they are extracted from **five or more distinct internal sources**. Each source holds different information, and certain information exists in only one source.

| # | Data Source | Representative Extracted Information | Replaceable by another source? |
|---|-------------|----------------|:----------------------:|
| 1 | **performance_schema** | Wait Event cumulative statistics, Statement digest, Lock blocking chain | ❌ Unique |
| 2 | **information_schema** | InnoDB metrics (HLL/log_waits/AHI), active transactions, table/index metadata | ❌ Unique |
| 3 | **SHOW ENGINE INNODB STATUS** | Semaphore wait details, latest deadlock report, buffer pool internal state | ❌ Unique (only partially overlaps info_schema) |
| 4 | **sys schema** | Unused indexes, human-readable summary views | ⚠️ Views on top of information_schema/performance_schema |
| 5 | **SHOW GLOBAL STATUS** | Global status counters | ✅ Collected by default by the Layer 2 exporter |

> In other words, "custom metrics = Performance Schema" is inaccurate. Performance Schema is only one of the five sources.

---

## 1. performance_schema

### Unique Information Provided

| Target Table | Extracted Information | Activation Required? |
|-------------|-----------|:------------:|
| `events_statements_summary_by_digest` | Top SQL digest statistics (examine_ratio, no_index_used, tmp_disk_tables, etc.) | ✅ ON by default (statements_digest) |
| `data_lock_waits` + `data_locks` | **Lock blocking chain** (blocker ↔ victim relationship) | ✅ No activation needed (SELECT privilege only) |
| `events_waits_summary_global_by_event_name` | Wait Event **cumulative time statistics** | ⚠️ Requires events_waits consumer activation (OFF by default) |
| `events_stages_summary_global_by_event_name` | Per-stage execution time breakdown | ⚠️ Requires events_stages consumer activation (OFF by default) |
| `memory_summary_global_by_event_name` | Memory usage by subject | ⚠️ Requires memory instrument activation |
| `threads` | Per-session real-time state | ✅ ON by default |

### Key Points

- **The Lock blocking chain (`data_lock_waits`) is the most unique value in performance_schema** — neither CloudWatch nor the exporter has this relationship information anywhere. No activation needed.
- Wait/Stage cumulative statistics require consumer activation (OFF by default) → see [Performance Schema Advanced Activation Guide].

---

## 2. information_schema

### Unique Information Provided

| Target | Extracted Information | Notes |
|------|-----------|------|
| `information_schema.innodb_metrics` | **HLL** (`trx_rseg_history_len`), **log_waits**, **AHI counters** (adaptive_hash_searches) | The Layer 2 exporter does not collect these by default (innodb_metrics collector disabled) |
| `information_schema.innodb_trx` | Active transaction details (trx_id, start time, query, rows_modified) | Essential for pinpointing the TX causing HLL/Lock issues |
| `information_schema.tables` | Per-table data_length, index_length, data_free (fragmentation) | Bloat estimation |
| `information_schema.processlist` | Session list (connection state) | Layer 2 processlist collector disabled |
| `information_schema.innodb_buffer_page` | Buffer pool page distribution | ⚠️ High load — deep tier only |

### Key Points

- **HLL, log_waits, and AHI are extracted from `information_schema.innodb_metrics`** — not from performance_schema.
  - ⚠️ Some counters in `innodb_metrics` are only updated once activated via the `innodb_monitor_enable` setting (e.g., the adaptive_hash columns). HLL (`trx_rseg_history_len`) is provided by default.
- **Active transactions (`innodb_trx`) are essential for pinpointing the thread_id and query of the transaction causing Lock/HLL issues** — even if CloudWatch gives you the HLL figure, this source is required to confirm the KILL target.

---

## 3. SHOW ENGINE INNODB STATUS

### Unique Information Provided (Cannot Be Replaced by Other Sources)

| Section | Extracted Information |
|------|-----------|
| **SEMAPHORES** | mutex/rwlock wait details, semaphore contention (spin rounds, OS waits) |
| **LATEST DETECTED DEADLOCK** | Full **report** of the most recent deadlock (SQL and lock information for both transactions) |
| **LATEST FOREIGN KEY ERROR** | Details of the most recent FK error |
| **BUFFER POOL AND MEMORY** | Buffer pool hit rate, read-ahead, page state (some also in info_schema) |
| **TRANSACTIONS** | Active transaction summary (overlaps info_schema.innodb_trx) |
| **LOG** | LSN, checkpoint, flush state |

### Key Points

- **The SEMAPHORES section and the latest deadlock report exist only in this source.**
  - `Deadlocks` (CloudWatch) gives only the deadlock **count**, and the custom `data_lock_waits` sees only **current** blocking. The **detailed root cause of a past deadlock (including the SQL)** is provided solely by the LATEST DETECTED DEADLOCK section of `SHOW ENGINE INNODB STATUS`.
- ⚠️ Parsing required: this command returns a **text block**, so process it with the exporter's `collect.engine_innodb_status` collector (disabled by default) or a custom parser.
- ⚠️ The latest deadlock retains **only the single most recent event** (not cumulative).

---

## 4. sys schema

### Information Provided (Views on Top of performance_schema/information_schema)

| View | Extracted Information |
|-----|-----------|
| `sys.schema_unused_indexes` | Unused indexes |
| `sys.schema_redundant_indexes` | Redundant indexes |
| `sys.schema_table_statistics` | Per-table I/O summary |
| `sys.statements_with_full_table_scans` | Full-scan queries |
| `sys.innodb_lock_waits` | Lock wait summary (human-readable view of data_lock_waits) |
| `sys.memory_global_by_current_bytes` | Memory usage summary |

### Key Points

- The sys schema is **not a new data source** but a set of views that make performance_schema/information_schema easy for people to read.
- However, `sys.schema_unused_indexes` and the like are practical because they greatly simplify custom queries.
- ⚠️ Some sys views require the underlying performance_schema consumers to be activated for the data to be meaningful.

---

## 5. SHOW GLOBAL STATUS (Reference — Primarily Layer 2)

- Global counters such as `Innodb_row_lock_*`, `Threads_*`, `Handler_*`, `Created_tmp_disk_tables`, `Slow_queries`.
- **The Layer 2 mysqld_exporter collects these by default via `collect.global_status`**, so there is no need to collect them redundantly at Layer 3.
- At the custom level, only supplement the granular values not present in global_status (e.g., the detailed counters from innodb_metrics).

---

## 6. Data Source Mapping by Incident Type

Which source is used for each incident diagnosis:

| Incident | Layer 1 (CW DB Insights) | Layer 3 Source |
|------|------------------------|-----------|
| Lock blocking chain | RowLockTime/Deadlocks/BlockedTransactions | **performance_schema.data_lock_waits** + information_schema.innodb_trx |
| Past deadlock details | Deadlocks (count only) | **SHOW ENGINE INNODB STATUS** (LATEST DEADLOCK) |
| HLL / Purge | RollbackSegmentHistoryListLength, etc. | **information_schema.innodb_metrics** + innodb_trx (causing TX) |
| Top SQL precision | Top SQL (summary) | **performance_schema.events_statements_summary_by_digest** |
| Semaphore/mutex contention | DB Load Wait Event | **SHOW ENGINE INNODB STATUS** (SEMAPHORES) + perf_schema events_waits |
| Unused/redundant indexes | — | **sys.schema_unused_indexes / schema_redundant_indexes** |
| Table Bloat | — | **information_schema.tables** (data_free) |
| Wait Event cumulative statistics | DB Load (real-time sessions) | **performance_schema.events_waits_summary_*** (consumer activation required) |

---

## 7. Summary

- Layer 3 custom metrics are extracted from **five sources**: performance_schema, information_schema, SHOW ENGINE INNODB STATUS, sys schema, and (supplementary) SHOW GLOBAL STATUS.
- Unique value by source:
  - **performance_schema**: Lock blocking chain (data_lock_waits), Top SQL digest, Wait/Stage statistics
  - **information_schema**: HLL, log_waits, AHI (innodb_metrics), active transactions (innodb_trx), table Bloat
  - **SHOW ENGINE INNODB STATUS**: semaphore contention, full past-deadlock report (not obtainable from other sources)
  - **sys**: processed views such as unused indexes
- "Custom metrics = Performance Schema" is inaccurate. Performance Schema is one of the five, and HLL, Bloat, deadlock reports, semaphore contention, and the like come from **other sources**.

---

## Appendix. Sources

| Fact | Source |
|------|------|
| performance_schema tables/defaults | dev.mysql.com/doc/refman/8.0/en/performance-schema.html |
| data_lock_waits needs no activation | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html |
| information_schema.innodb_metrics | dev.mysql.com/doc/refman/8.0/en/information-schema-innodb-metrics-table.html |
| information_schema.innodb_trx | dev.mysql.com/doc/refman/8.0/en/information-schema-innodb-trx-table.html |
| SHOW ENGINE INNODB STATUS | dev.mysql.com/doc/refman/8.0/en/show-engine.html |
| sys schema | dev.mysql.com/doc/refman/8.0/en/sys-schema.html |
| mysqld_exporter default collectors | github.com/prometheus/mysqld_exporter (scrapers map) |
