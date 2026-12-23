"""Oracle 진단 도구 수집 완전성 오프라인 검증 (2026-10-25 collector-completeness).

AWS 를 호출하지 않는다 — 모든 클라이언트를 가짜 객체로 치환하고, 치환되지 않은 호출이
발생하면 AttributeError 로 테스트가 실패한다. strands 는 런타임 전용이라 더미로 주입한다.

검증 대상(이번 보완의 계약):
  - period_minutes 범위 밖 입력은 조용히 보정되지 않고 invalid_input 으로 거부된다
  - datapoint 가 없을 때 0 이 아니라 None + no_data 로 보고된다(모름 != 0)
  - SQL 원문은 리터럴/숫자가 마스킹된 뒤에만 실린다(절단 여부도 공시)
  - 권한거부/스로틀/그 외 실패가 구분되어 보고된다
  - OR-071~075 축(Network*/SwapUsage/ReplicaLag)이 CloudWatch 조회 목록에 포함된다
  - ODB pluggable_dbs 의 0 은 '없음' 이 아니라 '미조회' 로 공시된다
  - PI PartitionBy 교차(부하 x 대기)와 AlignedStart/EndTime, 절단 플래그가 노출된다
  - Enhanced Monitoring(RDSOSMetrics) 미가용은 error/no_data 로 구분된다
실행: python -m unittest discover -s tests -t .   (ai-agent 디렉터리에서)
"""

import datetime
import importlib.util
import json
import os
import sys
import types
import unittest

os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

_HERE = os.path.dirname(os.path.abspath(__file__))
_TOOLS = os.path.join(os.path.dirname(_HERE), "tools")

if "strands" not in sys.modules:
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub

_spec = importlib.util.spec_from_file_location(
    "oracle_tools", os.path.join(_TOOLS, "oracle_diagnostic_tools.py"))
ora = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ora)

TS = datetime.datetime(2026, 10, 25, 12, 0, tzinfo=datetime.timezone.utc)


class Boom(Exception):
    """response 를 가진 botocore ClientError 모사."""

    def __init__(self, code, message="denied"):
        super().__init__(message)
        self.response = {"Error": {"Code": code, "Message": message}}


class FakeCloudWatch:
    def __init__(self, datapoints=None, fail_for=None):
        self.datapoints = datapoints or {}
        self.fail_for = fail_for or {}
        self.requested = []

    def get_metric_statistics(self, **kwargs):
        name = kwargs["MetricName"]
        self.requested.append((name, kwargs["Statistics"][0], kwargs["Period"],
                               kwargs["Dimensions"]))
        if name in self.fail_for:
            raise self.fail_for[name]
        return {"Datapoints": self.datapoints.get(name, [])}


class FakePI:
    def __init__(self, **responses):
        self.responses = responses
        self.calls = []

    def _answer(self, key, kwargs):
        self.calls.append((key, kwargs))
        value = self.responses.get(key)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise AssertionError(f"테스트가 {key} 응답을 등록하지 않았다")
        return value

    def get_resource_metrics(self, **kw):
        return self._answer("get_resource_metrics", kw)

    def list_available_resource_metrics(self, **kw):
        return self._answer("list_available_resource_metrics", kw)

    def list_available_resource_dimensions(self, **kw):
        return self._answer("list_available_resource_dimensions", kw)

    def get_dimension_key_details(self, **kw):
        return self._answer("get_dimension_key_details", kw)

    def describe_dimension_keys(self, **kw):
        return self._answer("describe_dimension_keys", kw)


class FakeLogs:
    def __init__(self, events=None, error=None):
        self.events = events
        self.error = error
        self.calls = []

    def filter_log_events(self, **kw):
        # logs:GetLogEvents 는 정책에서 제외돼 있어 도구가 FilterLogEvents 만 호출한다.
        self.calls.append(kw)
        if self.error:
            raise self.error
        return {"events": self.events or []}


class FakeODB:
    """boto3 odb 클라이언트 모사 — PDB 열거 API 가 없는 현재 모델을 반영한다."""

    def __init__(self, vm_clusters=None, clusters_error=None):
        self._vm = vm_clusters or []
        self._clusters_error = clusters_error

    def list_cloud_vm_clusters(self):
        return {"cloudVmClusters": self._vm}

    def list_cloud_autonomous_vm_clusters(self):
        if self._clusters_error:
            raise self._clusters_error
        return {"cloudAutonomousVmClusters": []}


class _Patch(unittest.TestCase):
    def use(self, **clients):
        for attr, client in clients.items():
            original = getattr(ora, attr)
            setattr(ora, attr, lambda c=client: c)
            self.addCleanup(setattr, ora, attr, original)


# ───────────────────────────────── 헬퍼 계약 ─────────────────────────────────

class TestHelpers(unittest.TestCase):
    def test_window_rejects_out_of_range_and_non_int(self):
        for bad in (0, -5, 1441, 2.5, True, "30", None):
            with self.assertRaises(ValueError, msg=f"{bad!r} 이 통과했다"):
                ora._window(bad)

    def test_window_returns_requested_span(self):
        start, end, minutes = ora._window(30)
        self.assertEqual(minutes, 30)
        self.assertAlmostEqual((end - start).total_seconds(), 1800, delta=2)
        self.assertEqual(end.tzinfo, datetime.timezone.utc)

    def test_mask_sql_removes_literals_and_numbers(self):
        masked, flags = ora._mask_sql(
            "SELECT * FROM t WHERE email = 'alice@example.com' AND id = 42")
        self.assertNotIn("alice@example.com", masked)
        self.assertNotIn("42", masked)
        self.assertIn("'?'", masked)
        self.assertTrue(flags["masked"])
        self.assertFalse(flags["truncated"])

    def test_mask_sql_reports_truncation_instead_of_silent_cut(self):
        long_sql = "".join(("SELECT ", "col_a, " * 2000, "col_b FROM t"))
        masked, flags = ora._mask_sql(long_sql)
        self.assertTrue(flags["truncated"])
        self.assertEqual(flags["original_chars"], len(long_sql))
        self.assertEqual(len(masked), ora.SQL_TEXT_MAX_CHARS)

    def test_error_separates_permission_denied_and_throttling(self):
        denied = ora._error(Boom("AccessDeniedException"))
        self.assertTrue(denied["permission_denied"])
        self.assertFalse(denied["retryable"])
        throttled = ora._error(Boom("ThrottlingException"))
        self.assertTrue(throttled["retryable"])
        self.assertFalse(throttled["permission_denied"])
        plain = ora._error(RuntimeError("boom"))
        self.assertEqual(plain["error_class"], "RuntimeError")
        self.assertFalse(plain["retryable"])

    def test_avg_returns_none_for_no_values(self):
        self.assertIsNone(ora._avg([]))
        self.assertIsNone(ora._avg([None, None]))
        self.assertEqual(ora._avg([1.0, 2.0]), 1.5)


# ─────────────────────────── CloudWatch 축 보강 ───────────────────────────

class TestCloudWatchMetrics(_Patch):
    def test_network_swap_and_replica_lag_are_requested(self):
        cw = FakeCloudWatch()
        self.use(_get_cw_client=cw)
        result = ora.get_oracle_cloudwatch_metrics("ora-prod-1", period_minutes=30)
        asked = {name for name, _stat, _p, _d in cw.requested}
        for expected in ("NetworkReceiveThroughput", "NetworkTransmitThroughput",
                         "SwapUsage", "ReplicaLag"):
            self.assertIn(expected, asked, f"{expected} 가 조회 목록에 없다")
        self.assertEqual(result["metrics"]["SwapUsage"]["status"], "no_data")
        self.assertIsNone(result["metrics"]["SwapUsage"]["value"])

    def test_replica_lag_uses_maximum_not_average(self):
        cw = FakeCloudWatch()
        self.use(_get_cw_client=cw)
        ora.get_oracle_cloudwatch_metrics("ora-prod-1")
        stats = {name: stat for name, stat, _p, _d in cw.requested}
        self.assertEqual(stats["ReplicaLag"], "Maximum")

    def test_invalid_period_is_rejected_before_any_aws_call(self):
        cw = FakeCloudWatch()
        self.use(_get_cw_client=cw)
        out = ora.get_oracle_cloudwatch_metrics("ora-prod-1", period_minutes=0)
        self.assertEqual(out["status"], "invalid_input")
        self.assertEqual(cw.requested, [])

    def test_permission_error_is_not_reported_as_zero(self):
        cw = FakeCloudWatch(fail_for={"CPUUtilization": Boom("AccessDeniedException")})
        self.use(_get_cw_client=cw)
        out = ora.get_oracle_cloudwatch_metrics("ora-prod-1")
        self.assertIn("error", out["metrics"]["CPUUtilization"])
        self.assertNotIn("value", out["metrics"]["CPUUtilization"])

    def test_odb_tools_also_validate_period(self):
        cw = FakeCloudWatch()
        self.use(_get_cw_client=cw)
        self.assertEqual(
            ora.get_odb_vm_cluster_metrics("vm-1", period_minutes=99999)["status"],
            "invalid_input")
        self.assertEqual(
            ora.get_odb_database_metrics(container_db_id="cdb-1",
                                         period_minutes=-1)["status"],
            "invalid_input")
        self.assertEqual(cw.requested, [])


# ─────────────────────────── PI 기존 도구 하드닝 ───────────────────────────

class TestTopSqlAndWaitEvents(_Patch):
    def _metric(self, dims, values):
        return {"Key": {"Dimensions": dims},
                "DataPoints": [{"Timestamp": TS, "Value": v} for v in values]}

    def test_unknown_load_is_none_not_zero(self):
        pi = FakePI(get_resource_metrics={"MetricList": [
            self._metric({"db.sql.id": "aaa", "db.sql.statement": "SELECT 1 FROM dual"}, []),
            self._metric({"db.sql.id": "bbb", "db.sql.statement": "SELECT 2 FROM dual"}, [0.0]),
        ]})
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_top_sql("db-RESOURCE", limit=5)
        by_id = {e["sql_id"]: e for e in out["top_sql"]}
        self.assertIsNone(by_id["aaa"]["avg_load_aas"])
        self.assertEqual(by_id["aaa"]["status"], "no_data")
        self.assertEqual(by_id["bbb"]["avg_load_aas"], 0.0)
        self.assertNotIn("status", by_id["bbb"])

    def test_sql_text_is_masked_and_flagged(self):
        pi = FakePI(get_resource_metrics={"MetricList": [
            self._metric({"db.sql.id": "aaa",
                          "db.sql.statement": "SELECT * FROM users WHERE ssn = '123-45-6789'"},
                         [1.0]),
        ]})
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_top_sql("db-RESOURCE")
        entry = out["top_sql"][0]
        self.assertNotIn("123-45-6789", entry["sql_text_masked"])
        self.assertNotIn("sql_text", entry, "원문 키가 남아 있으면 마스킹 계약이 깨진다")
        self.assertTrue(entry["sql_text_flags"]["masked"])

    def test_top_sql_reports_pi_limit_truncation(self):
        pi = FakePI(get_resource_metrics={"MetricList": [
            self._metric({"db.sql.id": f"id{i}", "db.sql.statement": "SELECT 1 FROM dual"},
                         [1.0]) for i in range(3)
        ]})
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_top_sql("db-RESOURCE", limit=3)
        self.assertTrue(out["truncated_by_pi_limit"])
        self.assertEqual(out["status"], "ok")

    def test_top_sql_error_is_classified(self):
        pi = FakePI(get_resource_metrics=Boom("AccessDeniedException"))
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_top_sql("db-RESOURCE")
        self.assertEqual(out["status"], "error")
        self.assertTrue(out["permission_denied"])

    def test_wait_events_unknown_is_none_and_class_defaults_to_unknown(self):
        pi = FakePI(get_resource_metrics={"MetricList": [
            self._metric({"db.wait_event.name": "log file sync"}, []),
        ]})
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_wait_events("db-RESOURCE")
        self.assertIsNone(out["wait_events"][0]["avg_load_aas"])
        self.assertEqual(out["wait_events"][0]["wait_class"], "UNKNOWN")

    def test_wait_events_empty_is_no_data_not_ok(self):
        pi = FakePI(get_resource_metrics={"MetricList": []})
        self.use(_get_pi_client=pi)
        self.assertEqual(ora.get_oracle_wait_events("db-RESOURCE")["status"], "no_data")


# ───────────────────────────── 신규 도구 ─────────────────────────────

class TestPiCapability(_Patch):
    def test_both_failures_report_unavailable_not_empty(self):
        pi = FakePI(list_available_resource_metrics=Boom("AccessDeniedException"),
                    list_available_resource_dimensions=Boom("AccessDeniedException"))
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_pi_capability("db-RESOURCE")
        self.assertEqual(out["status"], "unavailable")
        self.assertTrue(out["metrics_error"]["permission_denied"])
        self.assertIn("부하 없음", out["note"])

    def test_partial_failure_is_marked_partial(self):
        pi = FakePI(
            list_available_resource_metrics={"Metrics": [{"Metric": "db.load.avg"},
                                                         {"Metric": "os.cpuUtilization.total"}]},
            list_available_resource_dimensions=Boom("ThrottlingException"))
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_pi_capability("db-RESOURCE")
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["metrics"], ["db.load.avg", "os.cpuUtilization.total"])
        self.assertTrue(out["dimensions_error"]["retryable"])

    def test_dimension_groups_are_flattened(self):
        pi = FakePI(
            list_available_resource_metrics={"Metrics": [{"Metric": "db.load.avg"}],
                                             "NextToken": "more"},
            list_available_resource_dimensions={"MetricDimensions": [
                {"Metric": "db.load.avg", "Groups": [
                    {"Group": "db.sql", "Dimensions": [{"Identifier": "db.sql.id"},
                                                       {"Identifier": "db.sql.statement"}]},
                ]}]})
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_pi_capability("db-RESOURCE")
        self.assertTrue(out["metrics_truncated"])
        self.assertEqual(out["dimensions"][0]["group"], "db.sql")
        self.assertIn("db.sql.id", out["dimensions"][0]["dimensions"])

    def test_missing_identifier_is_invalid_input(self):
        self.assertEqual(ora.get_oracle_pi_capability("")["status"], "invalid_input")


class TestSqlFullText(_Patch):
    def test_processing_status_is_not_reported_as_missing(self):
        pi = FakePI(get_dimension_key_details={"Dimensions": [
            {"Dimension": "db.sql.statement", "Status": "PROCESSING"}]})
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_sql_full_text("db-RESOURCE", "abc123")
        self.assertEqual(out["status"], "not_available")
        self.assertEqual(out["pi_status"], "PROCESSING")
        self.assertIsNone(out["sql_text_masked"])

    def test_available_statement_is_masked(self):
        pi = FakePI(get_dimension_key_details={"Dimensions": [
            {"Dimension": "db.sql.statement", "Status": "AVAILABLE",
             "Value": "UPDATE accounts SET bal = 100 WHERE owner = 'bob'"}]})
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_sql_full_text("db-RESOURCE", "abc123")
        self.assertEqual(out["status"], "ok")
        self.assertNotIn("bob", out["sql_text_masked"])
        self.assertNotIn("100", out["sql_text_masked"])

    def test_requires_both_arguments(self):
        self.assertEqual(ora.get_oracle_sql_full_text("db-R", "")["status"], "invalid_input")

    def test_empty_dimensions_is_no_data(self):
        pi = FakePI(get_dimension_key_details={"Dimensions": []})
        self.use(_get_pi_client=pi)
        self.assertEqual(ora.get_oracle_sql_full_text("db-R", "abc")["status"], "no_data")


class TestLoadAttribution(_Patch):
    def _response(self):
        return {
            "AlignedStartTime": TS,
            "AlignedEndTime": TS + datetime.timedelta(minutes=30),
            "Total": 4.0,
            "PartitionKeys": [
                {"Dimensions": {"db.wait_event.name": "log file sync"}},
                {"Dimensions": {"db.wait_event.name": "db file sequential read"}},
            ],
            "Keys": [
                {"Dimensions": {"db.sql.id": "aaa",
                                "db.sql.statement": "SELECT * FROM t WHERE id = 7"},
                 "Total": 3.0, "Partitions": [2.0, 1.0]},
            ],
            "NextToken": "more",
        }

    def test_partitions_are_named_by_wait_event(self):
        pi = FakePI(describe_dimension_keys=self._response())
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_load_attribution("db-RESOURCE", group="db.sql", limit=5)
        key = out["keys"][0]
        self.assertEqual(key["by_wait_event"][0]["wait_event"], "log file sync")
        self.assertEqual(key["by_wait_event"][1]["load_aas"], 1.0)
        self.assertEqual(out["partitioned_by"], "db.wait_event")

    def test_aligned_window_and_truncation_are_exposed(self):
        pi = FakePI(describe_dimension_keys=self._response())
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_load_attribution("db-RESOURCE", group="db.sql")
        self.assertEqual(out["aligned_start_time"], TS.isoformat())
        self.assertTrue(out["truncated"])

    def test_sql_statement_is_masked_and_removed_from_dimensions(self):
        pi = FakePI(describe_dimension_keys=self._response())
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_load_attribution("db-RESOURCE", group="db.sql")
        key = out["keys"][0]
        self.assertNotIn("db.sql.statement", key["dimensions"])
        self.assertNotIn("7", key["sql_text_masked"])

    def test_wait_event_group_is_not_partitioned_by_itself(self):
        resp = self._response()
        resp.pop("PartitionKeys")
        resp["Keys"] = [{"Dimensions": {"db.wait_event.name": "log file sync"}, "Total": 1.0}]
        pi = FakePI(describe_dimension_keys=resp)
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_load_attribution("db-RESOURCE", group="db.wait_event")
        self.assertIsNone(out["partitioned_by"])
        self.assertNotIn("PartitionBy", pi.calls[0][1])

    def test_bad_limit_and_period_are_rejected(self):
        self.assertEqual(ora.get_oracle_load_attribution("db-R", limit=0)["status"],
                         "invalid_input")
        self.assertEqual(ora.get_oracle_load_attribution("db-R", period_minutes=0)["status"],
                         "invalid_input")
        self.assertEqual(ora.get_oracle_load_attribution("")["status"], "invalid_input")


class TestOsProcessList(_Patch):
    def _event(self):
        payload = {
            "timestamp": "2026-10-25T12:00:00Z",
            "uptime": "10 days",
            "numVCPUs": 4,
            "processList": [
                {"name": "oracle_1234_orcl", "cpuUsedPc": 12.5, "memoryUsedPc": 3.1,
                 "rss": 100, "vss": 200, "parentID": 1},
                {"name": "rdsadmin", "cpuUsedPc": 44.0, "memoryUsedPc": 1.0,
                 "rss": 10, "vss": 20, "parentID": 1},
                {"name": "OS processes", "cpuUsedPc": 0.5},
            ],
        }
        return {"timestamp": 1, "message": json.dumps(payload)}

    def test_processes_are_ranked_and_truncation_flagged(self):
        logs = FakeLogs(events=[self._event()])
        self.use(_get_logs_client=logs)
        out = ora.get_oracle_os_process_list("db-RESOURCE", top_n=2)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["top_processes"][0]["name"], "rdsadmin")
        self.assertEqual(out["process_count"], 3)
        self.assertTrue(out["truncated"])
        self.assertEqual(logs.calls[0]["logGroupName"], "RDSOSMetrics")
        self.assertEqual(logs.calls[0]["logStreamNames"], ["db-RESOURCE"])
        self.assertEqual(logs.calls[0]["limit"], ora.OS_METRICS_EVENT_LIMIT)
        self.assertGreater(logs.calls[0]["startTime"], 0)

    def test_missing_log_group_is_error_with_actionable_note(self):
        logs = FakeLogs(error=Boom("ResourceNotFoundException", "no such group"))
        self.use(_get_logs_client=logs)
        out = ora.get_oracle_os_process_list("db-RESOURCE")
        self.assertEqual(out["status"], "error")
        self.assertIn("Enhanced Monitoring", out["note"])
        self.assertFalse(out["permission_denied"])

    def test_empty_stream_is_no_data(self):
        logs = FakeLogs(events=[])
        self.use(_get_logs_client=logs)
        self.assertEqual(ora.get_oracle_os_process_list("db-R")["status"], "no_data")

    def test_broken_json_is_parse_error_not_silent_empty(self):
        logs = FakeLogs(events=[{"timestamp": 1, "message": "{not json"}])
        self.use(_get_logs_client=logs)
        out = ora.get_oracle_os_process_list("db-R")
        self.assertEqual(out["status"], "parse_error")

    def test_bad_arguments_rejected(self):
        self.assertEqual(ora.get_oracle_os_process_list("")["status"], "invalid_input")
        self.assertEqual(ora.get_oracle_os_process_list("db-R", top_n=0)["status"],
                         "invalid_input")


class TestOdbDiscoveryHonesty(_Patch):
    def test_pluggable_dbs_zero_is_declared_as_not_queried(self):
        odb = FakeODB(vm_clusters=[{"cloudVmClusterId": "vm-1", "displayName": "vm"}])
        self.use(_get_odb_client=odb)
        out = ora.list_odb_instances()
        self.assertEqual(out["pluggable_dbs"], [])
        self.assertEqual(out["pluggable_dbs_status"], "provider_unavailable")
        self.assertIn("미조회", out["pluggable_dbs_note"])

    def test_summary_separates_vm_clusters_from_component_total(self):
        odb = FakeODB(vm_clusters=[{"cloudVmClusterId": "vm-1"},
                                   {"cloudVmClusterId": "vm-2"}])

        class FakeRDS:
            def get_paginator(self, name):
                class P:
                    def paginate(self):
                        return iter([{"DBInstances": []}])
                return P()

        self.use(_get_odb_client=odb, _get_rds_client=FakeRDS())
        out = ora.list_all_oracle_instances()
        self.assertEqual(out["summary"]["odb_vm_cluster_count"], 2)
        self.assertEqual(out["summary"]["odb_component_total"], 2)
        self.assertEqual(out["summary"]["odb_pluggable_dbs_status"], "provider_unavailable")

    def test_container_db_failure_is_surfaced(self):
        odb = FakeODB(vm_clusters=[], clusters_error=Boom("AccessDeniedException"))
        self.use(_get_odb_client=odb)
        out = ora.list_odb_instances()
        self.assertEqual(out["container_dbs_status"], "error")
        self.assertEqual(out["container_dbs_error_class"], "Boom")


if __name__ == "__main__":
    unittest.main(verbosity=2)
