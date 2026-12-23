#!/usr/bin/env python3
"""Rewrite Grafana panels that bypass the dbha: canonical layer.

Two exporter replicas scraping the same DB make every raw-metric panel draw two
overlapping lines. Each substitution below replaces one raw/bypass expression
with the canonical (or legacy-alias) recorded series, so chart and AI read the
same value. Dimensions (wait_type, cmd, db, datname) stay in the selector and
are therefore still preserved.

Substitutions are exact string matches, applied to the raw file text so Grafana
JSON formatting, panel ids and layout are untouched.

Usage:
  migrate_dashboards.py <repo-root>            # apply
  migrate_dashboards.py <repo-root> --check    # report only, exit 1 on pending
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

CARRY = "account_id, region, namespace, job, instance, db_instance, db_engine"

# (file suffix, old expression, new expression)
SUBSTITUTIONS: list[tuple[str, str, str]] = [
    # ---- Redis / ElastiCache dashboards (raw bypass, single-quoted selectors)
    ("grafana-elasticache.json",
     "redis_memory_used_bytes{instance=~'$instance'} / redis_memory_max_bytes{instance=~'$instance'} * 100",
     "redis:memory_utilization_percent:max{instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "rate(redis_keyspace_hits_total{instance=~'$instance'}[5m]) / (rate(redis_keyspace_hits_total{instance=~'$instance'}[5m]) + rate(redis_keyspace_misses_total{instance=~'$instance'}[5m])) * 100",
     "redis:hit_rate:max{instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "redis_instantaneous_ops_per_sec{instance=~'$instance'}",
     "db:redis_ops_per_sec{instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "redis_connected_clients{instance=~'$instance'}",
     "redis:connected_clients:max{instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "rate(redis_evicted_keys_total{instance=~'$instance'}[5m])",
     "redis:evicted_keys_rate:max{instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "rate(redis_expired_keys_total{instance=~'$instance'}[5m])",
     "db:redis_expired_keys_rate{instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "rate(redis_commands_total{cmd='get',instance=~'$instance'}[5m])",
     "dbha:redis_commands_total:rate5m{cmd='get',instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "rate(redis_commands_total{cmd='set',instance=~'$instance'}[5m])",
     "dbha:redis_commands_total:rate5m{cmd='set',instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "redis_slowlog_length{instance=~'$instance'}",
     "dbha:redis_slowlog_length:max{instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "redis_blocked_clients{instance=~'$instance'}",
     "db:redis_blocked_clients{instance=~'$instance'}"),
    ("grafana-elasticache.json",
     "redis_db_keys{instance=~'$instance'}",
     "redis:keyspace_keys:max{instance=~'$instance'}"),

    # ---- SQL Server dashboards (the fully-bypassed ones, F6/F7/F10)
    ("grafana-sqlserver.json",
     "sqlserver_rt_buffer_cache_hit_ratio_hit_ratio{instance=~'$instance'}",
     "sqlserver:buffer_cache_hit_ratio:max{instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "mssql_page_life_expectancy{instance=~'$instance'}",
     "sqlserver:page_life_expectancy:max{instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "mssql_batch_requests{instance=~'$instance'}",
     "sqlserver:batch_requests_per_second:max{instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "topk(5, rate(sqlserver_std_wait_stats_wait_time_ms{instance=~'$instance'}[5m]))",
     "topk(5, dbha:sqlserver_std_wait_stats_wait_time_ms:rate5m{instance=~'$instance'})"),
    ("grafana-sqlserver.json",
     "sum without(database,state) (mssql_connections{instance=~'$instance'})",
     "sqlserver:user_connections:max{instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "sqlserver_rt_blocking_sessions_blocked_count{instance=~'$instance'}",
     "dbha:sqlserver_rt_blocking_sessions_blocked_count:max{instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "rate(sqlserver_std_wait_stats_wait_time_ms{wait_type=~'LCK_M_.*',instance=~'$instance'}[5m])",
     "dbha:sqlserver_std_wait_stats_wait_time_ms:rate5m{wait_type=~'LCK_M_.*',instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "mssql_deadlocks{instance=~'$instance'}",
     "sqlserver:deadlocks_per_second:max{instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "rate(sqlserver_rt_sql_compilations_sec_cntr_value{instance=~'$instance'}[5m])",
     "dbha:sqlserver_rt_sql_compilations_sec_cntr_value:rate5m{instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "rate(sqlserver_rt_sql_recompilations_sec_cntr_value{instance=~'$instance'}[5m])",
     "dbha:sqlserver_rt_sql_recompilations_sec_cntr_value:rate5m{instance=~'$instance'}"),
    ("grafana-sqlserver.json",
     "sqlserver_rt_memory_grants_pending_cntr_value{instance=~'$instance'}",
     "db:mssql_memory_grants_pending{instance=~'$instance'}"),

    # ---- MySQL overview (F8: inline max without(pod) duplicates of the rules)
    ("mysql-overview.json",
     'mysql_global_variables_max_connections{instance=~"$instance"}',
     'dbha:mysql_global_variables_max_connections:max{instance=~"$instance"}'),
    ("mysql-overview.json",
     'max without(pod) (rate(mysql_global_status_questions{instance=~"$instance"}[5m]))',
     'db:mysql_questions_rate{instance=~"$instance"}'),
    ("mysql-overview.json",
     'max without(pod) (mysql_global_status_innodb_buffer_pool_pages_free{instance=~"$instance"})',
     'dbha:mysql_global_status_innodb_buffer_pool_pages_free:max{instance=~"$instance"}'),
    ("mysql-overview.json",
     'max without(pod) (mysql_global_status_innodb_buffer_pool_pages_dirty{instance=~"$instance"})',
     'dbha:mysql_global_status_innodb_buffer_pool_pages_dirty:max{instance=~"$instance"}'),

    # ---- PostgreSQL overview
    ("postgresql-overview.json",
     'postgresql:connections_total:max{instance=~"$instance"} / on(instance) group_left() max without(pod) (pg_settings_max_connections{instance=~"$instance"}) * 100',
     'postgresql:connections_total:max{instance=~"$instance"} / on(' + CARRY + ') group_left() dbha:pg_settings_max_connections:max{instance=~"$instance"} * 100'),
    ("postgresql-overview.json",
     'max without(pod) (pg_settings_max_connections{instance=~"$instance"})',
     'dbha:pg_settings_max_connections:max{instance=~"$instance"}'),
    ("postgresql-overview.json",
     'max without(pod) (rate(pg_stat_database_xact_commit{instance=~"$instance"}[5m]))',
     'dbha:pg_stat_database_xact_commit:rate5m{instance=~"$instance"}'),
    ("postgresql-overview.json",
     'max without(pod) (rate(pg_stat_database_xact_rollback{instance=~"$instance"}[5m]))',
     'dbha:pg_stat_database_xact_rollback:rate5m{instance=~"$instance"}'),
    ("postgresql-overview.json",
     'max without(pod) (pg_stat_user_tables_n_dead_tup{instance=~"$instance"}) / (max without(pod) (pg_stat_user_tables_n_live_tup{instance=~"$instance"}) + max without(pod) (pg_stat_user_tables_n_dead_tup{instance=~"$instance"})) * 100',
     'dbha:pg_stat_user_tables_n_dead_tup:max{instance=~"$instance"} / (dbha:pg_stat_user_tables_n_live_tup:max{instance=~"$instance"} + dbha:pg_stat_user_tables_n_dead_tup:max{instance=~"$instance"}) * 100'),

    # ---- Redis overview
    ("redis-overview.json",
     'max without(pod) (redis_connected_clients{instance=~"$instance"})',
     'redis:connected_clients:max{instance=~"$instance"}'),
    ("redis-overview.json",
     'max without(pod) (redis_memory_max_bytes{instance=~"$instance"})',
     'db:redis_memory_max_bytes{instance=~"$instance"}'),
    ("redis-overview.json",
     'max without(pod) (redis_memory_used_rss_bytes{instance=~"$instance"})',
     'dbha:redis_memory_used_rss_bytes:max{instance=~"$instance"}'),
    ("redis-overview.json",
     'max without(pod) (rate(redis_keyspace_hits_total{instance=~"$instance"}[5m]))',
     'db:redis_keyspace_hits_rate{instance=~"$instance"}'),
    ("redis-overview.json",
     'max without(pod) (rate(redis_keyspace_misses_total{instance=~"$instance"}[5m]))',
     'db:redis_keyspace_misses_rate{instance=~"$instance"}'),
    ("redis-overview.json",
     'max without(pod) (redis_db_keys_expiring{instance=~"$instance"})',
     'dbha:redis_db_keys_expiring:max{instance=~"$instance"}'),
    ("redis-overview.json",
     'max without(pod) (rate(redis_expired_keys_total{instance=~"$instance"}[5m]))',
     'db:redis_expired_keys_rate{instance=~"$instance"}'),

    # ---- SQL Server overview
    ("sqlserver-overview.json",
     'topk(5, max without(pod) (rate(sqlserver_std_wait_stats_wait_time_ms{instance=~"$instance"}[5m])))',
     'topk(5, dbha:sqlserver_std_wait_stats_wait_time_ms:rate5m{instance=~"$instance"})'),
    ("sqlserver-overview.json",
     'max without(pod) (rate(sqlserver_rt_sql_compilations_sec_cntr_value{instance=~"$instance"}[5m]))',
     'dbha:sqlserver_rt_sql_compilations_sec_cntr_value:rate5m{instance=~"$instance"}'),
    ("sqlserver-overview.json",
     'max without(pod) (rate(sqlserver_rt_sql_recompilations_sec_cntr_value{instance=~"$instance"}[5m]))',
     'dbha:sqlserver_rt_sql_recompilations_sec_cntr_value:rate5m{instance=~"$instance"}'),

    # ---- $instance template variables: list DB names from a deduped series so
    #      two exporter replicas no longer produce two dropdown entries.
    ("mysql-overview.json", "label_values(mysql_up, instance)", "label_values(dbha:mysql_up:max, instance)"),
    ("postgresql-overview.json", "label_values(pg_up, instance)", "label_values(dbha:pg_up:max, instance)"),
    ("redis-overview.json", "label_values(redis_up, instance)", "label_values(dbha:redis_up:max, instance)"),
    ("sqlserver-overview.json", "label_values(mssql_up, instance)", "label_values(dbha:mssql_up:max, instance)"),
    ("grafana-elasticache.json", "label_values(redis_connected_clients, instance)",
     "label_values(dbha:redis_connected_clients:max, instance)"),
    ("grafana-sqlserver.json", "label_values(mssql_page_life_expectancy, instance)",
     "label_values(dbha:mssql_page_life_expectancy:max, instance)"),
    # ---- Oracle dashboard (grafana-oracle.json, raw bypass; Oracle was missing
    #      from the spec entirely until the inventory regex was widened).
    #      Rates move to :rate5m (per-replica rate first, gate after), gauges to :max.
    ("grafana-oracle.json",
     "(1 - rate(oracledb_rt_sysstat_counters_physical_reads{instance=~'$instance'}[5m]) / clamp_min(rate(oracledb_rt_sysstat_counters_consistent_gets{instance=~'$instance'}[5m]) + rate(oracledb_rt_sysstat_counters_db_block_gets{instance=~'$instance'}[5m]), 1)) * 100",
     "(1 - dbha:oracledb_rt_sysstat_counters_physical_reads:rate5m{instance=~'$instance'} / clamp_min(dbha:oracledb_rt_sysstat_counters_consistent_gets:rate5m{instance=~'$instance'} + dbha:oracledb_rt_sysstat_counters_db_block_gets:rate5m{instance=~'$instance'}, 1)) * 100"),
    ("grafana-oracle.json",
     "rate(oracledb_rt_sysstat_counters_physical_reads{instance=~'$instance'}[5m])",
     "dbha:oracledb_rt_sysstat_counters_physical_reads:rate5m{instance=~'$instance'}"),
    ("grafana-oracle.json",
     "rate(oracledb_rt_sysstat_counters_execute_count{instance=~'$instance'}[5m])",
     "dbha:oracledb_rt_sysstat_counters_execute_count:rate5m{instance=~'$instance'}"),
    ("grafana-oracle.json",
     "rate(oracledb_rt_sysstat_counters_parse_count_total{instance=~'$instance'}[5m])",
     "dbha:oracledb_rt_sysstat_counters_parse_count_total:rate5m{instance=~'$instance'}"),
    ("grafana-oracle.json",
     "rate(oracledb_rt_sysstat_counters_parse_count_hard{instance=~'$instance'}[5m])",
     "dbha:oracledb_rt_sysstat_counters_parse_count_hard:rate5m{instance=~'$instance'}"),
    ("grafana-oracle.json",
     'rate(oracledb_rt_system_events_by_class_total_waits{wait_class="Concurrency",instance=~\'$instance\'}[5m])',
     'dbha:oracledb_rt_system_events_by_class_total_waits:rate5m{wait_class="Concurrency",instance=~\'$instance\'}'),
    ("grafana-oracle.json",
     'rate(oracledb_rt_redo_contention_value{stat_name="redo log space requests",instance=~\'$instance\'}[5m])',
     'dbha:oracledb_rt_redo_contention_value:rate5m{stat_name="redo log space requests",instance=~\'$instance\'}'),
    ("grafana-oracle.json",
     "oracledb_rt_sessions_summary_active_sessions{instance=~'$instance'}",
     "dbha:oracledb_rt_sessions_summary_active_sessions:max{instance=~'$instance'}"),
    ("grafana-oracle.json",
     "oracledb_rt_blocking_sessions_blocked_count{instance=~'$instance'}",
     "dbha:oracledb_rt_blocking_sessions_blocked_count:max{instance=~'$instance'}"),
    ("grafana-oracle.json",
     "oracledb_deep_tablespace_usage_used_pct{instance=~'$instance'}",
     "dbha:oracledb_deep_tablespace_usage_used_pct:max{instance=~'$instance'}"),
    # template variable: two replicas must not double the $instance dropdown
    ("grafana-oracle.json",
     'label_values(oracledb_rt_sessions_summary_active_sessions, instance)',
     'label_values(dbha:oracledb_rt_sessions_summary_active_sessions:max, instance)'),
]

def targets(root: str) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        for fn in filenames:
            if fn.endswith(".json"):
                found.append(os.path.join(dirpath, fn))
    return found


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    files = targets(args.root)
    pending = 0
    applied = 0
    for path in files:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        original = text
        for suffix, old, new in SUBSTITUTIONS:
            if not path.endswith(suffix):
                continue
            encoded_old = json.dumps(old)[1:-1]
            encoded_new = json.dumps(new)[1:-1]
            # Guard the left boundary so an already-migrated expression is not
            # matched again: "db:redis_blocked_clients{...}" still contains the
            # raw "redis_blocked_clients{...}" as a substring.
            pattern = re.compile(r"(?<![A-Za-z0-9_:])" + re.escape(encoded_old))
            n = len(pattern.findall(text))
            if n:
                text = pattern.sub(lambda _m: encoded_new, text)
                applied += n
                print(f"{'PENDING' if args.check else 'patched'} {path} x{n}: {old[:70]}")
        if text != original:
            pending += 1
            if not args.check:
                with open(path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
                json.loads(text)  # fail loudly if the rewrite broke the JSON

    if args.check:
        print(f"\n{applied} substitution(s) still pending in {pending} file(s)")
        return 1 if pending else 0
    print(f"\n{applied} substitution(s) applied across {pending} file(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
