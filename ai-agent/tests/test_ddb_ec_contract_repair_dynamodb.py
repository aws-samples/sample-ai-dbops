"""DynamoDB 계약 복구 전용 오프라인 mock 검증 (2026-11-05 재개).

AWS 를 호출하지 않는다 — 클라이언트 팩토리를 전부 대역으로 바꾸고, 호출해서는 안 되는
경로에서 클라이언트를 만들면 즉시 실패한다. registry_manifest.json 이 선언한 DynamoDB
5개 도구의 인자 bind 와, opt-in 경로의 유한 호출 상한·권한 실패 구분·결측≠0 을 고정한다.

고정하는 계약:
  - manifest 선언 파라미터가 전부 키워드로 bind 되고 **kwargs 흡수자가 없다
  - include_autoscaling_config / include_kinesis_destination 는 기본 OFF 이고,
    OFF 일 때 해당 AWS 클라이언트를 만들지 않는다(기본 호출 증가 0)
  - autoscaling opt-in 은 최악 13회 상한 안에서만 호출하고 실제 호출수를 기록한다
  - kinesis opt-in 은 DescribeKinesisStreamingDestination 을 정확히 1회만 호출한다
  - 권한 거부는 '구성 없음'/'연동 없음' 이 아니라 unavailable + 필요한 권한으로 보고된다
  - 결측은 0 이 아니라 no_data, 비정상 수치는 error 로 구분된다
  - botocore 기본 타임아웃(무한 대기에 가까움)을 쓰지 않는다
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
_MODULE_PATH = os.path.join(_AGENT, "tools", "dynamodb_diagnostic_tools.py")
_MANIFEST_PATH = os.path.join(_AGENT, "diagnostics", "registry_manifest.json")

if _AGENT not in sys.path:  # tools.cloudwatch_integrity 를 패키지로 import 한다.
    sys.path.insert(0, _AGENT)

if "strands" not in sys.modules:  # 런타임 전용 의존성 — 데코레이터만 통과시킨다.
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub

_spec = importlib.util.spec_from_file_location("ddb_contract_repair", _MODULE_PATH)
d = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(d)

START = datetime(2026, 11, 5, tzinfo=timezone.utc)
END = START + timedelta(minutes=30)

_TOOLS = ("list_dynamodb_tables", "get_dynamodb_table_metrics", "get_dynamodb_account_metrics",
          "get_dynamodb_gsi_metrics", "get_dynamodb_contributor_insights")
_FACTORIES = ("_get_cw_client", "_get_ddb_client", "_get_autoscaling_client",
              "_get_service_quotas_client")


class Patched(unittest.TestCase):
    """클라이언트 팩토리 치환을 테스트 경계 안에서만 유지한다(다른 파일로 오염 금지)."""

    def patch(self, name, value):
        original = getattr(d, name)
        setattr(d, name, value)
        self.addCleanup(setattr, d, name, original)

    def forbid(self, *names):
        for name in names:
            self.patch(name, self._raiser(name))

    @staticmethod
    def _raiser(name):
        def _raise(*_a, **_k):
            raise AssertionError("이 경로에서 %s 를 호출해서는 안 된다" % name)
        return _raise


class Paged:
    """paginate() 가 미리 정해둔 페이지를 돌려주는 대역. 실제 소비한 페이지 수를 센다."""

    def __init__(self, pages):
        self.pages = pages
        self.pages_served = 0

    def get_paginator(self, _name):
        return self

    def paginate(self, **_kwargs):
        for page in self.pages:
            self.pages_served += 1
            if isinstance(page, Exception):
                raise page
            yield page


class CloudWatch:
    """ListMetrics/GetMetricData 기록 대역."""

    def __init__(self, values=None, list_metrics=None):
        self.values = values or {}
        self.list_metrics = list_metrics or {}
        self.calls = []
        self.queries = []

    def get_paginator(self, name):
        assert name == "list_metrics", name
        outer = self

        class _P:
            def paginate(self, **kwargs):
                outer.calls.append("list_metrics")
                yield {"Metrics": outer.list_metrics.get(kwargs.get("MetricName"), [])}
        return _P()

    def get_metric_data(self, **kwargs):
        self.calls.append("get_metric_data")
        self.queries.extend(kwargs["MetricDataQueries"])
        results = []
        for query in kwargs["MetricDataQueries"]:
            name = query["MetricStat"]["Metric"]["MetricName"]
            values = list(self.values.get(name, []))
            period = d._period_for(name)
            results.append({"Id": query["Id"], "StatusCode": "Complete", "Values": values,
                            "Timestamps": [kwargs["StartTime"] + timedelta(seconds=period * i)
                                           for i in range(len(values))]})
        return {"MetricDataResults": results}


class AutoScaling:
    """application-autoscaling 대역. 두 API 의 실제 호출 횟수를 센다."""

    def __init__(self, target_pages=None, policy_pages=None, target_error=None):
        self.target_pages = target_pages if target_pages is not None else [
            {"ScalableTargets": [{"ServiceNamespace": "dynamodb",
                                  "ResourceId": "table/tbl1",
                                  "ScalableDimension": "dynamodb:table:ReadCapacityUnits",
                                  "MinCapacity": 5, "MaxCapacity": 40}]}]
        self.policy_pages = policy_pages if policy_pages is not None else [{"ScalingPolicies": []}]
        self.target_error = target_error
        self.calls = []

    def describe_scalable_targets(self, **_kwargs):
        if self.target_error:
            self.calls.append("describe_scalable_targets")
            raise self.target_error
        index = len(self.calls_of("describe_scalable_targets"))
        self.calls.append("describe_scalable_targets")
        page = dict(self.target_pages[min(index, len(self.target_pages) - 1)])
        if index < len(self.target_pages) - 1:
            page["NextToken"] = "t%d" % index
        return page

    def describe_scaling_policies(self, **_kwargs):
        index = len(self.calls_of("describe_scaling_policies"))
        self.calls.append("describe_scaling_policies")
        page = dict(self.policy_pages[min(index, len(self.policy_pages) - 1)])
        if index < len(self.policy_pages) - 1:
            page["NextToken"] = "p%d" % index
        return page

    def calls_of(self, name):
        return [c for c in self.calls if c == name]


class Kinesis:
    """DescribeKinesisStreamingDestination 대역."""

    def __init__(self, response=None, error=None):
        self.response = response if response is not None else {
            "TableName": "tbl1",
            "KinesisDataStreamDestinations": [
                {"StreamArn": "arn:aws:kinesis:ap-northeast-2:111122223333:stream/s1",
                 "DestinationStatus": "ACTIVE"}]}
        self.error = error
        self.calls = 0

    def describe_kinesis_streaming_destination(self, **_kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return self.response


def denied(code="AccessDeniedException"):
    exc = RuntimeError("denied")
    exc.response = {"Error": {"Code": code}}
    return exc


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
            signature = inspect.signature(getattr(d, name))
            with self.subTest(tool=name):
                self.assertFalse(
                    any(p.kind is inspect.Parameter.VAR_KEYWORD
                        for p in signature.parameters.values()),
                    "**kwargs 흡수자는 선언 불일치를 숨긴다")
                for param in params:
                    self.assertIn(param["name"], signature.parameters, param["name"])

    def test_declared_defaults_match_code_defaults(self):
        for name, params in self.declared.items():
            signature = inspect.signature(getattr(d, name))
            for param in params:
                if param.get("required") or "default" not in param:
                    continue
                actual = signature.parameters[param["name"]].default
                with self.subTest(tool=name, param=param["name"]):
                    self.assertIsNot(actual, inspect.Parameter.empty)
                    self.assertEqual(actual, param["default"])

    def test_declared_bounds_match_code_bounds(self):
        bounds = self.declared["list_dynamodb_tables"]
        declared_max = [p for p in bounds if p["name"] == "max_tables"][0]["max"]
        self.assertEqual(declared_max, d._MAX_TABLES_CAP)
        window = [p for p in self.declared["get_dynamodb_account_metrics"]
                  if p["name"] == "period_minutes"][0]
        self.assertEqual((window["min"], window["max"]),
                         (d._MIN_WINDOW_MINUTES, d._MAX_WINDOW_MINUTES))

    def test_opt_in_parameters_default_to_false(self):
        signature = inspect.signature(d.get_dynamodb_table_metrics)
        self.assertIs(signature.parameters["include_autoscaling_config"].default, False)
        self.assertIs(signature.parameters["include_kinesis_destination"].default, False)


class BotoTimeout(unittest.TestCase):
    """시간제한 없는 botocore 기본값이면 한 번의 진단이 분 단위로 매달린다."""

    def test_client_config_bounds_connect_read_and_attempts(self):
        self.assertEqual(d._AWS_CONFIG.connect_timeout, 3)
        self.assertEqual(d._AWS_CONFIG.read_timeout, 8)
        self.assertEqual(d._AWS_CONFIG.retries["total_max_attempts"], 2)

    def test_every_client_factory_applies_the_config(self):
        with open(_MODULE_PATH, encoding="utf-8") as fh:
            source = fh.read()
        for factory in _FACTORIES:
            start = source.index("def %s(" % factory)
            body = source[start:source.index("\n\n", start)]
            with self.subTest(factory=factory):
                self.assertIn("_AWS_CONFIG", body)


class OptInDefaultsOff(Patched):
    """기본 호출 증가 0 — OFF 인 옵션은 클라이언트조차 만들지 않는다."""

    def run_table(self, **kwargs):
        self.forbid("_get_autoscaling_client", "_get_ddb_client")
        cw = CloudWatch(values={"ConsumedReadCapacityUnits": [10.0]})
        self.patch("_get_cw_client", lambda: cw)
        kwargs.setdefault("include_table_context", False)
        return d.get_dynamodb_table_metrics("tbl1", 30, **kwargs)

    def test_autoscaling_is_skipped_by_default(self):
        out = self.run_table()
        self.assertEqual(out["autoscaling_config"]["status"], "skipped")
        self.assertIn("기본", out["autoscaling_config"]["note"])
        self.assertEqual(out["autoscaling_config"]["autoscaling_state"], "unknown")

    def test_kinesis_is_skipped_by_default(self):
        out = self.run_table()
        self.assertEqual(out["kinesis_destination"]["status"], "skipped")
        self.assertEqual(out["kinesis_destination"]["kinesis_destination_state"], "unknown")

    def test_skipped_is_not_reported_as_absent(self):
        out = self.run_table()
        for key in ("autoscaling_config", "kinesis_destination"):
            with self.subTest(key=key):
                self.assertNotIn(out[key].get("status"),
                                 ("not_configured", "not_applicable", "ok"))

    def test_table_context_off_is_disclosed_not_assumed_on_demand(self):
        out = self.run_table()
        self.assertEqual(out["table_context"]["status"], "skipped")


class AutoscalingBudget(unittest.TestCase):
    """opt-in 이어도 호출은 유한해야 하고, 실제 호출수를 남겨야 한다."""

    def test_budget_constants_are_the_declared_thirteen(self):
        self.assertEqual(d._AAS_MAX_TARGET_PAGES, 5)
        self.assertEqual(d._AAS_MAX_POLICY_CALLS, 4)
        self.assertEqual(d._AAS_MAX_POLICY_PAGES, 2)
        self.assertEqual(d._AAS_MAX_API_CALLS, 13)
        self.assertEqual(d._AAS_MAX_TARGET_PAGES
                         + d._AAS_MAX_POLICY_CALLS * d._AAS_MAX_POLICY_PAGES,
                         d._AAS_MAX_API_CALLS)

    def test_api_calls_are_recorded_and_within_budget(self):
        aas = AutoScaling()
        out = d._describe_autoscaling_config("tbl1", (), aas=aas)
        calls = out["api_calls"]
        self.assertEqual(calls["call_budget_max"], d._AAS_MAX_API_CALLS)
        self.assertEqual(calls["describe_scalable_targets"], 1)
        total = calls["describe_scalable_targets"] + calls["describe_scaling_policies"]
        self.assertEqual(total, len(aas.calls))
        self.assertLessEqual(total, d._AAS_MAX_API_CALLS)

    def test_endless_target_pagination_stops_at_the_page_cap(self):
        aas = AutoScaling(target_pages=[{"ScalableTargets": []} for _ in range(50)])
        d._describe_autoscaling_config("tbl1", (), aas=aas)
        self.assertEqual(len(aas.calls_of("describe_scalable_targets")),
                         d._AAS_MAX_TARGET_PAGES)
        self.assertLessEqual(len(aas.calls), d._AAS_MAX_API_CALLS)

    def test_index_resources_are_capped_and_disclosed(self):
        aas = AutoScaling()
        names = tuple("gsi%02d" % i for i in range(d._AAS_MAX_INDEX_RESOURCES + 5))
        out = d._describe_autoscaling_config("tbl1", names, aas=aas)
        self.assertTrue(out["index_resources_truncated"])
        self.assertEqual(len(out["resources_requested"]), d._AAS_MAX_INDEX_RESOURCES + 1)

    def test_on_demand_table_costs_zero_calls(self):
        aas = AutoScaling()
        out = d._describe_autoscaling_config("tbl1", (), aas=aas, billing_mode="PAY_PER_REQUEST")
        self.assertEqual(out["status"], "not_applicable")
        self.assertEqual(out["autoscaling_state"], "not_applicable")
        self.assertEqual(aas.calls, [])

    def test_permission_denial_is_unavailable_not_unconfigured(self):
        aas = AutoScaling(target_error=denied())
        out = d._describe_autoscaling_config("tbl1", (), aas=aas)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(out["autoscaling_state"], "unknown")
        self.assertEqual(out["error_code"], "AccessDeniedException")
        self.assertIn(d._AAS_TARGET_PERMISSION, out["required_permission"])
        self.assertTrue(out["action_blocked"])

    def test_invalid_index_names_are_dropped_before_any_call(self):
        aas = AutoScaling()
        out = d._describe_autoscaling_config("tbl1", ["ok-index", "bad index", None, 5], aas=aas)
        self.assertEqual(len(out["resources_requested"]), 2)


class KinesisDestination(unittest.TestCase):
    """CloudWatch 가 발행하지 않는 연동 상태 — 1회 읽기, 모름과 '없음' 을 구분한다."""

    def test_exactly_one_read_only_call(self):
        client = Kinesis()
        out = d._describe_kinesis_destination("tbl1", ddb=client)
        self.assertEqual(client.calls, 1)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["destination_count"], 1)

    def test_denial_is_unknown_not_no_integration(self):
        client = Kinesis(error=denied())
        out = d._describe_kinesis_destination("tbl1", ddb=client)
        self.assertEqual(client.calls, 1)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(out["kinesis_destination_state"], "unknown")
        self.assertIn(d._KDS_PERMISSION, out["required_permission"])

    def test_empty_list_is_none_configured_not_unknown(self):
        client = Kinesis(response={"TableName": "tbl1", "KinesisDataStreamDestinations": []})
        out = d._describe_kinesis_destination("tbl1", ddb=client)
        self.assertEqual(out["kinesis_destination_state"], "none_configured")

    def test_other_table_response_is_not_attributed(self):
        client = Kinesis(response={"TableName": "other",
                                   "KinesisDataStreamDestinations": [{"DestinationStatus": "ACTIVE"}]})
        out = d._describe_kinesis_destination("tbl1", ddb=client)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(out["kinesis_destination_state"], "unknown")
        self.assertNotIn("other", json.dumps(out, default=str))

    def test_destination_list_is_capped(self):
        rows = [{"StreamArn": "arn:aws:kinesis:ap-northeast-2:111122223333:stream/s%d" % i,
                 "DestinationStatus": "ACTIVE"} for i in range(d._KDS_MAX_DESTINATIONS + 3)]
        client = Kinesis(response={"TableName": "tbl1", "KinesisDataStreamDestinations": rows})
        out = d._describe_kinesis_destination("tbl1", ddb=client)
        self.assertEqual(client.calls, 1)
        self.assertLessEqual(out["destination_count"], d._KDS_MAX_DESTINATIONS)
        self.assertIn("DESTINATION_LIST_TRUNCATED", out["issues"])


class TableListingBounds(Patched):
    """목록 조회는 유한하고, 상한에 걸린 사실을 전수처럼 보고하지 않는다."""

    def test_cap_argument_is_validated_without_any_api_call(self):
        self.forbid("_get_ddb_client", "_get_cw_client")
        for bad in (0, -1, d._MAX_TABLES_CAP + 1, True, "50", None, 1.5):
            with self.subTest(max_tables=bad):
                out = d.list_dynamodb_tables(max_tables=bad)
                self.assertEqual(out["status"], "invalid_argument")
                self.assertEqual(out["invalid_parameter"], "max_tables")

    def test_include_ttl_must_be_a_real_bool(self):
        self.forbid("_get_ddb_client", "_get_cw_client")
        for bad in ("true", 1, 0, None):
            with self.subTest(include_ttl=bad):
                out = d.list_dynamodb_tables(include_ttl=bad)
                self.assertEqual(out["status"], "invalid_argument")
                self.assertEqual(out["invalid_parameter"], "include_ttl")

    def test_listing_stops_paging_once_the_cap_is_met(self):
        self.forbid("_get_cw_client")
        client = Paged([{"TableNames": ["aaa", "bbb", "ccc"]}, {"TableNames": ["ddd"]}])
        described = []

        def context(name, **_kwargs):
            described.append(name)
            return {"status": "ok", "table_name": name}

        self.patch("_get_ddb_client", lambda: client)
        self.patch("_describe_table_context", context)
        out = d.list_dynamodb_tables(2)
        self.assertEqual(client.pages_served, 1)
        self.assertEqual(described, ["aaa", "bbb"])
        self.assertEqual(out["count"], 2)
        self.assertTrue(out["truncated"])
        self.assertTrue(out["discovered_count_is_lower_bound"])
        self.assertEqual(out["cap"], 2)
        self.assertEqual(out["status"], "partial")

    def test_listing_failure_without_any_name_is_error_not_empty(self):
        self.forbid("_get_cw_client")
        self.patch("_get_ddb_client", lambda: Paged([denied()]))
        out = d.list_dynamodb_tables(5)
        self.assertEqual(out["status"], "error")
        self.assertEqual(out["error_code"], "AccessDeniedException")
        self.assertIn("dynamodb:ListTables", out["required_permission"])

    def test_describe_failure_is_counted_not_silently_zero(self):
        self.forbid("_get_cw_client")
        self.patch("_get_ddb_client", lambda: Paged([{"TableNames": ["aaa", "bbb"]}]))
        self.patch("_describe_table_context",
                   lambda name, **_k: ({"status": "ok", "table_name": name} if name == "aaa"
                                       else {"status": "error", "error": "Boom",
                                             "error_code": None}))
        out = d.list_dynamodb_tables(10)
        self.assertEqual(out["describe_failed"], 1)
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["count"], 2)


class MissingIsNotZero(unittest.TestCase):
    """결측·비정상 수치를 0 이나 성공으로 바꾸지 않는다."""

    def fetch(self, values, status="Complete", timestamps=None):
        queries = [("key", "ConsumedReadCapacityUnits", [], "Sum")]

        class _CW:
            def get_metric_data(_self, **kwargs):
                stamps = ([START + timedelta(minutes=i) for i in range(len(values))]
                          if timestamps is None else timestamps)
                return {"MetricDataResults": [{"Id": "q0", "StatusCode": status,
                                               "Values": list(values), "Timestamps": stamps}]}
        return d._fetch(_CW(), queries, START, END)["key"]

    def test_no_datapoint_is_no_data_not_zero(self):
        out = self.fetch([])
        self.assertEqual(out["status"], "no_data")
        self.assertIsNone(out["value"])
        self.assertEqual(out["datapoints"], 0)

    def test_window_sum_is_the_whole_window(self):
        out = self.fetch([2.0, 3.0])
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["value"], 5.0)
        self.assertEqual(out["aggregation"], "window_sum")
        self.assertTrue(out["complete"])

    def test_non_numeric_or_negative_is_error_not_a_value(self):
        for bad in (True, float("nan"), float("inf"), -1, "2", None):
            with self.subTest(value=repr(bad)):
                out = self.fetch([bad])
                self.assertEqual(out["status"], "error")
                self.assertIsNone(out["value"])
                self.assertIn("INVALID_NUMERIC", out["issues"])

    def test_points_outside_the_window_are_rejected(self):
        out = self.fetch([5.0], timestamps=[END + timedelta(minutes=1)])
        self.assertEqual(out["status"], "error")
        self.assertIn("OUT_OF_WINDOW", out["issues"])

    def test_duplicate_timestamp_is_dropped_not_summed_twice(self):
        out = self.fetch([2.0, 2.0], timestamps=[START, START])
        self.assertEqual(out["value"], 2.0)
        self.assertEqual(out["datapoints"], 1)
        self.assertIn("DUPLICATE_TIMESTAMP", out["issues"])

    def test_naive_timestamp_is_rejected(self):
        out = self.fetch([5.0], timestamps=[START.replace(tzinfo=None)])
        self.assertIn("INVALID_TIMESTAMP", out["issues"])

    def test_incomplete_source_status_is_partial_not_ok(self):
        out = self.fetch([3.0], status="PartialData")
        self.assertEqual(out["status"], "partial")
        self.assertFalse(out["complete"])
        self.assertIn("SOURCE_STATUS:PartialData", out["issues"])

    def test_fetch_failure_is_error_not_zero(self):
        class _CW:
            def get_metric_data(_self, **_kwargs):
                raise denied()
        out = d._fetch(_CW(), [("key", "ConsumedReadCapacityUnits", [], "Sum")], START, END)["key"]
        self.assertEqual(out["status"], "error")
        self.assertIsNone(out["value"])
        self.assertTrue(any(i.startswith("PAGE_FETCH_FAILED") for i in out["issues"]))

    def test_duplicate_query_key_is_refused_outright(self):
        queries = [("key", "ConsumedReadCapacityUnits", [], "Sum"),
                   ("key", "ConsumedReadCapacityUnits", [], "Sum")]

        class _CW:
            def get_metric_data(_self, **_kwargs):
                raise AssertionError("중복 키를 조회해서는 안 된다")
        out = d._fetch(_CW(), queries, START, END)["key"]
        self.assertEqual(out["status"], "error")
        self.assertIn("DUPLICATE_QUERY_KEY", out["issues"])


class WindowAndTargetGuards(Patched):
    """잘못된 인자는 조회 전에 거부한다 — CloudWatch 는 오타에 '데이터 없음'을 돌려준다."""

    def test_bad_window_is_rejected_before_any_call(self):
        self.forbid("_get_cw_client", "_get_ddb_client", "_get_service_quotas_client")
        for bad in (0, -5, d._MAX_WINDOW_MINUTES + 1, True, "30", None):
            with self.subTest(period_minutes=bad):
                out = d.get_dynamodb_account_metrics(bad)
                self.assertEqual(out["status"], "invalid_argument")
                self.assertEqual(out["invalid_parameter"], "period_minutes")

    def test_bad_target_is_rejected_before_any_call(self):
        self.forbid("_get_cw_client", "_get_ddb_client")
        for bad in ("", "ab", "bad name", "x" * 256, "tbl\n", None, 5):
            with self.subTest(table_name=repr(bad)):
                out = d.get_dynamodb_table_metrics(bad, 30)
                self.assertEqual(out["status"], "invalid_target")
                self.assertEqual(out["invalid_parameter"], "table_name")

    def test_optional_index_name_is_none_by_default_and_validated_when_given(self):
        self.forbid("_get_cw_client", "_get_ddb_client")
        signature = inspect.signature(d.get_dynamodb_gsi_metrics)
        self.assertIsNone(signature.parameters["index_name"].default)
        out = d.get_dynamodb_gsi_metrics("tbl1", "bad index")
        self.assertEqual(out["status"], "invalid_target")
        self.assertEqual(out["invalid_parameter"], "index_name")

    def test_max_indexes_is_bounded(self):
        self.forbid("_get_cw_client", "_get_ddb_client")
        for bad in (0, -1, 51, True, "10", None, 1.5):
            with self.subTest(max_indexes=bad):
                out = d.get_dynamodb_gsi_metrics("tbl1", None, 30, bad)
                self.assertEqual(out["status"], "invalid_argument")
                self.assertEqual(out["invalid_parameter"], "max_indexes")

    def test_contributor_insights_rejects_bad_target_without_calling(self):
        self.forbid("_get_cw_client", "_get_ddb_client")
        out = d.get_dynamodb_contributor_insights("ab")
        self.assertEqual(out["status"], "invalid_target")
        self.assertEqual(out["invalid_parameter"], "table_name")


class ContributorInsightsUnknown(Patched):
    """실패를 DISABLED 로 단정하지 않는다(과금 기능의 상태를 추측하지 않는다)."""

    def test_denied_is_unknown_with_the_required_permission(self):
        class _DDB:
            def describe_contributor_insights(_self, **_kwargs):
                raise denied()
        self.forbid("_get_cw_client")
        self.patch("_get_ddb_client", lambda: _DDB())
        out = d.get_dynamodb_contributor_insights("tbl1")
        self.assertEqual(out["status"], "UNKNOWN")
        self.assertIn("dynamodb:DescribeContributorInsights", out["required_permission"])
        self.assertIn("DISABLED", out["note"])

    def test_target_mismatch_is_not_attributed(self):
        class _DDB:
            def describe_contributor_insights(_self, **_kwargs):
                return {"TableName": "other", "ContributorInsightsStatus": "ENABLED"}
        self.forbid("_get_cw_client")
        self.patch("_get_ddb_client", lambda: _DDB())
        out = d.get_dynamodb_contributor_insights("tbl1")
        self.assertEqual(out["status"], "UNKNOWN")
        self.assertEqual(out["error"], "ValueError")


class ReadOnlySurface(unittest.TestCase):
    """진단 도구는 상태를 바꾸지 않는다 — 변경 API 이름 자체가 소스에 없어야 한다."""

    FORBIDDEN = ("put_item", "update_item", "delete_item", "batch_write_item",
                 "create_table", "update_table", "delete_table", "update_time_to_live",
                 "enable_kinesis_streaming_destination", "disable_kinesis_streaming_destination",
                 "register_scalable_target", "put_scaling_policy", "delete_scaling_policy",
                 "update_contributor_insights", "put_insight_rule", "tag_resource")

    def test_no_mutating_api_is_referenced(self):
        with open(_MODULE_PATH, encoding="utf-8") as fh:
            source = fh.read()
        for name in self.FORBIDDEN:
            with self.subTest(api=name):
                self.assertNotIn(name + "(", source)


class Authority:
    """권위 응답 전용 DynamoDB 대역(읽기 전용). 실 AWS 호출 없음.

    CloudWatch 지표 결측은 '기능 미설정' 과 '트래픽 없음' 을 구분하지 못한다. 미설정 단정은
    DescribeTable / DescribeKinesisStreamingDestination 의 권위 응답만 근거로 삼는다.
    """

    def __init__(self, table=None, table_error=None, ttl=None, kinesis=None,
                 kinesis_error=None, limits=None, limits_error=None):
        self.table = table or {}
        self.table_error = table_error
        self.ttl = ttl if ttl is not None else {"TimeToLiveStatus": "DISABLED"}
        self.kinesis = kinesis if kinesis is not None else {"KinesisDataStreamDestinations": []}
        self.kinesis_error = kinesis_error
        self.limits = limits if limits is not None else {
            "AccountMaxReadCapacityUnits": 80000, "AccountMaxWriteCapacityUnits": 80000,
            "TableMaxReadCapacityUnits": 40000, "TableMaxWriteCapacityUnits": 40000}
        self.limits_error = limits_error
        self.calls = []

    def describe_table(self, TableName):
        self.calls.append("describe_table")
        if self.table_error:
            raise self.table_error
        return {"Table": dict({"TableName": TableName}, **self.table)}

    def describe_time_to_live(self, TableName):
        self.calls.append("describe_time_to_live")
        return {"TimeToLiveDescription": self.ttl}

    def describe_kinesis_streaming_destination(self, TableName=None, **_kwargs):
        self.calls.append("describe_kinesis_streaming_destination")
        if self.kinesis_error:
            raise self.kinesis_error
        return dict(self.kinesis, TableName=TableName or "tbl1")

    def describe_limits(self):
        self.calls.append("describe_limits")
        if self.limits_error:
            raise self.limits_error
        return dict(self.limits)


class AuthoritativeApplicability(Patched):
    """not_applicable 은 지표 결측이 아니라 권위 응답으로만 단정한다(미확인은 unknown 보존)."""

    def table_cw(self):
        cw = CloudWatch(values={"ConsumedReadCapacityUnits": [60.0],
                                "OnDemandMaxReadRequestUnits": [4000.0]},
                        list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        return cw

    def test_on_demand_not_applicable_requires_authoritative_billing_mode(self):
        self.table_cw()
        self.patch("_get_ddb_client", lambda: Authority(
            table={"BillingModeSummary": {"BillingMode": "PAY_PER_REQUEST"}}))
        out = d.get_dynamodb_table_metrics("tbl1", 30)
        read = out["metrics"]["CapacityUtilization"]["read"]
        self.assertEqual(read["status"], "not_applicable")
        self.assertEqual(out["table_context"]["billing_mode"], "PAY_PER_REQUEST")

    def test_on_demand_without_authority_stays_unknown(self):
        self.table_cw()
        self.patch("_get_ddb_client", lambda: Authority(table_error=denied()))
        out = d.get_dynamodb_table_metrics("tbl1", 30)
        read = out["metrics"]["CapacityUtilization"]["read"]
        self.assertEqual(read["status"], "unknown")
        self.assertNotEqual(read["status"], "not_applicable")
        self.assertEqual(out["table_context"]["status"], "error")
        self.assertNotIn("utilization_percent", read)

    def test_provisioned_metric_gap_is_not_reported_as_on_demand(self):
        self.table_cw()
        self.patch("_get_ddb_client", lambda: Authority(
            table={"BillingModeSummary": {"BillingMode": "PROVISIONED"},
                   "ProvisionedThroughput": {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5}}))
        read = d.get_dynamodb_table_metrics("tbl1", 30)["metrics"]["CapacityUtilization"]["read"]
        self.assertEqual(read["status"], "provisioned_metric_missing")

    def test_stream_not_applicable_only_when_stream_disabled(self):
        cw = CloudWatch(list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority(
            table={"StreamSpecification": {"StreamEnabled": False}}))
        out = d.get_dynamodb_stream_metrics("tbl1", 30)
        self.assertEqual(out["status"], "not_applicable")
        evidence = out["stream_configuration_evidence"]
        self.assertTrue(evidence["authoritative"])
        self.assertIs(evidence["stream_enabled"], False)
        self.assertNotIn("get_metric_data", cw.calls)

    def test_stream_enabled_without_traffic_stays_unknown(self):
        cw = CloudWatch(list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority(
            table={"StreamSpecification": {"StreamEnabled": True, "StreamViewType": "NEW_IMAGE"}}))
        out = d.get_dynamodb_stream_metrics("tbl1", 30)
        self.assertEqual(out["status"], "unknown")
        self.assertIs(out["stream_configuration_evidence"]["stream_enabled"], True)

    def test_stream_unknown_when_describe_table_unavailable(self):
        cw = CloudWatch(list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority(table_error=denied()))
        out = d.get_dynamodb_stream_metrics("tbl1", 30)
        self.assertEqual(out["status"], "unknown")
        evidence = out["stream_configuration_evidence"]
        self.assertFalse(evidence["authoritative"])
        self.assertIsNone(evidence["stream_enabled"])
        self.assertIn("단정하지 않고", evidence["note"])

    def test_replication_not_applicable_requires_both_axes(self):
        cw = CloudWatch(list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority(
            table={"Replicas": []}, kinesis={"KinesisDataStreamDestinations": []}))
        out = d.get_dynamodb_replication_metrics("tbl1", 30)
        self.assertEqual(out["status"], "not_applicable")
        evidence = out["configuration_evidence"]
        self.assertIs(evidence["global_table"]["configured"], False)
        self.assertIs(evidence["kinesis_change_data_capture"]["configured"], False)

    def test_replication_unknown_when_kinesis_axis_unavailable(self):
        cw = CloudWatch(list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority(
            table={"Replicas": []}, kinesis_error=denied()))
        out = d.get_dynamodb_replication_metrics("tbl1", 30)
        self.assertEqual(out["status"], "unknown")
        kds = out["configuration_evidence"]["kinesis_change_data_capture"]
        self.assertFalse(kds["authoritative"])
        self.assertIsNone(kds["configured"])

    def test_replication_unknown_when_global_table_configured(self):
        cw = CloudWatch(list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority(
            table={"Replicas": [{"RegionName": "us-east-1", "ReplicaStatus": "ACTIVE"}]},
            kinesis={"KinesisDataStreamDestinations": []}))
        out = d.get_dynamodb_replication_metrics("tbl1", 30)
        self.assertEqual(out["status"], "unknown")
        self.assertIs(out["configuration_evidence"]["global_table"]["configured"], True)


class CostAccounting(Patched):
    """1회 호출의 실제 API 시도 수와 로컬 상한만 보고하고, 계정 누적 예산은 날조하지 않는다."""

    def test_table_cost_reports_real_attempts_and_local_max(self):
        cw = CloudWatch(values={"ConsumedReadCapacityUnits": [60.0]},
                        list_metrics={"SuccessfulRequestLatency": []})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority())
        cost = d.get_dynamodb_table_metrics("tbl1", 30)["cost"]
        self.assertEqual(cost["get_metric_data_attempts"], cw.calls.count("get_metric_data"))
        self.assertEqual(cost["list_metrics_pages"], cw.calls.count("list_metrics"))
        self.assertTrue(cost["list_metrics_pages_complete"])
        self.assertEqual(cost["describe_calls"]["describe_table"], 1)
        self.assertEqual(cost["describe_calls"]["describe_kinesis_streaming_destination"], 0)
        caps = cost["local_max_per_tool_call"]
        self.assertEqual(caps["queries_per_get_metric_data"], d._MAX_QUERIES_PER_CALL)
        self.assertEqual(caps["pages_per_chunk"], d._MAX_PAGES)
        self.assertEqual(caps["autoscaling_api_calls"], d._AAS_MAX_API_CALLS)

    def test_cost_does_not_claim_account_cumulative_budget(self):
        cw = CloudWatch(values={"ConsumedReadCapacityUnits": [60.0]}, list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority())
        cost = d.get_dynamodb_table_metrics("tbl1", 30)["cost"]
        blob = json.dumps(cost, ensure_ascii=False)
        for forbidden in ("account_cumulative", "global_api_budget", "elapsed_budget"):
            self.assertNotIn(forbidden, blob)
        self.assertIn("누적", cost["note"])

    def test_account_cost_declares_describe_limits_call(self):
        cw = CloudWatch(values={"UserErrors": [2.0]})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority())
        out = d.get_dynamodb_account_metrics(30)
        self.assertEqual(out["cost"]["describe_calls"]["describe_limits"], 1)
        self.assertEqual(out["cost"]["get_metric_data_attempts"],
                         cw.calls.count("get_metric_data"))
        self.assertIn("호출 간격 제한은 현재 구현되어 있지 않다", out["cost"]["note"])

    def test_describe_limits_off_is_declared_not_called(self):
        cw = CloudWatch(values={"UserErrors": [2.0]})
        self.patch("_get_cw_client", lambda: cw)
        self.forbid("_get_ddb_client")
        out = d.get_dynamodb_account_metrics(30, include_limits=False)
        self.assertEqual(out["cost"]["describe_calls"]["describe_limits"], 0)
        self.assertEqual(out["account_limits"]["status"], "skipped")

    def test_describe_limits_throttle_is_disclosed_not_absence(self):
        cw = CloudWatch(values={"UserErrors": [2.0]})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client",
                   lambda: Authority(limits_error=denied("ThrottlingException")))
        limits = d.get_dynamodb_account_metrics(30)["account_limits"]
        self.assertTrue(limits["throttled"])
        self.assertIs(limits["limits_known"], False)
        self.assertEqual(limits["retry_after_seconds"], d._LIMITS_MIN_CALL_INTERVAL_SECONDS)
        self.assertNotIn("account_max_read_capacity_units", limits)


class UnitProvenance(Patched):
    """unit 은 카탈로그 기대값이며 응답으로 검증된 값이 아니다 — 기존 키는 보존한다."""

    def test_table_entries_declare_catalog_unit_not_verified(self):
        cw = CloudWatch(values={"ConsumedReadCapacityUnits": [60.0]}, list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority())
        entry = d.get_dynamodb_table_metrics("tbl1", 30)["metrics"]["ConsumedReadCapacityUnits"]
        self.assertEqual(entry["unit"], "Count")
        self.assertEqual(entry["unit_source"], "catalog_expected_not_requested")
        self.assertIs(entry["unit_verified"], False)

    def test_unit_is_not_bound_into_the_request(self):
        cw = CloudWatch(values={"ConsumedReadCapacityUnits": [60.0]}, list_metrics={})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority())
        d.get_dynamodb_table_metrics("tbl1", 30)
        self.assertTrue(cw.queries)
        for query in cw.queries:
            with self.subTest(metric=query["MetricStat"]["Metric"]["MetricName"]):
                self.assertNotIn("Unit", query["MetricStat"])

    def test_account_entries_declare_unit_provenance(self):
        cw = CloudWatch(values={"UserErrors": [2.0]})
        self.patch("_get_cw_client", lambda: cw)
        self.patch("_get_ddb_client", lambda: Authority())
        entry = d.get_dynamodb_account_metrics(30)["metrics"]["UserErrors"]
        self.assertEqual(entry["unit"], "Count")
        self.assertEqual(entry["unit_source"], "catalog_expected_not_requested")
        self.assertIs(entry["unit_verified"], False)


class DedupContract(unittest.TestCase):
    """같은 타임스탬프를 두 번 받아도 Sum 을 과대계상하지 않는다(중복은 공시한다)."""

    class Duplicating:
        def __init__(self, stamp):
            self.stamp = stamp
            self.calls = 0

        def get_metric_data(self, **kwargs):
            self.calls += 1
            return {"MetricDataResults": [
                {"Id": query["Id"], "StatusCode": "Complete", "Values": [10.0, 10.0],
                 "Timestamps": [self.stamp, self.stamp]}
                for query in kwargs["MetricDataQueries"]]}

    def test_duplicate_timestamp_is_counted_once_and_disclosed(self):
        cw = self.Duplicating(START + timedelta(minutes=1))
        meta = {}
        result = d._fetch(cw, [(("k",), "ConsumedReadCapacityUnits", [], "Sum")], START, END, meta)
        entry = result[("k",)]
        self.assertEqual(entry["value"], 10.0)
        self.assertEqual(entry["datapoints"], 1)
        self.assertIn("DUPLICATE_TIMESTAMP", entry["issues"])
        self.assertIs(entry["complete"], False)
        self.assertEqual(meta["get_metric_data_attempts"], cw.calls)


if __name__ == "__main__":
    unittest.main()
