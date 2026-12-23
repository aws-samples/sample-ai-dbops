"""CloudWatch 도구의 바뀐 계약을 소비자가 올바로 읽는지 — 가짜 도구 응답만 사용.

cloudwatch_tools 는 수집 없음을 0 으로 쓰지 않고(NO_DATA), 상위 N 범위를 pct_scope 로
밝히고, SQL 본문을 내보내지 않고, 노드를 확정하지 못하면 ValueError 를 올린다. 이 파일은
그 선언을 evidence_chain(소비측)이 KeyError·TypeError 없이, 또 결측을 정상으로 바꾸지 않고
읽는지 고정한다. 파일 바이트는 양 edition 동일하고 각 edition 의 소비 경로만 검사한다.
"""
import importlib.util
import sys
import types
import unittest
from datetime import datetime, timezone
from unittest import mock
from pathlib import Path

AI = Path(__file__).resolve().parents[1]
CHAIN = AI / "tools/evidence_chain.py"
PROD = "def get_metric_statistics(" in (AI / "tools/cloudwatch_tools.py").read_text("utf8")
NOW = datetime.now(timezone.utc).isoformat()


def module(name, **attrs):
    created = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(created, key, value)
    return created


def load_chain(stubs, keep_alive):
    """evidence_chain 은 함수 안에서 tools 를 다시 import 하므로 대역을 호출 시점까지 남긴다."""
    package = module("tools")
    package.__path__ = [str(AI / "tools")]
    full = {"tools": package, "strands": module("strands", tool=lambda f: f)}
    for name, stub in stubs.items():
        full["tools." + name] = stub
        setattr(package, name, stub)
    patcher = mock.patch.dict(sys.modules, full)
    patcher.start()
    keep_alive(patcher.stop)
    spec = importlib.util.spec_from_file_location("evidence_chain_consumer_under_test", CHAIN)
    loaded = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {spec.name: loaded}):
        spec.loader.exec_module(loaded)
    return loaded


def unavailable(*names):
    return {name: mock.Mock(side_effect=AssertionError("unmocked " + name)) for name in names}


class WorkshopConsumerTests(unittest.TestCase):
    """WORKSHOP collect_and_correlate 는 PI/CW 도구를 직접 호출한다."""

    maxDiff = None

    def setUp(self):
        if PROD:
            self.skipTest("PRODUCTION evidence_chain 은 PI 묶음 도구를 호출하지 않는다")
        self.cw = module("cloudwatch_tools", **unavailable(
            "get_database_insight_metrics", "get_wait_events", "get_top_sql"))
        self.db = module("db_diagnostic_tools", **unavailable(
            "get_pg_stat_statements", "get_locks", "get_table_bloat"))
        self.chain = load_chain({"cloudwatch_tools": self.cw, "db_diagnostic_tools": self.db},
                                self.addCleanup)
        guard = module("security.action_guard", current_target=lambda: {})
        security = module("security")
        security.__path__ = [str(AI / "security")]
        security.action_guard = guard
        patcher = mock.patch.dict(sys.modules, {"security": security,
                                                "security.action_guard": guard})
        patcher.start()
        self.addCleanup(patcher.stop)

    def metrics(self, status="OK", datapoints=None, issues=()):
        return {"metric_group": "cpu", "description": "CPU", "db_identifier": "fixture",
                "period": {"start": NOW, "end": NOW, "minutes": 15},
                "datapoints": list(datapoints or []), "statistics": {},
                "issues": list(issues), "status": status}

    def waits(self):
        return {"db_identifier": "fixture", "period": {"start": NOW, "end": NOW, "minutes": 15},
                "observed_top_waits_aas": 1.0, "total_waits_aas": None,
                "categories": [
                    {"wait_event": "DataFileRead", "wait_type": "IO", "aas": None, "pct": None,
                     "pct_scope": "RETURNED_TOP_WAIT_EVENTS_ONLY"},
                    {"wait_event": "transactionid", "wait_type": "Lock", "aas": 1.0, "pct": 100.0,
                     "pct_scope": "RETURNED_TOP_WAIT_EVENTS_ONLY"}],
                "issues": ["MISSING_OR_INVALID_STATISTIC"], "status": "PARTIAL"}

    def top_sql(self):
        return {"db_identifier": "fixture", "sort_by": "execution_time",
                "period": {"start": NOW, "end": NOW}, "sql_count": 1,
                "sql_list": [{"sql_id": "q1", "sql_text": None,
                              "sql_text_scope": "WITHHELD_USE_SQL_ID_IN_PI", "db_user": "N/A",
                              "metric": "db.sql_tokenized.stats.total_time_per_sec.avg",
                              "metric_value": 1.0, "load_contribution": None, "partitions": {}}],
                "issues": [], "status": "OK"}

    def collect(self, cpu_status="OK"):
        self.cw.get_database_insight_metrics = lambda *a, **k: self.metrics(cpu_status)
        self.cw.get_wait_events = lambda *a, **k: self.waits()
        self.cw.get_top_sql = lambda *a, **k: self.top_sql()
        self.db.get_pg_stat_statements = lambda *a, **k: {"statements": [
            {"queryid": "1", "query_text": "select 1 from t where id = 5"}]}
        self.db.get_locks = lambda *a, **k: {"blocking_chains": [{"a": 1}]}
        self.db.get_table_bloat = lambda *a, **k: {"tables": [{"name": "t"}]}
        return self.chain.collect_and_correlate("fixture", 15)

    def test_unavailable_wait_ratio_is_not_summed_as_zero(self):
        result = self.collect()
        breakdown = result["evidence_summary"]["pi_signals"]["wait_breakdown"]
        self.assertEqual(breakdown, {"Lock": 100.0})
        self.assertNotIn("IO:DataFileRead", breakdown)
        self.assertEqual(result["provenance"]["insights_wait_events"]["issues"],
                         ["MISSING_OR_INVALID_STATISTIC"])

    def test_tool_declared_no_data_is_not_counted_as_a_source(self):
        result = self.collect(cpu_status="NO_DATA")
        self.assertEqual(result["provenance"]["cloudwatch_cpu"]["status"], "NO_DATA")
        self.assertNotIn("cloudwatch_cpu", result["sources_ok"])
        self.assertIn("cloudwatch_cpu", result["sources_unavailable"])
        ok = self.collect()
        self.assertIn("cloudwatch_cpu", ok["sources_ok"])

    def test_withheld_sql_text_is_declared_undetermined_not_mismatch(self):
        result = self.collect()
        kinds = {finding["type"]: finding["correlation"] for finding in result["findings"]}
        self.assertEqual(kinds.get("SQL_TEXT_UNAVAILABLE"), "UNDETERMINED")
        self.assertNotIn("SQL_CONFIRMED", kinds)
        self.assertNotIn("SQL_TEXT_UNAVAILABLE", result["root_cause_candidates"])

    def test_partial_tool_status_is_not_counted_as_fully_ok(self):
        result = self.collect()
        self.assertEqual(result["provenance"]["insights_wait_events"]["status"], "PARTIAL")
        self.assertNotIn("insights_wait_events", result["sources_ok"])
        self.assertIn("insights_wait_events", result["sources_partial"])
        self.assertNotIn("insights_wait_events", result["sources_unavailable"])
        # 부분 결측이라도 그 소스는 실제로 조회됐다 — 소스 종류에서는 빠지지 않는다.
        self.assertIn("cw_pi", result["evidence_source_classes"])
        self.assertNotEqual(result["confidence"], "HIGH")
        self.assertEqual(result["evidence_summary"]["pi_signals"]["wait_breakdown"],
                         {"Lock": 100.0})

    def test_non_numeric_wait_ratio_from_a_caller_is_not_compared(self):
        correlate = self.chain.correlate_findings
        result = correlate({}, {"wait_breakdown": {"Lock": None, "IO:DataFileRead": "70"},
                                "top_sql": []},
                           {"locks_waiting": 3, "bloat_tables": [{"name": "t"}]})
        kinds = {finding["type"] for finding in result["findings"]}
        self.assertNotIn("LOCK_CONTENTION", kinds)
        self.assertNotIn("BLOAT_IO", kinds)


class ProductionConsumerTests(unittest.TestCase):
    """PRODUCTION collect_evidence_chain 은 get_metric_statistics 를 직접 호출한다."""

    def setUp(self):
        if not PROD:
            self.skipTest("WORKSHOP evidence_chain 에는 CloudWatch 단일 메트릭 소비 경로가 없다")
        self.cw = module("cloudwatch_tools", **unavailable("get_db_instance_metrics",
                                                           "get_metric_statistics"))
        prom = module("prometheus_tools",
                      get_engine_metrics=lambda *a, **k: {},
                      query_amp=lambda *a, **k: {"result": [], "error": None},
                      query_amp_canonical=lambda *a, **k: {"status": "NO_DATA", "value": None,
                                                           "series_count": 0},
                      render_query_template=lambda template, instance: template)
        db = module("db_diagnostic_tools", BaseDiagnostics=object,
                    get_diagnostic_tools=lambda *a, **k: None)
        self.chain = load_chain({"cloudwatch_tools": self.cw, "prometheus_tools": prom,
                                 "db_diagnostic_tools": db}, self.addCleanup)

    def run_chain(self, fetch):
        with mock.patch.object(self.chain, "get_metric_statistics", fetch), \
                mock.patch.object(self.chain, "get_diagnostic_tools", lambda *a, **k: None):
            chain = self.chain.collect_evidence_chain(
                instance="fixture", engine="redis", symptom="memory_pressure",
                connection_params={}, amp_endpoint="https://example.invalid")
        return [e for e in chain.evidences if e.source == self.chain.EvidenceSource.CLOUDWATCH]

    def test_unresolved_cache_node_is_an_error_not_a_value(self):
        def fetch(**kwargs):
            raise ValueError("EXPLICIT_CACHE_NODE_REQUIRED_USE_NODE_METRICS")

        evidences = self.run_chain(fetch)
        self.assertEqual([e.status for e in evidences], ["ERROR", "ERROR"])
        for evidence in evidences:
            self.assertIsNone(evidence.value)
            self.assertFalse(evidence.breached)
            self.assertIn("EXPLICIT_CACHE_NODE_REQUIRED", evidence.details["error"])

    def test_normalized_datapoint_shape_is_read_without_keyerror(self):
        stamp = datetime.now(timezone.utc).isoformat()

        def fetch(**kwargs):
            return {"status": "OK", "issues": [], "time_range": {"start": stamp, "end": stamp},
                    "datapoints": [{"timestamp": stamp, "Average": 1.0, "Maximum": 99.0}],
                    "summary": {"count": 1, "latest": {"timestamp": stamp, "Maximum": 99.0}}}

        evidences = self.run_chain(fetch)
        self.assertEqual([e.value for e in evidences], [99.0, 99.0])
        self.assertEqual([e.timestamp for e in evidences], [stamp, stamp])
        self.assertNotIn("ERROR", [e.status for e in evidences])

    def test_multi_node_values_are_kept_and_the_choice_is_declared(self):
        stamp = datetime.now(timezone.utc).isoformat()

        def fetch(**kwargs):
            return {"status": "PARTIAL", "issues": ["MULTI_NODE_PER_NODE_SERIES_ONLY"],
                    "time_range": {"start": stamp, "end": stamp},
                    "datapoints": [], "datapoints_scope": "PER_NODE_SERIES_IN_nodes",
                    "node_aggregation": "NONE_PER_NODE_ONLY", "node_count": 2,
                    "summary": {"count": 0, "latest": None},
                    "nodes": [
                        {"cache_cluster_id": "rg-001", "cache_node_id": "0001",
                         "datapoints": [{"timestamp": stamp, "Average": 10.0, "Maximum": 20.0}],
                         "issues": [], "status": "OK"},
                        {"cache_cluster_id": "rg-002", "cache_node_id": "0002",
                         "datapoints": [{"timestamp": stamp, "Average": 55.0, "Maximum": 91.0}],
                         "issues": [], "status": "OK"}]}

        evidences = self.run_chain(fetch)
        self.assertTrue(evidences)
        for evidence in evidences:
            self.assertIsNotNone(evidence.value, "다중 노드에서 값이 사라지면 기능 손실이다")
            self.assertEqual(evidence.timestamp, stamp)
            details = evidence.details
            self.assertEqual(details["node_scope"], "ALL_NODES")
            self.assertIn(details["node_aggregation"], ("MAX_ACROSS_NODES", "MIN_ACROSS_NODES"))
            picked = details["selected_cache_node_id"]
            values = details["node_latest_values"]
            self.assertEqual(set(values), {"0001", "0002"})
            chooser = min if details["node_aggregation"] == "MIN_ACROSS_NODES" else max
            self.assertEqual(evidence.value, chooser(values.values()))
            self.assertEqual(values[picked], evidence.value)
            self.assertEqual(details["tool_status"], "PARTIAL")
            self.assertIn("MULTI_NODE_PER_NODE_SERIES_ONLY", details["tool_issues"])

    def test_partial_tool_status_reaches_the_evidence(self):
        stamp = datetime.now(timezone.utc).isoformat()

        def fetch(**kwargs):
            return {"status": "PARTIAL", "issues": ["MISSING_OR_INVALID_STATISTIC"],
                    "time_range": {"start": stamp, "end": stamp},
                    "datapoints": [{"timestamp": stamp, "Average": 1.0, "Maximum": 99.0}],
                    "summary": {"count": 1, "latest": {"timestamp": stamp, "Maximum": 99.0}}}

        evidences = self.run_chain(fetch)
        for evidence in evidences:
            self.assertEqual(evidence.value, 99.0)
            self.assertEqual(evidence.status, "PARTIAL",
                             "부분 결측을 OK 로 적으면 사유가 근거에서 사라진다")
            self.assertIn("MISSING_OR_INVALID_STATISTIC", evidence.details["tool_issues"])

    def test_declared_no_data_stays_missing(self):
        def fetch(**kwargs):
            return {"status": "NO_DATA", "issues": [], "datapoints": [],
                    "time_range": {"start": NOW, "end": NOW},
                    "summary": {"count": 0, "latest": None}}

        evidences = self.run_chain(fetch)
        self.assertEqual([e.status for e in evidences], ["NO_DATA", "NO_DATA"])
        for evidence in evidences:
            self.assertIsNone(evidence.value)
            self.assertFalse(evidence.breached)


if __name__ == "__main__":
    unittest.main(verbosity=2)
