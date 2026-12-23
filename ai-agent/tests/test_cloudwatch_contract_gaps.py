"""독립검토가 남긴 계약 공백을 못 박는다 — 가짜 서비스 클라이언트만 사용.

고정 대상: 비어 있지 않은 summary.latest 의 형태·직렬화, 결측 통계의 키 부재,
get_db_instance_metrics 의 결측 사유 전달(status/issues/period_max), PI 의 EndTime
경계, 창 검증이 서비스가 허용하는 호출을 막지 않는지, 그리고 다중 노드 ElastiCache 가
노드별로 보존되는지. 파일 바이트는 양 edition 동일하고 각 edition 의 API 면만 검사한다.
"""
import importlib.util
import json
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

AI = Path(__file__).resolve().parents[1]
SOURCE = AI / "tools/cloudwatch_tools.py"
PROD = "def get_metric_statistics(" in SOURCE.read_text("utf8")


def mod(name, **attrs):
    created = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(created, key, value)
    return created


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Base(unittest.TestCase):
    def setUp(self):
        package = mod("tools")
        package.__path__ = [str(AI / "tools")]
        self.env = patch.dict(sys.modules, {"tools": package,
                                            "strands": mod("strands", tool=lambda f: f)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.helpers = load("tools.cloudwatch_integrity", AI / "tools/cloudwatch_integrity.py")
        self.cw = load("tools.cloudwatch_tools", SOURCE)
        self.now = datetime.now(timezone.utc) - timedelta(seconds=90)
        if PROD:
            self.cw._CACHE_NODES.clear()

    def cache_client(self, nodes, calls=None):
        def describe(**kwargs):
            if calls is not None:
                calls.append(kwargs)
            return {"CacheClusters": [{"CacheClusterId": "fixture",
                                       "CacheNodes": [{"CacheNodeId": nid} for nid in nodes]}]}
        return types.SimpleNamespace(describe_cache_clusters=describe)


class HelperTests(Base):
    """edition 공용 헬퍼 계약 — 양 edition 에서 모두 실행된다."""

    # ---- 창 검증: 서비스가 받는 호출을 막지 않는다 ----

    def test_window_accepts_what_cloudwatch_accepts(self):
        for minutes, period in [(60, 300), (60.0, 300.0), (1, 60), (1440, 60), (5, 1),
                                (5, 5), (5, 10), (5, 20), (5, 30), (60, 86400)]:
            with self.subTest(minutes=minutes, period=period):
                self.assertIsNone(self.helpers.validate_window(minutes, period))

    def test_window_still_rejects_nonsense_and_the_datapoint_cap(self):
        for minutes in [True, False, "60", None, 0, -1, 1441, float("inf"), float("nan"), 60.5]:
            with self.subTest(minutes=repr(minutes)), self.assertRaises(ValueError):
                self.helpers.validate_window(minutes, 300)
        for period in [True, "60", None, 0, -60, 59, 61, 86401, 300.5]:
            with self.subTest(period=repr(period)), self.assertRaises(ValueError):
                self.helpers.validate_window(60, period)
        with self.assertRaises(ValueError):
            self.helpers.validate_window(25, 1)   # 1초 주기로 25분 = 1500 > 1440 포인트

    # ---- PI 경계: 창 끝 버킷을 버리지 않는다 ----

    def test_end_bucket_is_kept_only_when_the_caller_asks(self):
        rows = [{"Timestamp": self.now, "Value": 7.0}]
        kept, issues = self.helpers.normalize_datapoints(
            rows, ["Value"], self.now - timedelta(minutes=5), self.now, end_inclusive=True)
        self.assertEqual([row["Value"] for row in kept], [7.0])
        self.assertNotIn("OUT_OF_WINDOW", issues)
        dropped, dropped_issues = self.helpers.normalize_datapoints(
            rows, ["Value"], self.now - timedelta(minutes=5), self.now)
        self.assertEqual(dropped, [])
        self.assertIn("OUT_OF_WINDOW", dropped_issues)

    # ---- 다중 노드: 값을 버리지 않고 합치지도 않는다 ----

    def test_every_confirmed_node_is_returned_and_single_helper_still_refuses(self):
        pairs = self.helpers.resolve_cache_nodes(self.cache_client(["0001", "0002"]), "fixture")
        self.assertEqual(pairs, [("fixture", "0001"), ("fixture", "0002")])
        with self.assertRaisesRegex(ValueError, "EXPLICIT_CACHE_NODE_REQUIRED"):
            self.helpers.resolve_single_cache_node(self.cache_client(["0001", "0002"]), "fixture")
        single = self.helpers.resolve_single_cache_node(self.cache_client(["0007"]), "fixture")
        self.assertEqual(single, [{"Name": "CacheClusterId", "Value": "fixture"},
                                  {"Name": "CacheNodeId", "Value": "0007"}])

    def test_real_unresolved_topology_is_still_an_error(self):
        def denied(**kwargs):
            raise PermissionError("private")
        with self.assertRaisesRegex(ValueError, "CACHE_TOPOLOGY_UNAVAILABLE"):
            self.helpers.resolve_cache_nodes(
                types.SimpleNamespace(describe_cache_clusters=denied), "fixture")
        with self.assertRaisesRegex(ValueError, "EXPLICIT_CACHE_NODE_REQUIRED"):
            self.helpers.resolve_cache_nodes(self.cache_client([]), "fixture")

    def test_topology_is_read_once_per_target_and_failures_are_not_cached(self):
        calls = []
        resolver = self.helpers.CacheNodeResolver()
        client = self.cache_client(["0001"], calls)
        for _ in range(4):
            resolver.resolve(lambda: client, "fixture", "ap-northeast-2")
        self.assertEqual(len(calls), 1, "메트릭마다 describe 를 반복하지 않는다")

        def denied(**kwargs):
            raise PermissionError("private")
        failing = types.SimpleNamespace(describe_cache_clusters=denied)
        for _ in range(2):
            with self.assertRaises(ValueError):
                resolver.resolve(lambda: failing, "other", "ap-northeast-2")


@unittest.skipUnless(PROD, "WORKSHOP cloudwatch_tools 에는 단일 메트릭/ElastiCache 경로가 없다")
class ProductionGapTests(Base):
    def metric_client(self, rows, calls=None):
        def fetch(**kwargs):
            if calls is not None:
                calls.append(kwargs)
            return {"Datapoints": list(rows)}
        return types.SimpleNamespace(get_metric_statistics=fetch)

    def rds(self, client):
        return patch.object(self.cw.boto3, "client", return_value=client), patch.object(
            self.cw, "_resolve_cw_dim", return_value="DBInstanceIdentifier")

    def test_non_empty_latest_is_the_normalized_row_and_serializable(self):
        rows = [{"Timestamp": self.now, "Average": 1.0, "Maximum": 2.0, "Unit": "Percent"}]
        boto, dim = self.rds(self.metric_client(rows))
        with boto, dim:
            result = self.cw.get_metric_statistics("fixture", "CPUUtilization")
        self.assertEqual(result["summary"]["count"], 1)
        self.assertEqual(result["summary"]["latest"], result["datapoints"][-1])
        self.assertEqual(result["summary"]["latest"]["timestamp"],
                         self.now.astimezone(timezone.utc).isoformat())
        json.dumps(result)   # datetime 이 남아 있으면 여기서 깨진다

    def test_multi_node_series_are_preserved_per_node_without_a_rollup(self):
        calls = []
        cache = self.cache_client(["0001", "0002"])
        metric = self.metric_client([{"Timestamp": self.now, "Average": 3.0, "Maximum": 4.0}],
                                    calls)
        with patch.object(self.cw.boto3, "client",
                          side_effect=lambda service, **kw: cache if service == "elasticache"
                          else metric):
            result = self.cw.get_metric_statistics("fixture", "EngineCPUUtilization",
                                                   namespace="AWS/ElastiCache")
        self.assertEqual(result["node_count"], 2)
        self.assertEqual([node["cache_node_id"] for node in result["nodes"]], ["0001", "0002"])
        for node in result["nodes"]:
            self.assertEqual(len(node["datapoints"]), 1, "노드 값이 사라지면 기능 손실이다")
        self.assertEqual(result["datapoints"], [])
        self.assertEqual(result["datapoints_scope"], "PER_NODE_SERIES_IN_nodes")
        self.assertEqual(result["node_aggregation"], "NONE_PER_NODE_ONLY")
        self.assertIn("MULTI_NODE_PER_NODE_SERIES_ONLY", result["issues"])
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["resolved_dimension"], ["CacheClusterId", "CacheNodeId"])
        for call in calls:
            names = {dimension["Name"] for dimension in call["Dimensions"]}
            self.assertEqual(names, {"CacheClusterId", "CacheNodeId"},
                             "CacheClusterId 단독 조회는 그룹 합산으로 읽힌다")

    def test_caller_can_select_a_node_and_an_unknown_node_is_refused(self):
        cache = self.cache_client(["0001", "0002"])
        metric = self.metric_client([{"Timestamp": self.now, "Average": 3.0, "Maximum": 4.0}])
        with patch.object(self.cw.boto3, "client",
                          side_effect=lambda service, **kw: cache if service == "elasticache"
                          else metric):
            picked = self.cw.get_metric_statistics("fixture", "EngineCPUUtilization",
                                                   namespace="AWS/ElastiCache",
                                                   cache_node_id="0002")
            self.assertEqual(picked["node_count"], 1)
            self.assertEqual(picked["nodes"][0]["cache_node_id"], "0002")
            self.assertEqual(len(picked["datapoints"]), 1)
            self.assertEqual(picked["datapoints_scope"], "SINGLE_TARGET_SERIES")
            self.assertEqual(picked["node_aggregation"], "SINGLE_NODE")
            with self.assertRaisesRegex(ValueError, "CACHE_NODE_NOT_IN_TOPOLOGY"):
                self.cw.get_metric_statistics("fixture", "EngineCPUUtilization",
                                              namespace="AWS/ElastiCache",
                                              cache_node_id="9999")

    def test_engine_rollup_keeps_node_values_and_reads_topology_once(self):
        describe_calls, metric_calls = [], []
        cache = self.cache_client(["0001", "0002"], describe_calls)
        metric = self.metric_client([{"Timestamp": self.now, "Average": 3.0, "Maximum": 4.0}],
                                    metric_calls)
        with patch.object(self.cw.boto3, "client",
                          side_effect=lambda service, **kw: cache if service == "elasticache"
                          else metric):
            rollup = self.cw.get_db_instance_metrics("fixture", "redis")
        metrics = rollup["metrics"]
        self.assertEqual(set(metrics), set(self.cw.ENGINE_METRICS["redis"]))
        for name, entry in metrics.items():
            self.assertNotIn("error", entry, name)
            self.assertEqual(entry["node_aggregation"], "NONE_PER_NODE_ONLY", name)
            self.assertEqual([node["cache_node_id"] for node in entry["nodes"]],
                             ["0001", "0002"], name)
            for node in entry["nodes"]:
                self.assertEqual(node["latest_max"], 4.0)
                self.assertEqual(node["period_max"], 4.0)
        self.assertEqual(len(describe_calls), 1, "메트릭마다 describe 를 반복하지 않는다")
        self.assertEqual(len(metric_calls), 2 * len(self.cw.ENGINE_METRICS["redis"]))

    def test_empty_rollup_entry_carries_the_reason_not_just_a_note(self):
        rows = [{"Timestamp": self.now - timedelta(days=2), "Average": 1.0, "Maximum": 2.0}]
        boto, dim = self.rds(self.metric_client(rows))
        with boto, dim:
            rollup = self.cw.get_db_instance_metrics("fixture", "aurora-postgresql")
        for name, entry in rollup["metrics"].items():
            self.assertEqual(entry["status"], "PARTIAL", name)
            self.assertIn("OUT_OF_WINDOW", entry["issues"], name)
            self.assertIsNone(entry["period_max"], name)
            self.assertIsNone(entry["latest_avg"], name)
            self.assertEqual(entry["datapoints_count"], 0, name)


@unittest.skipUnless(not PROD, "PRODUCTION cloudwatch_tools 에는 PI 묶음/OS 메트릭 경로가 없다")
class WorkshopGapTests(Base):
    def test_missing_statistic_leaves_the_key_absent_instead_of_zero(self):
        client = types.SimpleNamespace(get_metric_statistics=lambda **k: {
            "Datapoints": [{"Timestamp": self.now}]})
        with patch.object(self.cw, "_get_cw_client", return_value=client), \
                patch.object(self.cw, "_resolve_cw_dim", return_value="DBInstanceIdentifier"):
            result = self.cw.get_os_metrics("fixture")
        self.assertEqual(result["os_metrics"], {})
        self.assertNotIn("cpu_utilization_pct", result["os_metrics"])

    def test_pi_bucket_labelled_with_the_window_end_is_not_dropped(self):
        seen = {}

        def fetch(**kwargs):
            seen.update(kwargs)
            return {"MetricList": [{"DataPoints": [{"Timestamp": kwargs["EndTime"],
                                                    "Value": 5.5}]}]}

        pi = types.SimpleNamespace(get_resource_metrics=fetch)
        with patch.object(self.cw, "_get_pi_client", return_value=pi), \
                patch.object(self.cw, "_get_cw_client", return_value=None):
            result = self.cw.get_database_insight_metrics("db-FIXTUREABCD", "db_load", 15)
        self.assertEqual([point["value"] for point in result["datapoints"]], [5.5])
        self.assertNotIn("OUT_OF_WINDOW", result["issues"])
        self.assertEqual(result["status"], "OK")


if __name__ == "__main__":
    unittest.main(verbosity=2)
