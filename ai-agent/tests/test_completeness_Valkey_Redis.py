"""Valkey/Redis(ElastiCache) 수집 완전성 보강(2026-10-25)의 오프라인 검증.

AWS 를 호출하지 않는다 — CloudWatch/ElastiCache 클라이언트를 호출 기록용 하네스로 대체한다.
하네스에 없는 호출이 생기면 테스트가 실패한다.

이 파일이 고정하는 계약:
  - 무효한 식별자/창/그룹 입력은 API 를 호출하지 않고 invalid_* 로 거부된다
  - GetMetricStatistics 1건씩이 아니라 GetMetricData 묶음으로 조회한다(쿼리 상한 분할 포함)
  - 결측은 0 이 아니라 no_data, 권한 거부는 access_denied 로 구분된다
  - 모든 결과에 관측 창 시작/종료·수집 시각·비원자성·period 가 남는다
  - 창을 다 덮지 못한 집계는 partial 로 공시된다(Sum 과소평가 오진 방지)
  - 옵트인 그룹(latency/commands/data_tiering 등)은 기본으로 조회되지 않는다
  - 목록 조회는 복제그룹/단독/서버리스를 모두 보고 API 단위 실패를 분리한다
  - 노드별 조회는 CacheClusterId+CacheNodeId 차원으로 노드 전체를 조회하고 역할/AZ 를 남긴다
실행: python -m unittest tests.test_completeness_Valkey_Redis   (ai-agent 디렉터리에서)
"""

import importlib.util
import os
import sys
import types
import unittest
from datetime import datetime, timezone

os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

_HERE = os.path.dirname(os.path.abspath(__file__))
_TOOLS = os.path.join(os.path.dirname(_HERE), "tools")
_MODULE_PATH = os.path.join(_TOOLS, "elasticache_diagnostic_tools.py")

if "strands" not in sys.modules:  # 런타임 전용 의존성 — 데코레이터만 통과시킨다.
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub

_spec = importlib.util.spec_from_file_location("elasticache_tools_completeness", _MODULE_PATH)
ec_tools = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ec_tools)


class ClientError(Exception):
    """botocore.exceptions.ClientError 대역 — Error.Code 로 권한 거부를 구분한다."""

    def __init__(self, code, message="denied"):
        super().__init__("%s: %s" % (code, message))
        self.response = {"Error": {"Code": code, "Message": message}}


class CloudWatchHarness:
    """GetMetricData / ListMetrics 를 기록하는 대역."""

    def __init__(self, values=None, error=None, list_metrics=None, list_metrics_error=None,
                 internal_error_keys=(), pages=1):
        self.values = values or {}          # MetricName -> [값...]
        self.error = error
        self.list_metrics = list_metrics
        self.list_metrics_error = list_metrics_error
        self.internal_error_keys = set(internal_error_keys)
        self.pages = pages
        self.calls = []
        self.queries = []                   # 발행된 MetricDataQueries 전체

    def get_paginator(self, name):
        assert name == "list_metrics", name
        self.calls.append("list_metrics")
        outer = self

        class Paginator:
            def paginate(self, **kwargs):
                if outer.list_metrics_error:
                    raise outer.list_metrics_error
                outer.calls.append("list_metrics_paginate:%s" % sorted(kwargs))
                for page in (outer.list_metrics or [{"Metrics": []}]):
                    yield page

        return Paginator()

    def get_metric_data(self, **kwargs):
        self.calls.append("get_metric_data")
        if self.error:
            raise self.error
        queries = kwargs["MetricDataQueries"]
        assert len(queries) <= ec_tools._MAX_QUERIES_PER_CALL, "쿼리 상한 초과"
        self.queries.extend(queries)
        results = []
        for q in queries:
            metric = q["MetricStat"]["Metric"]["MetricName"]
            if metric in self.internal_error_keys:
                results.append({"Id": q["Id"], "StatusCode": "InternalError",
                                "Messages": [{"Value": "boom"}], "Values": []})
                continue
            results.append({"Id": q["Id"], "StatusCode": "Complete",
                            "Values": list(self.values.get(metric, []))})
        return {"MetricDataResults": results}


class ElastiCacheHarness:
    """Describe* 를 기록하는 대역. 지정한 API 만 지원하고 나머지는 오류를 낸다."""

    def __init__(self, replication_groups=None, cache_clusters=None, serverless=None,
                 errors=None, no_serverless_api=False):
        self.replication_groups = replication_groups or []
        self.cache_clusters = cache_clusters or []
        self.serverless = serverless or []
        self.errors = errors or {}
        self.no_serverless_api = no_serverless_api
        self.calls = []

    def get_paginator(self, name):
        self.calls.append(name)
        outer = self

        class Paginator:
            def paginate(self, **kwargs):
                if name in outer.errors:
                    raise outer.errors[name]
                if name == "describe_replication_groups":
                    yield {"ReplicationGroups": outer.replication_groups}
                elif name == "describe_cache_clusters":
                    yield {"CacheClusters": outer.cache_clusters}
                else:
                    raise AssertionError("unexpected paginator: %s" % name)

        return Paginator()

    def describe_serverless_caches(self, **kwargs):
        self.calls.append("describe_serverless_caches")
        if self.no_serverless_api:
            raise AttributeError("describe_serverless_caches")
        if "describe_serverless_caches" in self.errors:
            raise self.errors["describe_serverless_caches"]
        return {"ServerlessCaches": self.serverless}

    def describe_replication_groups(self, **kwargs):
        self.calls.append("describe_replication_groups:direct")
        if "describe_replication_groups" in self.errors:
            raise self.errors["describe_replication_groups"]
        return {"ReplicationGroups": self.replication_groups}


def install(cw=None, ec=None):
    """도구 모듈의 클라이언트 팩토리를 하네스로 바꾼다(실 AWS 접속 차단)."""
    if cw is not None:
        ec_tools._get_cw_client = lambda: cw
    if ec is not None:
        ec_tools._get_ec_client = lambda: ec


def boom_client(name):
    def _fail():
        raise AssertionError("%s 가 호출되면 안 된다(입력 검증 단계에서 막혀야 한다)" % name)
    return _fail


class InputValidationTest(unittest.TestCase):
    """잘못된 입력으로 CloudWatch 를 조회하면 에러가 아니라 '데이터 없음'이 돌아와 오진된다."""

    def setUp(self):
        ec_tools._get_cw_client = boom_client("CloudWatch")
        ec_tools._get_ec_client = boom_client("ElastiCache")

    def test_invalid_cluster_id_rejected_without_api_call(self):
        for bad in ("", "1bad", "has space", "under_score", "x" * 51, None, 7):
            out = ec_tools.get_elasticache_cloudwatch_metrics(bad)
            self.assertEqual(out["status"], "invalid_target", bad)
            self.assertEqual(out["invalid_parameter"], "cache_cluster_id")
            self.assertIn("결측", out["note"])

    def test_invalid_window_rejected(self):
        for bad in (0, -5, 1441, True, "30", 1.5):
            out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", bad)
            self.assertEqual(out["status"], "invalid_argument", bad)
            self.assertEqual(out["invalid_parameter"], "period_minutes")

    def test_unknown_metric_group_rejected_with_available_list(self):
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "core,bogus")
        self.assertEqual(out["status"], "invalid_argument")
        self.assertEqual(out["unknown_groups"], ["bogus"])
        self.assertIn("all", out["available_groups"])
        self.assertIn("network_allowance", out["available_groups"])

    def test_node_tool_validates_target_window_group_and_nodes(self):
        self.assertEqual(
            ec_tools.get_elasticache_node_metrics("_bad")["status"], "invalid_target")
        self.assertEqual(
            ec_tools.get_elasticache_node_metrics("rg-prod", 0)["status"], "invalid_argument")
        self.assertEqual(
            ec_tools.get_elasticache_node_metrics("rg-prod", 30, "nope")["status"],
            "invalid_argument")
        self.assertEqual(
            ec_tools.get_elasticache_node_metrics("rg-prod", 30, "node_core", 0)["status"],
            "invalid_argument")

    def test_published_metrics_validates_inputs(self):
        self.assertEqual(
            ec_tools.list_elasticache_published_metrics("bad id")["status"], "invalid_target")
        self.assertEqual(
            ec_tools.list_elasticache_published_metrics("", 0)["status"], "invalid_argument")

    def test_catalog_needs_no_aws_call(self):
        out = ec_tools.get_elasticache_metric_catalog()
        self.assertTrue(out["groups"]["core"]["default_on"])
        self.assertFalse(out["groups"]["latency"]["default_on"])
        self.assertEqual(out["default_groups"], "core")
        # 그룹 메모가 비어 있으면 호출자가 옵트인 판단을 할 수 없다.
        for name, meta in out["groups"].items():
            self.assertTrue(meta["note"], name)
            self.assertGreater(meta["queries"], 0, name)
        self.assertIn("node_core", out["node_groups"])
        self.assertEqual(out["limits"]["period_seconds"], 60)


class ClusterMetricsTest(unittest.TestCase):
    def _values(self):
        # 창 30분 / period 60s → 기대 데이터포인트 30
        return {
            "CPUUtilization": [10.0] * 30,
            "EngineCPUUtilization": [20.0, 90.0] + [30.0] * 28,
            "CacheHits": [100.0] * 30,
            "CacheMisses": [25.0] * 30,
            "CurrConnections": [50.0] * 30,
            "NetworkBytesIn": [1000.0] * 10,      # 창의 1/3 만 덮음 → partial
        }

    def test_batched_get_metric_data_and_contract(self):
        cw = CloudWatchHarness(self._values())
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30)
        self.assertEqual(out["requested_groups"], ["core"])
        # GetMetricStatistics 를 메트릭마다 부르지 않는다 = 호출 수가 쿼리 수보다 훨씬 적다
        self.assertEqual(cw.calls.count("get_metric_data"), 1)
        self.assertGreater(out["cost"]["queries"], 20)
        self.assertEqual(out["cost"]["api_calls"], 1)

        m = out["metrics"]
        self.assertEqual(m["CPUUtilization"]["value"], 10.0)
        self.assertEqual(m["CPUUtilization"]["aggregation"], "datapoint_mean")
        self.assertEqual(m["EngineCPUUtilization.Maximum"]["value"], 90.0)
        self.assertEqual(m["EngineCPUUtilization.Maximum"]["aggregation"], "window_max")
        self.assertEqual(m["CacheHits"]["aggregation"], "window_sum")
        self.assertEqual(m["CacheHits"]["value"], 3000.0)
        self.assertEqual(m["CacheHits"]["datapoints"], 30)
        self.assertEqual(m["CacheHits"]["expected_datapoints"], 30)
        self.assertFalse(m["CacheHits"]["partial"])
        self.assertEqual(m["CacheHits"]["covered_seconds"], 1800)
        self.assertEqual(m["CacheHitRatio"]["value"], 80.0)
        # 단위가 사라지면 Bytes/Count/Percent 를 혼동한다
        self.assertEqual(m["CPUUtilization"]["unit"], "Percent")
        self.assertEqual(m["NetworkBytesIn"]["unit"], "Bytes")

    def test_partial_window_is_disclosed(self):
        cw = CloudWatchHarness(self._values())
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30)
        net = out["metrics"]["NetworkBytesIn"]
        self.assertTrue(net["partial"])
        self.assertEqual(net["datapoints"], 10)
        self.assertEqual(net["covered_seconds"], 600)

    def test_missing_is_no_data_not_zero(self):
        cw = CloudWatchHarness({"CPUUtilization": [1.0]})
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30)
        ev = out["metrics"]["Evictions"]
        self.assertEqual(ev["status"], "no_data")
        self.assertIsNone(ev["value"])
        self.assertIn("0 이 아님", ev["note"])
        # 히트율은 결측을 0 으로 뭉개 100%/0% 로 오판하지 않는다
        self.assertEqual(out["metrics"]["CacheHitRatio"]["status"], "unavailable")
        self.assertEqual(sorted(out["metrics"]["CacheHitRatio"]["missing"]),
                         ["CacheHits", "CacheMisses"])
        self.assertGreater(out["summary"]["no_data"], 0)

    def test_access_denied_distinguished_from_no_data(self):
        cw = CloudWatchHarness(error=ClientError("AccessDenied", "no cloudwatch:GetMetricData"))
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30)
        entry = out["metrics"]["CPUUtilization"]
        self.assertEqual(entry["status"], "access_denied")
        self.assertEqual(entry["error_code"], "AccessDenied")
        self.assertIsNone(entry["value"])
        self.assertIn("IAM", entry["note"])
        self.assertEqual(out["summary"]["no_data"], 0)
        self.assertGreater(out["summary"]["access_denied"], 0)

    def test_internal_error_is_error_not_no_data(self):
        cw = CloudWatchHarness({"CPUUtilization": [1.0]}, internal_error_keys={"Evictions"})
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30)
        self.assertEqual(out["metrics"]["Evictions"]["status"], "error")
        self.assertEqual(out["metrics"]["CPUUtilization"]["status"], "ok")

    def test_observation_window_is_recorded(self):
        cw = CloudWatchHarness({"CPUUtilization": [1.0]})
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 15)
        obs = out["observation"]
        start = datetime.fromisoformat(obs["window_start_utc"])
        end = datetime.fromisoformat(obs["window_end_utc"])
        self.assertEqual(obs["window_seconds"], 900)
        self.assertEqual((end - start).total_seconds(), 900)
        self.assertEqual(obs["period_seconds"], 60)
        self.assertIn("원자적", obs["atomicity"])
        self.assertEqual(obs["namespace"], "AWS/ElastiCache")
        self.assertEqual(obs["collector_revision"], "20261025")
        self.assertLessEqual(datetime.fromisoformat(obs["collected_at_utc"]),
                             datetime.now(timezone.utc))


class MetricGroupTest(unittest.TestCase):
    def _queried_metric_names(self, cw):
        return {q["MetricStat"]["Metric"]["MetricName"] for q in cw.queries}

    def test_core_default_excludes_optin_groups(self):
        cw = CloudWatchHarness({})
        install(cw=cw)
        ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30)
        names = self._queried_metric_names(cw)
        self.assertIn("CPUUtilization", names)
        # 옵트인 그룹은 기본 조회에서 빠진다(쿼리 비용 보호)
        for absent in ("GetTypeCmdsLatency", "HashBasedCmds", "BytesReadFromDisk",
                       "FreeableMemory", "AuthenticationFailures", "KeysTracked",
                       "NetworkBandwidthInAllowanceExceeded", "MemoryFragmentationRatio"):
            self.assertNotIn(absent, names, absent)

    def test_host_and_network_allowance_groups_fill_the_gap(self):
        values = {
            "FreeableMemory": [2048.0, 1024.0],
            "SwapUsage": [0.0, 500.0],
            "NetworkBandwidthOutAllowanceExceeded": [3.0, 2.0],
            "NetworkConntrackAllowanceExceeded": [1.0],
        }
        cw = CloudWatchHarness(values)
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics(
            "valkey-prod-001", 30, "host,network_allowance")
        m = out["metrics"]
        self.assertEqual(m["FreeableMemory.Minimum"]["value"], 1024.0)
        self.assertEqual(m["SwapUsage"]["value"], 500.0)
        self.assertEqual(m["NetworkBandwidthOutAllowanceExceeded"]["value"], 5.0)
        roll = m["NetworkAllowanceExceededTotal"]
        self.assertEqual(roll["value"], 6.0)
        self.assertEqual(roll["status"], "partial")
        self.assertTrue(roll["lower_bound"])
        self.assertIn("NetworkBandwidthInAllowanceExceeded", roll["missing"])

    def test_all_groups_batched_within_query_cap(self):
        cw = CloudWatchHarness({})
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "all")
        self.assertEqual(out["requested_groups"], sorted(ec_tools.METRIC_GROUPS))
        self.assertGreater(out["cost"]["queries"], 60)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["truncated_keys"], [])
        # 쿼리가 상한을 넘으면 묶음을 나눠 호출한다(1회 호출에 몰아넣지 않는다)
        expected_calls = -(-out["cost"]["queries"] // ec_tools._MAX_QUERIES_PER_CALL)
        self.assertEqual(cw.calls.count("get_metric_data"), expected_calls)
        self.assertEqual(out["cost"]["api_calls"], expected_calls)

    def test_data_tiering_absent_is_no_data_not_error(self):
        cw = CloudWatchHarness({})
        install(cw=cw)
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "data_tiering")
        entry = out["metrics"]["BytesReadFromDisk"]
        self.assertEqual(entry["status"], "no_data")
        self.assertIn("list_elasticache_published_metrics", entry["note"])

    def test_query_total_cap_is_enforced(self):
        saved = ec_tools._MAX_QUERIES_TOTAL
        ec_tools._MAX_QUERIES_TOTAL = 5
        try:
            cw = CloudWatchHarness({})
            install(cw=cw)
            out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "all")
            self.assertEqual(out["cost"]["queries"], 5)
            self.assertEqual(out["status"], "partial")
            self.assertTrue(out["truncated_keys"])
        finally:
            ec_tools._MAX_QUERIES_TOTAL = saved


class PublishedMetricsDiscoveryTest(unittest.TestCase):
    def test_discovery_separates_unpublished_from_no_data(self):
        pages = [{"Metrics": [
            {"MetricName": "CPUUtilization",
             "Dimensions": [{"Name": "CacheClusterId", "Value": "n1"}]},
            {"MetricName": "CPUUtilization",
             "Dimensions": [{"Name": "CacheClusterId", "Value": "n1"},
                            {"Name": "CacheNodeId", "Value": "0001"}]},
            {"MetricName": "SomeNewMetric",
             "Dimensions": [{"Name": "CacheClusterId", "Value": "n1"}]},
        ]}]
        cw = CloudWatchHarness(list_metrics=pages)
        install(cw=cw)
        out = ec_tools.list_elasticache_published_metrics("valkey-prod-001")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["published_count"], 2)
        self.assertEqual(out["published_metrics"]["CPUUtilization"]["dimension_sets"],
                         [["CacheClusterId"], ["CacheClusterId", "CacheNodeId"]])
        # 교정(2026-10-25): ListMetrics 부재는 "미발행"의 증거가 아니다. 최근 14일간 발행이
        # 없었으면 발행 가능한 지표도 목록에서 빠지므로 키 이름을 catalog_not_observed 로
        # 고치고, 해석 한계를 absence_interpretation 으로 함께 공시한다.
        self.assertIn("BytesReadFromDisk", out["catalog_not_observed"])
        self.assertIn("미발행 확정", out["absence_interpretation"])
        # 카탈로그에 없는 신규 발행 메트릭도 드러낸다(이름 추측 금지)
        self.assertEqual(out["published_not_in_catalog"], ["SomeNewMetric"])

    def test_discovery_failure_is_not_treated_as_unpublished(self):
        cw = CloudWatchHarness(list_metrics_error=ClientError("AccessDenied", "no ListMetrics"))
        install(cw=cw)
        out = ec_tools.list_elasticache_published_metrics("valkey-prod-001")
        self.assertEqual(out["status"], "access_denied")
        self.assertEqual(out["discovered"], 0)
        self.assertNotIn("catalog_not_published", out)
        self.assertIn("오진", out["note_discovery"])

    def test_discovery_truncation_is_disclosed(self):
        many = [{"Metrics": [{"MetricName": "M%d" % i, "Dimensions": []} for i in range(10)]}]
        cw = CloudWatchHarness(list_metrics=many)
        install(cw=cw)
        out = ec_tools.list_elasticache_published_metrics("", 4)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["published_count"], 4)
        self.assertEqual(out["limit"], 4)


def _rg(members=2, with_node_id=True):
    node_members = []
    for i in range(members):
        m = {"CacheClusterId": "valkey-prod-00%d" % (i + 1),
             "CurrentRole": "primary" if i == 0 else "replica",
             "PreferredAvailabilityZone": "ap-northeast-2%s" % "abc"[i % 3],
             "ReadEndpoint": {"Address": "node%d.example" % i}}
        if with_node_id:
            m["CacheNodeId"] = "0001"
        node_members.append(m)
    return {"ReplicationGroupId": "rg-prod", "Status": "available",
            "Engine": "valkey", "CacheNodeType": "cache.r7g.large",
            "ClusterEnabled": False, "AutomaticFailover": "enabled", "MultiAZ": "enabled",
            "DataTiering": "disabled", "AtRestEncryptionEnabled": True,
            "TransitEncryptionEnabled": True,
            "LogDeliveryConfigurations": [{"LogType": "slow-log"}],
            "NodeGroups": [{"NodeGroupId": "0001",
                            "PrimaryEndpoint": {"Address": "primary.example"},
                            "NodeGroupMembers": node_members}]}


class ListClustersTest(unittest.TestCase):
    def test_replication_standalone_and_serverless_are_all_reported(self):
        ec = ElastiCacheHarness(
            replication_groups=[_rg()],
            cache_clusters=[{"CacheClusterId": "solo-001", "CacheClusterStatus": "available",
                             "Engine": "redis", "EngineVersion": "7.1.0",
                             "CacheNodeType": "cache.t4g.micro", "NumCacheNodes": 1,
                             "PreferredAvailabilityZone": "ap-northeast-2a"}],
            serverless=[{"ServerlessCacheName": "sl-cache", "Status": "available",
                         "Engine": "valkey", "MajorEngineVersion": "8"}])
        install(ec=ec)
        out = ec_tools.list_elasticache_clusters()
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["count"], 1)
        rg = out["clusters"][0]
        # [FullScan3x B4-S06] engine 과 노드타입은 분리된 채로 유지된다
        self.assertEqual(rg["engine"], "valkey")
        self.assertEqual(rg["cache_node_type"], "cache.r7g.large")
        self.assertEqual(rg["num_members"], 2)
        self.assertEqual(rg["automatic_failover"], "enabled")
        self.assertEqual(rg["log_delivery_configurations"], 1)
        self.assertEqual(out["cache_cluster_count"], 1)
        self.assertEqual(out["serverless_count"], 1)
        self.assertIn("CacheClusterId 차원 미발행", out["serverless_caches"][0]["metric_dimension"])

    def test_per_api_failure_does_not_discard_other_results(self):
        ec = ElastiCacheHarness(
            replication_groups=[_rg()],
            errors={"describe_cache_clusters": ClientError("AccessDenied", "no describe")},
            no_serverless_api=True)
        install(ec=ec)
        out = ec_tools.list_elasticache_clusters()
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["errors"]["describe_cache_clusters"]["status"], "access_denied")
        # botocore 가 낮아 서버리스 API 가 없는 경우도 '없음'이 아니라 오류로 남는다
        self.assertEqual(out["errors"]["describe_serverless_caches"]["status"], "error")

    def test_optional_sections_can_be_skipped(self):
        ec = ElastiCacheHarness(replication_groups=[_rg()])
        install(ec=ec)
        out = ec_tools.list_elasticache_clusters(include_standalone=False,
                                                 include_serverless=False)
        self.assertEqual(out["status"], "ok")
        self.assertNotIn("describe_cache_clusters", ec.calls)
        self.assertNotIn("describe_serverless_caches", ec.calls)


class NodeMetricsTest(unittest.TestCase):
    def test_all_nodes_get_full_metric_set_with_node_dimension(self):
        cw = CloudWatchHarness({"EngineCPUUtilization": [10.0, 80.0],
                                "ReplicationLag": [0.5, 2.5],
                                "CacheHits": [5.0, 5.0]})
        ec = ElastiCacheHarness(replication_groups=[_rg(members=2)])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 30)
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["roles"], {"primary": 1, "replica": 1})
        self.assertEqual(out["node_total"], 2)
        self.assertFalse(out["truncated_nodes"])
        for q in cw.queries:
            names = {d["Name"] for d in q["MetricStat"]["Metric"]["Dimensions"]}
            # R7-DIAG-013: 노드별 지표는 두 차원이 모두 필요하다
            self.assertEqual(names, {"CacheClusterId", "CacheNodeId"})
        node = out["nodes"][0]
        self.assertEqual(node["cache_node_id"], "0001")
        self.assertEqual(node["role"], "primary")
        self.assertEqual(node["availability_zone"], "ap-northeast-2a")
        self.assertEqual(node["node_group_id"], "0001")
        self.assertEqual(node["engine_cpu_avg"], 45.0)
        self.assertEqual(node["metrics"]["EngineCPUUtilization.Maximum"]["value"], 80.0)
        self.assertEqual(node["metrics"]["ReplicationLag"]["value"], 2.5)
        self.assertEqual(node["metrics"]["Evictions"]["status"], "no_data")
        self.assertEqual(node["status"], "ok")
        self.assertGreater(node["summary"]["ok"], 0)

    def test_node_missing_cpu_is_none_not_zero(self):
        cw = CloudWatchHarness({})
        ec = ElastiCacheHarness(replication_groups=[_rg(members=1)])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 30)
        node = out["nodes"][0]
        self.assertIsNone(node["engine_cpu_avg"])
        self.assertEqual(node["status"], "no_data")

    def test_node_without_cluster_id_is_not_queried(self):
        cw = CloudWatchHarness({})
        rg = _rg(members=1)
        rg["NodeGroups"][0]["NodeGroupMembers"][0].pop("CacheClusterId")
        ec = ElastiCacheHarness(replication_groups=[rg])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 30)
        self.assertEqual(out["nodes"][0]["status"], "unresolved_target")
        self.assertIsNone(out["nodes"][0]["engine_cpu_avg"])
        self.assertEqual(cw.queries, [])

    def test_node_cap_truncation_is_disclosed(self):
        cw = CloudWatchHarness({})
        ec = ElastiCacheHarness(replication_groups=[_rg(members=4)])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 30, "node_core", 2)
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["node_total"], 4)
        self.assertTrue(out["truncated_nodes"])
        self.assertEqual(out["status"], "partial")

    def test_optin_node_groups_add_host_and_allowance(self):
        cw = CloudWatchHarness({})
        ec = ElastiCacheHarness(replication_groups=[_rg(members=1)])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics(
            "rg-prod", 30, "node_core,node_network_allowance,node_host")
        keys = set(out["nodes"][0]["metrics"])
        self.assertIn("NetworkConntrackAllowanceExceeded", keys)
        self.assertIn("SwapUsage", keys)
        self.assertIn("FreeableMemory.Minimum", keys)

    def test_describe_failure_is_structured_error(self):
        ec = ElastiCacheHarness(
            errors={"describe_replication_groups": ClientError("AccessDenied", "nope")})
        install(cw=CloudWatchHarness({}), ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 30)
        self.assertEqual(out["status"], "access_denied")
        self.assertEqual(out["replication_group_id"], "rg-prod")

    def test_node_observation_window_present(self):
        cw = CloudWatchHarness({})
        ec = ElastiCacheHarness(replication_groups=[_rg(members=1)])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 10)
        self.assertEqual(out["observation"]["window_seconds"], 600)
        self.assertIn("원자적", out["observation"]["atomicity"])


class SourceGuardTest(unittest.TestCase):
    """수집기 코드가 지켜야 하는 정적 계약."""

    def test_no_get_metric_statistics_left(self):
        with open(_MODULE_PATH, encoding="utf-8") as fh:
            src = fh.read()
        # 메트릭 1건당 1회 호출 경로가 남아 있으면 비용·누락 문제가 재발한다
        self.assertNotIn("get_metric_statistics", src)
        self.assertIn("get_metric_data", src)

    def test_catalog_keys_are_unique(self):
        for group, entries in list(ec_tools.METRIC_GROUPS.items()) + \
                list(ec_tools._NODE_GROUPS.items()):
            keys = [k for k, _n, _u, _s in entries]
            self.assertEqual(len(keys), len(set(keys)), group)
            for key, metric_name, unit, stat in entries:
                self.assertIn(stat, ("Average", "Sum", "Maximum", "Minimum", "SampleCount"),
                              key)
                self.assertTrue(unit, key)
                self.assertTrue(key == metric_name or key.startswith(metric_name + "."), key)


if __name__ == "__main__":
    unittest.main(verbosity=2)
