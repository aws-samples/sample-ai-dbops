# Aurora MySQL Performance Schema Advanced Enablement Guide (Optional)

> **Purpose**: Explains how to enable Performance Schema's default-disabled consumers/instruments to extend the scope of custom metric collection
> **Written**: 2026-09-08
> **Verification**: All default values (ON/OFF) were cross-verified against the official MySQL 8.0 manual and the mysqld_exporter source code (see the Appendix for sources)
> **Caution**: ⚠️ Parameter tuning must be applied at the **user's own discretion** based on the load and requirements of each operating environment. This document describes the monitoring items you gain and the overhead you incur when enabling each option.

---

## 0. Overview — Why This Guide Is Needed

As confirmed in the [Aurora MySQL Fault Diagnosis Guide], **CloudWatch Database Insights (Layer 1) provides very broad coverage of resources, locks, HLL, purge, and wait events**. However, Performance Schema-based custom metrics (Layer 3) are needed in the following two situations:

1. **Standalone Layer 2 (Prometheus Exporter) environment** — when monitoring with the Exporter alone, without using CloudWatch Database Insights (e.g., on-premises/other clouds, or Grafana-centric operations even on AWS)
2. **Deep information not provided by Layer 1** — e.g., **cumulative time statistics** of wait events (events_waits_summary), per-execution-stage time breakdowns (events_stages), and individual query execution history (events_statements_history_long)

Such data is only collected **when the specific Performance Schema consumers/instruments are enabled**.

---

## 1. Performance Schema Enablement Layers (3-Level Switch)

Performance Schema requires **all three levels of switches** to be turned on for data to be collected:

```
┌──────────────────────────────────────────────────────────────────┐
│ 1. performance_schema = ON              (엔진 자체 활성화)        │
│         ↓                                                        │
│ 2. Instruments 활성화 (ENABLED='YES')   무엇을 계측할지          │
│    setup_instruments 테이블                                      │
│         ↓                                                        │
│ 3. Consumers 활성화 (ENABLED='YES')     어디에 기록할지          │
│    setup_consumers 테이블                                        │
└──────────────────────────────────────────────────────────────────┘
```

**All three must be turned on** for data to accumulate in the corresponding table. If even one is off, a query returns empty values.

### Aurora MySQL Specifics

- Aurora MySQL controls `performance_schema` via the **parameter group** (`performance_schema = 1`), and changing it **requires an instance restart**.
- Some instruments/consumers can be changed immediately via a runtime `UPDATE` (no restart required), but on restart they are reset to the parameter group's configured values.

---

## 2. MySQL 8.0 Default Enablement State (Verified Against the Official Manual)

### Consumer Defaults

| Consumer | Default | Notes |
|----------|:------:|------|
| `global_instrumentation` | ✅ ON | |
| `thread_instrumentation` | ✅ ON | |
| `statements_digest` | ✅ ON | **Top SQL digest aggregation is collected by default** |
| `events_statements_current` | ✅ ON | |
| `events_statements_history` | ✅ ON | Recent per-thread history |
| `events_statements_history_long` | ❌ OFF | Recent global statement history |
| `events_transactions_current` | ✅ ON | |
| `events_transactions_history` | ✅ ON | |
| `events_transactions_history_long` | ❌ OFF | |
| `events_waits_current` | ❌ **OFF** | Entire wait family disabled by default |
| `events_waits_history` | ❌ **OFF** | |
| `events_waits_history_long` | ❌ **OFF** | |
| `events_stages_current` | ❌ **OFF** | Entire stage family disabled by default |
| `events_stages_history` | ❌ **OFF** | |
| `events_stages_history_long` | ❌ **OFF** | |

> Source: MySQL 8.0 Reference Manual §29.4.7 (setup_consumers), §29.12.4 (wait consumers disabled by default), §29.12.5 (stage consumers disabled by default).

### Instrument Defaults

| Instrument | Default State | Notes |
|------------|-----------|------|
| `statement/*` | ✅ Enabled + timed | |
| `transaction` | ✅ Enabled + timed | |
| `wait/*` | ⚠️ Mixed | `wait/io/file/innodb/*`=ON, `wait/io/socket/*`=OFF, etc. |
| `stage/*` | ❌ Mostly OFF | Only some progress instruments are ON |
| `memory/*` | ❌ Globally disabled | |

### ⭐ data_locks / data_lock_waits — No Enablement Needed

**`performance_schema.data_locks` / `data_lock_waits`, used to inspect lock blocking chains, require no consumer/instrument enablement whatsoever.** Per the official MySQL 8.0 manual (§29.12.13):

> "Unlike most Performance Schema data collection, there are no instruments for controlling whether data lock information is collected... The Performance Schema collects information that is already available in the server, so there is no memory or CPU overhead."

→ **Usable immediately as long as you have `SELECT` privilege** (MySQL 8.0.1+ / Aurora MySQL 8.0). No separate enablement option needed.

---

## 3. Enablement Guide by Option

Each option can be **enabled independently**, and the monitoring items gained and the overhead incurred differ.

### [Option A] Wait Event Cumulative Statistics — Wait Analysis for a Standalone Layer 2 Environment

> **If you have Layer 1**: CloudWatch Database Insights' DB Load Wait Events already provide detailed per-session waits, so this option is **mostly unnecessary**.
> **Standalone Layer 2 environment**: To obtain wait event cumulative statistics via the Exporter, you need to enable this option.

#### Enablement

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES', TIMED = 'YES'
WHERE NAME LIKE 'wait/%';

UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME IN ('events_waits_current', 'events_waits_history', 'events_waits_history_long');
```

#### What Becomes Collectable

| Query Target | Description |
|-----------|------|
| `events_waits_summary_global_by_event_name` | Cumulative wait statistics by mutex/rwlock/IO |
| `events_waits_current` | Current wait event for each session |
| `events_waits_summary_by_instance` | I/O waits by file/index |

**Overhead**: 🟡 Medium — Wait instrumentation is the most frequent. Recommend minimizing by selectively enabling only `wait/synch/mutex/%`, `wait/synch/rwlock/%`, and `wait/io/file/%`.

---

### [Option B] Individual Statement Execution History

> **Note**: `statements_digest` (digest aggregation) and `events_statements_history` (per-thread history) are **ON by default**, so Top SQL digest statistics are collected without any additional enablement. This option is only needed when **global individual execution tracing** is required.

#### Enablement

```sql
UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME = 'events_statements_history_long';
```

#### What Becomes Collectable

- `events_statements_history_long` — Recent global statement history (tracing individual queries at a specific point in time)

**Overhead**: 🟢 Low — Fixed-size memory buffer.

---

### [Option C] Stage Instrumentation — Per-Stage Time Breakdown of Query Execution

#### Enablement

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES', TIMED = 'YES'
WHERE NAME LIKE 'stage/%';

UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME IN ('events_stages_current', 'events_stages_history', 'events_stages_history_long');
```

#### What Becomes Collectable

| Query Target | Description |
|-----------|------|
| `events_stages_summary_global_by_event_name` | Time consumed by a query at each stage (sorting/temp table/sending) |
| `events_stages_current` | Which stage a slow query is currently in |

**Key Stages**: `stage/sql/Sorting result`, `stage/sql/Creating tmp table`, `stage/sql/Copying to tmp table on disk` (danger signal), `stage/sql/Sending data`.

**Overhead**: 🟡 Medium — Recorded on every stage transition.

---

### [Option D] Memory Instrumentation — Tracking Memory Usage by Owner

#### Enablement

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES'
WHERE NAME LIKE 'memory/%';
```

#### What Becomes Collectable

| Query Target | Description |
|-----------|------|
| `memory_summary_global_by_event_name` | How much memory each internal structure uses |
| `memory_summary_by_thread_by_event_name` | Per-session memory (leak tracking) |

> **Note**: Aurora MySQL v3 already provides `AuroraMemoryHealthState` and OOM-avoidance metrics in CloudWatch, so if you have Layer 1, memory **state detection** is sufficient. This option is for when you need detailed owner-level tracking of "which internal structure uses memory."

**Overhead**: 🟢 Low — Counts at allocation/deallocation points.

---

### [Option E] Transaction History

> **Note**: The `transaction` instrument and the `events_transactions_current/history` consumers are **ON by default**. This option only adds `events_transactions_history_long` (global history).

#### Enablement

```sql
UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME = 'events_transactions_history_long';
```

**Overhead**: 🟢 Low.

---

### [Option F] Permanent Application — Aurora Parameter Group

A runtime `UPDATE setup_*` is **reset on restart**. For permanent application, use the parameter group:

```
# DB 클러스터/인스턴스 파라미터 그룹
performance_schema = 1                                              # (재시작 필요)
performance-schema-instrument = 'wait/%=ON'
performance-schema-instrument = 'stage/%=ON'
performance-schema-consumer-events-waits-current = ON
performance-schema-consumer-events-waits-history = ON
performance-schema-consumer-events-stages-current = ON
performance-schema-consumer-events-statements-history-long = ON
performance-schema-consumer-events-transactions-history-long = ON
```

> ⚠️ Changing `performance_schema` itself requires a restart. Instrument/consumer parameters take effect on restart.

---

## 4. Recommended Enablement Profiles (User's Own Discretion)

| Profile | Enablement Options | Overhead | Suitable Environment |
|----------|-------------|:--------:|-----------|
| **Minimal** | Keep defaults (digest aggregation only) | 🟢 Very low | High-load production / Layer 1 (CW DB Insights) environment |
| **Standard** | E (transaction long) | 🟢 Low | General production |
| **Advanced** | B + C (statement long + stage) | 🟡 Medium | Performance analysis / staging |
| **Full** | A + B + C + D + E (including wait) | 🟠 Medium~high | Standalone Layer 2 environment / precise fault analysis (temporary) |

> **Recommended pattern**: AWS environments using Layer 1 (CloudWatch Database Insights) are mostly fine with the **Minimal profile**. Escalate only for a standalone Layer 2 environment or when wait cumulative statistics are needed. Since Aurora reflects runtime changes immediately, you can temporarily escalate during fault analysis and then revert.

---

## 5. Custom Metrics Integration

After enabling options, additional collection is possible in custom metrics (`custom-metrics/mysql/`):

| Enablement Option | tier | Additional Collection Query |
|-------------|------|----------------|
| A (wait) | standard | `events_waits_summary_global_by_event_name` Top 20 |
| C (stage) | standard | `events_stages_summary_global_by_event_name` |
| D (memory) | standard | `memory_summary_global_by_event_name` Top 20 |
| (ON by default) | standard | `events_statements_summary_by_digest` (digest — no enablement needed) |
| (no enablement needed) | standard | `data_lock_waits` blocking chain (no consumer/instrument needed) |

### Auto-Detecting Enablement State (Recommended to Include in Custom Metrics)

```sql
SELECT NAME AS consumer, (ENABLED='YES') AS enabled
FROM performance_schema.setup_consumers
WHERE NAME IN (
  'events_waits_history_long', 'events_stages_history_long',
  'events_statements_history_long', 'events_transactions_history_long'
);
```

→ Can be confirmed in Grafana via a "which options are turned on" dashboard.

---

## 6. Summary

| Option | What You Newly Gain | Overhead | If You Have Layer 1? |
|------|-------------|:--------:|---------------|
| A. Wait instrumentation | Cumulative mutex/rwlock/IO waits | 🟡 Medium | Mostly unnecessary (DB Load provides it) |
| B. Statement long | Individual query execution history | 🟢 Low | Situational |
| C. Stage instrumentation | Per-execution-stage time breakdown | 🟡 Medium | Useful (not provided by Layer 1) |
| D. Memory instrumentation | Memory usage by owner | 🟢 Low | For detailed tracking |
| E. Transaction long | Global transaction history | 🟢 Low | Situational |

**Key points**:
- Performance Schema collects only when all three levels of switches (engine + instrument + consumer) are turned on.
- `statements_digest` and `data_locks/data_lock_waits` are **enabled by default / require no enablement** — Top SQL and lock blocking chains can be collected without any additional configuration.
- `events_waits_*` and `events_stages_*` are **OFF by default** — because enabling them incurs overhead, the user selects a profile.
- **If you use Layer 1 (CloudWatch Database Insights)**, a significant portion of wait/memory is already covered, so advanced Performance Schema enablement is mainly useful for a **standalone Layer 2 environment** or for **special analyses that require cumulative statistics**.

---

## Appendix. Sources

| Fact | Source |
|------|------|
| Consumer/instrument default values | dev.mysql.com/doc/refman/8.0/en/performance-schema-consumer-filtering.html (§29.4.7) |
| wait/stage consumers OFF by default | §29.12.4, §29.12.5 |
| data_locks/data_lock_waits require no enablement | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html (§29.12.13) |
| mysqld_exporter default collector | github.com/prometheus/mysqld_exporter (scrapers map) |
| Aurora memory/OOM metrics | docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html |
