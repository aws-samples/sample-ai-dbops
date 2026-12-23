"""Offline PostgreSQL registration policy cases shared by main and installer."""
import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(params=("", "installer/"))
def validator(request):
    path = ROOT / request.param / "scripts/lib/pg_registered_sql.py"
    spec = importlib.util.spec_from_file_location("pg_m3_" + request.param.replace("/", ""), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("query", [
    "SELECT extract(epoch FROM clock_timestamp()) AS exec_ts",
    "SELECT 1 AS value WHERE 1 = 1 AND (2 = 2)",
    "SELECT 1 AS value WHERE 1 = 2 OR (2 = 2)",
    "SELECT 1 AS value WHERE NOT (1 = 2)",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1 FROM pg_stat_activity WHERE state = 'active' AND (pid > 0))",
    "SELECT s.value AS value FROM (SELECT 1 AS value WHERE NOT (1 = 2)) s",
    "SELECT current_database() AS value",
    "SELECT age(now()) AS value",
    "SELECT pg_relation_size('pg_class') AS value",
    "SELECT pg_total_relation_size('pg_class') AS value",
    "SELECT pg_wal_lsn_diff('0/1', '0/0') AS value",
    "SELECT pg_blocking_pids(pg_backend_pid()) AS value",
    "SELECT pg_get_expr('1', 0) AS value",
    "SELECT to_jsonb(1) AS value",
])
def test_approved_read_only_forms(validator, query):
    assert validator.validate(query) == query


@pytest.mark.parametrize("query", [
    "SELECT 1 AS value WHERE EXISTS (DELETE FROM public.victim RETURNING 1)",
    "SELECT 1 AS value WHERE 1 = 1 AND (nextval('public.sequence') > 0)",
    "SELECT 1 AS value WHERE NOT (pg_notify('channel', 'message') IS NULL)",
    "SELECT 1 AS value WHERE EXISTS (SELECT pg_notify('channel', 'message'))",
    "SELECT s.value AS value FROM (SELECT pg_sleep(1) AS value) s",
    "SELECT s.value AS value FROM (SELECT passwd AS value FROM \"pg_shadow\") s",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1; SELECT 2)",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1 /* unsafe */)",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1 -- unsafe\n)",
    "SELECT 1 AS value WHERE EXISTS (SELECT $$x$$)",
    "SELECT 1 AS value WHERE 1 = 1 AND (dblink('x', 'y') IS NULL)",
    "SELECT 1 AS value WHERE 1 = 1 OR (set_config('search_path', 'public', true) IS NULL)",
    "SELECT 1 AS value WHERE EXISTS (SELECT pg_read_file('x'))",
    "SELECT 1 AS value WHERE EXISTS (1 = 1)",
    "SELECT 1 AS value FROM (1) x",
    "SELECT 1 AS value WHERE 1 = 1 AND (dangerous_function(1) = 1)",
    "SELECT 1 AS value), d AS MATERIALIZED (DELETE FROM public.victim RETURNING 1 AS value",
    "WITH d AS (DELETE FROM public.victim RETURNING 1) SELECT 1 AS value",
    "SELECT query_to_xml('SELECT 1', true, false, '') AS value",
    "SELECT pg_catalog.pg_relation_size('pg_class') AS value",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1 FROM pg_authid)",
    "SELECT 1 AS value FROM (SELECT 1 FROM pg_catalog.pg_shadow) s",
    "SELECT 1 AS value WHERE EXISTS (SELECT pg_advisory_lock(1))",
    "SELECT 1 AS value WHERE EXISTS (SELECT pg_reload_conf())",
    "SELECT 1 AS value WHERE EXISTS (SELECT lo_unlink(1))",
    "SELECT 1 AS value WHERE EXISTS (SELECT pg_ls_dir('x'))",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1 FOR UPDATE)",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1 INTO temp_schema.tmp)",
    "SELECT 1 AS value WHERE EXISTS (SELECT pg_sleep(1))",
    "SELECT 1 AS value WHERE EXISTS (SELECT pg_current_xact_id())",
    "SELECT 1 AS value WHERE EXISTS (SELECT 'x'; DELETE FROM public.victim)",
    "SELECT 1 AS value WHERE EXISTS (SELECT E'x')",
    "SELECT 1 AS value WHERE EXISTS (SELECT 1 FROM (DELETE FROM public.victim RETURNING 1) d)",
])
def test_nested_and_existing_unsafe_forms_remain_rejected(validator, query):
    with pytest.raises(ValueError, match="PG 등록 SQL"):
        validator.validate(query)


def test_subquery_rejects_incomplete_body(validator):
    for query in ("SELECT 1 AS value WHERE EXISTS (SELECT)", "SELECT x.value AS value FROM (SELECT) x"):
        with pytest.raises(ValueError, match="PG 등록 SQL"):
            validator.validate(query)


@pytest.mark.parametrize("depth,accepted", [(16, True), (17, False)])
def test_parentheses_depth_bound(validator, depth, accepted):
    query = "SELECT 1 AS value WHERE 1 = 1 AND " + "(" * depth + "1 = 1" + ")" * depth
    if accepted:
        assert validator.validate(query) == query
    else:
        with pytest.raises(ValueError, match="중첩"):
            validator.validate(query)


def test_comment_rejection_suggests_removal(validator):
    with pytest.raises(ValueError, match="주석.*지우고"):
        validator.validate("SELECT 1 AS value -- remove comment")


@pytest.mark.parametrize("setting", [
    "archive_mode", "autovacuum_max_workers", "autovacuum_vacuum_scale_factor",
    "autovacuum_vacuum_threshold", "recovery_prefetch", "server_version_num",
    "track_functions",
])
def test_approved_shipped_setting_literals(validator, setting):
    for suffix in ("", ", true", ", false"):
        sql = "SELECT current_setting('%s'%s) AS value" % (setting, suffix)
        assert validator.validate(sql) == sql


@pytest.mark.parametrize("query", [
    "SELECT 'a\\b' AS value",
    "SELECT 1 AS value WHERE EXISTS (SELECT 'a\\b')",
    "SELECT E'a' AS value",
    "SELECT e'a' AS value",
    "WITH RECURSIVE t AS (SELECT 1 AS n UNION ALL SELECT n+1 FROM t) SELECT count(*) AS value FROM t",
    "SELECT current_setting('primary_conninfo') AS value",
    "SELECT current_setting('ssl_key_file') AS value",
    "SELECT current_setting('server_version_num' || 'x') AS value",
    "SELECT current_setting(name) AS value FROM pg_class",
    "SELECT current_setting('server_version_num', nextval('s')) AS value",
    "SELECT current_setting('server_version_num', true, false) AS value",
    "SELECT current_setting('server_version_num'::text) AS value",
    "SELECT current_setting('server_version_num' /*hidden*/) AS value",
    "SELECT setting AS value FROM pg_settings",
    "SELECT setting AS value FROM pg_file_settings",
    "SELECT 1 AS value FROM pg_hba_file_rules",
    "SELECT 1 AS value FROM pg_ident_file_mappings",
    "SELECT 1 AS value FROM pg_stat_wal_receiver",
    "SELECT 1 AS value FROM pg_subscription",
    "SELECT 1 AS value FROM pg_user_mappings",
    "SELECT 1 AS value FROM pg_foreign_server",
    "SELECT 1 AS value FROM pg_catalog.pg_settings",
    "SELECT umoptions::text AS value FROM pg_user_mapping",
    "SELECT option_value AS value FROM information_schema.user_mapping_options",
    "SELECT option_value AS value FROM information_schema.foreign_server_options",
    "SELECT setconfig::text AS value FROM pg_db_role_setting",
    "SELECT option_value AS value FROM information_schema.foreign_data_wrapper_options",
    "SELECT U&'d!0061t!+000061' UESCAPE '!' AS value",
    "SELECT abs\u00a0(1) AS value",
    "SELECT\u30001 AS value",
    "SELECT\x1c1 AS value",
])
def test_shipped_read_only_boundary_refuses_new_unsafe_sql(validator, query):
    with pytest.raises(ValueError, match="PG 등록 SQL"):
        validator.validate(query)
