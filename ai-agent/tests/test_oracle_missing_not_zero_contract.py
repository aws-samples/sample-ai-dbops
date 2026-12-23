"""Oracle P1/P2 계약 회귀 — '모름' 을 0/정상으로 바꾸지 않는다 (2026-11-05 재개 수리 전용).

AWS/DB 를 호출하지 않는다 — 모든 클라이언트를 가짜로 치환하고, 치환되지 않은 호출은
AttributeError 로 실패한다. oracle_native_details 는 외부 의존이 없어 평면 로드한다.

test_completeness_Oracle.py 가 이미 보는 축은 중복하지 않고, 이번 복구에서 되돌아갈 수
있는 경계만 고정한다:

P1 (tools/oracle_diagnostic_tools.py 이름 단위 계약 복구)
  - 창 집계: Sum 은 창 전체 합산이다. 마지막 5분 버킷만 보고 창 값처럼 광고하지 않는다
    (FullScan3x B4-S08 가 공유 헬퍼로 이동했으므로 헬퍼 쪽에서 다시 고정한다).
  - NaN/Inf/비수치 datapoint 는 숫자가 되지 않고, 걸러낸 사유가 공시된다.
  - bool 은 period_minutes/limit 로 받지 않는다(True == 1 로 통과하면 '1분을 봤다' 가 숨는다).
  - 실패·미조회·결측 응답에 값 0 이 섞이지 않는다.
  - PI 페이지 상한에 걸리면 잘림이 공시되고 행이 조용히 사라지지 않는다.
  - ODB pluggable 열거 API 가 있는 클라이언트에서는 'api_available_not_called' 로 구분된다.

P2 (tools/oracle_native_details.py 복원 + 소비 배선)
  - 소비 모듈이 실제로 쓰는 이름이 전부 존재한다(원문에서 사용처를 뽑아 대조 = fail-closed).
  - 행수 상한은 반환 상한이며 서버 작업량 상한이 아니라고 공시된다.
  - 컨테이너 열 미수집은 unknown 이며 0(전체 CDB)으로 치환되지 않는다.
  - 허용목록 밖/문자열형 파라미터 값은 비노출이고 사유가 남는다.
  - DataGuard 신선도는 1회 수집으로 단정하지 않는다.
실행: python -m pytest tests/test_oracle_missing_not_zero_contract.py   (ai-agent 디렉터리에서)
"""

import ast
import datetime
import importlib.util
import math
import os
import re
import sys
import types
import unittest

os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

_HERE = os.path.dirname(os.path.abspath(__file__))
_AI_AGENT = os.path.dirname(_HERE)
_TOOLS = os.path.join(_AI_AGENT, "tools")

if "strands" not in sys.modules:
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_TOOLS, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ora = _load("oracle_tools_p1", "oracle_diagnostic_tools.py")
nat = _load("oracle_native_details_p2", "oracle_native_details.py")

TS = datetime.datetime(2026, 11, 5, 3, 0, tzinfo=datetime.timezone.utc)


class Boom(Exception):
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
        self.requested.append(kwargs)
        if name in self.fail_for:
            raise self.fail_for[name]
        return {"Datapoints": list(self.datapoints.get(name, []))}


class FakePI:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get_resource_metrics(self, **kw):
        self.calls.append(kw)
        if not self.pages:
            raise AssertionError("테스트가 등록한 페이지보다 많이 호출됐다")
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page


class _Patch(unittest.TestCase):
    def use(self, **clients):
        for attr, client in clients.items():
            original = getattr(ora, attr)
            setattr(ora, attr, lambda c=client: c)
            self.addCleanup(setattr, ora, attr, original)


def _no_zero_values(obj, path="root"):
    """응답 트리에서 '값' 자리에 0 이 들어간 지점을 모아 돌려준다."""
    hits = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in ("value", "avg_load_aas", "load_aas", "total_load_aas") and value == 0 \
                    and not isinstance(value, bool):
                hits.append(f"{path}.{key}")
            hits += _no_zero_values(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for index, item in enumerate(obj):
            hits += _no_zero_values(item, f"{path}[{index}]")
    return hits


# ───────────────────── P1: 창 집계와 결측 ─────────────────────

class TestWindowAggregation(_Patch):
    def _points(self, stat, values):
        return [{"Timestamp": TS + datetime.timedelta(seconds=300 * i), stat: v}
                for i, v in enumerate(values)]

    def test_sum_covers_whole_window_not_last_bucket(self):
        values = [10.0, 20.0, 30.0]
        cw = FakeCloudWatch(datapoints={"ReadIOPS": self._points("Sum", values)})
        start = TS - datetime.timedelta(seconds=1)
        end = TS + datetime.timedelta(minutes=30)
        entry = ora._cw_metric(cw, "AWS/RDS", "ReadIOPS",
                               [{"Name": "DBInstanceIdentifier", "Value": "ora-1"}],
                               "Sum", "Count", start, end, 30)
        self.assertEqual(entry["value"], sum(values),
                         "마지막 버킷만 보고 창 값처럼 광고하면 급증이 축소된다")
        self.assertEqual(entry["datapoints"], len(values))

    def test_maximum_is_window_max_and_average_is_window_mean(self):
        start = TS - datetime.timedelta(seconds=1)
        end = TS + datetime.timedelta(minutes=30)
        for stat, expected in (("Maximum", 30.0), ("Average", 20.0), ("Minimum", 10.0)):
            cw = FakeCloudWatch(datapoints={"M": self._points(stat, [10.0, 20.0, 30.0])})
            entry = ora._cw_metric(cw, "AWS/RDS", "M", [], stat, "Count", start, end, 30)
            self.assertEqual(entry["value"], expected, stat)

    def test_nonfinite_datapoints_never_become_numbers(self):
        start = TS - datetime.timedelta(seconds=1)
        end = TS + datetime.timedelta(minutes=30)
        points = self._points("Average", [float("nan"), float("inf"), -float("inf")])
        cw = FakeCloudWatch(datapoints={"CPUUtilization": points})
        entry = ora._cw_metric(cw, "AWS/RDS", "CPUUtilization", [], "Average", "Percent",
                               start, end, 30)
        self.assertIsNone(entry["value"])
        self.assertEqual(entry["status"], "no_data")
        self.assertIn("integrity_issues", entry,
                      "걸러낸 사유를 공시하지 않으면 평균이 왜 달라졌는지 알 수 없다")

    def test_aggregate_returns_none_not_zero_for_empty(self):
        self.assertIsNone(ora._cw_aggregate([], "Sum"))
        self.assertIsNone(ora._cw_aggregate([{"Sum": None}], "Sum"))
        self.assertEqual(ora._cw_aggregate([{"Sum": 0}], "Sum"), 0,
                         "실제 0 은 0 으로 남아야 한다 — 결측과 구분되는 쪽이 핵심")

    def test_avg_keeps_real_zero_but_drops_unknown(self):
        self.assertIsNone(ora._avg([]))
        self.assertIsNone(ora._avg([None, float("nan")]))
        self.assertEqual(ora._avg([0.0, 0.0]), 0.0)


# ───────────────────── P1: 입력 검증 ─────────────────────

class TestInputRejection(_Patch):
    PERIOD_TOOLS = ("get_oracle_cloudwatch_metrics", "get_oracle_db_load",
                    "get_oracle_top_sql", "get_oracle_wait_events")

    def test_bool_period_is_rejected_by_every_period_tool(self):
        cw = FakeCloudWatch()
        pi = FakePI([])
        self.use(_get_cw_client=cw, _get_pi_client=pi)
        for name in self.PERIOD_TOOLS:
            for bad in (True, False, 30.0, "30", None):
                out = getattr(ora, name)("ora-1", period_minutes=bad)
                self.assertEqual(out["status"], "invalid_input",
                                 f"{name}(period_minutes={bad!r}) 가 통과했다")
        self.assertEqual(cw.requested, [])
        self.assertEqual(pi.calls, [])

    def test_bool_limit_is_rejected(self):
        pi = FakePI([])
        self.use(_get_pi_client=pi)
        for bad in (True, False, 0, 51, 2.5, "10"):
            self.assertEqual(ora.get_oracle_top_sql("db-R", limit=bad)["status"],
                             "invalid_input", repr(bad))
        self.assertEqual(pi.calls, [])

    def test_blank_identifier_rejected_before_any_call(self):
        pi = FakePI([])
        self.use(_get_pi_client=pi)
        for bad in ("", " " * 0, None, 123, "x" * 257):
            out = ora.get_oracle_top_sql(bad)
            self.assertEqual(out["status"], "invalid_input", repr(bad))
        self.assertEqual(pi.calls, [])

    def test_rejection_carries_no_numeric_value(self):
        self.use(_get_pi_client=FakePI([]))
        out = ora.get_oracle_top_sql("db-R", period_minutes=0)
        self.assertEqual(_no_zero_values(out), [])
        self.assertNotIn("top_sql", out)


# ───────────────────── P1: 실패와 결측이 0 이 되지 않음 ─────────────────────

class TestFailureIsNotZero(_Patch):
    def test_permission_denied_carries_no_value(self):
        cw = FakeCloudWatch(fail_for={"CPUUtilization": Boom("AccessDeniedException")})
        self.use(_get_cw_client=cw)
        out = ora.get_oracle_cloudwatch_metrics("ora-1", period_minutes=30)
        entry = out["metrics"]["CPUUtilization"]
        self.assertTrue(entry["permission_denied"])
        self.assertNotIn("value", entry)
        self.assertEqual(_no_zero_values(entry), [])

    def test_no_data_metrics_report_none_everywhere(self):
        cw = FakeCloudWatch()
        self.use(_get_cw_client=cw)
        out = ora.get_oracle_cloudwatch_metrics("ora-1")
        self.assertTrue(out["metrics"])
        for name, entry in out["metrics"].items():
            self.assertEqual(entry["status"], "no_data", name)
            self.assertIsNone(entry["value"], name)

    def test_throttling_is_retryable_and_not_permission(self):
        pi = FakePI([Boom("ThrottlingException")])
        self.use(_get_pi_client=pi)
        out = ora.get_oracle_top_sql("db-R")
        self.assertEqual(out["status"], "error")
        self.assertTrue(out["retryable"])
        self.assertFalse(out["permission_denied"])


# ───────────────────── P1: PI 페이지 상한 ─────────────────────

class TestPiPaginationHonesty(_Patch):
    def _metric(self, sql_id, values):
        return {"Key": {"Dimensions": {"db.sql.id": sql_id,
                                       "db.sql.statement": "SELECT 1 FROM dual"}},
                "DataPoints": [{"Timestamp": TS, "Value": v} for v in values]}

    def test_row_cap_is_declared_not_silently_dropped(self):
        rows = [self._metric(f"id{i}", [1.0]) for i in range(ora.MAX_PI_ROWS + 5)]
        pi = FakePI([{"MetricList": rows, "NextToken": "more"}])
        merged = ora._pi_fetch(pi, {"ServiceType": "RDS", "Identifier": "db-R"})
        self.assertEqual(len(merged["MetricList"]), ora.MAX_PI_ROWS)
        self.assertEqual(merged["NextToken"], "TRUNCATED")
        self.assertIn("RESULT_CAP", merged["page_issues"])

    def test_next_token_is_not_leaked_verbatim(self):
        rows = [self._metric(f"id{i}", [1.0]) for i in range(ora.MAX_PI_ROWS + 1)]
        pi = FakePI([{"MetricList": rows, "NextToken": "signed-secret-token"}])
        merged = ora._pi_fetch(pi, {"ServiceType": "RDS", "Identifier": "db-R"})
        self.assertNotIn("signed-secret-token", str(merged))

    def test_single_page_is_not_marked_truncated(self):
        pi = FakePI([{"MetricList": [self._metric("id0", [1.0])],
                      "AlignedStartTime": TS, "AlignedEndTime": TS}])
        merged = ora._pi_fetch(pi, {"ServiceType": "RDS", "Identifier": "db-R"})
        self.assertNotIn("NextToken", merged)
        self.assertEqual(merged["pages_scanned"], 1)
        self.assertEqual(merged["page_issues"], [])

    def test_non_dict_response_is_rejected(self):
        pi = FakePI([["not", "a", "dict"]])
        with self.assertRaises(ValueError):
            ora._pi_fetch(pi, {"ServiceType": "RDS", "Identifier": "db-R"})


# ───────────────────── P1: ODB pluggable 공시 ─────────────────────

class TestOdbPluggableDisclosure(_Patch):
    class FakeODBWithPdbApi:
        def list_cloud_vm_clusters(self):
            return {"cloudVmClusters": [{"cloudVmClusterId": "vm-1"}]}

        def list_cloud_autonomous_vm_clusters(self):
            return {"cloudAutonomousVmClusters": []}

        def list_pluggable_databases(self):  # 모델에 API 가 생긴 미래 상황
            raise AssertionError("이 도구는 PDB 열거를 호출하지 않는다")

    def test_available_but_uncalled_api_is_distinguished(self):
        self.use(_get_odb_client=self.FakeODBWithPdbApi())
        out = ora.list_odb_instances()
        self.assertEqual(out["pluggable_dbs_status"], "api_available_not_called")
        self.assertIn("list_pluggable_databases", out["pluggable_dbs_api_candidates"])
        self.assertEqual(out["pluggable_dbs"], [])
        self.assertIn("미조회", out["pluggable_dbs_note"])


# ───────────────────── P2: oracle_native_details 복원과 배선 ─────────────────────

class TestNativeDetailsWiring(unittest.TestCase):
    CONSUMER = os.path.join(_TOOLS, "oracle_readonly_evidence.py")

    def test_every_name_the_consumer_uses_exists(self):
        source = open(self.CONSUMER, encoding="utf-8").read()
        used = sorted(set(re.findall(r"native_details\.([A-Za-z_][A-Za-z0-9_]*)", source)))
        self.assertTrue(used, "소비 원문에서 사용처를 못 찾았다 — 별칭이 바뀌었는지 확인")
        missing = [name for name in used if not hasattr(nat, name)]
        self.assertEqual(missing, [], f"소비되지만 없는 이름: {missing}")

    def test_consumer_still_imports_the_module(self):
        tree = ast.parse(open(self.CONSUMER, encoding="utf-8").read())
        imported = {alias.name for node in ast.walk(tree)
                    if isinstance(node, ast.ImportFrom) for alias in node.names}
        self.assertIn("oracle_native_details", imported)

    def test_module_has_no_third_party_dependency(self):
        tree = ast.parse(open(os.path.join(_TOOLS, "oracle_native_details.py"),
                              encoding="utf-8").read())
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        self.assertEqual(roots - {"__future__"}, set(),
                         "순수 계획/주석 모듈이어야 단독 로드가 깨지지 않는다")


class TestNativeDetailsContract(unittest.TestCase):
    def test_detail_limit_is_bounded_and_never_zero(self):
        self.assertEqual(nat.detail_limit(nat.DETAIL_ROW_CAP + 100), nat.DETAIL_ROW_CAP)
        self.assertEqual(nat.detail_limit(0), 1)
        self.assertEqual(nat.detail_limit(-5), 1)
        self.assertEqual(nat.detail_limit("nonsense"), 1)
        self.assertEqual(nat.detail_limit(None), 1)

    def test_unknown_version_tries_container_shape_first(self):
        self.assertTrue(nat.cdb_aware(None))
        self.assertTrue(nat.cdb_aware(nat.CDB_MIN_MAJOR))
        self.assertFalse(nat.cdb_aware(nat.CDB_MIN_MAJOR - 1))

    def test_legacy_plans_carry_a_fallback_note(self):
        modern = {plan["name"]: plan for plan in nat.session_detail_plans(19)}
        legacy = {plan["name"]: plan for plan in nat.session_detail_plans(11)}
        self.assertEqual(sorted(modern), sorted(legacy))
        for name, plan in modern.items():
            if "legacy_sql" in plan:
                self.assertTrue(plan["fallback_note"], name)
        for name, plan in legacy.items():
            self.assertNotIn("legacy_sql", plan,
                             f"{name}: 11g 계획에 12c 폴백을 다시 달면 CON_ID 를 요청하게 된다")

    def test_container_columns_are_unknown_not_zero(self):
        contract = nat.detail_contract({"major": 11, "cdb_aware": False,
                                        "applied_limit": 5})
        self.assertFalse(contract["container_columns_requested"])
        self.assertEqual(contract["missing_container_meaning"], "unknown_not_zero")
        self.assertFalse(contract["live_verified"])
        self.assertTrue(contract["action_target_revalidation_required"])

    def test_row_limit_is_declared_as_return_bound_only(self):
        contract = nat.detail_contract({"major": 19, "cdb_aware": True, "applied_limit": 10})
        self.assertIn("서버 작업량 상한이 아니다", contract["row_limit_semantics"])
        self.assertEqual(contract["detail_row_cap"], nat.DETAIL_ROW_CAP)

    def test_parameter_values_outside_allowlist_are_withheld(self):
        section = {"rows": [
            {"name": "open_cursors", "param_type": 3, "value": "300",
             "display_value": "300"},
            {"name": "audit_file_dest", "param_type": 2, "value": "/secret/path",
             "display_value": "/secret/path"},
            {"name": "not_in_allowlist", "param_type": 3, "value": "7",
             "display_value": "7"},
        ]}
        nat.annotate("selected_parameters", section,
                     {"major": 19, "cdb_aware": True, "applied_limit": 10})
        by_name = {row["name"]: row for row in section["rows"]}
        self.assertTrue(by_name["open_cursors"]["value_exposed"])
        for hidden in ("audit_file_dest", "not_in_allowlist"):
            row = by_name[hidden]
            self.assertFalse(row["value_exposed"], hidden)
            self.assertIsNone(row["value"], hidden)
            self.assertIsNone(row["display_value"], hidden)
            self.assertTrue(row["value_withheld_reason"], hidden)
        self.assertNotIn("/secret/path", str(section))

    def test_dataguard_freshness_needs_a_second_sample(self):
        section = {"rows": [{"name": "apply lag", "value": "+00 00:00:00",
                             "datum_time": None}]}
        nat.annotate("dataguard_stats", section, {"major": 19, "cdb_aware": True})
        row = section["rows"][0]
        self.assertTrue(row["staleness_requires_second_sample"],
                        "'지연 0' 과 '값이 갱신되지 않음' 을 1회 수집으로 가르면 안 된다")
        self.assertFalse(row["datum_time_present"])
        self.assertTrue(any("DATUM_TIME" in line for line in section["limitations"]))

    def test_annotate_leaves_unknown_sections_untouched(self):
        section = {"status": "PERMISSION_DENIED", "rows": None}
        same = nat.annotate("not_a_known_section", section, {"major": 19})
        self.assertIs(same, section)
        self.assertEqual(section["status"], "PERMISSION_DENIED")
        self.assertIsNone(section["rows"], "모르는 섹션의 rows 를 [] 로 바꾸면 결측이 '없음' 이 된다")


if __name__ == "__main__":
    unittest.main(verbosity=2)
