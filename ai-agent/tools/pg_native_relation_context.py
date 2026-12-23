"""Selected-relation catalog facts; no physical scans or execution-rate inference."""

TARGET_QUERY = """
    SELECT c.oid AS relation_oid, c.relkind, n.nspname AS schemaname, c.relname,
           (SELECT oid FROM pg_database WHERE datname = current_database()) AS dbid,
           clock_timestamp() AS observed_at
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = %s::oid
      AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    LIMIT 1
"""
VACUUM_OPTIONS = (
    "autovacuum_enabled", "autovacuum_vacuum_threshold", "autovacuum_vacuum_scale_factor",
    "autovacuum_vacuum_insert_threshold", "autovacuum_vacuum_insert_scale_factor",
    "autovacuum_analyze_threshold", "autovacuum_analyze_scale_factor",
    "autovacuum_freeze_max_age", "autovacuum_freeze_min_age", "autovacuum_freeze_table_age",
    "autovacuum_multixact_freeze_max_age", "autovacuum_multixact_freeze_min_age",
    "autovacuum_multixact_freeze_table_age", "autovacuum_vacuum_cost_limit",
    "autovacuum_vacuum_cost_delay",
)
VACUUM_QUERY = """
    SELECT c.oid AS relation_oid, age(c.relfrozenxid) AS xid_age,
           mxid_age(c.relminmxid) AS multixact_age, s.n_live_tup, s.n_dead_tup,
           s.n_mod_since_analyze, s.last_vacuum, s.last_autovacuum,
           s.last_analyze, s.last_autoanalyze, clock_timestamp() AS observed_at
    FROM pg_class c LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid
    WHERE c.oid = %s::oid AND c.relkind IN ('r', 'm', 't') LIMIT 1
"""
OPTIONS_QUERY = """
    SELECT o.option_name, o.option_value
    FROM pg_class c CROSS JOIN LATERAL pg_options_to_table(c.reloptions) o
    WHERE c.oid = %s::oid AND o.option_name = ANY(%s::text[])
    ORDER BY o.option_name LIMIT 16
"""
INDEX_QUERY = """
    SELECT indexrelid, indrelid, indisprimary, indisunique, indisreplident,
           indisvalid, indisready, indkey::text AS key_attnums,
           (indexprs IS NOT NULL) AS has_expressions,
           (indpred IS NOT NULL) AS has_predicate, clock_timestamp() AS observed_at
    FROM pg_index WHERE indexrelid = %s::oid LIMIT 1
"""
CONSTRAINT_QUERY = """
    SELECT oid AS constraint_oid, conrelid, confrelid, conindid, contype, convalidated,
           condeferrable, condeferred, conkey, confkey
    FROM pg_constraint WHERE conindid = %s::oid ORDER BY oid LIMIT 51
"""
DEPENDENCY_QUERY = """
    SELECT classid, objid, objsubid, refclassid, refobjid, refobjsubid, deptype
    FROM pg_depend
    WHERE (classid = 'pg_class'::regclass AND objid = %s::oid)
       OR (refclassid = 'pg_class'::regclass AND refobjid = %s::oid)
    ORDER BY classid, objid, objsubid, refclassid, refobjid, refobjsubid LIMIT 51
"""
SEQUENCE_QUERY = """
    SELECT seqrelid AS relation_oid, seqtypid AS data_type_oid, seqstart AS start_value,
           seqincrement AS increment_by, seqmin AS min_value, seqmax AS max_value,
           seqcache AS cache_size, seqcycle AS cycle, clock_timestamp() AS observed_at
    FROM pg_sequence WHERE seqrelid = %s::oid LIMIT 1
"""


def collect(cur, target_oid, read_rows):
    rows, status = read_rows(cur, "relation_target", TARGET_QUERY, (target_oid,))
    result = {"collection_status": status, "target": rows[0] if rows else None,
              "sources": {}, "action_authorized": False}
    if status != "OK":
        result["collection_status"] = "PARTIAL"
        return result
    if not rows or len(rows) != 1 or rows[0].get("relation_oid") != target_oid:
        result["collection_status"] = "NOT_FOUND_OR_NOT_VISIBLE"
        return result
    kind = rows[0].get("relkind")
    if kind in ("r", "m", "t", "p"):
        sources = (("vacuum_statistics", VACUUM_QUERY, (target_oid,), 1),
                   ("declared_vacuum_options", OPTIONS_QUERY, (target_oid, list(VACUUM_OPTIONS)), 15))
        result["interpretation"] = ("Selected relation only, including targets outside Top-N. Overrides "
            "are declared reloptions, not effective worker settings; absent option inherits global "
            "configuration, not false/zero. Partition parents have no heap freeze progress; inspect "
            "leaf OIDs separately. Statistics are estimates and vacuum history is not freeze completion.")
    elif kind in ("i", "I"):
        sources = (("index_identity", INDEX_QUERY, (target_oid,), 1),
                   ("index_constraints", CONSTRAINT_QUERY, (target_oid,), 50),
                   ("index_dependencies", DEPENDENCY_QUERY, (target_oid, target_oid), 50))
        result["interpretation"] = ("Constraint/dependency identities inform review, never authorize DROP. "
            "No identical-index or FK-support equivalence is inferred; empty/truncated/hidden catalog "
            "facts cannot prove safety. Existing aggregate and manual FK topology paths remain separate. "
            "Concurrent DDL may change catalogs between these statements.")
    elif kind == "S":
        sources = (("sequence_configuration", SEQUENCE_QUERY, (target_oid,), 1),)
        result["interpretation"] = ("Declared sequence configuration only. cache_size is allocated "
            "reservation size, not nextval rate, active usage, contention or exhaustion ETA. "
            "No last_value, nextval, sequence advance, ownership or application intent inferred.")
    else:
        result["collection_status"] = "UNSUPPORTED_RELATION_KIND"
        return result
    for name, query, params, limit in sources:
        data, source_status = read_rows(cur, name, query, params)
        truncated = data is not None and len(data) > limit
        if source_status == "OK" and not data and name in ("vacuum_statistics", "index_identity", "sequence_configuration"):
            source_status = "UNOBSERVED"
        result["sources"][name] = {"status": "TRUNCATED" if truncated else source_status,
            "rows": data[:limit] if data is not None else None, "truncated": truncated, "limit": limit}
    if any(s["status"] != "OK" for s in result["sources"].values()):
        result["collection_status"] = "PARTIAL"
    return result
