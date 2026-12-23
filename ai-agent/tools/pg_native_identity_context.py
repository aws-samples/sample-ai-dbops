"""Bounded subscription configuration projection; never reads connection strings."""

SUBSCRIPTION_CONFIG_QUERY = """
    SELECT oid AS subid, subdbid AS dbid, subenabled,
           clock_timestamp() AS observed_at
    FROM pg_subscription
    WHERE subdbid = (SELECT oid FROM pg_database WHERE datname = current_database())
    ORDER BY oid
    LIMIT 51
"""


def subscription_configuration(cur, read_rows):
    rows, status = read_rows(cur, "subscription_configuration", SUBSCRIPTION_CONFIG_QUERY)
    truncated = rows is not None and len(rows) > 50
    return {"status": "TRUNCATED" if truncated else status,
            "rows": rows[:50] if rows is not None else None,
            "truncated": truncated,
            "interpretation": "Declared enable state in current database, not proof a worker is healthy. "
                              "Join subid with worker/error snapshots; timestamps may differ. "
                              "Missing permissions or rows do not mean disabled. No connection strings read."}


WORKLOAD_SETTINGS = ("work_mem", "hash_mem_multiplier", "jit", "synchronous_commit",
                     "statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")
WORKLOAD_DEFAULTS_QUERY = """
    SELECT setdatabase AS dbid, setrole AS userid, o.option_name AS name,
           o.option_value AS setting, clock_timestamp() AS observed_at
    FROM pg_db_role_setting r
    CROSS JOIN LATERAL pg_options_to_table(r.setconfig) o
    WHERE setdatabase IN (0, %s::oid) AND setrole IN (0, %s::oid)
      AND o.option_name = ANY(%s::text[])
    ORDER BY setdatabase, setrole, o.option_name
    LIMIT 29
"""


def workload_defaults(cur, dbid, userid, read_rows):
    if type(dbid) is not int or dbid <= 0 or type(userid) is not int or userid <= 0:
        return {"status": "NOT_COLLECTED_UNKNOWN_TARGET", "rows": None}
    rows, status = read_rows(cur, "workload_defaults", WORKLOAD_DEFAULTS_QUERY,
                             (dbid, userid, list(WORKLOAD_SETTINGS)))
    truncated = rows is not None and len(rows) > 28
    return {"status": "TRUNCATED" if truncated else status,
            "rows": rows[:28] if rows is not None else None, "truncated": truncated,
            "interpretation": "Declared DB/role defaults only, not effective settings of an existing "
                              "workload session. DB+role overrides role-only then DB-only; runtime "
                              "SET/SET LOCAL, connection options and configuration files may differ. "
                              "No matching override is not a default value or proof a GUC is off."}


MAINTENANCE_VIEWS = ("pg_stat_progress_create_index", "pg_stat_progress_analyze", "pg_stat_progress_cluster")
MAINTENANCE_COUNTERS = ("blocks_total", "blocks_done", "tuples_total", "tuples_done",
                        "heap_blks_total", "heap_blks_scanned", "heap_tuples_scanned",
                        "heap_tuples_written", "sample_blks_total", "sample_blks_scanned")


_MAINTENANCE_PROGRESS_TEMPLATE = """SELECT p.pid, p.relid, p.datid, p.phase, a.backend_start, a.query_start,
                          a.wait_event_type, a.wait_event, clock_timestamp() AS observed_at,
                          {columns}
                   FROM {view} p
                   LEFT JOIN pg_stat_activity a ON a.pid = p.pid
                   WHERE p.datid = (SELECT oid FROM pg_database WHERE datname = current_database())
                   ORDER BY p.pid, p.relid LIMIT 21"""


def _maintenance_progress_query(view, columns):
    """진행 뷰 조회 SQL. view 는 MAINTENANCE_VIEWS 고정 목록, columns 는 MAINTENANCE_COUNTERS 로만 만든 목록."""
    if view not in MAINTENANCE_VIEWS:
        raise ValueError("unsupported maintenance view: %r" % (view,))
    if not isinstance(columns, str):
        raise TypeError("columns must be a str built from MAINTENANCE_COUNTERS")
    return _MAINTENANCE_PROGRESS_TEMPLATE.format(columns=columns, view=view)


def maintenance_jobs(cur, read_rows):
    result = {}
    columns = ", ".join("(to_jsonb(p)->>'{}')::bigint AS {}".format(k, k) for k in MAINTENANCE_COUNTERS)
    for view in MAINTENANCE_VIEWS:
        capability, status = read_rows(cur, "maintenance_capability",
            "SELECT to_regclass(%s) IS NOT NULL AS supported", ("pg_catalog." + view,))
        if status != "OK" or not capability or capability[0].get("supported") is not True:
            result[view] = {"status": status if status != "OK" else "UNSUPPORTED_OR_NOT_VISIBLE", "rows": None}
            continue
        query = _maintenance_progress_query(view, columns)
        rows, status = read_rows(cur, view, query)
        truncated = rows is not None and len(rows) > 20
        result[view] = {"status": "TRUNCATED" if truncated else status,
                        "rows": rows[:20] if rows is not None else None, "truncated": truncated}
    return {"status": "OK" if all(v["status"] == "OK" for v in result.values()) else "PARTIAL",
            "sources": result,
            "interpretation": "Per-phase counters are not comparable across phases or a linear ETA. "
                              "PID must be joined with backend_start and observation time; missing "
                              "permission/source is not no job. No cancel or maintenance commands executed."}
