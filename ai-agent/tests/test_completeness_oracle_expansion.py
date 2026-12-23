"""Oracle 확장(OR-EXT-001~007) 관측·소비 회귀 — 오프라인, DB/네트워크 없음.

2026-10-25 리드 의미검토 반영. 단정하는 것:
  (1) 이 신호들은 원인을 확정하지 않는다(cause_confirmed=False, verdict 키 없음).
  (2) 구성요소 부재는 0 으로 치환되지 않고, 음수 델타는 삼켜지지 않는다.
  (3) 95% 를 '상한 도달/소진' 으로 말하지 않고, FRA 는 회수가능 공간을 차감한다.
  (4) IO 요청 비중만으로 지연 병목을 말하지 않는다.
  (5) CPU 귀속은 단위/구간/인스턴스 동등성 검증 없이는 거부된다.
  (6) 판정 함수가 실제 native 수집 경로에서 호출된다(helper 정의만으로는 배선이 아니다).
"""

import json
import os
import sys
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.dirname(HERE)
ROOT = os.path.dirname(AGENT)
for path in (AGENT, ROOT):
    if path not in sys.path:
        sys.path.insert(0, path)

for _mod_name in ("strands",):
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = types.ModuleType(_mod_name)
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))
for _pkg_name, _attrs in (
    ("security", []),
    ("security.action_guard", ["GuardError", "current_target", "resolve_credential",
                               "verify_connected_host"]),
):
    _m = sys.modules.get(_pkg_name) or types.ModuleType(_pkg_name)
    for _a in _attrs:
        if not hasattr(_m, _a):
            setattr(_m, _a, (lambda *a, **kw: None) if _a[0].islower()
                    else type(_a, (Exception,), {}))
    sys.modules[_pkg_name] = _m

from tools import oracle_decision_evidence as ode  # noqa: E402
from tools import oracle_diagnostic_tools as odt  # noqa: E402
from tools import oracle_readonly_evidence as ore  # noqa: E402

YAML_REL = os.path.join("custom-metrics", "oracle", "optional-expansion-20261025.yaml")
NAMES = {"hard_parse": "hard parse elapsed time",
         "plsql": "PL/SQL execution elapsed time",
         "conn": "connection management call elapsed time",
         "sql_exec": "sql execute elapsed time",
         "parse": "parse time elapsed",
         "db_cpu": "DB CPU"}


def time_model_rows(db_time, **parts):
    rows = [{"stat_name": "DB time", "value": db_time}]
    for key, value in parts.items():
        rows.append({"stat_name": NAMES[key], "value": value})
    return rows


def io_rows(wait=True, **per_function):
    labels = {"lgwr": "LGWR", "dbwr": "DBWR", "direct": "Direct Reads",
              "bcr": "Buffer Cache Reads"}
    out = []
    for name, reqs in per_function.items():
        row = {"function_name": labels[name], "small_read_reqs": 0, "large_read_reqs": 0,
               "small_write_reqs": 0, "large_write_reqs": 0}
        if name in ("lgwr", "dbwr"):
            row["small_write_reqs"] = reqs
        elif name == "direct":
            row["large_read_reqs"] = reqs
        else:
            row["small_read_reqs"] = reqs
        if wait:
            row["wait_time"] = reqs
        out.append(row)
    return out


def codes(decision):
    return [f["code"] for f in decision["findings"]]


class NoCauseConfirmation(unittest.TestCase):
    """어떤 반환도 원인 확정·실행 권한을 주지 않는다."""

    def all_decisions(self):
        return [
            ode.time_model_decision(time_model_rows(1000.0, hard_parse=400.0), 600),
            ode.io_function_decision(io_rows(lgwr=9000, dbwr=500)),
            ode.resource_limit_decision(
                [{"resource_name": "processes", "current_utilization": 999,
                  "max_utilization": 1000, "limit_num": 1000}], "processes"),
            ode.archiver_block_decision(
                [{"dest_name": "D1", "dest_status": "VALID", "is_error": 0,
                  "err_code": "NONE"}],
                {"space_limit": 1000, "space_used": 980, "space_reclaimable": 10}),
            ode.cpu_attribution_decision(
                osstat_busy_centiseconds=100000.0, osstat_num_cpus=4.0,
                interval_seconds=600.0, db_cpu_microseconds=900000000.0,
                osstat_instance_key="ORCL#1", time_model_instance_key="ORCL#1",
                osstat_window_key="w", time_model_window_key="w"),
            ode.time_model_decision([]),
        ]

    def test_no_verdict_key_and_cause_never_confirmed(self):
        for out in self.all_decisions():
            self.assertNotIn("verdict", out)
            self.assertNotIn("remedy", out)
            self.assertFalse(out["cause_confirmed"])
            self.assertFalse(out["execution_supported"])
            self.assertFalse(out["mutation_performed"])
            for finding in out["findings"]:
                self.assertFalse(finding["cause_confirmed"])
                self.assertTrue(finding["conditional_recommendation"].strip())

    def test_thresholds_are_declared_as_operational_heuristics(self):
        self.assertIn("heuristic", ode.THRESHOLD_NOTE)
        self.assertGreaterEqual(len(ode.THRESHOLDS), 8)
        for name, (value, why) in ode.THRESHOLDS.items():
            self.assertIsInstance(value, float)
            self.assertTrue(why.strip())
        out = ode.time_model_decision(time_model_rows(1000.0, hard_parse=400.0), 600)
        self.assertIn("HARD_PARSE_SHARE", out["thresholds_used"])
        self.assertIn("heuristic", out["threshold_note"])

    def test_module_makes_no_exclusivity_claims(self):
        source = open(ode.__file__, encoding="utf-8").read()
        for banned in ("SQL 튜닝 대상이 아니다", "무관하다.", "증상만 미룬다",
                       "1차 대상이 아니다", "효과가 없다."):
            self.assertNotIn(banned, source, banned)


class TimeModelOverlap(unittest.TestCase):
    """중첩 구성요소를 배타 원인으로 쓰지 않는다."""

    def test_overlap_is_disclosed_and_shares_may_exceed_one(self):
        out = ode.time_model_decision(
            time_model_rows(1000.0, hard_parse=300.0, parse=400.0, sql_exec=700.0,
                            plsql=400.0, db_cpu=900.0), 600)
        self.assertEqual(out["status"], "ok")
        self.assertTrue(any("배타 분할이 아니다" in limit for limit in out["limits"]))
        self.assertGreater(out["observation"]["share_sum"], 1.0)
        self.assertIn("hard_parse_share_high", codes(out))
        self.assertIn("plsql_share_high", codes(out))
        self.assertIn("sql_execute_share_high", codes(out))
        self.assertGreaterEqual(len(out["candidate_causes"]), 3,
                                "중첩 구성요소는 서로 배제하지 않으므로 복수 후보가 남아야 한다")

    def test_absent_component_is_missing_not_zero(self):
        out = ode.time_model_decision(time_model_rows(1000.0, hard_parse=400.0), 600)
        self.assertIn("PL/SQL execution elapsed time", out["missing_fields"])
        self.assertIn("PL/SQL execution elapsed time",
                      out["observation"]["components_absent"])
        self.assertNotIn("PL/SQL execution elapsed time",
                         out["observation"]["component_share_of_db_time"])
        self.assertNotIn("plsql_share_high", codes(out))

    def test_negative_delta_refuses_instead_of_being_ignored(self):
        out = ode.time_model_decision(time_model_rows(1000.0, hard_parse=-5.0), 600)
        self.assertEqual(out["status"], ode.INSUFFICIENT_EVIDENCE)
        self.assertIn("hard parse elapsed time:value", out["missing_fields"])
        self.assertEqual(out["findings"], [])

    def test_missing_db_time_refuses(self):
        out = ode.time_model_decision([{"stat_name": "DB CPU", "value": 900.0}])
        self.assertEqual(out["status"], ode.INSUFFICIENT_EVIDENCE)
        self.assertIn("DB time", out["missing_fields"])

    def test_no_flag_is_not_no_problem(self):
        out = ode.time_model_decision(time_model_rows(1000.0, hard_parse=10.0, plsql=10.0,
                                                      conn=10.0, sql_exec=10.0), 600)
        self.assertEqual(codes(out), ["no_component_above_flag_threshold"])
        self.assertIn("문제 없음", out["findings"][0]["interpretation_limits"])


class IoConcentration(unittest.TestCase):
    """요청 건수 집중은 지연 병목이 아니다."""

    def test_requests_only_cannot_claim_latency(self):
        rows = io_rows(wait=False, lgwr=9000, dbwr=500, direct=500)
        out = ode.io_function_decision(rows)
        self.assertEqual(out["status"], "ok")
        self.assertIn("io_requests_concentrated_only", codes(out))
        self.assertIn("LGWR:wait_time", out["missing_fields"])
        self.assertTrue(any("지연 병목을 뜻하지 않는다" in limit for limit in out["limits"]))
        self.assertIsNone(out["observation"]["wait_time_by_function"])

    def test_requests_and_wait_agreement_is_reported_separately(self):
        out = ode.io_function_decision(io_rows(lgwr=9000, dbwr=500, direct=500))
        self.assertIn("io_requests_and_wait_concentrated", codes(out))
        self.assertEqual(out["observation"]["top_wait_function"], "LGWR")

    def test_request_concentration_without_wait_agreement(self):
        rows = io_rows(lgwr=9000, dbwr=500, direct=500)
        rows[0]["wait_time"] = 1
        rows[1]["wait_time"] = 9000
        out = ode.io_function_decision(rows)
        self.assertIn("io_requests_concentrated_only", codes(out))
        self.assertEqual(out["observation"]["top_wait_function"], "DBWR")

    def test_lgwr_dbwr_branch_does_not_dismiss_other_actions(self):
        out = ode.io_function_decision(io_rows(lgwr=9000, dbwr=500))
        self.assertTrue(any("무관하다고 말할 수 없다" in limit for limit in out["limits"]))
        self.assertTrue(out["findings"][0]["additional_checks"])

    def test_missing_request_counter_refuses(self):
        rows = io_rows(lgwr=100)
        del rows[0]["large_write_reqs"]
        out = ode.io_function_decision(rows)
        self.assertEqual(out["status"], ode.INSUFFICIENT_EVIDENCE)

    def test_flat_distribution_names_no_target(self):
        out = ode.io_function_decision(io_rows(lgwr=100, dbwr=100, direct=100, bcr=100))
        self.assertEqual(codes(out), ["no_dominant_io_function"])


class ResourceLimitNearCapacity(unittest.TestCase):
    """95% 를 '상한 도달' 로 말하지 않는다."""

    def test_near_capacity_is_not_reached(self):
        rows = [{"resource_name": "processes", "current_utilization": 999,
                 "max_utilization": 999, "limit_num": 1000}]
        out = ode.resource_limit_decision(rows, "processes")
        self.assertIn("limit_near_capacity", codes(out))
        self.assertNotIn("limit_exhausted", codes(out))
        self.assertEqual(out["observation"]["headroom"], 1.0)
        finding = [f for f in out["findings"] if f["code"] == "limit_near_capacity"][0]
        self.assertIn("도달이 아니다", finding["interpretation_limits"])
        self.assertIn("ORA-00020", finding["conditional_recommendation"])

    def test_high_water_mark_reaching_limit_is_historical(self):
        rows = [{"resource_name": "processes", "current_utilization": 10,
                 "max_utilization": 1000, "limit_num": 1000}]
        out = ode.resource_limit_decision(rows, "processes")
        self.assertIn("limit_reached_since_startup", codes(out))
        finding = [f for f in out["findings"]
                   if f["code"] == "limit_reached_since_startup"][0]
        self.assertIn("'지금' 도달을 뜻하지 않는다", finding["interpretation_limits"])
        self.assertFalse(out["cause_confirmed"])

    def test_reported_error_code_is_consistency_not_causation(self):
        rows = [{"resource_name": "processes", "current_utilization": 999,
                 "max_utilization": 999, "limit_num": 1000}]
        out = ode.resource_limit_decision(rows, "processes", observed_error_code="ora-00020")
        self.assertIn("consistent_with_reported_error", codes(out))
        finding = [f for f in out["findings"]
                   if f["code"] == "consistent_with_reported_error"][0]
        self.assertIn("정합은 인과가 아니다", finding["interpretation_limits"])

    def test_unlimited_sentinel_is_not_zero(self):
        rows = [{"resource_name": "sessions", "current_utilization": 5, "limit_num": -1}]
        self.assertIn("limit_unlimited", codes(ode.resource_limit_decision(rows, "sessions")))
        zero = [{"resource_name": "sessions", "current_utilization": 5, "limit_num": 0}]
        self.assertEqual(ode.resource_limit_decision(zero, "sessions")["status"],
                         ode.INSUFFICIENT_EVIDENCE)

    def test_missing_high_water_mark_is_disclosed(self):
        rows = [{"resource_name": "processes", "current_utilization": 10, "limit_num": 1000}]
        out = ode.resource_limit_decision(rows, "processes")
        self.assertIn("max_utilization", out["missing_fields"])
        self.assertIn("limit_headroom_sufficient", codes(out))

    def test_absent_resource_row_refuses(self):
        out = ode.resource_limit_decision([], "processes")
        self.assertEqual(out["status"], ode.INSUFFICIENT_EVIDENCE)
        self.assertIn("resource_name:processes", out["missing_fields"])


class ArchiverPressure(unittest.TestCase):
    """FRA 사용률만으로 아카이빙 중단을 확정하지 않고, 회수가능 공간을 차감한다."""

    DEST_OK = [{"dest_name": "LOG_ARCHIVE_DEST_1", "dest_status": "VALID", "is_error": 0,
                "err_code": "NONE"}]
    DEST_BAD = [{"dest_name": "LOG_ARCHIVE_DEST_2", "dest_status": "ERROR", "is_error": 1,
                 "err_code": "ORA-16047"}]

    def test_reclaimable_space_prevents_false_pressure(self):
        out = ode.archiver_block_decision(
            self.DEST_OK, {"space_limit": 1000, "space_used": 980, "space_reclaimable": 500})
        self.assertIn("fra_high_but_reclaimable", codes(out))
        self.assertNotIn("fra_effective_space_pressure", codes(out))
        self.assertAlmostEqual(out["observation"]["effective_share"], 0.48)

    def test_effective_pressure_still_requires_more_evidence(self):
        out = ode.archiver_block_decision(
            self.DEST_OK, {"space_limit": 1000, "space_used": 980, "space_reclaimable": 10})
        self.assertIn("fra_effective_space_pressure", codes(out))
        self.assertFalse(out["cause_confirmed"])
        self.assertTrue(any("ORA-19809" in limit for limit in out["limits"]))

    def test_pressure_and_destination_error_coexist(self):
        out = ode.archiver_block_decision(
            self.DEST_BAD, {"space_limit": 1000, "space_used": 980, "space_reclaimable": 10})
        self.assertIn("fra_effective_space_pressure", codes(out))
        self.assertIn("archive_destination_not_valid", codes(out))
        finding = [f for f in out["findings"]
                   if f["code"] == "archive_destination_not_valid"][0]
        self.assertIn("ORA-16047", finding["observed"])
        self.assertIn("배타적이지 않다", finding["interpretation_limits"])

    def test_missing_is_error_or_status_refuses(self):
        out = ode.archiver_block_decision([{"dest_name": "D1", "dest_status": "VALID"}],
                                          {"space_limit": 1000, "space_used": 1,
                                           "space_reclaimable": 0})
        self.assertEqual(out["status"], ode.INSUFFICIENT_EVIDENCE)
        self.assertIn("dest.dest_status/is_error", out["missing_fields"])

    def test_zero_space_limit_refuses(self):
        out = ode.archiver_block_decision(
            self.DEST_OK, {"space_limit": 0, "space_used": 0, "space_reclaimable": 0})
        self.assertEqual(out["status"], ode.INSUFFICIENT_EVIDENCE)

    def test_healthy_state_is_not_a_proof_of_absence(self):
        out = ode.archiver_block_decision(
            self.DEST_OK, {"space_limit": 1000, "space_used": 100, "space_reclaimable": 10})
        self.assertEqual(codes(out), ["no_archiver_pressure_observed"])
        self.assertIn("문제 없음 증명은 아니다", out["findings"][0]["interpretation_limits"])

    def test_sql_and_yaml_agree_on_error_code_only(self):
        self.assertIn("REGEXP_SUBSTR(error, 'ORA-[0-9]+')".replace(", ", ","),
                      ode.ARCHIVE_DEST_SQL.replace(", ", ","))
        self.assertIn("AS is_error", ode.ARCHIVE_DEST_SQL)
        yaml_text = open(os.path.join(ROOT, YAML_REL), encoding="utf-8").read()
        self.assertIn("REGEXP_SUBSTR(error, 'ORA-[0-9]+')", yaml_text)
        self.assertIn("- err_code", yaml_text)


class CpuAttributionEquivalence(unittest.TestCase):
    """단위·구간·인스턴스 동등성 없이는 CPU 귀속을 거부한다."""

    BASE = dict(osstat_busy_centiseconds=100000.0, osstat_num_cpus=4.0,
                interval_seconds=600.0, db_cpu_microseconds=900000000.0,
                osstat_instance_key="ORCL#20261025", time_model_instance_key="ORCL#20261025",
                osstat_window_key="since_startup:ORCL#20261025",
                time_model_window_key="since_startup:ORCL#20261025")

    def test_units_are_converted_explicitly(self):
        out = ode.cpu_attribution_decision(**self.BASE)
        self.assertEqual(out["observation"]["host_busy_seconds"], 1000.0)
        self.assertEqual(out["observation"]["db_cpu_seconds"], 900.0)
        self.assertEqual(out["observation"]["cpu_capacity_seconds"], 2400.0)
        self.assertAlmostEqual(out["observation"]["host_utilization"], 1000.0 / 2400.0)
        self.assertAlmostEqual(out["observation"]["db_cpu_share_of_host_busy"], 0.9)
        self.assertIn("db_cpu_major_contributor", codes(out))

    def test_different_instance_or_window_refuses(self):
        other = dict(self.BASE, time_model_instance_key="ORCL2#20261025")
        self.assertIn("instance_identity_equivalence",
                      ode.cpu_attribution_decision(**other)["missing_fields"])
        win = dict(self.BASE, time_model_window_key="since_startup:other")
        self.assertIn("observation_window_equivalence",
                      ode.cpu_attribution_decision(**win)["missing_fields"])

    def test_missing_cpu_count_or_interval_refuses(self):
        for key in ("osstat_num_cpus", "interval_seconds", "db_cpu_microseconds",
                    "osstat_instance_key"):
            args = dict(self.BASE)
            args[key] = None
            out = ode.cpu_attribution_decision(**args)
            self.assertEqual(out["status"], ode.INSUFFICIENT_EVIDENCE, key)
            self.assertIn(key, out["missing_fields"])

    def test_unit_mismatch_is_detected_instead_of_reported(self):
        bad = dict(self.BASE, osstat_busy_centiseconds=100000000.0)
        out = ode.cpu_attribution_decision(**bad)
        self.assertEqual(out["status"], ode.INSUFFICIENT_EVIDENCE)
        self.assertIn("unit_or_window_mismatch", out["missing_fields"])

    def test_minor_db_share_does_not_confirm_non_oracle_owner(self):
        out = ode.cpu_attribution_decision(**dict(self.BASE, db_cpu_microseconds=100000000.0))
        self.assertIn("db_cpu_minor_contributor", codes(out))
        finding = [f for f in out["findings"] if f["code"] == "db_cpu_minor_contributor"][0]
        self.assertIn("확정이 아니다", finding["interpretation_limits"])
        self.assertTrue(any("프로세스 단위 증거" in limit for limit in out["limits"]))
        self.assertTrue(any("백그라운드" in limit for limit in out["limits"]))

    def test_host_saturation_needs_run_queue(self):
        out = ode.cpu_attribution_decision(**dict(self.BASE, osstat_busy_centiseconds=230000.0))
        self.assertIn("host_cpu_utilization_high", codes(out))
        finding = [f for f in out["findings"] if f["code"] == "host_cpu_utilization_high"][0]
        self.assertIn("런큐", finding["interpretation_limits"])
        self.assertIn("load_average", out["missing_fields"])

    def test_swap_is_reported_as_separate_signal(self):
        out = ode.cpu_attribution_decision(**dict(self.BASE, swap_in_bytes=4096.0,
                                                  swap_out_bytes=0.0))
        self.assertIn("swap_activity_observed", codes(out))
        clean = ode.cpu_attribution_decision(**dict(self.BASE, swap_in_bytes=0.0,
                                                    swap_out_bytes=0.0))
        self.assertNotIn("swap_activity_observed", codes(clean))


class ConsumerWiring(unittest.TestCase):
    """helper 정의만으로는 배선이 아니다 — native 읽기전용 수집기가 실제로 호출한다."""

    FRA_ROW = {"name": "+FRA", "space_limit": 1000.0, "space_used": 980.0,
               "space_reclaimable": 10.0, "number_of_files": 3}

    def fake_query(self, failures=()):
        seen = []

        def query(ctx, sql, binds=None):
            seen.append(sql)
            low = sql.lower()
            for token, status in failures:
                if token in low:
                    return {"status": status, "rows": [],
                            "error": {"type": "x", "code": status,
                                      "message_included": False}}
            if "v$instance" in low and "uptime_seconds" in low:
                rows = [{"uptime_seconds": 600.0, "instance_key": "ORCL#20261025"}]
            elif "v$sys_time_model" in low:
                rows = time_model_rows(1000000000.0, hard_parse=400000000.0,
                                       db_cpu=900000000.0)
            elif "v$iostat_function" in low:
                rows = io_rows(lgwr=9000, dbwr=500, direct=500)
            elif "v$osstat" in low:
                rows = [{"stat_name": "BUSY_TIME", "value": 100000.0},
                        {"stat_name": "NUM_CPUS", "value": 4.0},
                        {"stat_name": "LOAD", "value": 1.5},
                        {"stat_name": "VM_IN_BYTES", "value": 0.0},
                        {"stat_name": "VM_OUT_BYTES", "value": 0.0}]
            elif "v$resource_limit" in low:
                rows = [{"resource_name": "processes", "current_utilization": 999.0,
                         "max_utilization": 999.0, "limit_num": 1000.0},
                        {"resource_name": "sessions", "current_utilization": 10.0,
                         "max_utilization": 20.0, "limit_num": 1000.0}]
            elif "v$archive_dest_status" in low:
                rows = [{"dest_name": "LOG_ARCHIVE_DEST_1", "target": "PRIMARY",
                         "dest_status": "ERROR", "is_error": 1, "err_code": "ORA-16047",
                         "log_seq": 42}]
            elif "v$recovery_file_dest" in low:
                rows = [dict(self.FRA_ROW)]
            else:
                rows = []
            return {"status": ore.STATUS_OK, "rows": rows}

        return query, seen

    def run_collector(self, collector, failures=()):
        query, seen = self.fake_query(failures)
        result = ore._base_result("t", ore.STATUS_OK, "2026-10-25T00:00:00Z", 20)
        with mock.patch.object(ore, "_query", query):
            collector({}, result, 20, {})
        return result, seen

    def test_session_collector_consumes_four_expansion_signals(self):
        result, seen = self.run_collector(ore._session_collector)
        made = result["details"]["decisions"]
        self.assertEqual(made["time_model"]["status"], "ok")
        self.assertEqual(made["io_function"]["status"], "ok")
        self.assertEqual(made["cpu_attribution"]["status"], "ok")
        self.assertEqual(made["resource_limit"]["processes"]["status"], "ok")
        self.assertEqual(made["resource_limit"]["sessions"]["status"], "ok")
        self.assertIn("hard_parse_share_high",
                      [f["code"] for f in made["time_model"]["findings"]])
        self.assertIn("limit_near_capacity",
                      [f["code"] for f in made["resource_limit"]["processes"]["findings"]])
        for view in ("v$sys_time_model", "v$iostat_function", "v$osstat",
                     "v$resource_limit", "v$instance"):
            self.assertTrue(any(view in sql.lower() for sql in seen), view)
        for name in ("sys_time_model", "iostat_function", "osstat", "resource_limit",
                     "instance_window"):
            self.assertIn(name, result["source_status"])

    def test_cpu_attribution_uses_same_snapshot_window_and_instance(self):
        result, _ = self.run_collector(ore._session_collector)
        observation = result["details"]["decisions"]["cpu_attribution"]["observation"]
        self.assertEqual(observation["instance_key"], "ORCL#20261025")
        self.assertEqual(observation["window_key"], "since_startup:ORCL#20261025")
        self.assertEqual(observation["interval_seconds"], 600.0)
        self.assertEqual(observation["num_cpus"], 4.0)

    def test_storage_collector_consumes_archiver_signals(self):
        result, seen = self.run_collector(ore._storage_collector)
        made = result["details"]["decisions"]["archiver_block"]
        self.assertEqual(made["status"], "ok")
        found = [f["code"] for f in made["findings"]]
        self.assertIn("fra_effective_space_pressure", found)
        self.assertIn("archive_destination_not_valid", found)
        self.assertTrue(any("v$archive_dest_status" in sql.lower() for sql in seen))
        self.assertIn("archive_dest_status", result["source_status"])

    def test_failed_section_does_not_fabricate_a_decision(self):
        result, _ = self.run_collector(
            ore._session_collector, failures=(("v$osstat", ore.STATUS_PERMISSION_DENIED),))
        made = result["details"]["decisions"]["cpu_attribution"]
        self.assertEqual(made["status"], ode.INSUFFICIENT_EVIDENCE)
        self.assertEqual(made["findings"], [])
        self.assertIn("section_status:%s" % ore.STATUS_PERMISSION_DENIED,
                      made["missing_fields"])
        self.assertEqual(result["details"]["decisions"]["time_model"]["status"], "ok")

    def test_failed_fra_section_blocks_archiver_decision(self):
        result, _ = self.run_collector(
            ore._storage_collector,
            failures=(("v$recovery_file_dest", ore.STATUS_PERMISSION_DENIED),))
        made = result["details"]["decisions"]["archiver_block"]
        self.assertEqual(made["status"], ode.INSUFFICIENT_EVIDENCE)

    def test_consumer_sql_is_read_only_and_row_bounded(self):
        for sql in (ore.SQL_SYS_TIME_MODEL, ore.SQL_IOSTAT_FUNCTION, ore.SQL_OSSTAT,
                    ore.SQL_RESOURCE_LIMIT, ore.SQL_ARCHIVE_DEST):
            low = sql.lower()
            self.assertTrue(low.startswith("select"))
            self.assertIn(":row_limit", low)
            for word in ("insert", "update", "delete", "merge", "alter", "drop",
                         "truncate", "grant", "dbms_"):
                self.assertNotIn(word, low)
        self.assertNotIn(":row_limit", ore.SQL_INSTANCE_WINDOW.lower())

    def test_decisions_never_carry_execution_authority(self):
        for collector in (ore._session_collector, ore._storage_collector):
            result, _ = self.run_collector(collector)
            for payload in self.flatten(result["details"]["decisions"]):
                self.assertFalse(payload["execution_supported"])
                self.assertFalse(payload["mutation_performed"])
                self.assertFalse(payload["cause_confirmed"])

    @staticmethod
    def flatten(made):
        out = []
        for value in made.values():
            if isinstance(value, dict) and "status" in value and "findings" in value:
                out.append(value)
            elif isinstance(value, dict):
                out.extend(v for v in value.values() if isinstance(v, dict))
        return out


class OsProcessListUsesGrantedPermission(unittest.TestCase):
    """logs:GetLogEvents 없이 이미 허용된 FilterLogEvents 로 동등 유계 조회를 한다."""

    def client(self, events):
        client = mock.Mock()
        client.filter_log_events.return_value = {"events": events}
        return client

    def test_filter_log_events_is_used_with_bounds(self):
        events = [{"timestamp": 10, "message": json.dumps(
                      {"timestamp": "old", "processList": [{"name": "old", "cpuUsedPc": 1}]})},
                  {"timestamp": 99, "message": json.dumps(
                      {"timestamp": "new", "numVCPUs": 4,
                       "processList": [{"name": "oracle", "cpuUsedPc": 50},
                                       {"name": "agent", "cpuUsedPc": 5}]})}]
        client = self.client(events)
        with mock.patch.object(odt, "_get_logs_client", return_value=client):
            out = odt.get_oracle_os_process_list("db-ABCDEFGHIJKLMNOP", top_n=1)
        self.assertEqual(out["status"], "ok")
        client.get_log_events.assert_not_called()
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertEqual(kwargs["logGroupName"], "RDSOSMetrics")
        self.assertEqual(kwargs["logStreamNames"], ["db-ABCDEFGHIJKLMNOP"])
        self.assertEqual(kwargs["limit"], odt.OS_METRICS_EVENT_LIMIT)
        self.assertGreater(kwargs["startTime"], 0)
        self.assertEqual(out["snapshot_timestamp"], "new",
                         "시간순 보장이 없으므로 timestamp 최대값을 골라야 한다")
        self.assertEqual(out["selected_event_timestamp_ms"], 99)
        self.assertEqual(out["events_scanned"], 2)
        self.assertEqual(out["top_processes"][0]["name"], "oracle")

    def test_empty_window_is_no_data_not_zero(self):
        with mock.patch.object(odt, "_get_logs_client", return_value=self.client([])):
            out = odt.get_oracle_os_process_list("db-ABCDEFGHIJKLMNOP")
        self.assertEqual(out["status"], "no_data")
        self.assertEqual(out["lookback_seconds"], odt.OS_METRICS_LOOKBACK_SECONDS)

    def test_source_no_longer_requires_get_log_events(self):
        source = open(odt.__file__, encoding="utf-8").read()
        self.assertNotIn("logs.get_log_events(", source)
        self.assertIn("logs.filter_log_events(", source)
        policy = os.path.join(AGENT, "setup", "iam_policy.json")
        if os.path.isfile(policy):
            with open(policy, encoding="utf-8") as handle:
                document = json.load(handle)
            granted = set()
            for statement in document.get("Statement", []):
                if statement.get("Effect") != "Allow":
                    continue
                actions = statement.get("Action")
                granted.update([actions] if isinstance(actions, str) else actions or [])
            self.assertIn("logs:FilterLogEvents", granted)
            self.assertNotIn("logs:GetLogEvents", granted,
                             "GetLogEvents 는 정책에서 의도적으로 제외돼 있다")


class ReadOnlySources(unittest.TestCase):
    """수집 문장은 읽기 전용이고 수집기 YAML 과 같은 뷰를 쓴다."""

    FORBIDDEN = ("insert", "update", "delete", "merge", "alter", "drop", "truncate",
                 "grant", "dbms_", "execute immediate")

    def test_statements_are_select_only(self):
        for sql in ode.READ_ONLY_STATEMENTS:
            low = " " + sql.lower() + " "
            self.assertTrue(low.strip().startswith("select"), sql[:40])
            for word in self.FORBIDDEN:
                self.assertNotIn(word, low, sql[:40])

    def test_yaml_contexts_cover_the_same_views(self):
        path = os.path.join(ROOT, YAML_REL)
        self.assertTrue(os.path.isfile(path), path)
        text = open(path, encoding="utf-8").read()
        for ctx in ("comp_sys_time_model", "comp_iostat_function", "comp_resource_limit",
                    "comp_archive_dest_status", "comp_recovery_file_dest", "comp_osstat"):
            self.assertIn('context: "%s"' % ctx, text)
        for view in ("v$sys_time_model", "v$iostat_function", "v$resource_limit",
                     "v$archive_dest_status", "v$recovery_file_dest", "v$osstat"):
            self.assertIn(view, text.lower())
        for word in self.FORBIDDEN:
            self.assertNotIn(word, text.lower())
        self.assertEqual(text.count("querytimeout: 10s"), 6)
        self.assertEqual(text.count("scrapeinterval: 60s"), 6)

    def test_yaml_is_not_wired_into_deployment_by_default(self):
        for rel in ("deploy.sh", os.path.join("scripts", "central-sync.sh")):
            path = os.path.join(ROOT, rel)
            if os.path.isfile(path):
                self.assertNotIn("optional-expansion-20261025",
                                 open(path, encoding="utf-8", errors="replace").read())

    def test_no_session_or_sql_text_labels_collected(self):
        with open(os.path.join(ROOT, YAML_REL), encoding="utf-8") as handle:
            raw = handle.read()
        body = "\n".join(line for line in raw.splitlines()
                         if not line.lstrip().startswith("#")).lower()
        self.assertIn("comp_osstat", body)
        for banned in ("sql_fulltext", "sql_text", "s.sid", "osuser", "machine", "terminal"):
            self.assertNotIn(banned, body)

    def test_helper_wiring_status_is_declared_honestly(self):
        self.assertEqual(ode.UNCONNECTED_HELPERS, ())
        self.assertEqual(set(ode.CONNECTED_HELPERS),
                         {"time_model_decision", "io_function_decision",
                          "cpu_attribution_decision", "resource_limit_decision",
                          "archiver_block_decision"})


class PiBoundedPagination(unittest.TestCase):
    """PI NextToken 을 유계로 끝까지 읽고, 상한 초과만 잘림으로 공시한다."""

    @staticmethod
    def metric(sql_id, value):
        return {"Key": {"Metric": "db.load.avg", "Dimensions": {"db.sql.id": sql_id,
                                                                "db.sql.statement": "select 1"}},
                "DataPoints": [{"Value": value, "Timestamp": 0}]}

    def _client(self, pages):
        calls = {"n": 0}

        def get_resource_metrics(**kwargs):
            index = calls["n"]
            calls["n"] += 1
            return pages[min(index, len(pages) - 1)]

        client = mock.Mock()
        client.get_resource_metrics.side_effect = get_resource_metrics
        return client, calls

    def test_second_page_recovers_top_contributor_missed_by_single_call(self):
        pages = [{"MetricList": [self.metric("AAA", 0.2)], "NextToken": "t1",
                  "AlignedStartTime": "s", "AlignedEndTime": "e"},
                 {"MetricList": [self.metric("BBB", 9.9)]}]
        client, calls = self._client(pages)
        with mock.patch.object(odt, "_get_pi_client", return_value=client):
            out = odt.get_oracle_top_sql("db-ABCDEFGHIJKLMNOP", limit=10, period_minutes=30)
        self.assertEqual(out["status"], "ok")
        ids = [row["sql_id"] for row in out["top_sql"]]
        self.assertEqual(ids[0], "BBB", "상위 기여가 2페이지에 있어도 1위로 올라와야 한다")
        self.assertIn("AAA", ids)
        self.assertEqual(calls["n"], 2)
        self.assertFalse(out["page_truncated"], "토큰을 소진했으면 잘림이 아니다")

    def test_page_cap_is_disclosed_as_truncated(self):
        page = {"MetricList": [self.metric("AAA", 1.0)], "NextToken": "same",
                "AlignedStartTime": "s", "AlignedEndTime": "e"}
        tokens = [dict(page, NextToken="t%d" % i) for i in range(10)]
        client, calls = self._client(tokens)
        with mock.patch.object(odt, "_get_pi_client", return_value=client):
            out = odt.get_oracle_top_sql("db-ABCDEFGHIJKLMNOP", limit=10, period_minutes=30)
        self.assertTrue(out["page_truncated"])
        self.assertLessEqual(calls["n"], odt.MAX_PI_PAGES)

    def test_duplicate_rows_from_repeated_token_are_not_double_counted(self):
        page = {"MetricList": [self.metric("AAA", 1.0)], "NextToken": "stuck",
                "AlignedStartTime": "s", "AlignedEndTime": "e"}
        client, _ = self._client([page])
        with mock.patch.object(odt, "_get_pi_client", return_value=client):
            out = odt.get_oracle_top_sql("db-ABCDEFGHIJKLMNOP", limit=10, period_minutes=30)
        self.assertEqual([row["sql_id"] for row in out["top_sql"]], ["AAA"])

    def test_no_extra_call_when_no_next_token(self):
        pages = [{"MetricList": [self.metric("AAA", 1.0)], "AlignedStartTime": "s",
                  "AlignedEndTime": "e"}]
        client, calls = self._client(pages)
        with mock.patch.object(odt, "_get_pi_client", return_value=client):
            out = odt.get_oracle_top_sql("db-ABCDEFGHIJKLMNOP", limit=10, period_minutes=30)
        self.assertEqual(calls["n"], 1)
        self.assertFalse(out["page_truncated"])

    def test_wait_events_and_db_load_use_the_same_bounded_path(self):
        source = open(odt.__file__, encoding="utf-8").read()
        self.assertEqual(source.count("resp = _pi_fetch(pi, dict("), 3)
        self.assertEqual(odt.MAX_PI_PAGES, 5)
        self.assertEqual(odt.MAX_PI_ROWS, 200)

    def test_invalid_pi_response_is_an_error_not_silent_empty(self):
        client = mock.Mock()
        client.get_resource_metrics.return_value = ["not", "a", "mapping"]
        with mock.patch.object(odt, "_get_pi_client", return_value=client):
            out = odt.get_oracle_top_sql("db-ABCDEFGHIJKLMNOP", limit=10, period_minutes=30)
        self.assertEqual(out.get("status"), "error")


    def test_row_cap_on_first_page_is_disclosed_not_silently_dropped(self):
        """[LeadReview] 첫 페이지만으로 행 상한을 넘기면 버린 행을 잘림으로 공시해야 한다."""
        big = [self.metric("S%03d" % i, float(i)) for i in range(odt.MAX_PI_ROWS + 25)]
        client, calls = self._client([{"MetricList": big, "AlignedStartTime": "s",
                                      "AlignedEndTime": "e"}])
        with mock.patch.object(odt, "_get_pi_client", return_value=client):
            merged = odt._pi_fetch(client, {"ServiceType": "RDS"})
        self.assertEqual(len(merged["MetricList"]), odt.MAX_PI_ROWS)
        self.assertEqual(merged.get("NextToken"), "TRUNCATED",
                         "행을 버렸는데 잘림 공시가 없으면 부분 결과가 전수로 읽힌다")
        self.assertIn("RESULT_CAP", merged["page_issues"])
        self.assertEqual(calls["n"], 1)

    def test_total_rows_never_exceed_cap_across_pages(self):
        """추가 페이지 예산은 남은 행수여야 한다 — 전체가 상한을 넘으면 잘림이다."""
        half = odt.MAX_PI_ROWS // 2
        page1 = {"MetricList": [self.metric("A%03d" % i, 1.0) for i in range(half)],
                 "NextToken": "t1", "AlignedStartTime": "s", "AlignedEndTime": "e"}
        page2 = {"MetricList": [self.metric("B%03d" % i, 2.0) for i in range(odt.MAX_PI_ROWS)],
                 "NextToken": "t2"}
        client, _ = self._client([page1, page2])
        merged = odt._pi_fetch(client, {"ServiceType": "RDS"})
        self.assertLessEqual(len(merged["MetricList"]), odt.MAX_PI_ROWS)
        self.assertEqual(merged.get("NextToken"), "TRUNCATED")

    def test_pages_scanned_counts_real_calls_not_issue_count(self):
        """pages_scanned 는 실제 호출 수다(이전에는 len(issues) 로 추정해 거짓이었다)."""
        pages = [{"MetricList": [self.metric("AAA", 1.0)], "NextToken": "t1",
                  "AlignedStartTime": "s", "AlignedEndTime": "e"},
                 {"MetricList": [self.metric("BBB", 2.0)], "NextToken": "t2"},
                 {"MetricList": [self.metric("CCC", 3.0)]}]
        client, calls = self._client(pages)
        merged = odt._pi_fetch(client, {"ServiceType": "RDS"})
        self.assertEqual(merged["pages_scanned"], calls["n"])
        self.assertEqual(merged["page_issues"], [])
        self.assertNotIn("NextToken", merged)


class RegistryWiring(unittest.TestCase):
    """소비 경로(진단 레지스트리)에 실제 호출 주체가 등록돼 있어야 한다."""

    def manifest(self):
        path = os.path.join(AGENT, "diagnostics", "registry_manifest.json")
        self.assertTrue(os.path.isfile(path), path)
        return json.load(open(path, encoding="utf-8"))

    def test_pi_tools_are_registered_read_only(self):
        tools = {t["name"]: t for t in self.manifest()["engines"]["oracle"]["tools"]}
        for name in ("oracle.get_oracle_top_sql", "oracle.get_oracle_wait_events",
                     "oracle.get_oracle_db_load"):
            self.assertIn(name, tools)
            self.assertTrue(tools[name]["read_only"])
            self.assertEqual(tools[name]["module"], "tools.oracle_diagnostic_tools")

    def test_decision_consuming_native_tools_are_registered(self):
        tools = {t["name"]: t for t in self.manifest()["engines"]["oracle"]["tools"]}
        for name in ("oracle.get_oracle_session_evidence",
                     "oracle.get_oracle_storage_evidence"):
            self.assertIn(name, tools, "판정 소비 경로가 레지스트리에 있어야 한다")
            self.assertTrue(tools[name]["read_only"])
            self.assertEqual(tools[name]["module"], "tools.oracle_readonly_evidence")

    def test_decision_module_itself_is_not_a_tool(self):
        names = [t["name"] for t in self.manifest()["engines"]["oracle"]["tools"]]
        self.assertFalse([n for n in names if "decision_evidence" in n],
                         "판정 모듈은 순수 함수이며 도구로 노출되지 않는다")


if __name__ == "__main__":
    unittest.main(verbosity=2)
