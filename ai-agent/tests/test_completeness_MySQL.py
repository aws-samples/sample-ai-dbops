"""
Offline tests for the MySQL collection-completeness work (completeness-20261025).

Scope
-----
1. `mysql_session_activity` -- pure query builders and normalizers for session
   level activity/waits (MY-001, MY-004, MY-007).
2. `mysql_collection_completeness` -- latency percentiles (MY-011), replication
   lag (MY-044/047/048), AUTO_INCREMENT exhaustion (MY-043), partition sizes
   (MY-041) and table relations (MY-066).
3. `mysql_innodb_status_parser` -- the newly parsed SEMAPHORES (MY-032) and LOG
   (MY-033/039) sections.
4. `mysql_diagnostic_tools` with a mocked DB: the new read-only tools must
   report failures as status codes instead of raising, must not connect when an
   identifier is rejected, and the extended top-query columns must fall back
   without hiding the loss.

Runs fully offline: no database, no AWS, no network. Dependencies are stubbed
the same way `test_mysql_innodb_status_parser.py` does.

The behaviour asserted here is the honesty contract, not cosmetics: an empty
result must never be indistinguishable from an uninstrumented or failed
collection, and SQL literals must never be echoed.
"""

import json
import os
import sys
import types
import unittest
from unittest.mock import patch

for _mod_name in ("boto3", "pymysql", "strands", "yaml"):
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = types.ModuleType(_mod_name)
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))
if not hasattr(sys.modules["pymysql"], "cursors"):
    _cursors = types.ModuleType("pymysql.cursors")
    _cursors.DictCursor = object
    sys.modules["pymysql"].cursors = _cursors
    sys.modules["pymysql"].connect = lambda *a, **kw: None
if not hasattr(sys.modules["yaml"], "safe_load"):
    sys.modules["yaml"].safe_load = lambda *a, **kw: {}

for _pkg_name, _attrs in (
    ("security", []),
    ("security.sql_validator", ["validate_identifier", "check_sql_injection",
                               "check_injection_patterns"]),
    ("security.action_guard", ["GuardError", "bind_target", "require_approval",
                              "resolve_credential", "verify_connected_host"]),
):
    if _pkg_name not in sys.modules:
        _m = types.ModuleType(_pkg_name)
        for _a in _attrs:
            setattr(_m, _a, (lambda *a, **kw: None) if _a[0].islower()
                    else type(_a, (Exception,), {}))
        sys.modules[_pkg_name] = _m
# check_injection_patterns must report "safe" rather than None, otherwise the
# EXPLAIN path in get_top_queries reads a stub's None as "unsafe".
sys.modules["security.sql_validator"].check_injection_patterns = (
    lambda *a, **kw: {"safe": True})

_TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")
sys.path.insert(0, _TOOLS_DIR)

import mysql_collection_completeness as mcc  # noqa: E402
import mysql_diagnostic_tools as mdt  # noqa: E402
import mysql_innodb_status_parser as parser  # noqa: E402
import mysql_session_activity as msa  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Session activity (MY-001 / MY-004 / MY-007)
# ---------------------------------------------------------------------------

class SessionActivityQueryTest(unittest.TestCase):
    def test_activity_query_excludes_own_session_and_bounds_runtime(self):
        sql = msa.build_session_activity_query()
        self.assertIn("t.PROCESSLIST_ID <> CONNECTION_ID()", sql)
        self.assertIn("MAX_EXECUTION_TIME(%d)" % msa.STATEMENT_TIMEOUT_MS, sql)
        self.assertIn("LIMIT %s", sql)
        self.assertEqual(sql.count("%s"), 2, "min_duration + fetch limit only")

    def test_activity_query_keeps_idle_sessions_that_hold_a_transaction(self):
        sql = msa.build_session_activity_query()
        self.assertIn("(t.PROCESSLIST_TIME >= %s OR x.trx_id IS NOT NULL)", sql)

    def test_activity_query_takes_the_top_level_statement_only(self):
        self.assertIn("s.NESTING_EVENT_LEVEL = 0", msa.build_session_activity_query())

    def test_wait_query_only_reports_in_progress_non_idle_waits(self):
        sql = msa.build_session_wait_query(3)
        self.assertIn("END_EVENT_ID IS NULL", sql)
        self.assertIn("EVENT_NAME <> 'idle'", sql)
        self.assertEqual(sql.count("%s"), 3)

    def test_wait_and_memory_queries_reject_unbounded_thread_counts(self):
        for builder in (msa.build_session_wait_query, msa.build_session_memory_query):
            for bad in (0, -1, msa.WAIT_THREAD_LIMIT + 1, None, "x"):
                with self.assertRaises(ValueError):
                    builder(bad)

    def test_no_identifier_is_interpolated_into_any_builder(self):
        for sql in (msa.build_session_activity_query(),
                    msa.build_instrumentation_probe_query(),
                    msa.build_session_wait_query(2),
                    msa.build_session_memory_query(2)):
            self.assertNotIn("{", sql)


class InstrumentationProbeTest(unittest.TestCase):
    """계측 probe 는 계열별로 판정해야 한다.

    wait/statement/memory 는 소비자와 계측 활성 상태가 서로 다르다. 하나의 평균
    비율로 묶으면 "대기는 전혀 못 보는데 메모리가 켜져 있어 비율이 올라간" 상태를
    해석 가능으로 오판한다. 아래 테스트는 그 오판을 재현 쌍으로 막는다.
    """

    # 기본값은 '전부 계측(100%)' 이다. 부분 계측(0<pct<100)은 더 이상 전부 켜짐과
    # 같은 판정을 받지 않으므로, 부분 계측을 보려면 테스트가 명시해야 한다.
    def _rows(self, wait_pct="100.00", statement_pct="100.00", memory_pct="100.00",
              wait_timed="80.00", statement_timed="100.00", memory_timed=None,
              thread_pct="100.00", **overrides):
        rows = [{"name": name, "enabled": "YES", "enabled_ratio_pct": None,
                 "timed_ratio_pct": None, "instrument_count": None}
                for name in msa.REQUIRED_CONSUMERS]
        for row in rows:
            if row["name"] in overrides:
                row["enabled"] = overrides[row["name"]]
        for family, pct, timed, count in (("wait", wait_pct, wait_timed, 400),
                                          ("statement", statement_pct, statement_timed, 230),
                                          ("memory", memory_pct, memory_timed, 90)):
            if pct is None:
                continue
            rows.append({"name": "__instruments__" + family, "enabled": None,
                         "enabled_ratio_pct": pct, "timed_ratio_pct": timed,
                         "instrument_count": count})
        if thread_pct is not None:
            rows.append({"name": "__threads__", "enabled": None,
                         "enabled_ratio_pct": thread_pct, "timed_ratio_pct": None,
                         "instrument_count": 37})
        return rows

    def test_probe_query_measures_each_family_separately(self):
        sql = msa.build_instrumentation_probe_query()
        for fragment in ("'wait'", "'statement'", "'memory'", "GROUP BY name"):
            self.assertIn(fragment, sql)
        # memory/% 는 TIMED 가 NULL 이므로 TIMED 비율 분모에서 빠져야 한다.
        self.assertIn("NULLIF(SUM(TIMED IS NOT NULL), 0)", sql)
        # global_statistics 계측은 스레드별 요약이 없어 커버리지 분모에서 제외한다.
        self.assertIn("FIND_IN_SET('global_statistics', PROPERTIES) = 0", sql)
        # 스레드별 INSTRUMENTED 비율도 같은 probe 에서 확보한다.
        self.assertIn("SUM(INSTRUMENTED = 'YES')", sql)

    def test_all_consumers_on_makes_empty_results_interpretable(self):
        result = msa.normalize_instrumentation(self._rows())
        self.assertEqual(result["status"], msa.STATUS_OK)
        self.assertTrue(result["interpretable"])
        self.assertTrue(result["wait_interpretable"])
        self.assertTrue(result["statement_interpretable"])
        self.assertTrue(result["memory_interpretable"])
        self.assertEqual(result["probe_shape"], "PER_FAMILY")
        self.assertEqual(result["instrument_coverage"]["wait"]["enabled_pct"], 100.0)
        self.assertEqual(result["instrument_coverage"]["wait"]["coverage_state"],
                         "FULL")
        self.assertEqual(result["instrument_coverage"]["wait"]["instrument_count"], 400)

    def test_a_disabled_wait_consumer_blinds_only_waits(self):
        result = msa.normalize_instrumentation(
            self._rows(events_waits_current="NO"))
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)
        self.assertFalse(result["wait_interpretable"])
        self.assertTrue(result["statement_interpretable"])
        self.assertFalse(result["interpretable"])
        self.assertIn("events_waits_current", result["disabled_consumers"])

    def test_wait_and_memory_coverage_are_never_averaged_together(self):
        # 같은 신호(과거의 "37.5%")로 보이지만 원인이 다른 쌍: 대기는 전부 꺼져 있고
        # 메모리만 켜져 있다. 계열 분리 없이는 둘을 구별할 수 없다.
        result = msa.normalize_instrumentation(
            self._rows(wait_pct="0.00", memory_pct="100.00"))
        self.assertFalse(result["wait_interpretable"])
        self.assertTrue(result["memory_interpretable"])
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)
        self.assertIn("전부 꺼져", result["family_notes"]["wait"])

    def test_missing_family_row_is_not_assumed_enabled(self):
        result = msa.normalize_instrumentation(self._rows(wait_pct=None))
        self.assertFalse(result["wait_interpretable"])
        self.assertEqual(result["probe_shape"], "PARTIAL_FAMILIES")
        self.assertIsNone(result["instrument_coverage"]["wait"]["enabled_pct"])

    def test_legacy_conflated_probe_row_is_not_used_as_coverage(self):
        rows = [{"name": name, "enabled": "YES"} for name in msa.REQUIRED_CONSUMERS]
        rows.append({"name": "__instruments__", "enabled": None,
                     "enabled_ratio_pct": "37.50"})
        result = msa.normalize_instrumentation(rows)
        self.assertEqual(result["probe_shape"], "LEGACY_CONFLATED")
        self.assertFalse(result["wait_interpretable"])
        self.assertFalse(result["memory_interpretable"])
        self.assertNotIn("wait_memory_instrument_enabled_pct", result)

    def test_memory_family_reports_that_timing_is_unsupported(self):
        coverage = msa.normalize_instrumentation(
            self._rows())["instrument_coverage"]
        self.assertFalse(coverage["memory"]["timing_supported"])
        self.assertIsNone(coverage["memory"]["timed_pct"])
        self.assertTrue(coverage["wait"]["timing_supported"])

    def test_enabled_but_untimed_waits_are_interpretable_without_durations(self):
        result = msa.normalize_instrumentation(self._rows(wait_timed="0.00"))
        self.assertTrue(result["wait_interpretable"])
        self.assertIn("소요 시간은 NULL", result["family_notes"]["wait"])

    def test_thread_instrumentation_ratio_is_surfaced(self):
        result = msa.normalize_instrumentation(self._rows(thread_pct="40.00"))
        self.assertEqual(result["thread_instrumented_pct"], 40.0)
        self.assertEqual(result["threads_seen"], 37)
        self.assertIn("INSTRUMENTED='NO'", result["note"])

    def test_one_disabled_global_consumer_blinds_every_family(self):
        result = msa.normalize_instrumentation(
            self._rows(global_instrumentation="NO"))
        self.assertEqual(result["status"], msa.STATUS_NOT_INSTRUMENTED)
        for family in msa.INSTRUMENT_FAMILIES:
            self.assertFalse(result[family + "_interpretable"])

    def test_missing_consumer_row_is_not_treated_as_enabled(self):
        result = msa.normalize_instrumentation(
            [{"name": "global_instrumentation", "enabled": "YES"}])
        self.assertEqual(result["status"], msa.STATUS_NOT_INSTRUMENTED)
        self.assertIn("events_statements_current", result["missing_consumers"])

    def test_probe_failure_is_an_error_not_an_empty_verdict(self):
        result = msa.normalize_instrumentation(None)
        self.assertEqual(result["status"], msa.STATUS_ERROR)
        self.assertFalse(result["interpretable"])
        self.assertFalse(result["memory_interpretable"])
        self.assertEqual(result["probe_shape"], "NO_ROWS")

    def test_corrupt_ratio_values_are_unknown_not_zero(self):
        result = msa.normalize_instrumentation(
            self._rows(wait_pct=float("nan"), statement_pct="abc"))
        self.assertIsNone(result["instrument_coverage"]["wait"]["enabled_pct"])
        self.assertIsNone(result["instrument_coverage"]["statement"]["enabled_pct"])
        self.assertFalse(result["wait_interpretable"])

    # --- 부분 계측(0<enabled_pct<100) 반증 쌍 -------------------------------
    # 과거 구현은 enabled_pct>0 이면 family_interpretable=True 로 올렸다. 1% 만
    # 켜진 서버에서 미계측 99% 의 빈 결과가 '이벤트 없음'으로 승격된다.

    def test_one_percent_coverage_is_not_an_absence_verdict(self):
        result = msa.normalize_instrumentation(self._rows(wait_pct="1.00"))
        self.assertFalse(result["wait_interpretable"])
        self.assertTrue(result["wait_partial"])
        self.assertEqual(result["instrument_coverage"]["wait"]["coverage_state"],
                         "PARTIAL")
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)
        self.assertIn("100% 아님", result["family_notes"]["wait"])
        self.assertIn("부분 계측", result["note"])

    def test_full_coverage_still_allows_absence_verdict(self):
        # 과잉 교정 방지: 100% 계측은 그대로 부재 판정이 가능해야 한다.
        result = msa.normalize_instrumentation(self._rows(wait_pct="100.00"))
        self.assertTrue(result["wait_interpretable"])
        self.assertFalse(result["wait_partial"])
        self.assertEqual(result["instrument_coverage"]["wait"]["coverage_state"],
                         "FULL")

    def test_partial_coverage_is_distinguished_from_zero_coverage(self):
        # 같은 '해석 불가'지만 원인이 다른 쌍: 일부만 켜짐 vs 전부 꺼짐.
        partial = msa.normalize_instrumentation(self._rows(wait_pct="1.00"))
        none = msa.normalize_instrumentation(self._rows(wait_pct="0.00"))
        self.assertFalse(partial["wait_interpretable"])
        self.assertFalse(none["wait_interpretable"])
        self.assertTrue(partial["wait_partial"])
        self.assertFalse(none["wait_partial"])
        self.assertEqual(none["instrument_coverage"]["wait"]["coverage_state"],
                         "NONE")
        self.assertIn("부분 적용", partial["family_notes"]["wait"])
        self.assertIn("전부 꺼져", none["family_notes"]["wait"])

    def test_all_families_partial_is_partial_not_uninstrumented(self):
        result = msa.normalize_instrumentation(
            self._rows(wait_pct="50.00", statement_pct="50.00", memory_pct="50.00"))
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)
        for family in msa.INSTRUMENT_FAMILIES:
            self.assertFalse(result[family + "_interpretable"])
            self.assertTrue(result["family_partial"][family])

    def test_unknown_or_zero_coverage_keeps_partial_flag_false(self):
        unknown = msa.normalize_instrumentation(self._rows(wait_pct=None))
        self.assertEqual(
            unknown["instrument_coverage"]["wait"]["coverage_state"], "UNKNOWN")
        self.assertFalse(unknown["wait_partial"])
        blinded = msa.normalize_instrumentation(
            self._rows(wait_pct="50.00", events_waits_current="NO"))
        # 소비자가 꺼진 계열은 '부분 계측'이 아니라 '미계측'으로 남는다.
        self.assertFalse(blinded["wait_partial"])
        self.assertFalse(blinded["wait_interpretable"])


class SessionNormalizationTest(unittest.TestCase):
    INSTRUMENTED = {"status": msa.STATUS_OK, "interpretable": True,
                    "wait_interpretable": True, "statement_interpretable": True,
                    "memory_interpretable": True}
    UNINSTRUMENTED = {"status": msa.STATUS_NOT_INSTRUMENTED, "interpretable": False,
                      "wait_interpretable": False, "statement_interpretable": False,
                      "memory_interpretable": False}

    def _row(self, **kw):
        row = {
            "observed_at": "2026-10-25 11:00:00.000000",
            "ps_thread_id": 42,
            "connection_id": 101,
            "user": "app",
            "host": "10.0.0.9:51000",
            "db": "shop",
            "command": "Query",
            "state": "Sending data",
            "state_time_seconds": "12",
            "instrumented": "YES",
            "statement_event_id": 7,
            "statement_end_event_id": None,
            "statement_timer_wait_ps": 3_250_000_000_000,
            "statement_lock_time_ps": 250_000_000_000,
            "statement_rows_examined": "900",
            "statement_rows_sent": "1",
            "statement_sql": "SELECT * FROM `orders` WHERE email='a@b.c' AND id=42",
        }
        row.update(kw)
        return row

    def test_missing_rows_are_an_error_not_no_activity(self):
        result = msa.normalize_sessions(None)
        self.assertEqual(result["status"], msa.STATUS_ERROR)
        self.assertEqual(result["sessions"], [])

    def test_in_progress_and_last_completed_statements_are_distinguished(self):
        running = msa.normalize_sessions([self._row()], self.INSTRUMENTED)
        self.assertEqual(running["sessions"][0]["statement_phase"],
                         msa.PHASE_IN_PROGRESS)
        finished = msa.normalize_sessions(
            [self._row(statement_end_event_id=9)], self.INSTRUMENTED)
        self.assertEqual(finished["sessions"][0]["statement_phase"],
                         msa.PHASE_LAST_COMPLETED)
        none = msa.normalize_sessions(
            [self._row(statement_event_id=None)], self.INSTRUMENTED)
        self.assertEqual(none["sessions"][0]["statement_phase"],
                         msa.PHASE_NOT_OBSERVED)
        self.assertEqual(none["sessions"][0]["statement_status"],
                         msa.STATUS_NOT_OBSERVED)

    def test_absent_statement_without_instrumentation_is_not_observed_as_none(self):
        result = msa.normalize_sessions(
            [self._row(statement_event_id=None)], self.UNINSTRUMENTED)
        self.assertEqual(result["sessions"][0]["statement_status"],
                         msa.STATUS_NOT_INSTRUMENTED)

    def test_statement_verdict_uses_the_statement_family_only(self):
        probe = dict(self.INSTRUMENTED, statement_interpretable=False,
                     wait_interpretable=True)
        result = msa.normalize_sessions(
            [self._row(statement_event_id=None)], probe, wait_rows=[],
            waits_requested=True)
        session = result["sessions"][0]
        self.assertEqual(session["statement_status"], msa.STATUS_NOT_INSTRUMENTED)
        self.assertEqual(session["wait_status"], msa.STATUS_OK)

    def test_sql_literals_are_never_echoed(self):
        result = msa.normalize_sessions([self._row()], self.INSTRUMENTED)
        blob = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("a@b.c", blob)
        self.assertNotIn("orders", blob)
        self.assertEqual(result["sessions"][0]["statement_sql"]["status"],
                         "REDACTED")

    def test_durations_are_converted_from_picoseconds(self):
        session = msa.normalize_sessions([self._row()], self.INSTRUMENTED)["sessions"][0]
        self.assertEqual(session["statement_duration_seconds"], 3.25)
        self.assertEqual(session["statement_lock_seconds"], 0.25)
        self.assertEqual(session["state_time_seconds"], 12)
        self.assertFalse(session["state_time_is_statement_duration"])

    def test_idle_in_transaction_requires_both_sleep_and_a_transaction(self):
        idle = msa.normalize_sessions(
            [self._row(command="Sleep", trx_id="A1")], self.INSTRUMENTED)
        self.assertTrue(idle["sessions"][0]["idle_in_transaction"])
        for row in (self._row(command="Sleep"), self._row(trx_id="A1")):
            result = msa.normalize_sessions([row], self.INSTRUMENTED)
            self.assertFalse(result["sessions"][0]["idle_in_transaction"])

    def test_waits_are_sorted_and_reported_per_thread(self):
        waits = [
            {"ps_thread_id": 42, "wait_event_name": "wait/io/file/innodb/innodb_data_file",
             "wait_timer_wait_ps": 1_000_000_000},
            {"ps_thread_id": 42, "wait_event_name": "wait/synch/mutex/innodb/log_sys_mutex",
             "wait_timer_wait_ps": 9_000_000_000},
            {"ps_thread_id": 99, "wait_event_name": "wait/io/table/sql/handler",
             "wait_timer_wait_ps": 5_000_000_000},
        ]
        session = msa.normalize_sessions(
            [self._row()], self.INSTRUMENTED, wait_rows=waits,
            waits_requested=True)["sessions"][0]
        self.assertEqual(len(session["current_waits"]), 2)
        self.assertEqual(session["current_waits"][0]["event_name"],
                         "wait/synch/mutex/innodb/log_sys_mutex")
        self.assertEqual(session["wait_status"], msa.STATUS_OK)

    def test_absent_waits_without_instrumentation_are_not_no_waits(self):
        instrumented = msa.normalize_sessions(
            [self._row()], self.INSTRUMENTED, wait_rows=[], waits_requested=True)
        self.assertEqual(instrumented["sessions"][0]["wait_status"], msa.STATUS_OK)
        blind = msa.normalize_sessions(
            [self._row()], self.UNINSTRUMENTED, wait_rows=[], waits_requested=True)
        self.assertEqual(blind["sessions"][0]["wait_status"],
                         msa.STATUS_NOT_INSTRUMENTED)

    def test_wait_query_failure_is_not_no_waits(self):
        result = msa.normalize_sessions([self._row()], self.INSTRUMENTED,
                                        wait_rows=None, waits_requested=True)
        session = result["sessions"][0]
        self.assertEqual(session["wait_status"], msa.STATUS_ERROR)
        self.assertEqual(session["wait_fetch_state"], msa.FETCH_FAILED)
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)

    def test_waits_not_requested_is_distinct_from_no_waits(self):
        # 미요청은 '수집 실패'가 아니므로 전체 상태를 PARTIAL 로 떨어뜨리지 않는다.
        result = msa.normalize_sessions([self._row()], self.INSTRUMENTED,
                                        wait_rows=None, waits_requested=False,
                                        memory_requested=False)
        session = result["sessions"][0]
        self.assertEqual(session["wait_status"], msa.STATUS_NOT_REQUESTED)
        self.assertEqual(session["wait_fetch_state"], msa.FETCH_NOT_REQUESTED)
        self.assertEqual(result["status"], msa.STATUS_OK)

    def test_undeclared_wait_request_is_not_promoted_to_ok(self):
        result = msa.normalize_sessions([self._row()], self.INSTRUMENTED)
        session = result["sessions"][0]
        self.assertEqual(session["wait_fetch_state"], msa.FETCH_UNDECLARED)
        self.assertNotEqual(session["wait_status"], msa.STATUS_OK)
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)

    def test_uninstrumented_thread_is_not_no_waits_even_when_server_is_instrumented(self):
        # 같은 신호(대기 행 0개)인데 원인이 다른 쌍: 하나는 정말 대기가 없고,
        # 하나는 그 스레드가 계측되지 않아 이벤트를 만들지 않는다.
        result = msa.normalize_sessions(
            [self._row(ps_thread_id=42), self._row(ps_thread_id=43, instrumented="NO")],
            self.INSTRUMENTED, wait_rows=[], waits_requested=True)
        quiet, blind = result["sessions"]
        self.assertEqual(quiet["wait_status"], msa.STATUS_OK)
        self.assertEqual(blind["wait_status"], msa.STATUS_NOT_INSTRUMENTED)
        self.assertIn("INSTRUMENTED='NO'", blind["wait_note"])
        self.assertEqual(blind["statement_status"], msa.STATUS_OK)

    def test_memory_not_requested_is_never_zero_bytes(self):
        session = msa.normalize_sessions(
            [self._row()], self.INSTRUMENTED, memory_requested=False)["sessions"][0]
        self.assertEqual(session["memory"]["status"], msa.STATUS_NOT_REQUESTED)
        self.assertIsNone(session["memory"]["current_bytes_used"])

    def test_memory_query_failure_is_distinct_from_no_allocation(self):
        failed = msa.normalize_sessions(
            [self._row()], self.INSTRUMENTED, memory_rows=None,
            memory_requested=True)["sessions"][0]["memory"]
        self.assertEqual(failed["status"], msa.STATUS_ERROR)
        self.assertIsNone(failed["current_bytes_used"])
        quiet = msa.normalize_sessions(
            [self._row()], self.INSTRUMENTED, memory_rows=[],
            memory_requested=True)["sessions"][0]["memory"]
        self.assertEqual(quiet["status"], msa.STATUS_NOT_OBSERVED)

    # --- 부분 계측/계측 불명 반증 쌍 ---------------------------------------
    # 과거 구현은 빈 대기 결과를 '관측 시점에 진행 중 대기 없음'으로 선언했고,
    # INSTRUMENTED 값이 없는 스레드를 NO 로 접어 단정했다.

    PARTIAL_PROBE = {"status": msa.STATUS_PARTIAL, "interpretable": False,
                     "wait_interpretable": False, "statement_interpretable": False,
                     "memory_interpretable": False, "wait_partial": True,
                     "statement_partial": True, "memory_partial": True}

    def test_partial_wait_coverage_does_not_declare_no_waits(self):
        result = msa.normalize_sessions(
            [self._row()], self.PARTIAL_PROBE, wait_rows=[], waits_requested=True)
        session = result["sessions"][0]
        self.assertEqual(session["wait_status"], msa.STATUS_PARTIAL)
        self.assertNotIn("진행 중 대기 없음", session["wait_note"])
        self.assertIn("부재 판정", session["wait_note"])
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)
        self.assertTrue(result["wait_collection"]["partial_coverage"])

    def test_partial_coverage_keeps_observed_waits_positive(self):
        waits = [{"ps_thread_id": 42,
                  "wait_event_name": "wait/synch/mutex/innodb/log_sys_mutex",
                  "wait_timer_wait_ps": 9_000_000_000}]
        session = msa.normalize_sessions(
            [self._row()], self.PARTIAL_PROBE, wait_rows=waits,
            waits_requested=True)["sessions"][0]
        # 켜진 계측기에서 실제로 관측된 행은 부분 계측이어도 깎지 않는다.
        self.assertEqual(session["wait_status"], msa.STATUS_OK)
        self.assertEqual(len(session["current_waits"]), 1)
        self.assertEqual(session["current_waits"][0]["event_name"],
                         "wait/synch/mutex/innodb/log_sys_mutex")

    def test_partial_coverage_keeps_observed_statement_positive(self):
        session = msa.normalize_sessions(
            [self._row()], self.PARTIAL_PROBE)["sessions"][0]
        self.assertEqual(session["statement_phase"], msa.PHASE_IN_PROGRESS)
        self.assertEqual(session["statement_status"], msa.STATUS_OK)

    def test_partial_memory_coverage_is_not_zero_bytes(self):
        memory = msa.normalize_sessions(
            [self._row()], self.PARTIAL_PROBE, memory_rows=[],
            memory_requested=True)["sessions"][0]["memory"]
        self.assertEqual(memory["status"], msa.STATUS_PARTIAL)
        self.assertIsNone(memory["current_bytes_used"])
        self.assertIn("단정 금지", memory["note"])

    def test_unknown_instrumented_is_not_declared_as_no(self):
        # 같은 '빈 대기'인데 원인이 다른 3항: 계측됨 / 명시 NO / 값 불명.
        result = msa.normalize_sessions(
            [self._row(ps_thread_id=42),
             self._row(ps_thread_id=43, instrumented="NO"),
             self._row(ps_thread_id=44, instrumented=None)],
            self.INSTRUMENTED, wait_rows=[], waits_requested=True,
            memory_rows=[], memory_requested=True)
        quiet, blind, unknown = result["sessions"]
        self.assertTrue(quiet["instrumented"])
        self.assertFalse(blind["instrumented"])
        self.assertIsNone(unknown["instrumented"])
        self.assertEqual(quiet["wait_status"], msa.STATUS_OK)
        self.assertEqual(blind["wait_status"], msa.STATUS_NOT_INSTRUMENTED)
        self.assertEqual(unknown["wait_status"], msa.STATUS_PARTIAL)
        self.assertNotIn("INSTRUMENTED='NO'", unknown["wait_note"])
        self.assertIn("불명", unknown["wait_note"])
        self.assertEqual(unknown["memory"]["status"], msa.STATUS_PARTIAL)
        self.assertEqual(unknown["statement_status"], msa.STATUS_OK)
        self.assertEqual(result["sessions_with_unknown_instrumentation"], 1)
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)

    def test_unparseable_instrumented_value_is_unknown_not_yes_or_no(self):
        for raw in ("", "MAYBE", "y", 1):
            session = msa.normalize_sessions(
                [self._row(instrumented=raw, statement_event_id=None)],
                self.INSTRUMENTED, wait_rows=[],
                waits_requested=True)["sessions"][0]
            self.assertIsNone(session["instrumented"], raw)
            self.assertEqual(session["wait_status"], msa.STATUS_PARTIAL, raw)
            self.assertEqual(session["statement_status"], msa.STATUS_PARTIAL, raw)

    def test_probe_with_one_percent_coverage_blocks_absence_end_to_end(self):
        rows = [{"name": name, "enabled": "YES"} for name in msa.REQUIRED_CONSUMERS]
        for family, pct in (("wait", "1.00"), ("statement", "100.00"),
                            ("memory", "100.00")):
            rows.append({"name": "__instruments__" + family, "enabled": None,
                         "enabled_ratio_pct": pct, "timed_ratio_pct": pct,
                         "instrument_count": 100})
        probe = msa.normalize_instrumentation(rows)
        session = msa.normalize_sessions(
            [self._row()], probe, wait_rows=[],
            waits_requested=True)["sessions"][0]
        self.assertEqual(session["wait_status"], msa.STATUS_PARTIAL)
        self.assertNotIn("진행 중 대기 없음", session["wait_note"])

    def test_memory_rows_are_reported_with_partial_coverage_caveat(self):
        with_memory = msa.normalize_sessions(
            [self._row()], self.INSTRUMENTED, memory_requested=True,
            memory_rows=[{"ps_thread_id": 42, "current_bytes_used": "2048",
                          "high_bytes_used": "4096", "current_allocations": "7"}])
        memory = with_memory["sessions"][0]["memory"]
        self.assertEqual(memory["current_bytes_used"], 2048)
        self.assertEqual(memory["status"], msa.STATUS_OK)
        self.assertIn("global_statistics", memory["note"])
        self.assertIn("최고수위", memory["note"])

    def test_memory_without_instrumentation_is_not_observed_as_zero(self):
        probe = dict(self.INSTRUMENTED, memory_interpretable=False)
        memory = msa.normalize_sessions(
            [self._row()], probe, memory_rows=[],
            memory_requested=True)["sessions"][0]["memory"]
        self.assertEqual(memory["status"], msa.STATUS_NOT_INSTRUMENTED)
        self.assertIsNone(memory["current_bytes_used"])

    def test_collection_states_are_reported_at_the_top_level(self):
        result = msa.normalize_sessions(
            [self._row()], self.INSTRUMENTED, wait_rows=[], waits_requested=True,
            memory_requested=False)
        self.assertEqual(result["wait_collection"],
                         {"fetch_state": msa.FETCH_FETCHED, "interpretable": True,
                          "partial_coverage": False})
        self.assertEqual(result["memory_collection"]["fetch_state"],
                         msa.FETCH_NOT_REQUESTED)

    def test_truncation_is_reported_and_limit_enforced(self):
        rows = [self._row(ps_thread_id=i) for i in range(10)]
        result = msa.normalize_sessions(rows, self.INSTRUMENTED, report_limit=4,
                                        waits_requested=False, memory_requested=False)
        self.assertEqual(result["returned"], 4)
        self.assertTrue(result["truncated"])

    def test_empty_result_is_not_observed_not_ok(self):
        self.assertEqual(msa.normalize_sessions([], self.INSTRUMENTED)["status"],
                         msa.STATUS_NOT_OBSERVED)


# ---------------------------------------------------------------------------
# 2. Latency percentiles (MY-011)
# ---------------------------------------------------------------------------

class LatencyPercentileTest(unittest.TestCase):
    def _histogram(self):
        # 10 buckets, 5 samples each, quantile rising 0.1 .. 1.0.
        return [{"bucket_number": i,
                 "bucket_timer_low_ps": i * 1_000_000_000,
                 "bucket_timer_high_ps": (i + 1) * 1_000_000_000,
                 "count_bucket": 5,
                 "count_bucket_and_lower": (i + 1) * 5,
                 "bucket_quantile": round((i + 1) / 10.0, 4)}
                for i in range(10)]

    def test_percentile_is_the_first_bucket_reaching_the_quantile(self):
        result = mcc.derive_latency_percentiles(self._histogram())
        self.assertEqual(result["status"], mcc.STATUS_OK)
        self.assertEqual(result["total_samples"], 50)
        self.assertEqual(result["percentiles"]["p50"]["upper_bound_ms"], 5.0)
        self.assertEqual(result["percentiles"]["p95"]["upper_bound_ms"], 10.0)
        self.assertTrue(result["percentiles"]["p50"]["is_upper_bound"])

    def test_empty_histogram_is_not_zero_latency(self):
        result = mcc.derive_latency_percentiles([])
        self.assertEqual(result["status"], mcc.STATUS_NOT_OBSERVED)
        self.assertEqual(result["percentiles"], {})

    def test_failed_histogram_query_is_an_error(self):
        self.assertEqual(mcc.derive_latency_percentiles(None)["status"], mcc.STATUS_ERROR)

    def test_quantile_never_reached_is_flagged_as_saturated(self):
        rows = self._histogram()
        for row in rows:
            row["bucket_quantile"] = 0.4
        result = mcc.derive_latency_percentiles(rows)
        self.assertTrue(result["percentiles"]["p95"]["saturated_last_bucket"])

    def test_malformed_rows_are_skipped_not_guessed(self):
        rows = self._histogram() + [{"bucket_number": None, "bucket_quantile": "x"}]
        self.assertEqual(mcc.derive_latency_percentiles(rows)["total_samples"], 50)

    def test_digest_scope_query_is_parameterised(self):
        sql = mcc.build_digest_latency_histogram_query()
        self.assertIn("SCHEMA_NAME = %s AND DIGEST = %s", sql)
        self.assertEqual(sql.count("%s"), 2)


# ---------------------------------------------------------------------------
# 3. Replication (MY-044 / MY-047 / MY-048)
# ---------------------------------------------------------------------------

class ReplicationTest(unittest.TestCase):
    def _worker(self, **kw):
        row = {"channel_name": "", "worker_id": 1, "service_state": "ON",
               "last_error_number": 0, "observed_epoch": 1_000_100.0}
        row.update(kw)
        return row

    def test_lag_is_measured_only_while_a_transaction_is_being_applied(self):
        rows = [self._worker(applying_transaction="uuid-a:42",
                             applying_original_commit_epoch=1_000_000.0,
                             last_applied_original_commit_epoch=1_000_090.0)]
        channel = mcc.normalize_replication(rows)["channels"][0]
        self.assertEqual(channel["lag_basis"], "APPLYING_TRANSACTION")
        self.assertEqual(channel["apply_lag_seconds"], 100.0)
        self.assertEqual(channel["applying_workers"], 1)

    def test_idle_worker_has_no_lag_and_age_is_reported_separately(self):
        # L-MY-REPLICATION-AGE: 적용 중 트랜잭션이 없으면 '마지막 적용 이후 경과'를
        # apply_lag 으로 올리지 않는다 — 쓰기가 없는 건강한 레플리카의 지연이
        # 영원히 커지는 오판을 만들기 때문이다.
        rows = [self._worker(last_applied_original_commit_epoch=1_000_040.0)]
        channel = mcc.normalize_replication(rows)["channels"][0]
        self.assertEqual(channel["lag_basis"], "NO_APPLYING_TRANSACTION")
        self.assertIsNone(channel["apply_lag_seconds"])
        self.assertEqual(channel["last_applied_transaction_age_seconds"], 60.0)
        self.assertEqual(channel["applying_workers"], 0)
        self.assertIn("유입이 없을 때도", channel["note"])

    def test_commit_to_apply_duration_is_separate_from_age(self):
        rows = [self._worker(last_applied_original_commit_epoch=1_000_040.0,
                             last_applied_end_apply_epoch=1_000_045.0)]
        channel = mcc.normalize_replication(rows)["channels"][0]
        self.assertEqual(channel["last_applied_commit_to_apply_seconds"], 5.0)
        self.assertEqual(channel["last_applied_transaction_age_seconds"], 60.0)
        self.assertIsNone(channel["apply_lag_seconds"])

    def test_applying_without_timestamp_is_not_silently_zero_lag(self):
        rows = [self._worker(applying_transaction="uuid-a:42",
                             applying_original_commit_epoch=None)]
        channel = mcc.normalize_replication(rows)["channels"][0]
        self.assertIsNone(channel["apply_lag_seconds"])
        self.assertEqual(channel["workers"][0]["lag_basis"],
                         "APPLYING_TRANSACTION_TIMESTAMP_MISSING")

    def test_negative_lag_is_reported_as_clock_skew_not_clamped(self):
        rows = [self._worker(applying_transaction="uuid-a:42",
                             applying_original_commit_epoch=1_000_200.0)]
        channel = mcc.normalize_replication(rows)["channels"][0]
        self.assertTrue(channel["clock_skew_suspected"])
        self.assertEqual(channel["apply_lag_seconds"], -100.0)

    def test_stopped_and_errored_workers_are_counted_separately(self):
        rows = [self._worker(worker_id=1, service_state="OFF"),
                self._worker(worker_id=2, last_error_number=1032),
                self._worker(worker_id=3)]
        channel = mcc.normalize_replication(rows)["channels"][0]
        self.assertEqual(channel["worker_count"], 3)
        self.assertEqual(channel["stopped_workers"], 1)
        self.assertEqual(channel["errored_workers"], 1)

    def test_configured_delay_is_surfaced_so_it_is_not_read_as_a_fault(self):
        applier = [{"channel_name": "", "remaining_delay_seconds": 3600,
                    "applier_service_state": "ON", "receiver_service_state": "ON",
                    "last_heartbeat_epoch": 1_000_090.0, "observed_epoch": 1_000_100.0,
                    "received_heartbeats": 12, "transaction_retries": 0}]
        channel = mcc.normalize_replication([self._worker()], applier)["channels"][0]
        self.assertEqual(channel["configured_remaining_delay_seconds"], 3600)
        self.assertEqual(channel["seconds_since_last_heartbeat"], 10.0)

    def test_no_worker_rows_is_not_observed_and_mentions_aurora(self):
        result = mcc.normalize_replication([])
        self.assertEqual(result["status"], mcc.STATUS_NOT_OBSERVED)
        self.assertIn("Aurora", result["note"])

    def test_failed_query_is_an_error_not_healthy_replication(self):
        self.assertEqual(mcc.normalize_replication(None)["status"], mcc.STATUS_ERROR)

    def test_gtid_intervals_are_counted_without_claiming_loss(self):
        gtid = [{"name": "gtid_mode", "value": "ON"},
                {"name": "gtid_executed", "value": "uuid-a:1-5:8-9,uuid-b:1-3"}]
        summary = mcc.normalize_replication([self._worker()], None, gtid)["gtid"]
        self.assertEqual(summary["executed_interval_count"], 3)
        self.assertEqual(summary["executed_source_count"], 2)
        self.assertIn("유실", summary["note"])

    def test_zero_timestamps_do_not_become_huge_lag(self):
        # UNIX_TIMESTAMP('0000-00-00 ...') yields 0/None; it must not be used.
        rows = [self._worker(applying_transaction="uuid-a:42",
                             applying_original_commit_epoch=0,
                             last_applied_original_commit_epoch=0)]
        channel = mcc.normalize_replication(rows)["channels"][0]
        self.assertIsNone(channel["apply_lag_seconds"])
        self.assertIsNone(channel["last_applied_transaction_age_seconds"])
        self.assertEqual(channel["lag_basis"], "APPLYING_TRANSACTION_TIMESTAMP_MISSING")

    def test_applier_query_failure_is_not_healthy_applier(self):
        # S-MY-APPLIER-ZERO / L-MY-REPLICATION-AGE: 요청한 applier 조회가 실패하면
        # '행 없음' 과 같은 모양으로 접지 않는다.
        result = mcc.normalize_replication([self._worker()], None,
                                           applier_requested=True)
        self.assertEqual(result["applier_status"], mcc.STATUS_ERROR)
        self.assertEqual(result["status"], mcc.STATUS_PARTIAL)

    def test_applier_not_requested_is_distinct_from_failure(self):
        result = mcc.normalize_replication([self._worker()])
        self.assertEqual(result["applier_status"], mcc.STATUS_NOT_REQUESTED)
        self.assertEqual(result["status"], mcc.STATUS_OK)

    def test_channel_topology_survives_without_worker_rows(self):
        applier = [{"channel_name": "ch1", "applier_service_state": "ON",
                    "receiver_service_state": "ON", "remaining_delay_seconds": None,
                    "observed_epoch": 1_000_100.0, "last_heartbeat_epoch": 1_000_090.0,
                    "received_heartbeats": 5, "transaction_retries": 0}]
        result = mcc.normalize_replication([], applier)
        self.assertEqual([c["channel_name"] for c in result["channels"]], ["ch1"])
        channel = result["channels"][0]
        self.assertEqual(channel["worker_count"], 0)
        self.assertEqual(channel["worker_status"], mcc.STATUS_NOT_OBSERVED)
        self.assertEqual(channel["lag_basis"], "NO_WORKER_ROWS")

    def test_null_remaining_delay_is_not_zero(self):
        applier = [{"channel_name": "", "remaining_delay_seconds": None,
                    "applier_service_state": "ON", "receiver_service_state": "ON",
                    "observed_epoch": 1_000_100.0, "last_heartbeat_epoch": 1_000_090.0,
                    "received_heartbeats": 1, "transaction_retries": 0}]
        channel = mcc.normalize_replication([self._worker()], applier)["channels"][0]
        self.assertIsNone(channel["configured_remaining_delay_seconds"])
        self.assertFalse(channel["delayed_replication_waiting"])


# ---------------------------------------------------------------------------
# 4. AUTO_INCREMENT exhaustion (MY-043)
# ---------------------------------------------------------------------------

class AutoIncrementTest(unittest.TestCase):
    def _row(self, **kw):
        row = {"schema_name": "shop", "table_name": "orders", "column_name": "id",
               "data_type": "int", "column_type": "int unsigned",
               "next_auto_increment": 4_000_000_000, "approx_rows": 12}
        row.update(kw)
        return row

    def test_unsigned_and_signed_maxima_differ(self):
        unsigned = mcc.normalize_autoinc_exhaustion([self._row()])["columns"][0]
        signed = mcc.normalize_autoinc_exhaustion(
            [self._row(column_type="int(11)")])["columns"][0]
        self.assertEqual(unsigned["type_max"], 4294967295)
        self.assertEqual(signed["type_max"], 2147483647)
        self.assertGreater(signed["usage_pct"], unsigned["usage_pct"])

    def test_unknown_type_is_not_reported_as_zero_percent(self):
        column = mcc.normalize_autoinc_exhaustion(
            [self._row(data_type="decimal", column_type="decimal(20,0)")])["columns"][0]
        self.assertEqual(column["status"], mcc.STATUS_NOT_SUPPORTED)
        self.assertIsNone(column["usage_pct"])

    def test_missing_next_value_is_not_observed(self):
        column = mcc.normalize_autoinc_exhaustion(
            [self._row(next_auto_increment=None)])["columns"][0]
        self.assertEqual(column["status"], mcc.STATUS_NOT_OBSERVED)
        self.assertIsNone(column["usage_pct"])

    def test_at_risk_uses_the_given_threshold(self):
        rows = [self._row(), self._row(next_auto_increment=10)]
        self.assertEqual(mcc.normalize_autoinc_exhaustion(rows)["at_risk"], 1)
        self.assertEqual(
            mcc.normalize_autoinc_exhaustion(rows, warn_pct=99.0)["at_risk"], 0)

    def test_remaining_values_are_reported_for_action_sizing(self):
        column = mcc.normalize_autoinc_exhaustion([self._row()])["columns"][0]
        self.assertEqual(column["remaining_values"], 4294967295 - 4_000_000_000)

    def test_truncation_is_reported(self):
        rows = [self._row(table_name="t%d" % i) for i in range(5)]
        result = mcc.normalize_autoinc_exhaustion(rows, report_limit=2)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["returned"], 2)

    def test_failed_query_is_an_error(self):
        self.assertEqual(mcc.normalize_autoinc_exhaustion(None)["status"],
                         mcc.STATUS_ERROR)

    def test_query_escapes_its_like_wildcards_for_the_driver(self):
        # pymysql applies %-formatting when parameters are passed, so a literal
        # % in the SQL must be doubled or the query fails at execution time.
        sql = mcc.build_autoinc_exhaustion_query()
        self.assertIn("'%%auto_increment%%'", sql)
        self.assertEqual(sql.count("%s"), 1)


# ---------------------------------------------------------------------------
# 5. Partitions (MY-041) and relations (MY-066)
# ---------------------------------------------------------------------------

class PartitionAndRelationTest(unittest.TestCase):
    def test_scope_identifier_guard_rejects_injection_shaped_names(self):
        for bad in ("shop; DROP", "sho p", "`shop`", "", None, 7, "x" * 65):
            with self.assertRaises(ValueError):
                mcc.validate_scope_identifier(bad, "schema_name")
        self.assertEqual(mcc.validate_scope_identifier("shop_1", "schema_name"), "shop_1")

    def test_partition_query_is_scoped_and_parameterised(self):
        sql = mcc.build_partition_size_query()
        self.assertIn("TABLE_SCHEMA = %s", sql)
        self.assertIn("PARTITION_NAME IS NOT NULL", sql)
        self.assertEqual(sql.count("%s"), 4)

    def test_partition_skew_ratio_is_derived_from_total_bytes(self):
        rows = [{"schema_name": "shop", "table_name": "orders", "partition_name": "p0",
                 "partition_position": 1,
                 "data_length_bytes": 900, "index_length_bytes": 100},
                {"schema_name": "shop", "table_name": "orders", "partition_name": "p1",
                 "partition_position": 2,
                 "data_length_bytes": 100, "index_length_bytes": 0}]
        result = mcc.normalize_partitions(rows)
        self.assertEqual(result["partitions"][0]["total_bytes"], 1000)
        table = result["tables"][0]
        self.assertTrue(table["partition_set_complete"])
        self.assertAlmostEqual(table["max_to_avg_ratio"], 1.818, places=3)
        self.assertIn("추정값", result["note"])

    def test_zero_sized_partition_stays_in_the_denominator(self):
        # L-MY-PARTITION-SCOPE: 0 바이트 파티션을 분모에서 빼면 불균형이 왜곡된다.
        rows = [{"schema_name": "shop", "table_name": "orders", "partition_name": "p%d" % i,
                 "partition_position": i + 1,
                 "data_length_bytes": value, "index_length_bytes": 0}
                for i, value in enumerate((300, 0, 0))]
        table = mcc.normalize_partitions(rows)["tables"][0]
        self.assertEqual(table["partitions_seen"], 3)
        self.assertAlmostEqual(table["max_to_avg_ratio"], 3.0, places=3)

    def test_skew_is_scoped_per_table_not_per_schema(self):
        rows = [{"schema_name": "shop", "table_name": "orders", "partition_name": "p0",
                 "partition_position": 1, "data_length_bytes": 100, "index_length_bytes": 0},
                {"schema_name": "shop", "table_name": "orders", "partition_name": "p1",
                 "partition_position": 2, "data_length_bytes": 100, "index_length_bytes": 0},
                {"schema_name": "shop", "table_name": "logs", "partition_name": "p0",
                 "partition_position": 1, "data_length_bytes": 10_000, "index_length_bytes": 0},
                {"schema_name": "shop", "table_name": "logs", "partition_name": "p1",
                 "partition_position": 2, "data_length_bytes": 10_000, "index_length_bytes": 0}]
        result = mcc.normalize_partitions(rows)
        self.assertEqual(len(result["tables"]), 2)
        for table in result["tables"]:
            self.assertAlmostEqual(table["max_to_avg_ratio"], 1.0, places=3)
        self.assertNotIn("max_to_avg_ratio", result)

    def test_incomplete_partition_set_does_not_get_a_ratio(self):
        rows = [{"schema_name": "shop", "table_name": "orders", "partition_name": "p3",
                 "partition_position": 4, "data_length_bytes": 900, "index_length_bytes": 0},
                {"schema_name": "shop", "table_name": "orders", "partition_name": "p0",
                 "partition_position": 1, "data_length_bytes": 100, "index_length_bytes": 0}]
        result = mcc.normalize_partitions(rows)
        table = result["tables"][0]
        self.assertFalse(table["partition_set_complete"])
        self.assertIsNone(table["max_to_avg_ratio"])
        self.assertEqual(table["ratio_status"], mcc.STATUS_PARTIAL)
        self.assertEqual(result["status"], mcc.STATUS_PARTIAL)

    def test_unmeasured_storage_is_not_zero_bytes(self):
        rows = [{"schema_name": "shop", "table_name": "orders", "partition_name": "p0",
                 "partition_position": 1,
                 "data_length_bytes": None, "index_length_bytes": None}]
        result = mcc.normalize_partitions(rows)
        part = result["partitions"][0]
        self.assertIsNone(part["total_bytes"])
        self.assertFalse(part["storage_measured"])
        self.assertEqual(result["unmeasured_partitions"], 1)
        self.assertEqual(result["status"], mcc.STATUS_PARTIAL)

    def test_result_is_declared_sample_only(self):
        rows = [{"schema_name": "shop", "table_name": "orders", "partition_name": "p0",
                 "partition_position": 1, "data_length_bytes": 1, "index_length_bytes": 0}]
        self.assertTrue(mcc.normalize_partitions(rows)["sample_only"])

    def test_single_partition_has_no_skew_ratio(self):
        rows = [{"partition_name": "p0", "partition_position": 1,
                 "data_length_bytes": 10, "index_length_bytes": 0}]
        self.assertIsNone(mcc.normalize_partitions(rows)["tables"][0]["max_to_avg_ratio"])

    def test_no_partitions_is_not_observed_and_failure_is_error(self):
        self.assertEqual(mcc.normalize_partitions([])["status"], mcc.STATUS_NOT_OBSERVED)
        self.assertEqual(mcc.normalize_partitions(None)["status"], mcc.STATUS_ERROR)

    def test_relation_query_covers_both_directions(self):
        sql = mcc.build_table_relations_query()
        self.assertIn("'OUTGOING'", sql)
        self.assertIn("'INCOMING'", sql)
        self.assertIn("REFERENCED_TABLE_NAME IS NOT NULL", sql)
        self.assertEqual(sql.count("%s"), 7)

    def test_cascading_constraints_are_counted(self):
        rows = [{"constraint_name": "fk_a", "direction": "INCOMING",
                 "child_schema": "shop", "child_table": "lines", "child_column": "oid",
                 "parent_schema": "shop", "parent_table": "orders", "parent_column": "id",
                 "delete_rule": "CASCADE", "update_rule": "RESTRICT"},
                {"constraint_name": "fk_b", "direction": "OUTGOING",
                 "child_schema": "shop", "child_table": "orders", "child_column": "uid",
                 "parent_schema": "shop", "parent_table": "users", "parent_column": "id",
                 "delete_rule": "RESTRICT", "update_rule": "RESTRICT"}]
        result = mcc.normalize_table_relations(rows)
        self.assertEqual(result["foreign_key_count"], 2)
        self.assertEqual(result["cascading_constraints"], 1)
        self.assertIn("FK 0 건은", result["note"])

    def test_indexes_are_grouped_by_name_in_column_order(self):
        index_rows = [
            {"index_name": "idx_a", "non_unique": "1", "seq_in_index": 1,
             "column_name": "a", "index_type": "BTREE", "cardinality": 10},
            {"index_name": "idx_a", "non_unique": "1", "seq_in_index": 2,
             "column_name": "b", "index_type": "BTREE", "cardinality": 10},
            {"index_name": "PRIMARY", "non_unique": "0", "seq_in_index": 1,
             "column_name": "id", "index_type": "BTREE", "cardinality": 99},
        ]
        result = mcc.normalize_table_relations([], index_rows)
        by_name = {i["index_name"]: i for i in result["indexes"]}
        self.assertEqual(by_name["idx_a"]["columns"], ["a", "b"])
        self.assertFalse(by_name["idx_a"]["unique"])
        self.assertTrue(by_name["PRIMARY"]["unique"])


# ---------------------------------------------------------------------------
# 6. SEMAPHORES / LOG parsing (MY-032 / MY-033 / MY-039)
# ---------------------------------------------------------------------------

SEMAPHORE_SECTION = """----------
SEMAPHORES
----------
OS WAIT ARRAY INFO: reservation count 4487
OS WAIT ARRAY INFO: signal count 4181
--Thread 140611828816640 has waited at btr0cur.cc line 3644 for 0.75 seconds the semaphore:
S-lock on RW-latch at 0x7fe2b8001234 created in file buf0buf.cc line 1433
a writer (thread id 140611828816641) has reserved it in mode  exclusive
number of readers 0, waiters flag 1, lock_word: 0
RW-shared spins 0, rounds 1232, OS waits 616
RW-excl spins 0, rounds 15897, OS waits 793
RW-sx spins 0, rounds 0, OS waits 0
"""

LOG_SECTION_8030 = """---
LOG
---
Log sequence number          28574823
Log buffer assigned up to    28574820
Log written up to            28574810
Log flushed up to            28574800
Pages flushed up to          28500000
Last checkpoint at           28000000
24 log i/o's done, 1.14 log i/o's/second
"""

LOG_SECTION_LEGACY = """---
LOG
---
Log sequence number 11728857
Log flushed up to   11728850
Pages flushed up to 11728000
Last checkpoint at  11720000
0 pending log flushes, 1 pending chkp writes
10 log i/o's done, 0.00 log i/o's/second
"""


class SemaphoreSectionTest(unittest.TestCase):
    def setUp(self):
        self.result = parser.parse_engine_details(SEMAPHORE_SECTION)["semaphores"]

    def test_counters_are_reported_verbatim(self):
        self.assertEqual(self.result["status"], "parsed")
        self.assertEqual(self.result["os_wait_array"]["reservation_count"], 4487)
        self.assertEqual(self.result["os_wait_array"]["signal_count"], 4181)
        self.assertEqual(self.result["rw_latches"]["rw_excl"]["os_waits"], 793)
        self.assertEqual(self.result["rw_latches"]["rw_excl"]["rounds_per_os_wait"], 20.05)

    def test_zero_os_waits_does_not_divide(self):
        self.assertIsNone(self.result["rw_latches"]["rw_sx"]["rounds_per_os_wait"])

    def test_waiter_location_and_mode_are_validated(self):
        waiter = self.result["current_waiters"][0]
        self.assertEqual(waiter["source_file"], "btr0cur.cc")
        self.assertEqual(waiter["source_file_status"], "ok")
        self.assertEqual(waiter["source_line"], 3644)
        self.assertEqual(waiter["waited_seconds"], 0.75)
        self.assertEqual(waiter["latch_mode"], "exclusive")
        self.assertEqual(waiter["readers"], 0)
        self.assertEqual(waiter["waiters_flag"], 1)

    def test_counters_are_declared_cumulative(self):
        self.assertIn("cumulative", self.result["interpretation_note"])

    def test_no_raw_address_or_text_is_echoed(self):
        blob = json.dumps(self.result)
        self.assertNotIn("0x7fe2b8001234", blob)
        self.assertNotIn("RW-latch at", blob)

    def test_waiters_are_bounded_and_truncation_is_reported(self):
        many = "----------\nSEMAPHORES\n----------\n" + "".join(
            "--Thread %d has waited at f%d.cc line 1 for 0.10 seconds the semaphore:\n"
            % (i, i) for i in range(parser.MAX_SEMAPHORE_WAITERS + 5))
        parsed = parser.parse_engine_details(many)
        self.assertEqual(len(parsed["semaphores"]["current_waiters"]),
                         parser.MAX_SEMAPHORE_WAITERS)
        self.assertTrue(parsed["semaphores"]["waiters_truncated"])
        self.assertTrue(parsed["result_bounds"]["semaphore_waiters_truncated"])

    def test_unmatched_waiter_layout_is_counted_not_guessed(self):
        odd = ("----------\nSEMAPHORES\n----------\n"
               "--Thread 5 has waited at ../../bad path.cc line 7 for 1 s\n"
               "OS WAIT ARRAY INFO: reservation count 3\n")
        parsed = parser.parse_engine_details(odd)["semaphores"]
        self.assertEqual(parsed["current_waiters"], [])
        self.assertEqual(parsed["unrecognized_waiter_lines"], 1)

    def test_absent_section_points_at_truncation_not_at_absence_of_contention(self):
        absent = parser.parse_engine_details(LOG_SECTION_8030)["semaphores"]
        self.assertEqual(absent["status"], "absent")
        self.assertIn("truncated output", absent["absent_meaning"])


class LogSectionTest(unittest.TestCase):
    def test_checkpoint_age_is_derived_from_lsn_minus_checkpoint(self):
        log = parser.parse_engine_details(LOG_SECTION_8030)["log"]
        self.assertEqual(log["status"], "parsed")
        self.assertEqual(log["checkpoint_age_bytes"], 574823)
        self.assertEqual(log["checkpoint_age_status"], "ok")
        self.assertEqual(log["log_io_done"], 24)
        self.assertEqual(log["log_io_per_second"], 1.14)

    def test_legacy_layout_pending_counters_are_parsed(self):
        log = parser.parse_engine_details(LOG_SECTION_LEGACY)["log"]
        self.assertEqual(log["pending_log_flushes"], 0)
        self.assertEqual(log["pending_checkpoint_writes"], 1)
        self.assertEqual(log["checkpoint_age_bytes"], 8857)

    def test_fields_absent_in_a_version_are_null_not_zero(self):
        log = parser.parse_engine_details(LOG_SECTION_LEGACY)["log"]
        self.assertIsNone(log["fields"]["log_buffer_assigned_up_to"])

    def test_checkpoint_age_needs_both_values(self):
        partial = parser.parse_engine_details(
            "---\nLOG\n---\nLog sequence number 500\n")["log"]
        self.assertEqual(partial["checkpoint_age_status"], "insufficient_fields")
        self.assertIsNone(partial["checkpoint_age_bytes"])

    def test_negative_difference_is_unrecognized_not_clamped(self):
        odd = parser.parse_engine_details(
            "---\nLOG\n---\nLog sequence number 100\nLast checkpoint at  500\n")["log"]
        self.assertEqual(odd["checkpoint_age_status"], "unrecognized")
        self.assertIsNone(odd["checkpoint_age_bytes"])

    def test_capacity_comparison_limit_is_stated(self):
        log = parser.parse_engine_details(LOG_SECTION_8030)["log"]
        self.assertIn("innodb_redo_log_capacity", log["interpretation_note"])
        limits = " ".join(parser.parser_limits())
        self.assertIn("innodb_redo_log_capacity", limits)


class ParsedSectionContractTest(unittest.TestCase):
    def test_parsed_sections_are_declared_once_and_reported_consistently(self):
        result = parser.parse_engine_details(SEMAPHORE_SECTION + LOG_SECTION_8030)
        self.assertEqual(result["sections"]["parsed_by_this_tool"],
                         list(parser.PARSED_SECTIONS))
        for name in parser.PARSED_SECTIONS:
            self.assertIn(name, parser.OFFICIAL_SECTIONS)
            self.assertNotIn(name, result["sections"]["present_but_not_parsed"])

    def test_contract_version_records_the_additive_change(self):
        self.assertEqual(parser.PARSER_CONTRACT_VERSION, "1.1.0")

    def test_new_keys_are_present_for_every_input_shape(self):
        for payload in (None, "", "garbage", 7, SEMAPHORE_SECTION):
            result = parser.parse_engine_details(payload)
            self.assertIn("semaphores", result)
            self.assertIn("log", result)
            self.assertIn("status", result["semaphores"])
            self.assertIn("status", result["log"])


# ---------------------------------------------------------------------------
# 7. Tool behaviour with a mocked DB
# ---------------------------------------------------------------------------

class _FakeCursor:
    """Returns a scripted row set per executed statement and records the SQL."""

    def __init__(self, script):
        self.script = script
        self.executed = []
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        for matcher, outcome in self.script:
            if matcher in sql:
                if isinstance(outcome, Exception):
                    raise outcome
                self._rows = outcome
                return
        self._rows = []

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.closed = False

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True


def _patched(script):
    cursor = _FakeCursor(script)
    conn = _FakeConnection(cursor)
    return cursor, patch.object(mdt, "_get_mysql_connection", return_value=conn)


class SessionActivityToolTest(unittest.TestCase):
    def test_uninstrumented_server_is_reported_not_silently_empty(self):
        cursor, patcher = _patched([
            ("setup_consumers", [{"name": "events_waits_current", "enabled": "NO"}]),
            ("performance_schema.threads", []),
        ])
        with patcher:
            result = mdt.get_mysql_session_activity()
        self.assertEqual(result["instrumentation"]["status"], msa.STATUS_NOT_INSTRUMENTED)
        self.assertEqual(result["status"], msa.STATUS_NOT_OBSERVED)

    def test_wait_and_memory_queries_only_run_when_requested(self):
        rows = [{"ps_thread_id": 7, "connection_id": 1, "command": "Query"}]
        script = [("setup_consumers", []), ("performance_schema.threads", rows),
                  ("events_waits_current", []), ("memory_summary_by_thread", [])]
        cursor, patcher = _patched(script)
        with patcher:
            mdt.get_mysql_session_activity(include_waits=False, include_memory=False)
        joined = " ".join(sql for sql, _ in cursor.executed)
        self.assertNotIn("events_waits_current\n", joined)
        self.assertNotIn("memory_summary_by_thread", joined)

        cursor, patcher = _patched(script)
        with patcher:
            result = mdt.get_mysql_session_activity(include_waits=True, include_memory=True)
        joined = " ".join(sql for sql, _ in cursor.executed)
        self.assertIn("events_waits_current\n", joined)
        self.assertIn("memory_summary_by_thread", joined)
        self.assertTrue(result["memory_requested"])

    def test_query_failure_is_a_status_not_an_exception(self):
        cursor, patcher = _patched([
            ("setup_consumers", []),
            ("performance_schema.threads", RuntimeError("Access denied for user")),
        ])
        with patcher:
            result = mdt.get_mysql_session_activity()
        self.assertEqual(result["status"], mdt.purge_evidence.STATUS_PERMISSION_DENIED)
        self.assertEqual(result["sessions"], [])
        self.assertNotIn("Access denied for user", json.dumps(result))

    def test_connection_failure_does_not_raise(self):
        with patch.object(mdt, "_get_mysql_connection", side_effect=RuntimeError("boom")):
            result = mdt.get_mysql_session_activity()
        self.assertEqual(result["status"], mdt.purge_evidence.STATUS_ERROR)
        self.assertEqual(result["error_type"], "RuntimeError")

    def test_report_limit_is_clamped_to_the_module_bound(self):
        rows = [{"ps_thread_id": i} for i in range(80)]
        cursor, patcher = _patched([("setup_consumers", []),
                                    ("performance_schema.threads", rows),
                                    ("events_waits_current", [])])
        with patcher:
            result = mdt.get_mysql_session_activity(limit=500)
        self.assertLessEqual(result["returned"], msa.SESSION_REPORT_LIMIT)


class SessionActivityInputValidationTest(unittest.TestCase):
    """잘못된 인자는 DB 연결 전에 거부한다.

    조용히 기본값으로 되돌리면 스캔 하한이 사라지거나(min_duration=0) 플래그가
    truthiness 로 뒤집혀("false" -> True) 호출자가 의도하지 않은 조회가 돈다.
    """

    SCRIPT = [("setup_consumers", []),
              ("performance_schema.threads", [{"ps_thread_id": 7, "instrumented": "YES"}]),
              ("events_waits_current", []),
              ("memory_summary_by_thread", [])]

    def _never_connects(self, **kwargs):
        with patch.object(mdt, "_get_mysql_connection",
                          side_effect=AssertionError("연결을 시도하면 안 된다")) as conn:
            result = mdt.get_mysql_session_activity(**kwargs)
        self.assertEqual(conn.call_count, 0)
        self.assertEqual(result["status"], mdt.purge_evidence.STATUS_ERROR)
        self.assertEqual(result["error_type"], "InvalidArgument")
        self.assertEqual(result["sessions"], [])
        self.assertTrue(result["input_validation"]["rejected"])
        return result

    def test_non_numeric_limit_is_rejected_before_connecting(self):
        result = self._never_connects(limit="many")
        self.assertTrue(any("limit" in e for e in result["input_validation"]["errors"]))

    def test_bool_limit_is_rejected_rather_than_becoming_one(self):
        self._never_connects(limit=True)

    def test_negative_min_duration_is_rejected_not_reset_to_zero(self):
        result = self._never_connects(min_duration_seconds=-5)
        self.assertTrue(any("스캔 하한" in e
                            for e in result["input_validation"]["errors"]))

    def test_unparseable_duration_does_not_widen_the_scan(self):
        self._never_connects(min_duration_seconds="오래된")

    def test_fractional_duration_is_rejected(self):
        self._never_connects(min_duration_seconds=1.5)

    def test_unparseable_flag_is_rejected(self):
        self._never_connects(include_waits="maybe")

    def test_false_string_flag_is_not_treated_as_true(self):
        cursor, patcher = _patched(self.SCRIPT)
        with patcher:
            result = mdt.get_mysql_session_activity(include_waits="false",
                                                    include_memory="0")
        joined = " ".join(sql for sql, _ in cursor.executed)
        self.assertNotIn("events_waits_current\n", joined)
        self.assertNotIn("memory_summary_by_thread", joined)
        self.assertFalse(result["waits_requested"])
        self.assertFalse(result["memory_requested"])

    def test_true_string_flag_is_honoured(self):
        cursor, patcher = _patched(self.SCRIPT)
        with patcher:
            result = mdt.get_mysql_session_activity(include_waits="yes")
        self.assertIn("events_waits_current\n",
                      " ".join(sql for sql, _ in cursor.executed))
        self.assertTrue(result["waits_requested"])

    def test_numeric_string_limit_is_accepted_and_reported(self):
        cursor, patcher = _patched(self.SCRIPT)
        with patcher:
            result = mdt.get_mysql_session_activity(limit="3", include_waits=False,
                                                    include_memory=False)
        self.assertFalse(result["input_validation"]["rejected"])
        self.assertEqual(result["input_validation"]["limit"], 3)

    def test_out_of_range_limit_is_clamped_and_the_change_is_recorded(self):
        cursor, patcher = _patched(self.SCRIPT)
        with patcher:
            result = mdt.get_mysql_session_activity(limit=500, include_waits=False,
                                                    include_memory=False)
        self.assertEqual(result["input_validation"]["limit"],
                         msa.SESSION_REPORT_LIMIT)
        self.assertTrue(result["input_validation"]["clamped"])

    def test_requested_flag_is_lowered_when_there_is_nothing_to_query(self):
        cursor, patcher = _patched([("setup_consumers", []),
                                    ("performance_schema.threads", [])])
        with patcher:
            result = mdt.get_mysql_session_activity(include_waits=True)
        # 대상 스레드가 없으면 '조회 실패'가 아니라 '조회 대상 없음'이다.
        self.assertFalse(result["waits_requested"])
        self.assertEqual(result["status"], msa.STATUS_NOT_OBSERVED)

    def test_wait_query_failure_is_surfaced_per_session(self):
        cursor, patcher = _patched([
            ("setup_consumers", []),
            ("performance_schema.threads",
             [{"ps_thread_id": 7, "connection_id": 1, "instrumented": "YES"}]),
            ("events_waits_current", RuntimeError("boom")),
        ])
        with patcher:
            result = mdt.get_mysql_session_activity(include_waits=True,
                                                    include_memory=False)
        self.assertEqual(result["status"], msa.STATUS_PARTIAL)
        session = result["sessions"][0]
        self.assertEqual(session["wait_status"], msa.STATUS_ERROR)
        self.assertEqual(session["wait_fetch_state"], msa.FETCH_FAILED)
        self.assertNotIn("boom", json.dumps(result, ensure_ascii=False))


class CompletenessToolTest(unittest.TestCase):
    def test_rejected_identifier_never_opens_a_connection(self):
        with patch.object(mdt, "_get_mysql_connection") as conn:
            relations = mdt.get_mysql_table_relations("sho p", "orders")
            partitions = mdt.get_mysql_partition_sizes("shop; DROP")
        conn.assert_not_called()
        self.assertEqual(relations["status"], mdt.purge_evidence.STATUS_ERROR)
        self.assertEqual(partitions["status"], mdt.purge_evidence.STATUS_ERROR)

    def test_digest_scope_requires_a_schema(self):
        with patch.object(mdt, "_get_mysql_connection") as conn:
            result = mdt.get_mysql_statement_latency_histogram(digest="abc")
        conn.assert_not_called()
        self.assertEqual(result["status"], mdt.purge_evidence.STATUS_NOT_SUPPORTED)

    def test_histogram_tool_reports_scope(self):
        rows = [{"bucket_number": 0, "bucket_timer_high_ps": 1_000_000_000,
                 "bucket_quantile": 1.0, "count_bucket": 1, "count_bucket_and_lower": 1}]
        cursor, patcher = _patched([("events_statements_histogram_global", rows)])
        with patcher:
            result = mdt.get_mysql_statement_latency_histogram()
        self.assertEqual(result["scope"], "GLOBAL")
        self.assertEqual(result["status"], mcc.STATUS_OK)

    def test_replication_tool_tolerates_missing_optional_queries(self):
        workers = [{"channel_name": "", "worker_id": 1, "service_state": "ON",
                    "observed_epoch": 10.0, "applying_transaction": "uuid-a:1",
                    "applying_original_commit_epoch": 5.0,
                    "last_error_number": 0}]
        cursor, patcher = _patched([
            ("replication_applier_status_by_worker", workers),
            ("replication_applier_status a", RuntimeError("no such table")),
            ("global_variables", RuntimeError("denied")),
        ])
        with patcher:
            result = mdt.get_mysql_replication_status()
        # 선택 쿼리가 실패해도 워커 결과는 돌려주지만, 실패를 OK 로 덮지 않는다.
        self.assertEqual(result["status"], mcc.STATUS_PARTIAL)
        self.assertEqual(result["applier_status"], mcc.STATUS_ERROR)
        self.assertEqual(result["worker_status"], mcc.STATUS_OK)
        self.assertEqual(result["channels"][0]["apply_lag_seconds"], 5.0)

    def test_autoinc_tool_passes_the_fetch_limit_and_threshold(self):
        rows = [{"schema_name": "shop", "table_name": "t", "column_name": "id",
                 "data_type": "bigint", "column_type": "bigint unsigned",
                 "next_auto_increment": 10, "approx_rows": 1}]
        cursor, patcher = _patched([("information_schema.COLUMNS", rows)])
        with patcher:
            result = mdt.get_mysql_autoinc_exhaustion(warn_pct=1.0)
        self.assertEqual(result["warn_pct"], 1.0)
        self.assertEqual(cursor.executed[0][1], (mcc.AUTOINC_FETCH_LIMIT,))

    def test_autoinc_threshold_is_rejected_not_silently_defaulted(self):
        # 70.0 으로 되돌리면 호출자가 요청한 임계와 다른 기준으로 '위험 없음'을
        # 보고하게 된다. 그래서 거부하고 연결하지 않는다.
        for bad in ("높게", float("nan"), True, None):
            with self.subTest(warn_pct=bad):
                with patch.object(mdt, "_get_mysql_connection") as conn_mock:
                    result = mdt.get_mysql_autoinc_exhaustion(warn_pct=bad)
                conn_mock.assert_not_called()
                self.assertEqual(result["error_type"], "InvalidArgument")
                self.assertEqual(result["columns"], [])

    def test_autoinc_threshold_out_of_range_is_clamped_and_recorded(self):
        rows = [{"schema_name": "shop", "table_name": "t", "column_name": "id",
                 "data_type": "bigint", "column_type": "bigint unsigned",
                 "next_auto_increment": 10, "approx_rows": 1}]
        cursor, patcher = _patched([("information_schema.COLUMNS", rows)])
        with patcher:
            result = mdt.get_mysql_autoinc_exhaustion(warn_pct=400)
        self.assertEqual(result["warn_pct"], 100.0)
        self.assertTrue(result["input_validation"]["clamped"])

    def test_autoinc_numeric_string_threshold_is_accepted(self):
        rows = [{"schema_name": "shop", "table_name": "t", "column_name": "id",
                 "data_type": "bigint", "column_type": "bigint unsigned",
                 "next_auto_increment": 10, "approx_rows": 1}]
        cursor, patcher = _patched([("information_schema.COLUMNS", rows)])
        with patcher:
            result = mdt.get_mysql_autoinc_exhaustion(warn_pct="2.5")
        self.assertEqual(result["warn_pct"], 2.5)
        self.assertFalse(result["input_validation"]["rejected"])

    def test_partition_tool_scopes_by_schema_and_optional_table(self):
        rows = [{"schema_name": "shop", "table_name": "orders", "partition_name": "p0",
                 "data_length_bytes": 1, "index_length_bytes": 0}]
        cursor, patcher = _patched([("information_schema.PARTITIONS", rows)])
        with patcher:
            result = mdt.get_mysql_partition_sizes("shop")
        self.assertEqual(cursor.executed[0][1],
                         ("shop", None, None, mcc.PARTITION_FETCH_LIMIT))
        self.assertIsNone(result["table_name"])

    def test_relation_tool_queries_both_directions_and_indexes(self):
        cursor, patcher = _patched([("KEY_COLUMN_USAGE", []),
                                    ("information_schema.STATISTICS", [])])
        with patcher:
            result = mdt.get_mysql_table_relations("shop", "orders")
        self.assertEqual(len(cursor.executed), 2)
        self.assertEqual(cursor.executed[0][1],
                         ("shop", "orders", "shop", "orders", "shop", "orders",
                          mcc.RELATION_FETCH_LIMIT))
        self.assertEqual(result["schema_name"], "shop")


class ExtendedExistingToolTest(unittest.TestCase):
    def test_top_queries_falls_back_without_hiding_the_loss(self):
        digest_rows = [{"schema_name": "shop", "digest_text": "SELECT 1", "exec_count": 1}]
        calls = {"n": 0}

        class _Cursor(_FakeCursor):
            def execute(self, sql, params=None):
                self.executed.append((sql, params))
                if "QUANTILE_999" in sql:
                    calls["n"] += 1
                    raise RuntimeError("Unknown column 'QUANTILE_999'")
                self._rows = digest_rows

        cursor = _Cursor([])
        with patch.object(mdt, "_get_mysql_connection",
                          return_value=_FakeConnection(cursor)):
            result = mdt.get_top_queries()
        self.assertEqual(calls["n"], 1)
        self.assertEqual(result["tail_latency_status"],
                         mdt.purge_evidence.STATUS_NOT_SUPPORTED)
        self.assertIn("꼬리 지연 없음", result["tail_latency_note"])
        self.assertEqual(result["count"], 1)

    def test_top_queries_reports_percentiles_when_supported(self):
        rows = [{"schema_name": "shop", "digest_text": "UPDATE t SET a=1",
                 "p95_latency_ms": 12.0, "p99_latency_ms": 30.0}]
        cursor, patcher = _patched([("events_statements_summary_by_digest", rows)])
        with patcher:
            result = mdt.get_top_queries()
        self.assertEqual(result["tail_latency_status"], "OK")
        self.assertEqual(result["top_queries"][0]["p99_latency_ms"], 30.0)

    def test_plan_hash_is_added_without_persisting_plan_history(self):
        rows = [{"schema_name": "shop", "digest_text": "SELECT ? FROM t"}]
        cursor, patcher = _patched([
            ("events_statements_summary_by_digest", rows),
            ("USE `shop`", []),
            ("EXPLAIN FORMAT=TREE", [{"EXPLAIN": "-> Table scan on t"}]),
        ])
        with patcher:
            result = mdt.get_top_queries()
        plan = result["top_queries"][0]["explain_tree"]
        self.assertEqual(len(plan["plan_hash"]), 16)
        self.assertFalse(plan["plan_history_available"])

    # [residual-closure-20261105] 확장 컬럼 조회 실패 분류.
    #   능력 결측(미지원 컬럼)만 기본 컬럼 1회 재조회이고, 권한·일시 오류는 불필요한
    #   재조회 없이 상태로 반환한다. 폴백까지 실패해도 예외로 터뜨리지 않는다.

    def test_top_queries_unknown_column_still_retries_base_columns_once(self):
        rows = [{"schema_name": "shop", "digest_text": "UPDATE t SET a=1"}]
        cursor, patcher = _patched([
            ("QUANTILE_999", RuntimeError("Unknown column 'QUANTILE_999'")),
            ("events_statements_summary_by_digest", rows),
        ])
        with patcher:
            result = mdt.get_top_queries()
        self.assertEqual(len(cursor.executed), 2, "exactly one base-column retry")
        self.assertEqual(result["tail_latency_status"],
                         mdt.purge_evidence.STATUS_NOT_SUPPORTED)
        self.assertEqual(result["count"], 1)

    def test_top_queries_permission_denied_is_not_reported_as_unsupported(self):
        cursor, patcher = _patched([
            ("events_statements_summary_by_digest",
             RuntimeError("SELECT command denied to user 'ro'@'%'")),
        ])
        with patcher:
            result = mdt.get_top_queries()
        self.assertEqual(len(cursor.executed), 1, "no pointless re-query")
        self.assertEqual(result["status"], mdt.purge_evidence.STATUS_PERMISSION_DENIED)
        self.assertEqual(result["tail_latency_status"],
                         mdt.purge_evidence.STATUS_PERMISSION_DENIED)
        self.assertNotIn("QUANTILE", result["tail_latency_note"])
        self.assertNotIn("미지원", result["tail_latency_note"])
        self.assertEqual(result["top_queries"], [])
        self.assertEqual(result["count"], 0)

    def test_top_queries_transient_failure_is_error_status_without_requery(self):
        cursor, patcher = _patched([
            ("events_statements_summary_by_digest",
             RuntimeError("Lock wait timeout exceeded; try restarting transaction")),
        ])
        with patcher:
            result = mdt.get_top_queries()
        self.assertEqual(len(cursor.executed), 1, "no pointless re-query")
        self.assertEqual(result["status"], mdt.purge_evidence.STATUS_ERROR)
        self.assertEqual(result["count"], 0)
        self.assertIn("아니다", result["note"])

    def test_top_queries_double_failure_returns_status_and_closes_connection(self):
        cursor = _FakeCursor([
            ("QUANTILE_999", RuntimeError("Unknown column 'QUANTILE_999'")),
            ("events_statements_summary_by_digest",
             RuntimeError("Lost connection to MySQL server during query")),
        ])
        conn = _FakeConnection(cursor)
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            result = mdt.get_top_queries()
        self.assertEqual(len(cursor.executed), 2)
        self.assertEqual(result["status"], mdt.purge_evidence.STATUS_ERROR)
        self.assertEqual(result["top_queries"], [])
        self.assertEqual(result["count"], 0)
        self.assertIn("재조회도 실패", result["note"])
        self.assertTrue(conn.closed)

    def test_status_summary_adds_io_and_redo_without_extra_queries(self):
        status_rows = [
            {"VARIABLE_NAME": "Innodb_data_reads", "VARIABLE_VALUE": "100"},
            {"VARIABLE_NAME": "Innodb_log_waits", "VARIABLE_VALUE": "3"},
            {"VARIABLE_NAME": "Innodb_buffer_pool_wait_free", "VARIABLE_VALUE": "7"},
            {"VARIABLE_NAME": "Max_used_connections", "VARIABLE_VALUE": "42"},
        ]
        cursor, patcher = _patched([("global_status", status_rows),
                                    ("innodb_metrics", [{"count": 2}])])
        with patcher:
            result = mdt.get_innodb_status_summary()
        self.assertEqual(len(cursor.executed), 2, "no additional round trips")
        self.assertEqual(result["io"]["data_reads"], "100")
        self.assertTrue(result["io"]["cumulative_since_server_start"])
        self.assertEqual(result["redo_log"]["log_waits"], "3")
        self.assertEqual(result["buffer_pool"]["wait_free"], "7")
        self.assertEqual(result["connections"]["max_used_connections"], "42")

    def test_status_summary_requests_the_new_variables_in_the_same_query(self):
        cursor, patcher = _patched([("global_status", []), ("innodb_metrics", [])])
        with patcher:
            mdt.get_innodb_status_summary()
        sql = cursor.executed[0][0]
        for name in ("Innodb_data_fsyncs", "Innodb_os_log_written",
                     "Innodb_row_lock_time_max", "Aborted_connects"):
            self.assertIn(name, sql)


if __name__ == "__main__":
    unittest.main(verbosity=2)
