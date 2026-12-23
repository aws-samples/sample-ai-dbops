"""S-06: PG 미사용 인덱스 PK·UNIQUE·REPLICA IDENTITY 보호 (오프라인, DB 미사용)."""
import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

_AGENT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PATH = os.path.join(_AGENT, "tools", "db_diagnostic_tools.py")


def _stubs():
    mods = {}
    for name in ("boto3", "strands", "psycopg2", "psycopg2.extras", "psycopg2.sql", "psycopg2.extensions",
                 "yaml", "security", "security.sql_validator", "security.action_guard"):
        mods[name] = types.ModuleType(name)
    mods["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))
    mods["psycopg2"].extras = mods["psycopg2.extras"]
    mods["psycopg2"].sql = mods["psycopg2.sql"]
    mods["psycopg2"].extensions = mods["psycopg2.extensions"]
    mods["psycopg2.extras"].RealDictCursor = object
    mods["psycopg2.extensions"].connection = object
    mods["yaml"].safe_load = lambda *a, **k: {}
    for n in ("check_sql_injection", "validate_identifier", "validate_single_read_query"):
        setattr(mods["security.sql_validator"], n, lambda *a, **k: None)
    for n in ("bind_target", "open_login", "require_approval", "resolve_credential", "verify_connected_host"):
        setattr(mods["security.action_guard"], n, lambda *a, **k: None)
    mods["security.action_guard"].GuardError = type("GuardError", (Exception,), {})
    return mods


def _load():
    spec = importlib.util.spec_from_file_location("l3_db_diag_under_test", _PATH)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, _stubs()), patch.object(sys, "path", [_AGENT] + sys.path):
        spec.loader.exec_module(module)   # stub 와 sys.path 는 import 중에만 적용, 종료 후 복원
    return module


DB = _load()
MB = 1024 * 1024


def _idx(name, size, **flags):
    row = {"schemaname": "public", "tablename": "t", "index_name": name, "idx_scan": 0, "idx_tup_read": 0,
           "index_size": "x", "index_size_bytes": size, "is_primary": False, "is_unique": False,
           "is_replica_identity": False}
    row.update(flags)
    return row


def _run(rows):
    cur = MagicMock()
    cur.__enter__.return_value = cur
    cur.fetchall.return_value = rows
    cur.fetchone.return_value = {"reset_time": None}
    conn = MagicMock()
    conn.cursor.return_value = cur
    with patch.object(DB, "_get_db_connection", return_value=conn), \
            patch.object(DB.psycopg2.extras, "RealDictCursor", object, create=True):
        return getattr(DB, "_collect_unused_indexes", DB.get_unused_indexes)(30), cur


class UnusedIndexProtection(unittest.TestCase):
    def test_sql_reads_protection_columns(self):
        _, cur = _run([])
        sql = cur.execute.call_args_list[0][0][0].lower()
        for col in ("indisprimary", "indisunique", "indisreplident"):
            self.assertIn(col, sql)

    def test_protected_rows_excluded_from_wasted_total(self):
        res, _ = _run([_idx("t_pkey", 100 * MB, is_primary=True, is_unique=True),
                       _idx("t_rep", 50 * MB, is_replica_identity=True),
                       _idx("t_uq", 20 * MB, is_unique=True),
                       _idx("t_free", 3 * MB)])
        self.assertEqual(res["total_wasted_size"], "3.0 MB")
        self.assertEqual(res["protected_size"], "170.0 MB")
        self.assertEqual(res["protected_indexes_found"], 3)
        self.assertEqual(res["unused_indexes_found"], 4)

    def test_protection_marks_and_candidates(self):
        res, _ = _run([_idx("t_pkey", MB, is_primary=True), _idx("t_uq", MB, is_unique=True),
                       _idx("t_rep", MB, is_replica_identity=True), _idx("t_free", MB)])
        by = {r["index_name"]: r for r in res["indexes"]}
        self.assertEqual(by["t_pkey"]["protection_reasons"], ["primary_key"])
        self.assertEqual(by["t_uq"]["protection_reasons"], ["unique"])
        self.assertEqual(by["t_rep"]["protection_reasons"], ["replica_identity"])
        for name in ("t_pkey", "t_uq", "t_rep"):
            self.assertFalse(by[name]["drop_candidate"])
        self.assertTrue(by["t_free"]["drop_candidate"])

    def test_legacy_keys_kept(self):
        res, _ = _run([])
        for k in ("note", "stats_reset_time", "unused_indexes_found",
                  "total_wasted_size", "indexes"):
            self.assertIn(k, res)


if __name__ == "__main__":
    unittest.main()
