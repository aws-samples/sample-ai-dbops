"""Local CloudWatch/PI contract: no-data is never 0, pages/scope are declared.

Fake service clients only — the module is imported offline and every SDK entry
point is patched, so nothing here reaches AWS. The file is byte-identical in both
editions and branches on the edition's own API surface instead of assuming one.
"""
import ast
import importlib.util
import inspect
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

AI = Path(__file__).resolve().parents[1]
SOURCE = AI / "tools/cloudwatch_tools.py"
TEXT = SOURCE.read_text("utf8")
PROD = "def get_metric_statistics(" in TEXT

EXPECTED_PARAMS = {
    "get_database_insight_metrics": ["db_identifier", "metric_group", "period_minutes",
                                     "start_time", "end_time"],
    "get_top_sql": ["db_identifier", "sort_by", "limit", "start_time", "end_time"],
    "get_wait_events": ["db_identifier", "period_minutes", "start_time", "end_time"],
    "get_os_metrics": ["db_identifier", "start_time", "end_time"],
} if not PROD else {
    "get_metric_statistics": ["instance_id", "metric_name", "namespace", "period",
                              "minutes_back", "statistics", "region", "cache_node_id"],
    "get_db_instance_metrics": ["instance_id", "engine", "minutes_back", "region"],
    "get_performance_insights": ["resource_arn", "minutes_back", "max_results", "region"],
    "_extract_pi_groups": ["response", "issues"],
}

REQUIRED_OPTIONS = ["db_load", "cpu", "connections", "throughput",
                    "execution_time", "calls", "rows", "shared_blks_hit"] if not PROD else [
    "aurora-postgresql", "aurora-mysql", "sqlserver", "redis"]


def mod(name, **attrs):
    m = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(m, key, value)
    return m


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class LocalContractTests(unittest.TestCase):
    def setUp(self):
        package = mod("tools")
        package.__path__ = [str(AI / "tools")]
        self.env = patch.dict(sys.modules, {"tools": package,
                                            "strands": mod("strands", tool=lambda f: f)})
        self.env.start()
        self.addCleanup(self.env.stop)
        load("tools.cloudwatch_integrity", AI / "tools/cloudwatch_integrity.py")
        self.cw = load("tools.cloudwatch_tools", SOURCE)
        self.now = datetime.now(timezone.utc) - timedelta(seconds=60)

    # ---- 양 edition 공통 ----

    def test_edition_api_surface_and_options_are_preserved(self):
        for name, params in EXPECTED_PARAMS.items():
            function = getattr(self.cw, name)
            self.assertEqual(list(inspect.signature(function).parameters), params, name)
        absent = "get_metric_statistics" if not PROD else "get_database_insight_metrics"
        self.assertFalse(hasattr(self.cw, absent), "다른 edition 의 API 를 끌어오지 않는다")
        for option in REQUIRED_OPTIONS:
            self.assertIn('"%s"' % option, TEXT, option)

    def test_sdk_config_bounds_are_untouched(self):
        tree = ast.parse(TEXT)
        builder = next(n for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef) and n.name == "_aws_client_config")
        call = next(n for n in ast.walk(builder) if isinstance(n, ast.Call))
        kwargs = {k.arg: ast.literal_eval(k.value) for k in call.keywords}
        self.assertEqual(kwargs["connect_timeout"], 3)
        self.assertEqual(kwargs["read_timeout"], 8)
        self.assertEqual(kwargs["retries"], {"total_max_attempts": 2, "mode": "standard"})

    def test_window_validation_precedes_any_client(self):
        for value in [True, 0, 1441, float("inf"), "10", None]:
            with self.subTest(value=str(value)), patch.object(
                    self.cw.boto3, "client", side_effect=AssertionError("must not create client")):
                with self.assertRaises(ValueError):
                    if PROD:
                        self.cw.get_performance_insights("db-FIXTUREABCD", minutes_back=value)
                    else:
                        self.cw.get_wait_events("fixture", period_minutes=value)

    def test_empty_result_is_no_data_not_zero(self):
        client = types.SimpleNamespace(get_metric_statistics=lambda **k: {"Datapoints": []})
        if PROD:
            with patch.object(self.cw.boto3, "client", return_value=client), \
                    patch.object(self.cw, "_resolve_cw_dim", return_value="DBInstanceIdentifier"):
                result = self.cw.get_metric_statistics("fixture", "CPUUtilization")
            self.assertEqual(result["summary"], {"count": 0, "latest": None})
        else:
            with patch.object(self.cw, "_get_cw_client", return_value=client), \
                    patch.object(self.cw, "_get_pi_client", return_value=None), \
                    patch.object(self.cw, "_resolve_cw_dim", return_value="DBInstanceIdentifier"):
                result = self.cw.get_database_insight_metrics("fixture", "cpu")
            self.assertEqual(result["statistics"], {})
        self.assertEqual(result["status"], "NO_DATA")
        self.assertEqual(result["datapoints"], [])
        self.assertEqual(result["issues"], [])

    def test_missing_statistic_is_absent_not_zero(self):
        rows = [{"Timestamp": self.now, "Average": None, "Maximum": 7}]
        client = types.SimpleNamespace(get_metric_statistics=lambda **k: {"Datapoints": rows})
        if PROD:
            with patch.object(self.cw.boto3, "client", return_value=client), \
                    patch.object(self.cw, "_resolve_cw_dim", return_value="DBInstanceIdentifier"):
                result = self.cw.get_metric_statistics("fixture", "CPUUtilization")
            point = result["datapoints"][0]
            self.assertEqual(point["Maximum"], 7)
            self.assertNotIn("Average", point)
        else:
            with patch.object(self.cw, "_get_cw_client", return_value=client), \
                    patch.object(self.cw, "_get_pi_client", return_value=None), \
                    patch.object(self.cw, "_resolve_cw_dim", return_value="DBInstanceIdentifier"):
                result = self.cw.get_database_insight_metrics("fixture", "cpu")
            self.assertEqual(result["datapoints"], [])
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("MISSING_OR_INVALID_STATISTIC", result["issues"])

    # ---- WORKSHOP PI API ----

    @unittest.skipIf(PROD, "PRODUCTION 은 PI 그룹 API 가 분리되어 있다")
    def test_top_waits_percent_denominator_is_the_returned_set(self):
        keys = [{"Dimensions": {"db.wait_event.name": "IO", "db.wait_event.type": "IO"},
                 "Total": 3},
                {"Dimensions": {"db.wait_event.name": "Lock", "db.wait_event.type": "Lock"}}]
        client = types.SimpleNamespace(describe_dimension_keys=lambda **k: {"Keys": keys})
        with patch.object(self.cw, "_get_pi_client", return_value=client), \
                patch.object(self.cw, "_pi_identifier", return_value="db-fixture"):
            result = self.cw.get_wait_events("fixture")
        self.assertEqual(result["observed_top_waits_aas"], 3)
        self.assertIsNone(result["total_waits_aas"])
        top, unknown = result["categories"]
        self.assertEqual((top["aas"], top["pct"]), (3, 100.0))
        self.assertIsNone(unknown["aas"])
        self.assertIsNone(unknown["pct"])
        self.assertEqual(unknown["pct_scope"], "RETURNED_TOP_WAIT_EVENTS_ONLY")
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("MISSING_OR_INVALID_STATISTIC", result["issues"])

    @unittest.skipIf(PROD, "PRODUCTION 은 PI 그룹 API 가 분리되어 있다")
    def test_pi_pages_are_bounded_and_token_repeat_is_reported(self):
        calls = []

        def page(**kwargs):
            calls.append(kwargs)
            return {"Keys": [{"Dimensions": {"db.wait_event.name": "IO"}, "Total": 1}],
                    "NextToken": "same"}

        client = types.SimpleNamespace(describe_dimension_keys=page)
        with patch.object(self.cw, "_get_pi_client", return_value=client), \
                patch.object(self.cw, "_pi_identifier", return_value="db-fixture"):
            result = self.cw.get_wait_events("fixture")
        self.assertEqual(len(calls), 2)
        self.assertIn("REPEATED_OR_INVALID_PAGE_TOKEN", result["issues"])
        self.assertEqual(result["status"], "PARTIAL")

    @unittest.skipIf(PROD, "PRODUCTION 은 PI 그룹 API 가 분리되어 있다")
    def test_top_sql_metric_label_is_the_pi_ranking_metric(self):
        keys = [{"Dimensions": {"db.sql_tokenized.id": "q1",
                                "db.sql_tokenized.statement": "SECRET"}, "Total": 5}]
        client = types.SimpleNamespace(describe_dimension_keys=lambda **k: {"Keys": keys})
        with patch.object(self.cw, "_get_pi_client", return_value=client), \
                patch.object(self.cw, "_pi_identifier", return_value="db-fixture"):
            result = self.cw.get_top_sql("fixture")
        row = result["sql_list"][0]
        # DescribeDimensionKeys 는 db.load.avg 만 받는다 — 라벨은 실제 순위 지표다
        self.assertEqual(row["metric"], "db.load.avg")
        self.assertEqual(row["metric_value"], 5)
        self.assertEqual(row["load_contribution"], 5)
        self.assertIsNone(row["sql_text"])
        self.assertEqual(row["sql_text_scope"], "WITHHELD_USE_SQL_ID_IN_PI")
        self.assertEqual(row["sql_id"], "q1")
        self.assertNotIn("SECRET", str(result))
        self.assertEqual(result["status"], "OK")

    # ---- PRODUCTION CloudWatch/PI API ----

    @unittest.skipUnless(PROD, "WORKSHOP cloudwatch_tools 는 ElastiCache 를 다루지 않는다")
    def test_cache_metrics_refuse_group_rollup(self):
        api = []
        # 노드 이름을 확정하지 못한 경우만 거부한다. 노드가 여럿인 것은 거부 사유가 아니라
        # 노드별로 조회할 사유이며, 그 계약은 test_cloudwatch_contract_gaps 가 고정한다.
        ec = types.SimpleNamespace(describe_cache_clusters=lambda **k: {
            "CacheClusters": [{"CacheClusterId": "fixture", "CacheNodes": [{}]}]})

        def fetch(**kwargs):
            api.append(kwargs)
            return {"Datapoints": []}

        cw = types.SimpleNamespace(get_metric_statistics=fetch)
        with patch.object(self.cw.boto3, "client",
                          side_effect=lambda service, **kw: ec if service == "elasticache" else cw):
            with self.assertRaisesRegex(ValueError, "EXPLICIT_CACHE_NODE_REQUIRED"):
                self.cw.get_metric_statistics("fixture", "EngineCPUUtilization",
                                              namespace="AWS/ElastiCache", statistics=["Maximum"])
        self.assertEqual(api, [], "노드를 확정하지 못하면 메트릭을 묻지 않는다")

    @unittest.skipUnless(PROD, "WORKSHOP 은 PI 그룹 추출 함수가 없다")
    def test_pi_groups_withhold_statement_and_report_unread_page(self):
        issues = []
        response = {"NextToken": "more", "MetricList": [
            {"Key": {"Metric": "db.load.avg",
                     "Dimensions": {"db.sql.id": "q1", "db.sql.statement": "SECRET"}},
             "DataPoints": [{"Timestamp": self.now, "Value": 2},
                            {"Timestamp": self.now - timedelta(seconds=60)}]}]}
        rows = self.cw._extract_pi_groups(response, issues)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["group"], {"db.sql.id": "q1"})
        self.assertEqual(rows[0]["value"], 2)
        self.assertNotIn("SECRET", str(rows))
        self.assertIn("UNCONSUMED_PAGE", issues)
        self.assertIn("MISSING_OR_INVALID_STATISTIC", issues)
        self.assertEqual(self.cw._extract_pi_groups({"MetricList": []}), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
