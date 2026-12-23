"""Offline routing and prompt contract for horizon/purge incident evidence."""
import importlib.util
from pathlib import Path
import sys
import types
import unittest

strands = sys.modules.setdefault("strands", types.ModuleType("strands"))
if not hasattr(strands, "tool"):
    strands.tool = lambda fn: fn

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("hll_vacuum_evidence_chain", ROOT / "tools/evidence_chain.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class TestVacuumRouting(unittest.TestCase):
    def test_vacuum_xid_and_dead_tuple_route_to_session_evidence(self):
        for metric in ("autovacuum_lag", "age(datfrozenxid)", "n_dead_tup", "backend_xmin"):
            with self.subTest(metric=metric):
                plan = module.build_evidence_chain({"metric": metric, "db_identifier": "fixture"})
                self.assertEqual(plan["strategy"], "vacuum_horizon_investigation")
                self.assertIn("get_pg_vacuum_horizon_sessions", plan["collection_plan"]["step_3_db_diagnostics"]["tools"])
                self.assertEqual(plan["status"], "PLAN_READY")

    def test_missing_metric_does_not_crash(self):
        plan = module.build_evidence_chain({"metric": None, "db_identifier": "fixture"})
        self.assertEqual(plan["strategy"], "general_investigation")

    def test_bloat_route_retains_existing_tools_and_adds_session_tool(self):
        plan = module.build_evidence_chain({"metric": "table_bloat", "db_identifier": "fixture"})
        tools = plan["collection_plan"]["step_3_db_diagnostics"]["tools"]
        self.assertEqual(tools, ["get_table_bloat", "get_autovacuum_status", "get_pg_vacuum_horizon_sessions"])

    def test_cpu_route_unchanged_and_no_live_collection(self):
        plan = module.build_evidence_chain({"metric": "CPUUtilization", "db_identifier": "fixture"})
        self.assertEqual(plan["strategy"], "cpu_investigation")
        self.assertNotIn("get_pg_vacuum_horizon_sessions", plan["collection_plan"]["step_3_db_diagnostics"]["tools"])
        self.assertEqual(plan["status"], "PLAN_READY")


if __name__ == "__main__":
    unittest.main()
