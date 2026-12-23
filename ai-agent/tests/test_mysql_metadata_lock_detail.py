"""
get_metadata_lock_detail(): MDL 보유자 → 대기 DDL → 줄 선 요청 분류.

배경(MY13 v1/v2 회귀): 조사 에이전트에 MDL 전용 조회가 노출되지 않아, 행 잠금 도구(data_locks)의
"블로커 없음"으로 MDL 가설을 반증하거나 보유자를 특정하지 못했다. 이 테스트는
  1. DDL 연결이 root 보유자로 오분류되지 않는지
  2. 보유자 trx 시작 시각이 함께 나오는지
  3. SQL 리터럴이 마스킹되는지
  4. 조회 실패가 '보유자 없음'으로 치환되지 않는지
  5. 식별자 인자가 검증되는지
를 확인한다.
"""

import datetime
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

# 가짜 모듈과 tools/ 경로는 대상 모듈을 import 하는 동안에만 둔다. 끝나면 sys.modules·sys.path 를
# 원래대로 되돌려, 같은 pytest 실행의 다른 테스트가 가짜 boto3·security 나 tools/ 의 같은 이름 모듈
# (예: approval)을 받지 않게 한다.
_saved_path = list(sys.path)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
with patch.dict(sys.modules):
    for _mod_name in ("boto3", "pymysql", "strands"):
        if _mod_name not in sys.modules:
            sys.modules[_mod_name] = types.ModuleType(_mod_name)
    if not hasattr(sys.modules["strands"], "tool"):
        sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))

    for _pkg_name, _attrs in (
        ("security", []),
        ("security.sql_validator", ["validate_identifier", "check_injection_patterns"]),
        ("security.action_guard", ["GuardError", "bind_target", "require_approval",
                                    "resolve_credential", "verify_connected_host"]),
    ):
        if _pkg_name not in sys.modules:
            _m = types.ModuleType(_pkg_name)
            for _a in _attrs:
                setattr(_m, _a, (lambda *a, **kw: None) if _a[0].islower() else type(_a, (Exception,), {}))
            sys.modules[_pkg_name] = _m
        else:
            for _a in _attrs:
                if not hasattr(sys.modules[_pkg_name], _a):
                    setattr(sys.modules[_pkg_name], _a,
                            (lambda *a, **kw: None) if _a[0].islower() else type(_a, (Exception,), {}))

    import mysql_diagnostic_tools as mdt  # noqa: E402
sys.path[:] = _saved_path

_STARTED = datetime.datetime(2026, 11, 10, 6, 47, 30)

# MY13 형태: conn 101 이 SHARED_READ 를 쥔 채 idle in trx, conn 202 의 ALTER 가 EXCLUSIVE 대기,
# conn 303 의 SELECT 가 그 뒤에서 SHARED_READ 대기.
ROWS = [
    {"object_type": "TABLE", "object_schema": "workshop_13", "object_name": "orders2",
     "lock_type": "SHARED_READ", "lock_status": "GRANTED", "lock_duration": "TRANSACTION",
     "conn_id": 101, "conn_user": "dbadmin", "conn_host": "10.0.13.153", "conn_command": "Sleep",
     "conn_state": None, "conn_seconds": 95, "observed_sql": None,
     "trx_id": 421, "trx_state": "RUNNING", "trx_started": _STARTED, "trx_age_seconds": 95},
    {"object_type": "TABLE", "object_schema": "workshop_13", "object_name": "orders2",
     "lock_type": "SHARED_UPGRADABLE", "lock_status": "GRANTED", "lock_duration": "TRANSACTION",
     "conn_id": 202, "conn_user": "dbadmin", "conn_host": "10.0.13.153", "conn_command": "Query",
     "conn_state": "Waiting for table metadata lock", "conn_seconds": 60,
     "observed_sql": "ALTER TABLE orders2 COMMENT = 'v2'",
     "trx_id": None, "trx_state": None, "trx_started": None, "trx_age_seconds": None},
    {"object_type": "TABLE", "object_schema": "workshop_13", "object_name": "orders2",
     "lock_type": "EXCLUSIVE", "lock_status": "PENDING", "lock_duration": "TRANSACTION",
     "conn_id": 202, "conn_user": "dbadmin", "conn_host": "10.0.13.153", "conn_command": "Query",
     "conn_state": "Waiting for table metadata lock", "conn_seconds": 60,
     "observed_sql": "ALTER TABLE orders2 COMMENT = 'v2'",
     "trx_id": None, "trx_state": None, "trx_started": None, "trx_age_seconds": None},
    {"object_type": "TABLE", "object_schema": "workshop_13", "object_name": "orders2",
     "lock_type": "SHARED_READ", "lock_status": "PENDING", "lock_duration": "TRANSACTION",
     "conn_id": 303, "conn_user": "app", "conn_host": "10.0.13.20", "conn_command": "Query",
     "conn_state": "Waiting for table metadata lock", "conn_seconds": 40,
     "observed_sql": "SELECT * FROM orders2 WHERE id = 42",
     "trx_id": 433, "trx_state": "LOCK WAIT", "trx_started": _STARTED, "trx_age_seconds": 40},
]


def _conn(rows=None, raise_exc=None):
    cursor = MagicMock()
    cursor._sql, cursor._params = None, None

    def execute(sql, params=None):
        cursor._sql, cursor._params = sql, params
        if raise_exc:
            raise raise_exc

    cursor.execute.side_effect = execute
    cursor.fetchall.return_value = rows or []
    cm = MagicMock()
    cm.__enter__.return_value = cursor
    cm.__exit__.return_value = False
    conn = MagicMock()
    conn.cursor.return_value = cm
    return conn, cursor


def _fake_mask(sql, max_chars=200):
    return None if sql is None else "MASKED"


class MetadataLockDetailTest(unittest.TestCase):
    def _run(self, rows=None, raise_exc=None, **kwargs):
        conn, cursor = _conn(rows, raise_exc)
        with patch.object(mdt, "_get_mysql_connection", return_value=conn), \
             patch.object(mdt, "_mask_mdl_sql", side_effect=_fake_mask):
            return mdt.get_metadata_lock_detail(**kwargs), cursor, conn

    def test_roles_holder_ddl_waiter(self):
        out, _, conn = self._run(ROWS)
        self.assertEqual(out["status"], "OK")
        roles = out["roles"]
        self.assertEqual({r["conn_id"] for r in roles["root_holder_candidates"]}, {101})
        # DDL 은 SHARED_UPGRADABLE(GRANTED) 도 갖지만 root 로 분류되면 안 된다
        self.assertEqual({r["conn_id"] for r in roles["pending_ddl"]}, {202})
        self.assertEqual({r["conn_id"] for r in roles["queued_waiters"]}, {303})
        s = out["summary"]
        self.assertEqual(s["queue_shape"], "holder_ddl_queue")
        self.assertEqual(s["root_holder_candidate_conn_ids"], [101])
        self.assertEqual(s["oldest_holder"]["conn_id"], 101)
        self.assertEqual(s["oldest_holder"]["trx_started"], str(_STARTED))
        conn.close.assert_called_once()

    def test_sql_is_masked_and_values_jsonable(self):
        out, _, _ = self._run(ROWS)
        for items in out["roles"].values():
            for r in items:
                self.assertNotIn("42", str(r.get("observed_sql")))
                self.assertNotIn("'v2'", str(r.get("observed_sql")))
                self.assertFalse(isinstance(r.get("trx_started"), datetime.datetime))

    def test_no_pending_is_not_healthy_claim(self):
        out, _, _ = self._run([])
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["summary"]["queue_shape"], "no_pending_in_sample")
        self.assertIn("정상 확정이 아니라", out["summary"]["note"])

    def test_ddl_without_holder(self):
        out, _, _ = self._run([r for r in ROWS if r["conn_id"] != 101])
        self.assertEqual(out["summary"]["queue_shape"], "ddl_waiting_unknown_holder")

    def test_query_failure_is_reported_not_empty(self):
        out, _, _ = self._run(raise_exc=Exception("SELECT command denied to user"))
        self.assertEqual(out["status"], "PERMISSION_DENIED")
        self.assertNotIn("roles", out)
        self.assertIn("보유자가 없다는 뜻이 아니다", out["note"])

    def test_connection_failure(self):
        with patch.object(mdt, "_get_mysql_connection", side_effect=RuntimeError("boom")):
            out = mdt.get_metadata_lock_detail()
        self.assertEqual(out["status"], "ERROR")
        self.assertNotIn("boom", str(out))

    def test_scope_uses_bound_params(self):
        out, cursor, _ = self._run(ROWS, object_schema="workshop_13", object_name="orders2")
        self.assertEqual(cursor._params, ["workshop_13", "orders2"])
        self.assertIn("ml.OBJECT_SCHEMA = %s", cursor._sql)
        self.assertNotIn("workshop_13", cursor._sql)
        self.assertEqual(out["scope"], {"object_schema": "workshop_13", "object_name": "orders2"})

    def test_invalid_identifier_rejected_before_query(self):
        def bad(name):
            raise ValueError("invalid identifier")
        with patch.object(mdt, "validate_identifier", side_effect=bad), \
             patch.object(mdt, "_get_mysql_connection") as get_conn:
            out = mdt.get_metadata_lock_detail(object_name="x; DROP TABLE y")
        self.assertEqual(out["status"], "INVALID_ARGUMENT")
        get_conn.assert_not_called()

    def test_sql_is_bounded_read(self):
        sql = mdt._MDL_DETAIL_SQL.format(scope="", limit=mdt._MDL_ROW_LIMIT)
        self.assertIn("LIMIT 40", sql)
        self.assertIn("MAX_EXECUTION_TIME", sql)
        self.assertTrue(sql.strip().upper().startswith("SELECT"))
        for word in ("INSERT", "UPDATE ", "DELETE", "KILL", " SET "):
            self.assertNotIn(word, sql.upper())


if __name__ == "__main__":
    unittest.main()
