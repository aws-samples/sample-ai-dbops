# -*- coding: utf-8 -*-
"""ElastiCache 수집기 정합성(적대적) 오프라인 테스트 — COMPLETENESS-CORRECTION-2026-10-25

test_completeness_Valkey_Redis.py 는 "빠진 메트릭을 채웠는가"를 고정한다. 이 파일은
그 위에서 "채운 값이 거짓말하지 않는가"를 고정한다. 실제 AWS 를 호출하지 않는다.

여기서 고정하는 사실(각 테스트가 하나의 오진 시나리오에 대응한다)
  1) 페이지네이션/토큰 루프가 무한하지 않고, 끊긴 사실이 결과에 남는다.
  2) StatusCode 를 전부 해석한다 — PartialData/Forbidden/알 수 없는 코드를 성공으로
     흘려보내지 않는다.
  3) 수치가 아닌 값(bool/NaN/Inf/문자열)을 0 이나 1 로 환산하지 않는다.
  4) 같은 타임스탬프를 두 번 세지 않는다(Sum 과대평가 금지).
  5) 파생값(적중률)은 원천이 부분이면 ok 로 승격되지 않는다.
  6) 허용량 합계는 '사건 수'가 아니라고 명시한다.
  7) 상위 status 는 하위 오류/권한거부를 물려받는다.
  8) 노드 지표를 CacheClusterId 단독으로 조회해 결측으로 오진하지 않는다.
  9) 노드 차원 값을 추측("0001")하지 않는다.
 10) ListMetrics 부재/실패를 '미발행 확정'으로 쓰지 않고, 부분 발견을 보존한다.
 11) botocore 호출이 무기한 매달리지 않도록 타임아웃/재시도가 고정돼 있다.
"""
import datetime as _dt
import importlib.util
import math
import os
import sys
import types
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_TOOLS = os.path.join(os.path.dirname(_HERE), "tools")
_MODULE_PATH = os.path.join(_TOOLS, "elasticache_diagnostic_tools.py")

if "strands" not in sys.modules:  # 런타임 전용 의존성 — 데코레이터만 통과시킨다.
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub

_spec = importlib.util.spec_from_file_location("elasticache_tools_integrity", _MODULE_PATH)
ec_tools = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ec_tools)


class ClientError(Exception):
    """botocore.exceptions.ClientError 대역."""

    def __init__(self, code, message="denied"):
        super().__init__("%s: %s" % (code, message))
        self.response = {"Error": {"Code": code, "Message": message}}


def _stamps(count, start_minute=0):
    base = _dt.datetime(2026, 10, 25, 0, 0, tzinfo=_dt.timezone.utc)
    return [base + _dt.timedelta(minutes=start_minute + i) for i in range(count)]


class CloudWatchStub:
    """GetMetricData / ListMetrics 대역 — StatusCode·타임스탬프·토큰 동작을 주입한다."""

    def __init__(self, values=None, stamps=None, status=None, messages=None,
                 paging_mode=None, list_pages=None, list_error=None,
                 response_messages=None):
        self.values = values or {}
        self.stamps = stamps or {}
        self.status = status or {}
        self.messages = messages or {}
        self.response_messages = response_messages or []
        self.paging_mode = paging_mode          # None | "infinite" | "repeat"
        self.list_pages = list_pages
        self.list_error = list_error
        self.calls = 0
        self.list_calls = 0
        self.queries = []
        self.tokens_sent = []

    def get_paginator(self, name):
        assert name == "list_metrics", name
        outer = self

        class Paginator:
            def paginate(self, **kwargs):
                if outer.list_error:
                    raise outer.list_error
                outer.list_calls += 1
                for page in (outer.list_pages or [{"Metrics": []}]):
                    yield page

        return Paginator()

    def get_metric_data(self, **kwargs):
        self.calls += 1
        self.tokens_sent.append(kwargs.get("NextToken"))
        queries = kwargs["MetricDataQueries"]
        assert len(queries) <= ec_tools._MAX_QUERIES_PER_CALL, "쿼리 상한 초과"
        self.queries.extend(queries)
        results = []
        for q in queries:
            metric = q["MetricStat"]["Metric"]["MetricName"]
            item = {"Id": q["Id"], "StatusCode": self.status.get(metric, "Complete"),
                    "Values": list(self.values.get(metric, []))}
            if metric in self.stamps:
                item["Timestamps"] = list(self.stamps[metric])
            if metric in self.messages:
                item["Messages"] = [{"Value": self.messages[metric]}]
            results.append(item)
        resp = {"MetricDataResults": results}
        if self.response_messages:
            resp["Messages"] = [{"Value": m} for m in self.response_messages]
        if self.paging_mode == "infinite":
            resp["NextToken"] = "page-%d" % self.calls
        elif self.paging_mode == "repeat":
            resp["NextToken"] = "same-token"
        return resp


class ElastiCacheStub:
    """Describe* 대역 — 페이지/토큰/노드정보 유무를 주입한다."""

    def __init__(self, rg=None, rg_pages=None, cc_pages=None, node_pages=None,
                 serverless_pages=None, serverless_mode=None, errors=None):
        self.rg = rg or {}
        self.rg_pages = rg_pages
        self.cc_pages = cc_pages
        self.node_pages = node_pages            # describe_cache_clusters(ShowCacheNodeInfo)
        self.serverless_pages = serverless_pages or [{"ServerlessCaches": []}]
        self.serverless_mode = serverless_mode  # None | "repeat" | "many"
        self.errors = errors or {}
        self.calls = []
        self.node_lookup_kwargs = []
        self.serverless_calls = 0

    def get_paginator(self, name):
        self.calls.append(name)
        outer = self

        class Paginator:
            def paginate(self, **kwargs):
                if name in outer.errors:
                    raise outer.errors[name]
                if name == "describe_replication_groups":
                    for page in (outer.rg_pages or [{"ReplicationGroups": []}]):
                        yield page
                elif name == "describe_cache_clusters":
                    if "CacheClusterId" in kwargs or "ShowCacheNodeInfo" in kwargs:
                        outer.node_lookup_kwargs.append(dict(kwargs))
                        for page in (outer.node_pages or [{"CacheClusters": []}]):
                            yield page
                    else:
                        for page in (outer.cc_pages or [{"CacheClusters": []}]):
                            yield page
                else:
                    raise AssertionError("unexpected paginator: %s" % name)

        return Paginator()

    def describe_replication_groups(self, **kwargs):
        self.calls.append("describe_replication_groups:direct")
        if "describe_replication_groups" in self.errors:
            raise self.errors["describe_replication_groups"]
        return {"ReplicationGroups": [self.rg]}

    def describe_serverless_caches(self, **kwargs):
        self.serverless_calls += 1
        self.calls.append("describe_serverless_caches")
        if "describe_serverless_caches" in self.errors:
            raise self.errors["describe_serverless_caches"]
        if self.serverless_mode == "repeat":
            return {"ServerlessCaches": [{"ServerlessCacheName": "sls-1"}],
                    "NextToken": "same-token"}
        if self.serverless_mode == "many":
            return {"ServerlessCaches": [{"ServerlessCacheName": "sls-%d" % self.serverless_calls}],
                    "NextToken": "page-%d" % self.serverless_calls}
        return self.serverless_pages[0]


def install(cw=None, ec=None):
    if cw is not None:
        ec_tools._get_cw_client = lambda: cw
    if ec is not None:
        ec_tools._get_ec_client = lambda: ec


def rg_doc(members, cluster_ids=None, node_ids=None):
    """NodeGroupMembers 를 세밀하게 구성한다(CacheNodeId 유무 포함)."""
    out = []
    for i in range(members):
        member = {"CacheClusterId": (cluster_ids or ["node-%d" % (i + 1)] * members)[i],
                  "CurrentRole": "primary" if i == 0 else "replica",
                  "PreferredAvailabilityZone": "ap-northeast-2a"}
        node_id = (node_ids or [None] * members)[i]
        if node_id is not None:
            member["CacheNodeId"] = node_id
        out.append(member)
    return {"ReplicationGroupId": "rg-prod", "Status": "available", "Engine": "valkey",
            "NodeGroups": [{"NodeGroupId": "0001", "NodeGroupMembers": out}]}


class BotoConfigTest(unittest.TestCase):
    """무기한 대기/과다 재시도는 진단 호출을 영구 정지시킨다."""

    def test_timeouts_and_retries_are_bounded(self):
        cfg = ec_tools._boto_config()
        self.assertEqual(cfg.connect_timeout, ec_tools._CONNECT_TIMEOUT_SECONDS)
        self.assertEqual(cfg.read_timeout, ec_tools._READ_TIMEOUT_SECONDS)
        self.assertEqual(cfg.retries["max_attempts"], ec_tools._MAX_ATTEMPTS)
        self.assertEqual(cfg.retries["mode"], "standard")
        self.assertLessEqual(ec_tools._READ_TIMEOUT_SECONDS, 60)


class NumericGuardTest(unittest.TestCase):
    """bool/NaN/Inf/문자열을 수치로 받아들이면 Sum/Average 가 조용히 오염된다."""

    def test_non_numeric_values_are_rejected_not_coerced(self):
        for bad in (True, False, float("nan"), float("inf"), float("-inf"), "5", None, [1]):
            self.assertIsNone(ec_tools._numeric(bad), bad)
        self.assertEqual(ec_tools._numeric(3), 3.0)
        self.assertEqual(ec_tools._numeric(2.5), 2.5)

    def test_all_invalid_values_report_invalid_data_not_zero(self):
        cw = CloudWatchStub(values={"CPUUtilization": [True, float("nan"), "7"]},
                            stamps={"CPUUtilization": _stamps(3)})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30,
                                                          "core", resolve_dimensions=False)
        entry = out["metrics"]["CPUUtilization"]
        self.assertEqual(entry["status"], "invalid_data")
        self.assertIsNone(entry["value"])
        self.assertEqual(entry["invalid_values"], 3)
        # 상위 status 는 무효 데이터를 성공으로 보고하지 않는다.
        self.assertEqual(out["status"], "error")

    def test_bool_value_does_not_become_one(self):
        cw = CloudWatchStub(values={"Evictions": [True, 2.0]},
                            stamps={"Evictions": _stamps(2)})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 2,
                                                          "core", resolve_dimensions=False)
        entry = out["metrics"]["Evictions"]
        self.assertEqual(entry["value"], 2.0)      # True 가 1 로 더해지지 않았다
        self.assertEqual(entry["invalid_values"], 1)
        self.assertIn("invalid_values_dropped", entry["partial_reasons"])


class DuplicateTimestampTest(unittest.TestCase):
    """같은 데이터포인트를 두 번 더하면 Sum 이 실제보다 크게 보고된다."""

    def test_duplicate_timestamps_counted_once(self):
        stamps = _stamps(2)
        cw = CloudWatchStub(values={"Evictions": [5.0, 5.0, 7.0]},
                            stamps={"Evictions": [stamps[0], stamps[0], stamps[1]]})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 2,
                                                          "core", resolve_dimensions=False)
        entry = out["metrics"]["Evictions"]
        self.assertEqual(entry["value"], 12.0)     # 17.0 이면 중복 계상
        self.assertEqual(entry["duplicate_timestamps_dropped"], 1)
        self.assertEqual(entry["unique_timestamps"], 2)
        self.assertEqual(entry["datapoints"], 2)

    def test_misaligned_timestamps_are_disclosed(self):
        cw = CloudWatchStub(values={"Evictions": [1.0, 2.0, 3.0]},
                            stamps={"Evictions": _stamps(2)})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 3,
                                                          "core", resolve_dimensions=False)
        entry = out["metrics"]["Evictions"]
        self.assertIn("timestamps_unaligned", entry["partial_reasons"])
        self.assertEqual(entry["unstamped_values"], 1)
        self.assertEqual(entry["dedupe"], "unavailable_for_unstamped_values")

    def test_unstamped_values_are_not_silently_deduped(self):
        cw = CloudWatchStub(values={"Evictions": [5.0, 5.0]})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 2,
                                                          "core", resolve_dimensions=False)
        entry = out["metrics"]["Evictions"]
        self.assertEqual(entry["value"], 10.0)
        self.assertEqual(entry["unstamped_values"], 2)


class StatusCodeTest(unittest.TestCase):
    """StatusCode 를 무시하면 권한거부/불완전/내부오류가 '정상 값'으로 흐른다."""

    def test_partial_data_is_marked_partial_not_ok(self):
        cw = CloudWatchStub(values={"CacheHits": [5.0]}, stamps={"CacheHits": _stamps(1)},
                            status={"CacheHits": "PartialData"})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 1,
                                                          "core", resolve_dimensions=False)
        entry = out["metrics"]["CacheHits"]
        self.assertTrue(entry["partial"])
        self.assertIn("cloudwatch_partial_data", entry["partial_reasons"])
        self.assertEqual(entry["status_codes"], ["PartialData"])
        self.assertEqual(out["coverage"]["status"], "partial")

    def test_forbidden_status_code_is_access_denied_not_no_data(self):
        cw = CloudWatchStub(values={"CPUUtilization": []},
                            status={"CPUUtilization": "Forbidden"},
                            messages={"CPUUtilization": "no cloudwatch:GetMetricData"})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30,
                                                          "core", resolve_dimensions=False)
        entry = out["metrics"]["CPUUtilization"]
        self.assertEqual(entry["status"], "access_denied")
        self.assertIsNone(entry["value"])
        self.assertIn("권한", entry["note"])
        # 한 항목이라도 권한거부면 상위를 ok 로 보고하지 않는다.
        self.assertEqual(out["status"], "access_denied")

    def test_unknown_status_code_is_error(self):
        cw = CloudWatchStub(values={"CPUUtilization": [10.0]},
                            stamps={"CPUUtilization": _stamps(1)},
                            status={"CPUUtilization": "SomethingNew"})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 1,
                                                          "core", resolve_dimensions=False)
        self.assertEqual(out["metrics"]["CPUUtilization"]["status"], "error")
        self.assertEqual(out["status"], "error")

    def test_response_level_messages_are_preserved(self):
        cw = CloudWatchStub(response_messages=["Too many datapoints requested"])
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30,
                                                          "core", resolve_dimensions=False)
        self.assertIn("Too many datapoints requested", out["fetch_limits"]["warnings"])


class PaginationBoundTest(unittest.TestCase):
    """NextToken 루프가 끝나지 않으면 진단 호출 자체가 멈추지 않는다."""

    def test_infinite_next_token_is_bounded_and_disclosed(self):
        cw = CloudWatchStub(values={"CPUUtilization": []}, paging_mode="infinite")
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30,
                                                          "core", resolve_dimensions=False)
        self.assertLessEqual(cw.calls, ec_tools._MAX_API_CALLS_PER_FETCH)
        self.assertTrue(out["fetch_limits"]["page_limit_reached"]
                        or out["fetch_limits"]["api_budget_exhausted"])
        self.assertEqual(out["status"], "partial")
        self.assertTrue(out["metrics"]["CPUUtilization"]["truncated"])

    def test_non_advancing_token_breaks_the_loop(self):
        cw = CloudWatchStub(values={"CPUUtilization": []}, paging_mode="repeat")
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30,
                                                          "core", resolve_dimensions=False)
        self.assertTrue(out["fetch_limits"]["token_not_advancing"])
        self.assertLessEqual(cw.calls, 3)
        self.assertEqual(out["status"], "partial")

    def test_api_call_count_is_reported_and_capped(self):
        cw = CloudWatchStub()
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "all",
                                                          resolve_dimensions=False)
        cost = out["cost"]
        self.assertEqual(cost["api_calls"], cw.calls)
        self.assertEqual(cost["api_call_limit_per_fetch"], ec_tools._MAX_API_CALLS_PER_FETCH)
        self.assertLessEqual(cost["api_calls"], ec_tools._MAX_API_CALLS_PER_FETCH)
        self.assertEqual(cost["total_api_calls"], cost["api_calls"] + cost["discovery_api_calls"])


class DerivedValueTest(unittest.TestCase):
    """파생값은 원천보다 더 확실해질 수 없다."""

    def test_hit_ratio_is_ok_when_sources_are_complete(self):
        cw = CloudWatchStub(values={"CacheHits": [5.0], "CacheMisses": [5.0]},
                            stamps={"CacheHits": _stamps(1), "CacheMisses": _stamps(1)})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 1,
                                                          "core", resolve_dimensions=False)
        ratio = out["metrics"]["CacheHitRatio"]
        self.assertEqual(ratio["value"], 50.0)
        self.assertEqual(ratio["status"], "ok")
        self.assertFalse(ratio["partial"])

    def test_hit_ratio_is_not_promoted_when_a_source_is_partial(self):
        cw = CloudWatchStub(values={"CacheHits": [5.0], "CacheMisses": [5.0]},
                            stamps={"CacheHits": _stamps(1), "CacheMisses": _stamps(1)},
                            status={"CacheHits": "PartialData"})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 1,
                                                          "core", resolve_dimensions=False)
        ratio = out["metrics"]["CacheHitRatio"]
        self.assertEqual(ratio["status"], "partial")
        self.assertTrue(ratio["partial"])
        self.assertTrue(ratio["basis"]["CacheHits"]["partial"])
        self.assertFalse(ratio["basis"]["CacheMisses"]["partial"])
        self.assertIn("편향", ratio["note"])
        self.assertEqual(out["status"], "partial")

    def test_hit_ratio_stays_unavailable_when_a_source_is_invalid(self):
        cw = CloudWatchStub(values={"CacheHits": [True], "CacheMisses": [5.0]},
                            stamps={"CacheHits": _stamps(1), "CacheMisses": _stamps(1)})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 1,
                                                          "core", resolve_dimensions=False)
        ratio = out["metrics"]["CacheHitRatio"]
        self.assertEqual(ratio["status"], "unavailable")
        self.assertIsNone(ratio["value"])
        self.assertEqual(ratio["missing"], ["CacheHits"])

    def test_allowance_rollup_is_not_an_incident_count(self):
        cw = CloudWatchStub(
            values={"NetworkBandwidthOutAllowanceExceeded": [2.0],
                    "NetworkConntrackAllowanceExceeded": [4.0]},
            stamps={"NetworkBandwidthOutAllowanceExceeded": _stamps(1),
                    "NetworkConntrackAllowanceExceeded": _stamps(1)})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics(
            "valkey-prod-001", 1, "network_allowance", resolve_dimensions=False)
        roll = out["metrics"]["NetworkAllowanceExceededTotal"]
        self.assertEqual(roll["value"], 6.0)
        self.assertTrue(roll["not_unique_incident_count"])
        self.assertEqual(roll["measure"], "sum_of_counter_datapoint_sums")
        self.assertEqual(roll["per_metric"]["NetworkConntrackAllowanceExceeded"], 4.0)
        self.assertEqual(roll["exceeded_metrics"],
                         ["NetworkBandwidthOutAllowanceExceeded",
                          "NetworkConntrackAllowanceExceeded"])
        self.assertIn("NetworkBandwidthInAllowanceExceeded", roll["missing"])
        self.assertTrue(roll["lower_bound"])
        self.assertEqual(roll["status"], "partial")
        self.assertIn("과대평가", roll["interpretation"])

    def test_allowance_rollup_marks_partial_sources(self):
        keys = [k for k, _n, _u, _s in ec_tools._NETWORK_ALLOWANCE]
        cw = CloudWatchStub(values={k: [1.0] for k in keys},
                            stamps={k: _stamps(1) for k in keys},
                            status={keys[0]: "PartialData"})
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics(
            "valkey-prod-001", 1, "network_allowance", resolve_dimensions=False)
        roll = out["metrics"]["NetworkAllowanceExceededTotal"]
        self.assertEqual(roll["missing"], [])
        self.assertEqual(roll["partial_sources"], [keys[0]])
        self.assertEqual(roll["status"], "partial")
        self.assertTrue(roll["lower_bound"])


class DimensionResolutionTest(unittest.TestCase):
    """CacheClusterId 단독 조회는 노드 차원 지표를 '결측'으로 오진한다."""

    NODE_ONLY_PAGES = [{"Metrics": [
        {"MetricName": "CPUUtilization",
         "Dimensions": [{"Name": "CacheClusterId", "Value": "valkey-prod-001"},
                        {"Name": "CacheNodeId", "Value": "0001"}]},
        {"MetricName": "CacheHits",
         "Dimensions": [{"Name": "CacheClusterId", "Value": "valkey-prod-001"}]},
    ]}]

    def test_node_only_metric_is_deferred_not_queried_as_cluster(self):
        cw = CloudWatchStub(list_pages=self.NODE_ONLY_PAGES)
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "core")
        entry = out["metrics"]["CPUUtilization"]
        self.assertEqual(entry["status"], "requires_node_dimension")
        self.assertIsNone(entry["value"])
        self.assertIn(["CacheClusterId", "CacheNodeId"], entry["observed_dimension_sets"])
        queried = {q["MetricStat"]["Metric"]["MetricName"] for q in cw.queries}
        self.assertNotIn("CPUUtilization", queried)      # 없는 조합을 조회하지 않았다
        self.assertIn("CacheHits", queried)
        res = out["dimension_resolution"]
        self.assertTrue(res["exact_dimensions_used"])
        self.assertIn("CPUUtilization", res["deferred_to_node_tool"])
        self.assertEqual(out["status"], "partial")

    def test_discovery_failure_does_not_claim_exact_dimensions(self):
        cw = CloudWatchStub(list_error=ClientError("AccessDenied", "no ListMetrics"))
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "core")
        res = out["dimension_resolution"]
        self.assertEqual(res["status"], "access_denied")
        self.assertFalse(res["exact_dimensions_used"])
        self.assertIn("주장하지 않는다", res["note"])
        self.assertTrue(res["unverified_metrics"] == [] or isinstance(res["unverified_metrics"], list))
        # 확인 실패가 조회 포기로 이어지면 안 된다(카탈로그 기본 차원으로 계속 조회한다).
        self.assertGreater(len(cw.queries), 0)

    def test_unverified_metrics_are_listed_when_target_publishes_nothing_for_them(self):
        cw = CloudWatchStub(list_pages=self.NODE_ONLY_PAGES)
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "core")
        # ListMetrics 에 전혀 없던 지표는 '미발행 확정'이 아니라 '미검증'으로 남는다.
        self.assertIn("Evictions", out["dimension_resolution"]["unverified_metrics"])
        queried = {q["MetricStat"]["Metric"]["MetricName"] for q in cw.queries}
        self.assertIn("Evictions", queried)

    def test_resolution_can_be_disabled_without_claiming_exactness(self):
        cw = CloudWatchStub()
        install(cw=cw, ec=ElastiCacheStub())
        out = ec_tools.get_elasticache_cloudwatch_metrics("valkey-prod-001", 30, "core",
                                                          resolve_dimensions=False)
        self.assertFalse(out["dimension_resolution"]["exact_dimensions_used"])
        self.assertEqual(out["cost"]["discovery_api_calls"], 0)
        self.assertEqual(cw.list_calls, 0)


class NodeDimensionTest(unittest.TestCase):
    """존재하지 않는 노드 차원으로 조회하면 CloudWatch 는 '데이터 없음'을 돌려준다."""

    def test_missing_node_id_is_resolved_from_metadata(self):
        cw = CloudWatchStub(values={"EngineCPUUtilization": [10.0]},
                            stamps={"EngineCPUUtilization": _stamps(1)})
        ec = ElastiCacheStub(
            rg=rg_doc(1, cluster_ids=["node-1"], node_ids=[None]),
            node_pages=[{"CacheClusters": [{"CacheClusterId": "node-1",
                                            "CacheNodes": [{"CacheNodeId": "0003"}]}]}])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 1)
        row = out["nodes"][0]
        self.assertEqual(row["cache_node_id"], "0003")
        self.assertEqual(row["node_id_source"], "describe_cache_clusters")
        self.assertTrue(ec.node_lookup_kwargs[0]["ShowCacheNodeInfo"])
        dims = {d["Name"]: d["Value"]
                for d in cw.queries[0]["MetricStat"]["Metric"]["Dimensions"]}
        self.assertEqual(dims, {"CacheClusterId": "node-1", "CacheNodeId": "0003"})
        self.assertGreater(out["cost"]["node_lookup_api_calls"], 0)

    def test_unresolvable_node_id_is_not_guessed(self):
        cw = CloudWatchStub()
        ec = ElastiCacheStub(rg=rg_doc(1, cluster_ids=["node-1"], node_ids=[None]),
                             node_pages=[{"CacheClusters": []}])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 30)
        row = out["nodes"][0]
        self.assertEqual(row["status"], "unresolved_node_dimension")
        self.assertIsNone(row["cache_node_id"])
        self.assertIsNone(row["engine_cpu_avg"])
        self.assertIn("추측", row["note"])
        self.assertEqual(cw.queries, [])             # 추측 조회 금지
        self.assertFalse(out["node_dimension_resolution"]["guessed_defaults"])
        self.assertEqual(out["node_dimension_resolution"]["unresolved_node_dimension"],
                         ["node-1"])
        self.assertEqual(out["status"], "partial")

    def test_node_lookup_failure_is_inherited_not_silent(self):
        cw = CloudWatchStub()
        ec = ElastiCacheStub(rg=rg_doc(1, cluster_ids=["node-1"], node_ids=[None]),
                             errors={"describe_cache_clusters":
                                     ClientError("AccessDenied", "no DescribeCacheClusters")})
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 30)
        row = out["nodes"][0]
        self.assertEqual(row["status"], "unresolved_node_dimension")
        self.assertEqual(row["node_id_source"], "lookup_failed")
        self.assertEqual(out["node_dimension_resolution"]["status"], "access_denied")
        self.assertEqual(cw.queries, [])

    def test_multiple_node_ids_expand_into_separate_rows(self):
        cw = CloudWatchStub(values={"EngineCPUUtilization": [10.0]},
                            stamps={"EngineCPUUtilization": _stamps(1)})
        ec = ElastiCacheStub(
            rg=rg_doc(1, cluster_ids=["mc-1"], node_ids=[None]),
            node_pages=[{"CacheClusters": [{"CacheClusterId": "mc-1",
                                            "CacheNodes": [{"CacheNodeId": "0001"},
                                                           {"CacheNodeId": "0002"}]}]}])
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 1)
        self.assertEqual(out["count"], 2)
        self.assertEqual([r["cache_node_id"] for r in out["nodes"]], ["0001", "0002"])
        self.assertTrue(all(r["expanded_from_metadata"] for r in out["nodes"]))

    def test_query_keys_include_node_id(self):
        captured = {}
        real_fetch = ec_tools._fetch

        def spy(cw, queries, start, end, unit_by_key=None):
            captured["keys"] = [q[0] for q in queries]
            return real_fetch(cw, queries, start, end, unit_by_key)

        ec_tools._fetch = spy
        try:
            cw = CloudWatchStub(values={"EngineCPUUtilization": [10.0]},
                                stamps={"EngineCPUUtilization": _stamps(1)})
            ec = ElastiCacheStub(rg=rg_doc(2, cluster_ids=["shared", "shared"],
                                           node_ids=["0001", "0002"]))
            install(cw=cw, ec=ec)
            out = ec_tools.get_elasticache_node_metrics("rg-prod", 1)
        finally:
            ec_tools._fetch = real_fetch
        keys = captured["keys"]
        # 같은 CacheClusterId 의 다른 노드가 같은 키를 쓰면 결과가 서로 덮인다.
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(k.split("|")[1] in ("0001", "0002") for k in keys))
        self.assertEqual(out["count"], 2)
        for row in out["nodes"]:
            self.assertEqual(row["metrics"]["EngineCPUUtilization"]["value"], 10.0)

    def test_node_level_access_denied_is_inherited_by_top_status(self):
        cw = CloudWatchStub(values={"EngineCPUUtilization": []},
                            status={"EngineCPUUtilization": "Forbidden"})
        ec = ElastiCacheStub(rg=rg_doc(1, cluster_ids=["node-1"], node_ids=["0001"]))
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 30)
        self.assertEqual(out["nodes"][0]["status"], "access_denied")
        self.assertEqual(out["status"], "access_denied")

    def test_node_coverage_is_separate_from_status(self):
        cw = CloudWatchStub(values={"EngineCPUUtilization": [10.0]},
                            stamps={"EngineCPUUtilization": _stamps(1)},
                            status={"EngineCPUUtilization": "PartialData"})
        ec = ElastiCacheStub(rg=rg_doc(1, cluster_ids=["node-1"], node_ids=["0001"]))
        install(cw=cw, ec=ec)
        out = ec_tools.get_elasticache_node_metrics("rg-prod", 1)
        row = out["nodes"][0]
        self.assertEqual(row["coverage"]["status"], "partial")
        self.assertIn("cloudwatch_partial_data", row["coverage"]["reasons"])
        self.assertEqual(row["data_status"], "has_data")
        self.assertEqual(row["status"], "ok")


class ListDiscoveryBoundTest(unittest.TestCase):
    """목록/발행 탐색의 상한과 '부재 ≠ 미발행' 해석을 고정한다."""

    def test_item_cap_breaks_outer_page_loop(self):
        page = {"ReplicationGroups": [
            {"ReplicationGroupId": "rg-%03d" % i, "Status": "available"}
            for i in range(ec_tools._MAX_LIST_ITEMS + 10)]}
        ec = ElastiCacheStub(rg_pages=[page, page, page])
        install(cw=CloudWatchStub(), ec=ec)
        out = ec_tools.list_elasticache_clusters(include_standalone=False,
                                                 include_serverless=False)
        self.assertEqual(out["count"], ec_tools._MAX_LIST_ITEMS)
        self.assertTrue(out["truncated"]["replication_groups"])
        # 상한에 걸린 뒤 다음 페이지를 더 긁으면 결과는 안 늘고 API 만 쓴다.
        self.assertEqual(out["pages_scanned"]["describe_replication_groups"], 1)
        self.assertEqual(out["status"], "partial")

    def test_page_ceiling_is_enforced_per_api(self):
        pages = [{"ReplicationGroups": [{"ReplicationGroupId": "rg-%d" % i,
                                         "Status": "available"}]}
                 for i in range(ec_tools._MAX_PAGES_PER_LIST + 5)]
        ec = ElastiCacheStub(rg_pages=pages)
        install(cw=CloudWatchStub(), ec=ec)
        out = ec_tools.list_elasticache_clusters(include_standalone=False,
                                                 include_serverless=False)
        self.assertEqual(out["pages_scanned"]["describe_replication_groups"],
                         ec_tools._MAX_PAGES_PER_LIST)
        self.assertTrue(out["truncated"]["replication_groups_pages"])

    def test_serverless_non_advancing_token_is_bounded(self):
        ec = ElastiCacheStub(serverless_mode="repeat")
        install(cw=CloudWatchStub(), ec=ec)
        out = ec_tools.list_elasticache_clusters(include_standalone=False)
        self.assertTrue(out["truncated"]["serverless_token_not_advancing"])
        self.assertLessEqual(ec.serverless_calls, 3)

    def test_serverless_page_ceiling_is_bounded(self):
        ec = ElastiCacheStub(serverless_mode="many")
        install(cw=CloudWatchStub(), ec=ec)
        out = ec_tools.list_elasticache_clusters(include_standalone=False)
        self.assertEqual(ec.serverless_calls, ec_tools._MAX_PAGES_PER_LIST)
        self.assertTrue(out["truncated"]["serverless_caches_pages"])

    def test_all_apis_denied_with_nothing_collected_is_access_denied(self):
        ec = ElastiCacheStub(errors={
            "describe_replication_groups": ClientError("AccessDenied"),
            "describe_cache_clusters": ClientError("AccessDenied"),
            "describe_serverless_caches": ClientError("AccessDenied")})
        install(cw=CloudWatchStub(), ec=ec)
        out = ec_tools.list_elasticache_clusters()
        self.assertEqual(out["status"], "access_denied")

    def test_partial_denial_keeps_partial_not_access_denied(self):
        ec = ElastiCacheStub(
            rg_pages=[{"ReplicationGroups": [{"ReplicationGroupId": "rg-1",
                                              "Status": "available"}]}],
            errors={"describe_serverless_caches": ClientError("AccessDenied")})
        install(cw=CloudWatchStub(), ec=ec)
        out = ec_tools.list_elasticache_clusters(include_standalone=False)
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["count"], 1)

    def test_list_metrics_absence_is_named_not_observed(self):
        pages = [{"Metrics": [{"MetricName": "CPUUtilization",
                               "Dimensions": [{"Name": "CacheClusterId", "Value": "n1"}]}]}]
        install(cw=CloudWatchStub(list_pages=pages))
        out = ec_tools.list_elasticache_published_metrics("valkey-prod-001")
        self.assertNotIn("catalog_not_published", out)
        self.assertIn("Evictions", out["catalog_not_observed"])
        self.assertIn("미발행 확정", out["absence_interpretation"])

    def test_discovery_page_ceiling_marks_absence_list_unreliable(self):
        pages = [{"Metrics": [{"MetricName": "M%d" % i,
                               "Dimensions": [{"Name": "CacheClusterId", "Value": "n1"}]}]}
                 for i in range(ec_tools._MAX_PAGES_PER_LIST + 5)]
        install(cw=CloudWatchStub(list_pages=pages))
        out = ec_tools.list_elasticache_published_metrics("valkey-prod-001")
        self.assertEqual(out["pages_scanned"], ec_tools._MAX_PAGES_PER_LIST)
        self.assertTrue(out["page_limit_reached"])
        self.assertTrue(out["truncated"])
        self.assertEqual(out["status"], "partial")
        self.assertIn("불완전", out["absence_warning"])

    def test_discovery_failure_preserves_partial_findings(self):
        class FailingStub(CloudWatchStub):
            def get_paginator(self, name):
                outer = self

                class Paginator:
                    def paginate(self, **kwargs):
                        outer.list_calls += 1
                        yield {"Metrics": [{"MetricName": "CPUUtilization",
                                            "Dimensions": [{"Name": "CacheClusterId",
                                                            "Value": "n1"}]}]}
                        raise ClientError("ThrottlingException", "slow down")

                return Paginator()

        install(cw=FailingStub())
        out = ec_tools.list_elasticache_published_metrics("valkey-prod-001")
        self.assertEqual(out["discovered"], 1)                # 발견분을 버리지 않았다
        self.assertEqual(out["published_count"], 1)
        self.assertIn("CPUUtilization", out["published_metrics"])
        self.assertTrue(out["partial_discovery"])
        self.assertNotIn("catalog_not_observed", out)         # 실패 시 부재 목록을 만들지 않는다
        self.assertIn("오진", out["note_discovery"])
        self.assertEqual(out["status"], "error")


class SourceContractTest(unittest.TestCase):
    """소스에 남아선 안 되는 패턴."""

    def setUp(self):
        with open(_MODULE_PATH, encoding="utf-8") as fh:
            self.src = fh.read()

    def test_no_guessed_node_id_default(self):
        self.assertNotIn('member.get("CacheNodeId", "0001")', self.src)
        self.assertNotIn('or "0001"', self.src)

    def test_no_unbounded_while_true_without_caps(self):
        self.assertIn("_MAX_PAGES_PER_CHUNK", self.src)
        self.assertIn("_MAX_API_CALLS_PER_FETCH", self.src)
        self.assertIn("_MAX_PAGES_PER_LIST", self.src)

    def test_clients_use_bounded_config(self):
        self.assertEqual(self.src.count("config=_boto_config()"), 2)

    def test_no_get_metric_statistics_left(self):
        self.assertNotIn("get_metric_statistics", self.src)

    def test_catalog_absence_key_is_not_named_not_published(self):
        self.assertNotIn('"catalog_not_published"', self.src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
