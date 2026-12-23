"""Bounded, on-demand PostgreSQL catalog context; no metric/registry additions."""

try:
    from tools import pg_native_identity_context as _identity_context
except ImportError:
    import pg_native_identity_context as _identity_context

ROW_LIMIT = 50
SETTINGS = (
    "idle_in_transaction_session_timeout", "statement_timeout", "lock_timeout",
    "track_io_timing", "track_wal_io_timing", "hot_standby_feedback",
    "max_standby_streaming_delay", "vacuum_freeze_table_age",
    "autovacuum_freeze_max_age", "autovacuum_multixact_freeze_max_age",
    "log_lock_waits", "deadlock_timeout", "log_min_duration_statement",
    "logging_collector", "data_checksums",
)

SETTINGS_QUERY = """
    SELECT clock_timestamp() AS observed_at, requested.name, s.setting, s.unit,
           s.context, s.source, s.pending_restart,
           CASE WHEN s.name IS NULL THEN 'UNAVAILABLE_OR_UNSUPPORTED'
                ELSE 'VISIBLE' END AS visibility
    FROM unnest(%s::text[]) AS requested(name)
    LEFT JOIN pg_settings s ON s.name = requested.name
    ORDER BY requested.name
    LIMIT 16
"""

CONNECTION_QUERY = """
    SELECT clock_timestamp() AS observed_at, a.pid, a.backend_start, a.backend_type,
           CASE WHEN a.client_addr IS NOT NULL THEN 'remote'
                WHEN a.client_port = -1 THEN 'local_socket'
                ELSE 'unknown' END AS connection_scope,
           s.ssl AS tls_encrypted, s.version AS tls_version,
           s.cipher AS tls_cipher, s.bits AS tls_bits,
           g.encrypted AS gss_encrypted,
           CASE WHEN a.client_addr IS NULL THEN NULL
                WHEN s.ssl IS TRUE OR g.encrypted IS TRUE THEN false
                WHEN s.ssl IS FALSE AND g.encrypted IS FALSE THEN true
                ELSE NULL END AS remote_without_tls_or_gss
    FROM pg_stat_activity a
    LEFT JOIN pg_stat_ssl s ON s.pid = a.pid
    LEFT JOIN pg_stat_gssapi g ON g.pid = a.pid
    WHERE a.backend_type IN ('client backend', 'walsender')
      AND a.pid <> pg_backend_pid()
    ORDER BY a.pid
    LIMIT 51
"""

SUBSCRIPTIONS_QUERY = """
    SELECT clock_timestamp() AS observed_at, subid, subname, pid, relid,
           to_jsonb(s)->>'worker_type' AS worker_type,
           to_jsonb(s)->>'leader_pid' AS leader_pid,
           last_msg_receipt_time,
           EXTRACT(EPOCH FROM (clock_timestamp()-last_msg_receipt_time))
               AS message_receipt_age_seconds
    FROM pg_stat_subscription s
    ORDER BY subid, pid NULLS FIRST, relid NULLS FIRST
    LIMIT 51
"""
SUBSCRIPTION_ERRORS_QUERY = """
    SELECT clock_timestamp() AS observed_at, subid, subname,
           apply_error_count AS apply_failure_count, sync_error_count AS sync_failure_count, stats_reset
    FROM pg_stat_subscription_stats
    ORDER BY subid
    LIMIT 51
"""
STATEMENTS_INFO_QUERY = """
    SELECT clock_timestamp() AS observed_at, stats_reset,
           EXTRACT(EPOCH FROM (clock_timestamp()-stats_reset)) AS elapsed_since_reset_seconds,
           dealloc
    FROM pg_stat_statements_info
    LIMIT 1
"""
INDEX_STATE_QUERY = """
    SELECT clock_timestamp() AS observed_at, i.indexrelid, i.indrelid,
           n.nspname AS schemaname, c.relname AS index_name,
           i.indisvalid, i.indisready
    FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE (NOT i.indisvalid OR NOT i.indisready)
      AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    ORDER BY i.indexrelid
    LIMIT 51
"""
RECOVERY_QUERY = """
    SELECT clock_timestamp() AS observed_at, pg_is_in_recovery() AS in_recovery,
           pg_last_wal_receive_lsn()::text AS receive_lsn,
           pg_last_wal_replay_lsn()::text AS replay_lsn,
           pg_last_xact_replay_timestamp() AS last_xact_replay_timestamp
    LIMIT 1
"""
VACUUM_PROGRESS_QUERY = """
    SELECT clock_timestamp() AS observed_at, pid, relid, phase,
           heap_blks_total, heap_blks_scanned, heap_blks_vacuumed
    FROM pg_stat_progress_vacuum
    WHERE datid = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND relid = ANY(%s::oid[])
    ORDER BY relid, pid
    LIMIT 51
"""

SOURCES = {
    "settings": (SETTINGS_QUERY, None, (list(SETTINGS),), len(SETTINGS)),
    "connection_security": (CONNECTION_QUERY, None, None, ROW_LIMIT),
    "subscriptions": (SUBSCRIPTIONS_QUERY, "pg_catalog.pg_stat_subscription", None, ROW_LIMIT),
    "subscription_stats": (SUBSCRIPTION_ERRORS_QUERY, "pg_catalog.pg_stat_subscription_stats", None, ROW_LIMIT),
    "statements_info": (STATEMENTS_INFO_QUERY, "pg_stat_statements_info", None, 1),
    "index_state": (INDEX_STATE_QUERY, None, None, ROW_LIMIT),
    "recovery": (RECOVERY_QUERY, None, None, 1),
}
NOTES = {
    "settings": "Current diagnostic-session settings only, not all role/database/application overrides. "
                "statement_timeout is the enforced diagnostic override, not the workload value. "
                "logging_collector does not prove AWS log export/ingestion; track_io_timing and "
                "track_wal_io_timing are distinct. Missing/hidden settings remain NULL.",
    "connection_security": "Incoming client/walsender sample only; local socket is not remote plaintext. "
                           "NULL encryption/remote verdict means unknown. No IP addresses returned. TLS version/cipher/bits describe only this server-side hop; "
                           "NULL protocol fields are unknown, and GSS/local connections need not use TLS.",
    "subscriptions": "Worker rows keyed by subid/pid/relid; absent PID can mean intentionally disabled. "
                     "Receipt age is not apply lag. PG versions may omit worker_type/leader_pid.",
    "subscription_stats": "Subscription-level cumulative counters; join workers by subid, do not sum "
                           "the same subscription count once per worker. NULL is not zero errors.",
    "statements_info": "Global extension reset metadata only (view normally requires PG14+ and "
                       "pg_stat_statements 1.9+). elapsed_since_reset_seconds is NOT a query "
                       "observation window or a collection window; eviction, selective resets and "
                       "entry creation differ. No percentiles or rates are inferred.",
    "index_state": "Invalid/not-ready identity only; no creation/rebuild timestamps or physical bloat "
                   "inferred. Existing pgstatindex on-demand path is not invoked.",
    "recovery": "Current role and last replay position only. Last transaction replay timestamp is "
                "not recovery start time or lag on an idle publisher; retained positions after "
                "promotion do not prove active recovery. Aurora semantics may differ.",
}


def _probe(cur, relation, read_rows):
    rows, status = read_rows(cur, "capability", "SELECT to_regclass(%s) IS NOT NULL AS supported", (relation,))
    if status != "OK":
        return status
    if not rows or rows[0].get("supported") is not True:
        return "UNSUPPORTED_OR_NOT_VISIBLE"
    return "OK"


def _bounded(cur, name, query, params, limit, read_rows):
    rows, status = read_rows(cur, name, query, params)
    truncated = rows is not None and len(rows) > limit
    return {"status": "TRUNCATED" if truncated else status,
            "rows": None if rows is None else rows[:limit], "truncated": truncated,
            "limit": limit, "visibility": "catalog permissions apply; NULL fields are unknown"}


def collect(cur, names, read_rows):
    result = {}
    for name in names:
        query, relation, params, limit = SOURCES[name]
        status = _probe(cur, relation, read_rows) if relation else "OK"
        gss_status = None
        if name == "connection_security":
            gss_status = _probe(cur, "pg_catalog.pg_stat_gssapi", read_rows)
            if gss_status != "OK":
                query = query.replace("pg_stat_gssapi g", "(SELECT NULL::int AS pid, NULL::boolean AS encrypted WHERE false) g")
        if status == "OK":
            entry = _bounded(cur, name, query, params, limit, read_rows)
        else:
            entry = {"status": status, "rows": None, "truncated": False, "limit": limit}
        if name == "subscriptions":
            declared = _identity_context.subscription_configuration(cur, read_rows)
            entry["declared_configuration"] = declared
            if declared["status"] != "OK" and entry["status"] == "OK":
                entry["status"] = "PARTIAL"
        entry["interpretation"] = NOTES[name]
        if gss_status is not None:
            entry["gss_source_status"] = gss_status
            if gss_status != "OK" and entry["status"] == "OK":
                entry["status"] = "PARTIAL"
        result[name] = entry
    return result


def vacuum_progress(cur, tables, read_rows):
    status = _probe(cur, "pg_catalog.pg_stat_progress_vacuum", read_rows)
    if status != "OK":
        return {"status": status, "rows": None, "truncated": False}
    return _bounded(cur, "vacuum_progress", VACUUM_PROGRESS_QUERY,
                    ([row["relid"] for row in tables],), ROW_LIMIT, read_rows)


STATEMENT_COUNTERS = ("calls", "total_exec_time_ms", "rows", "shared_blks_hit", "shared_blks_read",
                      "temp_blks_read", "temp_blks_written", "wal_bytes")
STATEMENT_BOUNDARY_QUERY = """
    SELECT clock_timestamp() AS observed_at, stats_reset, dealloc,
           current_setting('server_version_num') AS server_version_num,
           pg_postmaster_start_time() AS postmaster_start,
           (SELECT extversion FROM pg_extension WHERE extname = 'pg_stat_statements') AS extension_version
    FROM pg_stat_statements_info
    LIMIT 1
"""


def statement_boundary(cur, read_rows):
    rows, status = read_rows(cur, "statement_boundary", STATEMENT_BOUNDARY_QUERY)
    return {"status": status if rows else (status if status != "OK" else "UNOBSERVED"),
            "data": rows[0] if rows else None}


def compare_statement_snapshots(before, after):
    """Compare observed entry intersections only; reject unverifiable reset/identity windows."""
    import datetime
    import math

    blocked = {"collection_status": "BLOCKED", "entries": [], "workload_total": None}

    def reject(reason):
        return dict(blocked, reason=reason)

    def timestamp(value):
        if not isinstance(value, str):
            raise ValueError("timestamp")
        parsed = datetime.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("timezone")
        return parsed

    if not isinstance(before, dict) or not isinstance(after, dict):
        return reject("INVALID_SNAPSHOT")
    if before.get("collection_status") != "OK" or after.get("collection_status") != "OK":
        return reject("INCOMPLETE_COLLECTION")
    target = before.get("target_identity")
    if not isinstance(target, str) or not target or target != after.get("target_identity"):
        return reject("TARGET_UNCONFIRMED_OR_CHANGED")
    boundaries = []
    try:
        for snapshot in (before, after):
            for name in ("boundary_before", "boundary_after"):
                item = snapshot.get(name)
                if not isinstance(item, dict) or item.get("status") != "OK" or not isinstance(item.get("data"), dict):
                    return reject("BOUNDARY_UNAVAILABLE")
                boundaries.append(item["data"])
        for field in ("stats_reset", "dealloc", "server_version_num", "postmaster_start", "extension_version"):
            values = [b.get(field) for b in boundaries]
            if any(v is None or isinstance(v, bool) for v in values) or any(v != values[0] for v in values):
                return reject("RESET_EVICTION_OR_CONTEXT_CHANGED:" + field)
        if not isinstance(boundaries[0]["dealloc"], int) or boundaries[0]["dealloc"] < 0:
            return reject("INVALID_DEALLOC")
        times = [timestamp(b["observed_at"]) for b in boundaries]
        if not times[0] <= times[1] < times[2] <= times[3]:
            return reject("OVERLAPPING_OR_NONPOSITIVE_WINDOW")
        global_reset = timestamp(boundaries[0]["stats_reset"])
        if global_reset > times[0]:
            return reject("INVALID_RESET_TIME")
        indexes = []
        for snapshot, start, end in ((before, times[0], times[1]), (after, times[2], times[3])):
            rows = snapshot.get("statements")
            if not isinstance(rows, list) or len(rows) > 20:
                return reject("INVALID_BOUNDED_ROWS")
            index = {}
            for row in rows:
                if not isinstance(row, dict):
                    return reject("INVALID_ROW")
                key = tuple(row.get(k) for k in ("dbid", "userid", "queryid", "toplevel"))
                if (any(type(v) is not int or v <= 0 for v in key[:2])
                        or not isinstance(key[2], str) or not key[2].lstrip("-").isdigit()
                        or not -(2**63) <= int(key[2]) < 2**63 or type(key[3]) is not bool):
                    return reject("INCOMPLETE_COMPOSITE_IDENTITY")
                if key in index:
                    return reject("DUPLICATE_IDENTITY")
                observed = timestamp(row.get("observed_at"))
                since = timestamp(row.get("stats_since"))
                if not global_reset <= since <= observed or not start <= observed <= end:
                    return reject("INVALID_ENTRY_WINDOW")
                for counter in STATEMENT_COUNTERS:
                    value = row.get(counter)
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                        return reject("UNAVAILABLE_OR_INVALID_COUNTER:" + counter)
                    if counter != "total_exec_time_ms" and type(value) is not int:
                        return reject("NONEXACT_INTEGER_COUNTER:" + counter)
                index[key] = row
            indexes.append(index)
        entries = []
        for key in sorted(indexes[0].keys() & indexes[1].keys()):
            first, last = indexes[0][key], indexes[1][key]
            if first["stats_since"] != last["stats_since"]:
                return reject("ENTRY_RESET_OR_RECREATED")
            elapsed = (timestamp(last["observed_at"]) - timestamp(first["observed_at"])).total_seconds()
            if elapsed <= 0:
                return reject("NONPOSITIVE_ELAPSED")
            delta = {counter: last[counter] - first[counter] for counter in STATEMENT_COUNTERS}
            if any(v < 0 or not math.isfinite(v) for v in delta.values()):
                return reject("COUNTER_RESET_OR_INVALID_DELTA")
            rates = {counter: value / elapsed for counter, value in delta.items()}
            if any(not math.isfinite(v) for v in rates.values()):
                return reject("INVALID_RATE")
            entries.append({"identity": dict(zip(("dbid", "userid", "queryid", "toplevel"), key)),
                            "elapsed_seconds": elapsed, "delta": delta, "per_second": rates})
    except (ValueError, TypeError, KeyError, OverflowError):
        return reject("MISSING_OR_INVALID_WINDOW_METADATA")
    return {"collection_status": "OK" if entries else "NO_DATA", "entries": entries,
            "workload_total": None, "before_only_count": len(indexes[0].keys() - indexes[1].keys()),
            "after_only_count": len(indexes[1].keys() - indexes[0].keys()),
            "scope": "Intersection of two bounded Top-N snapshots; absent entries are unknown, not zero. "
                     "Rates describe completed statement counters, not CPU utilization or all workload. "
                     "workload_total is intentionally always None, even if every sampled identity matches."}
