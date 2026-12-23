"""DynamoDB 수집 완전성 보강(2026-10-25)의 오프라인 검증.

AWS 를 호출하지 않는다 — DynamoDB 컨트롤플레인은 botocore Stubber(실제 API 모델)로 고정하고
CloudWatch 는 호출 기록용 하네스로 대체한다. 스터브에 없는 호출이 생기면 테스트가 실패한다.

이 파일이 고정하는 계약(기존 test_dynamodb_diagnostic_tools.py 의 차원/통계 계약과 별개):
  - 무효한 대상/창 입력은 API 를 호출하지 않고 invalid_target / invalid_argument 로 거부된다
  - 모든 지표 도구가 관측 창 시작/종료·수집 시각·비원자성을 결과에 남긴다
  - ListMetrics 실패(권한/스로틀)는 "미발행(해당 없음)" 이 아니라 discovery_error 로 구분된다
  - DescribeTable 이 PROVISIONED 인데 Provisioned 지표가 결측이면 온디맨드로 단정하지 않는다
  - TTL 비활성으로 당연한 결측과 TTL 활성인데 삭제 없음을 구분한다
  - 스로틀 총합과 원인별 합의 차이(unattributed)를 결측 0 치환 없이 공시한다
  - 테이블/인덱스 메타데이터는 GSI/LSI 개별 크기·아이템 수까지 반환하고 상한 초과를 공시한다
  - Contributor Insights 모드는 공식 ContributorInsightsMode 를 1순위로 쓰고 대상(테이블/GSI)을 분리한다
실행: python -m unittest tests.test_completeness_DynamoDB   (ai-agent 디렉터리에서)
"""

import importlib.util
from datetime import timedelta
import os
import sys
import types
import unittest

import boto3
from botocore.stub import Stubber

FAKE_KEY_VALUE = "t"  # moto/스텁용 가짜 AWS 키 값

os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

_HERE = os.path.dirname(os.path.abspath(__file__))
_TOOLS = os.path.join(os.path.dirname(_HERE), "tools")
_MODULE_PATH = os.path.join(_TOOLS, "dynamodb_diagnostic_tools.py")

_AGENT_DIR = os.path.dirname(_HERE)
if _AGENT_DIR not in sys.path:
    # 제품 모듈이 'from tools.…' 로 패키지 경로를 쓴다. pytest prepend 모드는 tests/ 만
    # sys.path 에 넣으므로, 단독 수집에서도 tools 패키지를 찾게 ai-agent 를 추가한다.
    sys.path.insert(0, _AGENT_DIR)

if "strands" not in sys.modules:  # 런타임 전용 의존성 — 데코레이터만 통과시킨다.
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub

_spec = importlib.util.spec_from_file_location("ddb_tools_completeness", _MODULE_PATH)
ddb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ddb)


class CloudWatchHarness:
    """ListMetrics / GetMetricData 를 기록하는 대역. list_metrics_error 로 탐색 실패를 재현한다."""

    def __init__(self, values=None, list_metrics=None, list_metrics_error=None):
        self.values = values or {}
        self.list_metrics = list_metrics or {}
        self.list_metrics_error = list_metrics_error
        self.queries = []
        self.calls = []

    def get_paginator(self, name):
        assert name == "list_metrics"
        self.calls.append("list_metrics")
        outer = self

        class Paginator:
            def paginate(self, **kwargs):
                if outer.list_metrics_error:
                    raise outer.list_metrics_error
                yield {"Metrics": outer.list_metrics.get(kwargs["MetricName"], [])}

        return Paginator()

    def get_metric_data(self, **kwargs):
        self.calls.append("get_metric_data")
        self.queries.extend(kwargs["MetricDataQueries"])
        results = []
        for query in kwargs["MetricDataQueries"]:
            name = query["MetricStat"]["Metric"]["MetricName"]
            values = list(self.values.get(name, []))
            results.append({"Id": query["Id"], "StatusCode": "Complete", "Values": values,
                            "Timestamps": [kwargs["StartTime"] + timedelta(seconds=ddb._period_for(name)*i) for i in range(len(values))]})
        return {"MetricDataResults": results}


def ddb_client():
    return boto3.client("dynamodb", region_name="ap-northeast-2",
                        aws_access_key_id=FAKE_KEY_VALUE, aws_secret_access_key=FAKE_KEY_VALUE)


def no_ddb_client(test):
    """DynamoDB 호출이 전혀 없어야 하는 경로를 고정한다."""
    def _fail():
        raise AssertionError("이 경로에서는 DynamoDB 클라이언트를 만들지 않아야 한다")
    ddb._get_ddb_client = _fail


def no_cw_client(test):
    def _fail():
        raise AssertionError("이 경로에서는 CloudWatch 클라이언트를 만들지 않아야 한다")
    ddb._get_cw_client = _fail


class InputGuards(unittest.TestCase):
    """잘못된 대상으로 조회하면 CloudWatch 가 '데이터 없음' 을 돌려줘 결측으로 오진된다 — 먼저 막는다."""

    def setUp(self):
        no_cw_client(self)
        no_ddb_client(self)

    def test_invalid_table_name_is_rejected_without_api_call(self):
        for bad in ("", "ab", "bad name", "x" * 256, None, 5):
            out = ddb.get_dynamodb_table_metrics(bad, 30)
            self.assertEqual(out["status"], "invalid_target", bad)
            self.assertEqual(out["invalid_parameter"], "table_name")

    def test_invalid_index_name_is_rejected(self):
        out = ddb.get_dynamodb_gsi_metrics("tbl1", "bad index")
        self.assertEqual(out["status"], "invalid_target")
        self.assertEqual(out["invalid_parameter"], "index_name")

    def test_window_bounds_are_enforced(self):
        for bad in (0, -5, 1441, True, "30"):
            out = ddb.get_dynamodb_account_metrics(bad)
            self.assertEqual(out["status"], "invalid_argument", bad)
            self.assertEqual(out["invalid_parameter"], "period_minutes")

    def test_stream_vector_replication_validate_target(self):
        for fn in (ddb.get_dynamodb_stream_metrics, ddb.get_dynamodb_vector_index_metrics,
                   ddb.get_dynamodb_replication_metrics, ddb.get_dynamodb_contributor_insights):
            out = fn("a")
            self.assertEqual(out["status"], "invalid_target", fn.__name__)

    def test_table_cap_argument_is_bounded(self):
        out = ddb.list_dynamodb_tables(max_tables=0)
        self.assertEqual(out["status"], "invalid_argument")
        out = ddb.list_dynamodb_tables(max_tables=10 ** 6)
        self.assertEqual(out["status"], "invalid_argument")


def stub_context(test, table="tbl1", billing_mode="PROVISIONED", gsis=(), ttl_status="DISABLED",
                 with_ttl=True, describe_error=None):
    client = ddb_client()
    stubber = Stubber(client)
    if describe_error:
        stubber.add_client_error("describe_table", service_error_code=describe_error,
                                 http_status_code=400)
    else:
        desc = {"TableName": table, "TableStatus": "ACTIVE", "ItemCount": 42,
                "TableSizeBytes": 4096, "BillingModeSummary": {"BillingMode": billing_mode},
                "ProvisionedThroughput": {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5},
                "TableClassSummary": {"TableClass": "STANDARD"}}
        if gsis:
            desc["GlobalSecondaryIndexes"] = list(gsis)
        stubber.add_response("describe_table", {"Table": desc}, {"TableName": table})
        if with_ttl:
            stubber.add_response("describe_time_to_live",
                                 {"TimeToLiveDescription": {"TimeToLiveStatus": ttl_status,
                                                            "AttributeName": "expires_at"}},
                                 {"TableName": table})
    stubber.activate()
    test.addCleanup(stubber.deactivate)
    ddb._get_ddb_client = lambda: client
    return stubber


def stub_stream_authority(test, table="tbl1", stream_enabled=True):
    """조합 미발행 분기가 읽는 StreamSpecification 권위 응답만 botocore Stubber 로 고정한다.

    이 분기는 DescribeTable 1회를 실제로 호출하므로 stub 하지 않으면 오프라인에서 실제
    엔드포인트로 나간다. 스트림이 활성(StreamEnabled=True)인데 Operation+StreamLabel 조합이
    발행되지 않은 상태 — 즉 '미발행이 미설정 증거가 아니다' 를 그대로 재현한다.
    """
    client = ddb_client()
    stubber = Stubber(client)
    desc = {"TableName": table, "TableStatus": "ACTIVE", "ItemCount": 7,
            "TableSizeBytes": 1024, "BillingModeSummary": {"BillingMode": "PROVISIONED"},
            "ProvisionedThroughput": {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5},
            "StreamSpecification": {"StreamEnabled": stream_enabled,
                                    "StreamViewType": "NEW_AND_OLD_IMAGES"},
            "LatestStreamLabel": "2026-11-05T00:00:00.000"}
    if not stream_enabled:
        desc["StreamSpecification"] = {"StreamEnabled": False}
        desc.pop("LatestStreamLabel")
    stubber.add_response("describe_table", {"Table": desc}, {"TableName": table})
    stubber.activate()
    test.addCleanup(stubber.deactivate)
    ddb._get_ddb_client = lambda: client
    return stubber


class ObservationWindow(unittest.TestCase):
    def test_table_metrics_report_window_and_non_atomicity(self):
        harness = CloudWatchHarness(values={"ConsumedReadCapacityUnits": [1.0]})
        ddb._get_cw_client = lambda: harness
        stub_context(self)
        out = ddb.get_dynamodb_table_metrics("tbl1", 30)
        observation = out["observation"]
        self.assertEqual(observation["window_seconds"], 1800)
        self.assertLess(observation["window_start_utc"], observation["window_end_utc"])
        self.assertIn("원자적 snapshot 이 아니다", observation["atomicity"])
        self.assertIn("collected_at_utc", observation)

    def test_metadata_tool_reports_collection_time(self):
        client = ddb_client()
        stubber = Stubber(client)
        stubber.add_response("list_tables", {"TableNames": []}, {})
        stubber.activate()
        self.addCleanup(stubber.deactivate)
        ddb._get_ddb_client = lambda: client
        out = ddb.list_dynamodb_tables()
        self.assertIn("collected_at_utc", out["observation"])
        self.assertEqual(out["count"], 0)
        self.assertFalse(out["truncated"])


class DiscoveryFailureSeparation(unittest.TestCase):
    """ListMetrics 실패를 '조합 미발행' 과 섞으면 권한 사고가 '정상(해당 없음)' 으로 보고된다."""

    def failing_harness(self):
        return CloudWatchHarness(values={"ConsumedReadCapacityUnits": [1.0]},
                                 list_metrics_error=RuntimeError("AccessDenied"))

    def test_table_operation_group_reports_discovery_error(self):
        harness = self.failing_harness()
        ddb._get_cw_client = lambda: harness
        stub_context(self)
        out = ddb.get_dynamodb_table_metrics("tbl1", 30)
        self.assertEqual(out["metrics"]["ThrottledRequests"]["status"], "discovery_error")
        self.assertEqual(out["dimension_discovery"]["ThrottledRequests"]["status"], "error")
        self.assertEqual(out["dimension_discovery"]["ThrottledRequests"]["error"], "RuntimeError")
        self.assertNotIn("AccessDenied", out["dimension_discovery"]["ThrottledRequests"]["error"])
        self.assertEqual(out["metrics"]["ConsumedWriteCapacityUnits_by_source"]["status"],
                         "discovery_error")

    def test_stream_tool_separates_error_from_not_applicable(self):
        ddb._get_cw_client = lambda: self.failing_harness()
        out = ddb.get_dynamodb_stream_metrics("tbl1", 30)
        self.assertEqual(out["status"], "discovery_error")
        self.assertIn("미확인", out["note"])

        ddb._get_cw_client = lambda: CloudWatchHarness()
        stub_stream_authority(self)
        out = ddb.get_dynamodb_stream_metrics("tbl1", 30)
        self.assertEqual(out["status"], "unknown")

    def test_vector_and_replication_tools_separate_error(self):
        ddb._get_cw_client = lambda: self.failing_harness()
        self.assertEqual(ddb.get_dynamodb_vector_index_metrics("tbl1", 30)["status"],
                         "discovery_error")
        self.assertEqual(ddb.get_dynamodb_replication_metrics("tbl1", 30)["status"],
                         "discovery_error")


class BillingModeReconciliation(unittest.TestCase):
    """지표 결측에 기반한 '온디맨드 추정' 이 PROVISIONED 테이블에 잘못 적용되는 것을 막는다."""

    def run_table(self, billing_mode, provisioned_values):
        harness = CloudWatchHarness(values={"ConsumedReadCapacityUnits": [10.0],
                                            "ProvisionedReadCapacityUnits": provisioned_values})
        ddb._get_cw_client = lambda: harness
        stub_context(self, billing_mode=billing_mode)
        return ddb.get_dynamodb_table_metrics("tbl1", 30)

    def test_provisioned_table_with_missing_metric_is_not_called_on_demand(self):
        out = self.run_table("PROVISIONED", [])
        read = out["metrics"]["CapacityUtilization"]["read"]
        self.assertEqual(read["status"], "provisioned_metric_missing")
        self.assertEqual(read["billing_mode_authoritative"], "PROVISIONED")
        self.assertIn("온디맨드가 아니라", read["note"])

    def test_on_demand_table_keeps_not_applicable_with_authority(self):
        out = self.run_table("PAY_PER_REQUEST", [])
        read = out["metrics"]["CapacityUtilization"]["read"]
        self.assertEqual(read["status"], "not_applicable")
        self.assertEqual(read["billing_mode_authoritative"], "PAY_PER_REQUEST")

    def test_context_can_be_skipped_and_is_disclosed(self):
        harness = CloudWatchHarness(values={"ConsumedReadCapacityUnits": [10.0]})
        ddb._get_cw_client = lambda: harness
        no_ddb_client(self)
        out = ddb.get_dynamodb_table_metrics("tbl1", 30, include_table_context=False)
        self.assertEqual(out["table_context"]["status"], "skipped")
        self.assertIn("단정할 수 없다", out["table_context"]["note"])

    def test_describe_failure_is_error_not_silent_default(self):
        harness = CloudWatchHarness(values={"ConsumedReadCapacityUnits": [10.0]})
        ddb._get_cw_client = lambda: harness
        stub_context(self, describe_error="AccessDeniedException")
        out = ddb.get_dynamodb_table_metrics("tbl1", 30)
        self.assertEqual(out["table_context"]["status"], "error")
        self.assertEqual(out["table_context"]["error_code"], "AccessDeniedException")
        self.assertNotIn("billing_mode_authoritative", out["metrics"]["CapacityUtilization"]["read"])


class TtlInterpretation(unittest.TestCase):
    def run_table(self, ttl_status, deleted_values):
        harness = CloudWatchHarness(values={"ConsumedReadCapacityUnits": [1.0],
                                            "TimeToLiveDeletedItemCount": deleted_values})
        ddb._get_cw_client = lambda: harness
        stub_context(self, ttl_status=ttl_status)
        return ddb.get_dynamodb_table_metrics("tbl1", 30)

    def test_disabled_ttl_missing_metric_is_not_zero_deletions(self):
        out = self.run_table("DISABLED", [])
        context = out["metrics"]["TimeToLiveDeletedItemCount_context"]
        self.assertEqual(out["metrics"]["TimeToLiveDeletedItemCount"]["status"], "no_data")
        self.assertIn("해당 없음", context["interpretation"])

    def test_enabled_ttl_without_datapoints_is_distinguished(self):
        out = self.run_table("ENABLED", [])
        context = out["metrics"]["TimeToLiveDeletedItemCount_context"]
        self.assertIn("활성", context["interpretation"])
        self.assertEqual(context["attribute_name"], "expires_at")

    def test_enabled_ttl_with_deletions_is_reported(self):
        out = self.run_table("ENABLED", [3.0, 4.0])
        self.assertEqual(out["metrics"]["TimeToLiveDeletedItemCount"]["value"], 7.0)
        self.assertIn("실제 삭제 건수",
                      out["metrics"]["TimeToLiveDeletedItemCount_context"]["interpretation"])


class ThrottleCauseAttribution(unittest.TestCase):
    def test_unattributed_throttles_are_disclosed_not_zero_filled(self):
        harness = CloudWatchHarness(values={"ReadThrottleEvents": [10.0],
                                            "WriteThrottleEvents": [0.0],
                                            "ReadKeyRangeThroughputThrottleEvents": [4.0]})
        ddb._get_cw_client = lambda: harness
        stub_context(self)
        out = ddb.get_dynamodb_table_metrics("tbl1", 30)
        breakdown = out["metrics"]["ThrottleStatus"]["cause_breakdown"]
        self.assertEqual(breakdown["observed_cause_sum"], 4.0)
        self.assertIsNone(breakdown["unattributed"])
        self.assertEqual(breakdown["observed_difference"], 6.0)
        self.assertFalse(breakdown["comparison_complete"])
        self.assertIn("ReadProvisionedThroughputThrottleEvents", breakdown["unknown_cause_metrics"])
        self.assertIn("0 으로 단정하지 않는다", breakdown["note"])


class TableMetadataDepth(unittest.TestCase):
    """DY-011 공백: GSI/LSI 개수만 제공하던 메타데이터를 인덱스별 크기/아이템 수까지 확장."""

    def stub_tables(self, names, gsis=(), lsis=(), describe_fail=()):
        client = ddb_client()
        stubber = Stubber(client)
        stubber.add_response("list_tables", {"TableNames": list(names)}, {})
        return client, stubber

    def test_per_index_size_and_item_count_are_returned(self):
        client, stubber = self.stub_tables(["tbl1"])
        gsi = {"IndexName": "gsi1", "IndexStatus": "ACTIVE", "Backfilling": True,
               "ItemCount": 7, "IndexSizeBytes": 2048,
               "Projection": {"ProjectionType": "ALL"},
               "ProvisionedThroughput": {"ReadCapacityUnits": 2, "WriteCapacityUnits": 3}}
        lsi = {"IndexName": "lsi1", "ItemCount": 2, "IndexSizeBytes": 1024,
               "Projection": {"ProjectionType": "KEYS_ONLY"}}
        stubber.add_response("describe_table",
                             {"Table": {"TableName": "tbl1", "TableStatus": "ACTIVE",
                                        "ItemCount": 10, "TableSizeBytes": 8192,
                                        "BillingModeSummary": {"BillingMode": "PROVISIONED"},
                                        "ProvisionedThroughput": {"ReadCapacityUnits": 5,
                                                                  "WriteCapacityUnits": 5},
                                        "GlobalSecondaryIndexes": [gsi],
                                        "LocalSecondaryIndexes": [lsi],
                                        "TableClassSummary": {"TableClass": "STANDARD_INFREQUENT_ACCESS"}}},
                             {"TableName": "tbl1"})
        stubber.activate()
        self.addCleanup(stubber.deactivate)
        ddb._get_ddb_client = lambda: client
        out = ddb.list_dynamodb_tables()
        table = out["tables"][0]
        self.assertEqual(table["table_class"], "STANDARD_INFREQUENT_ACCESS")
        self.assertEqual(table["gsi_count"], 1)
        index = table["global_secondary_indexes"][0]
        self.assertEqual(index["item_count"], 7)
        self.assertEqual(index["size_bytes"], 2048)
        self.assertTrue(index["backfilling"])
        self.assertEqual(index["read_capacity"], 2)
        self.assertEqual(table["local_secondary_indexes"][0]["size_mb"], 0.0)
        self.assertTrue(table["approximate_metadata"])
        self.assertFalse(out["truncated"])

    def test_cap_truncation_is_disclosed_and_adjustable(self):
        client, stubber = self.stub_tables(["tbl1", "tbl2", "tbl3"])
        stubber.add_response("describe_table",
                             {"Table": {"TableName": "tbl1", "TableStatus": "ACTIVE",
                                        "ItemCount": 1, "TableSizeBytes": 1,
                                        "ProvisionedThroughput": {"ReadCapacityUnits": 1,
                                                                  "WriteCapacityUnits": 1}}},
                             {"TableName": "tbl1"})
        stubber.add_response("describe_time_to_live",
                             {"TimeToLiveDescription": {"TimeToLiveStatus": "DISABLED"}},
                             {"TableName": "tbl1"})
        stubber.activate()
        self.addCleanup(stubber.deactivate)
        ddb._get_ddb_client = lambda: client
        out = ddb.list_dynamodb_tables(max_tables=1, include_ttl=True)
        self.assertEqual(out["status"], "partial")
        self.assertTrue(out["truncated"])
        self.assertEqual(out["total_discovered"], 2)
        self.assertTrue(out["discovered_count_is_lower_bound"])
        self.assertIn("전수 목록이 아니다", out["note"])
        self.assertEqual(out["tables"][0]["time_to_live"]["ttl_status"], "DISABLED")

    def test_describe_failure_is_recorded_per_table(self):
        client, stubber = self.stub_tables(["tbl1"])
        stubber.add_client_error("describe_table", service_error_code="ResourceNotFoundException",
                                 http_status_code=400)
        stubber.activate()
        self.addCleanup(stubber.deactivate)
        ddb._get_ddb_client = lambda: client
        out = ddb.list_dynamodb_tables()
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["describe_failed"], 1)
        self.assertEqual(out["tables"][0]["error_code"], "ResourceNotFoundException")

    def test_list_tables_failure_is_not_empty_result(self):
        client = ddb_client()
        stubber = Stubber(client)
        stubber.add_client_error("list_tables", service_error_code="AccessDeniedException",
                                 http_status_code=400)
        stubber.activate()
        self.addCleanup(stubber.deactivate)
        ddb._get_ddb_client = lambda: client
        out = ddb.list_dynamodb_tables()
        self.assertEqual(out["status"], "error")
        self.assertEqual(out["error_code"], "AccessDeniedException")
        self.assertNotIn("tables", out)


class ContributorInsightsIdentification(unittest.TestCase):
    """DY-034: 모드·대상을 규칙명 추론이 아니라 공식 응답 필드로 식별한다."""

    def describe(self, response, request=None):
        client = ddb_client()
        stubber = Stubber(client)
        stubber.add_response("describe_contributor_insights", response,
                             request or {"TableName": "tbl1"})
        stubber.activate()
        self.addCleanup(stubber.deactivate)
        ddb._get_ddb_client = lambda: client
        return client

    def test_official_mode_field_takes_priority_over_rule_name(self):
        self.describe({"TableName": "tbl1", "ContributorInsightsStatus": "ENABLED",
                       "ContributorInsightsMode": "ACCESSED_AND_THROTTLED_KEYS",
                       "ContributorInsightsRuleList":
                           ["DynamoDBContributorInsights-PKT-tbl1-1760000000000"]})
        out = ddb.get_dynamodb_contributor_insights("tbl1")
        self.assertEqual(out["mode"], "accessed and throttled keys")
        self.assertEqual(out["mode_source"], "ContributorInsightsMode")
        self.assertEqual(out["mode_official"], "ACCESSED_AND_THROTTLED_KEYS")
        self.assertEqual(out["scope"], "table")

    def test_rule_inference_is_used_only_without_official_mode(self):
        self.describe({"TableName": "tbl1", "ContributorInsightsStatus": "ENABLED",
                       "ContributorInsightsRuleList":
                           ["DynamoDBContributorInsights-PKT-tbl1-1760000000000"]})
        out = ddb.get_dynamodb_contributor_insights("tbl1")
        self.assertEqual(out["mode"], "throttled keys")
        self.assertEqual(out["mode_source"], "rule_name_inference")

    def test_gsi_scope_is_requested_and_labelled(self):
        self.describe({"TableName": "tbl1", "IndexName": "gsi1",
                       "ContributorInsightsStatus": "DISABLED",
                       "ContributorInsightsRuleList": []},
                      {"TableName": "tbl1", "IndexName": "gsi1"})
        out = ddb.get_dynamodb_contributor_insights("tbl1", "gsi1")
        self.assertEqual(out["scope"], "gsi")
        self.assertEqual(out["index_name"], "gsi1")
        self.assertIn("개별적으로 활성화", out["coverage_note"])

    def test_unknown_status_is_not_treated_as_enabled_or_disabled(self):
        self.describe({"TableName": "tbl1", "ContributorInsightsStatus": "SOMETHING_NEW",
                       "ContributorInsightsRuleList": []})
        out = ddb.get_dynamodb_contributor_insights("tbl1")
        self.assertFalse(out["status_known"])
        self.assertIn("단정하지 않는다", out["status_note"])

    def test_failure_exception_is_surfaced(self):
        self.describe({"TableName": "tbl1", "ContributorInsightsStatus": "FAILED",
                       "FailureException": {"ExceptionName": "LimitExceededException",
                                            "ExceptionDescription": "too many rules"},
                       "ContributorInsightsRuleList": []})
        out = ddb.get_dynamodb_contributor_insights("tbl1")
        self.assertEqual(out["failure_exception"]["ExceptionName"], "LimitExceededException")
        self.assertNotIn("ExceptionDescription", out["failure_exception"])

    def test_api_error_is_unknown_not_disabled(self):
        client = ddb_client()
        stubber = Stubber(client)
        stubber.add_client_error("describe_contributor_insights",
                                 service_error_code="AccessDeniedException", http_status_code=400)
        stubber.activate()
        self.addCleanup(stubber.deactivate)
        ddb._get_ddb_client = lambda: client
        out = ddb.get_dynamodb_contributor_insights("tbl1")
        self.assertEqual(out["status"], "UNKNOWN")
        self.assertEqual(out["error_code"], "AccessDeniedException")
        self.assertIn("단정하지 않는다", out["note"])


class UsageQuotaTool(unittest.TestCase):
    """같은 (네임스페이스, 지표, 차원, 통계)을 두 경로가 가리키면 GetMetricData 를 중복 과금한다."""

    def test_duplicate_resolution_is_queried_once(self):
        harness = CloudWatchHarness(
            values={"TableCount": [12.0]},
            list_metrics={"TableCount": [{"Namespace": "AWS/DynamoDB", "MetricName": "TableCount",
                                          "Dimensions": []}]})
        ddb._get_cw_client = lambda: harness
        ddb._resolve_usage_metric_sources = lambda client: [
            {"quota_name": "Table count", "quota_code": "L-F98FE922", "namespace": "AWS/DynamoDB",
             "metric_name": "TableCount", "dimensions": [], "recommended_statistic": "Maximum"}]
        ddb._get_service_quotas_client = lambda: object()
        os.environ["DBOPS_DDB_USAGE_METRICS"] = "enabled"
        self.addCleanup(os.environ.pop, "DBOPS_DDB_USAGE_METRICS", None)
        out = ddb.get_dynamodb_usage_quota_metrics(30)
        self.assertEqual(out["status"], "partial")  # Other usage metrics were not observed, not proven absent.
        self.assertEqual(out["cloudwatch_list_metrics"]["AccountProvisionedReadCapacityUnits"]["status"], "unknown")
        self.assertEqual(out["deduplicated_queries"], 1)
        table_count_queries = [q for q in harness.queries
                               if q["MetricStat"]["Metric"]["MetricName"] == "TableCount"]
        self.assertEqual(len(table_count_queries), 1)
        self.assertEqual(out["results"][0]["also_resolved_by"], ["cloudwatch_list_metrics"])
        self.assertIn("window_start_utc", out["observation"])

    def test_disabled_by_default(self):
        os.environ.pop("DBOPS_DDB_USAGE_METRICS", None)
        no_cw_client(self)
        out = ddb.get_dynamodb_usage_quota_metrics(30)
        self.assertEqual(out["status"], "disabled")


class ReadOnlySurface(unittest.TestCase):
    """수집 도구에 변경 API 가 들어오지 않도록 소스 수준에서 고정한다."""

    FORBIDDEN = ("update_table", "update_contributor_insights", "put_insight_rule",
                 "enable_insight_rules", "delete_insight_rules", "update_time_to_live",
                 "put_item", "delete_item", "update_item", "scan(")

    def test_module_contains_no_mutating_api_call(self):
        with open(_MODULE_PATH, encoding="utf-8") as fh:
            source = fh.read()
        for name in self.FORBIDDEN:
            self.assertNotIn(name + "(" if not name.endswith("(") else name, source, name)

    def test_declared_read_only_control_plane_calls(self):
        with open(_MODULE_PATH, encoding="utf-8") as fh:
            source = fh.read()
        for name in ("describe_table(", "describe_time_to_live(", "describe_limits(",
                     "describe_contributor_insights("):
            self.assertIn(name, source, name)


if __name__ == "__main__":
    unittest.main()
