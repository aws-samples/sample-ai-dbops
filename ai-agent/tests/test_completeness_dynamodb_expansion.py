"""DynamoDB real collector + deterministic decision path, network forbidden by runner."""
from pathlib import Path
from datetime import datetime, timedelta, timezone
import copy, importlib.util, json, sys, types, unittest
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if "strands" not in sys.modules:
    stub = types.ModuleType("strands"); stub.tool = lambda f: f; sys.modules["strands"] = stub
from tools import dynamodb_decision_evidence as e

LEAK_VALUE = "secret"  # 가려져야 하는 가짜 값
spec = importlib.util.spec_from_file_location("ddb_expansion_actual", ROOT / "tools/dynamodb_diagnostic_tools.py")
d = importlib.util.module_from_spec(spec); spec.loader.exec_module(d)
NOW = datetime(2026, 10, 25, 12, tzinfo=timezone.utc)
KEY = "arn:aws:kms:ap-northeast-2:123456789012:key/12345678-1234-1234-1234-123456789012"
TABLE_ARN = "arn:aws:dynamodb:ap-northeast-2:123456789012:table/table"

def desc(state=e.KMS_REASON):
    return {"TableName": "table", "TableArn": TABLE_ARN, "TableStatus": state,
            "SSEDescription": {"Status": "ENABLED", "SSEType": "KMS", "KMSMasterKeyArn": KEY,
                               "InaccessibleEncryptionDateTime": NOW - timedelta(days=2)}}

def latency(count=100, total=1090):
    base = {"status": "ok", "complete": True, "issues": [], "coverage_signature": "match",
            "window_start_utc": "a", "window_end_utc": "b", "period_seconds": 60}
    return {"dimension_discovery": {"status": "ok"}, "by_operation": {
        "Query": {"Sum": dict(base, value=total), "SampleCount": dict(base, value=count)}}}

class Encryption(unittest.TestCase):
    def decide(self, raw):
        return e.encryption_decision(e.encryption_context(raw, "table", NOW), NOW)
    def test_positive_recommendation_target_and_no_execution(self):
        out = self.decide(desc())
        self.assertEqual(out["decision"], "RECOMMEND")
        self.assertEqual(out["action_target"]["key_arn"], KEY)
        self.assertFalse(out["execution_supported"]); self.assertFalse(out["mutation_performed"])
    def test_same_cloudwatch_symptom_different_control_plane(self):
        self.assertEqual(self.decide(desc())["decision"], "RECOMMEND")
        self.assertEqual(self.decide(desc("ACTIVE"))["decision"], "NOT_ESTABLISHED")
    def test_missing_required_fields_refuses(self):
        for field in ("KMSMasterKeyArn", "InaccessibleEncryptionDateTime"):
            with self.subTest(field=field):
                raw = desc(); raw["SSEDescription"].pop(field)
                self.assertEqual(self.decide(raw)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_missing_sse_does_not_imply_disabled(self):
        raw = desc("ACTIVE"); raw.pop("SSEDescription")
        out = e.encryption_context(raw, "table", NOW)
        self.assertIsNone(out["sse_status"]); self.assertEqual(self.decide(raw)["decision"], "NOT_ESTABLISHED")
    def test_malformed_sse_is_not_success(self):
        for value in ([], True, "ENABLED"):
            with self.subTest(value=value):
                raw = desc(); raw["SSEDescription"] = value
                self.assertEqual(self.decide(raw)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_invalid_sse_state_refuses(self):
        for value in ([], "madeup", 1):
            with self.subTest(value=value):
                raw = desc(); raw["SSEDescription"]["Status"] = value
                self.assertEqual(self.decide(raw)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_future_naive_bad_timestamp_refuses(self):
        for value in (NOW + timedelta(seconds=1), NOW.replace(tzinfo=None), "yesterday", True):
            with self.subTest(value=str(value)):
                raw = desc(); raw["SSEDescription"]["InaccessibleEncryptionDateTime"] = value
                self.assertEqual(self.decide(raw)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_cross_account_region_partition_refuses(self):
        for key in (KEY.replace("123456789012:key", "000000000000:key"), KEY.replace("ap-northeast-2", "us-east-1"), KEY.replace("arn:aws:", "arn:aws-cn:")):
            with self.subTest(key=key):
                raw = desc(); raw["SSEDescription"]["KMSMasterKeyArn"] = key
                self.assertEqual(self.decide(raw)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_bad_key_arn_not_echoed(self):
        raw = desc(); raw["SSEDescription"]["KMSMasterKeyArn"] = "secret\ncontrol"
        out = e.encryption_context(raw, "table", NOW)
        self.assertNotIn("secret", json.dumps(out)); self.assertIsNone(out["kms_key_arn"])
    def test_missing_table_identity_refuses(self):
        raw = desc(); raw.pop("TableArn")
        self.assertEqual(self.decide(raw)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_other_table_identity_refuses(self):
        raw = desc(); raw["TableArn"] += "other"
        self.assertEqual(self.decide(raw)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_archival_is_different_recovery_not_blind_restore(self):
        for state in ("ARCHIVING", "ARCHIVED"):
            with self.subTest(state=state):
                raw = desc(state); raw["ArchivalSummary"] = {"ArchivalReason": e.KMS_REASON, "ArchivalDateTime": NOW}
                out = self.decide(raw); self.assertEqual(out["decision"], "DO_NOT_APPLY"); self.assertIsNone(out["action_target"])
    def test_unknown_table_state_refuses(self):
        for value in (None, [], "NEW_FUTURE_STATE"):
            with self.subTest(value=value):
                self.assertEqual(self.decide(desc(value))["decision"], "INSUFFICIENT_EVIDENCE")
    def test_stale_observation_refuses(self):
        ctx = e.encryption_context(desc(), "table", NOW)
        self.assertEqual(e.encryption_decision(ctx, NOW + timedelta(seconds=301))["decision"], "INSUFFICIENT_EVIDENCE")
    def test_future_observation_refuses(self):
        ctx = e.encryption_context(desc(), "table", NOW)
        self.assertEqual(e.encryption_decision(ctx, NOW - timedelta(seconds=1))["decision"], "INSUFFICIENT_EVIDENCE")
    def test_collector_errors_refuse(self):
        for value in (None, {}, {"status": "error"}):
            with self.subTest(value=value):
                self.assertEqual(e.encryption_decision(value, NOW)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_malformed_archive_refuses(self):
        raw = desc(); raw["ArchivalSummary"] = []
        self.assertEqual(self.decide(raw)["decision"], "INSUFFICIENT_EVIDENCE")
    def test_output_is_json_finite_bounded(self):
        ctx = e.encryption_context(desc(), "table", NOW)
        self.assertLess(len(json.dumps(ctx, allow_nan=False)), 5000)

class SuccessStatistics(unittest.TestCase):
    def summary(self, m):
        return e.successful_request_summary(m)["operations"][0]
    def test_weighted_average_not_mean_of_means(self):
        self.assertEqual(self.summary(latency())["request_weighted_latency_ms"], 10.9)
    def test_same_period_means_different_workload_mix_distinguished(self):
        self.assertEqual(self.summary(latency(100, 1090))["request_weighted_latency_ms"], 10.9)
        self.assertEqual(self.summary(latency(100, 9910))["request_weighted_latency_ms"], 99.1)
    def test_missing_count_refuses_mean(self):
        m = latency(); m["by_operation"]["Query"].pop("SampleCount")
        self.assertIsNone(self.summary(m)["request_weighted_latency_ms"])
    def test_missing_sum_refuses_mean(self):
        m = latency(); m["by_operation"]["Query"].pop("Sum")
        self.assertIsNone(self.summary(m)["request_weighted_latency_ms"])
    def test_unaligned_coverage_refuses(self):
        m = latency(); m["by_operation"]["Query"]["SampleCount"]["coverage_signature"] = "other"
        self.assertEqual(self.summary(m)["status"], "unknown")
    def test_mismatched_window_refuses(self):
        for field in ("window_start_utc", "window_end_utc", "period_seconds"):
            with self.subTest(field=field):
                m = latency(); m["by_operation"]["Query"]["SampleCount"][field] = "other"
                self.assertEqual(self.summary(m)["status"], "unknown")
    def test_invalid_count_refuses(self):
        for value in (True, "100", -1, 1.5, float("nan"), float("inf")):
            with self.subTest(value=str(value)):
                self.assertEqual(self.summary(latency(value))["status"], "unknown")
    def test_invalid_sum_refuses(self):
        for value in (True, "100", -1, float("nan"), float("inf")):
            with self.subTest(value=str(value)):
                self.assertEqual(self.summary(latency(total=value))["status"], "unknown")
    def test_zero_is_not_missing_but_mean_undefined(self):
        out = self.summary(latency(0, 0)); self.assertEqual(out["status"], "ok"); self.assertEqual(out["observed_successful_requests"], 0); self.assertIsNone(out["request_weighted_latency_ms"])
    def test_zero_count_nonzero_sum_inconsistent(self):
        self.assertEqual(self.summary(latency(0, 10))["status"], "unknown")
    def test_partial_or_incomplete_refuses(self):
        for change in ({"status": "partial"}, {"complete": False}, {"issues": ["bad"]}):
            with self.subTest(change=change):
                m = latency(); m["by_operation"]["Query"]["SampleCount"].update(change)
                self.assertEqual(self.summary(m)["status"], "unknown")
    def test_discovery_partial_refuses(self):
        m = latency(); m["dimension_discovery"]["status"] = "partial"
        self.assertEqual(self.summary(m)["status"], "unknown")
    def test_missing_coverage_refuses(self):
        m = latency(); m["by_operation"]["Query"]["Sum"].pop("coverage_signature")
        self.assertEqual(self.summary(m)["status"], "unknown")
    def test_no_attempt_or_retry_rate_fabricated(self):
        out = e.successful_request_summary(latency())
        self.assertNotIn("retry_rate", out); self.assertNotIn("total_requests", out)
    def test_operations_not_aggregated_together(self):
        m = latency(); m["by_operation"]["Scan"] = copy.deepcopy(m["by_operation"]["Query"])
        self.assertEqual({r["operation"] for r in e.successful_request_summary(m)["operations"]}, {"Query", "Scan"})

class ActualCollector(unittest.TestCase):
    def collect(self, raw=None, include=True, failure=None, registry=False):
        raw = desc() if raw is None else raw
        calls, requests = [], []
        def describe_table(**kw):
            calls.append(("DescribeTable", kw))
            if failure: raise failure
            return {"Table": raw}
        def ttl(**kw): calls.append(("DescribeTimeToLive", kw)); return {"TimeToLiveDescription": {"TimeToLiveStatus": "DISABLED"}}
        def discover(cw, name, filters, required):
            if name in d._OPERATION_METRICS:
                return [[{"Name": "TableName", "Value": "table"}, {"Name": "Operation", "Value": "Query"}]], {"status": "ok"}
            return [], {"status": "ok"}
        def metric_data(**kw):
            requests.extend(kw["MetricDataQueries"])
            results=[]
            for q in kw["MetricDataQueries"]:
                stat=q["MetricStat"]["Stat"]
                value={"Sum": 1090, "SampleCount": 100, "Average": 55, "p99": 100}.get(stat, 1)
                results.append({"Id": q["Id"], "StatusCode": "Complete", "Values": [value], "Timestamps": [NOW-timedelta(minutes=1)]})
            return {"MetricDataResults": results}
        aws = types.SimpleNamespace(describe_table=describe_table, describe_time_to_live=ttl)
        cw = types.SimpleNamespace(get_metric_data=metric_data)
        clock = types.SimpleNamespace(now=lambda tz: NOW)
        with patch.object(d, "_get_ddb_client", return_value=aws), patch.object(d, "_get_cw_client", return_value=cw), patch.object(d, "_discover_combos", side_effect=discover), patch.object(d, "_window", return_value=(NOW-timedelta(minutes=30), NOW)), patch.object(d, "encryption_context", side_effect=lambda raw, name: e.encryption_context(raw, name, NOW)), patch.object(d, "encryption_decision", side_effect=lambda ctx: e.encryption_decision(ctx, NOW)):
            if registry:
                from diagnostics.registry import load_registry
                out = load_registry().call("dynamodb.get_dynamodb_table_metrics", {"table_name": "table", "include_table_context": include}, importer=lambda name: d)
            else:
                out=d.get_dynamodb_table_metrics("table", include_table_context=include)
        return out, calls, requests
    def test_actual_describe_consumed_and_recommendation_emitted(self):
        out,calls,_=self.collect(); self.assertEqual(len(calls),2)
        self.assertEqual(out["decision_evidence"]["encryption_access"]["decision"], "RECOMMEND")
        self.assertEqual(out["table_context"]["encryption_evidence"]["kms_key_arn"],KEY)
    def test_same_cw_signal_different_cause_changes_decision(self):
        blocked,_,_=self.collect(); active,_,_=self.collect(desc("ACTIVE"))
        self.assertEqual(blocked["metrics"], active["metrics"])
        self.assertNotEqual(blocked["decision_evidence"], active["decision_evidence"])
    def test_actual_samplecount_and_sum_requested_correct_dimensions(self):
        out,_,queries=self.collect()
        qs=[q["MetricStat"] for q in queries if q["MetricStat"]["Metric"]["MetricName"]=="SuccessfulRequestLatency"]
        self.assertEqual({q["Stat"] for q in qs},{"Average","p99","Sum","SampleCount"})
        self.assertTrue(all({d["Name"] for d in q["Metric"]["Dimensions"]}=={"TableName","Operation"} for q in qs))
        self.assertEqual(out["metrics"]["SuccessfulRequestSummary"]["operations"][0]["request_weighted_latency_ms"],10.9)
        self.assertEqual(out["metrics"]["SuccessfulRequestLatency"]["by_operation"]["Query"]["SampleCount"]["unit"],"Count")
    def test_context_disabled_no_hidden_describe(self):
        out,calls,_=self.collect(include=False); self.assertEqual(calls,[])
        self.assertEqual(out["decision_evidence"]["encryption_access"]["decision"],"INSUFFICIENT_EVIDENCE")
    def test_describe_failure_refuses_and_sanitizes(self):
        out,_,_=self.collect(failure=RuntimeError("secret"))
        self.assertEqual(out["decision_evidence"]["encryption_access"]["decision"],"INSUFFICIENT_EVIDENCE")
        self.assertNotIn("secret",json.dumps(out))
    def test_describe_target_mismatch_refuses(self):
        raw=desc();raw["TableName"]="other"
        out,_,_=self.collect(raw)
        self.assertEqual(out["decision_evidence"]["encryption_access"]["decision"],"INSUFFICIENT_EVIDENCE")
    def test_registry_dispatch_preserves_real_decision(self):
        out,_,_=self.collect(registry=True)
        self.assertEqual(out["decision_evidence"]["encryption_access"]["decision"],"RECOMMEND")
        self.assertEqual(out["metrics"]["SuccessfulRequestSummary"]["operations"][0]["observed_successful_requests"],100)
    def test_safe_transport_preserves_target_and_summary(self):
        from tools.diagnostic_observation import safe_payload
        raw,_,_=self.collect()
        out,info=safe_payload(raw)
        self.assertEqual(out["decision_evidence"]["encryption_access"]["action_target"]["key_arn"],KEY)
        self.assertEqual(out["metrics"]["SuccessfulRequestSummary"]["operations"][0]["request_weighted_latency_ms"],10.9)
        self.assertFalse(info["truncated"])
    def test_safe_transport_preserves_all_operation_rows(self):
        from tools.diagnostic_observation import safe_payload
        raw,_,_=self.collect()
        out,info=safe_payload(raw)
        for name in d._OPERATION_METRICS:
            with self.subTest(metric=name):
                rows=out["metrics"][name]["operation_rows"]
                self.assertEqual(rows[0]["operation"],"Query")
                self.assertEqual(rows[0]["statistics"],raw["metrics"][name]["by_operation"]["Query"])
        self.assertFalse(info["truncated"])
    def test_safe_transport_count_allowlist_does_not_weaken_redaction(self):
        from tools.diagnostic_observation import safe_payload
        for name in ("SystemErrors", "UserErrors", "FaultInjectionServiceInducedErrors"):
            with self.subTest(name=name):
                out,info=safe_payload({name:{"unit":"Count","dimensions":[],"value":4,"error":"secret","query":"secret","password":LEAK_VALUE}})
                self.assertEqual(out[name]["value"],4)
                self.assertNotIn("secret",json.dumps(out))
                self.assertEqual(info["redacted_fields"],3)
                for bad in ("secret", {"unit":"Milliseconds","dimensions":[]}, {"unit":"Count"}):
                    self.assertNotIn(name,safe_payload({name:bad})[0])
        out,_=safe_payload({"MySystemErrors":{"unit":"Count","dimensions":[]}})
        self.assertEqual(out,{})
    def test_no_new_api_calls_or_mutation(self):
        _,calls,_=self.collect();self.assertEqual([x[0] for x in calls],["DescribeTable","DescribeTimeToLive"])

if __name__ == "__main__": unittest.main(verbosity=2)
