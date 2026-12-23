"""ElastiCache 계약 복구 전용 오프라인 mock 검증 (2026-11-05 재개).

AWS 를 호출하지 않는다 — 클라이언트 팩토리를 전부 대역으로 바꾸고, 호출해서는 안 되는
경로에서 클라이언트를 만들면 즉시 실패한다. registry_manifest.json 이 선언한 ElastiCache
3개 도구의 인자 bind 와, GetMetricData 일괄 조회의 유한 상한(배치·그룹·노드·페이지)과
권한 실패의 부분 보고를 고정한다.

고정하는 계약:
  - manifest 선언 파라미터가 전부 키워드로 bind 되고 **kwargs 흡수자가 없다
  - 기본 조회가 늘어난 것은 '지표를 더 긁는' 게 아니라 상한이 있는 읽기 설계다:
    쿼리 묶음 100/호출, 총 400, 노드 30, 청크당 페이지 8, 호출 예산 40, 목록 200/페이지 20
  - 상한에 걸리면 조용히 멈추지 않고 truncated/page_limit_reached 로 공시한다
  - 한 API 권한 실패가 다른 결과를 버리지 않는다(partial), 전부 실패일 때만 access_denied
  - 결측은 0 이 아니라 no_data, 권한 거부는 access_denied, 비수치는 invalid_data 로 구분
  - 노드 차원 값은 메타데이터로만 확정하고 추측하지 않는다
  - botocore 기본 타임아웃을 쓰지 않는다
"""

import importlib.util
import inspect
import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT = os.path.dirname(_HERE)
_MODULE_PATH = os.path.join(_AGENT, "tools", "elasticache_diagnostic_tools.py")
_MANIFEST_PATH = os.path.join(_AGENT, "diagnostics", "registry_manifest.json")

if _AGENT not in sys.path:
    sys.path.insert(0, _AGENT)

if "strands" not in sys.modules:  # 런타임 전용 의존성 — 데코레이터만 통과시킨다.
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub

_spec = importlib.util.spec_from_file_location("ec_contract_repair", _MODULE_PATH)
e = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(e)

START = datetime(2026, 11, 5, tzinfo=timezone.utc)
END = START + timedelta(minutes=30)

_TOOLS = ("list_elasticache_clusters", "get_elasticache_cloudwatch_metrics",
          "get_elasticache_node_metrics")


def denied(code="AccessDeniedException"):
    exc = RuntimeError("denied")
    exc.response = {"Error": {"Code": code}}
    return exc


class Patched(unittest.TestCase):
    """클라이언트 팩토리 치환을 테스트 경계 안에서만 유지한다(다른 파일로 오염 금지)."""

    def patch(self, name, value):
        original = getattr(e, name)
        setattr(e, name, value)
        self.addCleanup(setattr, e, name, original)

    def forbid(self, *names):
        for name in names:
            self.patch(name, self._raiser(name))

    @staticmethod
    def _raiser(name):
        def _raise(*_a, **_k):
            raise AssertionError("이 경로에서 %s 를 호출해서는 안 된다" % name)
        return _raise


class Pages:
    """paginator 대역. 소비한 페이지 수를 센다."""

    def __init__(self, pages):
        self.pages = pages
        self.served = 0

    def paginate(self, **_kwargs):
        for page in self.pages:
            self.served += 1
            if isinstance(page, Exception):
                raise page
            yield page


class ElastiCache:
    """describe_* 대역. API 별 페이지와 오류를 따로 준다."""

    def __init__(self, replication_groups=None, cache_clusters=None, serverless=None,
                 node_pages=None):
        self.replication_groups = replication_groups
        self.cache_clusters = cache_clusters
        self.serverless = serverless if serverless is not None else [{"ServerlessCaches": []}]
        self.node_pages = node_pages
        self.calls = []

    def get_paginator(self, name):
        self.calls.append(name)
        if name == "describe_replication_groups":
            source = self.replication_groups
        elif name == "describe_cache_clusters":
            source = self.node_pages if self.node_pages is not None else self.cache_clusters
        else:
            raise AssertionError("예상하지 않은 paginator: %s" % name)
        return Pages(source if source is not None else [{}])

    def describe_serverless_caches(self, **_kwargs):
        self.calls.append("describe_serverless_caches")
        index = len([c for c in self.calls if c == "describe_serverless_caches"]) - 1
        page = self.serverless[min(index, len(self.serverless) - 1)]
        if isinstance(page, Exception):
            raise page
        return page

    def describe_replication_groups(self, **_kwargs):
        self.calls.append("describe_replication_groups_direct")
        source = self.replication_groups or [{}]
        if isinstance(source[0], Exception):
            raise source[0]
        return source[0]


class MetricData:
    """GetMetricData 대역. 쿼리 묶음 크기와 페이지 수를 기록한다."""

    def __init__(self, values=None, status="Complete", always_next_token=False, error=None):
        self.values = values or {}
        self.status = status
        self.always_next_token = always_next_token
        self.error = error
        self.batches = []
        self.calls = 0
        self.queries = []
        self.list_metrics_pages = None

    def get_metric_data(self, **kwargs):
        self.calls += 1
        queries = kwargs["MetricDataQueries"]
        self.batches.append(len(queries))
        self.queries.extend(queries)
        if self.error:
            raise self.error
        results = []
        for query in queries:
            name = query["MetricStat"]["Metric"]["MetricName"]
            values = list(self.values.get(name, []))
            results.append({
                "Id": query["Id"], "StatusCode": self.status, "Values": values,
                "Timestamps": [kwargs["StartTime"] + timedelta(seconds=e._PERIOD_SECONDS * i)
                               for i in range(len(values))]})
        out = {"MetricDataResults": results}
        if self.always_next_token:
            out["NextToken"] = "t%d" % self.calls
        return out

    def get_paginator(self, name):
        assert name == "list_metrics", name
        outer = self

        class _P:
            def paginate(self, **_kwargs):
                if isinstance(outer.list_metrics_pages, Exception):
                    raise outer.list_metrics_pages
                for page in (outer.list_metrics_pages or [{"Metrics": []}]):
                    yield page
        return _P()


class ManifestBind(unittest.TestCase):
    """선언된 파라미터는 전부 bind 되고, kwargs 로 삼키거나 옵션을 지우지 않는다."""

    @classmethod
    def setUpClass(cls):
        with open(_MANIFEST_PATH, encoding="utf-8") as fh:
            manifest = json.load(fh)
        cls.declared = {}
        for engine in manifest["engines"].values():
            for tool in engine.get("tools", []):
                if tool.get("function") in _TOOLS:
                    cls.declared[tool["function"]] = tool["parameters"]

    def test_every_declared_tool_is_present(self):
        self.assertEqual(sorted(self.declared), sorted(_TOOLS))

    def test_declared_parameters_bind_without_kwargs_absorber(self):
        for name, params in self.declared.items():
            signature = inspect.signature(getattr(e, name))
            with self.subTest(tool=name):
                self.assertFalse(
                    any(p.kind is inspect.Parameter.VAR_KEYWORD
                        for p in signature.parameters.values()),
                    "**kwargs 흡수자는 선언 불일치를 숨긴다")
                for param in params:
                    self.assertIn(param["name"], signature.parameters, param["name"])

    def test_declared_defaults_match_code_defaults(self):
        for name, params in self.declared.items():
            signature = inspect.signature(getattr(e, name))
            for param in params:
                if param.get("required") or "default" not in param:
                    continue
                actual = signature.parameters[param["name"]].default
                with self.subTest(tool=name, param=param["name"]):
                    self.assertIsNot(actual, inspect.Parameter.empty)
                    self.assertEqual(actual, param["default"])

    def test_undeclared_extra_parameters_stay_optional(self):
        """선언에 없는 코드 파라미터가 있어도 선언대로의 호출이 깨지지 않아야 한다."""
        for name, params in self.declared.items():
            declared_names = {p["name"] for p in params}
            signature = inspect.signature(getattr(e, name))
            for pname, param in signature.parameters.items():
                if pname in declared_names:
                    continue
                with self.subTest(tool=name, param=pname):
                    self.assertIsNot(param.default, inspect.Parameter.empty,
                                     "선언에 없는 필수 파라미터는 manifest 호출을 깨뜨린다")


class BotoTimeout(unittest.TestCase):
    """시간제한 없는 botocore 기본값이면 한 번의 진단이 분 단위로 매달린다."""

    def test_config_bounds_connect_read_and_attempts(self):
        config = e._boto_config()
        self.assertEqual(config.connect_timeout, e._CONNECT_TIMEOUT_SECONDS)
        self.assertEqual(config.read_timeout, e._READ_TIMEOUT_SECONDS)
        self.assertEqual(config.retries["max_attempts"], e._MAX_ATTEMPTS)
        self.assertEqual(config.retries["mode"], "standard")

    def test_both_client_factories_apply_the_config(self):
        with open(_MODULE_PATH, encoding="utf-8") as fh:
            source = fh.read()
        for factory in ("_get_cw_client", "_get_ec_client"):
            start = source.index("def %s(" % factory)
            body = source[start:source.index("\n\n", start)]
            with self.subTest(factory=factory):
                self.assertIn("_boto_config()", body)


class BoundedReadDesign(unittest.TestCase):
    """기본 조회가 늘어난 근거 — 모든 확장 경로에 상한이 선언돼 있다."""

    def test_every_bound_is_declared_and_finite(self):
        bounds = {
            "_MAX_QUERIES_PER_CALL": 100, "_MAX_QUERIES_TOTAL": 400,
            "_MAX_NODES_PER_CALL": 30, "_MAX_PAGES_PER_LIST": 20,
            "_MAX_PAGES_PER_CHUNK": 8, "_MAX_DISCOVERY_PAGES": 10,
            "_MAX_API_CALLS_PER_FETCH": 40, "_MAX_LIST_ITEMS": 200,
            "_PERIOD_SECONDS": 60,
        }
        for name, expected in bounds.items():
            with self.subTest(bound=name):
                self.assertEqual(getattr(e, name), expected)

    def test_unknown_metric_group_is_refused_before_any_call(self):
        for bad in ("nope", "core,nope", 5, b"core"):
            with self.subTest(metric_groups=bad):
                groups, invalid = e._resolve_groups(bad, e.METRIC_GROUPS, e._DEFAULT_GROUPS)
                self.assertIsNone(groups)
                self.assertEqual(invalid["status"], "invalid_argument")
                self.assertEqual(invalid["invalid_parameter"], "metric_groups")

    def test_none_falls_back_to_the_default_group(self):
        groups, invalid = e._resolve_groups(None, e.METRIC_GROUPS, e._DEFAULT_GROUPS)
        self.assertIsNone(invalid)
        self.assertEqual(groups, [e._DEFAULT_GROUPS])

    def test_all_expands_to_every_known_group_only(self):
        groups, invalid = e._resolve_groups("all", e.METRIC_GROUPS, e._DEFAULT_GROUPS)
        self.assertIsNone(invalid)
        self.assertEqual(groups, sorted(e.METRIC_GROUPS))

    def test_duplicate_group_names_are_collapsed(self):
        groups, invalid = e._resolve_groups("core,core,host", e.METRIC_GROUPS, e._DEFAULT_GROUPS)
        self.assertIsNone(invalid)
        self.assertEqual(groups, ["core", "host"])


class FetchBounds(unittest.TestCase):
    """GetMetricData 는 배치로 묶고, 페이지와 호출 예산 안에서만 돈다."""

    @staticmethod
    def queries(count, name="CPUUtilization", stat="Average"):
        return [("k%d" % i, name, [{"Name": "CacheClusterId", "Value": "c1"}], stat)
                for i in range(count)]

    def test_queries_are_batched_not_one_call_per_metric(self):
        cw = MetricData(values={"CPUUtilization": [10.0]})
        e._fetch(cw, self.queries(250), START, END)
        self.assertEqual(cw.batches, [100, 100, 50])
        self.assertEqual(cw.calls, 3)
        self.assertTrue(all(b <= e._MAX_QUERIES_PER_CALL for b in cw.batches))

    def test_endless_pagination_stops_at_the_chunk_page_cap(self):
        cw = MetricData(values={"CPUUtilization": [10.0]}, always_next_token=True)
        results, api_calls, meta = e._fetch(cw, self.queries(1), START, END)
        self.assertEqual(api_calls, e._MAX_PAGES_PER_CHUNK)
        self.assertTrue(meta["page_limit_reached"])
        self.assertTrue(results["k0"]["partial"])
        self.assertIn("pagination_truncated", results["k0"]["partial_reasons"])

    def test_repeated_token_is_not_an_infinite_loop(self):
        class _Stuck(MetricData):
            def get_metric_data(self, **kwargs):
                out = MetricData.get_metric_data(self, **kwargs)
                out["NextToken"] = "same"
                return out
        cw = _Stuck(values={"CPUUtilization": [10.0]})
        _results, api_calls, meta = e._fetch(cw, self.queries(1), START, END)
        self.assertTrue(meta["token_not_advancing"])
        self.assertLessEqual(api_calls, e._MAX_PAGES_PER_CHUNK)

    def test_api_budget_is_exhausted_loudly_not_silently(self):
        cw = MetricData(values={"CPUUtilization": [10.0]}, always_next_token=True)
        count = e._MAX_QUERIES_PER_CALL * (
            e._MAX_API_CALLS_PER_FETCH // e._MAX_PAGES_PER_CHUNK) + 1
        _results, api_calls, meta = e._fetch(cw, self.queries(count), START, END)
        self.assertEqual(api_calls, e._MAX_API_CALLS_PER_FETCH)
        self.assertTrue(meta["api_budget_exhausted"])
        self.assertTrue(meta["page_limit_reached"])


class MissingIsNotZero(unittest.TestCase):
    """결측·권한거부·비수치를 0 이나 성공으로 바꾸지 않는다."""

    @staticmethod
    def fetch(values, status="Complete", stat="Sum", error=None, timestamps=None):
        cw = MetricData(values={"CacheHits": values}, status=status, error=error)
        if timestamps is not None:
            def get_metric_data(**kwargs):
                cw.calls += 1
                cw.batches.append(len(kwargs["MetricDataQueries"]))
                return {"MetricDataResults": [
                    {"Id": "q0", "StatusCode": status, "Values": list(values),
                     "Timestamps": list(timestamps)}]}
            cw.get_metric_data = get_metric_data
        queries = [("k", "CacheHits", [{"Name": "CacheClusterId", "Value": "c1"}], stat)]
        results, _calls, _meta = e._fetch(cw, queries, START, END)
        return results["k"]

    def test_empty_values_are_no_data_not_zero(self):
        out = self.fetch([])
        self.assertEqual(out["status"], "no_data")
        self.assertIsNone(out["value"])
        self.assertIn("0 이 아님", out["note"])

    def test_window_sum_is_reported_with_coverage(self):
        out = self.fetch([2.0, 3.0])
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["value"], 5.0)
        self.assertEqual(out["aggregation"], "window_sum")
        self.assertEqual(out["datapoints"], 2)
        self.assertEqual(out["expected_datapoints"], 30)
        self.assertTrue(out["partial"])
        self.assertIn("window_not_covered", out["partial_reasons"])

    def test_non_numeric_values_are_invalid_data_not_zero(self):
        out = self.fetch([True, float("nan"), float("inf"), "3", None])
        self.assertEqual(out["status"], "invalid_data")
        self.assertIsNone(out["value"])
        self.assertEqual(out["invalid_values"], 5)

    def test_forbidden_status_code_is_access_denied_not_no_data(self):
        out = self.fetch([], status="Forbidden")
        self.assertEqual(out["status"], "access_denied")
        self.assertIsNone(out["value"])
        self.assertIn("no_data", out["note"])

    def test_partial_data_is_disclosed_not_promoted_to_ok(self):
        out = self.fetch([1.0] * 30, status="PartialData")
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["partial"])
        self.assertIn("cloudwatch_partial_data", out["partial_reasons"])

    def test_call_failure_is_separated_from_no_data(self):
        out = self.fetch([], error=denied())
        self.assertEqual(out["status"], "access_denied")
        self.assertEqual(out["error_code"], "AccessDeniedException")

    def test_duplicate_timestamps_are_dropped_not_summed_twice(self):
        out = self.fetch([4.0, 4.0], timestamps=[START, START])
        self.assertEqual(out["value"], 4.0)
        self.assertEqual(out["duplicate_timestamps_dropped"], 1)

    def test_missing_result_row_is_no_data_not_zero(self):
        class _Empty(MetricData):
            def get_metric_data(self, **kwargs):
                self.calls += 1
                self.batches.append(len(kwargs["MetricDataQueries"]))
                return {"MetricDataResults": []}
        results, _c, _m = e._fetch(_Empty(), [("k", "CacheHits", [], "Sum")], START, END)
        self.assertEqual(results["k"]["status"], "no_data")
        self.assertIn("값 0 과 구분", results["k"]["note"])

    def test_hit_ratio_refuses_to_substitute_zero_for_a_missing_source(self):
        ratio = e._cache_hit_ratio({"CacheHits": {"status": "ok", "value": 10.0, "datapoints": 30},
                                    "CacheMisses": {"status": "no_data", "value": None}})
        self.assertEqual(ratio["status"], "unavailable")
        self.assertIsNone(ratio["value"])
        self.assertEqual(ratio["missing"], ["CacheMisses"])

    def test_hit_ratio_stays_partial_when_a_source_is_partial(self):
        ratio = e._cache_hit_ratio({
            "CacheHits": {"status": "ok", "value": 90.0, "datapoints": 10, "partial": True},
            "CacheMisses": {"status": "ok", "value": 10.0, "datapoints": 30}})
        self.assertEqual(ratio["status"], "partial")
        self.assertEqual(ratio["value"], 90.0)


class ClusterListingPartial(Patched):
    """한 API 권한 실패가 다른 결과를 버리지 않는다 — 부분 보고가 설계다."""

    def test_one_denied_api_leaves_the_rest_partial_not_empty(self):
        ec = ElastiCache(
            replication_groups=[denied()],
            cache_clusters=[{"CacheClusters": [{"CacheClusterId": "c1",
                                                "CacheClusterStatus": "available",
                                                "Engine": "valkey"}]}])
        self.patch("_get_ec_client", lambda: ec)
        self.forbid("_get_cw_client")
        out = e.list_elasticache_clusters()
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["errors"]["describe_replication_groups"]["status"], "access_denied")
        self.assertEqual(out["cache_cluster_count"], 1)
        self.assertEqual(out["count"], 0)

    def test_all_denied_with_nothing_collected_is_access_denied(self):
        ec = ElastiCache(replication_groups=[denied()], cache_clusters=[denied()],
                         serverless=[denied()])
        self.patch("_get_ec_client", lambda: ec)
        self.forbid("_get_cw_client")
        out = e.list_elasticache_clusters()
        self.assertEqual(out["status"], "access_denied")
        self.assertEqual(sorted(out["errors"]), ["describe_cache_clusters",
                                                 "describe_replication_groups",
                                                 "describe_serverless_caches"])

    def test_opt_out_flags_skip_their_api_entirely(self):
        ec = ElastiCache(replication_groups=[{"ReplicationGroups": []}])
        self.patch("_get_ec_client", lambda: ec)
        self.forbid("_get_cw_client")
        out = e.list_elasticache_clusters(include_standalone=False, include_serverless=False)
        self.assertNotIn("describe_cache_clusters", ec.calls)
        self.assertNotIn("describe_serverless_caches", ec.calls)
        self.assertEqual(out["status"], "ok")

    def test_item_cap_stops_the_outer_page_loop(self):
        page = {"ReplicationGroups": [
            {"ReplicationGroupId": "rg%d" % i, "Status": "available"}
            for i in range(e._MAX_LIST_ITEMS + 10)]}
        ec = ElastiCache(replication_groups=[page, page, page])
        self.patch("_get_ec_client", lambda: ec)
        self.forbid("_get_cw_client")
        out = e.list_elasticache_clusters(include_standalone=False, include_serverless=False)
        self.assertEqual(out["count"], e._MAX_LIST_ITEMS)
        self.assertTrue(out["truncated"]["replication_groups"])
        self.assertEqual(out["pages_scanned"]["describe_replication_groups"], 1)
        self.assertEqual(out["status"], "partial")

    def test_page_cap_is_disclosed(self):
        pages = [{"ReplicationGroups": [{"ReplicationGroupId": "rg%d" % i, "Status": "available"}]}
                 for i in range(e._MAX_PAGES_PER_LIST + 5)]
        ec = ElastiCache(replication_groups=pages)
        self.patch("_get_ec_client", lambda: ec)
        self.forbid("_get_cw_client")
        out = e.list_elasticache_clusters(include_standalone=False, include_serverless=False)
        self.assertEqual(out["pages_scanned"]["describe_replication_groups"],
                         e._MAX_PAGES_PER_LIST)
        self.assertTrue(out["truncated"]["replication_groups_pages"])

    def test_engine_is_not_the_node_type(self):
        ec = ElastiCache(replication_groups=[{"ReplicationGroups": [
            {"ReplicationGroupId": "rg1", "Status": "available", "Engine": "valkey",
             "CacheNodeType": "cache.r7g.large"}]}])
        self.patch("_get_ec_client", lambda: ec)
        self.forbid("_get_cw_client")
        out = e.list_elasticache_clusters(include_standalone=False, include_serverless=False)
        entry = out["clusters"][0]
        self.assertEqual(entry["engine"], "valkey")
        self.assertEqual(entry["cache_node_type"], "cache.r7g.large")

    def test_serverless_repeated_token_is_not_an_infinite_loop(self):
        ec = ElastiCache(replication_groups=[{"ReplicationGroups": []}],
                         serverless=[{"ServerlessCaches": [], "NextToken": "same"},
                                     {"ServerlessCaches": [], "NextToken": "same"}])
        self.patch("_get_ec_client", lambda: ec)
        self.forbid("_get_cw_client")
        out = e.list_elasticache_clusters(include_standalone=False)
        self.assertTrue(out["truncated"]["serverless_token_not_advancing"])


class TargetAndWindowGuards(Patched):
    """잘못된 식별자/창은 조회 전에 거부한다 — CloudWatch 는 오타에 '데이터 없음'을 돌려준다."""

    def test_invalid_identifier_is_refused_without_any_call(self):
        self.forbid("_get_cw_client", "_get_ec_client")
        for bad in ("", "-bad", "1cache", "bad_name", "x" * 51, None, 5, "bad name"):
            with self.subTest(cache_cluster_id=bad):
                out = e.get_elasticache_cloudwatch_metrics(bad)
                self.assertEqual(out["status"], "invalid_target")
                self.assertEqual(out["invalid_parameter"], "cache_cluster_id")
                self.assertIn("데이터 없음", out["note"])

    def test_invalid_window_is_refused_without_any_call(self):
        self.forbid("_get_cw_client", "_get_ec_client")
        for bad in (0, -1, e._MAX_WINDOW_MINUTES + 1, True, "30", None, 1.5):
            with self.subTest(period_minutes=bad):
                out = e.get_elasticache_cloudwatch_metrics("c1", bad)
                self.assertEqual(out["status"], "invalid_argument")
                self.assertEqual(out["invalid_parameter"], "period_minutes")

    def test_unknown_metric_group_is_refused_without_any_call(self):
        self.forbid("_get_cw_client", "_get_ec_client")
        out = e.get_elasticache_cloudwatch_metrics("c1", 30, "nope")
        self.assertEqual(out["status"], "invalid_argument")
        self.assertEqual(out["invalid_parameter"], "metric_groups")
        self.assertEqual(out["unknown_groups"], ["nope"])

    def test_resolve_dimensions_must_be_a_bool(self):
        self.forbid("_get_cw_client", "_get_ec_client")
        out = e.get_elasticache_cloudwatch_metrics("c1", 30, "core", "yes")
        self.assertEqual(out["status"], "invalid_argument")
        self.assertEqual(out["invalid_parameter"], "resolve_dimensions")

    def test_node_metrics_reject_bad_identifier_and_window(self):
        self.forbid("_get_cw_client", "_get_ec_client")
        self.assertEqual(e.get_elasticache_node_metrics("bad_name")["invalid_parameter"],
                         "replication_group_id")
        self.assertEqual(e.get_elasticache_node_metrics("rg1", 0)["invalid_parameter"],
                         "period_minutes")

    def test_node_metrics_reject_bad_max_nodes_without_any_call(self):
        self.forbid("_get_cw_client", "_get_ec_client")
        for bad in (0, -1, True, "30", None, 1.5):
            with self.subTest(max_nodes=bad):
                out = e.get_elasticache_node_metrics("rg1", 30, "node_core", bad)
                self.assertEqual(out["status"], "invalid_argument")
                self.assertEqual(out["invalid_parameter"], "max_nodes")


class DimensionResolution(Patched):
    """노드 차원으로만 발행되는 지표를 단독 차원 결측으로 오진하지 않는다."""

    def test_node_only_metric_is_deferred_not_reported_as_no_data(self):
        cw = MetricData(values={})
        cw.list_metrics_pages = [{"Metrics": [
            {"MetricName": "CPUUtilization",
             "Dimensions": [{"Name": "CacheClusterId"}, {"Name": "CacheNodeId"}]},
            {"MetricName": "CurrConnections", "Dimensions": [{"Name": "CacheClusterId"}]}]}]
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        out = e.get_elasticache_cloudwatch_metrics("c1", 30, "core")
        entry = out["metrics"]["CPUUtilization"]
        self.assertEqual(entry["status"], "requires_node_dimension")
        self.assertIsNone(entry["value"])
        self.assertIn("get_elasticache_node_metrics", entry["note"])
        self.assertIn("CPUUtilization",
                      out["dimension_resolution"]["deferred_to_node_tool"])

    def test_failed_resolution_does_not_claim_exact_dimensions(self):
        cw = MetricData(values={})
        cw.list_metrics_pages = denied()
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        out = e.get_elasticache_cloudwatch_metrics("c1", 30, "core")
        resolution = out["dimension_resolution"]
        self.assertEqual(resolution["status"], "access_denied")
        self.assertFalse(resolution["exact_dimensions_used"])
        self.assertIn("주장하지 않는다", resolution["note"])

    def test_resolve_dimensions_off_skips_list_metrics(self):
        cw = MetricData(values={})
        cw.list_metrics_pages = AssertionError("ListMetrics 를 호출해서는 안 된다")
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        out = e.get_elasticache_cloudwatch_metrics("c1", 30, "core", False)
        self.assertEqual(out["dimension_resolution"]["status"], "skipped")
        self.assertEqual(out["cost"]["discovery_api_calls"], 0)
        self.assertFalse(out["dimension_resolution"]["exact_dimensions_used"])

    def test_total_query_budget_is_never_exceeded(self):
        cw = MetricData(values={})
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        out = e.get_elasticache_cloudwatch_metrics("c1", 30, "all", False)
        self.assertLessEqual(out["cost"]["queries"], e._MAX_QUERIES_TOTAL)
        self.assertLessEqual(out["cost"]["api_calls"], e._MAX_API_CALLS_PER_FETCH)

    def test_node_id_is_never_guessed(self):
        meta = {"api_calls": 0, "status": "ok", "truncated": False}
        ec = ElastiCache(node_pages=[{"CacheClusters": [
            {"CacheClusterId": "c1", "CacheNodes": [{}]}]}])
        resolved = e._resolve_node_ids(ec, "c1", {}, meta)
        self.assertEqual(resolved["node_ids"], [])
        self.assertEqual(resolved["source"], "unresolved")
        self.assertNotIn("0001", json.dumps(resolved))

    def test_node_id_lookup_is_cached_per_cluster(self):
        meta = {"api_calls": 0, "status": "ok", "truncated": False}
        ec = ElastiCache(node_pages=[{"CacheClusters": [
            {"CacheClusterId": "c1", "CacheNodes": [{"CacheNodeId": "0001"}]}]}])
        cache = {}
        first = e._resolve_node_ids(ec, "c1", cache, meta)
        second = e._resolve_node_ids(ec, "c1", cache, meta)
        self.assertEqual(first["node_ids"], ["0001"])
        self.assertIs(first, second)
        self.assertEqual(meta["api_calls"], 1)

    def test_node_lookup_failure_is_recorded_not_guessed(self):
        meta = {"api_calls": 0, "status": "ok", "truncated": False}
        ec = ElastiCache(node_pages=[denied()])
        resolved = e._resolve_node_ids(ec, "c1", {}, meta)
        self.assertEqual(resolved["node_ids"], [])
        self.assertEqual(resolved["source"], "lookup_failed")
        self.assertEqual(meta["status"], "access_denied")

    def test_node_discovery_pages_are_capped(self):
        meta = {"api_calls": 0, "status": "ok", "truncated": False}
        pages = [{"CacheClusters": [{"CacheClusterId": "c1", "CacheNodes": []}]}
                 for _ in range(e._MAX_DISCOVERY_PAGES + 5)]
        ec = ElastiCache(node_pages=pages)
        e._resolve_node_ids(ec, "c1", {}, meta)
        self.assertEqual(meta["api_calls"], e._MAX_DISCOVERY_PAGES)
        self.assertTrue(meta["truncated"])


class NodeMetricsBounds(Patched):
    """노드 조회는 노드 수 상한 안에서만 돌고, 상한에 걸린 사실을 남긴다."""

    @staticmethod
    def make_group(node_count, with_node_id=True):
        members = []
        for i in range(node_count):
            member = {"CacheClusterId": "c-%03d" % i, "CurrentRole": "replica",
                      "PreferredAvailabilityZone": "ap-northeast-2a"}
            if with_node_id:
                member["CacheNodeId"] = "0001"
            members.append(member)
        return {"ReplicationGroups": [{"ReplicationGroupId": "rg1", "Status": "available",
                                       "NodeGroups": [{"NodeGroupId": "0001",
                                                       "NodeGroupMembers": members}]}]}

    def test_node_count_is_capped_by_the_hard_limit(self):
        ec = ElastiCache(replication_groups=[self.make_group(e._MAX_NODES_PER_CALL + 7)])
        cw = MetricData(values={"CPUUtilization": [10.0]})
        self.patch("_get_ec_client", lambda: ec)
        self.patch("_get_cw_client", lambda: cw)
        out = e.get_elasticache_node_metrics("rg1", 30, "node_core", 1000)
        self.assertEqual(len(out["nodes"]), e._MAX_NODES_PER_CALL)
        self.assertTrue(out["truncated_nodes"])
        self.assertEqual(out["node_total"], e._MAX_NODES_PER_CALL + 7)
        self.assertEqual(out["cost"]["nodes_limit"], e._MAX_NODES_PER_CALL)
        self.assertLessEqual(out["cost"]["api_calls"], e._MAX_API_CALLS_PER_FETCH)

    def test_max_nodes_argument_narrows_further(self):
        ec = ElastiCache(replication_groups=[self.make_group(5)])
        cw = MetricData(values={"CPUUtilization": [10.0]})
        self.patch("_get_ec_client", lambda: ec)
        self.patch("_get_cw_client", lambda: cw)
        out = e.get_elasticache_node_metrics("rg1", 30, "node_core", 2)
        self.assertEqual(len(out["nodes"]), 2)
        self.assertTrue(out["truncated_nodes"])

    def test_declared_node_id_needs_no_extra_lookup(self):
        ec = ElastiCache(replication_groups=[self.make_group(2)])
        cw = MetricData(values={"CPUUtilization": [10.0]})
        self.patch("_get_ec_client", lambda: ec)
        self.patch("_get_cw_client", lambda: cw)
        out = e.get_elasticache_node_metrics("rg1", 30, "node_core", 2)
        self.assertEqual(out["node_dimension_resolution"]["lookup_api_calls"], 0)
        self.assertFalse(out["node_dimension_resolution"]["guessed_defaults"])
        self.assertNotIn("describe_cache_clusters", ec.calls)

    def test_missing_cache_cluster_id_is_not_queried(self):
        group = {"ReplicationGroups": [{"ReplicationGroupId": "rg1", "Status": "available",
                                        "NodeGroups": [{"NodeGroupId": "0001",
                                                        "NodeGroupMembers": [{}]}]}]}
        ec = ElastiCache(replication_groups=[group])
        cw = MetricData(values={})
        self.patch("_get_ec_client", lambda: ec)
        self.patch("_get_cw_client", lambda: cw)
        out = e.get_elasticache_node_metrics("rg1")
        row = out["nodes"][0]
        self.assertEqual(row["status"], "unresolved_target")
        self.assertIsNone(row["cache_node_id"])
        self.assertIsNone(row["engine_cpu_avg"])
        self.assertEqual(cw.calls, 0)
        self.assertEqual(out["node_dimension_resolution"]["unresolved_targets"], ["0001"])

    def test_unresolvable_node_dimension_is_not_queried(self):
        ec = ElastiCache(replication_groups=[self.make_group(1, with_node_id=False)],
                         node_pages=[{"CacheClusters": [
                             {"CacheClusterId": "c-000", "CacheNodes": [{}]}]}])
        cw = MetricData(values={})
        self.patch("_get_ec_client", lambda: ec)
        self.patch("_get_cw_client", lambda: cw)
        out = e.get_elasticache_node_metrics("rg1")
        row = out["nodes"][0]
        self.assertEqual(row["status"], "unresolved_node_dimension")
        self.assertIsNone(row["cache_node_id"])
        self.assertEqual(cw.calls, 0)

    def test_describe_failure_is_an_error_not_an_empty_node_list(self):
        ec = ElastiCache(replication_groups=[denied()])
        cw = MetricData(values={})
        self.patch("_get_ec_client", lambda: ec)
        self.patch("_get_cw_client", lambda: cw)
        out = e.get_elasticache_node_metrics("rg1")
        self.assertEqual(out["status"], "access_denied")
        self.assertEqual(out["replication_group_id"], "rg1")
        self.assertEqual(cw.calls, 0)


class ReadOnlySurface(unittest.TestCase):
    """진단 도구는 상태를 바꾸지 않는다 — 변경 API 이름 자체가 소스에 없어야 한다."""

    FORBIDDEN = ("create_cache_cluster", "modify_cache_cluster", "delete_cache_cluster",
                 "create_replication_group", "modify_replication_group",
                 "delete_replication_group", "reboot_cache_cluster",
                 "modify_cache_parameter_group", "reset_cache_parameter_group",
                 "test_failover", "increase_replica_count", "decrease_replica_count",
                 "modify_serverless_cache", "delete_serverless_cache", "tag_resource")

    def test_no_mutating_api_is_referenced(self):
        with open(_MODULE_PATH, encoding="utf-8") as fh:
            source = fh.read()
        for name in self.FORBIDDEN:
            with self.subTest(api=name):
                self.assertNotIn(name + "(", source)


class UnitProvenanceEC(Patched):
    """unit 은 카탈로그 기대값이며 응답으로 검증된 값이 아니다 — 기존 키는 보존한다."""

    def ok_entry(self):
        cw = MetricData(values={"CurrConnections": [10.0, 12.0]})
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        out = e.get_elasticache_cloudwatch_metrics("c1", 30, "all", False)
        self.assertIn("CurrConnections", out["metrics"])
        return cw, out["metrics"]["CurrConnections"]

    def test_metric_entry_declares_catalog_unit_not_verified(self):
        _cw, entry = self.ok_entry()
        self.assertEqual(entry["status"], "ok")
        self.assertTrue(entry["unit"])
        self.assertEqual(entry["unit_source"], "catalog_expected_not_requested")
        self.assertIs(entry["unit_verified"], False)

    def test_unit_is_not_bound_into_the_request(self):
        cw, _entry = self.ok_entry()
        self.assertTrue(cw.queries)
        for query in cw.queries:
            with self.subTest(metric=query["MetricStat"]["Metric"]["MetricName"]):
                self.assertNotIn("Unit", query["MetricStat"])


class SampleTimeBounds(Patched):
    """집계값만 남기지 않고 표본 시각 경계를 함께 보고한다(현재 시각으로 대체 금지)."""

    def test_ok_entry_reports_first_and_last_sample_time(self):
        cw = MetricData(values={"CurrConnections": [10.0, 12.0, 14.0]})
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        entry = e.get_elasticache_cloudwatch_metrics("c1", 30, "all", False)["metrics"]["CurrConnections"]
        first = datetime.fromisoformat(entry["first_sample_utc"])
        last = datetime.fromisoformat(entry["last_sample_utc"])
        self.assertEqual((last - first).total_seconds(), 2 * e._PERIOD_SECONDS)
        self.assertEqual(entry["sample_time_coverage"], "all")

    def test_unstamped_values_do_not_get_invented_times(self):
        acc = e._new_accumulator()
        e._absorb_result(acc, {"StatusCode": "Complete", "Values": [1.0], "Timestamps": []})
        self.assertEqual(e._stamp_bounds(acc), (None, None, "unknown"))

    def test_mixed_stamped_and_unstamped_is_disclosed(self):
        acc = e._new_accumulator()
        stamp = datetime(2026, 11, 5, 1, 0, tzinfo=timezone.utc)
        e._absorb_result(acc, {"StatusCode": "Complete", "Values": [1.0, 2.0],
                               "Timestamps": [stamp]})
        first, last, coverage = e._stamp_bounds(acc)
        self.assertEqual(first, stamp.isoformat())
        self.assertEqual(last, stamp.isoformat())
        self.assertEqual(coverage, "stamped_only")

    def test_no_data_entry_has_no_fabricated_sample_time(self):
        cw = MetricData(values={})
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        entry = e.get_elasticache_cloudwatch_metrics("c1", 30, "all", False)["metrics"]["CurrConnections"]
        self.assertEqual(entry["status"], "no_data")
        self.assertNotIn("first_sample_utc", entry)
        self.assertNotIn("last_sample_utc", entry)


class BudgetDeclaration(Patched):
    """1회 호출의 실제 API 호출 수와 로컬 상한만 보고하고 계정 누적 예산은 만들지 않는다."""

    def test_cluster_cost_declares_local_max(self):
        cw = MetricData(values={})
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        cost = e.get_elasticache_cloudwatch_metrics("c1", 30, "all", False)["cost"]
        self.assertEqual(cost["api_calls"], cw.calls)
        caps = cost["local_max_per_tool_call"]
        for key, expected in (("get_metric_data_calls", e._MAX_API_CALLS_PER_FETCH),
                              ("queries_total", e._MAX_QUERIES_TOTAL),
                              ("queries_per_get_metric_data", e._MAX_QUERIES_PER_CALL),
                              ("pages_per_chunk", e._MAX_PAGES_PER_CHUNK),
                              ("discovery_pages_per_list", e._MAX_PAGES_PER_LIST)):
            with self.subTest(cap=key):
                self.assertEqual(caps[key], expected)

    def test_cost_does_not_claim_account_cumulative_budget(self):
        cw = MetricData(values={})
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ec_client")
        cost = e.get_elasticache_cloudwatch_metrics("c1", 30, "all", False)["cost"]
        blob = json.dumps(cost, ensure_ascii=False)
        for forbidden in ("account_cumulative", "global_api_budget", "elapsed_budget"):
            with self.subTest(key=forbidden):
                self.assertNotIn(forbidden, blob)
        self.assertIn("누적 예산은 측정하지 않는다", cost["note"])


class DedupContractEC(unittest.TestCase):
    """같은 타임스탬프 중복 수신분은 버리고(Sum 과대계상 방지) 버린 사실을 공시한다."""

    def test_duplicate_timestamp_is_dropped_and_disclosed(self):
        acc = e._new_accumulator()
        stamp = datetime(2026, 11, 5, 1, 0, tzinfo=timezone.utc)
        e._absorb_result(acc, {"StatusCode": "Complete", "Values": [5.0, 5.0],
                               "Timestamps": [stamp, stamp]})
        self.assertEqual(e._acc_values(acc), [5.0])
        self.assertEqual(acc["duplicates"], 1)
        self.assertEqual(len(acc["by_stamp"]), 1)


if __name__ == "__main__":
    unittest.main()
