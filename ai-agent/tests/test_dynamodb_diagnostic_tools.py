"""DynamoDB 진단 도구의 CloudWatch 차원/통계 계약 오프라인 검증.

AWS 를 호출하지 않는다 — botocore Stubber 로 모든 응답을 고정하고, 스터브에 등록되지 않은
호출이 발생하면 테스트가 실패한다. strands 패키지는 런타임 전용이라 더미로 주입한다.

검증 대상(AWS 공식 "DynamoDB Metrics and dimensions" 계약):
  - UserErrors 는 차원이 없고 테이블 도구에서 조회되지 않는다
  - SystemErrors / ThrottledRequests / ReturnedItemCount 는 TableName+Operation 로만 조회된다
  - ReturnedBytes / ReturnedRecordsCount 는 Operation+StreamLabel+TableName 로만 조회된다
  - AgeOfOldestUnreplicatedRecord 는 TableName+DelegatedOperation(Kinesis CDC)로 조회된다
  - 결측은 0 이 아니라 no_data, 조회 실패는 error 로 구분된다
  - Sum 은 창 전체 합(최신 데이터포인트 단독이 아님)으로 집계된다
실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

import datetime
import importlib.util
import os
import sys
import types
import unittest

import boto3
from botocore.stub import Stubber

FAKE_KEY_VALUE = "t"  # Stubber 용 가짜 AWS 키 값

_HERE = os.path.dirname(os.path.abspath(__file__))
_TOOLS = os.path.join(os.path.dirname(_HERE), "tools")

_AGENT_DIR = os.path.dirname(_HERE)
if _AGENT_DIR not in sys.path:
    # 제품 모듈이 'from tools.…' 로 패키지 경로를 쓴다. pytest prepend 모드는 tests/ 만
    # sys.path 에 넣으므로, 단독 수집에서도 tools 패키지를 찾게 ai-agent 를 추가한다.
    sys.path.insert(0, _AGENT_DIR)

if "strands" not in sys.modules:  # 런타임 전용 의존성 — 데코레이터만 통과시킨다.
    stub = types.ModuleType("strands")
    stub.tool = lambda fn: fn
    sys.modules["strands"] = stub

_spec = importlib.util.spec_from_file_location(
    "ddb_tools", os.path.join(_TOOLS, "dynamodb_diagnostic_tools.py"))
ddb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ddb)

# 표본 시각은 벽시계 기준(최근 창 안)으로 만든다. 과거 고정 시각을 쓰면 날짜가 지날수록
# 모든 데이터포인트가 조회 창(period_minutes) 밖이 되어 차원/통계 계약이 아니라 시간 경과
# 때문에 실패한다. 창 안 간격만 생성하고 단정(assertion)은 하나도 바꾸지 않는다.
_NOW = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
TS = _NOW - datetime.timedelta(minutes=20)


def _stamps(count):
    """창 안에서 1분 간격의 서로 다른 타임스탬프를 만든다(중복 제거 로직과 충돌 방지)."""
    return [TS + datetime.timedelta(minutes=i) for i in range(count)]


class Harness:
    """get_metric_data 호출을 가로채 MetricDataQueries 를 기록하고 값을 되돌려준다."""

    def __init__(self, values=None, list_metrics=None, fail=False):
        self.values = values or {}
        self.list_metrics = list_metrics or {}
        self.fail = fail
        self.queries = []
        self.calls = []

    def get_paginator(self, name):
        self.calls.append(name)
        assert name == "list_metrics"
        outer = self

        class Paginator:
            def paginate(self, **kwargs):
                metric = kwargs["MetricName"]
                yield {"Metrics": outer.list_metrics.get(metric, [])}
        return Paginator()

    def get_metric_data(self, **kwargs):
        self.calls.append("get_metric_data")
        self.queries.extend(kwargs["MetricDataQueries"])
        if self.fail:
            raise RuntimeError("AccessDenied")
        results = []
        for q in kwargs["MetricDataQueries"]:
            name = q["MetricStat"]["Metric"]["MetricName"]
            results.append({"Id": q["Id"], "StatusCode": "Complete",
                            "Values": list(self.values.get(name, [])),
                            "Timestamps": _stamps(len(self.values.get(name, [])))})
        return {"MetricDataResults": results}

    def dims_for(self, metric_name):
        return [sorted(d["Name"] for d in q["MetricStat"]["Metric"]["Dimensions"])
                for q in self.queries if q["MetricStat"]["Metric"]["MetricName"] == metric_name]

    def stats_for(self, metric_name):
        return {q["MetricStat"]["Stat"] for q in self.queries
                if q["MetricStat"]["Metric"]["MetricName"] == metric_name}

    def periods_for(self, metric_name):
        return {q["MetricStat"]["Period"] for q in self.queries
                if q["MetricStat"]["Metric"]["MetricName"] == metric_name}


def op_metrics(metric, table="tbl1", ops=("GetItem", "Query")):
    return [{"Namespace": "AWS/DynamoDB", "MetricName": metric,
             "Dimensions": [{"Name": "TableName", "Value": table},
                            {"Name": "Operation", "Value": op}]} for op in ops]


class DdbAuthority:
    """DescribeTable 등 '권위 응답' 만 돌려주는 읽기 전용 더미(실 AWS 호출 없음).

    CloudWatch 지표 결측은 '기능 미설정' 과 '트래픽 없음' 을 구분하지 못한다. 미설정을
    단정하려면 DescribeTable / DescribeKinesisStreamingDestination 의 권위 응답이 필요하므로
    그 응답을 시험에서 명시적으로 주입한다(권위 응답이 없는 경우의 unknown 보존은 별도 검사).
    """

    # DescribeLimits 기본 응답은 시험용 합성값이다(실 계정 한도 아님). 기존 단정은 한도 값을
    # 보지 않으므로 이 값으로 통과/실패가 바뀌지 않는다.
    DEFAULT_LIMITS = {"AccountMaxReadCapacityUnits": 80000,
                      "AccountMaxWriteCapacityUnits": 80000,
                      "TableMaxReadCapacityUnits": 40000,
                      "TableMaxWriteCapacityUnits": 40000}

    def __init__(self, table=None, ttl=None, kinesis=None, limits=None):
        self.table = table or {}
        self.ttl = ttl if ttl is not None else {"TimeToLiveStatus": "DISABLED"}
        self.kinesis = kinesis if kinesis is not None else {"KinesisDataStreamDestinations": []}
        self.limits = dict(self.DEFAULT_LIMITS if limits is None else limits)
        self.calls = []

    def describe_table(self, TableName):
        self.calls.append("describe_table")
        return {"Table": dict({"TableName": TableName}, **self.table)}

    def describe_time_to_live(self, TableName):
        self.calls.append("describe_time_to_live")
        return {"TimeToLiveDescription": self.ttl}

    def describe_kinesis_streaming_destination(self, TableName):
        self.calls.append("describe_kinesis_streaming_destination")
        return dict(self.kinesis, TableName=TableName)

    def describe_limits(self):
        """DescribeLimits 권위 응답 대역 — 값은 시험용 합성값이며 실 계정 한도가 아니다."""
        self.calls.append("describe_limits")
        return dict(self.limits)


class TableContract(unittest.TestCase):
    def setUp(self):
        # include_table_context/include_limits 기본 경로는 DescribeTable·DescribeTimeToLive·
        # DescribeLimits 를 호출한다. 이 파일의 기존 권위 응답 대역(DdbAuthority)을 기본 배선
        # 하지 않으면 실 boto3 로 나가 자격증명 탐색(IMDS)·실 endpoint 로 향한다.
        # 교체한 모듈 전역은 addCleanup 으로 반드시 되돌린다(시험 간 누출 방지).
        self.addCleanup(setattr, ddb, "_get_cw_client", ddb._get_cw_client)
        self.addCleanup(setattr, ddb, "_get_ddb_client", ddb._get_ddb_client)
        ddb._get_ddb_client = lambda: DdbAuthority()

    def run_table(self, harness):
        ddb._get_cw_client = lambda: harness
        return ddb.get_dynamodb_table_metrics("tbl1", 30)

    def base_harness(self, **kw):
        lm = {name: op_metrics(name) for name in ddb._OPERATION_METRICS}
        values = {"ConsumedReadCapacityUnits": [60.0, 120.0, 60.0],
                  "ProvisionedReadCapacityUnits": [2.0, 2.0, 2.0],
                  "ReadThrottleEvents": [3.0, 4.0],
                  "WriteThrottleEvents": [1.0],
                  "ThrottledRequests": [2.0],
                  "SystemErrors": [1.0],
                  "SuccessfulRequestLatency": [10.0, 20.0]}
        values.update(kw.pop("values", {}))
        return Harness(values=values, list_metrics=lm, **kw)

    def test_user_errors_not_queried_with_table_dimension(self):
        h = self.base_harness()
        out = self.run_table(h)
        self.assertEqual(h.dims_for("UserErrors"), [])
        self.assertIn("UserErrors", out["excluded"])
        self.assertNotIn("UserErrors", out["metrics"])

    def test_operation_only_metrics_use_operation_dimension(self):
        h = self.base_harness()
        self.run_table(h)
        for metric in ("SystemErrors", "ThrottledRequests", "ReturnedItemCount",
                       "SuccessfulRequestLatency"):
            self.assertTrue(h.dims_for(metric), metric)
            for dims in h.dims_for(metric):
                self.assertEqual(dims, ["Operation", "TableName"], metric)

    def test_stream_metrics_excluded_from_table_tool(self):
        h = self.base_harness()
        out = self.run_table(h)
        for metric in ("ReturnedBytes", "ReturnedRecordsCount"):
            self.assertEqual(h.dims_for(metric), [])
            self.assertIn(metric, out["excluded"])

    def test_cause_specific_throttles_collected(self):
        out = self.run_table(self.base_harness())
        causes = out["metrics"]["ThrottleStatus"]["causes"]
        for metric in ("ReadProvisionedThroughputThrottleEvents",
                       "ReadKeyRangeThroughputThrottleEvents",
                       "ReadMaxOnDemandThroughputThrottleEvents",
                       "ReadAccountLimitThrottleEvents",
                       "WriteMaxOnDemandThroughputThrottleEvents"):
            self.assertIn(metric, causes)

    def test_sum_is_window_total_not_latest_datapoint(self):
        out = self.run_table(self.base_harness())
        consumed = out["metrics"]["ConsumedReadCapacityUnits"]
        self.assertEqual(consumed["value"], 240.0)
        self.assertEqual(consumed["aggregation"], "window_sum")
        self.assertEqual(consumed["datapoints"], 3)

    def test_utilization_uses_covered_seconds(self):
        out = self.run_table(self.base_harness())
        read = out["metrics"]["CapacityUtilization"]["read"]
        self.assertEqual(read["covered_seconds"], 180)
        self.assertEqual(read["utilization_percent"], round(240 * 100.0 / (2.0 * 180), 2))

    def test_on_demand_table_reports_not_applicable(self):
        h = self.base_harness(values={"ProvisionedReadCapacityUnits": [],
                                      "OnDemandMaxReadRequestUnits": [4000.0]})
        # Provisioned 지표 결측만으로 온디맨드를 단정하면 PROVISIONED 테이블을 오진한다 —
        # DescribeTable(BillingModeSummary)이 권위 근거다. 단정은 그대로 유지한다.
        self.addCleanup(setattr, ddb, "_get_ddb_client", ddb._get_ddb_client)
        ddb._get_ddb_client = lambda: DdbAuthority(
            table={"BillingModeSummary": {"BillingMode": "PAY_PER_REQUEST"}})
        out = self.run_table(h)
        read = out["metrics"]["CapacityUtilization"]["read"]
        self.assertEqual(read["status"], "not_applicable")
        self.assertEqual(read["on_demand_max_request_units"]["value"], 4000.0)

    def test_missing_data_is_not_zero(self):
        out = self.run_table(self.base_harness(values={"TimeToLiveDeletedItemCount": []}))
        self.assertEqual(out["metrics"]["TimeToLiveDeletedItemCount"]["status"], "no_data")
        self.assertNotIn("value", out["metrics"]["TimeToLiveDeletedItemCount"])

    def test_query_failure_is_error_not_zero(self):
        out = self.run_table(self.base_harness(fail=True))
        self.assertEqual(out["metrics"]["ReadThrottleEvents"]["status"], "error")
        self.assertEqual(out["metrics"]["ThrottleStatus"]["severity"], "UNKNOWN")
        self.assertIsNone(out["metrics"]["ThrottleStatus"]["total_throttles"])

    def test_no_throttle_data_is_unknown_not_ok(self):
        h = self.base_harness(values={"ReadThrottleEvents": [], "WriteThrottleEvents": []})
        out = self.run_table(h)
        self.assertEqual(out["metrics"]["ThrottleStatus"]["severity"], "UNKNOWN")

    def test_one_direction_throttle_is_partial_lower_bound(self):
        # [FullScan3x B4-S20] 한 방향(write)만 관측되면 partial/lower_bound/observed_directions 로 공시해야 한다.
        #   이 단정이 없으면 결측 방향을 0 으로 더하는 구버전(W)이 CI 에서 통과해 divergence 가 숨는다.
        h = self.base_harness(values={"ReadThrottleEvents": [], "WriteThrottleEvents": [5.0]})
        out = self.run_table(h)
        ts = out["metrics"]["ThrottleStatus"]
        self.assertTrue(ts.get("partial"), "한 방향 결측인데 partial 아님")
        self.assertTrue(ts.get("lower_bound"), "부분 관측인데 lower_bound 아님")
        self.assertEqual(ts.get("observed_directions"), ["write"])

    def test_both_directions_observed_is_not_partial(self):
        h = self.base_harness(values={"ReadThrottleEvents": [1.0], "WriteThrottleEvents": [2.0]})
        ts = self.run_table(h)["metrics"]["ThrottleStatus"]
        self.assertFalse(ts.get("partial"), "양방향 관측인데 partial 로 표기됨")
        self.assertEqual(sorted(ts.get("observed_directions", [])), ["read", "write"])

    def test_latency_is_not_summed_across_operations(self):
        out = self.run_table(self.base_harness())
        latency = out["metrics"]["SuccessfulRequestLatency"]
        self.assertIn("worst_operation_value", latency)
        self.assertNotIn("total_sum", latency)
        self.assertEqual(set(latency["by_operation"]), {"GetItem", "Query"})

    def test_periods_follow_publication_granularity(self):
        h = self.base_harness()
        self.run_table(h)
        self.assertEqual(h.periods_for("ConsumedReadCapacityUnits"), {60})
        self.assertEqual(h.periods_for("ProvisionedReadCapacityUnits"), {300})

    def test_only_documented_statistics_requested(self):
        h = self.base_harness()
        self.run_table(h)
        self.assertEqual(h.stats_for("ReadThrottleEvents"), {"Sum"})
        self.assertEqual(h.stats_for("ProvisionedReadCapacityUnits"), {"Average"})
        # 공식 문서 "DynamoDB Metrics and dimensions" SuccessfulRequestLatency 절:
        #   Valid Statistics = Minimum / Maximum / Sum / Average / Percentile / SampleCount.
        #   Sum·SampleCount 는 요청수 가중 지연(Sum/SampleCount)을 산출하는 데 필요하므로
        #   요청한다. 문서에 없는 통계를 추가하면 이 단정이 실패한다.
        self.assertEqual(h.stats_for("SuccessfulRequestLatency"),
                         {"Average", "p99", "Sum", "SampleCount"})
        self.assertEqual(h.stats_for("OnDemandMaxReadRequestUnits"), {"Maximum"})

    def test_cost_is_not_declared_free(self):
        out = self.run_table(self.base_harness())
        self.assertIn("과금", out["cost_note"])


class AccountContract(unittest.TestCase):
    def setUp(self):
        # include_table_context/include_limits 기본 경로는 DescribeTable·DescribeTimeToLive·
        # DescribeLimits 를 호출한다. 이 파일의 기존 권위 응답 대역(DdbAuthority)을 기본 배선
        # 하지 않으면 실 boto3 로 나가 자격증명 탐색(IMDS)·실 endpoint 로 향한다.
        # 교체한 모듈 전역은 addCleanup 으로 반드시 되돌린다(시험 간 누출 방지).
        self.addCleanup(setattr, ddb, "_get_cw_client", ddb._get_cw_client)
        self.addCleanup(setattr, ddb, "_get_ddb_client", ddb._get_ddb_client)
        ddb._get_ddb_client = lambda: DdbAuthority()

    def test_account_metrics_have_no_dimensions(self):
        h = Harness(values={"UserErrors": [2.0, 3.0], "AccountMaxReads": [80000.0]})
        ddb._get_cw_client = lambda: h
        out = ddb.get_dynamodb_account_metrics(30)
        self.assertEqual(out["scope"], "account+region")
        for q in h.queries:
            self.assertEqual(q["MetricStat"]["Metric"]["Dimensions"], [])
        self.assertEqual(out["metrics"]["UserErrors"]["statistics"]["Sum"]["value"], 5.0)
        self.assertEqual(h.stats_for("AccountMaxReads"), {"Maximum"})
        self.assertEqual(h.stats_for("UserErrors"), {"Sum"})


class GsiContract(unittest.TestCase):
    def setUp(self):
        # include_table_context/include_limits 기본 경로는 DescribeTable·DescribeTimeToLive·
        # DescribeLimits 를 호출한다. 이 파일의 기존 권위 응답 대역(DdbAuthority)을 기본 배선
        # 하지 않으면 실 boto3 로 나가 자격증명 탐색(IMDS)·실 endpoint 로 향한다.
        # 교체한 모듈 전역은 addCleanup 으로 반드시 되돌린다(시험 간 누출 방지).
        self.addCleanup(setattr, ddb, "_get_cw_client", ddb._get_cw_client)
        self.addCleanup(setattr, ddb, "_get_ddb_client", ddb._get_ddb_client)
        ddb._get_ddb_client = lambda: DdbAuthority()

    def test_gsi_dimension_pair_and_deprecated_metrics_excluded(self):
        h = Harness(values={"ConsumedReadCapacityUnits": [10.0]})
        ddb._get_cw_client = lambda: h
        out = ddb.get_dynamodb_gsi_metrics("tbl1", "gsi1", 30)
        for q in h.queries:
            self.assertEqual(sorted(d["Name"] for d in q["MetricStat"]["Metric"]["Dimensions"]),
                             ["GlobalSecondaryIndexName", "TableName"])
        self.assertIn("OnlineIndexPercentageProgress", out["metrics"])
        self.assertIn("OnlineIndexConsumedWriteCapacity", out["excluded"])
        self.assertIn("OnlineIndexThrottleEvents", out["excluded"])
        self.assertNotIn("WriteAccountLimitThrottleEvents", out["metrics"])


class StreamContract(unittest.TestCase):
    def stream_metrics(self):
        return {"ReturnedRecordsCount": [{"Namespace": "AWS/DynamoDB",
                                          "MetricName": "ReturnedRecordsCount",
                                          "Dimensions": [{"Name": "TableName", "Value": "tbl1"},
                                                         {"Name": "Operation", "Value": "GetRecords"},
                                                         {"Name": "StreamLabel",
                                                          "Value": "2026-10-15T00:00:00.000"}]}]}

    def test_stream_dimension_triple(self):
        h = Harness(values={"ReturnedBytes": [100.0, 50.0]}, list_metrics=self.stream_metrics())
        self.addCleanup(setattr, ddb, "_get_cw_client", ddb._get_cw_client)
        ddb._get_cw_client = lambda: h
        out = ddb.get_dynamodb_stream_metrics("tbl1", 30)
        for q in h.queries:
            self.assertEqual(sorted(d["Name"] for d in q["MetricStat"]["Metric"]["Dimensions"]),
                             ["Operation", "StreamLabel", "TableName"])
        # [FullScan3x F7] 출력 키는 (StreamLabel, Operation) 복합 'label::operation'. stream_label/operation 보존.
        stream = out["streams"]["2026-10-15T00:00:00.000::GetRecords"]
        self.assertEqual(stream["operation"], "GetRecords")
        self.assertEqual(stream["stream_label"], "2026-10-15T00:00:00.000")
        self.assertEqual(stream["metrics"]["ReturnedBytes"]["statistics"]["Sum"]["value"], 150.0)

    def test_stream_same_label_two_operations_both_kept(self):
        # [FullScan3x F7] 같은 StreamLabel 에 Operation 이 둘이면 둘 다 보존돼야 한다(단일 label 키였을 때는
        #   첫 operation 만 남고 나머지가 덮어써졌다).
        lm = {"ReturnedRecordsCount": [
            {"Namespace": "AWS/DynamoDB", "MetricName": "ReturnedRecordsCount",
             "Dimensions": [{"Name": "TableName", "Value": "tbl1"},
                            {"Name": "Operation", "Value": op},
                            {"Name": "StreamLabel", "Value": "2026-10-15T00:00:00.000"}]}
            for op in ("GetRecords", "GetShardIterator")]}
        h = Harness(values={"ReturnedBytes": [10.0]}, list_metrics=lm)
        self.addCleanup(setattr, ddb, "_get_cw_client", ddb._get_cw_client)
        ddb._get_cw_client = lambda: h
        out = ddb.get_dynamodb_stream_metrics("tbl1", 30)
        keys = set(out["streams"])
        self.assertIn("2026-10-15T00:00:00.000::GetRecords", keys)
        self.assertIn("2026-10-15T00:00:00.000::GetShardIterator", keys)
        self.assertEqual({out["streams"][k]["operation"] for k in keys},
                         {"GetRecords", "GetShardIterator"})

    def test_no_stream_is_not_applicable(self):
        h = Harness(list_metrics={})
        self.addCleanup(setattr, ddb, "_get_cw_client", ddb._get_cw_client)
        ddb._get_cw_client = lambda: h
        # ListMetrics 공집합은 '스트림 미설정' 과 '트래픽 없음' 을 구분하지 못한다 —
        # DescribeTable 의 StreamEnabled=False 가 미설정의 권위 근거다.
        self.addCleanup(setattr, ddb, "_get_ddb_client", ddb._get_ddb_client)
        ddb._get_ddb_client = lambda: DdbAuthority(
            table={"StreamSpecification": {"StreamEnabled": False}})
        out = ddb.get_dynamodb_stream_metrics("tbl1", 30)
        self.assertEqual(out["status"], "not_applicable")
        self.assertNotIn("get_metric_data", h.calls)


class ReplicationContract(unittest.TestCase):
    def test_kinesis_delegated_operation_separated_from_global_table(self):
        lm = {"ReplicationLatency": [{"Namespace": "AWS/DynamoDB", "MetricName": "ReplicationLatency",
                                      "Dimensions": [{"Name": "TableName", "Value": "tbl1"},
                                                     {"Name": "ReceivingRegion", "Value": "us-east-1"}]}],
              "AgeOfOldestUnreplicatedRecord": [
                  {"Namespace": "AWS/DynamoDB", "MetricName": "AgeOfOldestUnreplicatedRecord",
                   "Dimensions": [{"Name": "TableName", "Value": "tbl1"},
                                  {"Name": "DelegatedOperation", "Value": "KinesisDataStreams"}]}]}
        h = Harness(values={"ReplicationLatency": [12.0], "AgeOfOldestUnreplicatedRecord": [500.0]},
                    list_metrics=lm)
        self.addCleanup(setattr, ddb, "_get_cw_client", ddb._get_cw_client)
        ddb._get_cw_client = lambda: h
        out = ddb.get_dynamodb_replication_metrics("tbl1", 30)
        self.assertIn("us-east-1", out["global_table"])
        self.assertIn("KinesisDataStreams", out["kinesis_change_data_capture"])
        age = out["kinesis_change_data_capture"]["KinesisDataStreams"]["AgeOfOldestUnreplicatedRecord"]
        self.assertEqual(age["dimensions"], ["TableName", "DelegatedOperation"])
        self.assertNotIn("AgeOfOldestUnreplicatedRecord",
                         out["global_table"]["us-east-1"])
        self.assertEqual(h.stats_for("ThrottledPutRecordCount"), {"Maximum", "SampleCount"})

    def test_absent_configuration_is_not_applicable(self):
        h = Harness(list_metrics={})
        self.addCleanup(setattr, ddb, "_get_cw_client", ddb._get_cw_client)
        ddb._get_cw_client = lambda: h
        # 복제(Replicas 없음)와 CDC(KinesisDataStreamDestinations 없음) 두 축 모두
        # 권위 응답으로 미구성이 확인돼야 not_applicable 이다.
        self.addCleanup(setattr, ddb, "_get_ddb_client", ddb._get_ddb_client)
        ddb._get_ddb_client = lambda: DdbAuthority(
            table={"Replicas": []}, kinesis={"KinesisDataStreamDestinations": []})
        out = ddb.get_dynamodb_replication_metrics("tbl1", 30)
        self.assertEqual(out["status"], "not_applicable")


class ContributorInsightsContract(unittest.TestCase):
    def test_read_only_describe_with_rule_classification(self):
        ddb_client = boto3.client("dynamodb", region_name="ap-northeast-2",
                                  aws_access_key_id=FAKE_KEY_VALUE, aws_secret_access_key=FAKE_KEY_VALUE)
        stubber = Stubber(ddb_client)
        stubber.add_response("describe_contributor_insights",
                             {"TableName": "tbl1", "ContributorInsightsStatus": "ENABLED",
                              "ContributorInsightsRuleList": [
                                  "DynamoDBContributorInsights-PKT-tbl1-1760000000000"]},
                             {"TableName": "tbl1"})
        stubber.activate()
        self.addCleanup(setattr, ddb, "_get_ddb_client", ddb._get_ddb_client)
        ddb._get_ddb_client = lambda: ddb_client
        out = ddb.get_dynamodb_contributor_insights("tbl1")
        stubber.assert_no_pending_responses()
        self.assertEqual(out["status"], "ENABLED")
        self.assertEqual(out["mode"], "throttled keys")
        self.assertTrue(out["rules"][0]["dynamodb_managed"])
        self.assertIn("scripts/dynamodb-contributor-insights-report.py", out["report_tool"])


class DimensionTableContract(unittest.TestCase):
    """공식 문서 차원/통계 표와 모듈 선언의 일치를 고정한다."""

    def test_no_metric_declared_in_wrong_dimension_group(self):
        self.assertNotIn("UserErrors", ddb._TABLE_METRICS)
        self.assertNotIn("SystemErrors", ddb._TABLE_METRICS)
        self.assertNotIn("ThrottledRequests", ddb._TABLE_METRICS)
        self.assertNotIn("ReturnedBytes", ddb._OPERATION_METRICS)
        self.assertNotIn("ReturnedItemCount", ddb._STREAM_METRICS)
        self.assertNotIn("AgeOfOldestUnreplicatedRecord", ddb._GLOBAL_TABLE_METRICS)
        self.assertNotIn("ReplicationLatency", ddb._DELEGATED_METRICS)
        self.assertNotIn("WriteAccountLimitThrottleEvents", ddb._GSI_METRICS)

    def test_pending_replication_has_no_maximum_statistic(self):
        self.assertNotIn("Maximum", ddb._GLOBAL_TABLE_METRICS["PendingReplicationCount"][0])

    def test_throttled_put_record_count_has_no_sum(self):
        self.assertNotIn("Sum", ddb._DELEGATED_METRICS["ThrottledPutRecordCount"][0])

    def test_one_minute_metric_list_matches_official_note(self):
        self.assertIn("ReadMaxOnDemandThroughputThrottleEvents", ddb._ONE_MINUTE_METRICS)
        self.assertNotIn("ProvisionedReadCapacityUnits", ddb._ONE_MINUTE_METRICS)
        self.assertNotIn("ReplicationLatency", ddb._ONE_MINUTE_METRICS)


if __name__ == "__main__":
    unittest.main()
