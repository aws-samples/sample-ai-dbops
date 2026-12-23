"""
Offline regression tests for MySQL on-demand query accuracy (local-remediation-20261109).

- get_top_queries: optional LAST_SEEN lookback filter applied before ranking, identical
  on the extended and fallback paths, strict argument rejection, cumulative-value notice.
- get_locking_details: bound MySQL engine required, LIMIT cap+1 truncation, observation
  time, target change during collection discards rows.
- get_unused_indexes: UNIQUE / FK-related protection fields and observation-window notice.

No database, AWS, network or model is used. Dependencies are stubbed the same way as
test_completeness_MySQL.py.
"""

import importlib.abc
import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import patch

for _mod_name in ("boto3", "pymysql", "strands", "yaml"):
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = types.ModuleType(_mod_name)
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))
if not hasattr(sys.modules["pymysql"], "cursors"):
    _cursors = types.ModuleType("pymysql.cursors")
    _cursors.DictCursor = object
    sys.modules["pymysql"].cursors = _cursors
    sys.modules["pymysql"].connect = lambda *a, **kw: None
if not hasattr(sys.modules["yaml"], "safe_load"):
    sys.modules["yaml"].safe_load = lambda *a, **kw: {}

for _pkg_name, _attrs in (
    ("security", []),
    ("security.sql_validator", ["validate_identifier", "check_sql_injection",
                               "check_injection_patterns"]),
    ("security.action_guard", ["GuardError", "bind_target", "require_approval",
                              "resolve_credential", "verify_connected_host"]),
):
    if _pkg_name not in sys.modules:
        _m = types.ModuleType(_pkg_name)
        for _a in _attrs:
            setattr(_m, _a, (lambda *a, **kw: None) if _a[0].islower()
                    else type(_a, (Exception,), {}))
        sys.modules[_pkg_name] = _m
sys.modules["security.sql_validator"].check_injection_patterns = (
    lambda *a, **kw: {"safe": True})

_AGENT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
_TOOLS_DIR = os.path.join(_AGENT_DIR, "tools")
sys.path.insert(0, _TOOLS_DIR)

import mysql_diagnostic_tools as mdt  # noqa: E402

MYSQL_TARGET = {"db_identifier": "orders-db", "engine": "aurora-mysql"}
WINDOW_SQL = "LAST_SEEN >= NOW(6) - INTERVAL %s MINUTE"


class _FakeCursor:
    def __init__(self, script):
        self.script = script
        self.executed = []
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        for matcher, outcome in self.script:
            if matcher in sql:
                if isinstance(outcome, Exception):
                    raise outcome
                self._rows = outcome
                return
        self._rows = []

    def fetchall(self):
        return [dict(r) for r in self._rows]

    def fetchone(self):
        return dict(self._rows[0]) if self._rows else None


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.closed = False

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True


def _patched(script):
    cursor = _FakeCursor(script)
    conn = _FakeConnection(cursor)
    return cursor, conn, patch.object(mdt, "_get_mysql_connection", return_value=conn)


def _never_connects(*a, **kw):
    raise AssertionError("must not connect")


class TopQueriesLookbackTest(unittest.TestCase):
    ROWS = [{"schema_name": "shop", "digest_text": "UPDATE t SET a=?", "exec_count": 3}]

    def test_default_call_is_unchanged_cumulative_ranking(self):
        cursor, _, patcher = _patched([("events_statements_summary_by_digest", self.ROWS)])
        with patcher:
            result = mdt.get_top_queries()
        sql, params = cursor.executed[0]
        self.assertNotIn("LAST_SEEN >=", sql)
        self.assertEqual(params, (10,))
        self.assertEqual(len(cursor.executed), 1)
        self.assertIsNone(result["window"]["lookback_minutes"])
        self.assertFalse(result["window"]["applied_before_ranking"])
        self.assertTrue(result["window"]["values_are_cumulative"])
        self.assertIn("합계가 아니다", result["window"]["note"])
        self.assertIn("기간 분위수", result["window"]["note"])
        self.assertIn("exec_count 와 SUM_*", result["window"]["note"])

    def test_lookback_filter_is_in_where_before_ranking(self):
        cursor, _, patcher = _patched([("events_statements_summary_by_digest", self.ROWS)])
        with patcher:
            result = mdt.get_top_queries(sort_by="exec_count", limit=5, lookback_minutes=30)
        sql, params = cursor.executed[0]
        self.assertIn(WINDOW_SQL, sql)
        self.assertLess(sql.index(WINDOW_SQL), sql.index("ORDER BY"))
        self.assertLess(sql.index("WHERE"), sql.index(WINDOW_SQL))
        self.assertIn("COUNT_STAR DESC", sql)
        self.assertEqual(params, (30, 5))
        self.assertEqual(result["window"]["lookback_minutes"], 30)
        self.assertTrue(result["window"]["applied_before_ranking"])
        self.assertTrue(result["window"]["values_are_cumulative"])

    def test_fallback_path_uses_the_same_filter_and_params(self):
        cursor, _, patcher = _patched([
            ("QUANTILE_999", RuntimeError("Unknown column 'QUANTILE_999'")),
            ("events_statements_summary_by_digest", self.ROWS),
        ])
        with patcher:
            result = mdt.get_top_queries(lookback_minutes=60)
        self.assertEqual(len(cursor.executed), 2)
        (ext_sql, ext_params), (base_sql, base_params) = cursor.executed
        self.assertNotIn("QUANTILE_999", base_sql)
        for sql in (ext_sql, base_sql):
            self.assertIn(WINDOW_SQL, sql)
            self.assertLess(sql.index(WINDOW_SQL), sql.index("ORDER BY"))
        self.assertEqual(ext_params, (60, 10))
        self.assertEqual(base_params, ext_params)
        self.assertEqual(result["tail_latency_status"], mdt.purge_evidence.STATUS_NOT_SUPPORTED)
        self.assertEqual(result["window"]["lookback_minutes"], 60)

    def test_numeric_string_is_accepted_as_integer(self):
        cursor, _, patcher = _patched([("events_statements_summary_by_digest", self.ROWS)])
        with patcher:
            mdt.get_top_queries(lookback_minutes="15")
        self.assertEqual(cursor.executed[0][1], (15, 10))

    def test_bounds_are_inclusive(self):
        for minutes in (1, mdt._TOP_QUERY_LOOKBACK_MAX_MINUTES):
            cursor, _, patcher = _patched([("events_statements_summary_by_digest", self.ROWS)])
            with patcher:
                mdt.get_top_queries(lookback_minutes=minutes)
            self.assertEqual(cursor.executed[0][1], (minutes, 10))

    def test_invalid_lookback_is_rejected_without_connecting(self):
        bad = (True, False, 0, -5, mdt._TOP_QUERY_LOOKBACK_MAX_MINUTES + 1, 1.5,
               "abc", "", float("nan"), [30])
        for value in bad:
            with self.subTest(value=value):
                with patch.object(mdt, "_get_mysql_connection", side_effect=_never_connects):
                    result = mdt.get_top_queries(lookback_minutes=value)
                self.assertEqual(result["status"], mdt.purge_evidence.STATUS_ERROR)
                self.assertEqual(result["error_type"], "InvalidArgument")
                self.assertEqual(result["error"], "INVALID_ARGUMENT")
                self.assertEqual(result["top_queries"], [])
                self.assertEqual(result["count"], 0)
                self.assertEqual(result["tail_latency_status"], "UNKNOWN")
                self.assertIn("lookback_minutes", " ".join(result["input_validation"]["errors"]))

    def test_empty_window_is_not_reported_as_no_load_without_caveat(self):
        cursor, _, patcher = _patched([
            ("events_statements_summary_by_digest", []),
            ("@@performance_schema", [{"ps": 1}]),
        ])
        with patcher:
            result = mdt.get_top_queries(lookback_minutes=5)
        self.assertEqual(result["count"], 0)
        self.assertIn("포화", result["window"]["note"])
        self.assertIn("리셋", result["window"]["note"])

    def test_disabled_performance_schema_keeps_window_metadata(self):
        cursor, _, patcher = _patched([
            ("events_statements_summary_by_digest", []),
            ("@@performance_schema", [{"ps": 0}]),
        ])
        with patcher:
            result = mdt.get_top_queries(lookback_minutes=5)
        self.assertEqual(result["performance_schema_status"], "DISABLED")
        self.assertEqual(result["window"]["lookback_minutes"], 5)

    def test_failure_paths_keep_status_and_window(self):
        cursor, conn, patcher = _patched([
            ("events_statements_summary_by_digest",
             RuntimeError("SELECT command denied to user 'ro'@'%'")),
        ])
        with patcher:
            result = mdt.get_top_queries(lookback_minutes=10)
        self.assertEqual(len(cursor.executed), 1)
        self.assertEqual(result["status"], mdt.purge_evidence.STATUS_PERMISSION_DENIED)
        self.assertEqual(result["window"]["lookback_minutes"], 10)
        self.assertTrue(conn.closed)


class LockingDetailsTest(unittest.TestCase):
    def _rows(self, n):
        return [{"waiting_trx_id": str(i), "blocking_trx_id": "b",
                 "observed_at": "2026-11-09 10:00:00.123456"} for i in range(n)]

    def _run(self, rows, before=MYSQL_TARGET, after=None):
        targets = [before, before if after is None else after]
        cursor, conn, patcher = _patched([("data_lock_waits", rows)])
        with patcher, patch.object(mdt, "_mdl_current_target", side_effect=targets):
            return mdt.get_locking_details(), cursor, conn

    def test_cap_plus_one_marks_truncation(self):
        result, cursor, conn = self._run(self._rows(21))
        sql, params = cursor.executed[0]
        self.assertEqual(params, (21,))
        self.assertIn("LIMIT %s", sql)
        self.assertIn("ORDER BY bt.trx_started IS NULL, bt.trx_started", sql)
        self.assertIn("rl.ENGINE = w.ENGINE", sql)
        self.assertIn("bl.ENGINE = w.ENGINE", sql)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["count"], 20)
        self.assertEqual(len(result["lock_waits"]), 20)
        self.assertIsNone(result["total_lock_waits"])
        self.assertTrue(conn.closed)

    def test_exactly_cap_rows_is_not_truncated(self):
        result, _, _ = self._run(self._rows(20))
        self.assertFalse(result["truncated"])
        self.assertEqual(result["total_lock_waits"], 20)

    def test_existing_columns_are_kept_and_observed_at_is_server_time(self):
        result, cursor, _ = self._run(self._rows(1))
        sql = cursor.executed[0][0]
        for col in ("waiting_trx_id", "blocking_trx_id", "blocking_query", "waiting_query",
                    "blocking_thread_id", "waiting_thread_id", "blocking_duration_sec",
                    "NOW(6) AS observed_at"):
            self.assertIn(col, sql)
        self.assertEqual(result["observed_at"], "2026-11-09 10:00:00.123456")
        self.assertEqual(result["observed_at_source"], "server NOW(6)")
        self.assertFalse(result["snapshot_atomic"])
        self.assertEqual(result["target"]["engine_family"], "mysql")
        self.assertEqual(result["target"]["db_identifier"], "orders-db")

    def test_empty_result_still_records_observation_time(self):
        result, _, _ = self._run([])
        self.assertEqual(result["count"], 0)
        self.assertFalse(result["truncated"])
        self.assertIsNone(result["observed_at"])
        self.assertTrue(result["observed_at_client_utc"].endswith("Z"))

    def test_unbound_or_non_mysql_target_is_refused_before_connecting(self):
        cases = {
            "TARGET_NOT_BOUND": None,
            "BOUND_ENGINE_MISSING": {"db_identifier": "orders-db", "engine": ""},
            "BOUND_ENGINE_NOT_MYSQL": {"db_identifier": "pg-db", "engine": "postgresql"},
            "TARGET_MISSING": {"db_identifier": "", "engine": "mysql"},
        }
        for reason, target in cases.items():
            with self.subTest(reason=reason):
                with patch.object(mdt, "_mdl_current_target", return_value=target), \
                        patch.object(mdt, "_get_mysql_connection", side_effect=_never_connects):
                    result = mdt.get_locking_details()
                self.assertEqual(result["status"], mdt.MDL_STATUS_TARGET_UNVERIFIED)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["error"], reason)
                self.assertIsNone(result["truncated"])
                self.assertEqual(result["lock_waits"], [])

    def test_target_change_during_collection_discards_rows(self):
        changed = {"db_identifier": "other-db", "engine": "mysql"}
        result, _, conn = self._run(self._rows(3), after=changed)
        self.assertEqual(result["status"], mdt.MDL_STATUS_TARGET_CHANGED)
        self.assertEqual(result["lock_waits"], [])
        self.assertTrue(result["error"])
        self.assertTrue(conn.closed)

    def test_engine_alias_change_to_same_family_is_not_a_target_change(self):
        result, _, _ = self._run(self._rows(1), after={"db_identifier": "orders-db",
                                                         "engine": "mysql"})
        self.assertNotIn("status", result)
        self.assertEqual(result["count"], 1)


class UnusedIndexConstraintTest(unittest.TestCase):
    ROWS = [
        {"schema_name": "shop", "table_name": "t", "index_name": "uk_a",
         "non_unique": 0, "fk_related_table": 0},
        {"schema_name": "shop", "table_name": "orders", "index_name": "ix_b",
         "non_unique": 1, "fk_related_table": 1},
        {"schema_name": "shop", "table_name": "t", "index_name": "ix_c",
         "non_unique": "1", "fk_related_table": "0"},
        {"schema_name": "shop", "table_name": "t", "index_name": "ix_d",
         "non_unique": None, "fk_related_table": 0},
    ]

    def test_constraints_and_window_are_reported(self):
        cursor, conn, patcher = _patched([
            ("information_schema.KEY_COLUMN_USAGE", self.ROWS),
            ("VARIABLE_NAME = 'Uptime'", [{"uptime": "86400"}]),
        ])
        with patcher:
            result = mdt.get_unused_indexes()
        by_name = {r["index_name"]: r for r in result["unused_indexes"]}
        self.assertIs(by_name["uk_a"]["drop_candidate"], False)
        self.assertIn("UNIQUE_CONSTRAINT", by_name["uk_a"]["protection_reasons"])
        self.assertIs(by_name["ix_b"]["drop_candidate"], False)
        self.assertIs(by_name["ix_b"]["fk_related_table"], True)
        self.assertIn("FK_RELATED_TABLE", by_name["ix_b"]["protection_reasons"])
        self.assertIsNone(by_name["ix_c"]["drop_candidate"])
        self.assertIsNone(by_name["ix_c"]["fk_related_table"])
        self.assertEqual(by_name["ix_c"]["protection_reasons"], ["FK_ABSENCE_UNVERIFIED"])
        self.assertIsNone(by_name["ix_d"]["drop_candidate"])
        self.assertIsNone(by_name["ix_d"]["is_unique"])
        self.assertIn("UNIQUENESS_UNKNOWN", by_name["ix_d"]["protection_reasons"])
        for row in result["unused_indexes"]:
            self.assertNotIn("non_unique", row)
            for col in ("schema_name", "table_name", "index_name"):
                self.assertIn(col, row)
        self.assertEqual(result["count"], 4)
        self.assertEqual(result["constraint_status"], "OK")
        self.assertEqual(result["observation_window"]["server_uptime_seconds"], 86400)
        self.assertIn("삭제 허가가 아니다", result["note"])
        self.assertIn("권한이 있는", result["note"])
        self.assertIn("FK 부재 미확정", result["observation_window"]["constraint_scope"])
        self.assertIn("TRUNCATE", result["note"])
        self.assertTrue(conn.closed)

    def test_only_zero_or_one_flags_are_trusted(self):
        for value, expected in ((0, False), (1, True), ("0", False), (" 1 ", True),
                                (True, True), (False, False), (2, None), (-1, None),
                                ("2", None), ("yes", None), (1.0, None), (None, None)):
            with self.subTest(value=value):
                self.assertIs(mdt._flag_or_none(value), expected)
        row = mdt._annotate_unused_index_constraints(
            {"index_name": "ix", "non_unique": 2, "fk_related_table": -1})
        self.assertIsNone(row["is_unique"])
        self.assertIsNone(row["fk_related_table"])
        self.assertIsNone(row["drop_candidate"])

    def test_hidden_fk_absence_never_yields_a_drop_candidate(self):
        # KEY_COLUMN_USAGE 는 권한 범위만 보여 주므로 EXISTS=0 은 FK 부재 증거가 아니다.
        for non_unique in (1, "1", 0, None, 2):
            for fk in (0, "0", False, None, 2):
                with self.subTest(non_unique=non_unique, fk=fk):
                    row = mdt._annotate_unused_index_constraints(
                        {"index_name": "ix", "non_unique": non_unique, "fk_related_table": fk})
                    self.assertIsNot(row["drop_candidate"], True)
                    self.assertIsNone(row["fk_related_table"])
                    if non_unique in (0,):
                        self.assertIs(row["drop_candidate"], False)
                    else:
                        self.assertIsNone(row["drop_candidate"])
        row = mdt._annotate_unused_index_constraints(
            {"index_name": "ix", "non_unique": 1, "fk_related_table": 1})
        self.assertIs(row["fk_related_table"], True)
        self.assertIs(row["drop_candidate"], False)

    def test_fk_sql_protects_both_directions(self):
        sql = mdt._UNUSED_INDEX_CONSTRAINT_SQL
        self.assertIn("k.TABLE_NAME = u.object_name", sql)
        self.assertIn("k.REFERENCED_TABLE_NAME = u.object_name", sql)
        self.assertIn("NON_UNIQUE", sql)

    def test_constraint_lookup_failure_falls_back_to_unknown_not_droppable(self):
        cursor, _, patcher = _patched([
            ("information_schema.KEY_COLUMN_USAGE", RuntimeError("boom")),
            ("sys.schema_unused_indexes",
             [{"schema_name": "shop", "table_name": "t", "index_name": "ix"}]),
            ("Uptime", RuntimeError("denied")),
        ])
        with patcher:
            result = mdt.get_unused_indexes()
        self.assertEqual(len(cursor.executed), 3)
        self.assertEqual(result["constraint_status"], "UNKNOWN")
        self.assertEqual(result["constraint_error_type"], "RuntimeError")
        row = result["unused_indexes"][0]
        self.assertIsNone(row["drop_candidate"])
        self.assertEqual(row["protection_reasons"], ["CONSTRAINT_LOOKUP_FAILED"])
        self.assertIsNone(result["observation_window"]["server_uptime_seconds"])

    def test_base_query_failure_still_raises_as_before(self):
        _, conn, patcher = _patched([("sys.schema_unused_indexes", RuntimeError("no sys"))])
        with patcher, self.assertRaises(RuntimeError):
            mdt.get_unused_indexes()
        self.assertTrue(conn.closed)


class _CompiledCodeLoader(importlib.abc.InspectLoader):
    """이미 컴파일한 코드 객체를 모듈로 실행하는 최소 로더(원본 파일 경로/줄 번호 유지)."""

    def __init__(self, code):
        self._code = code

    def get_code(self, fullname):
        return self._code

    def get_source(self, fullname):
        return None


def _load_adapter_result():
    """db_diagnostic_tools._result 원문을 AST 로 떼어 실행한다(모듈 import 는 드라이버 의존)."""
    import ast
    path = os.path.join(_TOOLS_DIR, "db_diagnostic_tools.py")
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    node = next((n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name == "_result"), None)
    if node is None:
        return None
    code = compile(ast.Module(body=[node], type_ignores=[]), path, "exec")
    loader = _CompiledCodeLoader(code)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("_db_diagnostic_result", loader))
    loader.exec_module(module)
    return module._result


class AdapterFailClosedContractTest(unittest.TestCase):
    def setUp(self):
        self.result = _load_adapter_result()
        if self.result is None:
            self.skipTest("db_diagnostic_tools._result not found")

    def _top(self, script, **kw):
        _, _, patcher = _patched(script)
        with patcher:
            return mdt.get_top_queries(**kw)

    def test_source_failures_are_errors_not_zero_rows(self):
        cases = {
            "permission": [("events_statements_summary_by_digest",
                            RuntimeError("SELECT command denied to user 'ro'@'%'"))],
            "transient": [("events_statements_summary_by_digest",
                           RuntimeError("Lost connection to MySQL server"))],
            "missing_table": [("events_statements_summary_by_digest",
                               RuntimeError("Table 'x' doesn't exist"))],
            "double_failure": [("QUANTILE_999", RuntimeError("Unknown column 'QUANTILE_999'")),
                               ("events_statements_summary_by_digest",
                                RuntimeError("Lost connection to MySQL server"))],
            "ps_disabled": [("events_statements_summary_by_digest", []),
                            ("@@performance_schema", [{"ps": 0}])],
            "ps_unknown": [("events_statements_summary_by_digest", []),
                           ("@@performance_schema", RuntimeError("denied"))],
        }
        for name, script in cases.items():
            with self.subTest(case=name):
                raw = self._top(script)
                self.assertTrue(raw["error"])
                self.assertEqual(raw["top_queries"], [])
                adapted = self.result(raw, "top_queries", "get_top_queries")
                self.assertEqual(adapted["status"], "ERROR")
                self.assertIsNone(adapted["count"])

    def test_failure_error_carries_the_existing_status_code(self):
        raw = self._top([("events_statements_summary_by_digest",
                          RuntimeError("SELECT command denied to user 'ro'@'%'"))])
        self.assertEqual(raw["error"], raw["status"])
        self.assertEqual(raw["status"], mdt.purge_evidence.STATUS_PERMISSION_DENIED)

    def test_rejected_lookback_is_error_through_adapter(self):
        with patch.object(mdt, "_get_mysql_connection", side_effect=_never_connects):
            raw = mdt.get_top_queries(lookback_minutes=True)
        self.assertEqual(self.result(raw, "top_queries", "get_top_queries")["status"], "ERROR")

    def test_real_success_and_genuine_empty_stay_ok(self):
        rows = [{"schema_name": "shop", "digest_text": "UPDATE t SET a=?"}]
        raw = self._top([("events_statements_summary_by_digest", rows)])
        self.assertNotIn("error", raw)
        adapted = self.result(raw, "top_queries", "get_top_queries")
        self.assertEqual((adapted["status"], adapted["count"]), ("OK", 1))
        raw = self._top([("events_statements_summary_by_digest", []),
                         ("@@performance_schema", [{"ps": 1}])])
        self.assertNotIn("error", raw)
        self.assertEqual(self.result(raw, "top_queries", "get_top_queries")["status"], "OK")

    def test_locking_refusal_is_error_and_empty_snapshot_is_ok(self):
        with patch.object(mdt, "_mdl_current_target", return_value=None), \
                patch.object(mdt, "_get_mysql_connection", side_effect=_never_connects):
            raw = mdt.get_locking_details()
        self.assertEqual(self.result(raw, "lock_waits", "get_locking_details")["status"], "ERROR")
        _, _, patcher = _patched([("data_lock_waits", [])])
        with patcher, patch.object(mdt, "_mdl_current_target", return_value=MYSQL_TARGET):
            raw = mdt.get_locking_details()
        adapted = self.result(raw, "lock_waits", "get_locking_details")
        self.assertEqual((adapted["status"], adapted["count"]), ("OK", 0))


class ManifestLookbackContractTest(unittest.TestCase):
    def setUp(self):
        if _AGENT_DIR not in sys.path:
            sys.path.insert(0, _AGENT_DIR)
        try:
            from diagnostics import load_registry
        except Exception as exc:  # registry import unavailable offline
            self.skipTest(f"diagnostics registry import failed: {type(exc).__name__}")
        self.reg = load_registry()

    def test_lookback_is_optional_bounded_int(self):
        from diagnostics.registry import ArgumentError
        name = "mysql.get_top_queries"
        self.assertEqual(self.reg.validate_arguments(name, {}), {})
        self.assertEqual(self.reg.validate_arguments(name, {"lookback_minutes": 60}),
                         {"lookback_minutes": 60})
        for bad in (True, 0, 10081, "60", None):
            with self.subTest(bad=bad), self.assertRaises(ArgumentError):
                self.reg.validate_arguments(name, {"lookback_minutes": bad})
        spec = self.reg.spec(name)
        self.assertTrue(spec.read_only)


if __name__ == "__main__":
    unittest.main(verbosity=2)
