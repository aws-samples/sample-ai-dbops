"""S-05: MySQL 슬로우 로그 started_at/ended_at 과 min_query_time_sec (오프라인).

CloudWatch·DB·네트워크를 쓰지 않는다. _run_logs_insight_query 를 대체한다.
"""
import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import patch

_STUBS = {"boto3": types.ModuleType("boto3"), "strands": types.ModuleType("strands")}
_STUBS["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))

_PATH = os.path.join(os.path.dirname(__file__), "..", "tools", "log_analysis_tools.py")
_spec = importlib.util.spec_from_file_location("l3_log_analysis_tools_under_test", _PATH)
LOG = importlib.util.module_from_spec(_spec)
with patch.dict(sys.modules, _STUBS):   # import 중에만 stub, 종료 후 복원
    _spec.loader.exec_module(LOG)


def _row(query_time, ended="2026-11-28T14:56:48.000000Z", **extra):
    message = (f"# Time: {ended}\n# User@Host: u[u] @ h []\n"
               f"# Query_time: {query_time} Lock_time: 0.0 Rows_sent: 1 Rows_examined: 5\nSELECT 1;")
    row = {"timestamp": "2026-11-28 14:56:48.000", "message": message, "query_time": str(query_time),
           "lock_time": "0.0", "rows_sent": "1", "rows_examined": "5"}
    row.update(extra)
    return row


def _call(rows, **kw):
    fake = {"log_group": "g", "period_minutes": 60, "results": rows, "count": len(rows), "stats": {}}
    with patch.object(LOG, "_run_logs_insight_query", return_value=fake):
        return LOG.get_mysql_slow_query_log("c1", **kw)


class SlowLogTiming(unittest.TestCase):
    def test_started_at_is_end_minus_query_time(self):
        row = _call([_row("600.5")])["results"][0]
        self.assertEqual(row["started_at"], "2026-11-28T14:46:47.500Z")
        self.assertEqual(row["ended_at"], "2026-11-28T14:56:48.000Z")

    def test_existing_keys_and_values_preserved(self):
        src = _row("2.0")
        before = dict(src)
        res = _call([src])
        row = res["results"][0]
        for key, value in before.items():
            self.assertEqual(row[key], value)
        for key in ("log_group", "period_minutes", "results", "count", "stats", "log_type"):
            self.assertIn(key, res)
        self.assertEqual(res["log_type"], "mysql_slowquery")

    def test_min_query_time_filters_and_reports(self):
        res = _call([_row("0.5"), _row("3.0")], min_query_time_sec=1.0)
        self.assertEqual([r["query_time"] for r in res["results"]], ["3.0"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["min_query_time_sec"], 1.0)
        self.assertEqual(res["dropped_below_min_query_time"], 1)
        self.assertFalse(res["result_limited_before_min_filter"])

    def test_full_limit_is_disclosed(self):
        res = _call([_row("5.0") for _ in range(30)])
        self.assertTrue(res["result_limited_before_min_filter"])

    def test_bad_row_does_not_fail_tool(self):
        res = _call([_row("nan"), {"timestamp": "x", "message": "garbage"}])
        self.assertEqual(res["count"], 2)
        self.assertNotIn("started_at", res["results"][1])


if __name__ == "__main__":
    unittest.main()
