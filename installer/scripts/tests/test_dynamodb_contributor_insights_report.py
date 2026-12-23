#!/usr/bin/env python3
"""Contributor Insights 보고서/승인형 enable CLI 의 오프라인 계약 검증.

AWS 를 호출하지 않는다 — DynamoDB describe/update 와 CloudWatch get_insight_rule_report 만
스텁으로 고정하고, 그 밖의 호출이나 쓰기 API 호출이 발생하면 테스트가 실패한다.

가짜 스텁은 잘못된 인자(존재하지 않는 Stats 파라미터 등)도 받아주기 때문에, 요청 인자 계약은
botocore Stubber + 실제 CloudWatch API 모델로 별도 검증한다(ApiModelContract).
실행: python3 scripts/tests/test_dynamodb_contributor_insights_report.py
"""
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import unittest

import boto3
from botocore.exceptions import ParamValidationError
from botocore.stub import Stubber
import yaml

ROOT = Path(__file__).resolve().parents[2]

# moto 용 가짜 자격 증명 (실제 값 아님)
FAKE_AWS_KEY_ID = "testing"
FAKE_AWS_SIGNING_KEY = "testing"
FAKE_AWS_SESSION_CRED = "testing"


def _load(module_name, rel_path):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / rel_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = _load("ddb_ci", "scripts/dynamodb-contributor-insights-report.py")
en = _load("ddb_ci_enable", "scripts/dynamodb-contributor-insights-enable.py")

CW_WRITE_APIS = ("put_insight_rule", "enable_insight_rules", "disable_insight_rules",
                 "delete_insight_rules", "put_metric_alarm")
DDB_WRITE_APIS = ("update_contributor_insights", "update_table", "put_item", "scan", "query")

RULES = ["DynamoDBContributorInsights-PKC-tbl1-1700000000",
         "DynamoDBContributorInsights-PKT-tbl1-1700000000"]


class FakeCloudWatch:
    def __init__(self, report=None, fail_rules=()):
        self.report = report or {
            "KeyLabels": ["PartitionKey"], "AggregationStatistic": "SUM",
            "AggregateValue": 10.0, "ApproximateUniqueCount": 3,
            "MetricDatapoints": [{"Timestamp": "2026-10-15T00:00:00Z",
                                  "MaxContributorValue": 9.0, "Maximum": 9.0}],
            "Contributors": [{"Keys": ["user#1"], "ApproximateAggregateValue": 9.0,
                              "Datapoints": [{"Timestamp": "2026-10-15T00:00:00Z",
                                              "ApproximateValue": 9.0}]}]}
        self.fail_rules = set(fail_rules)
        self.calls = []
        self.report_kwargs = []

    def get_insight_rule_report(self, **kwargs):
        self.calls.append("get_insight_rule_report")
        self.report_kwargs.append(kwargs)
        if kwargs["RuleName"] in self.fail_rules:
            raise RuntimeError("AccessDeniedException")
        return dict(self.report)

    def __getattr__(self, name):
        if name in CW_WRITE_APIS:
            raise AssertionError("읽기 전용 스크립트가 CloudWatch 쓰기 API 를 호출했다: %s" % name)
        raise AttributeError(name)


class FakeDynamoDB:
    def __init__(self, status="ENABLED", mode="ACCESSED_AND_THROTTLED_KEYS", rules=None,
                 fail=False, allow_update=False, failure=None):
        self.status = status
        self.mode = mode
        self.rules = RULES if rules is None else rules
        self.fail = fail
        self.allow_update = allow_update
        self.failure = failure
        self.describe_kwargs = []
        self.update_kwargs = []

    def describe_contributor_insights(self, **kwargs):
        self.describe_kwargs.append(kwargs)
        if self.fail:
            raise RuntimeError("ResourceNotFoundException")
        resp = {"TableName": kwargs["TableName"], "ContributorInsightsStatus": self.status,
                "ContributorInsightsMode": self.mode, "ContributorInsightsRuleList": list(self.rules)}
        if kwargs.get("IndexName"):
            resp["IndexName"] = kwargs["IndexName"]
        if self.failure:
            resp["FailureException"] = self.failure
        return resp

    def update_contributor_insights(self, **kwargs):
        if not self.allow_update:
            raise AssertionError("승인되지 않은 상태에서 UpdateContributorInsights 가 호출됐다")
        self.update_kwargs.append(kwargs)
        return {"TableName": kwargs["TableName"],
                "ContributorInsightsStatus": "ENABLING" if kwargs["ContributorInsightsAction"] == "ENABLE"
                                             else "DISABLING",
                "ContributorInsightsMode": kwargs.get("ContributorInsightsMode")}

    def __getattr__(self, name):
        if name in DDB_WRITE_APIS:
            raise AssertionError("허용되지 않은 DynamoDB API 호출: %s" % name)
        raise AttributeError(name)


def run(module, argv, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = module.main(argv, **kwargs)
    text = buf.getvalue()
    return code, (json.loads(text) if text.strip() else {})


class ReportGuards(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertFalse(ci.is_enabled({}))
        self.assertFalse(ci.is_enabled({"DBOPS_DDB_CI_REPORT": "disabled"}))
        self.assertTrue(ci.is_enabled({"DBOPS_DDB_CI_REPORT": "enabled"}))

    def test_main_refuses_without_explicit_enable(self):
        code, payload = run(ci, ["--table", "tbl1"], env={})
        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "disabled")
        self.assertIn("cost", payload)
        self.assertIn("key_exposure", payload)

    def test_table_is_required(self):
        with self.assertRaises(SystemExit):
            ci.build_parser().parse_args([])

    def test_no_write_api_attribute_is_reachable(self):
        cw = FakeCloudWatch()
        for name in CW_WRITE_APIS:
            with self.assertRaises(AssertionError):
                getattr(cw, name)


class ReportValidation(unittest.TestCase):
    def _args(self, **over):
        argv = ["--table", "tbl1"]
        for key, value in over.items():
            argv += ["--" + key.replace("_", "-"), str(value)]
        return ci.build_parser().parse_args(argv)

    def test_bounds_are_enforced_both_sides(self):
        self.assertTrue(ci.validate(self._args(minutes=0)))
        self.assertTrue(ci.validate(self._args(minutes=10000)))
        self.assertTrue(ci.validate(self._args(max_contributors=0)))
        self.assertTrue(ci.validate(self._args(max_contributors=26)))
        self.assertTrue(ci.validate(self._args(timeout=0)))
        self.assertTrue(ci.validate(self._args(timeout=600)))
        self.assertTrue(ci.validate(self._args(period=30)))
        self.assertTrue(ci.validate(self._args(period=7200)))
        self.assertEqual(ci.validate(self._args()), [])

    def test_period_cannot_exceed_window(self):
        self.assertTrue(ci.validate(self._args(minutes=1, period=300)))

    def test_index_pattern_is_official(self):
        self.assertTrue(ci.validate(self._args(index="ab")))
        self.assertEqual(ci.validate(self._args(index="gsi_1.name-x")), [])


class ReportRuleSelection(unittest.TestCase):
    def test_rules_come_from_describe_response_not_prefix_match(self):
        ddb = FakeDynamoDB()
        cw = FakeCloudWatch()
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=cw, dynamodb=ddb,
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 0)
        self.assertEqual(ddb.describe_kwargs, [{"TableName": "tbl1"}])
        self.assertEqual([r["rule_name"] for r in payload["reports"]], RULES)

    def test_sibling_table_rules_are_not_pulled_in(self):
        # tbl10 규칙은 tbl1 조회에 섞이지 않는다 — Describe 응답만 쓰기 때문.
        ddb = FakeDynamoDB(rules=["DynamoDBContributorInsights-PKT-tbl10-1700000000"])
        cw = FakeCloudWatch()
        _code, payload = run(ci, ["--table", "tbl10"], cloudwatch=cw, dynamodb=ddb,
                             env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual([r["rule_name"] for r in payload["reports"]],
                         ["DynamoDBContributorInsights-PKT-tbl10-1700000000"])

    def test_index_is_passed_through_to_describe(self):
        ddb = FakeDynamoDB()
        cw = FakeCloudWatch()
        run(ci, ["--table", "tbl1", "--index", "gsi1"], cloudwatch=cw, dynamodb=ddb,
            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(ddb.describe_kwargs, [{"TableName": "tbl1", "IndexName": "gsi1"}])

    def test_not_enabled_target_returns_exit_3_and_never_calls_report(self):
        ddb = FakeDynamoDB(status="DISABLED", rules=[])
        cw = FakeCloudWatch()
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=cw, dynamodb=ddb,
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 3)
        self.assertEqual(payload["status"], "not_enabled")
        self.assertEqual(cw.calls, [])

    def test_failure_exception_is_surfaced(self):
        ddb = FakeDynamoDB(status="FAILED", rules=[],
                           failure={"ExceptionName": "LimitExceededException",
                                    "ExceptionDescription": "rule limit"})
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=FakeCloudWatch(), dynamodb=ddb,
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 3)
        self.assertEqual(payload["failure_exception"]["ExceptionName"], "LimitExceededException")

    def test_describe_failure_exits_4_without_report_calls(self):
        cw = FakeCloudWatch()
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=cw, dynamodb=FakeDynamoDB(fail=True),
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 4)
        self.assertEqual(payload["stage"], "describe_contributor_insights")
        self.assertEqual(cw.calls, [])


class ReportOutput(unittest.TestCase):
    def _run(self, argv_extra=(), **kwargs):
        ddb = FakeDynamoDB(**kwargs)
        cw = FakeCloudWatch(fail_rules=kwargs.pop("fail_rules", ()) if False else ())
        return ddb, cw, run(ci, ["--table", "tbl1"] + list(argv_extra), cloudwatch=cw, dynamodb=ddb,
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})

    def test_keys_are_masked_by_default(self):
        _ddb, _cw, (code, payload) = self._run()
        self.assertEqual(code, 0)
        self.assertTrue(payload["keys_masked"])
        key = payload["reports"][0]["contributors"][0]["keys"][0]
        self.assertNotEqual(key, "user#1")
        self.assertTrue(key.startswith("sha256:"), key)
        self.assertNotIn("us", key)  # 원문 접두사를 남기지 않는다
        self.assertIn("비가역", payload["key_mask"]["reversibility"])

    def test_show_keys_emits_plaintext_with_warning(self):
        _ddb, _cw, (code, payload) = self._run(["--show-keys"])
        self.assertEqual(code, 0)
        self.assertFalse(payload["keys_masked"])
        self.assertEqual(payload["reports"][0]["contributors"][0]["keys"], ["user#1"])
        self.assertIn("warning", payload)

    def test_official_request_parameters_are_metrics_not_stats(self):
        _ddb, cw, (code, _payload) = self._run()
        self.assertEqual(code, 0)
        for kwargs in cw.report_kwargs:
            self.assertEqual(kwargs["Metrics"], list(ci.REPORT_METRICS))
            self.assertEqual(kwargs["OrderBy"], ci.ORDER_BY)
            self.assertNotIn("Stats", kwargs)  # 공식 API 에 없는 파라미터
            self.assertLessEqual(kwargs["MaxContributorCount"], ci.MAX_CONTRIBUTORS)

    def test_metric_and_contributor_datapoints_are_preserved(self):
        _ddb, _cw, (code, payload) = self._run()
        self.assertEqual(code, 0)
        report = payload["reports"][0]
        self.assertEqual(report["metric_datapoints"][0]["MaxContributorValue"], 9.0)
        self.assertEqual(report["metric_datapoints"][0]["Maximum"], 9.0)
        self.assertEqual(report["contributors"][0]["datapoints"][0]["approximate_value"], 9.0)
        self.assertEqual(report["aggregation_statistic"], "SUM")
        self.assertIn("요청 수가 아니다", report["aggregate_value_note"])
        self.assertTrue(report["unit_check"]["verified"])
        self.assertEqual(report["unit_check"]["metrics_requested"], list(ci.REPORT_METRICS))

    def test_unit_check_is_unverified_when_response_lacks_aggregation(self):
        ddb = FakeDynamoDB()
        cw = FakeCloudWatch(report={"KeyLabels": ["PartitionKey"], "AggregateValue": 1.0,
                                    "Contributors": []})
        _code, payload = run(ci, ["--table", "tbl1"], cloudwatch=cw, dynamodb=ddb,
                             env={"DBOPS_DDB_CI_REPORT": "enabled"})
        check = payload["reports"][0]["unit_check"]
        self.assertFalse(check["verified"])
        self.assertTrue(check["unverified_reasons"])

    def test_metric_and_unit_are_reported_per_rule_kind(self):
        _ddb, _cw, (_code, payload) = self._run()
        by_kind = {r["kind"]: r for r in payload["reports"]}
        self.assertEqual(by_kind["PKC"]["metric"], "ConsumedThroughputUnits")
        self.assertIn("3 x write", by_kind["PKC"]["value_unit"])
        self.assertEqual(by_kind["PKT"]["metric"], "ThrottleCount")
        self.assertIn("요청 건수가 아니라", payload["statistics_note"])

    def test_partial_failure_is_reported_and_exits_nonzero(self):
        ddb = FakeDynamoDB()
        cw = FakeCloudWatch(fail_rules=[RULES[1]])
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=cw, dynamodb=ddb,
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 4)
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(payload["failed_rule_count"], 1)

    def test_total_failure_is_error_and_exits_nonzero(self):
        ddb = FakeDynamoDB()
        cw = FakeCloudWatch(fail_rules=RULES)
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=cw, dynamodb=ddb,
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 4)
        self.assertEqual(payload["status"], "error")


class ReportMasking(unittest.TestCase):
    def test_short_keys_are_not_exposed(self):
        # 1~2 글자 키도 원문 접두사/길이가 전혀 남지 않고 salted 해시만 출력된다.
        for value in ("a", "ab", "7"):
            masked = ci.mask_key(value, show_keys=False, salt="s")
            expected = hashlib.sha256(("s|%s" % value).encode("utf-8")).hexdigest()[:16]
            self.assertEqual(masked, "sha256:%s" % expected)

    def test_same_salt_is_stable_and_different_salt_differs(self):
        self.assertEqual(ci.mask_key("k", False, "s1"), ci.mask_key("k", False, "s1"))
        self.assertNotEqual(ci.mask_key("k", False, "s1"), ci.mask_key("k", False, "s2"))

    def test_salt_defaults_to_random_per_run(self):
        first, mode = ci.key_salt({})
        second, _ = ci.key_salt({})
        self.assertEqual(mode, "per_run_random")
        self.assertNotEqual(first, second)
        salt, mode = ci.key_salt({"DBOPS_DDB_CI_KEY_SALT": "fixed"})
        self.assertEqual((salt, mode), ("fixed", "configured"))

    def test_non_string_keys_are_masked_too(self):
        masked = ci.mask_key({"S": "user#1"}, show_keys=False, salt="s")
        self.assertTrue(masked.startswith("sha256:"))
        self.assertNotIn("user#1", masked)


class ReportCompleteness(unittest.TestCase):
    def test_all_rules_skipped_is_partial_not_ok(self):
        ddb = FakeDynamoDB(rules=["custom-rule-a", "custom-rule-b"])
        cw = FakeCloudWatch()
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=cw, dynamodb=ddb,
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 4)
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(payload["skipped_rule_count"], 2)
        self.assertEqual(payload["completeness"]["rules_reported_ok"], 0)
        self.assertFalse(payload["completeness"]["complete"])
        self.assertEqual(cw.calls, [])

    def test_rule_cap_truncation_is_reported_and_not_ok(self):
        rules = ["DynamoDBContributorInsights-PKC-tbl1-%d" % i for i in range(ci.MAX_RULES + 3)]
        ddb = FakeDynamoDB(rules=rules)
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=FakeCloudWatch(), dynamodb=ddb,
                            env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 4)
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(payload["completeness"]["rules_omitted_by_cap"], 3)
        self.assertEqual(payload["completeness"]["rules_returned_by_api"], ci.MAX_RULES + 3)
        self.assertIn("전수가 아니다", payload["completeness"]["truncated_note"])

    def test_complete_run_is_ok(self):
        code, payload = run(ci, ["--table", "tbl1"], cloudwatch=FakeCloudWatch(),
                            dynamodb=FakeDynamoDB(), env={"DBOPS_DDB_CI_REPORT": "enabled"})
        self.assertEqual(code, 0)
        self.assertTrue(payload["completeness"]["complete"])
        self.assertEqual(payload["completeness"]["rules_skipped"], 0)


class ApiModelContract(unittest.TestCase):
    """가짜 스텁이 아니라 실제 botocore API 모델로 요청 인자를 검증한다(네트워크 호출 없음)."""

    def _client(self):
        return boto3.client("cloudwatch", region_name="ap-northeast-2",
                            aws_access_key_id=FAKE_AWS_KEY_ID, aws_secret_access_key=FAKE_AWS_SIGNING_KEY,
                            aws_session_token=FAKE_AWS_SESSION_CRED)

    def test_fetch_reports_request_passes_api_model_validation(self):
        client = self._client()
        end = datetime(2026, 10, 15, tzinfo=timezone.utc)
        start = end - timedelta(minutes=30)
        rules = ci.classify_rules([RULES[0]], "ACCESSED_AND_THROTTLED_KEYS")
        with Stubber(client) as stub:
            stub.add_response(
                "get_insight_rule_report",
                {"KeyLabels": ["PartitionKey"], "AggregationStatistic": "SUM",
                 "AggregateValue": 5.0, "ApproximateUniqueCount": 2,
                 "MetricDatapoints": [{"Timestamp": start, "MaxContributorValue": 5.0,
                                       "Maximum": 5.0}],
                 "Contributors": [{"Keys": ["user#1"], "ApproximateAggregateValue": 5.0,
                                   "Datapoints": [{"Timestamp": start, "ApproximateValue": 5.0}]}]},
                {"RuleName": RULES[0], "StartTime": start, "EndTime": end, "Period": 300,
                 "MaxContributorCount": 10, "Metrics": list(ci.REPORT_METRICS),
                 "OrderBy": ci.ORDER_BY})
            reports = ci.fetch_reports(client, rules, start, end, 300, 10, False, "salt")
            stub.assert_no_pending_responses()
        self.assertEqual(reports[0]["status"], "ok")
        self.assertEqual(reports[0]["metric_datapoints"][0]["Maximum"], 5.0)
        self.assertTrue(reports[0]["contributors"][0]["keys"][0].startswith("sha256:"))

    def test_stats_parameter_is_rejected_by_api_model(self):
        # Stats 는 공식 API 에 없는 파라미터다. botocore 가 요청 직렬화 전에 거부하므로
        # (네트워크 호출 발생 지점 이전) Stubber 없이도 HTTP 호출은 일어나지 않는다.
        client = self._client()
        end = datetime(2026, 10, 15, tzinfo=timezone.utc)
        with self.assertRaises(ParamValidationError):
            client.get_insight_rule_report(
                RuleName=RULES[0], StartTime=end - timedelta(minutes=30), EndTime=end,
                Period=300, Stats=["MaxContributorValue", "Maximum"])

    def test_requested_metric_names_exist_in_api_model(self):
        model = self._client().meta.service_model.operation_model("GetInsightRuleReport")
        members = model.input_shape.members
        self.assertIn("Metrics", members)
        self.assertIn("OrderBy", members)
        self.assertNotIn("Stats", members)
        output = self._client().meta.service_model.operation_model(
            "GetInsightRuleReport").output_shape.members
        self.assertIn("MetricDatapoints", output)
        for metric in ci.REPORT_METRICS:
            self.assertIn(metric, output["MetricDatapoints"].member.members)


class EnableCli(unittest.TestCase):
    def test_dry_run_is_default_and_calls_no_write_api(self):
        ddb = FakeDynamoDB(status="DISABLED", rules=[])
        code, payload = run(en, ["--table", "tbl1", "--action", "enable",
                                 "--mode", "THROTTLED_KEYS"], dynamodb=ddb, env={})
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "dry_run")
        self.assertFalse(payload["applied"])
        self.assertEqual(ddb.update_kwargs, [])
        self.assertIn("cost_model", payload["plan"])
        self.assertIn("key_exposure_warning", payload["plan"])
        self.assertIn("rollback", payload["plan"])

    def test_apply_without_env_approval_refuses_with_exit_2(self):
        ddb = FakeDynamoDB(status="DISABLED", rules=[])
        code, payload = run(en, ["--table", "tbl1", "--mode", "THROTTLED_KEYS", "--apply"],
                            dynamodb=ddb, env={})
        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "dry_run")
        self.assertEqual(ddb.update_kwargs, [])

    def test_env_approval_without_apply_flag_still_dry_run(self):
        ddb = FakeDynamoDB(status="DISABLED", rules=[])
        code, payload = run(en, ["--table", "tbl1", "--mode", "THROTTLED_KEYS"], dynamodb=ddb,
                            env={"DBOPS_DDB_CI_ENABLE": "approved"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "dry_run")
        self.assertEqual(ddb.update_kwargs, [])

    def test_approved_apply_calls_official_api_shape(self):
        ddb = FakeDynamoDB(status="DISABLED", rules=[], allow_update=True)
        code, payload = run(en, ["--table", "tbl1", "--index", "gsi1", "--mode",
                                 "ACCESSED_AND_THROTTLED_KEYS", "--apply"], dynamodb=ddb,
                            env={"DBOPS_DDB_CI_ENABLE": "approved"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "applied")
        self.assertEqual(ddb.update_kwargs, [{"TableName": "tbl1", "IndexName": "gsi1",
                                              "ContributorInsightsAction": "ENABLE",
                                              "ContributorInsightsMode": "ACCESSED_AND_THROTTLED_KEYS"}])

    def test_enable_requires_explicit_mode(self):
        args = en.build_parser().parse_args(["--table", "tbl1", "--action", "enable"])
        self.assertTrue(en.validate(args))

    def test_disable_rejects_mode_and_needs_no_mode(self):
        args = en.build_parser().parse_args(["--table", "tbl1", "--action", "disable",
                                             "--mode", "THROTTLED_KEYS"])
        self.assertTrue(en.validate(args))
        args = en.build_parser().parse_args(["--table", "tbl1", "--action", "disable"])
        self.assertEqual(en.validate(args), [])

    def test_already_enabled_same_mode_is_no_op(self):
        ddb = FakeDynamoDB(status="ENABLED", mode="THROTTLED_KEYS")
        code, payload = run(en, ["--table", "tbl1", "--mode", "THROTTLED_KEYS", "--apply"],
                            dynamodb=ddb, env={"DBOPS_DDB_CI_ENABLE": "approved"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "no_op")
        self.assertEqual(ddb.update_kwargs, [])

    def test_mode_switch_is_flagged(self):
        ddb = FakeDynamoDB(status="ENABLED", mode="ACCESSED_AND_THROTTLED_KEYS")
        _code, payload = run(en, ["--table", "tbl1", "--mode", "THROTTLED_KEYS"], dynamodb=ddb,
                             env={"DBOPS_DDB_CI_ENABLE": "approved"})
        self.assertIn("mode_switch_note", payload["plan"])

    def test_disable_with_unknown_status_is_fail_closed(self):
        for status in (None, "WEIRD_STATE", ""):
            ddb = FakeDynamoDB(status=status, rules=[])
            code, payload = run(en, ["--table", "tbl1", "--action", "disable", "--apply"],
                                dynamodb=ddb, env={"DBOPS_DDB_CI_ENABLE": "approved"})
            self.assertEqual(code, 3, status)
            self.assertEqual(payload["status"], "state_unknown")
            self.assertEqual(ddb.update_kwargs, [])

    def test_disable_with_disabled_status_is_no_op(self):
        ddb = FakeDynamoDB(status="DISABLED", rules=[])
        code, payload = run(en, ["--table", "tbl1", "--action", "disable", "--apply"],
                            dynamodb=ddb, env={"DBOPS_DDB_CI_ENABLE": "approved"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "no_op")
        self.assertEqual(ddb.update_kwargs, [])

    def test_enable_with_unknown_status_does_not_update(self):
        ddb = FakeDynamoDB(status=None, rules=[])
        code, payload = run(en, ["--table", "tbl1", "--mode", "THROTTLED_KEYS", "--apply"],
                            dynamodb=ddb, env={"DBOPS_DDB_CI_ENABLE": "approved"})
        self.assertEqual(code, 3)
        self.assertEqual(payload["status"], "state_unknown")
        self.assertEqual(ddb.update_kwargs, [])

    def test_enabled_without_mode_blocks_mode_change(self):
        ddb = FakeDynamoDB(status="ENABLED", mode=None)
        code, payload = run(en, ["--table", "tbl1", "--mode", "THROTTLED_KEYS", "--apply"],
                            dynamodb=ddb, env={"DBOPS_DDB_CI_ENABLE": "approved"})
        self.assertEqual(code, 3)
        self.assertEqual(payload["status"], "state_unknown")
        self.assertEqual(ddb.update_kwargs, [])

    def test_transitional_status_refuses_apply(self):
        for status in en.TRANSITIONAL_STATUSES:
            ddb = FakeDynamoDB(status=status)
            code, payload = run(en, ["--table", "tbl1", "--mode", "THROTTLED_KEYS", "--apply"],
                                dynamodb=ddb, env={"DBOPS_DDB_CI_ENABLE": "approved"})
            self.assertEqual(code, 3, status)
            self.assertEqual(payload["status"], "in_transition")
            self.assertEqual(ddb.update_kwargs, [])

    def test_fail_closed_policy_is_documented(self):
        self.assertIn("fail-closed", en.__doc__)
        self.assertEqual(en.KNOWN_STATUSES,
                         ("ENABLING", "ENABLED", "DISABLING", "DISABLED", "FAILED"))

    def test_describe_failure_blocks_change_with_exit_3(self):
        ddb = FakeDynamoDB(fail=True)
        code, payload = run(en, ["--table", "tbl1", "--mode", "THROTTLED_KEYS", "--apply"],
                            dynamodb=ddb, env={"DBOPS_DDB_CI_ENABLE": "approved"})
        self.assertEqual(code, 3)
        self.assertEqual(payload["stage"], "describe_contributor_insights")
        self.assertEqual(ddb.update_kwargs, [])

    def test_official_modes_and_actions_only(self):
        self.assertEqual(en.MODES, ("ACCESSED_AND_THROTTLED_KEYS", "THROTTLED_KEYS"))
        self.assertEqual(en.ACTIONS, {"enable": "ENABLE", "disable": "DISABLE"})
        with self.assertRaises(SystemExit):
            en.build_parser().parse_args(["--table", "tbl1", "--mode", "ALL_KEYS"])

    def test_kms_and_fgac_warning_documented(self):
        self.assertIn("KMS", en.__doc__)
        self.assertIn("FGAC", en.__doc__)
        self.assertIn("KMS", en.KEY_EXPOSURE_WARNING)


class RegistryContract(unittest.TestCase):
    REQUIRED = ("collects_and_diagnoses", "script_path", "enable", "disable", "default_off_reason",
                "load_source", "interval", "scope", "timeout_and_guards")

    def setUp(self):
        path = ROOT / "custom-metrics/dynamodb/optional-ondemand-20261015.yaml"
        self.registry = yaml.safe_load(path.read_text(encoding="utf-8"))

    def test_every_d_item_has_nine_fields(self):
        ids = [item["id"] for item in self.registry["items"]]
        self.assertIn("DDB-D5", ids)
        self.assertIn("DDB-D6", ids)
        for item in self.registry["items"]:
            for field in self.REQUIRED:
                self.assertTrue(str(item["d_requirements"].get(field, "")).strip(),
                                "%s.%s 누락" % (item["id"], field))

    def test_enable_cli_registered_as_d_item(self):
        by_id = {item["id"]: item for item in self.registry["items"]}
        req = by_id["DDB-D5"]["d_requirements"]
        self.assertIn("dynamodb-contributor-insights-enable.py", req["script_path"])
        self.assertIn("--apply", req["enable"])
        self.assertIn("DBOPS_DDB_CI_ENABLE=approved", req["enable"])

    def test_scripts_are_not_in_default_deploy_path(self):
        for name in ("dynamodb-contributor-insights-report.py",
                     "dynamodb-contributor-insights-enable.py"):
            for deploy in ("deploy.sh", "deploy-all.sh"):
                path = ROOT / deploy
                if path.exists():
                    self.assertNotIn(name, path.read_text(encoding="utf-8", errors="replace"),
                                     "%s 가 기본 배포 경로에 연결되면 D 계약 위반" % name)


if __name__ == "__main__":
    unittest.main(verbosity=1)
