"""
Unit test for get_innodb_status_summary() deadlock-source fix.

Context (own-mysql-audit-20261015): the function previously queried
performance_schema.global_status for a variable named 'Innodb_deadlocks',
which does not exist in MySQL's official Server Status Variables list, so
locking.deadlocks was structurally always None. The fix queries
information_schema.innodb_metrics (subsystem='lock', name='lock_deadlocks')
instead. This test verifies:
  1. The buggy variable name is no longer requested from global_status.
  2. The new innodb_metrics query is executed and its value is surfaced.
  3. A missing/failed innodb_metrics lookup degrades to deadlocks=None
     instead of raising or silently returning 0.
"""

import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

# Stub heavy/unavailable third-party and internal deps so this test can run
# standalone without the project's full runtime (boto3/pymysql/strands SDK/
# internal security package). Only this test file does this -- it does not
# touch the real module's behavior, which is exercised via the public
# get_innodb_status_summary() function and a mocked DB connection below.
_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _AGENT_DIR not in sys.path:
    # 제품 모듈이 'security.*' 를 패키지 경로로 import 한다. ai-agent 디렉터리가 sys.path 에
    # 있어야 단독 수집(pytest 단일 파일)에서도 저장소의 실제 security 를 쓴다.
    sys.path.insert(0, _AGENT_DIR)

# 미설치 런타임 의존성(strands)만 제한적으로 스텁한다 — 데코레이터만 통과시킨다.
# boto3/pymysql/yaml/psycopg2 와 security 는 저장소/환경의 실모듈을 쓴다. 빈 ModuleType 으로
# 가리면 (1) 같은 세션의 다른 시험에서 실모듈 import 가 'unknown location' 으로 깨지고
# (2) 실제 import 실패가 가짜 통과로 덮인다.
if "strands" not in sys.modules:
    sys.modules["strands"] = types.ModuleType("strands")
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))

# security 는 저장소 안의 실제 패키지다. 패키지 자체가 없을 때(ModuleNotFoundError)만 드러내고,
# 내부 ImportError 는 catch 하지 않는다 — 가짜 no-op 스텁으로 돌려 PASS 시키지 않는다.
import security.sql_validator  # noqa: F401,E402
import security.action_guard  # noqa: F401,E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import mysql_diagnostic_tools as mdt  # noqa: E402


def _make_fake_conn(global_status_rows, innodb_metrics_row, raise_on_metrics=False):
    cursor = MagicMock()
    calls = {"n": 0}

    def execute(sql, *args, **kwargs):
        calls["n"] += 1
        cursor._last_sql = sql

    def fetchall():
        if "global_status" in cursor._last_sql:
            return global_status_rows
        return []

    def fetchone():
        if "innodb_metrics" in cursor._last_sql:
            if raise_on_metrics:
                raise Exception("simulated: innodb_metrics unavailable")
            return innodb_metrics_row
        return None

    cursor.execute.side_effect = execute
    cursor.fetchall.side_effect = fetchall
    cursor.fetchone.side_effect = fetchone

    cm = MagicMock()
    cm.__enter__.return_value = cursor
    cm.__exit__.return_value = False

    conn = MagicMock()
    conn.cursor.return_value = cm
    return conn, cursor


def test_does_not_request_invalid_innodb_deadlocks_variable():
    global_status_rows = [
        {"VARIABLE_NAME": "Innodb_buffer_pool_read_requests", "VARIABLE_VALUE": "100"},
        {"VARIABLE_NAME": "Innodb_buffer_pool_reads", "VARIABLE_VALUE": "10"},
    ]
    conn, cursor = _make_fake_conn(global_status_rows, {"count": 3})
    with patch.object(mdt, "_get_mysql_connection", return_value=conn):
        mdt.get_innodb_status_summary()
    executed_sql = " ".join(c.args[0] for c in cursor.execute.call_args_list)
    assert "Innodb_deadlocks" not in executed_sql, (
        "regression: query must not reference the non-official 'Innodb_deadlocks' "
        "global_status variable name"
    )
    assert "innodb_metrics" in executed_sql


def test_deadlocks_populated_from_innodb_metrics():
    conn, _ = _make_fake_conn([], {"count": 7})
    with patch.object(mdt, "_get_mysql_connection", return_value=conn):
        result = mdt.get_innodb_status_summary()
    assert result["locking"]["deadlocks"] == 7


def test_deadlocks_none_when_innodb_metrics_lookup_fails():
    conn, _ = _make_fake_conn([], None, raise_on_metrics=True)
    with patch.object(mdt, "_get_mysql_connection", return_value=conn):
        result = mdt.get_innodb_status_summary()
    assert result["locking"]["deadlocks"] is None


class TestInnodbStatusSummary(unittest.TestCase):
    def test_invalid_global_variable_not_requested(self):
        test_does_not_request_invalid_innodb_deadlocks_variable()

    def test_deadlocks_from_innodb_metrics(self):
        test_deadlocks_populated_from_innodb_metrics()

    def test_missing_metrics_not_false_zero(self):
        test_deadlocks_none_when_innodb_metrics_lookup_fails()


if __name__ == "__main__":
    unittest.main()
